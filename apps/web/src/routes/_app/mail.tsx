import { createFileRoute, Outlet, useLocation, useNavigate } from '@tanstack/react-router'
import { useI18n } from '../../i18n/I18n'
import { inboxSearchSchema } from '../../mail/filters'
import { MailList } from '../../mail/MailList'
import { MailActionsProvider } from '../../mail/useMailActions'
import { useBreakpoint } from '../../shell/useBreakpoint'

export const Route = createFileRoute('/_app/mail')({ validateSearch: inboxSearchSchema, component: Inbox })
function Inbox() {
  const { texts } = useI18n()
  const breakpoint = useBreakpoint()
  const location = useLocation()
  const navigate = useNavigate()
  const split = breakpoint === 'desktop' || breakpoint === 'wide'
  const list = <section aria-label={texts.inbox.mails} className="le-inbox-list"><MailList onOpen={id => { void navigate({ to: '/mail/$messageId', params: { messageId: id }, search: true }) }} /></section>
  return <MailActionsProvider><div className="le-inbox">{(split || location.pathname === '/mail') && list}{(split || location.pathname !== '/mail') && <div className="le-inbox-reading"><Outlet /></div>}</div></MailActionsProvider>
}
