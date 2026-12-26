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
    expect(channels).toEqual([
      { requireMention: true, allowUsers: ['<YOUR_DISCORD_USER_ID>'], allowBots: [], maxBotTurns: 3 },
    ])
  })

  it('allows no bots, and a bot ID has to be numeric too', () => {
    const [policy] = Object.values(access.channels)
    const withBot = (bot: string) => ({
      channels: {
        '123456789012345678': { ...policy, allowUsers: ['111111111111111111'], allowBots: [bot] },
      },
    })
    expect(() => assertStartableAccess(withBot('<ALLOWED_BOT_ID>'))).toThrow(/not a numeric Discord ID/)
    expect(() => assertStartableAccess(withBot('222222222222222222'))).not.toThrow()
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

  it('allows only the listed commands, and git only through gh-broker', () => {
    expect(settings.permissions.allow.filter((entry: string) => !entry.startsWith('mcp('))).toEqual([
      'command(python3)',
      'command(ls)',
      'command(cat)',
      'command(mkdir)',
      'command(fetch-page)',
      'command(gh-broker)',
      'command(send-shot)',
      'command(send-image)',
      'execute_url(*)',
    ])
    expect(settings.permissions.allow.filter((entry: string) => /\bgit\b/.test(entry))).toEqual([])
  })

  it('copies screenshots with send-shot only, not with a general file command', () => {
    const allow: string[] = settings.permissions.allow
    expect(allow.filter(entry => /\((cp|mv|ln|dd|install|rsync|tee|sh|bash)\b/.test(entry))).toEqual([])
    expect(allow.filter(entry => /^write_file\(/.test(entry))).toEqual([])
  })

  it('allows the Chrome MCP tools one by one, and only the ones that look at a page', () => {
    const mcp: string[] = settings.permissions.allow.filter((entry: string) => entry.startsWith('mcp('))
    expect(mcp).toEqual(
      [
        'list_pages',
        'new_page',
        'navigate_page',
        'select_page',
        'close_page',
        'wait_for',
        'take_snapshot',
        'take_screenshot',
        'list_console_messages',
        'get_console_message',
        'list_network_requests',
        'get_network_request',
      ].map(tool => `mcp(chrome-devtools/${tool})`),
    )
    // The same list as the one agy-chrome enforces without the optional groups.
    const front = read('chrome-mcp', 'server.py')
    const view = front.slice(front.indexOf('VIEW_TOOLS = {'), front.indexOf('EXTRA_TOOLS = {'))
    const names = [...view.matchAll(/^ {4}"([a-z_]+)": \(/gm)].map(match => match[1])
    expect(mcp).toEqual(names.map(tool => `mcp(chrome-devtools/${tool})`))
    expect(mcp.join(' ')).not.toMatch(/evaluate|click|fill|type_text|press_key|upload|drag|\*/)
  })

  it('does not allow push, bare git, or wildcards, and registers no MCP server', () => {
    const allow: string[] = settings.permissions.allow
    // The one wildcard is what agy asks for before an MCP tool opens a page
    // (see "Which tools get through" in README.md). No command or MCP tool has one.
    expect(allow.filter(entry => /push|\*|regex:/.test(entry))).toEqual(['execute_url(*)'])
    expect(allow).not.toContain('command(git)')
    expect(settings.permissions.deny).toContain('command(git push)')
    expect(settings.mcpServers).toBeUndefined()
  })

  it('opens the web through fetch-page only, not through a general client', () => {
    const allow: string[] = settings.permissions.allow
    expect(allow.filter(entry => /fetch/.test(entry))).toEqual(['command(fetch-page)'])
    expect(allow.filter(entry => /curl|wget|nc\b|ssh|read_url|\bpython3 /.test(entry))).toEqual([])
  })
})

describe('runner/Dockerfile', () => {
  const dockerfile = read('runner', 'Dockerfile')

  it('installs fetch-page root-owned, outside the folders agy can write', () => {
    expect(dockerfile).toContain('COPY --chown=root:root --chmod=0755 fetch_page.py /usr/local/bin/fetch-page')
    // Installed before the image switches to the unprivileged user.
    expect(dockerfile.indexOf('/usr/local/bin/fetch-page')).toBeLessThan(dockerfile.indexOf('\nUSER agy'))
    expect(read('runner', 'fetch_page.py').split('\n')[0]).toBe('#!/usr/bin/python3 -I')
  })

  it('installs gh-broker the same way, and no GitHub client or credential', () => {
    expect(dockerfile).toContain('COPY --chown=root:root --chmod=0755 gh_broker.py /usr/local/bin/gh-broker')
    expect(dockerfile.indexOf('/usr/local/bin/gh-broker')).toBeLessThan(dockerfile.indexOf('\nUSER agy'))
    expect(read('runner', 'gh_broker.py').split('\n')[0]).toBe('#!/usr/bin/python3 -I')
    expect(dockerfile).not.toMatch(/\bgh\b(?!-broker)|credential|GITHUB_TOKEN|GH_TOKEN/)
  })

  it('installs chrome-mcp the same way, and no browser or MCP server', () => {
    expect(dockerfile).toContain('COPY --chown=root:root --chmod=0755 chrome_mcp.py /usr/local/bin/chrome-mcp')
    expect(dockerfile.indexOf('/usr/local/bin/chrome-mcp')).toBeLessThan(dockerfile.indexOf('\nUSER agy'))
    expect(read('runner', 'chrome_mcp.py').split('\n')[0]).toBe('#!/usr/bin/python3 -I')
    expect(dockerfile).not.toMatch(/chromium|google-chrome|nodejs|npm |npx|chrome-devtools-mcp/)
  })

  it('installs send-shot the same way, with fixed places and no request id of its own', () => {
    expect(dockerfile).toContain('COPY --chown=root:root --chmod=0755 send_shot.py /usr/local/bin/send-shot')
    expect(dockerfile.indexOf('/usr/local/bin/send-shot')).toBeLessThan(dockerfile.indexOf('\nUSER agy'))
    const script = read('runner', 'send_shot.py')
    expect(script.split('\n')[0]).toBe('#!/usr/bin/python3 -I')
    // Nothing from the environment or the arguments chooses a folder.
    expect(script).not.toMatch(/environ|getenv|argparse|subprocess/)
    expect(script).toContain('SHOTS_DIR = "/chrome-shots"')
    expect(script).toContain('WORKDIR = "/work"')
  })

  it('installs send-image the same way, with fixed places and no request or conversation of its own', () => {
    expect(dockerfile).toContain('COPY --chown=root:root --chmod=0755 send_image.py /usr/local/bin/send-image')
    expect(dockerfile.indexOf('/usr/local/bin/send-image')).toBeLessThan(dockerfile.indexOf('\nUSER agy'))
    const script = read('runner', 'send_image.py')
    expect(script.split('\n')[0]).toBe('#!/usr/bin/python3 -I')
    // Nothing from the environment or the arguments chooses a folder.
    expect(script).not.toMatch(/environ|getenv|argparse|subprocess/)
    expect(script).toContain('BRAIN_DIR = "/home/agy/.gemini/antigravity-cli/brain"')
    expect(script).toContain('WORKDIR = "/work"')
    // The runner's user, whose home that folder is in.
    expect(dockerfile).toContain('ENV HOME=/home/agy')
  })
})

describe('compose.yml', () => {
  // Settings only: comments are free to mention what is deliberately absent.
  const compose = read('compose.yml')
    .split('\n')
    .filter(line => !line.trim().startsWith('#'))
    .join('\n')
  const bridge = compose.slice(compose.indexOf('\n  agy-bridge:'), compose.indexOf('\n  agy-runner:'))
  const runner = compose.slice(compose.indexOf('\n  agy-runner:'), compose.indexOf('\n  agy-runner-net:'))
  const runnerNet = compose.slice(compose.indexOf('\n  agy-runner-net:'), compose.indexOf('\n  agy-github:'))
  const github = compose.slice(compose.indexOf('\n  agy-github:'), compose.indexOf('\n  agy-chrome:'))
  const chrome = compose.slice(compose.indexOf('\n  agy-chrome:'), compose.indexOf('\n  agy-chrome-net:'))
  const chromeNet = compose.slice(compose.indexOf('\n  agy-chrome-net:'), compose.indexOf('\nnetworks:'))

  it('keeps Chrome off by default, in a container with nothing of agy in it', () => {
    expect(chrome).toContain('profiles: [chrome]')
    expect(chromeNet).toContain('profiles: [chrome]')
    for (const setting of ['cap_drop: [ALL]', 'security_opt: ["no-new-privileges:true"]', 'read_only: true']) {
      expect(chrome).toContain(setting)
      expect(chromeNet).toContain(setting)
    }
    expect(chrome).not.toMatch(/cap_add|seccomp|apparmor|SYS_ADMIN|shm_size|ipc:/)
    expect(chrome).toMatch(/pids_limit: \d+/)
    expect(chrome).toMatch(/mem_limit: \d+m/)
    expect(chrome).toMatch(/memswap_limit: \d+m/)
    // Its volumes are the socket folder and the screenshots, and nothing else.
    const mounts = chrome.split('\n').map(line => line.trim()).filter(line => /^- (agy-|\$|\.)/.test(line))
    expect(mounts).toEqual(['- agy-chrome-sock:/run/agy-chrome', '- agy-chrome-shots:/chrome-shots'])
    expect(chrome).not.toMatch(/agy-runner-home|agy-work|github|inbox|outbox|secrets:|discord|\$\{HOME\}|\/config/i)
    // The runner sees both read-only; the bridge and the broker see neither.
    expect(runner).toContain('- agy-chrome-sock:/run/agy-chrome:ro')
    expect(runner).toContain('- agy-chrome-shots:/chrome-shots:ro')
    expect(bridge + runnerNet + github + chromeNet).not.toMatch(/agy-chrome-sock|agy-chrome-shots/)
    // Nothing waits for it: the other services start without it.
    expect(bridge + runner + runnerNet + github).not.toMatch(/^\s+agy-chrome(-net)?:\s*$/m)
  })

  it('gives Chrome a network namespace of its own, behind the same egress rules', () => {
    expect(chrome).toContain('network_mode: "service:agy-chrome-net"')
    expect(chrome).toMatch(/depends_on:\n\s+agy-chrome-net:\n\s+condition: service_healthy/)
    expect(chrome).not.toMatch(/^\s*networks:/m)
    expect(chromeNet).toContain('build: ./runner-net')
    expect(chromeNet).toContain('networks: [chrome-egress]')
    expect(chromeNet).toMatch(/healthcheck:\n\s+test: \[CMD, \/usr\/local\/sbin\/firewall\.sh, check\]/)
    expect(chromeNet).toContain('cap_add: [NET_ADMIN, NET_RAW]')
    expect(chromeNet).not.toMatch(/volumes:|secrets:|relay|runner-egress|github-egress|bridge-egress/)
    // No network in common with the bridge, the runner or the broker.
    expect(bridge + runner + runnerNet + github).not.toContain('chrome-egress')
  })

  it('allows no MCP server unless one is named from outside', () => {
    expect(runner).toContain('AGY_MCP_ALLOW: ${AGY_MCP_ALLOW:-}')
    expect(bridge + github + chrome).not.toContain('AGY_MCP_ALLOW')
  })

  it('keeps the GitHub broker off by default and its token away from agy', () => {
    expect(github).toContain('profiles: [github]')
    for (const setting of ['cap_drop: [ALL]', 'security_opt: ["no-new-privileges:true"]', 'read_only: true']) {
      expect(github).toContain(setting)
    }
    expect(github).not.toContain('cap_add')
    // Its own outbound network and nothing shared with the bridge or the runner.
    expect(github).toContain('networks: [github-egress]')
    expect(bridge + runner + runnerNet).not.toContain('github-egress')
    // The token folder is mounted into the broker only, read-only.
    expect(github).toContain('- ${HOME}/.config/agy-bridge/github:/config:ro')
    expect(bridge + runner + runnerNet).not.toMatch(/agy-bridge\/github|agy-github-state|:\/config\b(?!\/access)/)
    // The one shared thing is the socket folder: read-only in the runner, absent elsewhere.
    expect(runner).toContain('- agy-github-sock:/run/agy-github:ro')
    expect(github).toContain('- agy-github-sock:/run/agy-github\n')
    expect(bridge + runnerNet).not.toContain('agy-github-sock')
    // No agy, no Discord, none of the runner's folders.
    expect(github).not.toMatch(/discord|agy-runner-home|agy-work|inbox|outbox|secrets:/i)
    // Nothing waits for it: the other services start without it.
    expect(bridge + runner + runnerNet).not.toMatch(/^\s+agy-github:\s*$/m)
  })

  it('publishes no port and mounts no docker socket', () => {
    expect(compose).not.toMatch(/^\s*ports:/m)
    expect(compose).not.toContain('docker.sock')
    expect(compose).not.toMatch(/privileged|pid:\s*host/)
    // The runner joins agy-runner-net and Chrome joins agy-chrome-net; never the host's.
    expect(compose.match(/network_mode:.*/g)).toEqual([
      'network_mode: "service:agy-runner-net"',
      'network_mode: "service:agy-chrome-net"',
    ])
  })

  it('starts the runner only inside the namespace that has the egress rules', () => {
    expect(runner).toContain('network_mode: "service:agy-runner-net"')
    expect(runner).toMatch(/depends_on:\n\s+agy-runner-net:\n\s+condition: service_healthy/)
    expect(runner).not.toMatch(/^\s*networks:/m)
    expect(runnerNet).toMatch(/healthcheck:\n\s+test: \[CMD, \/usr\/local\/sbin\/firewall\.sh, check\]/)
  })

  it('keeps every capability away from the runner and the bridge', () => {
    for (const service of [bridge, runner, runnerNet]) {
      expect(service).toContain('cap_drop: [ALL]')
      expect(service).toContain('security_opt: ["no-new-privileges:true"]')
      expect(service).toContain('read_only: true')
    }
    expect(bridge).not.toContain('cap_add')
    expect(runner).not.toContain('cap_add')
    expect(runnerNet).toContain('cap_add: [NET_ADMIN, NET_RAW]')
    // The container with NET_ADMIN gets no volume, no secret and no token.
    expect(runnerNet).not.toMatch(/volumes:|secrets:|discord|\/home\/agy|\/work|inbox|outbox/i)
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
    // The runner's side of both networks is held by agy-runner-net, under the runner's name.
    expect(runnerNet).toMatch(/networks:\n\s+relay:\n\s+aliases: \[agy-runner\]\n\s+runner-egress: \{\}/)
    expect(bridge).not.toContain('runner-egress')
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

describe('runner-net/firewall.sh', () => {
  const script = read('runner-net', 'firewall.sh')
  const blocked = script
    .slice(script.indexOf('BLOCKED_V4="'), script.indexOf('"\n\nhas_ipv6'))
    .split('\n')
    .filter(line => /^\d/.test(line))

  it('rejects the private and special IPv4 ranges', () => {
    expect(blocked).toEqual([
      '0.0.0.0/8',
      '10.0.0.0/8',
      '100.64.0.0/10',
      '127.0.0.0/8',
      '169.254.0.0/16',
      '172.16.0.0/12',
      '192.0.0.0/24',
      '192.0.2.0/24',
      '192.88.99.0/24',
      '192.168.0.0/16',
      '198.18.0.0/15',
      '198.51.100.0/24',
      '203.0.113.0/24',
      '224.0.0.0/4',
      '240.0.0.0/4',
    ])
  })

  it('refuses the same IPv4 ranges as fetch-page', () => {
    const fetchPage = read('runner', 'fetch_page.py')
    const list = fetchPage.slice(fetchPage.indexOf('_BLOCKED_V4 = '), fetchPage.indexOf('# IPv6: only global'))
    expect(list.match(/\d+\.\d+\.\d+\.\d+\/\d+/g)).toEqual(blocked)
  })

  it('closes the chain before adding rules and leaves the nat table alone', () => {
    const apply = script.slice(script.indexOf('apply() {'), script.indexOf('case "${1:-run}"'))
    const lines = apply.split('\n').map(line => line.trim()).filter(line => line.startsWith('$ip'))
    expect(lines[0]).toBe('$ipt -P OUTPUT DROP')
    expect(lines).toContain('$ip6t -P OUTPUT DROP')
    expect(script).not.toMatch(/-t nat|-t mangle|INPUT|FORWARD/)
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
