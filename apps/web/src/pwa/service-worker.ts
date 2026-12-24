/// <reference lib="webworker" />
import { browserLocale, isLocale, LOCALE_COOKIE, type Locale } from '../i18n/locales'
import { offline } from '../i18n/offline'
import { push } from '../i18n/push'

export interface WindowClientLike {
  url: string
  focus(): Promise<unknown>
  navigate(url: string): Promise<unknown>
}

export interface WorkerScopeLike {
  location: { origin: string }
  navigator: { languages?: readonly string[]; language?: string }
  cookieStore?: { get(name: string): Promise<{ value?: string } | null | undefined> }
  clients: {
    claim(): Promise<void>
    matchAll(options: { type: 'window'; includeUncontrolled: boolean }): Promise<readonly WindowClientLike[]>
    openWindow(url: string): Promise<unknown>
  }
  registration: { showNotification(title: string, options: NotificationOptions): Promise<void> }
  skipWaiting(): Promise<void>
  addEventListener(type: string, listener: (event: any) => void): void
}

/** What the API sends: a kind and a count, never mail text. `subject` only with details turned on. */
export interface PushMessage { kind: string; count: number; target: string; tag: string; subject: string | null }

const DEFAULT_TARGET = '/notifications'
const MAX_TARGET = 200

/** An in-app path, or the notification list for anything that would leave the app or reach the API. */
export function safeTarget(value: unknown): string {
  if (typeof value !== 'string' || value.length > MAX_TARGET || !value.startsWith('/') || value.startsWith('//') || value.includes('\\')) return DEFAULT_TARGET
  return value === '/api' || value.startsWith('/api/') ? DEFAULT_TARGET : value
}

/** The message of a push event. Unreadable data still gives a message, because every push must show one. */
export function readPushMessage(data: { json(): unknown } | null | undefined): PushMessage {
  let raw: Record<string, unknown> = {}
  try {
    const parsed = data?.json()
    if (parsed && typeof parsed === 'object') raw = parsed as Record<string, unknown>
  } catch { /* not JSON: the neutral text below */ }
  const kind = typeof raw.kind === 'string' ? raw.kind : 'unknown'
  const count = typeof raw.count === 'number' && Number.isInteger(raw.count) && raw.count > 0 ? raw.count : 1
  return {
    kind, count,
    target: safeTarget(raw.target),
    tag: typeof raw.tag === 'string' && raw.tag ? raw.tag : kind,
    subject: typeof raw.subject === 'string' && raw.subject ? raw.subject : null,
  }
}

export function pushText(lang: Locale, message: PushMessage): string {
  const kinds = push[lang].kinds
  const render = Object.hasOwn(kinds, message.kind) ? kinds[message.kind as keyof typeof kinds] : kinds.unknown
  return render(message.count, message.subject)
}

function preferredLanguages(navigatorLike: WorkerScopeLike['navigator']): readonly string[] {
  if (navigatorLike.languages && navigatorLike.languages.length > 0) return navigatorLike.languages
  return navigatorLike.language ? [navigatorLike.language] : []
}

/** The saved app language from its cookie, else the browser's preferred one. */
async function workerLocale(scope: WorkerScopeLike): Promise<Locale> {
  const preference = await scope.cookieStore?.get(LOCALE_COOKIE).catch(() => undefined)
  return isLocale(preference?.value) ? preference.value : browserLocale(preferredLanguages(scope.navigator))
}

async function showPush(scope: WorkerScopeLike, data: { json(): unknown } | null | undefined): Promise<void> {
  const message = readPushMessage(data)
  const lang = await workerLocale(scope)
  // The tag makes a newer count replace the older notification of its kind instead of stacking.
  await scope.registration.showNotification(push[lang].title, {
    body: pushText(lang, message), tag: message.tag, lang, icon: '/app-192.png', data: { target: message.target },
  })
}

/** Bring the app to the target: an open window moves there, otherwise a new one opens. */
async function openTarget(scope: WorkerScopeLike, target: string): Promise<void> {
  const url = new URL(target, scope.location.origin).href
  const windows = await scope.clients.matchAll({ type: 'window', includeUncontrolled: true })
  const open = windows.find(client => client.url.startsWith(`${scope.location.origin}/`))
  if (open) {
    try {
      await open.focus()
      await open.navigate(url)
      return
    } catch { /* a window this worker does not control cannot be moved: open a new one */ }
  }
  await scope.clients.openWindow(url)
}

export async function buildOfflineResponse(scope: WorkerScopeLike): Promise<Response> {
  const lang = await workerLocale(scope)
  const copy = offline[lang]
  const html = `<!doctype html>
<html lang="${lang}">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
  <meta name="theme-color" content="#0e6b5e">
  <title>liam-e · ${copy.title}</title>
  <style>
    :root { color-scheme: light dark; font: 100%/1.5 system-ui; }
    body { margin: 0; min-height: 100svh; min-height: 100dvh; display: grid; place-items: center; }
    main { max-width: 28rem; box-sizing: border-box; padding: max(1.5rem, env(safe-area-inset-top)) max(1.5rem, env(safe-area-inset-right)) max(1.5rem, env(safe-area-inset-bottom)) max(1.5rem, env(safe-area-inset-left)); }
    h1 { font-size: 1.5rem; }
    a { display: inline-flex; align-items: center; min-height: 44px; padding: .7rem 1rem; box-sizing: border-box; border-radius: 2rem; background: #0e6b5e; color: white; text-decoration: none; }
  </style>
</head>
<body>
  <main>
    <h1>${copy.title}</h1>
    <p>${copy.detail}</p>
    <a href="">${copy.retry}</a>
  </main>
</body>
</html>`
  return new Response(html, {
    status: 503,
    headers: { 'Content-Type': 'text/html; charset=utf-8', 'Cache-Control': 'no-store' },
  })
}

export function setupServiceWorker(scope: WorkerScopeLike, fetcher: typeof fetch = fetch): void {
  // This worker holds no CacheStorage state, so immediate activation never breaks cached chunks.
  scope.addEventListener('install', (event: ExtendableEvent) => {
    event.waitUntil(scope.skipWaiting())
  })
  scope.addEventListener('activate', (event: ExtendableEvent) => {
    event.waitUntil(scope.clients.claim())
  })
  scope.addEventListener('fetch', (event: FetchEvent) => {
    const { request } = event
    if (request.method !== 'GET' || request.mode !== 'navigate') return
    const url = new URL(request.url)
    if (url.origin !== scope.location.origin || url.pathname === '/api' || url.pathname.startsWith('/api/')) return
    // Only synthesize an offline document on a network failure. HTTP errors,
    // authentication redirects and all application data go through to the server.
    event.respondWith(fetcher(request).catch(() => buildOfflineResponse(scope)))
  })
  scope.addEventListener('push', (event: PushEvent) => {
    event.waitUntil(showPush(scope, event.data))
  })
  scope.addEventListener('notificationclick', (event: NotificationEvent) => {
    event.notification.close()
    const data: unknown = event.notification.data
    event.waitUntil(openTarget(scope, safeTarget(data && typeof data === 'object' ? (data as { target?: unknown }).target : undefined)))
  })
}

if (typeof self !== 'undefined' && 'clients' in self && 'skipWaiting' in self) {
  setupServiceWorker(self as unknown as ServiceWorkerGlobalScope)
}
