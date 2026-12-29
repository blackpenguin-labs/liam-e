import { useLayoutEffect, useRef } from 'react'
import { IconButton, Menu, Notice } from '../ds'
import { useI18n } from '../i18n/I18n'
import { useMailActionsContext } from './useMailActions'

// Feedback of the shared mail actions. The list renders it as an overlay; the reading view
// renders it inline when it stands alone (mobile and tablet), since the list is unmounted there.
export function ActionToast({ inline }: { inline?: boolean }) {
  const { texts } = useI18n()
  const { notice, retryNotices, dismissRetryNotice, permissionNotice, dismissPermissionNotice, undo, entries } = useMailActionsContext()
  const root = useRef<HTMLDivElement>(null)
  const lastFocus = useRef<HTMLElement | null>(null)
  useLayoutEffect(() => {
    const remember = (event: FocusEvent) => {
      const active = event.target as HTMLElement | null
      const menuId = root.current?.querySelector<HTMLElement>('[aria-controls]')?.getAttribute('aria-controls')
      lastFocus.current = active && (root.current?.contains(active) || (menuId && document.getElementById(menuId)?.contains(active))) ? active : null
    }
    document.addEventListener('focusin', remember)
    return () => document.removeEventListener('focusin', remember)
  }, [])
  useLayoutEffect(() => {
    if (lastFocus.current && !lastFocus.current.isConnected && document.activeElement === document.body) {
      const next = root.current?.querySelector<HTMLElement>('button:not([disabled])') ?? document.querySelector<HTMLElement>('.le-inbox-scroll, .le-mail-topbar button')
      lastFocus.current = null
      next?.focus({ preventScroll: true })
    }
  }, [entries.length, notice, retryNotices, permissionNotice])
  const latest = entries.at(-1)
  if (!latest && !notice && !retryNotices.length && !permissionNotice) return null
  const single = entries.length === 1 ? latest : undefined
  return <div ref={root} className={inline ? 'le-inbox-toast le-inbox-toast--inline' : 'le-inbox-toast'}>
    {latest && <Notice tone={latest.partial ? 'danger' : 'success'}>
      <span className={`le-inbox-toast-text${latest.wrap ? ' le-inbox-toast-text--wrap' : ''}`}>{latest.text}</span>
      {/* ds/ has no inline link-button component; these use the ds `le-link` style inside the notice. */}
      {single && <button type="button" className="le-link" disabled={single.pending} onClick={() => { void undo(single.actionId) }}>{texts.proposal.undo}</button>}
      {entries.length > 1 && <Menu placement="up-end"
        trigger={props => <button type="button" className="le-link" {...props}>{texts.inbox.recentActions(entries.length)}</button>}
        items={entries.map(entry => ({
          label: texts.inbox.undoAction(entry.label),
          disabled: entry.pending,
          hint: entry.pending ? texts.inbox.undoRunning : undefined,
          onSelect: () => { void undo(entry.actionId) },
        }))}
      />}
    </Notice>}
    {notice && <Notice tone={notice.tone}>
      <span className={`le-inbox-toast-text${notice.wrap ? ' le-inbox-toast-text--wrap' : ''}`}>{notice.text}</span>
    </Notice>}
    {retryNotices.map(notice => <Notice
      key={notice.id} tone="danger" action={{ label: notice.label, onClick: notice.retry }}
      trailing={<IconButton icon="x" label={texts.inbox.dismissNotice} tipPosition="top-end" tipClear={root} onClick={() => dismissRetryNotice(notice.id)} />}
    >
      <span className="le-inbox-toast-text le-inbox-toast-text--wrap">{notice.text}</span>
    </Notice>)}
    {/* The close tooltip clears the whole toast, so it covers neither this guidance nor an undo link above it. */}
    {permissionNotice && <Notice tone="danger" trailing={<IconButton icon="x" label={texts.inbox.dismissNotice} tipPosition="top-end" tipClear={root} onClick={dismissPermissionNotice} />}>
      <span className="le-inbox-toast-text le-inbox-toast-text--wrap">{permissionNotice}</span>
    </Notice>}
  </div>
}
