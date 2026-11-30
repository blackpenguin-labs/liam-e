// i18n-exempt: CSS classes.
import type { SourceOut } from '../api/generated/types.gen'
import { Chip } from '../ds'
import { Dot } from '../ds/Chip'
import { Link } from '@tanstack/react-router'
import { useI18n } from '../i18n/I18n'
import { SourceStatus } from './CalendarPage'
import { covers, oldSource } from './state'

// `compact` (phones) leaves the toggles and „Kalender verwalten“ to the toolbar's „Weitere Aktionen“.
type Props = { sources: SourceOut[]; selected: string[]; onToggle(id: string): void; from: string; to: string; compact?: boolean }
export function SourceBar({ sources, selected, onToggle, from, to, compact = false }: Props) {
  const { texts } = useI18n()
  return <>{!compact && <div className="le-calendar-sources-row">{sources.filter(s => s.is_active).map((s, i) => <Chip quiet key={s.id} pressed={selected.includes(s.id)} onClick={() => onToggle(s.id)}><Dot colorIndex={i} />{s.name}</Chip>)}<Link to="/settings/calendar" className="le-link le-calendar-manage">{texts.calendar.manage}</Link></div>}
    <SourceIssues sources={sources} from={from} to={to} />
  </>
}
// Paused, failing, old or uncovered calendars collapse into one closed line, in the grid and in the list.
// Without a valid range only each calendar's own state counts: coverage needs dates to check.
export function SourceIssues({ sources, from, to }: { sources: SourceOut[]; from?: string; to?: string }) {
  const { texts } = useI18n()
  const issues = sources.filter(s => !s.is_active || !!s.last_error || s.incomplete || oldSource(s) || (from && to ? !covers(s, from, to) : false))
  return issues.length > 0 && <details className="le-calendar-issues"><summary>{texts.calendar.sourceDetails} ({issues.length})</summary>{issues.map(s => <SourceStatus key={s.id} source={s} from={from} to={to} />)}</details>
}
