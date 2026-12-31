import { useState } from 'react'
import type { MailFolder } from '../api/generated/types.gen'
import { Notice } from '../ds'
import { useI18n } from '../i18n/I18n'
import { FilingTags } from './FilingTags'
import { FilingTimeout, useFilingUndo, type FilingState } from './useFilingUndo'

export function RemovableFilingTags({ message, destinations }: { message: FilingState; destinations: MailFolder[] }) {
  const { texts } = useI18n(), t = texts.mailFiling
  const filing = useFilingUndo()
  const [busy, setBusy] = useState(false), [error, setError] = useState<string>()
  const remove = async (row: MailFolder) => {
    if (busy) return
    setBusy(true); setError(undefined)
    try {
      const change = row.kind === 'folder' ? { folder_id: null } : { remove_labels: [row.id!] }
      await filing.assign([message.id], [message], change, row.kind === 'folder' ? t.removedFromFolder : t.labelRemoved(row.name!))
    } catch (cause) { setError(cause instanceof FilingTimeout ? t.createUnknown : t.error) } finally { setBusy(false) }
  }
  return <><FilingTags folderId={message.app_folder_id} labelIds={message.app_label_ids} destinations={destinations} onRemove={row => { void remove(row) }} disabled={busy} />{error && <Notice tone="danger">{error}</Notice>}</>
}
