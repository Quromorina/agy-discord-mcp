import { optional, parseBoolean, parsePositiveInt } from './env.js'
import { buildDiscordPrompt } from './prompt.js'
import { loadThreads, removeThread, saveThread } from './state.js'
import type { QueuedMessage, StatePaths } from './types.js'

// Every way a run can fail, as seen from the bridge. Only these names are ever
// logged or shown; the runner's stdout/stderr never crosses into the bridge.
export const RUN_FAILURE_KINDS = [
  'cancelled',
  'unreachable',
  'timeout',
  'busy',
  'bad_request',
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
}

export type RunResult = {
  text: string
  conversationId?: string
  status?: string
  deniedCount: number
}

export type HttpAgyRunnerOptions = {
  runnerUrl: string
  timeoutMs: number
  resumeByChannel: boolean
}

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
    const body = JSON.stringify({
      prompt: buildDiscordPrompt(message),
      ...(previous ? { conversation_id: previous } : {}),
    })

    const timeout = AbortSignal.timeout(this.options.timeoutMs + HTTP_GRACE_MS)
    let status: number
    let raw: string
    try {
      const response = await this.fetchImpl(this.options.runnerUrl, {
        method: 'POST',
        headers: { 'content-type': 'application/json' },
        body,
        redirect: 'error',
        signal: signal ? AbortSignal.any([signal, timeout]) : timeout,
      })
      status = response.status
      raw = await response.text()
    } catch {
      if (signal?.aborted) throw new RunnerError('cancelled')
      if (timeout.aborted) throw new RunnerError('timeout')
      throw new RunnerError('unreachable')
    }

    const payload = parseObject(raw)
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
    }

    const deniedCount = Array.isArray(result.denied_actions) ? result.denied_actions.length : 0
    const response = typeof result.response === 'string' ? result.response.trim() : ''
    if (!response && deniedCount === 0) throw new RunnerError('empty_response')

    return {
      text: response,
      conversationId: conversationId ?? previous,
      status: statusLabel(result.status),
      deniedCount,
    }
  }

  async forgetThread(chatId: string): Promise<void> {
    await removeThread(chatId, this.paths)
  }

  // The conversation this channel resumes, when AGY_RESUME_BY_CHANNEL is on.
  currentThread(chatId: string): string | undefined {
    if (!this.options.resumeByChannel) return undefined
    const saved = loadThreads(this.paths)[chatId]
    return typeof saved === 'string' && CONVERSATION_ID.test(saved) ? saved : undefined
  }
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

// agy's status is logged, so keep it to a short identifier.
function statusLabel(value: unknown): string | undefined {
  if (typeof value !== 'string') return undefined
  const label = value.replace(/[^A-Za-z0-9_-]/g, '').slice(0, 32)
  return label || undefined
}
