import { useQueryClient } from '@tanstack/react-query'
import { mailFilingAssign } from '../api/generated/sdk.gen'
import type { FilingIn, MessageListItemOut } from '../api/generated/types.gen'
import { unwrap } from '../api/unwrap'
import { useFiledNotice } from './useMailActions'

export type FilingState = Pick<MessageListItemOut, 'id' | 'app_folder_id' | 'app_label_ids'>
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

// Call after a filing change succeeded, with the mails as they were before it.
export function useFilingUndo() {
  const client = useQueryClient(), filed = useFiledNotice()
  return (ids: string[], before: FilingState[], change: FilingChange, text: string) => {
    if (!filed || !ids.length) return
    // Without the previous state of every mail there is nothing safe to restore.
    const known = before.length === ids.length
    const steps = known ? revertSteps(before, change) : []
    if (known && !steps.length) return
    filed(ids, text, steps.length ? async () => {
      try {
        for (const body of steps) await unwrap(mailFilingAssign({ body, throwOnError: true }))
      } finally {
        for (const key of filingQueryKeys) void client.invalidateQueries({ queryKey: [key] })
      }
    } : undefined)
  }
}
