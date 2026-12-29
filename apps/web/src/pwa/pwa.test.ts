import { describe, expect, mock, test } from 'bun:test'
import { readFileSync } from 'node:fs'
import { createRequire } from 'node:module'
import { resolve } from 'node:path'
import { runInNewContext } from 'node:vm'

import { LOCALE_COOKIE } from '../i18n/locales'
import { registerServiceWorker, type VisibilityDocumentLike } from './register'
import { pushText, readPushMessage, setupServiceWorker, type WindowClientLike, type WorkerScopeLike } from './service-worker'
import { OPEN_TARGET_MESSAGE, openTargetOf, safeTarget } from './target'

const ORIGIN = 'https://mail.example.test'

function createScope(overrides: Partial<WorkerScopeLike> = {}) {
  const listeners = new Map<string, Array<(event: any) => void>>()
  const skipWaiting = mock(async () => {})
  const claim = mock(async () => {})
  const showNotification = mock(async (_title: string, _options: NotificationOptions) => {})
  const openWindow = mock(async (_url: string) => null)
  const windows: WindowClientLike[] = []
  const scope: WorkerScopeLike = {
    location: { origin: ORIGIN },
    navigator: { languages: ['en-US'] },
    clients: { claim, matchAll: async () => windows, openWindow },
    registration: { showNotification },
    skipWaiting,
    addEventListener(type, listener) {
      const list = listeners.get(type) ?? []
      list.push(listener)
      listeners.set(type, list)
    },
    ...overrides,
  }
  return { scope, listeners, skipWaiting, claim, showNotification, openWindow, windows }
}

/** Fire one event at the worker and wait for what it handed to `waitUntil`. */
async function dispatch(listeners: Map<string, Array<(event: any) => void>>, type: string, event: Record<string, unknown>): Promise<void> {
  const pending: Promise<unknown>[] = []
  for (const fn of listeners.get(type) ?? []) fn({ ...event, waitUntil: (promise: Promise<unknown>) => pending.push(promise) })
  expect(pending).toHaveLength(1)
  await Promise.all(pending)
}

const pushData = (value: unknown) => ({ json: () => value })

function pngDimensions(bytes: Uint8Array): { width: number; height: number; colorType: number } {
  const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength)
  return {
    width: view.getUint32(16),
    height: view.getUint32(20),
    colorType: bytes[25] ?? -1,
  }
}

describe('PWA service worker', () => {
  test('activates immediately on install and claims existing clients without CacheStorage', async () => {
    const { scope, listeners, skipWaiting, claim } = createScope()
    setupServiceWorker(scope)

    const installPromises: Promise<unknown>[] = []
    for (const fn of listeners.get('install') ?? []) {
      fn({ waitUntil: (promise: Promise<unknown>) => installPromises.push(promise) })
    }
    await Promise.all(installPromises)
    expect(skipWaiting).toHaveBeenCalledTimes(1)

    const activatePromises: Promise<unknown>[] = []
    for (const fn of listeners.get('activate') ?? []) {
      fn({ waitUntil: (promise: Promise<unknown>) => activatePromises.push(promise) })
    }
    await Promise.all(activatePromises)
    expect(claim).toHaveBeenCalledTimes(1)
  })

  test('ignores non-GET, non-navigation, cross-origin and /api requests', async () => {
    const fetcher = mock(async () => new Response('ok'))
    const { scope, listeners } = createScope()
    setupServiceWorker(scope, fetcher as unknown as typeof fetch)
    const [onFetch] = listeners.get('fetch') ?? []
    expect(onFetch).toBeDefined()

    const cases = [
      { method: 'POST', mode: 'navigate', url: 'https://mail.example.test/mail' },
      { method: 'GET', mode: 'cors', url: 'https://mail.example.test/api/v1/mail/summary' },
      { method: 'GET', mode: 'navigate', url: 'https://mail.example.test/api' },
      { method: 'GET', mode: 'navigate', url: 'https://mail.example.test/api/v1/mail/accounts/oauth/google/authorize' },
      { method: 'GET', mode: 'navigate', url: 'https://other.example.test/' },
    ]
    for (const request of cases) {
      let responded = false
      onFetch!({ request, respondWith: () => { responded = true } })
      expect(responded).toBe(false)
    }
    expect(fetcher).not.toHaveBeenCalled()
  })

  test('passes through HTTP responses including auth redirects and server errors', async () => {
    const redirectResponse = new Response(null, { status: 302, headers: { Location: 'https://auth.example.test/login' } })
    const fetcher = mock(async () => redirectResponse)
    const { scope, listeners } = createScope()
    setupServiceWorker(scope, fetcher as unknown as typeof fetch)
    const [onFetch] = listeners.get('fetch') ?? []

    let promise: Promise<Response> | undefined
    onFetch!({
      request: { method: 'GET', mode: 'navigate', url: 'https://mail.example.test/mail/123' },
      respondWith: (p: Promise<Response>) => { promise = p },
    })
    const result = await promise
    expect(result).toBe(redirectResponse)
  })

  test('synthesizes safe-area-aware no-store offline HTML on network failure using cookie or language fallback', async () => {
    const fetcher = mock(async () => { throw new TypeError('network down') })
    const { scope, listeners } = createScope({
      navigator: { languages: [], language: 'de-DE' },
      cookieStore: { get: async (name: string) => (name === LOCALE_COOKIE ? { value: 'en' } : undefined) },
    })
    setupServiceWorker(scope, fetcher as unknown as typeof fetch)
    const [onFetch] = listeners.get('fetch') ?? []

    let enPromise: Promise<Response> | undefined
    onFetch!({
      request: { method: 'GET', mode: 'navigate', url: 'https://mail.example.test/mail' },
      respondWith: (p: Promise<Response>) => { enPromise = p },
    })
    const enRes = await enPromise!
    expect(enRes.status).toBe(503)
    expect(enRes.headers.get('Cache-Control')).toBe('no-store')
    expect(enRes.headers.get('Content-Type')).toContain('text/html')
    const enHtml = await enRes.text()
    expect(enHtml).toContain('<html lang="en">')
    expect(enHtml).toContain('viewport-fit=cover')
    expect(enHtml).toContain('env(safe-area-inset-bottom)')
    expect(enHtml).toContain('min-height: 44px')
    expect(enHtml).toContain('You’re offline')

    const deSetup = createScope({
      navigator: { languages: [], language: 'de-AT' },
      cookieStore: undefined,
    })
    setupServiceWorker(deSetup.scope, fetcher as unknown as typeof fetch)
    let dePromise: Promise<Response> | undefined
    deSetup.listeners.get('fetch')![0]!({
      request: { method: 'GET', mode: 'navigate', url: 'https://mail.example.test/' },
      respondWith: (p: Promise<Response>) => { dePromise = p },
    })
    const deHtml = await (await dePromise!).text()
    expect(deHtml).toContain('<html lang="de">')
    expect(deHtml).toContain('Du bist offline')
  })

  test('a push shows a generic notification: the kind and the count, in the app language', async () => {
    const { scope, listeners, showNotification } = createScope({
      navigator: { languages: [], language: 'en-GB' },
      cookieStore: { get: async (name: string) => (name === LOCALE_COOKIE ? { value: 'de' } : undefined) },
    })
    setupServiceWorker(scope)
    await dispatch(listeners, 'push', { data: pushData({ v: 1, kind: 'account_auth_expired', count: 1, target: '/accounts', tag: 'account_auth_expired' }) })
    expect(showNotification).toHaveBeenCalledTimes(1)
    const [title, options] = showNotification.mock.calls[0]!
    expect(title).toBe('liam-e')
    expect(options).toEqual({
      body: 'Für ein Konto ist eine neue Anmeldung nötig.', tag: 'account_auth_expired', lang: 'de', icon: '/app-192.png', data: { target: '/accounts' },
    })

    const english = createScope()
    setupServiceWorker(english.scope)
    await dispatch(english.listeners, 'push', { data: pushData({ v: 1, kind: 'account_auth_expired', count: 3, target: '/notifications', tag: 'account_auth_expired' }) })
    expect(english.showNotification.mock.calls[0]![1]).toMatchObject({ body: '3 accounts need a new sign-in.', lang: 'en', data: { target: '/notifications' } })
  })

  test('a push names what it is about only when the message carries it, and only for a single entry', () => {
    const one = readPushMessage(pushData({ kind: 'account_auth_expired', count: 1, target: '/accounts', subject: 'Work' }), ORIGIN)
    expect(pushText('en', one)).toBe('“Work” needs a new sign-in.')
    expect(pushText('de', one)).toBe('Für „Work“ ist eine neue Anmeldung nötig.')
    const several = readPushMessage(pushData({ kind: 'account_auth_expired', count: 2, target: '/notifications', subject: 'Work' }), ORIGIN)
    expect(pushText('en', several)).toBe('2 accounts need a new sign-in.')
    expect(pushText('en', readPushMessage(pushData({ kind: 'test', count: 1 }), ORIGIN))).toBe('This is what a notification from liam-e looks like.')
  })

  test('a push the worker cannot read or does not know still shows a neutral notification', async () => {
    const { scope, listeners, showNotification } = createScope()
    setupServiceWorker(scope)
    await dispatch(listeners, 'push', { data: null })
    await dispatch(listeners, 'push', { data: { json: () => { throw new SyntaxError('not JSON') } } })
    await dispatch(listeners, 'push', { data: pushData({ kind: 'later_kind', count: 4, target: 'https://other.example.test/', tag: '' }) })
    await dispatch(listeners, 'push', { data: pushData({ kind: 'toString', count: -2 }) })
    expect(showNotification.mock.calls.map(([, options]) => [options.body, options.tag, (options.data as { target: string }).target])).toEqual([
      ['Something new happened.', 'unknown', '/notifications'],
      ['Something new happened.', 'unknown', '/notifications'],
      ['There are 4 new notifications.', 'later_kind', '/notifications'],
      ['Something new happened.', 'toString', '/notifications'],
    ])
  })

  test('a target stays inside the app', () => {
    // The last one is the target of an important-mail notification, search parameters included.
    for (const target of ['/accounts', '/notifications', '/settings/notifications', '/mail/abc?x=1', '/settings/audio#le-voices-title', '/apiary', '/mail?account=%5B%22acc-1%22%5D&unread=true&important=true']) expect(safeTarget(target, ORIGIN)).toBe(target)
    for (const target of ['https://other.example.test/', '//other.example.test/', '/\\other.example.test', 'accounts', '', '/api', '/api/v1/mail/summary', 7, null, undefined, `/${'a'.repeat(300)}`]) {
      expect(safeTarget(target, ORIGIN)).toBe('/notifications')
    }
  })

  test('a target is judged by the origin and path the browser makes of it, not by its text', () => {
    // The URL parser drops tabs and line breaks, so each of these is another origin once parsed.
    for (const target of ['/\t/other.example.test/', '/\n/other.example.test/', '/\t\\other.example.test/', '/\r\n/other.example.test/x']) {
      expect(new URL(target, ORIGIN).origin).not.toBe(ORIGIN)
      expect(safeTarget(target, ORIGIN)).toBe('/notifications')
    }
    // Dot segments, escapes and a line break hide the API path only from a check on the text.
    for (const target of ['/./api/v1/mail/summary', '/mail/../api/v1/mail/summary', '/mail/%2e%2e/api', '/%61pi/v1/mail/summary', '/a\tpi/v1/mail/summary', '/api?x=1', '/api#x', '/%E0%A4%A/x']) {
      expect(safeTarget(target, ORIGIN)).toBe('/notifications')
    }
    // What comes back is the parsed path: nothing the parser removed or resolved survives.
    expect(safeTarget('/mail/../accounts', ORIGIN)).toBe('/accounts')
    expect(safeTarget('/acc\tounts?x=1#top', ORIGIN)).toBe('/accounts?x=1#top')
  })

  test('a target whose parsed path begins with two slashes is refused', () => {
    // Each stays on the app's origin when parsed once, but its path would name another host when
    // that path is used as a URL again, as the router and `openWindow` do.
    for (const target of ['/.//other.example.test/', '/..//other.example.test/x', '/%2e//other.example.test/', '/.\\/other.example.test/', '/mail/..//other.example.test/', '/./\t/other.example.test/']) {
      const parsed = new URL(target, ORIGIN)
      expect(parsed.origin).toBe(ORIGIN)
      expect(new URL(parsed.pathname, ORIGIN).origin).not.toBe(ORIGIN)
      expect(safeTarget(target, ORIGIN)).toBe('/notifications')
    }
    // A double slash further down names no host and stays.
    expect(safeTarget('/mail//abc', ORIGIN)).toBe('/mail//abc')
  })

  test('a click brings an open app window to the front and lets it go to the target itself', async () => {
    const { scope, listeners, windows, openWindow } = createScope()
    const steps: unknown[] = []
    windows.push(
      { url: 'https://other.example.test/', focus: async () => { steps.push('other') }, postMessage: () => { steps.push('other') } },
      { url: 'https://mail.example.test.other.example.test/', focus: async () => { steps.push('lookalike') }, postMessage: () => { steps.push('lookalike') } },
      { url: 'https://mail.example.test/chat/abc', focus: async () => { steps.push('focus') }, postMessage: message => { steps.push(message) } },
    )
    setupServiceWorker(scope)
    const close = mock(() => {})
    await dispatch(listeners, 'notificationclick', { notification: { close, data: { target: '/accounts' } } })
    expect(close).toHaveBeenCalledTimes(1)
    // No navigation or `openWindow` from the worker: the window keeps its document and what was typed in it.
    expect(steps).toEqual(['focus', { type: OPEN_TARGET_MESSAGE, target: '/accounts' }])
    expect(openWindow).not.toHaveBeenCalled()
  })

  test('a click while an open window is slow or fails to answer never falls back to openWindow', async () => {
    // A slow/waking page does not acknowledge, and a broken client throws on postMessage: neither
    // may trigger `clients.openWindow`, which a browser may reuse and replace the open window with.
    const silent = mock((_message: unknown) => {})
    const broken = mock((_message: unknown) => { throw new DOMException('gone', 'InvalidStateError') })
    for (const postMessage of [silent, broken]) {
      const { scope, listeners, windows, openWindow } = createScope()
      const focus = mock(async () => {})
      windows.push({ url: 'https://mail.example.test/chat/abc', focus, postMessage })
      setupServiceWorker(scope)
      await dispatch(listeners, 'notificationclick', { notification: { close: () => {}, data: { target: '/accounts' } } })
      expect(focus).toHaveBeenCalledTimes(1)
      expect(postMessage).toHaveBeenCalledTimes(1)
      expect(openWindow).not.toHaveBeenCalled()
    }
    expect(silent.mock.calls).toEqual([[{ type: OPEN_TARGET_MESSAGE, target: '/accounts' }]])

    // When one open window throws on postMessage, another open app window takes the target instead of openWindow.
    const { scope, listeners, windows, openWindow } = createScope()
    const received: unknown[] = []
    windows.push(
      { url: 'https://mail.example.test/chat/abc', focused: true, focus: async () => {}, postMessage: () => { throw new DOMException('gone', 'InvalidStateError') } },
      { url: 'https://mail.example.test/mail', visibilityState: 'visible', focus: async () => {}, postMessage: message => { received.push(message) } },
    )
    setupServiceWorker(scope)
    await dispatch(listeners, 'notificationclick', { notification: { close: () => {}, data: { target: '/accounts' } } })
    expect(received).toEqual([{ type: OPEN_TARGET_MESSAGE, target: '/accounts' }])
    expect(openWindow).not.toHaveBeenCalled()
  })

  test('a click prefers the window the owner is looking at', async () => {
    const { scope, listeners, windows, openWindow } = createScope()
    const asked: string[] = []
    const client = (name: string, state: Partial<WindowClientLike>): WindowClientLike => ({ url: `https://mail.example.test/${name}`, focus: async () => {}, postMessage: () => { asked.push(name) }, ...state })
    windows.push(client('hidden', { visibilityState: 'hidden' }), client('visible', { visibilityState: 'visible' }), client('focused', { visibilityState: 'visible', focused: true }))
    setupServiceWorker(scope)
    for (let round = 0; round < 3; round += 1) {
      await dispatch(listeners, 'notificationclick', { notification: { close: () => {}, data: { target: '/accounts' } } })
      windows.pop()
    }
    expect(asked).toEqual(['focused', 'visible', 'hidden'])
    expect(openWindow).not.toHaveBeenCalled()
  })

  test('a failed focus never falls back to openWindow while an app window exists', async () => {
    // Only one app window, and `focus()` rejects: still post to it and never call `openWindow`.
    const stuck = createScope()
    const asked = mock((_message: unknown) => {})
    stuck.windows.push({ url: 'https://mail.example.test/', focus: async () => { throw new TypeError('not allowed') }, postMessage: asked })
    setupServiceWorker(stuck.scope)
    await dispatch(stuck.listeners, 'notificationclick', { notification: { close: () => {}, data: { target: '/accounts' } } })
    expect(asked.mock.calls).toEqual([[{ type: OPEN_TARGET_MESSAGE, target: '/accounts' }]])
    expect(stuck.openWindow).not.toHaveBeenCalled()

    // Two app windows where the preferred one cannot focus: focus and message the other one alone.
    const multi = createScope()
    const firstAsked = mock((_message: unknown) => {})
    const secondSteps: unknown[] = []
    multi.windows.push(
      { url: 'https://mail.example.test/chat/1', focused: true, focus: async () => { throw new TypeError('not allowed') }, postMessage: firstAsked },
      { url: 'https://mail.example.test/mail', visibilityState: 'visible', focus: async () => { secondSteps.push('focus') }, postMessage: message => { secondSteps.push(message) } },
    )
    setupServiceWorker(multi.scope)
    await dispatch(multi.listeners, 'notificationclick', { notification: { close: () => {}, data: { target: '/accounts' } } })
    expect(firstAsked).not.toHaveBeenCalled()
    expect(secondSteps).toEqual(['focus', { type: OPEN_TARGET_MESSAGE, target: '/accounts' }])
    expect(multi.openWindow).not.toHaveBeenCalled()

    // Both focus and postMessage fail on the existing window: settle cleanly without calling `openWindow`.
    const failed = createScope()
    failed.windows.push({
      url: 'https://mail.example.test/',
      focus: async () => { throw new TypeError('not allowed') },
      postMessage: () => { throw new DOMException('gone', 'InvalidStateError') },
    })
    setupServiceWorker(failed.scope)
    await dispatch(failed.listeners, 'notificationclick', { notification: { close: () => {}, data: { target: '/accounts' } } })
    expect(failed.openWindow).not.toHaveBeenCalled()
  })

  test('without an open app window, a click opens the target directly', async () => {
    const closed = createScope()
    setupServiceWorker(closed.scope)
    await dispatch(closed.listeners, 'notificationclick', { notification: { close: () => {}, data: { target: '/accounts' } } })
    expect(closed.openWindow.mock.calls).toEqual([['https://mail.example.test/accounts']])

    // Other-origin windows do not count as an open app window.
    const foreign = createScope()
    foreign.windows.push(
      { url: 'https://other.example.test/', focus: async () => {}, postMessage: () => {} },
      { url: 'https://mail.example.test.other.example.test/', focus: async () => {}, postMessage: () => {} },
    )
    setupServiceWorker(foreign.scope)
    await dispatch(foreign.listeners, 'notificationclick', { notification: { close: () => {}, data: { target: '/accounts' } } })
    expect(foreign.openWindow.mock.calls).toEqual([['https://mail.example.test/accounts']])
  })

  test('the page reads a target only from the worker’s own message and checks it again', () => {
    expect(openTargetOf({ type: OPEN_TARGET_MESSAGE, target: '/accounts?x=1' }, ORIGIN)).toBe('/accounts?x=1')
    for (const target of ['https://other.example.test/', '/\t/other.example.test/', '/mail/../api/v1/mail/summary', undefined]) {
      expect(openTargetOf({ type: OPEN_TARGET_MESSAGE, target }, ORIGIN)).toBe('/notifications')
    }
    for (const data of [null, 'text', 7, {}, { target: '/accounts' }, { type: 'other', target: '/accounts' }]) expect(openTargetOf(data, ORIGIN)).toBeUndefined()
  })

  test('a click never leaves the app, whatever the notification carries', async () => {
    for (const data of [{ target: 'https://other.example.test/' }, { target: '/api/v1/mail/summary' }, {}, null, 'text']) {
      const { scope, listeners, openWindow } = createScope()
      setupServiceWorker(scope)
      await dispatch(listeners, 'notificationclick', { notification: { close: () => {}, data } })
      expect(openWindow.mock.calls).toEqual([['https://mail.example.test/notifications']])
    }
  })

  test('service worker source never reads or writes CacheStorage', () => {
    const source = readFileSync(resolve(import.meta.dir, 'service-worker.ts'), 'utf8')
    expect(source).not.toMatch(/\bcaches\b/u)
  })

  test('service worker source never navigates a window', () => {
    // `WindowClient.navigate` reloads the document and with it everything typed but not sent.
    const source = readFileSync(resolve(import.meta.dir, 'service-worker.ts'), 'utf8')
    expect(source).not.toMatch(/\.navigate\(/u)
  })
})

describe('PWA bootstrap & manifest', () => {
  test('registerServiceWorker uses updateViaCache: none and checks updates on foreground resume', async () => {
    let time = 100_000
    const update = mock(async () => {})
    const register = mock(async () => ({ update }))
    const visibilityListeners = new Set<() => void>()
    let state: DocumentVisibilityState = 'hidden'
    const doc: VisibilityDocumentLike = {
      get visibilityState() { return state },
      addEventListener(_type, fn) { visibilityListeners.add(fn) },
      removeEventListener(_type, fn) { visibilityListeners.delete(fn) },
    }

    const dispose = registerServiceWorker('/service-worker.js', {
      container: { register },
      doc,
      now: () => time,
      throttleMs: 60_000,
    })
    await Promise.resolve()

    expect(register).toHaveBeenCalledWith('/service-worker.js', { updateViaCache: 'none' })
    state = 'visible'
    for (const fn of visibilityListeners) fn()
    expect(update).toHaveBeenCalledTimes(0)

    time += 60_000
    for (const fn of visibilityListeners) fn()
    expect(update).toHaveBeenCalledTimes(1)

    dispose()
    expect(visibilityListeners.size).toBe(0)
  })

  test('manifest separates any and maskable icons backed by opaque PNG assets', () => {
    const publicDir = resolve(import.meta.dir, '../../public')
    const manifest = JSON.parse(readFileSync(resolve(publicDir, 'manifest.webmanifest'), 'utf8')) as {
      id: string
      name: string
      short_name: string
      start_url: string
      scope: string
      display: string
      icons: Array<{ src: string; sizes: string; type: string; purpose: string }>
    }

    expect(manifest.id).toBe('/')
    expect(manifest.start_url).toBe('/')
    expect(manifest.scope).toBe('/')
    expect(manifest.display).toBe('standalone')
    expect(manifest.icons.some(icon => icon.purpose.includes(' '))).toBe(false)
    expect(manifest.icons.some(icon => icon.purpose === 'any' && icon.sizes === '192x192')).toBe(true)
    expect(manifest.icons.some(icon => icon.purpose === 'any' && icon.sizes === '512x512')).toBe(true)
    expect(manifest.icons.some(icon => icon.purpose === 'maskable' && icon.sizes === '192x192')).toBe(true)
    expect(manifest.icons.some(icon => icon.purpose === 'maskable' && icon.sizes === '512x512')).toBe(true)

    for (const [file, size] of [['app-180.png', 180], ['app-192.png', 192], ['app-512.png', 512]] as const) {
      const info = pngDimensions(readFileSync(resolve(publicDir, file)))
      expect(info.width).toBe(size)
      expect(info.height).toBe(size)
      expect(info.colorType).toBe(2) // Opaque RGB PNG without alpha channel
    }
  })

  test('root head includes PWA bootstrap meta tags, viewport-fit, interactive-widget and credentials manifest', () => {
    const rootSource = readFileSync(resolve(import.meta.dir, '../routes/__root.tsx'), 'utf8')
    expect(rootSource).toContain('viewport-fit=cover')
    expect(rootSource).toContain('interactive-widget=resizes-content')
    expect(rootSource).toContain('apple-mobile-web-app-capable')
    expect(rootSource).toContain('mobile-web-app-capable')
    expect(rootSource).toContain('apple-mobile-web-app-title')
    expect(rootSource).toContain('crossOrigin: "use-credentials"')
    expect(rootSource).toContain('rel: "apple-touch-icon"')
  })
})

describe('PWA matrix case 6 diagnostics (#286)', () => {
  const require = createRequire(import.meta.url)
  const { describeTabWorkers, formatControllerChangeFailure } = require('../../../../tests/pwa_matrix.cjs') as {
    describeTabWorkers: (tab: { evaluate: (probe: (ms: number) => unknown, ms: number) => Promise<unknown> }, timeoutMs?: number) => Promise<unknown>
    formatControllerChangeFailure: (
      tab1Change: { changed: boolean; candidateRedundant: boolean; updateFailure: string | null; waited: number },
      workers1: unknown,
      tab2Change: { changed: boolean; candidateRedundant: boolean; updateFailure: string | null; waited: number },
      workers2: unknown,
      v2RequestsAtWaitEnd: number,
    ) => string
  }

  test('the matrix probe reports worker versions and falls back to unknown', async () => {
    type Worker = { state: string; postMessage: (message: unknown, ports: MessagePort[]) => void }
    const probeRegistration = (registration: { installing: Worker | null; waiting: Worker | null; active: Worker | null } | undefined) =>
      describeTabWorkers({
        // Like Playwright, execute the serialized callback in a separate context.
        evaluate: async (probe, ms) => runInNewContext(`(${probe.toString()})(ms)`, {
          ms, MessageChannel, setTimeout, clearTimeout,
          navigator: { serviceWorker: { getRegistration: async () => registration } },
        }),
      }, 50)

    const v1 = { state: 'activated', postMessage: (_msg: unknown, ports?: MessagePort[]) => ports?.[0]?.postMessage('v1') }
    const v2 = { state: 'installing', postMessage: (_msg: unknown, ports?: MessagePort[]) => ports?.[0]?.postMessage('v2') }
    const silent = { state: 'activated', postMessage: () => {} }
    const unexpected = { state: 'waiting', postMessage: (_msg: unknown, ports?: MessagePort[]) => ports?.[0]?.postMessage('v99') }
    const throwing = { state: 'redundant', postMessage: () => { throw new Error('detached') } }

    expect(await probeRegistration(undefined)).toBeNull()
    expect(await probeRegistration({ installing: v2, waiting: null, active: v1 }))
      .toEqual({ installing: 'installing/v2', waiting: null, active: 'activated/v1' })
    expect(await probeRegistration({ installing: throwing, waiting: unexpected, active: silent }))
      .toEqual({ installing: 'redundant/unknown', waiting: 'waiting/unknown', active: 'activated/unknown' })
  })

  test('formatControllerChangeFailure always reports both tabs and v2 requests when either tab fails', () => {
    const tab2Timeout = formatControllerChangeFailure(
      { changed: true, candidateRedundant: false, updateFailure: null, waited: 120 },
      { installing: null, waiting: null, active: 'activated/v2' },
      { changed: false, candidateRedundant: false, updateFailure: null, waited: 15000 },
      { installing: null, waiting: null, active: 'activated/unknown' },
      2,
    )
    expect(tab2Timeout).toContain('tab 1: controller changed')
    expect(tab2Timeout).toContain('tab 2: no controllerchange within 15000 ms')
    expect(tab2Timeout).toContain('activated/unknown')
    expect(tab2Timeout).toContain('v2 worker requests at end of wait: 2')

    const tab1Redundant = formatControllerChangeFailure(
      { changed: false, candidateRedundant: true, updateFailure: null, waited: 400 },
      { installing: null, waiting: null, active: 'activated/v1' },
      { changed: false, candidateRedundant: false, updateFailure: 'update-rejected: boom', waited: 450 },
      'unknown',
      1,
    )
    expect(tab1Redundant).toContain('tab 1: candidate became redundant')
    expect(tab1Redundant).toContain('tab 2: update-rejected: boom')
    expect(tab1Redundant).toContain('(registration workers "unknown")')
    expect(tab1Redundant).toContain('v2 worker requests at end of wait: 1')
  })
})
