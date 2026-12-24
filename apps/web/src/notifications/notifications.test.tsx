import { afterEach, expect, mock, spyOn, test } from 'bun:test'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { createMemoryHistory, createRootRoute, createRoute, createRouter, Outlet, RouterProvider } from '@tanstack/react-router'
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import * as sdk from '../api/generated/sdk.gen'
import { NOTIFICATIONS_POLL_MS, notificationsCountQuery } from '../api/queries'
import type { NotificationOut, NotificationPageOut } from '../api/generated/types.gen'
import { de } from '../i18n/de'
import { en } from '../i18n/en'
import { I18nProvider } from '../i18n/I18n'
import type { Locale } from '../i18n/locales'
import { Sidebar } from '../shell/Sidebar'
import { NotificationsPage, notificationText } from './NotificationsPage'

const originalMatchMedia = window.matchMedia
afterEach(() => { cleanup(); mock.restore(); window.matchMedia = originalMatchMedia })
const settle = () => act(async () => { await new Promise(resolve => setTimeout(resolve, 0)) })

const entry = (id: string, over: Partial<NotificationOut> = {}): NotificationOut => ({ id, kind: 'account_auth_expired', target: '/accounts', created_at: '2026-12-01T08:00:00Z', read_at: null, subject: 'Work', ...over })
const page = (items: NotificationOut[], over: Partial<NotificationPageOut> = {}): NotificationPageOut => ({ items, next_cursor: null, unread_count: items.filter(item => item.read_at === null).length, ...over })

/** `mobile` is the phone width: the page puts its action in its own row there instead of the top bar. */
function setup(first: NotificationPageOut, { locale = 'de', mobile = false, withSidebar = false, fail = false }: { locale?: Locale; mobile?: boolean; withSidebar?: boolean; fail?: boolean } = {}) {
  window.matchMedia = ((query: string) => ({ matches: query.includes('640') ? !mobile : query.includes('1024') ? !mobile : false, media: query, addEventListener() {}, removeEventListener() {} })) as unknown as typeof window.matchMedia
  const list = spyOn(sdk, 'notificationsList').mockImplementation((async (options?: { query?: { cursor?: string; limit?: number } }) => fail ? Promise.reject(new Error('offline')) : ({ data: options?.query?.cursor ? page([entry('older', { subject: 'Old' })], { unread_count: first.unread_count }) : first })) as never)
  spyOn(sdk, 'mailSummary').mockResolvedValue({ data: { accounts: [], unread_total: 0, newsletter_senders: 0, last_sync_at: null, mail_scope_version: 1 } } as never)
  spyOn(sdk, 'chatConversationsList').mockResolvedValue({ data: [] } as never)
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const root = createRootRoute({ component: () => <QueryClientProvider client={client}><I18nProvider locale={locale}>{withSidebar && <Sidebar />}<Outlet /></I18nProvider></QueryClientProvider> })
  const notifications = createRoute({ getParentRoute: () => root, path: '/notifications', component: NotificationsPage })
  const accounts = createRoute({ getParentRoute: () => root, path: '/accounts', component: () => <p>Konten-Seite</p> })
  const mail = createRoute({ getParentRoute: () => root, path: '/mail', component: () => null })
  const index = createRoute({ getParentRoute: () => root, path: '/', component: () => null })
  const tasks = createRoute({ getParentRoute: () => root, path: '/tasks', component: () => null })
  const calendar = createRoute({ getParentRoute: () => root, path: '/calendar', component: () => null })
  const settings = createRoute({ getParentRoute: () => root, path: '/settings', component: () => null })
  const router = createRouter({ routeTree: root.addChildren([notifications, accounts, mail, index, tasks, calendar, settings]), history: createMemoryHistory({ initialEntries: ['/notifications'] }) })
  render(<RouterProvider router={router} />)
  return { list, client, router }
}

test('an entry reads from its kind and the current account name, in German', async () => {
  setup(page([entry('a'), entry('b', { subject: null, read_at: '2026-12-02T08:00:00Z' })]))
  expect(await screen.findByText('Für „Work“ ist eine neue Anmeldung nötig.')).toBeTruthy()
  // A removed account leaves a neutral entry, never a stored name.
  expect(screen.getByText('Für ein Konto ist eine neue Anmeldung nötig.')).toBeTruthy()
  expect(screen.getByRole('list', { name: 'Benachrichtigungen' }).querySelectorAll('li')).toHaveLength(2)
  await settle()
})

test('the same entries read in English', async () => {
  setup(page([entry('a'), entry('b', { subject: null })]), { locale: 'en' })
  expect(await screen.findByText('“Work” needs a new sign-in.')).toBeTruthy()
  expect(screen.getByText('An account needs a new sign-in.')).toBeTruthy()
  expect(screen.getByRole('button', { name: 'Mark all as read' })).toBeTruthy()
  await settle()
})

test('an unknown kind from a newer server reads as a neutral sentence in both languages', () => {
  expect(notificationText(de, { kind: 'something_new', subject: 'x' })).toBe(de.notifications.kinds.unknown)
  expect(notificationText(en, { kind: 'something_new', subject: 'x' })).toBe(en.notifications.kinds.unknown)
  expect(notificationText(de, { kind: 'toString', subject: null })).toBe(de.notifications.kinds.unknown)
})

test('unread entries are marked in text, and the sidebar count equals the unread entries of the list', async () => {
  setup(page([entry('a'), entry('b'), entry('c', { read_at: '2026-12-02T08:00:00Z' })]), { withSidebar: true })
  await waitFor(() => expect(document.querySelectorAll('.le-notification--unread')).toHaveLength(2))
  expect(document.querySelectorAll('.le-notification .le-sr')).toHaveLength(2)
  const link = screen.getByRole('link', { name: /Benachrichtigungen/ })
  await waitFor(() => expect(link.textContent).toContain('2'))
  await settle()
})

test('with nothing unread there is no badge and no mark-all button', async () => {
  setup(page([entry('a', { read_at: '2026-12-02T08:00:00Z' })]), { withSidebar: true })
  await screen.findByRole('list', { name: 'Benachrichtigungen' })
  expect(screen.queryByRole('button', { name: 'Alle als gelesen markieren' })).toBeNull()
  expect(screen.getByRole('link', { name: /Benachrichtigungen/ }).querySelector('.le-badge')).toBeNull()
  await settle()
})

test('opening an entry marks it read and goes to its target', async () => {
  const read = spyOn(sdk, 'notificationRead').mockResolvedValue({} as never)
  const { router } = setup(page([entry('a')]))
  fireEvent.click(await screen.findByRole('link', { name: /Für „Work“/ }))
  await waitFor(() => expect(read).toHaveBeenCalledWith({ path: { notification_id: 'a' }, throwOnError: true }))
  await waitFor(() => expect(router.state.location.pathname).toBe('/accounts'))
  await settle()
})

test('marking all read calls the server and refreshes the list; a failure shows a notice', async () => {
  const readAll = spyOn(sdk, 'notificationsReadAll').mockResolvedValue({ data: { marked: 1 } } as never)
  const { list } = setup(page([entry('a')]), { mobile: true })
  fireEvent.click(await screen.findByRole('button', { name: 'Alle als gelesen markieren' }))
  await waitFor(() => expect(readAll).toHaveBeenCalledTimes(1))
  await waitFor(() => expect(list.mock.calls.length).toBeGreaterThan(1))
  await settle()
  cleanup()
  spyOn(sdk, 'notificationsReadAll').mockRejectedValue(new Error('offline'))
  setup(page([entry('a')]))
  fireEvent.click(await screen.findByRole('button', { name: 'Alle als gelesen markieren' }))
  expect(await screen.findByText(de.notifications.actionError)).toBeTruthy()
  await settle()
})

test('an open list follows the count poll: a new entry and the badge appear together', async () => {
  const { list, client } = setup(page([entry('a')]), { withSidebar: true })
  expect(await screen.findByText('Für „Work“ ist eine neue Anmeldung nötig.')).toBeTruthy()
  await settle()
  const calls = list.mock.calls.length
  list.mockImplementation((async () => ({ data: page([entry('b', { subject: 'Fresh', created_at: '2026-12-02T08:00:00Z' }), entry('a')]) })) as never)
  // The poll of the badge fires; nothing touches the list directly.
  await act(async () => { await client.invalidateQueries({ queryKey: ['notifications', 'count'] }) })
  expect(await screen.findByText('Für „Fresh“ ist eine neue Anmeldung nötig.')).toBeTruthy()
  const link = screen.getByRole('link', { name: /Benachrichtigungen/ })
  await waitFor(() => expect(link.textContent).toContain('2'))
  expect(document.querySelectorAll('.le-notification--unread')).toHaveLength(2)
  // One count read and one list read, then the page rests: no loop.
  const after = list.mock.calls.length
  await settle()
  expect(list.mock.calls.length).toBe(after)
  expect(after).toBeGreaterThan(calls)
})

test('a failing count poll does not make the list ask again', async () => {
  const { list, client } = setup(page([entry('a')]), { withSidebar: true })
  await screen.findByText('Für „Work“ ist eine neue Anmeldung nötig.')
  await settle()
  list.mockImplementation((async (options?: { query?: { limit?: number } }) => options?.query?.limit === 1 ? Promise.reject(new Error('offline')) : { data: page([entry('a')]) }) as never)
  await act(async () => { await client.invalidateQueries({ queryKey: ['notifications', 'count'] }) })
  await settle()
  const after = list.mock.calls.length
  await settle()
  expect(list.mock.calls.length).toBe(after)
})

test('a failing list refresh is retried only after the next count poll, not in a loop', async () => {
  const { list, client } = setup(page([entry('a')]), { withSidebar: true })
  await screen.findByText('Für „Work“ ist eine neue Anmeldung nötig.')
  await settle()
  // The count sees a new entry, but the list cannot refresh.
  list.mockImplementation((async (options?: { query?: { limit?: number } }) => options?.query?.limit === 1 ? { data: page([entry('b'), entry('a')]) } : Promise.reject(new Error('offline'))) as never)
  const listCalls = () => list.mock.calls.filter(([options]) => (options as { query?: { limit?: number } } | undefined)?.query?.limit !== 1).length
  const before = listCalls()
  const poll = async () => {
    await act(async () => { await new Promise(resolve => setTimeout(resolve, 5)) })
    await act(async () => { await client.invalidateQueries({ queryKey: ['notifications', 'count'] }) })
    await settle()
  }
  await poll()
  const afterFirst = listCalls()
  expect(afterFirst).toBe(before + 1)
  for (let tick = 0; tick < 5; tick++) await settle()
  expect(listCalls()).toBe(afterFirst)
  // The next count poll is the next try.
  await poll()
  expect(listCalls()).toBe(afterFirst + 1)
  for (let tick = 0; tick < 5; tick++) await settle()
  expect(listCalls()).toBe(afterFirst + 1)
})

test('the badge keeps polling when its first read fails', () => {
  const interval = notificationsCountQuery().refetchInterval as unknown as (query: unknown) => number | false
  // No data yet (the first request failed): the poll is still scheduled.
  expect(interval({ state: { data: undefined } })).toBe(NOTIFICATIONS_POLL_MS)
  expect(interval({ state: { data: page([]) } })).toBe(NOTIFICATIONS_POLL_MS)
})

test('an empty list says so', async () => {
  setup(page([]))
  expect(await screen.findByText('Nichts Neues.')).toBeTruthy()
  expect(screen.queryByRole('list', { name: 'Benachrichtigungen' })).toBeNull()
  await settle()
})

test('a failed load says so and offers a retry that asks again', async () => {
  const { list } = setup(page([]), { fail: true })
  const retry = await screen.findByRole('button', { name: 'Noch mal versuchen' })
  expect(screen.getByText(de.notifications.loadError)).toBeTruthy()
  list.mockImplementation((async () => ({ data: page([entry('a')]) })) as never)
  fireEvent.click(retry)
  expect(await screen.findByText('Für „Work“ ist eine neue Anmeldung nötig.')).toBeTruthy()
  await settle()
})

test('older entries load page by page through the cursor', async () => {
  const { list } = setup(page([entry('a')], { next_cursor: 'next', unread_count: 1 }))
  fireEvent.click(await screen.findByRole('button', { name: 'Ältere laden' }))
  expect(await screen.findByText('Für „Old“ ist eine neue Anmeldung nötig.')).toBeTruthy()
  expect(list).toHaveBeenCalledWith(expect.objectContaining({ query: expect.objectContaining({ cursor: 'next' }) }))
  expect(screen.queryByRole('button', { name: 'Ältere laden' })).toBeNull()
  await settle()
})
