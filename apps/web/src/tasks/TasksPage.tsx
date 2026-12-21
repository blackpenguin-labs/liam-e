// i18n-exempt: route paths, CSS classes and API values.
import { useInfiniteQuery, useQuery, useQueryClient } from '@tanstack/react-query'
import { Link, useNavigate, useSearch } from '@tanstack/react-router'
import { useEffect, useRef, useState } from 'react'
import { tasksCreate, tasksOccurrenceComplete } from '../api/generated/sdk.gen'
import type { ApiRoutersApiV1TasksSchemasOccurrenceOut as Occurrence, SeriesOut, TaskCreate } from '../api/generated/types.gen'
import { accountsQuery, taskListQuery, taskOccurrencesQuery } from '../api/queries'
import { unwrap } from '../api/unwrap'
import { Button, Notice } from '../ds'
import { useI18n } from '../i18n/I18n'
import { useBreakpoint } from '../shell/useBreakpoint'
import { GoogleTaskExport } from './GoogleTaskExport'
import { GoogleTasksView } from './GoogleTasksView'
import { googleTasksQuery } from './googleTasksApi'
import { TaskForm } from './TaskForm'
import { TaskSelect } from './TaskSelect'
import { localToday, taskWindow, weekEnd } from './window'
import { reconcileTask } from './reconcile'
import { formatTaskDue } from './format'
import { firstPerSeries, TaskRow } from './TaskRow'
import type { TaskSearch } from './filters'
import './tasks.css'

export function TasksPage() {
  const { texts, locale } = useI18n()
  const t = texts.tasks
  // On phones the header already names the page (DESIGN.md §7.7); the heading stays for screen readers.
  const titleClass = useBreakpoint() === 'mobile' ? 'le-sr' : 'title'
  const [exportBinding, setExportBinding] = useState<{ binding_id: string; revision: number }>()
  const [creating, setCreating] = useState(false), [busy, setBusy] = useState(false), [error, setError] = useState<string>()
  const search = useSearch({ strict: false }) as TaskSearch
  const navigate = useNavigate()
  const status = search.status ?? 'open'
  const source = search.source === 'account' ? search.source_account_id! : search.source ?? 'all'
  const changeSearch = (change: Partial<TaskSearch>) => { void navigate({ to: '/tasks', search: previous => ({ ...previous, ...change }), replace: true }) }
  const [retryReconcile, setRetryReconcile] = useState(0)
  const [completing, setCompleting] = useState<string>(), [conflict, setConflict] = useState(false), [actionError, setActionError] = useState<string>()
  const [period, setPeriod] = useState(0), [base] = useState(() => new Date())
  const window = taskWindow(base, period)
  const client = useQueryClient(), accounts = useQuery(accountsQuery())
  const google = useQuery(googleTasksQuery())
  const googleSource = search.source === 'google'
  const showGoogle = googleSource && google.data?.binding_id && google.data.import_list_ids.length > 0
  const sourceFilter = source === 'all' ? { source: 'all' as const } : source === 'unlinked' ? { source: 'unlinked' as const } : { source: 'account' as const, source_account_id: source }
  const series = useInfiniteQuery({ ...taskListQuery({ ...window, ...sourceFilter, status: status === 'archived' ? 'archived' : undefined, limit: 100 }), enabled: !googleSource })
  const occurrences = useInfiniteQuery({ ...taskOccurrencesQuery({ ...window, status: status === 'completed' ? 'completed' : 'open', limit: 100 }), enabled: !googleSource })
  const skipped = useInfiniteQuery({ ...taskOccurrencesQuery({ ...window, status: 'skipped', limit: 100 }), enabled: !googleSource && status === 'completed' })
  const skippedActive = status === 'completed'
  const loading = series.isPending || occurrences.isPending || (skippedActive && skipped.isPending)
  const failed = series.isError || occurrences.isError || (skippedActive && skipped.isError)
  const hasMore = series.hasNextPage || occurrences.hasNextPage || (skippedActive && skipped.hasNextPage)
  const seen = useRef(new Set<string>())
  const [reconciling, setReconciling] = useState(false), [reconcileError, setReconcileError] = useState(false)
  const rows = series.data?.pages.flatMap(p => p.items) ?? []
  // A finished run does not prove the window is complete; the stored progress decides. Archived
  // series are never reconciled, so they cannot keep a notice that something is being added.
  const incomplete = rows.some(row => !row.archived && !row.complete)
  const entries = [...(occurrences.data?.pages.flatMap(p => p.items) ?? []), ...(skippedActive ? skipped.data?.pages.flatMap(p => p.items) ?? [] : [])]
    .sort((a, b) => a.due_local.localeCompare(b.due_local) || a.id.localeCompare(b.id))
  useEffect(() => {
    if (googleSource) return
    const selected = (series.data?.pages.flatMap(page => page.items) ?? []).filter(row => !row.archived && !seen.current.has(row.id)).slice(0, 20).map(row => row.id)
    if (!selected.length) return
    const controller = new AbortController()
    const finished = new Set<string>()
    selected.forEach(id => seen.current.add(id))
    setReconciling(true)
    void (async () => {
      let changed = false
      try {
        for (const id of selected) {
          if (controller.signal.aborted) break
          await reconcileTask(id, { signal: controller.signal })
          if (controller.signal.aborted) break
          finished.add(id); changed = true
        }
      } catch { if (!controller.signal.aborted) setReconcileError(true) }
      finally {
        if (!controller.signal.aborted) { setReconciling(false); if (changed) void client.invalidateQueries({ queryKey: ['tasks'] }) }
      }
    })()
    return () => {
      controller.abort()
      // Cleanup owns its reservations and runs before a replacement effect starts.
      selected.filter(id => !finished.has(id)).forEach(id => seen.current.delete(id))
      setReconciling(false)
    }
  }, [series.data, client, retryReconcile, googleSource])
  const save = async (body: TaskCreate) => {
    if (busy) return
    setBusy(true); setError(undefined)
    try { await unwrap(tasksCreate({ body, throwOnError: true })); await client.invalidateQueries({ queryKey: ['tasks'] }); setCreating(false) }
    catch { setError(t.saveError) } finally { setBusy(false) }
  }

  const sourceControl = <TaskSelect label={t.source} value={source} fallback={t.savedAccount}
    onChange={value => changeSearch(value === 'all' ? { source: undefined, source_account_id: undefined }
      : value === 'unlinked' || value === 'google' ? { source: value, source_account_id: undefined }
        : { source: 'account', source_account_id: value })}
    options={[{ value: 'all', label: t.allSources }, { value: 'unlinked', label: t.unlinked },
      ...(google.data?.binding_id && google.data.import_list_ids.length ? [{ value: 'google', label: texts.googleTasks.title }] : []),
      ...(accounts.data?.map(account => ({ value: account.id, label: account.email_address })) ?? [])]} />
  if (googleSource) return <main className="le-tasks">
    <h1 className={titleClass}>{t.title}</h1>
    <div className="le-tasks-filters">{sourceControl}</div>
    {showGoogle && google.data ? <GoogleTasksView key={`${google.data.binding_id}:${google.data.revision}`} current={google.data} />
      : google.isPending ? <p role="status">{t.loading}</p>
        : google.isError ? <Notice tone="danger" action={{ label: t.retry, onClick: () => { void google.refetch() } }}>{texts.googleTasks.error}</Notice>
          : <Notice tone="info">{texts.googleTasks.noImported} <Link to="/settings/tasks">{texts.googleTasks.settingsLink}</Link></Notice>}
  </main>
  if (exportBinding) return <main className="le-tasks">
    <h1 className={titleClass}>{t.title}</h1>
    <GoogleTaskExport binding={exportBinding}
      stale={google.data?.binding_id !== exportBinding.binding_id || google.data.revision !== exportBinding.revision}
      close={() => setExportBinding(undefined)} />
  </main>
  if (creating) return <main className="le-tasks"><div className="le-tasks-controls"><Button variant="ghost" onClick={() => setCreating(false)}>{t.back}</Button></div><TaskForm save={body => { void save(body) }} busy={busy} error={error} /></main>
  const from = formatTaskDue(window.due_from, locale), to = formatTaskDue(window.due_to, locale)
  const visible = rows.filter(row => status !== 'archived' || row.archived)
  const seriesById = new Map(visible.map(row => [row.id, row]))
  const joined = entries.flatMap(item => { const row = seriesById.get(item.series_id); return row ? [{ row, item }] : [] })
  const groups = [t.overdue, t.today, t.thisWeek, t.later] as const
  const group = (day: string, zone: string | null) => { const today = localToday(zone); return day < today ? t.overdue : day === today ? t.today : day <= weekEnd(today) ? t.thisWeek : t.later }
  const shown = status === 'open' ? firstPerSeries(joined) : joined.map(entry => ({ ...entry, further: 0 }))
  const complete = async (item: Occurrence) => {
    if (completing || conflict) return
    setCompleting(item.id); setActionError(undefined)
    try {
      const response = await tasksOccurrenceComplete({ path: { occurrence_id: item.id }, body: { version: item.version } })
      if (!response.response?.ok) { if (response.response?.status === 409) { setConflict(true); setActionError(t.conflict) } else setActionError(t.saveError); return }
      await client.invalidateQueries({ queryKey: ['tasks'] })
    } catch { setActionError(t.saveError) } finally { setCompleting(undefined) }
  }
  const reload = () => { void Promise.all([series.refetch(), occurrences.refetch()]).then(results => { if (results.every(result => !result.isError)) { setConflict(false); setActionError(undefined) } }) }
  const row = (entry: { row: SeriesOut; item?: Occurrence; further: number }) => <TaskRow key={entry.item?.id ?? entry.row.id} {...entry} listed={status}
    onComplete={status === 'open' && entry.item ? () => { void complete(entry.item!) } : undefined} disabled={!!completing || conflict} />
  return <main className="le-tasks"><h1 className={titleClass}>{t.title}</h1><div className="le-tasks-controls"><Button variant="primary" onClick={() => { setError(undefined); setCreating(true) }}>{t.create}</Button>{google.data?.binding_id && google.data.export_list_id && <Button variant="secondary" onClick={() => {
    if (google.data?.binding_id) setExportBinding({ binding_id: google.data.binding_id, revision: google.data.revision })
  }}>{texts.googleTasks.previewExport}</Button>}</div>
    <div className="le-tasks-filters"><div className="le-segmented" role="group" aria-label={t.status}>{(['open', 'completed', 'archived'] as const).map(value => <Button key={value} variant="ghost" aria-pressed={status === value} onClick={() => changeSearch({ status: value === 'open' ? undefined : value })}>{value === 'open' ? t.open : value === 'completed' ? t.completed : t.archived}</Button>)}</div>
      {sourceControl}</div>
    {loading && <><p role="status">{t.loading}</p>{[0, 1, 2].map(i => <div key={i} className="le-prompt-placeholder" aria-hidden="true" />)}</>}
    {failed && <Notice tone="danger" action={{ label: t.retry, onClick: () => { void series.refetch(); void occurrences.refetch(); if (skippedActive) void skipped.refetch() } }}>{t.error}</Notice>}
    {actionError && <Notice tone="danger" action={conflict ? { label: t.refresh, onClick: reload } : undefined}>{actionError}</Notice>}
    {(reconciling || incomplete) && <p role="status">{t.incomplete} {formatTaskDue(window.due_from, locale)} – {formatTaskDue(window.due_to, locale)}</p>}
    {reconcileError && <Notice tone="danger" action={{ label: t.retry, onClick: () => { seen.current.clear(); setReconcileError(false); setRetryReconcile(value => value + 1) } }}>{t.error}</Notice>}
    {!loading && !failed && status !== 'archived' && !joined.length && !hasMore && !reconciling && !incomplete && <p>{status === 'completed' ? t.emptyCompleted(from, to) : t.empty(from, to)}</p>}
    {status === 'archived' ? <ul className="le-task-list">{visible.map(entry => row({ row: entry, further: 0 }))}</ul>
      : status === 'completed' ? shown.length > 0 && <ul className="le-task-list">{shown.map(row)}</ul>
        : groups.map(label => { const items = shown.filter(({ row, item }) => group(item.due_local.slice(0, 10), row.schedule?.timezone ?? null) === label); return items.length ? <section key={label}><h2 className="heading">{label}</h2><ul className="le-task-list">{items.map(row)}</ul></section> : null })}
    {hasMore && <Button variant="secondary" onClick={() => { if (series.hasNextPage) void series.fetchNextPage(); if (occurrences.hasNextPage) void occurrences.fetchNextPage(); if (skippedActive && skipped.hasNextPage) void skipped.fetchNextPage() }}>{t.more}</Button>}
    <div className="le-tasks-controls"><Button variant="ghost" onClick={() => setPeriod(value => value - 1)}>{t.previousPeriod}</Button><Button variant="ghost" onClick={() => setPeriod(value => value + 1)}>{t.nextPeriod}</Button><span className="le-task-state">{t.duePeriod(from, to)}</span></div>
  </main>
}
