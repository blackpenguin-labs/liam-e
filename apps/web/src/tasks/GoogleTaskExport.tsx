// i18n-exempt: route paths, query keys and API status values.
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { Link } from '@tanstack/react-router'
import { useRef, useState } from 'react'
import { googleTasksExportCheck, googleTasksExportCreate, googleTasksExportPreview } from '../api/generated/sdk.gen'
import type { Candidate, ExportOut, Preview } from '../api/generated/types.gen'
import { unwrap } from '../api/unwrap'
import { Button, ConfirmCard, Notice } from '../ds'
import { useI18n } from '../i18n/I18n'
import { formatTaskDue } from './format'
import { googleExportQueryKey, googleTasksError, googleTasksQuery } from './googleTasksApi'

interface Binding { binding_id: string; revision: number }

export function GoogleTaskExport({ binding, close, stale }: { binding: Binding; close: () => void; stale: boolean }) {
  const { texts, locale } = useI18n()
  const t = texts.googleTasks
  const client = useQueryClient()
  const queryKey = [...googleExportQueryKey, binding.binding_id, binding.revision]
  const query = useQuery({
    queryKey,
    queryFn: ({ signal }) => unwrap(googleTasksExportPreview({ body: binding, signal, throwOnError: true })),
    retry: false,
    enabled: !stale,
    refetchOnWindowFocus: false,
    refetchOnReconnect: false,
  })
  const preview = query.data
  // Track explicit choices, so a refetch cannot select a newly overdue task.
  const [choices, setChoices] = useState<Record<string, boolean>>({})
  const [issues, setIssues] = useState<ReturnType<typeof googleTasksError>>()
  const [busy, setBusy] = useState(false)
  const running = useRef(false)
  const intents = useRef(new Map<string, { writeId: string; retryOf?: string }>())

  async function run(action: () => Promise<void>) {
    if (running.current) return
    running.current = true
    setBusy(true)
    setIssues(undefined)
    try { await action() }
    catch (error) {
      setIssues(googleTasksError(error))
      void client.invalidateQueries({ queryKey, refetchType: 'none' })
      void client.invalidateQueries({ queryKey: googleTasksQuery().queryKey })
    } finally {
      running.current = false
      setBusy(false)
    }
  }

  async function saveOutcome(outcome: ExportOut, occurrenceId?: string) {
    await client.cancelQueries({ queryKey })
    client.setQueryData<Preview>(queryKey, current => current && ({
      ...current,
      items: current.items.map(candidate =>
        candidate.occurrence_id === occurrenceId || candidate.export?.write_id === outcome.write_id
          ? { ...candidate, export: outcome } : candidate),
      unresolved: current.unresolved.map(item => item.write_id === outcome.write_id ? outcome : item),
    }))
  }

  function check(item: ExportOut) {
    void run(async () => saveOutcome(await unwrap(googleTasksExportCheck({
      body: { ...binding, write_id: item.write_id }, throwOnError: true,
    }))))
  }

  const resultFor = (item: Candidate) => item.export
  const retryable = (result: ExportOut) => result.status === 'failed' || result.status === 'not_applied'
  const eligible = preview?.items.filter(item => {
    const result = resultFor(item)
    return !item.timed && (!result || retryable(result))
  }) ?? []
  const deselected = new Set(eligible.filter(item =>
    !(choices[item.occurrence_id] ?? (!item.overdue && !resultFor(item))),
  ).map(item => item.occurrence_id))

  function confirm(ids: string[]) {
    if (!preview || stale) return
    const selected = eligible.filter(item => ids.includes(item.occurrence_id))
    void run(async () => {
      for (const item of selected) {
        const retryOf = resultFor(item)?.write_id
        const pending = intents.current.get(item.occurrence_id)
        const attempt = pending && pending.retryOf === retryOf ? pending : { writeId: crypto.randomUUID(), retryOf }
        intents.current.set(item.occurrence_id, attempt)
        const outcome = await unwrap(googleTasksExportCreate({
          body: {
            binding_id: preview.binding_id, revision: preview.revision,
            write_id: attempt.writeId, retry_of: attempt.retryOf, destination: preview.destination,
            occurrence_id: item.occurrence_id, occurrence_version: item.occurrence_version,
            series_version: item.series_version,
          },
          throwOnError: true,
        }))
        intents.current.delete(item.occurrence_id)
        await saveOutcome(outcome, item.occurrence_id)
        setChoices(current => ({ ...current, [item.occurrence_id]: false }))
      }
    })
  }

  const results = new Map<string, ExportOut>()
  for (const item of preview?.unresolved ?? []) results.set(item.write_id, item)
  for (const item of preview?.items ?? []) {
    const result = resultFor(item)
    if (result) results.set(result.write_id, result)
  }
  const error = stale ? 'stale' : issues ?? (query.isError ? googleTasksError(query.error) : undefined)
  const reloadPreview = async () => {
    const refreshed = await query.refetch()
    if (refreshed.isSuccess) setIssues(undefined)
  }

  return <section aria-label={t.exportTitle}>
    {query.isPending && !stale && <p role="status">{texts.tasks.loading}</p>}
    {error === 'reconnect' && <Notice tone="info">{t.reconnect} <Link to="/settings/tasks">{t.settingsLink}</Link></Notice>}
    {error === 'stale' && <Notice tone="info">{t.exportStale}</Notice>}
    {error === 'destination' && <Notice tone="info" action={{ label: t.refreshPreview, onClick: () => { void reloadPreview() } }}>{t.destinationChanged}</Notice>}
    {error === 'error' && <Notice tone="danger" action={{ label: texts.tasks.retry, onClick: () => { void reloadPreview() } }}>{t.error}</Notice>}
    {preview && !preview.complete && !stale && <Notice tone="info" action={{ label: t.refreshPreview, onClick: () => { void query.refetch() } }}>{t.previewIncomplete}</Notice>}
    {preview && <ConfirmCard title={t.exportTitle} reason={t.exportDestination(preview.destination)}
      items={eligible.map(item => ({
        id: item.occurrence_id, title: item.title,
        subtitle: `${formatTaskDue(item.due_local, locale)}${item.overdue ? ` · ${texts.tasks.overdue}` : ''}`,
      }))}
      deselected={deselected}
      onDeselectedChange={excluded => setChoices(Object.fromEntries(eligible.map(item => [item.occurrence_id, !excluded.has(item.occurrence_id)])))}
      confirmLabel={t.exportButton}
      onConfirm={confirm} onCancel={close} busy={busy}
      confirmDisabled={query.isFetching || error === 'stale' || error === 'reconnect' || error === 'destination'}
    />}
    {!preview && <Button variant="ghost" onClick={close}>{texts.controls.cancel}</Button>}
    {preview && !eligible.length && !results.size && <p>{t.noExportable}</p>}
    {preview?.items.some(item => item.timed) && <div>
      <h3>{t.skippedTimed}</h3>
      <ul>{preview.items.filter(item => item.timed).map(item =>
        <li key={item.occurrence_id}>{item.title} · {formatTaskDue(item.due_local, locale)}</li>)}</ul>
    </div>}
    {results.size > 0 && <ul aria-live="polite">
      {[...results.values()].map(item => <li key={item.write_id}>
        {item.title} · {formatTaskDue(item.due, locale)} · {item.gone ? t.exportGone : t.exportStatus[item.status]}
        {item.matching_candidates !== null && item.matching_candidates !== undefined && <p>{t.unverifiedMatch}</p>}
        {(item.status === 'running' || item.status === 'unknown') &&
          <Button variant="secondary" disabled={busy || stale} onClick={() => check(item)}>{t.checkExport}</Button>}
      </li>)}
    </ul>}
  </section>
}
