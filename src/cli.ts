#!/usr/bin/env node
import { fileURLToPath } from 'node:url'
import { accessSync, constants, realpathSync } from 'node:fs'
import { resolve } from 'node:path'
import { runnerOptionsFromEnv } from './runner-client.js'
import { DEFAULT_TOKEN_FILE, legacyEnvFiles } from './secret.js'
import {
  approvePendingCode,
  defaultAccess,
  getStatePaths,
  liveLockOwner,
  loadAccess,
  saveAccess,
} from './state.js'
import { runMcpServer } from './mcp.js'
import { runRelay } from './relay.js'
import type { DmPolicy } from './types.js'

// View Channel (1024) + Send Messages (2048) + Read Message History (65536).
const DISCORD_BOT_PERMISSIONS = '68608'

async function main(): Promise<void> {
  const [command = 'mcp', ...args] = process.argv.slice(2)

  switch (command) {
    case 'mcp':
      await runMcpServer()
      return
    case 'bot':
      await runRelay()
      return
    case 'init':
    case 'configure':
      // The token is never written to disk by this build.
      throw new Error(
        `"${command}" is disabled: the bot token is not stored in a .env file. ` +
          `Provide it as a secret file (DISCORD_BOT_TOKEN_FILE, default ${DEFAULT_TOKEN_FILE}).`,
      )
    case 'access':
      await accessCommand(args)
      return
    case 'invite-url':
      inviteUrlCommand(args)
      return
    case 'print-config':
      printConfig(args)
      return
    case 'doctor':
      doctor(args)
      return
    case '-h':
    case '--help':
    case 'help':
      printHelp()
      return
    default:
      throw new Error(`Unknown command: ${command}`)
  }
}

async function accessCommand(args: string[]): Promise<void> {
  const [subcommand, ...rest] = args
  const paths = getStatePaths()
  const access = loadAccess(paths)

  switch (subcommand) {
    case 'show':
    case undefined:
      process.stdout.write(`${JSON.stringify(access, null, 2)}\n`)
      return
    case 'reset':
      await saveAccess(defaultAccess(), paths)
      process.stdout.write(`Reset access policy in ${paths.accessFile}\n`)
      return
    case 'pair': {
      const code = rest[0]
      if (!code) throw new Error('Usage: agy-discord-mcp access pair <code>')
      const approved = await approvePendingCode(code, paths)
      process.stdout.write(
        `Approved ${approved.username ?? approved.senderId} (${approved.senderId})\n`,
      )
      return
    }
    case 'policy': {
      const policy = rest[0] as DmPolicy | undefined
      if (policy !== 'pairing' && policy !== 'allowlist' && policy !== 'disabled') {
        throw new Error('Usage: agy-discord-mcp access policy <pairing|allowlist|disabled>')
      }
      access.dmPolicy = policy
      await saveAccess(access, paths)
      process.stdout.write(`DM policy set to ${policy}\n`)
      return
    }
    case 'allow-user': {
      const userId = rest[0]
      if (!userId) throw new Error('Usage: agy-discord-mcp access allow-user <discord-user-id>')
      if (!access.allowUsers.includes(userId)) access.allowUsers.push(userId)
      await saveAccess(access, paths)
      process.stdout.write(`Allowed user ${userId}\n`)
      return
    }
    case 'remove-user': {
      const userId = rest[0]
      if (!userId) throw new Error('Usage: agy-discord-mcp access remove-user <discord-user-id>')
      access.allowUsers = access.allowUsers.filter(id => id !== userId)
      await saveAccess(access, paths)
      process.stdout.write(`Removed user ${userId}\n`)
      return
    }
    case 'allow-channel': {
      const channelId = rest[0]
      if (!channelId) {
        throw new Error(
          'Usage: agy-discord-mcp access allow-channel <channel-id> --allow-user <user-id>... [--no-mention]',
        )
      }
      const allowUsers = valuesAfter(rest, '--allow-user')
      if (allowUsers.length === 0) {
        throw new Error(
          'allow-channel needs at least one --allow-user <user-id>: a channel without allowUsers is refused at startup.',
        )
      }
      access.channels[channelId] = {
        requireMention: !rest.includes('--no-mention'),
        allowUsers,
      }
      await saveAccess(access, paths)
      process.stdout.write(`Allowed channel ${channelId}\n`)
      return
    }
    case 'remove-channel': {
      const channelId = rest[0]
      if (!channelId) {
        throw new Error('Usage: agy-discord-mcp access remove-channel <channel-id>')
      }
      delete access.channels[channelId]
      await saveAccess(access, paths)
      process.stdout.write(`Removed channel ${channelId}\n`)
      return
    }
    case 'ack': {
      const value = rest[0]
      if (!value) throw new Error('Usage: agy-discord-mcp access ack <emoji|off>')
      access.ackReaction = value === 'off' ? undefined : value
      await saveAccess(access, paths)
      process.stdout.write(value === 'off' ? 'Ack reaction disabled\n' : `Ack reaction set to ${value}\n`)
      return
    }
    case 'mention-pattern': {
      await mentionPatternCommand(rest)
      return
    }
    case 'help':
    case '-h':
    case '--help':
      printAccessHelp()
      return
    default:
      throw new Error(`Unknown access command: ${subcommand}`)
  }
}

async function mentionPatternCommand(args: string[]): Promise<void> {
  const [action, pattern] = args
  const paths = getStatePaths()
  const access = loadAccess(paths)
  access.mentionPatterns ??= []

  if (action === 'list' || action == null) {
    process.stdout.write(`${JSON.stringify(access.mentionPatterns, null, 2)}\n`)
    return
  }

  if (action === 'add') {
    if (!pattern) throw new Error('Usage: agy-discord-mcp access mention-pattern add <regex>')
    if (!access.mentionPatterns.includes(pattern)) access.mentionPatterns.push(pattern)
    await saveAccess(access, paths)
    process.stdout.write(`Added mention pattern ${pattern}\n`)
    return
  }

  if (action === 'remove') {
    if (!pattern) throw new Error('Usage: agy-discord-mcp access mention-pattern remove <regex>')
    access.mentionPatterns = access.mentionPatterns.filter(item => item !== pattern)
    await saveAccess(access, paths)
    process.stdout.write(`Removed mention pattern ${pattern}\n`)
    return
  }

  throw new Error('Usage: agy-discord-mcp access mention-pattern <list|add|remove>')
}

function inviteUrlCommand(args: string[]): void {
  const clientId = args[0]
  if (!clientId) throw new Error('Usage: agy-discord-mcp invite-url <discord-client-id>')
  process.stdout.write(`${buildInviteUrl(clientId)}\n`)
}

function printConfig(args: string[]): void {
  process.stdout.write(buildConfigSnippet({ useNpx: args.includes('--npx') }))
}

export function buildConfigSnippet(options: { useNpx?: boolean; cliPath?: string } = {}): string {
  const useNpx = options.useNpx ?? false
  const cliPath = options.cliPath ?? fileURLToPath(import.meta.url)
  const command = useNpx ? 'npx' : 'node'
  const commandArgs = useNpx ? ['-y', 'agy-discord-mcp', 'mcp'] : [cliPath, 'mcp']

  const snippet = {
    mcpServers: {
      discord: {
        command,
        args: commandArgs,
        timeout: 60000,
        trust: true,
      },
    },
  }

  return `# Merge this into ~/.gemini/settings.json (or ~/.gemini/antigravity-cli/settings.json):

${JSON.stringify(snippet, null, 2)}

# The relay containers never load this. Use it only for a separate, interactive
# agy session; the token comes from DISCORD_BOT_TOKEN_FILE or DISCORD_BOT_TOKEN.
`
}

function doctor(args: string[]): void {
  const report = collectDoctorReport()
  process.stdout.write(formatDoctorReport(report, args.includes('--json')))
}

export type DoctorCheck = {
  ok: boolean
  value?: string
  path?: string
  message?: string
}

export type DoctorReport = {
  ok: boolean
  checks: Record<string, DoctorCheck>
}

export function collectDoctorReport(env: NodeJS.ProcessEnv = process.env): DoctorReport {
  const paths = getStatePaths()
  const relayPid = liveLockOwner(paths.botPidFile)
  const tokenFile = env.DISCORD_BOT_TOKEN_FILE?.trim() || DEFAULT_TOKEN_FILE
  const legacy = legacyEnvFiles(paths).filter(exists)
  const tokenSource = exists(tokenFile) ? 'file' : env.DISCORD_BOT_TOKEN ? 'env' : 'missing'
  const runner = checkRunnerConfig(env)
  const checks: Record<string, DoctorCheck> = {
    node: checkNodeVersion(),
    stateDir: {
      ok: exists(paths.stateDir),
      path: paths.stateDir,
      message: exists(paths.stateDir) ? 'present' : 'missing',
    },
    // Presence only: doctor never opens the token file.
    discordToken: {
      ok: tokenSource !== 'missing',
      value: tokenSource,
    },
    legacyEnvFile: {
      ok: legacy.length === 0,
      value: legacy.length === 0 ? 'absent' : legacy.join(', '),
      message: legacy.length === 0 ? undefined : 'remove it; the bot refuses to start while it exists',
    },
    accessFile: {
      ok: exists(paths.accessFile),
      path: paths.accessFile,
      message: exists(paths.accessFile) ? 'present' : 'missing',
    },
    runner,
    relay: {
      ok: true,
      value: relayPid ? `running (pid ${relayPid})` : 'not running',
    },
  }

  return {
    ok:
      checks.node.ok &&
      checks.discordToken.ok &&
      checks.legacyEnvFile.ok &&
      checks.accessFile.ok &&
      checks.runner.ok,
    checks,
  }
}

function checkRunnerConfig(env: NodeJS.ProcessEnv): DoctorCheck {
  try {
    const options = runnerOptionsFromEnv(env)
    return {
      ok: true,
      value: options.runnerUrl,
      message: `timeout ${options.timeoutMs}ms, resume ${options.resumeByChannel ? 'on' : 'off'}`,
    }
  } catch (err) {
    return { ok: false, message: err instanceof Error ? err.message : 'invalid' }
  }
}

export function formatDoctorReport(report: DoctorReport, json: boolean): string {
  if (json) return `${JSON.stringify(report, null, 2)}\n`

  return Object.entries(report.checks)
    .map(([key, check]) => {
      const status = check.ok ? 'ok' : 'warn'
      const value = check.value ?? check.path ?? check.message ?? ''
      const suffix = check.message && check.message !== value ? ` (${check.message})` : ''
      return `${key}: ${status}${value ? ` ${value}` : ''}${suffix}`
    })
    .join('\n')
    .concat('\n')
}

export function buildInviteUrl(clientId: string): string {
  if (!/^\d{5,25}$/.test(clientId)) {
    throw new Error('Discord client ID must be a numeric snowflake')
  }

  const params = new URLSearchParams({
    client_id: clientId,
    permissions: DISCORD_BOT_PERMISSIONS,
    scope: 'bot',
  })
  return `https://discord.com/oauth2/authorize?${params.toString()}`
}

function printHelp(): void {
  process.stdout.write(`agy-discord-mcp

Commands:
  mcp                     Run the Discord MCP server over stdio
  bot                     Run the Discord relay (sends prompts to agy-runner)
  access <command>        Manage local allowlist and pairing
  invite-url <client-id>  Print a Discord bot invite URL
  print-config [--npx]    Print an agy mcpServers JSON config snippet
  doctor [--json]         Show basic local configuration status

Run "agy-discord-mcp access help" for access commands.
`)
}

function printAccessHelp(): void {
  process.stdout.write(`agy-discord-mcp access commands:

  show
  reset
  pair <code>
  policy <pairing|allowlist|disabled>
  allow-user <discord-user-id>
  remove-user <discord-user-id>
  allow-channel <channel-id> --allow-user <user-id>... [--no-mention]
  remove-channel <channel-id>
  ack <emoji|off>
  mention-pattern <list|add|remove> [regex]
`)
}

function valuesAfter(args: string[], flag: string): string[] {
  const values: string[] = []
  for (let i = 0; i < args.length; i += 1) {
    if (args[i] === flag && args[i + 1]) {
      values.push(args[i + 1])
      i += 1
    }
  }
  return values
}

function checkNodeVersion(): DoctorCheck {
  const major = Number.parseInt(process.versions.node.split('.')[0] ?? '0', 10)
  return {
    ok: Number.isFinite(major) && major >= 20,
    value: process.version,
    message: major >= 20 ? undefined : 'Node.js 20 or newer is required',
  }
}

function exists(path: string): boolean {
  try {
    accessSync(path, constants.F_OK)
    return true
  } catch {
    return false
  }
}

if (isDirectRun()) {
  main().catch(err => {
    process.stderr.write(`${err instanceof Error ? err.message : String(err)}\n`)
    process.exit(1)
  })
}

export function isDirectRun(entry = process.argv[1], moduleUrl = import.meta.url): boolean {
  if (!entry) return false
  return canonicalPath(entry) === canonicalPath(fileURLToPath(moduleUrl))
}

function canonicalPath(path: string): string {
  const resolved = resolve(path)
  try {
    return realpathSync(resolved)
  } catch {
    return resolved
  }
}
