import type { MailFolder } from '../api/generated/types.gen'
import { Chip, Icon, Tag, Tooltip } from '../ds'
import { useI18n } from '../i18n/I18n'
import { sortDestinations } from './filingOrder'

// With `onRemove` every tag is a button that takes the mail out of that folder or label.
export function FilingTags({ folderId, labelIds, destinations, focusable = true, onRemove, disabled }: { folderId?: string | null; labelIds?: string[]; destinations: MailFolder[]; focusable?: boolean; onRemove?: (row: MailFolder) => void; disabled?: boolean }) {
  const { texts, locale } = useI18n()
  const assigned = new Set([folderId, ...(labelIds ?? [])].filter(Boolean))
  const rows = sortDestinations(destinations.filter(row => row.id && assigned.has(row.id)), locale)
  if (!rows.length) return null
  return <div className="le-filing-tags">{rows.map(row => {
    const name = `${row.kind === 'folder' ? texts.mailFiling.folder : texts.mailFiling.label}: ${row.name}`
    const icon = row.kind === 'folder' ? 'folder' : 'tag', color = row.color && row.color !== 'none' ? `le-destination-${row.color}` : ''
    if (onRemove) {
      const remove = row.kind === 'folder' ? texts.mailFiling.removeFromFolder(row.name!) : texts.mailFiling.removeLabel(row.name!)
      return <Tooltip key={row.id} content={remove}><Chip className={`le-filing-chip ${color}`} aria-label={remove} disabled={disabled} onClick={() => onRemove(row)}><Icon name={icon} size="sm" /><span>{row.name}</span><Icon name="x" size="sm" /></Chip></Tooltip>
    }
    return <Tooltip key={row.id} content={name}><span className="le-filing-tag-anchor" role="img" aria-label={name} tabIndex={focusable ? 0 : undefined}><Tag tone="on-surface" icon={row.kind === 'folder' ? 'folder' : 'tag'} className={row.color && row.color !== 'none' ? `le-destination-${row.color}` : ''}><span>{name}</span></Tag></span></Tooltip>
  })}</div>
}
