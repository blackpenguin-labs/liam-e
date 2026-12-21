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
  approvalRefused,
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
// `always` is the revision of the approvals the box was ticked under; a tick holds only for that
// state. `confirmed` is the revision the owner's click on the card bound the ticked box to. Nothing
// read later, such as a refetch after a change in another tab, replaces either. The outcome
// `unknown` stands for a request without an answer whose effect could not be read back either.
type Choice = { always?: number; confirmed?: number; storing?: boolean; outcome?: 'enabled' | 'unknown' | ApprovalFailure }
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
 * the approval. `beforeConfirm` runs with that click and binds the choice to the revision the card
 * shows then; `afterConfirm` sends exactly that revision, so the server refuses the approval when
 * anything changed since the click, for example a withdrawal in another tab. `offered` is false
 * for cards that can only be discarded.
 */
export function useStandingApproval(message: ChatMessageOut, offered: boolean): { option: ReactNode; outcome: ReactNode; beforeConfirm: () => void; afterConfirm: (result: ChatMessageOut) => void } {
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
  // The state the box is offered under. Once the approvals change, here or in another tab, an
  // earlier tick no longer counts and the box reads unticked again.
  const shown = available ? approvals.data?.revision : undefined
  const ticked = shown !== undefined && saved.always === shown

  const option = available && kind ? <div className="le-approval-option">
    <label><input className="le-check" type="checkbox" checked={ticked} aria-describedby={ticked ? hintId : undefined}
      onChange={event => { saved.always = event.target.checked ? shown : undefined; changed() }} /> <span>{t.cardOption}</span></label>
    {ticked && <p id={hintId} className="le-hint">{t.cardOptionHint(t.kinds[kind])}</p>}
  </div> : null

  // With the click that confirms the card: the box as it is ticked on screen, bound to the revision
  // it is offered under. A box that is not on screen (state unknown, kind approved meanwhile) binds nothing.
  const beforeConfirm = () => {
    if (saved.storing || saved.outcome) return
    saved.confirmed = ticked ? shown : undefined
  }

  const afterConfirm = (result: ChatMessageOut) => {
    const revision = saved.confirmed
    saved.confirmed = undefined
    // Unticked while the confirmation was under way: the owner took the choice back.
    if (!kind || revision === undefined || saved.always !== revision || saved.storing || saved.outcome || !CARRIED_OUT.has(result.proposal_status)) return
    const { queryKey } = chatApprovalsQuery()
    const known = client.getQueryData<ChatApprovalsOut>(queryKey)
    // Approved elsewhere in the meantime: nothing is left to store.
    if (known?.kinds.includes(kind)) return
    // The approvals changed after the click, for example a withdrawal in another tab followed by a
    // refetch: the choice made before that change is not sent, and the newer revision is never used
    // in its place. Without a refetch the server refuses the same stale revision.
    if (known && known.revision !== revision) { saved.outcome = 'conflict'; changed(); return }
    saved.storing = true
    void (async () => {
      try {
        const next = await enableChatApproval(kind, revision)
        await client.cancelQueries({ queryKey, exact: true })
        client.setQueryData<ChatApprovalsOut>(queryKey, cached => keepNewestApprovals(cached, next))
        saved.outcome = 'enabled'
      } catch (cause) {
        if (approvalRefused(cause)) {
          saved.outcome = approvalFailure(cause)
          void client.invalidateQueries({ queryKey, exact: true })
        } else {
          // No answer, or a server error: the approval may be stored all the same. Only the state
          // read again says which, and while that fails too the card says that it does not know.
          try {
            await client.cancelQueries({ queryKey, exact: true })
            const state = await client.fetchQuery({ ...chatApprovalsQuery(), staleTime: 0 })
            saved.outcome = state.kinds.includes(kind) ? 'enabled' : approvalFailure(cause)
          } catch {
            saved.outcome = 'unknown'
          }
        }
      } finally {
        saved.storing = false; changed()
      }
    })()
  }

  const settings = <Link className="le-link" to="/settings/chat">{t.cardSettings}</Link>
  const outcome = !kind || !saved.outcome ? null
    : saved.outcome === 'enabled' ? <Notice tone="info"><span>{t.cardEnabled(t.kinds[kind])} {settings}</span></Notice>
    : saved.outcome === 'unknown' ? <Notice tone="danger"><span>{t.cardEnableUnknown} {settings}</span></Notice>
    : <Notice tone="danger"><span>{t.cardEnableFailed} {approvalFailureText(saved.outcome, texts)} {settings}</span></Notice>
  return { option, outcome, beforeConfirm, afterConfirm }
}

/** Under a card a standing approval carried out: why nobody was asked, and where to change that. */
export function StandingApprovalNote() {
  const { texts } = useI18n()
  return <p className="le-hint le-approval-note">{texts.chatApprovals.cardExecuted} <Link className="le-link" to="/settings/chat">{texts.chatApprovals.cardSettings}</Link></p>
}
