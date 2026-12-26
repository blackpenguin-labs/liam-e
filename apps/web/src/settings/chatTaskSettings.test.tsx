// i18n-exempt: synthetic API fixtures and route paths.
import { afterEach, expect, test } from 'bun:test'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { createMemoryHistory, createRootRoute, createRoute, createRouter, Outlet, RouterProvider } from '@tanstack/react-router'
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { client as api } from '../api/generated/client.gen'
import type { ChatTaskSettingsOut } from '../api/generated/types.gen'
import { defaultTaskScope } from '../chat/session'
import type { Catalogue } from '../i18n/catalogue'
import { de } from '../i18n/de'
import { en } from '../i18n/en'
import { I18nProvider } from '../i18n/I18n'
import { Settings } from '../prompts/Settings'
import { ChatTaskSettings } from './ChatTaskSettings'

const originalFetch = globalThis.fetch
const originalConfig = api.getConfig()
const off: ChatTaskSettingsOut = { version: 1, task_source: 'none', task_source_account_id: null, google_tasks_enabled: false }
const account = (id: string, name: string) => ({ id, display_name: name, email_address: `${id}@example.org`, provider: 'gmail', color_index: 0, unread: 0, state: 'ok' })
type Sent = { expected_version: number; task_source: ChatTaskSettingsOut['task_source']; task_source_account_id: string | null; google_tasks_enabled: boolean }
let patches: Sent[]
let summaries: string[]

function setup({ stored = off, accounts = [account('a', 'Privat'), account('b', 'Arbeit')], refuse, googleConnected = true, locale = 'de' as 'de' | 'en' }: {
  stored?: ChatTaskSettingsOut
  accounts?: ReturnType<typeof account>[]
  // Answers a save instead of storing it.
  refuse?: (body: Sent) => Response | undefined
  googleConnected?: boolean
  locale?: 'de' | 'en'
} = {}) {
  patches = []
  summaries = []
  let state = stored
  api.setConfig({ baseUrl: 'https://api.example.test' })
  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const request = input instanceof Request ? input : new Request(input, init)
    const url = new URL(request.url)
    if (url.pathname.endsWith('/settings/chat/tasks')) {
      if (request.method === 'PATCH') {
        const body = await request.clone().json() as Sent
        patches.push(body)
        const refused = refuse?.(body)
        if (refused) return refused
        state = { version: state.version + 1, task_source: body.task_source, task_source_account_id: body.task_source_account_id, google_tasks_enabled: body.google_tasks_enabled }
      }
      return Response.json(state)
    }
    if (url.pathname.endsWith('/google-tasks')) return Response.json({ binding_id: googleConnected ? 'binding' : null, needs_reconnect: false })
    if (url.pathname.endsWith('/mail/summary')) {
      summaries.push(url.search)
      return Response.json({ mail_scope_version: 1, accounts, unread_total: 0, newsletter_senders: 0, last_sync_at: null })
    }
    return Response.json({})
  }) as typeof fetch
  const query = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } })
  const root = createRootRoute({ component: () => <I18nProvider locale={locale}><QueryClientProvider client={query}><Outlet /></QueryClientProvider></I18nProvider> })
  const settings = createRoute({ getParentRoute: () => root, path: '/settings', component: Settings })
  const tasks = createRoute({ getParentRoute: () => settings, path: '/tasks', component: ChatTaskSettings })
  const router = createRouter({ routeTree: root.addChildren([settings.addChildren([tasks])]), history: createMemoryHistory({ initialEntries: ['/settings/tasks'] }) })
  render(<RouterProvider router={router} />)
  return { query, replace: (next: ChatTaskSettingsOut) => { state = next } }
}
const refused = (status: number, code: string) => Response.json({ detail: { code, message: 'test-only' } }, { status })
const section = async (texts: Catalogue = de) => (await screen.findByRole('heading', { name: texts.chatTasks.title })).closest('section') as HTMLElement
const picker = async (texts: Catalogue = de) => within(await section(texts)).findByRole('button', { name: texts.chatTasks.source })
const choose = async (name: string) => {
  fireEvent.click(await picker())
  fireEvent.click(await screen.findByRole('menuitemradio', { name }))
}
const save = () => fireEvent.click(screen.getAllByRole('button', { name: de.settingsUi.save })[0]!)

afterEach(() => { cleanup(); globalThis.fetch = originalFetch; api.setConfig(originalConfig) })

test('shows the saved default, offers every source and only the accounts the chat may use', async () => {
  setup()
  expect((await screen.findByRole('link', { name: de.settingsNav.items.tasks.label })).getAttribute('aria-current')).toBe('page')
  const chip = await picker()
  expect(chip.textContent).toContain(de.chatTasks.none)
  expect((await section()).textContent).toContain(de.chatTasks.focusHint)
  const google = screen.getByRole('switch', { name: de.chatTasks.google })
  expect(google.getAttribute('aria-checked')).toBe('false')
  // The account list is the chat's own: active accounts the chat was granted.
  expect(summaries).toEqual(['?chat_scope=true'])
  fireEvent.click(chip)
  const items = await screen.findAllByRole('menuitemradio')
  expect(items.map(item => item.textContent)).toEqual([de.chatTasks.none, de.tasks.allSources, de.tasks.unlinked, de.chatTasks.account('Privat'), de.chatTasks.account('Arbeit')])
  expect(items.map(item => item.getAttribute('aria-checked'))).toEqual(['true', 'false', 'false', 'false', 'false'])
  // Nothing changed yet, so there is nothing to save.
  expect(screen.queryByRole('button', { name: de.settingsUi.save })).toBeNull()
})

test('an unavailable Google connection cannot be enabled and points to the connection', async () => {
  setup({ googleConnected: false })
  await screen.findByText(de.chatTasks.googleUnavailable)
  expect((screen.getByRole('switch', { name: de.chatTasks.google }) as HTMLButtonElement).disabled).toBe(true)
})

test('saving sends the source, the Google Tasks switch and the version the choice was made from', async () => {
  const { query } = setup()
  await choose(de.tasks.allSources)
  expect((await picker()).textContent).toContain(de.tasks.allSources)
  fireEvent.click(screen.getByRole('switch', { name: de.chatTasks.google }))
  expect(patches).toEqual([])
  save()
  await screen.findByText(de.settingsUi.saved)
  expect(patches).toEqual([{ expected_version: 1, task_source: 'all', task_source_account_id: null, google_tasks_enabled: true }])
  // New conversations read the same cache entry.
  expect(query.getQueryData<ChatTaskSettingsOut>(['chat-task-settings'])).toEqual({ version: 2, task_source: 'all', task_source_account_id: null, google_tasks_enabled: true })
  expect(screen.queryByRole('button', { name: de.settingsUi.save })).toBeNull()

  await choose(de.chatTasks.account('Arbeit'))
  save()
  await waitFor(() => expect(patches).toHaveLength(2))
  expect(patches[1]).toEqual({ expected_version: 2, task_source: 'account', task_source_account_id: 'b', google_tasks_enabled: true })

  // Leaving an account clears its id again.
  await waitFor(() => expect(query.getQueryData<ChatTaskSettingsOut>(['chat-task-settings'])?.version).toBe(3))
  await choose(de.tasks.unlinked)
  save()
  await waitFor(() => expect(patches).toHaveLength(3))
  expect(patches[2]).toEqual({ expected_version: 3, task_source: 'unlinked', task_source_account_id: null, google_tasks_enabled: true })
})

test('discarding restores the saved default without a request', async () => {
  setup({ stored: { version: 4, task_source: 'unlinked', task_source_account_id: null, google_tasks_enabled: true } })
  await choose(de.chatTasks.none)
  fireEvent.click(screen.getByRole('switch', { name: de.chatTasks.google }))
  fireEvent.click(screen.getAllByRole('button', { name: de.settingsUi.discard })[0]!)
  expect((await picker()).textContent).toContain(de.tasks.unlinked)
  expect(screen.getByRole('switch', { name: de.chatTasks.google }).getAttribute('aria-checked')).toBe('true')
  expect(patches).toEqual([])
  expect(screen.queryByRole('button', { name: de.settingsUi.save })).toBeNull()
})

test('negative case: a version conflict locks the choice and reloading shows the competing default', async () => {
  const { replace } = setup({ refuse: () => refused(409, 'version_conflict') })
  await choose(de.tasks.allSources)
  save()
  const notice = (await screen.findByText(de.chatTasks.conflict)).closest('.le-notice') as HTMLElement
  expect(patches).toHaveLength(1)
  // No silent retry, and no way to send the stale choice again.
  expect(within(await section()).queryByRole('button', { name: de.chatTasks.source })).toBeNull()
  expect((screen.getByRole('switch', { name: de.chatTasks.google }) as HTMLButtonElement).disabled).toBe(true)
  expect((screen.getAllByRole('button', { name: de.settingsUi.save })[0] as HTMLButtonElement).disabled).toBe(true)
  replace({ version: 7, task_source: 'unlinked', task_source_account_id: null, google_tasks_enabled: true })
  fireEvent.click(within(notice).getByRole('button', { name: de.settingsUi.reload }))
  await waitFor(async () => expect((await picker()).textContent).toContain(de.tasks.unlinked))
  expect(screen.queryByText(de.chatTasks.conflict)).toBeNull()
  expect(patches).toHaveLength(1)
})

test.each([
  [422, 'chat_task_settings_invalid', de.chatTasks.invalid],
  [403, 'google_tasks_owner_required', de.chatTasks.ownerRequired],
  [503, 'settings_unavailable', de.settingsUi.saveError],
] as const)('negative case: a refused save (%i %s) names its cause and keeps the saved default', async (status, code, text) => {
  const { query } = setup({ refuse: () => refused(status, code) })
  await choose(de.chatTasks.account('Privat'))
  fireEvent.click(screen.getByRole('switch', { name: de.chatTasks.google }))
  save()
  expect(await screen.findByText(text)).toBeTruthy()
  expect(screen.queryByText(de.settingsUi.saved)).toBeNull()
  expect(query.getQueryData<ChatTaskSettingsOut>(['chat-task-settings'])).toEqual(off)
  // The refusal text never repeats what the server sent.
  expect(document.body.textContent).not.toContain('test-only')
})

test('negative case: a saved account the chat may no longer use is named as unavailable and cannot be saved again', async () => {
  const stored: ChatTaskSettingsOut = { version: 2, task_source: 'account', task_source_account_id: 'gone', google_tasks_enabled: false }
  setup({ stored })
  expect((await picker()).textContent).toContain(de.chatTasks.account(de.prompts.scopeUnavailable))
  expect(screen.getByText(de.chatTasks.unavailableNotice)).toBeTruthy()
  // What a new conversation would send meanwhile: nothing.
  expect(defaultTaskScope(stored, null, [account('a', 'Privat')])).toEqual({ source: 'none', google: false })
  // Another change does not make the unavailable account savable.
  fireEvent.click(screen.getByRole('switch', { name: de.chatTasks.google }))
  expect((screen.getAllByRole('button', { name: de.settingsUi.save })[0] as HTMLButtonElement).disabled).toBe(true)
  await choose(de.chatTasks.account('Privat'))
  expect(screen.queryByText(de.chatTasks.unavailableNotice)).toBeNull()
  save()
  await screen.findByText(de.settingsUi.saved)
  expect(patches).toEqual([{ expected_version: 2, task_source: 'account', task_source_account_id: 'a', google_tasks_enabled: true }])
})

test('a default that cannot be loaded offers a reload', async () => {
  let fail = true
  setup()
  const original = globalThis.fetch
  globalThis.fetch = ((input: RequestInfo | URL, init?: RequestInit) => {
    const request = input instanceof Request ? input : new Request(input, init)
    return fail && request.url.endsWith('/settings/chat/tasks') ? Promise.resolve(refused(503, 'settings_unavailable')) : original(input, init)
  }) as typeof fetch
  const notice = (await screen.findByText(de.settingsUi.error)).closest('.le-notice') as HTMLElement
  expect(within(await section()).queryByRole('switch')).toBeNull()
  fail = false
  await act(async () => { fireEvent.click(within(notice).getByRole('button', { name: de.settingsUi.reload })) })
  expect((await picker()).textContent).toContain(de.chatTasks.none)
})

test('English labels', async () => {
  setup({ locale: 'en', stored: { version: 1, task_source: 'account', task_source_account_id: 'b', google_tasks_enabled: true } })
  expect((await picker(en)).textContent).toContain(en.chatTasks.account('Arbeit'))
  expect(screen.getByRole('switch', { name: en.chatTasks.google }).getAttribute('aria-checked')).toBe('true')
  expect((await section(en)).textContent).toContain(en.chatTasks.description)
})

test.each([
  ['no saved default', undefined, null, { source: 'none' }],
  ['all without focus', { ...off, task_source: 'all', google_tasks_enabled: true }, null, { source: 'all', google: true }],
  ['all with focus', { ...off, task_source: 'all' }, 'a', { source: 'account_and_unlinked', account_id: 'a', google: false }],
  ['personal tasks without focus', { ...off, task_source: 'unlinked' }, null, { source: 'unlinked', google: false }],
  ['personal tasks with focus', { ...off, task_source: 'unlinked', google_tasks_enabled: true }, 'a', { source: 'none', google: true }],
  ['a granted account', { ...off, task_source: 'account', task_source_account_id: 'b' }, null, { source: 'account', account_id: 'b', google: false }],
  ['the account in focus', { ...off, task_source: 'account', task_source_account_id: 'a' }, 'a', { source: 'account', account_id: 'a', google: false }],
  ['another account than the one in focus', { ...off, task_source: 'account', task_source_account_id: 'b' }, 'a', { source: 'none', google: false }],
  ['an unknown account', { ...off, task_source: 'account', task_source_account_id: 'gone' }, null, { source: 'none', google: false }],
  ['an account source without an id', { ...off, task_source: 'account' }, null, { source: 'none', google: false }],
] as const)('a new conversation starts from %s', (_case, settings, focus, expected) => {
  expect(defaultTaskScope(settings as ChatTaskSettingsOut | undefined, focus, [{ id: 'a' }, { id: 'b' }])).toEqual(expected as never)
})

test('an account default grants nothing before the chat account list is known', () => {
  expect(defaultTaskScope({ ...off, task_source: 'account', task_source_account_id: 'a' }, null, undefined)).toEqual({ source: 'none', google: false })
})
