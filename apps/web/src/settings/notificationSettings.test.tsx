// i18n-exempt: synthetic API fixtures, browser API names and test labels.
import { afterEach, expect, test } from 'bun:test'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { summaryQuery } from '../api/queries'
import { client as api } from '../api/generated/client.gen'
import { de } from '../i18n/de'
import { en } from '../i18n/en'
import { I18nProvider } from '../i18n/I18n'
import { NotificationSettings } from './NotificationSettings'
import { settingsGroups } from './sections'

const original = globalThis.fetch
const config = api.getConfig()
const userAgent = navigator.userAgent

// A public key as the API hands it out: 65 synthetic bytes, base64url without padding.
const keyBytes = Uint8Array.from({ length: 65 }, (_, index) => (index * 7) % 256)
const base64url = (bytes: Uint8Array) => btoa(String.fromCharCode(...bytes)).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '')
const PUBLIC_KEY = base64url(keyBytes)
const ENDPOINT = 'https://push.example/send/device-one'

type Recorded = { method: string; path: string; body: unknown }
type Permission = 'default' | 'granted' | 'denied'
type FakeSubscription = { endpoint: string; options: { applicationServerKey: ArrayBuffer }; toJSON(): unknown; unsubscribe(): Promise<boolean> }

let requests: Recorded[]
let steps: string[]

const refused = (status: number, code: string) => Response.json({ detail: { code, message: 'test-only' } }, { status })

function setup({
  available = true,
  browser = true,
  worker = true,
  permission = 'default',
  answer = 'granted',
  subscribed = false,
  stored = subscribed,
  details = false,
  usedKey = keyBytes,
  locale = 'de',
  unread,
  respond,
}: {
  available?: boolean
  /** The browser knows Web Push at all. */
  browser?: boolean
  /** A service worker is registered. */
  worker?: boolean
  permission?: Permission
  /** What the owner answers when the browser asks. */
  answer?: Permission
  /** The browser holds a subscription. */
  subscribed?: boolean
  /** The API holds that subscription. */
  stored?: boolean
  details?: boolean
  usedKey?: Uint8Array
  locale?: 'de' | 'en'
  /** The unread count the app shell has loaded. */
  unread?: number
  respond?: (request: Recorded) => Response | undefined
} = {}) {
  requests = []
  steps = []
  const state = { permission, stored, details, subscription: undefined as FakeSubscription | undefined }
  const subscription = (key: Uint8Array): FakeSubscription => ({
    endpoint: ENDPOINT,
    options: { applicationServerKey: key.slice().buffer },
    toJSON: () => ({ endpoint: ENDPOINT, keys: { p256dh: 'p256dh-test-only', auth: 'auth-test-only' } }),
    unsubscribe: async () => { steps.push('browser:unsubscribe'); state.subscription = undefined; return true },
  })
  if (subscribed) state.subscription = subscription(usedKey)

  if (browser) {
    const registration = {
      pushManager: {
        getSubscription: async () => state.subscription ?? null,
        subscribe: async (options: { userVisibleOnly: boolean; applicationServerKey: Uint8Array }) => {
          steps.push(`browser:subscribe:${options.userVisibleOnly}`)
          state.subscription = subscription(options.applicationServerKey)
          return state.subscription
        },
      },
    }
    Object.defineProperty(navigator, 'serviceWorker', {
      configurable: true,
      value: { getRegistration: async () => (worker ? registration : undefined), ready: worker ? Promise.resolve(registration) : Promise.resolve(undefined) },
    })
    Object.assign(window, {
      PushManager: class {},
      Notification: {
        get permission() { return state.permission },
        requestPermission: async () => { steps.push('browser:ask'); state.permission = answer; return answer },
      },
    })
  }

  api.setConfig({ baseUrl: 'https://api.example.test' })
  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const req = input instanceof Request ? input : new Request(input, init)
    const path = new URL(req.url).pathname.replace('/api/v1/notifications/push', '') || '/'
    const text = req.method === 'POST' ? await req.clone().text() : ''
    const request: Recorded = { method: req.method, path, body: text ? (JSON.parse(text) as unknown) : undefined }
    requests.push(request)
    steps.push(`api:${path}`)
    const custom = respond?.(request)
    if (custom) return custom
    if (path === '/') return Response.json({ available, public_key: available ? PUBLIC_KEY : null })
    if (path === '/subscribe') { state.stored = true; return Response.json({ subscribed: true, details: state.details }) }
    if (path === '/check') return Response.json({ subscribed: state.stored, details: state.stored && state.details })
    if (path === '/details') {
      if (!state.stored) return refused(404, 'push_not_subscribed')
      state.details = (request.body as { details: boolean }).details
      return Response.json({ subscribed: true, details: state.details })
    }
    if (path === '/unsubscribe') { state.stored = false; return new Response(null, { status: 204 }) }
    if (path === '/test') return state.stored ? new Response(null, { status: 204 }) : refused(404, 'push_not_subscribed')
    return new Response(null, { status: 404 })
  }) as typeof fetch

  if (browser) Object.assign(navigator, {
    setAppBadge: async (count: number) => { steps.push(`badge:${count}`) },
    clearAppBadge: async () => { steps.push('badge:clear') },
  })

  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  if (unread !== undefined) client.setQueryData(summaryQuery().queryKey, { unread_total: unread } as never)
  render(<I18nProvider locale={locale}><QueryClientProvider client={client}><NotificationSettings /></QueryClientProvider></I18nProvider>)
  return state
}

afterEach(() => {
  cleanup()
  globalThis.fetch = original
  api.setConfig(config)
  delete (navigator as { serviceWorker?: unknown }).serviceWorker
  delete (navigator as { setAppBadge?: unknown }).setAppBadge
  delete (navigator as { clearAppBadge?: unknown }).clearAppBadge
  delete (window as { PushManager?: unknown }).PushManager
  delete (window as { Notification?: unknown }).Notification
  delete (window as { matchMedia?: unknown }).matchMedia
  Object.defineProperty(navigator, 'userAgent', { configurable: true, value: userAgent })
})

const t = de.pushSettings
const posts = () => requests.filter(request => request.method === 'POST')
const controls = () => [...screen.queryAllByRole('button'), ...screen.queryAllByRole('switch')].filter(element => !element.classList.contains('le-link'))

test('the settings list names Benachrichtigungen under Allgemein in both languages', () => {
  for (const texts of [de, en]) {
    const general = settingsGroups(texts).find(group => group.id === 'general')
    expect(general?.items.map(item => item.to)).toContain('/settings/notifications')
    expect(general?.items.find(item => item.to === '/settings/notifications')?.label).toBe(texts.settingsNav.items.notifications.label)
  }
})

test('without keys on the server the page explains that and offers no control', async () => {
  setup({ available: false, permission: 'granted', subscribed: true })
  expect(await screen.findByText(t.notSetUp)).toBeTruthy()
  expect(screen.getByRole('heading', { name: t.title })).toBeTruthy()
  expect(controls()).toEqual([])
  expect(posts()).toEqual([])
})

test('a browser without Web Push gets a plain sentence and no control', async () => {
  setup({ browser: false })
  expect(await screen.findByText(t.unsupported)).toBeTruthy()
  expect(screen.queryByText(t.homeScreen)).toBeNull()
  expect(controls()).toEqual([])
})

test('on an iPhone outside the Home Screen app the page says where it works', async () => {
  Object.defineProperty(navigator, 'userAgent', { configurable: true, value: 'Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15 Version/18.0 Mobile/15E148 Safari/604.1' })
  window.matchMedia = ((query: string) => ({ matches: false, media: query, addEventListener() {}, removeEventListener() {} })) as unknown as typeof window.matchMedia
  setup({ browser: false, locale: 'en' })
  expect(await screen.findByText(en.pushSettings.homeScreen)).toBeTruthy()
  expect(controls()).toEqual([])
})

test('in the Home Screen app without Web Push the hint does not send the owner to the Home Screen again', async () => {
  Object.defineProperty(navigator, 'userAgent', { configurable: true, value: 'Mozilla/5.0 (iPhone; CPU iPhone OS 16_0 like Mac OS X) AppleWebKit/605.1.15 Mobile/15E148' })
  window.matchMedia = ((query: string) => ({ matches: query.includes('standalone'), media: query, addEventListener() {}, removeEventListener() {} })) as unknown as typeof window.matchMedia
  setup({ browser: false })
  expect(await screen.findByText(t.unsupported)).toBeTruthy()
  expect(screen.queryByText(t.homeScreen)).toBeNull()
})

test('without a registered service worker nothing is offered', async () => {
  setup({ worker: false })
  expect(await screen.findByText(t.unsupported)).toBeTruthy()
  expect(controls()).toEqual([])
})

test('blocked notifications name the way back and offer no control', async () => {
  setup({ permission: 'denied' })
  expect(await screen.findByText(t.blocked)).toBeTruthy()
  expect(controls()).toEqual([])
})

test('turning on is a button that asks for permission first, subscribes and stores the subscription', async () => {
  const state = setup()
  const button = await screen.findByRole('button', { name: t.turnOn })
  expect(screen.getByText(t.statusOff)).toBeTruthy()
  // Nothing was asked or stored on load.
  expect(steps).toEqual(['api:/'])
  steps.length = 0
  fireEvent.click(button)
  expect(await screen.findByText(t.turnedOn)).toBeTruthy()
  // The permission question comes before any other step of the click.
  expect(steps).toEqual(['browser:ask', 'browser:subscribe:true', 'api:/subscribe'])
  // The subscription names the key it was made with, so the API binds the device to that key.
  expect(posts()).toEqual([{ method: 'POST', path: '/subscribe', body: { endpoint: ENDPOINT, keys: { p256dh: 'p256dh-test-only', auth: 'auth-test-only' }, public_key: PUBLIC_KEY } }])
  expect(new Uint8Array(state.subscription!.options.applicationServerKey)).toEqual(keyBytes)
  expect(screen.getByText(t.statusOn)).toBeTruthy()
  expect(screen.getByRole('button', { name: t.sendTest })).toBeTruthy()
  expect(screen.getByRole('switch', { name: t.details.label }).getAttribute('aria-checked')).toBe('false')
  expect(screen.queryByRole('button', { name: t.turnOn })).toBeNull()
})

test('a closed permission question keeps the button and says why nothing changed', async () => {
  setup({ answer: 'default' })
  fireEvent.click(await screen.findByRole('button', { name: t.turnOn }))
  expect(await screen.findByText(t.notAllowed)).toBeTruthy()
  expect(screen.getByRole('button', { name: t.turnOn })).toBeTruthy()
  expect(posts()).toEqual([])
})

test('a refused permission shows the blocked state once and stores nothing', async () => {
  setup({ answer: 'denied' })
  fireEvent.click(await screen.findByRole('button', { name: t.turnOn }))
  await waitFor(() => expect(screen.getAllByText(t.blocked)).toHaveLength(1))
  expect(controls()).toEqual([])
  expect(posts()).toEqual([])
})

test('when the API refuses the subscription the browser gives it up again', async () => {
  const state = setup({ respond: request => (request.path === '/subscribe' ? refused(422, 'push_endpoint_refused') : undefined) })
  fireEvent.click(await screen.findByRole('button', { name: t.turnOn }))
  expect(await screen.findByText(de.errors.push_endpoint_refused)).toBeTruthy()
  expect(state.subscription).toBeUndefined()
  expect(steps.at(-1)).toBe('browser:unsubscribe')
  expect(screen.getByRole('button', { name: t.turnOn })).toBeTruthy()
})

test('a subscription made for another key is replaced when turning on', async () => {
  // The API does not know the old subscription, so the page starts as off.
  setup({ permission: 'granted', subscribed: true, stored: false, usedKey: Uint8Array.from({ length: 65 }, () => 1) })
  const button = await screen.findByRole('button', { name: t.turnOn })
  steps.length = 0
  fireEvent.click(button)
  expect(await screen.findByText(t.turnedOn)).toBeTruthy()
  // The API is told to forget the replaced subscription, so no row for the earlier key stays behind.
  expect(steps).toEqual(['browser:ask', 'browser:unsubscribe', 'api:/unsubscribe', 'browser:subscribe:true', 'api:/subscribe'])
})

test('when the key changed while the page was open the API refuses and the browser gives the subscription up', async () => {
  const state = setup({ respond: request => (request.path === '/subscribe' ? refused(409, 'push_key_changed') : undefined) })
  fireEvent.click(await screen.findByRole('button', { name: t.turnOn }))
  expect(await screen.findByText(de.errors.push_key_changed)).toBeTruthy()
  expect(state.subscription).toBeUndefined()
  expect(screen.getByRole('button', { name: t.turnOn })).toBeTruthy()
})

test('after a key rotation a device the API still holds reads as off and is subscribed anew', async () => {
  // The browser's subscription was made for the earlier key; the API has not dropped it yet.
  const state = setup({ permission: 'granted', subscribed: true, stored: true, details: true, usedKey: Uint8Array.from({ length: 65 }, () => 1) })
  const button = await screen.findByRole('button', { name: t.turnOn })
  expect(screen.queryByText(t.statusOn)).toBeNull()
  expect(screen.queryByRole('button', { name: t.sendTest })).toBeNull()
  // The key alone decides: the API is not even asked whether it knows the device.
  expect(requests).toEqual([{ method: 'GET', path: '/', body: undefined }])

  steps.length = 0
  fireEvent.click(button)
  expect(await screen.findByText(t.turnedOn)).toBeTruthy()
  expect(steps).toEqual(['browser:ask', 'browser:unsubscribe', 'api:/unsubscribe', 'browser:subscribe:true', 'api:/subscribe'])
  expect(new Uint8Array(state.subscription!.options.applicationServerKey)).toEqual(keyBytes)
  expect(await screen.findByText(t.statusOn)).toBeTruthy()
})

test('a browser that does not tell the key of its subscription is judged by the API alone', async () => {
  const state = setup({ permission: 'granted', subscribed: true, stored: true })
  // Set before the page reads the device: its first step is the request for the public key.
  ;(state.subscription as { options?: unknown }).options = undefined
  expect(await screen.findByText(t.statusOn)).toBeTruthy()
  expect(requests.map(request => request.path)).toEqual(['/', '/check'])
})

test('after a key rotation a browser that does not tell its key reads as off, because the API bound the device to the earlier key', async () => {
  // The API still holds the row, but answers "not subscribed": the key it stored with it is no longer its key.
  const state = setup({ permission: 'granted', subscribed: true, stored: true, respond: request => (request.path === '/check' ? Response.json({ subscribed: false, details: false }) : undefined) })
  ;(state.subscription as { options?: unknown }).options = undefined
  const button = await screen.findByRole('button', { name: t.turnOn })
  expect(screen.queryByText(t.statusOn)).toBeNull()
  expect(screen.queryByRole('button', { name: t.sendTest })).toBeNull()

  steps.length = 0
  fireEvent.click(button)
  expect(await screen.findByText(t.turnedOn)).toBeTruthy()
  // A subscription whose key is unknown is never stored as one made with the current key: it is replaced.
  expect(steps).toEqual(['browser:ask', 'browser:unsubscribe', 'api:/unsubscribe', 'browser:subscribe:true', 'api:/subscribe'])
  expect(new Uint8Array(state.subscription!.options.applicationServerKey)).toEqual(keyBytes)
  expect((posts().at(-1)?.body as { public_key: string }).public_key).toBe(PUBLIC_KEY)
})

test('a subscribed device shows its state, and the API is asked by endpoint in the body', async () => {
  setup({ permission: 'granted', subscribed: true, details: true, locale: 'en' })
  expect(await screen.findByText(en.pushSettings.statusOn)).toBeTruthy()
  expect(screen.getByRole('switch', { name: en.pushSettings.details.label }).getAttribute('aria-checked')).toBe('true')
  expect(screen.getByRole('button', { name: en.pushSettings.sendTest })).toBeTruthy()
  expect(screen.getByRole('button', { name: en.pushSettings.turnOff })).toBeTruthy()
  expect(requests).toEqual([{ method: 'GET', path: '/', body: undefined }, { method: 'POST', path: '/check', body: { endpoint: ENDPOINT } }])
})

test('a device the API dropped reads as off', async () => {
  setup({ permission: 'granted', subscribed: true, stored: false })
  expect(await screen.findByRole('button', { name: t.turnOn })).toBeTruthy()
  expect(screen.queryByRole('button', { name: t.sendTest })).toBeNull()
})

test('„Test senden“ sends to this device and confirms it', async () => {
  setup({ permission: 'granted', subscribed: true })
  fireEvent.click(await screen.findByRole('button', { name: t.sendTest }))
  expect(await screen.findByText(t.testSent)).toBeTruthy()
  expect(posts().at(-1)).toEqual({ method: 'POST', path: '/test', body: { endpoint: ENDPOINT } })
})

test('a device the browser no longer serves falls back to off with the reason', async () => {
  const state = setup({ permission: 'granted', subscribed: true })
  const button = await screen.findByRole('button', { name: t.sendTest })
  state.stored = false
  fireEvent.click(button)
  // The API removed the subscription with its 410; the page asks again and offers turning on.
  expect(await screen.findByText(de.errors.push_not_subscribed)).toBeTruthy()
  expect(await screen.findByRole('button', { name: t.turnOn })).toBeTruthy()
  expect(screen.queryByRole('button', { name: t.sendTest })).toBeNull()
})

test('an unreachable service leaves the device on and says so', async () => {
  setup({ permission: 'granted', subscribed: true, respond: request => (request.path === '/test' ? refused(502, 'push_unreachable') : undefined) })
  fireEvent.click(await screen.findByRole('button', { name: t.sendTest }))
  expect(await screen.findByText(de.errors.push_unreachable)).toBeTruthy()
  expect(screen.getByRole('button', { name: t.sendTest })).toBeTruthy()
})

test('the details switch applies at once and shows what the API stored', async () => {
  const state = setup({ permission: 'granted', subscribed: true })
  const toggle = await screen.findByRole('switch', { name: t.details.label })
  fireEvent.click(toggle)
  expect(await screen.findByText(t.detailsOn)).toBeTruthy()
  expect(state.details).toBe(true)
  expect(posts().at(-1)).toEqual({ method: 'POST', path: '/details', body: { endpoint: ENDPOINT, details: true } })
  expect(screen.getByRole('switch', { name: t.details.label }).getAttribute('aria-checked')).toBe('true')
  fireEvent.click(screen.getByRole('switch', { name: t.details.label }))
  expect(await screen.findByText(t.detailsOff)).toBeTruthy()
  expect(state.details).toBe(false)
})

test('turning off ends the browser subscription first, then tells the API', async () => {
  const state = setup({ permission: 'granted', subscribed: true })
  const button = await screen.findByRole('button', { name: t.turnOff })
  steps.length = 0
  fireEvent.click(button)
  expect(await screen.findByText(t.turnedOff)).toBeTruthy()
  expect(steps).toEqual(['browser:unsubscribe', 'api:/unsubscribe'])
  expect(posts().at(-1)).toEqual({ method: 'POST', path: '/unsubscribe', body: { endpoint: ENDPOINT } })
  expect(state.subscription).toBeUndefined()
  expect(screen.getByRole('button', { name: t.turnOn })).toBeTruthy()
})

test('turning off works while the API cannot be reached', async () => {
  const state = setup({ permission: 'granted', subscribed: true, respond: request => (request.path === '/unsubscribe' ? new Response(null, { status: 503 }) : undefined) })
  fireEvent.click(await screen.findByRole('button', { name: t.turnOff }))
  expect(await screen.findByText(t.turnedOff)).toBeTruthy()
  expect(state.subscription).toBeUndefined()
})

test('a state that cannot be loaded offers a retry and no control', async () => {
  let fail = true
  setup({ respond: request => (request.path === '/' && fail ? new Response(null, { status: 503 }) : undefined) })
  expect(await screen.findByText(t.loadError)).toBeTruthy()
  expect(controls()).toEqual([])
  fail = false
  fireEvent.click(screen.getByRole('button', { name: de.chat.retry }))
  expect(await screen.findByRole('button', { name: t.turnOn })).toBeTruthy()
})

const badges = () => steps.filter(step => step.startsWith('badge:'))
const turnOn = async () => { fireEvent.click(await screen.findByRole('button', { name: t.turnOn })) }

test('turning on writes the unread count to the app icon without waiting for it to change', async () => {
  setup({ unread: 5 })
  await turnOn()
  await screen.findByText(t.turnedOn)
  expect(badges()).toEqual(['badge:5'])
  expect(steps.indexOf('browser:ask')).toBeLessThan(steps.indexOf('badge:5'))
})

test('a refused permission question writes no badge', async () => {
  setup({ unread: 5, answer: 'default' })
  await turnOn()
  await screen.findByText(t.notAllowed)
  expect(badges()).toEqual([])
})

test('a granted permission writes the badge even when storing the device fails', async () => {
  setup({ unread: 5, respond: request => request.path === '/subscribe' ? refused(503, 'push_unavailable') : undefined })
  await turnOn()
  await waitFor(() => expect(badges()).toEqual(['badge:5']))
})

test('the badge does not wait for the device to be subscribed and stored', async () => {
  setup({ unread: 5 })
  globalThis.fetch = (async (input: RequestInfo | URL) => new URL(input instanceof Request ? input.url : input).pathname.endsWith('/subscribe')
    ? new Promise<Response>(() => {})
    : Response.json({ available: true, public_key: PUBLIC_KEY })) as unknown as typeof fetch
  await turnOn()
  await waitFor(() => expect(badges()).toEqual(['badge:5']))
})
