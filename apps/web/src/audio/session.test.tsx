import { afterEach, expect, test } from 'bun:test'
import { QueryClient } from '@tanstack/react-query'
import { createMemoryHistory, createRoute, createRouter, RouterProvider } from '@tanstack/react-router'
import { render, waitFor } from '@testing-library/react'
import { Route } from '../routes/__root'
import { initAudioSession, setAudioSessionType, type AudioSessionType } from './session'

// Bun runs every test file in one process, so the fake must not leak into the next file. The whole
// existing component suite also runs without the API and proves that nothing throws where it is missing.
afterEach(() => { delete (navigator as { audioSession?: unknown }).audioSession })

function install(type: AudioSessionType): { type: AudioSessionType } {
  const session = { type }
  Object.defineProperty(navigator, 'audioSession', { configurable: true, value: session })
  return session
}

// The production Route is a module singleton and bun runs every test file in one process, so the
// test page is attached to it once for the whole file, not per test.
let pageAttached = false
const productionRouteTree = (): typeof Route => {
  if (!pageAttached) {
    pageAttached = true
    Route.addChildren([
      createRoute({ getParentRoute: () => Route, path: '/', component: () => <p>app</p> }),
    ])
  }
  return Route
}

test('app start sets the audio session to ambient, so a Home Screen web app does not interrupt other audio', () => {
  const session = install('playback')
  initAudioSession()
  expect(session.type).toBe('ambient')
})

test('the root route sets ambient at app start, before any audio code runs', async () => {
  const session = install('playback')
  // The production route itself, not a synthetic one: the document shell the router renders around
  // the matched page is `Route.options.shellComponent` from routes/__root.tsx, so removing it there
  // (or the initAudioSession() call in the document it renders) fails this test. The router's
  // RouteOptions type does not declare shellComponent (it is a root-route extension), hence the cast.
  const shell = (Route.options as typeof Route.options & { shellComponent?: unknown }).shellComponent
  expect(shell).toBeDefined()
  const router = createRouter({
    routeTree: productionRouteTree(),
    history: createMemoryHistory({ initialEntries: ['/'] }),
    context: { queryClient: new QueryClient(), landingPath: () => undefined },
  })
  render(<RouterProvider router={router} />)
  await waitFor(() => expect(session.type).toBe('ambient'))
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
