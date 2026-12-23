import { join } from 'node:path'
import { describe, expect, it } from 'vitest'
import { channelOutboxDir } from '../src/images.js'

describe('channelOutboxDir', () => {
  it('appends the chat id as a subdirectory', () => {
    expect(channelOutboxDir('/out', '123456')).toBe(join('/out', '123456'))
  })

  it('sanitizes path-hostile chat ids', () => {
    expect(channelOutboxDir('/out', '../evil')).toBe(join('/out', '___evil'))
  })
})
