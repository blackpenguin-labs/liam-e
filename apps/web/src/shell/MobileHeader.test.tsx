import { afterAll, afterEach, expect, mock, spyOn, test } from 'bun:test'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { createMemoryHistory, createRootRoute, createRoute, createRouter, RouterProvider } from '@tanstack/react-router'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import * as sdk from '../api/generated/sdk.gen'
import { useChatSession } from '../chat/session'
import { inboxSearchSchema } from '../mail/filters'
import { Shell, resetShellSyncForTest } from '../routes/_app'

let width = 375
window.matchMedia = ((query: string) => ({ matches: query.includes('640') ? width >= 640 : query.includes('1024') ? width >= 1024 : query.includes('1440') ? width >= 1440 : false, media: query, addEventListener() {}, removeEventListener() {} })) as unknown as typeof window.matchMedia
// Uncover the stand-in screen from the test setup again for the files that follow.
afterAll(() => { delete (window as { matchMedia?: unknown }).matchMedia })
const summary = { accounts: [{ id: 'a', display_name: 'Privat', email_address: 'ich@example.com', provider: 'gmail', color_index: 0, state: 'ok' }], unread_total: 0, last_sync_at: null }
const conversations = [{ id: 'one', title: 'Erste Unterhaltung', account_scope_json: JSON.stringify({ account_ids: ['a'], selection: 'a' }), updated_at: new Date().toISOString() }]
function StartProbe() {
  const { composerTexts } = useChatSession()
  return <div data-testid="start" data-draft={composerTexts.new ?? ''} />
}
function ChatRoute() {
  const { setComposerText } = useChatSession()
  return <button onClick={() => setComposerText('one', 'Noch offen')}>type</button>
}
function setup(path: string) {
  width = 375
  spyOn(sdk, 'mailSyncAll').mockImplementation((async () => ({ data: {} })) as never)
  spyOn(sdk, 'mailSummary').mockImplementation((async () => ({ data: summary })) as never)
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } })
  client.setQueryData(['summary'], summary)
  client.setQueryData(['conversations'], conversations)
  const root = createRootRoute({ component: Shell })
  const index = createRoute({ getParentRoute: () => root, path: '/', component: StartProbe })
  const chat = createRoute({ getParentRoute: () => root, path: '/chat/$conversationId', component: ChatRoute })
  const router = createRouter({ routeTree: root.addChildren([index, chat]),history: createMemoryHistory({ initialEntries: [path] }) })
  render(<QueryClientProvider client={client}><RouterProvider router={router} /></QueryClientProvider>)
  return router
}
afterEach(() => { cleanup(); mock.restore(); resetShellSyncForTest() })
test('the phone plus carries the open conversation draft', async () => {
  const router = setup('/chat/one')
  fireEvent.click(await screen.findByRole('button', { name: 'type' }))
  fireEvent.click(screen.getByRole('button', { name: 'Neue Unterhaltung' }))
  await waitFor(() => expect(router.state.location.pathname).toBe('/'))
  const start = await screen.findByTestId('start')
  expect(start.dataset.draft).toBe('Noch offen')
})
test.each(['/', '/chat/one'])('the phone header offers a new conversation on %s', async path => {
  setup(path)
  expect(await screen.findByRole('button', { name: 'Neue Unterhaltung' })).toBeTruthy()
})
test.each(['/mail', '/calendar', '/tasks', '/accounts', '/settings', '/settings/language'])('the phone header offers no new conversation on %s', async path => {
  width = 375
  spyOn(sdk, 'mailSyncAll').mockImplementation((async () => ({ data: {} })) as never)
  spyOn(sdk, 'mailSummary').mockImplementation((async () => ({ data: summary })) as never)
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } })
  client.setQueryData(['summary'], summary)
  client.setQueryData(['conversations'], conversations)
  const root = createRootRoute({ component: Shell })
  const page = createRoute({ getParentRoute: () => root, path, component: () => <p>Seite</p> })
  const router = createRouter({ routeTree: root.addChildren([page]), history: createMemoryHistory({ initialEntries: [path] }) })
  render(<QueryClientProvider client={client}><RouterProvider router={router} /></QueryClientProvider>)
  expect(await screen.findByText('Seite')).toBeTruthy()
  expect(screen.queryByRole('button', { name: 'Neue Unterhaltung' })).toBeNull()
  // The spacer keeps the title centred.
  expect(document.querySelector('.le-mobile-header-spacer')).toBeTruthy()
})
// The router matches paths case-insensitively; the phone plus reads the conversation from the match.
test('the phone plus carries state from a conversation path in any spelling', async () => {
  const router = setup('/CHAT/one')
  fireEvent.click(await screen.findByRole('button', { name: 'type' }))
  fireEvent.click(screen.getByRole('button', { name: 'Neue Unterhaltung' }))
  await waitFor(() => expect(router.state.location.pathname).toBe('/'))
  const start = await screen.findByTestId('start')
  expect(start.dataset.draft).toBe('Noch offen')
})

// #215: a settings area shows „Zurück“ in place of the menu button and its own title.
test('in a settings area the phone header goes back to the settings list', async () => {
  width = 375
  spyOn(sdk, 'mailSyncAll').mockImplementation((async () => ({ data: {} })) as never)
  spyOn(sdk, 'mailSummary').mockImplementation((async () => ({ data: summary })) as never)
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } })
  client.setQueryData(['summary'], summary)
  client.setQueryData(['conversations'], conversations)
  const root = createRootRoute({ component: Shell })
  const settings = createRoute({ getParentRoute: () => root, path: '/settings', component: () => <p>Liste</p> })
  const controls = createRoute({ getParentRoute: () => root, path: '/settings/controls', component: () => <p>Wischen</p> })
  const router = createRouter({ routeTree: root.addChildren([settings, controls]), history: createMemoryHistory({ initialEntries: ['/settings/controls'] }) })
  render(<QueryClientProvider client={client}><RouterProvider router={router} /></QueryClientProvider>)
  expect(await screen.findByText('Wischen')).toBeTruthy()
  expect(screen.getByText('Wischgesten')).toBeTruthy()
  expect(screen.queryByRole('button', { name: 'Menü öffnen' })).toBeNull()
  fireEvent.click(screen.getByRole('button', { name: 'Zurück' }))
  await waitFor(() => expect(router.state.location.pathname).toBe('/settings'))
  expect(await screen.findByRole('button', { name: 'Menü öffnen' })).toBeTruthy()
  expect(screen.getByText('Einstellungen')).toBeTruthy()
})

// The phone header on /mail carries the same heading as the desktop list (mail/heading.ts): a
// selected named provider folder — matched by account and key together — shows its name, not
// "Posteingang".
test.each([
  ['/mail', 'Posteingang'],
  ['/mail?folder=SENT', 'Gesendet'],
  ['/mail?folder=ARCHIVE', 'Archiv'],
  ['/mail?folder=TRASH', 'Papierkorb'],
  // The account filter serializes as a JSON array in the URL, like a browser reload sees it.
  [`/mail?account=${encodeURIComponent('["a"]')}&provider_folder=${encodeURIComponent('PROVIDER:child')}`, 'April'],
  [`/mail?provider_folder=${encodeURIComponent('PROVIDER:child')}`, 'Posteingang'],
])('the phone header on %s shows "%s"', async (path, title) => {
  width = 375
  spyOn(sdk, 'mailSyncAll').mockImplementation((async () => ({ data: {} })) as never)
  spyOn(sdk, 'mailSummary').mockImplementation((async () => ({ data: summary })) as never)
  spyOn(sdk, 'mailNavigationAccount').mockImplementation((async () => ({ data: { status: 'ready', nodes: [{ id: 'PROVIDER:child', target: 'PROVIDER:child', kind: 'folder', name: 'April', path: 'April' }] } })) as never)
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } })
  client.setQueryData(['summary'], summary)
  const root = createRootRoute({ component: Shell })
  const mail = createRoute({ getParentRoute: () => root, path: '/mail', validateSearch: inboxSearchSchema, component: () => <p>Liste</p> })
  const router = createRouter({ routeTree: root.addChildren([mail]), history: createMemoryHistory({ initialEntries: [path] }) })
  render(<QueryClientProvider client={client}><RouterProvider router={router} /></QueryClientProvider>)
  expect(await screen.findByText('Liste')).toBeTruthy()
  const header = document.querySelector('.le-crumb--center')
  await waitFor(() => expect(header?.textContent).toBe(title))
})
