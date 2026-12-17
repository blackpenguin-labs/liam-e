// i18n-exempt: API actions, field types and CSS classes.
import { useId, useState } from 'react'
import { createPortal } from 'react-dom'
import type { RemoteTask, TaskWriteRequest } from '../api/generated/types.gen'
import { Button, TextField } from '../ds'
import { useFocusTrap } from '../ds/useFocusTrap'
import { useI18n } from '../i18n/I18n'

export type GoogleTaskDialogState = { task: RemoteTask; listId: string; deleting: boolean }

export function GoogleTaskDialog({ task, deleting, busy, close, save }: {
  task: RemoteTask
  deleting: boolean
  busy: boolean
  close: () => void
  save: (change: TaskWriteRequest['change']) => void
}) {
  const { texts } = useI18n()
  const t = texts.googleTasks
  const heading = useId()
  const ref = useFocusTrap(true, () => { if (!busy) close() })
  const [title, setTitle] = useState(task.title)
  const [notes, setNotes] = useState(task.notes ?? '')
  const [due, setDue] = useState(task.due ?? '')
  const unchanged = title === task.title && notes === (task.notes ?? '') && due === (task.due ?? '')
  const cancel = <Button variant="secondary" disabled={busy} onClick={close}>{texts.tasks.cancel}</Button>

  return createPortal(<div className="le-scrim" onMouseDown={event => { if (!busy && event.target === event.currentTarget) close() }}>
    <div className="le-dialog le-google-task" role="dialog" aria-modal="true" aria-labelledby={heading} ref={ref} tabIndex={-1}>
      <h2 className="heading" id={heading}>{deleting ? t.deleteTitle(task.title || t.untitled) : t.edit}</h2>
      {deleting ? <>
        <p>{t.deleteWarning}</p>
        <p className="le-task-state">{t.writeRisk}</p>
        <div className="le-dialog-actions">{cancel}
          <Button variant="danger" disabled={busy} onClick={() => save({ action: 'delete', confirm_delete: true })}>{t.remove}</Button>
        </div>
      </> : <form className="le-task-edit" onSubmit={event => {
        event.preventDefault()
        if (!busy && title.trim() && !unchanged) save({ action: 'edit', title, notes, due: due || null })
      }}>
        <TextField label={texts.tasks.name} required maxLength={1024} value={title} disabled={busy} onChange={event => setTitle(event.target.value)} />
        <TextField multiline label={texts.tasks.note} rows={4} maxLength={8192} value={notes} disabled={busy} onChange={event => setNotes(event.target.value)} />
        <TextField type="date" label={t.due} max="9999-12-31" value={due} disabled={busy} onChange={event => setDue(event.target.value)} />
        <span className="le-task-state">{t.writeRisk}</span>
        <div className="le-dialog-actions">{cancel}
          <Button variant="primary" type="submit" disabled={busy || !title.trim() || unchanged}>{busy ? texts.tasks.saving : texts.tasks.saveEdit}</Button>
        </div>
      </form>}
    </div>
  </div>, document.body)
}
