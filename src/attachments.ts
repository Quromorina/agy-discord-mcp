import { constants, promises as fs } from 'node:fs'
import { join } from 'node:path'
import type { AttachmentMeta, QueuedMessage } from './types.js'

// Limits shared by both directions (Discord -> agy and agy -> Discord).
export const MAX_FILE_BYTES = 8 * 1024 * 1024
export const MAX_FILES = 5
export const MAX_OUTBOUND_TOTAL_BYTES = 8 * 1024 * 1024
export const INBOX_MAX_AGE_MS = 7 * 24 * 60 * 60 * 1000
// Attachments of earlier messages of the same conversation that a run may be
// given besides its own: from how many messages, and how many files in all.
export const MAX_EARLIER_MESSAGES = 5
export const MAX_EARLIER_FILES = 10
const DOWNLOAD_TIMEOUT_MS = 30_000

// Attachment URLs are only ever fetched from Discord's own CDN.
const CDN_HOSTS = new Set(['cdn.discordapp.com', 'media.discordapp.net'])

export type FileKind = 'image' | 'text'

const IMAGE_TYPES: Record<string, string> = {
  png: 'image/png',
  jpg: 'image/jpeg',
  jpeg: 'image/jpeg',
  gif: 'image/gif',
  webp: 'image/webp',
}
const IMAGE_CONTENT_TYPES = new Set(Object.values(IMAGE_TYPES))

const TEXT_EXTENSIONS = new Set([
  'txt',
  'md',
  'json',
  'csv',
  'tsv',
  'log',
  'py',
  'ts',
  'js',
  'yaml',
  'yml',
  'toml',
])

// Non-"text/*" content types that still mean text for the extensions above.
const TEXT_APPLICATION_TYPES = new Set([
  'application/json',
  'application/javascript',
  'application/x-javascript',
  'application/typescript',
  'application/x-typescript',
  'application/x-python',
  'application/x-python-code',
  'application/csv',
  'application/yaml',
  'application/x-yaml',
  'application/toml',
])

// Why a file was not accepted. Only these names reach Discord or the logs;
// file names, URLs and error text never do.
export const REJECT_KINDS = [
  'too_many',
  'too_large',
  'type_not_allowed',
  'content_mismatch',
  'bad_url',
  'download_failed',
  'symlink',
  'hardlink',
  'not_file',
  'bad_name',
  'missing',
  'unavailable',
  'send_failed',
] as const
export type RejectKind = (typeof REJECT_KINDS)[number]

export function isRejectKind(value: unknown): value is RejectKind {
  return REJECT_KINDS.some(kind => kind === value)
}

// A name this module produced: "NN-base.ext", nothing that needs quoting.
export const SAFE_FILE_NAME = /^[A-Za-z0-9][A-Za-z0-9_-]{0,63}\.[a-z0-9]{1,8}$/
export const SAFE_DIR_NAME = /^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$/

export function extensionOf(name: string): string {
  const dot = name.lastIndexOf('.')
  return dot <= 0 ? '' : name.slice(dot + 1).toLowerCase()
}

// Kind from the extension alone (the outbound side has no Content-Type).
export function kindFromExtension(name: string): FileKind | undefined {
  const ext = extensionOf(name)
  if (ext in IMAGE_TYPES) return 'image'
  if (TEXT_EXTENSIONS.has(ext)) return 'text'
  return undefined
}

// Inbound: the extension and the Content-Type Discord reported must name the
// same kind. Two different image formats are let through (Discord has reported
// "image/webp" for a ".png" upload whose bytes were PNG): the downloaded bytes
// then decide the format, see imageFormatOf. Text types are judged as before.
export function classifyAttachment(
  name: string,
  contentType: string | undefined,
): FileKind | undefined {
  const kind = kindFromExtension(name)
  const type = (contentType ?? '').split(';')[0]?.trim().toLowerCase() ?? ''
  if (!kind || !type) return undefined
  const ext = extensionOf(name)
  if (kind === 'image') return IMAGE_CONTENT_TYPES.has(type) ? 'image' : undefined
  if (type.startsWith('text/') || TEXT_APPLICATION_TYPES.has(type)) return 'text'
  // ".ts" is commonly labelled as an MPEG transport stream. The content check
  // below still requires it to be plain UTF-8 text.
  if (ext === 'ts' && type === 'video/mp2t') return 'text'
  return undefined
}

export type ImageFormat = 'png' | 'jpg' | 'gif' | 'webp'

// The image format the leading bytes are the signature of, if any.
export function imageFormatOf(data: Uint8Array): ImageFormat | undefined {
  const starts = (...bytes: number[]) => bytes.every((byte, i) => data[i] === byte)
  if (starts(0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a)) return 'png'
  if (starts(0xff, 0xd8, 0xff)) return 'jpg'
  if (starts(0x47, 0x49, 0x46, 0x38) && (data[4] === 0x37 || data[4] === 0x39) && data[5] === 0x61) {
    return 'gif'
  }
  if (starts(0x52, 0x49, 0x46, 0x46) && Buffer.from(data.subarray(8, 12)).toString('latin1') === 'WEBP') {
    return 'webp'
  }
  return undefined
}

// The name with the extension of the format the bytes really are. A name
// whose extension already means that format ("jpeg" for jpg) is kept.
function nameForImageFormat(name: string, format: ImageFormat): string {
  if (IMAGE_TYPES[extensionOf(name)] === IMAGE_TYPES[format]) return name
  return `${name.slice(0, name.lastIndexOf('.'))}.${format}`
}

// The bytes must look like what the extension claims.
export function contentMatches(name: string, data: Uint8Array): boolean {
  const ext = extensionOf(name)
  switch (ext) {
    case 'png':
    case 'jpg':
    case 'jpeg':
    case 'gif':
    case 'webp': {
      const format = imageFormatOf(data)
      return format !== undefined && IMAGE_TYPES[format] === IMAGE_TYPES[ext]
    }
    default:
      if (!TEXT_EXTENSIONS.has(ext)) return false
      if (data.includes(0)) return false
      try {
        new TextDecoder('utf-8', { fatal: true }).decode(data)
        return true
      } catch {
        return false
      }
  }
}

// "report (final).PNG" -> "01-report_final.png". The result always matches
// SAFE_FILE_NAME; the index keeps names unique within one message.
export function safeFileName(index: number, name: string): string {
  const ext = extensionOf(name).replace(/[^a-z0-9]/g, '').slice(0, 8) || 'bin'
  const dot = name.lastIndexOf('.')
  const base = (dot > 0 ? name.slice(0, dot) : name)
    .replace(/[^A-Za-z0-9_-]+/g, '_')
    .replace(/^_+|_+$/g, '')
    .slice(0, 40)
  return `${String(index).padStart(2, '0')}-${base || 'file'}.${ext}`
}

export function isDiscordCdnUrl(value: string | undefined): boolean {
  if (!value) return false
  let url: URL
  try {
    url = new URL(value)
  } catch {
    return false
  }
  return (
    url.protocol === 'https:' &&
    CDN_HOSTS.has(url.hostname.toLowerCase()) &&
    url.port === '' &&
    url.username === '' &&
    url.password === ''
  )
}

export type ReceivedFile = {
  // Path as both containers see it (the inbox is mounted at the same place).
  path: string
  name: string
  kind: FileKind
  size: number
}

export type ReceivedAttachments = {
  files: ReceivedFile[]
  rejected: RejectKind[]
}

export type OutboundListing = { name: string; size: number }
export type OutboundFile = { name: string; data: Buffer }
export type LoadedOutbound = { files: OutboundFile[]; rejected: RejectKind[] }

export type FileExchangeOptions = {
  // Shared with the runner, written by the bridge only. Unset: inbound off.
  inboxDir?: string
  // Shared with the runner, read by the bridge only. Unset: outbound off.
  outboxDir?: string
  fetchImpl?: typeof fetch
  now?: () => number
}

export function fileExchangeOptionsFromEnv(
  env: NodeJS.ProcessEnv = process.env,
): FileExchangeOptions {
  return {
    inboxDir: env.AGY_INBOX_DIR?.trim() || undefined,
    outboxDir: env.AGY_OUTBOX_DIR?.trim() || undefined,
  }
}

// The bridge's half of the file exchange with the runner. Inbound files are
// downloaded into <inbox>/<message id>/; outbound files are read from
// <outbox>/<request id>/, where the runner put the ones it accepted. Both
// sides check everything again: neither trusts the other's volume content.
export class FileExchange {
  private readonly fetchImpl: typeof fetch
  private readonly now: () => number

  constructor(private readonly options: FileExchangeOptions) {
    this.fetchImpl = options.fetchImpl ?? fetch
    this.now = options.now ?? Date.now
  }

  get outboundEnabled(): boolean {
    return Boolean(this.options.outboxDir)
  }

  async receive(message: QueuedMessage, signal?: AbortSignal): Promise<ReceivedAttachments> {
    const result: ReceivedAttachments = { files: [], rejected: [] }
    if (message.attachments.length === 0) return result
    const inboxDir = this.options.inboxDir
    const dirName = message.messageId.replace(/[^0-9A-Za-z_-]/g, '')
    if (!inboxDir || !SAFE_DIR_NAME.test(dirName)) {
      result.rejected = message.attachments.map(() => 'unavailable')
      return result
    }

    const dir = join(inboxDir, dirName)
    let created = false
    for (const [index, attachment] of message.attachments.entries()) {
      if (index >= MAX_FILES) {
        result.rejected.push('too_many')
        continue
      }
      const checked = precheck(attachment)
      if (typeof checked === 'string') {
        result.rejected.push(checked)
        continue
      }
      try {
        const data = await this.download(attachment.url as string, signal)
        if (typeof data === 'string') {
          result.rejected.push(data)
          continue
        }
        // An image is whatever its bytes say, and is stored under that
        // extension: the runner and agy go by the stored name.
        const format = checked.kind === 'image' ? imageFormatOf(data) : undefined
        const sourceName = format ? nameForImageFormat(attachment.name, format) : attachment.name
        if (checked.kind === 'image' ? !format : !contentMatches(attachment.name, data)) {
          result.rejected.push('content_mismatch')
          continue
        }
        if (!created) {
          // Readable by the runner (which may run under another uid), never
          // writable by it: the runner mounts this volume read-only.
          await fs.mkdir(dir, { recursive: true, mode: 0o755 })
          created = true
        }
        const name = safeFileName(index + 1, sourceName)
        const path = join(dir, name)
        // "wx": never follow or overwrite something already there.
        await fs.writeFile(path, data, { mode: 0o644, flag: 'wx' })
        result.files.push({ path, name, kind: checked.kind, size: data.length })
      } catch {
        if (signal?.aborted) throw new Error('cancelled')
        result.rejected.push('download_failed')
      }
    }
    return result
  }

  private async download(url: string, signal?: AbortSignal): Promise<Buffer | RejectKind> {
    const timeout = AbortSignal.timeout(DOWNLOAD_TIMEOUT_MS)
    const response = await this.fetchImpl(url, {
      // A redirect could leave the CDN, so it is an error.
      redirect: 'error',
      signal: signal ? AbortSignal.any([signal, timeout]) : timeout,
    })
    if (!response.ok || !response.body) return 'download_failed'
    const declared = Number(response.headers.get('content-length') ?? '0')
    if (declared > MAX_FILE_BYTES) {
      await response.body.cancel().catch(() => {})
      return 'too_large'
    }
    // The declared size is not trusted: stop reading at the limit.
    const chunks: Uint8Array[] = []
    let total = 0
    const reader = response.body.getReader()
    for (;;) {
      const { done, value } = await reader.read()
      if (done) break
      total += value.length
      if (total > MAX_FILE_BYTES) {
        await reader.cancel().catch(() => {})
        return 'too_large'
      }
      chunks.push(value)
    }
    return Buffer.concat(chunks)
  }

  // Delete message folders older than the limit. Returns how many went.
  async pruneInbox(maxAgeMs = INBOX_MAX_AGE_MS): Promise<number> {
    const inboxDir = this.options.inboxDir
    if (!inboxDir) return 0
    let names: string[]
    try {
      names = await fs.readdir(inboxDir)
    } catch {
      return 0
    }
    const cutoff = this.now() - maxAgeMs
    let removed = 0
    for (const name of names) {
      // Only folders this module could have made.
      if (!SAFE_DIR_NAME.test(name)) continue
      const path = join(inboxDir, name)
      try {
        const stat = await fs.lstat(path)
        if (!stat.isDirectory() || stat.mtimeMs >= cutoff) continue
        await fs.rm(path, { recursive: true, force: true })
        removed += 1
      } catch {
        // Skip what cannot be inspected or removed; the next pass retries.
      }
    }
    return removed
  }

  // Read the files the runner listed for one request. Each is opened without
  // following links and checked again; anything off is rejected by kind.
  async loadOutbound(requestId: string, listed: OutboundListing[]): Promise<LoadedOutbound> {
    const result: LoadedOutbound = { files: [], rejected: [] }
    if (listed.length === 0) return result
    const outboxDir = this.options.outboxDir
    if (!outboxDir || !SAFE_DIR_NAME.test(requestId)) {
      result.rejected = listed.map(() => 'unavailable')
      return result
    }
    const dir = join(outboxDir, requestId)
    try {
      if (!(await fs.lstat(dir)).isDirectory()) throw new Error('not a directory')
    } catch {
      result.rejected = listed.map(() => 'missing')
      return result
    }

    let total = 0
    const seen = new Set<string>()
    for (const entry of listed) {
      if (result.files.length >= MAX_FILES) {
        result.rejected.push('too_many')
        continue
      }
      if (!SAFE_FILE_NAME.test(entry.name) || seen.has(entry.name)) {
        result.rejected.push('bad_name')
        continue
      }
      seen.add(entry.name)
      if (!kindFromExtension(entry.name)) {
        result.rejected.push('type_not_allowed')
        continue
      }
      const loaded = await readRegularFile(join(dir, entry.name), MAX_OUTBOUND_TOTAL_BYTES - total)
      if (typeof loaded === 'string') {
        result.rejected.push(loaded)
        continue
      }
      if (!contentMatches(entry.name, loaded)) {
        result.rejected.push('content_mismatch')
        continue
      }
      total += loaded.length
      result.files.push({ name: entry.name, data: loaded })
    }
    return result
  }
}

function precheck(attachment: AttachmentMeta): { kind: FileKind } | RejectKind {
  const kind = classifyAttachment(attachment.name, attachment.contentType)
  if (!kind) return 'type_not_allowed'
  if (!Number.isFinite(attachment.size) || attachment.size > MAX_FILE_BYTES) return 'too_large'
  if (!isDiscordCdnUrl(attachment.url)) return 'bad_url'
  return { kind }
}

// Open without following a symlink, then judge the opened file itself, so the
// check and the read cannot be about two different things.
async function readRegularFile(path: string, budget: number): Promise<Buffer | RejectKind> {
  let handle: fs.FileHandle
  try {
    handle = await fs.open(path, constants.O_RDONLY | constants.O_NOFOLLOW | constants.O_NONBLOCK)
  } catch (err) {
    const code = (err as NodeJS.ErrnoException).code
    if (code === 'ELOOP' || code === 'EMLINK') return 'symlink'
    return 'missing'
  }
  try {
    const stat = await handle.stat()
    if (!stat.isFile()) return 'not_file'
    if (stat.nlink > 1) return 'hardlink'
    if (stat.size > budget) return 'too_large'
    const data = Buffer.alloc(stat.size + 1)
    let length = 0
    while (length < data.length) {
      const { bytesRead } = await handle.read(data, length, data.length - length, length)
      if (bytesRead === 0) break
      length += bytesRead
    }
    // Grew after the size check.
    if (length > stat.size) return 'too_large'
    return data.subarray(0, length)
  } finally {
    await handle.close()
  }
}

export function rejectedInboundNotice(kinds: RejectKind[]): string {
  return `添付 ${kinds.length} 件を受け取れませんでした。（種類: ${uniqueKinds(kinds)}）`
}

export function rejectedOutboundNotice(kinds: RejectKind[]): string {
  return `（添付できなかったファイルが ${kinds.length} 件あります。種類: ${uniqueKinds(kinds)}）`
}

function uniqueKinds(kinds: RejectKind[]): string {
  return [...new Set(kinds)].join(', ')
}
