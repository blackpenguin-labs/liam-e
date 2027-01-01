import { useQueries, useQuery } from '@tanstack/react-query'
import { useSearch } from '@tanstack/react-router'
import { mailNavigationAccountQuery, summaryQuery } from '../api/queries'
import type { MailFolder, AccountNavigationOut, NavigationNode } from '../api/generated/types.gen'
import { foldersQuery } from '../settings/mailQueries'
import { useI18n } from '../i18n/I18n'
import type { BuiltInMailFolder, InboxSearch } from './filters'

// The texts the shared inbox heading needs; both the desktop list and the phone header render it.
export type HeadingTexts = {
  inbox: { title: string; folders: Record<BuiltInMailFolder, string> }
  mailFiling: { folder: string; label: string }
}

export type ProviderFolderGroup = {
  accountId: string
  accountLabel: string
  folders: NavigationNode[]
}

type AccountLike = { id: string; display_name: string; email_address: string }

// Destination keys are only unique within one account and one kind.
export function providerFolderGroups(accounts: AccountLike[], data: (AccountNavigationOut | undefined)[], unnamed: (number: number) => string): ProviderFolderGroup[] {
  return accounts.map((account, index) => {
    let unavailable = 0
    const folders = (data[index]?.nodes ?? []).filter(node => node.target).map(node => node.path ? node : { ...node, path: unnamed(++unavailable) })
    return { accountId: account.id, accountLabel: account.display_name || account.email_address, folders }
  }).filter(group => group.folders.length > 0)
}

export function findSelectedProviderFolder(groups: ProviderFolderGroup[], search: InboxSearch): { group: ProviderFolderGroup; folder: NavigationNode } | undefined {
  if (search.folder || search.account?.length !== 1) return undefined
  const group = groups.find(candidate => candidate.accountId === search.account?.[0])
  const folder = group?.folders.find(candidate => candidate.target === (candidate.kind === 'label' ? search.provider_label : search.provider_folder))
  return group && folder ? { group, folder } : undefined
}

export function destinationName(row: { kind: string; name: string }, texts: HeadingTexts): string {
  return `${row.kind === 'folder' ? texts.mailFiling.folder : texts.mailFiling.label}: ${row.name}`
}

// The desktop list and the phone header both name the selected folder or app destination.
export function inboxHeading(search: InboxSearch, groups: ProviderFolderGroup[], destinations: MailFolder[] | undefined, texts: HeadingTexts): string {
  if (search.folder) return texts.inbox.folders[search.folder]
  const selected = findSelectedProviderFolder(groups, search)
  if (selected) return selected.folder.path
  const destination = destinations?.find(row => row.id === (search.app_folder ?? search.app_label))
  return destination ? destinationName(destination, texts) : texts.inbox.title
}

// The heading for the phone header on /mail, with the same logic as the desktop list. While
// inactive (other pages) no mail queries fire; the summary query is shared with the shell.
export function useInboxHeading(active: boolean): string {
  const { texts } = useI18n()
  const search = useSearch({ strict: false }) as InboxSearch
  const accounts = useQuery({ ...summaryQuery(), enabled: active }).data?.accounts ?? []
  const accountId = search.account?.[0]
  const folderQueries = useQueries({
    queries: accounts.map(account => ({ ...mailNavigationAccountQuery(account.id), enabled: active && Boolean(search.provider_folder || search.provider_label) && account.id === accountId })),
  })
  const groups = providerFolderGroups(accounts, folderQueries.map(query => query.data), texts.inbox.unnamedProviderFolder)
  const destinations = useQuery({ ...foldersQuery(), enabled: active && Boolean(search.app_folder || search.app_label) })
  return inboxHeading(search, groups, destinations.data, texts)
}
