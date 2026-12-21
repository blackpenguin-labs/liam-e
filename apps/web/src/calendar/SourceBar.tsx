// i18n-exempt: CSS classes.
import type { SourceOut } from '../api/generated/types.gen'
import { Chip, Notice } from '../ds'
import { Dot } from '../ds/Chip'
import { Link, useNavigate } from '@tanstack/react-router'
import { useI18n } from '../i18n/I18n'
import { covers, oldSource } from './state'

// `compact` (phones) leaves the toggles and „Kalender verwalten“ to the toolbar's „Weitere Aktionen“.
type Props = { sources: SourceOut[]; selected: string[]; onToggle(id: string): void; from: string; to: string; compact?: boolean }
export function SourceBar({ sources, selected, onToggle, from, to, compact = false }: Props) {
  const { texts } = useI18n()
  return <>{!compact && <div className="le-calendar-sources-row">{sources.filter(s => s.is_active).map((s, i) => <Chip quiet key={s.id} pressed={selected.includes(s.id)} onClick={() => onToggle(s.id)}><Dot colorIndex={i} />{s.name}</Chip>)}<Link to="/settings/calendar" className="le-link le-calendar-manage">{texts.calendar.manage}</Link></div>}
    <SourceIssues sources={sources} from={from} to={to} />
  </>
}
// Only something actually wrong earns a short notice, in the grid and in the list: a failed, old or incomplete
// calendar, or a period it does not cover. A paused calendar is the owner's choice. „Kalender verwalten“ shows each
// calendar's full state. Without a valid range only each calendar's own state counts: coverage needs dates to check.
export function SourceIssues({ sources, from, to }: { sources: SourceOut[]; from?: string; to?: string }) {
  const { texts } = useI18n()
  const navigate = useNavigate()
  const active = sources.filter(s => s.is_active)
  const failed = active.filter(s => !!s.last_error)
  const outdated = active.filter(s => !s.last_error && (s.incomplete || oldSource(s) || (from && to ? !covers(s, from, to) : false)))
  const names = (items: SourceOut[]) => items.map(s => s.name).join(', ')
  const problems = [
    ...(failed.length ? [texts.calendarSettings.refreshFailed(names(failed))] : []),
    ...(outdated.length ? [texts.calendarSettings.incomplete(names(outdated))] : []),
  ]
  return problems.length > 0 && <Notice tone={failed.length ? 'danger' : 'info'} action={{ label: texts.calendar.manage, onClick: () => { void navigate({ to: '/settings/calendar' }) } }}>{problems.join(' ')}</Notice>
}
