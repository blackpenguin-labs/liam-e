import { expect, test } from 'bun:test'
import { createTypewriter } from './typewriter'

function manualClock() {
  let fn: (() => void) | undefined
  return {
    schedule: { set(f: () => void, ms: number) { expect(ms).toBe(24); fn = f; return f }, clear() { fn = undefined } },
    pending: () => fn !== undefined,
    tick() { const next = fn!; fn = undefined; next() },
  }
}

test('reveals a small buffer three code points per tick and finish waits', async () => {
  const clock = manualClock()
  let text = '', finished = false
  const writer = createTypewriter({ onText: value => { text = value }, schedule: clock.schedule })
  writer.push('😀'.repeat(24))
  void writer.finish().then(() => { finished = true })
  for (let i = 1; i <= 8; i++) { clock.tick(); expect(Array.from(text)).toHaveLength(i * 3); if (i < 8) expect(finished).toBe(false) }
  await Promise.resolve(); expect(finished).toBe(true)
})
test('catches up with a large backlog within 1.5 seconds of ticks', async () => {
  const clock = manualClock()
  let text = ''
  const writer = createTypewriter({ onText: value => { text = value }, schedule: clock.schedule })
  writer.push('a'.repeat(2000))
  let ticks = 0, largest = 0
  while (clock.pending()) { const before = text.length; clock.tick(); ticks++; largest = Math.max(largest, text.length - before) }
  // About a line at most, never a whole paragraph at once (DESIGN.md, flow of an answer).
  expect(largest).toBeLessThanOrEqual(60)
  expect(text).toHaveLength(2000)
  expect(ticks * 24).toBeLessThanOrEqual(1500)
  await writer.finish()
})
test('cancel stops a backlog', () => {
  const clock = manualClock()
  let text = ''
  const writer = createTypewriter({ onText: value => { text = value }, schedule: clock.schedule })
  writer.push('a'.repeat(2000))
  clock.tick()
  const shown = text.length
  writer.cancel(); writer.push('b')
  expect(clock.pending()).toBe(false)
  expect(text).toHaveLength(shown)
})
test('reduced motion emits immediately; flush and cancel settle', async () => {
  let text = ''
  const writer = createTypewriter({ reducedMotion: true, onText: value => { text = value } })
  writer.push('abc'); expect(text).toBe('abc'); await writer.finish()
  writer.cancel(); writer.push('x'); expect(text).toBe('abc')
  const next = createTypewriter({ onText: value => { text = value } }); next.push('hello'); const done = next.finish(); next.flushNow(); await done; expect(text).toBe('hello')
})
