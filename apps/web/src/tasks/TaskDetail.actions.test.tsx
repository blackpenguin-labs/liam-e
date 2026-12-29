// i18n-exempt: synthetic API data and paths.
import { afterEach, expect, test } from 'bun:test'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { createMemoryHistory, createRootRoute, createRoute, createRouter, Outlet, RouterProvider } from '@tanstack/react-router'
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { client as api } from '../api/generated/client.gen'
import { TaskDetail } from './TaskDetail'

const originalFetch = globalThis.fetch, originalConfig = api.getConfig()
afterEach(() => { cleanup(); globalThis.fetch = originalFetch; api.setConfig(originalConfig) })

function setup({ skipConflict = false, noteConflict = false, description = '' } = {}) {
  api.setConfig({ baseUrl: 'https://api.example.test' })
  const calls: { method: string; path: string; body?: unknown }[] = []
  let series = { id: 'series', title: 'Aufgabe', description, source_message_id: null, source_account_id: null, version: 7, archived: false, complete: true, schedule: { id: 'rev', version: 1, start_local: '2027-01-01', timezone: 'UTC', rrule: null } }
  let occurrence = { id: 'occ', series_id: 'series', revision_id: 'rev', occurrence_key: '2027-01-01', due_local: '2027-01-01', due_at: null, status: 'open', version: 4 }
  let deleted = false
  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const req = input instanceof Request ? input : new Request(input, init), url = new URL(req.url)
    const body = req.method === 'GET' ? undefined : await req.clone().json()
    calls.push({ method: req.method, path: url.pathname, body })
    if (url.pathname.endsWith('/reconcile')) return Response.json({ revision_id: 'rev', cursor: 'cursor', target: '2027-01-01T00:00:00Z', complete: true })
    if (req.method === 'POST' && url.pathname.endsWith('/skip')) {
      if (skipConflict) { occurrence = { ...occurrence, version: 5, status: 'completed' }; return Response.json({ detail: { code: 'task_version_conflict' } }, { status: 409 }) }
      occurrence = { ...occurrence, version: 5, status: 'skipped' }; return Response.json(occurrence)
    }
    if (req.method === 'POST' && url.pathname.endsWith('/reopen')) { occurrence = { ...occurrence, version: 6, status: 'open' }; return Response.json(occurrence) }
    if (req.method === 'POST' && url.pathname.endsWith('/archive')) { series = { ...series, archived: true, version: 8 }; return Response.json(series) }
    if (req.method === 'PATCH' && url.pathname.endsWith('/note')) {
      if (noteConflict && series.version === 7) series = { ...series, description: 'Anderswo gespeichert', version: 8 }
      if (body.expected_version !== series.version) return Response.json({ detail: { code: 'task_version_conflict' } }, { status: 409 })
      series = { ...series, description: body.description, version: series.version + 1 }
      return new Response(null, { status: 204 })
    }
    if (req.method === 'DELETE') { deleted = true; return new Response(null, { status: 204 }) }
    if (deleted) return Response.json({ detail: { code: 'task_not_found' } }, { status: 404 })
    const status = url.searchParams.get('status')
    return Response.json({ window: { due_from: '2027-01-01', due_to: '2027-12-31' }, series, occurrences: { items: [occurrence].filter(item => !status || item.status === status), next_cursor: null } })
  }) as typeof fetch
  const query = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const root = createRootRoute({ component: () => <QueryClientProvider client={query}><Outlet /></QueryClientProvider> })
  const tasks = createRoute({ getParentRoute: () => root, path: '/tasks', component: () => <Outlet /> })
  const index = createRoute({ getParentRoute: () => tasks, path: '/', component: () => <p>Aufgabenliste</p> })
  const detail = createRoute({ getParentRoute: () => tasks, path: '$taskId', component: () => <TaskDetail id="series" /> })
  const router = createRouter({ routeTree: root.addChildren([tasks.addChildren([index, detail])]), history: createMemoryHistory({ initialEntries: ['/tasks/series'] }) })
  render(<RouterProvider router={router} />)
  return { calls, router }
}

test('skip and reopen use the current occurrence version and refresh the display', async () => {
  const { calls } = setup()
  fireEvent.click(await screen.findByRole('button', { name: 'Überspringen' }))
  await screen.findByText(/Übersprungen/)
  expect(calls.find(call => call.path.endsWith('/occurrences/occ/skip'))).toMatchObject({ method: 'POST', body: { version: 4 } })
  fireEvent.click(screen.getByRole('button', { name: 'Wieder öffnen' }))
  await screen.findByRole('button', { name: 'Überspringen' })
  expect(calls.find(call => call.path.endsWith('/occurrences/occ/reopen'))).toMatchObject({ method: 'POST', body: { version: 5 } })
  expect(screen.queryByText(/Übersprungen/)).toBeNull()
})

test('archive sits in „Weitere Aktionen“, sends the series version and displays the archived status', async () => {
  const { calls } = setup()
  expect(screen.queryByRole('button', { name: 'Archivieren' })).toBeNull()
  fireEvent.click(await screen.findByRole('button', { name: 'Weitere Aktionen' }))
  fireEvent.click(await screen.findByRole('menuitem', { name: 'Archivieren' }))
  await screen.findByText('Archiviert')
  expect(calls.find(call => call.path.endsWith('/tasks/series/archive'))).toMatchObject({ method: 'POST', body: { expected_version: 7 } })
  fireEvent.click(screen.getByRole('button', { name: 'Weitere Aktionen' }))
  expect(screen.queryByRole('menuitem', { name: 'Archivieren' })).toBeNull()
  expect(screen.getByRole('menuitem', { name: 'Endgültig löschen' })).toBeTruthy()
})

test('confirmed deletion sends the version and history confirmation, then navigates', async () => {
  const { calls, router } = setup()
  fireEvent.click(await screen.findByRole('button', { name: 'Weitere Aktionen' }))
  fireEvent.click(await screen.findByRole('menuitem', { name: 'Endgültig löschen' }))
  expect(calls.some(call => call.method === 'DELETE')).toBe(false)
  fireEvent.click(within(screen.getByRole('dialog')).getByRole('button', { name: 'Endgültig löschen' }))
  await screen.findByText('Aufgabenliste')
  expect(router.state.location.pathname).toBe('/tasks')
  expect(calls.find(call => call.method === 'DELETE')).toMatchObject({ path: '/api/v1/tasks/series', body: { expected_version: 7, confirm_history_loss: true } })
})

test('skip conflict keeps the detail open and reloads the current occurrence on request', async () => {
  const { calls, router } = setup({ skipConflict: true })
  fireEvent.click(await screen.findByRole('button', { name: 'Überspringen' }))
  await screen.findByText('Die Aufgabe wurde inzwischen geändert. Prüfe den aktuellen Stand.')
  expect(router.state.location.pathname).toBe('/tasks/series')
  expect(calls.find(call => call.path.endsWith('/occurrences/occ/skip'))?.body).toEqual({ version: 4 })
  const reads = calls.filter(call => call.method === 'GET').length
  fireEvent.click(screen.getByRole('button', { name: 'Aktuellen Stand laden' }))
  await screen.findByText(/Erledigt/)
  await waitFor(() => expect(calls.filter(call => call.method === 'GET').length).toBeGreaterThan(reads))
  expect(screen.queryByText('Die Aufgabe wurde inzwischen geändert. Prüfe den aktuellen Stand.')).toBeNull()
})

function saveNote(text: string) {
  fireEvent.change(screen.getByRole('textbox', { name: 'Notiz' }), { target: { value: text } })
  fireEvent.click(screen.getByRole('button', { name: 'Notiz speichern' }))
}

test('a task without a note offers to add one and shows the saved value', async () => {
  const { calls } = setup()
  fireEvent.click(await screen.findByRole('button', { name: 'Notiz schreiben' }))
  expect(screen.getByRole('textbox', { name: 'Notiz' }).getAttribute('maxlength')).toBe('10000')
  saveNote('Unterlagen mitbringen')
  await screen.findByText('Unterlagen mitbringen')
  expect(calls.find(call => call.method === 'PATCH')).toMatchObject({
    path: '/api/v1/tasks/series/note', body: { expected_version: 7, description: 'Unterlagen mitbringen' },
  })
})

test('an existing note can be edited and cleared using the refreshed version', async () => {
  const { calls } = setup({ description: 'Erste Notiz' })
  fireEvent.click(await screen.findByRole('button', { name: 'Notiz bearbeiten' }))
  expect((screen.getByRole('textbox', { name: 'Notiz' }) as HTMLTextAreaElement).value).toBe('Erste Notiz')
  saveNote('Zweite Notiz')
  await screen.findByText('Zweite Notiz')
  fireEvent.click(screen.getByRole('button', { name: 'Notiz bearbeiten' }))
  saveNote('')
  await screen.findByRole('button', { name: 'Notiz schreiben' })
  expect(calls.filter(call => call.method === 'PATCH').map(call => call.body)).toEqual([
    { expected_version: 7, description: 'Zweite Notiz' },
    { expected_version: 8, description: '' },
  ])
})

test('a note conflict retains the draft and requires review before saving again', async () => {
  const { calls } = setup({ description: 'Erste Notiz', noteConflict: true })
  fireEvent.click(await screen.findByRole('button', { name: 'Notiz bearbeiten' }))
  saveNote('Mein Entwurf')
  await screen.findByText('Die Aufgabe wurde inzwischen geändert. Prüfe den aktuellen Stand.')
  const editor = screen.getByRole('textbox', { name: 'Notiz' }) as HTMLTextAreaElement
  const save = screen.getByRole('button', { name: 'Notiz speichern' }) as HTMLButtonElement
  expect(editor.value).toBe('Mein Entwurf')
  expect(save.disabled).toBe(true)
  fireEvent.click(screen.getByRole('button', { name: 'Aktuellen Stand laden' }))
  await screen.findByText('Anderswo gespeichert')
  expect(editor.value).toBe('Mein Entwurf')
  expect(calls.filter(call => call.method === 'PATCH')).toHaveLength(1)
  fireEvent.click(save)
  await screen.findByText('Mein Entwurf')
  expect(calls.filter(call => call.method === 'PATCH').at(-1)?.body).toEqual({ expected_version: 8, description: 'Mein Entwurf' })
})
