import { describe, expect, it } from 'vitest'
import { splitDiscordText } from '../src/chunk.js'
import { isSafeMentionPattern } from '../src/discord.js'

describe('splitDiscordText', () => {
  it('keeps short text intact', () => {
    expect(splitDiscordText('hello')).toEqual(['hello'])
  })

  it('splits long text under the Discord limit', () => {
    const chunks = splitDiscordText('a'.repeat(4500), 2000, 'length')
    expect(chunks).toHaveLength(3)
    expect(chunks.every(chunk => chunk.length <= 2000)).toBe(true)
    expect(chunks.join('')).toBe('a'.repeat(4500))
  })

  it('prefers newline boundaries when available', () => {
    const text = `${'a'.repeat(900)}\n\n${'b'.repeat(900)}\n\n${'c'.repeat(900)}`
    const chunks = splitDiscordText(text, 1900, 'newline')
    expect(chunks).toHaveLength(2)
    expect(chunks[0].endsWith('b'.repeat(900))).toBe(true)
  })

  it('drops the boundary space so continuation chunks do not start with one', () => {
    const text = `${'a'.repeat(1000)} ${'b'.repeat(1000)}`
    const chunks = splitDiscordText(text, 1500, 'newline')
    expect(chunks).toHaveLength(2)
    expect(chunks[0]).toBe('a'.repeat(1000))
    expect(chunks[1]).toBe('b'.repeat(1000))
  })
})

describe('isSafeMentionPattern', () => {
  it('allows simple mention aliases', () => {
    expect(isSafeMentionPattern('\\bcodex\\b')).toBe(true)
    expect(isSafeMentionPattern('hey\\s+bot')).toBe(true)
  })

  it('rejects common catastrophic-backtracking shapes', () => {
    expect(isSafeMentionPattern('(a+)+$')).toBe(false)
    expect(isSafeMentionPattern('(a|a)+$')).toBe(false)
    expect(isSafeMentionPattern('(.*a){20}$')).toBe(false)
  })
})
