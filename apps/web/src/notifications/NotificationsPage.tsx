import { useInfiniteQuery, useQuery, useQueryClient } from '@tanstack/react-query'
import { Link } from '@tanstack/react-router'
import { useEffect, useRef, useState } from 'react'
import { notificationRead, notificationsReadAll } from '../api/generated/sdk.gen'
import type { NotificationOut } from '../api/generated/types.gen'
import { notificationsCountQuery, notificationsInfiniteQuery } from '../api/queries'
import { Button, Notice } from '../ds'
import { useI18n } from '../i18n/I18n'
import { formatListDate } from '../i18n/format'
import type { Catalogue } from '../i18n/catalogue'
import { useBreakpoint } from '../shell/useBreakpoint'

/** The sentence of one entry, from its kind and the current name of what it is about. */
export function notificationText(texts: Catalogue, item: Pick<NotificationOut, 'kind' | 'subject'>): string {
  const kinds: Record<string, unknown> = texts.notifications.kinds
  const render = Object.hasOwn(kinds, item.kind) ? kinds[item.kind] : undefined
  return typeof render === 'function' ? (render as (subject: string | null) => string)(item.subject) : texts.notifications.kinds.unknown
}

export function NotificationsPage() {
  const { texts, locale } = useI18n()
  const client = useQueryClient(), breakpoint = useBreakpoint()
  const list = useInfiniteQuery(notificationsInfiniteQuery())
  const { data: count, dataUpdatedAt: countAt } = useQuery(notificationsCountQuery())
  const [failed, setFailed] = useState(false), [pending, setPending] = useState(false)
  const items = list.data?.pages.flatMap(page => page.items) ?? []
  const unread = list.data?.pages[0]?.unread_count ?? 0
  // The badge polls and the list does not, so an open list follows the same poll: when the count
  // query sees another unread count or another newest entry, the list asks again. The page never
  // shows a list that disagrees with the badge for longer than one poll. Only a count read that is
  // newer than the list counts, so a failing count query cannot make the list ask in a loop. The
  // list asks once per count read: a refresh that fails leaves the list stale, and the next try
  // waits for the next count poll instead of following the end of the failed request.
  const loaded = list.data?.pages[0]
  const stale = count !== undefined && loaded !== undefined && countAt > list.dataUpdatedAt && (count.unread_count !== loaded.unread_count || count.items[0]?.id !== loaded.items[0]?.id)
  const { isFetching, refetch } = list
  const askedAt = useRef(0)
  useEffect(() => {
    if (!stale || isFetching || countAt <= askedAt.current) return
    askedAt.current = countAt
    void refetch()
  }, [stale, isFetching, refetch, countAt])
  const refresh = () => client.invalidateQueries({ queryKey: ['notifications'] })
  const markRead = async (id: string) => {
    try { await notificationRead({ path: { notification_id: id }, throwOnError: true }) } catch { /* the entry stays unread; the next refetch says so */ }
    void refresh()
  }
  const markAllRead = async () => {
    setPending(true); setFailed(false)
    try { await notificationsReadAll({ throwOnError: true }); await refresh() } catch { setFailed(true) } finally { setPending(false) }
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
        return <li key={item.id}><Link to={item.target} className={`le-notification${isUnread ? ' le-notification--unread' : ''}`} onClick={() => { if (isUnread) void markRead(item.id) }}>
          {isUnread ? <><span className="le-dot le-dot--accent" aria-hidden="true" /><span className="le-sr">{texts.notifications.unreadMark}</span></> : <span className="le-notification-mark" aria-hidden="true" />}
          <span className="le-notification-text">{notificationText(texts, item)}</span>
          <span className="le-conv-when">{formatListDate(new Date(item.created_at), new Date(), undefined, locale)}</span>
        </Link></li>
      })}</ul>}
      {list.hasNextPage && <div className="le-notifications-more"><Button variant="secondary" disabled={list.isFetchingNextPage} onClick={() => { void list.fetchNextPage() }}>{texts.notifications.loadMore}</Button></div>}
    </div>
  </>
}
