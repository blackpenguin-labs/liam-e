// i18n-exempt: query keys, proposal kinds, element ids and CSS classes.
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { useRef, useState } from 'react'
import { Button, Notice, Switch } from '../ds'
import type { Catalogue } from '../i18n/catalogue'
import { useI18n } from '../i18n/I18n'
import {
  APPROVAL_GROUPS,
  approvalFailure,
  approvalFailureText,
  chatApprovalsQuery,
  disableChatApproval,
  enableChatApproval,
  keepNewestApprovals,
  type ApprovableKind,
  type ChatApprovalsOut,
} from './chatApprovalsApi'
import { PreferenceDialog } from './Preferences'
import './settings.css'

type Outcome = { tone: 'success' | 'danger'; text: string; reload?: boolean }

/** What the owner gives up by approving a kind: the sentence for kinds whose cards offer no „Rückgängig“. */
function approvalNoUndo(kind: ApprovableKind, texts: Catalogue): string | undefined {
  const notes: Partial<Record<ApprovableKind, string>> = texts.chatApprovals.noUndo
  return notes[kind]
}

/**
 * „Freigaben“: one switch per action kind the chat may carry out without a click. A switch applies
 * at once, outside the settings save bar, and reads „an“ only once the API confirms. Turning one on
 * asks first and sends the revision the dialog opened with; turning one off needs no confirmation.
 */
export function ChatApprovals() {
  const { texts } = useI18n()
  const t = texts.chatApprovals
  const client = useQueryClient()
  const query = useQuery(chatApprovalsQuery())
  const [busyKind, setBusyKind] = useState<ApprovableKind>()
  const [confirm, setConfirm] = useState<{ kind: ApprovableKind; revision: number }>()
  const [outcome, setOutcome] = useState<Outcome>()
  const lock = useRef(false)

  const change = async (kind: ApprovableKind, revision: number | null) => {
    if (lock.current) return
    lock.current = true; setBusyKind(kind); setOutcome(undefined)
    try {
      const next = revision === null ? await disableChatApproval(kind) : await enableChatApproval(kind, revision)
      const { queryKey } = chatApprovalsQuery()
      await client.cancelQueries({ queryKey, exact: true })
      client.setQueryData<ChatApprovalsOut>(queryKey, cached => keepNewestApprovals(cached, next))
      setOutcome({ tone: 'success', text: (revision === null ? t.turnedOff : t.turnedOn)(t.kinds[kind]) })
    } catch (cause) {
      const failure = approvalFailure(cause)
      setOutcome({ tone: 'danger', text: approvalFailureText(failure, texts), reload: failure === 'conflict' })
    } finally {
      setConfirm(undefined); lock.current = false; setBusyKind(undefined)
    }
  }

  const heading = <>
    <h2 id="le-chat-approvals-title" className="heading">{t.title}</h2>
    <p className="le-access-description">{t.description}</p>
  </>
  if (!query.data) {
    return <section className="le-access" aria-labelledby="le-chat-approvals-title">
      {heading}
      {query.isPending
        ? <><p role="status">{t.loading}</p><div className="le-access-placeholder" aria-hidden="true" /></>
        : <Notice tone="danger" action={{ label: texts.chat.retry, onClick: () => { void query.refetch() } }}>{approvalFailureText(approvalFailure(query.error) === 'identity' ? 'identity' : 'unavailable', texts)}</Notice>}
    </section>
  }

  const state = query.data
  const approved = new Set<string>(state.kinds)
  const busy = busyKind !== undefined
  const undoNote = confirm && approvalNoUndo(confirm.kind, texts)
  return <section className="le-access" aria-labelledby="le-chat-approvals-title">
    {heading}
    {!state.owner_bound && <Notice tone="info" live={false}>{t.errorUnbound}</Notice>}
    {APPROVAL_GROUPS.map(group => <div key={group.id} className="le-approval-group" role="group" aria-labelledby={`le-chat-approvals-${group.id}`}>
      <h3 id={`le-chat-approvals-${group.id}`} className="le-approval-group-title">{t.groups[group.id]}</h3>
      <div className="le-access-card le-approval-list">
        {group.kinds.map(kind => {
          const on = approved.has(kind)
          return <Switch key={kind} checked={on} label={t.kinds[kind]} description={approvalNoUndo(kind, texts)}
            disabled={busy || (!on && !state.owner_bound)} busy={busyKind === kind}
            onChange={next => { if (next) setConfirm({ kind, revision: state.revision }); else void change(kind, null) }} />
        })}
      </div>
    </div>)}
    {outcome && <Notice tone={outcome.tone} action={outcome.reload ? { label: texts.settingsUi.reload, onClick: () => { setOutcome(undefined); void query.refetch() } } : undefined}>{outcome.text}</Notice>}
    <p className="le-access-limits">{t.limits}</p>
    {confirm && <PreferenceDialog title={t.confirmTitle(t.kinds[confirm.kind])} close={() => { if (!busy) setConfirm(undefined) }}>
      <p>{t.confirmBody}</p>
      <p>{undoNote ?? t.confirmUndo}</p>
      <div className="le-dialog-actions">
        <Button variant="secondary" disabled={busy} onClick={() => setConfirm(undefined)}>{t.confirmCancel}</Button>
        <Button variant="primary" disabled={busy} onClick={() => { void change(confirm.kind, confirm.revision) }}>{t.allow}</Button>
      </div>
    </PreferenceDialog>}
  </section>
}
