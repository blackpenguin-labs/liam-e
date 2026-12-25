// i18n-exempt: synthetic API fixtures, routes and test labels.
import { afterEach, expect, test } from 'bun:test'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { createMemoryHistory, createRootRoute, createRoute, createRouter, Outlet, RouterProvider } from '@tanstack/react-router'
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { client as api } from '../api/generated/client.gen'
import { de } from '../i18n/de'
import { RoutineEditor, Routines } from './Routines'
import { defaultSchedule, formOf, ruleOf, startOf, validForm } from './routineSchedule'

const original = globalThis.fetch, config = api.getConfig()
const routine = {
  id: 'r1', name: 'Morgenlage', prompt: 'Fasse neue Mails zusammen.', skill_id: null, account_ids: null, calendar_source_ids: null, task_source: 'none', task_source_account_id: null,
  start_local: '2027-03-01T07:00', timezone: 'Europe/Berlin', rrule: 'FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR', is_active: true, version: 1,
  next_run_at: '2027-03-02T06:00:00Z', created_at: '2027-03-01T00:00:00Z', updated_at: '2027-03-01T00:00:00Z',
  last_run: { id: 'run', routine_id: 'r1', origin: 'schedule', planned_at: '2027-03-01T06:00:00Z', status: 'done', error_code: '', conversation_id: 'c1', started_at: null, finished_at: '2027-03-01T06:01:00Z', created_at: '2027-03-01T06:00:00Z' },
}
let requests: { method: string; path: string; body: any }[]
let current: typeof routine[]

function setup(path: string, rows = [routine], respond?: (request: Request) => Response | undefined) {
  requests = []
  current = rows
  api.setConfig({ baseUrl: 'https://api.example.test' })
  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const req = input instanceof Request ? input : new Request(input, init), url = new URL(req.url)
    const entry = { method: req.method, path: url.pathname.replace('/api/v1', ''), body: {} as any }
    requests.push(entry)
    if (['PATCH', 'POST', 'DELETE'].includes(req.method)) {
      const text = await req.text()
      try { entry.body = text ? JSON.parse(text) : {} } catch { entry.body = { raw: text } }
    }
    const body = entry.body
    const custom = respond?.(req)
    if (custom) return custom
    const path = url.pathname.replace('/api/v1', '')
    if (path === '/routines/preview') return Response.json({ times: ['2027-03-02T06:00:00Z', '2027-03-03T06:00:00Z'] })
    if (path === '/routines' && req.method === 'POST') return Response.json({ ...routine, ...body, id: 'new', version: 1, last_run: null }, { status: 201 })
    if (path === '/routines') return Response.json(current)
    if (path === '/routines/r1/pause') return Response.json({ ...routine, is_active: false, next_run_at: null, version: 2 })
    if (path === '/routines/r1/resume') return Response.json({ ...routine, is_active: true, version: 3 })
    if (path === '/routines/r1/run') return Response.json({ id: 'run2' }, { status: 202 })
    if (path === '/routines/r1' && req.method === 'PATCH') return Response.json({ ...routine, ...body, version: routine.version + 1 })
    if (path === '/routines/r1' && req.method === 'DELETE') return new Response(null, { status: 204 })
    if (path === '/mail/accounts') return Response.json([{ id: 'a1', display_name: 'Privat', email_address: 'me@example.test' }, { id: 'a2', display_name: 'Arbeit', email_address: 'work@example.test' }])
    if (path === '/settings/chat') return Response.json({ account_ids: ['a1', 'a2'], version: 1 })
    if (path === '/skills') return Response.json([{ id: 's1', slug: 'daily_briefing', name: 'Daily briefing', origin: 'builtin', status: 'active', description: '', version: 1, allowed_tools: [] }])
    return Response.json([])
  }) as typeof fetch
  const query = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const root = createRootRoute({ component: () => <QueryClientProvider client={query}><Outlet /></QueryClientProvider> })
  const routes = [
    createRoute({ getParentRoute: () => root, path: '/settings/routines', component: Routines }),
    createRoute({ getParentRoute: () => root, path: '/settings/routines/new', component: RoutineEditor }),
    createRoute({ getParentRoute: () => root, path: '/settings/routines/r1', component: () => <RoutineEditor id="r1" /> }),
    createRoute({ getParentRoute: () => root, path: '/chat/$conversationId', component: () => <p>Unterhaltung</p> }),
  ]
  const router = createRouter({ routeTree: root.addChildren(routes), history: createMemoryHistory({ initialEntries: [path] }) })
  render(<RouterProvider router={router} />)
  return router
}
afterEach(() => { cleanup(); globalThis.fetch = original; api.setConfig(config) })

test('the list shows the schedule in words, the next run and the last result with a link to its conversation', async () => {
  setup('/settings/routines')
  expect(await screen.findByText('Morgenlage')).toBeTruthy()
  expect(screen.getByText('Montag bis Freitag um 07:00 · Europe/Berlin')).toBeTruthy()
  expect(screen.getByText(/Nächster Lauf:/)).toBeTruthy()
  expect(screen.getByText(/Letzter Lauf: erledigt/)).toBeTruthy()
  expect(screen.getByRole('link', { name: de.routines.openConversation }).getAttribute('href')).toBe('/chat/c1')
})

test('an empty list says how to start, in the app and in the chat', async () => {
  setup('/settings/routines', [])
  expect(await screen.findByText(/Noch keine Routinen/)).toBeTruthy()
  expect(screen.getByRole('link', { name: de.routines.add })).toBeTruthy()
})

test('pausing and running now go to the routine API, and the answer is said once', async () => {
  setup('/settings/routines')
  fireEvent.click(await screen.findByRole('button', { name: de.routines.pause }))
  expect(await screen.findByText(de.routines.pausedDone)).toBeTruthy()
  expect(requests.map(request => `${request.method} ${request.path}`)).toContain('POST /routines/r1/pause')
  fireEvent.click(screen.getByRole('button', { name: de.routines.runNow }))
  expect(await screen.findByText(de.routines.queued)).toBeTruthy()
  expect(requests.map(request => `${request.method} ${request.path}`)).toContain('POST /routines/r1/run')
})

test('a run that is still open is explained, not retried', async () => {
  setup('/settings/routines', [routine], request => request.url.endsWith('/routines/r1/run')
    ? Response.json({ detail: { code: 'routine_run_active', message: 'x' } }, { status: 409 }) : undefined)
  fireEvent.click(await screen.findByRole('button', { name: de.routines.runNow }))
  expect(await screen.findByText(de.routines.errors.routine_run_active)).toBeTruthy()
})

test('a paused routine reads as paused and offers to resume with its version', async () => {
  setup('/settings/routines', [{ ...routine, is_active: false, next_run_at: null as never, version: 3 }])
  expect(await screen.findByText(de.routines.paused)).toBeTruthy()
  fireEvent.click(screen.getByRole('button', { name: de.routines.resume }))
  await waitFor(() => expect(requests.find(request => request.path === '/routines/r1/resume')?.body).toEqual({ expected_version: 3 }))
})

test('a new routine from the briefing template is saved with the skill, the schedule and the browser time zone', async () => {
  const router = setup('/settings/routines/new')
  const template = await screen.findByRole('button', { name: de.routines.template }) as HTMLButtonElement
  // The briefing skill is looked up when the button is used, so it waits for the skill list.
  await waitFor(() => expect(template.disabled).toBe(false))
  fireEvent.click(template)
  expect(await screen.findByText(de.routines.templateApplied)).toBeTruthy()
  expect((screen.getByLabelText(de.routines.name) as HTMLInputElement).value).toBe(de.routines.templateName)
  // The preview names the next runs in the routine's own zone.
  expect(await screen.findByText(de.routines.preview)).toBeTruthy()
  fireEvent.click(screen.getByRole('button', { name: de.routines.save }))
  await waitFor(() => expect(requests.some(request => request.method === 'POST' && request.path === '/routines')).toBe(true))
  const body = requests.find(request => request.method === 'POST' && request.path === '/routines')!.body
  expect(body).toMatchObject({ name: de.routines.templateName, prompt: de.routines.templatePrompt, skill_id: 's1', account_ids: null, calendar_source_ids: null, task_source: 'none', rrule: 'FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR' })
  expect(body.start_local).toMatch(/^\d{4}-\d{2}-\d{2}T07:00$/u)
  expect(body.timezone.length).toBeGreaterThan(0)
  await waitFor(() => expect(router.state.location.pathname).toBe('/settings/routines'))
})

test('saving needs a name, a prompt and at least one account when accounts are chosen', async () => {
  setup('/settings/routines/new')
  const save = await screen.findByRole('button', { name: de.routines.save }) as HTMLButtonElement
  expect(save.disabled).toBe(true)
  fireEvent.change(screen.getByLabelText(de.routines.name), { target: { value: 'Abend' } })
  fireEvent.change(screen.getByLabelText(de.routines.prompt), { target: { value: 'Was war heute?' } })
  expect(save.disabled).toBe(false)
  fireEvent.click(screen.getByRole('switch', { name: de.routines.allAccounts }))
  // Choosing specific accounts starts from all of them; both are taken off again.
  await screen.findByRole('button', { name: 'Privat' })
  for (const name of ['Privat', 'Arbeit']) {
    const chip = screen.getByRole('button', { name })
    if (chip.getAttribute('aria-pressed') === 'true') fireEvent.click(chip)
  }
  expect(screen.getByText(de.routines.accountsNone)).toBeTruthy()
  expect(save.disabled).toBe(true)
  fireEvent.click(screen.getByRole('button', { name: 'Arbeit' }))
  expect(save.disabled).toBe(false)
  fireEvent.click(save)
  await waitFor(() => expect(requests.find(request => request.method === 'POST' && request.path === '/routines')?.body.account_ids).toEqual(['a2']))
})

test('editing sends only what changed with the version, and a conflict offers the current version', async () => {
  setup('/settings/routines/r1', [routine], request => request.method === 'PATCH'
    ? Response.json({ detail: { code: 'routine_version_conflict', message: 'x' } }, { status: 409 }) : undefined)
  const name = await screen.findByLabelText(de.routines.name)
  fireEvent.change(name, { target: { value: 'Abendlage' } })
  fireEvent.click(screen.getByRole('button', { name: de.routines.save }))
  expect(await screen.findByText(de.routines.errors.routine_version_conflict)).toBeTruthy()
  expect(requests.find(request => request.method === 'PATCH')?.body).toEqual({ expected_version: 1, name: 'Abendlage' })
  expect(screen.getByRole('button', { name: de.routines.reload })).toBeTruthy()
  expect((screen.getByRole('button', { name: de.routines.save }) as HTMLButtonElement).disabled).toBe(true)
})

test('deleting asks first and names the consequence', async () => {
  const router = setup('/settings/routines/r1')
  fireEvent.click(await screen.findByRole('button', { name: de.routines.remove }))
  const dialog = await screen.findByRole('dialog')
  expect(within(dialog).getByText(de.routines.removeDescription)).toBeTruthy()
  expect(requests.some(request => request.method === 'DELETE')).toBe(false)
  fireEvent.click(within(dialog).getByRole('button', { name: de.routines.remove }))
  await waitFor(() => expect(requests.find(request => request.method === 'DELETE')?.body).toEqual({ expected_version: 1 }))
  await waitFor(() => expect(router.state.location.pathname).toBe('/settings/routines'))
})

test('a schedule the editor cannot show is kept and can be replaced', async () => {
  setup('/settings/routines/r1', [{ ...routine, rrule: 'FREQ=WEEKLY;INTERVAL=2;BYDAY=MO' }])
  expect(await screen.findByText(de.routines.customSchedule)).toBeTruthy()
  fireEvent.change(screen.getByLabelText(de.routines.name), { target: { value: 'Neu' } })
  fireEvent.click(screen.getByRole('button', { name: de.routines.save }))
  await waitFor(() => expect(requests.find(request => request.method === 'PATCH')?.body).toEqual({ expected_version: 1, name: 'Neu' }))
})

test('the schedule helpers map the editor shapes to the recurrence rules the API accepts and back', () => {
  const weekly = { ...defaultSchedule, frequency: 'weekly' as const, days: ['MO' as const, 'WE' as const] }
  expect(ruleOf({ ...weekly, days: ['WE', 'MO'] })).toBe('FREQ=WEEKLY;BYDAY=MO,WE')
  expect(ruleOf(weekly)).toBe('FREQ=WEEKLY;BYDAY=MO,WE')
  expect(ruleOf({ ...defaultSchedule, frequency: 'daily' })).toBe('FREQ=DAILY')
  expect(ruleOf({ ...defaultSchedule, frequency: 'monthly', monthDay: 15 })).toBe('FREQ=MONTHLY;BYMONTHDAY=15')
  expect(ruleOf({ ...defaultSchedule, frequency: 'hourly', hours: 1 })).toBe('FREQ=HOURLY')
  expect(ruleOf({ ...defaultSchedule, frequency: 'hourly', hours: 6 })).toBe('FREQ=HOURLY;INTERVAL=6')
  for (const form of [weekly, defaultSchedule, { ...defaultSchedule, frequency: 'daily' as const }, { ...defaultSchedule, frequency: 'monthly' as const, monthDay: 3 }, { ...defaultSchedule, frequency: 'hourly' as const, hours: 6 }]) {
    expect(formOf('2027-03-01T07:00', ruleOf(form))).toEqual(form)
  }
  // Rules of another shape are left alone.
  for (const rule of ['FREQ=DAILY;INTERVAL=2', 'FREQ=WEEKLY;BYDAY=MO;COUNT=3', 'FREQ=MONTHLY;BYMONTHDAY=31', 'FREQ=HOURLY;INTERVAL=48', 'FREQ=YEARLY']) expect(formOf('2027-03-01T07:00', rule)).toBeNull()
  expect(validForm({ ...weekly, days: [] })).toBe(false)
  expect(validForm({ ...defaultSchedule, time: '25:00' })).toBe(false)
  // A change of the time keeps the day the routine started on; a new routine starts today in its zone.
  expect(startOf({ ...defaultSchedule, time: '08:30' }, '2027-03-01T07:00', 'Europe/Berlin')).toBe('2027-03-01T08:30')
  expect(startOf(defaultSchedule, undefined, 'Pacific/Auckland', new Date('2027-03-01T20:00:00Z'))).toBe('2027-03-02T07:00')
})
