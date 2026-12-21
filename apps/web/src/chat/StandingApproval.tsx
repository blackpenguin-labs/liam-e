// i18n-exempt: query keys, route paths, proposal statuses and CSS classes.
import { useQuery, useQueryClient, type QueryClient } from '@tanstack/react-query'
import { Link } from '@tanstack/react-router'
import { useId, useSyncExternalStore, type ReactNode } from 'react'
import type { ChatMessageOut } from '../api/generated/types.gen'
import { Notice } from '../ds'
import { useI18n } from '../i18n/I18n'
import {
  approvableKind,
  approvalFailure,
  approvalFailureText,
  chatApprovalsQuery,
  enableChatApproval,
  keepNewestApprovals,
  type ApprovalFailure,
  type ChatApprovalsOut,
} from '../settings/chatApprovalsApi'

// How long a card carried out by a standing approval offers „Rückgängig“ once the turn shows it.
// Longer than after a click (10 s): the owner did not start the action and reads the answer first.
export const STANDING_UNDO_MS = 30_000

// A live card can be replaced by its history row while the approval is still being stored; the
// choice and its outcome therefore live beside the query client, and every mounted card hears a change.
type Choice = { always?: boolean; storing?: boolean; outcome?: 'enabled' | ApprovalFailure }
const choices = new WeakMap<QueryClient, Map<string, Choice>>()
const listeners = new Set<() => void>()
let version = 0
function choice(client: QueryClient, id: string): Choice {
  let entries = choices.get(client)
  if (!entries) { entries = new Map(); choices.set(client, entries) }
  let entry = entries.get(id)
  if (!entry) { entry = {}; entries.set(id, entry) }
  return entry
}
function changed() { version += 1; for (const listener of listeners) listener() }
const subscribe = (listener: () => void) => { listeners.add(listener); return () => { listeners.delete(listener) } }
const snapshot = () => version

// A confirmation that the server accepted and carried out, fully or in part.
const CARRIED_OUT: ReadonlySet<string> = new Set(['done', 'partial', 'running'])

/**
 * „Ab jetzt immer erlauben“ on an open card of an approvable kind. Ticking it changes nothing by
 * itself: the card is confirmed with its own click first, and only an accepted confirmation stores
 * the approval, bound to the revision this card read. `offered` is false for cards that can only be
 * discarded.
 */
export function useStandingApproval(message: ChatMessageOut, offered: boolean): { option: ReactNode; outcome: ReactNode; afterConfirm: (result: ChatMessageOut) => void } {
  const { texts } = useI18n()
  const t = texts.chatApprovals
  const client = useQueryClient()
  const hintId = useId()
  useSyncExternalStore(subscribe, snapshot, snapshot)
  const kind = approvableKind(message.proposal)
  const open = offered && message.proposal_status === 'pending' && kind !== undefined
  const approvals = useQuery({ ...chatApprovalsQuery(), enabled: open })
  const saved = choice(client, message.id)
  const available = open && kind !== undefined && approvals.data?.owner_bound === true && !approvals.data.kinds.includes(kind)

  const option = available && kind ? <div className="le-approval-option">
    <label><input className="le-check" type="checkbox" checked={saved.always ?? false} aria-describedby={saved.always ? hintId : undefined}
      onChange={event => { saved.always = event.target.checked; changed() }} /> <span>{t.cardOption}</span></label>
    {saved.always && <p id={hintId} className="le-hint">{t.cardOptionHint(t.kinds[kind])}</p>}
  </div> : null

  const afterConfirm = (result: ChatMessageOut) => {
    if (!kind || !saved.always || saved.storing || saved.outcome || !CARRIED_OUT.has(result.proposal_status)) return
    const { queryKey } = chatApprovalsQuery()
    const known = client.getQueryData<ChatApprovalsOut>(queryKey)
    // Approved elsewhere in the meantime: nothing is left to store.
    if (known?.kinds.includes(kind)) return
    const revision = known?.revision
    if (revision === undefined) { saved.outcome = 'unavailable'; changed(); return }
    saved.storing = true
    void (async () => {
      try {
        const next = await enableChatApproval(kind, revision)
        await client.cancelQueries({ queryKey, exact: true })
        client.setQueryData<ChatApprovalsOut>(queryKey, cached => keepNewestApprovals(cached, next))
        saved.outcome = 'enabled'
      } catch (cause) {
        saved.outcome = approvalFailure(cause)
        void client.invalidateQueries({ queryKey, exact: true })
      } finally {
        saved.storing = false; changed()
      }
    })()
  }

  const settings = <Link className="le-link" to="/settings/chat">{t.cardSettings}</Link>
  const outcome = !kind || !saved.outcome ? null
    : saved.outcome === 'enabled' ? <Notice tone="info"><span>{t.cardEnabled(t.kinds[kind])} {settings}</span></Notice>
    : <Notice tone="danger"><span>{t.cardEnableFailed} {approvalFailureText(saved.outcome, texts)} {settings}</span></Notice>
  return { option, outcome, afterConfirm }
}

/** Under a card a standing approval carried out: why nobody was asked, and where to change that. */
export function StandingApprovalNote() {
  const { texts } = useI18n()
  return <p className="le-hint le-approval-note">{texts.chatApprovals.cardExecuted} <Link className="le-link" to="/settings/chat">{texts.chatApprovals.cardSettings}</Link></p>
}
