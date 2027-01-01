import { useQuery, useQueryClient, type QueryClient } from '@tanstack/react-query'
import { Link } from '@tanstack/react-router'
import { useEffect, useLayoutEffect, useRef, useState, type ReactNode } from 'react'
import { chatProposalAttachmentUpload, chatProposalCancel, chatProposalCheck, chatProposalConfirm, chatProposalSaveDraft, mailActionsUndo } from '../api/generated/sdk.gen'
import type { ChatMessageOut, ItemProblem, Proposal, SkillEdit } from '../api/generated/types.gen'
import { errorCode, unwrap } from '../api/unwrap'
import { Button, ConfirmCard, Notice } from '../ds'
import { foldersQuery } from '../settings/mailQueries'
import { sortNamed } from '../mail/filingOrder'
import { accountsQuery, providerFoldersQuery, providerLabelsQuery, skillsQuery } from '../api/queries'
import type { Catalogue } from '../i18n/catalogue'
import { useI18n } from '../i18n/I18n'
import { useRestartConversation } from './session'
import { GoogleTaskProposal } from './GoogleTaskProposal'
import { RoutineProposal } from './RoutineProposal'
import { RuleProposal } from './RuleProposal'
import { TaskProposal } from './TaskProposal'
import { PreferenceProposal } from './PreferenceProposal'
import { CalendarProposal } from './CalendarProposal'
import { STANDING_UNDO_MS, StandingApprovalNote, useStandingApproval } from './StandingApproval'
import { SkillProposal, SkillSaved, skillEditFrom } from './SkillProposal'
import type { TaskFormDraft } from '../tasks/TaskForm'

type Clock = { now: () => number; setTimeout: (fn: () => void, ms: number) => ReturnType<typeof setTimeout>; clearTimeout: (id: ReturnType<typeof setTimeout>) => void }
const systemClock: Clock = { now: () => Date.now(), setTimeout: (fn, ms) => setTimeout(fn, ms), clearTimeout: id => clearTimeout(id) }
// A card still running after this long shows that its outcome is unknown; its stored status stays.
const RUNNING_UNKNOWN_MS = 15 * 60_000
/**
 * Whether a card, of any kind, still runs `RUNNING_UNKNOWN_MS` after its confirmation began.
 * The time counts from the claim and from nothing later: progress of a search does not start it
 * again. A row from before claim times were stored counts from its creation, and a time that
 * cannot be read shows no hint. `confirming` is when this tab sent a confirmation that has not
 * answered yet: until the card shows its claim, also while it still reads as before the click,
 * the time counts from there. A timer shows the hint on an open page the moment the time is up.
 * The timer also asks for the card once more,
 * without waiting for the answer: a card that settled meanwhile then shows its result instead.
 */
function useRunningLong(client: QueryClient, message: ChatMessageOut, clock: Clock, confirming?: number) {
  const since = message.proposal_status === 'running' ? Date.parse(message.claimed_at ?? message.created_at) : confirming ?? NaN
  // The start a timer ran out for: a timer that fires a little early still shows the hint.
  const [reached, setReached] = useState<number>()
  const conversation = message.conversation_id
  useEffect(() => {
    if (Number.isNaN(since)) return
    const remaining = since + RUNNING_UNKNOWN_MS - clock.now()
    if (remaining <= 0) return
    const timer = clock.setTimeout(() => {
      setReached(since)
      void client.invalidateQueries({ queryKey: ['history', conversation] }, { cancelRefetch: false })
    }, remaining)
    return () => clock.clearTimeout(timer)
  }, [client, clock, conversation, since])
  return !Number.isNaN(since) && (reached === since || clock.now() - since >= RUNNING_UNKNOWN_MS)
}
// A live card can be replaced by its history row; preserve edits and the undo deadline.
// After a confirmation or cancellation the clicked button is gone; `focus` moves the focus to the outcome.
// `handoff` passes a held focus to the history row that replaces a settled card in the same commit.
// `reloaded`: the status under which a card carried out without a click last reloaded what it changed.
type CardState = { sawRunning?: boolean; undoClaim?: string | null; undoStart?: number; deadline?: number; reloaded?: string; deselected?: Set<string>; attachmentDeselected?: Set<string>; reviewedAttachments?: Set<string>; uploading?: boolean; body?: string; task?: TaskFormDraft; skill?: SkillEdit; focus?: boolean; handoff?: boolean; noDraftSaving?: boolean; sawOpenDestination?: boolean; refreshedDestination?: boolean }
const cards = new WeakMap<QueryClient, Map<string, CardState>>()
function cardState(client: QueryClient, id: string): CardState {
  let entries = cards.get(client)
  if (!entries) { entries = new Map(); cards.set(client, entries) }
  let entry = entries.get(id)
  if (!entry) { entry = {}; entries.set(id, entry) }
  return entry
}
function offerUndo(client: QueryClient, message: ChatMessageOut, clock: Clock) {
  const saved = cardState(client, message.id)
  // History may finish before the request returns. Its late answer cannot restart the timer.
  if (saved.deadline !== undefined && saved.undoClaim === message.claimed_at) return
  saved.undoClaim = message.claimed_at
  saved.deadline = clock.now() + (message.proposal?.standing_approval ? STANDING_UNDO_MS : 10_000)
}

// The deadline is read on every render: a card carried out by a standing approval gets its window
// only once its turn shows it, which can be after the card's history row is already on screen.
function useUndoWindow(client: QueryClient, id: string, clock: Clock) {
  const deadline = cardState(client, id).deadline ?? 0
  const [, tick] = useState(0)
  useEffect(() => {
    const remaining = deadline - clock.now()
    if (remaining <= 0) return
    const timer = clock.setTimeout(() => tick(n => n + 1), remaining)
    return () => clock.clearTimeout(timer)
  }, [clock, deadline])
  return {
    visible: clock.now() < deadline,
    beforeDeadline: () => clock.now() < (cardState(client, id).deadline ?? 0),
    expire: () => { cardState(client, id).deadline = 0; tick(n => n + 1) },
  }
}

// A card kind from a newer server shows a notice instead of breaking the conversation.
const KNOWN_KINDS: ReadonlySet<string> = new Set(['unsubscribe', 'archive', 'trash', 'mark_read', 'spam', 'mark_unread', 'restore', 'move', 'label', 'send', 'task', 'google_task', 'preference', 'calendar', 'filing', 'rule', 'routine', 'skill', 'flag', 'unflag', 'provider_destination', 'provider_destination_rename', 'provider_destination_delete', 'destination_rename', 'destination_delete', 'delete', 'empty_trash'] satisfies Proposal['kind'][])
// One kind per provider destination action: an older client that only knows the create kind must
// not render a rename or delete card as a creation, so those kinds stay unknown to it.
type ProviderDestinationKind = 'provider_destination' | 'provider_destination_rename' | 'provider_destination_delete'
function isProviderDestinationKind(kind: Proposal['kind']): kind is ProviderDestinationKind {
  return kind === 'provider_destination' || kind === 'provider_destination_rename' || kind === 'provider_destination_delete'
}

function refreshProviderDestination(client: QueryClient, result: ChatMessageOut) {
  const proposal = result.proposal
  const destination = proposal?.provider_destination
  if (!proposal || !isProviderDestinationKind(proposal.kind) || !destination) return
  const cleanupPending = proposal.result?.failed?.some(item => item.code === 'folder_cleanup_pending')
  if (result.proposal_status !== 'done' && !cleanupPending) return
  const saved = cardState(client, result.id)
  if (saved.refreshedDestination) return
  saved.refreshedDestination = true
  const inventory = destination.kind === 'folder' ? providerFoldersQuery : providerLabelsQuery
  void client.invalidateQueries({ queryKey: inventory(destination.account_id).queryKey, exact: destination.kind !== 'folder', refetchType: cleanupPending ? 'none' : 'active' })
}

function safeLink(value: string | null): string | null {
  if (!value || !/^https?:/u.test(value)) return null
  try {
    const url = new URL(value)
    return url.protocol === 'http:' || url.protocol === 'https:' ? url.href : null
  } catch { return null }
}

const unsubscribeReasonCodes = ['unsubscribe_rejected', 'unsubscribe_blocked', 'unsubscribe_unreachable', 'unsubscribe_seed'] as const

function additionalUnsubscribeReasons(kind: Proposal['kind'], failed: ItemProblem[], alreadyShown?: string) {
  return kind === 'unsubscribe' ? unsubscribeReasonCodes.filter(code =>
    code !== alreadyShown && failed.some(item => item.code === code && !item.outcome),
  ) : []
}

function failureText(code: string | undefined, kind: Proposal['kind'], texts: Catalogue): string {
  switch (code) {
    case 'google_tasks_stale': return texts.googleTasks.chatStale
    case 'google_tasks_unavailable': return texts.googleTasks.error
    case 'google_tasks_owner_required': return texts.googleTasks.settingsError
    case 'rule_version_conflict': return texts.mailFiling.ruleConflict
    case 'rule_not_found': return texts.mailFiling.ruleNotFound
    case 'rule_invalid': return texts.mailFiling.ruleInvalid
    case 'routine_version_conflict': case 'routine_not_found': case 'routine_limit': case 'routine_invalid': case 'schedule_invalid': case 'schedule_too_frequent':
    case 'chat_account_not_granted': case 'routine_calendar_unavailable': case 'skill_not_found': case 'skill_disabled': case 'routine_skill_unsupported':
      return texts.routines.errors[code]
    case 'task_version_conflict': return texts.tasks.conflict
    case 'task_revision_conflict': return texts.taskChat.revisionConflict
    case 'task_source_gone': return texts.tasks.unavailableMail
    case 'task_scope_invalid': return texts.taskChat.scopeError
    case 'task_not_found': return texts.taskChat.unavailable
    case 'task_invalid': return texts.tasks.invalid
    case 'item_gone': return kind === 'unsubscribe' ? texts.proposalErrors.sender_gone : texts.proposalErrors.item_gone
    case 'item_changed': return texts.proposalErrors.item_changed
    case 'action_unsupported': return texts.proposalErrors.action_unsupported
    case 'provider_action_unsupported': return kind === 'delete' || kind === 'empty_trash'
      ? texts.proposalErrors.delete_unsupported : texts.errors.provider_action_unsupported
    case 'provider_folder_changed': return texts.proposalErrors.provider_folder_changed
    case 'folder_key_too_long': return texts.proposalErrors.folder_key_too_long
    case 'provider_label_changed': return texts.proposalErrors.provider_label_changed
    case 'destination_exists': return texts.proposalErrors.destination_exists
    case 'destination_exists_app': return texts.proposalErrors.destination_exists_app
    case 'destination_not_found': return texts.proposalErrors.destination_not_found
    case 'destination_gone': return texts.proposalErrors.destination_gone
    case 'folder_protected': return texts.proposalErrors.folder_protected
    case 'folder_not_empty': return texts.proposalErrors.folder_not_empty
    case 'folder_not_found': return texts.proposalErrors.folder_not_found
    case 'folder_exists': return texts.proposalErrors.folder_exists
    case 'folder_invalid': return texts.proposalErrors.folder_invalid
    case 'provider_failed': return texts.errors.provider_failed
    case 'provider_permission_missing': return texts.errors.provider_permission_missing
    case 'credentials_invalid': return texts.proposalErrors.credentials_invalid
    case 'provider_rate_limited': return texts.errors.provider_rate_limited
    case 'provider_timeout': case 'quote_read_failed': return texts.proposalErrors[code]
    case 'quote_unavailable': case 'quote_too_large': case 'message_too_large': return texts.proposalErrors[code]
    case 'send_failed': return texts.proposalErrors.send_failed
    case 'interrupted': return texts.proposalErrors.interrupted
    case 'send_unconfirmed': return texts.proposalErrors.send_unconfirmed
    case 'draft_save_failed': return texts.proposalErrors.draft_save_failed
    case 'draft_save_unconfirmed': return texts.proposalErrors.draft_save_unconfirmed
    case 'draft_save_unsupported': return texts.proposalErrors.draft_save_unsupported
    case 'draft_credentials_invalid': return texts.proposalErrors.draft_credentials_invalid
    case 'draft_account_gone': return texts.proposalErrors.draft_account_gone
    case 'attachment_unavailable': case 'attachment_reread_required': case 'attachment_reread_failed':
    case 'attachment_reread_changed': case 'attachment_selection_changed': return texts.proposalErrors[code]
    case 'attachment_unsupported': return texts.proposalErrors.attachment_unsupported
    case 'attachment_too_large': return texts.proposalErrors.attachment_too_large
    case 'attachment_limit': return texts.proposalErrors.attachment_limit
    case 'attachment_invalid': return texts.proposalErrors.attachment_invalid
    case 'account_gone': return texts.proposalErrors.account_gone
    case 'unsubscribe_rejected': case 'unsubscribe_blocked': case 'unsubscribe_unreachable': case 'unsubscribe_seed': return texts.proposalErrors[code]
    case 'unsubscribe_invalid': case 'unsubscribe_send_failed': case 'unsubscribe_unverified': return texts.proposalErrors.unsubscribe_failed
    case 'proposal_not_pending': return texts.proposalErrors.proposal_not_pending
    case 'proposal_context_revoked': return texts.proposalErrors.proposal_context_revoked
    case 'selection_empty': return texts.proposalErrors.selection_empty
    case 'search_failed': return texts.proposal.search.failed
    case 'host_not_allowed': return texts.errors.host_not_allowed
    default: return texts.proposal.requestError
  }
}

function SearchConfirmation({ proposal, title, reason, busy, disabled, onConfirm, onCancel, deselected, onDeselectedChange }: {
  proposal: Proposal; title: string; reason: string; busy: boolean; disabled?: boolean;
  onConfirm: (senders?: string[]) => void; onCancel: () => void;
  deselected: Set<string>; onDeselectedChange: (value: Set<string>) => void;
}) {
  const { texts } = useI18n()
  const search = proposal.search
  if (!search) return null
  const t = texts.proposal.search
  const folder = search.provider_folder ?? t.folders[search.folder as keyof typeof t.folders] ?? search.folder
  const criteria = <>
    {proposal.kind === 'filing' && <p>{t.count(search.match_count)}</p>}
    <p>{t.scope(folder, Object.values(search.accounts).join(', '))}</p>
    {search.query && <p>{t.query(search.query)}</p>}
    {search.sender_address && <p>{t.sender(search.sender_address)}</p>}
    {search.unread_only && <p>{t.unread}</p>}
    {search.sender_counts && <p>{t.protectedSenders}</p>}
    <p className="le-hint">{t.recheck}</p>
  </>
  const sample = <ul className="le-confirm-list" aria-label={t.sample}>
    {proposal.items.map(item => <li key={item.id} className="le-confirm-item flex-wrap wrap-anywhere">
      <strong>{texts.mail.subjectText(item.title)}</strong><span className="le-hint">{item.subtitle}</span>
    </li>)}
  </ul>
  if (search.sender_counts && (proposal.kind === 'archive' || proposal.kind === 'trash')) {
    const senders = Object.entries(search.sender_counts)
    const count = senders.reduce((sum, [address, n]) => deselected.has(address) ? sum : sum + n, 0)
    const isArchive = proposal.kind === 'archive'
    const senderTitle = isArchive ? texts.proposal.titles.archive : texts.proposal.titles.trash
    const label = isArchive ? texts.proposal.confirm.archive : texts.proposal.confirm.trash
    const overview = search.overview_total && search.overview_total > senders.length
      ? t.overview(senders.length, search.overview_total) : ''
    return <div className="wrap-anywhere"><ConfirmCard title={senderTitle(count)} reason={[reason, overview].filter(Boolean).join(' ')}
      items={senders.map(([id, n]) => ({ id, title: id, subtitle: t.senderCount(n) }))}
      option={<>{criteria}{sample}</>} busy={busy} confirmDisabled={disabled} confirmLabel={() => label(count)}
      deselected={deselected} onDeselectedChange={onDeselectedChange} onConfirm={onConfirm} onCancel={onCancel} /></div>
  }
  return <section className="le-confirm le-rise">
    <div className="le-confirm-head">
      <h3 className="le-confirm-title">{title}</h3>
      <span className="le-hint">{reason}</span>
    </div>
    <div className="le-confirm-option">{criteria}</div>
    {sample}
    <div className="le-confirm-foot">
      <Button variant="primary" disabled={busy || disabled} onClick={() => onConfirm()}>{t.confirm}</Button>
      <Button variant="ghost" disabled={busy} onClick={onCancel}>{texts.controls.cancel}</Button>
    </div>
  </section>
}

function Result({ message, proposal, clock, onUndone, composer, completeLink, confirming }: { completeLink?: (id: string) => void; confirming: boolean; message: ChatMessageOut; proposal: Proposal; clock: Clock; onUndone: () => void; composer: boolean }) {
  const { texts } = useI18n()
  const client = useQueryClient()
  const { visible, beforeDeadline, expire } = useUndoWindow(client, message.id, clock)
  const [undone, setUndone] = useState(false)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string>()
  const pending = useRef(false)
  const result = proposal.result
  const archived = result?.undo_action_ids ?? []
  const ids = archived.slice(cardState(client, message.id).undoStart ?? 0)
  const undo = async () => {
    if (pending.current || !beforeDeadline()) return
    pending.current = true; setBusy(true); setError(undefined)
    try {
      let problem: string | undefined
      // The undo endpoint accepts 200 IDs and sorts each request newest first.
      for (let end = ids.length; end > 0; end -= 200) {
        const action_ids = ids.slice(Math.max(0, end - 200), end)
        const outcome = await unwrap(mailActionsUndo({ body: { action_ids }, throwOnError: true }))
        if (outcome.expired.length || outcome.failed.length || outcome.skipped.length) {
          problem ??= failureText(outcome.error_code ?? (outcome.unsupported?.length ? 'provider_action_unsupported' : undefined), proposal.kind, texts)
        }
      }
      if (problem) setError(problem)
      else { expire(); setUndone(true); onUndone() }
    } catch (failure) {
      setError(failureText(errorCode(failure instanceof Error ? failure.cause : failure), proposal.kind, texts))
    } finally {
      void client.invalidateQueries({ queryKey: ['accounts'] })
      void client.invalidateQueries({ queryKey: ['summary'] })
      void client.invalidateQueries({ queryKey: ['messages'] })
      void client.invalidateQueries({ queryKey: ['mail-navigation'] })
      void client.invalidateQueries({ queryKey: ['message'] })
      pending.current = false; setBusy(false)
    }
  }
  if (proposal.kind === 'google_task') return null // Handled for all states by GoogleTaskProposal.
  if (proposal.kind === 'calendar') return <CalendarProposal message={message} />
  if (proposal.kind === 'skill') return <SkillSaved conversationId={message.conversation_id} skillId={result?.skill_id} name={proposal.skill?.name ?? ''} composer={composer} />
  if (proposal.kind === 'routine') return <Notice tone="success"><span>{texts.routines.card.done[proposal.routine?.action ?? 'create']}</span>{proposal.routine?.action !== 'delete' && <> <Link className="le-link" to="/settings/routines">{texts.routines.card.open}</Link></>}</Notice>
  if (proposal.kind === 'task') return <Notice tone="success"><span>{texts.taskChat.done}</span>{result?.task_series_id && <> <Link className="le-link" to="/tasks/$taskId" params={{ taskId: result.task_series_id }}>{texts.tasks.detail}</Link></>}</Notice>
  if (proposal.kind === 'preference') return <Notice tone="success">{result?.preference_outcome === 'kept' ? texts.preferenceCandidates.kept : result?.preference_outcome === 'unchanged' ? texts.preferenceCandidates.unchanged : result?.preferences_enabled ? texts.preferences.saved : texts.preferences.savedOff}</Notice>
  if ((proposal.kind === 'filing' && !proposal.search && message.proposal_status === 'done') || proposal.kind === 'rule') return <Notice tone="success">{proposal.kind === 'filing' ? texts.mailFiling.filingDone : texts.mailFiling.ruleDone[proposal.rule?.action ?? 'create']}</Notice>
  if (proposal.kind === 'destination_rename') {
    const command = proposal.destination_rename
    const failed = result?.failed ?? []
    if (message.proposal_status === 'failed' || failed.length) {
      return <Notice tone="danger">{failureText(failed[0]?.code, proposal.kind, texts)}</Notice>
    }
    if (!command) return null
    const t = texts.proposal.destination
    return <Notice tone="success">{command.kind === 'label'
      ? t.doneRenameLabel(command.current_name, command.name)
      : t.doneRenameFolder(command.current_name, command.name)}</Notice>
  }
  if (proposal.kind === 'destination_delete') {
    const command = proposal.destination_delete
    const failed = result?.failed ?? []
    if (message.proposal_status === 'failed' || failed.length) {
      return <Notice tone="danger">{failureText(failed[0]?.code, proposal.kind, texts)}</Notice>
    }
    if (!command) return null
    const t = texts.proposal.destination
    const disabled = result?.disabled_rules ?? []
    return <Notice tone="success"><span>{command.kind === 'label'
      ? t.doneDeleteLabel(command.name, result?.unassigned ?? 0)
      : t.doneDeleteFolder(command.name, result?.unassigned ?? 0)}
      {disabled.length > 0 && <> {t.disabledRules(disabled.join(', '))}</>}</span></Notice>
  }
  if (isProviderDestinationKind(proposal.kind)) {
    const destination = proposal.provider_destination
    const failed = result?.failed ?? []
    const t = texts.proposal.providerDestination
    const action = destination?.action ?? 'create'
    if (message.proposal_status === 'failed' || failed.length) {
      const code = failed[0]?.code
      if (code === 'folder_cleanup_pending') return <Notice tone="info">{t.deleteCleanupPending}</Notice>
      // A refused provider call gets a folder- or label-specific error, not the generic provider one.
      const refused = code === 'provider_failed' || code === 'action_failed'
      if (refused && destination) {
        if (action === 'rename') return <Notice tone="danger">{destination.kind === 'label' ? t.failedRenameLabel : t.failedRenameFolder}</Notice>
        if (action === 'delete') return <Notice tone="danger">{destination.kind === 'label' ? t.failedDeleteLabel : t.failedDeleteFolder}</Notice>
        return <Notice tone="danger">{destination.kind === 'label' ? t.failedLabel : t.failedFolder}</Notice>
      }
      return <Notice tone="danger">{failureText(code, proposal.kind, texts)}</Notice>
    }
    if (!destination) return null
    if (action === 'rename') {
      const newName = destination.new_name ?? destination.name
      return <Notice tone="success">{destination.kind === 'label'
        ? t.doneRenameLabel(destination.name, newName)
        : t.doneRenameFolder(destination.name, newName)}</Notice>
    }
    if (action === 'delete') {
      return <Notice tone="success">{destination.kind === 'label' ? t.doneDeleteLabel(destination.name) : t.doneDeleteFolder(destination.name)}</Notice>
    }
    return <Notice tone="success">{destination.kind === 'label' ? t.doneLabel(destination.name) : t.doneFolder(destination.name)}</Notice>
  }
  if (undone && !result?.manual?.length) return <Notice tone="info">{texts.proposal.undone}</Notice>
  const failed = result?.failed ?? []
  const searchProgress = result?.search_progress
  const progress = result?.item_progress ?? searchProgress
  const skipped = searchProgress?.skipped ?? 0
  if (searchProgress?.total === 0 && message.proposal_status === 'done') return <Notice tone="info">{texts.proposal.search.empty}</Notice>
  const entirelyFailed = message.proposal_status === 'failed'
  const otherFailure = entirelyFailed ? failed.find(item => !item.outcome && item.code !== 'provider_permission_missing' && item.code !== 'provider_rate_limited') : undefined
  const deleteKind = proposal.kind === 'delete' || proposal.kind === 'empty_trash'
  const unconfirmed = failed.filter(item => item.outcome === 'unconfirmed' && item.code !== 'provider_rate_limited').length
  const throttled = failed.filter(item => item.code === 'provider_rate_limited' && !item.outcome).length
  const throttledUnconfirmed = failed.filter(item => item.code === 'provider_rate_limited' && item.outcome === 'unconfirmed').length
  const throttledPartial = failed.some(item => item.code === 'provider_rate_limited' && item.outcome === 'partial')
  // An unsubscribe request whose delivery is unknown is neither requested nor failed.
  const unsubscribeUnknown = proposal.kind === 'unsubscribe' && unconfirmed > 0
  const onlyUnknown = unsubscribeUnknown && !result?.done && !result?.manual?.length
  const text = entirelyFailed
    ? otherFailure && failureText(otherFailure.code, proposal.kind, texts)
    : deleteKind && !result?.done ? texts.proposal.noDeletionConfirmed
    : undone ? texts.proposal.undone
    : onlyUnknown ? texts.proposalErrors.interrupted
    : proposal.kind === 'unsubscribe' ? !result?.done && result?.manual?.some(entry => entry.attempt_id)
      ? texts.proposal.manualPending : texts.proposal.results.unsubscribe(result?.done ?? 0, archived.length)
      : proposal.kind === 'send' && result?.draft_saved ? texts.proposal.draftSaved
      : proposal.kind === 'filing' ? texts.proposal.search.filed(result?.done ?? 0)
      : proposal.kind === 'move' && Object.keys(proposal.provider_folders ?? {}).length
        ? texts.proposal.folderMoveDone(result?.done ?? 0)
        : texts.proposal.results[proposal.kind](result?.done ?? 0)
  const gone = failed.filter(item => item.code === 'item_gone').length
  const changed = failed.filter(item => item.code === 'item_changed').length
  const reconciled = failed.filter(item => item.outcome === 'reconciled').length
  const partlyChanged = failed.filter(item => item.outcome === 'partial').length
  const interrupted = failed.some(item => item.id === message.id && item.code === 'interrupted' && !item.outcome)
  const uncertain = failed.some(item => item.code === 'interrupted' && item.outcome === 'unconfirmed')
  const unknownDeletions = failed.filter(item => item.code === 'delete_unconfirmed').length
  const stopped = progress && ((progress.processed ?? 0) < progress.total || interrupted)
  const other = failed.length - gone - changed - reconciled - partlyChanged - unconfirmed - throttled - throttledUnconfirmed - Number(interrupted)
  const partial = texts.proposal.partial
  const goneText = texts.proposal.partialGone[proposal.kind === 'unsubscribe' ? 'unsubscribe' : 'mail']
  const failureCount = proposal.kind in partial ? partial[proposal.kind as keyof typeof partial] : texts.proposal.partialMailAction
  return <><Notice tone={entirelyFailed ? 'danger' : message.proposal_status === 'done' && !result?.manual?.length ? 'success' : 'info'} action={!entirelyFailed && ids.length && visible && !busy && !confirming ? { label: texts.proposal.undo, onClick: () => { void undo() } } : undefined}>
    <span>{text}{message.proposal_status === 'partial' && <>{gone > 0 && goneText(gone)}{changed > 0 && texts.proposal.partialChanged(changed)}{other > 0 && failureCount(other)}</>}
      {interrupted && !unsubscribeUnknown && otherFailure?.code !== 'interrupted' && <> {texts.proposalErrors.interrupted}</>}
      {reconciled > 0 && <> {texts.inbox.bulkProviderReconciled(reconciled)}</>}
      {partlyChanged > 0 && <> {texts.inbox.bulkProviderPartial(partlyChanged)}</>}
      {throttled > 0 && <> {texts.proposal.rateLimited(throttled)}</>}
      {throttledUnconfirmed > 0 && <> {texts.inbox.providerRateUnconfirmed}</>}
      {throttledPartial && !throttled && !throttledUnconfirmed && <> {texts.errors.provider_rate_limited}</>}
      {stopped && <> {texts.proposal.stopped(progress.processed ?? 0, progress.total)}</>}
      {uncertain && !onlyUnknown && <> {stopped && !unsubscribeUnknown ? texts.proposal.unknownMail : texts.proposalErrors.interrupted}</>}
      {deleteKind && unknownDeletions > 0 && <> {texts.proposal.deleteUnconfirmed(unknownDeletions)}</>}
      {proposal.kind === 'empty_trash' && <> {texts.proposal.trashMayContainMail}</>}
      {skipped > 0 && <> {texts.proposal.search.skipped(skipped)}</>}</span>
    {additionalUnsubscribeReasons(proposal.kind, failed, otherFailure?.code).map(code => <p key={code}>{texts.proposalErrors[code]}</p>)}
  </Notice>{result?.manual?.map(entry => {
    const href = safeLink(entry.link)
    const item = proposal.items.find(candidate => candidate.id === entry.id)
    const attempt = entry.attempt_id
    return <p key={entry.id} className="le-proposal-manual">{item?.title}{item && ': '}{href ? <a href={href} target="_blank" rel="noopener noreferrer">{texts.proposal.manualLink}</a> : texts.proposal.manualNoLink}
      {href && attempt && completeLink && <Button variant="secondary" disabled={busy || confirming} onClick={() => completeLink(attempt)}>{texts.proposal.manualDone}</Button>}
    </p>
  })}{failed.some(item => item.code === 'provider_permission_missing') && <Notice tone="info">{texts.errors.provider_permission_missing}</Notice>}
    {!entirelyFailed && failed.some(item => item.code === 'provider_folder_changed') && <Notice tone="info">{texts.proposalErrors.provider_folder_changed}</Notice>}
    {failed.some(item => item.code === 'provider_label_changed') && <Notice tone="info">{texts.proposalErrors.provider_label_changed}</Notice>}
    {error && <Notice tone="danger">{error}</Notice>}</>
}

function cardProgress(message: ChatMessageOut) {
  const result = message.proposal?.result
  return result?.item_progress ?? result?.search_progress
}

// When the card was last claimed. A row without a time was not claimed since claim times are stored.
const claimTime = (row: ChatMessageOut) => (row.claimed_at ? Date.parse(row.claimed_at) : NaN)
// An upload can finish after history has already replaced or claimed the card.
function canApplyResult(row: ChatMessageOut, result: ChatMessageOut): boolean {
  if (row.id !== result.id) return false
  // The card was claimed again after the answer this tab holds, in another tab or by a request whose
  // answer was lost: the history row wins, whatever it reads, also with the same `done` count.
  const claimed = claimTime(row), answered = claimTime(result)
  if (claimed > answered || (!Number.isNaN(claimed) && Number.isNaN(answered))) return false
  if (result.proposal_status === 'pending') return row.proposal_status === 'pending'
  // A later click in another tab can have completed another manual step on this same card.
  if (result.proposal?.kind === 'unsubscribe' && (row.proposal?.result?.done ?? 0) > (result.proposal.result?.done ?? 0)) return false
  if (result.proposal_status === 'running') {
    // A refused draft save can reopen the card without changing its last claim time.
    if (row.proposal_status === 'pending') return Number.isNaN(claimed) || claimed < answered
    if (row.proposal_status !== 'running') return false
    if (!Number.isNaN(answered) && (Number.isNaN(claimed) || claimed < answered)) return true
    // Checkpoints advance within a claim. Prefer history when it has caught up.
    return (cardProgress(result)?.processed ?? -1) > (cardProgress(row)?.processed ?? -1)
  }
  // 'unknown': the provider may have acted; keep it over a pending or in-flight row.
  if (result.proposal_status === 'unknown') return ['pending', 'running', 'unknown'].includes(row.proposal_status)
  return true
}

/**
 * `composer`: the conversation still shows its message field (not a restart notice in its place).
 * `fresh`: the card belongs to the turn this session ran last, however that turn ended, so one a standing approval carried out still offers „Rückgängig“.
 */
export function ProposalCard({ message, clock = systemClock, oldGrant = false, grantVersion, skillRevoked = false, composer = false, fresh = false, onContinue }: { message: ChatMessageOut; onContinue?: () => void; clock?: Clock; oldGrant?: boolean; grantVersion?: number | null; skillRevoked?: boolean; composer?: boolean; fresh?: boolean }) {
  const { texts, locale } = useI18n()
  const client = useQueryClient()
  const [updated, setUpdated] = useState<ChatMessageOut | null>(null)
  const [applying, setBusy] = useState(false)
  const [statusCheck, setStatusCheck] = useState<'loading' | 'failed'>()
  const busy = applying || statusCheck !== undefined
  const [error, setError] = useState<string>()
  const [unchanged, setUnchanged] = useState(false)
  const recovery = useRef<{ reads: number; accept: (row: ChatMessageOut) => void } | null>(null)
  const checking = useRef(false)
  const [, refresh] = useState(0)
  const pending = useRef(false)
  const outcome = useRef<HTMLDivElement>(null)
  // A response that arrives after the card is gone or shows another proposal must not leave a focus request for a later mount.
  const shown = useRef<string | null>(null)
  useLayoutEffect(() => { shown.current = message.id; return () => { shown.current = null } }, [message.id])
  const current = updated && canApplyResult(message, updated) ? updated : message
  const restart = useRestartConversation(current.conversation_id)
  const proposal = current.proposal
  const approval = useStandingApproval(current, !oldGrant)
  // When this tab sent a request that claims the card (a confirmation or a draft save), until it answers.
  const [confirming, setConfirming] = useState<{ since: number; before: ChatMessageOut }>()
  const settledRun = current.proposal_status === 'done' || current.proposal_status === 'partial'
  // A manual unsubscribe click can start on a previously settled result.
  const awaitingClaim = confirming && current.proposal_status === confirming.before.proposal_status
    && current.claimed_at === confirming.before.claimed_at
  const answeredByHistory = confirming && !awaitingClaim && settledRun
  const runningLong = useRunningLong(client, current, clock, awaitingClaim ? confirming.since : undefined)
  // Confirmed by a standing approval, without a click on this card.
  const unasked = Boolean(proposal?.standing_approval) && current.proposal_status !== 'pending' && current.proposal_status !== 'cancelled'
  // A reload can observe either the running claim or its recovery directly. Give the
  // result one undo window when it first appears, even without the POST response.
  const state = cardState(client, current.id)
  if (current.proposal_status === 'running') state.sawRunning = true
  const recovered = current.proposal_status === 'partial' && proposal?.result?.failed?.some(item => item.code === 'interrupted')
  if (settledRun && (state.sawRunning || recovered || answeredByHistory || (unasked && fresh))) {
    if (answeredByHistory && proposal?.kind === 'unsubscribe') state.undoStart = confirming.before.proposal?.result?.undo_action_ids?.length ?? 0
    offerUndo(client, current, clock)
  }
  // A standing approval or a run seen through history can finish without a local
  // confirmation response to refresh the affected queries.
  const observedStatus = (unasked && fresh) || (settledRun && (state.sawRunning || recovered)) ? current.proposal_status : undefined
  useEffect(() => {
    const saved = cardState(client, current.id)
    if (!observedStatus || saved.reloaded === observedStatus) return
    saved.reloaded = observedStatus
    for (const key of ['summary', 'messages', 'message', 'tasks', 'calendar', 'mail-quick-actions', 'mail-folders', 'mail-navigation']) void client.invalidateQueries({ queryKey: [key] })
    void client.invalidateQueries({ queryKey: ['google-tasks', 'snapshot'] })
    // A confirmed move into a named provider folder refreshes the folder list, so it shows up without waiting for the cache.
    if (proposal?.kind === 'move') void client.invalidateQueries({ queryKey: ['provider-folders'] })
  }, [client, current.id, observedStatus, proposal?.kind])
  const newDestination = proposal?.filing?.new_destination
  const destinations = useQuery({ ...foldersQuery(), enabled: (proposal?.kind === 'filing' && !newDestination) || proposal?.kind === 'destination_rename' || proposal?.kind === 'destination_delete' })
  const accounts = useQuery({ ...accountsQuery(), enabled: (proposal?.kind !== undefined && isProviderDestinationKind(proposal.kind)) })
  const destinationKind = proposal?.kind !== undefined && isProviderDestinationKind(proposal.kind)
  useEffect(() => {
    if (!destinationKind) return
    const saved = cardState(client, current.id)
    if (current.proposal_status === 'pending' || current.proposal_status === 'running') saved.sawOpenDestination = true
    if (saved.sawOpenDestination) refreshProviderDestination(client, current)
  }, [client, current, destinationKind])

  // Any successful history fetch can resolve the check, including a refetch after a failed check.
  // Local cache writes and prior cached data are not evidence of what the server did.
  useEffect(() => client.getQueryCache().subscribe(event => {
    const attempt = recovery.current
    if (!attempt || event.type !== 'updated' || event.action.type !== 'success' || event.action.manual) return
    const key = event.query.queryKey
    if (key.length !== 2 || key[0] !== 'history' || key[1] !== message.conversation_id) return
    const row = (event.action.data as ChatMessageOut[] | undefined)?.find(row => row.id === message.id)
    if (!row?.proposal_status) return
    attempt.reads += 1
    attempt.accept(row)
  }), [client, message.conversation_id, message.id])
  const searchCard = Boolean(proposal?.search)
  const pullingProgress = statusCheck === 'failed'
    || (!statusCheck && (current.proposal_status === 'running' || awaitingClaim))
  useEffect(() => {
    if (!pullingProgress) return
    let timer: ReturnType<typeof setTimeout>
    const poll = () => {
      void client.invalidateQueries({ queryKey: ['history', current.conversation_id] }, { cancelRefetch: false })
      timer = clock.setTimeout(poll, 3_000)
    }
    timer = clock.setTimeout(poll, 3_000)
    return () => clock.clearTimeout(timer)
  }, [client, clock, current.conversation_id, current.id, pullingProgress])
  const checkStoredStatus = async () => {
    const attempt = recovery.current
    if (!attempt || checking.current) return
    checking.current = true
    setStatusCheck('loading')
    const previousReads = attempt.reads
    try {
      await client.invalidateQueries({ queryKey: ['history', current.conversation_id], exact: true, refetchType: 'all' }, { throwOnError: true, cancelRefetch: false })
    } catch {
      // The last cached row cannot tell us whether the confirmation went through.
    } finally {
      checking.current = false
      if (recovery.current === attempt && attempt.reads === previousReads) setStatusCheck('failed')
    }
  }

  const followUp = (result: ChatMessageOut, confirm: boolean) => {
    if (confirm && proposal?.kind === 'unsubscribe') cardState(client, result.id).undoStart = proposal.result?.undo_action_ids?.length ?? 0
    if (confirm && (result.proposal_status === 'running' || result.proposal_status === 'done' || result.proposal_status === 'partial')) {
      if (result.proposal_status !== 'running') offerUndo(client, result, clock)
      approval.afterConfirm(result)
    }
    if (result.proposal_status !== 'pending' && shown.current === result.id) cardState(client, result.id).focus = true
    void client.invalidateQueries({ queryKey: ['summary'] })
    if (proposal?.kind === 'filing' || proposal?.kind === 'rule') {
      void client.invalidateQueries({ queryKey: ['messages'] }); void client.invalidateQueries({ queryKey: ['mail-rules'] })
      if (proposal.kind === 'filing') void client.invalidateQueries({ queryKey: ['mail-quick-actions'] })
      if ((newDestination || proposal.rule?.new_destination) && result.proposal_status === 'done') void client.invalidateQueries({ queryKey: ['mail-folders'] })
    }
    if (proposal?.kind === 'destination_rename' || proposal?.kind === 'destination_delete') {
      void client.invalidateQueries({ queryKey: ['mail-folders'] }); void client.invalidateQueries({ queryKey: ['mail-rules'] })
      void client.invalidateQueries({ queryKey: ['mail-quick-actions'] }); void client.invalidateQueries({ queryKey: ['messages'] })
    }
    if (proposal?.kind === 'preference') {
      for (const key of ['preference-candidates', 'preferences', 'personalization']) void client.invalidateQueries({ queryKey: [key] })
    }
    if (confirm) {
      refreshProviderDestination(client, result)
      if (result.proposal?.result?.failed?.some(item => item.code === 'provider_permission_missing')) void client.invalidateQueries({ queryKey: ['accounts'] })
      if (proposal?.kind === 'google_task') void client.invalidateQueries({ queryKey: ['google-tasks', 'snapshot'] })
      if (proposal?.kind === 'task') void client.invalidateQueries({ queryKey: ['tasks'] })
      if (proposal?.kind === 'routine') void client.invalidateQueries({ queryKey: ['routines'] })
      if (proposal?.kind === 'skill') void client.invalidateQueries({ queryKey: skillsQuery().queryKey })
      void client.invalidateQueries({ queryKey: ['messages'] })
      void client.invalidateQueries({ queryKey: ['mail-navigation'] })
      void client.invalidateQueries({ queryKey: ['message'] })
      // A confirmed move into a named provider folder refreshes the folder list, so it shows up without waiting for the cache.
      if (proposal?.kind === 'move') void client.invalidateQueries({ queryKey: ['provider-folders'] })
    }
  }

  // `claims`: the request claims the card (a confirmation or a draft save), so the 15 minutes count
  // from this click until it answers. Without an answer of the server the card may be claimed
  // there all the same: its stored status is read again and, while it runs, shown as running.
  const apply = async (operation: () => Promise<ChatMessageOut>, confirm = false, claims = confirm) => {
    if (pending.current || statusCheck) return
    pending.current = true; setBusy(true); setError(undefined); setUnchanged(false)
    if (claims) setConfirming({ since: clock.now(), before: current })
    // „Ab jetzt immer erlauben“ counts as ticked on screen at this click, not as read once the answer is back.
    if (confirm) approval.beforeConfirm()
    try {
      const result = await operation()
      followUp(result, confirm)
      setUpdated(result)
      client.setQueryData<ChatMessageOut[]>(['history', current.conversation_id], rows => rows?.map(row => canApplyResult(row, result) ? { ...result, context: result.context ?? row.context } : row))
      void client.invalidateQueries({ queryKey: ['history', current.conversation_id] })
    } catch (failure) {
      const refusal = errorCode(failure instanceof Error ? failure.cause : failure)
      if (claims && refusal === undefined) {
        let sawRunning = false
        recovery.current = { reads: 0, accept: stored => {
          if (shown.current !== stored.id) return
          setUpdated(stored)
          setStatusCheck(undefined)
          if (stored.proposal_status === 'running') {
            sawRunning = true
            return
          }
          recovery.current = null
          // Completing a manual unsubscribe step starts from an already settled card.
          const unchanged = stored.proposal_status === 'pending' || (!sawRunning
            && stored.proposal_status === current.proposal_status && stored.claimed_at === current.claimed_at
            && stored.proposal?.result?.done === current.proposal?.result?.done)
          if (unchanged) setUnchanged(true)
          else followUp(stored, confirm)
        } }
        await checkStoredStatus()
        return
      }
      const code = refusal ?? 'action_failed'
      setError(code)
      if (code === 'attachment_selection_changed') {
        setUpdated(null)
        void client.invalidateQueries({ queryKey: ['history', current.conversation_id] })
      }
      if (searchCard && confirm) void client.invalidateQueries({ queryKey: ['history', current.conversation_id] })
      if (code === 'provider_permission_missing') {
        void client.invalidateQueries({ queryKey: ['accounts'] })
        void client.invalidateQueries({ queryKey: ['summary'] })
      }
      if (proposal?.kind === 'preference') void client.invalidateQueries({ queryKey: ['preference-candidates'] })
      // The account has no drafts folder: the card stops offering a choice that fails again.
      if (code === 'draft_save_unsupported') {
        cardState(client, current.id).noDraftSaving = true
        void client.invalidateQueries({ queryKey: ['history', current.conversation_id] })
      }
      if ((proposal?.kind === 'google_task' || proposal?.kind === 'unsubscribe') && code === 'proposal_not_pending') setUpdated(null)
      if (code === 'proposal_not_pending' || (code === 'provider_action_unsupported'
        && (proposal?.kind === 'delete' || proposal?.kind === 'empty_trash'))) void client.invalidateQueries({ queryKey: ['history', current.conversation_id] })
    } finally {
      if (proposal?.kind === 'google_task') {
        void client.invalidateQueries({ queryKey: ['google-tasks', 'snapshot'] })
        void client.invalidateQueries({ queryKey: ['history', current.conversation_id] })
      }
      pending.current = false; setBusy(false); setConfirming(undefined)
    }
  }
  // Layout effects: the replaced card's cleanup and the new card's setup run in one commit, before the microtask.
  useLayoutEffect(() => {
    const node = outcome.current
    return () => {
      if (!node?.contains(document.activeElement)) return
      const saved = cardState(client, current.id)
      saved.handoff = true
      queueMicrotask(() => { saved.handoff = false })
    }
  }, [client, current.id, current.proposal_status])
  useLayoutEffect(() => {
    const saved = cardState(client, current.id)
    if (current.proposal_status !== 'pending' && (saved.focus || saved.handoff)) { saved.focus = false; saved.handoff = false; outcome.current?.focus() }
  })
  // Still running after RUNNING_UNKNOWN_MS: the stored status stays, the card of every kind says that the outcome is unknown.
  const unknownOutcome = proposal && runningLong && <Notice tone="info">{texts.proposal.runningLong}</Notice>
  return <>
    {current.queue_position != null && current.queue_total != null && <p className="le-hint" role="status">{texts.proposal.queuePosition(current.queue_position, current.queue_total)}</p>}
    {renderCard()}
    {onContinue && !busy && !oldGrant && !message.context?.routine_run_id && current.proposal_status === 'done'
      && proposal?.result && !proposal.standing_approval && !proposal.result.draft_saved && !proposal.result.manual?.length && !proposal.result.failed?.length
      && (message.continuation === 'limit' ? <Notice tone="info">{texts.errors.continuation_limit}</Notice>
        : message.continuation === 'available' && <Notice tone="info" action={{ label: texts.proposal.continueTask, onClick: onContinue }}>{texts.proposal.nextStep}</Notice>)}
    {Boolean(current.discarded_proposals) && <Notice tone="info">{texts.proposal.discardedProposals(current.discarded_proposals!)}</Notice>}
    {Boolean(current.skipped_proposals) && <Notice tone="info">{texts.proposal.skippedProposals(current.skipped_proposals!)}</Notice>}
    {/* This tab's own request has not answered: the card still reads as before the click, and the hint stands below it. */}
    {current.proposal_status !== 'running' && unknownOutcome}
    {unchanged && <Notice tone="info">{texts.proposal.statusUnchanged}</Notice>}
    {statusCheck === 'loading' && <Notice tone="info">{texts.proposal.checkingStatus}</Notice>}
    {statusCheck === 'failed' && <Notice tone="info" action={{ label: texts.proposal.retryStatusCheck, onClick: () => { void checkStoredStatus() } }}>{texts.proposal.statusCheckFailed}</Notice>}
  </>

  function renderCard() {
    if (!proposal) return null
    if (current.proposal_status === 'replaced') return <p className="le-hint">{texts.proposal.replaced}</p>
    if (oldGrant && current.proposal_status === 'pending') return <>
      <Notice tone="info" action={busy ? undefined : { label: texts.controls.cancel, onClick: () => { void apply(() => unwrap(chatProposalCancel({ path: { proposal_id: current.id }, throwOnError: true }))) } }}>{skillRevoked ? texts.skills.cancelOnly : proposal.kind === 'calendar' ? texts.calendarSettings.cancelOnly : texts.chatAccounts.cancelOnly}</Notice>
      {error && <Notice tone="danger">{failureText(error, proposal.kind, texts)}</Notice>}
    </>
    const longRunning = current.proposal_status === 'running' && unknownOutcome
    if (!KNOWN_KINDS.has(proposal.kind)) return <><Notice tone="info">{texts.proposal.unsupported}</Notice>{longRunning}</>
    const unaskedNote = unasked && <StandingApprovalNote carriedOut={current.proposal_status === 'done' || current.proposal_status === 'partial'} />
    if (proposal.kind === 'calendar') return <><CalendarProposal key={current.id} message={current} option={approval.option} onConfirming={() => { setConfirming({ since: clock.now(), before: current }); approval.beforeConfirm() }} onConfirmed={approval.afterConfirm} onAnswered={() => setConfirming(undefined)} />{longRunning}{unaskedNote}{approval.outcome}</>
    const settled = (content: ReactNode) => <div ref={outcome} tabIndex={-1} className="le-proposal-outcome">{content}{unaskedNote}{approval.outcome}</div>
    if (proposal.kind === 'google_task') {
      const path = { proposal_id: current.id }
      const card = <><GoogleTaskProposal message={current} busy={busy} option={approval.option}
        confirm={() => { void apply(() => unwrap(chatProposalConfirm({ path, body: { selected_ids: [] }, throwOnError: true })), true) }}
        cancel={() => { void apply(() => unwrap(chatProposalCancel({ path, throwOnError: true }))) }}
        check={() => { void apply(() => unwrap(chatProposalCheck({ path, throwOnError: true }))) }}
      />{longRunning}{error && <Notice tone="danger">{failureText(error, proposal.kind, texts)}</Notice>}</>
      return current.proposal_status === 'pending' ? card : settled(card)
    }
    if (current.proposal_status === 'running') {
      const progress = cardProgress(current)
      if (longRunning && !progress) return settled(longRunning)
      return settled(<><p className="le-hint" role={progress || searchCard ? 'status' : undefined}>
        {progress ? texts.proposal.search.progress(progress.processed ?? 0, progress.total) : texts.proposal.running}
      </p>{longRunning}</>)
    }
    if (current.proposal_status === 'cancelled') return settled(<p className="le-hint">{texts.proposal.cancelled}</p>)
    if (current.proposal_status === 'failed' && !proposal.result?.failed?.some(item => item.outcome || item.code === 'provider_rate_limited')) {
      const failures = proposal.result?.failed ?? []
      const failure = failures.find(item => item.code === 'provider_permission_missing') ?? failures[0]
      return settled(<Notice tone="danger">
        <span>{failureText(failure?.code, proposal.kind, texts)}</span>
        {additionalUnsubscribeReasons(proposal.kind, failures, failure?.code).map(code => <p key={code}>{texts.proposalErrors[code]}</p>)}
        {proposal.kind === 'empty_trash' && <> {texts.proposal.noDeletionConfirmed} {texts.proposal.trashMayContainMail}</>}
      </Notice>)
    }
    if (current.proposal_status === 'done' || current.proposal_status === 'partial' || current.proposal_status === 'failed') return settled(<>
      <Result key={current.id + (proposal.result?.done ?? 0)} message={current} proposal={proposal} clock={clock} onUndone={() => outcome.current?.focus()} composer={composer}
        confirming={busy && !answeredByHistory} completeLink={oldGrant ? undefined : manual_attempt_id => {
          void apply(() => unwrap(chatProposalConfirm({ path: { proposal_id: current.id }, body: { selected_ids: [], manual_attempt_id }, throwOnError: true })), true)
        }} />
      {error && !searchCard && <Notice tone="danger">{failureText(error, proposal.kind, texts)}</Notice>}
    </>)
    if (current.proposal_status !== 'pending') return null
    const searchActions = {
      deselected: cardState(client, current.id).deselected ?? new Set<string>(),
      onDeselectedChange: (value: Set<string>) => { cardState(client, current.id).deselected = value; refresh(n => n + 1) },
      onConfirm: (selected_senders?: string[]) => { void apply(() => unwrap(chatProposalConfirm({
        path: { proposal_id: current.id }, body: { selected_ids: [], acknowledge: 'search', ...(selected_senders && { selected_senders }) }, throwOnError: true,
      })), true) },
      onCancel: () => { void apply(() => unwrap(chatProposalCancel({ path: { proposal_id: current.id }, throwOnError: true }))) },
    }
    if (proposal.kind === 'skill') {
      if (!proposal.skill) return null
      const saved = cardState(client, current.id)
      return <SkillProposal key={current.id} draft={proposal.skill} value={saved.skill ?? skillEditFrom(proposal.skill)} busy={busy} error={error} onRestart={restart}
        onChange={value => { saved.skill = value; setError(undefined); refresh(n => n + 1) }}
        confirm={skill_edit => { void apply(() => unwrap(chatProposalConfirm({ path: { proposal_id: current.id }, body: { selected_ids: [], skill_edit }, throwOnError: true })), true) }}
        cancel={() => { void apply(() => unwrap(chatProposalCancel({ path: { proposal_id: current.id }, throwOnError: true }))) }} />
    }
    if (proposal.kind === 'task') return <><TaskProposal key={current.id} option={approval.option} grantVersion={grantVersion ?? undefined}
      contextId={!oldGrant && grantVersion != null && current.context?.mail_scope_version === grantVersion && !current.context.revoked ? current.context.id : undefined} proposal={proposal} busy={busy} draft={cardState(client, current.id).task ??= {}}
      confirm={task_edit => { void apply(() => unwrap(chatProposalConfirm({ path: { proposal_id: current.id }, body: { selected_ids: [], task_edit }, throwOnError: true })), true) }}
      cancel={() => { void apply(() => unwrap(chatProposalCancel({ path: { proposal_id: current.id }, throwOnError: true }))) }}
    />{error && <Notice tone="danger" action={error === 'proposal_context_revoked' || error === 'task_scope_invalid' ? { label: texts.shell.newConversation, onClick: restart } : undefined}>{failureText(error, proposal.kind, texts)}</Notice>}</>
    if (proposal.kind === 'preference') return proposal.preference ? <PreferenceProposal key={current.id} id={proposal.preference.candidate_id} busy={busy} error={error} clearError={() => setError(undefined)}
      confirm={preference_decision => { void apply(() => unwrap(chatProposalConfirm({ path: { proposal_id: current.id }, body: { selected_ids: [], preference_decision }, throwOnError: true })), true) }}
      cancel={() => { void apply(() => unwrap(chatProposalCancel({ path: { proposal_id: current.id }, throwOnError: true }))) }}
    /> : null
    if (proposal.kind === 'rule') return proposal.rule ? <RuleProposal rule={proposal.rule} reason={proposal.reason} busy={busy}
      error={error && failureText(error, proposal.kind, texts)} stale={error === 'rule_version_conflict' || error === 'rule_not_found'}
      confirm={() => { void apply(() => unwrap(chatProposalConfirm({ path: { proposal_id: current.id }, body: { selected_ids: [] }, throwOnError: true })), true) }}
      cancel={() => { void apply(() => unwrap(chatProposalCancel({ path: { proposal_id: current.id }, throwOnError: true }))) }}
    /> : null
    // Never offered „Ab jetzt immer erlauben“: a routine card always needs its own click.
    if (proposal.kind === 'routine') return proposal.routine ? <RoutineProposal routine={proposal.routine} reason={proposal.reason} busy={busy}
      error={error && failureText(error, proposal.kind, texts)} stale={error === 'routine_version_conflict' || error === 'routine_not_found'}
      confirm={() => { void apply(() => unwrap(chatProposalConfirm({ path: { proposal_id: current.id }, body: { selected_ids: [] }, throwOnError: true })), true) }}
      cancel={() => { void apply(() => unwrap(chatProposalCancel({ path: { proposal_id: current.id }, throwOnError: true }))) }}
    /> : null
    if (isProviderDestinationKind(proposal.kind)) {
      const destination = proposal.provider_destination
      if (!destination) return null
      const account = accounts.data?.find(row => row.id === destination.account_id)
      const t = texts.proposal.providerDestination
      const isLabel = destination.kind === 'label'
      const action = destination.action ?? 'create'
      if (action === 'rename') {
        const newName = destination.new_name ?? destination.name
        return <section className="le-confirm"><div className="le-confirm-head"><h3 className="le-confirm-title">{isLabel ? t.titleRenameLabel(destination.name, newName) : t.titleRenameFolder(destination.name, newName)}</h3><span>{proposal.reason}</span></div>
          <p>{t.account}: {account ? account.display_name || account.email_address : destination.account_id}</p>
          <p>{isLabel ? t.label : t.folder}: {destination.name} → {newName}</p>
          {error && <Notice tone="danger">{failureText(error, proposal.kind, texts)}</Notice>}
          <div className="le-confirm-foot"><Button variant="primary" disabled={busy} onClick={() => { void apply(() => unwrap(chatProposalConfirm({ path: { proposal_id: current.id }, body: { selected_ids: [] }, throwOnError: true })), true) }}>{t.confirmRename}</Button><Button variant="ghost" disabled={busy} onClick={() => { void apply(() => unwrap(chatProposalCancel({ path: { proposal_id: current.id }, throwOnError: true }))) }}>{texts.controls.cancel}</Button></div>
        </section>
      }
      if (action === 'delete') {
        const mailNote = isLabel ? t.deleteLabelKeepsMail : destination.deletes_mail ? t.deleteFolderDeletesMail : t.deleteEmptyFolder
        return <section className="le-confirm"><div className="le-confirm-head"><h3 className="le-confirm-title">{isLabel ? t.titleDeleteLabel(destination.name) : t.titleDeleteFolder(destination.name)}</h3><span>{proposal.reason}</span></div>
          <p>{t.account}: {account ? account.display_name || account.email_address : destination.account_id}</p>
          <p>{isLabel ? t.label : t.folder}: {destination.name}</p>
          <p>{mailNote}</p>
          {destination.deletes_mail && <Notice tone="danger">{t.deleteFolderDeletesMail}</Notice>}
          {error && <Notice tone="danger">{failureText(error, proposal.kind, texts)}</Notice>}
          <div className="le-confirm-foot"><Button variant="danger" disabled={busy} onClick={() => { void apply(() => unwrap(chatProposalConfirm({ path: { proposal_id: current.id }, body: { selected_ids: [] }, throwOnError: true })), true) }}>{t.confirmDelete}</Button><Button variant="ghost" disabled={busy} onClick={() => { void apply(() => unwrap(chatProposalCancel({ path: { proposal_id: current.id }, throwOnError: true }))) }}>{texts.controls.cancel}</Button></div>
        </section>
      }
      return <section className="le-confirm"><div className="le-confirm-head"><h3 className="le-confirm-title">{isLabel ? t.titleLabel(destination.name) : t.titleFolder(destination.name)}</h3><span>{proposal.reason}</span></div>
        <p>{t.account}: {account ? account.display_name || account.email_address : destination.account_id}</p>
        <p>{isLabel ? t.label : t.folder}: {destination.name}</p>
        {error && <Notice tone="danger">{failureText(error, proposal.kind, texts)}</Notice>}
        <div className="le-confirm-foot"><Button variant="primary" disabled={busy} onClick={() => { void apply(() => unwrap(chatProposalConfirm({ path: { proposal_id: current.id }, body: { selected_ids: [] }, throwOnError: true })), true) }}>{isLabel ? t.confirmLabel : t.confirmFolder}</Button><Button variant="ghost" disabled={busy} onClick={() => { void apply(() => unwrap(chatProposalCancel({ path: { proposal_id: current.id }, throwOnError: true }))) }}>{texts.controls.cancel}</Button></div>
      </section>
    }
    if (proposal.kind === 'destination_rename') {
      const command = proposal.destination_rename
      if (!command) return null
      const t = texts.proposal.destination
      const isLabel = command.kind === 'label'
      const row = destinations.data?.find(entry => entry.id === command.destination_id)
      const missing = !destinations.isPending && !destinations.isError && !row
      return <section className="le-confirm"><div className="le-confirm-head"><h3 className="le-confirm-title">{isLabel ? t.titleRenameLabel(command.current_name) : t.titleRenameFolder(command.current_name)}</h3><span>{proposal.reason}</span></div>
        <p>{command.name !== command.current_name ? t.newName(command.name) : command.current_name}</p>
        {missing && <Notice tone="info">{texts.mailFiling.missingDestination}</Notice>}
        {error && <Notice tone="danger">{failureText(error, proposal.kind, texts)}</Notice>}
        <div className="le-confirm-foot"><Button variant="primary" disabled={busy || missing} onClick={() => { void apply(() => unwrap(chatProposalConfirm({ path: { proposal_id: current.id }, body: { selected_ids: [] }, throwOnError: true })), true) }}>{t.confirmRename}</Button><Button variant="ghost" disabled={busy} onClick={() => { void apply(() => unwrap(chatProposalCancel({ path: { proposal_id: current.id }, throwOnError: true }))) }}>{texts.controls.cancel}</Button></div>
      </section>
    }
    if (proposal.kind === 'destination_delete') {
      const command = proposal.destination_delete
      if (!command) return null
      const t = texts.proposal.destination
      const isLabel = command.kind === 'label'
      const row = destinations.data?.find(entry => entry.id === command.destination_id)
      const missing = !destinations.isPending && !destinations.isError && !row
      return <section className="le-confirm"><div className="le-confirm-head"><h3 className="le-confirm-title">{isLabel ? t.titleDeleteLabel(command.name) : t.titleDeleteFolder(command.name)}</h3><span>{proposal.reason}</span></div>
        <p>{t.deleteMailNote}</p>
        <p>{t.deleteRulesNote}</p>
        {missing && <Notice tone="info">{texts.mailFiling.missingDestination}</Notice>}
        {error && <Notice tone="danger">{failureText(error, proposal.kind, texts)}</Notice>}
        <div className="le-confirm-foot"><Button variant="danger" disabled={busy || missing} onClick={() => { void apply(() => unwrap(chatProposalConfirm({ path: { proposal_id: current.id }, body: { selected_ids: [] }, throwOnError: true })), true) }}>{t.confirmDelete}</Button><Button variant="ghost" disabled={busy} onClick={() => { void apply(() => unwrap(chatProposalCancel({ path: { proposal_id: current.id }, throwOnError: true }))) }}>{texts.controls.cancel}</Button></div>
      </section>
    }
    if (proposal.kind === 'filing') {
      const command = proposal.filing
      if (!command) return null
      const saved = cardState(client, current.id), rows = destinations.data ?? []
      const target = command.folder_id ? rows.find(row => row.id === command.folder_id) : undefined
      const added = (command.add_labels ?? []).map(id => rows.find(row => row.id === id)), removed = (command.remove_labels ?? []).map(id => rows.find(row => row.id === id))
      const loadError = !newDestination && destinations.isError
      const missingDestination = !newDestination && !destinations.isPending && !loadError && (Boolean(command.folder_id && !target) || added.some(row => !row) || removed.some(row => !row))
      const unavailable = !newDestination && (destinations.isPending || loadError || missingDestination)
      const t = texts.mailFiling
      const title = newDestination
        ? newDestination.kind === 'folder' ? t.fileToNamedFolder(newDestination.name) : t.fileToNamedLabel(newDestination.name)
        : t.filingConfirm
      const destinationDetails = newDestination
        ? [newDestination.kind === 'folder' ? t.createFolderIfMissing : t.createLabelIfMissing]
        : [command.set_folder ? command.folder_id ? target ? `${t.folder}: ${target.name}` : '' : t.clearFolder : '',
          ...sortNamed(added.filter(row => row !== undefined), locale).map(row => t.addLabel(row.name)),
          ...sortNamed(removed.filter(row => row !== undefined), locale).map(row => t.removeLabel(row.name))]
      const details = [t.filingPending, ...destinationDetails, proposal.reason].filter(Boolean).join(' · ')
      if (searchCard) return <>
        <SearchConfirmation proposal={proposal} title={title} reason={details} busy={busy} disabled={unavailable} {...searchActions} />
        {error && <Notice tone="danger">{failureText(error, proposal.kind, texts)}</Notice>}
        {loadError && <Notice tone="danger">{t.error}</Notice>}
        {missingDestination && <Notice tone="info">{t.missingDestination}</Notice>}
      </>
      return <><ConfirmCard option={approval.option} title={title} reason={details} items={proposal.items} confirmLabel={() => t.file} deselected={saved.deselected ?? new Set<string>()} onDeselectedChange={value => { saved.deselected = value; refresh(n => n + 1) }} busy={busy} confirmDisabled={unavailable} onConfirm={selected_ids => { void apply(() => unwrap(chatProposalConfirm({ path: { proposal_id: current.id }, body: { selected_ids }, throwOnError: true })), true) }} onCancel={() => { void apply(() => unwrap(chatProposalCancel({ path: { proposal_id: current.id }, throwOnError: true }))) }} />{(error || loadError) && <Notice tone="danger">{t.error}</Notice>}{missingDestination && <Notice tone="info">{t.missingDestination}</Notice>}</>
    }
    const saved = cardState(client, current.id)
    const items = proposal.items.map(item => item.kind === 'sender' && !['one_click', 'one-click', 'post', 'mailto'].includes(item.method ?? '') ? { ...item, subtitle: `${item.subtitle} · ${texts.proposal.manualSubtitle}` } : item)
    const [change] = Object.values(proposal.provider_changes ?? {})
    const list = texts.proposal
    const changes = change ? [
      ...Object.values(change.add ?? {}).map(proposal.kind === 'move' ? list.moveTo : list.addProviderLabel),
      ...Object.values(change.remove ?? {}).map(list.removeProviderLabel),
    ] : []
    const folders = new Set(Object.values(proposal.provider_folders ?? {}).map(folder => folder.name))
    for (const name of folders) changes.push(list.moveToFolder(name))
    const title = folders.size ? list.folderMoveTitle : list.titles[proposal.kind]
    const hasLinks = proposal.kind === 'unsubscribe' && items.some(item => item.method === 'link')
    const confirmLabel = hasLinks ? () => list.manualConfirm : folders.size ? list.folderMoveConfirm : list.confirm[proposal.kind]
    const excluded = proposal.excluded_accounts ?? []
    const page = proposal.unsubscribe_page
    const details = [proposal.reason, hasLinks && list.manualHint, ...changes, excluded.length ? list.accountsExcluded(excluded.join(', ')) : ''].filter(Boolean).join(' · ')
    const reason = page ? [
      list.unsubscribePage(page.offset, items.length, page.total),
      page.unchecked ? list.unsubscribeUnchecked(page.unchecked) : '',
      page.unread_only && list.search.unreadArchive,
      page.unread_only && list.search.protectedSenders,
      details,
    ].filter(Boolean).join(' ') : details
    if (proposal.search) return <>
      <SearchConfirmation proposal={proposal} title={title(proposal.search.match_count)} reason={reason} busy={busy} {...searchActions} />
      {error && <Notice tone="danger" action={error === 'proposal_context_revoked' ? { label: texts.shell.newConversation, onClick: restart } : undefined}>
        {failureText(error, proposal.kind, texts)}
      </Notice>}
    </>
    const irreversibleNote = proposal.irreversible ? proposal.kind === 'unsubscribe' ? texts.proposal.irreversibleUnsubscribe : proposal.kind === 'send' ? texts.proposal.irreversibleSend : proposal.kind === 'delete' || proposal.kind === 'empty_trash' ? texts.proposal.irreversibleDelete : undefined : undefined
    const deleteKind = proposal.kind === 'delete' || proposal.kind === 'empty_trash'
    // Browser uploads onto an open send card; the answer is the updated card.
    const uploadFiles = (files: File[]) => {
      if (pending.current || proposal.kind !== 'send') return
      saved.uploading = true; refresh(n => n + 1)
      void apply(() => unwrap(chatProposalAttachmentUpload({ path: { proposal_id: current.id }, body: { files }, throwOnError: true })))
        .finally(() => { saved.uploading = false; refresh(n => n + 1) })
    }
    // "Save as draft" stores the card's draft in the account's drafts folder and never sends; a refusal keeps the card open.
    const saveDraft = proposal.kind === 'send' && proposal.draft?.draft_save_supported === true && !saved.noDraftSaving
      ? (body: string, attachment_ids: string[]) => { void apply(() => unwrap(chatProposalSaveDraft({ path: { proposal_id: current.id }, body: { body, attachment_ids }, throwOnError: true })), false, true) }
      : undefined
    const rereadNeeded = proposal.kind === 'send'
      && proposal.result?.failed?.some(problem => problem.code === 'attachment_reread_required')
    const rereadFiles = proposal.draft?.attachments?.filter(file => file.source === 'original' && file.selected === false) ?? []
    const attachmentDeselected = new Set(saved.attachmentDeselected)
    for (const file of rereadFiles) {
      if (!saved.reviewedAttachments?.has(file.id)) attachmentDeselected.add(file.id)
    }
    const reread = () => {
      void apply(() => unwrap(chatProposalCheck({ path: { proposal_id: current.id }, throwOnError: true })), false, true)
    }
    return <>{rereadNeeded && <Notice tone="danger" action={!busy && !oldGrant ? { label: texts.proposal.rereadOriginal, onClick: reread } : undefined}>
      {texts.proposalErrors.attachment_reread_required}
    </Notice>}
    {rereadFiles.length > 0 && <Notice tone="info">{texts.proposal.originalReread}</Notice>}
    <ConfirmCard key={current.id} proposalId={current.id} option={approval.option} onSaveDraft={saveDraft} title={title(items.length)} reason={reason} items={items} irreversibleNote={irreversibleNote} confirmTone={deleteKind ? 'danger' : 'primary'} confirmLabel={confirmLabel} draft={proposal.kind === 'send' ? proposal.draft ?? undefined : undefined} deselected={saved.deselected ?? new Set<string>()} onDeselectedChange={value => { saved.deselected = value; refresh(n => n + 1) }} attachmentDeselected={attachmentDeselected} onAttachmentDeselectedChange={value => {
      saved.attachmentDeselected = value
      saved.reviewedAttachments = new Set(rereadFiles.map(file => file.id))
      refresh(n => n + 1)
    }} onUpload={proposal.kind === 'send' ? uploadFiles : undefined} uploadBusy={saved.uploading ?? false} body={saved.body ?? proposal.draft?.body ?? ''} onBodyChange={value => { saved.body = value; refresh(n => n + 1) }} busy={busy} onConfirm={(selected_ids, body, attachment_ids) => { void apply(() => unwrap(chatProposalConfirm({ path: { proposal_id: current.id }, body: { selected_ids, body, attachment_ids, acknowledge: deleteKind ? proposal.kind : undefined }, throwOnError: true })), true) }} onCancel={() => { void apply(() => unwrap(chatProposalCancel({ path: { proposal_id: current.id }, throwOnError: true }))) }} />{error && <Notice tone="danger" action={error === 'proposal_context_revoked' ? { label: texts.shell.newConversation, onClick: restart } : undefined}>{failureText(error, proposal.kind, texts)}</Notice>}</>
  }
}
