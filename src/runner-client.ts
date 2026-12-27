import { randomBytes } from 'node:crypto'
import { promises as fs } from 'node:fs'
import { join, sep } from 'node:path'
import {
  INBOX_MAX_AGE_MS,
  isRejectKind,
  MAX_EARLIER_FILES,
  MAX_EARLIER_MESSAGES,
  MAX_FILES,
  SAFE_DIR_NAME,
  SAFE_FILE_NAME,
  type OutboundListing,
  type ReceivedFile,
  type RejectKind,
} from './attachments.js'
import { optional, parseBoolean, parsePositiveInt } from './env.js'
import { buildDiscordPrompt } from './prompt.js'
import {
  forgetRecentAttachments,
  loadRecentAttachments,
  loadThreads,
  recordRecentAttachments,
  removeThread,
  saveThread,
} from './state.js'
import type { QueuedMessage, RecentAttachmentEntry, StatePaths } from './types.js'

// Every way a run can fail, as seen from the bridge. Only these names are ever
// logged or shown; the runner's stdout/stderr never crosses into the bridge.
export const RUN_FAILURE_KINDS = [
  'cancelled',
  'unreachable',
  'timeout',
  'busy',
  'bad_request',
  'bad_attachment',
  'agy_exit',
  'agy_timeout',
  'bad_output',
  'spawn_failed',
  'mcp_configured',
  'settings_invalid',
  'runner_error',
  'bad_response',
  'empty_response',
] as const

export type RunFailureKind = (typeof RUN_FAILURE_KINDS)[number]

export class RunnerError extends Error {
  constructor(readonly kind: RunFailureKind) {
    super(kind)
    this.name = 'RunnerError'
  }
}

export type RunOptions = {
  // Aborting drops the HTTP request; the runner kills agy when it notices.
  signal?: AbortSignal
  // Attachments the bridge already downloaded into the shared inbox.
  attachments?: ReceivedFile[]
}

export type RunResult = {
  text: string
  conversationId?: string
  status?: string
  deniedCount: number
  // Set when sending files back is on: names the runner's outbox folder.
  requestId?: string
  // Files the runner accepted from agy's outbox, and why it refused others.
  files: OutboundListing[]
  filesRejected: RejectKind[]
}

export type HttpAgyRunnerOptions = {
  runnerUrl: string
  timeoutMs: number
  resumeByChannel: boolean
  // Ask the runner to collect files from "outbox/<request id>/" after a run.
  outbound?: boolean
  // The shared inbox, as both containers see it. With it and resumeByChannel,
  // a run that resumes a conversation is also given the attachments of that
  // conversation's recent messages. Unset: only the current message's.
  inboxDir?: string
  now?: () => number
}

// A folder this close to its 7 days is left out, so that it cannot be removed
// while the run that was told about it is still going.
const EARLIER_EXPIRY_MARGIN_MS = 60 * 60 * 1000

export const DEFAULT_RUNNER_URL = 'http://agy-runner:8765/run'
// The runner enforces the real run budget; this only bounds a hung connection.
const HTTP_GRACE_MS = 30_000
const MAX_RESPONSE_CHARS = 1_000_000
const CONVERSATION_ID = /^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$/

export function runnerOptionsFromEnv(env: NodeJS.ProcessEnv = process.env): HttpAgyRunnerOptions {
  return {
    runnerUrl: validateRunnerUrl(optional(env.AGY_RUNNER_URL) ?? DEFAULT_RUNNER_URL),
    timeoutMs: parsePositiveInt(env.AGY_TIMEOUT_MS, 10 * 60 * 1000),
    resumeByChannel: parseBoolean(env.AGY_RESUME_BY_CHANNEL, false),
  }
}

export function validateRunnerUrl(value: string): string {
  let url: URL
  try {
    url = new URL(value)
  } catch {
    throw new Error('AGY_RUNNER_URL is not a valid URL')
  }
  if (url.protocol !== 'http:' && url.protocol !== 'https:') {
    throw new Error('AGY_RUNNER_URL must be an http(s) URL')
  }
  if (url.username || url.password) {
    throw new Error('AGY_RUNNER_URL must not contain credentials')
  }
  return url.toString()
}

// Sends one prompt per message to the agy-runner container and returns agy's
// reply. The bridge itself never starts agy and passes no MCP configuration.
export class HttpAgyRunner {
  constructor(
    private readonly options: HttpAgyRunnerOptions,
    private readonly paths: StatePaths,
    private readonly fetchImpl: typeof fetch = fetch,
  ) {}

  async runForMessage(message: QueuedMessage, runOptions: RunOptions = {}): Promise<RunResult> {
    const signal = runOptions.signal
    if (signal?.aborted) throw new RunnerError('cancelled')

    const previous = this.currentThread(message.chatId)
    const requestId = this.options.outbound ? randomBytes(8).toString('hex') : undefined
    const attachmentPaths = (runOptions.attachments ?? []).map(file => file.path)
    // Only a run that resumes a conversation has earlier messages.
    const earlierPaths = previous ? await this.earlierAttachmentPaths(message, previous) : []
    const bodyWith = (earlier: string[]): string =>
      JSON.stringify({
        prompt: buildDiscordPrompt(message, undefined, {
          attachmentPaths,
          earlierAttachmentPaths: earlier,
          outboxDir: requestId ? `outbox/${requestId}` : undefined,
        }),
        ...(previous ? { conversation_id: previous } : {}),
        ...(requestId ? { request_id: requestId } : {}),
        ...(attachmentPaths.length > 0 ? { attachments: attachmentPaths } : {}),
        ...(earlier.length > 0 ? { earlier_attachments: earlier } : {}),
      })

    let { status, payload } = await this.post(bodyWith(earlierPaths), signal)
    // A runner from before "earlier_attachments" refuses the unknown field as
    // bad_request, before it starts anything. Ask again the way it knows: the
    // run goes ahead as it always did, without the earlier files.
    if (earlierPaths.length > 0 && status === 400 && payload?.error === 'bad_request') {
      ;({ status, payload } = await this.post(bodyWith([]), signal))
    }
    if (status !== 200 || payload?.ok !== true) {
      throw new RunnerError(runnerFailureKind(payload?.error))
    }

    const result = asObject(payload.result)
    if (!result) throw new RunnerError('bad_response')

    const conversationId =
      typeof result.conversation_id === 'string' && CONVERSATION_ID.test(result.conversation_id)
        ? result.conversation_id
        : undefined
    if (this.options.resumeByChannel && conversationId) {
      await saveThread(message.chatId, conversationId, this.paths)
      await this.rememberAttachments(message, previous, conversationId, attachmentPaths)
    }

    const deniedCount = Array.isArray(result.denied_actions) ? result.denied_actions.length : 0
    const response = typeof result.response === 'string' ? result.response.trim() : ''
    const files = requestId ? outboundListing(result.files) : []
    const filesRejected = requestId ? rejectKinds(result.files_rejected) : []
    if (!response && deniedCount === 0 && files.length === 0) {
      throw new RunnerError('empty_response')
    }

    return {
      text: response,
      conversationId: conversationId ?? previous,
      status: statusLabel(result.status),
      deniedCount,
      requestId,
      files,
      filesRejected,
    }
  }

  async forgetThread(chatId: string): Promise<void> {
    await removeThread(chatId, this.paths)
    // A fresh conversation starts without the old one's attachments.
    await forgetRecentAttachments(chatId, this.paths)
  }

  private async post(
    body: string,
    signal: AbortSignal | undefined,
  ): Promise<{ status: number; payload: Record<string, unknown> | undefined }> {
    const timeout = AbortSignal.timeout(this.options.timeoutMs + HTTP_GRACE_MS)
    try {
      const response = await this.fetchImpl(this.options.runnerUrl, {
        method: 'POST',
        headers: { 'content-type': 'application/json' },
        body,
        redirect: 'error',
        signal: signal ? AbortSignal.any([signal, timeout]) : timeout,
      })
      return { status: response.status, payload: parseObject(await response.text()) }
    } catch {
      if (signal?.aborted) throw new RunnerError('cancelled')
      if (timeout.aborted) throw new RunnerError('timeout')
      throw new RunnerError('unreachable')
    }
  }

  // Paths of the files earlier messages of this chat gave to the conversation
  // being resumed, newest message first: at most MAX_EARLIER_MESSAGES messages
  // and MAX_EARLIER_FILES files, whole messages only. What is no longer in the
  // inbox is left out without a word. A bot's request is given only what the
  // same bot account sent before, never a person's files.
  private async earlierAttachmentPaths(
    message: QueuedMessage,
    conversationId: string,
  ): Promise<string[]> {
    const inboxDir = this.options.inboxDir
    if (!inboxDir) return []
    const now = (this.options.now ?? Date.now)()
    const oldest = now - INBOX_MAX_AGE_MS + EARLIER_EXPIRY_MARGIN_MS
    const entries = loadRecentAttachments(message.chatId, conversationId, this.paths, now)
      .filter(entry => entry.messageId !== message.messageId && entry.dir !== inboxDirName(message))
      .filter(entry => !message.authorIsBot || entry.userId === message.userId)
      .reverse()
      .slice(0, MAX_EARLIER_MESSAGES)

    const paths: string[] = []
    for (const entry of entries) {
      const dir = join(inboxDir, entry.dir)
      const found: string[] = []
      try {
        const info = await fs.lstat(dir)
        if (!info.isDirectory() || info.mtimeMs < oldest) continue
        for (const name of entry.files) {
          const path = join(dir, name)
          if ((await fs.lstat(path).catch(() => undefined))?.isFile()) found.push(path)
        }
      } catch {
        continue
      }
      if (found.length === 0) continue
      if (paths.length + found.length > MAX_EARLIER_FILES) break
      paths.push(...found)
    }
    return paths
  }

  // After a run: note which conversation this chat's attachments belong to,
  // and add the ones accepted for this message. A failure here must not turn
  // a finished run into an error; the files are then simply not offered later.
  private async rememberAttachments(
    message: QueuedMessage,
    resumed: string | undefined,
    conversationId: string,
    attachmentPaths: string[],
  ): Promise<void> {
    const inboxDir = this.options.inboxDir
    if (!inboxDir) return
    try {
      await recordRecentAttachments(
        message.chatId,
        { resumed, conversationId, entry: this.recentEntry(message, inboxDir, attachmentPaths) },
        this.paths,
        (this.options.now ?? Date.now)(),
      )
    } catch {
      // Nothing to report: no path or name goes to the log.
    }
  }

  private recentEntry(
    message: QueuedMessage,
    inboxDir: string,
    attachmentPaths: string[],
  ): RecentAttachmentEntry | undefined {
    const dir = inboxDirName(message)
    if (!SAFE_DIR_NAME.test(dir)) return undefined
    const prefix = join(inboxDir, dir) + sep
    const files = attachmentPaths
      .filter(path => path.startsWith(prefix))
      .map(path => path.slice(prefix.length))
      .filter(name => SAFE_FILE_NAME.test(name))
      .slice(0, MAX_FILES)
    if (files.length === 0) return undefined
    return {
      messageId: message.messageId,
      userId: message.userId,
      dir,
      files,
      at: (this.options.now ?? Date.now)(),
    }
  }

  // The conversation this channel resumes, when AGY_RESUME_BY_CHANNEL is on.
  currentThread(chatId: string): string | undefined {
    if (!this.options.resumeByChannel) return undefined
    const saved = loadThreads(this.paths)[chatId]
    return typeof saved === 'string' && CONVERSATION_ID.test(saved) ? saved : undefined
  }
}

// The inbox folder name FileExchange.receive gives a message.
function inboxDirName(message: QueuedMessage): string {
  return message.messageId.replace(/[^0-9A-Za-z_-]/g, '')
}

function parseObject(raw: string): Record<string, unknown> | undefined {
  if (raw.length > MAX_RESPONSE_CHARS) return undefined
  try {
    return asObject(JSON.parse(raw))
  } catch {
    return undefined
  }
}

function asObject(value: unknown): Record<string, unknown> | undefined {
  return value !== null && typeof value === 'object' && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : undefined
}

// Map the runner's error field onto the fixed set; anything else (including a
// body that is not ours at all) collapses to a generic kind.
function runnerFailureKind(value: unknown): RunFailureKind {
  if (value === undefined) return 'bad_response'
  const reported: readonly RunFailureKind[] = [
    'busy',
    'bad_request',
    'bad_attachment',
    'agy_exit',
    'agy_timeout',
    'bad_output',
    'spawn_failed',
    'mcp_configured',
    'settings_invalid',
    'cancelled',
  ]
  return reported.find(kind => kind === value) ?? 'runner_error'
}

// What the runner says it collected. Shape-checked here; the files themselves
// are checked again when they are read.
function outboundListing(value: unknown): OutboundListing[] {
  if (!Array.isArray(value)) return []
  const out: OutboundListing[] = []
  for (const item of value.slice(0, MAX_FILES)) {
    const entry = asObject(item)
    if (!entry || typeof entry.name !== 'string' || !SAFE_FILE_NAME.test(entry.name)) continue
    const size = typeof entry.size === 'number' && Number.isFinite(entry.size) ? entry.size : 0
    out.push({ name: entry.name, size })
  }
  return out
}

function rejectKinds(value: unknown): RejectKind[] {
  if (!Array.isArray(value)) return []
  return value.slice(0, 50).filter(isRejectKind)
}

// agy's status is logged, so keep it to a short identifier.
function statusLabel(value: unknown): string | undefined {
  if (typeof value !== 'string') return undefined
  const label = value.replace(/[^A-Za-z0-9_-]/g, '').slice(0, 32)
  return label || undefined
}
