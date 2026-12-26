import { existsSync, mkdtempSync, rmSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { ChannelType, type Message } from 'discord.js'
import { afterEach, beforeEach, describe, expect, it } from 'vitest'
import {
  botGateDecision,
  botLimitNotice,
  DiscordBridge,
  hasExplicitMention,
} from '../src/discord.js'
import { getStatePaths, loadBotTurns, readQueue } from '../src/state.js'
import type { QueuedMessage, StatePaths } from '../src/types.js'

// Made-up IDs.
const SELF = '900000000000000001'
const CHANNEL = '100000000000000001'
const THREAD = '100000000000000002'
const HUMAN = '200000000000000001'
const BOT_A = '300000000000000001'
const BOT_B = '300000000000000002'
const STRANGER_BOT = '300000000000000009'
const MENTION = `<@${SELF}>`

describe('botGateDecision', () => {
  const access = {
    channels: {
      [CHANNEL]: { requireMention: false, allowUsers: [HUMAN, STRANGER_BOT], allowBots: [BOT_A] },
    },
  }
  const input = {
    selfId: SELF,
    authorId: BOT_A,
    isWebhook: false,
    isDm: false,
    channelId: CHANNEL,
    content: `${MENTION} please summarize`,
  }

  it('passes an allowlisted bot that mentions this bot explicitly', () => {
    expect(botGateDecision(access, input)).toBe('pass')
    expect(botGateDecision(access, { ...input, content: `hi <@!${SELF}> do it` })).toBe('pass')
  })

  it('drops a bot that is not in allowBots, even when it is in allowUsers', () => {
    expect(botGateDecision(access, { ...input, authorId: BOT_B })).toBe('drop')
    expect(botGateDecision(access, { ...input, authorId: STRANGER_BOT })).toBe('drop')
  })

  it('drops every bot when allowBots is missing or empty', () => {
    const none = { channels: { [CHANNEL]: { requireMention: true, allowUsers: [HUMAN] } } }
    const empty = {
      channels: { [CHANNEL]: { requireMention: true, allowUsers: [HUMAN], allowBots: [] } },
    }
    expect(botGateDecision(none, input)).toBe('drop')
    expect(botGateDecision(empty, input)).toBe('drop')
  })

  it('drops its own messages, webhooks, DMs and unlisted channels', () => {
    const self = { channels: { [CHANNEL]: { ...access.channels[CHANNEL], allowBots: [SELF] } } }
    expect(botGateDecision(self, { ...input, authorId: SELF })).toBe('drop')
    expect(botGateDecision(access, { ...input, selfId: undefined })).toBe('drop')
    expect(botGateDecision(access, { ...input, isWebhook: true })).toBe('drop')
    expect(botGateDecision(access, { ...input, isDm: true })).toBe('drop')
    expect(botGateDecision(access, { ...input, channelId: '100000000000000099' })).toBe('drop')
  })

  it('needs the mention in the text, also where requireMention is false', () => {
    for (const content of [
      'please summarize',
      '@everyone please summarize',
      '<@&900000000000000001> please summarize',
      `<@${BOT_B}> please summarize`,
      `<@${SELF}0> please summarize`,
      '@agy please summarize',
    ]) {
      expect(botGateDecision(access, { ...input, content })).toBe('drop')
    }
  })

  it('drops control commands however the mention is placed', () => {
    for (const content of [
      `${MENTION} !stop`,
      `!stop ${MENTION}`,
      `${MENTION} /status`,
      `${MENTION} !CANCEL`,
      `${MENTION}\n!reset`,
      `${MENTION} ！new`,
      `<@&42> ${MENTION} ! help`,
    ]) {
      expect(botGateDecision(access, { ...input, content })).toBe('drop')
    }
    expect(botGateDecision(access, { ...input, content: `${MENTION} !stop the server` })).toBe('pass')
  })
})

describe('hasExplicitMention', () => {
  it('matches only the written-out user mention of this bot', () => {
    expect(hasExplicitMention(`a <@${SELF}> b`, SELF)).toBe(true)
    expect(hasExplicitMention(`<@!${SELF}>`, SELF)).toBe(true)
    expect(hasExplicitMention(`<@&${SELF}>`, SELF)).toBe(false)
    expect(hasExplicitMention(`<#${SELF}>`, SELF)).toBe(false)
    expect(hasExplicitMention(SELF, SELF)).toBe(false)
  })
})

type FakeOptions = {
  id: string
  author?: string
  bot?: boolean
  content?: string
  webhookId?: string
  dm?: boolean
  thread?: boolean
  // Discord's own view of "this bot was pinged" (true for a reply ping).
  pinged?: boolean
  replyToSelf?: boolean
}

describe('DiscordBridge inbound, bot authors', () => {
  let dir = ''
  let paths: StatePaths
  let bridge: DiscordBridge
  let delivered: QueuedMessage[]
  let channelSends: { content: string; allowedMentions?: unknown }[]
  let pairingReplies: string[]

  function writeAccess(policy: Record<string, unknown> = {}, extra: Record<string, unknown> = {}) {
    writeFileSync(
      paths.accessFile,
      JSON.stringify({
        dmPolicy: 'pairing',
        allowUsers: [],
        channels: {
          [CHANNEL]: { requireMention: true, allowUsers: [HUMAN], allowBots: [BOT_A, BOT_B], ...policy },
        },
        pending: {},
        ...extra,
      }),
    )
  }

  function start(): DiscordBridge {
    const next = new DiscordBridge('not-a-token', paths)
    ;(next.client as unknown as { user: { id: string } }).user = { id: SELF }
    next.on('message', message => delivered.push(message as QueuedMessage))
    return next
  }

  function fake(options: FakeOptions): Message {
    const isBot = options.bot ?? true
    return {
      id: options.id,
      channelId: options.dm ? 'dm-1' : options.thread ? THREAD : CHANNEL,
      content: options.content ?? `${MENTION} do the thing`,
      author: { id: options.author ?? (isBot ? BOT_A : HUMAN), bot: isBot, username: 'sender' },
      webhookId: options.webhookId ?? null,
      channel: {
        type: options.dm
          ? ChannelType.DM
          : options.thread
            ? ChannelType.PublicThread
            : ChannelType.GuildText,
        isThread: () => options.thread === true,
        parentId: options.thread ? CHANNEL : null,
        sendTyping: async () => {},
        send: async (payload: { content: string }) => {
          channelSends.push(payload)
          return { id: `notice-${channelSends.length}` }
        },
      },
      mentions: { has: () => options.pinged ?? false },
      reference: options.replyToSelf ? { messageId: 'earlier' } : null,
      fetchReference: async () => ({ author: { id: SELF } }),
      attachments: new Map(),
      createdAt: new Date('2026-12-26T00:00:00Z'),
      react: async () => {},
      reply: async (text: string) => {
        pairingReplies.push(text)
      },
    } as unknown as Message
  }

  const ids = () => delivered.map(message => message.id)

  beforeEach(() => {
    dir = mkdtempSync(join(tmpdir(), 'agy-bots-'))
    paths = getStatePaths(dir)
    delivered = []
    channelSends = []
    pairingReplies = []
    writeAccess()
    bridge = start()
  })
  afterEach(async () => {
    await bridge.client.destroy()
    rmSync(dir, { recursive: true, force: true, maxRetries: 5, retryDelay: 50 })
  })

  it('ignores a bot that is not allowlisted', async () => {
    await bridge.receive(fake({ id: 'm1', author: STRANGER_BOT }))
    expect(delivered).toEqual([])
    expect(readQueue(paths)).toEqual([])
    expect(existsSync(paths.botTurnsFile)).toBe(false)
  })

  it('delivers an allowlisted bot that mentions this bot, marked as a bot', async () => {
    await bridge.receive(fake({ id: 'm1' }))
    expect(ids()).toEqual(['m1'])
    expect(delivered[0].authorIsBot).toBe(true)
    expect(delivered[0].userId).toBe(BOT_A)
    expect(readQueue(paths)[0].authorIsBot).toBe(true)
  })

  it('does not accept a reply ping, a reply to this bot or a mention pattern from a bot', async () => {
    writeAccess({ requireMention: false }, { mentionPatterns: ['agy'] })
    await bridge.receive(
      fake({ id: 'm1', content: 'agy, thanks, and another thing', pinged: true, replyToSelf: true }),
    )
    expect(delivered).toEqual([])
    // The same message from a person is accepted on each of those grounds.
    await bridge.receive(
      fake({ id: 'm2', bot: false, content: 'thanks, and another thing', replyToSelf: true }),
    )
    expect(ids()).toEqual(['m2'])
  })

  it('ignores webhook messages, its own messages and DMs, and never offers pairing', async () => {
    writeAccess({ allowBots: [BOT_A, SELF] })
    await bridge.receive(fake({ id: 'm1', webhookId: '400000000000000001' }))
    await bridge.receive(fake({ id: 'm2', bot: false, webhookId: '400000000000000001' }))
    await bridge.receive(fake({ id: 'm3', author: SELF }))
    await bridge.receive(fake({ id: 'm4', dm: true }))
    expect(delivered).toEqual([])
    expect(pairingReplies).toEqual([])
    // A person's DM under the same policy does get a pairing code.
    await bridge.receive(fake({ id: 'm5', bot: false, dm: true }))
    expect(pairingReplies).toHaveLength(1)
  })

  it('ignores a bot whose ID is only in allowUsers', async () => {
    writeAccess({ allowUsers: [HUMAN, BOT_A], allowBots: [] })
    await bridge.receive(fake({ id: 'm1' }))
    expect(delivered).toEqual([])
  })

  it('drops control commands from a bot without queueing or counting them', async () => {
    await bridge.receive(fake({ id: 'm1', content: `${MENTION} !stop` }))
    await bridge.receive(fake({ id: 'm2', content: `/new ${MENTION}` }))
    expect(delivered).toEqual([])
    expect(readQueue(paths)).toEqual([])
    expect(loadBotTurns(paths)).toEqual({})
  })

  it('stops at the limit, says so once without pinging, and starts again after a person posts', async () => {
    for (const id of ['m1', 'm2', 'm3']) await bridge.receive(fake({ id }))
    expect(ids()).toEqual(['m1', 'm2', 'm3'])
    expect(channelSends).toEqual([])

    // Another allowlisted bot shares the same count.
    await bridge.receive(fake({ id: 'm4', author: BOT_B }))
    await bridge.receive(fake({ id: 'm5' }))
    await bridge.receive(fake({ id: 'm6' }))
    expect(ids()).toEqual(['m1', 'm2', 'm3'])
    expect(channelSends).toEqual([
      { content: botLimitNotice(3), allowedMentions: { parse: [] } },
    ])
    expect(botLimitNotice(3)).not.toMatch(/<@|@everyone|@here/)

    // A person who is not allowed in the channel does not reset the count.
    await bridge.receive(fake({ id: 'h0', bot: false, author: '200000000000000009', content: 'hi' }))
    await bridge.receive(fake({ id: 'm7' }))
    expect(ids()).toEqual(['m1', 'm2', 'm3'])

    // An allowed person does, without addressing this bot.
    await bridge.receive(fake({ id: 'h1', bot: false, content: 'carry on' }))
    expect(ids()).toEqual(['m1', 'm2', 'm3'])
    await bridge.receive(fake({ id: 'm8' }))
    expect(ids()).toEqual(['m1', 'm2', 'm3', 'm8'])
    expect(channelSends).toHaveLength(1)
  })

  it('uses maxBotTurns from the channel policy', async () => {
    writeAccess({ maxBotTurns: 1 })
    await bridge.receive(fake({ id: 'm1' }))
    await bridge.receive(fake({ id: 'm2' }))
    expect(ids()).toEqual(['m1'])
    expect(channelSends).toEqual([
      { content: botLimitNotice(1), allowedMentions: { parse: [] } },
    ])
  })

  it('counts a thread separately from its parent channel', async () => {
    writeAccess({ maxBotTurns: 1 })
    await bridge.receive(fake({ id: 'm1' }))
    await bridge.receive(fake({ id: 't1', thread: true }))
    await bridge.receive(fake({ id: 't2', thread: true }))
    expect(ids()).toEqual(['m1', 't1'])
    // A person posting in the thread resets the thread only.
    await bridge.receive(fake({ id: 'h1', bot: false, thread: true, content: 'ok' }))
    await bridge.receive(fake({ id: 't3', thread: true }))
    await bridge.receive(fake({ id: 'm2' }))
    expect(ids()).toEqual(['m1', 't1', 't3'])
  })

  it('does not pass the limit when requests arrive together', async () => {
    await Promise.all(
      ['m1', 'm2', 'm3', 'm4', 'm5', 'm6'].map(id => bridge.receive(fake({ id }))),
    )
    expect(delivered).toHaveLength(3)
    expect(channelSends).toHaveLength(1)
  })

  it('does not count or deliver the same message twice', async () => {
    await bridge.receive(fake({ id: 'm1' }))
    await bridge.receive(fake({ id: 'm1' }))
    expect(ids()).toEqual(['m1'])
    expect(loadBotTurns(paths)[CHANNEL].messageIds).toEqual(['m1'])
  })

  it('keeps the count and the notice across a restart', async () => {
    for (const id of ['m1', 'm2']) await bridge.receive(fake({ id }))
    await bridge.client.destroy()

    bridge = start()
    await bridge.receive(fake({ id: 'm3' }))
    await bridge.receive(fake({ id: 'm4' }))
    expect(ids()).toEqual(['m1', 'm2', 'm3'])
    expect(channelSends).toHaveLength(1)
    await bridge.client.destroy()

    bridge = start()
    await bridge.receive(fake({ id: 'm5' }))
    expect(ids()).toEqual(['m1', 'm2', 'm3'])
    expect(channelSends).toHaveLength(1)
  })

  it('drops bot requests when the count cannot be stored', async () => {
    // The count file sits below a regular file, so it can never be written.
    const blocked = { ...paths, botTurnsFile: join(paths.accessFile, 'bot-turns.json') }
    const broken = new DiscordBridge('not-a-token', blocked)
    ;(broken.client as unknown as { user: { id: string } }).user = { id: SELF }
    broken.on('message', message => delivered.push(message as QueuedMessage))
    await broken.receive(fake({ id: 'm1' }))
    expect(delivered).toEqual([])
    // People are not affected.
    await broken.receive(fake({ id: 'h1', bot: false, pinged: true }))
    expect(ids()).toEqual(['h1'])
    await broken.client.destroy()
  })

  describe('without allowBots', () => {
    beforeEach(() => {
      writeFileSync(
        paths.accessFile,
        JSON.stringify({
          dmPolicy: 'disabled',
          allowUsers: [],
          channels: { [CHANNEL]: { requireMention: true, allowUsers: [HUMAN] } },
          pending: {},
        }),
      )
    })

    it('ignores every bot, mention or not', async () => {
      await bridge.receive(fake({ id: 'm1', pinged: true }))
      await bridge.receive(fake({ id: 'm2', author: BOT_B, replyToSelf: true }))
      expect(delivered).toEqual([])
    })

    it('treats people as before', async () => {
      await bridge.receive(fake({ id: 'h1', bot: false, content: 'no mention' }))
      await bridge.receive(fake({ id: 'h2', bot: false, pinged: true }))
      await bridge.receive(fake({ id: 'h3', bot: false, content: 'a reply', replyToSelf: true }))
      await bridge.receive(fake({ id: 'h4', bot: false, author: '200000000000000009', pinged: true }))
      await bridge.receive(fake({ id: 'h5', bot: false, pinged: true, content: `${MENTION} !stop` }))
      expect(ids()).toEqual(['h2', 'h3', 'h5'])
      expect(delivered.every(message => message.authorIsBot === undefined)).toBe(true)
      expect(existsSync(paths.botTurnsFile)).toBe(false)
    })
  })

  describe('replies', () => {
    let payloads: { allowedMentions?: { repliedUser?: boolean }; reply?: unknown }[]

    beforeEach(() => {
      payloads = []
      const channel = {
        id: CHANNEL,
        type: ChannelType.GuildText,
        isTextBased: () => true,
        isThread: () => false,
        send: async (payload: (typeof payloads)[number]) => {
          payloads.push(payload)
          return { id: `sent-${payloads.length}` }
        },
      }
      ;(bridge.client.channels as unknown as { fetch: unknown }).fetch = async () => channel
    })

    it('does not ping the bot it answers, and still pings a person', async () => {
      await bridge.receive(fake({ id: 'm1' }))
      await bridge.receive(fake({ id: 'h1', bot: false, pinged: true }))

      await bridge.sendMessage({ chatId: CHANNEL, text: 'to the bot', replyTo: 'm1' })
      await bridge.sendMessage({ chatId: CHANNEL, text: 'to the person', replyTo: 'h1' })
      expect(payloads.map(payload => payload.allowedMentions)).toEqual([
        { parse: [], repliedUser: false },
        { parse: [], repliedUser: true },
      ])
      expect(payloads.every(payload => payload.reply !== undefined)).toBe(true)
    })
  })
})
