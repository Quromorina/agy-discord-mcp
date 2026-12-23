import { readdirSync, readFileSync } from 'node:fs'
import { join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { describe, expect, it } from 'vitest'
import { assertStartableAccess } from '../src/state.js'
import type { GroupPolicy } from '../src/types.js'

const root = fileURLToPath(new URL('..', import.meta.url))
const read = (...parts: string[]) => readFileSync(join(root, ...parts), 'utf8').replace(/\r\n/g, '\n')

describe('access.example.json', () => {
  const access = JSON.parse(read('access.example.json')) as {
    dmPolicy: string
    allowUsers: string[]
    channels: Record<string, GroupPolicy>
  }

  it('disables DMs and allows one mention-gated channel for one user', () => {
    expect(access.dmPolicy).toBe('disabled')
    expect(access.allowUsers).toEqual([])
    const channels = Object.values(access.channels)
    expect(channels).toEqual([{ requireMention: true, allowUsers: ['<YOUR_DISCORD_USER_ID>'] }])
  })

  it('cannot be used until both placeholders are replaced', () => {
    const notNumeric = /not a numeric Discord ID/
    expect(() => assertStartableAccess(access)).toThrow(notNumeric)
    const [policy] = Object.values(access.channels)
    const channelOnly = { channels: { '123456789012345678': policy } }
    expect(() => assertStartableAccess(channelOnly)).toThrow(notNumeric)
    const replaced = { channels: { '123456789012345678': { ...policy, allowUsers: ['111111111111111111'] } } }
    expect(() => assertStartableAccess(replaced)).not.toThrow()
  })
})

describe('runner/settings.example.json', () => {
  const settings = JSON.parse(read('runner', 'settings.example.json'))

  it('allows only the listed commands, with git limited to five subcommands', () => {
    expect(settings.permissions.allow).toEqual([
      'command(python3)',
      'command(ls)',
      'command(cat)',
      'command(mkdir)',
      'command(git status)',
      'command(git diff)',
      'command(git log)',
      'command(git add)',
      'command(git commit)',
    ])
  })

  it('does not allow push, bare git, or wildcards, and registers no MCP server', () => {
    const allow: string[] = settings.permissions.allow
    expect(allow.filter(entry => /push|\*|regex:/.test(entry))).toEqual([])
    expect(allow).not.toContain('command(git)')
    expect(settings.permissions.deny).toContain('command(git push)')
    expect(settings.mcpServers).toBeUndefined()
  })
})

describe('compose.yml', () => {
  // Settings only: comments are free to mention what is deliberately absent.
  const compose = read('compose.yml')
    .split('\n')
    .filter(line => !line.trim().startsWith('#'))
    .join('\n')
  const bridge = compose.slice(compose.indexOf('\n  agy-bridge:'), compose.indexOf('\n  agy-runner:'))
  const runner = compose.slice(compose.indexOf('\n  agy-runner:'), compose.indexOf('\nnetworks:'))

  it('publishes no port and mounts no docker socket', () => {
    expect(compose).not.toMatch(/^\s*ports:/m)
    expect(compose).not.toContain('docker.sock')
    expect(compose).not.toMatch(/privileged|network_mode|pid:\s*host/)
  })

  it('gives the token to the bridge only, as a secret file', () => {
    expect(bridge).toContain('secrets:\n      - discord_bot_token')
    expect(bridge).toContain('DISCORD_BOT_TOKEN_FILE: /run/secrets/discord_bot_token')
    expect(bridge).not.toMatch(/DISCORD_BOT_TOKEN:/)
    expect(runner).not.toMatch(/discord|secrets:/i)
    expect(compose).toContain('file: ${HOME}/.config/agy-bridge/token')
  })

  it('shares only an internal network between the two services', () => {
    expect(bridge).toContain('networks: [relay, bridge-egress]')
    expect(runner).toContain('networks: [relay, runner-egress]')
    expect(compose).toMatch(/\n  relay:\n    internal: true/)
  })

  it('shares two one-way file volumes and never the bridge state', () => {
    const mounts = (service: string) =>
      service
        .split('\n')
        .map(line => line.trim())
        .filter(line => /^- agy-(inbox|outbox|bridge-state)/.test(line))
    // Attachments: bridge writes, runner reads. Replies: runner writes, bridge reads.
    expect(mounts(bridge)).toEqual([
      '- agy-bridge-state:/state',
      '- agy-inbox:/inbox',
      '- agy-outbox:/outbox:ro',
    ])
    expect(mounts(runner)).toEqual(['- agy-inbox:/inbox:ro', '- agy-outbox:/outbox'])
    expect(runner).not.toMatch(/bridge-state|\/state|\/config\/access/)
    for (const service of [bridge, runner]) {
      expect(service).toContain('AGY_INBOX_DIR: /inbox')
      expect(service).toContain('AGY_OUTBOX_DIR: /outbox')
    }
  })

  it('lets the runner model be chosen from outside, empty by default', () => {
    expect(runner).toContain('AGY_MODEL: ${AGY_MODEL:-}')
    expect(bridge).not.toContain('AGY_MODEL')
  })

  it('mounts access.json and the runner settings read-only', () => {
    expect(bridge).toContain('/config/access.json:ro')
    expect(runner).toContain('/home/agy/.gemini/antigravity-cli/settings.json:ro')
  })
})

describe('bridge source', () => {
  const sources = readdirSync(join(root, 'src')).map(name => ({ name, text: read('src', name) }))

  it('never starts a process', () => {
    const spawning = sources.filter(file => /child_process|cross-spawn/.test(file.text))
    expect(spawning.map(file => file.name)).toEqual([])
  })

  it('has no code that loads or writes a token .env file', () => {
    const touching = sources.filter(file => /loadStateEnv|writeToken|dotenv/.test(file.text))
    expect(touching.map(file => file.name)).toEqual([])
  })
})
