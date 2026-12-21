// i18n-exempt: API query keys, error codes and proposal kinds.
import { queryOptions } from '@tanstack/react-query'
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
export function approvableKind(proposal: Pick<Proposal, 'kind' | 'irreversible'> | null | undefined): ApprovableKind | undefined {
  if (!proposal || proposal.irreversible || !APPROVABLE.has(proposal.kind)) return undefined
  return proposal.kind as ApprovableKind
}

export class ChatApprovalError extends ApiError {
  readonly status?: number

  constructor(status: number | undefined, cause: unknown) {
    super(cause)
    this.status = status
  }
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

export const enableChatApproval = (kind: ApprovableKind, expectedRevision: number): Promise<ChatApprovalsOut> =>
  call(chatApprovalEnable({ body: { kind, expected_revision: expectedRevision } }))

/** A newer answer never gives way to an older one that arrives late. */
export function keepNewestApprovals(cached: ChatApprovalsOut | undefined, next: ChatApprovalsOut): ChatApprovalsOut {
  return cached && cached.revision > next.revision ? cached : next
}

export type ApprovalFailure = 'unbound' | 'conflict' | 'identity' | 'owner' | 'unavailable'

export function approvalFailureText(failure: ApprovalFailure, texts: Catalogue): string {
  const t = texts.chatApprovals
  if (failure === 'unbound') return t.errorUnbound
  if (failure === 'conflict') return t.errorConflict
  if (failure === 'identity') return texts.errors.caller_identity_unavailable
  if (failure === 'owner') return t.errorOwner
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
  return (status !== undefined && status >= 400 && status < 500) || approvalFailure(cause) === 'identity'
}

/** Why a change was refused, in the terms the UI explains. */
export function approvalFailure(cause: unknown): ApprovalFailure {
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
