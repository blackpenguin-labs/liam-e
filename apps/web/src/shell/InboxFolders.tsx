import { useId, useState, type ReactNode } from 'react'
import { useQueries, useQuery } from '@tanstack/react-query'
import { Link, useLocation, useRouter, type AnyRouter } from '@tanstack/react-router'
import { providerFoldersQuery } from '../api/queries'
import type { AccountSummaryOut } from '../api/generated/types.gen'
import { Icon, IconButton } from '../ds'
import { useI18n } from '../i18n/I18n'
import { sortDestinations } from '../mail/filingOrder'
import { builtInMailFolders } from '../mail/filters'
import { providerFolderGroups } from '../mail/heading'
import { foldersQuery } from '../settings/mailQueries'

const isMail = (path: string) => path.startsWith('/mail')
// The owner's toggle, kept beside the router: the phone drawer unmounts the sidebar each time it
// closes. It holds until the mail view is entered or left; there the default applies again.
const toggles = new WeakMap<AnyRouter, { open?: boolean }>()
function toggleOf(router: AnyRouter) {
  let toggle = toggles.get(router)
  if (!toggle) {
    const created: { open?: boolean } = {}
    toggles.set(router, toggle = created)
    router.subscribe('onBeforeLoad', ({ fromLocation, toLocation }) => {
      if (fromLocation && isMail(fromLocation.pathname) !== isMail(toLocation.pathname)) created.open = undefined
    })
  }
  return toggle
}

// The inbox entry with its folders below (#737), as in other mail clients. Nothing is asked, least
// of all a provider, while the list is closed. It opens by itself in the mail view.
export function InboxFolders({ accounts, children }: { accounts: AccountSummaryOut[]; children: ReactNode }) {
  const { texts } = useI18n()
  const inMail = useLocation({ select: location => isMail(location.pathname) })
  const toggle = toggleOf(useRouter())
  const [, setClicks] = useState(0)
  const open = toggle.open ?? inMail
  const id = useId()
  return <>
    <div className="le-nav-row">{children}{accounts.length > 0 && <IconButton icon={open ? 'chevron-down' : 'chevron-right'} label={open ? texts.shell.hideFolders : texts.shell.showFolders} aria-expanded={open} aria-controls={open ? id : undefined} onClick={() => { toggle.open = !open; setClicks(count => count + 1) }} />}</div>
    {open && accounts.length > 0 && <FolderList id={id} accounts={accounts} />}
  </>
}

function FolderList({ id, accounts }: { id: string; accounts: AccountSummaryOut[] }) {
  const { texts, locale } = useI18n()
  const account = useLocation({ select: location => location.search.account as string[] | undefined })
  const app = useQuery(foldersQuery())
  // An account whose provider cannot move mail has no folders to list.
  const movable = accounts.filter(account => account.action_capabilities?.move !== false)
  const provider = useQueries({ queries: movable.map(account => providerFoldersQuery(account.id)) })
  const folders = sortDestinations(app.data ?? [], locale).filter(row => row.kind === 'folder' && row.id)
  const groups = providerFolderGroups(movable, provider.map(query => query.data), texts.inbox.unnamedProviderFolder)
  const loading = app.isPending || provider.some(query => query.isPending)
  const failed = app.isError || provider.some(query => query.isError)
  const row = (name: string) => <><Icon name="folder" size="sm" /><span className="le-nav-sub-name">{name}</span></>
  return <div id={id} className="le-nav-folders">
    {builtInMailFolders.map(folder => <Link key={folder} to="/mail" search={{ folder, account }} className="le-nav-item le-nav-sub">{row(texts.inbox.folders[folder])}</Link>)}
    {folders.map(folder => <Link key={folder.id} to="/mail" search={{ app_folder: folder.id }} className="le-nav-item le-nav-sub">{row(folder.name)}</Link>)}
    {groups.map(group => <div key={group.accountId} role="group" aria-label={group.accountLabel}>
      <div className="le-side-label" aria-hidden="true">{group.accountLabel}</div>
      {group.folders.map(folder => <Link key={folder.key} to="/mail" search={{ account: [group.accountId], provider_folder: folder.key }} className="le-nav-item le-nav-sub">{row(folder.name)}</Link>)}
    </div>)}
    {loading ? <p className="le-muted le-nav-empty" role="status">{texts.shell.foldersLoading}</p>
      : failed ? <p className="le-muted le-nav-empty" role="status">{texts.shell.foldersError}</p>
      : null}
  </div>
}
