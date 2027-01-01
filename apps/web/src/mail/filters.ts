import { z } from 'zod'
import type { MailMessagesListData } from '../api/generated/types.gen'

const MAIL_SEARCH_MAX_LENGTH = 500
// The API counts Unicode code points. HTML maxLength counts UTF-16 code units.
export const limitMailSearch = (value: string): string =>
  Array.from(value).slice(0, MAIL_SEARCH_MAX_LENGTH).join('')

export const builtInMailFolders = ['SENT', 'ARCHIVE', 'SPAM', 'TRASH'] as const
export type BuiltInMailFolder = typeof builtInMailFolders[number]

export const inboxSearchSchema = z.object({
  account: z.array(z.string()).optional().catch(undefined),
  unread: z.boolean().optional().catch(undefined),
  important: z.boolean().optional().catch(undefined),
  attachments: z.boolean().optional().catch(undefined),
  q: z.string().transform(limitMailSearch).optional().catch(undefined),
  folder: z.enum(builtInMailFolders).optional().catch(undefined),
  app_folder: z.string().optional().catch(undefined),
  app_label: z.string().optional().catch(undefined),
  // The key of a named provider folder (PROVIDER:…); folder keys are only unique per account,
  // so the view always sets the account filter together with it.
  provider_folder: z.string().optional().catch(undefined),
  provider_label: z.string().regex(/^Label_[0-9]+$/u).max(128).optional().catch(undefined),
})
export type InboxSearch = z.infer<typeof inboxSearchSchema>

export function hasActiveFilters(search: InboxSearch): boolean {
  return Boolean(search.account?.length || search.unread || search.important || search.attachments || search.q?.trim() || search.app_folder || search.app_label || search.provider_folder || search.provider_label || search.folder)
}

export function toMessageFilters(search: InboxSearch): Omit<NonNullable<MailMessagesListData['query']>, 'cursor'> {
  const q = search.q?.trim()
  return {
    ...(search.account?.length ? { account_id: search.account } : {}),
    ...(search.unread ? { unread: true } : {}),
    ...(search.important ? { important: true } : {}),
    ...(search.attachments ? { attachments: true } : {}),
    ...(q ? { q } : {}),
    ...(search.app_folder ? { app_folder_id: search.app_folder } : {}),
    ...(search.app_label ? { app_label_id: search.app_label } : {}),
    ...(search.provider_label ? { provider_label_id: search.provider_label } : {}),
    ...(search.folder || search.provider_folder ? { folder: search.folder ?? search.provider_folder } : {}),
  }
}
