import { EventEmitter } from 'node:events'
import {
  mkdirSync,
  readdirSync,
  readFileSync,
  realpathSync,
  rmSync,
  statSync,
  writeFileSync,
} from 'node:fs'
import { delimiter, join, sep } from 'node:path'
import { randomBytes } from 'node:crypto'
import {
  ChannelType,
  Client,
  Events,
  GatewayIntentBits,
  Partials,
  type Attachment,
  type Message,
} from 'discord.js'
import { sanitizeOneLine, splitDiscordText } from './chunk.js'
import { isControlCommandText } from './control.js'
import { generatedImagesDir } from './images.js'
import {
  appendQueuedMessage,
  DEFAULT_MAX_BOT_TURNS,
  liveLockOwner,
  loadAccess,
  pruneExpiredPending,
  readQueue,
  resetBotTurns,
  saveAccess,
  takeBotTurn,
} from './state.js'
import type {
  Access,
  AttachmentMeta,
  LocalAttachment,
  QueuedMessage,
  StatePaths,
} from './types.js'

const MAX_ATTACHMENT_BYTES = 25 * 1024 * 1024
const RECENT_SENT_CAP = 200
const MENTION_PATTERN_MAX_LENGTH = 128
const MENTION_PATTERN_TEXT_LIMIT = 512
const APPROVAL_CONFIRM_MAX_ATTEMPTS = 5

export function botLimitNotice(limit: number): string {
  return `Bot からの依頼が ${limit} 回続いたため、ここで止めます。人が投稿すると、また受け付けます。`
}

export type DiscordBridgeEvents = {
  message: [QueuedMessage]
}

export type DiscordBridgeOptions = {
  // MCP mode sets this: while a relay (bot mode) process holds the bot lock it
  // already owns inbound handling, so this bridge only serves outbound tools
  // instead of duplicating typing, ack reactions, pairing replies, pairing
  // confirmations, and racing the relay's queue.json writes.
  yieldInboundToRelay?: boolean
}

export class DiscordBridge extends EventEmitter {
  readonly client: Client
  private readonly recentSentIds = new Set<string>()
  private readonly dmChannelUsers = new Map<string, string>()
  private readonly approvalInFlight = new Set<string>()
  private readonly approvalFailures = new Map<string, number>()
  private readonly warnedAttachmentRoots = new Set<string>()
  private approvalTimer: NodeJS.Timeout | undefined

  constructor(
    private readonly token: string,
    private readonly paths: StatePaths,
    private readonly options: DiscordBridgeOptions = {},
  ) {
    super()
    this.client = new Client({
      intents: [
        GatewayIntentBits.DirectMessages,
        GatewayIntentBits.Guilds,
        GatewayIntentBits.GuildMessages,
        GatewayIntentBits.MessageContent,
      ],
      partials: [Partials.Channel],
    })

    this.client.on(Events.MessageCreate, message => {
      void this.receive(message)
    })

    this.client.on(Events.Error, err => {
      process.stderr.write(`discord bridge: client error: ${err}\n`)
    })
  }

  async start(): Promise<void> {
    this.client.once(Events.ClientReady, client => {
      process.stderr.write(`discord bridge: connected as ${client.user.tag}\n`)
    })
    this.approvalTimer = setInterval(() => this.checkApprovals(), 5000)
    this.approvalTimer.unref()
    await this.client.login(this.token)
  }

  async stop(): Promise<void> {
    if (this.approvalTimer) clearInterval(this.approvalTimer)
    await this.client.destroy()
  }

  async sendMessage(params: {
    chatId: string
    text: string
    replyTo?: string
    files?: string[]
    // Already-read file contents (the relay's checked outbox files). Sent as
    // bytes, so nothing is re-read from a path after it was checked.
    attachments?: { name: string; data: Buffer }[]
  }): Promise<string[]> {
    const { channel, access } = await this.fetchAllowedChannelWithAccess(params.chatId)
    if (!('send' in channel)) throw new Error('channel is not sendable')

    const limit = Math.max(1, Math.min(access.textChunkLimit ?? 2000, 2000))
    const chunks = splitDiscordText(params.text, limit, access.chunkMode ?? 'newline')
    const files = params.files ?? []
    const attachments = (params.attachments ?? []).map(file => ({
      attachment: file.data,
      name: file.name,
    }))

    if (files.length + attachments.length > 10) {
      throw new Error('Discord allows at most 10 files per message')
    }
    for (const file of files) {
      this.assertSendable(file)
      const stat = statSync(file)
      if (stat.size > MAX_ATTACHMENT_BYTES) {
        throw new Error(`file too large: ${file} (${Math.ceil(stat.size / 1024 / 1024)}MB)`)
      }
    }

    const sentIds: string[] = []
    const replyMode = access.replyToMode ?? 'first'
    // A reply to a bot's request does not ping that bot: a ping is what many
    // bots answer to, and two bots answering each other's pings never stop.
    const pingAuthor = params.replyTo == null || !this.isBotRequest(params.replyTo)

    for (let i = 0; i < chunks.length; i += 1) {
      const shouldReply =
        params.replyTo != null && replyMode !== 'off' && (replyMode === 'all' || i === 0)
      const sent = await channel.send({
        content: chunks[i],
        // The text comes from agy: it must not be able to ping users, roles
        // or @everyone. Only the author of the message being answered is
        // pinged, and only when that author is a person.
        allowedMentions: { parse: [], repliedUser: pingAuthor },
        ...(i === 0 && files.length + attachments.length > 0
          ? { files: [...files, ...attachments] }
          : {}),
        ...(shouldReply
          ? { reply: { messageReference: params.replyTo, failIfNotExists: false } }
          : {}),
      })
      this.noteSent(sent.id)
      sentIds.push(sent.id)
    }

    return sentIds
  }

  async react(chatId: string, messageId: string, emoji: string): Promise<void> {
    const channel = await this.fetchAllowedChannel(chatId)
    const message = await channel.messages.fetch(messageId)
    await message.react(emoji)
  }

  // Remove the bot's own reaction. Missing reaction/message is not an error.
  async unreact(chatId: string, messageId: string, emoji: string): Promise<void> {
    const me = this.client.user?.id
    if (!me) return
    const channel = await this.fetchAllowedChannel(chatId)
    const message = await channel.messages.fetch(messageId)
    await message.reactions.resolve(emoji)?.users.remove(me)
  }

  // pid of the relay process this bridge yields inbound handling to, if any.
  relayOwner(): number | undefined {
    if (!this.options.yieldInboundToRelay) return undefined
    return liveLockOwner(this.paths.botPidFile)
  }

  async editMessage(chatId: string, messageId: string, text: string): Promise<string> {
    const channel = await this.fetchAllowedChannel(chatId)
    const message = await channel.messages.fetch(messageId)
    const edited = await message.edit(text)
    this.noteSent(edited.id)
    return edited.id
  }

  async fetchMessages(channelId: string, limit = 20): Promise<string> {
    const channel = await this.fetchAllowedChannel(channelId)
    const messages = await channel.messages.fetch({ limit: Math.max(1, Math.min(limit, 100)) })
    const me = this.client.user?.id
    const rows = [...messages.values()].reverse()

    if (rows.length === 0) return '(no messages)'

    return rows
      .map(message => {
        const who = message.author.id === me ? 'me' : message.author.username
        const attachments = message.attachments.size > 0 ? ` +${message.attachments.size}att` : ''
        const text = sanitizeOneLine(message.content)
        return `[${message.createdAt.toISOString()}] ${who}: ${text} (id: ${message.id}${attachments})`
      })
      .join('\n')
  }

  // Download every attachment of a message into the inbox. Each attachment
  // succeeds or fails on its own, so one oversized file does not hide the rest.
  async downloadAttachmentFiles(chatId: string, messageId: string): Promise<LocalAttachment[]> {
    const channel = await this.fetchAllowedChannel(chatId)
    const message = await channel.messages.fetch(messageId)
    const results: LocalAttachment[] = []

    for (const attachment of message.attachments.values() as Iterable<Attachment>) {
      const name = safeAttachmentName(attachment)
      try {
        results.push({ id: attachment.id, name, path: await this.downloadAttachment(attachment) })
      } catch (err) {
        results.push({
          id: attachment.id,
          name,
          error: err instanceof Error ? err.message : String(err),
        })
      }
    }

    return results
  }

  async sendTyping(chatId: string): Promise<void> {
    const channel = await this.fetchTextChannel(chatId)
    if ('sendTyping' in channel) {
      await channel.sendTyping()
    }
  }

  // Every inbound Discord message enters here, in relay and MCP mode alike.
  async receive(message: Message): Promise<void> {
    if (this.relayOwner() !== undefined) return
    try {
      await this.handleInbound(message)
    } catch (err) {
      process.stderr.write(`discord bridge: inbound handling failed: ${err}\n`)
    }
  }

  private async handleInbound(message: Message): Promise<void> {
    const gate = await this.gate(message)
    if (gate.action === 'drop') return

    if (gate.action === 'bot-limit') {
      process.stderr.write(
        `discord bridge: bot request limit (${gate.limit}) reached in ${message.channelId}\n`,
      )
      // A plain message, not a reply, with no mentions: nothing here may ping
      // the bot that was stopped, or anyone else.
      if ('send' in message.channel) {
        await message.channel
          .send({ content: botLimitNotice(gate.limit), allowedMentions: { parse: [] } })
          .then(sent => this.noteSent(sent.id))
          .catch(err => {
            process.stderr.write(`discord bridge: failed to send bot limit notice: ${err}\n`)
          })
      }
      return
    }

    if (gate.action === 'pair') {
      const lead = gate.isResend ? 'Still pending' : 'Pairing required'
      await message
        .reply(
          `${lead}. Run this on the agy host:\n\nagy-discord-mcp access pair ${gate.code}`,
        )
        .catch(err => {
          process.stderr.write(`discord bridge: failed to send pairing code: ${err}\n`)
        })
      return
    }

    if (message.channel.type === ChannelType.DM) {
      this.dmChannelUsers.set(message.channelId, message.author.id)
    }

    if ('sendTyping' in message.channel) {
      void message.channel.sendTyping().catch(() => {})
    }

    if (gate.access.ackReaction) {
      void message.react(gate.access.ackReaction).catch(() => {})
    }

    const queued = this.toQueuedMessage(message)
    await appendQueuedMessage(queued, this.paths)
    this.emit('message', queued)
  }

  private async gate(message: Message): Promise<
    | { action: 'deliver'; access: ReturnType<typeof loadAccess> }
    | { action: 'drop' }
    | { action: 'pair'; code: string; isResend: boolean }
    | { action: 'bot-limit'; limit: number }
  > {
    const access = loadAccess(this.paths)
    const senderId = message.author.id

    // Bots, webhooks and this bot's own posts never reach the rules for
    // people below: no pairing, no allowUsers, no reply-as-mention.
    if (message.author.bot || message.webhookId != null || senderId === this.client.user?.id) {
      return await this.gateBot(message, access)
    }

    if (pruneExpiredPending(access)) await saveAccess(access, this.paths)

    const isDm = message.channel.type === ChannelType.DM

    if (isDm) {
      const decision = evaluateDmPolicy(access, senderId)
      if (decision === 'drop') return { action: 'drop' }
      if (decision === 'deliver') return { action: 'deliver', access }

      for (const [code, pending] of Object.entries(access.pending)) {
        if (pending.senderId !== senderId) continue
        if ((pending.replies ?? 1) >= 2) return { action: 'drop' }
        pending.replies = (pending.replies ?? 1) + 1
        await saveAccess(access, this.paths)
        return { action: 'pair', code, isResend: true }
      }

      if (Object.keys(access.pending).length >= 3) return { action: 'drop' }

      const code = randomBytes(3).toString('hex')
      const now = Date.now()
      access.pending[code] = {
        senderId,
        chatId: message.channelId,
        username: message.author.username,
        createdAt: now,
        expiresAt: now + 60 * 60 * 1000,
        replies: 1,
      }
      await saveAccess(access, this.paths)
      return { action: 'pair', code, isResend: false }
    }

    const channelId = this.policyChannelId(message)
    if (channelGateDecision(access, channelId, senderId) === 'drop') {
      return { action: 'drop' }
    }
    // An allowed person posted in this conversation (addressed to the bot or
    // not): bots may ask again from zero.
    await resetBotTurns(message.channelId, this.paths).catch(err => {
      process.stderr.write(`discord bridge: failed to reset the bot request count: ${err}\n`)
    })
    const policy = access.channels[channelId]
    if (policy?.requireMention && !(await this.isMentioned(message, access.mentionPatterns))) {
      return { action: 'drop' }
    }

    return { action: 'deliver', access }
  }

  private async gateBot(
    message: Message,
    access: Access,
  ): Promise<
    | { action: 'deliver'; access: Access }
    | { action: 'drop' }
    | { action: 'bot-limit'; limit: number }
  > {
    const channelId = this.policyChannelId(message)
    const decision = botGateDecision(access, {
      selfId: this.client.user?.id,
      authorId: message.author.id,
      isWebhook: message.webhookId != null,
      isDm:
        message.channel.type === ChannelType.DM || message.channel.type === ChannelType.GroupDM,
      channelId,
      content: message.content,
    })
    if (decision === 'drop') return { action: 'drop' }

    // Counted per conversation: a thread has its own count. The count is
    // taken here, once, before the message is queued; nothing downstream
    // (queue, relay, MCP polling) counts again.
    const limit = access.channels[channelId]?.maxBotTurns ?? DEFAULT_MAX_BOT_TURNS
    let turn: Awaited<ReturnType<typeof takeBotTurn>>
    try {
      turn = await takeBotTurn(message.channelId, message.id, limit, this.paths)
    } catch (err) {
      // Without a stored count there is no limit, so the request is dropped.
      process.stderr.write(`discord bridge: bot request count unavailable, dropping: ${err}\n`)
      return { action: 'drop' }
    }
    if (turn === 'run') return { action: 'deliver', access }
    if (turn === 'limit-notify') return { action: 'bot-limit', limit }
    return { action: 'drop' }
  }

  // True when the message being answered is a queued request from a bot.
  private isBotRequest(messageId: string): boolean {
    try {
      return readQueue(this.paths).some(
        item => item.messageId === messageId && item.authorIsBot === true,
      )
    } catch {
      return false
    }
  }

  private async isMentioned(message: Message, patterns: string[] | undefined): Promise<boolean> {
    if (this.client.user && message.mentions.has(this.client.user, { ignoreEveryone: true })) {
      return true
    }

    const referencedMessageId = message.reference?.messageId
    if (referencedMessageId) {
      if (this.recentSentIds.has(referencedMessageId)) return true
      try {
        const referenced = await message.fetchReference()
        if (referenced.author.id === this.client.user?.id) return true
      } catch {}
    }

    const content = message.content.slice(0, MENTION_PATTERN_TEXT_LIMIT)
    for (const pattern of patterns ?? []) {
      if (!isSafeMentionPattern(pattern)) continue
      try {
        if (new RegExp(pattern, 'i').test(content)) return true
      } catch {}
    }

    return false
  }

  private policyChannelId(message: Message): string {
    if (message.channel.isThread()) {
      return message.channel.parentId ?? message.channelId
    }
    return message.channelId
  }

  private toQueuedMessage(message: Message): QueuedMessage {
    const attachments = [...message.attachments.values()].map(toAttachmentMeta)
    return {
      id: message.id,
      chatId: message.channelId,
      messageId: message.id,
      userId: message.author.id,
      user: message.author.username,
      content: message.content || (attachments.length > 0 ? '(attachment)' : ''),
      createdAt: message.createdAt.toISOString(),
      receivedAt: new Date().toISOString(),
      source: 'discord',
      attachments,
      status: 'pending',
      ...(message.author.bot ? { authorIsBot: true } : {}),
    }
  }

  private async fetchTextChannel(id: string): Promise<any> {
    const channel = await this.client.channels.fetch(id)
    if (!channel || !channel.isTextBased()) {
      throw new Error(`channel ${id} not found or not text-based`)
    }
    return channel
  }

  private async fetchAllowedChannel(id: string): Promise<any> {
    return (await this.fetchAllowedChannelWithAccess(id)).channel
  }

  private async fetchAllowedChannelWithAccess(
    id: string,
  ): Promise<{ channel: any; access: ReturnType<typeof loadAccess> }> {
    const channel = await this.fetchTextChannel(id)
    const access = loadAccess(this.paths)

    if (channel.type === ChannelType.DM) {
      const userId = channel.recipientId ?? channel.recipient?.id ?? this.dmChannelUsers.get(id)
      if (channelSendAllowed(access, { isDm: true, recipientUserId: userId })) {
        return { channel, access }
      }
    } else {
      const channelId = channel.isThread() ? channel.parentId ?? channel.id : channel.id
      if (channelSendAllowed(access, { isDm: false, channelId })) {
        return { channel, access }
      }
    }

    throw new Error(`channel ${id} is not allowlisted`)
  }

  private async downloadAttachment(attachment: Attachment): Promise<string> {
    if (attachment.size > MAX_ATTACHMENT_BYTES) {
      throw new Error(`attachment too large: ${Math.ceil(attachment.size / 1024 / 1024)}MB`)
    }

    const response = await fetch(attachment.url)
    if (!response.ok) {
      throw new Error(`download failed for ${attachment.id}: HTTP ${response.status}`)
    }

    const buffer = Buffer.from(await response.arrayBuffer())
    const extension = safeExtension(attachment.name ?? attachment.id)
    mkdirSync(this.paths.inboxDir, { recursive: true, mode: 0o700 })
    const path = join(this.paths.inboxDir, `${Date.now()}-${attachment.id}.${extension}`)
    writeFileSync(path, buffer, { mode: 0o600 })
    return path
  }

  private checkApprovals(): void {
    if (!this.client.isReady()) return
    if (this.relayOwner() !== undefined) return

    let files: string[]
    try {
      files = readdirSync(this.paths.approvedDir)
    } catch {
      return
    }

    for (const senderId of files) {
      if (this.approvalInFlight.has(senderId)) continue
      const file = join(this.paths.approvedDir, senderId)
      let chatId = ''
      try {
        chatId = readFileSync(file, 'utf8').trim()
      } catch {
        rmSync(file, { force: true })
        continue
      }

      if (!chatId) {
        rmSync(file, { force: true })
        continue
      }

      this.approvalInFlight.add(senderId)
      this.fetchTextChannel(chatId)
        .then(channel => {
          if ('send' in channel) return channel.send('Paired. Send a message to agy.')
          return undefined
        })
        .then(() => {
          this.approvalFailures.delete(senderId)
          rmSync(file, { force: true })
        })
        .catch(err => {
          const failures = (this.approvalFailures.get(senderId) ?? 0) + 1
          this.approvalFailures.set(senderId, failures)
          if (failures >= APPROVAL_CONFIRM_MAX_ATTEMPTS) {
            process.stderr.write(
              `discord bridge: giving up on pairing confirmation for ${senderId} after ${failures} attempts: ${err}\n`,
            )
            this.approvalFailures.delete(senderId)
            rmSync(file, { force: true })
            return
          }
          process.stderr.write(
            `discord bridge: failed to confirm pairing for ${senderId} (${failures}/${APPROVAL_CONFIRM_MAX_ATTEMPTS}): ${err}\n`,
          )
        })
        .finally(() => this.approvalInFlight.delete(senderId))
    }
  }

  private assertSendable(file: string): void {
    let realFile = ''
    let realState = ''
    try {
      realFile = realpathSync(file)
      realState = realpathSync(this.paths.stateDir)
    } catch {
      return
    }

    const inbox = join(realState, 'inbox')
    if (realFile.startsWith(realState + sep) && !realFile.startsWith(inbox + sep)) {
      throw new Error(`refusing to send bridge state file: ${file}`)
    }

    const roots = this.attachmentRoots()
    if (!roots.some(root => isPathInsideOrEqual(realFile, root))) {
      throw new Error(
        `refusing to send file outside allowed attachment roots: ${file}. Set AGY_DISCORD_ATTACHMENT_ROOTS to opt in.`,
      )
    }
  }

  private attachmentRoots(): string[] {
    return attachmentRootCandidates(this.paths.inboxDir).flatMap(root => {
      try {
        return [realpathSync(root)]
      } catch {
        if (!this.warnedAttachmentRoots.has(root)) {
          this.warnedAttachmentRoots.add(root)
          process.stderr.write(`discord bridge: skipping unresolved attachment root: ${root}\n`)
        }
        return []
      }
    })
  }

  private noteSent(messageId: string): void {
    this.recentSentIds.add(messageId)
    if (this.recentSentIds.size <= RECENT_SENT_CAP) return
    const first = this.recentSentIds.values().next().value
    if (first) this.recentSentIds.delete(first)
  }
}

function toAttachmentMeta(attachment: Attachment): AttachmentMeta {
  return {
    id: attachment.id,
    name: safeAttachmentName(attachment),
    contentType: attachment.contentType ?? undefined,
    size: attachment.size,
    url: attachment.url,
  }
}

function safeAttachmentName(attachment: Attachment): string {
  return (attachment.name ?? attachment.id).replace(/[\[\]\r\n;]/g, '_')
}

function safeExtension(name: string): string {
  const raw = name.includes('.') ? name.slice(name.lastIndexOf('.') + 1) : 'bin'
  return raw.replace(/[^A-Za-z0-9]/g, '') || 'bin'
}

// Candidate attachment roots before symlink resolution. agy's image
// output directory is always appended so generated images stay attachable
// regardless of AGY_DISCORD_ATTACHMENT_ROOTS.
export function attachmentRootCandidates(
  inboxDir: string,
  env: NodeJS.ProcessEnv = process.env,
): string[] {
  const configured = env.AGY_DISCORD_ATTACHMENT_ROOTS
  const base = configured?.trim()
    ? [...configured.split(delimiter), inboxDir]
    : [process.cwd(), env.AGY_WORKDIR, inboxDir]

  return [...base, generatedImagesDir(env)].filter(
    (root): root is string => Boolean(root?.trim()),
  )
}

export function isPathInsideOrEqual(path: string, root: string): boolean {
  const normalizedPath = normalizeForCompare(path)
  const normalizedRoot = normalizeForCompare(root)
  return (
    normalizedPath === normalizedRoot ||
    normalizedPath.startsWith(
      normalizedRoot.endsWith(sep) ? normalizedRoot : `${normalizedRoot}${sep}`,
    )
  )
}

function normalizeForCompare(path: string): string {
  return process.platform === 'win32' ? path.toLowerCase() : path
}

export function isSafeMentionPattern(pattern: string): boolean {
  if (pattern.length > MENTION_PATTERN_MAX_LENGTH) return false
  const quantifiedGroup = String.raw`(?:[+*]|\{\d*,?\d*\})`
  const unsafePatterns = [
    new RegExp(String.raw`\([^)]*[+*][^)]*\)\s*${quantifiedGroup}`),
    new RegExp(String.raw`\([^)]*\|[^)]*\)\s*${quantifiedGroup}`),
    new RegExp(String.raw`\([^)]*\.[*+][^)]*\)\s*${quantifiedGroup}`),
  ]
  return !unsafePatterns.some(unsafe => unsafe.test(pattern))
}

// Pure DM access decision. No side effects and no pairing-code issuance.
// 'deliver': sender is allowlisted. 'drop': rejected. 'pairing': unknown sender
// under the pairing policy — the caller is responsible for issuing/refreshing a
// pairing code. dmPolicy=disabled intentionally drops all DMs.
export function evaluateDmPolicy(
  access: Pick<Access, 'dmPolicy' | 'allowUsers'>,
  senderId: string,
): 'drop' | 'deliver' | 'pairing' {
  if (access.dmPolicy === 'disabled') return 'drop'
  if (access.allowUsers.includes(senderId)) return 'deliver'
  if (access.dmPolicy === 'allowlist') return 'drop'
  return 'pairing'
}

// Pure inbound guild-channel access decision. 'pass' means the channel is
// allowlisted and the sender is in its user allowlist; the caller still applies
// the mention requirement separately. A channel with an empty allowUsers list
// admits nobody (fail closed), so a hand-edit cannot open it to everyone.
export function channelGateDecision(
  access: Pick<Access, 'channels'>,
  channelId: string,
  senderId: string,
): 'drop' | 'pass' {
  const policy = access.channels[channelId]
  if (!policy) return 'drop'
  if (!policy.allowUsers.includes(senderId)) return 'drop'
  return 'pass'
}

// Pure inbound decision for a message whose author is a bot (or a webhook, or
// this bot itself). 'pass' means the channel lists that bot in allowBots and
// the text addresses this bot by an explicit mention; the caller still applies
// the per-conversation request limit. allowUsers is never consulted, so a bot
// ID placed there by mistake admits nothing, and requireMention=false does not
// lift the mention requirement.
export function botGateDecision(
  access: Pick<Access, 'channels'>,
  input: {
    selfId: string | undefined
    authorId: string
    isWebhook: boolean
    isDm: boolean
    channelId: string
    content: string
  },
): 'drop' | 'pass' {
  if (!input.selfId || input.authorId === input.selfId) return 'drop'
  if (input.isWebhook || input.isDm) return 'drop'
  const policy = access.channels[input.channelId]
  if (!policy?.allowBots?.includes(input.authorId)) return 'drop'
  if (!hasExplicitMention(input.content, input.selfId)) return 'drop'
  // Bots get no relay commands, and a command must not run as a prompt either.
  if (isControlCommandText(input.content)) return 'drop'
  return 'pass'
}

// The mention written out in the message text: <@ID> or <@!ID>. The ping
// Discord adds to a reply, role mentions, @everyone and mentionPatterns are
// not in the text in this form and do not count.
export function hasExplicitMention(content: string, selfId: string): boolean {
  return content.includes(`<@${selfId}>`) || content.includes(`<@!${selfId}>`)
}

// Pure MCP write-path allowlist check, mirroring fetchAllowedChannelWithAccess.
// This is the boundary that stops agy from sending to non-allowlisted channels.
export function channelSendAllowed(
  access: Pick<Access, 'allowUsers' | 'channels'>,
  descriptor:
    | { isDm: true; recipientUserId: string | undefined }
    | { isDm: false; channelId: string },
): boolean {
  if (descriptor.isDm) {
    return Boolean(
      descriptor.recipientUserId && access.allowUsers.includes(descriptor.recipientUserId),
    )
  }
  return Boolean(access.channels[descriptor.channelId])
}
