import { mkdtempSync, rmSync } from 'node:fs'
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
import { getStatePaths, loadThreads, saveThread } from '../src/state.js'
import type { QueuedMessage, StatePaths } from '../src/types.js'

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
