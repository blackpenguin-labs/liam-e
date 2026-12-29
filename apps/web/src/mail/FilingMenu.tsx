// i18n-exempt: API keys and query keys.
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { useEffect, useState } from 'react'
import { mailFilingAssign } from '../api/generated/sdk.gen'
import type { FilingIn, MessageListItemOut } from '../api/generated/types.gen'
import { unwrap } from '../api/unwrap'
import { Button, IconButton, Menu, Notice, Tooltip, type MenuItem } from '../ds'
import { useI18n } from '../i18n/I18n'
import { useFilingUndo } from './useFilingUndo'
import { foldersQuery } from '../settings/mailQueries'
import { sortDestinations } from './filingOrder'
import { shortcutHint } from './inboxShortcuts'

export type FilingRequest = { kind: 'folder' | 'label'; serial: number }
// `create` adds the opened mail's „Neu“ group (new folder, label or rule) below the destinations, so one menu files.
export function FilingMenu({ ids, messages = [], onDone, compact = false, iconSize = 'lg', request, showShortcuts = false, create = [] }: { ids: string[]; messages?: MessageListItemOut[]; onDone?: () => void; compact?: boolean; iconSize?: 'md' | 'lg'; request?: FilingRequest; showShortcuts?: boolean; create?: MenuItem[] }) {
  const { texts, locale } = useI18n(), t = texts.mailFiling
  const query = useQuery(foldersQuery()), client = useQueryClient(), offerUndo = useFilingUndo()
  const [busy, setBusy] = useState(false), [error, setError] = useState(false), [done, setDone] = useState(false)
  const [mode, setMode] = useState<'all' | 'folder' | 'label'>('all')
  useEffect(() => { if (request) setMode(request.kind) }, [request])
  const assign = async (change: Omit<FilingIn, 'message_ids'>, text: string) => {
    if (!ids.length || busy) return
    setBusy(true); setError(false); setDone(false)
    try {
      await unwrap(mailFilingAssign({ body: { message_ids: ids, ...change }, throwOnError: true }))
      void client.invalidateQueries({ queryKey: ['messages'] }); void client.invalidateQueries({ queryKey: ['message'] }); void client.invalidateQueries({ queryKey: ['summary'] }); void client.invalidateQueries({ queryKey: ['mail-quick-actions'] })
      setDone(true)
      offerUndo(ids, messages, change, text)
      onDone?.()
    } catch { setError(true) } finally { setBusy(false) }
  }
  const rows = sortDestinations(query.data ?? [], locale)
  const hasState = messages.length === ids.length && ids.length > 0
  const allInFolder = (id: string | null) => hasState && messages.every(mail => (mail.app_folder_id ?? null) === id)
  const labelCount = (id: string) => messages.filter(mail => (mail.app_label_ids ?? []).includes(id)).length
  const shortcuts = `${shortcutHint('folder', locale)} / ${shortcutHint('label', locale)}`
  const header = showShortcuts ? <div className="le-filing-shortcuts"><span>{texts.mailShortcuts.folder} <kbd>{shortcutHint('folder', locale)}</kbd></span><span>{texts.mailShortcuts.label} <kbd>{shortcutHint('label', locale)}</kbd></span></div> : undefined
  const items: MenuItem[] = [
    ...(mode !== 'label' ? [{ label: t.clearFolder, checked: hasState ? allInFolder(null) : undefined, onSelect: () => { void assign({ folder_id: null }, t.removedFromFolder) } }] : []),
    ...rows.filter(row => mode !== 'label' && row.kind === 'folder' && row.id).map(row => ({ label: `${t.folder}: ${row.name}`, icon: 'folder' as const, checked: hasState ? allInFolder(row.id!) : undefined, onSelect: () => { void assign({ folder_id: row.id }, t.movedToFolder(row.name!)) } })),
    ...rows.filter(row => mode !== 'folder' && row.kind === 'label' && row.id).map(row => {
      const count = labelCount(row.id!), all = hasState && count === ids.length
      return { label: `${t.label}: ${count > 0 && !all ? t.someLabel(row.name) : row.name}`, icon: 'tag' as const, checked: hasState ? count > 0 && !all ? 'mixed' as const : all : undefined, checkable: 'checkbox' as const, disabled: mode === 'label' && all, hint: all ? mode === 'label' ? t.alreadyApplied : t.chooseToRemove : undefined,
        onSelect: () => { void (all && mode === 'all' ? assign({ remove_labels: [row.id!] }, t.labelRemoved(row.name!)) : assign({ add_labels: [row.id!] }, t.labelAdded(row.name!))) } }
    }),
  ]
  // Creating stays reachable while the destinations load or fail; their group joins once they are there.
  const groups = create.length && mode === 'all' ? [...(query.data ? [{ label: t.filters, items }] : []), { label: t.createGroup, items: create }] : undefined
  const disabled = !ids.length || busy || (!groups && (query.isPending || query.isError))
  return <><Menu skipDisabled={mode === 'label'} header={header} openRequest={request?.serial} onOpen={() => setMode('all')} trigger={props => compact ? <IconButton {...props} icon="folder" label={t.file} shortcut={showShortcuts ? shortcuts : undefined} size={iconSize} disabled={disabled} /> : <Tooltip content={showShortcuts ? `${t.file} (${shortcuts})` : t.file}><Button {...props} variant="secondary" disabled={disabled}>{t.file}</Button></Tooltip>} groups={groups} items={groups ? undefined : items} />{error && <Notice tone="danger">{t.error}</Notice>}{done && <span role="status" className="le-sr">{t.done}</span>}</>
}
