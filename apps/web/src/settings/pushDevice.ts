// i18n-exempt: API query keys, browser API names and user-agent patterns.
/**
 * Web Push on this device (#468): what the browser can do, whether it is subscribed, and the steps
 * that turn it on and off. The API stores the subscription; the browser owns it.
 */
import { queryOptions } from '@tanstack/react-query'
import { pushDetailsUpdate, pushGet, pushSubscribe, pushSubscriptionCheck, pushTest, pushUnsubscribe } from '../api/generated/sdk.gen'
import { unwrap } from '../api/unwrap'

export type PushDevice =
  /** The app holds no keys: nothing is offered. */
  | { kind: 'notSetUp' }
  /** `homeScreen`: an iPhone or iPad outside the Home Screen app, where Web Push does not exist. */
  | { kind: 'unsupported'; homeScreen: boolean }
  /** The owner refused notifications in the browser; only the browser's settings change that. */
  | { kind: 'blocked' }
  | { kind: 'off'; publicKey: string }
  | { kind: 'on'; publicKey: string; endpoint: string; details: boolean }

/** Why turning on stopped without an error from the API. */
export class PushRefused extends Error {
  readonly reason: 'blocked' | 'notAllowed' | 'unsupported'

  constructor(reason: 'blocked' | 'notAllowed' | 'unsupported') {
    super(reason)
    this.reason = reason
  }
}

const READY_TIMEOUT_MS = 3000

function supported(): boolean {
  return typeof navigator !== 'undefined' && 'serviceWorker' in navigator && typeof window !== 'undefined' && 'PushManager' in window && 'Notification' in window
}

/** The app opened from the Home Screen, where it has its own icon, rather than a browser tab. */
function installedApp(): boolean {
  const nav = navigator as Navigator & { standalone?: boolean }
  return nav.standalone === true || (typeof window.matchMedia === 'function' && window.matchMedia('(display-mode: standalone)').matches)
}

/** Whether the installed app may not badge its icon: iOS allows that only with notification
 * permission, which deleting and adding the app again removes. */
export function badgeNeedsPermission(): boolean {
  return supported() && installedApp() && window.Notification.permission !== 'granted'
}

/** iPhone and iPad offer Web Push only to the app on the Home Screen (iOS and iPadOS 16.4 and later). */
function outsideHomeScreenApp(): boolean {
  const nav = navigator as Navigator & { standalone?: boolean }
  // iPadOS reports itself as a Mac; touch points tell the two apart.
  const apple = /iPad|iPhone|iPod/.test(nav.userAgent) || (/Macintosh/.test(nav.userAgent) && nav.maxTouchPoints > 1)
  return apple && !installedApp()
}

/** The app's service worker, or nothing where none is registered (the development server). */
async function worker(): Promise<ServiceWorkerRegistration | undefined> {
  const existing = await navigator.serviceWorker.getRegistration()
  if (existing) return existing
  return Promise.race([
    navigator.serviceWorker.ready,
    new Promise<undefined>(resolve => { setTimeout(() => resolve(undefined), READY_TIMEOUT_MS) }),
  ])
}

function keyBytes(key: string): Uint8Array<ArrayBuffer> {
  const text = atob(key.replace(/-/g, '+').replace(/_/g, '/'))
  const bytes = new Uint8Array(new ArrayBuffer(text.length))
  for (let index = 0; index < text.length; index += 1) bytes[index] = text.charCodeAt(index)
  return bytes
}

/** Whether the subscription was made for `key`; `undefined` where the browser does not say. */
function madeFor(subscription: PushSubscription, key: Uint8Array): boolean | undefined {
  const used = subscription.options?.applicationServerKey
  if (!used) return undefined
  const bytes = new Uint8Array(used)
  return bytes.length === key.length && bytes.every((value, index) => value === key[index])
}

async function read(): Promise<PushDevice> {
  const server = await unwrap(pushGet({ throwOnError: true }))
  if (!server.available || !server.public_key) return { kind: 'notSetUp' }
  const publicKey = server.public_key
  if (!supported()) return { kind: 'unsupported', homeScreen: outsideHomeScreenApp() }
  if (window.Notification.permission === 'denied') return { kind: 'blocked' }
  const registration = await worker()
  if (!registration) return { kind: 'unsupported', homeScreen: false }
  const subscription = await registration.pushManager.getSubscription()
  if (!subscription || window.Notification.permission !== 'granted') return { kind: 'off', publicKey }
  // After a key rotation the browser's service refuses every message signed with the new key: the
  // device is off until it is turned on again. Where the browser names the key it subscribed with,
  // that is known here.
  if (madeFor(subscription, keyBytes(publicKey)) === false) return { kind: 'off', publicKey }
  // Not every browser names it, so the API decides: it stored the key this device was turned on
  // with and reports the device as subscribed only while that is still its key. It also says no
  // once it dropped the device: the browser's service refused it, or newer devices took its place.
  const device = await unwrap(pushSubscriptionCheck({ body: { endpoint: subscription.endpoint }, throwOnError: true }))
  if (!device.subscribed) return { kind: 'off', publicKey }
  return { kind: 'on', publicKey, endpoint: subscription.endpoint, details: device.details }
}

export const pushDeviceQuery = () => queryOptions({
  queryKey: ['push-device'],
  refetchOnMount: 'always',
  refetchOnWindowFocus: 'always',
  queryFn: read,
})

/**
 * Asks for permission, subscribes the browser and stores the subscription. Call it straight from
 * the click: iOS shows the permission question only as the direct result of a user action, so
 * nothing is awaited before `requestPermission`. `onGranted` runs as soon as the permission is there,
 * before the subscription, which can fail or hang.
 */
export async function turnOnPush(publicKey: string, onGranted?: () => void): Promise<PushDevice> {
  if (!supported()) throw new PushRefused('unsupported')
  const permission = await window.Notification.requestPermission()
  if (permission !== 'granted') throw new PushRefused(permission === 'denied' ? 'blocked' : 'notAllowed')
  onGranted?.()
  const registration = await worker()
  if (!registration) throw new PushRefused('unsupported')
  const key = keyBytes(publicKey)
  const earlier = await registration.pushManager.getSubscription()
  // A subscription made for another key can't be reused: the browser's service would refuse our
  // messages. One whose key the browser does not name is replaced as well, so the subscription
  // stored below is certain to be made with `publicKey`. The API forgets the replaced one.
  if (earlier && madeFor(earlier, key) !== true) {
    await earlier.unsubscribe()
    await pushUnsubscribe({ body: { endpoint: earlier.endpoint } }).catch(() => {})
  }
  const subscription = await registration.pushManager.subscribe({ userVisibleOnly: true, applicationServerKey: key })
  const { endpoint, keys } = subscription.toJSON()
  try {
    if (!endpoint || !keys?.p256dh || !keys.auth) throw new PushRefused('unsupported')
    // The API stores the subscription with the key it was made with, and only if that is still its key.
    const device = await unwrap(pushSubscribe({ body: { endpoint, keys: { p256dh: keys.p256dh, auth: keys.auth }, public_key: publicKey }, throwOnError: true }))
    return { kind: 'on', publicKey, endpoint, details: device.details }
  } catch (cause) {
    // Without a stored subscription nothing would ever arrive: leave the browser as it was.
    await subscription.unsubscribe().catch(() => {})
    throw cause
  }
}

/**
 * Turns this device off. The browser's subscription ends first, which alone stops delivery; the API
 * then forgets the device, and would drop it after its next attempt anyway if that call is lost.
 */
export async function turnOffPush(endpoint: string): Promise<void> {
  const registration = supported() ? await worker() : undefined
  const subscription = await registration?.pushManager.getSubscription()
  if (subscription) await subscription.unsubscribe()
  await pushUnsubscribe({ body: { endpoint } }).catch(() => {})
}

export async function showPushDetails(endpoint: string, details: boolean): Promise<boolean> {
  return (await unwrap(pushDetailsUpdate({ body: { endpoint, details }, throwOnError: true }))).details
}

export async function sendTest(endpoint: string): Promise<void> {
  await unwrap(pushTest({ body: { endpoint }, throwOnError: true }))
}
