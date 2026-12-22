import { mkdirSync, mkdtempSync, rmSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { afterEach, beforeEach, describe, expect, it } from 'vitest'
import { assertNoLegacyEnvFile, legacyEnvFiles, loadBotToken } from '../src/secret.js'
import { getStatePaths } from '../src/state.js'

describe('bot token handling', () => {
  let dir = ''

  beforeEach(() => {
    dir = mkdtempSync(join(tmpdir(), 'agy-secret-'))
  })
  afterEach(() => {
    rmSync(dir, { recursive: true, force: true })
  })

  it('reads the token from the secret file and trims the trailing newline', () => {
    const file = join(dir, 'token')
    writeFileSync(file, 'file-token\n')
    expect(loadBotToken({ DISCORD_BOT_TOKEN_FILE: file })).toBe('file-token')
  })

  it('prefers the secret file and always clears DISCORD_BOT_TOKEN from the environment', () => {
    const file = join(dir, 'token')
    writeFileSync(file, 'file-token')
    const env: NodeJS.ProcessEnv = { DISCORD_BOT_TOKEN_FILE: file, DISCORD_BOT_TOKEN: 'env-token' }
    expect(loadBotToken(env)).toBe('file-token')
    expect(env.DISCORD_BOT_TOKEN).toBeUndefined()
  })

  it('falls back to the environment when there is no secret file, then clears it', () => {
    const env: NodeJS.ProcessEnv = {
      DISCORD_BOT_TOKEN_FILE: join(dir, 'missing'),
      DISCORD_BOT_TOKEN: 'env-token',
    }
    expect(loadBotToken(env)).toBe('env-token')
    expect(env.DISCORD_BOT_TOKEN).toBeUndefined()
  })

  it('fails without a token, and never echoes a malformed one', () => {
    expect(() => loadBotToken({ DISCORD_BOT_TOKEN_FILE: join(dir, 'missing') })).toThrow(
      /token not found/,
    )
    const file = join(dir, 'token')
    writeFileSync(file, 'two words')
    let message = ''
    try {
      loadBotToken({ DISCORD_BOT_TOKEN_FILE: file })
    } catch (err) {
      message = (err as Error).message
    }
    expect(message).toMatch(/single line/)
    expect(message).not.toContain('two words')
  })

  it('refuses to start while a legacy .env file exists in the state dir or under ~/.agy/discord', () => {
    const home = join(dir, 'home')
    const paths = getStatePaths(join(dir, 'state'))
    mkdirSync(join(home, '.agy', 'discord'), { recursive: true })
    mkdirSync(paths.stateDir)
    expect(legacyEnvFiles(paths, home)).toEqual([
      join(paths.stateDir, '.env'),
      join(home, '.agy', 'discord', '.env'),
    ])
    expect(() => assertNoLegacyEnvFile(paths, home)).not.toThrow()

    writeFileSync(join(home, '.agy', 'discord', '.env'), '')
    expect(() => assertNoLegacyEnvFile(paths, home)).toThrow(/Refusing to start: .*\.env exists/)
    rmSync(join(home, '.agy', 'discord', '.env'))

    writeFileSync(paths.envFile, 'DISCORD_BOT_TOKEN=leftover\n')
    expect(() => assertNoLegacyEnvFile(paths, home)).toThrow(/Refusing to start: .*\.env exists/)
  })

  it('does not put the legacy file contents into the refusal message', () => {
    const paths = getStatePaths(dir)
    writeFileSync(paths.envFile, 'DISCORD_BOT_TOKEN=leftover-secret\n')
    let message = ''
    try {
      assertNoLegacyEnvFile(paths)
    } catch (err) {
      message = (err as Error).message
    }
    expect(message).toContain('Refusing to start')
    expect(message).not.toContain('leftover-secret')
  })
})
