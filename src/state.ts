import {
  existsSync,
  mkdirSync,
  readdirSync,
  readFileSync,
  renameSync,
  rmSync,
  promises as fsPromises,
  statSync,
  writeFileSync,
} from 'node:fs'
import { randomUUID } from 'node:crypto'
import { homedir } from 'node:os'
import { dirname, join } from 'node:path'
import {
  INBOX_MAX_AGE_MS,
  MAX_EARLIER_MESSAGES,
  MAX_FILES,
  SAFE_DIR_NAME,
  SAFE_FILE_NAME,
} from './attachments.js'
import type {
  Access,
  BotTurnMap,
  GroupPolicy,
  QueuedMessage,
  RecentAttachmentEntry,
  RecentAttachmentMap,
  StatePaths,
  ThreadMap,
} from './types.js'

export const DEFAULT_MAX_BOT_TURNS = 3
const MAX_BOT_TURNS_CEILING = 100
const BOT_TURN_CONVERSATIONS_CAP = 1000
const RECENT_ATTACHMENT_CHATS_CAP = 1000

// With no argument the paths come from the environment, where the access file
// and pid file can be placed outside the state directory (a read-only config
// mount and a tmpfs in the container setup). An explicit stateDir ignores those
// overrides.
export function getStatePaths(stateDir?: string, env: NodeJS.ProcessEnv = process.env): StatePaths {
  if (stateDir === undefined) {
    const paths = getStatePaths(defaultStateDir())
    const accessFile = env.AGY_DISCORD_ACCESS_FILE?.trim()
    const botPidFile = env.AGY_DISCORD_PID_FILE?.trim()
    return {
      ...paths,
      ...(accessFile ? { accessFile } : {}),
      ...(botPidFile ? { botPidFile } : {}),
    }
  }
  return {
    stateDir,
    // Legacy token file. Never read or written; its presence blocks startup.
    envFile: join(stateDir, '.env'),
    accessFile: join(stateDir, 'access.json'),
    approvedDir: join(stateDir, 'approved'),
    botPidFile: join(stateDir, 'bot.pid'),
    inboxDir: join(stateDir, 'inbox'),
    queueFile: join(stateDir, 'queue.json'),
    threadsFile: join(stateDir, 'threads.json'),
    botTurnsFile: join(stateDir, 'bot-turns.json'),
    recentAttachmentsFile: join(stateDir, 'recent-attachments.json'),
  }
}

export function defaultStateDir(): string {
  return (
    process.env.AGY_DISCORD_STATE_DIR ??
    process.env.DISCORD_STATE_DIR ??
    join(homedir(), '.agy', 'discord')
  )
}

export function ensureStateDir(paths = getStatePaths()): void {
  mkdirSync(paths.stateDir, { recursive: true, mode: 0o700 })
}

export function defaultAccess(): Access {
  return {
    dmPolicy: 'disabled',
    allowUsers: [],
    channels: {},
    pending: {},
    chunkMode: 'newline',
    replyToMode: 'first',
  }
}

export function loadAccess(paths = getStatePaths()): Access {
  const parsed = readJson<Partial<Access>>(paths.accessFile, undefined)
  if (!parsed) return defaultAccess()

  return {
    dmPolicy: normalizeDmPolicy(parsed.dmPolicy),
    allowUsers: parsed.allowUsers ?? [],
    channels: normalizeChannels(parsed.channels),
    pending: parsed.pending ?? {},
    mentionPatterns: parsed.mentionPatterns,
    ackReaction: parsed.ackReaction,
    replyToMode: parsed.replyToMode ?? 'first',
    textChunkLimit: parsed.textChunkLimit,
    chunkMode: parsed.chunkMode ?? 'newline',
  }
}

// Anything but a known policy (missing, misspelled) means DMs stay off.
function normalizeDmPolicy(value: unknown): Access['dmPolicy'] {
  return value === 'pairing' || value === 'allowlist' ? value : 'disabled'
}

// Startup check for access.json. A channel with no allowUsers would accept
// anyone who can post in it; the inbound gate already drops such channels, and
// refusing to start makes the misconfiguration visible instead of leaving a
// silently dead channel. Placeholder (non-numeric) IDs are refused too.
export function assertStartableAccess(access: Pick<Access, 'channels'>): void {
  assertSnowflakes(access)
  const open = Object.entries(access.channels)
    .filter(([, policy]) => policy.allowUsers.length === 0)
    .map(([channelId]) => channelId)
  if (open.length > 0) {
    throw new Error(
      `Refusing to start: channel(s) ${open.join(', ')} in access.json have an empty allowUsers list. ` +
        'List the Discord user IDs allowed to use each channel.',
    )
  }
}

const SNOWFLAKE = /^\d{5,25}$/

function assertSnowflakes(access: Pick<Access, 'channels'>): void {
  for (const [channelId, policy] of Object.entries(access.channels)) {
    const bad = [channelId, ...policy.allowUsers, ...(policy.allowBots ?? [])].filter(
      id => !SNOWFLAKE.test(id),
    )
    if (bad.length > 0) {
      throw new Error(
        `Refusing to start: access.json has an entry that is not a numeric Discord ID (${bad
          .map(id => JSON.stringify(id.slice(0, 40)))
          .join(', ')}). Replace the placeholder with the real ID.`,
      )
    }
  }
}

// access.json may be hand-edited; a channel entry missing fields must not
// crash the inbound gate. Missing requireMention defaults to the safe value.
function normalizeChannels(
  channels: Record<string, Partial<GroupPolicy> | null> | undefined,
): Record<string, GroupPolicy> {
  const normalized: Record<string, GroupPolicy> = {}
  for (const [channelId, policy] of Object.entries(channels ?? {})) {
    if (!policy || typeof policy !== 'object') continue
    normalized[channelId] = {
      requireMention: policy.requireMention ?? true,
      allowUsers: stringList(policy.allowUsers),
      // Only carried when present, so files without them load as before.
      ...(policy.allowBots !== undefined ? { allowBots: stringList(policy.allowBots) } : {}),
      ...(policy.maxBotTurns !== undefined
        ? { maxBotTurns: normalizeMaxBotTurns(policy.maxBotTurns) }
        : {}),
    }
  }
  return normalized
}

function stringList(value: unknown): string[] {
  return Array.isArray(value)
    ? value.filter((item): item is string => typeof item === 'string')
    : []
}

// Anything but a whole number from 1 to the ceiling falls back to the default
// rather than switching the limit off.
function normalizeMaxBotTurns(value: unknown): number {
  return typeof value === 'number' &&
    Number.isInteger(value) &&
    value >= 1 &&
    value <= MAX_BOT_TURNS_CEILING
    ? value
    : DEFAULT_MAX_BOT_TURNS
}

export async function saveAccess(access: Access, paths = getStatePaths()): Promise<void> {
  await writeJsonAtomic(paths.accessFile, access)
}

export function pruneExpiredPending(access: Access, now = Date.now()): boolean {
  let changed = false
  for (const [code, pending] of Object.entries(access.pending)) {
    if (pending.expiresAt <= now) {
      delete access.pending[code]
      changed = true
    }
  }
  return changed
}

export async function approvePendingCode(
  code: string,
  paths = getStatePaths(),
): Promise<PendingEntryApproval> {
  const access = loadAccess(paths)
  const pending = access.pending[code]
  if (!pending) {
    throw new Error(`No pending pairing code: ${code}`)
  }
  if (pending.expiresAt <= Date.now()) {
    delete access.pending[code]
    await saveAccess(access, paths)
    throw new Error(`Pairing code expired: ${code}`)
  }

  if (!access.allowUsers.includes(pending.senderId)) {
    access.allowUsers.push(pending.senderId)
  }
  delete access.pending[code]
  await saveAccess(access, paths)

  mkdirSync(paths.approvedDir, { recursive: true, mode: 0o700 })
  writeFileSync(join(paths.approvedDir, pending.senderId), pending.chatId, { mode: 0o600 })

  return { senderId: pending.senderId, chatId: pending.chatId, username: pending.username }
}

export type PendingEntryApproval = {
  senderId: string
  chatId: string
  username?: string
}

// Queue updates are read-modify-write. Serialize them per file within this
// process, or two concurrent updates (an inbound append while another channel
// marks its message handled) can silently drop one of the writes.
const fileLocks = new Map<string, Promise<unknown>>()

function withFileLock<T>(path: string, fn: () => Promise<T>): Promise<T> {
  const previous = fileLocks.get(path) ?? Promise.resolve()
  const run = previous.then(fn, fn)
  const tail = run.catch(() => {})
  fileLocks.set(path, tail)
  void tail.then(() => {
    if (fileLocks.get(path) === tail) fileLocks.delete(path)
  })
  return run
}

export async function appendQueuedMessage(
  message: QueuedMessage,
  paths = getStatePaths(),
): Promise<void> {
  await withFileLock(paths.queueFile, async () => {
    const queue = readQueue(paths)
    if (!queue.some(item => item.id === message.id)) {
      queue.push(message)
      await writeJsonAtomic(paths.queueFile, queue.slice(-500))
    }
  })
}

export function readQueue(paths = getStatePaths()): QueuedMessage[] {
  return readJson<QueuedMessage[]>(paths.queueFile, [])
}

export function listPendingMessages(limit = 20, paths = getStatePaths()): QueuedMessage[] {
  return readQueue(paths)
    .filter(message => message.status === 'pending')
    .slice(0, Math.max(1, Math.min(limit, 100)))
}

export async function markMessageHandled(id: string, paths = getStatePaths()): Promise<boolean> {
  return (await markMessagesHandled([id], paths)) > 0
}

// Mark several queued messages handled with a single queue rewrite. Returns
// how many entries changed status.
export async function markMessagesHandled(
  ids: string[],
  paths = getStatePaths(),
): Promise<number> {
  if (ids.length === 0) return 0
  const wanted = new Set(ids)
  return await withFileLock(paths.queueFile, async () => {
    const queue = readQueue(paths)
    let changed = 0
    for (const item of queue) {
      if (wanted.has(item.id) && item.status !== 'handled') {
        item.status = 'handled'
        changed += 1
      }
    }
    if (changed > 0) await writeJsonAtomic(paths.queueFile, queue)
    return changed
  })
}

// Mark every pending message handled without running it. Returns the count.
export async function markAllPendingHandled(paths = getStatePaths()): Promise<number> {
  return await withFileLock(paths.queueFile, async () => {
    const queue = readQueue(paths)
    let changed = 0
    for (const item of queue) {
      if (item.status === 'pending') {
        item.status = 'handled'
        changed += 1
      }
    }
    if (changed > 0) await writeJsonAtomic(paths.queueFile, queue)
    return changed
  })
}

// Remove regular files in `dir` (non-recursive) older than maxAgeMs. Used to
// keep the attachment inbox from growing without bound. Returns the count.
export function pruneOldFiles(dir: string, maxAgeMs: number, now = Date.now()): number {
  let names: string[]
  try {
    names = readdirSync(dir)
  } catch {
    return 0
  }
  let removed = 0
  for (const name of names) {
    const path = join(dir, name)
    try {
      const stat = statSync(path)
      if (!stat.isFile() || now - stat.mtimeMs <= maxAgeMs) continue
      rmSync(path, { force: true })
      removed += 1
    } catch {
      // vanished or unreadable; skip
    }
  }
  return removed
}

export function loadThreads(paths = getStatePaths()): ThreadMap {
  return readJson<ThreadMap>(paths.threadsFile, {})
}

export async function saveThread(
  chatId: string,
  threadId: string,
  paths = getStatePaths(),
): Promise<void> {
  await withFileLock(paths.threadsFile, async () => {
    const threads = loadThreads(paths)
    threads[chatId] = threadId
    await writeJsonAtomic(paths.threadsFile, threads)
  })
}

export async function removeThread(chatId: string, paths = getStatePaths()): Promise<void> {
  await withFileLock(paths.threadsFile, async () => {
    const threads = loadThreads(paths)
    if (!(chatId in threads)) return
    delete threads[chatId]
    await writeJsonAtomic(paths.threadsFile, threads)
  })
}

// The attachments earlier messages of this chat gave to one agy conversation,
// oldest first. Empty unless the chat's record is about exactly that
// conversation. Every value is checked again on the way out: the names must
// be ones the bridge makes, whatever the file on disk says.
export function loadRecentAttachments(
  chatId: string,
  conversationId: string,
  paths = getStatePaths(),
  now = Date.now(),
): RecentAttachmentEntry[] {
  const record = readRecentAttachments(paths)[chatId]
  if (!record || record.conversationId !== conversationId) return []
  return cleanRecentEntries(record.entries, now)
}

// Called after a run that ended in `conversationId`. The chat's record is
// kept only when it is about that conversation, or about the one this run
// resumed (`resumed`) and so continued; otherwise it starts empty. `entry`,
// the attachments accepted for this run's message, is then added.
export async function recordRecentAttachments(
  chatId: string,
  run: { resumed?: string; conversationId: string; entry?: RecentAttachmentEntry },
  paths = getStatePaths(),
  now = Date.now(),
): Promise<void> {
  await withFileLock(paths.recentAttachmentsFile, async () => {
    const map = readRecentAttachments(paths)
    const record = map[chatId]
    if (!record && !run.entry) return
    const same =
      record !== undefined &&
      (record.conversationId === run.conversationId ||
        (run.resumed !== undefined && record.conversationId === run.resumed))
    const entries = [
      ...(same ? cleanRecentEntries(record.entries, now) : []).filter(
        item => item.dir !== run.entry?.dir,
      ),
      ...(run.entry ? [run.entry] : []),
    ]
    const kept = cleanRecentEntries(entries, now).slice(-MAX_EARLIER_MESSAGES)
    if (kept.length > 0) map[chatId] = { conversationId: run.conversationId, entries: kept }
    else delete map[chatId]
    await writeJsonAtomic(paths.recentAttachmentsFile, pruneRecentAttachments(map))
  })
}

export async function forgetRecentAttachments(
  chatId: string,
  paths = getStatePaths(),
): Promise<void> {
  await withFileLock(paths.recentAttachmentsFile, async () => {
    const map = readRecentAttachments(paths)
    if (!(chatId in map)) return
    delete map[chatId]
    await writeJsonAtomic(paths.recentAttachmentsFile, map)
  })
}

function readRecentAttachments(paths: StatePaths): RecentAttachmentMap {
  const parsed = readJson<unknown>(paths.recentAttachmentsFile, {})
  if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) return {}
  // No inherited keys: a chat id is looked up by name.
  const map: RecentAttachmentMap = Object.create(null)
  for (const [chatId, value] of Object.entries(parsed)) {
    const record = value as { conversationId?: unknown; entries?: unknown } | null
    if (!record || typeof record.conversationId !== 'string') continue
    if (!Array.isArray(record.entries)) continue
    map[chatId] = {
      conversationId: record.conversationId,
      entries: record.entries as RecentAttachmentEntry[],
    }
  }
  return map
}

// Well-formed entries that are not past the inbox's 7 days, oldest first.
function cleanRecentEntries(entries: unknown[], now: number): RecentAttachmentEntry[] {
  const out: RecentAttachmentEntry[] = []
  for (const item of entries) {
    const entry = item as Partial<RecentAttachmentEntry> | null
    if (!entry || typeof entry !== 'object') continue
    if (typeof entry.messageId !== 'string' || typeof entry.userId !== 'string') continue
    if (typeof entry.dir !== 'string' || !SAFE_DIR_NAME.test(entry.dir)) continue
    if (typeof entry.at !== 'number' || !Number.isFinite(entry.at)) continue
    if (entry.at < now - INBOX_MAX_AGE_MS) continue
    const files = stringList(entry.files).filter(name => SAFE_FILE_NAME.test(name))
    if (files.length === 0 || files.length > MAX_FILES) continue
    out.push({
      messageId: entry.messageId,
      userId: entry.userId,
      dir: entry.dir,
      files: [...new Set(files)],
      at: entry.at,
    })
  }
  return out.sort((a, b) => a.at - b.at)
}

// Keep the file bounded: the chats that got attachments most recently stay.
function pruneRecentAttachments(map: RecentAttachmentMap): RecentAttachmentMap {
  const chats = Object.entries(map)
  if (chats.length <= RECENT_ATTACHMENT_CHATS_CAP) return map
  const latest = (record: RecentAttachmentMap[string]): number =>
    Math.max(0, ...record.entries.map(entry => (typeof entry?.at === 'number' ? entry.at : 0)))
  chats.sort(([, a], [, b]) => latest(b) - latest(a))
  return Object.fromEntries(chats.slice(0, RECENT_ATTACHMENT_CHATS_CAP))
}

export function loadBotTurns(paths = getStatePaths()): BotTurnMap {
  const parsed = readJson<BotTurnMap>(paths.botTurnsFile, {})
  return parsed && typeof parsed === 'object' && !Array.isArray(parsed) ? parsed : {}
}

// 'run': the request is within the limit and has been counted.
// 'limit-notify': over the limit, and this is the first refusal of the streak.
// 'limit': over the limit, already notified. 'duplicate': this message id was
// counted before (a redelivery); it must not run a second time.
export type BotTurnDecision = 'run' | 'limit-notify' | 'limit' | 'duplicate'

// Count one bot request against its conversation. Check and write happen
// under the file lock, so requests arriving together cannot pass the limit,
// and the count is on disk before the request is queued, so a restart keeps it.
export async function takeBotTurn(
  conversationId: string,
  messageId: string,
  limit: number,
  paths = getStatePaths(),
  now = Date.now(),
): Promise<BotTurnDecision> {
  return await withFileLock(paths.botTurnsFile, async () => {
    const turns = loadBotTurns(paths)
    const current = turns[conversationId]
    const entry = {
      messageIds: stringList(current?.messageIds),
      notified: current?.notified === true,
      updatedAt: now,
    }
    if (entry.messageIds.includes(messageId)) return 'duplicate'

    let decision: BotTurnDecision
    if (entry.messageIds.length < limit) {
      entry.messageIds.push(messageId)
      decision = 'run'
    } else if (!entry.notified) {
      entry.notified = true
      decision = 'limit-notify'
    } else {
      return 'limit'
    }

    turns[conversationId] = entry
    await writeJsonAtomic(paths.botTurnsFile, pruneBotTurns(turns))
    return decision
  })
}

// A person posted in the conversation: bots may ask again from zero.
export async function resetBotTurns(
  conversationId: string,
  paths = getStatePaths(),
): Promise<boolean> {
  return await withFileLock(paths.botTurnsFile, async () => {
    const turns = loadBotTurns(paths)
    if (!(conversationId in turns)) return false
    delete turns[conversationId]
    await writeJsonAtomic(paths.botTurnsFile, turns)
    return true
  })
}

// Keep the file bounded. Conversations that reached their limit are kept
// first, so pruning cannot reopen one that was stopped.
function pruneBotTurns(turns: BotTurnMap): BotTurnMap {
  const entries = Object.entries(turns)
  if (entries.length <= BOT_TURN_CONVERSATIONS_CAP) return turns
  entries.sort(
    ([, a], [, b]) => Number(b.notified) - Number(a.notified) || b.updatedAt - a.updatedAt,
  )
  return Object.fromEntries(entries.slice(0, BOT_TURN_CONVERSATIONS_CAP))
}

export function clearStateFile(path: string): void {
  if (existsSync(path)) rmSync(path, { force: true })
}

export type ProcessLock = {
  path: string
  pid: number
  release: () => void
}

export function acquireProcessLock(
  path: string,
  label: string,
  pid = process.pid,
): ProcessLock {
  mkdirSync(dirname(path), { recursive: true, mode: 0o700 })

  for (let attempt = 0; attempt < 2; attempt += 1) {
    try {
      writeFileSync(path, `${pid}\n`, { flag: 'wx', mode: 0o600 })
      return buildProcessLock(path, pid)
    } catch (err) {
      const code = (err as NodeJS.ErrnoException).code
      if (code !== 'EEXIST') throw err

      const owner = readPidFile(path)
      if (owner && isProcessAlive(owner)) {
        throw new Error(`${label} is already running with pid ${owner}`)
      }

      rmSync(path, { force: true })
    }
  }

  throw new Error(`${label} lock could not be acquired at ${path}`)
}

// The pid of a live process (other than `selfPid`) holding the lock file, if
// any. MCP mode uses this to tell whether a relay is serving the same bot.
export function liveLockOwner(path: string, selfPid = process.pid): number | undefined {
  const owner = readPidFile(path)
  if (!owner || owner === selfPid) return undefined
  return isProcessAlive(owner) ? owner : undefined
}

function readJson<T>(path: string, fallback: T): T
function readJson<T>(path: string, fallback: T | undefined): T | undefined
function readJson<T>(path: string, fallback: T | undefined): T | undefined {
  let raw: string
  try {
    raw = readFileWithRetry(path)
  } catch (err) {
    const code = (err as NodeJS.ErrnoException).code
    if (code === 'ENOENT') return fallback
    throw err
  }

  try {
    return JSON.parse(raw) as T
  } catch {
    try {
      renameSync(path, `${path}.corrupt-${Date.now()}`)
    } catch {}
    return fallback
  }
}

async function writeJsonAtomic(path: string, value: unknown): Promise<void> {
  mkdirSync(dirname(path), { recursive: true, mode: 0o700 })
  const tmp = `${path}.${process.pid}.${Date.now()}.${randomUUID()}.tmp`
  await fsPromises.writeFile(tmp, `${JSON.stringify(value, null, 2)}\n`, { mode: 0o600 })
  try {
    await renameWithRetry(tmp, path)
  } catch (err) {
    await fsPromises.rm(tmp, { force: true })
    throw err
  }
}

async function renameWithRetry(from: string, to: string): Promise<void> {
  const delays = [0, 25, 75, 150]
  let lastError: unknown

  for (const delay of delays) {
    if (delay > 0) await delayMs(delay)
    try {
      await fsPromises.rename(from, to)
      return
    } catch (err) {
      const code = (err as NodeJS.ErrnoException).code
      if (code !== 'EPERM' && code !== 'EBUSY') throw err
      lastError = err
    }
  }

  throw lastError
}

function readFileWithRetry(path: string): string {
  let lastError: unknown
  for (let attempt = 0; attempt < 3; attempt += 1) {
    try {
      return readFileSync(path, 'utf8')
    } catch (err) {
      const code = (err as NodeJS.ErrnoException).code
      if (code !== 'EPERM' && code !== 'EBUSY') throw err
      lastError = err
    }
  }
  throw lastError
}

function buildProcessLock(path: string, pid: number): ProcessLock {
  let released = false
  return {
    path,
    pid,
    release: () => {
      if (released) return
      released = true
      try {
        if (readPidFile(path) === pid) rmSync(path, { force: true })
      } catch {}
    },
  }
}

function readPidFile(path: string): number | undefined {
  let raw = ''
  try {
    raw = readFileSync(path, 'utf8')
  } catch {
    return undefined
  }

  const match = /^\s*(\d+)\s*$/.exec(raw)
  if (!match) return undefined
  const pid = Number.parseInt(match[1], 10)
  return Number.isSafeInteger(pid) && pid > 0 ? pid : undefined
}

function isProcessAlive(pid: number): boolean {
  try {
    process.kill(pid, 0)
    return true
  } catch (err) {
    return (err as NodeJS.ErrnoException).code === 'EPERM'
  }
}

async function delayMs(ms: number): Promise<void> {
  await new Promise(resolve => setTimeout(resolve, ms))
}
