// i18n-exempt: route paths and message types.
/**
 * Where a notification leads, shared by the service worker and the page it talks to.
 *
 * The worker never navigates an open window: that reloads the document and drops what the owner
 * typed there. It sends the page `OPEN_TARGET_MESSAGE` with a message port instead. The page
 * answers `OPEN_TARGET_ACK` on that port once it has taken the target over. A page that shows
 * something else then asks the owner and goes there through the router only on their choice
 * (`useOpenTarget.ts`). Without that answer in time the worker opens a window, because a window
 * that came to the front proves nothing about a page in it that listens.
 */

export const OPEN_TARGET_MESSAGE = 'liam-e:open-target'
export const OPEN_TARGET_ACK = 'liam-e:open-target-ack'
export const DEFAULT_TARGET = '/notifications'
const MAX_TARGET = 200

function apiPath(pathname: string): boolean {
  let path: string
  try {
    path = decodeURIComponent(pathname)
  } catch {
    return true
  }
  return path === '/api' || path.startsWith('/api/')
}

/**
 * An in-app path, or the notification list for anything that would leave the app or reach the API.
 *
 * The verdict is about what the browser makes of the text, not about the text: it is parsed against
 * the app's origin first, so a tab inside a leading `//`, a backslash or `..` segments are judged by
 * the origin and path they really lead to. The answer is that parsed path, never the raw text.
 *
 * The answer is used as a URL again, by the router and by `openWindow`. A parsed path can begin
 * with two slashes although the text did not (`/.//host`), and read as a URL that names another
 * host, so such a path is refused.
 */
export function safeTarget(value: unknown, origin: string): string {
  if (typeof value !== 'string' || value.length > MAX_TARGET || !value.startsWith('/')) return DEFAULT_TARGET
  let url: URL
  try {
    url = new URL(value, origin)
  } catch {
    return DEFAULT_TARGET
  }
  if (url.origin !== origin || url.username || url.password || url.pathname.startsWith('//') || apiPath(url.pathname)) return DEFAULT_TARGET
  return `${url.pathname}${url.search}${url.hash}`
}

/** The target of a worker's message to the page, or `undefined` for any other message. */
export function openTargetOf(data: unknown, origin: string): string | undefined {
  if (!data || typeof data !== 'object' || (data as { type?: unknown }).type !== OPEN_TARGET_MESSAGE) return undefined
  return safeTarget((data as { target?: unknown }).target, origin)
}
