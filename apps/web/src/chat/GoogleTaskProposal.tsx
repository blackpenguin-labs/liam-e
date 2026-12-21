// i18n-exempt: protocol statuses, actions and shared comparison styles.
import type { ReactNode } from 'react'
import type { ChatMessageOut, RemoteTask } from '../api/generated/types.gen'
import { Button, Notice } from '../ds'
import { useI18n } from '../i18n/I18n'
import { formatTaskDue } from '../tasks/format'
import './calendar-proposal.css'

function Values({ task }: { task: RemoteTask }) {
  const { texts, locale } = useI18n()
  return <>
    <strong>{task.title || texts.googleTasks.untitled}</strong>
    <p>{task.completed ? texts.tasks.completed : texts.tasks.open} · {task.due ? formatTaskDue(task.due, locale) : texts.googleTasks.undated}</p>
    {task.notes && <p className="le-calendar-proposal-description">{task.notes}</p>}
  </>
}

type Props = {
  /** A choice that belongs to the confirmation, such as „Ab jetzt immer erlauben“. */
  option?: ReactNode
  message: ChatMessageOut
  busy: boolean
  confirm: () => void
  cancel: () => void
  check: () => void
}

export function GoogleTaskProposal({ message, busy, confirm, cancel, check, option }: Props) {
  const { texts } = useI18n()
  const t = texts.googleTasks
  const command = message.proposal?.google_task
  if (!command) return <Notice tone="info">{texts.proposal.unsupported}</Notice>
  const { before, change } = command
  const after = change.action === 'delete' ? null : change.action === 'edit'
    ? { ...before, ...change } : { ...before, completed: change.action === 'complete' }
  const status = message.proposal_status
  const outcome = message.proposal?.result?.google_task
  if (status === 'done') return <Notice tone="success">{t.writeDone}</Notice>
  if (status === 'cancelled') return <p className="le-hint">{texts.proposal.cancelled}</p>
  return <section className="le-confirm le-calendar-proposal" aria-label={t.chatActions[change.action]}>
    <h3 className="le-confirm-title">{t.chatActions[change.action]}</h3>
    <strong>{command.list_title}</strong>
    {status === 'failed' ? outcome?.status === 'conflict' ? <>
      <Notice tone="danger">{outcome.current ? t.changed : t.unavailable}</Notice>
      {outcome.current && <Values task={outcome.current} />}
    </> : <Notice tone="danger">{t.writeFailed}</Notice> : <>
      <p>{message.proposal?.reason}</p>
      <div className="le-calendar-proposal-values">
        <section><h4>{texts.calendar.cardBefore}</h4><Values task={before} /></section>
        <section><h4>{texts.calendar.cardAfter}</h4>{after ? <Values task={after} /> : <p>{t.deleted}</p>}</section>
      </div>
      {status === 'pending' ? <>
        {!after && <p>{t.deleteWarning}</p>}
        <p className="le-hint">{t.writeRisk}</p>
        {option}
        <div className="le-calendar-proposal-actions">
          <Button variant={after ? 'primary' : 'danger'} disabled={busy} onClick={confirm}>{after ? texts.taskChat.confirm : t.remove}</Button>
          <Button variant="ghost" disabled={busy} onClick={cancel}>{texts.controls.cancel}</Button>
        </div>
      </> : <Notice tone="info" action={!busy ? { label: t.check, onClick: check } : undefined}>{t.unknown}</Notice>}
    </>}
  </section>
}
