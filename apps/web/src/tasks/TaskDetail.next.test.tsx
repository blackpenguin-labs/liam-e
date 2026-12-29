// i18n-exempt: synthetic API data and paths.
import { afterEach, beforeEach, expect, setSystemTime, test } from 'bun:test'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { createMemoryHistory, createRootRoute, createRoute, createRouter, Outlet, RouterProvider } from '@tanstack/react-router'
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { client as api } from '../api/generated/client.gen'
import { de } from '../i18n/de'
import { formatTaskDue, formatTaskDueRange } from './format'
import { TaskDetail } from './TaskDetail'
import { taskWindow } from './window'

const originalFetch = globalThis.fetch, originalConfig = api.getConfig()
beforeEach(() => { setSystemTime(new Date('2027-03-03T10:00:00Z')) })
afterEach(() => { cleanup(); setSystemTime(); globalThis.fetch = originalFetch; api.setConfig(originalConfig) })

const series = { id: 'daily', title: 'Post prüfen', description: '', source_message_id: null, source_account_id: null, version: 3, archived: false, complete: true, schedule: { id: 'rev', version: 1, start_local: '2026-11-01', timezone: 'UTC', rrule: 'FREQ=DAILY' } }
const due = (id: string, day: string, status = 'open') => ({ id, series_id: 'daily', revision_id: 'rev', occurrence_key: day, due_local: day, due_at: null, status, version: 2 })
// A long completed history: the first history page holds no open due date.
const history = Array.from({ length: 100 }, (_, index) => due(`c${index}`, `2026-11-${String(1 + (index % 28)).padStart(2, '0')}`, 'completed'))

function setup(open: ReturnType<typeof due>[], complete = true) {
  api.setConfig({ baseUrl: 'https://api.example.test' })
  const reads: URLSearchParams[] = [], posts: { path: string; body: unknown }[] = []
  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const req = input instanceof Request ? input : new Request(input, init), url = new URL(req.url)
    if (url.pathname.endsWith('/reconcile')) return Response.json({ revision_id: 'rev', cursor: 'cursor', target: '2027-04-02T00:00:00Z', complete: true })
    if (req.method === 'POST') { posts.push({ path: url.pathname, body: await req.clone().json() }); return Response.json({ ...open[0], status: 'completed', version: 3 }) }
    reads.push(url.searchParams)
    const window = { due_from: url.searchParams.get('due_from'), due_to: url.searchParams.get('due_to') }
    if (url.searchParams.get('status') === 'open') return Response.json({ window, series: { ...series, complete }, occurrences: { items: open.slice(0, Number(url.searchParams.get('limit'))), next_cursor: null } })
    return Response.json({ window, series: { ...series, complete }, occurrences: { items: history, next_cursor: 'more' } })
  }) as typeof fetch
  const query = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const root = createRootRoute({ component: () => <QueryClientProvider client={query}><Outlet /></QueryClientProvider> })
  const detail = createRoute({ getParentRoute: () => root, path: '/tasks/$taskId', component: () => <TaskDetail id="daily" /> })
  const router = createRouter({ routeTree: root.addChildren([detail]), history: createMemoryHistory({ initialEntries: ['/tasks/daily'] }) })
  render(<RouterProvider router={router} />)
  return { reads, posts }
}
const nextBlock = async () => (await screen.findByRole('heading', { name: de.tasks.nextDue })).closest('section') as HTMLElement
const range = () => { const window = taskWindow(new Date()); return formatTaskDueRange(window.due_from, window.due_to).join(' – ') }

test('the next due date comes from its own open read, not from the first history page', async () => {
  const { reads, posts } = setup([due('o1', '2027-03-04')])
  const block = await nextBlock()
  await within(block).findByText(formatTaskDue('2027-03-04'))
  const open = reads.find(params => params.get('status') === 'open')!
  expect(open.get('limit')).toBe('1')
  expect({ due_from: open.get('due_from'), due_to: open.get('due_to') }).toEqual(taskWindow(new Date()))
  fireEvent.click(within(block).getByRole('button', { name: de.tasks.complete }))
  await waitFor(() => expect(posts).toEqual([{ path: '/api/v1/tasks/occurrences/o1/complete', body: { version: 2 } }]))
})

test('changing the history period updates the shown range and keeps the same next due date', async () => {
  const { reads } = setup([due('o1', '2027-03-04')])
  await within(await nextBlock()).findByText(formatTaskDue('2027-03-04'))
  fireEvent.click(screen.getByRole('button', { name: de.tasks.previousPeriod }))
  const earlier = taskWindow(new Date(), -1)
  await screen.findByText(de.tasks.duePeriod(...formatTaskDueRange(earlier.due_from, earlier.due_to)))
  expect(reads.some(params => !params.get('status') && params.get('due_from') === earlier.due_from)).toBe(true)
  expect(within(await nextBlock()).getByText(formatTaskDue('2027-03-04'))).toBeTruthy()
  expect(new Set(reads.filter(params => params.get('status') === 'open').map(params => params.get('due_from'))).size).toBe(1)
})

test('without an open due date the block names the checked dates and offers no actions', async () => {
  setup([])
  const block = await nextBlock()
  expect(await within(block).findByText(de.tasks.noNextDue(range()))).toBeTruthy()
  expect(within(block).queryByRole('button', { name: de.tasks.complete })).toBeNull()
})

test('while due dates are still being added the block claims nothing', async () => {
  setup([], false)
  const block = await nextBlock()
  await within(block).findByText(`${de.tasks.incomplete} ${range()}`)
  expect(within(block).queryByText(de.tasks.noNextDue(range()))).toBeNull()
})
