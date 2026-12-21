import { Icon, type IconName } from './Icon'
import { Tooltip } from './Tooltip'
export function QuickAction({ icon, title, sub, tip, onClick }: { icon: IconName; title: string; sub: string; tip?: string; onClick: () => void }) {
  // Every tile sits in the tooltip anchor, with or without a tip, so all of them lay out alike in the grid.
  return <Tooltip content={tip}><button type="button" className="le-qa" onClick={onClick}><span className="le-qa-icon"><Icon name={icon} /></span><span className="le-qa-title">{title}</span><span className="le-qa-sub">{sub}</span></button></Tooltip>
}
