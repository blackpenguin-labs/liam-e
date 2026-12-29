import { useQuery, useQueryClient } from '@tanstack/react-query'
import { useState } from 'react'
import { mailFilingAssign, mailFilingQuickActions } from '../api/generated/sdk.gen'
import { unwrap } from '../api/unwrap'
import { Button, Notice, Tooltip } from '../ds'
import { useI18n } from '../i18n/I18n'
import { useBreakpoint } from '../shell/useBreakpoint'
import { sortDestinations } from './filingOrder'
import { filingQueryKeys, useFilingUndo, type FilingState } from './useFilingUndo'

export const quickActionsQuery = () => ({ queryKey: ['mail-quick-actions'], queryFn: () => unwrap(mailFilingQuickActions({ throwOnError: true })), staleTime: 30_000, refetchOnWindowFocus: 'always' as const })

export function useQuickActions(messages: FilingState[], onSuccess?: () => void) {
  const { texts, locale } = useI18n(), t = texts.mailFiling
  const client = useQueryClient(), query = useQuery(quickActionsQuery()), breakpoint = useBreakpoint(), offerUndo = useFilingUndo()
  const [busy, setBusy] = useState(false), [error, setError] = useState(false)
  const rows = query.data ?? []
  const order = new Map(sortDestinations(rows.map(row => row.destination), locale).map((row, index) => [row.id, index]))
  const actions = [...rows].filter(({ destination }) => destination.id && messages.length > 0 && !messages.some(message => destination.kind === 'folder' ? message.app_folder_id === destination.id : message.app_label_ids?.includes(destination.id!)))
    .sort((a, b) => b.score - a.score || (order.get(a.destination.id) ?? 0) - (order.get(b.destination.id) ?? 0))
    .slice(0, breakpoint === 'mobile' ? 2 : breakpoint === 'tablet' ? 3 : 5)
  const file = async (id: string, kind: string) => {
    if (busy || !messages.length) return
    setBusy(true); setError(false)
    try {
      const ids = messages.map(message => message.id), name = rows.find(row => row.destination.id === id)?.destination.name ?? ''
      const change = kind === 'folder' ? { folder_id: id } : { add_labels: [id] }
      await unwrap(mailFilingAssign({ body: { message_ids: ids, ...change }, throwOnError: true }))
      offerUndo(ids, messages, change, kind === 'folder' ? t.movedToFolder(name) : t.labelAdded(name))
      onSuccess?.()
      for (const key of filingQueryKeys) void client.invalidateQueries({ queryKey: [key] })
    } catch { setError(true); void client.invalidateQueries({ queryKey: ['mail-quick-actions'] }) } finally { setBusy(false) }
  }
  return { actions, file, busy, error, setError, query, t, texts }
}

// `labelled` shows „Schnell zuordnen“ before the buttons where they stand beside the filing tags (opened mail).
export function QuickActions({ messageId, messages, showEmpty = false, onSuccess, limit, labelled = false }: { messageId?: string; messages?: FilingState[]; showEmpty?: boolean; onSuccess?: () => void; limit?: number; labelled?: boolean }) {
  const { actions, file, busy, error, setError, query, t, texts } = useQuickActions(messages ?? (messageId ? [{ id: messageId }] : []), onSuccess)
  if (query.isError && !showEmpty && !error && !actions.length) return null
  if (!actions.length && !error && !query.isError) return showEmpty && !query.isPending && !query.data?.length ? <p className="le-hint">{t.quickEmpty}</p> : null
  return <div className="le-quick-actions" role="group" aria-label={t.quickActions}>
    {labelled && actions.length > 0 && <span className="le-quick-label" aria-hidden="true">{t.quickActions}</span>}
    {actions.slice(0, limit).map(({ destination }) => destination.id && <Tooltip key={destination.id} content={destination.name}><Button variant="secondary" icon={destination.kind === 'folder' ? 'folder' : 'tag'} aria-label={`${destination.kind === 'folder' ? t.folder : t.label}: ${destination.name}`} disabled={busy} onClick={event => { event.stopPropagation(); void file(destination.id!, destination.kind) }}><span>{destination.name}</span></Button></Tooltip>)}
    {(error || query.isError) && <Notice tone="danger" action={{ label: texts.chat.retry, onClick: () => { setError(false); void query.refetch() } }}>{t.quickError}</Notice>}
  </div>
}
