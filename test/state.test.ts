import { existsSync, mkdirSync, mkdtempSync, rmSync, utimesSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { afterEach, beforeEach, describe, expect, it } from 'vitest'
import {
  appendQueuedMessage,
  assertStartableAccess,
  DEFAULT_MAX_BOT_TURNS,
  getStatePaths,
  liveLockOwner,
  loadAccess,
  loadBotTurns,
  resetBotTurns,
  takeBotTurn,
  markAllPendingHandled,
  markMessageHandled,
  markMessagesHandled,
  pruneOldFiles,
  readQueue,
} from '../src/state.js'

describe('loadAccess', () => {
  let dir = ''

  beforeEach(() => {
    dir = mkdtempSync(join(tmpdir(), 'agy-state-'))
  })
  afterEach(() => {
    rmSync(dir, { recursive: true, force: true })
  })

  function writeAccess(value: unknown): ReturnType<typeof getStatePaths> {
    const paths = getStatePaths(dir)
    writeFileSync(paths.accessFile, JSON.stringify(value))
    return paths
  }

  it('returns defaults when the file is missing', () => {
    const access = loadAccess(getStatePaths(dir))
    expect(access.dmPolicy).toBe('disabled')
    expect(access.channels).toEqual({})
  })

  it('keeps DMs disabled for an unknown or missing dmPolicy', () => {
    expect(loadAccess(writeAccess({ dmPolicy: 'open' })).dmPolicy).toBe('disabled')
    expect(loadAccess(writeAccess({ channels: {} })).dmPolicy).toBe('disabled')
    expect(loadAccess(writeAccess({ dmPolicy: 'allowlist' })).dmPolicy).toBe('allowlist')
  })

  it('refuses to start with a channel whose allowUsers is empty', () => {
    const access = loadAccess(
      writeAccess({
        channels: { '10001': { allowUsers: ['20001'] }, '10002': { allowUsers: [] }, '10003': {} },
      }),
    )
    expect(() => assertStartableAccess(access)).toThrow(/10002, 10003.*empty allowUsers/)
    expect(() =>
      assertStartableAccess({
        channels: { '10001': { requireMention: true, allowUsers: ['20001'] } },
      }),
    ).not.toThrow()
    expect(() => assertStartableAccess({ channels: {} })).not.toThrow()
  })

  it('refuses to start with placeholder or non-numeric IDs', () => {
    const channel = (id: string, user: string) => ({
      channels: { [id]: { requireMention: true, allowUsers: [user] } },
    })
    expect(() => assertStartableAccess(channel('REPLACE_WITH_CHANNEL_ID', '20001'))).toThrow(
      /not a numeric Discord ID/,
    )
    expect(() => assertStartableAccess(channel('10001', '*'))).toThrow(/not a numeric Discord ID/)
  })

  it('normalizes hand-edited channel entries missing fields', () => {
    const paths = writeAccess({
      channels: {
        c1: {}, // no requireMention, no allowUsers
        c2: { requireMention: false },
        c3: null, // garbage entry
        c4: { allowUsers: ['u1', 42, 'u2'] }, // mixed types
      },
    })

    const access = loadAccess(paths)
    expect(access.channels.c1).toEqual({ requireMention: true, allowUsers: [] })
    expect(access.channels.c2).toEqual({ requireMention: false, allowUsers: [] })
    expect(access.channels.c3).toBeUndefined()
    expect(access.channels.c4).toEqual({ requireMention: true, allowUsers: ['u1', 'u2'] })
  })
})

describe('allowBots and maxBotTurns in access.json', () => {
  let dir = ''

  beforeEach(() => {
    dir = mkdtempSync(join(tmpdir(), 'agy-state-'))
  })
  afterEach(() => {
    rmSync(dir, { recursive: true, force: true })
  })

  function load(channels: unknown) {
    const paths = getStatePaths(dir)
    writeFileSync(paths.accessFile, JSON.stringify({ channels }))
    return loadAccess(paths).channels
  }

  it('reads a file without them exactly as before', () => {
    expect(load({ c1: { requireMention: false, allowUsers: ['u1'] } }).c1).toStrictEqual({
      requireMention: false,
      allowUsers: ['u1'],
    })
  })

  it('keeps the listed bots and drops entries that are not strings', () => {
    const channels = load({
      c1: { allowUsers: ['u1'], allowBots: ['b1', 7, null, 'b2'], maxBotTurns: 5 },
      c2: { allowUsers: ['u1'], allowBots: 'b1' },
    })
    expect(channels.c1).toEqual({
      requireMention: true,
      allowUsers: ['u1'],
      allowBots: ['b1', 'b2'],
      maxBotTurns: 5,
    })
    expect(channels.c2.allowBots).toEqual([])
  })

  it('falls back to the default limit for a value that is not a whole number from 1 to 100', () => {
    for (const value of [0, -1, 2.5, 101, '5', null, true]) {
      expect(load({ c1: { allowUsers: ['u1'], maxBotTurns: value } }).c1.maxBotTurns).toBe(
        DEFAULT_MAX_BOT_TURNS,
      )
    }
    expect(DEFAULT_MAX_BOT_TURNS).toBe(3)
  })

  it('refuses to start with a bot ID that is not numeric', () => {
    const access = (bot: string) => ({
      channels: { '10001': { requireMention: true, allowUsers: ['20001'], allowBots: [bot] } },
    })
    expect(() => assertStartableAccess(access('BOT_ID_HERE'))).toThrow(/not a numeric Discord ID/)
    expect(() => assertStartableAccess(access('30001'))).not.toThrow()
  })
})

describe('bot request count', () => {
  let dir = ''
  let paths: ReturnType<typeof getStatePaths>

  beforeEach(() => {
    dir = mkdtempSync(join(tmpdir(), 'agy-state-'))
    paths = getStatePaths(dir)
  })
  afterEach(() => {
    rmSync(dir, { recursive: true, force: true })
  })

  it('runs up to the limit, notifies once, then stays silent', async () => {
    const results = []
    for (const id of ['m1', 'm2', 'm3', 'm4', 'm5']) {
      results.push(await takeBotTurn('chan', id, 2, paths))
    }
    expect(results).toEqual(['run', 'run', 'limit-notify', 'limit', 'limit'])
    expect(loadBotTurns(paths).chan.messageIds).toEqual(['m1', 'm2'])
  })

  it('does not pass the limit under concurrent calls', async () => {
    const results = await Promise.all(
      Array.from({ length: 10 }, (_, index) => takeBotTurn('chan', `m${index}`, 3, paths)),
    )
    expect(results.filter(result => result === 'run')).toHaveLength(3)
    expect(results.filter(result => result === 'limit-notify')).toHaveLength(1)
  })

  it('reports a message it already counted, without counting it again', async () => {
    expect(await takeBotTurn('chan', 'm1', 3, paths)).toBe('run')
    expect(await takeBotTurn('chan', 'm1', 3, paths)).toBe('duplicate')
    expect(loadBotTurns(paths).chan.messageIds).toEqual(['m1'])
  })

  it('counts conversations separately and resets only the one asked for', async () => {
    await takeBotTurn('chan', 'm1', 1, paths)
    await takeBotTurn('thread', 't1', 1, paths)
    expect(await resetBotTurns('chan', paths)).toBe(true)
    expect(await resetBotTurns('chan', paths)).toBe(false)
    expect(await takeBotTurn('chan', 'm2', 1, paths)).toBe('run')
    expect(await takeBotTurn('thread', 't2', 1, paths)).toBe('limit-notify')
  })

  it('reads the count back from disk, and treats a damaged entry as empty', async () => {
    await takeBotTurn('chan', 'm1', 2, paths)
    expect(existsSync(paths.botTurnsFile)).toBe(true)
    expect(await takeBotTurn('chan', 'm2', 2, getStatePaths(dir))).toBe('run')
    expect(await takeBotTurn('chan', 'm3', 2, getStatePaths(dir))).toBe('limit-notify')

    writeFileSync(paths.botTurnsFile, JSON.stringify({ chan: { messageIds: 'x' }, other: 5 }))
    expect(await takeBotTurn('other', 'm1', 1, paths)).toBe('run')
    expect(await takeBotTurn('chan', 'm1', 1, paths)).toBe('run')
  })
})

describe('queue and housekeeping helpers', () => {
  let dir = ''

  beforeEach(() => {
    dir = mkdtempSync(join(tmpdir(), 'agy-state-'))
  })
  afterEach(() => {
    rmSync(dir, { recursive: true, force: true })
  })

  const queued = (id: string) => ({
    id,
    chatId: 'c',
    messageId: id,
    userId: 'u',
    user: 'user',
    content: 'hi',
    createdAt: '2026-11-14T00:00:00Z',
    receivedAt: '2026-11-14T00:00:00Z',
    source: 'discord' as const,
    attachments: [],
    status: 'pending' as const,
  })

  it('retires every pending message at once', async () => {
    const paths = getStatePaths(dir)
    for (const id of ['a', 'b', 'c']) await appendQueuedMessage(queued(id), paths)
    await markMessageHandled('b', paths)

    expect(await markAllPendingHandled(paths)).toBe(2)
    expect(readQueue(paths).map(item => item.status)).toEqual(['handled', 'handled', 'handled'])
    expect(await markAllPendingHandled(paths)).toBe(0)
  })

  it('marks several messages handled in one pass', async () => {
    const paths = getStatePaths(dir)
    for (const id of ['a', 'b', 'c']) await appendQueuedMessage(queued(id), paths)
    expect(await markMessagesHandled(['a', 'c', 'missing'], paths)).toBe(2)
    expect(await markMessagesHandled(['a'], paths)).toBe(0)
    expect(readQueue(paths).map(item => item.status)).toEqual(['handled', 'pending', 'handled'])
    expect(await markMessageHandled('b', paths)).toBe(true)
  })

  it('prunes only regular files older than the cutoff', () => {
    const inbox = join(dir, 'inbox')
    mkdirSync(join(inbox, 'sub'), { recursive: true })
    writeFileSync(join(inbox, 'old.png'), 'x')
    writeFileSync(join(inbox, 'new.png'), 'x')
    const old = new Date(Date.now() - 10 * 24 * 60 * 60 * 1000)
    utimesSync(join(inbox, 'old.png'), old, old)
    expect(pruneOldFiles(inbox, 7 * 24 * 60 * 60 * 1000)).toBe(1)
    expect(existsSync(join(inbox, 'old.png'))).toBe(false)
    expect(existsSync(join(inbox, 'new.png'))).toBe(true)
    expect(existsSync(join(inbox, 'sub'))).toBe(true)
    expect(pruneOldFiles(join(dir, 'missing'), 0)).toBe(0)
  })

  it('reports a live lock owner other than this process', () => {
    const lockFile = join(dir, 'bot.pid')
    expect(liveLockOwner(lockFile)).toBeUndefined()
    writeFileSync(lockFile, `${process.pid}\n`)
    expect(liveLockOwner(lockFile)).toBeUndefined()
    expect(liveLockOwner(lockFile, -1)).toBe(process.pid)
    writeFileSync(lockFile, '999999999\n')
    expect(liveLockOwner(lockFile)).toBeUndefined()
  })
})

describe('concurrent queue updates', () => {
  it('does not lose writes when appends and marks interleave', async () => {
    const dir = mkdtempSync(join(tmpdir(), 'agy-state-'))
    try {
      const paths = getStatePaths(dir)
      const make = (id: string) => ({
        id,
        chatId: 'c',
        messageId: id,
        userId: 'u',
        user: 'user',
        content: 'hi',
        createdAt: '2026-11-14T00:00:00Z',
        receivedAt: '2026-11-14T00:00:00Z',
        source: 'discord' as const,
        attachments: [],
        status: 'pending' as const,
      })
      await appendQueuedMessage(make('a'), paths)
      await Promise.all([
        markMessageHandled('a', paths),
        appendQueuedMessage(make('b'), paths),
        appendQueuedMessage(make('c'), paths),
        markMessagesHandled(['b'], paths),
      ])
      const queue = readQueue(paths)
      expect(queue.map(item => `${item.id}:${item.status}`)).toEqual([
        'a:handled',
        'b:handled',
        'c:pending',
      ])
    } finally {
      rmSync(dir, { recursive: true, force: true })
    }
  })
})

describe('getStatePaths', () => {
  it('lets the environment move the access file and pid file out of the state dir', () => {
    const paths = getStatePaths(undefined, {
      AGY_DISCORD_ACCESS_FILE: '/config/access.json',
      AGY_DISCORD_PID_FILE: '/run/agy-bridge/bot.pid',
    })
    expect(paths.accessFile).toBe('/config/access.json')
    expect(paths.botPidFile).toBe('/run/agy-bridge/bot.pid')
    expect(paths.queueFile).toBe(join(paths.stateDir, 'queue.json'))
  })

  it('ignores those overrides for an explicit state dir', () => {
    const paths = getStatePaths('/tmp/state', { AGY_DISCORD_ACCESS_FILE: '/config/access.json' })
    expect(paths.accessFile).toBe(join('/tmp/state', 'access.json'))
  })
})
