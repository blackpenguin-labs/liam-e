import { useQueryClient, type InfiniteData, type QueryKey } from '@tanstack/react-query'
import { createContext, createElement, useContext, useEffect, useRef, useState, type ReactNode } from 'react'
import { mailActionsUndo, mailMessageAction, mailMessagesBulkAction } from '../api/generated/sdk.gen'
import type { MailSummaryOut, MessageDetailOut, MessageListItemOut, MessagePageOut } from '../api/generated/types.gen'
import { useI18n } from '../i18n/I18n'
import { errorCode } from '../api/unwrap'
import { useBreakpoint } from '../shell/useBreakpoint'
import { z } from 'zod'

export type Clock = { now(): number; setTimeout(fn: () => void, ms: number): ReturnType<typeof setTimeout>; clearTimeout(id: ReturnType<typeof setTimeout>): void }
const systemClock: Clock = { now: () => Date.now(), setTimeout: (fn, ms) => setTimeout(fn, ms), clearTimeout: id => clearTimeout(id) }
type Removal = 'archive' | 'trash' | 'spam'
type BulkKind = Removal | 'mark_read' | 'mark_unread'
type Kind = BulkKind | 'flag' | 'unflag'
// The message field a non-removing action changes, and the value it gets.
const changed = (kind: Kind): { is_flagged: boolean } | { is_read: boolean } =>
  kind === 'flag' || kind === 'unflag' ? { is_flagged: kind === 'flag' } : { is_read: kind === 'mark_read' }
const removes = (kind: Kind | 'remove'): kind is Removal => kind === 'archive' || kind === 'trash' || kind === 'spam'
type MailNotice = { tone: 'success' | 'danger'; text: string; wrap: boolean }
type Retry = { label: string; resume: (onAdmitted: () => void) => void }
type RetryNotice = { id: number; text: string; label: string; retry: () => void }
type Change = { key: QueryKey; page: number; index: number; row: MessageListItemOut }
type GroupItem = { actionId: string; messageId: string; changes: Change[]; previousRead?: boolean; subject?: string }
type Entry = { actionId: string; messageId: string; partial?: boolean; wrap?: boolean; text: string; label: string; deadline: number; pending: boolean }
type ActionEntry = Entry & GroupItem & { kind: Kind; group?: GroupItem[]; revert?: undefined }
// Filing has no action record on the server: its Undo writes the previous folder and labels back.
type FilingEntry = Entry & { messageIds: string[]; revert: (isCurrent: () => boolean) => Promise<void> }
export type UndoEntry = ActionEntry | FilingEntry
const LIMIT = 20
const rateLimit = z.object({ detail: z.object({ retryable: z.literal(true) }) })
const partialFolder = z.object({ detail: z.object({ folder: z.enum(['INBOX', 'TRASH', 'ARCHIVE', 'SPAM']), reconciled: z.boolean().optional() }) })
const inFolder = ({ key }: Change, folder: string) => {
  const filters = key[1]
  if (filters && typeof filters === 'object' && 'provider_label_id' in filters) return folder === 'INBOX' || folder === 'ARCHIVE'
  const listedFolder = filters && typeof filters === 'object' && 'folder' in filters ? filters.folder : 'INBOX'
  return (listedFolder ?? 'INBOX') === folder
}
// A provider can stop responding; release the queue after fifteen seconds.
const UNDO_TIMEOUT_MS = 15_000

export function useMailActions({ clock = systemClock }: { clock?: Clock } = {}) {
  const { texts } = useI18n()
  const client = useQueryClient()
  const breakpoint = useBreakpoint()
  const [entries, setEntries] = useState<UndoEntry[]>([])
  const entriesRef = useRef<UndoEntry[]>([])
  const [notice, setNotice] = useState<MailNotice | null>(null)
  const [retryNotices, setRetryNotices] = useState<RetryNotice[]>([])
  const retryCount = useRef(0)
  const dismissRetryNotice = (id: number) => setRetryNotices(current => current.filter(item => item.id !== id))
  const [permissionNotice, setPermissionNotice] = useState<string | null>(null)
  const dismissPermissionNotice = () => setPermissionNotice(null)
  const timer = useRef<ReturnType<typeof setTimeout> | undefined>(undefined)
  const noticeTimer = useRef<ReturnType<typeof setTimeout> | undefined>(undefined)
  const reservations = useRef(0)
  const [reserved, setReserved] = useState(0)
  const pending = useRef(0)
  const queues = useRef(new Map<string, Promise<unknown>>())
  const [, setQueueVersion] = useState(0)
  const reconcile = useRef(false)
  const refreshNavigation = useRef(false)
  const settle = () => {
    if (--pending.current !== 0) return
    if (refreshNavigation.current) {
      refreshNavigation.current = false
      void client.invalidateQueries({ queryKey: ['mail-navigation'] })
    }
    if (reconcile.current) {
      reconcile.current = false
      void client.invalidateQueries({ queryKey: ['messages'] })
    }
  }
  const schedule = (next: UndoEntry[]) => {
    if (timer.current !== undefined) clock.clearTimeout(timer.current)
    timer.current = undefined
    const deadlines = next.filter(entry => !entry.pending).map(entry => entry.deadline)
    if (deadlines.length) timer.current = clock.setTimeout(() => {
      timer.current = undefined
      publish(entriesRef.current.filter(entry => entry.pending || entry.deadline > clock.now()))
    }, Math.max(0, Math.min(...deadlines) - clock.now()))
  }
  const publish = (next: UndoEntry[]) => {
    entriesRef.current = next
    setEntries(next)
    schedule(next)
  }
  const notify = (text: string, tone: 'danger' | 'success' = 'danger', wrap = false, retry?: Retry) => {
    if (retry) {
      const id = ++retryCount.current
      setRetryNotices(current => [...current, { id, text, label: retry.label, retry: () => retry.resume(() => dismissRetryNotice(id)) }])
      return
    }
    setNotice({ text, tone, wrap })
    if (noticeTimer.current !== undefined) clock.clearTimeout(noticeTimer.current)
    noticeTimer.current = clock.setTimeout(() => { noticeTimer.current = undefined; setNotice(null) }, 10_000)
  }
  const notifyPermission = () => setPermissionNotice(texts.errors.provider_permission_missing)
  useEffect(() => () => {
    if (timer.current !== undefined) clock.clearTimeout(timer.current)
    if (noticeTimer.current !== undefined) clock.clearTimeout(noticeTimer.current)
  }, [clock])
  const restore = (changes: Change[], removal: boolean, flag = false) => {
    for (const { key, page, index, row } of changes) {
      client.setQueryData<InfiniteData<MessagePageOut>>(key, data => {
        if (!data) return data
        if (removal && data.pages.some(p => p.items.some(item => item.id === row.id))) return data
        return { ...data, pages: data.pages.map((p, i) => {
          if (removal && i === page) {
            const items = [...p.items]
            items.splice(Math.min(index, items.length), 0, row)
            return { ...p, items }
          }
          return removal ? p : { ...p, items: p.items.map(item => item.id === row.id ? { ...item, ...(flag ? { is_flagged: row.is_flagged } : { is_read: row.is_read }) } : item) }
        }) }
      })
    }
  }
  const update = (id: string, kind: Kind | 'remove') => {
    client.setQueriesData<InfiniteData<MessagePageOut>>({ queryKey: ['messages'] }, data => data && ({
      ...data, pages: data.pages.map(page => ({ ...page, items: removes(kind) || kind === 'remove'
        ? page.items.filter(item => item.id !== id)
        : page.items.map(item => item.id === id ? { ...item, ...changed(kind) } : item) })),
    }))
  }
  // Both mutations and undo share the per-message queue. Reserve capacity before enqueueing.
  const enqueue = <T,>(id: string, execute: () => Promise<T>): Promise<T> => {
    const previous = queues.current.get(id)
    const work = previous ? previous.catch(() => {}).then(execute) : execute()
    queues.current.set(id, work)
    setQueueVersion(version => version + 1)
    const finished = () => {
      if (queues.current.get(id) === work) {
        queues.current.delete(id)
        setQueueVersion(version => version + 1)
      }
    }
    void work.then(finished, finished)
    return work
  }
  const checkCapacity = () => {
    const active = entriesRef.current.filter(entry => entry.pending || entry.deadline > clock.now())
    if (active.length !== entriesRef.current.length) publish(active)
    if (active.length + reservations.current < LIMIT) return true
    notify(texts.inbox.undoCapacity)
    return false
  }
  const subjectFor = (id: string, changes: Change[]) =>
    changes.find(change => change.row.id === id)?.row.subject ?? client.getQueryData<MessageDetailOut>(['message', id])?.subject
  const retryLabel = (kind: Kind, subjects: (string | undefined)[], bulk: boolean, undo = false) => {
    const action = texts.inbox.retryActions[kind]
    const target = bulk ? texts.inbox.retrySelection(action, subjects.length,
      subjects.filter((subject): subject is string => subject !== undefined).slice(0, 2))
      : texts.inbox.retryMail(action, subjects[0] ?? '')
    return texts.inbox.retryAction(undo ? texts.inbox.undoAction(target) : target)
  }
  const run = (id: string, kind: Kind, options?: { silent?: boolean; subject?: string; onAdmitted?: () => void }) => {
    // Refused before anything changed: nothing was removed, so nothing came back.
    if (!options?.silent && !checkCapacity()) return Promise.resolve(false)
    if (!options?.silent) { reservations.current++; setReserved(reservations.current) }
    const work = enqueue(id, () => execute(id, kind, options))
    options?.onAdmitted?.()
    return work
  }
  const execute = async (id: string, kind: Kind, options?: { silent?: boolean; subject?: string }) => {
    ++pending.current
    const changes: Change[] = []
    const removal = removes(kind)
    let previousRead: boolean | undefined
    let previousFlag: boolean | undefined
    const flag = kind === 'flag' || kind === 'unflag'
    const rollback = () => {
      restore(changes, removal, flag)
      if (previousRead !== undefined) client.setQueryData<MessageDetailOut>(['message', id], data => data && { ...data, is_read: previousRead! })
      if (previousFlag !== undefined) client.setQueryData<MessageDetailOut>(['message', id], data => data && { ...data, is_flagged: previousFlag! })
      reconcile.current = true
    }
    try {
      await client.cancelQueries({ queryKey: ['messages'] })
      if (!removal) {
        await client.cancelQueries({ queryKey: ['message', id], exact: true })
        const detail = client.getQueryData<MessageDetailOut>(['message', id])
        if (flag) previousFlag = detail?.is_flagged
        else previousRead = detail?.is_read
        client.setQueryData<MessageDetailOut>(['message', id], data => data && { ...data, ...changed(kind) })
      }
      for (const [key, data] of client.getQueriesData<InfiniteData<MessagePageOut>>({ queryKey: ['messages'] })) {
        data?.pages.forEach((page, pageIndex) => page.items.forEach((row, index) => {
          if (row.id === id) changes.push({ key, page: pageIndex, index, row })
        }))
      }
      const subject = options?.subject ?? subjectFor(id, changes)
      const retry: Retry = {
        label: retryLabel(kind, [subject], false),
        resume: onAdmitted => { void run(id, kind, { subject, onAdmitted }) },
      }
      update(id, kind)
      refreshNavigation.current = true
      const result = await mailMessageAction({ path: { message_id: id }, body: { kind } })
      const code = errorCode(result.error)
      if (code === 'provider_permission_missing') {
        void client.invalidateQueries({ queryKey: ['accounts'] })
        void client.invalidateQueries({ queryKey: ['summary'] })
      }
      if (result.response?.status === 404) {
        update(id, 'remove')
        if (!options?.silent) notify(texts.proposalErrors.item_gone)
      } else if (result.response?.status === 409 && (code === 'provider_partial' || code === 'provider_permission_missing' || code === 'provider_rate_limited')) {
        const parsed = partialFolder.safeParse(result.error)
        const folder = parsed.success ? parsed.data.detail.folder : undefined
        const retained = folder && changes.filter(change => inFolder(change, folder))
        if (retained) restore(retained, removal, flag)
        reconcile.current = true
        const reconciled = parsed.success && parsed.data.detail.reconciled === true
        const partial = reconciled ? texts.inbox.providerReconciled : folder ? texts.inbox.providerPartial[folder] : texts.errors.provider_partial
        if (code === 'provider_permission_missing') notifyPermission()
        if (!options?.silent || code === 'provider_permission_missing') {
          const limited = code === 'provider_rate_limited'
          const canRetry = limited && rateLimit.safeParse(result.error).success
          const reason = canRetry ? texts.errors.provider_rate_limited : texts.inbox.providerRateUnconfirmed
          notify(limited ? `${partial} ${reason}` : partial, 'danger',
            reconciled || limited || code === 'provider_permission_missing',
            canRetry ? retry : undefined)
        }
        void client.invalidateQueries({ queryKey: ['summary'] })
        void client.invalidateQueries({ queryKey: ['message', id] })
        return Boolean(retained?.length)
      } else if (result.response?.status === 409) {
        rollback()
        if (!options?.silent) {
          const unsupported = errorCode(result.error) === 'provider_action_unsupported'
          notify(unsupported ? texts.errors.provider_action_unsupported : texts.proposalErrors.action_unsupported, 'danger', unsupported)
        }
        // A refused flag can switch the capability off on the server; drop the cached offer.
        if (flag && code === 'provider_action_unsupported') {
          // Switched off here too: if the reload fails, the old offer must not come back.
          const accountId = client.getQueryData<MessageDetailOut>(['message', id])?.account_id
          await client.cancelQueries({ queryKey: ['summary'] })
          client.setQueriesData<MailSummaryOut>({ queryKey: ['summary'] }, data => data && { ...data, accounts: data.accounts.map(account =>
            account.id === accountId ? { ...account, action_capabilities: { ...account.action_capabilities, flag: false, unflag: false } } : account) })
          void client.invalidateQueries({ queryKey: ['accounts'] })
          void client.invalidateQueries({ queryKey: ['summary'] })
        }
        return changes.length > 0
      } else if (!result.data || result.response?.status !== 200) {
        rollback()
        if (code === 'provider_permission_missing') notifyPermission()
        else if (!options?.silent && code === 'provider_rate_limited') {
          const canRetry = rateLimit.safeParse(result.error).success
          notify(canRetry ? texts.errors.provider_rate_limited : texts.inbox.providerRateUnconfirmed,
            'danger', true, canRetry ? retry : undefined)
        } else if (!options?.silent) notify(result.response?.status === 502 && code === 'provider_failed' ? texts.errors.provider_failed : texts.errors.action_uncertain)
        return changes.length > 0
      } else {
        // Filtered lists can gain or lose the row, including a Gmail label after archiving.
        if (removal || flag || client.getQueryCache().findAll({ queryKey: ['messages'] }).some(({ queryKey }) => {
          const filters = queryKey[1]
          return filters && typeof filters === 'object' && 'unread' in filters && filters.unread === true
        })) reconcile.current = true
        if (!options?.silent) {
          const text = breakpoint === 'mobile' ? texts.inbox.doneShort[kind] : texts.inbox.done[kind](result.data.message.subject)
          setNotice(null)
          publish([...entriesRef.current, { actionId: result.data.action_id, messageId: id, kind, changes, previousRead, subject: result.data.message.subject, text, label: texts.inbox.done[kind](result.data.message.subject), deadline: clock.now() + 10_000, pending: false }])
        }
        void client.invalidateQueries({ queryKey: ['summary'] })
        void client.invalidateQueries({ queryKey: ['message', id] })
      }
    } catch {
      rollback()
      if (!options?.silent) notify(texts.errors.action_uncertain)
      return changes.length > 0
    } finally {
      if (!options?.silent) { reservations.current--; setReserved(reservations.current) }
      settle()
    }
  }
  const runBulk = (ids: string[], kind: BulkKind, savedSubjects?: Map<string, string | undefined>, onAdmitted?: () => void) => {
    if (!ids.length || !checkCapacity()) return Promise.resolve()
    reservations.current++; setReserved(reservations.current)
    const previous = ids.map(id => queues.current.get(id)).filter((p): p is Promise<unknown> => Boolean(p))
    const work = (previous.length ? Promise.all(previous.map(p => p.catch(() => {}))) : Promise.resolve()).then(async () => {
      ++pending.current
      const changes: Change[] = []
      const reads = new Map<string, boolean>()
      const rollback = (selected: string[]) => {
        const wanted = new Set(selected)
        restore(changes.filter(change => wanted.has(change.row.id)).sort((a, b) => a.page - b.page || a.index - b.index), removes(kind))
        for (const id of selected) {
          const read = reads.get(id)
          if (read !== undefined) client.setQueryData<MessageDetailOut>(['message', id], data => data && { ...data, is_read: read })
        }
      }
      try {
        await client.cancelQueries({ queryKey: ['messages'] })
        for (const id of ids) {
          if (!removes(kind)) {
            await client.cancelQueries({ queryKey: ['message', id], exact: true })
            const read = client.getQueryData<MessageDetailOut>(['message', id])?.is_read
            if (read !== undefined) reads.set(id, read)
            client.setQueryData<MessageDetailOut>(['message', id], data => data && { ...data, is_read: kind === 'mark_read' })
          }
        }
        for (const [key, data] of client.getQueriesData<InfiniteData<MessagePageOut>>({ queryKey: ['messages'] })) {
          data?.pages.forEach((page, pageIndex) => page.items.forEach((row, index) => {
            if (ids.includes(row.id)) changes.push({ key, page: pageIndex, index, row })
          }))
        }
        const subjects = savedSubjects ?? new Map(ids.map(id => [id, subjectFor(id, changes)]))
        for (const id of ids) update(id, kind)
        refreshNavigation.current = true
        const result = await mailMessagesBulkAction({ body: { message_ids: ids, kind } })
        const code = errorCode(result.error)
        if (code === 'provider_action_unsupported' || code === 'provider_permission_missing') {
          rollback(ids)
          reconcile.current = true
          if (code === 'provider_permission_missing') {
            void client.invalidateQueries({ queryKey: ['accounts'] })
            void client.invalidateQueries({ queryKey: ['summary'] })
          }
          if (code === 'provider_permission_missing') notifyPermission()
          else notify(texts.inbox.unsupportedSelection, 'danger', true)
          return
        }
        if (!result.data || !result.response?.ok) throw new Error('bulk action failed') // i18n-exempt
        const failed = result.data.results.filter(row => row.status === 'failed' || row.status === 'unsupported').map(row => row.message_id)
        rollback(failed)
        for (const row of result.data.results) if (row.status === 'not_found') { update(row.message_id, 'remove'); void client.invalidateQueries({ queryKey: ['message', row.message_id], exact: true }) }
        const group = result.data.results.filter(row => row.status === 'done' && row.action_id).map(row => ({ actionId: row.action_id!, messageId: row.message_id, changes: changes.filter(change => change.row.id === row.message_id), previousRead: reads.get(row.message_id), subject: subjects.get(row.message_id) }))
        const partial = result.data.results.filter(row => row.status === 'partial')
        const partialFolders = new Map(partial.map(row => [row.message_id, row.folder]))
        const retained = changes.filter(change => {
          const folder = partialFolders.get(change.row.id)
          return folder ? inFolder(change, folder) : false
        })
        restore(retained.sort((a, b) => a.page - b.page || a.index - b.index), removes(kind))
        const base = texts.inbox.bulkResult(kind, group.length, ids.length)
        const permissionMissing = result.data.results.some(row => row.error_code === 'provider_permission_missing')
        if (permissionMissing) void client.invalidateQueries({ queryKey: ['accounts'] })
        const reconciled = partial.filter(row => row.reconciled).length
        const partlyChanged = partial.length - reconciled
        const wrap = permissionMissing || reconciled > 0
        const text = [base, partlyChanged ? texts.inbox.bulkProviderPartial(partlyChanged) : '',
          reconciled ? texts.inbox.bulkProviderReconciled(reconciled) : ''].filter(Boolean).join(' ')
        if (permissionMissing) notifyPermission()
        const limited = result.data.results.filter(row => row.error_code === 'provider_rate_limited')
        const retryIds = limited.filter(row => row.retryable && (row.status === 'failed' || row.status === 'partial')).map(row => row.message_id)
        if (group.length) {
          setNotice(null)
          publish([...entriesRef.current, { ...group[0]!, group, partial: group.length < ids.length, wrap, kind, text, label: text, deadline: clock.now() + 10_000, pending: false }])
        }
        if (limited.length) {
          const throttled = limited.length > retryIds.length ? texts.inbox.providerRateUnconfirmed : texts.errors.provider_rate_limited
          notify([group.length ? '' : text, throttled].filter(Boolean).join(' '), 'danger', true,
            retryIds.length ? {
              label: retryLabel(kind, retryIds.map(id => subjects.get(id)), true),
              resume: onAdmitted => { void runBulk(retryIds, kind, subjects, onAdmitted) },
            } : undefined)
        } else if (!group.length) notify(text, 'danger', wrap)
        reconcile.current = true
        void client.invalidateQueries({ queryKey: ['summary'] })
      } catch {
        rollback(ids)
        reconcile.current = true
        notify(texts.errors.action_uncertain)
      } finally {
        reservations.current--; setReserved(reservations.current)
        settle()
      }
    })
    for (const id of ids) queues.current.set(id, work)
    setQueueVersion(version => version + 1)
    void work.finally(() => { for (const id of ids) if (queues.current.get(id) === work) queues.current.delete(id); setQueueVersion(version => version + 1) })
    onAdmitted?.()
    return work
  }
  const filingCount = useRef(0)
  // A newer filing change of a mail drops its older Undo, which would overwrite the newer state.
  const filed = (messageIds: string[], text: string, label: string, revert?: FilingEntry['revert']) => {
    const touched = new Set(messageIds)
    const rest = entriesRef.current.filter(entry => !(entry.revert && entry.messageIds.some(id => touched.has(id)))
      && (entry.pending || entry.deadline > clock.now()))
    if (!revert || rest.length + reservations.current >= LIMIT) { publish(rest); notify(text, 'success'); return }
    setNotice(null)
    publish([...rest, { actionId: `filing-${++filingCount.current}`, messageId: messageIds[0]!, messageIds, text, label, deadline: clock.now() + 10_000, pending: false, revert }])
  }
  const undo = (actionId?: string) => {
    const selected = actionId ? entriesRef.current.find(entry => entry.actionId === actionId) : entriesRef.current.at(-1)
    if (!selected || selected.pending) return Promise.resolve()
    if (clock.now() >= selected.deadline) { publish(entriesRef.current.filter(entry => entry !== selected)); return Promise.resolve() }
    publish(entriesRef.current.map(entry => entry === selected ? { ...entry, pending: true } : entry))
    if (selected.revert) return selected.revert(() => entriesRef.current.some(entry => entry.actionId === selected.actionId))
      .catch((error: Error) => { notify(error.message) })
      .finally(() => { publish(entriesRef.current.filter(entry => entry.actionId !== selected.actionId)) })
    const group = selected.group ?? [{ actionId: selected.actionId, messageId: selected.messageId, changes: selected.changes, previousRead: selected.previousRead, subject: selected.subject }]
    return submitUndo(selected, group)
  }
  const notifyUndoRetry = (selected: ActionEntry, group: GroupItem[], text: string) => {
    notify(text, 'danger', true, {
      label: retryLabel(selected.kind, group.map(item => item.subject), !!selected.group, true),
      resume: onAdmitted => {
        void submitUndo(selected, group, true)
        onAdmitted()
      },
    })
  }
  const submitUndo = (selected: ActionEntry, group: GroupItem[], manualRetry = false): Promise<void> => {
    const executeUndo = async () => {
      ++pending.current
      const controller = new AbortController()
      let timedOut = false
      let timeout: ReturnType<typeof setTimeout> | undefined
      const deadline = new Promise<never>((_, reject) => {
        timeout = clock.setTimeout(() => {
          timedOut = true
          controller.abort()
          reject(new Error('undo_timeout')) // i18n-exempt
        }, UNDO_TIMEOUT_MS)
      })
      try {
        const result = await Promise.race([mailActionsUndo({ body: { action_ids: group.map(item => item.actionId) }, signal: controller.signal }), deadline])
        const code = errorCode(result.error) ?? result.data?.error_code
        if (code === 'provider_permission_missing') void client.invalidateQueries({ queryKey: ['accounts'] })
        const retry = group.filter(item => result.data?.retryable?.includes(item.actionId))
        const unconfirmed = group.filter(item => result.data?.unconfirmed?.includes(item.actionId))
        if (retry.length) notifyUndoRetry(selected, retry, texts.errors.provider_rate_limited)
        if (selected.group && result.data) {
          const restored = group.filter(item => result.data!.restored.includes(item.actionId))
          restore(restored.flatMap(item => item.changes).sort((a, b) => a.page - b.page || a.index - b.index), removes(selected.kind))
          for (const item of restored) if (!removes(selected.kind) && item.previousRead !== undefined) client.setQueryData<MessageDetailOut>(['message', item.messageId], data => data && { ...data, is_read: item.previousRead! })
          if (restored.length !== group.length) {
            const unsupported = new Set(result.data.unsupported ?? [])
            const remaining = group.length - restored.length - unsupported.size - retry.length - unconfirmed.length
            const feedback = [
              remaining > 0 && (unsupported.size || !['provider_permission_missing', 'provider_action_unsupported'].includes(code ?? ''))
                ? texts.inbox.bulkUndoFailed(remaining) : '',
              unsupported.size || code === 'provider_action_unsupported' ? texts.errors.provider_action_unsupported : '',
              unconfirmed.length ? texts.inbox.providerRateUnconfirmed : '',
            ].filter(Boolean)
            if (code === 'provider_permission_missing') notifyPermission()
            if (feedback.length) notify(feedback.join(' '), 'danger', !!unsupported.size || unconfirmed.length > 0)
          }
        } else if (result.data?.restored.includes(selected.actionId)) {
          // The server may keep a mark the browser did not know about; the reload below shows it.
          if (selected.kind !== 'flag' && selected.kind !== 'unflag') restore(selected.changes, removes(selected.kind))
          if (!removes(selected.kind) && selected.previousRead !== undefined) client.setQueryData<MessageDetailOut>(['message', selected.messageId], data => data && { ...data, is_read: selected.previousRead! })
        } else if (!retry.length) {
          if (unconfirmed.length) notify(texts.inbox.providerRateUnconfirmed, 'danger', true)
          else if (result.data?.skipped.includes(selected.actionId)) notify(texts.inbox.undoSkipped)
          else if (result.data?.expired.includes(selected.actionId)) notify(texts.inbox.undoExpired)
          else if (code === 'provider_permission_missing') notifyPermission()
          else if (code === 'provider_action_unsupported') notify(texts.errors.provider_action_unsupported, 'danger', true)
          else if (result.data?.failed.includes(selected.actionId)) notify(texts.inbox.undoFailed)
          else notify(texts.inbox.undoUncertain)
        }
      } catch {
        if (timedOut && manualRetry) notifyUndoRetry(selected, group, texts.inbox.undoTimeout)
        else notify(timedOut ? texts.inbox.undoTimeout : texts.inbox.undoUncertain)
      } finally {
        refreshNavigation.current = true
        if (timeout !== undefined) clock.clearTimeout(timeout)
        publish(timedOut
          ? entriesRef.current.map(entry => entry.actionId === selected.actionId ? { ...entry, pending: false, deadline: clock.now() + 10_000 } : entry)
          : entriesRef.current.filter(entry => entry.actionId !== selected.actionId))
        reconcile.current = true
        void client.invalidateQueries({ queryKey: ['summary'] })
        for (const item of group) void client.invalidateQueries({ queryKey: ['message', item.messageId] })
        settle()
      }
    }
    if (!selected.group) return enqueue(selected.messageId, executeUndo)
    const previous = group.map(item => queues.current.get(item.messageId)).filter((p): p is Promise<unknown> => Boolean(p))
    const work = (previous.length ? Promise.all(previous.map(p => p.catch(() => {}))) : Promise.resolve()).then(executeUndo)
    for (const item of group) queues.current.set(item.messageId, work)
    setQueueVersion(version => version + 1)
    void work.finally(() => { for (const item of group) if (queues.current.get(item.messageId) === work) queues.current.delete(item.messageId); setQueueVersion(version => version + 1) })
    return work
  }
  return { run, runBulk, undo, filed, notify, notice, retryNotices, dismissRetryNotice, permissionNotice, dismissPermissionNotice, entries, checkCapacity, isBusy: (id: string) => queues.current.has(id), capacityAvailable: entries.filter(entry => entry.pending || entry.deadline > clock.now()).length + reserved < LIMIT }
}

const MailActionsContext = createContext<ReturnType<typeof useMailActions> | null>(null)

export function MailActionsProvider({ children, clock }: { children: ReactNode; clock?: Clock }) {
  const actions = useMailActions({ clock })
  return createElement(MailActionsContext.Provider, { value: actions }, children)
}

// Filing also renders without the inbox provider; it then offers no Undo.
export const useFiledNotice = () => useContext(MailActionsContext)?.filed

export function useMailActionsContext() {
  const actions = useContext(MailActionsContext)
  if (!actions) throw new Error('useMailActionsContext must be used within MailActionsProvider')
  return actions
}
