// i18n-exempt: route path, request keys and CSS classes.
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { Link } from '@tanstack/react-router'
import { useCallback, useEffect, useRef, useState } from 'react'
import { googleTasksRefresh } from '../api/generated/sdk.gen'
import type { ConnectionOut, RemoteTask, SnapshotOut } from '../api/generated/types.gen'
import { unwrap } from '../api/unwrap'
import { Button, Notice } from '../ds'
import { useI18n } from '../i18n/I18n'
import { formatTaskDue } from './format'
import { googleSnapshotQuery, googleTasksError, googleTasksQuery } from './googleTasksApi'

export function GoogleTasksView({ current }: { current: ConnectionOut }) {
  const { texts, locale } = useI18n()
  const t = texts.googleTasks
  const client = useQueryClient()
  const [status, setStatus] = useState<ReturnType<typeof googleTasksError>>()
  const [busy, setBusy] = useState(false)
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
  const loadFailed = status === 'error' || (!cached && saved.isError)
  const item = (task: RemoteTask) => <li key={task.id}>{task.title || t.untitled}{task.due && <> · {formatTaskDue(task.due, locale)}</>}{task.completed && <> · {texts.tasks.completed}</>}</li>

  return <section aria-label={t.readOnly}>
    <p>{t.readOnly}</p>
    {reconnect ? <Notice tone="info">{t.reconnect} <Link to="/settings/tasks">{t.settingsLink}</Link></Notice>
      : <Button variant="secondary" onClick={() => { void refresh() }} disabled={busy || !hasSelection}>{t.refresh}</Button>}
    {loadingSnapshot && <p role="status">{texts.tasks.loading}</p>}
    {loadFailed && !reconnect && <Notice tone="danger">{cached?.refreshed_at || cached?.snapshot.length ? t.snapshotError : t.error}</Notice>}
    {status === 'stale' && <Notice tone="info">{t.stale}</Notice>}
    {!loadingSnapshot && !reconnect && !loadFailed && !cached?.snapshot.length && !status && <p>{t.noImported}</p>}
    {cached?.snapshot.map(list => {
      const dated = list.tasks.filter(task => task.due)
      const undated = list.tasks.filter(task => !task.due)
      return <section key={list.id}>
        <h2 className="heading">{list.title}</h2>
        {dated.length > 0 && <ul>{dated.map(item)}</ul>}
        {undated.length > 0 && <><h3>{t.undated}</h3><ul>{undated.map(item)}</ul></>}
        {list.tasks.length === 0 && <p>{t.noImported}</p>}
      </section>
    })}
  </section>
}
