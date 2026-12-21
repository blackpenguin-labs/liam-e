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
  approvalRefused,
  chatApprovalsQuery,
  disableChatApproval,
  enableChatApproval,
  enableSettlement,
  keepNewestApprovals,
  useOpenEnables,
  withoutApproval,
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
 * asks first and sends the revision the dialog opened with; turning one off needs no confirmation
 * and stays offered for every kind while the state can't be loaded. A turn-on without an answer
 * keeps its kind on the turn-off control until a read settles it, also after a reload and while
 * the first read is still pending.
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
  const changes = useRef(0)
  const openKinds = useOpenEnables(client, query.data)

  // Reads the state after a turn-on without an answer. It runs beside the changes: a stalled read
  // must not keep the dialog open or block turning off. A later change keeps its own outcome.
  const readAfterLostEnable = async (kind: ApprovableKind, revision: number, turn: number) => {
    const { queryKey } = chatApprovalsQuery()
    await client.cancelQueries({ queryKey, exact: true })
    await client.invalidateQueries({ queryKey, exact: true })
    if (turn !== changes.current) return
    // While this stays open, the kind's turn-off and its notice say so instead of an outcome.
    const settled = enableSettlement(client.getQueryData<ChatApprovalsOut>(queryKey), kind, revision)
    if (settled === 'on') setOutcome({ tone: 'success', text: t.turnedOn(t.kinds[kind]) })
    else if (settled === 'off') setOutcome({ tone: 'danger', text: approvalFailureText('conflict', texts) })
  }

  const change = async (kind: ApprovableKind, revision: number | null) => {
    if (lock.current) return
    lock.current = true; setBusyKind(kind); setOutcome(undefined)
    const turn = ++changes.current
    const { queryKey } = chatApprovalsQuery()
    try {
      if (revision === null) {
        // The answer names only this kind: it is off now, and the state with its new revision is read again.
        await disableChatApproval(kind)
        await client.cancelQueries({ queryKey, exact: true })
        client.setQueryData<ChatApprovalsOut>(queryKey, cached => withoutApproval(cached, kind))
        const reread = client.invalidateQueries({ queryKey, exact: true })
        // While nothing was read yet, no switch can send an old revision, and a stalled first read
        // must not hold up the next turn-off.
        if (!query.isPending || client.getQueryData(queryKey)) await reread
      } else {
        const next = await enableChatApproval(client, kind, revision)
        await client.cancelQueries({ queryKey, exact: true })
        client.setQueryData<ChatApprovalsOut>(queryKey, cached => keepNewestApprovals(cached, next))
      }
      setOutcome({ tone: 'success', text: (revision === null ? t.turnedOff : t.turnedOn)(t.kinds[kind]) })
    } catch (cause) {
      if (revision !== null && !approvalRefused(cause)) {
        // No answer, or a server error: the approval may be stored, now or a moment later.
        void readAfterLostEnable(kind, revision, turn)
      } else {
        const failure = approvalFailure(cause)
        setOutcome({ tone: 'danger', text: approvalFailureText(failure, texts), reload: failure === 'conflict' })
      }
    } finally {
      setConfirm(undefined); lock.current = false; setBusyKind(undefined)
    }
  }

  const heading = <>
    <h2 id="le-chat-approvals-title" className="heading">{t.title}</h2>
    <p className="le-access-description">{t.description}</p>
  </>
  const busy = busyKind !== undefined
  const turnOffRow = (kind: ApprovableKind) => <div key={kind} className="le-approval-off-row">
    <span>{t.kinds[kind]}</span>
    <Button variant="secondary" disabled={busy} aria-busy={busyKind === kind || undefined} aria-label={t.turnOffKind(t.kinds[kind])} onClick={() => { void change(kind, null) }}>{t.turnOff}</Button>
  </div>
  const turnOffGroups = (offered: (kind: ApprovableKind) => boolean) => APPROVAL_GROUPS.map(group => {
    const kinds = group.kinds.filter(offered)
    return kinds.length > 0 && <div key={group.id} className="le-approval-group" role="group" aria-labelledby={`le-chat-approvals-${group.id}`}>
      <h3 id={`le-chat-approvals-${group.id}`} className="le-approval-group-title">{t.groups[group.id]}</h3>
      <div className="le-access-card le-approval-list">
        {kinds.map(turnOffRow)}
      </div>
    </div>
  })
  const outcomeNotice = outcome && <Notice tone={outcome.tone} action={outcome.reload ? { label: texts.settingsUi.reload, onClick: () => { setOutcome(undefined); void query.refetch() } } : undefined}>{outcome.text}</Notice>
  if (!query.data || query.isError) {
    // Turning off needs neither the state nor a confirmed identity, so every kind keeps its turn-off
    // while the state can't be loaded. Nothing reads as on or off: the state is unknown. That also
    // holds when reading it again failed: what was read earlier may have changed elsewhere since.
    return <section className="le-access" aria-labelledby="le-chat-approvals-title">
      {heading}
      {query.isPending
        ? <>
            <p role="status">{t.loading}</p>
            {/* A stalled read must not hide the turn-off of a turn-on that may still arrive. */}
            {openKinds.length > 0 ? turnOffGroups(kind => openKinds.includes(kind)) : <div className="le-access-placeholder" aria-hidden="true" />}
            {outcomeNotice}
          </>
        : <>
            <Notice tone="danger" action={{ label: texts.chat.retry, onClick: () => { setOutcome(undefined); void query.refetch() } }}>{approvalFailureText(approvalFailure(query.error) === 'identity' ? 'identity' : 'unavailable', texts)}</Notice>
            <p className="le-access-description">{t.unknownState}</p>
            {turnOffGroups(() => true)}
            {outcomeNotice}
          </>}
    </section>
  }

  const state = query.data
  const approved = new Set<string>(state.kinds)
  const undoNote = confirm && approvalNoUndo(confirm.kind, texts)
  return <section className="le-access" aria-labelledby="le-chat-approvals-title">
    {heading}
    {!state.owner_bound && <Notice tone="info" live={false}>{t.errorUnbound}</Notice>}
    {APPROVAL_GROUPS.map(group => <div key={group.id} className="le-approval-group" role="group" aria-labelledby={`le-chat-approvals-${group.id}`}>
      <h3 id={`le-chat-approvals-${group.id}`} className="le-approval-group-title">{t.groups[group.id]}</h3>
      <div className="le-access-card le-approval-list">
        {group.kinds.map(kind => {
          // Neither on nor off while a turn-on may still arrive; turning off settles it.
          if (openKinds.includes(kind)) return turnOffRow(kind)
          const on = approved.has(kind)
          return <Switch key={kind} checked={on} label={t.kinds[kind]} description={approvalNoUndo(kind, texts)}
            disabled={busy || (!on && !state.owner_bound)} busy={busyKind === kind}
            onChange={next => { if (next) setConfirm({ kind, revision: state.revision }); else void change(kind, null) }} />
        })}
      </div>
    </div>)}
    {openKinds.map(kind => <Notice key={kind} tone="danger" action={{ label: texts.settingsUi.reload, onClick: () => { setOutcome(undefined); void query.refetch() } }}>{t.enableUnknown(t.kinds[kind])}</Notice>)}
    {outcomeNotice}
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
