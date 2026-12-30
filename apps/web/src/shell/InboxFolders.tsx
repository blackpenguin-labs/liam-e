import { useId, useState, type ReactNode } from 'react'
import { useQueries, useQuery } from '@tanstack/react-query'
import { Link, useLocation } from '@tanstack/react-router'
import { providerFoldersQuery } from '../api/queries'
import type { AccountSummaryOut } from '../api/generated/types.gen'
import { Icon, IconButton } from '../ds'
import { useI18n } from '../i18n/I18n'
import { sortDestinations } from '../mail/filingOrder'
import { providerFolderGroups } from '../mail/heading'
import { foldersQuery } from '../settings/mailQueries'

// The inbox entry with its folders below (#737), as in other mail clients. Nothing is asked, least
// of all a provider, while the list is closed. It opens by itself in the mail view.
export function InboxFolders({ accounts, children }: { accounts: AccountSummaryOut[]; children: ReactNode }) {
  const { texts } = useI18n()
  const inMail = useLocation({ select: location => location.pathname.startsWith('/mail') })
  // A toggle holds until the owner enters or leaves the mail view; there the default applies again.
  const [toggled, setToggled] = useState<{ inMail: boolean; open?: boolean }>({ inMail })
  if (toggled.inMail !== inMail) setToggled({ inMail })
  const open = (toggled.inMail === inMail ? toggled.open : undefined) ?? inMail
  const id = useId()
  return <>
    <div className="le-nav-row">{children}{accounts.length > 0 && <IconButton icon={open ? 'chevron-down' : 'chevron-right'} label={open ? texts.shell.hideFolders : texts.shell.showFolders} aria-expanded={open} aria-controls={open ? id : undefined} onClick={() => setToggled({ inMail, open: !open })} />}</div>
    {open && accounts.length > 0 && <FolderList id={id} accounts={accounts} />}
  </>
}

function FolderList({ id, accounts }: { id: string; accounts: AccountSummaryOut[] }) {
  const { texts, locale } = useI18n()
  const app = useQuery(foldersQuery())
  // An account whose provider cannot move mail has no folders to list.
  const movable = accounts.filter(account => account.action_capabilities?.move !== false)
  const provider = useQueries({ queries: movable.map(account => providerFoldersQuery(account.id)) })
  const folders = sortDestinations(app.data ?? [], locale).filter(row => row.kind === 'folder' && row.id)
  const groups = providerFolderGroups(movable, provider.map(query => query.data), texts.inbox.unnamedProviderFolder)
  const loading = app.isPending || provider.some(query => query.isPending)
  const row = (name: string) => <><Icon name="folder" size="sm" /><span className="le-nav-sub-name">{name}</span></>
  return <div id={id} className="le-nav-folders">
    {folders.map(folder => <Link key={folder.id} to="/mail" search={{ app_folder: folder.id }} className="le-nav-item le-nav-sub">{row(folder.name)}</Link>)}
    {groups.map(group => <div key={group.accountId} role="group" aria-label={group.accountLabel}>
      <div className="le-side-label" aria-hidden="true">{group.accountLabel}</div>
      {group.folders.map(folder => <Link key={folder.key} to="/mail" search={{ account: [group.accountId], provider_folder: folder.key }} className="le-nav-item le-nav-sub">{row(folder.name)}</Link>)}
    </div>)}
    {!loading && !folders.length && !groups.length && <p className="le-muted le-nav-empty">{app.isError ? texts.mailFiling.error : texts.shell.noFolders}</p>}
  </div>
}
