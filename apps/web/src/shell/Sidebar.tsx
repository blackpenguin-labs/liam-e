import { Link, useLocation } from '@tanstack/react-router'
import { useQuery } from '@tanstack/react-query'
import { conversationsQuery, notificationsQuery, summaryQuery } from '../api/queries'
import { BrandMark, Icon, NavButton, NavItem } from '../ds'
import { useI18n } from '../i18n/I18n'
import { formatListDate, formatStand } from '../i18n/format'
import { InboxFolders } from './InboxFolders'
import { ThemeMenu } from './ThemeMenu'

// Runs of routines (#305) are listed apart from the owner's own conversations and only the latest
// few are shown, so a routine that runs every hour never pushes the owner's conversations out.
const ROUTINE_RUNS_SHOWN = 5

export function Conversations({ onNavigate }: { onNavigate?: () => void }) {
  const { texts, locale } = useI18n()
  const { data = [] } = useQuery(conversationsQuery())
  const path = useLocation({ select: location => location.pathname })
  const own = data.filter(c => !c.routine_id)
  // The open run stays listed even when newer runs pushed it past the limit.
  const runs = data.filter(c => c.routine_id).filter((c, index) => index < ROUTINE_RUNS_SHOWN || path === `/chat/${c.id}`)
  const row = (c: (typeof data)[number], routine = false) => <Link key={c.id} to="/chat/$conversationId" params={{ conversationId: c.id }} className={routine ? 'le-conv le-conv--routine' : 'le-conv'} aria-current={path === `/chat/${c.id}` ? 'true' : undefined} onClick={onNavigate}>{routine && <Icon name="clock" size="sm" />}<span className="le-conv-title">{c.title}</span><span className="le-conv-when">{formatListDate(new Date(c.updated_at), new Date(), undefined, locale)}</span></Link>
  return <><div className="le-side-label">{texts.shell.conversations}</div>{own.map(c => row(c))}
    {runs.length > 0 && <><div className="le-side-label">{texts.shell.routineRuns}</div>{runs.map(c => row(c, true))}</>}</>
}
export function Sidebar({ collapsed = false, hideBrand = false, showMailStatus = true, onConversations, onNavigate }: { collapsed?: boolean; hideBrand?: boolean; showMailStatus?: boolean; onConversations?: () => void; onNavigate?: () => void }) {
  const { texts, locale } = useI18n()
  const summary = useQuery({ ...summaryQuery(), enabled: showMailStatus })
  const data = showMailStatus ? summary.data : undefined
  const unreadNotifications = useQuery(notificationsQuery()).data?.unread_count
  const path = useLocation({ select: location => location.pathname })
  const count = data?.accounts.length ?? 0
  return <div className="le-shell-sidebar" onClick={event => { if ((event.target as HTMLElement).closest('a')) onNavigate?.() }}>
    {!hideBrand && <div className="le-brand"><BrandMark />{!collapsed && texts.assistant.name}</div>}
    <NavItem to="/" icon="message-circle" label={texts.shell.chat} tip={texts.shell.chatTip} collapsed={collapsed} current={path === '/' || path.startsWith('/chat/')} />
    {collapsed
      ? <NavItem to="/mail" icon="inbox" label={texts.shell.inbox} tip={texts.shell.inboxTip} badge={data?.unread_total || undefined} badgeLabel={data?.unread_total ? texts.shell.unread(data.unread_total) : undefined} collapsed={collapsed} />
      : <InboxFolders accounts={data?.accounts ?? []}><NavItem to="/mail" icon="inbox" label={texts.shell.inbox} tip={texts.shell.inboxTip} badge={data?.unread_total || undefined} badgeLabel={data?.unread_total ? texts.shell.unread(data.unread_total) : undefined} collapsed={collapsed} /></InboxFolders>}
    <NavItem to="/calendar" icon="calendar" label={texts.calendar.title} tip={texts.calendar.tip} collapsed={collapsed} current={path.startsWith('/calendar')} />
    <NavItem to="/tasks" icon="check" label={texts.tasks.title} tip={texts.tasks.tip} collapsed={collapsed} current={path === '/tasks' || path.startsWith('/tasks/')} />
    <NavItem to="/notifications" icon="bell" label={texts.notifications.title} tip={texts.notifications.tip} badge={unreadNotifications || undefined} badgeLabel={unreadNotifications ? texts.shell.unread(unreadNotifications) : undefined} collapsed={collapsed} />
    <NavItem to="/accounts" icon="at-sign" label={texts.shell.accounts} tip={texts.shell.accountsTip} collapsed={collapsed} />
    <NavItem to="/settings" icon="settings" label={texts.prompts.settings} tip={texts.prompts.settingsTip} collapsed={collapsed} current={path.startsWith('/settings')} />
    {collapsed ? <NavButton icon="messages-square" label={texts.shell.conversations} tip={texts.shell.conversationsTip} collapsed onClick={onConversations} /> :<div className="le-shell-conversations"><Conversations onNavigate={onNavigate} /></div>}
    <div className={`le-shell-status${collapsed ? ' le-shell-status--collapsed' : ''}`}>{!collapsed && data && <small className="le-muted le-shell-stand"><span className="le-dot le-dot--accent" aria-hidden="true" />{data.last_sync_at ? formatStand(count, new Date(data.last_sync_at), undefined, locale) : texts.shell.accountCount(count)}</small>}<ThemeMenu placement={collapsed ? 'up-start' : 'up-end'} /></div>
  </div>
}
