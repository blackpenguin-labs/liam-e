import { describe, expect, test } from 'bun:test'
import { writeAppBadge, type BadgeTarget } from './appBadge'

function fake(calls: string[], fail = false): BadgeTarget {
  const done = () => fail ? Promise.reject(new Error('NotAllowedError')) : Promise.resolve()
  return {
    setAppBadge: count => { calls.push(`set ${count}`); return done() },
    clearAppBadge: () => { calls.push('clear'); return done() },
  }
}

describe('app icon badge', () => {
  test('sets the count and clears at zero', () => {
    const calls: string[] = []
    writeAppBadge(1198, fake(calls))
    writeAppBadge(0, fake(calls))
    expect(calls).toEqual(['set 1198', 'clear'])
  })

  test('ignores a refusal and a browser without the API', async () => {
    const calls: string[] = []
    writeAppBadge(3, fake(calls, true))
    writeAppBadge(3, {})
    writeAppBadge(0, {})
    await Promise.resolve()
    expect(calls).toEqual(['set 3'])
  })
})
