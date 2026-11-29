// i18n-exempt: route paths, query keys and API status values.
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { Link } from '@tanstack/react-router'
import { useRef, useState } from 'react'
import { googleTasksExportCheck, googleTasksExportCreate, googleTasksExportPreview } from '../api/generated/sdk.gen'
import type { Candidate, ExportOut } from '../api/generated/types.gen'
import { unwrap } from '../api/unwrap'
import { Button, ConfirmCard, Notice } from '../ds'
import { useI18n } from '../i18n/I18n'
import { formatTaskDue } from './format'
import { googleTasksError, googleTasksQuery } from './googleTasksApi'

interface Binding { binding_id: string; revision: number }

export function GoogleTaskExport({ binding, close }: { binding: Binding; close: () => void }) {
  const { texts, locale } = useI18n()
  const t = texts.googleTasks
  const client = useQueryClient()
  const query = useQuery({
    queryKey: ['google-tasks', 'export', binding.binding_id, binding.revision],
    queryFn: ({ signal }) => unwrap(googleTasksExportPreview({ body: binding, signal, throwOnError: true })),
    retry: false,
    refetchOnWindowFocus: false,
  })
  const preview = query.data
  // Track explicit choices, so a refetch cannot select a newly overdue task.
  const [choices, setChoices] = useState<Record<string, boolean>>({})
  const [outcomes, setOutcomes] = useState<Record<string, ExportOut>>({})
  const [issues, setIssues] = useState<'reconnect' | 'stale' | 'error'>()
  const [busy, setBusy] = useState(false)
  const running = useRef(false)
  const intents = useRef(new Map<string, string>())

  async function run(action: () => Promise<void>) {
    if (running.current) return
    running.current = true
    setBusy(true)
    setIssues(undefined)
    try { await action() }
    catch (error) {
      setIssues(googleTasksError(error))
      void client.invalidateQueries({ queryKey: googleTasksQuery().queryKey })
    } finally {
      running.current = false
      setBusy(false)
    }
  }

  function saveOutcome(outcome: ExportOut) {
    setOutcomes(current => ({ ...current, [outcome.write_id]: outcome }))
  }

  function check(item: ExportOut) {
    void run(async () => saveOutcome(await unwrap(googleTasksExportCheck({
      body: { ...binding, write_id: item.write_id }, throwOnError: true,
    }))))
  }

  const ready = (item: Candidate) => !item.timed && !item.export && !Object.values(outcomes).some(
    result => result.write_id === intents.current.get(item.occurrence_id),
  )
  const eligible = preview?.items.filter(ready) ?? []
  const deselected = new Set(eligible.filter(item => !(choices[item.occurrence_id] ?? !item.overdue)).map(item => item.occurrence_id))

  function confirm(ids: string[]) {
    if (!preview) return
    const selected = eligible.filter(item => ids.includes(item.occurrence_id))
    void run(async () => {
      for (const item of selected) {
        const write_id = intents.current.get(item.occurrence_id) ?? crypto.randomUUID()
        intents.current.set(item.occurrence_id, write_id)
        const outcome = await unwrap(googleTasksExportCreate({
          body: {
            binding_id: preview.binding_id, revision: preview.revision, write_id,
            occurrence_id: item.occurrence_id, occurrence_version: item.occurrence_version,
            series_version: item.series_version,
          },
          throwOnError: true,
        }))
        intents.current.set(item.occurrence_id, outcome.write_id)
        saveOutcome(outcome)
      }
    })
  }

  const results = new Map([
    ...(preview?.items.flatMap(item => item.export ? [[item.export.write_id, item.export] as const] : []) ?? []),
    ...(preview?.unresolved.map(item => [item.write_id, item] as const) ?? []),
    ...Object.entries(outcomes),
  ])
  const error = issues ?? (query.isError ? googleTasksError(query.error) : undefined)

  return <section aria-label={t.exportTitle}>
    {query.isPending && <p role="status">{texts.tasks.loading}</p>}
    {error === 'reconnect' && <Notice tone="info">{t.reconnect} <Link to="/settings/tasks">{t.settingsLink}</Link></Notice>}
    {error === 'stale' && <Notice tone="info">{t.stale}</Notice>}
    {error === 'error' && <Notice tone="danger" action={{ label: texts.tasks.retry, onClick: () => { void query.refetch(); setIssues(undefined) } }}>{t.error}</Notice>}
    {preview && !preview.complete && <Notice tone="info" action={{ label: t.refreshPreview, onClick: () => { void query.refetch() } }}>{t.previewIncomplete}</Notice>}
    {preview && <ConfirmCard title={t.exportTitle} reason={t.exportDestination(preview.destination)}
      items={eligible.map(item => ({
        id: item.occurrence_id, title: item.title,
        subtitle: `${formatTaskDue(item.due_local, locale)}${item.overdue ? ` · ${texts.tasks.overdue}` : ''}`,
      }))}
      deselected={deselected}
      onDeselectedChange={excluded => setChoices(Object.fromEntries(eligible.map(item => [item.occurrence_id, !excluded.has(item.occurrence_id)])))}
      confirmLabel={t.exportButton}
      onConfirm={confirm} onCancel={close} busy={busy}
      confirmDisabled={query.isFetching || error === 'stale' || error === 'reconnect'}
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
        {item.title} · {formatTaskDue(item.due, locale)} · {t.exportStatus[item.status]}
        {item.matching_candidates !== null && item.matching_candidates !== undefined && <p>{t.unverifiedMatch}</p>}
        {(item.status === 'running' || item.status === 'unknown') &&
          <Button variant="secondary" disabled={busy} onClick={() => check(item)}>{t.checkExport}</Button>}
      </li>)}
    </ul>}
  </section>
}
