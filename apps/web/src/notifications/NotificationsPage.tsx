import { useQuery, useQueryClient } from '@tanstack/react-query'
import { Link, useRouter } from '@tanstack/react-router'
import { useEffect, useState } from 'react'
import { notificationRead, notificationsReadAll } from '../api/generated/sdk.gen'
import type { NotificationOut } from '../api/generated/types.gen'
import { notificationsQuery, notificationsWindow } from '../api/queries'
import { Button, Notice } from '../ds'
import { useI18n } from '../i18n/I18n'
import { formatListDate } from '../i18n/format'
import type { Catalogue } from '../i18n/catalogue'
import { safeTarget } from '../pwa/target'
import { useBreakpoint } from '../shell/useBreakpoint'

/** The sentence of one entry, from its kind and the current name of what it is about. */
export function notificationText(texts: Catalogue, item: Pick<NotificationOut, 'kind' | 'subject' | 'count'>): string {
  const kinds: Record<string, unknown> = texts.notifications.kinds
  const render = Object.hasOwn(kinds, item.kind) ? kinds[item.kind] : undefined
  return typeof render === 'function' ? (render as (subject: string | null, count: number | null) => string)(item.subject, item.count ?? null) : texts.notifications.kinds.unknown
}

/**
 * An entry's target as the parts a link takes. A target is a whole address inside the app: the one
 * of `important_mail` carries search parameters, which `to` alone would read as part of the path.
 * It gets the same check as on a push click (`pwa/useOpenTarget.ts`), and the router's own parser
 * reads the parameters, so the link leads where the address leads when the app opens at it.
 */
function targetLink(target: string, origin: string, parseSearch: (search: string) => Record<string, unknown>) {
  const url = new URL(safeTarget(target, origin), origin)
  return { to: url.pathname, search: parseSearch(url.search), hash: url.hash.slice(1) || undefined }
}

export function NotificationsPage() {
  const { texts, locale } = useI18n()
  const client = useQueryClient(), breakpoint = useBreakpoint()
  const { origin, options: { parseSearch } } = useRouter()
  // The same query as the badge in the shell: the list and the count are one response, and its
  // poll is the only thing that asks again on its own, also after a load that failed.
  const list = useQuery(notificationsQuery())
  const [failed, setFailed] = useState(false), [pending, setPending] = useState(false), [loadingOlder, setLoadingOlder] = useState(false)
  const items = list.data?.items ?? []
  const unread = list.data?.unread_count ?? 0
  // The wider window belongs to the open list: the badge alone needs the first entries only.
  useEffect(() => () => { notificationsWindow.reset() }, [])
  const refresh = () => client.invalidateQueries({ queryKey: ['notifications'] })
  const markRead = async (id: string) => {
    try { await notificationRead({ path: { notification_id: id }, throwOnError: true }) } catch { /* the entry stays unread; the next refetch says so */ }
    void refresh()
  }
  const markAllRead = async () => {
    setPending(true); setFailed(false)
    try { await notificationsReadAll({ throwOnError: true }); await refresh() } catch { setFailed(true) } finally { setPending(false) }
  }
  const showOlder = async () => {
    setLoadingOlder(true)
    notificationsWindow.showOlder(items.length)
    try { await refresh() } finally { setLoadingOlder(false) }
  }
  const markAll = unread > 0 ? <Button variant="ghost" icon="check" className="le-btn--sm" disabled={pending} onClick={() => { void markAllRead() }}>{texts.notifications.markAllRead}</Button> : null
  return <>
    {breakpoint !== 'mobile' ? <div className="le-topbar"><h1 className="le-crumb">{texts.notifications.title}</h1><span className="le-grow" />{markAll}</div> : markAll && <div className="le-inbox-mobile-status"><span className="le-grow" />{markAll}</div>}
    <div className="le-accounts-scroll">
      {failed && <Notice tone="danger">{texts.notifications.actionError}</Notice>}
      {list.isError && !list.data && <Notice tone="danger" action={{ label: texts.chat.retry, onClick: () => { void list.refetch() } }}>{texts.notifications.loadError}</Notice>}
      {list.isPending && !list.isError && <p className="le-hint" role="status">{texts.notifications.loading}</p>}
      {list.data && items.length === 0 && <p className="le-hint">{texts.notifications.empty}</p>}
      {items.length > 0 && <ul className="le-notifications" aria-label={texts.notifications.list}>{items.map(item => {
        const isUnread = item.read_at === null
        return <li key={item.id}><Link {...targetLink(item.target, origin, parseSearch)} className={`le-notification${isUnread ? ' le-notification--unread' : ''}`} onClick={() => { if (isUnread) void markRead(item.id) }}>
          {isUnread ? <><span className="le-dot le-dot--accent" aria-hidden="true" /><span className="le-sr">{texts.notifications.unreadMark}</span></> : <span className="le-notification-mark" aria-hidden="true" />}
          <span className="le-notification-text">{notificationText(texts, item)}</span>
          <span className="le-conv-when">{formatListDate(new Date(item.created_at), new Date(), undefined, locale)}</span>
        </Link></li>
      })}</ul>}
      {list.data?.next_cursor != null && <div className="le-notifications-more"><Button variant="secondary" disabled={loadingOlder} onClick={() => { void showOlder() }}>{texts.notifications.loadMore}</Button></div>}
    </div>
  </>
}
