import { createFileRoute, Outlet, useLocation, useMatches, useNavigate, useParams } from '@tanstack/react-router'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { useEffect, useRef, useState } from 'react'
import { mailSyncAll } from '../api/generated/sdk.gen'
import { summaryQuery } from '../api/queries'
import { AppShell, BrandMark, Drawer, IconButton } from '../ds'
import { useI18n } from '../i18n/I18n'
import { Sidebar, Conversations } from '../shell/Sidebar'
import { MobileHeader, MobileModelSlot } from '../shell/MobileHeader'
import { useBreakpoint } from '../shell/useBreakpoint'
import { ChatSessionProvider } from '../chat/session'
import { useInboxHeading } from '../mail/heading'
import { useAppBadge } from '../pwa/appBadge'
import { settingsLocation } from '../settings/sections'
import { useMovedAnchors } from '../shell/movedAnchors'
import { IdentityPauseNotice } from '../shell/IdentityPauseNotice'

let started = false
export function resetShellSyncForTest() { started = false }
export function Shell() {
  const { texts } = useI18n()
  const breakpoint = useBreakpoint()
  const [open, setOpen] = useState(false)
  const navigate = useNavigate()
  useMovedAnchors()
  const [modelSlot, setModelSlot] = useState<HTMLSpanElement | null>(null)
  const client = useQueryClient()
  const readOnly = useMatches({ select: matches => matches.some(match => match.staticData.readOnlyStartup) })
  const { data: summary } = useQuery({ ...summaryQuery(), enabled: !readOnly })
  useAppBadge(summary?.unread_total)
  const previousSummary = useRef<{ syncing: boolean, lastSync: number | null, navigation: string } | null>(null)
  useEffect(() => {
    if (!summary) return
    const syncing = summary.accounts.some(account => account.state === 'syncing')
    const parsed = summary.last_sync_at ? Date.parse(summary.last_sync_at) : NaN
    const lastSync = Number.isNaN(parsed) ? null : parsed
    const navigation = JSON.stringify(summary.accounts.map(account => [account.id, account.state, account.last_sync_at]))
    const previous = previousSummary.current
    if (previous && ((previous.syncing && !syncing) || (lastSync !== null && (previous.lastSync === null || lastSync > previous.lastSync)))) {
      void client.invalidateQueries({ queryKey: ['messages'] })
    }
    if (previous && (previous.navigation !== navigation || previous.lastSync !== lastSync)) {
      void client.invalidateQueries({ queryKey: ['mail-navigation'] })
    }
    previousSummary.current = { syncing, lastSync, navigation }
  }, [client, summary])
  const path = useLocation({ select: location => location.pathname })
  // The phone bar offers „Neue Unterhaltung“ on the chat start and in a conversation, and restarts from the latter.
  // The id comes from the matched route, so any spelling the router accepts (`/CHAT/<id>`) carries state.
  const { conversationId } = useParams({ strict: false }) as { conversationId?: string }
  const chatRoute = path === '/' || Boolean(conversationId)
  useEffect(() => {
    if (readOnly || started) return
    started = true
    void mailSyncAll({ body: { only_if_older_than_minutes: 10 } }).then(result => { if (!result.error) void client.invalidateQueries({ queryKey: summaryQuery().queryKey }) }).catch(() => {})
  }, [client, readOnly])
  const mobile = breakpoint === 'mobile', tablet = breakpoint === 'tablet'
  // On /mail the phone header carries the same heading as the desktop list: a selected named
  // provider folder (account and key together) or app-side destination, else the inbox title.
  const mailHeading = useInboxHeading(mobile && path.startsWith('/mail'))
  const settingsAt = path.startsWith('/settings') ? settingsLocation(path, texts) : undefined
  // One key per area that keeps its state across its own paths. The mail rules list and both
  // editors share one component and its draft (#216), so stepping between them must not remount it.
  const pageKey = path === '/' || path.startsWith('/chat/') ? 'chat' : path.startsWith('/mail') ? 'mail' : path.startsWith('/calendar') ? 'calendar' : /^\/settings\/rules(?:\/|$)/iu.test(path) ? 'settings-rules' : path
  const title = path.startsWith('/calendar') ? texts.calendar.title : path.startsWith('/settings') ? settingsAt?.item.label ?? texts.prompts.settings : path.startsWith('/mail') ? mailHeading : path.startsWith('/accounts') ? texts.shell.accounts : path.startsWith('/notifications') ? texts.notifications.title : path.startsWith('/tasks') ? texts.tasks.title : texts.shell.chat
  return <ChatSessionProvider><MobileModelSlot value={mobile ? modelSlot : null}><AppShell sidebar={mobile ? null : <Sidebar collapsed={tablet} showMailStatus={!readOnly} onConversations={() => setOpen(true)} />} header={mobile && !(path.startsWith('/mail/') && path !== '/mail/') ? <MobileHeader title={title} chat={chatRoute} conversationId={conversationId} onMenu={() => setOpen(true)} onBack={settingsAt ? () => { void navigate({ to: settingsAt.back }) } : undefined} modelSlotRef={chatRoute ? setModelSlot : undefined} /> : undefined}><div key={pageKey} className="le-page-fade"><Outlet /></div><IdentityPauseNotice /></AppShell></MobileModelSlot><Drawer open={open} onClose={() => setOpen(false)} label={mobile ? texts.shell.menu : texts.shell.conversations}><div className="le-brand le-drawer-brand"><BrandMark /><span className="le-grow">{texts.assistant.name}</span><IconButton icon="x" label={texts.shell.closeMenu} onClick={() => setOpen(false)} /></div>{mobile ? <Sidebar hideBrand showMailStatus={!readOnly} onNavigate={() => setOpen(false)} /> : <Conversations onNavigate={() => setOpen(false)} />}</Drawer></ChatSessionProvider>
}
export const Route = createFileRoute('/_app')({ component: Shell })
