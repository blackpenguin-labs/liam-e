// i18n-exempt: synthetic API data and paths.
import { afterEach, beforeEach, expect, setSystemTime, test } from 'bun:test'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { createMemoryHistory, createRootRoute, createRoute, createRouter, Outlet, RouterProvider, useParams } from '@tanstack/react-router'
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { client as api } from '../api/generated/client.gen'
import { Route as TasksRoute } from '../routes/_app/tasks'
import { TaskDetail } from './TaskDetail'
import { TasksPage } from './TasksPage'

const oldFetch = globalThis.fetch, oldConfig = api.getConfig()
const mailId = '7f9a3c1e-5b2d-4e8f-9a6c-1d2e3f4a5b6c'
const schedule = (rrule: string | null, timezone = 'UTC') => ({ id: 'rev', version: 1, start_local: '2027-03-01', timezone, rrule, end_key: null, reconcile_target: null, reconcile_cursor: null })
const series = (id: string, title: string, rrule: string | null, extra: object = {}) => ({ id, title, description: '', source_account_id: null, source_message_id: null, version: 3, archived: false, complete: true, schedule: schedule(rrule), ...extra })
const due = (id: string, seriesId: string, day: string, status = 'open') => ({ id, series_id: seriesId, revision_id: 'rev', occurrence_key: day, due_local: day, due_at: null, status, version: 2 })
let requests: { method: string; path: string; body?: unknown }[] = []

// Wednesday, 3 March 2027: „Diese Woche“ runs to Sunday the 7th.
beforeEach(() => { setSystemTime(new Date('2027-03-03T10:00:00Z')) })
afterEach(() => { cleanup(); setSystemTime(); globalThis.fetch = oldFetch; api.setConfig(oldConfig) })

function serve(conflict = false) {
  api.setConfig({ baseUrl: 'https://api.example.test' })
  requests = []
  const rows = [series('daily', 'Post prüfen', 'FREQ=DAILY', { source_message_id: mailId }), series('plants', 'Blumen gießen', null), series('plan', 'Wochenplan', 'FREQ=WEEKLY'), series('tax', 'Steuerbeleg', null)]
  let open = [due('d1', 'daily', '2027-03-01'), due('d2', 'daily', '2027-03-02'), due('d3', 'daily', '2027-03-03'), due('p1', 'plants', '2027-03-03'), due('w1', 'plan', '2027-03-06'), due('t1', 'tax', '2027-03-12')]
  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const req = input instanceof Request ? input : new Request(input, init), url = new URL(req.url)
    requests.push({ method: req.method, path: url.pathname, body: req.method === 'GET' ? undefined : await req.clone().json() })
    if (url.pathname.includes('/google-tasks')) return Response.json({}, { status: 403 })
    if (url.pathname.endsWith('/reconcile')) return Response.json({ revision_id: 'rev', cursor: 'cursor', target: '2027-06-01T00:00:00Z', complete: true })
    if (url.pathname.endsWith('/accounts')) return Response.json([])
    const completed = url.pathname.match(/\/occurrences\/([^/]+)\/complete$/u)
    if (completed && req.method === 'POST') {
      if (conflict) return Response.json({ detail: { code: 'task_version_conflict' } }, { status: 409 })
      const item = open.find(entry => entry.id === completed[1])!
      open = open.filter(entry => entry.id !== item.id)
      return Response.json({ ...item, status: 'completed', version: item.version + 1 })
    }
    if (url.pathname.endsWith('/occurrences')) return Response.json({ items: url.searchParams.get('status') === 'open' ? open : [], next_cursor: null })
    const detail = url.pathname.match(/\/tasks\/([^/]+)$/u)
    if (detail && detail[1] !== 'occurrences') {
      const row = rows.find(entry => entry.id === detail[1])!
      return Response.json({ window: { due_from: '2026-04-02', due_to: '2027-04-02' }, series: row, occurrences: { items: open.filter(entry => entry.series_id === row.id), next_cursor: null } })
    }
    return Response.json({ window: { due_from: '2026-04-02', due_to: '2027-04-02' }, items: rows, next_cursor: null })
  }) as typeof fetch
  const query = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } })
  const root = createRootRoute({ component: () => <QueryClientProvider client={query}><Outlet /></QueryClientProvider> })
  const tasks = createRoute({ getParentRoute: () => root, path: '/tasks', validateSearch: TasksRoute.options.validateSearch, component: () => <Outlet /> })
  const index = createRoute({ getParentRoute: () => tasks, path: '/', component: TasksPage })
  const detail = createRoute({ getParentRoute: () => tasks, path: '$taskId', component: function Detail() { return <TaskDetail id={(useParams({ strict: false }) as { taskId: string }).taskId} /> } })
  const mail = createRoute({ getParentRoute: () => root, path: '/mail/$messageId', component: () => <p>Mail</p> })
  return { routeTree: root.addChildren([tasks.addChildren([index, detail]), mail]) }
}
function setup(conflict = false, path = '/tasks') {
  const { routeTree } = serve(conflict)
  const router = createRouter({ routeTree, history: createMemoryHistory({ initialEntries: [path] }) })
  render(<RouterProvider router={router} />)
  return router
}
const group = async (label: string) => (await screen.findByRole('heading', { name: label })).closest('section')!

test('„Offen“ lists a daily task once with its earliest due date and the count of further overdue ones', async () => {
  setup()
  const overdue = await group('Überfällig')
  expect(screen.getAllByRole('link', { name: 'Post prüfen' })).toHaveLength(1)
  const row = within(overdue).getByRole('link', { name: 'Post prüfen' }).closest('li')!
  expect(row.textContent).toContain('Mo., 1.3.')
  // 2 March is overdue as well; 3 March is due today and does not count.
  expect(row.textContent).toContain('+1 weitere überfällig')
  expect(row.textContent).toContain('Täglich')
  expect(row.querySelector('.le-tag--warm')?.textContent).toContain('Mo., 1.3.')
  // The mail icon opens the source mail; the rest of the row opens the detail.
  expect(within(row).getByRole('link', { name: 'Quellmail öffnen' }).getAttribute('href')).toBe(`/mail/${mailId}`)
  expect(within(row).getByRole('link', { name: 'Post prüfen' }).getAttribute('href')).toBe('/tasks/daily')
  expect(within(await group('Heute')).getByRole('link', { name: 'Blumen gießen' })).toBeTruthy()
  expect(within(await group('Diese Woche')).getByRole('link', { name: 'Wochenplan' })).toBeTruthy()
  const later = await group('Später')
  expect(within(later).getByRole('link', { name: 'Steuerbeleg' })).toBeTruthy()
  // A task without repetition shows no rule tag and no „Keine“.
  expect(within(later).getByRole('link', { name: 'Steuerbeleg' }).closest('li')!.textContent).not.toMatch(/Keine|Einmalig/u)
  expect(within(later).queryByRole('link', { name: 'Quellmail öffnen' })).toBeNull()
})

test('completing from the list completes exactly the shown occurrence and moves the row to the next one', async () => {
  setup()
  await group('Überfällig')
  const button = screen.getByRole('button', { name: 'Post prüfen als erledigt markieren' })
  expect(button.className).toContain('le-icon-btn--lg')
  fireEvent.click(button)
  await waitFor(() => expect(screen.getByRole('link', { name: 'Post prüfen' }).closest('li')!.textContent).toContain('Di., 2.3.'))
  expect(requests.filter(request => request.method === 'POST' && request.path.endsWith('/complete'))).toEqual([{ method: 'POST', path: '/api/v1/tasks/occurrences/d1/complete', body: { version: 2 } }])
  const row = screen.getByRole('link', { name: 'Post prüfen' }).closest('li')!
  expect(row.textContent).not.toContain('weitere überfällig')
  expect(screen.getAllByRole('link', { name: 'Post prüfen' })).toHaveLength(1)
})

test('a stale version on complete shows the conflict and changes nothing until the current state is loaded', async () => {
  setup(true)
  await group('Überfällig')
  fireEvent.click(screen.getByRole('button', { name: 'Post prüfen als erledigt markieren' }))
  await screen.findByText('Die Aufgabe wurde inzwischen geändert. Prüfe den aktuellen Stand.')
  const row = screen.getByRole('link', { name: 'Post prüfen' }).closest('li')!
  expect(row.textContent).toContain('Mo., 1.3.')
  expect(row.textContent).toContain('+1 weitere überfällig')
  for (const name of ['Post prüfen als erledigt markieren', 'Blumen gießen als erledigt markieren']) expect((screen.getByRole('button', { name }) as HTMLButtonElement).disabled).toBe(true)
  fireEvent.click(screen.getByRole('button', { name: 'Aktuellen Stand laden' }))
  await waitFor(() => expect(screen.queryByText('Die Aufgabe wurde inzwischen geändert. Prüfe den aktuellen Stand.')).toBeNull())
  expect((screen.getByRole('button', { name: 'Post prüfen als erledigt markieren' }) as HTMLButtonElement).disabled).toBe(false)
  expect(requests.filter(request => request.path.endsWith('/complete'))).toHaveLength(1)
})

test('„Erledigt“ keeps one row per occurrence and offers no complete button', async () => {
  setup(false, '/tasks?status=completed')
  expect(await screen.findByText(/^Keine erledigten Aufgaben mit Fälligkeit zwischen /u)).toBeTruthy()
  expect(screen.queryByRole('button', { name: /als erledigt markieren$/u })).toBeNull()
})

test('the detail leads with „Nächste Fälligkeit“; later due dates act through their own menu', async () => {
  setup(false, '/tasks/daily')
  const next = (await screen.findByRole('heading', { name: 'Nächste Fälligkeit' })).closest('section')!
  expect(next.textContent).toContain('Mo., 1.3.')
  expect(within(next).getByRole('button', { name: 'Erledigen' }).className).toContain('le-btn--primary')
  expect(within(next).getByRole('button', { name: 'Überspringen' })).toBeTruthy()
  expect(within(next).getByRole('button', { name: 'Fälligkeit ändern' })).toBeTruthy()
  // Only the next due date has buttons; the others keep their actions in a menu.
  expect(screen.getAllByRole('button', { name: 'Erledigen' })).toHaveLength(1)
  fireEvent.click(screen.getByRole('button', { name: /^Weitere Aktionen zur Fälligkeit am .*2\.3\./u }))
  fireEvent.click(await screen.findByRole('menuitem', { name: 'Erledigen' }))
  await waitFor(() => expect(requests.some(request => request.path === '/api/v1/tasks/occurrences/d2/complete')).toBe(true))
  expect(requests.find(request => request.path === '/api/v1/tasks/occurrences/d2/complete')?.body).toEqual({ version: 2 })
  // Archive and delete wait in „Weitere Aktionen“, not as buttons on the page.
  expect(screen.queryByRole('button', { name: 'Archivieren' })).toBeNull()
  expect(screen.queryByRole('button', { name: 'Endgültig löschen' })).toBeNull()
})

test('the detail labels its facts and names the time zone only when it differs from the device', async () => {
  const device = Intl.DateTimeFormat().resolvedOptions().timeZone
  const other = device === 'Pacific/Auckland' ? 'Europe/Lisbon' : 'Pacific/Auckland'
  for (const [zone, shown] of [[device, false], [other, true]] as const) {
    const { routeTree } = serve()
    const plain = globalThis.fetch
    globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
      const response = await plain(input, init)
      const url = new URL(input instanceof Request ? input.url : String(input))
      if (!url.pathname.endsWith('/tasks/tax')) return response
      const body = await response.json() as { series: { schedule: { timezone: string } } }
      body.series.schedule.timezone = zone
      return Response.json(body)
    }) as typeof fetch
    render(<RouterProvider router={createRouter({ routeTree, history: createMemoryHistory({ initialEntries: ['/tasks/tax'] }) })} />)
    const facts = (await screen.findByText('Wiederholung')).closest('dl')!
    expect(facts.textContent).toContain('Einmalig')
    expect(facts.textContent).not.toContain('Keine')
    expect(within(facts).queryByText('Zeitzone') !== null).toBe(shown)
    expect(facts.textContent!.includes(zone)).toBe(shown)
    cleanup()
  }
})
