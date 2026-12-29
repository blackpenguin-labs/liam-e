// i18n-exempt: query keys, route paths, proposal statuses and CSS classes.
import { useQuery, useQueryClient, type QueryClient } from '@tanstack/react-query'
import { Link } from '@tanstack/react-router'
import { useEffect, useId, useSyncExternalStore, type ReactNode } from 'react'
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
  enableSettlement,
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
// `unknown` stands for a request without an answer that no read has settled yet; `sent` is the
// revision it went out with.
type Choice = { always?: number; confirmed?: number; sent?: number; storing?: boolean; outcome?: 'enabled' | 'unknown' | ApprovalFailure }
// `off` is a newer revision without the kind: the approvals changed and the request can't arrive anymore.
const SETTLED = { on: 'enabled', off: 'conflict', open: 'unknown' } as const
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
  const saved = choice(client, message.id)
  const unsettled = saved.outcome === 'unknown'
  // Also read while the outcome is unknown, so that a later revision can settle it.
  const approvals = useQuery({ ...chatApprovalsQuery(), enabled: open || unsettled })
  useEffect(() => {
    if (!unsettled || !kind || saved.sent === undefined) return
    const settled = SETTLED[enableSettlement(approvals.data, kind, saved.sent)]
    if (settled === 'unknown') return
    saved.outcome = settled; changed()
  }, [unsettled, kind, saved, approvals.data])
  const available = open && kind !== undefined && approvals.data?.owner_bound === true && !approvals.data.kinds.includes(kind)
  // The state the box is offered under. Once the approvals change, here or in another tab, an
  // earlier tick no longer counts and the box reads unticked again.
  const shown = available ? approvals.data?.revision : undefined
  const ticked = shown !== undefined && saved.always === shown

  const option = available && kind ? <div className="le-approval-option">
    {/* ds/ has no checkbox component; a native checkbox with the ds `le-check` style keeps its label and keyboard behaviour. */}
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
        const next = await enableChatApproval(client, kind, revision)
        await client.cancelQueries({ queryKey, exact: true })
        client.setQueryData<ChatApprovalsOut>(queryKey, cached => keepNewestApprovals(cached, next))
        saved.outcome = 'enabled'
      } catch (cause) {
        if (approvalRefused(cause)) {
          saved.outcome = approvalFailure(cause)
          void client.invalidateQueries({ queryKey, exact: true })
        } else {
          // No answer, or a server error: the approval may be stored, now or a moment later. Only
          // the state read again says which. While it is unreadable or still at the revision that
          // was sent, the card says that it does not know.
          saved.sent = revision
          try {
            await client.cancelQueries({ queryKey, exact: true })
            const state = await client.fetchQuery({ ...chatApprovalsQuery(), staleTime: 0 })
            saved.outcome = SETTLED[enableSettlement(state, kind, revision)]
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

/**
 * Under a card confirmed by a standing approval: why nobody was asked, and where to change that.
 * Only a `carriedOut` card says that it ran; a failed or unresolved one may have changed nothing.
 */
export function StandingApprovalNote({ carriedOut }: { carriedOut: boolean }) {
  const { texts } = useI18n()
  return <p className="le-hint le-approval-note">{carriedOut ? texts.chatApprovals.cardExecuted : texts.chatApprovals.cardApproved} <Link className="le-link" to="/settings/chat">{texts.chatApprovals.cardSettings}</Link></p>
}
