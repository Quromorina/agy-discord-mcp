import { lstatSync, readFileSync } from 'node:fs'
import { homedir } from 'node:os'
import { join } from 'node:path'
import type { StatePaths } from './types.js'

export const DEFAULT_TOKEN_FILE = '/run/secrets/discord_bot_token'

// Earlier versions kept the bot token in a `.env` file inside the state
// directory. This build never reads or writes that file; finding one means the
// token is sitting somewhere the bridge no longer protects, so refuse to start.
export function legacyEnvFiles(paths: StatePaths, home: string = homedir()): string[] {
  const candidates = [paths.envFile, join(home, '.agy', 'discord', '.env')]
  return candidates.filter((path, index) => candidates.indexOf(path) === index)
}

export function assertNoLegacyEnvFile(paths: StatePaths, home: string = homedir()): void {
  for (const path of legacyEnvFiles(paths, home)) {
    if (pathExists(path)) {
      throw new Error(
        `Refusing to start: ${path} exists. This build does not use a token .env file; ` +
          'move the token into the Docker secret file and remove the .env file.',
      )
    }
  }
}

// Read the bot token into memory. The secret file wins; DISCORD_BOT_TOKEN in
// the environment is the fallback and is removed from process.env once read so
// nothing started later can inherit it.
export function loadBotToken(env: NodeJS.ProcessEnv = process.env): string {
  const file = env.DISCORD_BOT_TOKEN_FILE?.trim() || DEFAULT_TOKEN_FILE
  let token = ''
  try {
    token = readFileSync(file, 'utf8').trim()
  } catch (err) {
    const code = (err as NodeJS.ErrnoException).code
    if (code !== 'ENOENT') {
      throw new Error(`Discord bot token file is not readable: ${file} (${code ?? 'error'})`)
    }
  }

  if (!token) token = env.DISCORD_BOT_TOKEN?.trim() ?? ''
  delete env.DISCORD_BOT_TOKEN

  if (!token) {
    throw new Error(
      `Discord bot token not found. Provide it as a secret file at ${file} ` +
        '(DISCORD_BOT_TOKEN_FILE) or in DISCORD_BOT_TOKEN.',
    )
  }
  if (/\s/.test(token)) {
    throw new Error(`Discord bot token in ${file} must be a single line without spaces.`)
  }
  return token
}

function pathExists(path: string): boolean {
  try {
    lstatSync(path)
    return true
  } catch (err) {
    // Anything other than "not there" (e.g. EACCES) means something is there.
    return (err as NodeJS.ErrnoException).code !== 'ENOENT'
  }
}
