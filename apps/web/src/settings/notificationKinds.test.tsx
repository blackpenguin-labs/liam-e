// i18n-exempt: synthetic API fixtures, API error codes and test labels.
import { afterEach, expect, test } from 'bun:test'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { client as api } from '../api/generated/client.gen'
import { de } from '../i18n/de'
import { en } from '../i18n/en'
import { I18nProvider } from '../i18n/I18n'
import { push } from '../i18n/push'
import { notificationText } from '../notifications/NotificationsPage'
import { NotificationKinds } from './NotificationKinds'

const original = globalThis.fetch
const config = api.getConfig()

type Recorded = { method: string; body: Record<string, unknown> | undefined }
let requests: Recorded[]

function setup({ locale = 'de', stored = {}, respond }: {
  locale?: 'de' | 'en'
  stored?: Partial<{ important_mail: boolean; due_tasks: boolean; version: number }>
  respond?: (request: Recorded) => Response | undefined
} = {}) {
  requests = []
  const state = { important_mail: false, due_tasks: false, timezone: null as string | null, version: 1, ...stored }
  api.setConfig({ baseUrl: 'https://api.example.test' })
  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const req = input instanceof Request ? input : new Request(input, init)
    const text = req.method === 'PATCH' ? await req.clone().text() : ''
    const request: Recorded = { method: req.method, body: text ? (JSON.parse(text) as Record<string, unknown>) : undefined }
    requests.push(request)
    const custom = respond?.(request)
    if (custom) return custom
    if (req.method === 'PATCH' && request.body) {
      const { expected_version: _, ...change } = request.body
      Object.assign(state, change, { version: state.version + 1 })
    }
    return Response.json(state)
  }) as typeof fetch
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  render(<I18nProvider locale={locale}><QueryClientProvider client={client}><NotificationKinds /></QueryClientProvider></I18nProvider>)
  return state
}

afterEach(() => {
  cleanup()
  globalThis.fetch = original
  api.setConfig(config)
})

const t = de.notificationKinds
const patches = () => requests.filter(request => request.method === 'PATCH')

test('both kinds start off and nothing is sent while the page is only read', async () => {
  setup()
  expect((await screen.findByRole('switch', { name: t.importantMail.label })).getAttribute('aria-checked')).toBe('false')
  expect(screen.getByRole('switch', { name: t.dueTasks.label }).getAttribute('aria-checked')).toBe('false')
  expect(screen.getByRole('heading', { name: t.title })).toBeTruthy()
  expect(patches()).toEqual([])
})

test('a switch applies at once with the version it read and the browser time zone', async () => {
  setup({ stored: { version: 4 } })
  fireEvent.click(await screen.findByRole('switch', { name: t.dueTasks.label }))
  expect(await screen.findByText(t.dueTasksOn)).toBeTruthy()
  const zone = Intl.DateTimeFormat().resolvedOptions().timeZone
  expect(patches()).toEqual([{ method: 'PATCH', body: { expected_version: 4, due_tasks: true, ...(zone ? { timezone: zone } : {}) } }])
  expect(screen.getByRole('switch', { name: t.dueTasks.label }).getAttribute('aria-checked')).toBe('true')
  expect(screen.getByRole('switch', { name: t.importantMail.label }).getAttribute('aria-checked')).toBe('false')
})

test('turning a kind off says so and shows the stored state', async () => {
  setup({ locale: 'en', stored: { important_mail: true } })
  const toggle = await screen.findByRole('switch', { name: en.notificationKinds.importantMail.label })
  expect(toggle.getAttribute('aria-checked')).toBe('true')
  fireEvent.click(toggle)
  expect(await screen.findByText(en.notificationKinds.importantMailOff)).toBeTruthy()
  expect(screen.getByRole('switch', { name: en.notificationKinds.importantMail.label }).getAttribute('aria-checked')).toBe('false')
})

test('a change made on another device is reloaded and not overwritten', async () => {
  let refused = true
  setup({ respond: request => {
    if (request.method === 'PATCH' && refused) { refused = false; return Response.json({ detail: { code: 'notification_settings_conflict', message: 'test-only' } }, { status: 409 }) }
    return undefined
  } })
  fireEvent.click(await screen.findByRole('switch', { name: t.importantMail.label }))
  expect(await screen.findByText(de.errors.notification_settings_conflict)).toBeTruthy()
  await waitFor(() => expect(requests.filter(request => request.method === 'GET').length).toBe(2))
  expect(screen.getByRole('switch', { name: t.importantMail.label }).getAttribute('aria-checked')).toBe('false')
})

test('the list names a count and the account, and stays neutral once the account is gone', () => {
  const entry = { kind: 'important_mail', subject: 'Arbeit', count: 3 }
  expect(notificationText(de, entry)).toBe('3 wichtige Mails in „Arbeit“.')
  expect(notificationText(de, { ...entry, subject: null, count: 1 })).toBe('1 wichtige Mail in einem Konto.')
  expect(notificationText(en, { ...entry, subject: 'Work' })).toBe('3 important emails in “Work”.')
  expect(notificationText(de, { kind: 'due_tasks', subject: null, count: 2 })).toBe('2 Aufgaben sind fällig oder überfällig.')
  expect(notificationText(en, { kind: 'due_tasks', subject: null, count: 1 })).toBe('1 task is due or overdue.')
  // An entry without a stored count still reads as a sentence.
  expect(notificationText(en, { kind: 'due_tasks', subject: null, count: null })).toBe('1 task is due or overdue.')
})

test('a push message names the count of a single entry and leads to the list for several', () => {
  expect(push.de.kinds.important_mail(1, null, 3)).toBe('3 wichtige Mails.')
  expect(push.de.kinds.important_mail(1, 'Arbeit', 3)).toBe('3 wichtige Mails in „Arbeit“.')
  expect(push.en.kinds.important_mail(1, 'Work', 1)).toBe('1 important email in “Work”.')
  expect(push.en.kinds.important_mail(2, null, null)).toBe('There are 2 notifications about important mail.')
  expect(push.de.kinds.due_tasks(1, null, 2)).toBe('2 Aufgaben sind fällig oder überfällig.')
  expect(push.en.kinds.due_tasks(1, null, 5)).toBe('5 tasks are due or overdue.')
})
