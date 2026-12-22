// i18n-exempt: API query keys, error codes and proposal kinds.
import { queryOptions, type QueryClient } from '@tanstack/react-query'
import { useEffect, useSyncExternalStore } from 'react'
import { chatApprovalDisable, chatApprovalEnable, chatApprovalsGet } from '../api/generated/sdk.gen'
import type { ChatApprovalEnable, ChatApprovalsOut, ChatApprovalWithdrawn, Proposal } from '../api/generated/types.gen'
import { ApiError } from '../api/unwrap'
import type { Catalogue } from '../i18n/catalogue'

export type { ChatApprovalsOut }
export type ApprovableKind = ChatApprovalEnable['kind']

// The kinds a standing approval can cover, in the order and groups the settings show them. The
// server decides what is approvable; a kind missing here is simply never offered.
export const APPROVAL_GROUPS = [
  { id: 'mail', kinds: ['archive', 'trash', 'mark_read', 'mark_unread', 'flag', 'unflag', 'spam', 'restore', 'move', 'label'] },
  { id: 'filing', kinds: ['filing'] },
  { id: 'tasks', kinds: ['task', 'google_task'] },
  { id: 'calendar', kinds: ['calendar'] },
] as const satisfies readonly { id: string; kinds: readonly ApprovableKind[] }[]

const APPROVABLE: ReadonlySet<string> = new Set(APPROVAL_GROUPS.flatMap(group => group.kinds))

/** The kind a card could be approved under, or nothing: excluded kinds and deletions that cannot be undone. */
export function approvableKind(proposal: Pick<Proposal, 'kind' | 'irreversible' | 'search'> | null | undefined): ApprovableKind | undefined {
  if (!proposal || proposal.irreversible || proposal.search || !APPROVABLE.has(proposal.kind)) return undefined
  return proposal.kind as ApprovableKind
}

export class ChatApprovalError extends ApiError {
  readonly status?: number

  constructor(status: number | undefined, cause: unknown) {
    super(cause)
    this.status = status
  }
}

/** A turn-on that was never sent, because it could not be written down as unanswered first. */
export class ChatApprovalNotSentError extends ChatApprovalError {
  constructor() { super(undefined, undefined) }
}

async function call<T>(promise: Promise<{ data?: T; error?: unknown; response?: Response }>): Promise<T> {
  const result = await promise
  if (result.response?.ok && result.data !== undefined) return result.data
  throw new ChatApprovalError(result.response?.status, result.error)
}

export const chatApprovalsQuery = () => queryOptions({
  queryKey: ['chat-approvals'],
  // An approval can change on another device: a card or the settings never act on a remembered state.
  refetchOnMount: 'always',
  refetchOnWindowFocus: 'always',
  queryFn: ({ signal }) => call(chatApprovalsGet({ signal })),
})

/**
 * Turns one kind off. The answer is a bare acknowledgement that names only this kind, because
 * every caller may turn a kind off; the state and its new revision are read again afterwards.
 */
export const disableChatApproval = (kind: ApprovableKind): Promise<ChatApprovalWithdrawn> =>
  call(chatApprovalDisable({ body: { kind } }))

/** The cached state after a turn-off: the kind is off now, whatever else changed meanwhile. */
export function withoutApproval(cached: ChatApprovalsOut | undefined, kind: ApprovableKind): ChatApprovalsOut | undefined {
  return cached && { ...cached, kinds: cached.kinds.filter(item => item !== kind) }
}

/**
 * Turns one kind on. A request without an answer stays open, see `useOpenEnables`. It is sent only
 * once session storage holds it: a reload would otherwise forget a turn-on that can still arrive.
 */
export async function enableChatApproval(client: QueryClient, kind: ApprovableKind, expectedRevision: number): Promise<ChatApprovalsOut> {
  // Read what an earlier page left before storing this request: it is not open yet.
  openEnables(client)
  if (!storeSentEnable(kind, expectedRevision)) throw new ChatApprovalNotSentError()
  try {
    const next = await call(chatApprovalEnable({ body: { kind, expected_revision: expectedRevision } }))
    dropSentEnable(kind, expectedRevision)
    return next
  } catch (cause) {
    if (approvalRefused(cause)) dropSentEnable(kind, expectedRevision)
    else noteUnansweredEnable(client, kind, expectedRevision)
    throw cause
  }
}

/** A newer answer never gives way to an older one that arrives late. */
export function keepNewestApprovals(cached: ChatApprovalsOut | undefined, next: ChatApprovalsOut): ChatApprovalsOut {
  return cached && cached.revision > next.revision ? cached : next
}

// A turn-on without an answer may still be committed later, as long as the approvals stay at the
// revision it was sent with. So every turn-on is written to session storage before it is sent, and
// only an answer removes it: a reload, also one while the request is under way, keeps it open.
// Within the page it counts as open once it ended without an answer; that is kept beside the query
// client, so a card and the settings treat the same kind as open until a read settles it.
const SENT_ENABLES_STORAGE_KEY = 'liam-chat-approval-enables'
type SentEnable = [kind: ApprovableKind, revision: number]
const unanswered = new WeakMap<QueryClient, Map<ApprovableKind, number>>()
const listeners = new Set<() => void>()
let version = 0
const subscribe = (listener: () => void) => { listeners.add(listener); return () => { listeners.delete(listener) } }
const snapshot = () => version

function sentEnables(): SentEnable[] {
  try {
    const value: unknown = JSON.parse(window.sessionStorage.getItem(SENT_ENABLES_STORAGE_KEY) ?? '[]')
    return Array.isArray(value) ? value.filter((entry): entry is SentEnable => Array.isArray(entry) && APPROVABLE.has(entry[0] as string) && typeof entry[1] === 'number') : []
  } catch { return [] }
}

/** False when storage is blocked or full. */
function storeSentEnables(entries: SentEnable[]): boolean {
  try {
    window.sessionStorage.setItem(SENT_ENABLES_STORAGE_KEY, JSON.stringify(entries))
    return true
  } catch { return false }
}

function storeSentEnable(kind: ApprovableKind, revision: number): boolean {
  // The approvals have reached `revision`: a turn-on sent under an older one can't arrive anymore.
  return storeSentEnables([...sentEnables().filter(([, sent]) => sent >= revision), [kind, revision]])
}

function dropSentEnable(kind: ApprovableKind, revision: number) {
  const entries = sentEnables()
  const index = entries.findIndex(([sentKind, sent]) => sentKind === kind && sent === revision)
  if (index >= 0) storeSentEnables(entries.filter((_, position) => position !== index))
}

function openEnables(client: QueryClient): Map<ApprovableKind, number> {
  let kinds = unanswered.get(client)
  if (!kinds) {
    // What an earlier page sent and never saw answered.
    kinds = new Map()
    for (const [kind, revision] of sentEnables()) kinds.set(kind, Math.max(revision, kinds.get(kind) ?? revision))
    unanswered.set(client, kinds)
  }
  return kinds
}

/** Tells every reader that the open kinds changed. */
function notifyOpenEnables() {
  version += 1
  for (const listener of listeners) listener()
}

function noteUnansweredEnable(client: QueryClient, kind: ApprovableKind, revision: number) {
  // An older turn-on that fails late never replaces a newer one, which can still arrive.
  const kinds = openEnables(client)
  kinds.set(kind, Math.max(revision, kinds.get(kind) ?? revision))
  notifyOpenEnables()
}

/**
 * What a read says about a turn-on sent with `sent`: the kind is approved (`on`), a newer revision
 * without it means the request can no longer take effect (`off`), and otherwise it is still `open`.
 */
export function enableSettlement(state: ChatApprovalsOut | undefined, kind: ApprovableKind, sent: number): 'on' | 'off' | 'open' {
  if (state?.kinds.includes(kind)) return 'on'
  return state && state.revision > sent ? 'off' : 'open'
}

/**
 * The kinds whose unanswered turn-on `state` doesn't settle yet. Session storage is read only
 * after mount, in an effect: the server cannot see it, so reading it during the first render
 * would render turn-off rows the server never rendered — a hydration mismatch on a full reload
 * with an open turn-on. Until the effect ran, the render reads only what this page already knows.
 */
export function useOpenEnables(client: QueryClient, state: ChatApprovalsOut | undefined): ApprovableKind[] {
  useSyncExternalStore(subscribe, snapshot, snapshot)
  useEffect(() => {
    // What an earlier page left in session storage, read once the server's HTML is hydrated.
    const known = unanswered.get(client)?.size ?? 0
    if (openEnables(client).size !== known) notifyOpenEnables()
  }, [client])
  const kinds = unanswered.get(client) ?? new Map<ApprovableKind, number>()
  return [...kinds].filter(([kind, sent]) => enableSettlement(state, kind, sent) === 'open').map(([kind]) => kind)
}

export type ApprovalFailure = 'unbound' | 'conflict' | 'identity' | 'owner' | 'unavailable' | 'unsaved'

export function approvalFailureText(failure: ApprovalFailure, texts: Catalogue): string {
  const t = texts.chatApprovals
  if (failure === 'unbound') return t.errorUnbound
  if (failure === 'conflict') return t.errorConflict
  if (failure === 'identity') return texts.errors.caller_identity_unavailable
  if (failure === 'owner') return t.errorOwner
  if (failure === 'unsaved') return texts.settingsUi.saveError
  return t.errorUnavailable
}

/**
 * Whether a failed change was refused for certain. Without an answer (a lost connection, a
 * timeout) or with a server error, the change may have been stored all the same: only the state
 * read again tells.
 */
export function approvalRefused(cause: unknown): boolean {
  const status = cause instanceof ChatApprovalError ? cause.status : undefined
  // The identity check answers 503 before anything is written.
  const failure = approvalFailure(cause)
  return (status !== undefined && status >= 400 && status < 500) || failure === 'identity' || failure === 'unsaved'
}

/** Why a change was refused, in the terms the UI explains. */
export function approvalFailure(cause: unknown): ApprovalFailure {
  if (cause instanceof ChatApprovalNotSentError) return 'unsaved'
  const status = cause instanceof ChatApprovalError ? cause.status : undefined
  const body: unknown = cause instanceof ChatApprovalError ? cause.cause : undefined
  const detail = typeof body === 'object' && body !== null ? (body as { detail?: unknown }).detail : undefined
  const code = typeof detail === 'string' ? detail
    : typeof detail === 'object' && detail !== null && typeof (detail as { code?: unknown }).code === 'string' ? (detail as { code: string }).code
    : undefined
  if (code === 'chat_approval_owner_unbound') return 'unbound'
  if (code === 'chat_approval_conflict') return 'conflict'
  if (code === 'caller_identity_unavailable') return 'identity'
  if (code === 'chat_approval_owner_required') return 'owner'
  if (code === 'chat_approval_unavailable' || status === 503) return 'unavailable'
  if (status === 409) return 'conflict'
  if (status === 403 || status === 401) return 'owner'
  return 'unavailable'
}
