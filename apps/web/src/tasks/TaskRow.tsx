// i18n-exempt: route paths and CSS classes.
import { Link } from '@tanstack/react-router'
import { useId } from 'react'
import type { ApiRoutersApiV1TasksSchemasOccurrenceOut as Occurrence, SeriesOut } from '../api/generated/types.gen'
import { Icon, IconButton, Tag, Tooltip } from '../ds'
import { useI18n } from '../i18n/I18n'
import { formatTaskDue, formatTaskRule } from './format'
import { localToday } from './window'

type Entry = { row: SeriesOut; item: Occurrence }
const overdue = ({ row, item }: Entry) => item.due_local.slice(0, 10) < localToday(row.schedule?.timezone ?? null)

// „Offen“ lists a series once: its earliest open due date and how many further ones are overdue.
// The entries arrive in due order, so the first one of a series is its earliest.
export function firstPerSeries(entries: Entry[]): (Entry & { further: number })[] {
  const shown = new Map<string, Entry & { further: number }>()
  for (const entry of entries) {
    const first = shown.get(entry.row.id)
    if (!first) shown.set(entry.row.id, { ...entry, further: 0 })
    else if (overdue(entry)) first.further += 1
  }
  return [...shown.values()]
}

// One task in the list: the row opens the detail; the round button and the mail icon sit above it.
export function TaskRow({ row, item, further, listed, onComplete, disabled }: { row: SeriesOut; item?: Occurrence; further: number; listed: 'open' | 'completed' | 'archived'; onComplete?: () => void; disabled: boolean }) {
  const { texts, locale } = useI18n()
  const t = texts.tasks
  const meta = useId()
  const due = item?.due_local ?? row.schedule?.start_local
  const late = listed === 'open' && !!item && overdue({ row, item })
  const rule = row.schedule?.rrule
  return <li className="le-task-row">
    {onComplete && <IconButton className="le-task-done" icon="check" size="lg" label={t.completeTask(row.title)} disabled={disabled} onClick={onComplete} />}
    <div className="le-task-main">
      <Link className="le-task-link" to="/tasks/$taskId" params={{ taskId: row.id }} search={true} aria-describedby={meta}><strong>{row.title}</strong></Link>
      <div className="le-task-tags" id={meta}>
        {due && <Tag tone={late ? 'warm' : 'default'} icon={late ? 'clock' : undefined}>{formatTaskDue(due, locale)}</Tag>}
        {further > 0 && <span className="le-task-further">{t.furtherOverdue(further)}</span>}
        {rule && <Tag>{formatTaskRule(rule, locale)}</Tag>}
        {item?.status === 'skipped' && <Tag>{t.skipped}</Tag>}
        {row.archived && listed !== 'archived' && <Tag>{t.archived}</Tag>}
      </div>
    </div>
    {row.source_message_id && <Tooltip content={t.openMail}><Link className="le-icon-btn le-task-mail" to="/mail/$messageId" params={{ messageId: row.source_message_id }} search={{}} aria-label={t.openMail}><Icon name="mail" /></Link></Tooltip>}
  </li>
}
