import { describe, expect, it } from 'vitest'
import { formatDuration, parseControlCommand } from '../src/control.js'

describe('parseControlCommand', () => {
  it('recognizes bare ! and / commands, case-insensitively', () => {
    expect(parseControlCommand('!status')).toBe('status')
    expect(parseControlCommand('/STOP')).toBe('stop')
    expect(parseControlCommand('  !new  ')).toBe('new')
    expect(parseControlCommand('!help')).toBe('help')
  })

  it('maps aliases', () => {
    expect(parseControlCommand('!cancel')).toBe('stop')
    expect(parseControlCommand('!reset')).toBe('new')
  })

  it('ignores leading user and role mentions', () => {
    expect(parseControlCommand('<@123456789> !stop')).toBe('stop')
    expect(parseControlCommand('<@!123456789><@&42> /status')).toBe('status')
  })

  it('treats anything longer than the bare command as a normal prompt', () => {
    expect(parseControlCommand('!stop the server please')).toBeUndefined()
    expect(parseControlCommand('status')).toBeUndefined()
    expect(parseControlCommand('!unknown')).toBeUndefined()
    expect(parseControlCommand('hello <@1> !stop')).toBeUndefined()
    expect(parseControlCommand('')).toBeUndefined()
  })
})

describe('formatDuration', () => {
  it('formats seconds, minutes and hours', () => {
    expect(formatDuration(4_200)).toBe('4s')
    expect(formatDuration(192_000)).toBe('3m 12s')
    expect(formatDuration(3_900_000)).toBe('1h 5m')
    expect(formatDuration(-5)).toBe('0s')
  })
})
