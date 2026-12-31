// i18n-exempt: synthetic API responses and test labels.
import { afterEach, expect, test } from 'bun:test'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { createMemoryHistory, createRootRoute, createRoute, createRouter, Link, Outlet, RouterProvider } from '@tanstack/react-router'
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { client as api } from '../api/generated/client.gen'
import * as sdk from '../api/generated/sdk.gen'
import { spyOn, mock } from 'bun:test'
import { FolderSettings, RuleSettings, forwardRuleSource, validateRuleSearch } from './MailFiling'
import { I18nProvider } from '../i18n/I18n'
import { Shell, resetShellSyncForTest } from '../routes/_app'

const original = globalThis.fetch, config = api.getConfig()
let requests: { method: string; url: string; body?: unknown }[] = []
afterEach(() => { cleanup(); mock.restore(); resetShellSyncForTest(); globalThis.fetch = original; api.setConfig(config) })

function inventoryPage(rows: { id: string; name: string; kind: string; color?: string }[], request: Request) {
  const params = new URL(request.url).searchParams
  const cursor = params.get('cursor'), limit = Number(params.get('limit') ?? '100')
  const ordered = [...rows].sort((a, b) => a.id.localeCompare(b.id)).filter(row => !cursor || row.id > cursor)
  const items = ordered.slice(0, limit)
  return Response.json({ items, next_cursor: ordered.length > limit ? items.at(-1)?.id : null })
}

// Mounts the rules area as the app does: one layout route serves the list and both editor paths.
function renderRules(client: QueryClient, path = '/settings/rules', locale?: 'en', shell = false) {
  // `shell` mounts the real app shell, whose keyed page wrapper decides what survives a path change.
  const root = createRootRoute({ component: () => <QueryClientProvider client={client}>{shell ? <Shell /> : <><Link to="/accounts">Leave</Link><Outlet /></>}</QueryClientProvider> })
  const rules = createRoute({ getParentRoute: () => root, path: '/settings/rules', validateSearch: validateRuleSearch, component: RuleSettings })
  const list = createRoute({ getParentRoute: () => rules, path: '/', beforeLoad: forwardRuleSource })
  const editors = ['/new', '/$ruleId'].map(child => createRoute({ getParentRoute: () => rules, path: child }))
  const other = createRoute({ getParentRoute: () => root, path: '/accounts', component: () => <p>Other</p> })
  const router = createRouter({ routeTree: root.addChildren([rules.addChildren([list, ...editors]), other]), history: createMemoryHistory({ initialEntries: [path] }) })
  render(locale ? <I18nProvider locale={locale}><RouterProvider router={router} /></I18nProvider> : <RouterProvider router={router} />)
  return router
}
/** Opens the only listed rule and waits until its editor holds the saved values. */
async function openRule(save = 'Speichern') {
  fireEvent.click(await waitFor(() => { const link = document.querySelector<HTMLElement>('.le-rule-link'); if (!link) throw new Error('no rule listed'); return link }))
  await screen.findByRole('button', { name: save })
}
/** Chooses an entry from the only listed rule's „Weitere Aktionen“. */
async function ruleAction(action: string | RegExp, role: 'menuitem' | 'menuitemcheckbox' = 'menuitem') {
  fireEvent.click(await screen.findByRole('button', { name: /^(Weitere Aktionen zu|More actions for) /u }))
  fireEvent.click(await screen.findByRole(role, { name: action }))
}

test('folder deletion asks for confirmation and sends it explicitly', async () => {
  requests = []
  api.setConfig({ baseUrl: window.location.origin })
  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const req = input instanceof Request ? input : new Request(input, init)
    requests.push({ method: req.method, url: req.url })
    if (req.method === 'DELETE') return Response.json({ ok: true })
    return inventoryPage([{ id: 'folder', name: 'Projects', kind: 'folder' }], req)
  }) as typeof fetch
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  render(<QueryClientProvider client={client}><FolderSettings /></QueryClientProvider>)
  await screen.findByText('Projects')
  fireEvent.click(screen.getByRole('button', { name: 'Projects löschen' }))
  expect(requests.filter(request => request.method === 'DELETE')).toHaveLength(0)
  fireEvent.click(within(screen.getByRole('dialog')).getByRole('button', { name: 'Löschen' }))
  await waitFor(() => expect(requests.some(request => request.method === 'DELETE' && request.url.includes('confirm_delete=true'))).toBe(true))
})

test('folder deletion dialog names the consequences and the result reports unassigned mail and disabled rules', async () => {
  requests = []
  api.setConfig({ baseUrl: window.location.origin })
  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const req = input instanceof Request ? input : new Request(input, init)
    requests.push({ method: req.method, url: req.url })
    if (req.method === 'DELETE') {
      return Response.json({ destination_id: 'folder', name: 'Projects', kind: 'folder', unassigned: 3, rules: [{ id: 'r1', name: 'Auto filing' }] })
    }
    return inventoryPage([{ id: 'folder', name: 'Projects', kind: 'folder' }], req)
  }) as typeof fetch
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  render(<QueryClientProvider client={client}><FolderSettings /></QueryClientProvider>)
  await screen.findByText('Projects')
  fireEvent.click(screen.getByRole('button', { name: 'Projects löschen' }))
  const dialog = within(screen.getByRole('dialog'))
  expect(dialog.getByText(/Die Zuordnung zu Mails wird entfernt; die Mails bleiben in liam-e erhalten\./)).toBeTruthy()
  expect(dialog.getByText(/Regeln, die diesen Ordner verwenden, werden deaktiviert\./)).toBeTruthy()
  fireEvent.click(dialog.getByRole('button', { name: 'Löschen' }))
  await waitFor(() => expect(requests.some(request => request.method === 'DELETE' && request.url.includes('confirm_delete=true'))).toBe(true))
  expect(await screen.findByText(/3 Mails sind jetzt ohne Ordner\./)).toBeTruthy()
  expect(screen.getByText(/Deaktivierte Regeln: Auto filing\./)).toBeTruthy()
  fireEvent.click(screen.getByRole('button', { name: 'Schließen' }))
  await waitFor(() => expect(screen.queryByText(/3 Mails sind jetzt ohne Ordner\./)).toBeNull())
})

test('deleting a label reports the removed label, not mail without a folder', async () => {
  requests = []
  api.setConfig({ baseUrl: window.location.origin })
  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const req = input instanceof Request ? input : new Request(input, init)
    requests.push({ method: req.method, url: req.url })
    if (req.method === 'DELETE') {
      return Response.json({ destination_id: 'label', name: 'Wichtig', kind: 'label', unassigned: 2, rules: [] })
    }
    return inventoryPage([{ id: 'label', name: 'Wichtig', kind: 'label' }], req)
  }) as typeof fetch
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  render(<QueryClientProvider client={client}><FolderSettings /></QueryClientProvider>)
  await screen.findByText('Wichtig')
  fireEvent.click(screen.getByRole('button', { name: 'Wichtig löschen' }))
  const dialog = within(screen.getByRole('dialog'))
  expect(dialog.getByText(/Das Label wird von Mails und Regeln entfernt/)).toBeTruthy()
  fireEvent.click(dialog.getByRole('button', { name: 'Löschen' }))
  await waitFor(() => expect(requests.some(request => request.method === 'DELETE' && request.url.includes('confirm_delete=true'))).toBe(true))
  // A label never leaves mail without a folder; the notice says what the label took from the mail.
  expect(await screen.findByText(/2 Mails hatten das Label und haben es jetzt nicht mehr\./)).toBeTruthy()
  expect(screen.queryByText(/ohne Ordner\./)).toBeNull()
})

test('folder settings search and filter the whole inventory and reset pagination', async () => {
  api.setConfig({ baseUrl: window.location.origin })
  const rows = Array.from({ length: 122 }, (_, i) => ({ id: `f${String(i).padStart(3, '0')}`, name: `Folder ${String(i).padStart(3, '0')}`, kind: 'folder' }))
  rows.push({ id: 'l1', name: 'Special label', kind: 'label' })
  let pageReads = 0
  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    pageReads++
    return inventoryPage(rows, input instanceof Request ? input : new Request(input, init))
  }) as typeof fetch
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  render(<QueryClientProvider client={client}><FolderSettings /></QueryClientProvider>)
  expect(await screen.findByText('Folder 000')).toBeTruthy()
  expect(pageReads).toBe(2)
  expect(screen.queryByText('Folder 021')).toBeNull()
  fireEvent.click(screen.getByRole('button', { name: 'Nächste Seite' }))
  expect(screen.getByText('Folder 021')).toBeTruthy()
  fireEvent.change(screen.getByRole('searchbox', { name: 'Ordner und Labels suchen' }), { target: { value: 'special' } })
  expect(screen.getByText('Special label')).toBeTruthy()
  expect(screen.queryByText('Folder 021')).toBeNull()
  // Negative case: one page of matches needs no page controls.
  expect(screen.queryByRole('button', { name: 'Nächste Seite' })).toBeNull()
  expect(screen.queryByText('Seite 1 von 1')).toBeNull()
  fireEvent.click(screen.getByRole('button', { name: 'Suche löschen' }))
  fireEvent.click(screen.getByRole('button', { name: 'Alle Arten' }))
  fireEvent.click(screen.getByRole('menuitemradio', { name: 'Nur Labels' }))
  expect(screen.getByText('Special label')).toBeTruthy()
  expect(screen.queryByText('Folder 000')).toBeNull()
  fireEvent.change(screen.getByRole('searchbox', { name: 'Ordner und Labels suchen' }), { target: { value: 'missing' } })
  expect(screen.getByText('Keine passenden Ordner oder Labels.')).toBeTruthy()
})

test('deleting the last item on a later page returns to a valid page', async () => {
  api.setConfig({ baseUrl: window.location.origin })
  let rows = Array.from({ length: 21 }, (_, i) => ({ id: `f${i}`, name: `Folder ${String(i).padStart(2, '0')}`, kind: 'folder' }))
  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const req = input instanceof Request ? input : new Request(input, init)
    if (req.method === 'DELETE') { rows = rows.filter(row => row.id !== 'f20'); return Response.json({ ok: true }) }
    return inventoryPage(rows, req)
  }) as typeof fetch
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  render(<QueryClientProvider client={client}><FolderSettings /></QueryClientProvider>)
  await screen.findByText('Folder 00')
  fireEvent.click(screen.getByRole('button', { name: 'Nächste Seite' }))
  fireEvent.click(screen.getByRole('button', { name: 'Folder 20 löschen' }))
  fireEvent.click(within(screen.getByRole('dialog')).getByRole('button', { name: 'Löschen' }))
  await waitFor(() => expect(screen.queryByText('Folder 20') === null).toBe(true))
  expect(screen.queryByRole('button', { name: 'Vorherige Seite' })).toBeNull()
  expect(screen.getByText('Folder 00')).toBeTruthy()
})

test('folder settings save a named palette colour with a destination', async () => {
  requests = []
  api.setConfig({ baseUrl: window.location.origin })
  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const req = input instanceof Request ? input : new Request(input, init)
    requests.push({ method: req.method, url: req.url, body: req.method === 'POST' ? await req.clone().json() : undefined })
    if (req.method === 'POST') return Response.json({ id: 'new', name: 'Projects', kind: 'folder', color: 'moss' })
    return inventoryPage([], req)
  }) as typeof fetch
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  render(<QueryClientProvider client={client}><FolderSettings /></QueryClientProvider>)
  fireEvent.click(screen.getByRole('button', { name: 'Ordner anlegen' }))
  fireEvent.change(screen.getByLabelText('Name'), { target: { value: 'Projects' } })
  fireEvent.click(screen.getByRole('button', { name: 'Farbe: Keine Farbe' }))
  expect(screen.getByRole('menuitemradio', { name: 'Moos' }).querySelector('.le-destination-moss')).toBeTruthy()
  fireEvent.click(screen.getByRole('menuitemradio', { name: 'Moos' }))
  expect(screen.getByRole('button', { name: 'Farbe: Moos' }).querySelector('.le-destination-moss')).toBeTruthy()
  fireEvent.click(screen.getByRole('button', { name: 'Anlegen' }))
  await waitFor(() => expect(requests.find(request => request.method === 'POST')?.body).toEqual({ name: 'Projects', kind: 'folder', color: 'moss' }))
})

test('the create form stays closed until „Ordner anlegen“ or „Label anlegen“ opens it with its kind', async () => {
  requests = []
  api.setConfig({ baseUrl: window.location.origin })
  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const req = input instanceof Request ? input : new Request(input, init)
    requests.push({ method: req.method, url: req.url, body: req.method === 'POST' ? await req.clone().json() : undefined })
    if (req.method === 'POST') return Response.json({ id: 'new', name: 'Later', kind: 'label', color: 'none' })
    return inventoryPage([{ id: 'folder', name: 'Projects', kind: 'folder' }], req)
  }) as typeof fetch
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  render(<QueryClientProvider client={client}><FolderSettings /></QueryClientProvider>)
  await screen.findByText('Projects')
  expect(screen.queryByLabelText('Name')).toBeNull()
  // Cancelling with Escape sends nothing and returns the focus to the opener.
  const folderButton = screen.getByRole('button', { name: 'Ordner anlegen' })
  fireEvent.click(folderButton)
  expect(document.activeElement).toBe(screen.getByLabelText('Name'))
  fireEvent.keyDown(screen.getByLabelText('Name'), { key: 'Escape' })
  await waitFor(() => expect(screen.queryByLabelText('Name')).toBeNull())
  expect(document.activeElement).toBe(screen.getByRole('button', { name: 'Ordner anlegen' }))
  // „Label anlegen“ creates a label and closes the form again.
  fireEvent.click(screen.getByRole('button', { name: 'Label anlegen' }))
  expect(screen.getByRole('form', { name: 'Label anlegen' })).toBeTruthy()
  fireEvent.change(screen.getByLabelText('Name'), { target: { value: 'Later' } })
  fireEvent.click(screen.getByRole('button', { name: 'Anlegen' }))
  await waitFor(() => expect(requests.find(request => request.method === 'POST')?.body).toEqual({ name: 'Later', kind: 'label', color: 'none' }))
  await waitFor(() => expect(screen.queryByLabelText('Name')).toBeNull())
  expect(document.activeElement).toBe(screen.getByRole('button', { name: 'Label anlegen' }))
})

test('editing a destination changes its colour without changing its kind', async () => {
  requests = []
  api.setConfig({ baseUrl: window.location.origin })
  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const req = input instanceof Request ? input : new Request(input, init)
    requests.push({ method: req.method, url: req.url, body: req.method === 'PATCH' ? await req.clone().json() : undefined })
    if (req.method === 'PATCH') return Response.json({ id: 'folder', name: 'Projects', kind: 'folder', color: 'moss' })
    return inventoryPage([{ id: 'folder', name: 'Projects', kind: 'folder', color: 'teal' }], req)
  }) as typeof fetch
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  render(<QueryClientProvider client={client}><FolderSettings /></QueryClientProvider>)
  await screen.findByText('Projects')
  expect(document.querySelector('.le-filing-row .le-destination-teal')).toBeTruthy()
  const info = document.querySelector('.le-filing-row-info')!
  expect(info.querySelector('.le-filing-row-name .lucide-folder')).toBeTruthy()
  expect(within(info as HTMLElement).getByText('Projects')).toBeTruthy()
  expect(within(info as HTMLElement).getByText('Ordner ·')).toBeTruthy()
  const actions = document.querySelector('.le-filing-row-actions')!
  expect(within(actions as HTMLElement).getByRole('button', { name: 'Umbenennen' })).toBeTruthy()
  expect(within(actions as HTMLElement).getByRole('button', { name: 'Projects löschen' })).toBeTruthy()
  fireEvent.click(screen.getByRole('button', { name: 'Umbenennen' }))
  fireEvent.click(screen.getByRole('button', { name: 'Farbe: Petrol' }))
  fireEvent.click(screen.getByRole('menuitemradio', { name: 'Moos' }))
  fireEvent.click(screen.getByRole('button', { name: 'Speichern' }))
  await waitFor(() => expect(requests.find(request => request.method === 'PATCH')?.body).toEqual({ name: 'Projects', color: 'moss' }))
})

test('rules display alphabetically with their stored priority and do not mutate it', async () => {
  requests = []
  api.setConfig({ baseUrl: window.location.origin })
  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const req = input instanceof Request ? input : new Request(input, init)
    const path = new URL(req.url).pathname
    requests.push({ method: req.method, url: req.url })
    if (path.endsWith('/folders') || path.endsWith('/accounts')) return Response.json([])
    return Response.json([{ id: 'z', name: 'Zebra', position: 1, version: 1 }, { id: 'a', name: 'Alpha', position: 9, version: 1 }])
  }) as typeof fetch
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  renderRules(client)
  await screen.findByText('Alpha')
  const rows = Array.from(document.querySelectorAll('.le-rule-row'))
  expect(rows.map(row => row.querySelector('strong')?.textContent)).toEqual(['Alpha', 'Zebra'])
  expect(within(rows[0] as HTMLElement).getByText('Reihenfolge: 9')).toBeTruthy()
  expect(within(rows[1] as HTMLElement).getByText('Reihenfolge: 1')).toBeTruthy()
  expect(requests.every(request => request.method === 'GET')).toBe(true)
})

test('a mail offers editable rule conditions and saves only the selected ones', async () => {
  spyOn(sdk, 'mailMessageGet').mockResolvedValue({ data: { id: 'canonical', account_id: 'account', sender_name: 'Example Sender', sender_address: 'person@example.org', subject: 'Example subject' } } as never)
  const create = spyOn(sdk, 'mailRuleCreateFromMessage').mockResolvedValue({ data: { id: 'rule', name: 'Example' } } as never)
  api.setConfig({ baseUrl: window.location.origin })
  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const req = input instanceof Request ? input : new Request(input, init)
    const path = new URL(req.url).pathname
    if (path.endsWith('/folders')) return Response.json([{ id: 'folder', name: 'Projects', kind: 'folder' }])
    if (path.endsWith('/accounts')) return Response.json([{ id: 'account', display_name: 'Work', email_address: 'work@example.org' }])
    return Response.json([])
  }) as typeof fetch
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const router = renderRules(client, '/settings/rules/new?source_mail=old-id')
  await waitFor(() => expect((screen.getByLabelText('Absenderadresse') as HTMLInputElement).value).toBe('person@example.org'))
  expect(screen.getByRole('heading', { name: 'Neue Regel' })).toBeTruthy()
  expect((screen.getByLabelText('Name der Regel') as HTMLInputElement).value).toBe('Example Sender')
  expect(screen.queryByRole('region', { name: 'Ungespeicherte Änderungen' })).toBeNull()
  expect((screen.getByLabelText('Absenderdomain') as HTMLInputElement).value).toBe('example.org')
  expect((screen.getByLabelText('Betreff enthält') as HTMLInputElement).value).toBe('Example subject')
  expect(screen.getByRole('switch', { name: 'Absenderdomain verwenden' }).getAttribute('aria-checked')).toBe('false')
  expect(create).not.toHaveBeenCalled()
  expect((screen.getByRole('button', { name: 'Regel anlegen' }) as HTMLButtonElement).disabled).toBe(true)
  const targetHint = screen.getByText('Wähle mindestens eine Aktion, um die Regel anzulegen.')
  expect(screen.getByRole('button', { name: 'Regel anlegen' }).getAttribute('aria-describedby')).toBe(targetHint.id)
  fireEvent.submit(screen.getByRole('button', { name: 'Regel anlegen' }).closest('form')!)
  expect(create).not.toHaveBeenCalled()
  fireEvent.click(screen.getByRole('button', { name: 'Konto: Work' }))
  fireEvent.click(screen.getByRole('menuitemradio', { name: 'Alle Konten' }))
  fireEvent.click(screen.getByRole('switch', { name: 'Absenderadresse verwenden' }))
  fireEvent.click(screen.getByRole('switch', { name: 'Absenderdomain verwenden' }))
  fireEvent.change(screen.getByLabelText('Betreff enthält'), { target: { value: 'Edited subject' } })
  fireEvent.click(screen.getByRole('switch', { name: 'Betreff enthält verwenden' }))
  fireEvent.change(screen.getByLabelText('Name der Regel'), { target: { value: 'Example' } })
  fireEvent.click(screen.getByRole('button', { name: 'Ordner: Keine Auswahl' }))
  fireEvent.click(await screen.findByRole('menuitemradio', { name: 'Projects' }))
  expect((screen.getByRole('button', { name: 'Regel anlegen' }) as HTMLButtonElement).disabled).toBe(false)
  expect(screen.getByRole('button', { name: 'Regel anlegen' }).hasAttribute('aria-describedby')).toBe(false)
  fireEvent.click(screen.getByRole('button', { name: 'Regel anlegen' }))
  await waitFor(() => expect(create).toHaveBeenCalledTimes(1))
  expect(create.mock.calls[0]?.[0]?.body).toMatchObject({ source_message_id: 'old-id', source_account_id: 'account', account_id: null, sender_address: [], sender_domain: ['example.org'], subject_contains: ['Edited subject'], folder_id: 'folder' })
  // Saving returns to the list without the leave dialog and drops the mail reference.
  await waitFor(() => expect(router.state.location.pathname).toBe('/settings/rules'))
  expect(router.state.location.search).toEqual({})
  expect(screen.queryByRole('dialog')).toBeNull()
  expect(await screen.findByRole('link', { name: 'Regel anlegen' })).toBeTruthy()
})

test('an older rule link from a mail forwards to the prefilled editor', async () => {
  spyOn(sdk, 'mailMessageGet').mockResolvedValue({ data: { id: 'mail', account_id: 'account', sender_name: 'Example Sender', sender_address: 'person@example.org', subject: 'Example' } } as never)
  api.setConfig({ baseUrl: window.location.origin })
  globalThis.fetch = (async () => Response.json([])) as unknown as typeof fetch
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const router = renderRules(client, '/settings/rules?source_mail=mail')
  await waitFor(() => expect(router.state.location.pathname).toBe('/settings/rules/new'))
  expect(router.state.location.search).toEqual({ source_mail: 'mail' })
  await waitFor(() => expect((screen.getByLabelText('Absenderadresse') as HTMLInputElement).value).toBe('person@example.org'))
  // Negative case: a reference longer than 100 characters is ignored and the list stays.
  cleanup()
  const second = renderRules(new QueryClient({ defaultOptions: { queries: { retry: false } } }), `/settings/rules?source_mail=${'x'.repeat(101)}`)
  expect(await screen.findByRole('link', { name: 'Regel anlegen' })).toBeTruthy()
  expect(second.state.location.pathname).toBe('/settings/rules')
})

test('a removed source blocks rule creation and remains visible to the owner', async () => {
  spyOn(sdk, 'mailMessageGet').mockResolvedValue({ data: { id: 'mail', account_id: 'account', sender_address: 'person@example.org', subject: 'Example' } } as never)
  const create = spyOn(sdk, 'mailRuleCreateFromMessage').mockRejectedValue({ detail: { code: 'message_not_found' } })
  const ordinaryCreate = spyOn(sdk, 'mailRuleCreate')
  api.setConfig({ baseUrl: window.location.origin })
  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const req = input instanceof Request ? input : new Request(input, init)
    const path = new URL(req.url).pathname
    if (path.endsWith('/folders')) return Response.json([{ id: 'folder', name: 'Projects', kind: 'folder' }])
    if (path.endsWith('/accounts')) return Response.json([{ id: 'account', display_name: 'Work', email_address: 'work@example.org' }])
    return Response.json([])
  }) as typeof fetch
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  renderRules(client, '/settings/rules/new?source_mail=mail')
  await waitFor(() => expect((screen.getByLabelText('Absenderadresse') as HTMLInputElement).value).toBe('person@example.org'))
  fireEvent.change(screen.getByLabelText('Name der Regel'), { target: { value: 'Example' } })
  fireEvent.click(screen.getByRole('button', { name: 'Ordner: Keine Auswahl' }))
  fireEvent.click(await screen.findByRole('menuitemradio', { name: 'Projects' }))
  fireEvent.click(screen.getByRole('button', { name: 'Regel anlegen' }))
  expect(await screen.findByText('Diese Mail ist nicht mehr verfügbar. Es wurde nichts gespeichert.')).toBeTruthy()
  expect(create).toHaveBeenCalledTimes(1)
  expect(ordinaryCreate).not.toHaveBeenCalled()
  expect((screen.getByRole('button', { name: 'Regel anlegen' }) as HTMLButtonElement).disabled).toBe(true)
})

test('a missing source account is not silently presented as all accounts', async () => {
  spyOn(sdk, 'mailMessageGet').mockResolvedValue({ data: { id: 'mail', account_id: 'removed', sender_address: 'person@example.org', subject: 'Example' } } as never)
  const create = spyOn(sdk, 'mailRuleCreateFromMessage')
  api.setConfig({ baseUrl: window.location.origin })
  globalThis.fetch = (async () => Response.json([])) as unknown as typeof fetch
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  renderRules(client, '/settings/rules/new?source_mail=mail')
  expect(await screen.findByText('Das Konto dieser Mail ist nicht mehr verfügbar. Erstelle bei Bedarf eine neue Regel ohne diesen Bezug.')).toBeTruthy()
  fireEvent.change(screen.getByLabelText('Name der Regel'), { target: { value: 'Example' } })
  expect((screen.getByRole('button', { name: 'Regel anlegen' }) as HTMLButtonElement).disabled).toBe(true)
  expect(create).not.toHaveBeenCalled()
})

test('leaving a prefilled rule warns and keeps edits when the owner stays', async () => {
  spyOn(sdk, 'mailMessageGet').mockResolvedValue({ data: { id: 'mail', account_id: 'account', sender_address: 'person@example.org', subject: 'Example' } } as never)
  api.setConfig({ baseUrl: window.location.origin })
  globalThis.fetch = (async () => Response.json([])) as unknown as typeof fetch
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const router = renderRules(client, '/settings/rules/new?source_mail=mail')
  await waitFor(() => expect((screen.getByLabelText('Absenderadresse') as HTMLInputElement).value).toBe('person@example.org'))
  fireEvent.change(screen.getByLabelText('Name der Regel'), { target: { value: 'Draft' } })
  fireEvent.click(screen.getByRole('link', { name: 'Leave' }))
  const dialog = await screen.findByRole('dialog')
  fireEvent.click(within(dialog).getByRole('button', { name: 'Weiter bearbeiten' }))
  expect((screen.getByLabelText('Name der Regel') as HTMLInputElement).value).toBe('Draft')
  expect(router.state.location.pathname).toBe('/settings/rules/new')
  // „Zurück“ to the list asks too, and discarding leaves an empty list view behind.
  act(() => { void router.navigate({ to: '/settings/rules' }) })
  fireEvent.click(within(await screen.findByRole('dialog')).getByRole('button', { name: 'Änderungen verwerfen' }))
  await waitFor(() => expect(router.state.location.pathname).toBe('/settings/rules'))
  expect(screen.queryByLabelText('Name der Regel')).toBeNull()
  fireEvent.click(await screen.findByRole('link', { name: 'Regel anlegen' }))
  expect(((await screen.findByLabelText('Name der Regel')) as HTMLInputElement).value).toBe('')
})

test('a saved rule opens from its row, and leaving it unchanged does not ask', async () => {
  const update = spyOn(sdk, 'mailRuleUpdate')
  api.setConfig({ baseUrl: window.location.origin })
  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const path = new URL((input instanceof Request ? input : new Request(input, init)).url).pathname
    if (path.endsWith('/folders')) return Response.json([{ id: 'folder', name: 'Projects', kind: 'folder' }, { id: 'label', name: 'Later', kind: 'label' }])
    if (path.endsWith('/accounts')) return Response.json([])
    return Response.json([{ id: 'rule', name: 'Projects', sender_domain: ['example.org'], folder_id: 'folder', label_ids: ['label'], version: 2, is_active: true }])
  }) as typeof fetch
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const router = renderRules(client)
  const link = await screen.findByRole('link', { name: 'Projects' })
  expect(link.getAttribute('aria-describedby')?.split(' ').map(id => document.getElementById(id)?.textContent)).toEqual(['Aktiv', expect.stringContaining('Absenderdomain: example.org')])
  fireEvent.click(link)
  await waitFor(() => expect(router.state.location.pathname).toBe('/settings/rules/rule'))
  expect(await screen.findByRole('heading', { name: 'Regel bearbeiten' })).toBeTruthy()
  await waitFor(() => expect((screen.getByLabelText('Absenderdomain') as HTMLInputElement).value).toBe('example.org'))
  act(() => { void router.navigate({ to: '/settings/rules' }) })
  await waitFor(() => expect(router.state.location.pathname).toBe('/settings/rules'))
  expect(screen.queryByRole('dialog')).toBeNull()
  // Negative case: a changed copy asks before it is dropped.
  fireEvent.click(await screen.findByRole('link', { name: 'Projects' }))
  fireEvent.click(await screen.findByRole('switch', { name: 'Als gelesen markieren' }))
  act(() => { void router.navigate({ to: '/settings/rules' }) })
  expect(await screen.findByRole('dialog')).toBeTruthy()
  expect(update).not.toHaveBeenCalled()
})

test('an address of a rule that no longer exists explains it and leads back to the list', async () => {
  api.setConfig({ baseUrl: window.location.origin })
  globalThis.fetch = (async () => Response.json([])) as unknown as typeof fetch
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const router = renderRules(client, '/settings/rules/gone')
  expect(await screen.findByText('Diese Regel gibt es nicht mehr.')).toBeTruthy()
  expect(screen.queryByLabelText('Name der Regel')).toBeNull()
  fireEvent.click(screen.getByRole('button', { name: 'Zurück' }))
  await waitFor(() => expect(router.state.location.pathname).toBe('/settings/rules'))
  expect(await screen.findByText('Noch keine Regeln. Erstelle eine Regel für neue Mails.')).toBeTruthy()
})

test('applying a rule to existing mail requires confirmation', async () => {
  requests = []
  api.setConfig({ baseUrl: window.location.origin })
  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const req = input instanceof Request ? input : new Request(input, init)
    const path = new URL(req.url).pathname
    const body = req.method === 'POST' ? await req.clone().json() : undefined
    requests.push({ method: req.method, url: req.url, body })
    if (path.endsWith('/apply')) return Response.json({ matched: 1, app_changed: 1, provider_skipped: 1, provider_queued: 0, conflicts: 0 })
    if (path.endsWith('/preview')) return Response.json({ matched: 1, already_filed: 1, message_ids: ['synthetic-message'] })
    if (path.endsWith('/runs')) return Response.json([])
    if (path.endsWith('/folders')) return Response.json([{ id: 'folder', name: 'Filed', kind: 'folder' }])
    if (path.endsWith('/accounts')) return Response.json([])
    return Response.json([{ id: 'rule', name: 'Projects', version: 1, sender_domain: ['example.test'], folder_id: 'folder', mark_read: true, is_active: true }])
  }) as typeof fetch
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  renderRules(client)
  await screen.findByText('Projects')
  expect(screen.getByText('Bedingungen: Absenderdomain: example.test')).toBeTruthy()
  expect(screen.getByText('Aktionen: Ordner: Filed · Als gelesen markieren')).toBeTruthy()
  expect(screen.getByText('Aktiv')).toBeTruthy()
  await ruleAction('Letzte Ausführungen', 'menuitemcheckbox')
  expect(await screen.findByText('Noch keine Ausführungen.')).toBeTruthy()
  await ruleAction('Auf vorhandene Mails anwenden')
  expect(requests.some(request => request.url.includes('/apply'))).toBe(false)
  expect(await within(screen.getByRole('dialog')).findByText(/1 passende Mail/)).toBeTruthy()
  expect(within(screen.getByRole('dialog')).getByText('1 bereits zugeordnet: Der Ordner bleibt erhalten.').tagName).toBe('P')
  fireEvent.click(within(screen.getByRole('dialog')).getByRole('button', { name: 'Auf vorhandene Mails anwenden' }))
  await waitFor(() => expect(requests.some(request => request.url.includes('/apply') && (request.body as { confirm_apply: boolean }).confirm_apply)).toBe(true))
  expect((requests.find(request => request.url.includes('/apply'))?.body as { preview_message_ids: string[] }).preview_message_ids).toEqual(['synthetic-message'])
  expect(await screen.findByText('App-Zuordnungen geändert: 1. Anbieteraktionen bereits behandelt oder unklar: 1; vorgemerkt oder laufend: 0. Konflikte: 0 (Mails seit der Vorschau geändert; nicht überschrieben).')).toBeTruthy()
  await ruleAction('Auf vorhandene Mails anwenden')
  expect(screen.queryByText('App-Zuordnungen geändert: 1. Anbieteraktionen bereits behandelt oder unklar: 1; vorgemerkt oder laufend: 0. Konflikte: 0 (Mails seit der Vorschau geändert; nicht überschrieben).')).toBeNull()
})

test('a changed rule requires a fresh preview before applying', async () => {
  let ruleReads = 0
  const previewVersions: number[] = []
  api.setConfig({ baseUrl: window.location.origin })
  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const req = input instanceof Request ? input : new Request(input, init)
    const path = new URL(req.url).pathname
    if (path.endsWith('/apply')) return Response.json({ detail: { code: 'rule_version_conflict' } }, { status: 409 })
    if (path.endsWith('/preview')) { previewVersions.push((await req.clone().json()).expected_version); return Response.json({ matched: 1, already_filed: 0, message_ids: ['synthetic-message'] }) }
    if (path.endsWith('/folders')) return Response.json([{ id: 'folder', name: 'Filed', kind: 'folder' }])
    if (path.endsWith('/accounts')) return Response.json([])
    return Response.json([{ id: 'rule', name: 'Projects', version: ++ruleReads === 1 ? 1 : 2, sender_domain: ['example.test'], folder_id: 'folder', is_active: true }])
  }) as typeof fetch
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  renderRules(client)
  await ruleAction('Auf vorhandene Mails anwenden')
  const dialog = screen.getByRole('dialog')
  expect(await within(dialog).findByText(/1 passende Mail/)).toBeTruthy()
  fireEvent.click(within(dialog).getByRole('button', { name: 'Auf vorhandene Mails anwenden' }))
  expect(await within(dialog).findByText('Die Vorschau ist nicht mehr aktuell oder nicht verfügbar. Lade sie erneut.')).toBeTruthy()
  expect(within(dialog).queryByText('1 passende Mail')).toBeNull()
  expect((within(dialog).getByRole('button', { name: 'Auf vorhandene Mails anwenden' }) as HTMLButtonElement).disabled).toBe(true)
  fireEvent.click(within(dialog).getByRole('button', { name: 'Vorschau erneut laden' }))
  expect(await within(dialog).findByText('1 passende Mail')).toBeTruthy()
  expect(previewVersions.at(-1)).toBe(2)
  expect((within(dialog).getByRole('button', { name: 'Auf vorhandene Mails anwenden' }) as HTMLButtonElement).disabled).toBe(false)
})

test('an earlier apply result stays on the list and does not follow into the editor preview', async () => {
  api.setConfig({ baseUrl: window.location.origin })
  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const req = input instanceof Request ? input : new Request(input, init)
    const path = new URL(req.url).pathname
    if (path.endsWith('/apply')) return Response.json({ matched: 1, app_changed: 1, provider_skipped: 0, provider_queued: 0, conflicts: 0 })
    if (path.endsWith('/preview')) return Response.json({ matched: 1, already_filed: 0, message_ids: ['mail'] })
    if (path.endsWith('/folders')) return Response.json([{ id: 'folder', name: 'Filed', kind: 'folder' }])
    if (path.endsWith('/accounts')) return Response.json([])
    return Response.json([{ id: 'rule', name: 'Projects', version: 1, sender_domain: ['example.test'], folder_id: 'folder', is_active: true }])
  }) as typeof fetch
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  renderRules(client)
  await ruleAction('Auf vorhandene Mails anwenden')
  const dialog = screen.getByRole('dialog')
  expect(await within(dialog).findByText('1 passende Mail')).toBeTruthy()
  fireEvent.click(within(dialog).getByRole('button', { name: 'Auf vorhandene Mails anwenden' }))
  const result = 'App-Zuordnungen geändert: 1. Anbieteraktionen bereits behandelt oder unklar: 0; vorgemerkt oder laufend: 0. Konflikte: 0 (Mails seit der Vorschau geändert; nicht überschrieben).'
  expect(await screen.findByText(result)).toBeTruthy()
  await openRule()
  expect(screen.queryByText(result)).toBeNull()
  fireEvent.click(screen.getByRole('button', { name: 'Vorschau' }))
  expect(await screen.findByText('1 passende Mail')).toBeTruthy()
  expect(screen.queryByText(result)).toBeNull()
})

test('failed preview refresh hides cached counts and disables confirmation until retry', async () => {
  let calls = 0
  const preview = spyOn(sdk, 'mailRulesPreview').mockImplementation(async () => {
    calls++
    if (calls === 2) throw { detail: { code: 'rule_version_conflict' } }
    return { data: { matched: calls === 1 ? 2 : 1, already_filed: 0, message_ids: ['mail'] } } as never
  })
  let ruleReads = 0
  api.setConfig({ baseUrl: window.location.origin })
  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const req = input instanceof Request ? input : new Request(input, init)
    const path = new URL(req.url).pathname
    if (path.endsWith('/folders')) return Response.json([{ id: 'folder', name: 'Filed', kind: 'folder' }])
    if (path.endsWith('/accounts')) return Response.json([])
    return Response.json([{ id: 'rule', name: 'Projects', version: ++ruleReads === 1 ? 1 : 2, sender_domain: ['example.test'], folder_id: 'folder', is_active: true }])
  }) as typeof fetch
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  renderRules(client)
  await ruleAction('Auf vorhandene Mails anwenden')
  const dialog = screen.getByRole('dialog')
  expect(await within(dialog).findByText('2 passende Mails')).toBeTruthy()
  expect(within(dialog).queryByText(/bereits zugeordnet/u)).toBeNull()
  await act(async () => { await client.invalidateQueries({ queryKey: ['mail-rule-apply-preview'] }) })
  await waitFor(() => expect(within(dialog).queryByText('2 passende Mails')).toBeNull())
  expect(within(dialog).getByText('Die Vorschau ist nicht mehr aktuell oder nicht verfügbar. Lade sie erneut.')).toBeTruthy()
  expect((within(dialog).getByRole('button', { name: 'Auf vorhandene Mails anwenden' }) as HTMLButtonElement).disabled).toBe(true)
  fireEvent.click(within(dialog).getByRole('button', { name: 'Vorschau erneut laden' }))
  expect(await within(dialog).findByText('1 passende Mail')).toBeTruthy()
  expect(preview.mock.calls[2]?.[0]?.body.expected_version).toBe(2)
  expect((within(dialog).getByRole('button', { name: 'Auf vorhandene Mails anwenden' }) as HTMLButtonElement).disabled).toBe(false)
})

test('English apply preview omits zero filed mail and explains conflicts', async () => {
  spyOn(sdk, 'mailRulesPreview').mockResolvedValue({ data: { matched: 1, already_filed: 0, message_ids: ['mail'] } } as never)
  spyOn(sdk, 'mailRuleApply').mockResolvedValue({ data: { matched: 0, app_changed: 0, provider_skipped: 0, provider_queued: 0, conflicts: 1 } } as never)
  api.setConfig({ baseUrl: window.location.origin })
  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const req = input instanceof Request ? input : new Request(input, init)
    const path = new URL(req.url).pathname
    if (path.endsWith('/folders')) return Response.json([{ id: 'folder', name: 'Filed', kind: 'folder' }])
    if (path.endsWith('/accounts')) return Response.json([])
    return Response.json([{ id: 'rule', name: 'Projects', version: 1, sender_domain: ['example.test'], folder_id: 'folder', is_active: true }])
  }) as typeof fetch
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  renderRules(client, '/settings/rules', 'en')
  await ruleAction('Apply to existing emails')
  const dialog = screen.getByRole('dialog')
  expect(await within(dialog).findByText('1 matching email')).toBeTruthy()
  expect(within(dialog).queryByText(/already filed/u)).toBeNull()
  fireEvent.click(within(dialog).getByRole('button', { name: 'Apply to existing emails' }))
  expect(await screen.findByText('App filings changed: 0. Provider actions previously handled or unknown: 0; queued or in progress: 0. Conflicts: 1 (emails changed since the preview; not overwritten).')).toBeTruthy()
})

test('paused rules show why manual application is disabled', async () => {
  api.setConfig({ baseUrl: window.location.origin })
  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const req = input instanceof Request ? input : new Request(input, init)
    const path = new URL(req.url).pathname
    if (path.endsWith('/folders')) return Response.json([{ id: 'folder', name: 'Filed', kind: 'folder' }])
    if (path.endsWith('/accounts')) return Response.json([])
    return Response.json([{ id: 'rule', name: 'Paused', version: 1, sender_domain: ['example.test'], folder_id: 'folder', is_active: false }])
  }) as typeof fetch
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  renderRules(client)
  const row = (await screen.findByRole('link', { name: 'Paused' })).closest('.le-rule-row') as HTMLElement
  expect(within(row).getByText('Pausiert')).toBeTruthy()
  fireEvent.click(within(row).getByRole('button', { name: 'Weitere Aktionen zu Paused' }))
  const apply = await screen.findByRole('menuitem', { name: /^Auf vorhandene Mails anwenden/u })
  expect(apply.getAttribute('aria-disabled')).toBe('true')
  expect(apply.textContent).toContain('Die Regel ist pausiert. Aktiviere sie, um fortzufahren.')
  fireEvent.click(apply)
  expect(screen.queryByRole('dialog')).toBeNull()
  // The row's link covers the row, and „Weitere Aktionen“ stays above it.
  const css = await Bun.file(new URL('../prompts/prompts.css', import.meta.url)).text()
  expect(css).toMatch(/\.le-rule-link::after\s*\{[^}]*position:\s*absolute;\s*inset:\s*0/u)
  expect(css).toMatch(/\.le-rule-more, \.le-rule-runs\s*\{[^}]*z-index:\s*var\(--le-z-raised\)/u)
  expect(css).toMatch(/\.le-rule-row:has\(\.le-rule-link:focus-visible\)\s*\{[^}]*outline:/u)
})

test('a paused editor preview explains how to continue without referring to applying', async () => {
  api.setConfig({ baseUrl: window.location.origin })
  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const req = input instanceof Request ? input : new Request(input, init)
    const path = new URL(req.url).pathname
    if (path.endsWith('/preview')) return Response.json({ detail: { code: 'rule_inactive' } }, { status: 409 })
    if (path.endsWith('/folders')) return Response.json([{ id: 'folder', name: 'Filed', kind: 'folder' }])
    if (path.endsWith('/accounts')) return Response.json([])
    return Response.json([{ id: 'rule', name: 'Paused', version: 1, sender_domain: ['example.test'], folder_id: 'folder', is_active: false }])
  }) as typeof fetch
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  renderRules(client)
  await openRule()
  fireEvent.click(screen.getByRole('button', { name: 'Vorschau' }))
  await waitFor(() => expect(screen.getAllByText('Die Regel ist pausiert. Aktiviere sie, um fortzufahren.')).toHaveLength(1))
  expect(screen.queryByText(/um sie anzuwenden/u)).toBeNull()
})

test('reactivating a paused draft previews its active values without saving', async () => {
  const preview = spyOn(sdk, 'mailRulesPreview').mockResolvedValue({ data: { matched: 1, already_filed: 0, message_ids: ['mail'] } } as never)
  const save = spyOn(sdk, 'mailRuleUpdate')
  api.setConfig({ baseUrl: window.location.origin })
  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const req = input instanceof Request ? input : new Request(input, init)
    const path = new URL(req.url).pathname
    if (path.endsWith('/folders')) return Response.json([{ id: 'folder', name: 'Filed', kind: 'folder' }])
    if (path.endsWith('/accounts')) return Response.json([])
    return Response.json([{ id: 'rule', name: 'Paused', version: 2, sender_domain: ['example.test'], folder_id: 'folder', is_active: false }])
  }) as typeof fetch
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  renderRules(client)
  await openRule()
  fireEvent.click(screen.getByRole('switch', { name: /Regel aktiv/u }))
  fireEvent.click(screen.getByRole('button', { name: 'Vorschau' }))
  expect(await screen.findByText('1 passende Mail')).toBeTruthy()
  expect(preview.mock.calls[0]?.[0]?.body).toMatchObject({ saved_rule_id: 'rule', expected_version: 2, preview_draft: true, is_active: true })
  expect(save).not.toHaveBeenCalled()
})

for (const stage of ['preview', 'apply'] as const) {
  test(`a stale tab shows the paused-rule reason during ${stage}`, async () => {
    api.setConfig({ baseUrl: window.location.origin })
    globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
      const req = input instanceof Request ? input : new Request(input, init)
      const path = new URL(req.url).pathname
      if (path.endsWith(`/${stage}`)) return Response.json({ detail: { code: 'rule_inactive' } }, { status: 409 })
      if (path.endsWith('/preview')) return Response.json({ matched: 1, already_filed: 0, message_ids: ['synthetic-message'] })
      if (path.endsWith('/folders')) return Response.json([{ id: 'folder', name: 'Filed', kind: 'folder' }])
      if (path.endsWith('/accounts')) return Response.json([])
      return Response.json([{ id: 'rule', name: 'Projects', version: 1, sender_domain: ['example.test'], folder_id: 'folder', is_active: true }])
    }) as typeof fetch
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    renderRules(client)
    await ruleAction('Auf vorhandene Mails anwenden')
    const dialog = screen.getByRole('dialog')
    if (stage === 'apply') {
      expect(await within(dialog).findByText(/1 passende Mail/)).toBeTruthy()
      fireEvent.click(within(dialog).getByRole('button', { name: 'Auf vorhandene Mails anwenden' }))
    }
    expect(await screen.findByText('Die Regel ist pausiert. Aktiviere sie, um fortzufahren.')).toBeTruthy()
    if (stage === 'preview') expect((within(dialog).getByRole('button', { name: 'Auf vorhandene Mails anwenden' }) as HTMLButtonElement).disabled).toBe(true)
  })
}

test('visible rule outcomes refresh after an initially empty result', async () => {
  let runReads = 0
  api.setConfig({ baseUrl: window.location.origin })
  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const req = input instanceof Request ? input : new Request(input, init)
    const path = new URL(req.url).pathname
    if (path.endsWith('/runs')) return Response.json(++runReads === 1 ? [] : [{ id: 'run', status: 'done', provider_results_json: '{"mark_read":"skipped_unsupported"}' }])
    if (path.endsWith('/folders') || path.endsWith('/accounts')) return Response.json([])
    return Response.json([{ id: 'rule', name: 'Example', version: 1, sender_domain: ['example.test'], is_active: true }])
  }) as typeof fetch
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  renderRules(client)
  await ruleAction('Letzte Ausführungen', 'menuitemcheckbox')
  expect(await screen.findByText('Noch keine Ausführungen.')).toBeTruthy()
  expect(await screen.findByText('Beim Anbieter übersprungen', {}, { timeout: 6000 })).toBeTruthy()
})

test('an overridden folder is not presented as a completed filing', async () => {
  api.setConfig({ baseUrl: window.location.origin })
  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const req = input instanceof Request ? input : new Request(input, init)
    const path = new URL(req.url).pathname
    if (path.endsWith('/runs')) return Response.json([{ id: 'run', status: 'done', provider_results_json: '{"_folder":"overridden"}' }])
    if (path.endsWith('/folders') || path.endsWith('/accounts')) return Response.json([])
    return Response.json([{ id: 'rule', name: 'Example', version: 1, sender_domain: ['example.test'], is_active: true }])
  }) as typeof fetch
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  renderRules(client)
  await ruleAction('Letzte Ausführungen', 'menuitemcheckbox')
  expect(await screen.findByText('Ordner nicht zugeordnet: Eine höher priorisierte Regel hat Vorrang.')).toBeTruthy()
  expect(screen.queryByText('App-Zuordnung gespeichert')).toBeNull()
})

test.each([
  ['skipped_imap_rebuild', /Dieses Konto wurde neu eingelesen.*Konto: Work/],
  ['skipped_initial_import', /Beim ersten Einlesen dieses Kontos.*Konto: Work/],
])('a %s notice names the account and offers manual application', async (status, notice) => {
  api.setConfig({ baseUrl: window.location.origin })
  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const req = input instanceof Request ? input : new Request(input, init)
    const path = new URL(req.url).pathname
    if (path.endsWith('/runs')) return Response.json([{ id: 'run', account_id: 'account', status, provider_results_json: '{}' }])
    if (path.endsWith('/folders')) return Response.json([])
    if (path.endsWith('/accounts')) return Response.json([{ id: 'account', display_name: 'Work', email_address: 'work@example.test' }])
    return Response.json([{ id: 'rule', name: 'Example', version: 1, sender_domain: ['example.test'], is_active: true }])
  }) as typeof fetch
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  renderRules(client)
  await ruleAction('Letzte Ausführungen', 'menuitemcheckbox')
  expect(await screen.findByText(notice)).toBeTruthy()
  expect(screen.getByText(/Zusammenfassungen für ungelesene Mails werden wie gewohnt erstellt/)).toBeTruthy()
  fireEvent.click(screen.getByRole('button', { name: 'Weitere Aktionen zu Example' }))
  expect((await screen.findByRole('menuitem', { name: 'Auf vorhandene Mails anwenden' })).getAttribute('aria-disabled')).toBeNull()
})


test('source initialization blocks edits and later updates preserve the typed draft', async () => {
  let resolveSource!: (value: unknown) => void
  spyOn(sdk, 'mailMessageGet').mockImplementation((() => new Promise(resolve => { resolveSource = resolve })) as never)
  spyOn(sdk, 'mailFoldersList').mockResolvedValue({ data: [{ id: 'folder', name: 'Projects', kind: 'folder' }] } as never)
  spyOn(sdk, 'mailAccountsList').mockResolvedValue({ data: [{ id: 'account', display_name: 'Work' }] } as never)
  spyOn(sdk, 'mailRulesList').mockResolvedValue({ data: [{ id: 'rule', name: 'Existing', version: 1 }] } as never)
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  renderRules(client, '/settings/rules/new?source_mail=mail')
  const name = await screen.findByLabelText('Name der Regel') as HTMLInputElement
  expect(name.matches(':disabled')).toBe(true)
  expect(screen.getByRole('button', { name: 'Regel anlegen' })).toHaveProperty('disabled', true)
  expect(screen.getByRole('button', { name: 'Vorschau' })).toHaveProperty('disabled', true)
  expect(screen.getAllByRole('status').some(node => node.textContent?.includes('Wird geladen'))).toBe(true)
  const source = { id: 'mail', account_id: 'account', sender_name: 'Original', sender_address: 'person@example.org', subject: 'First' }
  await act(async () => { resolveSource({ data: source }); await Promise.resolve() })
  await waitFor(() => expect(name.matches(':disabled')).toBe(false))
  fireEvent.change(name, { target: { value: 'My draft' } })
  act(() => client.setQueryData(['message', 'mail'], { ...source, sender_name: 'Late response', subject: 'Changed' }))
  expect(name.value).toBe('My draft')
  expect((screen.getByLabelText('Betreff enthält') as HTMLInputElement).value).toBe('First')
})

test('late source updates never replace an existing rule draft or its save', async () => {
  let resolveSource!: (value: unknown) => void
  spyOn(sdk, 'mailMessageGet').mockImplementation((() => new Promise(resolve => { resolveSource = resolve })) as never)
  spyOn(sdk, 'mailFoldersList').mockResolvedValue({ data: [{ id: 'folder', name: 'Projects', kind: 'folder' }] } as never)
  spyOn(sdk, 'mailAccountsList').mockResolvedValue({ data: [{ id: 'account', display_name: 'Work' }] } as never)
  spyOn(sdk, 'mailRulesList').mockResolvedValue({ data: [{ id: 'rule', name: 'Existing', version: 3, sender_domain: ['example.org'], folder_id: 'folder', is_active: true }] } as never)
  const update = spyOn(sdk, 'mailRuleUpdate').mockResolvedValue({ data: { id: 'rule' } } as never)
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  renderRules(client, '/settings/rules/new?source_mail=mail')
  const source = { id: 'mail', account_id: 'account', sender_name: 'Source', sender_address: 'person@example.org', subject: 'Original' }
  await screen.findByLabelText('Name der Regel')
  await act(async () => { resolveSource({ data: source }); await Promise.resolve() })
  await waitFor(() => expect((screen.getByLabelText('Name der Regel') as HTMLInputElement).value).toBe('Source'))
  // The prefilled draft is dropped on the way to a saved rule: the list sits between them.
  fireEvent.click(screen.getByRole('button', { name: 'Abbrechen' }))
  await openRule()
  fireEvent.change(screen.getByLabelText('Name der Regel'), { target: { value: 'Edited existing' } })
  act(() => client.setQueryData(['message', 'mail'], { ...source, sender_name: 'Late', subject: 'Unrelated' }))
  expect((screen.getByLabelText('Name der Regel') as HTMLInputElement).value).toBe('Edited existing')
  expect((screen.getByLabelText('Absenderdomain') as HTMLInputElement).value).toBe('example.org')
  fireEvent.click(screen.getByRole('button', { name: 'Speichern' }))
  await waitFor(() => expect(update).toHaveBeenCalledTimes(1))
  expect(update.mock.calls[0]?.[0]?.body).toMatchObject({ name: 'Edited existing', expected_version: 3, sender_domain: ['example.org'], folder_id: 'folder' })
})

test('source load failure unlocks an empty manual rule draft', async () => {
  spyOn(sdk, 'mailMessageGet').mockRejectedValue(new Error('unavailable'))
  spyOn(sdk, 'mailFoldersList').mockResolvedValue({ data: [] } as never)
  spyOn(sdk, 'mailAccountsList').mockResolvedValue({ data: [] } as never)
  spyOn(sdk, 'mailRulesList').mockResolvedValue({ data: [] } as never)
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const router = renderRules(client, '/settings/rules/new?source_mail=mail')
  expect(await screen.findByText('Die Quellmail konnte nicht geladen werden. Du kannst die Regel manuell erstellen.')).toBeTruthy()
  // The failed reference leaves the address, so reloading the editor does not try it again.
  await waitFor(() => expect(router.state.location.search).toEqual({}))
  expect(router.state.location.pathname).toBe('/settings/rules/new')
  const name = screen.getByLabelText('Name der Regel') as HTMLInputElement
  expect(name.matches(':disabled')).toBe(false)
  expect(name.value).toBe('')
  fireEvent.change(name, { target: { value: 'Manual' } })
  expect(name.value).toBe('Manual')
})


test('cancel during source loading returns to the list and ignores a late response', async () => {
  let resolveSource!: (value: unknown) => void
  spyOn(sdk, 'mailMessageGet').mockImplementation((() => new Promise(resolve => { resolveSource = resolve })) as never)
  spyOn(sdk, 'mailFoldersList').mockResolvedValue({ data: [] } as never)
  spyOn(sdk, 'mailAccountsList').mockResolvedValue({ data: [] } as never)
  spyOn(sdk, 'mailRulesList').mockResolvedValue({ data: [] } as never)
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const router = renderRules(client, '/settings/rules/new?source_mail=mail')
  const cancel = await screen.findByRole('button', { name: 'Abbrechen' }) as HTMLButtonElement
  expect(cancel.matches(':disabled')).toBe(false)
  fireEvent.click(cancel)
  await waitFor(() => expect(router.state.location.pathname).toBe('/settings/rules'))
  expect(router.state.location.search).toEqual({})
  expect(screen.queryByRole('dialog')).toBeNull()
  fireEvent.click(await screen.findByRole('link', { name: 'Regel anlegen' }))
  const name = await screen.findByLabelText('Name der Regel') as HTMLInputElement
  expect(name.matches(':disabled')).toBe(false)
  fireEvent.change(name, { target: { value: 'Manual draft' } })
  await act(async () => { resolveSource({ data: { id: 'mail', account_id: 'account', sender_name: 'Late', sender_address: 'late@example.org', subject: 'Late' } }); await Promise.resolve() })
  expect(name.value).toBe('Manual draft')
  expect(name.matches(':disabled')).toBe(false)
  expect(screen.queryByText('Vorschläge aus dieser Mail: Wähle die Bedingungen, die du verwenden möchtest.')).toBeNull()
})

test('rule history describes reconciliation, partial writes and permission independently', async () => {
  api.setConfig({ baseUrl: window.location.origin })
  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const path = new URL((input instanceof Request ? input : new Request(input, init)).url).pathname
    if (path.endsWith('/runs')) return Response.json([{
      id: 'run', status: 'done', provider_results_json: '{"mark_read":"reconciled","archive":"partial_permission"}',
    }])
    if (path.endsWith('/folders') || path.endsWith('/accounts')) return Response.json([])
    return Response.json([{ id: 'rule', name: 'Example', version: 1, sender_domain: ['example.test'], is_active: true }])
  }) as typeof fetch
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  renderRules(client)
  await ruleAction('Letzte Ausführungen', 'menuitemcheckbox')
  expect(await screen.findByText(/Die Mail wurde nicht verschoben/)).toBeTruthy()
  expect(screen.queryByText(/Die Liste zeigt ihren aktuellen Ordner/)).toBeNull()
  expect(screen.getByText(/Der Anbieter hat nur einen Teil der Änderung ausgeführt/)).toBeTruthy()
  expect(screen.getByText(/Für diese Aktion fehlt liam-e die Berechtigung/)).toBeTruthy()
})

test.each([
  ['move', { provider_folder: 'PROVIDER:proj-1', provider_folder_name: 'Projects' }, 'Ordner beim Anbieter: Projects: Beim Anbieter übersprungen'],
  ['label', { provider_label_id: 'Label_1', provider_label_name: 'Work' }, 'Gmail-Label: Work: Beim Anbieter übersprungen'],
] as const)('rule history reports skipped_inventory for %s in the run summary and action details', async (kind, destination, detail) => {
  api.setConfig({ baseUrl: window.location.origin })
  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const path = new URL((input instanceof Request ? input : new Request(input, init)).url).pathname
    if (path.endsWith('/runs')) return Response.json([
      { id: 'run-skipped', status: 'done', provider_results_json: JSON.stringify({ mark_read: 'done', [kind]: 'skipped_inventory' }) },
      { id: 'run-done', status: 'done', provider_results_json: JSON.stringify({ mark_read: 'done', [kind]: 'done' }) },
    ])
    if (path.endsWith('/folders') || path.endsWith('/accounts')) return Response.json([])
    return Response.json([{ id: 'rule', name: 'Example', version: 1, sender_domain: ['example.test'], mark_read: true, ...destination, is_active: true }])
  }) as typeof fetch
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  renderRules(client)
  await ruleAction('Letzte Ausführungen', 'menuitemcheckbox')
  const runsGroup = await screen.findByRole('group', { name: 'Letzte Ausführungen' })
  await within(runsGroup).findByText(detail)
  const summaries = Array.from(runsGroup.querySelectorAll('.le-filing-summary'))
  expect(summaries).toHaveLength(2)
  // Summary line and per-action detail both report the inventory skip instead of completed.
  expect(summaries[0]?.querySelector('p')?.textContent).toBe('Beim Anbieter übersprungen')
  expect(Array.from(summaries[0]?.querySelectorAll('small') ?? []).map(node => node.textContent)).toEqual([
    'App-Zuordnung gespeichert',
    detail,
  ])
  // Negative case: a completed provider destination still renders as completed without a skip detail.
  expect(summaries[1]?.querySelector('p')?.textContent).toBe('Ausgeführt')
  expect(Array.from(summaries[1]?.querySelectorAll('small') ?? []).map(node => node.textContent)).toEqual([
    'App-Zuordnung gespeichert',
  ])
})

test('rule editor saves multiple labels and lists their names', async () => {
  const create = spyOn(sdk, 'mailRuleCreate').mockResolvedValue({ data: { id: 'rule', name: 'Example' } } as never)
  api.setConfig({ baseUrl: window.location.origin })
  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const req = input instanceof Request ? input : new Request(input, init)
    const path = new URL(req.url).pathname
    if (path.endsWith('/folders')) return Response.json([{ id: 'one', name: 'Important', kind: 'label' }, { id: 'two', name: 'Work', kind: 'label' }])
    if (path.endsWith('/accounts')) return Response.json([])
    return Response.json([{ id: 'old', name: 'Existing', sender_domain: ['example.org'], label_ids: ['one', 'two'], version: 1 }])
  }) as typeof fetch
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  renderRules(client)
  const row = (await screen.findByRole('link', { name: 'Existing' })).closest('.le-rule-row') as HTMLElement
  await waitFor(() => expect(within(row).getByText(/Important/).textContent).toContain('Work'))
  fireEvent.click(screen.getByRole('link', { name: 'Regel anlegen' }))
  await screen.findByRole('checkbox', { name: 'Important' })
  fireEvent.change(screen.getByLabelText('Name der Regel'), { target: { value: 'Example' } })
  fireEvent.change(screen.getByLabelText('Absenderdomain'), { target: { value: 'example.org' } })
  fireEvent.click(screen.getByRole('checkbox', { name: 'Important' }))
  fireEvent.click(screen.getByRole('checkbox', { name: 'Work' }))
  fireEvent.click(screen.getByRole('button', { name: 'Regel anlegen' }))
  await waitFor(() => expect(create).toHaveBeenCalled())
  expect(create.mock.calls[0]?.[0]?.body.label_ids).toEqual(['one', 'two'])
})

test('editing a rule restores all labels and saves the selected set', async () => {
  const update = spyOn(sdk, 'mailRuleUpdate').mockResolvedValue({ data: { id: 'rule', name: 'Example' } } as never)
  api.setConfig({ baseUrl: window.location.origin })
  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const req = input instanceof Request ? input : new Request(input, init)
    const path = new URL(req.url).pathname
    if (path.endsWith('/folders')) return Response.json([{ id: 'one', name: 'Important', kind: 'label' }, { id: 'two', name: 'Work', kind: 'label' }])
    if (path.endsWith('/accounts')) return Response.json([])
    return Response.json([{ id: 'rule', name: 'Example', sender_domain: ['example.org'], label_ids: ['one', 'two'], version: 3 }])
  }) as typeof fetch
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  renderRules(client)
  await openRule()
  expect((await screen.findByRole('checkbox', { name: 'Important' }) as HTMLInputElement).checked).toBe(true)
  expect((screen.getByRole('checkbox', { name: 'Work' }) as HTMLInputElement).checked).toBe(true)
  fireEvent.click(screen.getByRole('checkbox', { name: 'Important' }))
  fireEvent.click(screen.getByRole('button', { name: 'Speichern' }))
  await waitFor(() => expect(update).toHaveBeenCalled())
  expect(update.mock.calls[0]?.[0]?.body.label_ids).toEqual(['two'])
  expect(update.mock.calls[0]?.[0]?.body.expected_version).toBe(3)
})

test('rule preview explains already-filed matches keep their folders', async () => {
  spyOn(sdk, 'mailRulesPreview').mockResolvedValue({ data: { matched: 3, already_filed: 2 } } as never)
  api.setConfig({ baseUrl: window.location.origin })
  globalThis.fetch = (async (_input: RequestInfo | URL, _init?: RequestInit) => Response.json([])) as typeof fetch
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  renderRules(client, '/settings/rules/new')
  fireEvent.change(await screen.findByLabelText('Name der Regel'), { target: { value: 'Example' } })
  fireEvent.click(screen.getByRole('switch', { name: 'Nur Newsletter' }))
  fireEvent.click(screen.getByRole('switch', { name: 'Beim Anbieter markieren' }))
  fireEvent.click(screen.getByRole('button', { name: 'Vorschau' }))
  expect(await screen.findByText('3 passende Mails')).toBeTruthy()
  expect(screen.getByText('2 bereits zugeordnet: Der Ordner bleibt erhalten.')).toBeTruthy()
})

test('previewing an edited saved rule sends its identity and current draft', async () => {
  const preview = spyOn(sdk, 'mailRulesPreview').mockResolvedValue({ data: { matched: 1, already_filed: 0, message_ids: ['mail'] } } as never)
  api.setConfig({ baseUrl: window.location.origin })
  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const req = input instanceof Request ? input : new Request(input, init)
    const path = new URL(req.url).pathname
    if (path.endsWith('/folders')) return Response.json([{ id: 'folder', name: 'Projects', kind: 'folder' }])
    if (path.endsWith('/accounts')) return Response.json([])
    return Response.json([{ id: 'rule', name: 'Example', sender_domain: ['example.org'], folder_id: 'folder', version: 3, is_active: true }])
  }) as typeof fetch
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  renderRules(client)
  await openRule()
  fireEvent.change(screen.getByLabelText('Betreff enthält'), { target: { value: 'Changed subject' } })
  fireEvent.click(screen.getByRole('button', { name: 'Vorschau' }))
  await waitFor(() => expect(preview).toHaveBeenCalled())
  expect(preview.mock.calls[0]?.[0]?.body).toMatchObject({ saved_rule_id: 'rule', expected_version: 3, preview_draft: true, subject_contains: ['Changed subject'] })
  expect(await screen.findByText('1 passende Mail')).toBeTruthy()
})

for (const stage of ['preview', 'save'] as const) {
  for (const choice of ['keep', 'discard'] as const) {
    test(`rule ${stage} conflict lets the owner ${choice} a draft against the latest version`, async () => {
      let current = { id: 'rule', name: 'Original', sender_domain: ['example.org'], folder_id: 'folder', version: 1, is_active: true }
      spyOn(sdk, 'mailRulesList').mockImplementation((async () => ({ data: [current] })) as never)
      const preview = spyOn(sdk, 'mailRulesPreview').mockImplementation((async (options: { body: { expected_version: number } }) => {
        if (options.body.expected_version !== current.version) throw { detail: { code: 'rule_version_conflict' } }
        return { data: { matched: 1, already_filed: 0, message_ids: [] } }
      }) as never)
      const update = spyOn(sdk, 'mailRuleUpdate').mockImplementation((async (options: { body: { expected_version: number } }) => {
        if (options.body.expected_version !== current.version) throw { detail: { code: 'rule_version_conflict' } }
        return { data: current }
      }) as never)
      api.setConfig({ baseUrl: window.location.origin })
      globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
        const path = new URL((input instanceof Request ? input : new Request(input, init)).url).pathname
        return Response.json(path.endsWith('/folders') ? [{ id: 'folder', name: 'Projects', kind: 'folder' }] : [])
      }) as typeof fetch
      const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
      renderRules(client)
      await openRule()
      fireEvent.change(screen.getByLabelText('Name der Regel'), { target: { value: 'My draft' } })
      current = { ...current, name: 'Changed elsewhere', version: 2 }
      fireEvent.click(screen.getByRole('button', { name: stage === 'preview' ? 'Vorschau' : 'Speichern' }))
      expect(await screen.findByText(/Die Regel wurde an anderer Stelle geändert/u)).toBeTruthy()
      expect((screen.getByRole('button', { name: 'Speichern' }) as HTMLButtonElement).disabled).toBe(true)
      expect((screen.getByRole('button', { name: 'Vorschau' }) as HTMLButtonElement).disabled).toBe(true)
      fireEvent.click(screen.getByRole('button', { name: choice === 'keep' ? 'Entwurf behalten' : 'Gespeicherte Regel laden' }))
      await waitFor(() => expect(screen.queryByText(/Die Regel wurde an anderer Stelle geändert/u)).toBeNull())
      expect((screen.getByLabelText('Name der Regel') as HTMLInputElement).value).toBe(choice === 'keep' ? 'My draft' : 'Changed elsewhere')
      fireEvent.click(screen.getByRole('button', { name: 'Vorschau' }))
      expect(await screen.findByText('1 passende Mail')).toBeTruthy()
      expect(preview.mock.calls.at(-1)?.[0]?.body).toMatchObject({ expected_version: 2, name: choice === 'keep' ? 'My draft' : 'Changed elsewhere' })
      fireEvent.click(screen.getByRole('button', { name: 'Speichern' }))
      await waitFor(() => expect(update.mock.calls.at(-1)?.[0]?.body).toMatchObject({ expected_version: 2, name: choice === 'keep' ? 'My draft' : 'Changed elsewhere' }))
    })
  }
}

test('a failed conflict reload preserves the draft and blocks save', async () => {
  let missing = false
  spyOn(sdk, 'mailRulesList').mockImplementation((async () => ({ data: missing ? [] : [{ id: 'rule', name: 'Original', sender_domain: ['example.org'], folder_id: 'folder', version: 1, is_active: true }] })) as never)
  spyOn(sdk, 'mailRulesPreview').mockRejectedValue({ detail: { code: 'rule_version_conflict' } } as never)
  api.setConfig({ baseUrl: window.location.origin })
  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const path = new URL((input instanceof Request ? input : new Request(input, init)).url).pathname
    return Response.json(path.endsWith('/folders') ? [{ id: 'folder', name: 'Projects', kind: 'folder' }] : [])
  }) as typeof fetch
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  renderRules(client)
  await openRule()
  fireEvent.change(screen.getByLabelText('Name der Regel'), { target: { value: 'My draft' } })
  fireEvent.click(screen.getByRole('button', { name: 'Vorschau' }))
  await screen.findByText(/Die Regel wurde an anderer Stelle geändert/u)
  missing = true
  fireEvent.click(screen.getByRole('button', { name: 'Entwurf behalten' }))
  expect(await screen.findByText(/Die Regel ist nicht mehr vorhanden/u)).toBeTruthy()
  expect((screen.getByLabelText('Name der Regel') as HTMLInputElement).value).toBe('My draft')
  expect((screen.getByRole('button', { name: 'Speichern' }) as HTMLButtonElement).disabled).toBe(true)
  // The conflict choices no longer apply; the missing notice offers its own way out.
  expect(screen.queryByText(/Die Regel wurde an anderer Stelle geändert/u)).toBeNull()
  expect(screen.getByRole('button', { name: 'Als neue Regel behalten' })).toBeTruthy()
})

const ruleMissingText = 'Die Regel ist nicht mehr vorhanden. Dein Entwurf bleibt erhalten: Verwirf ihn oder behalte ihn als neue Regel.'
const genericRuleError = 'Die Änderung konnte nicht ausgeführt werden. Versuch es noch einmal.'

function deletedRuleSetup(failure: unknown) {
  const saved = { id: 'rule', name: 'Original', sender_domain: ['example.org'], folder_id: 'folder', version: 1, is_active: true }
  const state = { deleted: false }
  spyOn(sdk, 'mailRulesList').mockImplementation((async () => ({ data: state.deleted ? [] : [saved] })) as never)
  const preview = spyOn(sdk, 'mailRulesPreview').mockImplementation((async () => {
    if (state.deleted) throw failure
    return { data: { matched: 1, already_filed: 0, message_ids: [] } }
  }) as never)
  const update = spyOn(sdk, 'mailRuleUpdate').mockImplementation((async () => { throw failure }) as never)
  const create = spyOn(sdk, 'mailRuleCreate').mockImplementation((async (options: { body: { name: string } }) => ({ data: { ...saved, id: 'new', name: options.body.name } })) as never)
  api.setConfig({ baseUrl: window.location.origin })
  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const path = new URL((input instanceof Request ? input : new Request(input, init)).url).pathname
    return Response.json(path.endsWith('/folders') ? [{ id: 'folder', name: 'Projects', kind: 'folder' }] : [])
  }) as typeof fetch
  return { state, preview, update, create }
}

for (const stage of ['preview', 'save'] as const) {
  for (const choice of ['discard', 'keep'] as const) {
    test(`a rule deleted elsewhere: ${stage} shows the missing notice and lets the owner ${choice} the draft`, async () => {
      const { state, update, create } = deletedRuleSetup({ detail: { code: 'rule_not_found' } })
      const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
      const router = renderRules(client)
      await openRule()
      fireEvent.change(screen.getByLabelText('Name der Regel'), { target: { value: 'My draft' } })
      state.deleted = true
      fireEvent.click(screen.getByRole('button', { name: stage === 'preview' ? 'Vorschau' : 'Speichern' }))
      expect(await screen.findByText(ruleMissingText)).toBeTruthy()
      expect(screen.queryByText(genericRuleError)).toBeNull()
      expect(screen.queryByText(/Die Regel wurde an anderer Stelle geändert/u)).toBeNull()
      expect((screen.getByRole('button', { name: 'Speichern' }) as HTMLButtonElement).disabled).toBe(true)
      expect((screen.getByRole('button', { name: 'Vorschau' }) as HTMLButtonElement).disabled).toBe(true)
      expect((screen.getByLabelText('Name der Regel') as HTMLInputElement).value).toBe('My draft')
      // The deleted rule leaves the list once it is reloaded.
      await waitFor(() => expect(client.getQueryData(['mail-rules'])).toEqual([]))
      const updates = update.mock.calls.length
      if (choice === 'discard') {
        fireEvent.click(screen.getByRole('button', { name: 'Entwurf verwerfen' }))
        await waitFor(() => expect(router.state.location.pathname).toBe('/settings/rules'))
        expect(screen.queryByRole('dialog')).toBeNull()
        expect(screen.queryByText(ruleMissingText)).toBeNull()
        expect(screen.queryByLabelText('Name der Regel')).toBeNull()
        expect(await screen.findByText('Noch keine Regeln. Erstelle eine Regel für neue Mails.')).toBeTruthy()
        expect(screen.getByRole('link', { name: 'Regel anlegen' })).toBeTruthy()
        expect(create).not.toHaveBeenCalled()
      } else {
        fireEvent.click(screen.getByRole('button', { name: 'Als neue Regel behalten' }))
        await waitFor(() => expect(router.state.location.pathname).toBe('/settings/rules/new'))
        expect(screen.queryByRole('dialog')).toBeNull()
        await waitFor(() => expect(screen.queryByText(ruleMissingText)).toBeNull())
        expect(screen.getByRole('heading', { name: 'Neue Regel' })).toBeTruthy()
        expect((screen.getByLabelText('Name der Regel') as HTMLInputElement).value).toBe('My draft')
        expect(screen.queryByRole('button', { name: 'Speichern' })).toBeNull()
        // Keeping the draft does not save it; the owner saves the new rule explicitly.
        expect(create).not.toHaveBeenCalled()
        fireEvent.click(screen.getByRole('button', { name: 'Regel anlegen' }))
        await waitFor(() => expect(create).toHaveBeenCalledTimes(1))
        const body = create.mock.calls[0]?.[0]?.body as Record<string, unknown>
        expect(body).toMatchObject({ name: 'My draft', sender_domain: ['example.org'], folder_id: 'folder' })
        expect(body).not.toHaveProperty('expected_version')
      }
      expect(update.mock.calls.length).toBe(updates)
    })
  }
}

test('inside the app shell „Als neue Regel behalten“ keeps the draft on the step to the new rule', async () => {
  const { state, create } = deletedRuleSetup({ detail: { code: 'rule_not_found' } })
  const rules = globalThis.fetch
  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const path = new URL((input instanceof Request ? input : new Request(input, init)).url).pathname
    if (path === '/api/v1/mail/summary') return Response.json({ accounts: [], unread_total: 0, last_sync_at: null })
    if (path === '/api/v1/chat/conversations' || path === '/api/v1/mail/sync') return Response.json(path.endsWith('/sync') ? {} : [])
    return rules(input, init)
  }) as typeof fetch
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const router = renderRules(client, '/settings/rules', undefined, true)
  await openRule()
  const name = screen.getByLabelText('Name der Regel')
  fireEvent.change(name, { target: { value: 'My draft' } })
  state.deleted = true
  fireEvent.click(screen.getByRole('button', { name: 'Speichern' }))
  fireEvent.click(await screen.findByRole('button', { name: 'Als neue Regel behalten' }))
  await waitFor(() => expect(router.state.location.pathname).toBe('/settings/rules/new'))
  expect(screen.getByRole('heading', { name: 'Neue Regel' })).toBeTruthy()
  // The same field, not a fresh form: the page wrapper kept the rules area mounted.
  expect(screen.getByLabelText('Name der Regel')).toBe(name)
  expect((name as HTMLInputElement).value).toBe('My draft')
  expect(create).not.toHaveBeenCalled()
})

test('negative case: other save failures keep the generic error and the edited rule', async () => {
  const { update } = deletedRuleSetup({ detail: { code: 'rule_invalid' } })
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  renderRules(client)
  await openRule()
  fireEvent.change(screen.getByLabelText('Name der Regel'), { target: { value: 'My draft' } })
  fireEvent.click(screen.getByRole('button', { name: 'Speichern' }))
  expect(await screen.findByText(genericRuleError)).toBeTruthy()
  expect(update).toHaveBeenCalledTimes(1)
  expect(screen.queryByText(ruleMissingText)).toBeNull()
  expect(screen.queryByRole('button', { name: 'Als neue Regel behalten' })).toBeNull()
  expect((screen.getByRole('button', { name: 'Speichern' }) as HTMLButtonElement).disabled).toBe(false)
})

test('the English conflict notice ties the replacement to keeping the draft', async () => {
  spyOn(sdk, 'mailRulesList').mockResolvedValue({ data: [{ id: 'rule', name: 'Original', sender_domain: ['example.org'], folder_id: 'folder', version: 1, is_active: true }] } as never)
  spyOn(sdk, 'mailRulesPreview').mockRejectedValue({ detail: { code: 'rule_version_conflict' } } as never)
  api.setConfig({ baseUrl: window.location.origin })
  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const path = new URL((input instanceof Request ? input : new Request(input, init)).url).pathname
    return Response.json(path.endsWith('/folders') ? [{ id: 'folder', name: 'Projects', kind: 'folder' }] : [])
  }) as typeof fetch
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  renderRules(client, '/settings/rules', 'en')
  await openRule('Save')
  fireEvent.click(screen.getByRole('button', { name: 'Preview' }))
  const notice = await screen.findByText(/The rule was changed elsewhere/u)
  expect(notice.textContent).toContain('If you keep it, the next save replaces the newer version.')
  // Negative case: no unconditional promise about whatever the next save is.
  expect(notice.textContent).not.toContain('The next save will replace')
  expect(screen.getByRole('button', { name: 'Keep draft' })).toBeTruthy()
})

// Records which elements were scrolled into view, and how; jsdom lays nothing out.
function trackScrolls() {
  const scrolls: { element: Element; options: unknown }[] = []
  spyOn(Element.prototype, 'scrollIntoView').mockImplementation(function (this: Element, options?: unknown) { scrolls.push({ element: this, options }) })
  return scrolls
}
const conflictText = /^Die Regel wurde an anderer Stelle geändert/u

for (const stage of ['preview', 'save'] as const) {
  for (const code of ['rule_not_found', 'rule_version_conflict'] as const) {
    test(`${stage} with ${code} brings the editor notice into view and moves the focus to it`, async () => {
      const { state } = deletedRuleSetup({ detail: { code } })
      const scrolls = trackScrolls()
      const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
      renderRules(client)
      await openRule()
      fireEvent.change(screen.getByLabelText('Name der Regel'), { target: { value: 'My draft' } })
      state.deleted = true
      const button = screen.getByRole('button', { name: stage === 'preview' ? 'Vorschau' : 'Speichern' })
      act(() => button.focus())
      fireEvent.click(button)
      const group = await screen.findByRole('group', { name: code === 'rule_not_found' ? ruleMissingText : conflictText })
      await waitFor(() => expect(document.activeElement).toBe(group))
      expect(group.getAttribute('tabindex')).toBe('-1')
      expect(scrolls.filter(scroll => scroll.element === group).map(scroll => scroll.options)).toEqual([{ block: 'nearest', behavior: 'smooth' }])
      // Announced once through the focus: no live alert role inside the focused notice.
      expect(within(group).queryByRole('alert')).toBeNull()
    })
  }
}

test('the editor notice scrolls without animation when the owner prefers reduced motion', async () => {
  const { state } = deletedRuleSetup({ detail: { code: 'rule_not_found' } })
  const scrolls = trackScrolls()
  const matchMedia = window.matchMedia
  window.matchMedia = ((query: string) => ({ matches: query.includes('prefers-reduced-motion') || /min-width/u.test(query), media: query, addEventListener() {}, removeEventListener() {}, addListener() {}, removeListener() {} })) as unknown as typeof window.matchMedia
  try {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    renderRules(client)
    await openRule()
    state.deleted = true
    fireEvent.click(screen.getByRole('button', { name: 'Speichern' }))
    const group = await screen.findByRole('group', { name: ruleMissingText })
    await waitFor(() => expect(document.activeElement).toBe(group))
    expect(scrolls.filter(scroll => scroll.element === group).map(scroll => scroll.options)).toEqual([{ block: 'nearest', behavior: 'auto' }])
  } finally { window.matchMedia = matchMedia }
})

for (const stage of ['save', 'preview'] as const) test(`negative case: a generic ${stage} error leaves the focus and scroll position alone`, async () => {
  const failure = { detail: { code: 'rule_invalid' } }
  const { update, preview } = deletedRuleSetup(failure)
  const request = stage === 'save' ? update : preview
  const pending = Promise.withResolvers<never>()
  request.mockImplementationOnce(() => pending.promise)
  const scrolls = trackScrolls()
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  renderRules(client)
  await openRule()
  const button = screen.getByRole('button', { name: stage === 'save' ? 'Speichern' : 'Vorschau' })
  act(() => button.focus())
  fireEvent.click(button)
  // Let jsdom run its focus fixup while the request is still pending.
  await new Promise<void>(resolve => window.requestAnimationFrame(() => resolve()))
  const pendingFocus = document.activeElement
  const pendingDisabled = button.getAttribute('aria-disabled')
  fireEvent.click(button)
  pending.reject(failure)
  expect(await screen.findByText(genericRuleError)).toBeTruthy()
  expect(document.activeElement).toBe(button)
  expect(pendingFocus).toBe(button)
  expect(pendingDisabled).toBe('true')
  expect(button.getAttribute('aria-disabled')).toBeNull()
  expect(request).toHaveBeenCalledTimes(1)
  expect(screen.queryByRole('group', { name: ruleMissingText })).toBeNull()
  expect(scrolls).toEqual([])
})

test('a kept draft in create mode can be dropped with Abbrechen', async () => {
  const { state, create } = deletedRuleSetup({ detail: { code: 'rule_not_found' } })
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const router = renderRules(client)
  await openRule()
  fireEvent.change(screen.getByLabelText('Name der Regel'), { target: { value: 'My draft' } })
  state.deleted = true
  fireEvent.click(screen.getByRole('button', { name: 'Speichern' }))
  fireEvent.click(await screen.findByRole('button', { name: 'Als neue Regel behalten' }))
  expect(await screen.findByRole('button', { name: 'Regel anlegen' })).toBeTruthy()
  fireEvent.click(screen.getByRole('button', { name: 'Abbrechen' }))
  await waitFor(() => expect(router.state.location.pathname).toBe('/settings/rules'))
  expect(screen.queryByRole('dialog')).toBeNull()
  fireEvent.click(await screen.findByRole('link', { name: 'Regel anlegen' }))
  expect((await screen.findByLabelText('Name der Regel') as HTMLInputElement).value).toBe('')
  expect((screen.getByLabelText('Absenderdomain') as HTMLInputElement).value).toBe('')
  expect(create).not.toHaveBeenCalled()
})

test('negative case: an empty create form leaves without asking until it holds a draft', async () => {
  deletedRuleSetup({ detail: { code: 'rule_not_found' } })
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const router = renderRules(client, '/settings/rules/new')
  await screen.findByLabelText('Name der Regel')
  fireEvent.click(screen.getByRole('link', { name: 'Leave' }))
  await waitFor(() => expect(router.state.location.pathname).toBe('/accounts'))
  expect(screen.queryByRole('dialog')).toBeNull()
  act(() => { void router.navigate({ to: '/settings/rules/new' }) })
  fireEvent.change(await screen.findByLabelText('Name der Regel'), { target: { value: 'New rule' } })
  fireEvent.click(screen.getByRole('link', { name: 'Leave' }))
  expect(await screen.findByRole('dialog')).toBeTruthy()
  expect(router.state.location.pathname).toBe('/settings/rules/new')
})

test('switching off only "Regel aktiv" in an empty create form is a draft the leave dialog protects', async () => {
  const { create } = deletedRuleSetup({ detail: { code: 'rule_not_found' } })
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const router = renderRules(client, '/settings/rules/new')
  const active = async () => screen.findByRole('switch', { name: 'Regel aktiv' })
  expect((await active()).getAttribute('aria-checked')).toBe('true')
  fireEvent.click(await active())
  expect((await active()).getAttribute('aria-checked')).toBe('false')
  fireEvent.click(screen.getByRole('link', { name: 'Leave' }))
  fireEvent.click(within(await screen.findByRole('dialog')).getByRole('button', { name: 'Weiter bearbeiten' }))
  expect((await active()).getAttribute('aria-checked')).toBe('false')
  fireEvent.click(screen.getByRole('button', { name: 'Abbrechen' }))
  await waitFor(() => expect(router.state.location.pathname).toBe('/settings/rules'))
  expect(create).not.toHaveBeenCalled()
})

test('negative case: switching "Regel aktiv" off and on again leaves the create form clean', async () => {
  deletedRuleSetup({ detail: { code: 'rule_not_found' } })
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const router = renderRules(client, '/settings/rules/new')
  const active = await screen.findByRole('switch', { name: 'Regel aktiv' })
  fireEvent.click(active)
  fireEvent.click(active)
  expect(active.getAttribute('aria-checked')).toBe('true')
  fireEvent.click(screen.getByRole('link', { name: 'Leave' }))
  await waitFor(() => expect(router.state.location.pathname).toBe('/accounts'))
  expect(screen.queryByRole('dialog')).toBeNull()
})

test('the focusable editor notice keeps room for its focus ring when scrolled into view', async () => {
  const css = await Bun.file(new URL('../prompts/prompts.css', import.meta.url)).text()
  // The global ring is a 2 px outline with a 2 px offset; the scroll margin must cover those 4 px.
  expect(css).toMatch(/\.le-filing-notice\s*\{[^}]*scroll-margin-block:\s*var\(--space-2\)/u)
})

test('label group describes its hint and keeps the label prefix with a long name', async () => {
  const longName = 'SyntheticLongLabel'.repeat(4)
  api.setConfig({ baseUrl: window.location.origin })
  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const req = input instanceof Request ? input : new Request(input, init)
    const path = new URL(req.url).pathname
    if (path.endsWith('/folders')) return Response.json([{ id: 'label', name: longName, kind: 'label' }])
    if (path.endsWith('/accounts')) return Response.json([])
    return Response.json([{ id: 'rule', name: 'Active', is_active: true, label_ids: ['label'], version: 1 }])
  }) as typeof fetch
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  renderRules(client)
  const row = (await screen.findByRole('link', { name: 'Active' })).closest('.le-rule-row') as HTMLElement
  await waitFor(() => expect(row.textContent).toContain(`Label:\u00a0${longName}`))
  await openRule()
  expect(await screen.findByRole('checkbox', { name: longName })).toBeTruthy()
  const group = screen.getByRole('group', { name: 'Labels' })
  const hint = screen.getByText('Du kannst mehrere Labels wählen.')
  expect(group.getAttribute('aria-describedby')).toBe(hint.id)
})

test('paused rules omit empty actions and editing explains the save requirement', async () => {
  api.setConfig({ baseUrl: window.location.origin })
  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const req = input instanceof Request ? input : new Request(input, init)
    const path = new URL(req.url).pathname
    if (path.endsWith('/folders') || path.endsWith('/accounts')) return Response.json([])
    return Response.json([{ id: 'rule', name: 'Paused', is_active: false, label_ids: [], version: 1 }])
  }) as typeof fetch
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  renderRules(client)
  const row = (await screen.findByRole('link', { name: 'Paused' })).closest('.le-rule-row') as HTMLElement
  expect(within(row).queryByText(/^Aktionen:/u)).toBeNull()
  await openRule()
  const hint = screen.getByText('Wähle mindestens eine Aktion, um die Regel zu speichern.')
  expect(screen.getByRole('button', { name: 'Speichern' }).getAttribute('aria-describedby')).toBe(hint.id)
})

test('rule label and summary styles allow long words and leave focus-ring space', async () => {
  const css = await Bun.file(new URL('../styles/ds.css', import.meta.url)).text()
  const settingsCss = await Bun.file(new URL('../prompts/prompts.css', import.meta.url)).text()
  expect(css).toMatch(/\.le-rule-labels label\s*\{[^}]*gap:\s*var\(--space-2\)[^}]*min-width:\s*0/u)
  expect(css).toMatch(/\.le-rule-labels label span\s*\{[^}]*overflow-wrap:\s*anywhere/u)
  expect(settingsCss).toMatch(/\.le-filing-summary\s*\{[^}]*min-width:\s*0/u)
})


test('English rule editing uses the save hint and describes the label group', async () => {
  api.setConfig({ baseUrl: window.location.origin })
  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const req = input instanceof Request ? input : new Request(input, init)
    const path = new URL(req.url).pathname
    if (path.endsWith('/folders') || path.endsWith('/accounts')) return Response.json([])
    return Response.json([{ id: 'rule', name: 'Paused', is_active: false, label_ids: [], version: 1 }])
  }) as typeof fetch
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  renderRules(client, '/settings/rules', 'en')
  expect(await screen.findByRole('link', { name: 'Add rule' })).toBeTruthy()
  fireEvent.click(await screen.findByRole('button', { name: 'More actions for Paused' }))
  const apply = await screen.findByRole('menuitem', { name: /^Apply to existing emails/u })
  expect(apply.getAttribute('aria-disabled')).toBe('true')
  expect(apply.textContent).toContain('The rule is paused. Activate it to continue.')
  fireEvent.keyDown(apply, { key: 'Escape' })
  await openRule('Save')
  expect(screen.getByRole('heading', { name: 'Edit rule' })).toBeTruthy()
  const group = screen.getByRole('group', { name: 'Labels' })
  expect(group.getAttribute('aria-describedby')).toBe(screen.getByText('You can choose more than one label.').id)
  expect(screen.getByText('Choose at least one action to save the rule.')).toBeTruthy()
  expect(screen.queryByText('Actions:')).toBeNull()
})


test('an archive-only rule can be created and the moving switches exclude each other', async () => {
  const create = spyOn(sdk, 'mailRuleCreate').mockResolvedValue({ data: { id: 'rule', name: 'Archiv' } } as never)
  api.setConfig({ baseUrl: window.location.origin })
  globalThis.fetch = (async () => Response.json([])) as unknown as typeof fetch
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  renderRules(client, '/settings/rules/new')
  fireEvent.change(await screen.findByLabelText('Name der Regel'), { target: { value: 'Archiv' } })
  fireEvent.change(screen.getByLabelText('Absenderdomain'), { target: { value: 'example.org' } })
  const save = screen.getByRole('button', { name: 'Regel anlegen' }) as HTMLButtonElement
  expect(save.disabled).toBe(true)
  expect(screen.getByText('Wähle mindestens eine Aktion, um die Regel anzulegen.')).toBeTruthy()
  const archive = screen.getByRole('switch', { name: 'Beim Anbieter archivieren' })
  const trash = screen.getByRole('switch', { name: 'Beim Anbieter in den Papierkorb' })
  const flag = screen.getByRole('switch', { name: 'Beim Anbieter markieren' })
  fireEvent.click(archive)
  expect(archive.getAttribute('aria-checked')).toBe('true')
  // Archive alone is one action of any kind, so the rule can be saved.
  expect(save.disabled).toBe(false)
  fireEvent.click(trash)
  expect(trash.getAttribute('aria-checked')).toBe('true')
  expect(archive.getAttribute('aria-checked')).toBe('false')
  fireEvent.click(archive)
  expect(archive.getAttribute('aria-checked')).toBe('true')
  expect(trash.getAttribute('aria-checked')).toBe('false')
  fireEvent.click(flag)
  expect(flag.getAttribute('aria-checked')).toBe('true')
  fireEvent.click(save)
  await waitFor(() => expect(create).toHaveBeenCalledTimes(1))
  expect(create.mock.calls[0]?.[0]?.body).toMatchObject({ name: 'Archiv', sender_domain: ['example.org'], archive: true, trash: false, flag: true, provider_folder: null, provider_label_id: null })
  // A new rule without an app destination leaves those fields out; the API defaults them to none.
  expect(create.mock.calls[0]?.[0]?.body?.folder_id ?? null).toBeNull()
  expect(create.mock.calls[0]?.[0]?.body?.label_ids ?? []).toEqual([])
})


test('provider destinations bind the rule to one account and follow its provider', async () => {
  const create = spyOn(sdk, 'mailRuleCreate').mockResolvedValue({ data: { id: 'rule', name: 'Regel' } } as never)
  const capabilities = (over: Record<string, boolean>) => ({ archive: true, create_destination: true, flag: true, label: false, mark_read: true, mark_unread: true, move: false, restore: true, ...over })
  api.setConfig({ baseUrl: window.location.origin })
  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const req = input instanceof Request ? input : new Request(input, init)
    const path = new URL(req.url).pathname
    if (path.endsWith('/provider-folders')) return Response.json([{ key: 'PROVIDER:proj-1', name: 'Projects' }])
    if (path.endsWith('/provider-labels')) return Response.json([{ id: 'Label_1', name: 'Work' }])
    if (path.endsWith('/accounts')) return Response.json([
      { id: 'ms', display_name: 'Outlook', email_address: 'ms@example.org', provider: 'microsoft', auth_type: 'oauth2', action_capabilities: capabilities({ move: true }) },
      { id: 'gm', display_name: 'Gmail', email_address: 'gm@example.org', provider: 'google', auth_type: 'oauth2', action_capabilities: capabilities({ label: true }) },
    ])
    return Response.json([])
  }) as typeof fetch
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  renderRules(client, '/settings/rules/new')
  fireEvent.change(await screen.findByLabelText('Name der Regel'), { target: { value: 'Regel' } })
  fireEvent.change(screen.getByLabelText('Absenderdomain'), { target: { value: 'example.org' } })
  // No account selected: no provider destination picker at all.
  expect(screen.queryByRole('button', { name: 'Ordner beim Anbieter: Keine Auswahl' })).toBeNull()
  expect(screen.queryByRole('button', { name: 'Gmail-Label: Keine Auswahl' })).toBeNull()
  fireEvent.click(screen.getByRole('button', { name: 'Konto: Alle Konten' }))
  fireEvent.click(await screen.findByRole('menuitemradio', { name: 'Outlook' }))
  // An Outlook account offers its named provider folders, not a Gmail label.
  const folderPicker = await screen.findByRole('button', { name: 'Ordner beim Anbieter: Keine Auswahl' })
  expect(screen.queryByRole('button', { name: 'Gmail-Label: Keine Auswahl' })).toBeNull()
  fireEvent.click(folderPicker)
  fireEvent.click(await screen.findByRole('menuitemradio', { name: 'Projects' }))
  expect(await screen.findByRole('button', { name: 'Ordner beim Anbieter: Projects' })).toBeTruthy()
  // Choosing a moving switch clears the named folder destination.
  fireEvent.click(screen.getByRole('switch', { name: 'Beim Anbieter archivieren' }))
  expect(await screen.findByRole('button', { name: 'Ordner beim Anbieter: Keine Auswahl' })).toBeTruthy()
  fireEvent.click(screen.getByRole('button', { name: 'Ordner beim Anbieter: Keine Auswahl' }))
  fireEvent.click(await screen.findByRole('menuitemradio', { name: 'Projects' }))
  expect(await screen.findByRole('button', { name: 'Ordner beim Anbieter: Projects' })).toBeTruthy()
  // Switching the account clears the destination and offers the Gmail label picker instead.
  fireEvent.click(screen.getByRole('button', { name: 'Konto: Outlook' }))
  fireEvent.click(await screen.findByRole('menuitemradio', { name: 'Gmail' }))
  expect(screen.queryByRole('button', { name: 'Ordner beim Anbieter: Keine Auswahl' })).toBeNull()
  fireEvent.click(await screen.findByRole('button', { name: 'Gmail-Label: Keine Auswahl' }))
  fireEvent.click(await screen.findByRole('menuitemradio', { name: 'Work' }))
  expect(await screen.findByRole('button', { name: 'Gmail-Label: Work' })).toBeTruthy()
  fireEvent.click(screen.getByRole('button', { name: 'Regel anlegen' }))
  await waitFor(() => expect(create).toHaveBeenCalledTimes(1))
  expect(create.mock.calls[0]?.[0]?.body).toMatchObject({ account_id: 'gm', provider_folder: null, provider_folder_name: '', provider_label_id: 'Label_1', provider_label_name: 'Work', archive: false })
})

test.each([
  ['de', 'Absenderadresse', 'Das gilt auch für Ausnahmen.'],
  ['en', 'Sender address', 'This also applies to exceptions.'],
] as const)('the %s rule editor explains sender placeholders', async (locale, senderLabel, exceptionHint) => {
  api.setConfig({ baseUrl: window.location.origin })
  globalThis.fetch = (async () => Response.json([])) as unknown as typeof fetch
  renderRules(new QueryClient(), '/settings/rules/new', locale === 'en' ? locale : undefined)
  await screen.findByLabelText(senderLabel)
  const hint = screen.getByText(text => text.includes('*@example.org') && text.includes('*.example.org'))
  expect(hint.textContent).toContain(exceptionHint)
})

test('exceptions alone cannot be saved and preview uses the same values as creation', async () => {
  const preview = spyOn(sdk, 'mailRulesPreview').mockResolvedValue({ data: { matched: 1, already_filed: 0 } } as never)
  const create = spyOn(sdk, 'mailRuleCreate').mockResolvedValue({ data: { id: 'rule' } } as never)
  api.setConfig({ baseUrl: window.location.origin })
  globalThis.fetch = (async () => Response.json([])) as unknown as typeof fetch
  renderRules(new QueryClient(), '/settings/rules/new')
  fireEvent.change(await screen.findByLabelText('Name der Regel'), { target: { value: 'Shops' } })
  fireEvent.click(screen.getByRole('switch', { name: 'Beim Anbieter markieren' }))
  fireEvent.change(screen.getByLabelText('Ausnahme – Betreff enthält'), { target: { value: 'Order, invoice\n\nReceipt' } })
  const save = screen.getByRole('button', { name: 'Regel anlegen' }) as HTMLButtonElement
  const show = screen.getByRole('button', { name: 'Vorschau' }) as HTMLButtonElement
  expect(save.disabled).toBe(true)
  expect(show.disabled).toBe(true)
  fireEvent.submit(save.closest('form')!)
  expect(create).not.toHaveBeenCalled()
  fireEvent.click(screen.getByRole('switch', { name: 'Nur Newsletter' }))
  expect(save.disabled).toBe(false)
  fireEvent.change(screen.getByLabelText('Absenderadresse'), { target: { value: '*@example.org\ntwo@example.org\n' } })
  fireEvent.change(screen.getByLabelText('Ausnahme – Absenderdomain'), { target: { value: '*.example.org' } })
  fireEvent.click(show)
  await waitFor(() => expect(preview).toHaveBeenCalledTimes(1))
  const body = preview.mock.calls[0]?.[0]?.body
  expect(body).toMatchObject({ newsletter: true, sender_address: ['*@example.org', 'two@example.org'],
    except_sender_domain: ['*.example.org'], except_subject_contains: ['Order, invoice', 'Receipt'] })
  fireEvent.click(save)
  await waitFor(() => expect(create).toHaveBeenCalledTimes(1))
  expect(create.mock.calls[0]?.[0]?.body).toEqual(body)
})

test('saved conditions are visible in the list and survive editing a different exception', async () => {
  const rule = { id: 'rule', name: 'Shops', version: 3, newsletter: true, flag: true,
    sender_domain: ['example.org', 'example.net'], except_recipient: ['work@example.org'], except_sender_domain: ['other.example'] }
  spyOn(sdk, 'mailRulesList').mockResolvedValue({ data: [rule] } as never)
  const update = spyOn(sdk, 'mailRuleUpdate').mockResolvedValue({ data: rule } as never)
  api.setConfig({ baseUrl: window.location.origin })
  globalThis.fetch = (async () => Response.json([])) as unknown as typeof fetch
  renderRules(new QueryClient())
  expect(await screen.findByText(/example.org oder example.net · Nur Newsletter/)).toBeTruthy()
  expect(screen.getByText(/Ausnahmen: .*work@example.org/)).toBeTruthy()
  await openRule()
  expect((screen.getByLabelText('Absenderdomain') as HTMLTextAreaElement).value).toBe('example.org\nexample.net')
  fireEvent.change(screen.getByLabelText('Ausnahme – Empfängeradresse'), { target: { value: '' } })
  fireEvent.click(screen.getByRole('button', { name: 'Speichern' }))
  await waitFor(() => expect(update).toHaveBeenCalledTimes(1))
  expect(update.mock.calls[0]?.[0]?.body).toMatchObject({ newsletter: true, expected_version: 3,
    sender_domain: rule.sender_domain, except_recipient: [], except_sender_domain: rule.except_sender_domain })
})
