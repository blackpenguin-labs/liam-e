import { afterEach, expect, test } from 'bun:test'
import { createMemoryHistory, createRootRoute, createRoute, createRouter, RouterProvider } from '@tanstack/react-router'
import { render, waitFor } from '@testing-library/react'
import { readFileSync } from 'node:fs'
import { RootDocument } from '../shell/RootDocument'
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

test('the root route sets ambient at app start, before any audio code runs', async () => {
  const session = install('playback')
  // routes/__root.tsx itself cannot be imported here: it pulls in Vite-only modules (?worker&url,
  // ?url, import.meta.glob) that bun's test runner cannot load. It renders src/shell/RootDocument.tsx
  // as its shellComponent, and the router renders a root route's shellComponent around the matched
  // content, so render the document exactly that way. Removing the initAudioSession() call from the
  // document fails this test; so does unwiring it in routes/__root.tsx (guarded below).
  const root = createRootRoute({ shellComponent: RootDocument })
  const index = createRoute({ getParentRoute: () => root, path: '/', component: () => <p>app</p> })
  const router = createRouter({ routeTree: root.addChildren([index]), history: createMemoryHistory() })
  render(<RouterProvider router={router} />)
  await waitFor(() => expect(session.type).toBe('ambient'))
  const source = readFileSync(new URL('../routes/__root.tsx', import.meta.url), 'utf8')
  expect(source).toMatch(/shellComponent[^]*?<RootDocument/u)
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
