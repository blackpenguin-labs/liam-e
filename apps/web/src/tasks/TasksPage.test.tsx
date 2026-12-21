// i18n-exempt: synthetic API data and paths.
import { afterEach, expect, setSystemTime, test } from 'bun:test'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { createMemoryHistory, createRootRoute, createRoute, createRouter, Outlet, RouterProvider } from '@tanstack/react-router'
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { client as api } from '../api/generated/client.gen'
import { GoogleTasksSettings } from '../settings/GoogleTasksSettings'
import { TasksPage } from './TasksPage'
import { Route as TasksRoute } from '../routes/_app/tasks'
import { TaskDetail } from './TaskDetail'
import { de } from '../i18n/de'
import { formatTaskDue } from './format'
import { taskWindow } from './window'

const oldFetch = globalThis.fetch, oldConfig = api.getConfig()
const accountId = '1d0bfa17-2fa4-4e13-92ec-38426a2820ab'
const today = new Date().toISOString().slice(0, 10)
const schedule = { id: 'rev', version: 1, start_local: today, timezone: 'UTC', rrule: null, end_key: null, reconcile_target: null, reconcile_cursor: null }
const active = { id: 'active', title: 'Offene Aufgabe', description: '', source_account_id: null, source_message_id: null, version: 1, archived: false, schedule, complete: true }
const archived = { ...active, id: 'archived', title: 'Archiviert und fällig', archived: true }
const occurrence = { id: 'occ', series_id: 'archived', revision_id: 'rev', occurrence_key: today, due_local: today, due_at: null, status: 'open', version: 1 }
const windowData = { due_from: today, due_to: today }
let requests: { path: string; search: string; method: string; body?: unknown }[] = []
function setup(detail = false, activeDetail = false, incomplete = false, path = '/tasks', reconcile?: (request: Request) => Promise<Response>, google?: (request: Request) => Response, createTask?: () => Response) {
  api.setConfig({ baseUrl: 'https://api.example.test' })
  requests = []
  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const req = input instanceof Request ? input : new Request(input, init), url = new URL(req.url)
    requests.push({ path: url.pathname, search: url.search, method: req.method, body: ['POST', 'PATCH', 'DELETE'].includes(req.method) ? await req.clone().json() : undefined })
    if (url.pathname.includes('/google-tasks')) return google?.(req) ?? Response.json({}, { status: 403 })
    if (createTask && req.method === 'POST') {
      if (url.pathname === '/api/v1/tasks/preview') return Response.json({ occurrences: [today], exceptions: [], complete: true })
      if (url.pathname === '/api/v1/tasks') return createTask()
    }
    if (url.pathname.endsWith('/reconcile')) return reconcile ? reconcile(req) : Response.json({ revision_id: 'rev', cursor: 'cursor', target: '2027-01-01T00:00:00Z', complete: true })
    if (url.pathname.endsWith('/complete') || req.method === 'PATCH' || req.method === 'DELETE') return Response.json({ detail: { code: 'task_version_conflict' } }, { status: 409 })
    if (url.pathname.endsWith('/accounts')) return Response.json([{ id: accountId, email_address: 'mail@example.org' }])
    if (url.pathname.endsWith('/occurrences')) {
      const status = url.searchParams.get('status')
      if (status === 'completed') return Response.json({ items: [{ ...occurrence, id: 'completed', series_id: 'active', status: 'completed', due_local: `${today}T12:00:00` }], next_cursor: null })
      if (status === 'skipped') return Response.json({ items: [{ ...occurrence, id: 'skipped', status: 'skipped', due_local: `${today}T09:00:00` }], next_cursor: null })
      return Response.json({ items: [occurrence], next_cursor: null })
    }
    if (url.pathname.endsWith('/tasks/archived')) return Response.json({ window: windowData, series: { ...(activeDetail ? { ...active, id: 'archived' } : archived), complete: !incomplete }, occurrences: { items: [occurrence], next_cursor: null } })
    return Response.json({ window: windowData, items: url.searchParams.get('status') === 'archived' ? [{ ...archived, complete: !incomplete }] : [{ ...active, complete: !incomplete }, archived], next_cursor: null })
  }) as typeof fetch
  const query = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: google ? 60_000 : 0 }, mutations: { retry: false } } })
  const root = createRootRoute({ component: () => <QueryClientProvider client={query}><Outlet /></QueryClientProvider> })
  const tasks = createRoute({ getParentRoute: () => root, path: '/tasks', validateSearch: TasksRoute.options.validateSearch, component: () => detail ? <TaskDetail id="archived" /> : <TasksPage /> })
  const other = createRoute({ getParentRoute: () => root, path: '/accounts', component: () => <p>Other page</p> })
  const settings = createRoute({ getParentRoute: () => root, path: '/settings/tasks', component: () => <GoogleTasksSettings /> })
  const router = createRouter({ routeTree: root.addChildren([tasks, other, settings]), history: createMemoryHistory({ initialEntries: [path] }) })
  const view = render(<RouterProvider router={router} />)
  return { router, view, query }
}
afterEach(() => { cleanup(); globalThis.fetch = oldFetch; api.setConfig(oldConfig) })

test('task links reach the touch target size on coarse pointers', async () => {
  const css = await Bun.file(new URL('./tasks.css', import.meta.url)).text()
  const coarse = css.slice(css.indexOf('@media (pointer: coarse) {'))
  const rule = coarse.match(/\.le-tasks \.le-link \{([^{}]+)\}/u)
  expect(rule).toBeTruthy()
  for (const part of ['display: inline-flex', 'align-items: center', 'min-height: var(--control-height-lg)']) expect(rule?.[1]).toContain(part)
})

test('task links navigate through the router and preserve filters on return', async () => {
  setup(); cleanup()
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const root = createRootRoute({ component: () => <QueryClientProvider client={client}><Outlet /></QueryClientProvider> })
  const tasks = createRoute({ getParentRoute: () => root, path: '/tasks', validateSearch: TasksRoute.options.validateSearch, component: () => <Outlet /> })
  const index = createRoute({ getParentRoute: () => tasks, path: '/', component: TasksPage })
  const detail = createRoute({ getParentRoute: () => tasks, path: '$taskId', component: () => <TaskDetail id="archived" /> })
  const router = createRouter({ routeTree: root.addChildren([tasks.addChildren([index, detail])]), history: createMemoryHistory({ initialEntries: ['/tasks?source=unlinked'] }) })
  render(<RouterProvider router={router} />)
  fireEvent.click(await screen.findByRole('link', { name: 'Archiviert und fällig' }))
  await waitFor(() => expect(router.state.location.pathname).toBe('/tasks/archived'))
  await screen.findByRole('heading', { name: 'Archiviert und fällig' })
  const back = screen.getByRole('link', { name: 'Zurück zu Aufgaben' })
  expect(back.getAttribute('href')).toContain('/tasks?source=unlinked')
  fireEvent.click(back)
  await waitFor(() => expect(router.state.location.pathname).toBe('/tasks'))
  expect(router.state.location.search).toMatchObject({ source: 'unlinked' })
  expect(await screen.findByRole('heading', { name: 'Aufgaben' })).toBeTruthy()
})

test('open list includes due instances of archived series and sends independent source filter', async () => {
  const { router } = setup()
  expect(await screen.findByRole('link', { name: 'Archiviert und fällig' })).toBeTruthy()
  fireEvent.click(screen.getByRole('button', { name: 'Quelle' }))
  fireEvent.click(screen.getByRole('menuitemradio', { name: 'Ohne Mailbezug' }))
  await waitFor(() => expect(requests.some(request => request.path.endsWith('/tasks') && request.search.includes('source=unlinked'))).toBe(true))
  expect(router.state.location.searchStr).toContain('source=unlinked')
})

test('filters survive navigating away and back, and defaults are omitted', async () => {
  const { router } = setup()
  fireEvent.click(await screen.findByRole('button', { name: 'Erledigt' }))
  fireEvent.click(screen.getByRole('button', { name: 'Quelle' }))
  fireEvent.click(screen.getByRole('menuitemradio', { name: 'Ohne Mailbezug' }))
  await waitFor(() => expect(router.state.location.search).toMatchObject({ status: 'completed', source: 'unlinked' }))
  await act(async () => { await router.navigate({ to: '/accounts' }) })
  expect(screen.getByText('Other page')).toBeTruthy()
  await act(async () => { router.history.back() })
  await waitFor(() => expect(screen.getByRole('button', { name: 'Erledigt' }).getAttribute('aria-pressed')).toBe('true'))
  expect(screen.getByRole('button', { name: 'Quelle' }).textContent).toContain('Ohne Mailbezug')
  fireEvent.click(screen.getByRole('button', { name: 'Offen' }))
  fireEvent.click(screen.getByRole('button', { name: 'Quelle' }))
  fireEvent.click(screen.getByRole('menuitemradio', { name: 'Alle Aufgaben' }))
  await waitFor(() => expect(router.state.location.searchStr).toBe(''))
})

test.each(['/tasks?status=invalid&source=invalid', '/tasks?source=account', '/tasks?source=account&source_account_id=invalid'])('invalid search filters fall back to defaults: %s', async path => {
  setup(false, false, false, path)
  expect((await screen.findByRole('button', { name: 'Offen' })).getAttribute('aria-pressed')).toBe('true')
  expect(screen.getByRole('button', { name: 'Quelle' }).textContent).toContain('Alle Aufgaben')
  await waitFor(() => expect(requests.some(request => request.path.endsWith('/tasks') && request.search.includes('source=all'))).toBe(true))
})

test('account selection stores a valid account id and applies the account filter', async () => {
  const { router } = setup()
  fireEvent.click(await screen.findByRole('button', { name: 'Quelle' }))
  fireEvent.click(await screen.findByRole('menuitemradio', { name: 'mail@example.org' }))
  await waitFor(() => expect(router.state.location.search).toMatchObject({ source: 'account', source_account_id: accountId }))
  await waitFor(() => expect(requests.some(request => request.path.endsWith('/tasks') && request.search.includes(`source_account_id=${accountId}`))).toBe(true))
})

test('completed view merges skipped and completed occurrences in due order', async () => {
  setup()
  fireEvent.click(await screen.findByRole('button', { name: 'Erledigt' }))
  const skipped = (await screen.findByRole('link', { name: 'Archiviert und fällig' })).closest('li')!
  const completed = (await screen.findByRole('link', { name: 'Offene Aufgabe' })).closest('li')!
  expect(skipped.textContent).toContain('Übersprungen')
  expect(completed.textContent).not.toContain('Übersprungen')
  expect(skipped.compareDocumentPosition(completed) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()
  expect(requests.some(request => request.path.endsWith('/occurrences') && request.search.includes('status=completed'))).toBe(true)
  expect(requests.some(request => request.path.endsWith('/occurrences') && request.search.includes('status=skipped'))).toBe(true)
})

test('a finished run keeps the notice while the stored progress is incomplete', async () => {
  setup(false, false, true)
  await waitFor(() => expect(requests.some(request => request.path.endsWith('/reconcile'))).toBe(true))
  // The run answers at once; afterwards only the stored progress can keep the notice.
  await act(async () => { await new Promise(resolve => setTimeout(resolve, 50)) })
  expect(screen.getByText(/^Fälligkeiten werden ergänzt/)).toBeTruthy()
  expect(screen.queryByText(/^Keine offenen Aufgaben/u)).toBeNull()
})

test('an incomplete archived series does not claim that dues are being added', async () => {
  setup(false, false, true, '/tasks?status=archived')
  await screen.findByRole('link', { name: 'Archiviert und fällig' })
  await act(async () => { await new Promise(resolve => setTimeout(resolve, 50)) })
  expect(screen.queryByText(/^Fälligkeiten werden ergänzt/)).toBeNull()
})

test('a stored account filter without a known account shows a neutral label', async () => {
  setup(false, false, false, '/tasks?source=account&source_account_id=2e1cab28-3fb5-4f24-9d3c-49b5a3e2c0f1')
  const chip = await screen.findByRole('button', { name: 'Quelle' })
  await waitFor(() => expect(requests.some(request => request.path.endsWith('/accounts'))).toBe(true))
  expect(chip.textContent).toContain('Gespeichertes Konto')
  expect(chip.textContent).not.toContain('2e1cab28')
})

test('period and incomplete notices keep date-only days in a western time zone', async () => {
  const oldZone = process.env.TZ
  process.env.TZ = 'America/Los_Angeles'
  setSystemTime(new Date('2028-01-30T20:00:00Z'))
  try {
    for (const detail of [false, true]) {
      setup(detail, detail, true, '/tasks', () => new Promise(() => {}))
      const notice = await screen.findByText(/^Fälligkeiten werden ergänzt/)
      expect(notice.textContent).toContain('1.3.2027')
      expect(notice.textContent).not.toMatch(/\d{4}-\d{2}-\d{2}/)
      expect(screen.queryByText(/^Zeitraum/)).toBeNull()
      cleanup()
    }
  } finally {
    setSystemTime()
    if (oldZone === undefined) delete process.env.TZ
    else process.env.TZ = oldZone
  }
})

function delayedLastReconciles() {
  const pending: { resolve: (value: Response) => void; reject: (error: Error) => void }[] = []
  const response = () => Response.json({ revision_id: 'rev', cursor: 'cursor', target: '2027-01-01T00:00:00Z', complete: true })
  const reconcile = async (request: Request) => {
    const body = await request.clone().json() as { advance?: boolean }
    if (!body.advance) return response()
    return await new Promise<Response>((resolve, reject) => pending.push({ resolve, reject }))
  }
  return { pending, response, reconcile }
}

test('aborting the final reconcile request clears the banner', async () => {
  const work = delayedLastReconciles()
  setup(false, false, false, '/tasks', work.reconcile)
  await waitFor(() => expect(work.pending).toHaveLength(1))
  expect(screen.getByText(/^Fälligkeiten werden ergänzt/)).toBeTruthy()
  fireEvent.click(screen.getByRole('button', { name: 'Archiviert' }))
  await waitFor(() => expect(screen.queryByText(/^Fälligkeiten werden ergänzt/)).toBeNull())
  await act(async () => { work.pending[0]!.reject(new Error('aborted')) })
  expect(screen.queryByText(/^Fälligkeiten werden ergänzt/)).toBeNull()
})

test('a replaced run cannot clear the newer banner or reservations', async () => {
  const work = delayedLastReconciles()
  const { query } = setup(false, false, false, '/tasks', work.reconcile)
  await waitFor(() => expect(work.pending).toHaveLength(1))
  fireEvent.click(screen.getByRole('button', { name: 'Quelle' }))
  fireEvent.click(screen.getByRole('menuitemradio', { name: 'Ohne Mailbezug' }))
  await waitFor(() => expect(work.pending).toHaveLength(2))
  await act(async () => { work.pending[0]!.reject(new Error('aborted')) })
  expect(screen.getByText(/^Fälligkeiten werden ergänzt/)).toBeTruthy()
  await act(async () => { work.pending[1]!.resolve(work.response()) })
  await waitFor(() => expect(screen.queryByText(/^Fälligkeiten werden ergänzt/)).toBeNull())
  await waitFor(() => expect(query.isFetching()).toBe(0))
  expect(work.pending).toHaveLength(2)
  expect(requests.filter(request => request.path.endsWith('/reconcile'))).toHaveLength(4)
})

test('normal reconciliation hides the banner when its final request finishes', async () => {
  const work = delayedLastReconciles()
  setup(false, false, false, '/tasks', work.reconcile)
  await waitFor(() => expect(work.pending).toHaveLength(1))
  expect(screen.getByText(/^Fälligkeiten werden ergänzt/)).toBeTruthy()
  await act(async () => { work.pending[0]!.resolve(work.response()) })
  await waitFor(() => expect(screen.queryByText(/^Fälligkeiten werden ergänzt/)).toBeNull())
})

// „Endgültig löschen“ sits in „Weitere Aktionen“; the menu hands the focus back to its trigger.
async function openDelete() {
  const trigger = await screen.findByRole('button', { name: 'Weitere Aktionen' })
  trigger.focus()
  fireEvent.click(trigger)
  fireEvent.click(await screen.findByRole('menuitem', { name: 'Endgültig löschen' }))
  return trigger
}

test('the delete confirmation traps focus and names irreversible history loss', async () => {
  setup(true)
  const trigger = await openDelete()
  const dialog = screen.getByRole('dialog')
  expect(dialog.textContent).toContain('Die Aufgabe und ihr Verlauf werden endgültig gelöscht.')
  expect(dialog.contains(document.activeElement)).toBe(true)
  fireEvent.keyDown(document, { key: 'Escape' })
  expect(screen.queryByRole('dialog')).toBeNull()
  expect(document.activeElement).toBe(trigger)
  expect(screen.queryByRole('button', { name: 'Endgültig löschen' })).toBeNull()
})

test('delete dialog closes on the scrim, but not inside the dialog', async () => {
  setup(true)
  const trigger = await openDelete()
  const dialog = screen.getByRole('dialog')
  const scrim = dialog.parentElement!
  fireEvent.mouseDown(within(dialog).getByText('Die Aufgabe und ihr Verlauf werden endgültig gelöscht.'))
  expect(screen.getByRole('dialog')).toBe(dialog)
  expect(dialog.contains(document.activeElement)).toBe(true)
  fireEvent.mouseDown(scrim)
  expect(screen.queryByRole('dialog')).toBeNull()
  expect(document.activeElement).toBe(trigger)
  expect(requests.some(request => request.method === 'DELETE')).toBe(false)
})

test('editing targets the selected occurrence and sends both versions and scope', async () => {
  setup(true, true)
  fireEvent.click(await screen.findByRole('button', { name: 'Fälligkeit ändern' }))
  fireEvent.click(screen.getByRole('button', { name: 'Änderung gilt für' }))
  fireEvent.click(screen.getByRole('menuitemradio', { name: 'Diese und folgende' }))
  fireEvent.click(screen.getByRole('button', { name: 'Änderung speichern' }))
  await screen.findByText('Die Aufgabe wurde inzwischen geändert. Prüfe den aktuellen Stand.')
  expect(requests.find(request => request.method === 'PATCH')?.body).toMatchObject({ expected_version: 1, expected_occurrence_version: 1, occurrence_id: 'occ', scope: 'this_and_following', start: today, timezone: 'UTC' })
})

test('a version conflict blocks further actions until the current state is explicitly loaded', async () => {
  setup(true)
  fireEvent.click(await screen.findByRole('button', { name: 'Erledigen' }))
  await screen.findByText('Die Aufgabe wurde inzwischen geändert. Prüfe den aktuellen Stand.')
  expect((screen.getByRole('button', { name: 'Überspringen' }) as HTMLButtonElement).disabled).toBe(true)
  expect(requests.find(request => request.path.endsWith('/complete'))?.body).toEqual({ version: 1 })
  fireEvent.click(screen.getByRole('button', { name: 'Aktuellen Stand laden' }))
  await waitFor(() => expect((screen.getByRole('button', { name: 'Überspringen' }) as HTMLButtonElement).disabled).toBe(false))
})

test('the page follows the shared layout: one primary button, status as a segmented control beside the source', async () => {
  setup(false, false, false, '/tasks?status=completed')
  const title = await screen.findByRole('heading', { level: 1, name: 'Aufgaben' })
  expect(title.className).toBe('title')
  const status = screen.getByRole('group', { name: 'Status' })
  expect(status.className).toBe('le-segmented')
  for (const [name, pressed] of [['Offen', 'false'], ['Erledigt', 'true'], ['Archiviert', 'false']] as const) {
    const option = within(status).getByRole('button', { name })
    expect(option.classList.contains('le-chip')).toBe(false)
    expect(option.getAttribute('aria-pressed')).toBe(pressed)
  }
  expect(status.parentElement!.contains(screen.getByRole('button', { name: 'Quelle' }))).toBe(true)
  expect(document.querySelectorAll('.le-btn--primary')).toHaveLength(1)
  expect(screen.getByRole('button', { name: 'Aufgabe anlegen' }).className).toContain('le-btn--primary')
  // The window shifts from the end of the list; no technical „Zeitraum“ line stays.
  const earlier = screen.getByRole('button', { name: 'Frühere anzeigen' }), later = screen.getByRole('button', { name: 'Spätere anzeigen' })
  expect(earlier.parentElement).toBe(later.parentElement)
  expect(earlier.parentElement).toBe(document.querySelector('main')!.lastElementChild as HTMLElement | null)
  expect(screen.queryByText(/^Zeitraum/)).toBeNull()
})

test('the empty text and the period buttons name the covered due dates', async () => {
  setup()
  const answer = globalThis.fetch
  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const path = new URL(input instanceof Request ? input.url : input).pathname
    return path.endsWith('/tasks') || path.endsWith('/occurrences') ? Response.json({ window: windowData, items: [], next_cursor: null }) : answer(input, init)
  }) as typeof fetch
  const range = (page: number) => { const window = taskWindow(new Date(), page); return [formatTaskDue(window.due_from), formatTaskDue(window.due_to)] as const }
  expect(await screen.findByText(de.tasks.empty(...range(0)))).toBeTruthy()
  const earlier = screen.getByRole('button', { name: de.tasks.previousPeriod })
  expect(earlier.parentElement!.textContent).toContain(de.tasks.duePeriod(...range(0)))
  fireEvent.click(earlier)
  expect(await screen.findByText(de.tasks.empty(...range(-1)))).toBeTruthy()
  expect(screen.getByRole('button', { name: de.tasks.nextPeriod }).parentElement!.textContent).toContain(de.tasks.duePeriod(...range(-1)))
})

test('on phones the page heading is for screen readers only and one create action remains', async () => {
  const oldMatchMedia = window.matchMedia
  window.matchMedia = ((query: string) => ({ matches: false, media: query, addEventListener() {}, removeEventListener() {} })) as unknown as typeof window.matchMedia
  try {
    setup()
    expect((await screen.findByRole('heading', { level: 1, name: 'Aufgaben' })).className).toBe('le-sr')
    expect(screen.getAllByRole('button', { name: 'Aufgabe anlegen' })).toHaveLength(1)
  } finally { window.matchMedia = oldMatchMedia }
})

test('the segmented hover style applies only to devices that can hover', async () => {
  const css = await Bun.file(new URL('../styles/ds.css', import.meta.url)).text()
  for (const selector of ['.le-btn--ghost:hover', '.le-chip:hover']) {
    const rules = css.split('\n').filter(line => line.includes(selector))
    expect(rules.length).toBeGreaterThan(0)
    for (const rule of rules) expect(rule.startsWith('@media (hover: hover) {')).toBe(true)
  }
})

test('the source label is stacked on phones and shares one line from 640 px up', async () => {
  const css = await Bun.file(new URL('./tasks.css', import.meta.url)).text()
  expect(css).toContain('.le-tasks-filters .le-field { align-items: flex-start;')
  expect(css).toContain('@media (min-width: 640px) { .le-tasks-filters .le-field { flex-direction: row; align-items: center; } }')
})

const googleConnection = {
  configured: true, binding_id: 'binding', revision: 2, needs_reconnect: false,
  import_list_ids: ['selected'], export_list_id: 'target',
}
const googleSnapshot = {
  binding_id: 'binding', revision: 2, refreshed_at: null,
  snapshot: [{ id: 'selected', title: 'Beispielliste', tasks: [
    { id: 'undated', title: 'Gelesene externe Aufgabe', due: null, completed: false },
  ] }],
}

test('Google source keeps undated tasks visible when refresh fails', async () => {
  setup(false, false, false, '/tasks?source=google', undefined, request => {
    if (request.method === 'POST') return Response.json({}, { status: 503 })
    if (request.url.endsWith('/snapshot')) return Response.json(googleSnapshot)
    return Response.json(googleConnection)
  })
  expect(await screen.findByText('Gelesene externe Aufgabe')).toBeTruthy()
  expect(screen.getByRole('heading', { name: 'Ohne Datum' })).toBeTruthy()
  await screen.findByText(/Der letzte vollständige Stand bleibt sichtbar/)
  expect(screen.getByText('Gelesene externe Aufgabe')).toBeTruthy()
  expect(requests.filter(request => request.path.endsWith('/snapshot'))).toHaveLength(1)
  expect(requests.some(request => request.method === 'POST' && request.path.endsWith('/google-tasks/refresh'))).toBe(true)
  expect(requests.some(request => request.path.endsWith('/reconcile'))).toBe(false)
})

test('a direct Google source link shows connection failure and offers retry', async () => {
  let available = false
  setup(false, false, false, '/tasks?source=google', undefined, request => {
    if (!available) return Response.json({}, { status: 503 })
    if (request.url.endsWith('/snapshot') || request.url.endsWith('/refresh')) return Response.json(googleSnapshot)
    return Response.json(googleConnection)
  })
  await screen.findByText(/antwortet gerade nicht/)
  expect(screen.queryByText('Keine Google-Aufgaben vorhanden.')).toBeNull()
  expect(requests.some(request => request.path.endsWith('/snapshot'))).toBe(false)
  available = true
  fireEvent.click(screen.getByRole('button', { name: 'Noch mal versuchen' }))
  expect(await screen.findByText('Gelesene externe Aufgabe')).toBeTruthy()
})

test('local Tasks loads connection metadata without loading the Google snapshot', async () => {
  setup(false, false, false, '/tasks', undefined, () => Response.json(googleConnection))
  await screen.findByRole('button', { name: 'Google-Übertragung ansehen' })
  expect(requests.some(request => request.path.endsWith('/snapshot') || request.path.endsWith('/refresh'))).toBe(false)
})

test('export preview excludes timed and defaults overdue to unselected before confirmation', async () => {
  setup(false, false, false, '/tasks', undefined, request => {
    const path = new URL(request.url).pathname
    if (path.endsWith('/preview')) return Response.json({
      complete: true, binding_id: 'binding', revision: 2, destination: 'Beispielliste', unresolved: [],
      items: [
        { occurrence_id: 'today', occurrence_version: 1, series_version: 1, title: 'Heute fällig', due_local: today, overdue: false, timed: false, export: null },
        { occurrence_id: 'past', occurrence_version: 1, series_version: 1, title: 'Zu spät', due_local: today, overdue: true, timed: false, export: null },
        { occurrence_id: 'timed', occurrence_version: 1, series_version: 1, title: 'Mit Zeit', due_local: `${today}T12:00:00`, overdue: false, timed: true, export: null },
      ],
    })
    if (path.endsWith('/check')) return Response.json({
      write_id: 'write', title: 'Heute fällig', due: today, status: 'unknown', matching_candidates: 1,
    })
    if (path.endsWith('/export')) return Response.json({
      write_id: 'write', title: 'Heute fällig', due: today, status: 'unknown',
    })
    return Response.json({
      configured: true, binding_id: 'binding', revision: 2, needs_reconnect: false,
      import_list_ids: [], export_list_id: 'target', refreshed_at: null, snapshot: [],
    })
  })
  fireEvent.click(await screen.findByRole('button', { name: 'Google-Übertragung ansehen' }))
  expect(await screen.findByText('Aufgaben mit Uhrzeit werden ausgelassen')).toBeTruthy()
  expect((screen.getByRole('checkbox', { name: /Heute fällig/ }) as HTMLInputElement).checked).toBe(true)
  expect((screen.getByRole('checkbox', { name: /Zu spät/ }) as HTMLInputElement).checked).toBe(false)
  expect(screen.queryByRole('checkbox', { name: /Mit Zeit/ })).toBeNull()
  expect(requests.some(entry => entry.path.endsWith('/export'))).toBe(false)
  fireEvent.click(screen.getByRole('button', { name: '1 übertragen' }))
  fireEvent.click(await screen.findByRole('button', { name: 'Übertragung prüfen' }))
  await screen.findByText(/Ohne eindeutige Zuordnung/)
  expect(requests.filter(entry => entry.path.endsWith('/export')).map(entry => entry.body)).toMatchObject([
    { binding_id: 'binding', revision: 2, destination: 'Beispielliste', occurrence_id: 'today', occurrence_version: 1, series_version: 1 },
  ])
  expect(requests.filter(entry => entry.path.endsWith('/export/check'))).toHaveLength(1)
  fireEvent.click(screen.getByRole('button', { name: 'Abbrechen' }))
  fireEvent.click(await screen.findByRole('button', { name: 'Google-Übertragung ansehen' }))
  await screen.findByText(/Ohne eindeutige Zuordnung/)
  expect(screen.queryByRole('checkbox', { name: /Heute fällig/ })).toBeNull()
  expect(requests.filter(entry => entry.path.endsWith('/preview'))).toHaveLength(1)
})

test('a definite export failure can be selected for a fresh confirmation', async () => {
  setup(false, false, false, '/tasks', undefined, request => {
    const path = new URL(request.url).pathname
    if (path.endsWith('/preview')) return Response.json({
      complete: true, binding_id: 'binding', revision: 2, destination: 'Beispielliste', unresolved: [],
      items: [
        { occurrence_id: 'retry', occurrence_version: 2, series_version: 3, title: 'Erneut versuchen', due_local: today,
          overdue: false, timed: false, export: { write_id: 'refused', title: 'Erneut versuchen', due: today, status: 'not_applied' } },
        { occurrence_id: 'unknown', occurrence_version: 1, series_version: 1, title: 'Noch ungeklärt', due_local: today,
          overdue: false, timed: false, export: { write_id: 'uncertain', title: 'Noch ungeklärt', due: today, status: 'unknown' } },
      ],
    })
    if (path.endsWith('/export')) return Response.json({
      write_id: 'retried', title: 'Erneut versuchen', due: today, status: 'done',
    })
    return Response.json({
      configured: true, binding_id: 'binding', revision: 2, needs_reconnect: false,
      import_list_ids: [], export_list_id: 'target', refreshed_at: null, snapshot: [],
    })
  })
  fireEvent.click(await screen.findByRole('button', { name: 'Google-Übertragung ansehen' }))
  const checkbox = await screen.findByRole<HTMLInputElement>('checkbox', { name: /Erneut versuchen/ })
  expect(checkbox.checked).toBe(false)
  expect(screen.queryByRole('checkbox', { name: /Noch ungeklärt/ })).toBeNull()
  expect(requests.some(entry => entry.path.endsWith('/export'))).toBe(false)
  fireEvent.click(checkbox)
  fireEvent.click(screen.getByRole('button', { name: '1 übertragen' }))
  await screen.findByText(/Erneut versuchen.*Übertragen/)
  const attempts = requests.filter(entry => entry.path.endsWith('/export'))
  expect(attempts.map(entry => entry.body)).toMatchObject([
    { retry_of: 'refused', occurrence_id: 'retry', occurrence_version: 2, series_version: 3 },
  ])
  expect((attempts[0]?.body as { write_id: string }).write_id).not.toBe('refused')
  expect(screen.queryByText(/Erneut versuchen.*Nicht übertragen/)).toBeNull()
})

test('a connection change disables an open confirmation and preserves its exclusions', async () => {
  let revision = 2
  const { query } = setup(false, false, false, '/tasks', undefined, request => {
    if (request.url.endsWith('/preview')) return Response.json({
      complete: true, binding_id: 'binding', revision, destination: 'Beispielliste', unresolved: [],
      items: ['Erste Aufgabe', 'Zweite Aufgabe'].map((title, index) => ({
        occurrence_id: String(index), occurrence_version: 1, series_version: 1, title,
        due_local: today, overdue: false, timed: false, export: null,
      })),
    })
    return Response.json({ ...googleConnection, revision })
  })
  fireEvent.click(await screen.findByRole('button', { name: 'Google-Übertragung ansehen' }))
  fireEvent.click(await screen.findByRole('checkbox', { name: /Zweite Aufgabe/ }))
  expect(screen.getByRole<HTMLInputElement>('checkbox', { name: /Zweite Aufgabe/ }).checked).toBe(false)
  revision = 3
  await act(() => query.invalidateQueries({ queryKey: ['google-tasks', 'connection'] }))
  await screen.findByText(/Schließe die Vorschau/)
  expect(screen.getByRole<HTMLButtonElement>('button', { name: '1 übertragen' }).disabled).toBe(true)
  expect(screen.getByRole<HTMLInputElement>('checkbox', { name: /Zweite Aufgabe/ }).checked).toBe(false)
  expect(requests.filter(entry => entry.path.endsWith('/preview'))).toHaveLength(1)
  expect(requests.some(entry => entry.path.endsWith('/export'))).toBe(false)
})


test('saving a different export destination drops deleted imports and keeps available imports', async () => {
  setup(false, false, false, '/settings/tasks', undefined, request => {
    if (request.url.endsWith('/lists')) return Response.json([
      { id: 'selected', title: 'Beispielliste' }, { id: 'new-target', title: 'Neue Liste' },
    ])
    if (request.method === 'PATCH') return Response.json({ ...googleConnection, revision: 3, export_list_id: 'new-target' })
    return Response.json({ ...googleConnection, import_list_ids: ['deleted-list', 'selected'] })
  })
  expect((await screen.findByRole<HTMLInputElement>('checkbox', { name: 'Beispielliste' })).checked).toBe(true)
  fireEvent.click(screen.getByRole('button', { name: 'Hierhin überträgt liam-e Aufgaben' }))
  fireEvent.click(screen.getByRole('menuitemradio', { name: 'Neue Liste' }))
  fireEvent.click(screen.getByRole('button', { name: 'Auswahl speichern' }))
  await screen.findByText('Gespeichert.')
  expect(requests.find(request => request.method === 'PATCH')?.body).toMatchObject({
    import_list_ids: ['selected'], export_list_id: 'new-target',
  })
})

test('creating a local task refreshes a recently closed export preview', async () => {
  let created = false
  setup(false, false, false, '/tasks', undefined, request => {
    if (request.url.endsWith('/preview')) return Response.json({
      complete: true, binding_id: 'binding', revision: 2, destination: 'Beispielliste', unresolved: [],
      items: created ? [{
        occurrence_id: 'new-task', occurrence_version: 1, series_version: 1, title: 'Neue lokale Aufgabe',
        due_local: today, overdue: false, timed: false, export: null,
      }] : [],
    })
    return Response.json(googleConnection)
  }, () => {
    created = true
    return Response.json(active)
  })
  fireEvent.click(await screen.findByRole('button', { name: 'Google-Übertragung ansehen' }))
  await screen.findByText('Keine offenen Aufgaben für diese Übertragung.')
  fireEvent.click(screen.getByRole('button', { name: 'Abbrechen' }))
  fireEvent.click(screen.getByRole('button', { name: 'Aufgabe anlegen' }))
  fireEvent.change(screen.getByLabelText('Titel'), { target: { value: 'Neue lokale Aufgabe' } })
  fireEvent.change(screen.getByLabelText('Erstes Datum'), { target: { value: today } })
  const save = screen.getByRole<HTMLButtonElement>('button', { name: 'Aufgabe speichern' })
  await waitFor(() => expect(save.disabled).toBe(false))
  fireEvent.click(save)
  fireEvent.click(await screen.findByRole('button', { name: 'Google-Übertragung ansehen' }))
  await screen.findByRole('checkbox', { name: /Neue lokale Aufgabe/ })
  expect(requests.filter(entry => entry.path.endsWith('/google-tasks/export/preview'))).toHaveLength(2)
})


test('a checked export that is gone shows why and stays ineligible for export', async () => {
  setup(false, false, false, '/tasks', undefined, request => {
    if (request.url.endsWith('/preview')) return Response.json({
      complete: true, binding_id: 'binding', revision: 2, destination: 'Beispielliste', unresolved: [],
      items: [{
        occurrence_id: 'gone-task', occurrence_version: 1, series_version: 1, title: 'Beispielaufgabe',
        due_local: today, overdue: false, timed: false,
        export: { write_id: 'checked', title: 'Beispielaufgabe', due: today, status: 'unknown' },
      }],
    })
    if (request.url.endsWith('/check')) return Response.json({
      write_id: 'checked', title: 'Beispielaufgabe', due: today, status: 'done', gone: true,
    })
    return Response.json(googleConnection)
  })
  fireEvent.click(await screen.findByRole('button', { name: 'Google-Übertragung ansehen' }))
  fireEvent.click(await screen.findByRole('button', { name: 'Übertragung prüfen' }))
  await screen.findByText(/Nicht mehr in der Google-Liste/)
  expect(screen.queryByRole('checkbox', { name: /Beispielaufgabe/ })).toBeNull()
  expect(screen.queryByRole('button', { name: 'Übertragung prüfen' })).toBeNull()
  expect(requests.filter(entry => entry.path.endsWith('/export'))).toHaveLength(0)
})

function googleWriteView(outcome: 'done' | 'unknown' | 'conflict' | 'lost' = 'done') {
  const task = { id: 'item', title: 'Plan', notes: 'Entwurf', due: '2027-01-03', completed: false, etag: '"v1"' }
  const snapshot = { ...googleSnapshot, pending: [], snapshot: [{ id: 'selected', title: 'Liste', tasks: [task] }] }
  setup(false, false, false, '/tasks?source=google', undefined, request => {
    if (request.url.endsWith('/refresh') || request.url.endsWith('/snapshot')) return Response.json(snapshot)
    if (request.url.endsWith('/write') || request.url.endsWith('/write/check')) {
      const body = requests.at(-1)!.body as { write_id: string; change?: { action: string } }
      if (body.change && outcome === 'lost') throw new Error('test-only')
      if (body.change && outcome !== 'done') return Response.json({
        write_id: body.write_id, status: outcome,
        current: outcome === 'conflict' ? { ...task, title: 'Neue Fassung', notes: 'Aktuelle Notiz', completed: true } : null,
      })
      if (body.change?.action === 'delete') snapshot.snapshot[0]!.tasks = []
      else if (body.change?.action !== 'edit') {
        task.completed = body.change?.action !== 'reopen'
        task.etag = '"v2"'
      }
      return Response.json({ write_id: body.write_id, status: 'done', current: null })
    }
    return Response.json(googleConnection)
  })
  return () => requests.filter(item => item.path.endsWith('/write') || item.path.endsWith('/write/check'))
}

test('Google complete and reopen use the displayed version and distinct IDs', async () => {
  const calls = googleWriteView()
  const complete = await screen.findByRole('button', { name: 'Plan als erledigt markieren' })
  fireEvent.click(complete)
  fireEvent.click(complete)
  fireEvent.click(await screen.findByRole('button', { name: 'Wieder öffnen' }))
  await screen.findByRole('button', { name: 'Plan als erledigt markieren' })
  expect(calls()).toHaveLength(2)
  expect(calls()[0]!.body).toMatchObject({ binding_id: 'binding', revision: 2, list_id: 'selected', task_id: 'item', expected_etag: '"v1"', change: { action: 'complete' } })
  expect(calls()[1]!.body).toMatchObject({ expected_etag: '"v2"', change: { action: 'reopen' } })
  expect(new Set(calls().map(call => (call.body as { write_id: string }).write_id)).size).toBe(2)
})

test('Google edit keeps a date-only value and shows a conflict without resubmitting', async () => {
  const calls = googleWriteView('conflict')
  fireEvent.click(await screen.findByRole('button', { name: '„Plan“ bearbeiten' }))
  const dialog = within(screen.getByRole('dialog'))
  fireEvent.change(dialog.getByLabelText('Titel'), { target: { value: 'Plan B' } })
  fireEvent.change(dialog.getByLabelText('Notiz'), { target: { value: 'Besprechen' } })
  fireEvent.change(dialog.getByLabelText('Fällig am (kann leer bleiben)'), { target: { value: '2027-02-02' } })
  fireEvent.click(dialog.getByRole('button', { name: 'Änderung speichern' }))
  await screen.findByText('Neue Fassung')
  expect(screen.getByText('Aktuelle Notiz')).toBeTruthy()
  expect((screen.getByRole('button', { name: '„Plan“ bearbeiten' }) as HTMLButtonElement).disabled).toBe(true)
  expect(calls()).toHaveLength(1)
  expect(calls()[0]!.body).toMatchObject({ change: { action: 'edit', title: 'Plan B', notes: 'Besprechen', due: '2027-02-02' } })
})

test('deleting from Google requires the explicit dialog action', async () => {
  const calls = googleWriteView()
  const remove = await screen.findByRole('button', { name: '„Plan“ bei Google löschen' })
  fireEvent.click(remove)
  expect(screen.getByText(/nicht rückgängig machen/)).toBeTruthy()
  fireEvent.click(screen.getByRole('button', { name: 'Abbrechen' }))
  expect(calls()).toHaveLength(0)
  fireEvent.click(remove)
  fireEvent.click(within(screen.getByRole('dialog')).getByRole('button', { name: 'Bei Google löschen' }))
  await waitFor(() => expect(screen.queryByText('Plan')).toBeNull())
  expect(calls()).toHaveLength(1)
  expect(calls()[0]!.body).toMatchObject({ change: { action: 'delete', confirm_delete: true } })
})

for (const outcome of ['unknown', 'lost'] as const) {
  test(`Google result ${outcome} allows only a check of the same ID`, async () => {
    const calls = googleWriteView(outcome)
    const complete = await screen.findByRole('button', { name: 'Plan als erledigt markieren' })
    fireEvent.click(complete)
    const check = await screen.findByRole('button', { name: 'Änderung prüfen' })
    expect((complete as HTMLButtonElement).disabled).toBe(true)
    fireEvent.click(check)
    await screen.findByRole('button', { name: 'Wieder öffnen' })
    expect(calls().map(call => call.path)).toEqual(['/api/v1/google-tasks/write', '/api/v1/google-tasks/write/check'])
    expect(calls()[1]!.body).toEqual({ binding_id: 'binding', revision: 2, write_id: (calls()[0]!.body as { write_id: string }).write_id })
  })
}

test('after reopening the view a pending deletion stays checkable even without a task row', async () => {
  let checked = false
  setup(false, false, false, '/tasks?source=google', undefined, request => {
    if (request.url.endsWith('/write/check')) {
      checked = true
      return Response.json({ write_id: 'pending', status: 'done', current: null })
    }
    if (request.url.endsWith('/refresh') || request.url.endsWith('/snapshot')) {
      return Response.json({
        ...googleSnapshot, snapshot: [],
        pending: checked ? [] : [{ list_id: 'selected', task_id: 'removed', write_id: 'pending' }],
      })
    }
    return Response.json(googleConnection)
  })
  fireEvent.click(await screen.findByRole('button', { name: 'Änderung prüfen' }))
  await screen.findByText('Änderung bei Google bestätigt.')
  await waitFor(() => expect(screen.queryByRole('button', { name: 'Änderung prüfen' })).toBeNull())
  expect(requests.some(entry => entry.path.endsWith('/write'))).toBe(false)
})
