import { afterEach, expect, mock, spyOn, test } from 'bun:test'
import { QueryClient, QueryClientProvider, useQuery } from '@tanstack/react-query'
import { createMemoryHistory, createRootRoute, createRouter, RouterContextProvider, RouterProvider } from '@tanstack/react-router'
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { useState, type ReactNode } from 'react'
import * as sdk from '../api/generated/sdk.gen'
import type { CandidateOut, ChatMessageOut, ProposalResult } from '../api/generated/types.gen'
import { de } from '../i18n/de'
import { I18nProvider } from '../i18n/I18n'
import { startText } from '../settings/routineText'
import { ProposalCard } from './ProposalCard'
import { distinctLabels } from './RoutineProposal'
import { ChatSessionProvider, useChatSession } from './session'

const cardRoot = createRootRoute()
function TestRouter({ children }: { children: ReactNode }) {
  const [router] = useState(() => createRouter({ routeTree: cardRoot, history: createMemoryHistory({ initialEntries: ['/'] }) }))
  return <RouterContextProvider router={router}><ChatSessionProvider>{children}</ChatSessionProvider></RouterContextProvider>
}
// Every card restarts from its conversation, so the conversation can have a saved account focus.
function testClient() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } })
  client.setQueryData(['conversations'], [{ id: 'c', title: 'Test', account_scope_json: JSON.stringify({ account_ids: ['a'], selection: 'a' }) }])
  return client
}

function message(status = 'pending', result?: ProposalResult): ChatMessageOut {
  return { id: 'p', conversation_id: 'c', role: 'proposal', content: '', tool_name: '', created_at: '', extras: {}, stopped: false, proposal_status: status, proposal: { kind: 'unsubscribe', reason: 'Nicht mehr gelesen.', items: [{ id: 'a', kind: 'sender', title: 'Alpha', subtitle: '12 Mails', method: 'post' }, { id: 'b', kind: 'sender', title: 'Beta', subtitle: '2 Mails', method: 'manual' }], result } }
}
function StartProbe() {
  const { composerTexts } = useChatSession()
  return <div data-testid="start" data-draft={composerTexts.new ?? ''} />
}
function TypeDraft() {
  const { setComposerText } = useChatSession()
  return <button onClick={() => setComposerText('c', 'Noch offen')}>type</button>
}
function setup(initial: ChatMessageOut, clock?: { now: () => number; setTimeout: (fn: () => void, ms: number) => ReturnType<typeof setTimeout>; clearTimeout: (id: ReturnType<typeof setTimeout>) => void }, loadHistory?: () => Promise<ChatMessageOut[]>, locale: 'de' | 'en' = 'de') {
  const client = testClient()
  client.setQueryData(['history', 'c'], [initial])
  function Page() {
    const { data } = useQuery({ queryKey: ['history', 'c'], queryFn: loadHistory ?? (async () => client.getQueryData<ChatMessageOut[]>(['history', 'c']) ?? []), staleTime: Infinity })
    return <><ProposalCard message={data![0]!} clock={clock} /><TypeDraft /><StartProbe /></>
  }
  const root = createRootRoute({ component: () => <QueryClientProvider client={client}><I18nProvider locale={locale}><ChatSessionProvider><Page /></ChatSessionProvider></I18nProvider></QueryClientProvider> })
  const router = createRouter({ routeTree: root, history: createMemoryHistory({ initialEntries: ['/'] }) })
  render(<RouterProvider router={router} />)
  return client
}
afterEach(() => { cleanup(); mock.restore() })

test('a pending proposal shows its position, then reports any skipped cards on cancellation', async () => {
  const result = { ...message('cancelled'), skipped_proposals: 1 }
  spyOn(sdk, 'chatProposalCancel').mockResolvedValue({ data: result } as never)
  setup({ ...message(), queue_position: 1, queue_total: 3 })
  expect(await screen.findByText('Vorschlag 1 von 3')).toBeTruthy()
  fireEvent.click(screen.getByRole('button', { name: 'Abbrechen' }))
  expect(await screen.findByText(de.proposal.cancelled)).toBeTruthy()
  expect(screen.getByText(de.proposal.skippedProposals(1))).toBeTruthy()
  expect(screen.queryByText('Vorschlag 1 von 3')).toBeNull()
})

test('a replacement is distinct from an owner cancellation and has no confirmation', async () => {
  setup(message('replaced'))
  expect(await screen.findByText(de.proposal.replaced)).toBeTruthy()
  expect(screen.queryByText(de.proposal.cancelled)).toBeNull()
  expect(screen.queryByRole('button', { name: 'Abbrechen' })).toBeNull()
})

test.each([0, 1, 2])('a new proposal reports %i discarded waiting cards', async discarded_proposals => {
  setup({ ...message(), discarded_proposals })
  expect(await screen.findByRole('button', { name: 'Abbrechen' })).toBeTruthy()
  const notice = screen.queryByText(/wartender Vorschlag verworfen|wartende Vorschläge verworfen/)
  expect(notice?.textContent ?? null).toBe(
    discarded_proposals === 0 ? null : discarded_proposals === 1 ? '1 wartender Vorschlag verworfen.' : '2 wartende Vorschläge verworfen.',
  )
})

test('a lost confirmation response locks the card until history reports the result', async () => {
  const confirm = spyOn(sdk, 'chatProposalConfirm').mockRejectedValue(new TypeError('Network error'))
  let finishHistory!: (rows: ChatMessageOut[]) => void
  const loadHistory = mock(() => new Promise<ChatMessageOut[]>(resolve => { finishHistory = resolve }))
  setup(message(), undefined, loadHistory)
  const button = await screen.findByRole<HTMLButtonElement>('button', { name: '2 abbestellen und archivieren' })
  const cancel = screen.getByRole<HTMLButtonElement>('button', { name: 'Abbrechen' })

  fireEvent.click(button)
  expect(await screen.findByText('Ich prüfe, was mit dem Vorschlag passiert ist …')).toBeTruthy()
  expect(loadHistory).toHaveBeenCalledTimes(1)
  expect(button.disabled).toBe(true)
  expect(cancel.disabled).toBe(true)
  fireEvent.click(button)
  expect(confirm).toHaveBeenCalledTimes(1)

  await act(async () => { finishHistory([message('done', { done: 2 })]) })
  expect(await screen.findByText('2 Abmeldungen angefragt.')).toBeTruthy()
  expect(screen.queryByRole('button', { name: '2 abbestellen und archivieren' })).toBeNull()
})

test('an unavailable history keeps the card locked until a status retry finds it pending', async () => {
  spyOn(sdk, 'chatProposalConfirm').mockRejectedValue('Bad Gateway')
  const loadHistory = mock(async () => [message()]).mockRejectedValueOnce(new TypeError('Network error'))
  setup(message(), undefined, loadHistory)
  const button = await screen.findByRole<HTMLButtonElement>('button', { name: '2 abbestellen und archivieren' })

  fireEvent.click(button)
  const retry = await screen.findByRole('button', { name: 'Stand erneut prüfen' })
  expect(button.disabled).toBe(true)

  fireEvent.click(retry)
  await waitFor(() => expect(button.disabled).toBe(false))
  expect(loadHistory).toHaveBeenCalledTimes(2)
  expect(screen.getByText(de.proposal.statusUnchanged)).toBeTruthy()
})

test.each(['done', 'partial'])('a later history refetch recovers %s after a failed status check', async status => {
  const confirm = spyOn(sdk, 'chatProposalConfirm').mockRejectedValue(new TypeError('Network error'))
  const settled = message(status, { done: 1, undo_action_ids: ['archive'] })
  const loadHistory = mock(async () => [settled]).mockRejectedValueOnce(new TypeError('Network error'))
  const clock = steppedClock(CLAIMED)
  const client = setup(message(), clock, loadHistory)
  const invalidate = spyOn(client, 'invalidateQueries')
  fireEvent.click(await screen.findByRole('button', { name: '2 abbestellen und archivieren' }))
  const retry = await screen.findByRole('button', { name: de.proposal.retryStatusCheck })

  // Optimistic cache updates cannot settle an unknown outcome.
  act(() => { client.setQueryData(['history', 'c'], [message()]) })
  expect(retry.isConnected).toBe(true)
  await clock.advance(3_000)
  expect(await screen.findByRole('button', { name: de.proposal.undo })).toBeTruthy()
  expect(screen.queryByRole('button', { name: de.proposal.retryStatusCheck })).toBeNull()
  expect(document.activeElement?.classList.contains('le-proposal-outcome')).toBe(true)
  expect(invalidate).toHaveBeenCalledWith({ queryKey: ['messages'] })
  expect(confirm).toHaveBeenCalledTimes(1)
})

test('a coded confirmation refusal keeps its message and leaves the card usable', async () => {
  spyOn(sdk, 'chatProposalConfirm').mockRejectedValue({ detail: { code: 'proposal_context_revoked' } })
  const loadHistory = mock(async () => [message()])
  setup(message(), undefined, loadHistory)
  const button = await screen.findByRole<HTMLButtonElement>('button', { name: '2 abbestellen und archivieren' })

  fireEvent.click(button)
  expect(await screen.findByText('Dieser Vorschlag stammt aus einem widerrufenen Kontext. Starte eine neue Unterhaltung.')).toBeTruthy()
  expect(screen.getByRole('button', { name: 'Neue Unterhaltung' })).toBeTruthy()
  expect(button.disabled).toBe(false)
  expect(loadHistory).not.toHaveBeenCalled()
})

test('a sender search counts selected emails and confirms only checked addresses', async () => {
  const initial: ChatMessageOut = {
    ...message(), proposal: {
      kind: 'archive', reason: 'Ältere Berichte', items: [],
      search: {
        accounts: { a: 'mail@example.org' }, folder: 'INBOX', query: '', match_count: 61, unread_only: true,
        sender_counts: { 'bulk@example.org': 60, 'news@example.org': 1 }, overview_total: 64,
      },
    },
  }
  const confirm = spyOn(sdk, 'chatProposalConfirm').mockResolvedValue({ data: {
    ...initial, proposal_status: 'done', proposal: { ...initial.proposal!, result: { done: 60, undo_action_ids: ['undo'] } },
  } } as never)
  setup(initial)
  expect(await screen.findByRole('heading', { name: '61 Mails archivieren?' })).toBeTruthy()
  expect(screen.getByText(/2 von 64 Absendern aus der Übersicht/)).toBeTruthy()
  expect(screen.getByText(de.proposal.search.unread)).toBeTruthy()
  expect(screen.getByText(de.proposal.search.protectedSenders)).toBeTruthy()
  const bulk = screen.getByRole('checkbox', { name: /bulk@example\.org.*60 Mails/ })
  fireEvent.click(screen.getByRole('checkbox', { name: /news@example\.org.*1 Mail/ }))
  fireEvent.click(bulk)
  expect(screen.getByRole<HTMLButtonElement>('button', { name: '0 archivieren' }).disabled).toBe(true)
  expect(confirm).not.toHaveBeenCalled()
  fireEvent.click(bulk)
  fireEvent.click(screen.getByRole('button', { name: '60 archivieren' }))
  expect(confirm.mock.calls[0]?.[0]?.body).toEqual({ selected_ids: [], acknowledge: 'search', selected_senders: ['bulk@example.org'] })
  expect(await screen.findByRole('button', { name: 'Rückgängig' })).toBeTruthy()
})

test('a search card shows the preview, polls for progress and reports a partial result', async () => {
  const initial: ChatMessageOut = {
    ...message(), proposal: {
      kind: 'archive', reason: 'Monatliche Abrechnungen',
      search: { accounts: { a: 'mail@example.org' }, folder: 'INBOX', query: 'Abrechnung', match_count: 270 },
      items: [{ id: 'preview', kind: 'mail', title: 'Abrechnung im März', subtitle: 'Mailversand' }],
    },
  }
  const running: ChatMessageOut = {
    ...initial, proposal_status: 'running',
    proposal: { ...initial.proposal!, result: { done: 50, search_progress: { processed: 50, total: 272, skipped: 0 } } },
  }
  const done: ChatMessageOut = {
    ...initial, proposal_status: 'partial',
    proposal: { ...initial.proposal!, result: {
      done: 220, failed: Array.from({ length: 50 }, (_, index) => ({ id: String(index), code: 'action_failed' })),
      search_progress: { processed: 272, total: 272, skipped: 2 },
      undo_action_ids: Array.from({ length: 220 }, (_, index) => `action-${index}`),
    } },
  }
  let history = initial
  let poll: (() => void) | undefined
  let finish: (value: { data: ChatMessageOut }) => void = () => {}
  const confirm = spyOn(sdk, 'chatProposalConfirm').mockImplementation((() => new Promise(resolve => { finish = resolve })) as never)
  const undo = spyOn(sdk, 'mailActionsUndo').mockResolvedValue({ data: { expired: [], failed: [], skipped: [] } } as never)
  const clock = {
    now: () => 0,
    setTimeout: (callback: () => void, delay: number): ReturnType<typeof setTimeout> => {
      if (delay === 3_000) poll = callback
      return 1 as unknown as ReturnType<typeof setTimeout>
    },
    clearTimeout: () => {},
  }
  setup(initial, clock, async () => [history])
  expect(await screen.findByRole('heading', { name: '270 Mails archivieren?' })).toBeTruthy()
  expect(screen.getByText('Abrechnung im März')).toBeTruthy()
  expect(screen.getByText('Suchtext „Abrechnung“')).toBeTruthy()
  expect(screen.queryByRole('checkbox')).toBeNull()
  fireEvent.click(screen.getByRole('button', { name: 'Auf alle Treffer anwenden' }))
  expect(confirm.mock.calls[0]?.[0]?.body).toEqual({ selected_ids: [], acknowledge: 'search' })
  expect(poll).toBeDefined()
  history = running
  await act(async () => { poll?.() })
  expect((await screen.findByRole('status')).textContent).toContain('50 von 272 bearbeitet')
  history = done
  await act(async () => { finish({ data: done }) })
  expect(await screen.findByText(/220 Mails archiviert.*50 ließen sich nicht archivieren.*2 Mails passten/)).toBeTruthy()
  fireEvent.click(screen.getByRole('button', { name: 'Rückgängig' }))
  await waitFor(() => expect(undo.mock.calls.map(([call]) => call?.body?.action_ids.length)).toEqual([200, 20]))
})

async function setupConfirmed(done: ChatMessageOut, clock?: Parameters<typeof setup>[1]) {
  spyOn(sdk, 'chatProposalConfirm').mockImplementation((async () => ({ data: done })) as never)
  const client = setup(message(), clock)
  fireEvent.click(await screen.findByRole('button', { name: '2 abbestellen und archivieren' }))
  await screen.findByRole('button', { name: 'Rückgängig' })
  return client
}

function preferenceCard() {
  const card = message()
  card.proposal = { kind: 'preference', reason: '', items: [], preference: { candidate_id: 'candidate' } }
  return card
}
function preferenceCandidate(): CandidateOut {
  return { id: 'candidate', conversation_id: 'c', source_message_id: 'user', source_text: 'Merke dir: Antworte kurz.', key: 'answer_length', scope: '*', account_name: null, value: 'Kurz', status: 'pending', proposal_id: 'p', expected_version: 1, expected_revision_id: 'revision-1', previous_value: 'Ausführlich', current_value: 'Ausführlich', current_version: 1, current_revision_id: 'revision-1', use_preferences: false }
}

test('preference replacement uses a typed decision once, preserves opt-out and focuses the result', async () => {
  const initial = preferenceCard()
  spyOn(sdk, 'preferenceCandidatesList').mockResolvedValue({ data: [preferenceCandidate()] } as never)
  const confirm = spyOn(sdk, 'chatProposalConfirm').mockResolvedValue({ data: { ...initial, proposal_status: 'done', proposal: { ...initial.proposal, result: { done: 1, preference_outcome: 'saved', preferences_enabled: false } } } } as never)
  const settings = spyOn(sdk, 'settingsUpdate')
  const client = setup(initial), invalidate = spyOn(client, 'invalidateQueries')
  expect(await screen.findByText('Bisher')).toBeTruthy()
  expect(screen.getByText('Vorschlag')).toBeTruthy()
  expect(screen.getByText('Merke dir: Antworte kurz.')).toBeTruthy()
  const button = screen.getByRole('button', { name: 'Ersetzen' })
  button.focus(); fireEvent.click(button); fireEvent.click(button)
  const result = await screen.findByText('Gespeichert. Verwendung ist ausgeschaltet.')
  expect(confirm).toHaveBeenCalledTimes(1)
  expect(confirm.mock.calls[0]?.[0]?.body).toEqual({ selected_ids: [], preference_decision: { choice: 'replace', expected_version: 1, expected_revision_id: 'revision-1' } })
  expect(settings).not.toHaveBeenCalled()
  expect(result.closest('.le-proposal-outcome')).toBe(document.activeElement)
  expect(invalidate).toHaveBeenCalledWith({ queryKey: ['preferences'] })
})

test('preference conflict requires explicit review, displays current values and never retries confirm', async () => {
  const row = preferenceCandidate()
  spyOn(sdk, 'preferenceCandidatesList').mockImplementation((async () => ({ data: [row] })) as never)
  const confirm = spyOn(sdk, 'chatProposalConfirm').mockImplementation((async () => {
    row.current_value = 'Mittellang'; row.current_version = 2; row.current_revision_id = 'revision-2'
    throw { detail: { code: 'preference_candidate_conflict', current: row } }
  }) as never)
  const refresh = spyOn(sdk, 'preferenceCandidatePropose').mockImplementation((async () => ({ data: { ...row, expected_version: 2, expected_revision_id: 'revision-2', previous_value: 'Mittellang' } })) as never)
  setup(preferenceCard())
  fireEvent.click(await screen.findByRole('button', { name: 'Ersetzen' }))
  expect(await screen.findByText('Mittellang')).toBeTruthy()
  expect((screen.getByRole('button', { name: 'Ersetzen' }) as HTMLButtonElement).disabled).toBe(true)
  fireEvent.click(screen.getByRole('button', { name: 'Aktuellen Stand prüfen' }))
  await waitFor(() => expect((screen.getByRole('button', { name: 'Ersetzen' }) as HTMLButtonElement).disabled).toBe(false))
  expect(refresh.mock.calls[0]?.[0]?.body).toEqual({ refresh: true })
  expect(confirm).toHaveBeenCalledTimes(1)
  expect(document.activeElement).toBe(screen.getByRole('heading', { name: 'Präferenz speichern?' }))
})

for (const choice of ['keep', 'cancel'] as const) test(`preference ${choice} uses only the existing route`, async () => {
  const initial = preferenceCard()
  spyOn(sdk, 'preferenceCandidatesList').mockResolvedValue({ data: [preferenceCandidate()] } as never)
  const confirm = spyOn(sdk, 'chatProposalConfirm').mockResolvedValue({ data: { ...initial, proposal_status: 'done', proposal: { ...initial.proposal, result: { done: 0, preference_outcome: 'kept' } } } } as never)
  const cancel = spyOn(sdk, 'chatProposalCancel').mockResolvedValue({ data: { ...initial, proposal_status: 'cancelled' } } as never)
  setup(initial)
  fireEvent.click(await screen.findByRole('button', { name: choice === 'keep' ? 'Bisherige behalten' : 'Abbrechen' }))
  if (choice === 'keep') {
    await screen.findByText('Bisherige Präferenz behalten.')
    expect(confirm.mock.calls[0]?.[0]?.body?.preference_decision?.choice).toBe('keep')
    expect(cancel).not.toHaveBeenCalled()
  } else {
    await screen.findByText('Abgebrochen, es wurde nichts geändert.')
    expect(cancel).toHaveBeenCalledTimes(1)
    expect(confirm).not.toHaveBeenCalled()
  }
})

test('identical preference displays a deterministic no-op', async () => {
  const initial = preferenceCard()
  spyOn(sdk, 'preferenceCandidatesList').mockResolvedValue({ data: [{ ...preferenceCandidate(), previous_value: 'Kurz' }] } as never)
  spyOn(sdk, 'chatProposalConfirm').mockResolvedValue({ data: { ...initial, proposal_status: 'done', proposal: { ...initial.proposal, result: { done: 0, preference_outcome: 'unchanged' } } } } as never)
  setup(initial)
  await screen.findByText('Dieser Wert ist bereits gespeichert. Bestätigen ändert ihn nicht.')
  fireEvent.click(screen.getByRole('button', { name: 'Präferenz speichern' }))
  await screen.findByText('Dieser Wert ist bereits gespeichert. Nichts geändert.')
})

test('a removed preference account shows no values or confirmation button', async () => {
  spyOn(sdk, 'preferenceCandidatesList').mockResolvedValue({ data: [{ ...preferenceCandidate(), status: 'expired', value: null, source_text: null, previous_value: null }] } as never)
  setup(preferenceCard())
  await screen.findByText(/Dieser Vorschlag ist nicht mehr verfügbar/)
  expect(screen.queryByRole('button', { name: 'Ersetzen' })).toBeNull()
  expect(screen.queryByText('Kurz')).toBeNull()
})

test('task revision collisions explain the conflicting completed occurrence', async () => {
  const initial = message()
  initial.proposal = { kind: 'task', reason: 'Example', items: [], task: { action: 'patch', series_id: 'task', expected_version: 1, occurrence_id: 'occurrence', expected_occurrence_version: 1, scope: 'this_and_following', start: '2027-01-01', timezone: 'UTC' } }
  spyOn(sdk, 'tasksPreview').mockResolvedValue({ data: { occurrences: ['2027-01-01'], exceptions: [], through: '2028-01-01', complete: true } } as never)
  spyOn(sdk, 'chatProposalConfirm').mockImplementation((async () => { throw { detail: { code: 'task_revision_conflict' } } }) as never)
  setup(initial)
  await waitFor(() => expect((screen.getByRole('button', { name: 'Bestätigen' }) as HTMLButtonElement).disabled).toBe(false))
  fireEvent.click(screen.getByRole('button', { name: 'Bestätigen' }))
  expect(await screen.findByText('Die neue Wiederholung überschneidet sich mit einer erledigten Fälligkeit. Wähle einen anderen Zeitplan.')).toBeTruthy()
  expect(screen.getByRole('button', { name: 'Abbrechen' })).toBeTruthy()
})

test('task creation edits use a fresh preview and confirmation invalidates tasks with outcome focus', async () => {
  const initial = message()
  initial.proposal = { kind: 'task', reason: 'Example', items: [], task: { action: 'create', title: 'Example', start: '2027-01-01', timezone: 'UTC' } }
  const preview = spyOn(sdk, 'tasksPreview').mockImplementation((async () => ({ data: { occurrences: ['2027-01-01'], exceptions: [], through: '2028-01-01', complete: true } })) as never)
  const done = { ...initial, proposal_status: 'done', proposal: { ...initial.proposal, result: { done: 1, task_series_id: 'task' } } }
  const confirm = spyOn(sdk, 'chatProposalConfirm').mockImplementation((async () => ({ data: done })) as never)
  const client = setup(initial)
  const invalidate = spyOn(client, 'invalidateQueries')
  await screen.findByLabelText('Titel')
  await waitFor(() => expect((screen.getByRole('button', { name: 'Bestätigen' }) as HTMLButtonElement).disabled).toBe(false))
  fireEvent.change(screen.getByLabelText('Titel'), { target: { value: 'Edited example' } })
  fireEvent.change(screen.getByLabelText('Erstes Datum'), { target: { value: '2027-02-01' } })
  expect((screen.getByRole('button', { name: 'Bestätigen' }) as HTMLButtonElement).disabled).toBe(true)
  await waitFor(() => expect((screen.getByRole('button', { name: 'Bestätigen' }) as HTMLButtonElement).disabled).toBe(false))
  expect(preview.mock.calls.at(-1)?.[0]?.body?.start).toBe('2027-02-01')
  expect(confirm).not.toHaveBeenCalled()
  fireEvent.click(screen.getByRole('button', { name: 'Bestätigen' }))
  await waitFor(() => expect(confirm.mock.calls[0]?.[0]?.body?.task_edit?.title).toBe('Edited example'))
  expect(confirm.mock.calls[0]?.[0]?.body?.task_edit?.start).toBe('2027-02-01')
  const outcome = await screen.findByText('Aufgabenänderung gespeichert.')
  expect(invalidate).toHaveBeenCalledWith({ queryKey: ['tasks'] })
  expect(outcome.closest('.le-proposal-outcome')).toBe(document.activeElement)
})

test('task card edits survive the replacement by the history row and are confirmed', async () => {
  const initial = message()
  initial.proposal = { kind: 'task', reason: 'Example', items: [], task: { action: 'create', title: 'Example', start: '2027-01-01', timezone: 'UTC' } }
  spyOn(sdk, 'tasksPreview').mockImplementation((async () => ({ data: { occurrences: ['2027-01-01'], exceptions: [], through: '2028-01-01', complete: true } })) as never)
  const confirm = spyOn(sdk, 'chatProposalConfirm').mockImplementation((async () => ({ data: { ...initial, proposal_status: 'done' } })) as never)
  const client = testClient()
  // The live card and the history row sit in different places, so React mounts a new card.
  const card = () => <QueryClientProvider client={client}><TestRouter><ProposalCard message={initial} /></TestRouter></QueryClientProvider>
  const view = render(card())
  fireEvent.change(await screen.findByLabelText('Titel'), { target: { value: 'Edited example' } })
  fireEvent.change(screen.getByLabelText('Erstes Datum'), { target: { value: '2027-02-01' } })
  fireEvent.change(screen.getByLabelText('Uhrzeit (optional)'), { target: { value: '09:30' } })
  view.unmount()
  render(card())
  expect((screen.getByLabelText('Titel') as HTMLInputElement).value).toBe('Edited example')
  expect((screen.getByLabelText('Erstes Datum') as HTMLInputElement).value).toBe('2027-02-01')
  expect((screen.getByLabelText('Uhrzeit (optional)') as HTMLInputElement).value).toBe('09:30')
  await waitFor(() => expect((screen.getByRole('button', { name: 'Bestätigen' }) as HTMLButtonElement).disabled).toBe(false))
  fireEvent.click(screen.getByRole('button', { name: 'Bestätigen' }))
  await waitFor(() => expect(confirm.mock.calls[0]?.[0]?.body?.task_edit).toMatchObject({ title: 'Edited example', start: '2027-02-01T09:30' }))
})

test('task cards fetch their mail link only with the current grant and turn', async () => {
  const card = message()
  card.proposal = { kind: 'task', reason: 'Example', items: [], task: { action: 'archive', series_id: 'task', expected_version: 1, title: 'Task', source_message_id: 'mail' } }
  card.context = { id: 'turn', mail_scope_version: 4, app_prompt_version: '10', prompt_revision_id: null, prompt_hash: null, preference_revision_id: null, account_scope_json: '{}', revoked: false }
  const inbox = spyOn(sdk, 'mailMessageGet')
  const scoped = spyOn(sdk, 'chatMailReferenceGet').mockResolvedValue({ data: { id: 'mail' } } as never)
  const client = testClient()
  const view = (version?: number) => <QueryClientProvider client={client}><TestRouter><ProposalCard message={card} grantVersion={version} /></TestRouter></QueryClientProvider>
  const mounted = render(view())
  expect(scoped).not.toHaveBeenCalled()
  mounted.rerender(view(5))
  expect(scoped).not.toHaveBeenCalled()
  mounted.rerender(view(4))
  await waitFor(() => expect(scoped).toHaveBeenCalledTimes(1))
  expect(scoped.mock.calls[0]?.[0]).toMatchObject({ path: { message_id: 'mail' }, query: { expected_version: 4, context_id: 'turn' } })
  expect(inbox).not.toHaveBeenCalled()
})

test('cancelling a task card never confirms or invalidates tasks', async () => {
  const initial = message()
  initial.proposal = { kind: 'task', reason: 'Example', items: [], task: { action: 'archive', series_id: 'task', expected_version: 1, title: 'Example' } }
  const confirm = spyOn(sdk, 'chatProposalConfirm')
  spyOn(sdk, 'chatProposalCancel').mockImplementation((async () => ({ data: { ...initial, proposal_status: 'cancelled' } })) as never)
  const client = setup(initial), invalidate = spyOn(client, 'invalidateQueries')
  fireEvent.click(await screen.findByRole('button', { name: 'Abbrechen' }))
  await screen.findByText('Abgebrochen, es wurde nichts geändert.')
  expect(confirm).not.toHaveBeenCalled()
  expect(invalidate).not.toHaveBeenCalledWith({ queryKey: ['tasks'] })
})

test('confirmation submits selected ids and replaces the card in history', async () => {
  const done = message('done', { done: 1, undo_action_ids: ['u'] })
  const confirm = spyOn(sdk, 'chatProposalConfirm').mockImplementation((async () => ({ data: done })) as never)
  const client = setup(message())
  const invalidate = spyOn(client, 'invalidateQueries')
  expect(await screen.findByText('2 Newsletter abbestellen?')).toBeTruthy()
  expect(screen.getByText('2 Mails · nur über den Link im Newsletter')).toBeTruthy()
  fireEvent.click(screen.getByRole('checkbox', { name: /Beta/ }))
  fireEvent.click(screen.getByRole('button', { name: '1 abbestellen und archivieren' }))
  await waitFor(() => expect(confirm).toHaveBeenCalledWith({ path: { proposal_id: 'p' }, body: { selected_ids: ['a'], body: undefined }, throwOnError: true }))
  expect(await screen.findByText('1 Abmeldung angefragt, 1 Mail archiviert.')).toBeTruthy()
  expect(screen.queryByRole('checkbox')).toBeNull()
  expect(client.getQueryData<ChatMessageOut[]>(['history', 'c'])?.[0]?.proposal_status).toBe('done')
  expect(invalidate).toHaveBeenCalledWith({ queryKey: ['messages'] })
  expect(invalidate).toHaveBeenCalledWith({ queryKey: ['message'] })
})

test('a bulk unsubscribe card shows its share and sends only the selected senders', async () => {
  const initial = message()
  initial.proposal!.reason = ''
  initial.proposal!.unsubscribe_page = { offset: 0, total: 120, unchecked: 1 }
  initial.proposal!.items = Array.from({ length: 50 }, (_, index) => ({
    id: `sender-${index}`, kind: 'sender', title: `Sample ${index + 1}`, subtitle: '1 Mail', method: 'mailto',
  }))
  const confirm = spyOn(sdk, 'chatProposalConfirm').mockResolvedValue({ data: message('done', { done: 49 }) } as never)
  setup(initial)
  expect(await screen.findByText('50 von 120 Absendern. Bei 1 Absender ist die Prüfung noch offen.')).toBeTruthy()
  expect(screen.getAllByRole('checkbox')).toHaveLength(50)
  expect(confirm).not.toHaveBeenCalled()
  fireEvent.click(screen.getByRole('checkbox', { name: /Sample 50/ }))
  fireEvent.click(screen.getByRole('button', { name: '49 abbestellen und archivieren' }))
  await waitFor(() => expect(confirm).toHaveBeenCalledWith({
    path: { proposal_id: 'p' }, body: { selected_ids: initial.proposal!.items.slice(0, 49).map(item => item.id),
      body: undefined }, throwOnError: true,
  }))
})

test('selection survives a card remount and confirmation', async () => {
  const initial = message()
  const confirm = spyOn(sdk, 'chatProposalConfirm').mockImplementation((async () => ({ data: message('done', { done: 1 }) })) as never)
  const client = testClient()
  const card = () => <QueryClientProvider client={client}><TestRouter><ProposalCard message={initial} /></TestRouter></QueryClientProvider>
  const view = render(card())
  fireEvent.click(screen.getByRole('checkbox', { name: /Beta/ }))
  view.unmount()
  render(card())
  expect((screen.getByRole('checkbox', { name: /Beta/ }) as HTMLInputElement).checked).toBe(false)
  fireEvent.click(screen.getByRole('button', { name: '1 abbestellen und archivieren' }))
  await waitFor(() => expect(confirm).toHaveBeenCalledWith({ path: { proposal_id: 'p' }, body: { selected_ids: ['a'], body: undefined }, throwOnError: true }))
})

test('edited draft survives a card remount and confirmation', async () => {
  const initial = message()
  initial.proposal = { kind: 'send', reason: 'Antwort.', items: [], draft: { account_id: 'a', body: 'Erster Text', cc: [], mode: 'new', quote: '', reply_to_message_id: null, subject: 'Hallo', to: ['anna@example.org'] } }
  const confirm = spyOn(sdk, 'chatProposalConfirm').mockImplementation((async () => ({ data: { ...initial, proposal_status: 'done' } })) as never)
  const client = testClient()
  const card = () => <QueryClientProvider client={client}><TestRouter><ProposalCard message={initial} /></TestRouter></QueryClientProvider>
  const view = render(card())
  fireEvent.change(screen.getByLabelText('Entwurf'), { target: { value: 'Neuer Text' } })
  view.unmount()
  render(card())
  expect((screen.getByLabelText('Entwurf') as HTMLTextAreaElement).value).toBe('Neuer Text')
  fireEvent.click(screen.getByRole('button', { name: 'Senden' }))
  await waitFor(() => expect(confirm).toHaveBeenCalledWith({ path: { proposal_id: 'p' }, body: { selected_ids: [], body: 'Neuer Text', attachment_ids: [] }, throwOnError: true }))
})

test('running proposal keeps refreshing after a minute and clears its timer on unmount', () => {
  let next = 0
  const timers = new Map<number, () => void>()
  const clock = { now: () => 0, setTimeout: (fn: () => void, ms: number) => { expect(ms).toBe(3000); const id = ++next; timers.set(id, fn); return id as unknown as ReturnType<typeof setTimeout> }, clearTimeout: (id: ReturnType<typeof setTimeout>) => { timers.delete(id as unknown as number) } }
  const client = testClient()
  const invalidate = spyOn(client, 'invalidateQueries')
  const card = (row: ChatMessageOut) => <QueryClientProvider client={client}><TestRouter><ProposalCard message={row} clock={clock} /></TestRouter></QueryClientProvider>
  const view = render(card(message('running')))
  expect(screen.getByText('Wird ausgeführt …').className).toBe('le-hint')
  for (let i = 0; i < 21; i++) {
    expect(timers.size).toBe(1)
    const [id, callback] = [...timers.entries()][0]!
    timers.delete(id)
    act(callback)
  }
  expect(invalidate).toHaveBeenCalledTimes(21)
  expect(invalidate).toHaveBeenCalledWith({ queryKey: ['history', 'c'] }, { cancelRefetch: false })
  expect(timers.size).toBe(1)
  view.unmount()
  expect(timers.size).toBe(0)
  const second = render(card(message('running')))
  expect(timers.size).toBe(1)
  second.unmount()
  expect(timers.size).toBe(0)
})

test('running confirmation yields to the completed history row and stops polling', async () => {
  let next = 0
  const timers = new Map<number, number>()
  const clock = { now: () => 0, setTimeout: (_fn: () => void, ms: number) => { const id = ++next; timers.set(id, ms); return id as unknown as ReturnType<typeof setTimeout> }, clearTimeout: (id: ReturnType<typeof setTimeout>) => { timers.delete(id as unknown as number) } }
  spyOn(sdk, 'chatProposalConfirm').mockImplementation((async () => ({ data: message('running') })) as never)
  const client = testClient()
  const card = (row: ChatMessageOut) => <QueryClientProvider client={client}><TestRouter><ProposalCard message={row} clock={clock} /></TestRouter></QueryClientProvider>
  const view = render(card(message()))
  fireEvent.click(screen.getByRole('button', { name: '2 abbestellen und archivieren' }))
  expect(await screen.findByText('Wird ausgeführt …')).toBeTruthy()
  await waitFor(() => expect([...timers.values()]).toContain(3000))
  view.rerender(card(message('done', { done: 1 })))
  expect(screen.getByText('1 Abmeldung angefragt.')).toBeTruthy()
  expect([...timers.values()]).not.toContain(3000)
})

test('cancelled proposal is quiet', async () => {
  setup(message('cancelled'))
  expect(await screen.findByText('Abgebrochen, es wurde nichts geändert.')).toBeTruthy()
})

test('cancelling uses the SDK and invalidates history and summary', async () => {
  const cancel = spyOn(sdk, 'chatProposalCancel').mockImplementation((async () => ({ data: message('cancelled') })) as never)
  const client = setup(message())
  const invalidate = spyOn(client, 'invalidateQueries')
  fireEvent.click(await screen.findByRole('button', { name: 'Abbrechen' }))
  expect(await screen.findByText('Abgebrochen, es wurde nichts geändert.')).toBeTruthy()
  expect(cancel).toHaveBeenCalledWith({ path: { proposal_id: 'p' }, throwOnError: true })
  expect(invalidate).toHaveBeenCalledWith({ queryKey: ['history', 'c'] })
  expect(invalidate).toHaveBeenCalledWith({ queryKey: ['summary'] })
})

test('undo sends all action ids and the notice changes', async () => {
  const undo = spyOn(sdk, 'mailActionsUndo').mockImplementation((async () => ({ data: { restored: ['u', 'v'], skipped: [], expired: [], failed: [] } })) as never)
  const client = await setupConfirmed(message('done', { done: 2, undo_action_ids: ['u', 'v'] }))
  const invalidate = spyOn(client, 'invalidateQueries')
  fireEvent.click(await screen.findByRole('button', { name: 'Rückgängig' }))
  await waitFor(() => expect(undo).toHaveBeenCalledWith({ body: { action_ids: ['u', 'v'] }, throwOnError: true }))
  expect(await screen.findByText('Rückgängig gemacht.')).toBeTruthy()
  expect(screen.queryByRole('button', { name: 'Rückgängig' })).toBeNull()
  expect(invalidate).toHaveBeenCalledWith({ queryKey: ['messages'] })
  expect(invalidate).toHaveBeenCalledWith({ queryKey: ['message'] })
})

test('failed undo also invalidates inbox queries', async () => {
  spyOn(sdk, 'mailActionsUndo').mockImplementation((async () => { throw new Error('network') }) as never)
  const client = await setupConfirmed(message('done', { done: 1, undo_action_ids: ['u'] }))
  const invalidate = spyOn(client, 'invalidateQueries')
  fireEvent.click(await screen.findByRole('button', { name: 'Rückgängig' }))
  await screen.findByText('Das hat nicht geklappt. Versuch es gleich noch mal.')
  expect(invalidate).toHaveBeenCalledWith({ queryKey: ['messages'] })
  expect(invalidate).toHaveBeenCalledWith({ queryKey: ['message'] })
})

test('undo expires after ten seconds without waiting in real time', async () => {
  let callback = () => {}, delay = 0, now = 0
  const clock = { now: () => now, setTimeout: (fn: () => void, ms: number) => { callback = fn; delay = ms; return 1 as unknown as ReturnType<typeof setTimeout> }, clearTimeout: () => {} }
  await setupConfirmed(message('done', { done: 1, undo_action_ids: ['u'] }), clock)
  expect(await screen.findByRole('button', { name: 'Rückgängig' })).toBeTruthy()
  expect(delay).toBe(10000)
  act(() => { now = 10000; callback() })
  expect(screen.queryByRole('button', { name: 'Rückgängig' })).toBeNull()
})

test('a delayed timer cannot permit undo after the deadline', async () => {
  let now = 0
  const clock = { now: () => now, setTimeout: () => 1 as unknown as ReturnType<typeof setTimeout>, clearTimeout: () => {} }
  const undo = spyOn(sdk, 'mailActionsUndo').mockImplementation((async () => ({ data: {} })) as never)
  await setupConfirmed(message('done', { done: 1, undo_action_ids: ['u'] }), clock)
  const button = await screen.findByRole('button', { name: 'Rückgängig' })
  now = 10001
  fireEvent.click(button)
  expect(undo).not.toHaveBeenCalled()
})

test.each(['done', 'partial'])('a %s history card has no undo without a local confirmation', async status => {
  setup(message(status, { done: 1, undo_action_ids: ['u'] }))
  expect(await screen.findByText('1 Abmeldung angefragt, 1 Mail archiviert.')).toBeTruthy()
  expect(screen.queryByRole('button', { name: 'Rückgängig' })).toBeNull()
})

test('remounting a confirmed result does not extend the undo deadline', async () => {
  let now = 0, delay = 0
  const clock = { now: () => now, setTimeout: (_fn: () => void, ms: number) => { delay = ms; return 1 as unknown as ReturnType<typeof setTimeout> }, clearTimeout: () => {} }
  const done = message('done', { done: 1, undo_action_ids: ['u'] })
  spyOn(sdk, 'chatProposalConfirm').mockImplementation((async () => ({ data: done })) as never)
  const client = testClient()
  const card = (row: ChatMessageOut) => <QueryClientProvider client={client}><TestRouter><ProposalCard message={row} clock={clock} /></TestRouter></QueryClientProvider>
  const view = render(card(message()))
  fireEvent.click(screen.getByRole('button', { name: '2 abbestellen und archivieren' }))
  await screen.findByRole('button', { name: 'Rückgängig' })
  // The button renders before the passive effect that arms the timer.
  await waitFor(() => expect(delay).toBe(10000))
  view.unmount()
  now = 5000
  render(card(done))
  await screen.findByRole('button', { name: 'Rückgängig' })
  await waitFor(() => expect(delay).toBe(5000))
})

test.each([
  ['item_gone', 'Diesen Absender gibt es in deinen Mails nicht mehr.'],
  ['item_changed', 'Der Absender hat seinen Abmeldeweg geändert. Lass dir einen neuen Vorschlag machen.'],
  ['action_unsupported', 'Das geht bei dieser Mail nicht.'],
  ['credentials_invalid', 'Die Mail wurde nicht gesendet, weil die Anmeldung für dieses Konto nicht mehr gilt. Melde dich unter Konten erneut an.'],
  ['send_failed', 'Die Mail wurde nicht gesendet. Der Anbieter hat sie nicht angenommen. Versuch es gleich noch mal.'],
  ['provider_permission_missing', 'Für diese Aktion fehlt liam-e die Berechtigung. Melde das Konto erneut an; wie das geht, steht in der Betriebsanleitung. Pausierte Mail-Aktionen kannst du danach unter Konten wieder erlauben.'],
  ['send_unconfirmed', 'Der Anbieter hat den Versand nicht bestätigt. Schau unter Gesendet nach, bevor du die Mail erneut sendest.'],
  ['account_gone', 'Die Mail wurde nicht gesendet, weil das Konto nicht mehr verbunden ist.'],
  ['unsubscribe_rejected', 'Der Absender hat die Abmeldung abgelehnt. Öffne die Abmeldeseite im Newsletter.'],
  ['unsubscribe_seed', 'Für Beispielkonten ist keine Abmeldung möglich.'],
  ['unsubscribe_blocked', 'liam-e hat die Abmeldeadresse aus Sicherheitsgründen blockiert. Ein DNS-Filter kann das auslösen.'],
  ['unsubscribe_unreachable', 'Die Abmeldeadresse ist gerade nicht erreichbar. Versuch es später noch mal.'],
  ...['unsubscribe_invalid', 'unsubscribe_send_failed', 'unsubscribe_unverified'].map(code => [code, 'Der Newsletter ließ sich nicht abbestellen. Öffne die Abmeldeseite im Newsletter.']),
  ['proposal_not_pending', 'Dieser Vorschlag ist schon erledigt oder abgebrochen.'],
  ['selection_empty', 'Wähle mindestens einen Eintrag aus.'],
  ['action_failed', 'Das hat nicht geklappt. Versuch es gleich noch mal.'],
  ['host_not_allowed', 'liam-e darf diesen Server nicht ansprechen. Prüfe die Serveradresse oder trag den Server in Mistral Studio unter MAIL_IMAP_ALLOWED_HOSTS ein.'],
  ['unknown', 'Das hat nicht geklappt. Versuch es gleich noch mal.'],
])('failure %s shows its mapped cause', async (code, text) => {
  setup(message('failed', { failed: [{ id: 'a', code }] }))
  expect(await screen.findByText(text)).toBeTruthy()
})

test('a failed mail item names a missing mail', async () => {
  const initial = message('failed', { failed: [{ id: 'a', code: 'item_gone' }] })
  initial.proposal = { ...initial.proposal!, kind: 'archive' }
  setup(initial)
  expect(await screen.findByText('Die Mail ist nicht mehr da.')).toBeTruthy()
})

test('revoked proposal offers a new conversation', async () => {
  spyOn(sdk, 'chatProposalConfirm').mockImplementation((async () => { throw { detail: { code: 'proposal_context_revoked' } } }) as never)
  setup(message())
  fireEvent.click(await screen.findByRole('button', { name: '2 abbestellen und archivieren' }))
  expect(await screen.findByText('Dieser Vorschlag stammt aus einem widerrufenen Kontext. Starte eine neue Unterhaltung.')).toBeTruthy()
  expect(screen.getByRole('button', { name: 'Neue Unterhaltung' })).toBeTruthy()
})

test('restart from a revoked proposal carries the unsent text', async () => {
  spyOn(sdk, 'chatProposalConfirm').mockImplementation((async () => { throw { detail: { code: 'proposal_context_revoked' } } }) as never)
  setup(message())
  fireEvent.click(await screen.findByRole('button', { name: 'type' }))
  fireEvent.click(await screen.findByRole('button', { name: '2 abbestellen und archivieren' }))
  fireEvent.click(await screen.findByRole('button', { name: 'Neue Unterhaltung' }))
  await screen.findByTestId('start')
  expect(screen.getByTestId('start').dataset.draft).toBe('Noch offen')
})

test.each(['proposal_not_pending', 'selection_empty'])('confirmation refusal %s shows its cause', async code => {
  spyOn(sdk, 'chatProposalConfirm').mockImplementation((async () => { throw { detail: { code } } }) as never)
  setup(message())
  fireEvent.click(await screen.findByRole('button', { name: '2 abbestellen und archivieren' }))
  expect(await screen.findByText(code === 'selection_empty' ? 'Wähle mindestens einen Eintrag aus.' : 'Dieser Vorschlag ist schon erledigt oder abgebrochen.')).toBeTruthy()
})

test.each(['confirm', 'cancel'] as const)('%s conflict reloads the actual proposal state', async operation => {
  const request = operation === 'confirm' ? 'chatProposalConfirm' : 'chatProposalCancel'
  spyOn(sdk, request).mockImplementation((async () => { throw { detail: { code: 'proposal_not_pending' } } }) as never)
  let resolveHistory!: (rows: ChatMessageOut[]) => void
  const loadHistory = mock(() => new Promise<ChatMessageOut[]>(resolve => { resolveHistory = resolve }))
  const client = setup(message(), undefined, loadHistory)
  const invalidate = spyOn(client, 'invalidateQueries')
  fireEvent.click(await screen.findByRole('button', { name: operation === 'confirm' ? '2 abbestellen und archivieren' : 'Abbrechen' }))
  expect(await screen.findByText('Dieser Vorschlag ist schon erledigt oder abgebrochen.')).toBeTruthy()
  expect(invalidate).toHaveBeenCalledWith({ queryKey: ['history', 'c'] })
  expect(loadHistory).toHaveBeenCalledTimes(1)
  await act(async () => { resolveHistory([message('done', { done: 1 })]) })
  expect(await screen.findByText('1 Abmeldung angefragt.')).toBeTruthy()
  expect(screen.queryByRole('checkbox')).toBeNull()
})

test.each([
  ['archive', '1 Mail archiviert. 1 ließ sich nicht archivieren.'],
  ['trash', '1 Mail in den Papierkorb gelegt. 1 ließ sich nicht in den Papierkorb legen.'],
  ['mark_read', '1 Mail als gelesen markiert. 1 ließ sich nicht als gelesen markieren.'],
  ['send', 'Mail gesendet. 1 ließ sich nicht ändern.'],
] as const)('partial %s names the action', async (kind, text) => {
  const initial = message('partial', { done: 1, failed: [{ id: 'a', code: 'action_failed' }] })
  initial.proposal = { ...initial.proposal!, kind }
  setup(initial)
  expect(await screen.findByText(text)).toBeTruthy()
})

test('partial archive names a missing mail', async () => {
  const initial = message('partial', { done: 2, failed: [{ id: 'a', code: 'item_gone' }] })
  initial.proposal = { ...initial.proposal!, kind: 'archive' }
  setup(initial)
  expect(await screen.findByText('2 Mails archiviert. 1 Mail ist nicht mehr da.')).toBeTruthy()
})

test('a recovered partial card shows confirmed progress and an interrupted outcome', async () => {
  const recovered = message('partial')
  recovered.proposal = {
    ...recovered.proposal!, kind: 'archive',
    result: { done: 1, failed: [{ id: recovered.id, code: 'interrupted' }] },
  }
  setup(recovered)
  expect(await screen.findByText(`${de.proposal.results.archive(1)} ${de.proposalErrors.interrupted}`)).toBeTruthy()
})

test('a recovered card without progress shows the interruption once', async () => {
  const recovered = message('failed')
  recovered.proposal = {
    ...recovered.proposal!, kind: 'archive',
    result: { failed: [{ id: recovered.id, code: 'interrupted' }] },
  }
  setup(recovered)
  expect(await screen.findByText(de.proposalErrors.interrupted)).toBeTruthy()
  expect(screen.getAllByText(de.proposalErrors.interrupted)).toHaveLength(1)
})

test('partial unsubscribe separates gone, changed and other failures', async () => {
  setup(message('partial', { done: 1, failed: [{ id: 'a', code: 'item_gone' }, { id: 'b', code: 'item_changed' }, { id: 'c', code: 'action_failed' }] }))
  expect(await screen.findByText('1 Abmeldung angefragt. 1 Absender ist nicht mehr da. 1 Absender hat seinen Abmeldeweg geändert. 1 ließ sich nicht abbestellen.')).toBeTruthy()
})

test.each(['failed', 'partial'])('a %s unsubscribe card shows each distinct reason', async status => {
  setup(message(status, { done: status === 'partial' ? 1 : 0, failed: [
    { id: 'a', code: 'unsubscribe_rejected' },
    { id: 'b', code: 'unsubscribe_blocked' },
    { id: 'c', code: 'unsubscribe_blocked' },
    { id: 'd', code: 'unsubscribe_unreachable' },
  ] }))
  expect(await screen.findByText(de.proposalErrors.unsubscribe_rejected)).toBeTruthy()
  expect(screen.getByText(de.proposalErrors.unsubscribe_blocked)).toBeTruthy()
  expect(screen.getByText(de.proposalErrors.unsubscribe_unreachable)).toBeTruthy()
})

test.each([0, 1])('an archive with %i completed mail shows how many throttled mails stayed unchanged', async (done) => {
  const card = message(done ? 'partial' : 'failed', { done, failed: [
    { id: 'a', code: 'provider_rate_limited' }, { id: 'b', code: 'provider_rate_limited' },
  ] })
  card.proposal = { ...card.proposal!, kind: 'archive' }
  setup(card)
  const text = 'Der Mailanbieter begrenzt gerade die Anfragen. 2 Mails blieben unverändert.'
  expect(await screen.findByText(done ? `${de.proposal.results.archive(done)} ${text}` : text)).toBeTruthy()
})

test('a send draft is editable and the edited body is confirmed', async () => {
  const initial = message()
  initial.proposal = { kind: 'send', reason: 'Antwort.', irreversible: true, items: [], draft: { account_id: 'a', body: 'Erster Text', cc: [], mode: 'new', quote: '', reply_to_message_id: null, subject: 'Hallo', to: ['anna@example.org'] } }
  const confirm = spyOn(sdk, 'chatProposalConfirm').mockImplementation((async () => ({ data: { ...initial, proposal_status: 'done', proposal: { ...initial.proposal!, result: { done: 1 } } } })) as never)
  setup(initial)
  expect(await screen.findByText('Gesendete Mails lassen sich nicht zurückholen.')).toBeTruthy()
  fireEvent.change(screen.getByLabelText('Entwurf'), { target: { value: 'Neuer Text' } })
  fireEvent.click(screen.getByRole('button', { name: 'Senden' }))
  await waitFor(() => expect(confirm).toHaveBeenCalledWith({ path: { proposal_id: 'p' }, body: { selected_ids: [], body: 'Neuer Text', attachment_ids: [] }, throwOnError: true }))
  expect(await screen.findByText('Mail gesendet.')).toBeTruthy()
})

test('a reply-all draft shows every recipient and the quoted mail before sending', async () => {
  const initial = message()
  initial.proposal = { kind: 'send', reason: 'Antwort an alle: anna@example.org.', irreversible: true, items: [], draft: { account_id: 'a', body: 'Danke', cc: ['ben@example.org', 'cara@example.org'], mode: 'reply_all', quote: 'Am 3.11. um 09:00 schrieb Anna:\n> Termin am Montag?', reply_to_message_id: 'm', subject: 'Re: Termin', to: ['anna@example.org'] } }
  setup(initial)
  expect(await screen.findByText('An: anna@example.org')).toBeTruthy()
  expect(screen.getByText('Kopie: ben@example.org, cara@example.org')).toBeTruthy()
  expect(screen.getByText(/Das Zitat wird als reiner Text gesendet/)).toBeTruthy()
  const quote = screen.getByRole('blockquote', { name: 'Zitierte Mail – wird mitgesendet' })
  expect(quote.textContent).toBe('Am 3.11. um 09:00 schrieb Anna:\n> Termin am Montag?')
  expect((screen.getByRole('button', { name: 'Senden' }) as HTMLButtonElement).disabled).toBe(false)
})

test('a new draft without copy or quote shows neither', async () => {
  const initial = message()
  initial.proposal = { kind: 'send', reason: 'Neue Mail an anna@example.org.', irreversible: true, items: [], draft: { account_id: 'a', body: 'Hallo', cc: [], mode: 'new', quote: '', reply_to_message_id: null, subject: 'Hallo', to: ['anna@example.org'] } }
  setup(initial)
  expect(await screen.findByText('An: anna@example.org')).toBeTruthy()
  expect(screen.queryByText(/^Kopie:/u)).toBeNull()
  expect(screen.queryByRole('blockquote')).toBeNull()
  expect(screen.queryByRole('list')).toBeNull()
})

test.each([1, 2])('partial result uses the correct form for %i failures', async (count) => {
  setup(message('partial', { done: 1, failed: Array.from({ length: count }, (_, i) => ({ id: String(i), code: 'action_failed' })) }))
  const ending = count === 1 ? '1 ließ sich nicht abbestellen.' : '2 ließen sich nicht abbestellen.'
  expect(await screen.findByText(`1 Abmeldung angefragt. ${ending}`)).toBeTruthy()
})

const unsubscribeInterrupted = 'Die Aktion wurde unterbrochen. Prüf, ob sie angekommen ist, bevor du sie erneut anstößt.'

test('an unsubscribe with only an unknown outcome is shown as interrupted, not as failed or as a deletion', async () => {
  setup(message('partial', { done: 0, failed: [{ id: 'a', code: 'interrupted', outcome: 'unconfirmed' }] }))
  expect(await screen.findByText(unsubscribeInterrupted)).toBeTruthy()
  expect(screen.queryByText(/gelöscht|Keine Abmeldung/u)).toBeNull()
})

test('a partial unsubscribe names the unknown outcome next to the delivered request', async () => {
  setup(message('partial', { done: 1, failed: [{ id: 'b', code: 'interrupted', outcome: 'unconfirmed' }] }))
  expect(await screen.findByText(`1 Abmeldung angefragt. ${unsubscribeInterrupted}`)).toBeTruthy()
})

test('manual unsubscribe links have a large touch target', async () => {
  const css = await Bun.file(new URL('../styles/ds-app.css', import.meta.url)).text()
  const rule = css.match(/@media \(pointer: coarse\) \{ \.le-proposal-manual a \{ ([^{}]+) \} \}/u)
  expect(rule).toBeTruthy()
  for (const property of ['display: inline-flex', 'align-items: center', 'min-height: var(--control-height-lg)']) expect(rule?.[1]).toContain(property)
})

test('unsubscribe without archived mail and unsafe manual link', async () => {
  setup(message('partial', { done: 1, failed: [], manual: [{ id: 'a', link: 'javascript:alert(1)' }, { id: 'b', link: 'https://example.org/unsubscribe' }], undo_action_ids: [] }))
  expect(await screen.findByText('1 Abmeldung angefragt.')).toBeTruthy()
  const links = screen.getAllByRole('link', { name: 'Abmeldeseite öffnen' })
  expect(links).toHaveLength(1)
  expect(links[0]?.getAttribute('href')).toBe('https://example.org/unsubscribe')
  expect(links[0]?.getAttribute('rel')).toBe('noopener noreferrer')
  expect(links[0]?.parentElement?.classList.contains('le-proposal-manual')).toBe(true)
  expect(screen.getByText('Alpha: Kein Abmeldelink bekannt. Öffne eine Mail dieses Newsletters und bestell ihn dort ab.').classList.contains('le-proposal-manual')).toBe(true)
})

test('a manual unsubscribe without a link names the next step', async () => {
  setup(message('done', { done: 0, failed: [], manual: [{ id: 'b', link: null }], undo_action_ids: ['u1', 'u2'] }))
  expect(await screen.findByText('Keine Abmeldung angefragt, 2 Mails archiviert.')).toBeTruthy()
  expect(screen.getByText('Beta: Kein Abmeldelink bekannt. Öffne eine Mail dieses Newsletters und bestell ihn dort ab.')).toBeTruthy()
  expect(screen.queryByRole('link')).toBeNull()
})

test('after confirming, the focus moves from the gone button to the result', async () => {
  spyOn(sdk, 'chatProposalConfirm').mockImplementation((async () => ({ data: message('done', { done: 2, undo_action_ids: ['u'] }) })) as never)
  setup(message())
  const button = await screen.findByRole('button', { name: '2 abbestellen und archivieren' })
  button.focus(); fireEvent.click(button)
  await screen.findByRole('button', { name: 'Rückgängig' })
  await waitFor(() => expect(document.activeElement?.classList.contains('le-proposal-outcome')).toBe(true))
  expect(document.activeElement?.textContent).toContain('2 Abmeldungen angefragt')
})

test('after cancelling, the focus moves to the cancelled hint', async () => {
  spyOn(sdk, 'chatProposalCancel').mockImplementation((async () => ({ data: message('cancelled') })) as never)
  setup(message())
  const button = await screen.findByRole('button', { name: 'Abbrechen' })
  button.focus(); fireEvent.click(button)
  await screen.findByText('Abgebrochen, es wurde nichts geändert.')
  await waitFor(() => expect(document.activeElement?.classList.contains('le-proposal-outcome')).toBe(true))
  expect(document.activeElement?.textContent).toBe('Abgebrochen, es wurde nichts geändert.')
})

test('after undoing, the focus stays on the result', async () => {
  spyOn(sdk, 'mailActionsUndo').mockImplementation((async () => ({ data: { restored: ['u'], expired: [], failed: [], skipped: [] } })) as never)
  await setupConfirmed(message('done', { done: 1, undo_action_ids: ['u'] }))
  const undo = screen.getByRole('button', { name: 'Rückgängig' })
  undo.focus(); fireEvent.click(undo)
  await screen.findByText('Rückgängig gemacht.')
  expect(document.activeElement?.classList.contains('le-proposal-outcome')).toBe(true)
})

function liveThenHistory() {
  const done = message('done', { done: 2, undo_action_ids: ['u'] })
  spyOn(sdk, 'chatProposalConfirm').mockImplementation((async () => ({ data: done })) as never)
  const client = testClient()
  // The live card and the history row sit in different places, so React mounts a new card.
  const view = (inHistory: boolean) => <QueryClientProvider client={client}><TestRouter>{inHistory ? <section key="history"><ProposalCard message={done} /></section> : <div key="live"><ProposalCard message={message()} /><input aria-label="Frage" /></div>}</TestRouter></QueryClientProvider>
  return { view, ...render(view(false)) }
}

test('the focus follows a settled card when its history row replaces the live card', async () => {
  const { view, rerender } = liveThenHistory()
  const button = screen.getByRole('button', { name: '2 abbestellen und archivieren' })
  button.focus(); fireEvent.click(button)
  await screen.findByRole('button', { name: 'Rückgängig' })
  await waitFor(() => expect(document.activeElement?.classList.contains('le-proposal-outcome')).toBe(true))
  rerender(view(true))
  await waitFor(() => expect(document.querySelector('section .le-proposal-outcome')).toBe(document.activeElement))
})

test('a replaced card hands the focus on only when it holds it', async () => {
  const { view, rerender } = liveThenHistory()
  fireEvent.click(screen.getByRole('button', { name: '2 abbestellen und archivieren' }))
  await screen.findByRole('button', { name: 'Rückgängig' })
  const question = screen.getByLabelText('Frage')
  act(() => { question.focus() })
  rerender(view(true))
  await act(async () => { await new Promise(resolve => setTimeout(resolve, 0)) })
  expect(document.activeElement).toBe(document.body)
  cleanup()
  render(<QueryClientProvider client={testClient()}><TestRouter><ProposalCard message={message('done', { done: 2 })} /></TestRouter></QueryClientProvider>)
  expect(document.activeElement).toBe(document.body)
})

test('a confirmation that finishes after the card is gone does not take the focus later', async () => {
  let resolve: (value: { data: ChatMessageOut }) => void = () => {}
  spyOn(sdk, 'chatProposalConfirm').mockImplementation((() => new Promise(done => { resolve = done })) as never)
  const client = testClient()
  const view = render(<QueryClientProvider client={client}><TestRouter><ProposalCard message={message()} /></TestRouter></QueryClientProvider>)
  const button = screen.getByRole('button', { name: '2 abbestellen und archivieren' })
  button.focus(); fireEvent.click(button)
  view.unmount()
  await act(async () => { resolve({ data: message('done', { done: 2 }) }); await new Promise(done => setTimeout(done, 0)) })
  render(<QueryClientProvider client={client}><TestRouter><ProposalCard message={message('done', { done: 2 })} /></TestRouter></QueryClientProvider>)
  await screen.findByText(/2 Abmeldungen angefragt/)
  expect(document.activeElement).toBe(document.body)
})

test('a confirmation that finishes after the card shows another proposal does not take the focus later', async () => {
  let resolve: (value: { data: ChatMessageOut }) => void = () => {}
  spyOn(sdk, 'chatProposalConfirm').mockImplementation((() => new Promise(done => { resolve = done })) as never)
  const client = testClient()
  const card = (row: ChatMessageOut) => <QueryClientProvider client={client}><TestRouter><ProposalCard message={row} /></TestRouter></QueryClientProvider>
  const view = render(card(message()))
  const button = screen.getByRole('button', { name: '2 abbestellen und archivieren' })
  button.focus(); fireEvent.click(button)
  view.rerender(card({ ...message(), id: 'q' }))
  await act(async () => { resolve({ data: message('done', { done: 2 }) }); await new Promise(done => setTimeout(done, 0)) })
  view.unmount()
  render(card(message('done', { done: 2 })))
  await screen.findByText(/2 Abmeldungen angefragt/)
  expect(document.activeElement).toBe(document.body)
})

test('a settled card loaded from the history does not take the focus', async () => {
  setup(message('done', { done: 1 }))
  await screen.findByText('1 Abmeldung angefragt.')
  expect(document.activeElement).toBe(document.body)
})

test('app filing card names its destination and changes nothing until confirmed', async () => {
  const initial = message()
  initial.proposal = { kind: 'filing', reason: 'Einordnen', items: [{ id: 'm', kind: 'mail', title: 'Beispiel', subtitle: 'Anna' }], filing: { folder_id: 'f', set_folder: true, add_labels: [], remove_labels: [] } }
  spyOn(sdk, 'mailFoldersList').mockResolvedValue({ data: [{ id: 'f', kind: 'folder', name: 'Projects' }] } as never)
  const confirm = spyOn(sdk, 'chatProposalConfirm').mockImplementation((async () => ({ data: { ...initial, proposal_status: 'done', proposal: { ...initial.proposal!, result: { done: 1 } } } })) as never)
  setup(initial)
  expect(await screen.findByText(/Ordner: Projects/)).toBeTruthy()
  expect(screen.getByText(/Vorgeschlagene Zuordnung — wartet auf Bestätigung/)).toBeTruthy()
  expect(confirm).not.toHaveBeenCalled()
  fireEvent.click(screen.getByRole('button', { name: 'Zuordnen' }))
  await waitFor(() => expect(confirm).toHaveBeenCalledWith({ path: { proposal_id: 'p' }, body: { selected_ids: ['m'] }, throwOnError: true }))
  expect(await screen.findByText('Mails zugeordnet.')).toBeTruthy()
  expect(screen.queryByText(/wartet auf Bestätigung/)).toBeNull()
})

test.each([
  ['folder', 'Mails dem Ordner „Steuern“ zuordnen?', 'Der Ordner wird bei Bedarf angelegt.'],
  ['label', 'Mails das Label „Steuern“ zuweisen?', 'Das Label wird bei Bedarf angelegt.'],
] as const)('filing card names the new %s and submits only the selected mail', async (kind, title, detail) => {
  const initial = message()
  initial.proposal = { kind: 'filing', reason: '', filing: { set_folder: false, new_destination: { kind, name: 'Steuern' } },
    items: [{ id: 'm', kind: 'mail', title: 'Rechnung', subtitle: '' }, { id: 'n', kind: 'mail', title: 'Beleg', subtitle: '' }] }
  const destinations = spyOn(sdk, 'mailFoldersList')
  const confirm = spyOn(sdk, 'chatProposalConfirm').mockResolvedValue({ data: {
    ...initial, proposal_status: 'done', proposal: { ...initial.proposal, result: { done: 1 } },
  } } as never)
  const client = setup(initial), invalidate = spyOn(client, 'invalidateQueries')
  expect(await screen.findByRole('heading', { name: title })).toBeTruthy()
  expect(screen.getByText(text => text.includes(detail))).toBeTruthy()
  expect(destinations).not.toHaveBeenCalled()
  expect(confirm).not.toHaveBeenCalled()
  fireEvent.click(screen.getByRole('checkbox', { name: 'Beleg' }))
  fireEvent.click(screen.getByRole('button', { name: 'Zuordnen' }))
  expect(await screen.findByText('Mails zugeordnet.')).toBeTruthy()
  expect(confirm).toHaveBeenCalledWith({ path: { proposal_id: 'p' }, body: { selected_ids: ['m'] }, throwOnError: true })
  expect(invalidate).toHaveBeenCalledWith({ queryKey: ['mail-folders'] })
})

test('filing card with a missing label remains cancellable', async () => {
  const initial = message()
  initial.proposal = { kind: 'filing', reason: 'Einordnen', items: [{ id: 'm', kind: 'mail', title: 'Beispiel', subtitle: '' }], filing: { set_folder: false, add_labels: ['gone'], remove_labels: [] } }
  spyOn(sdk, 'mailFoldersList').mockResolvedValue({ data: [] } as never)
  const cancel = spyOn(sdk, 'chatProposalCancel').mockResolvedValue({ data: { ...initial, proposal_status: 'cancelled' } } as never)
  setup(initial)
  expect(await screen.findByText(/Ordner oder das Label dieses Vorschlags ist nicht mehr vorhanden/)).toBeTruthy()
  expect((screen.getByRole('button', { name: 'Zuordnen' }) as HTMLButtonElement).disabled).toBe(true)
  fireEvent.click(screen.getByRole('button', { name: 'Abbrechen' }))
  await waitFor(() => expect(cancel).toHaveBeenCalledTimes(1))
})

test.each(['filing', 'rule'] as const)('%s card shows no error while destinations load', async kind => {
  const initial = message()
  initial.proposal = kind === 'filing'
    ? { kind, reason: '', items: [{ id: 'm', kind: 'mail', title: 'Beispiel', subtitle: '' }], filing: { folder_id: 'f', set_folder: true, add_labels: [], remove_labels: [] } }
    : { kind, reason: '', items: [], rule: { name: 'Beispiel', folder_id: 'f', sender_domain: ['example.test'] } }
  spyOn(sdk, 'mailFoldersList').mockImplementation((async () => await new Promise(() => {})) as never)
  spyOn(sdk, 'mailAccountsList').mockResolvedValue({ data: [] } as never)
  setup(initial)
  expect(await screen.findByRole('button', { name: kind === 'filing' ? 'Zuordnen' : 'Regel anlegen' })).toBeTruthy()
  expect(screen.queryByRole('alert')).toBeNull()
  expect(screen.queryByText(/nicht mehr vorhanden/)).toBeNull()
  expect((screen.getByRole('button', { name: 'Abbrechen' }) as HTMLButtonElement).disabled).toBe(false)
})

test('rule card names a removed account and can still be cancelled', async () => {
  const initial = message()
  initial.proposal = { kind: 'rule', reason: '', items: [], rule: { name: 'Example', account_id: 'gone', folder_id: 'f', sender_domain: ['example.test'] } }
  spyOn(sdk, 'mailFoldersList').mockResolvedValue({ data: [{ id: 'f', name: 'Projects', kind: 'folder' }] } as never)
  spyOn(sdk, 'mailAccountsList').mockResolvedValue({ data: [] } as never)
  const cancel = spyOn(sdk, 'chatProposalCancel').mockResolvedValue({ data: { ...initial, proposal_status: 'cancelled' } } as never)
  setup(initial)
  expect(await screen.findByText(/Konto dieser Regel ist nicht mehr vorhanden/)).toBeTruthy()
  expect((screen.getByRole('button', { name: 'Regel anlegen' }) as HTMLButtonElement).disabled).toBe(true)
  fireEvent.click(screen.getByRole('button', { name: 'Abbrechen' }))
  await waitFor(() => expect(cancel).toHaveBeenCalledTimes(1))
})

test('rule card shows scope and actions before confirmation', async () => {
  const initial = message()
  initial.proposal = { kind: 'rule', reason: 'Automatisch', items: [], rule: { name: 'Projects', account_id: 'a', sender_domain: ['example.test'], folder_id: 'f', label_ids: ['l1', 'l2'], mark_read: true } }
  spyOn(sdk, 'mailFoldersList').mockResolvedValue({ data: [{ id: 'f', kind: 'folder', name: 'Projects folder' }, { id: 'l1', kind: 'label', name: 'Important' }, { id: 'l2', kind: 'label', name: 'Work' }] } as never)
  spyOn(sdk, 'mailAccountsList').mockResolvedValue({ data: [{ id: 'a', email_address: 'a@example.test', display_name: 'Work' }] } as never)
  const confirm = spyOn(sdk, 'chatProposalConfirm').mockImplementation((async () => ({ data: { ...initial, proposal_status: 'done', proposal: { ...initial.proposal!, result: { done: 1 } } } })) as never)
  setup(initial)
  expect(await screen.findByText('Ordner: Projects folder')).toBeTruthy()
  expect(screen.getByText('Label: Important')).toBeTruthy()
  expect(screen.getByText('Label: Work')).toBeTruthy()
  expect(screen.getByText('Konto: Work')).toBeTruthy()
  expect(screen.getByText('Als gelesen markieren')).toBeTruthy()
  expect(confirm).not.toHaveBeenCalled()
  fireEvent.click(screen.getByRole('button', { name: 'Regel anlegen' }))
  await waitFor(() => expect(confirm).toHaveBeenCalledWith({ path: { proposal_id: 'p' }, body: { selected_ids: [] }, throwOnError: true }))
  expect(await screen.findByText('Regel erstellt.')).toBeTruthy()
})

test('mail proposal results distinguish an index correction from a partial write', async () => {
  const card = message('partial', {
    done: 1,
    undo_action_ids: ['action-c'],
    failed: [
      { id: 'a', code: 'action_failed', outcome: 'reconciled' },
      { id: 'b', code: 'provider_permission_missing', outcome: 'partial' },
    ],
  })
  card.proposal = { ...card.proposal!, kind: 'archive',
    items: ['a', 'b', 'c'].map(id => ({ id, kind: 'mail', title: id, subtitle: '' })) }
  setup(card)
  expect(await screen.findByText(/1 Mail wurde nicht verschoben/)).toBeTruthy()
  expect(screen.getByText(/Der Anbieter hat 1 Mail teilweise geändert/)).toBeTruthy()
  expect(screen.getByText(/Für diese Aktion fehlt liam-e die Berechtigung/)).toBeTruthy()
})

test.each([
  ['reconciled', 'action_failed', /1 Mail wurde nicht verschoben/],
  ['partial', 'provider_permission_missing', /Der Anbieter hat 1 Mail teilweise geändert/],
] as const)('a single-mail failed confirmation shows the %s outcome', async (outcome, code, text) => {
  const card = message()
  card.proposal = { kind: 'archive', reason: 'Synthetic',
    items: [{ id: 'a', kind: 'mail', title: 'Example', subtitle: '' }] }
  const confirm = spyOn(sdk, 'chatProposalConfirm').mockResolvedValue({ data: {
    ...card,
    proposal_status: 'failed',
    proposal: { ...card.proposal, result: {
      done: 0, failed: [{ id: 'a', code, outcome }], undo_action_ids: [], manual: [],
    } },
  } } as never)
  setup(card)
  fireEvent.click(await screen.findByRole('button', { name: '1 archivieren' }))
  expect(await screen.findByText(text)).toBeTruthy()
  expect(confirm).toHaveBeenCalledWith({ path: { proposal_id: 'p' }, body: { selected_ids: ['a'], body: undefined }, throwOnError: true })
  expect(Boolean(screen.queryByText(/Für diese Aktion fehlt liam-e die Berechtigung/))).toBe(code === 'provider_permission_missing')
  expect(screen.queryByRole('button', { name: 'Rückgängig' })).toBeNull()
})

test('a failed archive confirmation shows reconnection guidance when the second failure pauses Gmail', async () => {
  const card = message()
  card.proposal = { kind: 'archive', reason: 'Synthetic',
    items: ['a', 'b'].map(id => ({ id, kind: 'mail', title: id, subtitle: '' })) }
  const confirm = spyOn(sdk, 'chatProposalConfirm').mockResolvedValue({ data: {
    ...card,
    proposal_status: 'failed',
    proposal: { ...card.proposal, result: {
      done: 0,
      failed: [{ id: 'a', code: 'action_failed' }, { id: 'b', code: 'provider_permission_missing' }],
      undo_action_ids: [],
      manual: [],
    } },
  } } as never)
  setup(card)
  fireEvent.click(await screen.findByRole('button', { name: '2 archivieren' }))
  expect(await screen.findByText(/Melde das Konto erneut an.*unter Konten wieder erlauben/)).toBeTruthy()
  expect(confirm).toHaveBeenCalledWith({ path: { proposal_id: 'p' }, body: { selected_ids: ['a', 'b'], body: undefined }, throwOnError: true })
  expect(screen.queryByRole('button', { name: 'Rückgängig' })).toBeNull()
})

function googleCard(): ChatMessageOut {
  return { ...message(), proposal: { kind: 'google_task', items: [], reason: 'Prüfen', google_task: {
    list_title: 'Projekte', list_id: 'list', binding_id: 'binding', revision: 1,
    before: { id: 'one', title: 'Plan', notes: 'Entwurf', completed: false, due: null, etag: 'v1' },
    change: { action: 'edit', title: 'Plan B', notes: 'Aktuell', due: '2027-01-03' },
  } } }
}

test('Google task compares the saved and proposed values and shows a live conflict', async () => {
  const card = googleCard()
  const current = { ...card.proposal!.google_task!.before, title: 'Plan C', notes: 'Inzwischen geändert' }
  const confirm = spyOn(sdk, 'chatProposalConfirm').mockResolvedValue({ data: {
    ...card, proposal_status: 'failed', proposal: { ...card.proposal, result: { google_task: { status: 'conflict', current } } },
  } } as never)
  setup(card)
  expect(await screen.findByText('Projekte')).toBeTruthy()
  expect(screen.getByText('Plan')).toBeTruthy()
  expect(screen.getByText('Plan B')).toBeTruthy()
  expect(screen.getByText(/Ohne Datum/)).toBeTruthy()
  expect(screen.getByText(/3\.1\./)).toBeTruthy()
  expect(confirm).not.toHaveBeenCalled()
  fireEvent.click(screen.getByRole('button', { name: 'Bestätigen' }))
  expect(await screen.findByText('Plan C')).toBeTruthy()
  expect(screen.getByText('Inzwischen geändert')).toBeTruthy()
  expect(screen.queryByRole('button', { name: 'Bestätigen' })).toBeNull()
  expect(confirm).toHaveBeenCalledTimes(1)
})

test('an uncertain Google deletion offers a read-back only', async () => {
  const card = googleCard()
  card.proposal!.google_task!.change = { action: 'delete' }
  const confirm = spyOn(sdk, 'chatProposalConfirm').mockResolvedValue({ data: { ...card, proposal_status: 'unknown' } } as never)
  const check = spyOn(sdk, 'chatProposalCheck').mockResolvedValue({ data: { ...card, proposal_status: 'done' } } as never)
  setup(card)
  expect(await screen.findByText(/nicht rückgängig machen/)).toBeTruthy()
  fireEvent.click(screen.getByRole('button', { name: 'Bei Google löschen' }))
  fireEvent.click(await screen.findByRole('button', { name: 'Änderung prüfen' }))
  expect(await screen.findByText('Änderung bei Google bestätigt.')).toBeTruthy()
  expect(confirm).toHaveBeenCalledTimes(1)
  expect(check).toHaveBeenCalledTimes(1)
})

function sendMessage(attachments: NonNullable<NonNullable<ChatMessageOut['proposal']>['draft']>['attachments'], supported = true): ChatMessageOut {
  const base = message()
  base.proposal = { kind: 'send', reason: 'Weiterleitung an anna@example.org.', irreversible: true, items: [], draft: { account_id: 'a', body: 'Hallo', cc: [], mode: 'forward', quote_format: 'source', quote: 'Zitat', reply_to_message_id: 'm', subject: 'Wg: Termin', to: ['anna@example.org'], attachments, attachments_supported: supported, draft_save_supported: true } }
  return base
}

const forwardAttachments = [
  { id: 'original-0', name: 'Abrechnung_2025.pdf', size: 217088, content_type: 'application/pdf', source: 'original' as const, selected: true, index: 0, upload_id: null },
  { id: 'original-1', name: 'Foto.png', size: 25600, content_type: 'image/png', source: 'original' as const, selected: true, index: 1, upload_id: null },
]

test.each([
  ['de', 'Senden', 'Mehrere Anhänge dieser älteren Mail haben denselben Namen.', 'Mail erneut abrufen', 'Wähle die Anhänge für die Weiterleitung erneut aus.'],
  ['en', 'Send', 'Several attachments in this older email have the same name.', 'Fetch email again', 'Select the attachments for the forward again.'],
] as const)('a refused legacy forward offers to reread the original in %s', async (locale, send, reason, reread, review) => {
  const initial = sendMessage(forwardAttachments.map(file => ({ ...file, name: 'same.txt' })))
  initial.proposal!.draft!.quote_format = 'plain'
  const proposal = initial.proposal!
  const refused = { ...initial, proposal: { ...proposal, result: { done: 0, failed: [{ id: 'draft', code: 'attachment_reread_required' }] } } }
  const fresh = { ...initial, proposal: { ...proposal, draft: { ...proposal.draft!, attachments: proposal.draft!.attachments!.map((file, index) => ({ ...file, id: `file-${index}`, selected: false })) } } }
  const confirm = spyOn(sdk, 'chatProposalConfirm').mockResolvedValue({ data: refused } as never)
  const check = spyOn(sdk, 'chatProposalCheck').mockResolvedValue({ data: fresh } as never)
  setup(initial, undefined, undefined, locale)
  fireEvent.click(await screen.findByRole('button', { name: send }))
  expect((await screen.findByRole('alert')).textContent).toContain(reason)
  fireEvent.click(screen.getByRole('button', { name: reread }))
  expect(await screen.findByText(review)).toBeTruthy()
  expect(check).toHaveBeenCalledTimes(1)
  expect(confirm).toHaveBeenCalledTimes(1)
  const boxes = screen.getAllByRole<HTMLInputElement>('checkbox', { name: /same.txt/ })
  expect(boxes.map(box => box.checked)).toEqual([false, false])
  fireEvent.click(boxes[1]!)
  fireEvent.click(screen.getByRole('button', { name: send }))
  await waitFor(() => expect(confirm.mock.calls[1]?.[0]?.body.attachment_ids).toEqual(['file-1']))
})

test('a forward card lists the original attachments by name and confirms only the selected ones', async () => {
  const initial = sendMessage(forwardAttachments)
  initial.proposal!.draft!.quote_revision = 'revision'
  const check = spyOn(sdk, 'mailMessageQuoteImages').mockResolvedValue({ data: 'omitted' } as never)
  const confirm = spyOn(sdk, 'chatProposalConfirm').mockImplementation((async () => ({ data: { ...initial, proposal_status: 'done' } })) as never)
  setup(initial)
  expect(await screen.findByText('Abrechnung_2025.pdf')).toBeTruthy()
  expect(screen.getByText('Foto.png')).toBeTruthy()
  expect(screen.getByText(de.controls.quoteFormat.source, { exact: false })).toBeTruthy()
  expect(await screen.findByText(de.controls.quoteImages.omitted)).toBeTruthy()
  expect(check.mock.calls[0]?.[0].query).toEqual({ revision: 'revision', proposal_id: 'p' })
  expect(screen.getByText(/212/)).toBeTruthy()
  const checkboxes = screen.getAllByRole('checkbox')
  expect(checkboxes).toHaveLength(2)
  fireEvent.click(checkboxes[1]!)
  expect(screen.getByText(de.controls.quoteImages.excluded, { exact: false })).toBeTruthy()
  expect(check).toHaveBeenCalledTimes(1)
  fireEvent.click(screen.getByRole('button', { name: 'Senden' }))
  await waitFor(() => expect(confirm).toHaveBeenCalledWith({ path: { proposal_id: 'p' }, body: { selected_ids: [], body: 'Hallo', attachment_ids: ['original-0'] }, throwOnError: true }))
})

test.each([
  ['provider_timeout', de.proposalErrors.provider_timeout],
  ['provider_rate_limited', de.errors.provider_rate_limited],
  ['credentials_invalid', de.proposalErrors.credentials_invalid],
  ['quote_read_failed', de.proposalErrors.quote_read_failed],
])('a failed original read (%s) keeps the edited send card and selection', async (code, text) => {
  const confirm = spyOn(sdk, 'chatProposalConfirm').mockImplementation((async () => { throw { detail: { code } } }) as never)
  setup(sendMessage(forwardAttachments))
  fireEvent.change(await screen.findByRole('textbox', { name: 'Entwurf' }), { target: { value: 'Bearbeitet' } })
  fireEvent.click(screen.getAllByRole('checkbox')[1]!)
  fireEvent.click(screen.getByRole('button', { name: 'Senden' }))
  expect(await screen.findByText(text)).toBeTruthy()
  expect(screen.getByDisplayValue('Bearbeitet')).toBeTruthy()
  expect((screen.getAllByRole('checkbox')[1] as HTMLInputElement).checked).toBe(false)
  expect((screen.getByRole('button', { name: 'Senden' }) as HTMLButtonElement).disabled).toBe(false)
  expect(confirm).toHaveBeenCalledTimes(1)
})

test.each([
  ['provider_timeout', de.proposalErrors.provider_timeout],
  ['credentials_invalid', de.errors.auth_expired],
  ['unknown', de.controls.quoteImages.unknown],
  ['outlook', de.controls.quoteImages.outlook],
])('an inconclusive image preview explains the limitation (%s)', async (status, text) => {
  const initial = sendMessage([])
  initial.proposal!.draft!.quote_revision = 'revision'
  spyOn(sdk, 'mailMessageQuoteImages').mockResolvedValue({ data: status } as never)
  setup(initial)
  expect(await screen.findByText(text)).toBeTruthy()
  expect(screen.queryByText(de.controls.quoteImages.omitted)).toBeNull()
})

test('the send card uploads browser files and shows the returned attachment', async () => {
  const initial = sendMessage([])
  const upload = spyOn(sdk, 'chatProposalAttachmentUpload').mockImplementation((async (options: { body: { files: File[] } }) => ({ data: {
    ...initial,
    proposal: { ...initial.proposal!, draft: { ...initial.proposal!.draft!, attachments: options.body.files.map((file, index) => ({ id: `upload-${index}`, name: file.name, size: file.size, content_type: file.type || 'application/octet-stream', source: 'uploaded' as const, selected: true, upload_id: `u${index}` })) } },
  } })) as never)
  setup(initial)
  expect(await screen.findByRole('button', { name: 'Datei anhängen' })).toBeTruthy()
  const input = document.querySelector('input[type="file"]') as HTMLInputElement
  expect(input).toBeTruthy()
  const file = new File(['hallo'], 'Notiz.txt', { type: 'text/plain' })
  Object.defineProperty(input, 'files', { value: [file], configurable: true })
  fireEvent.change(input)
  await waitFor(() => expect(upload).toHaveBeenCalledTimes(1))
  expect(upload.mock.calls[0]?.[0]?.path).toEqual({ proposal_id: 'p' })
  expect(upload.mock.calls[0]?.[0]?.body.files.map(file => (file as File).name)).toEqual(['Notiz.txt'])
  expect(await screen.findByText('Notiz.txt')).toBeTruthy()
})

test('a card of an account without attachment support says so and offers no upload', async () => {
  const initial = sendMessage(forwardAttachments, false)
  setup(initial)
  expect(await screen.findByText('Anhänge sind für dieses Konto nicht verfügbar.')).toBeTruthy()
  expect(screen.queryByRole('button', { name: 'Datei anhängen' })).toBeNull()
})

test('the send card saves the edited draft with the selected attachments and never confirms the send', async () => {
  const initial = sendMessage(forwardAttachments)
  const saved = { ...initial, proposal_status: 'done', proposal: { ...initial.proposal!, result: { done: 1, draft_saved: true } } }
  const save = spyOn(sdk, 'chatProposalSaveDraft').mockImplementation((async () => ({ data: saved })) as never)
  const confirm = spyOn(sdk, 'chatProposalConfirm')
  setup(initial)
  const send = await screen.findByRole('button', { name: 'Senden' })
  const button = screen.getByRole('button', { name: 'Als Entwurf speichern' })
  // Sending stays the primary action; saving sits between it and "Abbrechen".
  expect(send.compareDocumentPosition(button) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()
  expect(button.compareDocumentPosition(screen.getByRole('button', { name: 'Abbrechen' })) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()
  fireEvent.change(screen.getByRole('textbox', { name: 'Entwurf' }), { target: { value: 'Hallo Anna' } })
  fireEvent.click(screen.getAllByRole('checkbox')[1]!)
  fireEvent.click(button)
  await waitFor(() => expect(save).toHaveBeenCalledWith({ path: { proposal_id: 'p' }, body: { body: 'Hallo Anna', attachment_ids: ['original-0'] }, throwOnError: true }))
  expect(await screen.findByText('Entwurf im Entwurfsordner des Kontos gespeichert. Gesendet wurde nichts.')).toBeTruthy()
  expect(screen.queryByText('Mail gesendet.')).toBeNull()
  expect(screen.queryByRole('button', { name: 'Senden' })).toBeNull()
  expect(screen.queryByRole('button', { name: 'Rückgängig' })).toBeNull()
  expect(confirm).not.toHaveBeenCalled()
})

test('the draft text and the attachment selection are locked while the save runs', async () => {
  const initial = sendMessage(forwardAttachments)
  const saved = { ...initial, proposal_status: 'done', proposal: { ...initial.proposal!, result: { done: 1, draft_saved: true } } }
  let answer!: (value: unknown) => void
  const save = spyOn(sdk, 'chatProposalSaveDraft').mockImplementation((() => new Promise(resolve => { answer = resolve })) as never)
  setup(initial)
  const editor = await screen.findByRole('textbox', { name: 'Entwurf' }) as HTMLTextAreaElement
  const checkboxes = screen.getAllByRole('checkbox') as HTMLInputElement[]
  expect(editor.disabled).toBe(false)
  expect(checkboxes.map(box => box.disabled)).toEqual([false, false])
  fireEvent.change(editor, { target: { value: 'Hallo Anna' } })
  fireEvent.click(checkboxes[1]!)
  fireEvent.click(screen.getByRole('button', { name: 'Als Entwurf speichern' }))
  await waitFor(() => expect(save).toHaveBeenCalledTimes(1))
  // Nothing can change while the request is out, so the stored draft is what the card shows.
  expect(editor.disabled).toBe(true)
  expect(checkboxes.map(box => box.disabled)).toEqual([true, true])
  expect(editor.value).toBe('Hallo Anna')
  expect(checkboxes.map(box => box.checked)).toEqual([true, false])
  answer({ data: saved })
  expect(await screen.findByText('Entwurf im Entwurfsordner des Kontos gespeichert. Gesendet wurde nichts.')).toBeTruthy()
})

test('an upload leaves the draft text and the attachment selection editable', async () => {
  const initial = sendMessage(forwardAttachments)
  const upload = spyOn(sdk, 'chatProposalAttachmentUpload').mockImplementation((() => new Promise(() => {})) as never)
  setup(initial)
  const editor = await screen.findByRole('textbox', { name: 'Entwurf' }) as HTMLTextAreaElement
  const input = document.querySelector('input[type="file"]') as HTMLInputElement
  Object.defineProperty(input, 'files', { value: [new File(['hallo'], 'Notiz.txt', { type: 'text/plain' })], configurable: true })
  fireEvent.change(input)
  await waitFor(() => expect(upload).toHaveBeenCalledTimes(1))
  expect((screen.getByRole('button', { name: 'Senden' }) as HTMLButtonElement).disabled).toBe(true)
  expect(editor.disabled).toBe(false)
  expect((screen.getAllByRole('checkbox') as HTMLInputElement[]).map(box => box.disabled)).toEqual([false, false])
})

test.each([
  ['quote_unavailable', 'Die ursprüngliche Mail ließ sich nicht vollständig übernehmen. Es wurde nichts gesendet. Öffne die Mail beim Anbieter.'],
  ['quote_too_large', de.proposalErrors.quote_too_large],
  ['message_too_large', de.proposalErrors.message_too_large],
  ['draft_save_failed', 'Der Entwurf wurde nicht gespeichert. Der Anbieter hat ihn nicht angenommen. Versuch es gleich noch mal.'],
  ['draft_credentials_invalid', 'Der Entwurf wurde nicht gespeichert, weil die Anmeldung für dieses Konto nicht mehr gilt. Melde dich unter Konten erneut an.'],
  ['draft_account_gone', 'Der Entwurf wurde nicht gespeichert, weil das Konto nicht mehr verbunden ist.'],
])('a refused draft save (%s) leaves the card open with its edits and a clear message', async (code, text) => {
  const initial = sendMessage([])
  const save = spyOn(sdk, 'chatProposalSaveDraft').mockImplementation((async () => { throw { detail: { code } } }) as never)
  setup(initial)
  fireEvent.change(await screen.findByRole('textbox', { name: 'Entwurf' }), { target: { value: 'Hallo Anna' } })
  fireEvent.click(screen.getByRole('button', { name: 'Als Entwurf speichern' }))
  expect(await screen.findByText(text)).toBeTruthy()
  expect(save).toHaveBeenCalledTimes(1)
  expect((screen.getByRole('textbox', { name: 'Entwurf' }) as HTMLTextAreaElement).value).toBe('Hallo Anna')
  // The card is still open: it can be saved again or sent.
  expect((screen.getByRole('button', { name: 'Als Entwurf speichern' }) as HTMLButtonElement).disabled).toBe(false)
  expect((screen.getByRole('button', { name: 'Senden' }) as HTMLButtonElement).disabled).toBe(false)
})

test('an unconfirmed draft save closes the card and points to the drafts folder', async () => {
  const initial = sendMessage([])
  const unknown = { ...initial, proposal_status: 'failed', proposal: { ...initial.proposal!, result: { done: 0, failed: [{ id: 'draft', code: 'draft_save_unconfirmed' }] } } }
  spyOn(sdk, 'chatProposalSaveDraft').mockImplementation((async () => ({ data: unknown })) as never)
  setup(initial)
  fireEvent.click(await screen.findByRole('button', { name: 'Als Entwurf speichern' }))
  expect(await screen.findByText('Der Anbieter hat das Speichern nicht bestätigt. Schau im Entwurfsordner nach, bevor du den Entwurf erneut speicherst.')).toBeTruthy()
  expect(screen.queryByRole('button', { name: 'Als Entwurf speichern' })).toBeNull()
  expect(screen.queryByRole('button', { name: 'Senden' })).toBeNull()
})

test('a card still running after 15 minutes says the outcome is unknown and keeps its status', async () => {
  const claimed = Date.parse('2026-01-01T10:00:00Z')
  const running = { ...message('running'), claimed_at: new Date(claimed).toISOString() }
  const clockAt = (now: number) => ({ now: () => now, setTimeout: ((fn: () => void, ms: number) => setTimeout(fn, ms)) as never, clearTimeout: (id: ReturnType<typeof setTimeout>) => clearTimeout(id) })
  const young = setup(running, clockAt(claimed + 14 * 60_000), async () => [running])
  expect(await screen.findByText('Wird ausgeführt …')).toBeTruthy()
  expect(screen.queryByText(/seit über 15 Minuten/)).toBeNull()
  cleanup()
  const old = setup(running, clockAt(claimed + 16 * 60_000), async () => [running])
  expect(await screen.findByText(/Das Ergebnis ist unbekannt/)).toBeTruthy()
  expect(old.getQueryData<ChatMessageOut[]>(['history', 'c'])![0]!.proposal_status).toBe('running')
  expect(young).not.toBe(old)
})

const CLAIMED = Date.parse('2026-01-01T10:00:00Z')
const MINUTE = 60_000
const UNKNOWN_OUTCOME = /Das Ergebnis ist unbekannt\. Die Aktion läuft seit über 15 Minuten\./
/** Lets a history read that a timer started arrive before the test goes on. */
const settle = () => new Promise(resolve => setTimeout(resolve, 0))
/** A clock the test moves: `advance` runs every timer that comes due on the way, in order. */
function steppedClock(start: number) {
  let now = start, next = 0
  const timers = new Map<number, { fn: () => void; at: number }>()
  return {
    now: () => now,
    setTimeout: (fn: () => void, ms: number) => { const id = ++next; timers.set(id, { fn, at: now + ms }); return id as unknown as ReturnType<typeof setTimeout> },
    clearTimeout: (id: ReturnType<typeof setTimeout>) => { timers.delete(id as unknown as number) },
    delays: () => [...timers.values()].map(timer => timer.at - now).sort((a, b) => a - b),
    advance: async (ms: number) => {
      const target = now + ms
      for (;;) {
        const due = [...timers.entries()].filter(([, timer]) => timer.at <= target).sort((a, b) => a[1].at - b[1].at)[0]
        if (!due) break
        timers.delete(due[0])
        now = due[1].at
        await act(async () => { due[1].fn(); await settle() })
      }
      now = target
    },
  }
}
function runningCard(fields: Partial<ChatMessageOut> = {}): ChatMessageOut {
  return { ...message('running'), claimed_at: new Date(CLAIMED).toISOString(), ...fields }
}

test('an open page shows the unknown outcome once its card has been running for 15 minutes', async () => {
  const running = runningCard()
  const clock = steppedClock(CLAIMED + MINUTE)
  const loadHistory = mock(async () => [running])
  const client = setup(running, clock, loadHistory)
  expect(await screen.findByText('Wird ausgeführt …')).toBeTruthy()
  // Besides the poll, one timer waits for the moment the card has been running for 15 minutes.
  expect(clock.delays()).toEqual([3_000, 14 * MINUTE])
  await clock.advance(14 * MINUTE - 1_000)
  expect(screen.getByText('Wird ausgeführt …')).toBeTruthy()
  expect(screen.queryByText(UNKNOWN_OUTCOME)).toBeNull()
  const reads = loadHistory.mock.calls.length
  await clock.advance(1_000)
  expect(await screen.findByText(UNKNOWN_OUTCOME)).toBeTruthy()
  expect(screen.queryByText('Wird ausgeführt …')).toBeNull()
  expect(loadHistory.mock.calls.length).toBeGreaterThan(reads)
  expect(client.getQueryData<ChatMessageOut[]>(['history', 'c'])![0]!.proposal_status).toBe('running')
  expect(clock.delays()).toEqual([3_000])
})

test('a timer that fires a little early still shows the unknown outcome', async () => {
  const running = runningCard()
  let due: (() => void) | undefined
  // The time stands still a second before the 15 minutes are over; only the timer says they are.
  const clock = { now: () => CLAIMED + 15 * MINUTE - 1_000, setTimeout: (fn: () => void, ms: number) => { if (ms === 1_000) due = fn; return 0 as unknown as ReturnType<typeof setTimeout> }, clearTimeout: () => {} }
  setup(running, clock, async () => [running])
  expect(await screen.findByText('Wird ausgeführt …')).toBeTruthy()
  await act(async () => { due!(); await settle() })
  expect(await screen.findByText(UNKNOWN_OUTCOME)).toBeTruthy()
})

test('a running card still reaches its result on the next poll after two minutes', async () => {
  let stored = runningCard()
  const clock = steppedClock(CLAIMED)
  setup(stored, clock, async () => [stored])
  expect(await screen.findByText('Wird ausgeführt …')).toBeTruthy()
  await clock.advance(2 * MINUTE)
  stored = message('done', { done: 2 })
  expect(clock.delays()).toEqual([3_000, 13 * MINUTE])
  expect(screen.getByText('Wird ausgeführt …')).toBeTruthy()
  await clock.advance(3_000)
  expect(await screen.findByText('2 Abmeldungen angefragt.')).toBeTruthy()
  expect(screen.queryByText(UNKNOWN_OUTCOME)).toBeNull()
})

test('a row without a claim time counts from its creation', async () => {
  const legacy = { ...message('running'), created_at: new Date(CLAIMED).toISOString() }
  const clock = steppedClock(CLAIMED + 14 * MINUTE)
  setup(legacy, clock, async () => [legacy])
  expect(await screen.findByText('Wird ausgeführt …')).toBeTruthy()
  expect(screen.queryByText(UNKNOWN_OUTCOME)).toBeNull()
  await clock.advance(MINUTE)
  expect(await screen.findByText(UNKNOWN_OUTCOME)).toBeTruthy()
  cleanup()
  // Opened later, the same row says so at once.
  setup(legacy, steppedClock(CLAIMED + 16 * MINUTE), async () => [legacy])
  expect(await screen.findByText(UNKNOWN_OUTCOME)).toBeTruthy()
})

test('a card whose start cannot be read shows no unknown outcome and sets no timer for it', async () => {
  const undated = message('running')
  const clock = steppedClock(CLAIMED + 60 * MINUTE)
  setup(undated, clock, async () => [undated])
  expect(await screen.findByText('Wird ausgeführt …')).toBeTruthy()
  expect(clock.delays()).toEqual([3_000])
  await clock.advance(20 * MINUTE)
  expect(screen.queryByText(UNKNOWN_OUTCOME)).toBeNull()
})

test.each([
  ['Google Tasks', (): ChatMessageOut => runningCard({ proposal: googleCard().proposal }), () => screen.getByRole('button', { name: de.googleTasks.check })],
  ['calendar', (): ChatMessageOut => runningCard({ proposal: { kind: 'calendar', reason: 'Test', items: [], calendar: { action: 'create', source_id: 'work', timezone: 'UTC', after: { title: 'Review', start_date: '2026-11-21', end_date: '2026-11-22' } } } }), () => screen.getByRole('button', { name: de.calendar.check })],
  ['search', (): ChatMessageOut => runningCard({ proposal: { kind: 'archive', reason: 'Monatliche Abrechnungen', items: [], search: { accounts: { a: 'mail@example.org' }, folder: 'INBOX', query: 'Abrechnung', match_count: 270 }, result: { done: 50, search_progress: { processed: 50, total: 272, skipped: 0 } } } }), () => screen.getByText(de.proposal.search.progress(50, 272))],
  ['newer server', (): ChatMessageOut => runningCard({ proposal: { kind: 'later_kind' as never, reason: 'Test', items: [] } }), () => screen.getByText(de.proposal.unsupported)],
])('a %s card still running after 15 minutes says the outcome is unknown and keeps what it showed', async (_kind, build, own) => {
  spyOn(sdk, 'calendarSourcesList').mockResolvedValue({ data: [{ id: 'work', name: 'Work', is_active: true, chat_access: 'writable' }] } as never)
  const card = build()
  const clock = steppedClock(CLAIMED + 14 * MINUTE)
  const client = setup(card, clock, async () => [card])
  await waitFor(() => expect(own()).toBeTruthy())
  expect(screen.queryByText(UNKNOWN_OUTCOME)).toBeNull()
  await clock.advance(MINUTE)
  expect(await screen.findByText(UNKNOWN_OUTCOME)).toBeTruthy()
  expect(own()).toBeTruthy()
  expect(client.getQueryData<ChatMessageOut[]>(['history', 'c'])![0]!.proposal_status).toBe('running')
})

test('progress of a search does not start the 15 minutes again', async () => {
  const at = (processed: number) => runningCard({ proposal: {
    kind: 'archive', reason: 'Monatliche Abrechnungen', items: [], search: { accounts: { a: 'mail@example.org' }, folder: 'INBOX', query: 'Abrechnung', match_count: 270 },
    result: { done: processed, search_progress: { processed, total: 272, skipped: 0 } },
  } })
  let stored = at(50)
  const clock = steppedClock(CLAIMED + 14 * MINUTE)
  setup(stored, clock, async () => [stored])
  expect(await screen.findByText(de.proposal.search.progress(50, 272))).toBeTruthy()
  stored = at(100)
  await clock.advance(3_000)
  expect(await screen.findByText(de.proposal.search.progress(100, 272))).toBeTruthy()
  expect(screen.queryByText(UNKNOWN_OUTCOME)).toBeNull()
  // The progress changed nothing about the wait: it still ends 15 minutes after the claim.
  expect(clock.delays()).toEqual([3_000, MINUTE - 3_000])
  await clock.advance(MINUTE - 3_000 - 1_000)
  expect(screen.queryByText(UNKNOWN_OUTCOME)).toBeNull()
  await clock.advance(1_000)
  expect(screen.getByText(UNKNOWN_OUTCOME)).toBeTruthy()
  // Later progress shows beside the hint and does not take it away.
  stored = at(150)
  await clock.advance(3_000)
  expect(await screen.findByText(de.proposal.search.progress(150, 272))).toBeTruthy()
  expect(screen.getByText(UNKNOWN_OUTCOME)).toBeTruthy()
})

test('the unknown outcome shows when the 15 minutes are over, before the history answers', async () => {
  const running = runningCard()
  const clock = steppedClock(CLAIMED + MINUTE)
  let unanswered: Promise<ChatMessageOut[]> | undefined
  const loadHistory = mock(() => unanswered ?? Promise.resolve([running]))
  setup(running, clock, loadHistory)
  expect(await screen.findByText('Wird ausgeführt …')).toBeTruthy()
  // An outstanding poll must not suppress the hint or start parallel reads.
  await clock.advance(2 * MINUTE)
  const reads = loadHistory.mock.calls.length
  unanswered = new Promise(() => {})
  await clock.advance(12 * MINUTE)
  expect(loadHistory.mock.calls.length).toBe(reads + 1)
  expect(screen.getByText(UNKNOWN_OUTCOME)).toBeTruthy()
  expect(screen.queryByText('Wird ausgeführt …')).toBeNull()
})

const unanswered = () => new Promise<never>(() => {})
const calendarCard = (): ChatMessageOut => ({ ...message(), proposal: { kind: 'calendar', reason: 'Test', items: [], calendar: { action: 'create', source_id: 'work', timezone: 'UTC', after: { title: 'Review', start_date: '2026-11-21', end_date: '2026-11-22' } } } })
const searchCard = (): ChatMessageOut => ({ ...message(), proposal: { kind: 'archive', reason: 'Monatliche Abrechnungen', items: [], search: { accounts: { a: 'mail@example.org' }, folder: 'INBOX', query: 'Abrechnung', match_count: 270 } } })
function calendarReady() {
  spyOn(sdk, 'calendarSourcesList').mockResolvedValue({ data: [{ id: 'work', name: 'Work', is_active: true, chat_access: 'writable' }] } as never)
  spyOn(sdk, 'calendarSettingsGet').mockResolvedValue({ data: { version: 1, default_source_id: 'work' } } as never)
}

test.each([
  ['an unsubscribe', message, '2 abbestellen und archivieren'],
  ['a send', () => sendMessage([]), 'Senden'],
  ['a draft save on a send', () => sendMessage([]), 'Als Entwurf speichern'],
  ['a Google Tasks', googleCard, 'Bestätigen'],
  ['a calendar', calendarCard, de.calendar.cardConfirm],
  ['a search', searchCard, 'Auf alle Treffer anwenden'],
])('the tab that confirms %s card says after 15 minutes without an answer that the outcome is unknown', async (_kind, build, label) => {
  calendarReady()
  spyOn(sdk, 'chatProposalConfirm').mockImplementation(unanswered as never)
  spyOn(sdk, 'chatProposalSaveDraft').mockImplementation(unanswered as never)
  const card = build()
  const clock = steppedClock(CLAIMED)
  // The history never shows the claim: the card reads pending for as long as the request is open.
  const client = setup(card, clock, async () => [card])
  const button = await screen.findByRole<HTMLButtonElement>('button', { name: label })
  await waitFor(() => expect(button.disabled).toBe(false))
  // Nothing counts before the click.
  await clock.advance(20 * MINUTE)
  expect(screen.queryByText(UNKNOWN_OUTCOME)).toBeNull()
  fireEvent.click(button)
  await clock.advance(15 * MINUTE - 1_000)
  expect(screen.queryByText(UNKNOWN_OUTCOME)).toBeNull()
  await clock.advance(1_000)
  expect(screen.getByText(UNKNOWN_OUTCOME)).toBeTruthy()
  // The card is as it was at the click, locked, and nothing changed the stored status.
  expect(button.disabled).toBe(true)
  expect(client.getQueryData<ChatMessageOut[]>(['history', 'c'])![0]!.proposal_status).toBe('pending')
})

test('the unknown outcome of the confirming tab gives way to the result once the request answers', async () => {
  let answer: (value: { data: ChatMessageOut }) => void = () => {}
  spyOn(sdk, 'chatProposalConfirm').mockImplementation((() => new Promise(resolve => { answer = resolve })) as never)
  const clock = steppedClock(CLAIMED)
  setup(message(), clock, async () => [message()])
  fireEvent.click(await screen.findByRole('button', { name: '2 abbestellen und archivieren' }))
  await clock.advance(15 * MINUTE)
  expect(screen.getByText(UNKNOWN_OUTCOME)).toBeTruthy()
  await act(async () => { answer({ data: message('done', { done: 2 }) }) })
  expect(await screen.findByText('2 Abmeldungen angefragt.')).toBeTruthy()
  expect(screen.queryByText(UNKNOWN_OUTCOME)).toBeNull()
})

test('once the card shows its claim, the confirming tab counts from the claim', async () => {
  spyOn(sdk, 'chatProposalConfirm').mockImplementation(unanswered as never)
  let stored = searchCard()
  const clock = steppedClock(CLAIMED + 5 * MINUTE)
  setup(stored, clock, async () => [stored])
  fireEvent.click(await screen.findByRole('button', { name: 'Auf alle Treffer anwenden' }))
  // The poll brings the running card, claimed five minutes before this tab's clock read the click.
  stored = { ...stored, proposal_status: 'running', claimed_at: new Date(CLAIMED).toISOString() }
  await clock.advance(3_000)
  expect(await screen.findByText('Wird ausgeführt …')).toBeTruthy()
  expect(clock.delays()).toEqual([3_000, 10 * MINUTE - 3_000])
})

test.each([
  ['an unsubscribe', message, '2 abbestellen und archivieren', () => Promise.reject({ detail: { code: 'proposal_context_revoked' } })],
  ['a calendar', calendarCard, de.calendar.cardConfirm, () => Promise.resolve({ error: { detail: { code: 'proposal_context_revoked' } }, response: { status: 409 } })],
])('a refused confirmation of %s card leaves no wait for an unknown outcome behind', async (_kind, build, label, refuse) => {
  calendarReady()
  spyOn(sdk, 'chatProposalConfirm').mockImplementation(refuse as never)
  const card = build()
  const clock = steppedClock(CLAIMED)
  setup(card, clock, async () => [card])
  const button = await screen.findByRole<HTMLButtonElement>('button', { name: label })
  await waitFor(() => expect(button.disabled).toBe(false))
  fireEvent.click(button)
  expect(await screen.findByText(de.proposalErrors.proposal_context_revoked)).toBeTruthy()
  await waitFor(() => expect(clock.delays()).toEqual([]))
  await clock.advance(16 * MINUTE)
  expect(screen.queryByText(UNKNOWN_OUTCOME)).toBeNull()
})

test.each([
  ['no answer', new TypeError('Network error')],
  ['a server error', 'Internal Server Error'],
])('after a draft save with %s the card is read again: claimed on the server, it shows as running and gets the unknown outcome', async (_case, failure) => {
  const save = spyOn(sdk, 'chatProposalSaveDraft').mockRejectedValue(failure)
  const confirm = spyOn(sdk, 'chatProposalConfirm')
  const initial = sendMessage([])
  // The server claimed the card a minute before this tab learned that its request had failed.
  const running: ChatMessageOut = { ...initial, proposal_status: 'running', claimed_at: new Date(CLAIMED).toISOString() }
  const clock = steppedClock(CLAIMED + MINUTE)
  const loadHistory = mock(async () => [running])
  const client = setup(initial, clock, loadHistory)
  fireEvent.click(await screen.findByRole('button', { name: 'Als Entwurf speichern' }))
  expect(await screen.findByText('Wird ausgeführt …')).toBeTruthy()
  expect(save).toHaveBeenCalledTimes(1)
  // The card is not open any more: a second save or a send could store or send the mail twice.
  expect(screen.queryByRole('button', { name: 'Als Entwurf speichern' })).toBeNull()
  expect(screen.queryByRole('button', { name: 'Senden' })).toBeNull()
  expect(screen.queryByText(de.proposal.requestError)).toBeNull()
  expect(screen.queryByText(UNKNOWN_OUTCOME)).toBeNull()
  // The 15 minutes count from the claim the history reported.
  await clock.advance(14 * MINUTE - 1_000)
  expect(screen.queryByText(UNKNOWN_OUTCOME)).toBeNull()
  await clock.advance(1_000)
  expect(screen.getByText(UNKNOWN_OUTCOME)).toBeTruthy()
  expect(client.getQueryData<ChatMessageOut[]>(['history', 'c'])![0]!.proposal_status).toBe('running')
  expect(confirm).not.toHaveBeenCalled()
})

test('a refused draft save reopens the card under the claim seen after its lost response', async () => {
  const save = spyOn(sdk, 'chatProposalSaveDraft').mockRejectedValue(new TypeError('Network error'))
  const initial = sendMessage([])
  const clock = steppedClock(CLAIMED)
  let stored = runningCard({ proposal: initial.proposal })
  setup(initial, clock, async () => [stored])

  fireEvent.click(await screen.findByRole('button', { name: 'Als Entwurf speichern' }))
  expect(await screen.findByText('Wird ausgeführt …')).toBeTruthy()
  expect(screen.queryByRole('button', { name: 'Senden' })).toBeNull()
  stored = { ...stored, proposal_status: 'pending' }
  await clock.advance(3_000)
  expect((await screen.findByRole<HTMLButtonElement>('button', { name: 'Als Entwurf speichern' })).disabled).toBe(false)
  expect(screen.getByRole<HTMLButtonElement>('button', { name: 'Senden' }).disabled).toBe(false)
  await clock.advance(15 * MINUTE)
  expect(screen.queryByText(UNKNOWN_OUTCOME)).toBeNull()
  expect(save).toHaveBeenCalledTimes(1)
})

test('a search keeps showing newer checkpoints after its lost confirmation response', async () => {
  const confirm = spyOn(sdk, 'chatProposalConfirm').mockRejectedValue(new TypeError('Network error'))
  const initial = searchCard()
  const clock = steppedClock(CLAIMED)
  const at = (processed: number) => runningCard({ proposal: {
    ...initial.proposal!, result: { done: processed, search_progress: { processed, total: 272, skipped: 0 } },
  } })
  let stored = at(50)
  setup(initial, clock, async () => [stored])

  fireEvent.click(await screen.findByRole('button', { name: 'Auf alle Treffer anwenden' }))
  expect(await screen.findByText(de.proposal.search.progress(50, 272))).toBeTruthy()
  stored = at(100)
  await clock.advance(3_000)
  expect(await screen.findByText(de.proposal.search.progress(100, 272))).toBeTruthy()
  expect(confirm).toHaveBeenCalledTimes(1)
})

test('after a draft save without an answer a card the server never claimed is open again, with its edits', async () => {
  spyOn(sdk, 'chatProposalSaveDraft').mockRejectedValue(new TypeError('Network error'))
  const initial = sendMessage([])
  const clock = steppedClock(CLAIMED)
  const loadHistory = mock(async () => [initial])
  setup(initial, clock, loadHistory)
  fireEvent.change(await screen.findByRole('textbox', { name: 'Entwurf' }), { target: { value: 'Hallo Anna' } })
  const button = screen.getByRole<HTMLButtonElement>('button', { name: 'Als Entwurf speichern' })
  fireEvent.click(button)
  await waitFor(() => expect(loadHistory).toHaveBeenCalledTimes(1))
  await waitFor(() => expect(button.disabled).toBe(false))
  expect((screen.getByRole('textbox', { name: 'Entwurf' }) as HTMLTextAreaElement).value).toBe('Hallo Anna')
  // Nothing runs, so nothing waits for an unknown outcome.
  await waitFor(() => expect(clock.delays()).toEqual([]))
  await clock.advance(16 * MINUTE)
  expect(screen.queryByText(UNKNOWN_OUTCOME)).toBeNull()
})

test('a card claimed again after the answer this tab holds shows as running, also with the same done count', async () => {
  const initial = message()
  initial.proposal!.items = [{ id: 'b', kind: 'sender', title: 'Beta', subtitle: '2 Mails', method: 'link' }]
  const step = { id: 'b', link: 'https://example.org/leave', attempt_id: 'attempt' }
  // This tab's confirmation settles the card with a manual step left, and the tab keeps that answer.
  const settled: ChatMessageOut = { ...initial, proposal_status: 'done', claimed_at: new Date(CLAIMED).toISOString(), proposal: { ...initial.proposal!, result: { done: 0, manual: [step] } } }
  let stored = initial
  spyOn(sdk, 'chatProposalConfirm').mockImplementation((async () => { stored = settled; return { data: settled } }) as never)
  const clock = steppedClock(CLAIMED)
  const client = setup(initial, clock, async () => [stored])
  const readHistory = () => act(async () => { await client.invalidateQueries({ queryKey: ['history', 'c'] }) })
  fireEvent.click(await screen.findByRole('button', { name: 'Auswahl bestätigen' }))
  expect(await screen.findByRole('link', { name: 'Abmeldeseite öffnen' })).toBeTruthy()
  // Negative case: a history row of that same claim which still reads running is older than the answer.
  stored = { ...settled, proposal_status: 'running' }
  await readHistory()
  expect(screen.getByRole('link', { name: 'Abmeldeseite öffnen' })).toBeTruthy()
  expect(screen.queryByText('Wird ausgeführt …')).toBeNull()
  // Two minutes later another tab reports the manual step: the server claims the card again, and
  // that request never ends it. The count of finished senders is the one this tab already holds.
  await clock.advance(2 * MINUTE)
  stored = { ...settled, proposal_status: 'running', claimed_at: new Date(CLAIMED + 2 * MINUTE).toISOString() }
  await readHistory()
  expect(await screen.findByText('Wird ausgeführt …')).toBeTruthy()
  expect(screen.queryByRole('link', { name: 'Abmeldeseite öffnen' })).toBeNull()
  expect(screen.queryByRole('button', { name: 'Bestätigen und archivieren' })).toBeNull()
  // The running card gets the unknown outcome 15 minutes after that newer claim.
  await clock.advance(15 * MINUTE - 1_000)
  expect(screen.queryByText(UNKNOWN_OUTCOME)).toBeNull()
  await clock.advance(1_000)
  expect(screen.getByText(UNKNOWN_OUTCOME)).toBeTruthy()
  expect(client.getQueryData<ChatMessageOut[]>(['history', 'c'])![0]!.proposal_status).toBe('running')
})

test('a save refused for want of a drafts folder keeps the card open and stops offering the choice', async () => {
  const initial = sendMessage([])
  const save = spyOn(sdk, 'chatProposalSaveDraft').mockImplementation((async () => { throw { detail: { code: 'draft_save_unsupported' } } }) as never)
  setup(initial)
  fireEvent.change(await screen.findByRole('textbox', { name: 'Entwurf' }), { target: { value: 'Hallo Anna' } })
  fireEvent.click(screen.getByRole('button', { name: 'Als Entwurf speichern' }))
  expect(await screen.findByText('Für dieses Konto lassen sich hier keine Entwürfe speichern.')).toBeTruthy()
  expect(save).toHaveBeenCalledTimes(1)
  expect(screen.queryByRole('button', { name: 'Als Entwurf speichern' })).toBeNull()
  // The card is still open with its edits: it can be sent.
  expect((screen.getByRole('textbox', { name: 'Entwurf' }) as HTMLTextAreaElement).value).toBe('Hallo Anna')
  expect((screen.getByRole('button', { name: 'Senden' }) as HTMLButtonElement).disabled).toBe(false)
})

test.each([
  ['an account that cannot store drafts', false],
  ['an older card without the capability', undefined],
])('a card of %s offers only sending', async (_, supported) => {
  const initial = sendMessage([])
  if (supported === undefined) delete initial.proposal!.draft!.draft_save_supported
  else initial.proposal!.draft!.draft_save_supported = supported
  setup(initial)
  expect(await screen.findByRole('button', { name: 'Senden' })).toBeTruthy()
  expect(screen.queryByRole('button', { name: 'Als Entwurf speichern' })).toBeNull()
})

test('only the send card offers saving a draft', async () => {
  setup(message())
  expect(await screen.findByRole('button', { name: '2 abbestellen und archivieren' })).toBeTruthy()
  expect(screen.queryByRole('button', { name: 'Als Entwurf speichern' })).toBeNull()
})

test('a history row of a saved draft shows the saved notice, not a sent mail', async () => {
  const initial = sendMessage([])
  setup({ ...initial, proposal_status: 'done', proposal: { ...initial.proposal!, result: { done: 1, draft_saved: true } } })
  expect(await screen.findByText('Entwurf im Entwurfsordner des Kontos gespeichert. Gesendet wurde nichts.')).toBeTruthy()
  expect(screen.queryByText('Mail gesendet.')).toBeNull()
})

test.each(['before', 'after'])('a cancellation %s the upload response keeps the replaced card closed', async order => {
  const initial = sendMessage([])
  const cancelled = { ...initial, proposal_status: 'cancelled' }
  let resolve!: (value: { data: ChatMessageOut }) => void
  spyOn(sdk, 'chatProposalAttachmentUpload').mockImplementation((() => new Promise(done => { resolve = done })) as never)
  const client = setup(initial)
  await screen.findByRole('button', { name: 'Datei anhängen' })
  fireEvent.change(document.querySelector('input[type="file"]')!, { target: { files: [new File(['abc'], 'Note.txt')] } })
  const cancel = async () => {
    client.setQueryData(['history', 'c'], [cancelled])
    await screen.findByText('Abgebrochen, es wurde nichts geändert.')
  }
  if (order === 'before') await cancel()
  await act(async () => { resolve({ data: initial }) })
  if (order === 'after') await cancel()
  expect(client.getQueryData(['history', 'c'])).toEqual([cancelled])
  expect(screen.queryByRole('button', { name: 'Senden' })).toBeNull()
  expect(screen.queryByRole('button', { name: 'Datei anhängen' })).toBeNull()
})

test.each([
  ['move', '1 Mail in Gmail neu zuordnen?', '1 Mail neu zuordnen', ['Gmail-Label „Projekte“ zuweisen und aus dem Posteingang nehmen']],
  ['label', 'Gmail-Labels für 1 Mail ändern?', 'Labels für 1 ändern', ['Gmail-Label „Projekte“ zuweisen', 'Gmail-Label „Entwürfe 2025“ entfernen']],
] as const)('shows exact provider changes and excluded accounts for %s', async (kind, title, button, details) => {
  const initial = message()
  initial.proposal = {
    kind, reason: 'Projektpost sortieren',
    items: [{ id: 'm', kind: 'mail', title: 'Projektstart', subtitle: 'Kim · work@example.org' }],
    provider_changes: { work: { add: { ProjectsId: 'Projekte' }, remove: kind === 'label' ? { OldId: 'Entwürfe 2025' } : {} } },
    excluded_accounts: ['studio@example.org'],
  }
  const confirm = spyOn(sdk, 'chatProposalConfirm').mockResolvedValue({
    data: { ...initial, proposal_status: 'done', proposal: { ...initial.proposal, result: { done: 1, undo_action_ids: ['undo'] } } },
  } as never)
  setup(initial)
  expect(await screen.findByRole('heading', { name: title })).toBeTruthy()
  expect(screen.getAllByRole('checkbox')).toHaveLength(1)
  expect(screen.getByText('Kim · work@example.org')).toBeTruthy()
  expect(screen.getByText(/Aktion für diese Konten nicht verfügbar: studio@example.org/)).toBeTruthy()
  for (const detail of details) expect(screen.getByText(text => text.includes(detail))).toBeTruthy()
  expect(confirm).not.toHaveBeenCalled()
  fireEvent.click(screen.getByRole('button', { name: button }))
  expect(await screen.findByRole('button', { name: 'Rückgängig' })).toBeTruthy()
  expect(confirm.mock.calls[0]?.[0]?.body).toMatchObject({ selected_ids: ['m'] })
})

test('provider move names the folder, waits for confirmation and offers undo', async () => {
  const initial = message()
  initial.proposal = {
    kind: 'move', reason: '', provider_folders: { work: { id: 'opaque', name: 'Projekte/Planung' } },
    items: [{ id: 'm', kind: 'mail', title: 'Projektstart', subtitle: 'Kim · work@example.org' }],
  }
  const confirm = spyOn(sdk, 'chatProposalConfirm').mockResolvedValue({
    data: { ...initial, proposal_status: 'done', proposal: { ...initial.proposal, result: { done: 1, undo_action_ids: ['undo'] } } },
  } as never)
  const client = setup(initial)
  const invalidate = spyOn(client, 'invalidateQueries')
  expect(await screen.findByRole('heading', { name: '1 Mail neu einsortieren?' })).toBeTruthy()
  expect(screen.getByText('Beim Mailanbieter in den Ordner „Projekte/Planung“ legen')).toBeTruthy()
  expect(screen.queryByText(/Gmail/)).toBeNull()
  expect(confirm).not.toHaveBeenCalled()
  fireEvent.click(screen.getByRole('button', { name: '1 Mail neu einsortieren' }))
  expect(await screen.findByText('1 Mail neu einsortiert.')).toBeTruthy()
  expect(screen.getByRole('button', { name: 'Rückgängig' })).toBeTruthy()
  // A confirmed move refreshes the provider folder list, so a folder shows up without waiting for the cache.
  expect(invalidate).toHaveBeenCalledWith({ queryKey: ['provider-folders'] })
})

test('a stale provider move suggests requesting another proposal', async () => {
  const initial = message('failed')
  initial.proposal = {
    kind: 'move', reason: '', provider_folders: { work: { id: 'opaque', name: 'Projekte' } },
    items: [{ id: 'm', kind: 'mail', title: 'Projektstart', subtitle: 'Kim · work@example.org' }],
    result: { done: 0, failed: [{ id: 'm', code: 'provider_folder_changed' }] },
  }
  setup(initial)
  expect(await screen.findByText(/Zielordner hat sich geändert. Lass dir einen neuen Vorschlag machen/)).toBeTruthy()
  expect(screen.queryByRole('button', { name: 'Rückgängig' })).toBeNull()
})

test('rule card names every provider action and its destination', async () => {
  const initial = message()
  initial.proposal = { kind: 'rule', reason: '', items: [], rule: { name: 'Projects', account_id: 'a', sender_domain: ['example.test'], trash: true, flag: true, provider_folder: 'PROVIDER:proj-1', provider_folder_name: 'Projects' } }
  spyOn(sdk, 'mailFoldersList').mockResolvedValue({ data: [] } as never)
  spyOn(sdk, 'mailAccountsList').mockResolvedValue({ data: [{ id: 'a', email_address: 'a@example.test', display_name: 'Work' }] } as never)
  setup(initial)
  expect(await screen.findByText('Konto: Work')).toBeTruthy()
  expect(screen.getByText('Beim Anbieter in den Papierkorb')).toBeTruthy()
  expect(screen.getByText('Beim Anbieter markieren')).toBeTruthy()
  expect(screen.getByText('Ordner beim Anbieter: Projects')).toBeTruthy()
})


test('rule card names a Gmail label destination', async () => {
  const initial = message()
  initial.proposal = { kind: 'rule', reason: '', items: [], rule: { name: 'Work', account_id: 'a', sender_domain: ['example.test'], archive: true, provider_label_id: 'Label_1', provider_label_name: 'Work' } }
  spyOn(sdk, 'mailFoldersList').mockResolvedValue({ data: [] } as never)
  spyOn(sdk, 'mailAccountsList').mockResolvedValue({ data: [{ id: 'a', email_address: 'a@example.test', display_name: 'Work' }] } as never)
  setup(initial)
  expect(await screen.findByText('Beim Anbieter archivieren')).toBeTruthy()
  expect(screen.getByText('Gmail-Label: Work')).toBeTruthy()
})

test('opening a manual link leaves mail in place until the owner confirms this attempt', async () => {
  const initial = message()
  initial.proposal!.items = [{ id: 'b', kind: 'sender', title: 'Beta', subtitle: '2 Mails', method: 'link' }]
  const step = { id: 'b', link: 'https://example.org/leave', attempt_id: 'attempt' }
  const confirm = spyOn(sdk, 'chatProposalConfirm')
    .mockResolvedValueOnce({ data: message('done', { done: 0, manual: [step] }) } as never)
    .mockResolvedValueOnce({ data: message('done', { done: 1, manual: [], undo_action_ids: ['archive'] }) } as never)
  setup(initial)
  fireEvent.click(await screen.findByRole('button', { name: 'Auswahl bestätigen' }))
  const link = await screen.findByRole('link', { name: 'Abmeldeseite öffnen' })
  expect(link.getAttribute('href')).toBe(step.link)
  expect(screen.queryByRole('button', { name: 'Rückgängig' })).toBeNull()
  expect(confirm).toHaveBeenCalledTimes(1)
  const done = screen.getByRole('button', { name: 'Bestätigen und archivieren' })
  fireEvent.click(done)
  fireEvent.click(done)
  expect(await screen.findByRole('button', { name: 'Rückgängig' })).toBeTruthy()
  expect(confirm).toHaveBeenCalledTimes(2)
  expect(confirm.mock.calls[1]?.[0]?.body).toEqual({ selected_ids: [], manual_attempt_id: 'attempt' })
  expect(screen.queryByRole('link', { name: 'Abmeldeseite öffnen' })).toBeNull()
})

test('app destination rename card names old and new name and confirms with an empty selection', async () => {
  const initial = message()
  initial.proposal = { kind: 'destination_rename', reason: 'Umbenennen', items: [], destination_rename: { destination_id: 'f', kind: 'folder', current_name: 'Projects', name: 'Projekte' } }
  spyOn(sdk, 'mailFoldersList').mockResolvedValue({ data: [{ id: 'f', kind: 'folder', name: 'Projects' }] } as never)
  const confirm = spyOn(sdk, 'chatProposalConfirm').mockImplementation((async () => ({ data: { ...initial, proposal_status: 'done', proposal: { ...initial.proposal!, result: { done: 1 } } } })) as never)
  const client = setup(initial), invalidate = spyOn(client, 'invalidateQueries')
  expect(await screen.findByRole('heading', { name: 'Ordner „Projects“ umbenennen?' })).toBeTruthy()
  expect(screen.getByText('Neuer Name: „Projekte“')).toBeTruthy()
  expect(confirm).not.toHaveBeenCalled()
  fireEvent.click(screen.getByRole('button', { name: 'Umbenennen' }))
  await waitFor(() => expect(confirm).toHaveBeenCalledWith({ path: { proposal_id: 'p' }, body: { selected_ids: [] }, throwOnError: true }))
  expect(await screen.findByText('Ordner „Projects“ heißt jetzt „Projekte“.')).toBeTruthy()
  expect(invalidate).toHaveBeenCalledWith({ queryKey: ['mail-folders'] })
  expect(invalidate).toHaveBeenCalledWith({ queryKey: ['mail-rules'] })
})

test('app destination delete card states the consequences and reports unassigned mail and disabled rules', async () => {
  const initial = message()
  initial.proposal = { kind: 'destination_delete', reason: 'Weg damit', items: [], destination_delete: { destination_id: 'f', kind: 'folder', name: 'Projects' } }
  spyOn(sdk, 'mailFoldersList').mockResolvedValue({ data: [{ id: 'f', kind: 'folder', name: 'Projects' }] } as never)
  const confirm = spyOn(sdk, 'chatProposalConfirm').mockImplementation((async () => ({ data: { ...initial, proposal_status: 'done', proposal: { ...initial.proposal!, result: { done: 1, unassigned: 3, disabled_rules: ['Auto filing'] } } } })) as never)
  setup(initial)
  expect(await screen.findByRole('heading', { name: 'Ordner „Projects“ löschen?' })).toBeTruthy()
  expect(screen.getByText('Die Zuordnung zu Mails wird entfernt. Die Mails bleiben in liam-e erhalten.')).toBeTruthy()
  expect(screen.getByText('Regeln, die diesen Eintrag verwenden, werden deaktiviert.')).toBeTruthy()
  fireEvent.click(screen.getByRole('button', { name: 'Löschen' }))
  await waitFor(() => expect(confirm).toHaveBeenCalledWith({ path: { proposal_id: 'p' }, body: { selected_ids: [] }, throwOnError: true }))
  expect(await screen.findByText(/Ordner „Projects“ gelöscht\. 3 Mails waren zugewiesen und sind jetzt ohne Ordner\./)).toBeTruthy()
  expect(screen.getByText(/Deaktivierte Regeln: Auto filing\./)).toBeTruthy()
})

test('app destination card disables the action when the destination is gone from the inventory', async () => {
  const initial = message()
  initial.proposal = { kind: 'destination_delete', reason: '', items: [], destination_delete: { destination_id: 'gone', kind: 'label', name: 'Alt' } }
  spyOn(sdk, 'mailFoldersList').mockResolvedValue({ data: [] } as never)
  setup(initial)
  expect(await screen.findByText(/ist nicht mehr vorhanden/)).toBeTruthy()
  expect((screen.getByRole('button', { name: 'Löschen' }) as HTMLButtonElement).disabled).toBe(true)
  expect((screen.getByRole('button', { name: 'Abbrechen' }) as HTMLButtonElement).disabled).toBe(false)
})

test.each([
  { action: 'create', proposalKind: 'provider_destination', kind: 'folder', inventory: 'provider-folders', button: 'Ordner anlegen', status: 'done' },
  { action: 'create', proposalKind: 'provider_destination', kind: 'label', inventory: 'provider-labels', button: 'Label anlegen', status: 'done' },
  { action: 'create', proposalKind: 'provider_destination', kind: 'folder', inventory: 'provider-folders', button: 'Ordner anlegen', status: 'failed' },
  { action: 'rename', proposalKind: 'provider_destination_rename', kind: 'folder', inventory: 'provider-folders', button: 'Umbenennen', status: 'done' },
  { action: 'delete', proposalKind: 'provider_destination_delete', kind: 'folder', inventory: 'provider-folders', button: 'Löschen', status: 'done' },
  { action: 'delete', proposalKind: 'provider_destination_delete', kind: 'folder', inventory: 'provider-folders', button: 'Löschen', status: 'failed' },
] as const)('$action of a $kind with status $status refreshes only the relevant inventory on success', async ({ action, proposalKind, kind, inventory, button, status }) => {
  const initial = message()
  initial.proposal = {
    kind: proposalKind, reason: '', items: [],
    provider_destination: { account_id: 'a', name: 'Projects', kind, action, new_name: action === 'rename' ? 'Archive' : undefined },
  }
  spyOn(sdk, 'mailAccountsList').mockResolvedValue({ data: [] } as never)
  spyOn(sdk, 'chatProposalConfirm').mockResolvedValue({ data: {
    ...initial, proposal_status: status, proposal: { ...initial.proposal, result: { done: status === 'done' ? 1 : 0 } },
  } } as never)
  const client = setup(initial)
  const key = [inventory, 'a']
  const sibling = [inventory, 'b']
  const otherInventory = [kind === 'folder' ? 'provider-labels' : 'provider-folders', 'a']
  const moveFolders = ['provider-folders', 'a', 'move']
  for (const queryKey of [key, sibling, otherInventory, moveFolders]) client.setQueryData(queryKey, [])
  fireEvent.click(await screen.findByRole('button', { name: button }))
  await waitFor(() => expect(client.getQueryData<ChatMessageOut[]>(['history', 'c'])?.[0]?.proposal_status).toBe(status))
  expect(client.getQueryState(key)?.isInvalidated).toBe(status === 'done')
  expect(client.getQueryState(sibling)?.isInvalidated).toBe(false)
  expect(client.getQueryState(otherInventory)?.isInvalidated).toBe(false)
  expect(client.getQueryState(moveFolders)?.isInvalidated).toBe(kind === 'folder' && status === 'done')
})

test('a folder creation that settles in history refreshes its account picker', async () => {
  const initial = message()
  initial.proposal = { kind: 'provider_destination', reason: '', items: [], provider_destination: { account_id: 'a', name: 'Projects', kind: 'folder' } }
  const clock = steppedClock(CLAIMED)
  let stored = runningCard({ proposal: initial.proposal })
  spyOn(sdk, 'mailAccountsList').mockResolvedValue({ data: [] } as never)
  spyOn(sdk, 'chatProposalConfirm').mockResolvedValue({ data: stored } as never)
  const client = setup(initial, clock, async () => [stored])
  const key = ['provider-folders', 'a']
  client.setQueryData(key, [])
  client.setQueryData(['provider-folders', 'b'], [])
  fireEvent.click(await screen.findByRole('button', { name: 'Ordner anlegen' }))
  await screen.findByText('Wird ausgeführt …')
  expect(client.getQueryState(key)?.isInvalidated).toBe(false)

  stored = { ...stored, proposal_status: 'done' }
  await clock.advance(3_000)
  await screen.findByText(de.proposal.providerDestination.doneFolder('Projects'))
  expect(client.getQueryState(key)?.isInvalidated).toBe(true)
  expect(client.getQueryState(['provider-folders', 'b'])?.isInvalidated).toBe(false)
})

test('provider destination rename card names account, current and new name', async () => {
  const initial = message()
  initial.proposal = { kind: 'provider_destination_rename', reason: 'Umbenennen', items: [], provider_destination: { account_id: 'a', name: 'Bestehend', kind: 'label', id: 'Label_1', action: 'rename', new_name: 'Neu' } }
  spyOn(sdk, 'mailAccountsList').mockResolvedValue({ data: [{ id: 'a', email_address: 'a@example.test', display_name: 'Work' }] } as never)
  const confirm = spyOn(sdk, 'chatProposalConfirm').mockImplementation((async () => ({ data: { ...initial, proposal_status: 'done', proposal: { ...initial.proposal!, result: { done: 1 } } } })) as never)
  setup(initial)
  expect(await screen.findByRole('heading', { name: 'Label „Bestehend“ beim Mailanbieter in „Neu“ umbenennen?' })).toBeTruthy()
  // The account name rides in on the accounts query, so wait for it like the rule card does.
  expect(await screen.findByText('Konto: Work')).toBeTruthy()
  expect(screen.getByText('Label: Bestehend → Neu')).toBeTruthy()
  expect(confirm).not.toHaveBeenCalled()
  fireEvent.click(screen.getByRole('button', { name: 'Umbenennen' }))
  await waitFor(() => expect(confirm).toHaveBeenCalledWith({ path: { proposal_id: 'p' }, body: { selected_ids: [] }, throwOnError: true }))
  expect(await screen.findByText('Label „Bestehend“ heißt beim Mailanbieter jetzt „Neu“.')).toBeTruthy()
})

test('provider folder delete card states the mail loss when the card says the mail is deleted', async () => {
  const initial = message()
  initial.proposal = { kind: 'provider_destination_delete', reason: 'Weg', items: [], provider_destination: { account_id: 'a', name: 'Voll', kind: 'folder', id: 'f2', action: 'delete', deletes_mail: true } }
  spyOn(sdk, 'mailAccountsList').mockResolvedValue({ data: [{ id: 'a', email_address: 'a@example.test', display_name: 'Work' }] } as never)
  const confirm = spyOn(sdk, 'chatProposalConfirm').mockImplementation((async () => ({ data: { ...initial, proposal_status: 'done', proposal: { ...initial.proposal!, result: { done: 1 } } } })) as never)
  setup(initial)
  expect(await screen.findByRole('heading', { name: 'Ordner „Voll“ beim Mailanbieter löschen?' })).toBeTruthy()
  // The mail fate is stated in the body and again as a danger notice above the button.
  expect(screen.getAllByText('Die Mails im Ordner werden mitgelöscht.').length).toBe(2)
  fireEvent.click(screen.getByRole('button', { name: 'Löschen' }))
  await waitFor(() => expect(confirm).toHaveBeenCalledWith({ path: { proposal_id: 'p' }, body: { selected_ids: [] }, throwOnError: true }))
  expect(await screen.findByText('Ordner „Voll“ beim Mailanbieter gelöscht.')).toBeTruthy()
})

test('a confirmed provider folder deletion reports that local cleanup is pending', async () => {
  const initial = message('partial')
  initial.proposal = {
    kind: 'provider_destination_delete', reason: '', items: [],
    provider_destination: { account_id: 'a', name: 'Projects', kind: 'folder', action: 'delete' },
    result: { done: 1, failed: [{ id: 'p', code: 'folder_cleanup_pending' }] },
  }
  spyOn(sdk, 'mailAccountsList').mockResolvedValue({ data: [] } as never)
  setup(initial)
  expect(await screen.findByText(de.proposal.providerDestination.deleteCleanupPending)).toBeTruthy()
  expect(screen.queryByRole('button', { name: 'Löschen' })).toBeNull()
})

test('provider label delete card states that the mail is kept', async () => {
  const initial = message()
  initial.proposal = { kind: 'provider_destination_delete', reason: 'Weg', items: [], provider_destination: { account_id: 'a', name: 'Alt', kind: 'label', id: 'Label_1', action: 'delete' } }
  spyOn(sdk, 'mailAccountsList').mockResolvedValue({ data: [] } as never)
  const confirm = spyOn(sdk, 'chatProposalConfirm').mockImplementation((async () => ({ data: { ...initial, proposal_status: 'done', proposal: { ...initial.proposal!, result: { done: 1 } } } })) as never)
  setup(initial)
  expect(await screen.findByRole('heading', { name: 'Label „Alt“ beim Mailanbieter löschen?' })).toBeTruthy()
  expect(screen.getByText('Nur das Label wird entfernt. Die Mails bleiben erhalten.')).toBeTruthy()
  fireEvent.click(screen.getByRole('button', { name: 'Löschen' }))
  await waitFor(() => expect(confirm).toHaveBeenCalledTimes(1))
  expect(await screen.findByText('Label „Alt“ beim Mailanbieter gelöscht. Die Mails sind erhalten.')).toBeTruthy()
})

test('provider delete card shows the refusal when the folder still holds mail and the card did not state it', async () => {
  const initial = message('failed')
  initial.proposal = { kind: 'provider_destination_delete', reason: '', items: [], provider_destination: { account_id: 'a', name: 'Voll', kind: 'folder', id: 'f2', action: 'delete' }, result: { done: 0, failed: [{ id: 'p', code: 'folder_not_empty' }] } }
  spyOn(sdk, 'mailAccountsList').mockResolvedValue({ data: [] } as never)
  setup(initial)
  expect(await screen.findByText(/enthält noch Mails und wurde nicht gelöscht/)).toBeTruthy()
  expect(screen.queryByRole('button', { name: 'Löschen' })).toBeNull()
})

test.each([
  ['update', 'Regel ändern', 'Regel geändert.'],
  ['pause', 'Regel pausieren', 'Regel pausiert.'],
  ['resume', 'Regel wieder aktivieren', 'Regel wieder aktiviert.'],
  ['delete', 'Regel löschen', 'Regel gelöscht.'],
] as const)('rule %s displays the target and needs an individual click', async (action, label, result) => {
  const initial = message()
  const previous = { id: 'target', version: 3, name: 'Projects', position: 4, sender_domain: ['example.test'], folder_id: 'f', is_active: action !== 'resume' }
  initial.proposal = { kind: 'rule', reason: 'Test', items: [], rule: {
    action, previous, name: action === 'update' ? 'Work' : previous.name,
    position: action === 'update' ? 8 : 4, sender_domain: previous.sender_domain, folder_id: 'f', is_active: action !== 'pause',
  } }
  spyOn(sdk, 'mailFoldersList').mockResolvedValue({ data: [{ id: 'f', name: 'Work folder', kind: 'folder' }] } as never)
  const confirm = spyOn(sdk, 'chatProposalConfirm').mockResolvedValue({ data: { ...initial, proposal_status: 'done',
    proposal: { ...initial.proposal, result: { done: 1, rule_id: 'target' } } } } as never)
  const client = setup(initial), invalidate = spyOn(client, 'invalidateQueries')
  expect(await screen.findByText('Projects')).toBeTruthy()
  expect(screen.queryByRole('checkbox')).toBeNull()
  if (action === 'update') {
    expect(screen.getByText('Bisher')).toBeTruthy()
    expect(screen.getByText('Vorschlag')).toBeTruthy()
    expect(screen.getByText('Work')).toBeTruthy()
    expect(screen.getByText('Aktiv · Reihenfolge: 8')).toBeTruthy()
  }
  if (action === 'delete') expect(screen.getByText(/Das Löschen lässt sich nicht rückgängig machen/)).toBeTruthy()
  if (action === 'pause') expect(screen.getByText('Pausiert · Reihenfolge: 4')).toBeTruthy()
  expect(confirm).not.toHaveBeenCalled()
  fireEvent.click(screen.getByRole('button', { name: label }))
  expect(await screen.findByText(result)).toBeTruthy()
  expect(confirm).toHaveBeenCalledTimes(1)
  expect(confirm).toHaveBeenCalledWith({ path: { proposal_id: 'p' }, body: { selected_ids: [] }, throwOnError: true })
  expect(invalidate).toHaveBeenCalledWith({ queryKey: ['mail-rules'] })
})

test('a stale rule card explains the conflict and can only be cancelled', async () => {
  const initial = message()
  const previous = { id: 'target', version: 3, name: 'Work', sender_domain: ['example.test'], label_ids: ['l'] }
  initial.proposal = { kind: 'rule', reason: 'Test', items: [], rule: { ...previous, previous, action: 'delete' } }
  spyOn(sdk, 'mailFoldersList').mockResolvedValue({ data: [{ id: 'l', name: 'Projects', kind: 'label' }] } as never)
  const confirm = spyOn(sdk, 'chatProposalConfirm').mockRejectedValue({ detail: { code: 'rule_version_conflict' } })
  const cancel = spyOn(sdk, 'chatProposalCancel').mockResolvedValue({ data: { ...initial, proposal_status: 'cancelled' } } as never)
  setup(initial)
  await screen.findByText('Label: Projects')
  const button = screen.getByRole('button', { name: 'Regel löschen' }) as HTMLButtonElement
  fireEvent.click(button)
  expect(await screen.findByText(/Die Regel wurde inzwischen geändert/)).toBeTruthy()
  expect(button.disabled).toBe(true)
  fireEvent.click(screen.getByRole('button', { name: 'Abbrechen' }))
  await waitFor(() => expect(cancel).toHaveBeenCalledTimes(1))
  expect(confirm).toHaveBeenCalledTimes(1)
})

test.each(['folder', 'label'] as const)('a rule can create a named %s on the same card', async kind => {
  const initial = message()
  initial.proposal = { kind: 'rule', reason: 'Test', items: [], rule: {
    name: 'Projects', sender_domain: ['example.test'], new_destination: { kind, name: 'Work' },
  } }
  const folders = spyOn(sdk, 'mailFoldersList')
  const confirm = spyOn(sdk, 'chatProposalConfirm').mockResolvedValue({ data: { ...initial, proposal_status: 'done',
    proposal: { ...initial.proposal, result: { done: 1 } } } } as never)
  const client = setup(initial), invalidate = spyOn(client, 'invalidateQueries')
  expect(await screen.findByText(kind === 'folder' ? 'Ordner: Work' : 'Label: Work')).toBeTruthy()
  expect(screen.getByText(/wird bei Bedarf angelegt/)).toBeTruthy()
  expect(folders).not.toHaveBeenCalled()
  expect(confirm).not.toHaveBeenCalled()
  fireEvent.click(screen.getByRole('button', { name: 'Regel anlegen' }))
  expect(await screen.findByText('Regel erstellt.')).toBeTruthy()
  expect(invalidate).toHaveBeenCalledWith({ queryKey: ['mail-folders'] })
})

test('deleting a paused rule without a remaining label explains the consequence in English', () => {
  const initial = message()
  const fields = { name: '<b>Projects</b>', sender_domain: ['example.test'], is_active: false }
  initial.proposal = { kind: 'rule', reason: '', items: [], rule: {
    ...fields, action: 'delete', previous: { ...fields, id: 'target', version: 3 },
  } }
  render(<QueryClientProvider client={testClient()}><TestRouter><I18nProvider locale="en">
    <ProposalCard message={initial} />
  </I18nProvider></TestRouter></QueryClientProvider>)
  expect(screen.getByText(fields.name)).toBeTruthy()
  expect(screen.getByText(/You can’t undo this deletion/)).toBeTruthy()
  expect((screen.getByRole('button', { name: 'Delete rule' }) as HTMLButtonElement).disabled).toBe(false)
})

function trashDeleteCard(kind: 'delete' | 'empty_trash', status = 'pending', result?: ProposalResult) {
  const card = message(status, result)
  card.proposal = { kind, reason: 'Papierkorb aufräumen', irreversible: true, items: [
    { id: 'a', kind: 'mail', title: 'Alpha', subtitle: 'absender@example.org · ada@example.test' },
    { id: 'b', kind: 'mail', title: 'Beta', subtitle: 'beta@example.org · ada@example.test' },
  ], result }
  return card
}

test('a permanent delete card warns it cannot be undone, confirms in danger tone and offers no undo', async () => {
  const initial = trashDeleteCard('delete')
  const confirm = spyOn(sdk, 'chatProposalConfirm').mockImplementation((async () => ({ data: { ...initial, proposal_status: 'done', proposal: { ...initial.proposal, result: { done: 2, undo_action_ids: [] } } } })) as never)
  setup(initial)
  expect(await screen.findByText('2 Mails endgültig löschen?')).toBeTruthy()
  expect(screen.getByText('Endgültiges Löschen lässt sich nicht rückgängig machen.')).toBeTruthy()
  // Irreversible kinds never offer a standing approval.
  expect(screen.queryByText('Ab jetzt immer erlauben')).toBeNull()
  const button = screen.getByRole('button', { name: '2 endgültig löschen' }) as HTMLButtonElement
  expect(button.className).toContain('le-btn--danger')
  fireEvent.click(button)
  // The destructive kind is confirmed only with an explicit acknowledgement of that kind.
  await waitFor(() => expect(confirm).toHaveBeenCalledWith({ path: { proposal_id: 'p' }, body: { selected_ids: ['a', 'b'], body: undefined, acknowledge: 'delete' }, throwOnError: true }))
  expect(await screen.findByText('2 Mails endgültig gelöscht.')).toBeTruthy()
  expect(screen.queryByRole('button', { name: 'Rückgängig' })).toBeNull()
})

test('a trash card confirms only the selected indexed mail', async () => {
  const initial = trashDeleteCard('empty_trash')
  const confirm = spyOn(sdk, 'chatProposalConfirm').mockImplementation((async () => ({ data: { ...initial, proposal_status: 'done', proposal: { ...initial.proposal, result: { done: 1, undo_action_ids: [] } } } })) as never)
  setup(initial)
  expect(await screen.findByText('2 Mails aus dem Papierkorb endgültig löschen?')).toBeTruthy()
  expect(screen.getByText('Endgültiges Löschen lässt sich nicht rückgängig machen.')).toBeTruthy()
  const button = screen.getByRole('button', { name: 'Auswahl endgültig löschen' }) as HTMLButtonElement
  expect(button.className).toContain('le-btn--danger')
  fireEvent.click(screen.getByRole('checkbox', { name: /Beta/ }))
  fireEvent.click(button)
  await waitFor(() => expect(confirm).toHaveBeenCalledWith({ path: { proposal_id: 'p' }, body: { selected_ids: ['a'], body: undefined, acknowledge: 'empty_trash' }, throwOnError: true }))
  expect(await screen.findByText('1 Mail endgültig gelöscht. Im Papierkorb können noch Mails liegen.')).toBeTruthy()
  expect(screen.queryByRole('button', { name: 'Rückgängig' })).toBeNull()
})

test('a partial trash card distinguishes confirmed and unconfirmed deletions', async () => {
  setup(trashDeleteCard('empty_trash', 'partial', {
    done: 1, failed: [{ id: 'b', code: 'delete_unconfirmed', outcome: 'unconfirmed' }],
  }))
  expect(await screen.findByText('1 Mail endgültig gelöscht. Bei 1 Mail ist offen, ob sie gelöscht wurde. Im Papierkorb können noch Mails liegen.')).toBeTruthy()
  expect(screen.queryByRole('button', { name: 'Auswahl endgültig löschen' })).toBeNull()
})

test('a settled delete card from history shows the result without an undo button', async () => {
  setup(trashDeleteCard('delete', 'done', { done: 2, undo_action_ids: [] }))
  expect(await screen.findByText('2 Mails endgültig gelöscht.')).toBeTruthy()
  expect(screen.queryByRole('button', { name: 'Rückgängig' })).toBeNull()
})

test('a Gmail trash card reports a refused confirmation when the account loses full access', async () => {
  const initial = trashDeleteCard('empty_trash')
  const failed = trashDeleteCard('empty_trash', 'failed', {
    done: 0, failed: [{ id: 'a', code: 'provider_action_unsupported' }, { id: 'b', code: 'provider_action_unsupported' }],
  })
  const confirm = spyOn(sdk, 'chatProposalConfirm').mockRejectedValue({ detail: { code: 'provider_action_unsupported' } })
  setup(initial, undefined, async () => [confirm.mock.calls.length ? failed : initial])
  fireEvent.click(await screen.findByRole('button', { name: 'Auswahl endgültig löschen' }))
  expect(await screen.findByText('Endgültiges Löschen ist für dieses Konto nicht verfügbar.')).toBeTruthy()
  await waitFor(() => expect(screen.queryByRole('button', { name: 'Auswahl endgültig löschen' })).toBeNull())
  expect(confirm).toHaveBeenCalledTimes(1)
  expect(screen.queryByRole('button', { name: 'Rückgängig' })).toBeNull()
})

test('rule update card separates alternatives, newsletter and exceptions on both versions', async () => {
  const initial = message()
  const previous = { id: 'rule', version: 1, name: 'Shops', flag: true, sender_domain: ['example.org'], except_subject_contains: ['Receipt'] }
  initial.proposal = { kind: 'rule', reason: '', items: [], rule: {
    action: 'update', previous, name: 'Shops', flag: true, newsletter: true,
    sender_address: ['one@example.org', 'two@example.org'], except_subject_contains: ['Receipt', 'Invoice'],
    except_sender_address: ['billing@example.org'], except_sender_domain: ['other.example'], except_recipient: ['work@example.org'],
  } }
  setup(initial)
  expect(await screen.findByText('Absenderdomain: example.org')).toBeTruthy()
  expect(screen.getByText('Ausnahme – Betreff enthält: Receipt')).toBeTruthy()
  expect(screen.getByText('Nur Newsletter')).toBeTruthy()
  expect(screen.getByText('Absenderadresse: one@example.org oder two@example.org')).toBeTruthy()
  expect(screen.getByText('Ausnahme – Betreff enthält: Receipt oder Invoice')).toBeTruthy()
  expect(screen.getByText('Ausnahme – Absenderadresse: billing@example.org')).toBeTruthy()
  expect(screen.getByText('Ausnahme – Absenderdomain: other.example')).toBeTruthy()
  expect(screen.getByText('Ausnahme – Empfängeradresse: work@example.org')).toBeTruthy()
})

type RoutineAction = 'create' | 'update' | 'pause' | 'resume' | 'delete'
const routineValues = {
  name: 'Morgenlage', prompt: 'Fasse neue Mails zusammen.', start_local: '2027-03-01T07:00', timezone: 'Europe/Berlin',
  rrule: 'FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR', account_ids: ['a'], calendar_source_ids: null, task_source: 'none' as const, task_source_account_id: null, skill_id: null, is_active: true,
}
/** A routine card as the server stores it: a change carries the routine it starts from. */
const routineCard = (action: RoutineAction = 'create', values: Partial<typeof routineValues> = {}, before: Partial<typeof routineValues> = values) => {
  const initial = message()
  const previous = action === 'create' ? null : { ...routineValues, ...before, id: 'r1', version: 1, is_active: action !== 'resume' }
  initial.proposal = {
    kind: 'routine', reason: 'Jeden Morgen', items: [],
    routine: { ...routineValues, ...values, action, previous, is_active: action !== 'pause' },
  }
  spyOn(sdk, 'mailAccountsList').mockResolvedValue({ data: [{ id: 'a', email_address: 'a@example.test', display_name: 'Work' }] } as never)
  spyOn(sdk, 'routinePreview').mockResolvedValue({ data: { times: ['2027-03-02T06:00:00Z'] } } as never)
  return initial
}

test('a routine card shows schedule, time zone, accounts and prompt, offers no standing approval and creates nothing before the click', async () => {
  const initial = routineCard()
  const create = spyOn(sdk, 'routineCreate')
  const confirm = spyOn(sdk, 'chatProposalConfirm').mockImplementation((async () => ({ data: { ...initial, proposal_status: 'done', proposal: { ...initial.proposal!, result: { done: 1, routine_id: 'r1' } } } })) as never)
  setup(initial)
  expect(await screen.findByText('Routine anlegen?')).toBeTruthy()
  expect(await screen.findByText('Zeitplan: Montag bis Freitag um 07:00')).toBeTruthy()
  expect(screen.getByText('Zeitzone: Europe/Berlin')).toBeTruthy()
  expect(await screen.findByText('Konten: Work')).toBeTruthy()
  expect(screen.getByText('Auftrag: Fasse neue Mails zusammen.')).toBeTruthy()
  expect(screen.getByText(/Es ändert sich nichts, bis du bestätigst/)).toBeTruthy()
  expect(screen.queryByText(/immer erlauben/)).toBeNull()
  expect(confirm).not.toHaveBeenCalled()
  expect(create).not.toHaveBeenCalled()
  fireEvent.click(screen.getByRole('button', { name: 'Routine anlegen' }))
  await waitFor(() => expect(confirm).toHaveBeenCalledWith({ path: { proposal_id: 'p' }, body: { selected_ids: [] }, throwOnError: true }))
  expect(await screen.findByText('Routine angelegt.')).toBeTruthy()
  expect(create).not.toHaveBeenCalled()
})

test('a routine card says a stale version needs a new proposal, and a deletion warns first', async () => {
  const initial = routineCard('delete')
  spyOn(sdk, 'chatProposalConfirm').mockRejectedValue({ detail: { code: 'routine_version_conflict', message: 'x' } } as never)
  setup(initial)
  expect(await screen.findByText('Routine löschen?')).toBeTruthy()
  expect(screen.getByText(/lässt sich nicht rückgängig machen/)).toBeTruthy()
  fireEvent.click(screen.getByRole('button', { name: 'Routine löschen' }))
  expect(await screen.findByText(/Die Routine wurde inzwischen geändert/)).toBeTruthy()
  expect((screen.getByRole('button', { name: 'Routine löschen' }) as HTMLButtonElement).disabled).toBe(true)
})

const routineConfirm = { create: 'Routine anlegen', update: 'Routine ändern', pause: 'Pausieren', resume: 'Fortsetzen', delete: 'Routine löschen' }
for (const action of ['create', 'pause', 'resume', 'delete'] as const) {
  test(`a routine card that asks to ${action} says the complete schedule, start and time zone, whatever the preview does`, async () => {
    // Every other Monday: a recurrence the editor cannot show, and one the card must still say.
    const initial = routineCard(action, { rrule: 'FREQ=WEEKLY;INTERVAL=2;BYDAY=MO' })
    const preview = spyOn(sdk, 'routinePreview').mockRejectedValue({ detail: { code: 'unavailable', message: 'x' } } as never)
    setup(initial)
    expect(await screen.findByText('Zeitplan: Alle 2 Wochen am Mo. um 07:00')).toBeTruthy()
    expect(screen.getByText(`Beginn: ${startText('2027-03-01T07:00', 'de')}`)).toBeTruthy()
    expect(screen.getByText('Zeitzone: Europe/Berlin')).toBeTruthy()
    expect(screen.queryByText(/Eigener Zeitplan/)).toBeNull()
    if (action === 'pause' || action === 'delete') expect(preview).not.toHaveBeenCalled()
    // The failed preview is said, and the card stays complete without it.
    else expect(await screen.findByText(/Die nächsten Läufe lassen sich gerade nicht berechnen/)).toBeTruthy()
    expect(screen.queryByText(/Nächste Läufe:/)).toBeNull()
    await waitFor(() => expect((screen.getByRole('button', { name: routineConfirm[action] }) as HTMLButtonElement).disabled).toBe(false))
  })
}

test('a routine card that changes the schedule says the stored one and the new one in full', async () => {
  const initial = routineCard('update', { rrule: 'FREQ=MONTHLY;BYMONTHDAY=31', start_local: '2027-03-31T18:30' }, { rrule: 'FREQ=HOURLY;INTERVAL=4' })
  spyOn(sdk, 'routinePreview').mockReturnValue(new Promise(() => {}) as never)
  setup(initial)
  // An hourly rule counts from its start; the 31st is not a day the editor offers.
  expect(await screen.findByText('Zeitplan: Alle 4 Stunden ab 07:00')).toBeTruthy()
  expect(screen.getByText('Zeitplan: Jeden Monat am 31. um 18:30')).toBeTruthy()
  expect(screen.getByText(`Beginn: ${startText('2027-03-01T07:00', 'de')}`)).toBeTruthy()
  expect(screen.getByText(`Beginn: ${startText('2027-03-31T18:30', 'de')}`)).toBeTruthy()
  expect(screen.getAllByText('Zeitzone: Europe/Berlin')).toHaveLength(2)
  // The preview is still loading: nothing on the card waits for it.
  expect(screen.queryByText(/Nächste Läufe/)).toBeNull()
  expect((screen.getByRole('button', { name: routineConfirm.update }) as HTMLButtonElement).disabled).toBe(false)
})

test('a routine card shows a rule it has no words for as it is stored', async () => {
  setup(routineCard('create', { rrule: 'FREQ=YEARLY;BYMONTH=3' }))
  expect(await screen.findByText('Zeitplan: Eigener Zeitplan (FREQ=YEARLY;BYMONTH=3)')).toBeTruthy()
})

type RoutineScope = { account_ids?: string[] | null; calendar_source_ids?: string[] | null; task_source?: 'none' | 'all' | 'unlinked' | 'account'; task_source_account_id?: string | null }
/** A change card between two scopes, with the accounts and calendars the app knows. */
const scopeChange = (before: RoutineScope, after: RoutineScope, accounts = [{ id: 'a', email_address: 'a@example.test', display_name: 'Work' }, { id: 'b', email_address: 'b@example.test', display_name: 'Home' }],
  calendars = [{ id: 'k1', name: 'Familie', provider: 'google' }, { id: 'k2', name: 'Team', provider: 'ics' }]) => {
  const initial = routineCard('update', after as never, before as never)
  spyOn(sdk, 'mailAccountsList').mockResolvedValue({ data: accounts } as never)
  spyOn(sdk, 'calendarSourcesList').mockResolvedValue({ data: calendars } as never)
  setup(initial)
}
/** The lines of the stored routine and of the proposed one, by their heading. */
const sides = async () => {
  const [before, proposed] = await Promise.all(['Bisher', 'Neu'].map(async heading => (await screen.findByRole('heading', { name: heading })).parentElement!))
  const lines = (side: HTMLElement) => Array.from(side.querySelectorAll('p'), line => line.textContent ?? '')
  return { before: lines(before!), proposed: lines(proposed!) }
}

test('a routine card that moves the tasks from one account to another names both accounts', async () => {
  scopeChange({ account_ids: ['a', 'b'], task_source: 'account', task_source_account_id: 'a' }, { account_ids: ['a', 'b'], task_source: 'account', task_source_account_id: 'b' })
  const { before, proposed } = await sides()
  expect(before).toContain('Aufgaben: Aufgaben des Kontos Work')
  expect(proposed).toContain('Aufgaben: Aufgaben des Kontos Home')
})

test('a routine card says a switch to no tasks, to no calendar and to no mail account', async () => {
  scopeChange({ account_ids: ['a'], calendar_source_ids: ['k1'], task_source: 'all' }, { account_ids: [], calendar_source_ids: [], task_source: 'none' })
  const { before, proposed } = await sides()
  expect(before).toEqual(expect.arrayContaining(['Konten: Work', 'Kalender: Familie', 'Aufgaben: Alle Aufgaben']))
  expect(proposed).toEqual(expect.arrayContaining(['Konten: Keine Mailkonten', 'Kalender: Keine Kalender', 'Aufgaben: Keine Aufgaben']))
  // A routine without a mail account needs no account to be looked up, and can be confirmed.
  await waitFor(() => expect((screen.getByRole('button', { name: routineConfirm.update }) as HTMLButtonElement).disabled).toBe(false))
})

test('every routine card says its three scopes, also the empty ones', async () => {
  for (const action of ['create', 'pause', 'resume', 'delete'] as const) {
    const initial = routineCard(action, { account_ids: [], calendar_source_ids: [] } as never)
    setup(initial)
    expect(await screen.findByText('Konten: Keine Mailkonten')).toBeTruthy()
    expect(screen.getByText('Kalender: Keine Kalender')).toBeTruthy()
    expect(screen.getByText('Aufgaben: Keine Aufgaben')).toBeTruthy()
    cleanup()
  }
})

const scopeLines = ['Konten', 'Kalender', 'Aufgaben']
const scopeCases: [string, RoutineScope, RoutineScope][] = [
  ['every account to one', { account_ids: null }, { account_ids: ['a'] }],
  ['one account to another', { account_ids: ['a'] }, { account_ids: ['b'] }],
  ['one account to none', { account_ids: ['a'] }, { account_ids: [] }],
  ['every account to none', { account_ids: null }, { account_ids: [] }],
  ['every calendar to one', { calendar_source_ids: null }, { calendar_source_ids: ['k1'] }],
  ['one calendar to another', { calendar_source_ids: ['k1'] }, { calendar_source_ids: ['k2'] }],
  ['every calendar to none', { calendar_source_ids: null }, { calendar_source_ids: [] }],
  ['a calendar the app no longer lists', { calendar_source_ids: ['k1'] }, { calendar_source_ids: ['gone'] }],
  ['all tasks to none', { task_source: 'all' }, { task_source: 'none' }],
  ['all tasks to those without an email', { task_source: 'all' }, { task_source: 'unlinked' }],
  ['the tasks of one account to all', { account_ids: ['a'], task_source: 'account', task_source_account_id: 'a' }, { account_ids: ['a'], task_source: 'all' }],
  ['the tasks of one account to those of another', { account_ids: ['a', 'b'], task_source: 'account', task_source_account_id: 'a' }, { account_ids: ['a', 'b'], task_source: 'account', task_source_account_id: 'b' }],
]
for (const [name, from, to] of scopeCases) {
  test(`a routine card reads differently on both sides for a change from ${name}`, async () => {
    scopeChange(from, to)
    const { before, proposed } = await sides()
    const scopes = (lines: string[]) => lines.filter(line => scopeLines.some(label => line.startsWith(`${label}: `)))
    // All three scopes are on both sides, and the two sides are not the same text.
    expect(scopes(before)).toHaveLength(3)
    expect(scopes(proposed)).toHaveLength(3)
    expect(scopes(proposed)).not.toEqual(scopes(before))
    expect(scopes(proposed).every(line => line.split(': ')[1]!.trim().length > 0)).toBe(true)
  })
}

test('a routine card tells two accounts or calendars of the same name apart', async () => {
  scopeChange({ account_ids: ['a'], calendar_source_ids: ['k1'], task_source: 'account', task_source_account_id: 'a' },
    { account_ids: ['b'], calendar_source_ids: ['k2'], task_source: 'account', task_source_account_id: 'b' },
    [{ id: 'a', email_address: 'a@example.test', display_name: 'Work' }, { id: 'b', email_address: 'b@example.test', display_name: 'Work' }],
    [{ id: 'k1', name: 'Familie', provider: 'google' }, { id: 'k2', name: 'Familie', provider: 'google' }])
  const { before, proposed } = await sides()
  expect(before).toEqual(expect.arrayContaining(['Konten: Work (a@example.test)', 'Kalender: Familie (k1)', 'Aufgaben: Aufgaben des Kontos Work (a@example.test)']))
  expect(proposed).toEqual(expect.arrayContaining(['Konten: Work (b@example.test)', 'Kalender: Familie (k2)', 'Aufgaben: Aufgaben des Kontos Work (b@example.test)']))
})

test('a label is told apart by its detail, then by its id, and only where another entry shares it', () => {
  const rows: Record<string, { label?: string; detail?: string }> = {
    one: { label: 'Work', detail: 'one@example.test' }, two: { label: 'Work', detail: 'two@example.test' },
    three: { label: 'Home', detail: 'three@example.test' }, four: { label: 'Team', detail: 'google' }, five: { label: 'Team', detail: 'google' }, six: {},
  }
  const name = distinctLabels([...Object.keys(rows), 'one'], id => rows[id]?.label, id => rows[id]?.detail)
  expect(Object.keys(rows).map(name)).toEqual(['Work (one@example.test)', 'Work (two@example.test)', 'Home', 'Team (four)', 'Team (five)', 'six'])
  expect(new Set(Object.keys(rows).map(name)).size).toBe(6)
})

test('a label never equals the text another entry can have, whether through a suffix or a comma', () => {
  // "Work (one@example.test)" is the name of one account and the suffixed form of another.
  const rows: Record<string, { label: string; detail: string }> = {
    one: { label: 'Work', detail: 'one@example.test' }, two: { label: 'Work (one@example.test)', detail: 'two@example.test' },
    three: { label: 'Work', detail: 'three@example.test' },
  }
  const name = distinctLabels(Object.keys(rows), id => rows[id]?.label, id => rows[id]?.detail)
  const suffixed = Object.keys(rows).map(name)
  expect(new Set(suffixed).size).toBe(3)
  // "A, B" is one entry in a comma list; it never reads as the two entries "A" and "B".
  const entries: Record<string, { label: string; detail: string }> = { x: { label: 'Work, Home', detail: 'x' }, y: { label: 'Work', detail: 'y' }, z: { label: 'Home', detail: 'z' } }
  const entry = distinctLabels(Object.keys(entries), id => entries[id]?.label, id => entries[id]?.detail)
  expect(entry('x')).toBe('“Work, Home”')
  expect([entry('y'), entry('z')].join(', ')).not.toBe(entry('x'))
})

test('a routine card says a name with a comma as one entry, so two scopes never read the same', async () => {
  scopeChange({ account_ids: ['a', 'b'], calendar_source_ids: ['k1', 'k2'] }, { account_ids: ['c'], calendar_source_ids: ['k3'] },
    [{ id: 'a', email_address: 'a@example.test', display_name: 'Work' }, { id: 'b', email_address: 'b@example.test', display_name: 'Home' }, { id: 'c', email_address: 'c@example.test', display_name: 'Work, Home' }],
    [{ id: 'k1', name: 'Familie', provider: 'google' }, { id: 'k2', name: 'Team', provider: 'ics' }, { id: 'k3', name: 'Familie, Team', provider: 'ics' }])
  const { before, proposed } = await sides()
  expect(before).toEqual(expect.arrayContaining(['Konten: Work, Home', 'Kalender: Familie, Team']))
  expect(proposed).toEqual(expect.arrayContaining(['Konten: “Work, Home”', 'Kalender: “Familie, Team”']))
})

test('a routine card whose task account no longer exists says so and cannot be confirmed', async () => {
  scopeChange({ account_ids: null, task_source: 'all' }, { account_ids: null, task_source: 'account', task_source_account_id: 'gone' })
  expect(await screen.findByText('Ein Konto gibt es nicht mehr.')).toBeTruthy()
  expect((screen.getByRole('button', { name: routineConfirm.update }) as HTMLButtonElement).disabled).toBe(true)
})

test('an unchanged skill reads the same on both sides of a routine change', async () => {
  const initial = routineCard('update', { name: 'Abendlage', skill_id: 's1' } as never, { skill_id: 's1' } as never)
  initial.proposal!.routine!.skill_name = 'Tagesbriefing'
  setup(initial)
  const { before, proposed } = await sides()
  expect(before).toContain('Skill: Tagesbriefing')
  expect(proposed).toContain('Skill: Tagesbriefing')
})

test.each(['pending', 'cancelled', 'failed', 'partial', 'running', 'unknown'])('a %s card never offers Continue', status => {
  const next = mock(() => {})
  const card: ChatMessageOut = { ...message(status, { done: 1 }), continuation: 'available' }
  render(<QueryClientProvider client={testClient()}><TestRouter><ProposalCard message={card} onContinue={next} /></TestRouter></QueryClientProvider>)
  expect(screen.queryByRole('button', { name: de.proposal.continueTask })).toBeNull()
  expect(next).not.toHaveBeenCalled()
})

test('the continuation limit explains how to resume and offers no further click', () => {
  const card: ChatMessageOut = { ...message('done', { done: 1 }), continuation: 'limit' }
  render(<QueryClientProvider client={testClient()}><TestRouter><ProposalCard message={card} onContinue={() => {}} /></TestRouter></QueryClientProvider>)
  expect(screen.getByText(de.errors.continuation_limit)).toBeTruthy()
  expect(screen.queryByRole('button', { name: de.proposal.continueTask })).toBeNull()
})

test.each([true, false])('listed mail progress survives a long run and offers recovered undo (reload %s)', async reload => {
  const clock = steppedClock(CLAIMED)
  const initial = message()
  const at = (processed: number) => runningCard({ proposal: {
    ...initial.proposal!, result: { done: processed, item_progress: { processed, total: 2 } },
  } })
  let stored = at(0)
  const confirm = spyOn(sdk, 'chatProposalConfirm').mockImplementation(unanswered as never)
  const undo = spyOn(sdk, 'mailActionsUndo').mockResolvedValue({ data: { expired: [], failed: [], skipped: [] } } as never)
  setup(reload ? stored : initial, clock, async () => [stored])
  if (!reload) {
    fireEvent.click(await screen.findByRole('button', { name: '2 abbestellen und archivieren' }))
    await clock.advance(3_000)
  }
  expect(await screen.findByText(de.proposal.search.progress(0, 2))).toBeTruthy()
  await clock.advance(63_000)
  stored = at(1)
  await clock.advance(3_000)
  expect(await screen.findByText(de.proposal.search.progress(1, 2))).toBeTruthy()
  stored = { ...stored, proposal_status: 'partial', proposal: { ...stored.proposal!, result: {
    ...stored.proposal!.result, failed: [{ id: 'b', code: 'interrupted', outcome: 'unconfirmed' }], undo_action_ids: ['first'],
  } } }
  await clock.advance(3_000)
  expect(await screen.findByText(/Beim Abbruch waren 1 von 2 bearbeitet/)).toBeTruthy()
  fireEvent.click(screen.getByRole('button', { name: de.proposal.undo }))
  await waitFor(() => expect(undo).toHaveBeenCalledWith({ body: { action_ids: ['first'] }, throwOnError: true }))
  expect(confirm).toHaveBeenCalledTimes(reload ? 0 : 1)
  expect(clock.delays()).not.toContain(3_000)
})

test('opening a recovered archive directly offers undo and distinguishes an unknown mail from deletion', async () => {
  const row = message('partial', { done: 120, item_progress: { processed: 120, total: 200 },
    failed: [{ id: 'next', code: 'interrupted', outcome: 'unconfirmed' }], undo_action_ids: ['saved'] })
  row.proposal!.kind = 'archive'
  setup(row)
  expect(await screen.findByRole('button', { name: de.proposal.undo })).toBeTruthy()
  expect(screen.getByText(/120 von 200 bearbeitet/).textContent).toContain(de.proposal.unknownMail)
  expect(screen.queryByText(/Löschung/)).toBeNull()
})
