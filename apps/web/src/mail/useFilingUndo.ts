import { useQueryClient, type InfiniteData, type QueryClient } from '@tanstack/react-query'
import { mailFilingAssign } from '../api/generated/sdk.gen'
import type { FilingIn, MessageDetailOut, MessageListItemOut, MessagePageOut } from '../api/generated/types.gen'
import { unwrap } from '../api/unwrap'
import { useI18n } from '../i18n/I18n'
import { useFiledNotice } from './useMailActions'

export type FilingState = Pick<MessageListItemOut, 'id' | 'app_folder_id' | 'app_label_ids'> & { subject?: string }
export type FilingChange = Omit<FilingIn, 'message_ids'>

// The requests that bring back the folder and labels the mails had before `change`.
export function revertSteps(before: FilingState[], change: FilingChange): FilingIn[] {
  const steps: FilingIn[] = []
  if (change.folder_id !== undefined) {
    const folders = new Map<string | null, string[]>()
    for (const mail of before) {
      const previous = mail.app_folder_id ?? null
      if (previous !== change.folder_id) folders.set(previous, [...(folders.get(previous) ?? []), mail.id])
    }
    for (const [folder_id, message_ids] of folders) steps.push({ message_ids, folder_id })
  }
  const had = (mail: FilingState, label: string) => mail.app_label_ids?.includes(label) ?? false
  for (const label of change.add_labels ?? []) {
    const message_ids = before.filter(mail => !had(mail, label)).map(mail => mail.id)
    if (message_ids.length) steps.push({ message_ids, remove_labels: [label] })
  }
  for (const label of change.remove_labels ?? []) {
    const message_ids = before.filter(mail => had(mail, label)).map(mail => mail.id)
    if (message_ids.length) steps.push({ message_ids, add_labels: [label] })
  }
  return steps
}

export const filingQueryKeys = ['messages', 'message', 'summary', 'mail-quick-actions'] as const

// The cached mails take the saved change at once: a second change made before the reload
// must see it as its previous state, or its Undo would restore an older one.
async function remember(client: QueryClient, change: FilingIn) {
  await Promise.all([client.cancelQueries({ queryKey: ['messages'] }), client.cancelQueries({ queryKey: ['message'] })])
  const ids = new Set(change.message_ids)
  const apply = <T extends FilingState>(mail: T): T => !ids.has(mail.id) ? mail : {
    ...mail,
    ...(change.folder_id !== undefined && { app_folder_id: change.folder_id }),
    app_label_ids: [...(mail.app_label_ids ?? []).filter(label => !change.remove_labels?.includes(label) && !change.add_labels?.includes(label)), ...(change.add_labels ?? [])],
  }
  client.setQueriesData<InfiniteData<MessagePageOut>>({ queryKey: ['messages'] }, data => data && ({ ...data, pages: data.pages.map(page => ({ ...page, items: page.items.map(apply) })) }))
  client.setQueriesData<MessageDetailOut>({ queryKey: ['message'] }, data => data && apply(data))
  for (const key of filingQueryKeys) void client.invalidateQueries({ queryKey: [key] })
}

// Call after a filing change succeeded, with the mails as they were before it.
export function useFilingUndo() {
  const client = useQueryClient(), filed = useFiledNotice(), { texts } = useI18n()
  return (ids: string[], before: FilingState[], change: FilingChange, text: string) => {
    void remember(client, { message_ids: ids, ...change })
    if (!filed || !ids.length) return
    // Without the previous state of every mail there is nothing safe to restore.
    const known = before.length === ids.length
    const steps = known ? revertSteps(before, change) : []
    if (known && !steps.length) return
    // Several Undo entries stand side by side in the menu, so each one names its mails.
    const subject = ids.length === 1 ? before[0]?.subject : undefined
    const label = ids.length > 1 ? `${text.replace(/\.$/, '')} (${ids.length})` : subject ? `${text.replace(/\.$/, '')}: ${subject}` : text
    filed(ids, text, label, steps.length ? async () => {
      // One refused step, for example a folder deleted meanwhile, must not keep the others.
      let failed = false
      for (const body of steps) {
        try {
          await unwrap(mailFilingAssign({ body, throwOnError: true }))
          await remember(client, body)
        } catch { failed = true }
      }
      if (failed) {
        for (const key of filingQueryKeys) void client.invalidateQueries({ queryKey: [key] })
        throw new Error(texts.mailFiling.undoFailed)
      }
    } : undefined)
  }
}
