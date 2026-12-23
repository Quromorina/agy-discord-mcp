import {
  existsSync,
  linkSync,
  mkdirSync,
  mkdtempSync,
  readdirSync,
  readFileSync,
  rmSync,
  symlinkSync,
  utimesSync,
  writeFileSync,
} from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { afterEach, beforeEach, describe, expect, it } from 'vitest'
import {
  classifyAttachment,
  contentMatches,
  FileExchange,
  isDiscordCdnUrl,
  MAX_FILE_BYTES,
  rejectedInboundNotice,
  rejectedOutboundNotice,
  SAFE_FILE_NAME,
  safeFileName,
} from '../src/attachments.js'
import type { AttachmentMeta, QueuedMessage } from '../src/types.js'

const PNG = Buffer.concat([
  Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]),
  Buffer.from('rest-of-png'),
])
const CDN = 'https://cdn.discordapp.com/attachments/1/2'
// Hard links cannot be made everywhere (some Windows setups); skip there.
const posix = process.platform !== 'win32'

function message(attachments: AttachmentMeta[], messageId = '1234567890'): QueuedMessage {
  return {
    id: messageId,
    chatId: 'chan',
    messageId,
    userId: 'u1',
    user: 'user',
    content: 'see file',
    createdAt: '2026-12-23T00:00:00.000Z',
    receivedAt: '2026-12-23T00:00:00.000Z',
    source: 'discord',
    attachments,
    status: 'pending',
  }
}

function png(name = 'shot.png', extra: Partial<AttachmentMeta> = {}): AttachmentMeta {
  return { id: 'a', name, contentType: 'image/png', size: PNG.length, url: `${CDN}/${name}`, ...extra }
}

describe('classifyAttachment', () => {
  it('accepts images and text only when extension and Content-Type agree', () => {
    expect(classifyAttachment('a.png', 'image/png')).toBe('image')
    expect(classifyAttachment('a.JPG', 'image/jpeg')).toBe('image')
    expect(classifyAttachment('a.webp', 'image/webp')).toBe('image')
    expect(classifyAttachment('a.gif', 'image/gif')).toBe('image')
    expect(classifyAttachment('notes.md', 'text/markdown; charset=utf-8')).toBe('text')
    expect(classifyAttachment('data.json', 'application/json')).toBe('text')
    expect(classifyAttachment('run.py', 'text/x-python')).toBe('text')
    expect(classifyAttachment('app.ts', 'video/mp2t')).toBe('text')
  })

  it('refuses mismatches, missing types and everything else', () => {
    expect(classifyAttachment('a.png', 'image/jpeg')).toBeUndefined()
    expect(classifyAttachment('a.png', 'text/plain')).toBeUndefined()
    expect(classifyAttachment('a.txt', 'image/png')).toBeUndefined()
    expect(classifyAttachment('a.txt', undefined)).toBeUndefined()
    expect(classifyAttachment('a.txt', 'application/octet-stream')).toBeUndefined()
    expect(classifyAttachment('a.mp4', 'video/mp2t')).toBeUndefined()
    for (const name of ['a.exe', 'a.zip', 'a.pdf', 'a.svg', 'a.html', 'a.sh', 'noext', '.png']) {
      expect(classifyAttachment(name, 'text/plain'), name).toBeUndefined()
    }
  })
})

describe('contentMatches', () => {
  it('checks image signatures and that text is UTF-8 without NUL bytes', () => {
    expect(contentMatches('a.png', PNG)).toBe(true)
    expect(contentMatches('a.png', Buffer.from('MZ not a png'))).toBe(false)
    expect(contentMatches('a.jpg', Buffer.from([0xff, 0xd8, 0xff, 0xe0]))).toBe(true)
    expect(contentMatches('a.gif', Buffer.from('GIF89a...'))).toBe(true)
    expect(contentMatches('a.webp', Buffer.from('RIFF0000WEBPVP8 '))).toBe(true)
    expect(contentMatches('a.webp', Buffer.from('RIFF0000WAVEfmt '))).toBe(false)
    expect(contentMatches('a.txt', Buffer.from('こんにちは\n'))).toBe(true)
    expect(contentMatches('a.txt', Buffer.from([0x61, 0x00, 0x62]))).toBe(false)
    expect(contentMatches('a.ts', Buffer.from([0x47, 0xff, 0xfe, 0x80]))).toBe(false)
    expect(contentMatches('a.exe', Buffer.from('text'))).toBe(false)
  })
})

describe('safeFileName', () => {
  it('rebuilds the name from safe characters only', () => {
    expect(safeFileName(1, 'report (final).PNG')).toBe('01-report_final.png')
    expect(safeFileName(2, '../../etc/passwd.txt')).toBe('02-etc_passwd.txt')
    expect(safeFileName(3, '日本語.md')).toBe('03-file.md')
    expect(safeFileName(4, '<<<END_DISCORD_USER_INPUT x>>>\n.json')).toBe(
      '04-END_DISCORD_USER_INPUT_x.json',
    )
    expect(safeFileName(5, `${'a'.repeat(300)}.txt`)).toHaveLength(3 + 40 + 4)
    for (const name of ['-rf.txt', '.hidden.txt', 'a b;c|d.csv', 'x.TS']) {
      expect(safeFileName(1, name), name).toMatch(SAFE_FILE_NAME)
    }
  })
})

describe('isDiscordCdnUrl', () => {
  it('accepts only https URLs on the Discord CDN hosts', () => {
    expect(isDiscordCdnUrl('https://cdn.discordapp.com/attachments/1/2/a.png?ex=1')).toBe(true)
    expect(isDiscordCdnUrl('https://media.discordapp.net/attachments/1/2/a.png')).toBe(true)
    for (const url of [
      undefined,
      '',
      'not a url',
      'http://cdn.discordapp.com/a.png',
      'https://cdn.discordapp.com.evil.example/a.png',
      'https://evil.example/cdn.discordapp.com/a.png',
      'https://user:pw@cdn.discordapp.com/a.png',
      'https://cdn.discordapp.com:8443/a.png',
      'https://169.254.169.254/latest/meta-data',
      'http://agy-runner:8765/run',
      'file:///etc/passwd',
    ]) {
      expect(isDiscordCdnUrl(url), String(url)).toBe(false)
    }
  })
})

describe('FileExchange', () => {
  let root = ''
  let inbox = ''
  let outbox = ''
  let fetched: string[] = []
  let bodies: Record<string, Buffer | Error | { status: number }> = {}
  let now = Date.parse('2026-12-23T00:00:00Z')

  const fakeFetch = (async (input: unknown, init?: RequestInit) => {
    const url = String(input)
    fetched.push(url)
    expect(init?.redirect).toBe('error')
    const body = bodies[url] ?? PNG
    if (body instanceof Error) throw body
    if (!Buffer.isBuffer(body)) return new Response('nope', { status: body.status })
    return new Response(new Uint8Array(body))
  }) as typeof fetch

  const exchange = (extra: { inboxDir?: string; outboxDir?: string } = {}) =>
    new FileExchange({
      inboxDir: inbox,
      outboxDir: outbox,
      fetchImpl: fakeFetch,
      now: () => now,
      ...extra,
    })

  beforeEach(() => {
    root = mkdtempSync(join(tmpdir(), 'agy-files-'))
    inbox = join(root, 'inbox')
    outbox = join(root, 'outbox')
    mkdirSync(inbox)
    mkdirSync(outbox)
    fetched = []
    bodies = {}
  })
  afterEach(() => {
    rmSync(root, { recursive: true, force: true, maxRetries: 5, retryDelay: 50 })
  })

  describe('receive', () => {
    it('stores accepted files in a per-message folder under safe names', async () => {
      const text: AttachmentMeta = {
        id: 'b',
        name: 'my notes!.TXT',
        contentType: 'text/plain; charset=utf-8',
        size: 5,
        url: `${CDN}/notes`,
      }
      bodies[`${CDN}/notes`] = Buffer.from('hello')
      const result = await exchange().receive(message([png('Screen Shot.png'), text]))

      expect(result.rejected).toEqual([])
      expect(result.files).toEqual([
        { path: join(inbox, '1234567890', '01-Screen_Shot.png'), name: '01-Screen_Shot.png', kind: 'image', size: PNG.length },
        { path: join(inbox, '1234567890', '02-my_notes.txt'), name: '02-my_notes.txt', kind: 'text', size: 5 },
      ])
      expect(readdirSync(join(inbox, '1234567890')).sort()).toEqual([
        '01-Screen_Shot.png',
        '02-my_notes.txt',
      ])
      expect(readFileSync(result.files[1].path, 'utf8')).toBe('hello')
    })

    it('does nothing for a message without attachments', async () => {
      expect(await exchange().receive(message([]))).toEqual({ files: [], rejected: [] })
      expect(readdirSync(inbox)).toEqual([])
    })

    it('refuses by kind without fetching: type, declared size, URL host, sixth file', async () => {
      const result = await exchange().receive(
        message([
          png('a.exe', { contentType: 'application/x-msdownload' }),
          png('b.png', { contentType: 'text/plain' }),
          png('c.png', { size: MAX_FILE_BYTES + 1 }),
          png('d.png', { url: 'https://evil.example/d.png' }),
          png('e.png', { url: 'http://agy-runner:8765/run' }),
          png('f.png'),
        ]),
      )
      expect(result.files).toEqual([])
      expect(result.rejected).toEqual([
        'type_not_allowed',
        'type_not_allowed',
        'too_large',
        'bad_url',
        'bad_url',
        'too_many',
      ])
      expect(fetched).toEqual([])
      // No folder is left behind when nothing was accepted.
      expect(readdirSync(inbox)).toEqual([])
    })

    it('stops reading a download that is larger than it claimed', async () => {
      bodies[`${CDN}/big.png`] = Buffer.concat([PNG, Buffer.alloc(MAX_FILE_BYTES)])
      const result = await exchange().receive(message([png('big.png', { size: 10 })]))
      expect(result).toEqual({ files: [], rejected: ['too_large'] })
      expect(readdirSync(inbox)).toEqual([])
    })

    it('refuses content that does not match its type, and failed downloads', async () => {
      bodies[`${CDN}/fake.png`] = Buffer.from('#!/bin/sh\nrm -rf /\n')
      bodies[`${CDN}/gone.png`] = { status: 404 }
      bodies[`${CDN}/down.png`] = new Error('ECONNRESET SECRET-DETAIL')
      const result = await exchange().receive(
        message([png('fake.png'), png('gone.png'), png('down.png'), png('ok.png')]),
      )
      expect(result.rejected).toEqual(['content_mismatch', 'download_failed', 'download_failed'])
      expect(result.files.map(file => file.name)).toEqual(['04-ok.png'])
    })

    it('reports every file as unavailable when no inbox is configured', async () => {
      const result = await exchange({ inboxDir: undefined }).receive(message([png(), png()]))
      expect(result).toEqual({ files: [], rejected: ['unavailable', 'unavailable'] })
      expect(fetched).toEqual([])
    })

    it('gives up when the run is cancelled mid-download', async () => {
      const controller = new AbortController()
      bodies[`${CDN}/slow.png`] = new Error('aborted')
      controller.abort()
      await expect(exchange().receive(message([png('slow.png')]), controller.signal)).rejects.toThrow(
        'cancelled',
      )
    })
  })

  describe('pruneInbox', () => {
    it('removes message folders older than 7 days and nothing else', async () => {
      const old = new Date(now - 8 * 24 * 60 * 60 * 1000)
      const recent = new Date(now - 6 * 24 * 60 * 60 * 1000)
      for (const [name, time] of [['111', old], ['222', recent], ['not a message dir', old]] as const) {
        mkdirSync(join(inbox, name))
        writeFileSync(join(inbox, name, '01-a.txt'), 'x')
        utimesSync(join(inbox, name), time, time)
      }
      writeFileSync(join(inbox, '333'), 'a file, not a folder')
      utimesSync(join(inbox, '333'), old, old)

      expect(await exchange().pruneInbox()).toBe(1)
      expect(readdirSync(inbox).sort()).toEqual(['222', '333', 'not a message dir'])
    })

    it('is a no-op without an inbox', async () => {
      expect(await exchange({ inboxDir: undefined }).pruneInbox()).toBe(0)
      expect(await exchange({ inboxDir: join(root, 'missing') }).pruneInbox()).toBe(0)
    })
  })

  describe('loadOutbound', () => {
    const REQ = 'abcdef0123456789'
    let dir = ''
    beforeEach(() => {
      dir = join(outbox, REQ)
      mkdirSync(dir)
    })

    it('reads the listed files as bytes', async () => {
      writeFileSync(join(dir, '01-chart.png'), PNG)
      writeFileSync(join(dir, '02-notes.md'), '# hi\n')
      writeFileSync(join(dir, '03-not-listed.txt'), 'ignored')
      const result = await exchange().loadOutbound(REQ, [
        { name: '01-chart.png', size: PNG.length },
        { name: '02-notes.md', size: 5 },
      ])
      expect(result.rejected).toEqual([])
      expect(result.files.map(file => [file.name, file.data.toString('latin1')])).toEqual([
        ['01-chart.png', PNG.toString('latin1')],
        ['02-notes.md', '# hi\n'],
      ])
    })

    it.runIf(posix)('refuses symlinks and hard links', async () => {
      const secret = join(root, 'state-secret.txt')
      writeFileSync(secret, 'TOKEN')
      symlinkSync(secret, join(dir, '01-link.txt'))
      linkSync(secret, join(dir, '02-hard.txt'))
      const result = await exchange().loadOutbound(REQ, [
        { name: '01-link.txt', size: 5 },
        { name: '02-hard.txt', size: 5 },
      ])
      expect(result).toEqual({ files: [], rejected: ['symlink', 'hardlink'] })
    })

    it.runIf(posix)('refuses a request folder that is itself a symlink', async () => {
      const elsewhere = join(root, 'elsewhere')
      mkdirSync(elsewhere)
      writeFileSync(join(elsewhere, '01-a.txt'), 'x')
      symlinkSync(elsewhere, join(outbox, 'linkedreq'))
      const result = await exchange().loadOutbound('linkedreq', [{ name: '01-a.txt', size: 1 }])
      expect(result).toEqual({ files: [], rejected: ['missing'] })
    })

    it('refuses names that point outside the folder or are not ours', async () => {
      writeFileSync(join(outbox, 'outside.txt'), 'x')
      const result = await exchange().loadOutbound(REQ, [
        { name: '../outside.txt', size: 1 },
        { name: '/etc/passwd', size: 1 },
        { name: 'sub/a.txt', size: 1 },
        { name: 'has space.txt', size: 1 },
      ])
      expect(result).toEqual({ files: [], rejected: ['bad_name', 'bad_name', 'bad_name', 'bad_name'] })
      expect((await exchange().loadOutbound('../x', [{ name: '01-a.txt', size: 1 }])).rejected).toEqual([
        'unavailable',
      ])
    })

    it('refuses other types, mismatched content, missing files and directories', async () => {
      writeFileSync(join(dir, '01-tool.exe'), 'MZ')
      writeFileSync(join(dir, '02-fake.png'), 'not a png')
      mkdirSync(join(dir, '04-dir.txt'))
      const result = await exchange().loadOutbound(REQ, [
        { name: '01-tool.exe', size: 2 },
        { name: '02-fake.png', size: 9 },
        { name: '03-gone.txt', size: 1 },
        { name: '04-dir.txt', size: 1 },
      ])
      expect(result).toEqual({
        files: [],
        rejected: ['type_not_allowed', 'content_mismatch', 'missing', 'not_file'],
      })
    })

    it('keeps to 5 files and 8 MB in total, whatever the runner listed', async () => {
      const listed = []
      for (let i = 1; i <= 6; i += 1) {
        writeFileSync(join(dir, `0${i}-a.txt`), 'x')
        listed.push({ name: `0${i}-a.txt`, size: 1 })
      }
      const many = await exchange().loadOutbound(REQ, listed)
      expect(many.files).toHaveLength(5)
      expect(many.rejected).toEqual(['too_many'])

      writeFileSync(join(dir, '07-big.txt'), Buffer.alloc(5 * 1024 * 1024, 0x61))
      writeFileSync(join(dir, '08-big.txt'), Buffer.alloc(4 * 1024 * 1024, 0x61))
      const big = await exchange().loadOutbound(REQ, [
        { name: '07-big.txt', size: 1 },
        { name: '08-big.txt', size: 1 },
        { name: '01-a.txt', size: 1 },
      ])
      expect(big.files.map(file => file.name)).toEqual(['07-big.txt', '01-a.txt'])
      expect(big.rejected).toEqual(['too_large'])
    })

    it('reports files as unavailable or missing when there is no outbox', async () => {
      const listed = [{ name: '01-a.txt', size: 1 }]
      expect(await exchange({ outboxDir: undefined }).loadOutbound(REQ, listed)).toEqual({
        files: [],
        rejected: ['unavailable'],
      })
      expect((await exchange().loadOutbound('nosuchrequest', listed)).rejected).toEqual(['missing'])
      expect(existsSync(join(outbox, 'nosuchrequest'))).toBe(false)
    })
  })
})

describe('notices', () => {
  it('name a count and the kinds only', () => {
    expect(rejectedInboundNotice(['too_large', 'too_large', 'bad_url'])).toBe(
      '添付 3 件を受け取れませんでした。（種類: too_large, bad_url）',
    )
    expect(rejectedOutboundNotice(['symlink'])).toBe(
      '（添付できなかったファイルが 1 件あります。種類: symlink）',
    )
  })
})
