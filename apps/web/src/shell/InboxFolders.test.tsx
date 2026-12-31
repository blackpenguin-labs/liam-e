import { useState } from 'react'
import { afterEach, expect, mock, spyOn, test } from 'bun:test'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { createMemoryHistory, createRootRoute, createRoute, createRouter, RouterProvider } from '@tanstack/react-router'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import * as sdk from '../api/generated/sdk.gen'
import { inboxSearchSchema } from '../mail/filters'
import { Sidebar } from './Sidebar'

const summary = { accounts: [
  { id: 'a', display_name: 'Büro', email_address: 'me@example.org', state: 'ok' },
  { id: 'b', display_name: 'Privat', email_address: 'x@example.org', state: 'ok', action_capabilities: { move: false } },
], unread_total: 3, last_sync_at: null }

function setup({ path = '/', collapsed = false, remount = false, folders = [{ id: 'f', name: 'Projekte', kind: 'folder' }, { id: 'l', name: 'Später', kind: 'label' }] as unknown[], onNavigate = () => {} } = {}) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  client.setQueryData(['summary'], summary)
  client.setQueryData(['conversations'], [])
  const app = spyOn(sdk, 'mailFoldersList').mockResolvedValue({ data: folders } as never)
  const provider = spyOn(sdk, 'mailAccountProviderFoldersList').mockResolvedValue({ data: [{ key: 'PROVIDER:1', name: 'Rechnungen' }], response: { ok: true } } as never)
  spyOn(sdk, 'mailSummary').mockResolvedValue({ data: summary } as never)
  const root = createRootRoute({ component: () => remount ? <Menu /> : <Sidebar collapsed={collapsed} onNavigate={onNavigate} /> })
  const index = createRoute({ getParentRoute: () => root, path: '/', component: () => null })
  const mail = createRoute({ getParentRoute: () => root, path: '/mail', validateSearch: inboxSearchSchema, component: () => null })
  const router = createRouter({ routeTree: root.addChildren([index, mail]), history: createMemoryHistory({ initialEntries: [path] }) })
  render(<QueryClientProvider client={client}><RouterProvider router={router} /></QueryClientProvider>)
  return { app, provider, router }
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
  expect(await screen.findByRole('link', { name: 'Projekte' })).toBeTruthy()
  expect(screen.getByRole('button', { name: 'Ordner ausblenden' }).getAttribute('aria-expanded')).toBe('true')
})
test('lists app folders and provider folders, without labels or accounts without folder support', async () => {
  let navigated = 0
  const { provider, router } = setup({ path: '/mail', onNavigate: () => { navigated++ } })
  const folder = await screen.findByRole('link', { name: 'Projekte' })
  const named = await screen.findByRole('link', { name: 'Rechnungen' })
  expect(screen.queryByRole('link', { name: 'Später' })).toBeNull()
  expect(screen.getByRole('group', { name: 'Büro' }).contains(named)).toBe(true)
  expect(screen.queryByText('Privat')).toBeNull()
  expect(provider).toHaveBeenCalledTimes(1)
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
  spyOn(sdk, 'mailAccountProviderFoldersList').mockResolvedValue({ data: [], response: { ok: true } } as never)
  fireEvent.click(await screen.findByRole('button', { name: 'Ordner anzeigen' }))
  expect(await screen.findByText('Nicht alle Ordner konnten geladen werden.')).toBeTruthy()
  expect(screen.queryByText('Keine Ordner')).toBeNull()
})
test('the built-in folders remain available without app or provider folders', async () => {
  const { router } = setup({ path: '/mail?account=%5B%22a%22%5D', folders: [] })
  spyOn(sdk, 'mailAccountProviderFoldersList').mockResolvedValue({ data: [], response: { ok: true } } as never)
  for (const [name, folder] of [['Gesendet', 'SENT'], ['Archiv', 'ARCHIVE'], ['Papierkorb', 'TRASH']] as const) {
    const link = await screen.findByRole('link', { name })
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
