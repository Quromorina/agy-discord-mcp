import {
  existsSync,
  mkdirSync,
  mkdtempSync,
  rmSync,
  symlinkSync,
  utimesSync,
  writeFileSync,
} from 'node:fs'
import { createServer, type IncomingMessage, type Server, type ServerResponse } from 'node:http'
import type { AddressInfo } from 'node:net'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { afterEach, beforeEach, describe, expect, it } from 'vitest'
import {
  HttpAgyRunner,
  RunnerError,
  runnerOptionsFromEnv,
  validateRunnerUrl,
} from '../src/runner-client.js'
import { getStatePaths, loadRecentAttachments, loadThreads, saveThread } from '../src/state.js'
import type { QueuedMessage, StatePaths } from '../src/types.js'

// Links need no special rights here, and paths are the ones the prompt lists.
const posix = process.platform !== 'win32'

type Handler = (body: any, req: IncomingMessage, res: ServerResponse) => void

function message(extra: Partial<QueuedMessage> = {}): QueuedMessage {
  return {
    id: 'm1',
    chatId: 'chan',
    messageId: 'm1',
    userId: 'u1',
    user: 'kuro',
    content: 'USER-TEXT',
    createdAt: '2026-12-23T00:00:00.000Z',
    receivedAt: '2026-12-23T00:00:00.000Z',
    source: 'discord',
    attachments: [],
    status: 'pending',
    ...extra,
  }
}

async function kindOf(run: Promise<unknown>): Promise<string> {
  try {
    await run
  } catch (err) {
    expect(err).toBeInstanceOf(RunnerError)
    // The error carries the kind and nothing else.
    expect((err as RunnerError).message).toBe((err as RunnerError).kind)
    return (err as RunnerError).kind
  }
  throw new Error('expected the run to fail')
}

describe('HttpAgyRunner', () => {
  let dir = ''
  let paths: StatePaths
  let server: Server
  let url = ''
  let handler: Handler
  let requests: { method?: string; url?: string; body: any }[] = []

  const ok = (result: unknown): Handler => (_body, _req, res) => {
    res.writeHead(200, { 'content-type': 'application/json' })
    res.end(JSON.stringify({ ok: true, result }))
  }
  const fail = (status: number, body: unknown): Handler => (_body, _req, res) => {
    res.writeHead(status, { 'content-type': 'application/json' })
    res.end(typeof body === 'string' ? body : JSON.stringify(body))
  }
  const runner = (extra: Partial<{ timeoutMs: number; resumeByChannel: boolean }> = {}) =>
    new HttpAgyRunner({ runnerUrl: url, timeoutMs: 60_000, resumeByChannel: true, ...extra }, paths)

  beforeEach(async () => {
    dir = mkdtempSync(join(tmpdir(), 'agy-runner-client-'))
    paths = getStatePaths(dir)
    requests = []
    handler = ok({ conversation_id: 'conv-1', status: 'completed', response: ' hello \n' })
    server = createServer((req, res) => {
      let raw = ''
      req.setEncoding('utf8')
      req.on('data', chunk => (raw += chunk))
      req.on('end', () => {
        const body = JSON.parse(raw)
        requests.push({ method: req.method, url: req.url, body })
        handler(body, req, res)
      })
    })
    await new Promise<void>(resolve => server.listen(0, '127.0.0.1', resolve))
    url = `http://127.0.0.1:${(server.address() as AddressInfo).port}/run`
  })
  afterEach(async () => {
    server.closeAllConnections()
    await new Promise(resolve => server.close(resolve))
    rmSync(dir, { recursive: true, force: true, maxRetries: 5, retryDelay: 50 })
  })

  it('posts only a prompt, returns the reply, and saves the conversation per channel', async () => {
    const result = await runner().runForMessage(message())

    expect(result).toEqual({
      text: 'hello',
      conversationId: 'conv-1',
      status: 'completed',
      deniedCount: 0,
      files: [],
      filesRejected: [],
    })
    expect(requests).toHaveLength(1)
    expect(requests[0].method).toBe('POST')
    expect(requests[0].url).toBe('/run')
    // No MCP config, no extra args, no working directory: the runner decides those.
    expect(Object.keys(requests[0].body)).toEqual(['prompt'])
    expect(requests[0].body.prompt).toContain('USER-TEXT')
    expect(loadThreads(paths)).toEqual({ chan: 'conv-1' })
  })

  it('passes attachment paths and a request id, and names both in the prompt', async () => {
    handler = ok({
      status: 'completed',
      response: 'here',
      files: [
        { name: '01-chart.png', size: 12 },
        { name: '../../state/threads.json', size: 1 },
        { name: 'no extension', size: 1 },
        'junk',
      ],
      files_rejected: ['symlink', 'SECRET-DETAIL /home/agy', 'too_many'],
    })
    const attachments = [
      { path: '/inbox/222/01-a.png', name: '01-a.png', kind: 'image' as const, size: 3 },
      { path: '/inbox/222/02-b.txt', name: '02-b.txt', kind: 'text' as const, size: 4 },
    ]
    const result = await new HttpAgyRunner(
      { runnerUrl: url, timeoutMs: 60_000, resumeByChannel: false, outbound: true },
      paths,
    ).runForMessage(message(), { attachments })

    const body = requests[0].body
    expect(Object.keys(body).sort()).toEqual(['attachments', 'prompt', 'request_id'])
    expect(body.attachments).toEqual(['/inbox/222/01-a.png', '/inbox/222/02-b.txt'])
    expect(body.request_id).toMatch(/^[0-9a-f]{16}$/)
    expect(body.prompt).toContain('/inbox/222/01-a.png\n/inbox/222/02-b.txt')
    expect(body.prompt).toContain(`"outbox/${body.request_id}"`)

    expect(result.requestId).toBe(body.request_id)
    // Only well-formed names and known kinds survive.
    expect(result.files).toEqual([{ name: '01-chart.png', size: 12 }])
    expect(result.filesRejected).toEqual(['symlink', 'too_many'])
  })

  it('ignores files in the response when sending files back is off', async () => {
    handler = ok({ status: 'completed', response: 'hi', files: [{ name: '01-a.png', size: 1 }] })
    const result = await runner().runForMessage(message())
    expect(result.requestId).toBeUndefined()
    expect(result.files).toEqual([])
    expect(requests[0].body.request_id).toBeUndefined()
  })

  it('accepts a reply that is files only, and maps bad_attachment', async () => {
    handler = ok({ status: 'completed', response: '', files: [{ name: '01-a.png', size: 1 }] })
    const withFiles = new HttpAgyRunner(
      { runnerUrl: url, timeoutMs: 60_000, resumeByChannel: false, outbound: true },
      paths,
    )
    expect((await withFiles.runForMessage(message())).files).toHaveLength(1)
    handler = fail(400, { ok: false, error: 'bad_attachment' })
    expect(await kindOf(withFiles.runForMessage(message()))).toBe('bad_attachment')
  })

  it('resumes the saved conversation of the same channel only', async () => {
    await saveThread('chan', 'conv-old', paths)
    await saveThread('other', 'conv-other', paths)
    const client = runner()

    await client.runForMessage(message())
    expect(requests[0].body.conversation_id).toBe('conv-old')
    expect(client.currentThread('chan')).toBe('conv-1')
    expect(client.currentThread('other')).toBe('conv-other')

    await client.forgetThread('chan')
    await client.runForMessage(message())
    expect(requests[1].body.conversation_id).toBeUndefined()
  })

  it('neither sends nor saves a conversation when resume is off', async () => {
    await saveThread('chan', 'conv-old', paths)
    const result = await runner({ resumeByChannel: false }).runForMessage(message())
    expect(requests[0].body.conversation_id).toBeUndefined()
    expect(result.conversationId).toBe('conv-1')
    expect(loadThreads(paths)).toEqual({ chan: 'conv-old' })
  })

  it('ignores a conversation id that is not a plain identifier', async () => {
    handler = ok({ conversation_id: '--dangerously-skip-permissions', response: 'hi' })
    const result = await runner().runForMessage(message())
    expect(result.conversationId).toBeUndefined()
    expect(loadThreads(paths)).toEqual({})

    await saveThread('chan', '../../etc/passwd', paths)
    expect(runner().currentThread('chan')).toBeUndefined()
  })

  it('counts denied actions and accepts an empty reply when something was denied', async () => {
    handler = ok({ response: '', denied_actions: [{ action: 'command(git push)' }, {}] })
    expect(await runner().runForMessage(message())).toMatchObject({ text: '', deniedCount: 2 })
  })

  it('maps runner failures to a fixed kind and drops any detail in the body', async () => {
    const cases: [Handler, string][] = [
      [fail(502, { ok: false, error: 'agy_exit', stderr: 'SECRET' }), 'agy_exit'],
      [fail(504, { ok: false, error: 'agy_timeout' }), 'agy_timeout'],
      [fail(409, { ok: false, error: 'busy' }), 'busy'],
      [fail(503, { ok: false, error: 'mcp_configured' }), 'mcp_configured'],
      [fail(500, { ok: false, error: 'SECRET stack trace' }), 'runner_error'],
      [fail(500, 'SECRET not json'), 'bad_response'],
      [fail(200, { ok: false }), 'bad_response'],
      [fail(200, { ok: true, result: 'SECRET' }), 'bad_response'],
      [ok({ response: '   ' }), 'empty_response'],
      [ok({ status: 'error' }), 'empty_response'],
    ]
    for (const [next, kind] of cases) {
      handler = next
      expect(await kindOf(runner().runForMessage(message()))).toBe(kind)
    }
    expect(loadThreads(paths)).toEqual({})
  })

  it('reports an unreachable runner', async () => {
    const client = new HttpAgyRunner(
      { runnerUrl: 'http://127.0.0.1:1/run', timeoutMs: 60_000, resumeByChannel: true },
      paths,
    )
    expect(await kindOf(client.runForMessage(message()))).toBe('unreachable')
  })

  it('cancels the HTTP request when aborted, so the runner sees the caller leave', async () => {
    let closed: () => void = () => {}
    const sawClose = new Promise<void>(resolve => (closed = resolve))
    handler = (_body, req) => {
      req.socket.on('close', closed)
    }
    const controller = new AbortController()
    const run = kindOf(runner().runForMessage(message(), { signal: controller.signal }))
    await expect.poll(() => requests.length).toBe(1)
    controller.abort('stop')

    expect(await run).toBe('cancelled')
    await sawClose
  })

  it('does not call the runner when already aborted', async () => {
    const controller = new AbortController()
    controller.abort()
    expect(await kindOf(runner().runForMessage(message(), { signal: controller.signal }))).toBe(
      'cancelled',
    )
    expect(requests).toEqual([])
  })

  it('gives up on a runner that never answers', async () => {
    handler = () => {}
    const client = new HttpAgyRunner(
      { runnerUrl: url, timeoutMs: 50, resumeByChannel: true },
      paths,
      (input, init) =>
        fetch(input, { ...init, signal: AbortSignal.any([init!.signal!, AbortSignal.timeout(200)]) }),
    )
    expect(await kindOf(client.runForMessage(message()))).toBe('unreachable')
  })

  describe('attachments of earlier messages', () => {
    const START = Date.parse('2026-12-27T00:00:00Z')
    const HOUR = 60 * 60 * 1000
    let inbox = ''
    let clock = START

    beforeEach(() => {
      inbox = join(dir, 'inbox')
      mkdirSync(inbox)
      clock = START
    })

    const client = (extra: Partial<{ resumeByChannel: boolean; inboxDir: string }> = {}) =>
      new HttpAgyRunner(
        {
          runnerUrl: url,
          timeoutMs: 60_000,
          resumeByChannel: true,
          inboxDir: inbox,
          now: () => clock,
          ...extra,
        },
        paths,
      )

    // What FileExchange.receive leaves behind for one message.
    function received(messageId: string, names: string[]) {
      mkdirSync(join(inbox, messageId), { recursive: true })
      return names.map(name => {
        const path = join(inbox, messageId, name)
        writeFileSync(path, 'x')
        return { path, name, kind: 'image' as const, size: 1 }
      })
    }

    // One message with attachments, sent a minute after the one before.
    async function send(
      runner: HttpAgyRunner,
      messageId: string,
      names: string[],
      extra: Partial<QueuedMessage> = {},
    ) {
      clock += 60_000
      const attachments = received(messageId, names)
      await runner.runForMessage(message({ id: messageId, messageId, ...extra }), { attachments })
      return attachments.map(file => file.path)
    }

    async function followUp(runner: HttpAgyRunner, extra: Partial<QueuedMessage> = {}) {
      clock += 60_000
      await runner.runForMessage(message({ id: 'next', messageId: '999', ...extra }))
      return requests.at(-1)!.body
    }

    it('gives a follow-up without files the files of the message before, apart from its own', async () => {
      const runner = client()
      const first = await send(runner, '100', ['01-cat.png', '02-notes.txt'])
      expect(requests[0].body.earlier_attachments).toBeUndefined()
      expect(requests[0].body.prompt).not.toContain('DISCORD_EARLIER_ATTACHMENTS')

      const body = await followUp(runner)
      expect(body.conversation_id).toBe('conv-1')
      expect(body.attachments).toBeUndefined()
      expect(body.earlier_attachments).toEqual(first)
      expect(body.prompt).toContain('- attachment_count: 0 (none available to you)')
      // The prompt lists only "/" paths, which is what the containers have.
      if (posix) {
        expect(body.prompt).toContain('- earlier_attachment_count: 2 ')
        expect(body.prompt).toMatch(
          /<<<DISCORD_EARLIER_ATTACHMENTS \w+>>>\n\S+\/100\/01-cat\.png\n\S+\/100\/02-notes\.txt\n<<<END_/,
        )
      }
      expect(body.prompt).not.toMatch(/<<<DISCORD_ATTACHMENTS /)
    })

    it('keeps the files of this message and the earlier ones in separate lists, newest first', async () => {
      const runner = client()
      const first = await send(runner, '100', ['01-a.png'])
      const second = await send(runner, '200', ['01-b.png'])
      expect(requests[1].body.attachments).toEqual(second)
      expect(requests[1].body.earlier_attachments).toEqual(first)

      const body = await followUp(runner)
      expect(body.earlier_attachments).toEqual([...second, ...first])
    })

    it('never gives one channel or thread the files of another', async () => {
      const runner = client()
      await send(runner, '100', ['01-a.png'])
      // Another chat, even one whose saved conversation has the same id.
      await saveThread('other', 'conv-1', paths)
      const body = await followUp(runner, { chatId: 'other' })
      expect(body.conversation_id).toBe('conv-1')
      expect(body.earlier_attachments).toBeUndefined()
      expect(body.prompt).not.toContain('/100/')
    })

    it('gives nothing when the chat now resumes a different conversation', async () => {
      const runner = client()
      await send(runner, '100', ['01-a.png'])
      await saveThread('chan', 'conv-elsewhere', paths)
      const body = await followUp(runner)
      expect(body.conversation_id).toBe('conv-elsewhere')
      expect(body.earlier_attachments).toBeUndefined()
    })

    it('gives nothing after !new, also for files sent before it', async () => {
      const runner = client()
      await send(runner, '100', ['01-a.png'])
      await runner.forgetThread('chan')
      expect(loadRecentAttachments('chan', 'conv-1', paths, clock)).toEqual([])

      // The first message after !new starts a conversation: nothing earlier.
      const fresh = await followUp(runner)
      expect(fresh.conversation_id).toBeUndefined()
      expect(fresh.earlier_attachments).toBeUndefined()
      // And the one after it resumes that conversation, which never had them.
      const body = await followUp(runner, { id: 'later', messageId: '1000' })
      expect(body.conversation_id).toBe('conv-1')
      expect(body.earlier_attachments).toBeUndefined()
    })

    it('neither remembers nor gives anything when resume is off', async () => {
      const runner = client({ resumeByChannel: false })
      await send(runner, '100', ['01-a.png'])
      const body = await followUp(runner)
      expect(body.earlier_attachments).toBeUndefined()
      expect(existsSync(paths.recentAttachmentsFile)).toBe(false)

      // Turning resume on later does not bring those files back.
      expect((await followUp(client())).earlier_attachments).toBeUndefined()
    })

    it('does not remember the files of a run that failed', async () => {
      const runner = client()
      await send(runner, '100', ['01-a.png'])
      handler = fail(502, { ok: false, error: 'agy_exit' })
      clock += 60_000
      const attachments = received('200', ['01-b.png'])
      await kindOf(
        runner.runForMessage(message({ id: '200', messageId: '200' }), { attachments }),
      )
      handler = ok({ conversation_id: 'conv-1', response: 'ok' })
      expect((await followUp(runner)).earlier_attachments).toEqual([join(inbox, '100', '01-a.png')])
    })

    it('stops at five messages', async () => {
      const runner = client()
      for (const id of ['100', '200', '300', '400', '500', '600', '700']) {
        await send(runner, id, ['01-a.png'])
      }
      const body = await followUp(runner)
      expect(body.earlier_attachments).toEqual(
        ['700', '600', '500', '400', '300'].map(id => join(inbox, id, '01-a.png')),
      )
    })

    it('stops at ten files, taking whole messages only', async () => {
      const runner = client()
      const names = ['01-a.png', '02-b.png', '03-c.png', '04-d.png']
      for (const id of ['100', '200', '300']) await send(runner, id, names)
      const body = await followUp(runner)
      expect(body.earlier_attachments).toEqual(
        ['300', '200'].flatMap(id => names.map(name => join(inbox, id, name))),
      )
    })

    it('skips a folder or file that is gone, and still runs', async () => {
      const runner = client()
      await send(runner, '100', ['01-a.png'])
      await send(runner, '200', ['01-b.png', '02-c.png'])
      rmSync(join(inbox, '100'), { recursive: true })
      rmSync(join(inbox, '200', '01-b.png'))

      const body = await followUp(runner)
      expect(body.earlier_attachments).toEqual([join(inbox, '200', '02-c.png')])

      rmSync(join(inbox, '200'), { recursive: true })
      const none = await followUp(runner, { id: 'later', messageId: '1000' })
      expect(none.earlier_attachments).toBeUndefined()
      expect(none.prompt).not.toContain('DISCORD_EARLIER_ATTACHMENTS')
    })

    it.runIf(posix)('skips a folder or file that has become a link', async () => {
      const runner = client()
      await send(runner, '100', ['01-a.png'])
      await send(runner, '200', ['01-b.png', '02-c.png'])
      await send(runner, '300', ['01-d.png'])
      rmSync(join(inbox, '100'), { recursive: true })
      symlinkSync(dir, join(inbox, '100'))
      rmSync(join(inbox, '200', '01-b.png'))
      symlinkSync(paths.threadsFile, join(inbox, '200', '01-b.png'))
      rmSync(join(inbox, '300', '01-d.png'))
      symlinkSync(paths.threadsFile, join(inbox, '300', '01-d.png'))

      const body = await followUp(runner)
      expect(body.earlier_attachments).toEqual([join(inbox, '200', '02-c.png')])
    })

    it('leaves out a folder that is about to be removed, or already past its 7 days', async () => {
      const runner = client()
      await send(runner, '100', ['01-a.png'])
      const folderTime = (ms: number) => utimesSync(join(inbox, '100'), ms / 1000, ms / 1000)

      folderTime(clock - 7 * 24 * HOUR + 2 * HOUR)
      expect((await followUp(runner)).earlier_attachments).toHaveLength(1)
      folderTime(clock - 7 * 24 * HOUR + HOUR / 2)
      expect((await followUp(runner)).earlier_attachments).toBeUndefined()

      // The note itself also ends after 7 days, whatever is on disk.
      folderTime(clock)
      clock += 8 * 24 * HOUR
      expect((await followUp(runner)).earlier_attachments).toBeUndefined()
    })

    it("gives a bot's request only what the same bot sent, and a person's request everything", async () => {
      const runner = client()
      const person = await send(runner, '100', ['01-person.png'])
      const bot = await send(runner, '200', ['01-bot.png'], { userId: 'bot-1', authorIsBot: true })
      // The bot's own message got nothing of the person's.
      expect(requests[1].body.earlier_attachments).toBeUndefined()
      await send(runner, '300', ['01-other.png'], { userId: 'bot-2', authorIsBot: true })

      const fromBot = await followUp(runner, { userId: 'bot-1', authorIsBot: true })
      expect(fromBot.earlier_attachments).toEqual(bot)
      expect(fromBot.prompt).not.toContain('01-person.png')
      expect(fromBot.prompt).not.toContain('01-other.png')

      const fromPerson = await followUp(runner, { id: 'later', messageId: '1000' })
      expect(fromPerson.earlier_attachments).toEqual([
        join(inbox, '300', '01-other.png'),
        ...bot,
        ...person,
      ])
    })

    it('asks an older runner again without the earlier files', async () => {
      const runner = client()
      await send(runner, '100', ['01-a.png'])
      // A runner from before the field: any unknown field is a bad request.
      handler = (body, req, res) =>
        'earlier_attachments' in body
          ? fail(400, { ok: false, error: 'bad_request' })(body, req, res)
          : ok({ conversation_id: 'conv-1', response: 'still works' })(body, req, res)

      clock += 60_000
      const result = await runner.runForMessage(message({ id: 'next', messageId: '999' }))
      expect(result.text).toBe('still works')
      expect(requests).toHaveLength(3)
      expect(requests[1].body.earlier_attachments).toHaveLength(1)
      expect(Object.keys(requests[2].body).sort()).toEqual(['conversation_id', 'prompt'])
      expect(requests[2].body.prompt).not.toContain('/100/')
      expect(requests[2].body.prompt).not.toContain('EARLIER')
    })

    it('does not ask twice when there was nothing earlier to leave out', async () => {
      handler = fail(400, { ok: false, error: 'bad_request' })
      expect(await kindOf(client().runForMessage(message()))).toBe('bad_request')
      expect(requests).toHaveLength(1)
    })

    it('takes no folder or file name from the notes that the bridge would not make', async () => {
      const runner = client()
      await send(runner, '100', ['01-a.png'])
      const entry = (dir: string, files: unknown) => ({
        messageId: dir,
        userId: 'u1',
        dir,
        files,
        at: clock,
      })
      writeFileSync(
        paths.recentAttachmentsFile,
        JSON.stringify({
          chan: {
            conversationId: 'conv-1',
            entries: [
              entry('..', ['threads.json']),
              entry('.', ['01-a.png']),
              entry('100/..', ['01-a.png']),
              entry('100', ['../../threads.json', '/etc/passwd', 'no-extension', 5]),
              entry('100', 'x'),
              null,
              'x',
            ],
          },
          ['__proto__']: { conversationId: 'conv-1', entries: [entry('100', ['01-a.png'])] },
        }),
      )
      expect((await followUp(runner)).earlier_attachments).toBeUndefined()
      expect((await followUp(runner, { chatId: '__proto__' })).earlier_attachments).toBeUndefined()
    })
  })
})

describe('runner options', () => {
  it('defaults to the compose service name and resume off', () => {
    expect(runnerOptionsFromEnv({})).toEqual({
      runnerUrl: 'http://agy-runner:8765/run',
      timeoutMs: 600_000,
      resumeByChannel: false,
    })
  })

  it('reads overrides from the environment', () => {
    expect(
      runnerOptionsFromEnv({
        AGY_RUNNER_URL: 'http://runner.internal:9000/run',
        AGY_TIMEOUT_MS: '1000',
        AGY_RESUME_BY_CHANNEL: 'true',
      }),
    ).toEqual({ runnerUrl: 'http://runner.internal:9000/run', timeoutMs: 1000, resumeByChannel: true })
  })

  it('rejects non-http URLs and URLs carrying credentials', () => {
    expect(() => validateRunnerUrl('file:///etc/passwd')).toThrow(/http/)
    expect(() => validateRunnerUrl('not a url')).toThrow(/valid URL/)
    expect(() => validateRunnerUrl('http://user:pw@agy-runner:8765/run')).toThrow(/credentials/)
  })
})
