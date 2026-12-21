import { afterEach, expect, test } from 'bun:test'
import { readFileSync } from 'node:fs'
import { initAudioSession, setAudioSessionType, type AudioSessionType } from './session'

// Bun runs every test file in one process, so the fake must not leak into the next file. The whole
// existing component suite also runs without the API and proves that nothing throws where it is missing.
afterEach(() => { delete (navigator as { audioSession?: unknown }).audioSession })

function install(type: AudioSessionType): { type: AudioSessionType } {
  const session = { type }
  Object.defineProperty(navigator, 'audioSession', { configurable: true, value: session })
  return session
}

test('app start sets the audio session to ambient, so a Home Screen web app does not interrupt other audio', () => {
  const session = install('playback')
  initAudioSession()
  expect(session.type).toBe('ambient')
})

test('the root route sets ambient at app start, before any audio code runs', () => {
  const source = readFileSync(new URL('../routes/__root.tsx', import.meta.url), 'utf8')
  expect(source).toMatch(/import \{ initAudioSession \} from "\.\.\/audio\/session"/)
  // The import alone is not enough: the root route must actually call initAudioSession().
  expect(source).toContain('initAudioSession()')
})

test('each audio action sets its type on the session', () => {
  const session = install('ambient')
  setAudioSessionType('play-and-record')
  expect(session.type).toBe('play-and-record')
  setAudioSessionType('playback')
  expect(session.type).toBe('playback')
  setAudioSessionType('ambient')
  expect(session.type).toBe('ambient')
})

test('nothing happens and nothing throws where the API is missing', () => {
  expect(() => { initAudioSession(); setAudioSessionType('play-and-record'); setAudioSessionType('playback') }).not.toThrow()
  Object.defineProperty(navigator, 'audioSession', { configurable: true, value: undefined })
  expect(() => { initAudioSession(); setAudioSessionType('playback') }).not.toThrow()
})

test('a setter that refuses the type does not break the audio action', () => {
  Object.defineProperty(navigator, 'audioSession', { configurable: true, value: {
    get type(): AudioSessionType { return 'ambient' },
    set type(_value: AudioSessionType) { throw new DOMException('refused', 'NotAllowedError') },
  } })
  expect(() => { initAudioSession(); setAudioSessionType('play-and-record'); setAudioSessionType('playback') }).not.toThrow()
})
