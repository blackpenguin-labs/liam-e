// i18n-exempt: synthetic API fixtures.
import { afterEach, expect, mock, setSystemTime, test } from 'bun:test'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { client as api } from '../api/generated/client.gen'
import type { TaskCreate } from '../api/generated/types.gen'
import { TaskForm } from './TaskForm'

const originalFetch = globalThis.fetch, originalConfig = api.getConfig()
afterEach(() => { cleanup(); setSystemTime(); globalThis.fetch = originalFetch; api.setConfig(originalConfig) })

test('the mail picker caps the search before loading results', async () => {
  api.setConfig({ baseUrl: 'https://api.example.test' })
  const searches: (string | null)[] = []
  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const request = input instanceof Request ? input : new Request(input, init)
    searches.push(new URL(request.url).searchParams.get('q'))
    return Response.json({ items: [], next_cursor: null })
  }) as typeof fetch
  const query = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  render(<QueryClientProvider client={query}><TaskForm busy={false} save={() => {}} /></QueryClientProvider>)
  fireEvent.click(screen.getByRole('button', { name: 'Quellmail auswählen' }))
  const input = screen.getByLabelText('Mails suchen') as HTMLInputElement
  fireEvent.change(input, { target: { value: 'x'.repeat(501) } })
  expect(input.value).toBe('x'.repeat(500))
  await waitFor(() => expect(searches).toContain('x'.repeat(500)))
  expect(searches).not.toContain('x'.repeat(501))
})

test('weekdays are independently selectable chips', () => {
  const query = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  render(<QueryClientProvider client={query}><TaskForm busy={false} save={() => {}} /></QueryClientProvider>)
  fireEvent.click(screen.getByRole('button', { name: 'Wiederholung' }))
  fireEvent.click(screen.getByRole('menuitemradio', { name: 'Benutzerdefiniert' }))
  fireEvent.click(screen.getByRole('button', { name: 'Rhythmus' }))
  fireEvent.click(screen.getByRole('menuitemradio', { name: 'Wöchentlich' }))
  const monday = screen.getByRole('button', { name: 'Mo.' })
  const tuesday = screen.getByRole('button', { name: 'Di.' })
  fireEvent.click(monday); fireEvent.click(tuesday)
  expect(monday.getAttribute('aria-pressed')).toBe('true')
  expect(tuesday.getAttribute('aria-pressed')).toBe('true')
  fireEvent.click(monday)
  expect(monday.getAttribute('aria-pressed')).toBe('false')
  expect(tuesday.getAttribute('aria-pressed')).toBe('true')
})

test('invalid time zones show an explanation and prevent saving', () => {
  const query = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  render(<QueryClientProvider client={query}><TaskForm busy={false} save={() => { throw new Error('unexpected save') }} /></QueryClientProvider>)
  fireEvent.change(screen.getByLabelText('Zeitzone'), { target: { value: 'Invalid/Zone' } })
  expect(screen.getByText(/Gib eine gültige Zeitzone ein/)).toBeTruthy()
  expect((screen.getByRole('button', { name: 'Aufgabe speichern' }) as HTMLButtonElement).disabled).toBe(true)
})

test('the form renders and accepts a zone without Intl.supportedValuesOf', () => {
  const intl = Intl as { supportedValuesOf?: unknown }, original = intl.supportedValuesOf
  intl.supportedValuesOf = undefined
  try {
    const query = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    render(<QueryClientProvider client={query}><TaskForm busy={false} save={() => {}} /></QueryClientProvider>)
    fireEvent.change(screen.getByLabelText('Zeitzone'), { target: { value: 'Europe/Berlin' } })
    expect(screen.queryByText(/Gib eine gültige Zeitzone ein/)).toBeNull()
  } finally { intl.supportedValuesOf = original }
})

test.each([
  [new Date(2026, 11, 31, 12), 'Fr., 1.1.2027', 'Sa., 2.1.2027'],
  [new Date(2027, 0, 1, 12), 'Fr., 1.1.', 'Sa., 2.1.'],
] as const)('late preview cannot replace a newer schedule and failed save preserves inputs on %s', async (now, olderDue, newerDue) => {
  setSystemTime(now)
  api.setConfig({ baseUrl: 'https://api.example.test' })
  const pending: { start: string; resolve: (response: Response) => void }[] = []
  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const req = input instanceof Request ? input : new Request(input, init)
    const body = await req.clone().json() as { start: string }
    return await new Promise<Response>(resolve => pending.push({ start: body.start, resolve }))
  }) as typeof fetch
  const query = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const save = mock((_body: TaskCreate) => {})
  const view = render(<QueryClientProvider client={query}><TaskForm busy={false} save={save} /></QueryClientProvider>)
  fireEvent.change(screen.getByLabelText('Titel'), { target: { value: 'Plan prüfen' } })
  fireEvent.change(screen.getByLabelText('Erstes Datum'), { target: { value: '2027-01-01' } })
  await waitFor(() => expect(pending.length).toBe(1))
  fireEvent.change(screen.getByLabelText('Erstes Datum'), { target: { value: '2027-01-02' } })
  await waitFor(() => expect(pending.length).toBe(2))
  const older = pending[0]!, newer = pending[1]!
  expect([older.start, newer.start]).toEqual(['2027-01-01', '2027-01-02'])
  const schedule = within(screen.getByRole('region', { name: 'Nächste Fälligkeiten' }))
  const saveButton = screen.getByRole<HTMLButtonElement>('button', { name: 'Aufgabe speichern' })
  expect(saveButton.disabled).toBe(true)
  const answer = (value: string) => Response.json({ occurrences: [value], exceptions: [], through: value, complete: true })
  await act(async () => newer.resolve(answer(newer.start)))
  await schedule.findByText(newerDue)
  await act(async () => older.resolve(answer(older.start)))
  expect(schedule.queryByText(olderDue)).toBeNull()
  expect(schedule.getByText(newerDue)).toBeTruthy()
  fireEvent.click(saveButton)
  expect(save).toHaveBeenCalledTimes(1)
  expect(save.mock.calls[0]?.[0]).toMatchObject({ title: 'Plan prüfen', start: '2027-01-02' })
  view.rerender(<QueryClientProvider client={query}><TaskForm busy={false} save={save} error="Nicht gespeichert" /></QueryClientProvider>)
  expect((screen.getByLabelText('Titel') as HTMLInputElement).value).toBe('Plan prüfen')
  expect((screen.getByLabelText('Erstes Datum') as HTMLInputElement).value).toBe('2027-01-02')
  expect(screen.getByText('Nicht gespeichert')).toBeTruthy()
})
