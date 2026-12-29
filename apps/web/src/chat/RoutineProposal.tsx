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

/** A text with a comma is quoted, so a name never reads as two entries of the comma list it stands in. */
const listed = (text: string) => text.includes(',') ? `“${text}”` : text

/**
 * One text per id that no other id on the card shares. Two accounts or calendars of the same name
 * get what tells them apart (`detail`), and the id where that is the same too, so a change from
 * one to the other never reads the same on both sides of the card.
 *
 * A text counts as taken when it equals any form of another id, not only the form of the same
 * level: a name such as "Work (a@example.test)" must not read like the account "Work" with its
 * address. A text with a comma is quoted, which no text without one can equal.
 */
export function distinctLabels(ids: readonly string[], label: (id: string) => string | undefined, detail: (id: string) => string | undefined) {
  const all = [...new Set(ids)]
  const forms = (id: string): string[] => {
    const own = label(id) ?? id
    return [own, `${own} (${detail(id) ?? id})`, `${own} (${id})`, `${own} [${id}]`].map(listed)
  }
  return (id: string): string => {
    const own = forms(id)
    return own.find(text => !all.some(other => other !== id && forms(other).includes(text))) ?? own[3]!
  }
}

/**
 * The card for a routine the chat proposes (#305): schedule, start, time zone, accounts and the
 * stored prompt, so the owner sees exactly what will exist. Every card says them in full from its
 * own values, whether it creates, changes, pauses, resumes or deletes; the next runs from the
 * server are an addition that may be missing. Nothing exists before the click, and no standing
 * approval is offered for it.
 *
 * The three scopes are always said, also where they are empty: no mail account, no calendar, no
 * tasks. A change card shows the stored routine beside the proposed one, so every scope names
 * what it reads in a way that differs whenever the scope does.
 */
export function RoutineProposal({ routine, reason, busy, error, stale, confirm, cancel }: Props) {
  const { texts, locale } = useI18n()
  const t = texts.routines.card
  const action = routine.action ?? 'create'
  const before = action === 'update' ? routine.previous ?? undefined : undefined
  const versions: Values[] = before ? [before, routine] : [routine]
  // The account whose tasks a routine reads is named like the accounts it reads mail from.
  const accountIds = versions.flatMap(value => [...(value.account_ids ?? []), ...(value.task_source === 'account' && value.task_source_account_id ? [value.task_source_account_id] : [])])
  const calendarIds = versions.flatMap(value => value.calendar_source_ids ?? [])
  const needsAccounts = accountIds.length > 0
  const needsCalendars = calendarIds.length > 0
  const accounts = useQuery({ ...accountsQuery(), enabled: needsAccounts })
  const calendars = useQuery({ ...calendarSourcesQuery(), enabled: needsCalendars })
  const loading = (needsAccounts && accounts.isPending) || (needsCalendars && calendars.isPending)
  const loadError = (needsAccounts && accounts.isError) || (needsCalendars && calendars.isError)
  const missingAccount = !loading && !loadError && accountIds.some(id => !accounts.data?.some(row => row.id === id))
  const unavailable = loading || loadError || missingAccount || stale
  const upcoming = useQuery({ ...routinePreviewQuery({ start_local: routine.start_local, timezone: routine.timezone, rrule: routine.rrule }, 3),
    enabled: action === 'create' || action === 'update' || action === 'resume' })
  const account = (id: string) => accounts.data?.find(item => item.id === id)
  const calendar = (id: string) => calendars.data?.find(item => item.id === id)
  const accountName = distinctLabels(accountIds, id => { const row = account(id); return row ? row.display_name || row.email_address : undefined }, id => account(id)?.email_address)
  const calendarName = distinctLabels(calendarIds, id => calendar(id)?.name, id => calendar(id)?.provider)
  const tasksOf = (value: Values) => value.task_source === 'account' && value.task_source_account_id
    ? t.tasksOfAccount(accountName(value.task_source_account_id)) : texts.routines.taskSources[value.task_source ?? 'none']
  // The stored routine carries no skill name; an unchanged skill reads as the proposed one does.
  const skillOf = (value: Values) => ('skill_name' in value && value.skill_name)
    || (value.skill_id ? (value.skill_id === routine.skill_id && routine.skill_name) || value.skill_id : t.noSkill)
  const details = (value: Values, heading?: string, showNext = false) => {
    const names = (ids: string[], name: (id: string) => string, none: string) => ids.length ? ids.map(name).join(', ') : none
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
      <p>{t.accounts}: {value.account_ids ? names(value.account_ids, accountName, t.noAccounts) : t.allAccounts}</p>
      <p>{t.calendars}: {value.calendar_source_ids ? names(value.calendar_source_ids, calendarName, t.noCalendars) : t.allCalendars}</p>
      <p>{t.tasks}: {tasksOf(value)}</p>
      <p>{t.skill}: {skillOf(value)}</p>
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
