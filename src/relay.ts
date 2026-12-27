import {
  FileExchange,
  fileExchangeOptionsFromEnv,
  rejectedInboundNotice,
  rejectedOutboundNotice,
  type LoadedOutbound,
  type OutboundListing,
  type ReceivedAttachments,
  type RejectKind,
} from './attachments.js'
import {
  controlHelpText,
  formatDuration,
  isControlCommandText,
  parseControlCommand,
  type ControlCommand,
} from './control.js'
import { DiscordBridge } from './discord.js'
import {
  HttpAgyRunner,
  RunnerError,
  runnerOptionsFromEnv,
  type RunFailureKind,
  type RunOptions,
} from './runner-client.js'
import { assertNoLegacyEnvFile, loadBotToken } from './secret.js'
import { installShutdownHandlers } from './shutdown.js'
import {
  acquireProcessLock,
  assertStartableAccess,
  getStatePaths,
  loadAccess,
  markAllPendingHandled,
  markMessageHandled,
  markMessagesHandled,
} from './state.js'
import type { QueuedMessage, StatePaths } from './types.js'

const LABEL = 'agy-discord relay'
const RUNNER_NAME = 'agy'
const QUEUED_REACTION = '⏳'
const TYPING_INTERVAL_MS = 9000
const SHUTDOWN_GRACE_MS = 2500
const INBOX_PRUNE_INTERVAL_MS = 6 * 60 * 60 * 1000
const FILES_ONLY_TEXT = '（ファイルを添付しました）'

// Abort reasons. A shutdown leaves the message pending; the next start retires
// it without running it. A user !stop marks it handled right away.
const ABORT_SHUTDOWN = 'shutdown'
const ABORT_STOP = 'stop'

export type RelayBridge = Pick<
  DiscordBridge,
  'sendMessage' | 'sendTyping' | 'react' | 'unreact'
>

export type RelayRunner = {
  runForMessage(
    message: QueuedMessage,
    options?: RunOptions,
  ): Promise<{
    text: string
    deniedCount?: number
    status?: string
    requestId?: string
    files?: OutboundListing[]
    filesRejected?: RejectKind[]
  }>
  forgetThread(chatId: string): Promise<void>
  currentThread(chatId: string): string | undefined
}

// The bridge's side of the file exchange. Absent: the relay is text only.
export type RelayFiles = {
  receive(message: QueuedMessage, signal?: AbortSignal): Promise<ReceivedAttachments>
  loadOutbound(requestId: string, listed: OutboundListing[]): Promise<LoadedOutbound>
}

export type RelayOptions = {
  resumeByChannel: boolean
}

// The only texts a failed run can put into Discord. They never include agy's
// stdout/stderr or the underlying error message, only the failure kind.
const FAILURE_TEXT: Partial<Record<FailureKind, string>> = {
  unreachable: 'agy の実行役に接続できませんでした。',
  timeout: 'agy の実行が時間内に終わりませんでした。',
  agy_timeout: 'agy の実行が時間内に終わりませんでした。',
  busy: '実行役が別の依頼を処理中です。少し待ってから送り直してください。',
}
const DEFAULT_FAILURE_TEXT = 'agy の実行に失敗しました。'

type FailureKind = RunFailureKind | 'internal'

export function failureKind(err: unknown): FailureKind {
  return err instanceof RunnerError ? err.kind : 'internal'
}

export function failureReply(kind: FailureKind): string {
  return `${FAILURE_TEXT[kind] ?? DEFAULT_FAILURE_TEXT}（種類: ${kind}）`
}

export function deniedNotice(count: number): string {
  return `（許可されていない操作が ${count} 件あり、実行されませんでした）`
}

type ActiveRun = {
  message: QueuedMessage
  controller: AbortController
  startedAt: number
  done: Promise<void>
}

type ChannelState = {
  waiting: QueuedMessage[]
  active?: ActiveRun
  // Set synchronously before the drain loop starts and cleared synchronously
  // when it exits, so an enqueue can never observe a finished-but-flagged loop.
  draining: boolean
  idle?: Promise<void>
  resetRequested: boolean
  // Messages we put the queued reaction on, so it can be taken off again.
  reacted: Set<string>
}

// Owns the per-channel run queues. Runs within one channel are serial; control
// commands (!status/!stop/!new/!help) bypass the queue and answer immediately.
export class RelayController {
  private readonly channels = new Map<string, ChannelState>()
  private readonly controlTasks = new Set<Promise<void>>()
  private stopping = false
  private readonly now: () => number
  private readonly log: (line: string) => void
  private readonly files: RelayFiles | undefined

  constructor(
    private readonly bridge: RelayBridge,
    private readonly runner: RelayRunner,
    private readonly paths: StatePaths,
    private readonly options: RelayOptions,
    hooks: { now?: () => number; log?: (line: string) => void; files?: RelayFiles } = {},
  ) {
    this.files = hooks.files
    this.now = hooks.now ?? Date.now
    this.log = hooks.log ?? (line => process.stderr.write(`${LABEL}: ${line}\n`))
  }

  // Entry point for live inbound messages.
  handle(message: QueuedMessage): void {
    // Bots never get control commands. The bridge already drops such a
    // message; if one arrives anyway it is closed out, not run as a prompt.
    if (message.authorIsBot && isControlCommandText(message.content)) {
      this.log(`ignored a control command from a bot message=${message.messageId}`)
      const task = markMessageHandled(message.id, this.paths).then(
        () => {},
        () => {},
      )
      this.controlTasks.add(task)
      void task.finally(() => this.controlTasks.delete(task))
      return
    }
    const command = message.authorIsBot ? undefined : parseControlCommand(message.content)
    if (command) {
      const task = this.runControl(command, message).catch(err => {
        this.log(`control command failed: ${errorLabel(err)}`)
      })
      this.controlTasks.add(task)
      void task.finally(() => this.controlTasks.delete(task))
      return
    }
    this.enqueue(message, true)
  }

  // Messages left pending by a previous process are never run again: a
  // restart must not re-execute a request nobody is watching any more.
  async discardPending(): Promise<number> {
    const discarded = await markAllPendingHandled(this.paths)
    if (discarded > 0) {
      this.log(`retired ${discarded} pending message(s) from a previous run without executing them`)
    }
    return discarded
  }

  // Cancel in-flight runs and wait briefly for them to settle. Unstarted and
  // cancelled messages stay pending and are retired by the next start.
  async shutdown(graceMs = SHUTDOWN_GRACE_MS): Promise<void> {
    this.stopping = true
    const running: Promise<void>[] = []
    for (const channel of this.channels.values()) {
      channel.waiting.length = 0
      if (channel.active) {
        channel.active.controller.abort(ABORT_SHUTDOWN)
        running.push(channel.active.done)
      }
    }
    if (running.length === 0) return
    let timer: NodeJS.Timeout | undefined
    await Promise.race([
      Promise.allSettled(running),
      new Promise<void>(resolve => {
        timer = setTimeout(resolve, graceMs)
      }),
    ])
    if (timer) clearTimeout(timer)
  }

  // Resolves once the channel has no queued or running work and no control
  // command is still replying (for tests).
  async whenIdle(chatId: string): Promise<void> {
    const channel = this.channels.get(chatId)
    while (channel?.draining || this.controlTasks.size > 0) {
      await Promise.all([channel?.idle, ...this.controlTasks])
    }
  }

  private channel(chatId: string): ChannelState {
    let state = this.channels.get(chatId)
    if (!state) {
      state = { waiting: [], draining: false, resetRequested: false, reacted: new Set() }
      this.channels.set(chatId, state)
    }
    return state
  }

  private enqueue(message: QueuedMessage, live: boolean): void {
    if (this.stopping) return
    const channel = this.channel(message.chatId)
    const busy = channel.active !== undefined || channel.waiting.length > 0
    channel.waiting.push(message)

    // Tell the user a message is queued behind a running task, not lost.
    if (busy && live) {
      channel.reacted.add(message.id)
      void this.bridge
        .react(message.chatId, message.messageId, QUEUED_REACTION)
        .catch(() => channel.reacted.delete(message.id))
    }

    if (!channel.draining) {
      channel.draining = true
      channel.idle = this.drain(channel)
    }
  }

  private async drain(channel: ChannelState): Promise<void> {
    try {
      while (!this.stopping) {
        const next = channel.waiting.shift()
        if (!next) break
        await this.process(channel, next)
      }
    } finally {
      channel.draining = false
    }
  }

  private async process(channel: ChannelState, message: QueuedMessage): Promise<void> {
    const controller = new AbortController()
    let markDone = (): void => {}
    const done = new Promise<void>(resolve => {
      markDone = resolve
    })
    channel.active = { message, controller, startedAt: this.now(), done }
    this.clearQueuedReaction(channel, message)

    const typing = setInterval(() => {
      void this.bridge.sendTyping(message.chatId).catch(() => {})
    }, TYPING_INTERVAL_MS)
    typing.unref()

    try {
      void this.bridge.sendTyping(message.chatId).catch(() => {})
      const received = await this.receiveAttachments(message, controller.signal)
      const result = await this.runner.runForMessage(message, {
        signal: controller.signal,
        attachments: received.files,
      })
      const denied = result.deniedCount ?? 0
      const outbound = await this.loadOutbound(result)
      const fileCounts = [received.files.length, outbound.files.length, outbound.rejected.length]
      this.log(
        `run finished message=${message.messageId} status=${result.status ?? 'unknown'} denied=${denied}` +
          (fileCounts.some(count => count > 0)
            ? ` files_in=${fileCounts[0]} files_out=${fileCounts[1]} files_refused=${fileCounts[2]}`
            : ''),
      )
      const notices = [
        denied > 0 ? deniedNotice(denied) : '',
        outbound.rejected.length > 0 ? rejectedOutboundNotice(outbound.rejected) : '',
      ]
      const text = [result.text, ...notices].filter(Boolean).join('\n\n')
      try {
        await this.bridge.sendMessage({
          chatId: message.chatId,
          text: text || FILES_ONLY_TEXT,
          replyTo: message.messageId,
          ...(outbound.files.length > 0 ? { attachments: outbound.files } : {}),
        })
      } catch (err) {
        if (outbound.files.length === 0) throw err
        // Most likely the bot lacks Attach Files. The text still goes out.
        this.log(`could not attach files message=${message.messageId}; sending text only`)
        const failed = outbound.files.map((): RejectKind => 'send_failed')
        await this.bridge.sendMessage({
          chatId: message.chatId,
          text: [result.text, notices[0], rejectedOutboundNotice([...outbound.rejected, ...failed])]
            .filter(Boolean)
            .join('\n\n'),
          replyTo: message.messageId,
        })
      }
      await markMessageHandled(message.id, this.paths)
    } catch (err) {
      const reason = controller.signal.aborted ? controller.signal.reason : undefined
      // Shutdown: leave it pending; the next start retires it unexecuted.
      if (reason === ABORT_SHUTDOWN) return
      // !stop already told the user; just close the message out.
      if (reason !== ABORT_STOP) {
        // Log and report the kind only: never the error text or any output.
        const kind = failureKind(err)
        this.log(`run failed message=${message.messageId} kind=${kind}`)
        await this.bridge
          .sendMessage({
            chatId: message.chatId,
            text: failureReply(kind),
            replyTo: message.messageId,
          })
          .catch(() => {
            this.log(`could not report failure message=${message.messageId}`)
          })
      }
      await markMessageHandled(message.id, this.paths)
    } finally {
      clearInterval(typing)
      channel.active = undefined
      markDone()
      // A !new that arrived mid-run: the run just re-saved its thread, so
      // forget it again now that it has finished.
      if (channel.resetRequested) {
        channel.resetRequested = false
        await this.runner.forgetThread(message.chatId).catch(err => {
          this.log(`failed to reset conversation: ${errorLabel(err)}`)
        })
      }
    }
  }

  // Download what the message carries. Files that cannot be taken are named
  // to the user by kind only, and the run goes ahead with the rest.
  private async receiveAttachments(
    message: QueuedMessage,
    signal: AbortSignal,
  ): Promise<ReceivedAttachments> {
    if (message.attachments.length === 0) return { files: [], rejected: [] }
    const received: ReceivedAttachments = this.files
      ? await this.files.receive(message, signal)
      : { files: [], rejected: message.attachments.map(() => 'unavailable') }
    if (received.rejected.length > 0) {
      this.log(
        `attachments refused message=${message.messageId} kinds=${[...new Set(received.rejected)].join(',')}`,
      )
      await this.bridge
        .sendMessage({
          chatId: message.chatId,
          text: rejectedInboundNotice(received.rejected),
          replyTo: message.messageId,
        })
        .catch(() => {
          this.log(`could not report refused attachments message=${message.messageId}`)
        })
    }
    return received
  }

  private async loadOutbound(result: {
    requestId?: string
    files?: OutboundListing[]
    filesRejected?: RejectKind[]
  }): Promise<LoadedOutbound> {
    const refused = result.filesRejected ?? []
    const listed = result.files ?? []
    if (!this.files || !result.requestId || listed.length === 0) {
      return { files: [], rejected: [...refused, ...listed.map((): RejectKind => 'unavailable')] }
    }
    try {
      const loaded = await this.files.loadOutbound(result.requestId, listed)
      return { files: loaded.files, rejected: [...refused, ...loaded.rejected] }
    } catch {
      return { files: [], rejected: [...refused, ...listed.map((): RejectKind => 'missing')] }
    }
  }

  private async runControl(command: ControlCommand, message: QueuedMessage): Promise<void> {
    const channel = this.channel(message.chatId)
    let reply: string

    switch (command) {
      case 'status':
        reply = this.describeStatus(channel, message.chatId)
        break
      case 'stop': {
        // Drop the queue and abort synchronously, before any await, so a run
        // that starts meanwhile cannot be the one that gets cancelled.
        const dropped = channel.waiting.splice(0)
        const active = channel.active
        active?.controller.abort(ABORT_STOP)
        for (const item of dropped) this.clearQueuedReaction(channel, item)
        await markMessagesHandled(
          dropped.map(item => item.id),
          this.paths,
        )
        const droppedText =
          dropped.length > 0 ? ` and dropped ${dropped.length} queued message(s)` : ''
        if (active) {
          reply = `Stopped the running ${RUNNER_NAME} task${droppedText}.`
        } else {
          reply =
            dropped.length > 0
              ? `Nothing was running; dropped ${dropped.length} queued message(s).`
              : 'Nothing is running.'
        }
        break
      }
      case 'new':
        if (!this.options.resumeByChannel) {
          reply = `Conversation resume is off, so every message already starts a fresh ${RUNNER_NAME} conversation.`
          break
        }
        // Flag before awaiting: the active run re-saves its thread when it
        // finishes, so it must be forgotten again afterwards.
        if (channel.active) channel.resetRequested = true
        await this.runner.forgetThread(message.chatId)
        if (channel.resetRequested) {
          reply = 'OK — the current task will finish, then the next message starts a fresh conversation.'
        } else {
          reply = 'OK — the next message starts a fresh conversation.'
        }
        break
      case 'help':
        reply = controlHelpText(RUNNER_NAME)
        break
    }

    try {
      await this.bridge.sendMessage({
        chatId: message.chatId,
        text: reply,
        replyTo: message.messageId,
      })
    } finally {
      await markMessageHandled(message.id, this.paths)
    }
  }

  private describeStatus(channel: ChannelState, chatId: string): string {
    const lines: string[] = []
    if (channel.active) {
      lines.push(
        `Running for ${formatDuration(this.now() - channel.active.startedAt)}: "${preview(
          channel.active.message.content,
        )}"`,
      )
    } else {
      lines.push('Idle — nothing is running.')
    }
    lines.push(`Queued: ${channel.waiting.length}`)

    if (this.options.resumeByChannel) {
      const thread = this.runner.currentThread(chatId)
      lines.push(
        thread
          ? `Conversation: resuming \`${thread}\` (send \`!new\` to start fresh)`
          : 'Conversation: the next message starts a fresh one',
      )
    } else {
      lines.push('Conversation: resume off — each message starts fresh')
    }
    return lines.join('\n')
  }

  private clearQueuedReaction(channel: ChannelState, message: QueuedMessage): void {
    if (!channel.reacted.delete(message.id)) return
    void this.bridge
      .unreact(message.chatId, message.messageId, QUEUED_REACTION)
      .catch(() => {})
  }
}

export async function runRelay(): Promise<void> {
  const paths = getStatePaths()
  assertNoLegacyEnvFile(paths)
  assertStartableAccess(loadAccess(paths))
  const token = loadBotToken()

  const lock = acquireProcessLock(paths.botPidFile, LABEL)
  const bridge = new DiscordBridge(token, paths)
  const fileOptions = fileExchangeOptionsFromEnv()
  const files = new FileExchange(fileOptions)
  const runnerOptions = {
    ...runnerOptionsFromEnv(),
    outbound: files.outboundEnabled,
    // Lets a resumed conversation reach the attachments of its recent messages.
    inboxDir: fileOptions.inboxDir,
  }
  const runner = new HttpAgyRunner(runnerOptions, paths)
  const relay = new RelayController(
    bridge,
    runner,
    paths,
    { resumeByChannel: runnerOptions.resumeByChannel },
    { files },
  )

  await relay.discardPending()
  // Downloaded attachments are kept for 7 days, then removed.
  const prune = (): void => {
    void files
      .pruneInbox()
      .then(removed => {
        if (removed > 0) process.stderr.write(`${LABEL}: removed ${removed} old inbox folder(s)\n`)
      })
      .catch(() => {})
  }
  prune()
  setInterval(prune, INBOX_PRUNE_INTERVAL_MS).unref()
  bridge.on('message', message => relay.handle(message as QueuedMessage))

  installShutdownHandlers({
    label: LABEL,
    stop: async () => {
      try {
        await relay.shutdown()
        await bridge.stop()
      } finally {
        lock.release()
      }
    },
  })
  try {
    await bridge.start()
    process.stderr.write(`${LABEL}: ready\n`)
  } catch (err) {
    lock.release()
    throw err
  }
}

function preview(value: string, limit = 80): string {
  const oneLine = value.replace(/\s+/g, ' ').trim()
  return oneLine.length > limit ? `${oneLine.slice(0, limit)}…` : oneLine
}

// Error class name only, for logs: messages can carry user or tool text.
function errorLabel(err: unknown): string {
  return err instanceof Error ? err.name : typeof err
}
