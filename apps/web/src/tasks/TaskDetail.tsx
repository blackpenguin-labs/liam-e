// i18n-exempt: route paths, CSS classes and API values.
import { useInfiniteQuery, useQuery, useQueryClient } from '@tanstack/react-query'
import { Link, useNavigate } from '@tanstack/react-router'
import { useEffect, useId, useState } from 'react'
import { createPortal } from 'react-dom'
import { useFocusTrap } from '../ds/useFocusTrap'
import { tasksArchive, tasksDelete, tasksNoteUpdate, tasksOccurrenceComplete, tasksOccurrenceReopen, tasksOccurrenceSkip, tasksUpdate } from '../api/generated/sdk.gen'
import type { ApiRoutersApiV1TasksSchemasOccurrenceOut as Occurrence } from '../api/generated/types.gen'
import { taskDetailQuery, taskNextQuery } from '../api/queries'
import { Button, IconButton, Menu, Notice, Tag, TextField } from '../ds'
import { useI18n } from '../i18n/I18n'
import { reconcileTask } from './reconcile'
import { deviceZone, taskWindow } from './window'
import { SourceMail } from './SourceMail'
import { TaskSelect } from './TaskSelect'
import { formatTaskDue, formatTaskRule } from './format'
import './tasks.css'

export function TaskDetail({ id }: { id: string }) {
  const { texts, locale } = useI18n()
  const t = texts.tasks
  const [period, setPeriod] = useState(0), [base] = useState(() => new Date()), client = useQueryClient()
  const navigate = useNavigate()
  const window = taskWindow(base, period)
  const query = useInfiniteQuery(taskDetailQuery(id, { ...window, limit: 100 }))
  // The next due date reads the window of „Offen“, whatever history page or period is shown.
  const [nextWindow] = useState(() => taskWindow(base))
  const nextQuery = useQuery(taskNextQuery(id, nextWindow))
  const [busy, setBusy] = useState(false), [error, setError] = useState<string>(), [conflict, setConflict] = useState(false)
  const [reconciling, setReconciling] = useState(false), [reconcileFailed, setReconcileFailed] = useState(false), [attempt, setAttempt] = useState(0)
  const [editing, setEditing] = useState<Occurrence>(), [start, setStart] = useState(''), [scope, setScope] = useState<'occurrence' | 'this_and_following'>('occurrence'), [deleting, setDeleting] = useState(false)
  const [noteDraft, setNoteDraft] = useState<{ text: string; version: number; original: string }>()
  const series = query.data?.pages[0]?.series
  const nextHeading = useId(), historyHeading = useId()
  useEffect(() => {
    if (!series || series.archived) return
    const controller = new AbortController()
    setReconciling(true); setReconcileFailed(false)
    void reconcileTask(id, { signal: controller.signal }).then(() => { if (!controller.signal.aborted) void client.invalidateQueries({ queryKey: ['tasks'] }) }).catch(() => { if (!controller.signal.aborted) setReconcileFailed(true) }).finally(() => { if (!controller.signal.aborted) setReconciling(false) })
    return () => controller.abort()
  }, [id, series?.archived, attempt, client])
  const run = async (action: () => Promise<{ response?: Response; error?: unknown }>, done?: () => void) => {
    if (busy || conflict) return
    setBusy(true); setError(undefined)
    try {
      const response = await action()
      if (!response.response?.ok) { setDeleting(false); if (response.response?.status === 409) { setConflict(true); setError(t.conflict) } else setError(t.saveError); return }
      await client.invalidateQueries({ queryKey: ['tasks'] }); done?.()
    } catch { setDeleting(false); setError(t.saveError) } finally { setBusy(false) }
  }
  const refresh = async () => {
    const [detail, next] = await Promise.all([query.refetch(), nextQuery.refetch()])
    const current = detail.data?.pages[0]?.series
    if (detail.isError || next.isError || !current) return
    setConflict(false)
    setError(undefined)
    setEditing(undefined)
    setDeleting(false)
    setNoteDraft(draft => draft && { ...draft, version: current.version })
  }
  if (!series) return <main className="le-tasks"><Link to="/tasks" search={true} className="le-link">{t.back}</Link>{query.isPending ? <p role="status">{t.loading}</p> : <Notice tone="danger" action={{ label: t.retry, onClick: refresh }}>{t.error}</Notice>}</main>
  const occurrences = query.data?.pages.flatMap(page => page.occurrences.items) ?? []
  const transition = (item: Occurrence, kind: 'complete' | 'skip' | 'reopen') => {
    const fn = kind === 'complete' ? tasksOccurrenceComplete : kind === 'skip' ? tasksOccurrenceSkip : tasksOccurrenceReopen
    void run(() => fn({ path: { occurrence_id: item.id }, body: { version: item.version } }))
  }
  const next = nextQuery.data?.occurrences.items[0]
  const nextRange = `${formatTaskDue(nextWindow.due_from, locale)} – ${formatTaskDue(nextWindow.due_to, locale)}`
  const from = formatTaskDue(window.due_from, locale), to = formatTaskDue(window.due_to, locale)
  const zone = series.schedule?.timezone, device = deviceZone()
  const blocked = busy || conflict
  const edit = (item: Occurrence) => { setEditing(item); setStart(item.due_local); setScope('occurrence') }
  const statusLabel = (item: Occurrence) => item.status === 'open' ? t.open : item.status === 'completed' ? t.completed : item.status === 'skipped' ? t.skipped : t.cancelled
  const actions = [...(series.archived ? [] : [{ label: t.archive, icon: 'archive' as const, onSelect: () => { void run(() => tasksArchive({ path: { series_id: id }, body: { expected_version: series.version } })) } }]),
    { label: t.delete, icon: 'trash-2' as const, tone: 'danger' as const, onSelect: () => setDeleting(true) }]
  return <main className="le-tasks">
    <header className="le-task-header">
      <Link to="/tasks" search={true} className="le-link">{t.back}</Link>
      <div className="le-task-head">
        <div><h1 className="title">{series.title}</h1>{series.archived && <Tag>{t.archived}</Tag>}</div>
        <Menu placement="down-end" label={t.moreActions} trigger={props => <IconButton {...props} icon="more-horizontal" label={t.moreActions} disabled={blocked} />} items={actions} />
      </div>
    </header>
    <dl className="le-task-meta"><div><dt>{t.recurrence}</dt><dd>{formatTaskRule(series.schedule?.rrule, locale)}</dd></div>
      {zone && zone !== device && <div><dt>{t.zone}</dt><dd>{zone}</dd></div>}
      {series.source_message_id && <div><dt>{t.sourceMail}</dt><dd><SourceMail id={series.source_message_id} /></dd></div>}</dl>
    {(reconciling || !series.complete) && <p role="status">{t.incomplete} {from} – {to}</p>}
    {reconcileFailed && <Notice tone="danger" action={{ label: t.retry, onClick: () => setAttempt(value => value + 1) }}>{t.error}</Notice>}
    {error && <Notice tone="danger" action={conflict ? { label: t.refresh, onClick: () => { void refresh() } } : undefined}>{error}</Notice>}
    <section className="le-task-note" aria-label={t.note}>
      {noteDraft ? <form className="le-task-edit" onSubmit={event => {
        event.preventDefault()
        void run(() => tasksNoteUpdate({ path: { series_id: id }, body: {
          expected_version: noteDraft.version, description: noteDraft.text,
        } }), () => setNoteDraft(undefined))
      }}>
        {series.description !== noteDraft.original && <div>
          <h2 className="heading">{t.savedNote}</h2>
          <p>{series.description || t.noNote}</p>
        </div>}
        <TextField label={t.note} multiline value={noteDraft.text} maxLength={10000} autoFocus readOnly={busy}
          onChange={event => setNoteDraft({ ...noteDraft, text: event.target.value })} />
        <div className="le-tasks-controls">
          <Button variant="secondary" type="submit" disabled={blocked}>{t.saveNote}</Button>
          <Button variant="ghost" disabled={busy} onClick={() => setNoteDraft(undefined)}>{t.cancel}</Button>
        </div>
      </form> : <>
        <h2 className="heading">{t.note}</h2>
        {series.description && <p>{series.description}</p>}
        <div className="le-tasks-controls">
          <Button variant="secondary" disabled={blocked} onClick={() => setNoteDraft({
            text: series.description, version: series.version, original: series.description,
          })}>{series.description ? t.editNote : t.addNote}</Button>
        </div>
      </>}
    </section>
    <section className="le-task-next" aria-labelledby={nextHeading}><h2 className="heading" id={nextHeading}>{t.nextDue}</h2>
      {next ? <><p>{formatTaskDue(next.due_local, locale)}</p><div className="le-tasks-controls"><Button variant="primary" disabled={blocked} onClick={() => transition(next, 'complete')}>{t.complete}</Button><Button variant="secondary" disabled={blocked} onClick={() => transition(next, 'skip')}>{t.skip}</Button>{!series.archived && <Button variant="secondary" disabled={blocked} onClick={() => edit(next)}>{t.edit}</Button>}</div></>
        : nextQuery.isPending ? <p role="status">{t.loading}</p>
        : nextQuery.isError ? <Notice tone="danger" action={{ label: t.retry, onClick: () => { void nextQuery.refetch() } }}>{t.error}</Notice>
        // Without an open due date, say which dates were checked, and claim nothing while they are still being added.
        : nextQuery.data.series.complete ? <p>{t.noNextDue(nextRange)}</p> : <p role="status">{t.incomplete} {nextRange}</p>}</section>
    {editing && <form className="le-task-edit" onSubmit={event => { event.preventDefault(); void run(() => tasksUpdate({ path: { series_id: id }, body: { expected_version: series.version, occurrence_id: editing.id, expected_occurrence_version: editing.version, scope, start, ...(scope === 'this_and_following' ? { timezone: series.schedule?.timezone ?? 'UTC' } : {}) } }), () => setEditing(undefined)) }}><h2 className="heading">{t.edit}</h2><TaskSelect label={t.scope} value={scope} onChange={value => setScope(value as typeof scope)} options={[{ value: 'occurrence', label: t.onlyThis }, { value: 'this_and_following', label: t.following }]} /><TextField label={t.date} type={editing.due_local.includes('T') ? 'datetime-local' : 'date'} value={start} onChange={event => setStart(event.target.value)} required /><div className="le-tasks-controls"><Button variant="primary" type="submit" disabled={blocked}>{t.saveEdit}</Button><Button variant="ghost" onClick={() => setEditing(undefined)}>{t.cancel}</Button></div></form>}
    <section aria-labelledby={historyHeading}><h2 className="heading" id={historyHeading}>{t.detail}</h2>
      <ul className="le-task-history">{occurrences.map(item => <li key={item.id}><span>{formatTaskDue(item.due_local, locale)}</span><span className="le-task-state">{statusLabel(item)}</span>
        {item.status === 'open' && item.id !== next?.id && <Menu placement="down-end" label={t.occurrenceActions(formatTaskDue(item.due_local, locale))} trigger={props => <IconButton {...props} icon="more-horizontal" label={t.occurrenceActions(formatTaskDue(item.due_local, locale))} disabled={blocked} />}
          items={[{ label: t.complete, icon: 'check', onSelect: () => transition(item, 'complete') }, { label: t.skip, onSelect: () => transition(item, 'skip') }, ...(series.archived ? [] : [{ label: t.edit, onSelect: () => edit(item) }])]} />}
        {(item.status === 'completed' || item.status === 'skipped') && <Button variant="ghost" disabled={blocked} onClick={() => transition(item, 'reopen')}>{t.reopen}</Button>}</li>)}</ul>
      {query.hasNextPage && <Button variant="secondary" onClick={() => { void query.fetchNextPage() }}>{t.more}</Button>}
      <div className="le-tasks-controls"><Button variant="ghost" onClick={() => setPeriod(value => value - 1)}>{t.previousPeriod}</Button><Button variant="ghost" onClick={() => setPeriod(value => value + 1)}>{t.nextPeriod}</Button><span className="le-task-state">{t.duePeriod(from, to)}</span></div></section>
    {deleting && <DeleteDialog busy={busy} close={() => setDeleting(false)} remove={() => { void run(() => tasksDelete({ path: { series_id: id }, body: { expected_version: series.version, confirm_history_loss: true } }), () => { void navigate({ to: '/tasks', search: true }) }) }} />}
  </main>
}
function DeleteDialog({ busy, close, remove }: { busy: boolean; close: () => void; remove: () => void }) {
  const { texts } = useI18n()
  const t = texts.tasks
  const ref = useFocusTrap(true, () => { if (!busy) close() }), title = useId()
  return createPortal(<div className="le-scrim" onMouseDown={event => { if (!busy && event.target === event.currentTarget) close() }}><div className="le-dialog" role="dialog" aria-modal="true" aria-labelledby={title} ref={ref} tabIndex={-1}><h2 id={title} className="heading">{t.delete}</h2><p>{t.deleteWarning}</p><div className="le-dialog-actions"><Button variant="secondary" disabled={busy} onClick={close}>{t.cancel}</Button><Button variant="danger" disabled={busy} onClick={remove}>{t.delete}</Button></div></div></div>, document.body)
}
