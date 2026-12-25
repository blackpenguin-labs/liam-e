/// <reference lib="webworker" />
import { browserLocale, isLocale, LOCALE_COOKIE, type Locale } from '../i18n/locales'
import { offline } from '../i18n/offline'
import { push } from '../i18n/push'
import { OPEN_TARGET_ACK, OPEN_TARGET_MESSAGE, safeTarget } from './target'

export interface WindowClientLike {
  url: string
  focused?: boolean
  visibilityState?: DocumentVisibilityState
  focus(): Promise<unknown>
  postMessage(message: unknown, transfer: Transferable[]): void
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
export interface PushMessage { kind: string; count: number; target: string; tag: string; subject: string | null; items: number | null }

/** The message of a push event. Unreadable data still gives a message, because every push must show one. */
export function readPushMessage(data: { json(): unknown } | null | undefined, origin: string): PushMessage {
  let raw: Record<string, unknown> = {}
  try {
    const parsed = data?.json()
    if (parsed && typeof parsed === 'object') raw = parsed as Record<string, unknown>
  } catch { /* not JSON: the neutral text below */ }
  const kind = typeof raw.kind === 'string' ? raw.kind : 'unknown'
  const count = typeof raw.count === 'number' && Number.isInteger(raw.count) && raw.count > 0 ? raw.count : 1
  return {
    kind, count,
    target: safeTarget(raw.target, origin),
    tag: typeof raw.tag === 'string' && raw.tag ? raw.tag : kind,
    subject: typeof raw.subject === 'string' && raw.subject ? raw.subject : null,
    // How many mails or tasks a single entry reports.
    items: typeof raw.items === 'number' && Number.isInteger(raw.items) && raw.items > 0 ? raw.items : null,
  }
}

export function pushText(lang: Locale, message: PushMessage): string {
  const kinds = push[lang].kinds
  const render = Object.hasOwn(kinds, message.kind) ? kinds[message.kind as keyof typeof kinds] : kinds.unknown
  return render(message.count, message.subject, message.items)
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
  const message = readPushMessage(data, scope.location.origin)
  const lang = await workerLocale(scope)
  // The tag makes a newer count replace the older notification of its kind instead of stacking.
  await scope.registration.showNotification(push[lang].title, {
    body: pushText(lang, message), tag: message.tag, lang, icon: '/app-192.png', data: { target: message.target },
  })
}

function sameOrigin(url: string, origin: string): boolean {
  try {
    return new URL(url).origin === origin
  } catch {
    return false
  }
}

/**
 * How long an open window has to answer. A page that listens answers within a few milliseconds.
 * The wait stays well under a second, because browsers let a worker open a window only briefly
 * after the click (Firefox: one second).
 */
export const OPEN_TARGET_ACK_MS = 500

/**
 * Names the target to an open window. True once the page in it answered that it took the target
 * over; false when no answer came in time, for example from a page that has not started yet or
 * shows the offline document.
 */
function handOver(client: WindowClientLike, target: string): Promise<boolean> {
  return new Promise(resolve => {
    const channel = new MessageChannel()
    const settle = (taken: boolean) => {
      clearTimeout(timer)
      channel.port1.close()
      resolve(taken)
    }
    const timer = setTimeout(() => settle(false), OPEN_TARGET_ACK_MS)
    channel.port1.onmessage = event => {
      const data: unknown = event.data
      if (data && typeof data === 'object' && (data as { type?: unknown }).type === OPEN_TARGET_ACK) settle(true)
    }
    try {
      client.postMessage({ type: OPEN_TARGET_MESSAGE, target }, [channel.port2])
    } catch {
      settle(false)
    }
  })
}

/**
 * Bring the app to the target. An open window comes to the front and is told the target; unless it
 * shows the target already, it asks the owner before it goes there (`useOpenTarget.ts`). Navigating
 * it from here would reload the document and drop what the owner entered in it, such as an unsent
 * chat message. A new window opens without an open one, and when the open one does not answer:
 * coming to the front alone does not show that its page takes the target over.
 */
async function openTarget(scope: WorkerScopeLike, target: string): Promise<void> {
  const windows = (await scope.clients.matchAll({ type: 'window', includeUncontrolled: true })).filter(client => sameOrigin(client.url, scope.location.origin))
  // The window the owner is looking at, else one that is visible, else any.
  const open = windows.find(client => client.focused) ?? windows.find(client => client.visibilityState === 'visible') ?? windows[0]
  if (open) {
    const shown = await open.focus().then(() => true, () => false)
    if (shown && await handOver(open, target)) return
  }
  await scope.clients.openWindow(new URL(target, scope.location.origin).href)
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
    event.waitUntil(openTarget(scope, safeTarget(data && typeof data === 'object' ? (data as { target?: unknown }).target : undefined, scope.location.origin)))
  })
}

if (typeof self !== 'undefined' && 'clients' in self && 'skipWaiting' in self) {
  setupServiceWorker(self as unknown as ServiceWorkerGlobalScope)
}
