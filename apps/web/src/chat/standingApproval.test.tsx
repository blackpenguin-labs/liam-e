// i18n-exempt: synthetic API fixtures and test labels.
import { afterEach, expect, mock, spyOn, test } from 'bun:test'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { createMemoryHistory, createRootRoute, createRouter, RouterContextProvider } from '@tanstack/react-router'
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { useState, type ReactNode } from 'react'
import * as sdk from '../api/generated/sdk.gen'
import type { ChatApprovalsOut, ChatMessageOut, Proposal, ProposalResult } from '../api/generated/types.gen'
import { de } from '../i18n/de'
import { approvalRefused, ChatApprovalError } from '../settings/chatApprovalsApi'
import { ProposalCard } from './ProposalCard'
import { ChatSessionProvider } from './session'
import { STANDING_UNDO_MS } from './StandingApproval'

const t = de.chatApprovals
const root = createRootRoute()
function TestRouter({ children }: { children: ReactNode }) {
  const [router] = useState(() => createRouter({ routeTree: root, history: createMemoryHistory({ initialEntries: ['/'] }) }))
  return <RouterContextProvider router={router}><ChatSessionProvider>{children}</ChatSessionProvider></RouterContextProvider>
}

type Clock = NonNullable<Parameters<typeof ProposalCard>[0]['clock']>
const context = { id: 'turn', revoked: false, mail_scope_version: 1 } as ChatMessageOut['context']

function card(kind: Proposal['kind'] = 'archive', status = 'pending', over: Partial<Proposal> = {}, result?: ProposalResult): ChatMessageOut {
  return {
    id: 'p', conversation_id: 'c', role: 'proposal', content: '', tool_name: '', created_at: '2026-12-01T09:00:00Z', extras: {}, stopped: false, context,
    proposal_status: status,
    proposal: { kind, reason: 'Synthetic', items: [{ id: 'm1', kind: 'mail', title: 'Alpha', subtitle: 'sender@example.org' }, { id: 'm2', kind: 'mail', title: 'Beta', subtitle: 'sender@example.org' }], result, ...over },
  }
}

const approvals = (over: Partial<ChatApprovalsOut> = {}): ChatApprovalsOut => ({ kinds: [], revision: 3, changed_at: null, owner_bound: true, ...over })
const answer = (data: unknown) => ({ data, response: { ok: true, status: 200 } })
const refusal = (status: number, code: string) => ({ error: { detail: { code, message: 'test-only' } }, response: { ok: false, status } })

function mount(message: ChatMessageOut, { state = approvals(), props = {} }: { state?: ChatApprovalsOut | 'unavailable'; props?: Partial<Parameters<typeof ProposalCard>[0]> } = {}) {
  const get = spyOn(sdk, 'chatApprovalsGet').mockImplementation((async () => state === 'unavailable' ? refusal(503, 'chat_approval_unavailable') : answer(state)) as never)
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  client.setQueryData(['conversations'], [{ id: 'c', title: 'Test', account_scope_json: JSON.stringify({ account_ids: ['a'], selection: 'a' }) }])
  const view = render(<QueryClientProvider client={client}><TestRouter><ProposalCard message={message} grantVersion={1} {...props} /></TestRouter></QueryClientProvider>)
  const rerender = (next: ChatMessageOut, nextProps: Partial<Parameters<typeof ProposalCard>[0]> = props) =>
    view.rerender(<QueryClientProvider client={client}><TestRouter><ProposalCard message={next} grantVersion={1} {...nextProps} /></TestRouter></QueryClientProvider>)
  return { client, get, rerender }
}

/** Matches text that contains `text` literally: every regex metacharacter is escaped, the backslash included. */
const containing = (text: string) => new RegExp(text.replace(/[.*+?^${}()|[\]\\]/gu, '\\$&'), 'u')
const option = () => screen.findByRole('checkbox', { name: t.cardOption })
const noOption = async (get: { mock: { calls: unknown[] } }, expectedCalls = 1) => {
  await waitFor(() => expect(get.mock.calls.length).toBe(expectedCalls))
  // Let the answer settle before asserting that nothing appeared.
  await act(async () => { await Promise.resolve() })
  expect(screen.queryByRole('checkbox', { name: t.cardOption })).toBeNull()
}

afterEach(() => { cleanup(); mock.restore(); window.sessionStorage.clear() })

test('an open archive card offers the choice unticked, and a plain confirmation stores no approval', async () => {
  const done = card('archive', 'done', {}, { done: 2, undo_action_ids: ['u1', 'u2'] })
  const confirm = spyOn(sdk, 'chatProposalConfirm').mockImplementation((async () => ({ data: done })) as never)
  const enable = spyOn(sdk, 'chatApprovalEnable')
  mount(card())
  const box = await option() as HTMLInputElement
  expect(box.checked).toBe(false)
  expect(screen.queryByText(t.cardOptionHint(t.kinds.archive))).toBeNull()
  fireEvent.click(screen.getByRole('button', { name: '2 archivieren' }))
  expect(await screen.findByText('2 Mails archiviert.')).toBeTruthy()
  expect(confirm).toHaveBeenCalledTimes(1)
  expect(enable).not.toHaveBeenCalled()
  expect(screen.queryByText(t.cardEnabled(t.kinds.archive))).toBeNull()
  // A click confirmed this card: it is not shown as carried out without asking.
  expect(screen.queryByText(t.cardExecuted)).toBeNull()
})

test('ticking the choice changes nothing by itself; the confirmed card then stores the approval with the revision it read', async () => {
  const order: string[] = []
  const done = card('archive', 'done', {}, { done: 2, undo_action_ids: ['u1', 'u2'] })
  const confirm = spyOn(sdk, 'chatProposalConfirm').mockImplementation((async () => { order.push('confirm'); return { data: done } }) as never)
  const enable = spyOn(sdk, 'chatApprovalEnable').mockImplementation((async () => { order.push('enable'); return answer(approvals({ kinds: ['archive'], revision: 4 })) }) as never)
  const { client } = mount(card())
  fireEvent.click(await option())
  expect(screen.getByText(t.cardOptionHint(t.kinds.archive))).toBeTruthy()
  expect(enable).not.toHaveBeenCalled()
  expect(confirm).not.toHaveBeenCalled()
  fireEvent.click(screen.getByRole('button', { name: '2 archivieren' }))
  expect(await screen.findByText(t.cardEnabled(t.kinds.archive))).toBeTruthy()
  expect(order).toEqual(['confirm', 'enable'])
  expect(enable.mock.calls[0]?.[0]?.body).toEqual({ kind: 'archive', expected_revision: 3 })
  expect(confirm.mock.calls[0]?.[0]?.body).toMatchObject({ selected_ids: ['m1', 'm2'] })
  expect(client.getQueryData<ChatApprovalsOut>(['chat-approvals'])?.kinds).toEqual(['archive'])
  // The click path keeps its own result and undo.
  expect(screen.getByText('2 Mails archiviert.')).toBeTruthy()
  expect(screen.getByRole('button', { name: 'Rückgängig' })).toBeTruthy()
})

test('a refused confirmation stores no approval even when the choice is ticked', async () => {
  spyOn(sdk, 'chatProposalConfirm').mockImplementation((async () => { throw { detail: { code: 'proposal_context_revoked' } } }) as never)
  const enable = spyOn(sdk, 'chatApprovalEnable')
  mount(card())
  fireEvent.click(await option())
  fireEvent.click(screen.getByRole('button', { name: '2 archivieren' }))
  expect(await screen.findByText(de.proposalErrors.proposal_context_revoked)).toBeTruthy()
  expect(enable).not.toHaveBeenCalled()
})

test('a card that failed entirely stores no approval', async () => {
  const failed = card('archive', 'failed', {}, { done: 0, failed: [{ id: 'm1', code: 'item_gone' }] })
  spyOn(sdk, 'chatProposalConfirm').mockImplementation((async () => ({ data: failed })) as never)
  const enable = spyOn(sdk, 'chatApprovalEnable')
  mount(card())
  fireEvent.click(await option())
  fireEvent.click(screen.getByRole('button', { name: '2 archivieren' }))
  expect(await screen.findByText(de.proposalErrors.item_gone)).toBeTruthy()
  expect(enable).not.toHaveBeenCalled()
})

test('an approval changed elsewhere is not stored: the card stays carried out and says so', async () => {
  const done = card('archive', 'done', {}, { done: 2, undo_action_ids: ['u1', 'u2'] })
  spyOn(sdk, 'chatProposalConfirm').mockImplementation((async () => ({ data: done })) as never)
  const enable = spyOn(sdk, 'chatApprovalEnable').mockImplementation((async () => refusal(409, 'chat_approval_conflict')) as never)
  mount(card())
  fireEvent.click(await option())
  fireEvent.click(screen.getByRole('button', { name: '2 archivieren' }))
  expect(await screen.findByText(containing(t.cardEnableFailed))).toBeTruthy()
  expect(screen.getByText(containing(t.errorConflict))).toBeTruthy()
  expect(enable).toHaveBeenCalledTimes(1)
  expect(screen.getByText('2 Mails archiviert.')).toBeTruthy()
  expect(screen.queryByText(t.cardEnabled(t.kinds.archive))).toBeNull()
})

test.each([
  ['stored', 'enabled'], ['not stored', 'failed'], ['unreadable', 'unknown'],
] as const)('a turn-on whose answer is lost reads the state again and reports what it finds (%s)', async (_case, expected) => {
  // No answer is no refusal: the server may have stored the approval before the connection broke.
  const done = card('archive', 'done', {}, { done: 2, undo_action_ids: ['u1', 'u2'] })
  spyOn(sdk, 'chatProposalConfirm').mockImplementation((async () => ({ data: done })) as never)
  const enable = spyOn(sdk, 'chatApprovalEnable').mockImplementation((async () => { throw new TypeError('test-only') }) as never)
  const { get } = mount(card())
  fireEvent.click(await option())
  const reads = get.mock.calls.length
  get.mockImplementation((async () => expected === 'unknown' ? refusal(503, 'chat_approval_unavailable')
    : answer(approvals({ revision: 4, kinds: expected === 'enabled' ? ['archive'] : [] }))) as never)
  fireEvent.click(screen.getByRole('button', { name: '2 archivieren' }))
  if (expected === 'enabled') expect(await screen.findByText(containing(t.cardEnabled(t.kinds.archive)))).toBeTruthy()
  else if (expected === 'failed') expect(await screen.findByText(containing(t.cardEnableFailed))).toBeTruthy()
  else expect(await screen.findByText(containing(t.cardEnableUnknown))).toBeTruthy()
  // Only an unreadable state leaves the outcome open; nothing then claims the approval was or was not given.
  expect(screen.queryByText(containing(t.cardEnableUnknown)) !== null).toBe(expected === 'unknown')
  if (expected === 'unknown') {
    expect(screen.queryByText(containing(t.cardEnableFailed))).toBeNull()
    expect(screen.queryByText(containing(t.cardEnabled(t.kinds.archive)))).toBeNull()
  }
  expect(get.mock.calls.length).toBeGreaterThan(reads)
  expect(enable).toHaveBeenCalledTimes(1)
  expect(screen.getByText('2 Mails archiviert.')).toBeTruthy()
})

test.each([
  ['the turn-on committed late', ['archive'] as const, 4],
  ['another change overtook it', [] as const, 4],
] as const)('a read with an unchanged revision is no failure; a later read settles it (%s)', async (_case, kinds, revision) => {
  // The recovery read can finish before the turn-on it asks about is committed.
  const done = card('archive', 'done', {}, { done: 2, undo_action_ids: ['u1', 'u2'] })
  spyOn(sdk, 'chatProposalConfirm').mockImplementation((async () => ({ data: done })) as never)
  const enable = spyOn(sdk, 'chatApprovalEnable').mockImplementation((async () => { throw new TypeError('test-only') }) as never)
  const { client } = mount(card())
  fireEvent.click(await option())
  fireEvent.click(screen.getByRole('button', { name: '2 archivieren' }))
  expect(await screen.findByText(containing(t.cardEnableUnknown))).toBeTruthy()
  expect(screen.queryByText(containing(t.cardEnableFailed))).toBeNull()
  act(() => { client.setQueryData(['chat-approvals'], approvals({ kinds: [...kinds], revision })) })
  const settled = kinds.length ? t.cardEnabled(t.kinds.archive) : t.cardEnableFailed
  expect(await screen.findByText(containing(settled))).toBeTruthy()
  expect(screen.queryByText(containing(t.cardEnableUnknown))).toBeNull()
  // Settled stays settled: a later withdrawal does not rewrite what the card reported.
  act(() => { client.setQueryData(['chat-approvals'], approvals({ revision: 5 })) })
  expect(screen.getByText(containing(settled))).toBeTruthy()
  expect(enable).toHaveBeenCalledTimes(1)
})

test('a server error on the turn-on counts as a lost answer, a refusal with an answer does not', async () => {
  const done = card('archive', 'done', {}, { done: 2, undo_action_ids: ['u1', 'u2'] })
  spyOn(sdk, 'chatProposalConfirm').mockImplementation((async () => ({ data: done })) as never)
  spyOn(sdk, 'chatApprovalEnable').mockImplementation((async () => ({ error: 'test-only', response: { ok: false, status: 502 } })) as never)
  const { get } = mount(card())
  fireEvent.click(await option())
  get.mockImplementation((async () => answer(approvals({ revision: 4, kinds: ['archive'] }))) as never)
  fireEvent.click(screen.getByRole('button', { name: '2 archivieren' }))
  expect(await screen.findByText(containing(t.cardEnabled(t.kinds.archive)))).toBeTruthy()
  expect(approvalRefused(new ChatApprovalError(502, 'test-only'))).toBe(false)
  expect(approvalRefused(new ChatApprovalError(undefined, undefined))).toBe(false)
  expect(approvalRefused(new TypeError('test-only'))).toBe(false)
  expect(approvalRefused(new ChatApprovalError(409, { detail: { code: 'chat_approval_conflict' } }))).toBe(true)
  expect(approvalRefused(new ChatApprovalError(403, { detail: { code: 'chat_approval_owner_required' } }))).toBe(true)
  expect(approvalRefused(new ChatApprovalError(503, { detail: { code: 'caller_identity_unavailable' } }))).toBe(true)
})

test('a withdrawal in another tab that is read while the card is confirmed is not undone with the newer revision', async () => {
  // Regression: the approval was stored with whatever revision the cache held once the confirmation
  // was back, so a withdrawal elsewhere plus a focus refetch silently approved the kind again.
  const done = card('archive', 'done', {}, { done: 2, undo_action_ids: ['u1', 'u2'] })
  let finish = () => {}
  spyOn(sdk, 'chatProposalConfirm').mockImplementation((() => new Promise(resolve => { finish = () => resolve({ data: done }) })) as never)
  const enable = spyOn(sdk, 'chatApprovalEnable').mockImplementation((async () => answer(approvals({ kinds: ['archive'], revision: 6 }))) as never)
  const { client } = mount(card())
  fireEvent.click(await option())
  fireEvent.click(screen.getByRole('button', { name: '2 archivieren' }))
  // The other tab approved and withdrew the kind; the refetch lands before the confirmation answers.
  act(() => { client.setQueryData(['chat-approvals'], approvals({ revision: 5 })) })
  await act(async () => { finish() })
  expect(await screen.findByText(containing(t.cardEnableFailed))).toBeTruthy()
  expect(screen.getByText(containing(t.errorConflict))).toBeTruthy()
  expect(enable).not.toHaveBeenCalled()
  expect(client.getQueryData<ChatApprovalsOut>(['chat-approvals'])).toEqual(approvals({ revision: 5 }))
  // The card itself was confirmed and keeps its result.
  expect(screen.getByText('2 Mails archiviert.')).toBeTruthy()
})

test('the approval is sent with the revision of the click, also when nothing was read in between', async () => {
  const done = card('archive', 'done', {}, { done: 2, undo_action_ids: ['u1', 'u2'] })
  let finish = () => {}
  spyOn(sdk, 'chatProposalConfirm').mockImplementation((() => new Promise(resolve => { finish = () => resolve({ data: done }) })) as never)
  // The server saw the withdrawal; this tab did not. The stale revision is refused there.
  const enable = spyOn(sdk, 'chatApprovalEnable').mockImplementation((async () => refusal(409, 'chat_approval_conflict')) as never)
  mount(card())
  fireEvent.click(await option())
  fireEvent.click(screen.getByRole('button', { name: '2 archivieren' }))
  await act(async () => { finish() })
  expect(await screen.findByText(containing(t.errorConflict))).toBeTruthy()
  expect(enable.mock.calls.map(call => call[0]?.body)).toEqual([{ kind: 'archive', expected_revision: 3 }])
  expect(screen.queryByText(t.cardEnabled(t.kinds.archive))).toBeNull()
})

test('only a box ticked at the click counts: ticking it while the card is being confirmed stores nothing', async () => {
  const done = card('archive', 'done', {}, { done: 2, undo_action_ids: ['u1', 'u2'] })
  let finish = () => {}
  spyOn(sdk, 'chatProposalConfirm').mockImplementation((() => new Promise(resolve => { finish = () => resolve({ data: done }) })) as never)
  const enable = spyOn(sdk, 'chatApprovalEnable')
  mount(card())
  const box = await option()
  fireEvent.click(screen.getByRole('button', { name: '2 archivieren' }))
  fireEvent.click(box)
  await act(async () => { finish() })
  expect(await screen.findByText('2 Mails archiviert.')).toBeTruthy()
  expect(enable).not.toHaveBeenCalled()
})

test('a tick does not outlive a change of the approvals: the box reads unticked and the confirmation stores nothing', async () => {
  const done = card('archive', 'done', {}, { done: 2, undo_action_ids: ['u1', 'u2'] })
  spyOn(sdk, 'chatProposalConfirm').mockImplementation((async () => ({ data: done })) as never)
  const enable = spyOn(sdk, 'chatApprovalEnable')
  const { client } = mount(card())
  fireEvent.click(await option())
  expect((await option() as HTMLInputElement).checked).toBe(true)
  // The kind was withdrawn in another tab before the owner confirmed this card.
  act(() => { client.setQueryData(['chat-approvals'], approvals({ revision: 4 })) })
  await waitFor(() => expect((screen.getByRole('checkbox', { name: t.cardOption }) as HTMLInputElement).checked).toBe(false))
  expect(screen.queryByText(t.cardOptionHint(t.kinds.archive))).toBeNull()
  fireEvent.click(screen.getByRole('button', { name: '2 archivieren' }))
  expect(await screen.findByText('2 Mails archiviert.')).toBeTruthy()
  expect(enable).not.toHaveBeenCalled()
  expect(screen.queryByText(containing(t.cardEnableFailed))).toBeNull()
})

test('a calendar card binds the choice at its own confirmation click too', async () => {
  spyOn(sdk, 'calendarSourcesList').mockResolvedValue({ data: [{ id: 's', name: 'Planung', is_active: true, chat_access: 'writable', capabilities: ['read', 'write'] }] } as never)
  const change: Partial<Proposal> = { items: [], calendar: { action: 'update', source_id: 's', timezone: 'Europe/Berlin', before: { source_id: 's', title: 'Bisher', start_date: '2026-12-01', end_date: '2026-12-02' }, after: { title: 'Neu', start_date: '2026-12-02', end_date: '2026-12-03' } } as Proposal['calendar'] }
  spyOn(sdk, 'chatProposalConfirm').mockImplementation((async () => ({ data: card('calendar', 'done', change), response: { status: 200 } })) as never)
  const enable = spyOn(sdk, 'chatApprovalEnable').mockImplementation((async () => answer(approvals({ kinds: ['calendar'], revision: 4 }))) as never)
  mount(card('calendar', 'pending', change))
  fireEvent.click(await option())
  fireEvent.click(await screen.findByRole('button', { name: 'Bestätigen' }))
  expect(await screen.findByText(t.cardEnabled(t.kinds.calendar))).toBeTruthy()
  expect(enable.mock.calls.map(call => call[0]?.body)).toEqual([{ kind: 'calendar', expected_revision: 3 }])
})

for (const kind of ['send', 'unsubscribe'] as const) test(`a ${kind} card never offers the choice and never asks for the approvals`, async () => {
  const message = card(kind, 'pending', kind === 'send'
    ? { irreversible: true, items: [], draft: { account_id: 'a', to: ['reader@example.org'], cc: [], subject: 'Synthetic', body: 'Synthetic', mode: 'new', quote: '', reply_to_message_id: null } }
    : { irreversible: true, items: [{ id: 's1', kind: 'sender', title: 'Alpha', subtitle: '2 Mails', method: 'post' }] })
  const { get } = mount(message)
  expect(await screen.findByRole('button', { name: kind === 'send' ? 'Senden' : '1 abbestellen und archivieren' })).toBeTruthy()
  expect(screen.queryByRole('checkbox', { name: t.cardOption })).toBeNull()
  expect(get).not.toHaveBeenCalled()
})

test('a deletion that cannot be undone never offers the choice, while the same kind without deletion does', async () => {
  const googleTask = (action: 'edit' | 'delete'): Partial<Proposal> => ({
    items: [], irreversible: action === 'delete',
    google_task: { list_title: 'Projekte', list_id: 'list', binding_id: 'binding', revision: 1, before: { id: 'one', title: 'Plan', notes: 'Entwurf', completed: false, due: null, etag: 'v1' }, change: action === 'edit' ? { action, title: 'Plan B' } : { action } } as Proposal['google_task'],
  })
  const first = mount(card('google_task', 'pending', googleTask('delete')))
  expect(await screen.findByRole('button', { name: de.googleTasks.remove })).toBeTruthy()
  expect(screen.queryByRole('checkbox', { name: t.cardOption })).toBeNull()
  expect(first.get).not.toHaveBeenCalled()
  cleanup(); mock.restore()
  mount(card('google_task', 'pending', googleTask('edit')))
  expect(await option()).toBeTruthy()
})

test('a kind that is already approved, an unbound owner and unreadable approvals offer no choice', async () => {
  const first = mount(card(), { state: approvals({ kinds: ['archive'] }) })
  await noOption(first.get)
  cleanup(); mock.restore()
  const second = mount(card(), { state: approvals({ owner_bound: false }) })
  await noOption(second.get)
  cleanup(); mock.restore()
  const third = mount(card(), { state: 'unavailable' })
  await noOption(third.get)
  // The card itself still works with its click.
  expect(screen.getByRole('button', { name: '2 archivieren' })).toBeTruthy()
})

test('a card from a revoked context can only be discarded and offers no choice', async () => {
  const { get } = mount(card(), { props: { oldGrant: true } })
  expect(await screen.findByRole('button', { name: de.controls.cancel })).toBeTruthy()
  expect(screen.queryByRole('checkbox', { name: t.cardOption })).toBeNull()
  expect(get).not.toHaveBeenCalled()
})

test('a card a standing approval carried out says so and offers undo while its turn is fresh', async () => {
  let now = 1_000, callback = () => {}, delay = 0
  const clock: Clock = { now: () => now, setTimeout: (fn, ms) => { callback = fn; delay = ms; return 1 as unknown as ReturnType<typeof setTimeout> }, clearTimeout: () => {} }
  const undo = spyOn(sdk, 'mailActionsUndo').mockImplementation((async () => ({ data: { restored: ['u1', 'u2'], skipped: [], expired: [], failed: [] } })) as never)
  const confirm = spyOn(sdk, 'chatProposalConfirm')
  const { get } = mount(card('archive', 'done', { standing_approval: true }, { done: 2, undo_action_ids: ['u1', 'u2'] }), { props: { clock, fresh: true } })
  expect(await screen.findByText('2 Mails archiviert.')).toBeTruthy()
  expect(screen.getByText(t.cardExecuted)).toBeTruthy()
  expect(screen.getByRole('link', { name: t.cardSettings }).getAttribute('href')).toBe('/settings/chat')
  // No confirm button, no choice, no request for the approvals: the card is settled.
  expect(screen.queryByRole('button', { name: '2 archivieren' })).toBeNull()
  expect(screen.queryByRole('checkbox', { name: t.cardOption })).toBeNull()
  expect(get).not.toHaveBeenCalled()
  expect(confirm).not.toHaveBeenCalled()
  await waitFor(() => expect(delay).toBe(STANDING_UNDO_MS))
  fireEvent.click(screen.getByRole('button', { name: 'Rückgängig' }))
  expect(await screen.findByText(de.proposal.undone)).toBeTruthy()
  expect(undo.mock.calls[0]?.[0]?.body).toEqual({ action_ids: ['u1', 'u2'] })
  act(() => { now += STANDING_UNDO_MS; callback() })
  expect(screen.queryByRole('button', { name: 'Rückgängig' })).toBeNull()
})

test('a card stopped part-way says how far it got and offers undo for the mails it changed', async () => {
  // The answer was stopped after the first of two mails: the server stores the card as partial.
  const undo = spyOn(sdk, 'mailActionsUndo').mockImplementation((async () => ({ data: { restored: ['u1'], skipped: [], expired: [], failed: [] } })) as never)
  mount(card('archive', 'partial', { standing_approval: true }, { done: 1, undo_action_ids: ['u1'], failed: [{ id: 'm2', code: 'interrupted' }] }), { props: { fresh: true } })
  expect(await screen.findByText(containing('1 Mail archiviert.'))).toBeTruthy()
  expect(screen.getByText(containing(de.proposal.partial.archive(1).trim()))).toBeTruthy()
  expect(screen.getByText(t.cardExecuted)).toBeTruthy()
  fireEvent.click(screen.getByRole('button', { name: 'Rückgängig' }))
  await waitFor(() => expect(undo.mock.calls[0]?.[0]?.body).toEqual({ action_ids: ['u1'] }))
})

test('the undo of a card carried out without asking ends with its window and is not offered in old history', async () => {
  let now = 0, callback = () => {}
  const clock: Clock = { now: () => now, setTimeout: fn => { callback = fn; return 1 as unknown as ReturnType<typeof setTimeout> }, clearTimeout: () => {} }
  const executed = card('archive', 'done', { standing_approval: true }, { done: 2, undo_action_ids: ['u1', 'u2'] })
  const { rerender } = mount(executed, { props: { clock } })
  // Old history: the note stays, the undo does not appear.
  expect(await screen.findByText(t.cardExecuted)).toBeTruthy()
  expect(screen.queryByRole('button', { name: 'Rückgängig' })).toBeNull()
  // The row was on screen before its turn ended; the window opens once the turn shows it.
  rerender(executed, { clock, fresh: true })
  expect(await screen.findByRole('button', { name: 'Rückgängig' })).toBeTruthy()
  act(() => { now = STANDING_UNDO_MS; callback() })
  expect(screen.queryByRole('button', { name: 'Rückgängig' })).toBeNull()
  // Showing the card again never opens a second window.
  rerender(executed, { clock, fresh: true })
  expect(screen.queryByRole('button', { name: 'Rückgängig' })).toBeNull()
  expect(screen.getByText('2 Mails archiviert.')).toBeTruthy()
})

test('a filing a standing approval carried out shows its result and the note, without undo', async () => {
  mount(card('filing', 'done', { standing_approval: true, filing: { set_folder: true, folder_id: 'f' } as Proposal['filing'] }, { done: 2 }), { props: { fresh: true } })
  expect(await screen.findByText(de.mailFiling.filingDone)).toBeTruthy()
  expect(screen.getByText(t.cardExecuted)).toBeTruthy()
  expect(screen.queryByRole('button', { name: 'Rückgängig' })).toBeNull()
})

test.each([
  ['recovered as not applied', 'failed', { failed: [{ id: 's', code: 'calendar_write_not_applied' }] }],
  ['still unresolved', 'unknown', undefined],
] as const)('a calendar card %s keeps the marker without claiming that it ran', async (_case, status, result) => {
  spyOn(sdk, 'calendarSourcesList').mockResolvedValue({ data: [] } as never)
  const change: Partial<Proposal> = { standing_approval: true, items: [], calendar: { action: 'update', source_id: 's', timezone: 'Europe/Berlin' } as Proposal['calendar'] }
  mount(card('calendar', status, change, result as unknown as ProposalResult | undefined), { props: { fresh: true } })
  expect(await screen.findByText(de.calendar.writeErrors.calendar_unavailable)).toBeTruthy()
  expect(screen.getByText(t.cardApproved)).toBeTruthy()
  expect(screen.queryByText(t.cardExecuted)).toBeNull()
})

test('a card that stayed open despite an approval is an ordinary open card', async () => {
  // A revoked turn context or a failed check leaves the card pending and unmarked on the server.
  const { get } = mount(card('archive', 'pending', { standing_approval: false }), { state: approvals({ kinds: ['archive'] }) })
  expect(await screen.findByRole('button', { name: '2 archivieren' })).toBeTruthy()
  expect(screen.queryByText(t.cardExecuted)).toBeNull()
  await noOption(get)
})
