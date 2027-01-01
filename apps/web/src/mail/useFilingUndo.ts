import { useQueryClient, type InfiniteData, type QueryClient } from '@tanstack/react-query'
import { mailFilingAssign, mailFolderCreateAndAssign, mailMessageGet } from '../api/generated/sdk.gen'
import type { FilingIn, MailMessagesListData, MessageDetailOut, MessageListItemOut, MessagePageOut } from '../api/generated/types.gen'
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

const filingQueryKeys = ['messages', 'message', 'summary', 'mail-quick-actions'] as const
const lists = { queryKey: ['messages'] }
const details = { queryKey: ['message'] }
type ListFilters = MailMessagesListData['query']

// Carry the last saved state to queued requests even if the mail left its cached list.
type PendingMail = { tail: Promise<unknown>; state?: FilingState | null }
const queues = new WeakMap<QueryClient, Map<string, PendingMail>>()

function queueFiling(client: QueryClient, ids: string[], run: (mails: Map<string, PendingMail>) => Promise<void>) {
  const queue = queues.get(client) ?? new Map<string, PendingMail>()
  queues.set(client, queue)
  const mails = new Map(ids.map(id => [id, queue.get(id) ?? { tail: Promise.resolve() }]))
  // Reserve every ID in a bulk request together, including when two selections overlap.
  const result = Promise.allSettled([...mails.values()].map(mail => mail.tail)).then(() => run(mails))
  const tail = result.finally(() => {
    for (const [id, mail] of mails) if (mail.tail === tail) queue.delete(id)
  })
  for (const [id, mail] of mails) {
    mail.tail = tail
    queue.set(id, mail)
  }
  return tail
}

function applyFiling<T extends FilingState>(mail: T, change: FilingChange): T {
  return {
    ...mail,
    ...(change.folder_id !== undefined && { app_folder_id: change.folder_id }),
    app_label_ids: [...(mail.app_label_ids ?? []).filter(label => !change.remove_labels?.includes(label) && !change.add_labels?.includes(label)), ...(change.add_labels ?? [])],
  }
}

function matchesFiling(mail: FilingState, filters: ListFilters) {
  const { app_folder_id, app_label_id, provider_label_id, folder = 'INBOX' } = filters ?? {}
  if (app_folder_id != null && mail.app_folder_id !== app_folder_id) return false
  if (app_label_id != null && !mail.app_label_ids?.includes(app_label_id)) return false
  return provider_label_id != null || folder !== 'INBOX' || app_folder_id != null || app_label_id != null || mail.app_folder_id == null
}

function cachedFiling(client: QueryClient, id: string) {
  const detail = client.getQueryData<MessageDetailOut>(['message', id])
    ?? client.getQueriesData<MessageDetailOut>(details).find(([, mail]) => mail?.id === id)?.[1]
  if (detail) return detail
  for (const [, data] of client.getQueriesData<InfiniteData<MessagePageOut>>(lists)) {
    for (const page of data?.pages ?? []) {
      const row = page.items.find(mail => mail.id === id)
      if (row) return row
    }
  }
}

function refreshFiling(client: QueryClient) {
  for (const key of filingQueryKeys) void client.invalidateQueries({ queryKey: [key] })
  void client.invalidateQueries({ queryKey: ['mail-navigation', 'local'] })
}

async function remember(client: QueryClient, { message_ids, ...change }: FilingIn) {
  await Promise.all([client.cancelQueries(lists), client.cancelQueries(details)])
  const ids = new Set(message_ids)
  for (const [key, data] of client.getQueriesData<InfiniteData<MessagePageOut>>(lists)) {
    if (!data) continue
    const filters = key[1] as ListFilters
    client.setQueryData<InfiniteData<MessagePageOut>>(key, {
      ...data,
      pages: data.pages.map(page => ({
        ...page,
        items: page.items.flatMap(mail => {
          if (!ids.has(mail.id)) return [mail]
          const changed = applyFiling(mail, change)
          return matchesFiling(changed, filters) ? [changed] : []
        }),
      })),
    })
  }
  client.setQueriesData<MessageDetailOut>(details, mail => mail && ids.has(mail.id) ? applyFiling(mail, change) : mail)
  refreshFiling(client)
}

const FILING_TIMEOUT_MS = 15_000

export class FilingTimeout extends Error {}

async function filingRequest<T>(request: (signal: AbortSignal) => Promise<T>): Promise<T> {
  const controller = new AbortController()
  let timer: ReturnType<typeof setTimeout> | undefined
  const deadline = new Promise<never>((_, reject) => {
    timer = setTimeout(() => {
      reject(new FilingTimeout())
      controller.abort()
    }, FILING_TIMEOUT_MS)
  })
  try {
    return await Promise.race([request(controller.signal), deadline])
  } finally {
    clearTimeout(timer)
  }
}

const assignFiling = (body: FilingIn) =>
  filingRequest(signal => unwrap(mailFilingAssign({ body, signal, throwOnError: true })))

export function useFilingUndo() {
  const client = useQueryClient(), filed = useFiledNotice(), { texts } = useI18n()
  const run = (requested: string[], fallback: FilingState[], save: (ids: string[]) => Promise<{ change: FilingChange; text: string }>) => {
    // A detail query can be keyed by an alias even though its data contains the canonical ID.
    const queueResolved = (resolved: string[], snapshots: FilingState[]) =>
      file([...new Set(resolved)], snapshots, save)
    const known = requested.map(id => client.getQueryData<MessageDetailOut>(['message', id])?.id
      ?? (requested.length === 1 ? fallback[0]?.id ?? id : undefined)
      ?? (fallback.some(mail => mail.id === id) || cachedFiling(client, id) ? id : undefined))
    if (known.every(id => id !== undefined)) return queueResolved(known, fallback)
    // A bulk selection may contain an alias whose detail has never been opened. Resolve it
    // before reserving queue slots so aliases and canonical IDs share the same filing and Undo.
    return Promise.all(requested.map(async (id, index): Promise<{ id: string; mail?: FilingState }> => {
      const canonical = known[index]
      if (canonical !== undefined) return { id: canonical }
      const mail = await filingRequest(signal => unwrap(mailMessageGet({ path: { message_id: id }, signal, throwOnError: true })))
      if (mail.local_reference_only || mail.imported_read_only) throw new Error()
      return { id: mail.id, mail }
    })).then(results => queueResolved(results.map(result => result.id),
      [...fallback, ...results.flatMap(result => result.mail ? [result.mail] : [])]))
  }
  const file = (ids: string[], fallback: FilingState[], save: (ids: string[]) => Promise<{ change: FilingChange; text: string }>) =>
    queueFiling(client, ids, async mails => {
      const before = ids.flatMap(id => {
        const pending = mails.get(id)!.state
        // A timed-out write may have committed. Queued work cannot undo from that old snapshot.
        if (pending === null) return []
        const mail = pending ?? cachedFiling(client, id) ?? fallback.find(mail => mail.id === id)
        return mail ? [mail] : []
      })
      const { change, text } = await save(ids).catch(cause => {
        if (cause instanceof FilingTimeout) {
          for (const mail of mails.values()) mail.state = null
          refreshFiling(client)
        }
        throw cause
      })
      const after = before.map(mail => applyFiling(mail, change))
      for (const mail of after) mails.get(mail.id)!.state = mail
      await remember(client, { message_ids: ids, ...change })
      if (!filed) return
      // Without the previous state of every mail there is nothing safe to restore.
      const known = before.length === ids.length
      const steps = known ? revertSteps(before, change) : []
      if (known && !steps.length) return
      // Several Undo entries stand side by side in the menu, so each one names its mails.
      const subject = ids.length === 1 ? before[0]?.subject : undefined
      const label = ids.length > 1 ? `${text.replace(/\.$/, '')} (${ids.length})` : subject ? `${text.replace(/\.$/, '')}: ${subject}` : text
      filed(ids, text, label, steps.length ? isCurrent => queueFiling(client, ids, async mails => {
        // A filing ahead of this Undo may have replaced its entry while it was waiting.
        if (!isCurrent()) return
        // One refused step, for example a folder deleted meanwhile, must not keep the others.
        let failed = false
        for (const body of steps) {
          try {
            await assignFiling(body)
            for (const id of body.message_ids) {
              const pending = mails.get(id)!
              if (pending.state === null) continue
              const mail = pending.state ?? cachedFiling(client, id) ?? after.find(mail => mail.id === id)
              if (mail) pending.state = applyFiling(mail, body)
            }
            await remember(client, body)
          } catch (cause) {
            if (cause instanceof FilingTimeout) {
              for (const id of body.message_ids) mails.get(id)!.state = null
            }
            failed = true
          }
        }
        if (failed) {
          refreshFiling(client)
          throw new Error(texts.mailFiling.undoFailed)
        }
      }) : undefined)
    })
  return {
    assign: (ids: string[], before: FilingState[], change: FilingChange, text: string) =>
      run(ids, before, async message_ids => {
        await assignFiling({ message_ids, ...change })
        return { change, text }
      }),
    createAndAssign: (id: string, before: FilingState | undefined, name: string, kind: 'folder' | 'label') =>
      run([id], before ? [before] : [], async ([message_id]) => {
        const created = await filingRequest(signal => unwrap(mailFolderCreateAndAssign({ body: { message_id: message_id!, name, kind }, signal, throwOnError: true })))
          .finally(() => { void client.invalidateQueries({ queryKey: ['mail-folders'] }) })
        return kind === 'folder'
          ? { change: { folder_id: created.id! }, text: texts.mailFiling.movedToFolder(created.name) }
          : { change: { add_labels: [created.id!] }, text: texts.mailFiling.labelAdded(created.name) }
      }),
  }
}
