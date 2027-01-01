import { useState } from 'react'
import { afterEach, expect, mock, spyOn, test } from 'bun:test'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { createMemoryHistory, createRootRoute, createRoute, createRouter, RouterProvider } from '@tanstack/react-router'
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import type { AccountNavigationOut, NavigationNode } from '../api/generated/types.gen'
import * as sdk from '../api/generated/sdk.gen'
import { inboxSearchSchema } from '../mail/filters'
import { Sidebar } from './Sidebar'

const summary = { accounts: [
  { id: 'a', display_name: 'Büro', email_address: 'me@example.org', state: 'ok', last_sync_at: '2026-12-01T10:00:00Z' },
  { id: 'b', display_name: 'Privat', email_address: 'x@example.org', state: 'ok', last_sync_at: '2026-12-01T10:00:00Z', action_capabilities: { move: false } },
], unread_total: 3, last_sync_at: null }

const named: NavigationNode = { id: 'PROVIDER:1', target: 'PROVIDER:1', kind: 'folder', name: 'Rechnungen', path: 'Rechnungen', unread: 2 }

function setup({ path = '/', collapsed = false, remount = false, folders = [{ id: 'f', name: 'Projekte', kind: 'folder' }, { id: 'l', name: 'Später', kind: 'label' }] as unknown[], onNavigate = () => {}, inventories = { a: { status: 'ready', nodes: [named], unread: 2 } } as Record<string, AccountNavigationOut> } = {}) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  client.setQueryData(['summary'], summary)
  client.setQueryData(['conversations'], [])
  const app = spyOn(sdk, 'mailFoldersList').mockResolvedValue({ data: folders } as never)
  const provider = spyOn(sdk, 'mailNavigationAccount').mockImplementation(async options => ({
    data: inventories[options.path.account_id] ?? { status: 'unsupported', nodes: [] },
  }) as never)
  spyOn(sdk, 'mailNavigationUnread').mockResolvedValue({ data: { app: { f: 1 }, accounts: { a: { SENT: 2 }, b: { SENT: 4 } } } } as never)
  spyOn(sdk, 'mailSummary').mockResolvedValue({ data: summary } as never)
  const root = createRootRoute({ component: () => remount ? <Menu /> : <Sidebar collapsed={collapsed} onNavigate={onNavigate} /> })
  const index = createRoute({ getParentRoute: () => root, path: '/', component: () => null })
  const mail = createRoute({ getParentRoute: () => root, path: '/mail', validateSearch: inboxSearchSchema, component: () => null })
  const router = createRouter({ routeTree: root.addChildren([index, mail]), history: createMemoryHistory({ initialEntries: [path] }) })
  render(<QueryClientProvider client={client}><RouterProvider router={router} /></QueryClientProvider>)
  return { app, provider, router, client }
}
// Like the phone drawer: the sidebar unmounts when the menu closes.
function Menu() {
  const [open, setOpen] = useState(true)
  return <><button type="button" onClick={() => setOpen(value => !value)}>Menu</button>{open && <Sidebar />}</>
}
afterEach(() => { cleanup(); mock.restore() })

test('the folder list is closed outside the mail view and asks nothing', async () => {
  const { app, provider } = setup()
  const toggle = await screen.findByRole('button', { name: 'Ordner anzeigen' })
  expect(toggle.getAttribute('aria-expanded')).toBe('false')
  expect(app).not.toHaveBeenCalled()
  expect(provider).not.toHaveBeenCalled()
  fireEvent.click(toggle)
  expect(await screen.findByRole('link', { name: /^Projekte / })).toBeTruthy()
  expect(screen.getByRole('button', { name: 'Ordner ausblenden' }).getAttribute('aria-expanded')).toBe('true')
})
test('keeps global app folders separate from per-account inventories', async () => {
  let navigated = 0
  const { provider, router } = setup({ path: '/mail', onNavigate: () => { navigated++ } })
  const folder = await screen.findByRole('link', { name: /^Projekte / })
  const named = await screen.findByRole('link', { name: /^Rechnungen / })
  expect(screen.queryByRole('link', { name: 'Später' })).toBeNull()
  expect(screen.getByRole('group', { name: 'Büro' }).contains(named)).toBe(true)
  expect(await screen.findByText('Für dieses Konto sind keine Anbieter-Ordner oder Labels verfügbar.')).toBeTruthy()
  expect(provider).toHaveBeenCalledTimes(2)
  fireEvent.click(folder)
  await waitFor(() => expect(router.state.location.search).toEqual({ app_folder: 'f' }))
  await waitFor(() => expect(folder.getAttribute('aria-current')).toBe('page'))
  expect(named.getAttribute('aria-current')).toBeNull()
  fireEvent.click(named)
  await waitFor(() => expect(router.state.location.search).toEqual({ account: ['a'], provider_folder: 'PROVIDER:1' }))
  expect(navigated).toBe(2)
})
test('a toggle ends when the owner enters or leaves the mail view', async () => {
  const { router } = setup({ path: '/mail' })
  fireEvent.click(await screen.findByRole('button', { name: 'Ordner ausblenden' }))
  await router.navigate({ to: '/' })
  fireEvent.click(await screen.findByRole('button', { name: 'Ordner anzeigen' }))
  await screen.findByRole('button', { name: 'Ordner ausblenden' })
  await router.navigate({ to: '/mail' })
  expect(await screen.findByRole('button', { name: 'Ordner ausblenden' })).toBeTruthy()
  await router.navigate({ to: '/' })
  expect(await screen.findByRole('button', { name: 'Ordner anzeigen' })).toBeTruthy()
})
test('a toggle survives closing and reopening the menu', async () => {
  setup({ path: '/mail', remount: true })
  fireEvent.click(await screen.findByRole('button', { name: 'Ordner ausblenden' }))
  const menu = screen.getByRole('button', { name: 'Menu' })
  fireEvent.click(menu)
  fireEvent.click(menu)
  expect(await screen.findByRole('button', { name: 'Ordner anzeigen' })).toBeTruthy()
})
test('a failed load is not reported as no folders', async () => {
  const { app } = setup()
  app.mockRejectedValue(new Error('down'))
  fireEvent.click(await screen.findByRole('button', { name: 'Ordner anzeigen' }))
  expect(await screen.findByText('Nicht alle Ordner konnten geladen werden.')).toBeTruthy()
  expect(screen.queryByText('Keine Ordner')).toBeNull()
})
test('the built-in folders remain available without app or provider folders', async () => {
  const { router } = setup({ path: '/mail?account=%5B%22a%22%5D', folders: [] })
  for (const [name, folder] of [['Gesendet', 'SENT'], ['Archiv', 'ARCHIVE'], ['Papierkorb', 'TRASH']] as const) {
    const link = await screen.findByRole('link', { name: new RegExp(`^${name} `, 'u') })
    fireEvent.click(link)
    await waitFor(() => expect(router.state.location.search).toEqual({ folder, account: ['a'] }))
    await waitFor(() => expect(link.getAttribute('aria-current')).toBe('page'))
  }
  expect(screen.getByRole('link', { name: /Posteingang/ }).textContent).toBe('Posteingang3')
})
test('the tablet toolbar has neither toggle nor list', async () => {
  setup({ path: '/mail', collapsed: true })
  await screen.findByRole('link', { name: /Posteingang/ })
  expect(screen.queryByRole('button', { name: /Ordner/ })).toBeNull()
})

const gmailNodes: NavigationNode[] = [
  { id: 'Label_1', target: 'Label_1', kind: 'label', name: 'Projekte', path: 'Projekte', unread: 1 },
  { id: 'Label_2', target: 'Label_2', parent_id: 'Label_1', kind: 'label', name: 'Frühling', path: 'Projekte/Frühling', unread: 1 },
  { id: 'Label_3', target: 'Label_3', parent_id: 'Label_1', kind: 'label', name: 'Sommer', path: 'Projekte/Sommer', unread: 0 },
]

test('account and label disclosures leave selection alone, keep account keys separate, and render refreshed counts', async () => {
  const inventories: Record<string, AccountNavigationOut> = {
    a: { status: 'ready', nodes: gmailNodes, unread: 1 },
    b: { status: 'ready', nodes: [{ ...gmailNodes[0]!, unread: 0 }], unread: 0 },
  }
  const { router, client, provider } = setup({ path: '/mail', inventories, folders: [] })
  const a = within(await screen.findByRole('group', { name: 'Büro' }))
  const b = within(await screen.findByRole('group', { name: 'Privat' }))
  const parent = await a.findByRole('link', { name: /^Projekte 1 ungelesen in/ })
  expect(a.queryByRole('link', { name: /^Frühling/ })).toBeNull()
  fireEvent.click(parent)
  await waitFor(() => expect(router.state.location.search).toEqual({ account: ['a'], provider_label: 'Label_1' }))
  const expand = a.getByRole('button', { name: 'Projekte aufklappen' })
  expect(expand.getAttribute('aria-expanded')).toBe('false')
  fireEvent.click(expand)
  expect(expand.getAttribute('aria-expanded')).toBe('true')
  expect(document.getElementById(expand.getAttribute('aria-controls')!)).toBeTruthy()
  const child = a.getByRole('link', { name: 'Frühling 1 ungelesen' })
  expect(a.getByRole('link', { name: 'Sommer nichts ungelesen' }).querySelector('[aria-hidden="true"]')).toBeTruthy()
  expect(parent.getAttribute('aria-current')).toBe('page')
  expect(b.getByRole('link', { name: /^Projekte / }).getAttribute('aria-current')).toBeNull()
  fireEvent.click(child)
  await waitFor(() => expect(router.state.location.search).toEqual({ account: ['a'], provider_label: 'Label_2' }))
  fireEvent.click(a.getByRole('button', { name: 'Büro zuklappen' }))
  expect(a.queryByRole('link', { name: /^Frühling/ })).toBeNull()
  expect(router.state.location.search).toEqual({ account: ['a'], provider_label: 'Label_2' })
  fireEvent.click(a.getByRole('button', { name: 'Büro aufklappen' }))
  expect(a.getByRole('link', { name: 'Frühling 1 ungelesen' }).getAttribute('aria-current')).toBe('page')
  expect(provider).toHaveBeenCalledTimes(2)
  inventories.a = { status: 'ready', nodes: gmailNodes.map(node => ({ ...node, unread: 0 })), unread: 0 }
  await act(async () => { await client.invalidateQueries({ queryKey: ['mail-navigation'] }) })
  expect((await a.findByRole('link', { name: 'Frühling nichts ungelesen' })).getAttribute('aria-current')).toBe('page')
})

test('incomplete discovery preserves known destinations but distinguishes unknown counts from zero', async () => {
  setup({ path: '/mail', inventories: {
    a: { status: 'partial', nodes: [named] },
    b: { status: 'ready', nodes: [], unread: 0 },
  } })
  expect(await screen.findByRole('link', { name: 'Rechnungen Ungelesen-Zahl nicht verfügbar' })).toBeTruthy()
  expect(await screen.findByText('Nicht alle Ordner konnten geladen werden.')).toBeTruthy()
  expect(await screen.findByText('Keine Ordner oder Labels.')).toBeTruthy()
})
