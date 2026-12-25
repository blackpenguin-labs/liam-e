// i18n-exempt: protocol literals and CSS classes.
import { useQuery } from '@tanstack/react-query'
import type { RoutineCommand, RoutineSnapshot } from '../api/generated/types.gen'
import { accountsQuery, calendarSourcesQuery } from '../api/queries'
import { Button, Notice } from '../ds'
import { useI18n } from '../i18n/I18n'
import { routinePreviewQuery } from '../settings/routineQueries'
import { plannedTime, scheduleSummary, startText } from '../settings/routineText'
import './rule-proposal.css'

type Props = {
  routine: RoutineCommand
  reason: string
  busy: boolean
  error?: string
  stale: boolean
  confirm: () => void
  cancel: () => void
}

type Values = RoutineCommand | RoutineSnapshot

/**
 * The card for a routine the chat proposes (#305): schedule, start, time zone, accounts and the
 * stored prompt, so the owner sees exactly what will exist. Every card says them in full from its
 * own values, whether it creates, changes, pauses, resumes or deletes; the next runs from the
 * server are an addition that may be missing. Nothing exists before the click, and no standing
 * approval is offered for it.
 */
export function RoutineProposal({ routine, reason, busy, error, stale, confirm, cancel }: Props) {
  const { texts, locale } = useI18n()
  const t = texts.routines.card
  const action = routine.action ?? 'create'
  const before = action === 'update' ? routine.previous ?? undefined : undefined
  const versions: Values[] = before ? [before, routine] : [routine]
  const needsAccounts = versions.some(value => value.account_ids?.length)
  const needsCalendars = versions.some(value => value.calendar_source_ids?.length)
  const accounts = useQuery({ ...accountsQuery(), enabled: needsAccounts })
  const calendars = useQuery({ ...calendarSourcesQuery(), enabled: needsCalendars })
  const loading = (needsAccounts && accounts.isPending) || (needsCalendars && calendars.isPending)
  const loadError = (needsAccounts && accounts.isError) || (needsCalendars && calendars.isError)
  const missingAccount = !loading && !loadError && versions.some(value => value.account_ids?.some(id => !accounts.data?.some(row => row.id === id)))
  const unavailable = loading || loadError || missingAccount || stale
  const upcoming = useQuery({ ...routinePreviewQuery({ start_local: routine.start_local, timezone: routine.timezone, rrule: routine.rrule }, 3),
    enabled: action === 'create' || action === 'update' || action === 'resume' })
  const details = (value: Values, heading?: string, showNext = false) => {
    const names = (ids: string[], lookup: (id: string) => string | undefined) => ids.map(id => lookup(id) ?? id).join(', ')
    return <section>
      {heading && <h4>{heading}</h4>}
      <strong>{value.name}</strong>
      <p>{t.state}: {value.is_active === false ? t.paused : t.active}</p>
      {/* The complete schedule comes from the card itself, never from the preview below. */}
      <p>{t.schedule}: {scheduleSummary(texts, locale, value.start_local, value.rrule)}</p>
      <p>{t.start}: {startText(value.start_local, locale)}</p>
      <p>{t.timezone}: {value.timezone}</p>
      {showNext && upcoming.data && upcoming.data.times.length > 0 && <p>{t.nextRuns}: {upcoming.data.times.map(time => plannedTime(time, value.timezone, locale)).join(' · ')}</p>}
      {showNext && upcoming.isError && <p className="le-hint">{t.nextRunsUnavailable}</p>}
      <p>{t.accounts}: {value.account_ids ? names(value.account_ids, id => { const row = accounts.data?.find(item => item.id === id); return row ? row.display_name || row.email_address : undefined }) : t.allAccounts}</p>
      <p>{t.calendars}: {value.calendar_source_ids ? names(value.calendar_source_ids, id => calendars.data?.find(item => item.id === id)?.name) : t.allCalendars}</p>
      {value.task_source !== undefined && value.task_source !== 'none' && <p>{t.tasks}: {texts.routines.taskSources[value.task_source]}</p>}
      <p>{t.skill}: {('skill_name' in value && value.skill_name) || (value.skill_id ? value.skill_id : t.noSkill)}</p>
      <p className="le-routine-card-prompt">{t.prompt}: {value.prompt}</p>
    </section>
  }
  return <section className="le-confirm le-rule-proposal le-routine-proposal">
    <div className="le-confirm-head"><h3 className="le-confirm-title">{t.title[action]}</h3><span>{reason}</span></div>
    {loading ? <p role="status">{texts.routines.loading}</p> : <div className="le-rule-values">
      {before && details(before, t.before)}
      {details(routine, action === 'update' ? t.proposed : undefined, true)}
    </div>}
    <p className="le-hint">{t.readOnly} {t.pending}</p>
    {action === 'delete' && <Notice tone="danger">{t.deleteWarning}</Notice>}
    {loadError && <Notice tone="danger">{texts.routines.error}</Notice>}
    {missingAccount && <Notice tone="info">{t.accountGone}</Notice>}
    {stale && <Notice tone="info">{t.stale}</Notice>}
    {error && !stale && <Notice tone="danger">{error}</Notice>}
    <div className="le-confirm-foot">
      <Button variant={action === 'delete' ? 'danger' : 'primary'} disabled={busy || unavailable} onClick={confirm}>{t.confirm[action]}</Button>
      <Button variant="ghost" disabled={busy} onClick={cancel}>{texts.controls.cancel}</Button>
    </div>
  </section>
}
