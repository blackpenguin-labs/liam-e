import { useQueries, useQuery } from '@tanstack/react-query'
import { useSearch } from '@tanstack/react-router'
import { providerFoldersQuery, summaryQuery } from '../api/queries'
import type { MailFolder, NamedProviderFolderOut } from '../api/generated/types.gen'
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
  folders: NamedProviderFolderOut[]
}

type AccountLike = { id: string; display_name: string; email_address: string }

// Named provider folders are read live per account; an account without folder support contributes
// no group, so it shows no folder list.
export function providerFolderGroups(accounts: AccountLike[], folderData: (NamedProviderFolderOut[] | undefined)[], unnamed: (number: number) => string): ProviderFolderGroup[] {
  return accounts.map((account, index) => {
    let unavailable = 0
    const folders = (folderData[index] ?? []).map(folder => folder.name ? folder : { ...folder, name: unnamed(++unavailable) })
    return { accountId: account.id, accountLabel: account.display_name || account.email_address, folders }
  }).filter(group => group.folders.length > 0)
}

// Folder keys are only unique per account: the selection matches account and key together, so two
// accounts with the same mailbox name are not confused.
export function findSelectedProviderFolder(groups: ProviderFolderGroup[], search: InboxSearch): { group: ProviderFolderGroup; folder: NamedProviderFolderOut } | undefined {
  if (search.folder) return undefined
  const group = groups.find(candidate => candidate.accountId === search.account?.[0] && candidate.folders.some(folder => folder.key === search.provider_folder))
  const folder = group?.folders.find(candidate => candidate.key === search.provider_folder)
  return group && folder ? { group, folder } : undefined
}

export function destinationName(row: { kind: string; name: string }, texts: HeadingTexts): string {
  return `${row.kind === 'folder' ? texts.mailFiling.folder : texts.mailFiling.label}: ${row.name}`
}

// The desktop list and the phone header both name the selected folder or app destination.
export function inboxHeading(search: InboxSearch, groups: ProviderFolderGroup[], destinations: MailFolder[] | undefined, texts: HeadingTexts): string {
  if (search.folder) return texts.inbox.folders[search.folder]
  const selected = findSelectedProviderFolder(groups, search)
  if (selected) return selected.folder.name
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
    queries: accounts.map(account => ({ ...providerFoldersQuery(account.id), enabled: active && Boolean(search.provider_folder) && account.id === accountId })),
  })
  const groups = providerFolderGroups(accounts, folderQueries.map(query => query.data), texts.inbox.unnamedProviderFolder)
  const destinations = useQuery({ ...foldersQuery(), enabled: active && Boolean(search.app_folder || search.app_label) })
  return inboxHeading(search, groups, destinations.data, texts)
}
