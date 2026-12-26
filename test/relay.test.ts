import { mkdtempSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import type {
  LoadedOutbound,
  OutboundListing,
  ReceivedAttachments,
  RejectKind,
} from '../src/attachments.js'
import {
  RelayController,
  type RelayBridge,
  type RelayFiles,
  type RelayRunner,
} from '../src/relay.js'
import { RunnerError, type RunOptions } from '../src/runner-client.js'
import { appendQueuedMessage, getStatePaths, readQueue } from '../src/state.js'
import type { QueuedMessage, StatePaths } from '../src/types.js'

type Reply = {
  text: string
  deniedCount?: number
  status?: string
  requestId?: string
  files?: OutboundListing[]
  filesRejected?: RejectKind[]
}
type Sent = {
  chatId: string
  text: string
  replyTo?: string
  files?: string[]
  attachments?: { name: string; data: Buffer }[]
}
type Deferred = {
  resolve: (value: Reply) => void
  reject: (err: Error) => void
}

class FakeRunner implements RelayRunner {
  calls: { message: QueuedMessage; options?: RunOptions }[] = []
  pending: Deferred[] = []
  forgets: string[] = []
  threads = new Map<string, string>()

  runForMessage(message: QueuedMessage, options?: RunOptions) {
    this.calls.push({ message, options })
    return new Promise<Reply>((resolve, reject) => {
      options?.signal?.addEventListener('abort', () => reject(new RunnerError('cancelled')))
      this.pending.push({ resolve, reject })
    })
  }

  async forgetThread(chatId: string): Promise<void> {
    this.forgets.push(chatId)
    this.threads.delete(chatId)
  }

  currentThread(chatId: string): string | undefined {
    return this.threads.get(chatId)
  }
}

class FakeBridge implements RelayBridge {
  sent: Sent[] = []
  reactions: string[] = []
  unreactions: string[] = []
  failSendOnce = false

  async sendMessage(params: Sent) {
    if (this.failSendOnce) {
      this.failSendOnce = false
      throw new Error('SEND-ERROR-DETAIL')
    }
    this.sent.push(params)
    return ['sent-id']
  }
  async sendTyping(): Promise<void> {}
  async react(_chatId: string, messageId: string, emoji: string): Promise<void> {
    this.reactions.push(`${messageId}:${emoji}`)
  }
  async unreact(_chatId: string, messageId: string, emoji: string): Promise<void> {
    this.unreactions.push(`${messageId}:${emoji}`)
  }
}

const tick = () => new Promise(resolve => setTimeout(resolve, 0))

describe('RelayController', () => {
  let dir = ''
  let paths: StatePaths
  let bridge: FakeBridge
  let runner: FakeRunner
  let relay: RelayController
  let logs: string[] = []
  let clock = Date.parse('2026-11-14T12:00:00Z')

  function message(id: string, content = `prompt ${id}`, extra: Partial<QueuedMessage> = {}) {
    return {
      id,
      chatId: 'chan',
      messageId: id,
      userId: 'u1',
      user: 'user',
      content,
      createdAt: new Date(clock).toISOString(),
      receivedAt: new Date(clock).toISOString(),
      source: 'discord',
      attachments: [],
      status: 'pending',
      ...extra,
    } satisfies QueuedMessage
  }

  async function deliver(msg: QueuedMessage) {
    await appendQueuedMessage(msg, paths)
    relay.handle(msg)
    await tick()
  }

  function status(id: string) {
    return readQueue(paths).find(item => item.id === id)?.status
  }

  beforeEach(() => {
    dir = mkdtempSync(join(tmpdir(), 'agy-relay-'))
    paths = getStatePaths(dir)
    bridge = new FakeBridge()
    runner = new FakeRunner()
    clock = Date.parse('2026-11-14T12:00:00Z')
    logs = []
    relay = new RelayController(
      bridge,
      runner,
      paths,
      { resumeByChannel: true },
      { now: () => clock, log: line => logs.push(line) },
    )
  })
  afterEach(async () => {
    // Settle in-flight runs and control replies before deleting their state
    // dir; Windows refuses to remove a directory with a write in progress.
    await relay.shutdown(1000)
    await relay.whenIdle('chan')
    rmSync(dir, { recursive: true, force: true, maxRetries: 5, retryDelay: 50 })
  })

  it('runs a message, replies with the text only, and marks it handled', async () => {
    await deliver(message('m1'))
    expect(runner.calls).toHaveLength(1)
    runner.pending[0].resolve({ text: 'done', status: 'completed' })
    await relay.whenIdle('chan')
    expect(bridge.sent).toEqual([{ chatId: 'chan', text: 'done', replyTo: 'm1' }])
    expect(status('m1')).toBe('handled')
    expect(logs).toEqual(['run finished message=m1 status=completed denied=0'])
  })

  describe('messages from an allowlisted bot', () => {
    it('runs an ordinary request and passes the bot mark to the runner', async () => {
      await deliver(message('b1', '<@1> summarize the log', { authorIsBot: true }))
      expect(runner.calls).toHaveLength(1)
      expect(runner.calls[0].message.authorIsBot).toBe(true)
      runner.pending[0].resolve({ text: 'done', status: 'completed' })
      await relay.whenIdle('chan')
      expect(bridge.sent).toEqual([{ chatId: 'chan', text: 'done', replyTo: 'b1' }])
    })

    it('neither obeys a control command nor runs it as a prompt', async () => {
      await deliver(message('m1'))
      await deliver(message('m2'))
      const commands = ['!stop', '<@1> /stop', '!cancel <@1>', '!new', '<@1> !reset', '!status', '/help']
      for (const [index, content] of commands.entries()) {
        await deliver(message(`b${index}`, content, { authorIsBot: true }))
      }
      await relay.whenIdle('nowhere')

      // The running task and the queue are untouched, and nothing was answered.
      expect(runner.calls.map(call => call.message.id)).toEqual(['m1'])
      expect(runner.forgets).toEqual([])
      expect(bridge.sent).toEqual([])
      expect(status('m2')).toBe('pending')
      for (const index of commands.keys()) expect(status(`b${index}`)).toBe('handled')

      runner.pending[0].resolve({ text: 'one' })
      await vi.waitFor(() => expect(runner.pending).toHaveLength(2))
      runner.pending[1].resolve({ text: 'two' })
      await relay.whenIdle('chan')
      expect(runner.calls.map(call => call.message.id)).toEqual(['m1', 'm2'])
    })

    it('still obeys the same commands from a person', async () => {
      await deliver(message('m1'))
      await deliver(message('h1', '!stop'))
      await relay.whenIdle('chan')
      expect(bridge.sent.map(sent => sent.text)).toEqual(['Stopped the running agy task.'])
    })
  })

  describe('with a file exchange', () => {
    const shot ={ id: 'a1', name: 'shot.png', contentType: 'image/png', size: 3, url: 'https://cdn.discordapp.com/x' }
    let received: ReceivedAttachments
    let loaded: LoadedOutbound
    let loadCalls: { requestId: string; listed: OutboundListing[] }[]
    let receiveCalls: string[]

    beforeEach(() => {
      received = { files: [], rejected: [] }
      loaded = { files: [], rejected: [] }
      loadCalls = []
      receiveCalls = []
      const files: RelayFiles = {
        async receive(msg) {
          receiveCalls.push(msg.messageId)
          return received
        },
        async loadOutbound(requestId, listed) {
          loadCalls.push({ requestId, listed })
          return loaded
        },
      }
      relay = new RelayController(
        bridge,
        runner,
        paths,
        { resumeByChannel: true },
        { now: () => clock, log: line => logs.push(line), files },
      )
    })

    it('hands downloaded attachments to the runner', async () => {
      const file = { path: '/inbox/m1/01-shot.png', name: '01-shot.png', kind: 'image' as const, size: 3 }
      received = { files: [file], rejected: [] }
      await deliver(message('m1', 'look', { attachments: [shot] }))
      expect(runner.calls[0].options?.attachments).toEqual([file])
      runner.pending[0].resolve({ text: 'seen', status: 'completed' })
      await relay.whenIdle('chan')
      expect(bridge.sent).toEqual([{ chatId: 'chan', text: 'seen', replyTo: 'm1' }])
      expect(logs).toEqual([
        'run finished message=m1 status=completed denied=0 files_in=1 files_out=0 files_refused=0',
      ])
    })

    it('tells the user which kinds were refused, then runs with the rest', async () => {
      received = { files: [], rejected: ['too_large', 'type_not_allowed', 'too_large'] }
      await deliver(message('m1', 'look', { attachments: [shot, shot, shot] }))
      expect(bridge.sent).toEqual([
        {
          chatId: 'chan',
          text: '添付 3 件を受け取れませんでした。（種類: too_large, type_not_allowed）',
          replyTo: 'm1',
        },
      ])
      expect(runner.calls[0].options?.attachments).toEqual([])
      expect(logs).toEqual(['attachments refused message=m1 kinds=too_large,type_not_allowed'])
      runner.pending[0].resolve({ text: 'ok' })
      await relay.whenIdle('chan')
      expect(bridge.sent[1].text).toBe('ok')
    })

    it('does not download anything for messages without attachments or control commands', async () => {
      await deliver(message('m1'))
      await deliver(message('c1', '!status', { attachments: [shot] }))
      runner.pending[0].resolve({ text: 'ok' })
      await relay.whenIdle('chan')
      expect(receiveCalls).toEqual([])
    })

    it('attaches the files the runner collected, as bytes', async () => {
      const data = Buffer.from('png-bytes')
      loaded = { files: [{ name: '01-chart.png', data }], rejected: [] }
      await deliver(message('m1'))
      runner.pending[0].resolve({
        text: 'chart attached',
        requestId: 'req1',
        files: [{ name: '01-chart.png', size: 9 }],
      })
      await relay.whenIdle('chan')
      expect(loadCalls).toEqual([{ requestId: 'req1', listed: [{ name: '01-chart.png', size: 9 }] }])
      expect(bridge.sent).toEqual([
        {
          chatId: 'chan',
          text: 'chart attached',
          replyTo: 'm1',
          attachments: [{ name: '01-chart.png', data }],
        },
      ])
    })

    it('reports refused outgoing files by kind, from the runner and from its own check', async () => {
      loaded = { files: [], rejected: ['hardlink'] }
      await deliver(message('m1'))
      runner.pending[0].resolve({
        text: '',
        requestId: 'req1',
        files: [{ name: '01-a.txt', size: 1 }],
        filesRejected: ['symlink', 'too_many'],
      })
      await relay.whenIdle('chan')
      expect(bridge.sent).toEqual([
        {
          chatId: 'chan',
          text: '（添付できなかったファイルが 3 件あります。種類: symlink, too_many, hardlink）',
          replyTo: 'm1',
        },
      ])
    })

    it('falls back to text only when Discord refuses the files', async () => {
      loaded = { files: [{ name: '01-a.txt', data: Buffer.from('x') }], rejected: [] }
      await deliver(message('m1'))
      bridge.failSendOnce = true
      runner.pending[0].resolve({ text: 'result', requestId: 'req1', files: [{ name: '01-a.txt', size: 1 }] })
      await relay.whenIdle('chan')
      expect(bridge.sent).toEqual([
        {
          chatId: 'chan',
          text: 'result\n\n（添付できなかったファイルが 1 件あります。種類: send_failed）',
          replyTo: 'm1',
        },
      ])
      expect(logs.join('\n')).not.toContain('SEND-ERROR-DETAIL')
      expect(status('m1')).toBe('handled')
    })

    it('sends a placeholder text when the reply is files only', async () => {
      loaded = { files: [{ name: '01-a.txt', data: Buffer.from('x') }], rejected: [] }
      await deliver(message('m1'))
      runner.pending[0].resolve({ text: '', requestId: 'req1', files: [{ name: '01-a.txt', size: 1 }] })
      await relay.whenIdle('chan')
      expect(bridge.sent[0].text).toBe('（ファイルを添付しました）')
      expect(bridge.sent[0].attachments).toHaveLength(1)
    })
  })

  it('without a file exchange, attachments are reported as unavailable and files are never sent', async () => {
    const shot = { id: 'a1', name: 'shot.png', size: 3 }
    await deliver(message('m1', 'look', { attachments: [shot] }))
    expect(bridge.sent[0].text).toBe('添付 1 件を受け取れませんでした。（種類: unavailable）')
    runner.pending[0].resolve({ text: 'ok', requestId: 'req1', files: [{ name: '01-a.txt', size: 1 }] })
    await relay.whenIdle('chan')
    expect(bridge.sent[1]).toEqual({
      chatId: 'chan',
      text: 'ok\n\n（添付できなかったファイルが 1 件あります。種類: unavailable）',
      replyTo: 'm1',
    })
  })

  it('adds a fixed notice, with a count only, when agy reports denied actions', async () => {
    await deliver(message('m1'))
    runner.pending[0].resolve({ text: 'I could not push.', deniedCount: 2 })
    await relay.whenIdle('chan')
    expect(bridge.sent[0].text).toBe(
      'I could not push.\n\n（許可されていない操作が 2 件あり、実行されませんでした）',
    )
  })

  it('sends just the notice when everything was denied and agy said nothing', async () => {
    await deliver(message('m1'))
    runner.pending[0].resolve({ text: '', deniedCount: 1 })
    await relay.whenIdle('chan')
    expect(bridge.sent[0].text).toBe('（許可されていない操作が 1 件あり、実行されませんでした）')
  })

  it('reports a failed run with a fixed text and the kind only', async () => {
    await deliver(message('m1', 'PROMPT-BODY'))
    runner.pending[0].reject(new RunnerError('agy_exit'))
    await relay.whenIdle('chan')
    expect(bridge.sent).toEqual([
      { chatId: 'chan', text: 'agy の実行に失敗しました。（種類: agy_exit）', replyTo: 'm1' },
    ])
    expect(status('m1')).toBe('handled')
    expect(logs).toEqual(['run failed message=m1 kind=agy_exit'])
  })

  it('never puts an unexpected error message into Discord or the log', async () => {
    await deliver(message('m1', 'PROMPT-BODY'))
    runner.pending[0].reject(new Error('agy exited with code 1: STDERR-SECRET /home/agy/.gemini'))
    await relay.whenIdle('chan')
    expect(bridge.sent[0].text).toBe('agy の実行に失敗しました。（種類: internal）')
    expect(logs.join('\n')).not.toMatch(/STDERR-SECRET|PROMPT-BODY|\.gemini/)
    expect(logs).toEqual(['run failed message=m1 kind=internal'])
  })

  it('uses the matching fixed text for timeouts, a busy runner and an unreachable runner', async () => {
    const expected: [RunnerError, string][] = [
      [new RunnerError('agy_timeout'), 'agy の実行が時間内に終わりませんでした。（種類: agy_timeout）'],
      [new RunnerError('timeout'), 'agy の実行が時間内に終わりませんでした。（種類: timeout）'],
      [
        new RunnerError('busy'),
        '実行役が別の依頼を処理中です。少し待ってから送り直してください。（種類: busy）',
      ],
      [new RunnerError('unreachable'), 'agy の実行役に接続できませんでした。（種類: unreachable）'],
    ]
    for (const [index, [error]] of expected.entries()) {
      await deliver(message(`m${index}`))
      runner.pending[index].reject(error)
      await relay.whenIdle('chan')
    }
    expect(bridge.sent.map(item => item.text)).toEqual(expected.map(([, text]) => text))
  })

  it('treats a failed Discord send as a failure without logging its detail', async () => {
    bridge.failSendOnce = true
    await deliver(message('m1'))
    runner.pending[0].resolve({ text: 'done' })
    await relay.whenIdle('chan')
    expect(bridge.sent.map(item => item.text)).toEqual(['agy の実行に失敗しました。（種類: internal）'])
    expect(logs.join('\n')).not.toContain('SEND-ERROR-DETAIL')
    expect(status('m1')).toBe('handled')
  })

  it('serializes runs per channel and marks queued messages with a reaction', async () => {
    await deliver(message('m1'))
    await deliver(message('m2'))
    expect(runner.calls).toHaveLength(1)
    expect(bridge.reactions).toEqual(['m2:⏳'])

    runner.pending[0].resolve({ text: 'one' })
    await vi.waitFor(() => expect(runner.calls).toHaveLength(2))
    expect(bridge.unreactions).toEqual(['m2:⏳'])

    runner.pending[1].resolve({ text: 'two' })
    await relay.whenIdle('chan')
    expect(bridge.sent.map(item => item.text)).toEqual(['one', 'two'])
  })

  it('answers !status immediately while a run is busy', async () => {
    runner.threads.set('chan', 'thread-123')
    await deliver(message('m1', 'build the report'))
    await deliver(message('m2'))
    clock += 192_000
    await deliver(message('s1', '!status'))
    expect(runner.calls).toHaveLength(1)
    const reply = bridge.sent.find(item => item.replyTo === 's1')?.text ?? ''
    expect(reply).toContain('Running for 3m 12s: "build the report"')
    expect(reply).toContain('Queued: 1')
    expect(reply).toContain('thread-123')
    await vi.waitFor(() => expect(status('s1')).toBe('handled'))
  })

  it('!stop cancels the run, drops the queue, and does not report a failure', async () => {
    await deliver(message('m1'))
    await deliver(message('m2'))
    await deliver(message('x', '<@999> !stop'))
    await relay.whenIdle('chan')

    expect(runner.calls[0].options?.signal?.aborted).toBe(true)
    expect(runner.calls).toHaveLength(1)
    expect(bridge.sent.map(item => item.text)).toEqual([
      'Stopped the running agy task and dropped 1 queued message(s).',
    ])
    expect(status('m1')).toBe('handled')
    expect(status('m2')).toBe('handled')
    expect(status('x')).toBe('handled')
    expect(bridge.unreactions).toEqual(['m2:⏳'])
  })

  it('!stop with nothing running says so', async () => {
    await deliver(message('x', '!stop'))
    await vi.waitFor(() => expect(bridge.sent[0]?.text).toBe('Nothing is running.'))
  })

  it('!new forgets the thread now and again after an in-flight run finishes', async () => {
    runner.threads.set('chan', 'thread-123')
    await deliver(message('m1'))
    await deliver(message('n', '!new'))
    expect(runner.forgets).toEqual(['chan'])
    await vi.waitFor(() => expect(bridge.sent[0]?.text).toContain('current task will finish'))

    runner.pending[0].resolve({ text: 'done' })
    await relay.whenIdle('chan')
    expect(runner.forgets).toEqual(['chan', 'chan'])
  })

  it('!new explains when resume is off', async () => {
    relay = new RelayController(
      bridge,
      runner,
      paths,
      { resumeByChannel: false },
      { now: () => clock, log: () => {} },
    )
    await deliver(message('n', '!new'))
    expect(runner.forgets).toEqual([])
    await vi.waitFor(() => expect(bridge.sent[0]?.text).toContain('resume is off'))
  })

  it('never re-runs messages left pending by a previous process', async () => {
    const fresh = message('fresh')
    const cmd = message('cmd', '!stop')
    clock -= 3 * 60 * 60 * 1000
    const old = message('old')
    clock += 3 * 60 * 60 * 1000
    for (const item of [old, fresh, cmd]) await appendQueuedMessage(item, paths)

    expect(await relay.discardPending()).toBe(3)
    await tick()
    await relay.whenIdle('chan')
    expect(runner.calls).toEqual([])
    expect(bridge.sent).toEqual([])
    expect(['old', 'fresh', 'cmd'].map(status)).toEqual(['handled', 'handled', 'handled'])
    expect(logs).toEqual([
      'retired 3 pending message(s) from a previous run without executing them',
    ])
  })

  it('shutdown cancels the run; what it leaves pending is retired by the next start', async () => {
    await deliver(message('m1'))
    await deliver(message('m2'))
    await relay.shutdown(1000)
    await relay.whenIdle('chan')
    expect(runner.calls[0].options?.signal?.aborted).toBe(true)
    expect(runner.calls).toHaveLength(1)
    expect(bridge.sent).toEqual([])
    expect(status('m1')).toBe('pending')
    expect(status('m2')).toBe('pending')

    const next = new RelayController(bridge, runner, paths, { resumeByChannel: true }, { log: () => {} })
    expect(await next.discardPending()).toBe(2)
    expect(runner.calls).toHaveLength(1)
    expect(status('m1')).toBe('handled')
    expect(status('m2')).toBe('handled')
  })
})
