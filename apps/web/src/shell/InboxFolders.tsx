import { useId, useState, type ReactNode, useMemo } from 'react'
import { useQueries, useQuery } from '@tanstack/react-query'
import { Link, useLocation, useRouter, type AnyRouter } from '@tanstack/react-router'
import { mailNavigationAccountQuery, mailNavigationUnreadQuery } from '../api/queries'
import type { AccountNavigationOut, AccountSummaryOut, NavigationNode } from '../api/generated/types.gen'
import { Icon, IconButton } from '../ds'
import { useI18n } from '../i18n/I18n'
import { sortDestinations } from '../mail/filingOrder'
import { builtInMailFolders, type InboxSearch } from '../mail/filters'
import { foldersQuery } from '../settings/mailQueries'

const isMail = (path: string) => path.startsWith('/mail')
// The owner's toggle, kept beside the router: the phone drawer unmounts the sidebar each time it
// closes. It holds until the mail view is entered or left; there the default applies again.
type Expansion = { open?: boolean; nodes: Map<string, boolean> }
const toggles = new WeakMap<AnyRouter, Expansion>()
function toggleOf(router: AnyRouter) {
  let toggle = toggles.get(router)
  if (!toggle) {
    const created: Expansion = { nodes: new Map() }
    toggles.set(router, toggle = created)
    router.subscribe('onBeforeLoad', ({ fromLocation, toLocation }) => {
      if (fromLocation && isMail(fromLocation.pathname) !== isMail(toLocation.pathname)) {
        created.open = undefined
        created.nodes.clear()
      }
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
    {open && accounts.length > 0 && <FolderList id={id} accounts={accounts} expanded={toggle.nodes} />}
  </>
}

function NavigationRow({ name, path, count, subtree = false, icon, search, exact = false }: {
  name: string
  path?: string
  count: number | null | undefined
  subtree?: boolean
  icon?: 'tag' | 'folder'
  search?: InboxSearch
  exact?: boolean
}) {
  const { texts, locale } = useI18n()
  const label = count == null ? texts.shell.folderUnreadUnknown : (subtree ? texts.shell.subtreeUnread(count) : texts.shell.unread(count))
  const contents = <>
    {icon && <Icon name={icon} size="sm" />}
    <span className="le-nav-sub-name">{name}</span>
    <span className="le-nav-count le-num" title={label}>
      {!search && <span className="le-sr">{label}</span>}
      <span aria-hidden="true">{count == null ? '—' : count.toLocaleString(locale)}</span>
    </span>
  </>
  return search
    ? <Link to="/mail" search={search} activeOptions={{ exact }} className="le-nav-item le-nav-sub" title={path} aria-label={`${name} ${label}`}>{contents}</Link>
    : <div className="le-nav-item le-nav-sub" title={path}>{contents}</div>
}

function FolderToggle({ name, open, controls, onClick }: { name: string; open: boolean; controls: string; onClick: () => void }) {
  const { texts } = useI18n()
  return <IconButton icon={open ? 'chevron-down' : 'chevron-right'}
    label={open ? texts.shell.collapseFolder(name) : texts.shell.expandFolder(name)}
    aria-expanded={open} aria-controls={controls} onClick={onClick} />
}

type TreeState = {
  expanded: Map<string, boolean>
  selectedAncestors: Set<string>
  childrenOf: Map<string | null, NavigationNode[]>
  accountId: string
  known: boolean
  toggle: (key: string, open: boolean) => void
}

function FolderNode({ node, tree, depth }: { node: NavigationNode; tree: TreeState; depth: number }) {
  const id = useId()
  const children = tree.childrenOf.get(node.id) ?? []
  const key = JSON.stringify([tree.accountId, node.id])
  const open = tree.expanded.get(key) ?? tree.selectedAncestors.has(node.id)
  const target = node.target ?? undefined
  const search = { account: [tree.accountId], ...(node.kind === 'label' ? { provider_label: target } : { provider_folder: target }) }
  return <div>
    <div className="le-nav-tree-row" style={{ paddingInlineStart: `calc(var(--space-2) * ${Math.min(depth, 3)})` }}>
      <NavigationRow name={node.name} path={node.path} count={tree.known ? node.unread : null} subtree={children.length > 0}
        icon={node.kind === 'label' ? 'tag' : 'folder'} search={node.target ? search : undefined} />
      {children.length > 0 && <FolderToggle name={node.path} open={open} controls={id} onClick={() => tree.toggle(key, !open)} />}
    </div>
    {children.length > 0 && <div id={id} hidden={!open}>{open && children.map(child => <FolderNode key={child.id} node={child} tree={tree} depth={depth + 1} />)}</div>}
  </div>
}

function AccountFolders({ account, data, pending, failed, search, expanded, toggle }: {
  account: AccountSummaryOut
  data: AccountNavigationOut | undefined
  pending: boolean
  failed: boolean
  search: InboxSearch
  expanded: TreeState['expanded']
  toggle: TreeState['toggle']
}) {
  const { texts, locale } = useI18n()
  const id = useId()
  const name = account.display_name || account.email_address
  const key = JSON.stringify([account.id])
  const open = expanded.get(key) ?? true
  const known = !failed && data?.status === 'ready' && account.state !== 'error' && account.state !== 'auth_expired'
  const { nodes, byId, childrenOf } = useMemo(() => {
    let unnamed = 0
    const order = new Intl.Collator(locale)
    const nodes = (data?.nodes ?? []).map(node => {
      if (node.name) return node
      const name = texts.inbox.unnamedProviderFolder(++unnamed)
      return { ...node, name, path: name }
    }).sort((a, b) => order.compare(a.name, b.name))
    const byId = new Map(nodes.map(node => [node.id, node]))
    const childrenOf: TreeState['childrenOf'] = new Map()
    for (const node of nodes) {
      const parent = node.parent_id && byId.has(node.parent_id) ? node.parent_id : null
      const siblings = childrenOf.get(parent) ?? []
      siblings.push(node)
      childrenOf.set(parent, siblings)
    }
    return { nodes, byId, childrenOf }
  }, [data?.nodes, locale, texts.inbox.unnamedProviderFolder])
  const selectedAncestors = new Set<string>()
  if (search.account?.length === 1 && search.account[0] === account.id) {
    let parent = nodes.find(node => node.target === (node.kind === 'label' ? search.provider_label : search.provider_folder))?.parent_id
    while (parent && !selectedAncestors.has(parent)) {
      selectedAncestors.add(parent)
      parent = byId.get(parent)?.parent_id
    }
  }
  const tree = { expanded, selectedAncestors, childrenOf, accountId: account.id, known, toggle }
  const roots = childrenOf.get(null) ?? []
  const status = pending ? texts.shell.foldersLoading
    : failed || data?.status === 'partial' ? texts.shell.foldersError
    : data?.status === 'unsupported' ? texts.shell.foldersUnsupported
    : roots.length === 0 ? texts.shell.foldersEmpty : undefined
  return <div role="group" aria-label={name}>
    <div className="le-nav-tree-row">
      <NavigationRow name={name} path={name} count={known ? data.unread : null} subtree search={{ account: [account.id] }} exact />
      <FolderToggle name={name} open={open} controls={id} onClick={() => toggle(key, !open)} />
    </div>
    <div id={id} hidden={!open}>{open && <>
      {roots.map(node => <FolderNode key={node.id} node={node} tree={tree} depth={1} />)}
      {status && <p className="le-muted le-nav-empty" role="status">{status}</p>}
    </>}</div>
  </div>
}

function FolderList({ id, accounts, expanded }: { id: string; accounts: AccountSummaryOut[]; expanded: TreeState['expanded'] }) {
  const { texts, locale } = useI18n()
  const search = useLocation({ select: location => location.search }) as InboxSearch
  const app = useQuery(foldersQuery())
  const local = useQuery(mailNavigationUnreadQuery())
  const provider = useQueries({ queries: accounts.map(account => mailNavigationAccountQuery(account.id)) })
  const [, setClicks] = useState(0)
  const toggle: TreeState['toggle'] = (key, open) => {
    expanded.set(key, open)
    setClicks(count => count + 1)
  }
  const folders = sortDestinations(app.data ?? [], locale).flatMap(row => row.kind === 'folder' && row.id ? [{ id: row.id, name: row.name }] : [])
  const scopedAccounts = search.account?.length ? accounts.filter(account => search.account?.includes(account.id)) : accounts
  const counts = local.isError ? undefined : local.data
  const known = (account: AccountSummaryOut) => Boolean(account.last_sync_at && account.state !== 'error' && account.state !== 'auth_expired' && counts?.accounts[account.id])
  return <div id={id} className="le-nav-folders">
    {builtInMailFolders.map(folder => {
      const count = counts && scopedAccounts.every(known) ? scopedAccounts.reduce((total, account) => total + (counts.accounts[account.id]?.[folder] ?? 0), 0) : null
      return <NavigationRow key={folder} name={texts.inbox.folders[folder]} icon="folder" count={count} search={{ folder, account: search.account }} />
    })}
    {folders.map(folder => <NavigationRow key={folder.id} name={folder.name} icon="folder"
      count={counts && accounts.every(known) ? counts.app[folder.id] ?? 0 : null} search={{ app_folder: folder.id }} />)}
    {app.isPending || app.isError ? <p className="le-muted le-nav-empty" role="status">{app.isPending ? texts.shell.foldersLoading : texts.shell.foldersError}</p> : null}
    {accounts.map((account, index) => {
      const query = provider[index]!
      return <AccountFolders key={account.id} account={account} data={query.data} pending={query.isPending} failed={query.isError} search={search} expanded={expanded} toggle={toggle} />
    })}
  </div>
}
