import { useQueryClient } from '@tanstack/react-query'
import { useState } from 'react'
import { mailFilingAssign } from '../api/generated/sdk.gen'
import type { MailFolder } from '../api/generated/types.gen'
import { unwrap } from '../api/unwrap'
import { Notice } from '../ds'
import { useI18n } from '../i18n/I18n'
import { FilingTags } from './FilingTags'
import { filingQueryKeys, useFilingUndo, type FilingState } from './useFilingUndo'

export function RemovableFilingTags({ message, destinations }: { message: FilingState; destinations: MailFolder[] }) {
  const { texts } = useI18n(), t = texts.mailFiling
  const client = useQueryClient(), offerUndo = useFilingUndo()
  const [busy, setBusy] = useState(false), [error, setError] = useState(false)
  const remove = async (row: MailFolder) => {
    if (busy) return
    setBusy(true); setError(false)
    try {
      const change = row.kind === 'folder' ? { folder_id: null } : { remove_labels: [row.id!] }
      await unwrap(mailFilingAssign({ body: { message_ids: [message.id], ...change }, throwOnError: true }))
      offerUndo([message.id], [message], change, row.kind === 'folder' ? t.removedFromFolder : t.labelRemoved(row.name!))
      for (const key of filingQueryKeys) void client.invalidateQueries({ queryKey: [key] })
    } catch { setError(true) } finally { setBusy(false) }
  }
  return <><FilingTags folderId={message.app_folder_id} labelIds={message.app_label_ids} destinations={destinations} onRemove={row => { void remove(row) }} disabled={busy} />{error && <Notice tone="danger">{t.error}</Notice>}</>
}
