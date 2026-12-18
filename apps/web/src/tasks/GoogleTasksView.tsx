// i18n-exempt: route path, request keys and CSS classes.
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { Link } from '@tanstack/react-router'
import { useCallback, useEffect, useRef, useState } from 'react'
import { googleTasksRefresh, googleTasksWrite, googleTasksWriteCheck } from '../api/generated/sdk.gen'
import type { ConnectionOut, PendingTaskWrite, RemoteTask, SnapshotOut, TaskWriteOut, TaskWriteRequest } from '../api/generated/types.gen'
import { errorCode, unwrap } from '../api/unwrap'
import { Button, IconButton, Notice, Tag } from '../ds'
import { useI18n } from '../i18n/I18n'
import { formatTaskDue } from './format'
import { GoogleTaskDialog, type GoogleTaskDialogState } from './GoogleTaskDialog'
import { googleSnapshotQuery, googleTasksError, googleTasksQuery } from './googleTasksApi'

export function GoogleTasksView({ current }: { current: ConnectionOut }) {
  const { texts, locale } = useI18n()
  const t = texts.googleTasks
  const client = useQueryClient()
  const [status, setStatus] = useState<ReturnType<typeof googleTasksError>>()
  const [busy, setBusy] = useState(false)
  const [dialog, setDialog] = useState<GoogleTaskDialogState>()
  const [result, setResult] = useState<TaskWriteOut>()
  const [uncertain, setUncertain] = useState<PendingTaskWrite[]>([])
  const feedback = useRef<HTMLDivElement>(null)
  const loading = useRef(false)
  const { binding_id, revision, needs_reconnect } = current
  const saved = useQuery({ ...googleSnapshotQuery(binding_id, revision), enabled: Boolean(binding_id) })
  const cached = saved.data?.binding_id === binding_id && saved.data?.revision === revision ? saved.data : undefined
  const refresh = useCallback(async () => {
    if (!binding_id || needs_reconnect || loading.current) return
    loading.current = true
    setBusy(true)
    setStatus(undefined)
    try {
      const next = await unwrap(googleTasksRefresh({ body: { binding_id, revision }, throwOnError: true }))
      if (next.binding_id === binding_id && next.revision === revision) {
        const key = googleSnapshotQuery(binding_id, revision).queryKey
        await client.cancelQueries({ queryKey: key })
        client.setQueryData<SnapshotOut>(key, next)
        setResult(undefined)
      }
    } catch (error) {
      setStatus(googleTasksError(error))
      void client.invalidateQueries({ queryKey: googleTasksQuery().queryKey })
    } finally {
      loading.current = false
      setBusy(false)
    }
  }, [binding_id, client, needs_reconnect, revision])
  const hasSelection = current.import_list_ids.length > 0
  useEffect(() => { if (hasSelection) void refresh() }, [hasSelection, refresh])
  const reconnect = needs_reconnect || status === 'reconnect'
  const loadingSnapshot = busy || saved.isPending
  const loadFailed = status === 'error' || saved.isError
  const pending = [...(cached?.pending ?? [])]
  for (const local of uncertain) {
    if (!pending.some(item => item.write_id === local.write_id)) pending.push(local)
  }

  async function run(intent: PendingTaskWrite, request?: TaskWriteRequest) {
    if (!binding_id || reconnect || loading.current) return
    loading.current = true
    setBusy(true)
    setStatus(undefined)
    setResult(undefined)
    let unresolved = false
    let needsAttention = false
    try {
      const outcome = request
        ? await unwrap(googleTasksWrite({ body: request, throwOnError: true }))
        : await unwrap(googleTasksWriteCheck({ body: { binding_id, revision, write_id: intent.write_id }, throwOnError: true }))
      setResult(outcome)
      unresolved = outcome.status === 'unknown' || outcome.status === 'running'
      needsAttention = outcome.status !== 'done'
    } catch (error) {
      const problem = googleTasksError(error)
      needsAttention = true
      if (errorCode(error) === 'google_tasks_invalid') {
        setResult({ status: 'failed', current: null, write_id: intent.write_id })
      } else {
        unresolved = problem !== 'stale'
        if (problem !== 'error') setStatus(problem)
      }
    } finally {
      // Keep the ID even when the response and the subsequent snapshot are both lost.
      setUncertain(previous => {
        const rest = previous.filter(item => item.write_id !== intent.write_id)
        return unresolved ? [...rest, intent] : rest
      })
      await Promise.all([
        client.invalidateQueries({ queryKey: googleSnapshotQuery(binding_id, revision).queryKey }),
        client.invalidateQueries({ queryKey: googleTasksQuery().queryKey }),
      ])
      setDialog(undefined)
      loading.current = false
      setBusy(false)
      if (needsAttention) requestAnimationFrame(() => feedback.current?.scrollIntoView?.({ block: 'nearest' }))
    }
  }

  function write(listId: string, task: RemoteTask, change: TaskWriteRequest['change']) {
    if (!binding_id || !task.etag || loading.current) return
    const intent = { list_id: listId, task_id: task.id, write_id: crypto.randomUUID() }
    void run(intent, { ...intent, binding_id, revision, expected_etag: task.etag, change })
  }

  const details = (task: RemoteTask) => <div className="le-task-main">
    <strong>{task.title || t.untitled}</strong>
    {task.notes && <span className="le-task-state">{task.notes}</span>}
    <div className="le-task-tags">
      <Tag>{task.due ? formatTaskDue(task.due, locale) : t.undated}</Tag>
      <Tag>{task.completed ? texts.tasks.completed : texts.tasks.open}</Tag>
    </div>
  </div>
  const item = (listId: string, task: RemoteTask) => {
    const title = task.title || t.untitled
    const disabled = busy || reconnect || saved.isError || !task.etag || status === 'stale' || result?.status === 'conflict'
      || pending.some(entry => entry.list_id === listId && entry.task_id === task.id)
    return <li className="le-task-row" key={task.id}>
      {details(task)}
      <div className="le-tasks-controls">
        {!task.etag && <span className="le-task-state">{t.missingVersion}</span>}
        {task.completed
          ? <Button variant="ghost" disabled={disabled} onClick={() => write(listId, task, { action: 'reopen' })}>{texts.tasks.reopen}</Button>
          : <IconButton className="le-task-done" size="lg" icon="check" label={texts.tasks.completeTask(title)} disabled={disabled} onClick={() => write(listId, task, { action: 'complete' })} />}
        <IconButton icon="pencil" label={t.editTask(title)} disabled={disabled} onClick={() => setDialog({ listId, task, deleting: false })} />
        <IconButton icon="trash-2" tone="danger" label={t.removeTask(title)} disabled={disabled} onClick={() => setDialog({ listId, task, deleting: true })} />
      </div>
    </li>
  }

  return <section className="le-task-edit le-google-task" aria-label={t.title}>
    <p>{t.writeRisk}</p>
    {reconnect ? <Notice tone="info">{t.reconnect} <Link to="/settings/tasks">{t.settingsLink}</Link></Notice>
      : <Button variant="secondary" onClick={() => { void refresh() }} disabled={busy || !hasSelection}>{t.refresh}</Button>}
    {loadingSnapshot && <p role="status">{texts.tasks.loading}</p>}
    <div className="le-task-edit" ref={feedback}>
      {loadFailed && !reconnect && <Notice tone="danger">{cached?.refreshed_at || cached?.snapshot.length ? t.snapshotError : t.error}</Notice>}
      {status === 'stale' && <Notice tone="info">{t.stale}</Notice>}
      {result?.status === 'conflict' && <Notice tone="info" action={{ label: texts.tasks.refresh, onClick: () => { void refresh() } }}>
        {result.current ? <>{t.changed}{details(result.current)}</> : t.unavailable}
      </Notice>}
      {result?.status === 'failed' && <Notice tone="danger">{t.writeFailed}</Notice>}
      {result?.status === 'done' && <Notice tone="success">{t.writeDone}</Notice>}
      {pending.map(entry => {
        const list = cached?.snapshot.find(list => list.id === entry.list_id)
        const task = list?.tasks.find(task => task.id === entry.task_id)
        return <Notice tone="info" key={entry.write_id}>
          <strong>{task?.title || list?.title || t.title}</strong> {t.unknown}
          <Button variant="secondary" disabled={busy || reconnect} onClick={() => { void run(entry) }}>{t.check}</Button>
        </Notice>
      })}
    </div>
    {!loadingSnapshot && !reconnect && !loadFailed && !cached?.snapshot.length && !status && <p>{t.noImported}</p>}
    {cached?.snapshot.map(list => {
      const dated = list.tasks.filter(task => task.due)
      const undated = list.tasks.filter(task => !task.due)
      return <section key={list.id}>
        <h2 className="heading">{list.title}</h2>
        {dated.length > 0 && <ul className="le-task-list">{dated.map(task => item(list.id, task))}</ul>}
        {undated.length > 0 && <><h3>{t.undated}</h3><ul className="le-task-list">{undated.map(task => item(list.id, task))}</ul></>}
        {list.tasks.length === 0 && <p>{t.noImported}</p>}
      </section>
    })}
    {dialog && <GoogleTaskDialog task={dialog.task} deleting={dialog.deleting} busy={busy}
      close={() => setDialog(undefined)} save={change => write(dialog.listId, dialog.task, change)} />}
  </section>
}
