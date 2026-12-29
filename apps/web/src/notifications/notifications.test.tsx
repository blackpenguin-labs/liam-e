import { afterEach, expect, mock, spyOn, test } from 'bun:test'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { createMemoryHistory, createRootRoute, createRoute, createRouter, Outlet, RouterProvider } from '@tanstack/react-router'
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import * as sdk from '../api/generated/sdk.gen'
import { NOTIFICATIONS_PAGE, NOTIFICATIONS_POLL_MS, notificationsQuery } from '../api/queries'
import type { NotificationOut, NotificationPageOut } from '../api/generated/types.gen'
import { de } from '../i18n/de'
import { en } from '../i18n/en'
import { I18nProvider } from '../i18n/I18n'
import type { Locale } from '../i18n/locales'
import { inboxSearchSchema } from '../mail/filters'
import { Sidebar } from '../shell/Sidebar'
import { NotificationsPage, notificationText } from './NotificationsPage'

const originalMatchMedia = window.matchMedia
afterEach(() => { cleanup(); mock.restore(); window.matchMedia = originalMatchMedia })
const settle = (ms = 0) => act(async () => { await new Promise(resolve => setTimeout(resolve, ms)) })

const entry = (id: string, over: Partial<NotificationOut> = {}): NotificationOut => ({ id, kind: 'account_auth_expired', target: '/accounts', created_at: '2026-12-01T08:00:00Z', read_at: null, subject: 'Work', ...over })
const page = (items: NotificationOut[], over: Partial<NotificationPageOut> = {}): NotificationPageOut => ({ items, next_cursor: null, unread_count: items.filter(item => item.read_at === null).length, ...over })
type ListOptions = { query?: { cursor?: string; limit?: number } } | undefined
const limits = (list: { mock: { calls: unknown[][] } }) => list.mock.calls.map(([options]) => (options as ListOptions)?.query?.limit)

/**
 * `mobile` is the phone width: the page puts its action in its own row there instead of the top bar.
 * `pollMs` runs the query's own poll at that pace instead of once a minute. `retries` gives the
 * client the app's habit of retrying a failed read, so a test sees whether the query itself opts out.
 */
function setup(first: NotificationPageOut, { locale = 'de', mobile = false, withSidebar = false, fail = false, pollMs, retries = false }: { locale?: Locale; mobile?: boolean; withSidebar?: boolean; fail?: boolean; pollMs?: number; retries?: boolean } = {}) {
  window.matchMedia = ((query: string) => ({ matches: query.includes('640') ? !mobile : query.includes('1024') ? !mobile : false, media: query, addEventListener() {}, removeEventListener() {} })) as unknown as typeof window.matchMedia
  if (pollMs !== undefined) {
    const realSetInterval = globalThis.setInterval
    spyOn(globalThis, 'setInterval').mockImplementation(((handler: () => void, ms?: number) => realSetInterval(handler, ms === NOTIFICATIONS_POLL_MS ? pollMs : ms)) as never)
  }
  const list = spyOn(sdk, 'notificationsList').mockImplementation((async () => fail ? Promise.reject(new Error('offline')) : ({ data: first })) as never)
  spyOn(sdk, 'mailSummary').mockResolvedValue({ data: { accounts: [], unread_total: 0, newsletter_senders: 0, last_sync_at: null, mail_scope_version: 1 } } as never)
  spyOn(sdk, 'chatConversationsList').mockResolvedValue({ data: [] } as never)
  const client = new QueryClient({ defaultOptions: { queries: retries ? { retry: 3, retryDelay: 1 } : { retry: false } } })
  const root = createRootRoute({ component: () => <QueryClientProvider client={client}><I18nProvider locale={locale}>{withSidebar && <Sidebar />}<Outlet /></I18nProvider></QueryClientProvider> })
  const notifications = createRoute({ getParentRoute: () => root, path: '/notifications', component: NotificationsPage })
  const accounts = createRoute({ getParentRoute: () => root, path: '/accounts', component: () => <p>Konten-Seite</p> })
  // The inbox reads its filters from the search parameters, with the schema of the real route.
  const mail = createRoute({ getParentRoute: () => root, path: '/mail', validateSearch: inboxSearchSchema, component: () => null })
  const index = createRoute({ getParentRoute: () => root, path: '/', component: () => null })
  const tasks = createRoute({ getParentRoute: () => root, path: '/tasks', component: () => null })
  const calendar = createRoute({ getParentRoute: () => root, path: '/calendar', component: () => null })
  const settings = createRoute({ getParentRoute: () => root, path: '/settings', component: () => null })
  const router = createRouter({ routeTree: root.addChildren([notifications, accounts, mail, index, tasks, calendar, settings]), history: createMemoryHistory({ initialEntries: ['/notifications'] }) })
  render(<RouterProvider router={router} />)
  return { list, client, router }
}
const badge = () => screen.getByRole('link', { name: /Benachrichtigungen/ }).querySelector('.le-badge')?.textContent ?? null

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

for (const mobile of [false, true]) {
  for (const locale of ['de', 'en'] as const) {
    test(`the badge and the list are one response of one request (${locale}, ${mobile ? 'phone' : 'desktop'} width)`, async () => {
      const { list } = setup(page([entry('a'), entry('b'), entry('c', { read_at: '2026-12-02T08:00:00Z' })]), { withSidebar: true, locale, mobile })
      await waitFor(() => expect(document.querySelectorAll('.le-notification--unread')).toHaveLength(2))
      expect(document.querySelectorAll('.le-notification .le-sr')).toHaveLength(2)
      const link = screen.getByRole('link', { name: locale === 'de' ? /Benachrichtigungen/ : /Notifications/ })
      expect(link.querySelector('.le-badge')?.textContent).toBe('2')
      await settle()
      // The shell and the page did not each ask: there is no second answer that could differ.
      expect(limits(list)).toEqual([NOTIFICATIONS_PAGE])
    })
  }
}

test('with nothing unread there is no badge and no mark-all button', async () => {
  setup(page([entry('a', { read_at: '2026-12-02T08:00:00Z' })]), { withSidebar: true })
  await screen.findByRole('list', { name: 'Benachrichtigungen' })
  expect(screen.queryByRole('button', { name: 'Alle als gelesen markieren' })).toBeNull()
  expect(badge()).toBeNull()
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

test('opening an important-mail entry goes to the inbox filtered to its account, unread and important', async () => {
  // Fourth rework after PR #480: the target carries search parameters. Taken as a path, it gave
  // the link an address no route matches (`/mail?account=[…]…` as one path, brackets unescaped),
  // and the inbox was reached only where the history happened to split that address again.
  const read = spyOn(sdk, 'notificationRead').mockResolvedValue({} as never)
  // The target as `mail_target` in `api/notifications/triggers.py` stores it.
  const target = '/mail?account=%5B%22acc-1%22%5D&unread=true&important=true'
  const { router } = setup(page([entry('m', { kind: 'important_mail', target, count: 3 })]))
  const link = await screen.findByRole('link', { name: /3 wichtige Mails in „Work“/ })
  const address = link.getAttribute('href')
  fireEvent.click(link)
  await waitFor(() => expect(router.state.location.pathname).toBe('/mail'))
  expect(router.state.location.search).toEqual({ account: ['acc-1'], unread: true, important: true })
  expect(router.state.matches.at(-1)?.routeId as string).toBe('/mail')
  // The same address a push click compares with (`pwa/useOpenTarget.ts`), so a window that shows
  // this inbox is recognised as showing the target.
  expect(router.state.location.href).toBe(target)
  expect(read).toHaveBeenCalledWith({ path: { notification_id: 'm' }, throwOnError: true })
  // The address of the link is the target itself, so opening it in a new tab leads there too.
  expect(address).toBe(target)
  await settle()
})

test('a target with a fragment or without parameters opens as it is, and one that leaves the app opens the list', async () => {
  spyOn(sdk, 'notificationRead').mockResolvedValue({} as never)
  const first = setup(page([entry('a', { target: '/settings#top' })]))
  fireEvent.click(await screen.findByRole('link', { name: /Für „Work“/ }))
  await waitFor(() => expect(first.router.state.location.href).toBe('/settings#top'))
  await settle()
  cleanup()
  for (const target of ['//other.example.test/mail', 'https://other.example.test/', '/api/v1/mail/summary']) {
    const { router } = setup(page([entry('a', { target })]))
    const link = await screen.findByRole('link', { name: /Für „Work“/ })
    expect(link.getAttribute('href')).toBe('/notifications')
    fireEvent.click(link)
    await settle()
    expect(router.state.location.href).toBe('/notifications')
    cleanup()
  }
})

test('marking all read calls the server and refreshes badge and list together; a failure shows a notice', async () => {
  const readAll = spyOn(sdk, 'notificationsReadAll').mockResolvedValue({ data: { marked: 1 } } as never)
  const { list } = setup(page([entry('a')]), { mobile: true, withSidebar: true })
  const button = await screen.findByRole('button', { name: 'Alle als gelesen markieren' })
  list.mockImplementation((async () => ({ data: page([entry('a', { read_at: '2026-12-02T08:00:00Z' })]) })) as never)
  fireEvent.click(button)
  await waitFor(() => expect(readAll).toHaveBeenCalledTimes(1))
  await waitFor(() => expect(document.querySelectorAll('.le-notification--unread')).toHaveLength(0))
  expect(badge()).toBeNull()
  await settle()
  cleanup()
  spyOn(sdk, 'notificationsReadAll').mockRejectedValue(new Error('offline'))
  setup(page([entry('a')]))
  fireEvent.click(await screen.findByRole('button', { name: 'Alle als gelesen markieren' }))
  expect(await screen.findByText(de.notifications.actionError)).toBeTruthy()
  await settle()
})

test('the poll brings a new entry and a renamed account to the badge and the open list together', async () => {
  const { list } = setup(page([entry('a')]), { withSidebar: true, pollMs: 40 })
  expect(await screen.findByText('Für „Work“ ist eine neue Anmeldung nötig.')).toBeTruthy()
  expect(badge()).toBe('1')
  // Nothing is clicked from here on. The account was renamed elsewhere and another one expired.
  list.mockImplementation((async () => ({ data: page([entry('b', { subject: 'Fresh', created_at: '2026-12-02T08:00:00Z' }), entry('a', { subject: 'Office' })]) })) as never)
  expect(await screen.findByText('Für „Fresh“ ist eine neue Anmeldung nötig.')).toBeTruthy()
  expect(screen.getByText('Für „Office“ ist eine neue Anmeldung nötig.')).toBeTruthy()
  expect(screen.queryByText('Für „Work“ ist eine neue Anmeldung nötig.')).toBeNull()
  expect(badge()).toBe('2')
  expect(document.querySelectorAll('.le-notification--unread')).toHaveLength(2)
})

test('the poll shows a renamed and a removed account although no entry and no count changed', async () => {
  // Fourth rework, finding 6: the same IDs, order, read state and unread count before and after.
  // A refresh that waited for a new entry or another count would keep the old names.
  const before = page([entry('a'), entry('b', { subject: 'Home', read_at: '2026-12-02T08:00:00Z' })])
  const after = page([entry('a', { subject: 'Office' }), entry('b', { subject: null, read_at: '2026-12-02T08:00:00Z' })])
  expect(after.items.map(item => [item.id, item.read_at, item.created_at])).toEqual(before.items.map(item => [item.id, item.read_at, item.created_at]))
  expect(after.unread_count).toBe(before.unread_count)
  const { list } = setup(before, { withSidebar: true, pollMs: 40 })
  expect(await screen.findByText('Für „Work“ ist eine neue Anmeldung nötig.')).toBeTruthy()
  expect(screen.getByText('Für „Home“ ist eine neue Anmeldung nötig.')).toBeTruthy()
  expect(badge()).toBe('1')
  // Nothing is clicked from here on. One account was renamed elsewhere, the other one removed.
  list.mockImplementation((async () => ({ data: after })) as never)
  expect(await screen.findByText('Für „Office“ ist eine neue Anmeldung nötig.')).toBeTruthy()
  expect(await screen.findByText('Für ein Konto ist eine neue Anmeldung nötig.')).toBeTruthy()
  expect(screen.queryByText('Für „Work“ ist eine neue Anmeldung nötig.')).toBeNull()
  expect(screen.queryByText('Für „Home“ ist eine neue Anmeldung nötig.')).toBeNull()
  expect(badge()).toBe('1')
  expect(screen.getByRole('list', { name: 'Benachrichtigungen' }).querySelectorAll('li')).toHaveLength(2)
  expect(document.querySelectorAll('.le-notification--unread')).toHaveLength(1)
})

test('a first load that failed is asked again by the poll, without a retry in between', async () => {
  // Third rework, findings 6 and 7. The client would retry three times at once; the query opts out.
  const { list } = setup(page([entry('a')]), { fail: true, withSidebar: true, pollMs: 300, retries: true })
  expect(await screen.findByText(de.notifications.loadError)).toBeTruthy()
  await settle(60)
  expect(list).toHaveBeenCalledTimes(1)
  expect(badge()).toBeNull()
  // The server answers again. Nobody presses „Noch mal versuchen“: the next poll loads the list.
  list.mockImplementation((async () => ({ data: page([entry('a')]) })) as never)
  expect(await screen.findByText('Für „Work“ ist eine neue Anmeldung nötig.')).toBeTruthy()
  expect(screen.queryByText(de.notifications.loadError)).toBeNull()
  expect(badge()).toBe('1')
})

test('a refresh that fails is asked once, keeps the list, and waits for the next poll', async () => {
  const { list, client } = setup(page([entry('a')]), { retries: true })
  await screen.findByText('Für „Work“ ist eine neue Anmeldung nötig.')
  await settle()
  expect(list).toHaveBeenCalledTimes(1)
  list.mockImplementation((async () => Promise.reject(new Error('offline'))) as never)
  await act(async () => { await client.invalidateQueries({ queryKey: ['notifications'] }) })
  // Long enough for every retry the client would have made.
  await settle(60)
  expect(list).toHaveBeenCalledTimes(2)
  expect(screen.getByText('Für „Work“ ist eine neue Anmeldung nötig.')).toBeTruthy()
  expect(screen.queryByText(de.notifications.loadError)).toBeNull()
})

test('the query polls at the fixed interval in every state and never retries', () => {
  const options = notificationsQuery()
  const interval = options.refetchInterval as unknown as (query: unknown) => number | false
  expect([...options.queryKey]).toEqual(['notifications'])
  expect(options.retry).toBe(false)
  // No data yet, a failed load, loaded data: the poll is scheduled all the same.
  expect(interval({ state: { data: undefined, status: 'pending' } })).toBe(NOTIFICATIONS_POLL_MS)
  expect(interval({ state: { data: undefined, status: 'error' } })).toBe(NOTIFICATIONS_POLL_MS)
  expect(interval({ state: { data: page([]), status: 'success' } })).toBe(NOTIFICATIONS_POLL_MS)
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

test('older entries arrive in the same request as the count, and leaving the list ends the wider request', async () => {
  const older = page([entry('a'), entry('older', { subject: 'Old', read_at: '2026-11-20T08:00:00Z' })])
  const { list } = setup(page([entry('a')], { next_cursor: 'next' }), { withSidebar: true })
  const more = await screen.findByRole('button', { name: 'Ältere laden' })
  list.mockImplementation((async (options: ListOptions) => ({ data: (options?.query?.limit ?? 0) > NOTIFICATIONS_PAGE ? older : page([entry('a')], { next_cursor: 'next' }) })) as never)
  fireEvent.click(more)
  expect(await screen.findByText('Für „Old“ ist eine neue Anmeldung nötig.')).toBeTruthy()
  // No cursor and no second page: the newest entries are asked again, one page more of them.
  expect(list.mock.calls.every(([options]) => (options as ListOptions)?.query?.cursor === undefined)).toBe(true)
  expect(limits(list)).toEqual([NOTIFICATIONS_PAGE, 1 + NOTIFICATIONS_PAGE])
  expect(screen.queryByRole('button', { name: 'Ältere laden' })).toBeNull()
  expect(badge()).toBe('1')
  await settle()
  cleanup()
  list.mockClear()
  setup(page([entry('a')]), { withSidebar: true })
  await screen.findByText('Für „Work“ ist eine neue Anmeldung nötig.')
  await settle()
  expect(limits(list)).toEqual([NOTIFICATIONS_PAGE])
})

test('every entry is reachable: the list goes on past 200 entries while older ones exist', async () => {
  // Fourth rework, finding 5. Entry 201 is unread: it counts in the badge, so it must be openable.
  const shown = 200
  const newest = Array.from({ length: shown }, (_, index) => entry(`n${index}`, { read_at: '2026-12-02T08:00:00Z' }))
  const oldest = entry('oldest', { subject: 'Old', created_at: '2026-11-01T08:00:00Z' })
  const read = spyOn(sdk, 'notificationRead').mockResolvedValue({} as never)
  const { list, client } = setup(page([]), { withSidebar: true })
  list.mockImplementation((async (options: ListOptions) => {
    const all = [...newest, oldest], limit = options?.query?.limit ?? 0
    return { data: page(all.slice(0, limit), { next_cursor: limit < all.length ? 'next' : null, unread_count: 1 }) }
  }) as never)
  const rows = () => screen.queryByRole('list', { name: 'Benachrichtigungen' })?.querySelectorAll('li').length ?? 0
  await act(async () => { await client.invalidateQueries({ queryKey: ['notifications'] }) })
  // „Ältere laden“ until the list holds the 200 newest entries; the older one is still missing.
  while (rows() < shown) {
    const before = rows()
    fireEvent.click(await screen.findByRole('button', { name: 'Ältere laden' }))
    await waitFor(() => expect(rows()).toBeGreaterThan(before))
  }
  expect(rows()).toBe(shown)
  expect(badge()).toBe('1')
  expect(screen.queryByText('Für „Old“ ist eine neue Anmeldung nötig.')).toBeNull()

  fireEvent.click(await screen.findByRole('button', { name: 'Ältere laden' }))

  const last = await screen.findByRole('link', { name: /Für „Old“/ })
  expect(rows()).toBe(shown + 1)
  expect(limits(list).at(-1)).toBe(shown + NOTIFICATIONS_PAGE)
  expect(list.mock.calls.every(([options]) => (options as ListOptions)?.query?.cursor === undefined)).toBe(true)
  // Nothing older is left, and the entry behind the badge can be opened and marked read.
  expect(screen.queryByRole('button', { name: 'Ältere laden' })).toBeNull()
  fireEvent.click(last)
  await waitFor(() => expect(read).toHaveBeenCalledWith({ path: { notification_id: 'oldest' }, throwOnError: true }))
  await settle()
})
