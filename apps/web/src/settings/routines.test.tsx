// i18n-exempt: synthetic API fixtures, routes and test labels.
import { afterEach, expect, test } from 'bun:test'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { createMemoryHistory, createRootRoute, createRoute, createRouter, Outlet, RouterProvider } from '@tanstack/react-router'
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { client as api } from '../api/generated/client.gen'
import type { Catalogue } from '../i18n/catalogue'
import { de } from '../i18n/de'
import { en } from '../i18n/en'
import { RoutineEditor, Routines } from './Routines'
import { RUN_POLL_MS, runPollInterval } from './routineQueries'
import { defaultSchedule, formOf, parseRule, ruleOf, startOf, validForm } from './routineSchedule'
import { scheduleSummary, startText } from './routineText'

const original = globalThis.fetch, config = api.getConfig()
const briefing = de.skills.builtin.daily_briefing.name
const briefingSkill = { id: 's1', slug: 'daily_briefing', name: 'Daily briefing', origin: 'builtin', status: 'active', description: '', version: 1, allowed_tools: [] }
const routine = {
  id: 'r1', name: 'Morgenlage', prompt: 'Fasse neue Mails zusammen.', skill_id: null, account_ids: null, calendar_source_ids: null, task_source: 'none', task_source_account_id: null,
  start_local: '2027-03-01T07:00', timezone: 'Europe/Berlin', rrule: 'FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR', is_active: true, version: 1,
  next_run_at: '2027-03-02T06:00:00Z', created_at: '2027-03-01T00:00:00Z', updated_at: '2027-03-01T00:00:00Z',
  last_run: { id: 'run', routine_id: 'r1', origin: 'schedule', planned_at: '2027-03-01T06:00:00Z', status: 'done', error_code: '', conversation_id: 'c1', started_at: null, finished_at: '2027-03-01T06:01:00Z', created_at: '2027-03-01T06:00:00Z' },
}
let requests: { method: string; path: string; body: any }[]
let current: typeof routine[]
let queries: QueryClient

function setup(path: string, rows = [routine], respond?: (request: Request) => Response | Promise<Response> | undefined) {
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
    // A change answers the routine as the server holds it now: what an earlier save wrote stays.
    const held = () => current[0] ?? routine
    const changed = (next: typeof routine) => { current = [next]; return Response.json(next) }
    if (path === '/routines/r1/pause') return changed({ ...held(), is_active: false, next_run_at: null as never, version: held().version + 1 })
    if (path === '/routines/r1/resume') return changed({ ...held(), is_active: true, version: held().version + 1 })
    if (path === '/routines/r1/run') return Response.json({ id: 'run2' }, { status: 202 })
    if (path === '/routines/r1' && req.method === 'PATCH') return changed({ ...held(), ...body, version: held().version + 1 })
    if (path === '/routines/r1' && req.method === 'DELETE') return new Response(null, { status: 204 })
    if (path === '/mail/accounts') return Response.json([{ id: 'a1', display_name: 'Privat', email_address: 'me@example.test' }, { id: 'a2', display_name: 'Arbeit', email_address: 'work@example.test' }])
    if (path === '/settings/chat') return Response.json({ account_ids: ['a1', 'a2'], version: 1 })
    if (path === '/skills') return Response.json([briefingSkill])
    return Response.json([])
  }) as typeof fetch
  const query = queries = new QueryClient({ defaultOptions: { queries: { retry: false } } })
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

test('a failed run explains the context limit and keeps its conversation available', async () => {
  setup('/settings/routines', [{ ...routine, last_run: { ...routine.last_run, status: 'failed', error_code: 'context_too_large' } }])
  expect((await screen.findByText(/Letzter Lauf: fehlgeschlagen/)).textContent).toContain(de.routines.runErrors.context_too_large)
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
  expect(await screen.findByText(de.routines.templateApplied(briefing))).toBeTruthy()
  expect((screen.getByLabelText(de.routines.name) as HTMLInputElement).value).toBe(de.routines.templateName)
  // The briefing asks about due tasks, so the template reads them.
  expect(screen.getByRole('button', { name: `${de.routines.tasksLabel}: ${de.routines.taskSources.all}` })).toBeTruthy()
  // The preview names the next runs in the routine's own zone.
  expect(await screen.findByText(de.routines.preview)).toBeTruthy()
  fireEvent.click(screen.getByRole('button', { name: de.routines.save }))
  await waitFor(() => expect(requests.some(request => request.method === 'POST' && request.path === '/routines')).toBe(true))
  const body = requests.find(request => request.method === 'POST' && request.path === '/routines')!.body
  expect(body).toMatchObject({ name: de.routines.templateName, prompt: de.routines.templatePrompt, skill_id: 's1', account_ids: null, calendar_source_ids: null, task_source: 'all', task_source_account_id: null, rrule: 'FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR' })
  expect(body.start_local).toMatch(/^\d{4}-\d{2}-\d{2}T07:00$/u)
  expect(body.timezone.length).toBeGreaterThan(0)
  await waitFor(() => expect(router.state.location.pathname).toBe('/settings/routines'))
})

const isSkills = (request: Request) => new URL(request.url).pathname === '/api/v1/skills'

test('the briefing template fills in nothing while its skill is turned off, and says why', async () => {
  setup('/settings/routines/new', [routine], request => isSkills(request) ? Response.json([{ ...briefingSkill, status: 'disabled' }]) : undefined)
  const template = await screen.findByRole('button', { name: de.routines.template }) as HTMLButtonElement
  await waitFor(() => expect(template.disabled).toBe(false))
  fireEvent.click(template)
  expect(await screen.findByText(de.routines.templateSkillOff(briefing))).toBeTruthy()
  // Nothing was filled in, so nothing can be saved as a briefing without its skill.
  expect((screen.getByLabelText(de.routines.name) as HTMLInputElement).value).toBe('')
  expect((screen.getByLabelText(de.routines.prompt) as HTMLTextAreaElement).value).toBe('')
  expect(screen.getByRole('button', { name: `${de.routines.tasksLabel}: ${de.routines.taskSources.none}` })).toBeTruthy()
  expect((screen.getByRole('button', { name: de.routines.save }) as HTMLButtonElement).disabled).toBe(true)
  expect(screen.queryByText(de.routines.templateApplied(briefing))).toBeNull()
  expect(requests.some(request => request.method === 'POST' && request.path === '/routines')).toBe(false)
})

test('the briefing template waits for the skills when they did not load, and works after a retry', async () => {
  let failing = true
  setup('/settings/routines/new', [routine], request => isSkills(request) && failing ? Response.json({ detail: { code: 'unavailable', message: 'x' } }, { status: 503 }) : undefined)
  const template = await screen.findByRole('button', { name: de.routines.template }) as HTMLButtonElement
  await waitFor(() => expect(template.disabled).toBe(false))
  fireEvent.click(template)
  expect(await screen.findByText(de.routines.templateSkillError(briefing))).toBeTruthy()
  expect((screen.getByLabelText(de.routines.name) as HTMLInputElement).value).toBe('')
  failing = false
  fireEvent.click(screen.getByRole('button', { name: de.chat.retry }))
  await waitFor(() => expect(screen.queryByText(de.routines.templateSkillError(briefing))).toBeNull())
  await waitFor(() => expect(template.disabled).toBe(false))
  fireEvent.click(template)
  expect(await screen.findByText(de.routines.templateApplied(briefing))).toBeTruthy()
  fireEvent.click(screen.getByRole('button', { name: de.routines.save }))
  await waitFor(() => expect(requests.find(request => request.method === 'POST' && request.path === '/routines')?.body).toMatchObject({ skill_id: 's1', task_source: 'all' }))
})

test('changing one account or calendar keeps the saved ones that are not offered right now', async () => {
  // The routine stores an account that lost the chat grant and a calendar that is paused.
  const saved = { ...routine, account_ids: ['a1', 'gone'] as string[] | null, calendar_source_ids: ['c1', 'paused'] as string[] | null }
  const sources = [
    { id: 'c1', name: 'Privatkalender', is_active: true, chat_access: 'read_only' }, { id: 'c2', name: 'Teamkalender', is_active: true, chat_access: 'writable' },
    { id: 'paused', name: 'Vereinskalender', is_active: false, chat_access: 'paused' },
  ]
  setup('/settings/routines/r1', [saved as never], request => new URL(request.url).pathname === '/api/v1/calendar/sources' ? Response.json(sources) : undefined)
  expect(await screen.findByText(de.routines.accountsKept(1))).toBeTruthy()
  expect(await screen.findByText(de.routines.calendarsKept(1))).toBeTruthy()
  expect(screen.queryByRole('button', { name: 'Vereinskalender' })).toBeNull()
  fireEvent.click(screen.getByRole('button', { name: 'Arbeit' })) // adds a2
  fireEvent.click(screen.getByRole('button', { name: 'Privatkalender' })) // takes c1 off
  fireEvent.click(screen.getByRole('button', { name: 'Teamkalender' })) // adds c2
  // What is not offered is still part of the routine, and the editor keeps saying so.
  expect(screen.getByText(de.routines.accountsKept(1))).toBeTruthy()
  expect(screen.getByText(de.routines.calendarsKept(1))).toBeTruthy()
  fireEvent.click(screen.getByRole('button', { name: de.routines.save }))
  await waitFor(() => expect(requests.find(request => request.method === 'PATCH')?.body).toEqual({
    expected_version: 1, account_ids: ['a1', 'gone', 'a2'], calendar_source_ids: ['paused', 'c2'],
  }))
})

test('after „Jetzt ausführen“ the list is read again until the run is finished', async () => {
  const waiting = { ...routine, last_run: { ...routine.last_run, id: 'run2', origin: 'manual', status: 'queued', conversation_id: null as never, finished_at: null as never } }
  setup('/settings/routines', [routine], request => {
    if (request.url.endsWith('/routines/r1/run')) current = [waiting]
    return undefined
  })
  queries.setQueryData(['conversations'], [])
  fireEvent.click(await screen.findByRole('button', { name: de.routines.runNow }))
  expect(await screen.findByText(/Letzter Lauf: wartet/)).toBeTruthy()
  expect(queries.getQueryState(['conversations'])?.isInvalidated).toBe(false)
  // The worker finishes the run; nothing tells the browser, and the page stays open and focused.
  current = [{ ...routine, last_run: { ...routine.last_run, id: 'run2', origin: 'manual', conversation_id: 'c2' } }]
  await waitFor(() => expect(screen.getByText(/Letzter Lauf: erledigt/)).toBeTruthy(), { timeout: RUN_POLL_MS + 2500 })
  expect(screen.getByRole('link', { name: de.routines.openConversation }).getAttribute('href')).toBe('/chat/c2')
  // The run left a new conversation, so the sidebar's list is read again as well.
  await waitFor(() => expect(queries.getQueryState(['conversations'])?.isInvalidated).toBe(true))
}, RUN_POLL_MS + 6000)

// The run „Jetzt ausführen“ queued, as the list shows it once the worker has ended it.
const ended = { ...routine, last_run: { ...routine.last_run, id: 'run2', origin: 'manual', conversation_id: 'c2' } }
const listReads = () => requests.filter(request => request.method === 'GET' && request.path === '/routines').length

test('a run that had already ended when the list was read again still refreshes the conversation list', async () => {
  // The list never shows the run as open: only the answer of „Jetzt ausführen“ names it.
  setup('/settings/routines', [routine], request => {
    if (request.url.endsWith('/routines/r1/run')) current = [ended]
    return undefined
  })
  queries.setQueryData(['conversations'], [])
  fireEvent.click(await screen.findByRole('button', { name: de.routines.runNow }))
  expect(await screen.findByText(de.routines.queued)).toBeTruthy()
  await waitFor(() => expect(screen.getByRole('link', { name: de.routines.openConversation }).getAttribute('href')).toBe('/chat/c2'))
  await waitFor(() => expect(queries.getQueryState(['conversations'])?.isInvalidated).toBe(true))
})

test('a list that does not show the queued run yet counts it neither as open nor as ended', async () => {
  // The list keeps answering the earlier run, as a read from before „Jetzt ausführen“ would.
  setup('/settings/routines')
  queries.setQueryData(['conversations'], [])
  await screen.findByText(/Letzter Lauf: erledigt/)
  const before = listReads()
  fireEvent.click(screen.getByRole('button', { name: de.routines.runNow }))
  expect(await screen.findByText(de.routines.queued)).toBeTruthy()
  await waitFor(() => expect(listReads()).toBeGreaterThan(before))
  await waitFor(() => expect(queries.isFetching({ queryKey: ['routines'] })).toBe(0))
  expect(queries.getQueryState(['conversations'])?.isInvalidated).toBe(false)
  // Once the list names the run with its result, the conversation list is read again.
  current = [ended]
  await queries.invalidateQueries({ queryKey: ['routines'] })
  await waitFor(() => expect(queries.getQueryState(['conversations'])?.isInvalidated).toBe(true))
})

test('„Jetzt ausführen“ in the editor refreshes the conversation list once the run has ended', async () => {
  setup('/settings/routines/r1', [routine], request => {
    if (request.url.endsWith('/routines/r1/run')) current = [ended]
    return undefined
  })
  queries.setQueryData(['conversations'], [])
  fireEvent.click(await screen.findByRole('button', { name: de.routines.runNow }))
  expect(await screen.findByText(de.routines.queued)).toBeTruthy()
  await waitFor(() => expect(queries.getQueryState(['conversations'])?.isInvalidated).toBe(true))
})

test('a resume that meets a newer version offers the current version, and works after loading it', async () => {
  const paused = { ...routine, is_active: false, next_run_at: null as never, version: 3 }
  setup('/settings/routines/r1', [paused], request => {
    if (!request.url.endsWith('/routines/r1/resume')) return undefined
    // The routine was changed elsewhere: the editor's version 3 is stale, the list answers 4.
    current = [{ ...paused, version: 4 }]
    return requests.at(-1)!.body.expected_version === 4 ? Response.json({ ...paused, is_active: true, version: 5 })
      : Response.json({ detail: { code: 'routine_version_conflict', message: 'x' } }, { status: 409 })
  })
  fireEvent.click(await screen.findByRole('button', { name: de.routines.resume }))
  expect(await screen.findByText(de.routines.errors.routine_version_conflict)).toBeTruthy()
  // Another try with the version the editor holds would fail the same way, so none is offered.
  expect((screen.getByRole('button', { name: de.routines.resume }) as HTMLButtonElement).disabled).toBe(true)
  fireEvent.click(screen.getByRole('button', { name: de.routines.reload }))
  await waitFor(() => expect(screen.queryByText(de.routines.errors.routine_version_conflict)).toBeNull())
  await waitFor(() => expect((screen.getByRole('button', { name: de.routines.resume }) as HTMLButtonElement).disabled).toBe(false))
  fireEvent.click(screen.getByRole('button', { name: de.routines.resume }))
  expect(await screen.findByText(de.routines.resumedDone)).toBeTruthy()
  expect(requests.filter(request => request.path === '/routines/r1/resume').map(request => request.body.expected_version)).toEqual([3, 4])
  expect(screen.getByRole('button', { name: de.routines.pause })).toBeTruthy()
})

test('another failed action in the editor keeps its own notice and needs no reload', async () => {
  setup('/settings/routines/r1', [routine], request => request.url.endsWith('/routines/r1/run')
    ? Response.json({ detail: { code: 'routine_run_active', message: 'x' } }, { status: 409 }) : undefined)
  fireEvent.click(await screen.findByRole('button', { name: de.routines.runNow }))
  expect(await screen.findByText(de.routines.errors.routine_run_active)).toBeTruthy()
  expect(screen.queryByRole('button', { name: de.routines.reload })).toBeNull()
  expect((screen.getByRole('button', { name: de.routines.runNow }) as HTMLButtonElement).disabled).toBe(false)
})

test('the list is read again only while a run waits or runs', () => {
  const row = (status?: string) => ({ last_run: status ? { ...routine.last_run, status } : null }) as never
  expect(runPollInterval(undefined)).toBe(false)
  expect(runPollInterval([])).toBe(false)
  expect(runPollInterval([row(), row('done'), row('failed'), row('skipped')])).toBe(false)
  expect(runPollInterval([row('done'), row('queued')])).toBe(RUN_POLL_MS)
  expect(runPollInterval([row('running')])).toBe(RUN_POLL_MS)
})

test('the schedule in words covers every rule a routine can store, with its start time', () => {
  const summary = (rule: string, start = '2027-03-01T07:00', catalogue: Catalogue = de, locale: 'de' | 'en' = 'de') => scheduleSummary(catalogue, locale, start, rule)
  // The shapes the editor offers keep their short wording.
  expect(summary('FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR')).toBe('Montag bis Freitag um 07:00')
  expect(summary('FREQ=DAILY')).toBe('Jeden Tag um 07:00')
  // An hourly rule counts from its start, so the summary names it.
  expect(summary('FREQ=HOURLY;INTERVAL=4')).toBe('Alle 4 Stunden ab 07:00')
  expect(summary('FREQ=HOURLY')).toBe('Jede Stunde ab 07:00')
  expect(summary('FREQ=HOURLY;INTERVAL=48')).toBe('Alle 48 Stunden ab 07:00')
  // Rules the editor cannot show are still said in full.
  expect(summary('FREQ=WEEKLY;INTERVAL=2;BYDAY=MO')).toBe('Alle 2 Wochen am Mo. um 07:00')
  expect(summary('FREQ=MONTHLY;BYMONTHDAY=31')).toBe('Jeden Monat am 31. um 07:00')
  expect(summary('FREQ=MONTHLY;BYMONTHDAY=-1,1,15')).toBe('Jeden Monat am 1., 15., letzten Tag um 07:00')
  expect(summary('FREQ=MONTHLY;INTERVAL=3;BYMONTHDAY=-2')).toBe('Alle 3 Monate am 2.-letzten Tag um 07:00')
  expect(summary('FREQ=DAILY;INTERVAL=2')).toBe('Alle 2 Tage um 07:00')
  expect(summary('FREQ=DAILY;BYDAY=SA,SU')).toBe('Jeden Tag nur am Sa., So. um 07:00')
  expect(summary('FREQ=MONTHLY;BYDAY=FR')).toBe('Jeden Monat an jedem Fr. um 07:00')
  expect(summary('FREQ=MONTHLY;BYMONTHDAY=13;BYDAY=FR')).toBe('Jeden Monat am 13., nur am Fr. um 07:00')
  expect(summary('FREQ=MONTHLY;BYMONTHDAY=1;BYMONTH=1,7')).toBe('Jeden Monat am 1. um 07:00, nur im Januar, Juli')
  // A rule that names no day repeats the day it starts on: 1 March 2027 is a Monday.
  expect(summary('FREQ=WEEKLY')).toBe('Jede Woche am Mo. um 07:00')
  expect(summary('FREQ=WEEKLY;INTERVAL=3')).toBe('Alle 3 Wochen am Mo. um 07:00')
  expect(summary('FREQ=MONTHLY;INTERVAL=2', '2027-03-15T18:30')).toBe('Alle 2 Monate am 15. um 18:30')
  expect(summary('FREQ=WEEKLY;INTERVAL=2;BYDAY=MO', '2027-03-01T07:00', en, 'en')).toBe('Every 2 weeks on Mon at 07:00 AM')
  expect(summary('FREQ=MONTHLY;BYMONTHDAY=31,-1', '2027-03-01T07:00', en, 'en')).toBe('Every month on day 31, the last day at 07:00 AM')
  // Anything else is shown as it is stored, never as a bare label.
  // A weekly rule limited to days of the month names no weekday of its own.
  expect(summary('FREQ=WEEKLY;BYMONTHDAY=1')).toBe('Jede Woche nur am 1. um 07:00')
  expect(summary('FREQ=WEEKLY;BYMONTHDAY=1,-1;BYDAY=MO')).toBe('Jede Woche nur am 1., letzten Tag, nur am Mo. um 07:00')
  // The API reads leading zeros as numbers, so these are valid too.
  expect(summary('FREQ=MONTHLY;BYMONTHDAY=05;BYMONTH=03')).toBe('Jeden Monat am 5. um 07:00, nur im März')
  expect(summary('FREQ=DAILY;INTERVAL=007')).toBe('Alle 7 Tage um 07:00')
  expect(summary('FREQ=DAILY;INTERVAL=366')).toBe('Alle 366 Tage um 07:00')
  expect(summary('FREQ=HOURLY;INTERVAL=8784')).toBe('Alle 8784 Stunden ab 07:00')
  for (const rule of ['FREQ=YEARLY', 'FREQ=DAILY;BYSETPOS=1', 'FREQ=DAILY;INTERVAL=x', 'FREQ=DAILY;INTERVAL=367', 'FREQ=HOURLY;INTERVAL=8785', 'FREQ=MONTHLY;BYMONTHDAY=32', 'nonsense']) expect(summary(rule)).toBe(`Eigener Zeitplan (${rule})`)
  expect(summary('FREQ=DAILY', 'soon')).toBe('Eigener Zeitplan (FREQ=DAILY)')
  expect(parseRule('FREQ=MONTHLY;BYMONTHDAY=-1,15,1;BYMONTH=7,1')).toEqual({ frequency: 'MONTHLY', interval: 1, days: [], monthDays: [1, 15, -1], months: [1, 7] })
  expect(startText('2027-03-01T07:00', 'de', new Date('2027-01-05T12:00:00Z'))).toBe('Mo., 1.3., 07:00')
  expect(startText('2027-03-01T07:00', 'de', new Date('2026-12-25T12:00:00Z'))).toBe('Mo., 1.3.2027, 07:00')
})

test('a stored schedule of another shape is said in words in the list and in the editor', async () => {
  setup('/settings/routines', [{ ...routine, rrule: 'FREQ=WEEKLY;INTERVAL=2;BYDAY=MO' }])
  expect(await screen.findByText('Alle 2 Wochen am Mo. um 07:00 · Europe/Berlin')).toBeTruthy()
  expect(screen.queryByText(/Eigener Zeitplan/)).toBeNull()
})

test('saving needs a name and a prompt, and chosen accounts are saved as chosen', async () => {
  setup('/settings/routines/new')
  const save = await screen.findByRole('button', { name: de.routines.save }) as HTMLButtonElement
  expect(save.disabled).toBe(true)
  fireEvent.change(screen.getByLabelText(de.routines.name), { target: { value: 'Abend' } })
  fireEvent.change(screen.getByLabelText(de.routines.prompt), { target: { value: 'Was war heute?' } })
  expect(save.disabled).toBe(false)
  fireEvent.click(screen.getByRole('switch', { name: de.routines.allAccounts }))
  // Choosing specific accounts starts from all of them; one is taken off again.
  fireEvent.click(await screen.findByRole('button', { name: 'Privat' }))
  expect(screen.queryByText(de.routines.accountsNone)).toBeNull()
  fireEvent.click(save)
  await waitFor(() => expect(requests.find(request => request.method === 'POST' && request.path === '/routines')?.body.account_ids).toEqual(['a2']))
})

test('a routine without a mail account can be saved, and the editor says what that means', async () => {
  setup('/settings/routines/new')
  const save = await screen.findByRole('button', { name: de.routines.save }) as HTMLButtonElement
  fireEvent.change(screen.getByLabelText(de.routines.name), { target: { value: 'Aufgaben' } })
  fireEvent.change(screen.getByLabelText(de.routines.prompt), { target: { value: 'Was ist fällig?' } })
  fireEvent.click(screen.getByRole('switch', { name: de.routines.allAccounts }))
  await screen.findByRole('button', { name: 'Privat' })
  for (const name of ['Privat', 'Arbeit']) fireEvent.click(screen.getByRole('button', { name }))
  // No account is a selection: the routine reads tasks and calendars only.
  expect(screen.getByText(de.routines.accountsNone)).toBeTruthy()
  expect(save.disabled).toBe(false)
  fireEvent.click(save)
  await waitFor(() => expect(requests.find(request => request.method === 'POST' && request.path === '/routines')?.body.account_ids).toEqual([]))
})

const isChatSettings = (request: Request) => new URL(request.url).pathname === '/api/v1/settings/chat'

test('with an empty chat grant a routine without a mail account is created, changed, paused, resumed, run and deleted', async () => {
  // Nothing is granted to the chat: no account can be chosen, and a routine for tasks needs none.
  const noGrant = (request: Request) => isChatSettings(request) ? Response.json({ account_ids: [], version: 1 }) : undefined
  const router = setup('/settings/routines/new', [], noGrant)
  const save = await screen.findByRole('button', { name: de.routines.save }) as HTMLButtonElement
  fireEvent.change(screen.getByLabelText(de.routines.name), { target: { value: 'Aufgaben' } })
  fireEvent.change(screen.getByLabelText(de.routines.prompt), { target: { value: 'Was ist fällig?' } })
  fireEvent.click(screen.getByRole('switch', { name: de.routines.allAccounts }))
  expect(await screen.findByText(de.routines.accountsNone)).toBeTruthy()
  expect(screen.queryByRole('button', { name: 'Privat' })).toBeNull()
  expect(save.disabled).toBe(false)
  fireEvent.click(save)
  await waitFor(() => expect(requests.find(request => request.method === 'POST' && request.path === '/routines')?.body).toMatchObject({ account_ids: [], task_source: 'none' }))
  await waitFor(() => expect(router.state.location.pathname).toBe('/settings/routines'))
  cleanup()

  // The stored routine without an account stays editable in every way.
  const stored = { ...routine, account_ids: [] as string[] | null, task_source: 'all' }
  setup('/settings/routines/r1', [stored as never], noGrant)
  const name = await screen.findByLabelText(de.routines.name)
  expect(screen.getByText(de.routines.accountsNone)).toBeTruthy()
  fireEvent.change(name, { target: { value: 'Aufgabenlage' } })
  const saveEdit = screen.getByRole('button', { name: de.routines.save }) as HTMLButtonElement
  expect(saveEdit.disabled).toBe(false)
  fireEvent.click(saveEdit)
  await waitFor(() => expect(requests.find(request => request.method === 'PATCH')?.body).toEqual({ expected_version: 1, name: 'Aufgabenlage' }))
  expect(await screen.findByText(de.routines.saved)).toBeTruthy()
  fireEvent.click(screen.getByRole('button', { name: de.routines.pause }))
  expect(await screen.findByText(de.routines.pausedDone)).toBeTruthy()
  fireEvent.click(screen.getByRole('button', { name: de.routines.resume }))
  expect(await screen.findByText(de.routines.resumedDone)).toBeTruthy()
  fireEvent.click(screen.getByRole('button', { name: de.routines.runNow }))
  expect(await screen.findByText(de.routines.queued)).toBeTruthy()
  fireEvent.click(screen.getByRole('button', { name: de.routines.remove }))
  fireEvent.click(within(await screen.findByRole('dialog')).getByRole('button', { name: de.routines.remove }))
  await waitFor(() => expect(requests.some(request => request.method === 'DELETE')).toBe(true))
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

test('a pause that meets a routine changed elsewhere raises a conflict, and the outdated draft is never saved over it', async () => {
  const elsewhere = { ...routine, name: 'Anderswo geändert', version: 2 }
  setup('/settings/routines/r1', [routine], request => {
    if (!request.url.endsWith('/routines/r1/pause')) return undefined
    // The other tab renamed the routine; the pause lands on top of that and answers its result.
    current = [{ ...elsewhere, is_active: false, version: 3 }]
    return Response.json({ ...elsewhere, is_active: false, next_run_at: null, version: 3 })
  })
  fireEvent.change(await screen.findByLabelText(de.routines.name), { target: { value: 'Abendlage' } })
  fireEvent.click(screen.getByRole('button', { name: de.routines.pause }))
  expect(await screen.findByText(de.routines.errors.routine_version_conflict)).toBeTruthy()
  // The editor does not adopt version 3 with the draft it made from version 1.
  expect((screen.getByRole('button', { name: de.routines.save }) as HTMLButtonElement).disabled).toBe(true)
  fireEvent.submit(screen.getByRole('button', { name: de.routines.save }).closest('form')!)
  expect(requests.some(request => request.method === 'PATCH')).toBe(false)
  // Loading the current version drops the draft and shows what the other tab saved.
  fireEvent.click(screen.getByRole('button', { name: de.routines.reload }))
  await waitFor(() => expect((screen.getByLabelText(de.routines.name) as HTMLInputElement).value).toBe('Anderswo geändert'))
  expect(screen.queryByText(de.routines.errors.routine_version_conflict)).toBeNull()
})

test('a pause that changed only the state is adopted, and the draft is saved with the new version', async () => {
  setup('/settings/routines/r1')
  fireEvent.change(await screen.findByLabelText(de.routines.name), { target: { value: 'Abendlage' } })
  fireEvent.click(screen.getByRole('button', { name: de.routines.pause }))
  expect(await screen.findByText(de.routines.pausedDone)).toBeTruthy()
  expect(screen.queryByText(de.routines.errors.routine_version_conflict)).toBeNull()
  fireEvent.click(screen.getByRole('button', { name: de.routines.save }))
  await waitFor(() => expect(requests.find(request => request.method === 'PATCH')?.body).toEqual({ expected_version: 2, name: 'Abendlage' }))
})

test('Run now cancels a stale list read before showing the queued run and polls through a failed refresh', async () => {
  const queued = { ...routine.last_run, id: 'run2', origin: 'manual', status: 'queued', conversation_id: null as never, finished_at: null as never }
  const stale = Promise.withResolvers<Response>()
  let reads = 0
  let staleSignal: AbortSignal | undefined
  setup('/settings/routines', [routine], request => {
    const path = new URL(request.url).pathname
    if (path.endsWith('/routines/r1/run')) return Response.json(queued, { status: 202 })
    if (request.method === 'GET' && path.endsWith('/routines')) {
      reads += 1
      // The first read shows the page. A background read is still in flight when Run now returns.
      if (reads === 2) {
        staleSignal = request.signal
        return stale.promise
      }
      if (reads === 3) return Response.json({ detail: { code: 'unavailable', message: 'x' } }, { status: 503 })
      if (reads > 3) return Response.json([{ ...routine, last_run: { ...routine.last_run, id: 'run2', origin: 'manual', conversation_id: 'c2' } }])
    }
    return undefined
  })
  const button = await screen.findByRole('button', { name: de.routines.runNow })
  const background = queries.refetchQueries({ queryKey: ['routines'], exact: true })
  await waitFor(() => expect(staleSignal?.aborted).toBe(false))
  const abortedAtWrite: (boolean | undefined)[] = []
  const unsubscribe = queries.getQueryCache().subscribe(event => {
    if (event.type !== 'updated' || event.action.type !== 'success') return
    const data = event.query.state.data as typeof routine[] | undefined
    if (data?.[0]?.last_run.status === 'queued') abortedAtWrite.push(staleSignal?.aborted)
  })
  fireEvent.click(button)
  expect(await screen.findByText(de.routines.queued)).toBeTruthy()
  unsubscribe()
  stale.resolve(Response.json([routine]))
  await background
  expect(abortedAtWrite).toEqual([true])
  await waitFor(() => expect(reads).toBe(3))
  // The failed read left the queued run on the page, so the list is read again until it has ended.
  expect(await screen.findByText(/Letzter Lauf: wartet/)).toBeTruthy()
  await waitFor(() => expect(screen.getByRole('link', { name: de.routines.openConversation }).getAttribute('href')).toBe('/chat/c2'), { timeout: RUN_POLL_MS + 2500 })
}, RUN_POLL_MS + 6000)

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
