// i18n-exempt: synthetic API fixtures, browser API names and test labels.
import { afterEach, expect, test } from 'bun:test'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { client as api } from '../api/generated/client.gen'
import { de } from '../i18n/de'
import { I18nProvider } from '../i18n/I18n'
import { BadgePermissionHint } from './BadgePermissionHint'

const original = globalThis.fetch
const config = api.getConfig()
type Permission = 'default' | 'granted' | 'denied'

let requests: number
let opened: number

function setup({ permission = 'default', installed = true, available = true }: { permission?: Permission; installed?: boolean; available?: boolean } = {}) {
  requests = 0
  opened = 0
  const registration = { pushManager: { getSubscription: async () => null } }
  Object.defineProperty(navigator, 'serviceWorker', { configurable: true, value: { getRegistration: async () => registration, ready: Promise.resolve(registration) } })
  Object.assign(window, {
    PushManager: class {},
    Notification: { permission },
    matchMedia: (query: string) => ({ matches: installed && query === '(display-mode: standalone)' }),
  })
  api.setConfig({ baseUrl: 'https://api.example.test' })
  globalThis.fetch = (async () => {
    requests += 1
    return Response.json({ available, public_key: available ? 'AAAA' : null })
  }) as unknown as typeof fetch
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  render(<I18nProvider locale="de"><QueryClientProvider client={client}><BadgePermissionHint onOpen={() => { opened += 1 }} /></QueryClientProvider></I18nProvider>)
  return client
}

async function settle(client: QueryClient) {
  await waitFor(() => expect(client.isFetching()).toBe(0))
  await act(async () => { await new Promise(resolve => setTimeout(resolve, 0)) })
}

afterEach(() => {
  cleanup()
  globalThis.fetch = original
  api.setConfig(config)
  delete (navigator as { serviceWorker?: unknown }).serviceWorker
  delete (window as { PushManager?: unknown }).PushManager
  delete (window as { Notification?: unknown }).Notification
  delete (window as { matchMedia?: unknown }).matchMedia
})

const t = de.pushSettings

for (const permission of ['default', 'denied'] as const) {
  test(`the installed app with permission ${permission} says why the icon shows no count`, async () => {
    setup({ permission })
    expect(await screen.findByText(t.badgeHint)).toBeTruthy()
    fireEvent.click(screen.getByRole('button', { name: t.badgeHintAction }))
    expect(opened).toBe(1)
  })
}

test('granted permission shows nothing and asks the server nothing', async () => {
  const client = setup({ permission: 'granted' })
  await settle(client)
  expect(screen.queryByText(t.badgeHint)).toBeNull()
  expect(requests).toBe(0)
})

test('a browser tab shows nothing', async () => {
  const client = setup({ installed: false })
  await settle(client)
  expect(screen.queryByText(t.badgeHint)).toBeNull()
  expect(requests).toBe(0)
})

test('a server without push keys shows nothing', async () => {
  const client = setup({ available: false })
  await settle(client)
  expect(screen.queryByText(t.badgeHint)).toBeNull()
})
