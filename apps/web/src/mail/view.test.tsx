import { mailCapabilities } from '../test/mailCapabilities'
import { afterEach, expect, mock, setSystemTime, spyOn, test } from 'bun:test'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { createMemoryHistory, createRootRoute, createRoute, createRouter, Outlet, RouterProvider, useParams } from '@tanstack/react-router'
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import * as sdk from '../api/generated/sdk.gen'
import type { ChatTaskSettingsOut, InsightOut } from '../api/generated/types.gen'
import { ChatSessionProvider } from '../chat/session'
import { Route as MailRoute } from '../routes/_app/mail'
import { inboxSearchSchema } from './filters'
import { MailView } from './MailView'
import { de } from '../i18n/de'

const originalMatchMedia = window.matchMedia, originalFetch = globalThis.fetch
const mail = { id: 'm1', account_id: 'a', folder: 'inbox', color_index: 0, sender_name: 'Anna', sender_address: 'anna@example.com', to: ['ich@example.com'], cc: [], subject: 'Termin', snippet: '', body_text: '<b>fett</b>', internal_date: null, deadline: null, has_attachments: true, attachments: [{ name: 'Abrechnung_2025.pdf', size: 217088, content_type: 'application/pdf' }], is_flagged: false, is_read: true, needs_reply: false, can_unsubscribe: true, can_show_original: true, thread_id: null }
const preview = { quote_format: 'html' as const, sender: 'ich@example.com', to: ['team@example.org'], cc: ['anna@example.com'], subject: 'Re: Termin', quote: 'Anna schrieb:\n> Original', revision: 'revision' }
function setup({ reply = preview, mobile = false, unread = false, imported = false, referenceOnly = false, missing = false, loading = false, failed = false, path = '/mail/m1', stream = false, insight, taskDefault, preferencesFail = false, limited = false, paused = false, attachments = mail.attachments, folder = mail.folder, calendarDefault = 's' as string | null }: { reply?: typeof preview; calendarDefault?: string | null; mobile?: boolean; unread?: boolean; imported?: boolean; referenceOnly?: boolean; missing?: boolean; loading?: boolean; failed?: boolean; path?: string; stream?: boolean; insight?: () => Promise<{ data: InsightOut }>; taskDefault?: ChatTaskSettingsOut; preferencesFail?: boolean; limited?: boolean; paused?: boolean; attachments?: typeof mail.attachments; folder?: string } = {}) {
  spyOn(sdk, 'mailMessageQuoteImages').mockResolvedValue({ data: 'omitted' } as never)
  spyOn(sdk, 'mailFilingQuickActions').mockResolvedValue({ data: [] } as never)
  window.matchMedia = ((q: string) => ({ matches: !mobile && (q.includes('1024px') || q.includes('640px')), addEventListener() {}, removeEventListener() {} })) as unknown as typeof window.matchMedia
  let request: Record<string, unknown> | undefined
  const requests: Record<string, unknown>[] = []
  globalThis.fetch = ((_url: unknown, init: RequestInit) => {
    request = JSON.parse(String(init.body)) as Record<string, unknown>
    requests.push(request)
    if (preferencesFail && requests.length === 1) return Promise.resolve(Response.json({ detail: { code: 'preferences_unavailable' } }, { status: 503 }))
    return Promise.resolve(new Response(new ReadableStream({ start(controller) { if (stream) controller.enqueue(new TextEncoder().encode('event: start\ndata: {"event":"start","conversation_id":"c1","user_message_id":"u1"}\n\n')) } })))
  }) as typeof fetch
  // The detail returns the folder as a category; a named provider folder is 'named' and its raw key stays private.
  const base = { ...mail, folder, attachments, reply, imported_read_only: imported, provider_actions_read_only: imported }
  const rows = [{ ...base, is_read: !unread }, { ...base, id: 'm2', subject: 'Zweite', is_read: !unread }]
  const getInsight = spyOn(sdk, 'mailMessageInsight').mockImplementation((insight ?? (async () => ({ data: { points: [], deadline: null, followups: [], needs_reply: false, model: '', created_at: '' } }))) as never)
  spyOn(sdk, 'chatSettingsGet').mockResolvedValue({ data: { version: 3, account_ids: ['a'] } } as never)
  // The saved task default of new conversations; a mail reader turn names its own task access instead.
  spyOn(sdk, 'chatTaskSettingsGet').mockResolvedValue({ data: taskDefault ?? { version: 1, task_source: 'none', task_source_account_id: null, google_tasks_enabled: false } } as never)
  spyOn(sdk, 'calendarSourcesList').mockResolvedValue({ data: [{ id: 's', name: 'Planung', is_active: true, chat_access: 'writable', capabilities: ['read', 'write'] }] } as never)
  spyOn(sdk, 'calendarSettingsGet').mockResolvedValue({ data: { version: 1, default_source_id: calendarDefault } } as never)
  spyOn(sdk, 'mailSummary').mockImplementation((async () => ({ data: { accounts: [{ id: 'a', display_name: '', email_address: 'ich@example.com', provider: 'gmail', connection: limited ? 'connector' : 'oauth', provider_actions_blocked: paused, action_capabilities: mailCapabilities(!limited), color_index: 0, state: 'ok' }], unread_total: unread ? 1 : 0, last_sync_at: null } })) as never)
  spyOn(sdk, 'mailMessagesList').mockImplementation((async () => ({ data: { items: rows, next_cursor: null } })) as never)
  const get = spyOn(sdk, 'mailMessageGet').mockImplementation((async (options: { path: { message_id: string } }) => { if (missing) return { error: { detail: 'Mail nicht gefunden.' }, response: new Response(null, { status: 404 }) }; if (failed) return { error: { detail: 'down' }, response: new Response(null, { status: 500 }) }; if (loading) return await new Promise(() => {}); if (referenceOnly) return { data: { ...base, id: options.path.message_id, is_read: false, local_reference_only: true, can_unsubscribe: false, can_show_original: false } }; return { data: rows.find(row => row.id === options.path.message_id) ?? base } }) as never)
  const action = spyOn(sdk, 'mailMessageAction').mockImplementation((async (options: { path: { message_id: string } }) => ({ data: { action_id: 'act', message: rows.find(row => row.id === options.path.message_id) }, response: { status: 200 } })) as never)
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, retryDelay: 0 } } })
  const root = createRootRoute({ component: () => <QueryClientProvider client={client}><ChatSessionProvider><Outlet /></ChatSessionProvider></QueryClientProvider> })
  const inbox = createRoute({ getParentRoute: () => root, path: '/mail', validateSearch: inboxSearchSchema, component: MailRoute.options.component })
  const index = createRoute({ getParentRoute: () => inbox, path: '/', component: () => <div>Inbox index</div> })
  const detail = createRoute({ getParentRoute: () => inbox, path: '$messageId', component: () => { const { messageId } = useParams({ strict: false }) as { messageId: string }; return <MailView id={messageId} /> } })
  const home = createRoute({ getParentRoute: () => root, path: '/', validateSearch: (s: Record<string, unknown>) => s, component: () => <div>Home</div> })
  const rules = createRoute({ getParentRoute: () => root, path: '/settings/rules/new', validateSearch: (s: Record<string, unknown>) => s, component: () => <div>Rule editor</div> })
  const chat = createRoute({ getParentRoute: () => root, path: '/chat/$conversationId', component: () => <div>Chat</div> })
  const accounts = createRoute({ getParentRoute: () => root, path: '/accounts', component: () => <div>Accounts</div> })
  const router = createRouter({ routeTree: root.addChildren([home, inbox.addChildren([index, detail]), chat, rules, accounts]), history: createMemoryHistory({ initialEntries: [path] }) })
  const view = render(<RouterProvider router={router} />)
  return { client, router, view, action, get, getInsight, request: () => request, requests }
}
afterEach(() => { cleanup(); setSystemTime(); mock.restore(); window.matchMedia = originalMatchMedia; globalThis.fetch = originalFetch })
// Lets queries a view starts on mount settle inside act() before the test moves on or ends.
const settle = () => act(async () => { await new Promise(resolve => setTimeout(resolve, 0)) })

test('mobile reader offers direct label filing without provider actions', async () => {
  const assign = spyOn(sdk, 'mailFilingAssign').mockResolvedValue({ data: { ok: true } } as never)
  const { client, action } = setup({ mobile: true })
  await screen.findByRole('heading', { name: 'Termin' })
  await waitFor(() => expect(client.getQueryState(['mail-quick-actions'])?.status).toBe('success'))
  client.setQueryData(['mail-quick-actions'], [{ destination: { id: 'label', name: 'Important', kind: 'label' }, use_count: 2, last_used_at: '2026-11-23T00:00:00Z', score: 2 }])
  fireEvent.click(await screen.findByRole('button', { name: 'Label: Important' }))
  await waitFor(() => expect(assign.mock.calls[0]?.[0]?.body).toEqual({ message_ids: ['m1'], add_labels: ['label'] }))
  expect(action).not.toHaveBeenCalled()
})

test('opened mail creates a label only after save and opens a source-bound rule editor from the one filing menu', async () => {
  const create = spyOn(sdk, 'mailFolderCreateAndAssign').mockResolvedValue({ data: { id: 'new', name: 'Important', kind: 'label' } } as never)
  const { router, action } = setup({ mobile: true })
  fireEvent.click(await screen.findByRole('button', { name: 'Weitere Aktionen' }))
  for (const name of ['Neuen Ordner anlegen und zuordnen', 'Neues Label anlegen und zuordnen', 'Regel aus dieser Mail erstellen']) expect(screen.queryByRole('menuitem', { name })).toBeNull()
  fireEvent.keyDown(screen.getByRole('menu'), { key: 'Escape' })
  const filing = screen.getByRole('button', { name: 'Zuordnen' }) as HTMLButtonElement
  await waitFor(() => expect(filing.disabled).toBe(false))
  fireEvent.click(filing)
  const created = within(screen.getByRole('menu')).getByRole('group', { name: 'Neu' })
  expect(within(created).getAllByRole('menuitem').map(item => item.textContent)).toEqual(['Neuen Ordner anlegen und zuordnen', 'Neues Label anlegen und zuordnen', 'Regel aus dieser Mail erstellen'])
  fireEvent.click(within(created).getByRole('menuitem', { name: 'Neues Label anlegen und zuordnen' }))
  fireEvent.change(screen.getByLabelText('Name'), { target: { value: 'Important' } })
  expect(create).not.toHaveBeenCalled()
  fireEvent.click(screen.getByRole('button', { name: 'Speichern' }))
  await waitFor(() => expect(create.mock.calls[0]?.[0]?.body).toEqual({ message_id: 'm1', name: 'Important', kind: 'label' }))
  expect(action).not.toHaveBeenCalled()
  fireEvent.click(screen.getByRole('button', { name: 'Zuordnen' }))
  fireEvent.click(screen.getByRole('menuitem', { name: 'Regel aus dieser Mail erstellen' }))
  await waitFor(() => expect(router.state.location.pathname).toBe('/settings/rules/new'))
  expect(router.state.location.search).toMatchObject({ source_mail: 'm1' })
})

test.each([{ mobile: true }, { mobile: false }])('the time sits below the sender name only on phones, where the address stays hidden (%o)', async ({ mobile }) => {
  const original = mail.internal_date
  ;(mail as { internal_date: string | null }).internal_date = '2026-11-14T08:57:00Z'
  try {
    const { view } = setup({ mobile }); await screen.findByRole('heading', { name: 'Termin' })
    const sender = view.container.querySelector('.le-mail-sender')!
    const time = view.container.querySelector('.le-mail-header time')!
    expect(time).toBeTruthy()
    expect(sender.contains(time)).toBe(mobile)
    expect(sender.querySelector('.le-mail-meta') !== null).toBe(mobile)
    expect(sender.querySelector('.le-mail-address') !== null).toBe(!mobile)
  } finally { (mail as { internal_date: string | null }).internal_date = original }
})

test('task proposal starts a fresh chat with explicit mail and task account scope', async () => {
  const { request, action, router } = setup({ stream: true })
  const confirm = spyOn(sdk, 'chatProposalConfirm')
  const more = await screen.findByRole('button', { name: 'Weitere Aktionen' })
  fireEvent.click(more)
  const item = await screen.findByRole('menuitem', { name: 'Aufgabe vorschlagen' })
  await waitFor(() => expect(document.activeElement).toBe(item))
  fireEvent.keyDown(item, { key: 'Escape' })
  expect(document.activeElement).toBe(more)
  fireEvent.click(more)
  fireEvent.click(await screen.findByRole('menuitem', { name: 'Aufgabe vorschlagen' }))
  await waitFor(() => expect(request()?.context_message_id).toBe('m1'))
  expect(request()?.account_id).toBe('a')
  expect(request()?.task_source).toBe('account')
  expect(request()?.task_source_account_id).toBe('a')
  expect(request()?.conversation_id).toBeUndefined()
  expect(request()?.calendar_source_ids).toBeUndefined()
  expect(confirm).not.toHaveBeenCalled()
  expect(action).not.toHaveBeenCalled()
  await waitFor(() => expect(router.state.location.pathname).toBe('/chat/c1'))
})

test('a task source retained locally opens as read-only and makes no provider requests', async () => {
  const { action, getInsight } = setup({ referenceOnly: true, path: '/mail/earlier' })
  await screen.findByText(de.mail.localReference)
  expect(document.querySelector('.le-mail-text')?.textContent).toBe(mail.body_text)
  expect(screen.queryByRole('button', { name: de.mail.reply })).toBeNull()
  expect(screen.queryByRole('button', { name: de.mail.replyAll })).toBeNull()
  expect(screen.queryByRole('button', { name: de.mail.askInChat })).toBeNull()
  expect(screen.queryByRole('button', { name: de.mail.more })).toBeNull()
  fireEvent.keyDown(document, { key: 'e' })
  await settle()
  expect(action).not.toHaveBeenCalled()
  expect(getInsight).not.toHaveBeenCalled()
})

test('open mail shows the provider when the account has no display name', async () => {
  setup()
  await screen.findByRole('heading', { name: 'Termin' })
  await waitFor(() => expect(document.querySelector('.le-mail-header .le-tag')?.textContent).toBe('Gmail'))
})

test('insight points use disc markers, indentation and item spacing', async () => {
  const css = await Bun.file(new URL('../styles/ds-app.css', import.meta.url)).text()
  expect(css).toMatch(/\.le-insight-points \{[^}]*padding-left: calc\(var\(--space-4\) \+ var\(--space-1\)\);[^}]*list-style: disc;/u)
  expect(css).toMatch(/\.le-insight-points li \+ li \{[^}]*margin-top: var\(--space-1\);/u)
})

test('mail text becomes one paragraph per block, spaced by the paragraph gap and not by blank lines', async () => {
  const css = await Bun.file(new URL('../styles/ds-app.css', import.meta.url)).text()
  expect(css).toMatch(/\.le-mail-text \{[^}]*display: flex; flex-direction: column; gap: var\(--space-3\);/u)
  expect(css).toMatch(/\.le-mail-text p \{[^}]*margin: 0; white-space: pre-wrap;/u)
  const original = mail.body_text
  mail.body_text = 'Sehr geehrte Damen und Herren,\n\nanbei die Abrechnung.\n\n\nMit freundlichen Grüßen\nIhre Hausverwaltung'
  try {
    setup()
    await screen.findByRole('heading', { name: 'Termin' })
    const text = document.querySelector('.le-mail-text')
    expect(Array.from(text?.querySelectorAll('p') ?? []).map(p => p.textContent)).toEqual(['Sehr geehrte Damen und Herren,', 'anbei die Abrechnung.', 'Mit freundlichen Grüßen\nIhre Hausverwaltung'])
    expect(text?.textContent).not.toContain('\n\n')
    await settle()
  } finally { mail.body_text = original }
})

test('opening unread mail marks it read once across rerender and refetch, updating list', async () => {
  const { action, client, view, router } = setup({ unread: true })
  await waitFor(() => expect(action.mock.calls.length).toBe(1))
  await waitFor(() => expect(client.getQueriesData<{ pages: { items: { id: string; is_read: boolean }[] }[] }>({ queryKey: ['messages'] }).some(([, d]) => d?.pages.some(page => page.items.some(row => row.id === 'm1' && row.is_read)))).toBe(true))
  expect(action.mock.calls[0]?.[0]?.body).toEqual({ kind: 'mark_read' })
  view.rerender(<RouterProvider router={router} />)
  await act(async () => { await client.refetchQueries({ queryKey: ['message', 'm1'] }) })
  expect(action.mock.calls.length).toBe(1)
})

test('read mail is not automatically marked and manual unread is not reversed', async () => {
  const { action } = setup(); await screen.findByRole('heading', { name: 'Termin' })
  expect(action).not.toHaveBeenCalled()
  fireEvent.click(within(document.querySelector('.le-mail-view') as HTMLElement).getByRole('button', { name: 'Als ungelesen markieren' }))
  await waitFor(() => expect(action.mock.calls.length).toBe(1))
  await new Promise(resolve => setTimeout(resolve, 20))
  expect(action.mock.calls.length).toBe(1)
})

test('manual unread after auto read is not marked read again', async () => {
  const { action, client } = setup({ unread: true })
  await waitFor(() => expect(action.mock.calls.length).toBe(1))
  await waitFor(() => expect(client.isFetching({ queryKey: ['message', 'm1'] })).toBe(0))
  await act(async () => { client.setQueryData(['message', 'm1'], { ...mail, is_read: true }) })
  const view = document.querySelector('.le-mail-view') as HTMLElement
  fireEvent.click(await within(view).findByRole('button', { name: 'Als ungelesen markieren' }))
  await waitFor(() => expect(action.mock.calls.length).toBe(2))
  await act(async () => { await client.refetchQueries({ queryKey: ['message', 'm1'] }) })
  expect(action.mock.calls.map(([options]) => options?.body?.kind)).toEqual(['mark_read', 'mark_unread'])
})

test('manual unread waits for pending automatic read and remains unread in both caches', async () => {
  const { action, get, client } = setup({ unread: true })
  let serverRead = false
  let finishRead!: (value: unknown) => void
  get.mockImplementation((async () => ({ data: { ...mail, is_read: serverRead } })) as never)
  action.mockImplementation(((options: { body: { kind: string } }) => {
    if (options.body.kind === 'mark_read') return new Promise(resolve => { finishRead = resolve })
    serverRead = false
    return Promise.resolve({ data: { action_id: 'unread', message: { ...mail, is_read: false } }, response: { status: 200 } })
  }) as never)
  await waitFor(() => expect(action.mock.calls.length).toBe(1))
  const view = document.querySelector('.le-mail-view') as HTMLElement
  fireEvent.click(await within(view).findByRole('button', { name: 'Als ungelesen markieren' }))
  await act(async () => { await Promise.resolve() })
  expect(action.mock.calls.length).toBe(1)
  await act(async () => {
    serverRead = true
    finishRead({ data: { action_id: 'read', message: { ...mail, is_read: true } }, response: { status: 200 } })
  })
  await waitFor(() => expect(action.mock.calls.map(([options]) => options?.body?.kind)).toEqual(['mark_read', 'mark_unread']))
  await waitFor(() => expect(client.getQueryData<{ is_read: boolean }>(['message', 'm1'])?.is_read).toBe(false))
  expect(client.getQueriesData<{ pages: { items: { id: string; is_read: boolean }[] }[] }>({ queryKey: ['messages'] }).some(([, data]) => data?.pages.some(page => page.items.some(row => row.id === 'm1' && !row.is_read)))).toBe(true)
})

test('the more menu marks mail as important and then offers to remove the mark', async () => {
  const { action, get, client } = setup()
  let flagged = false
  get.mockImplementation((async () => ({ data: { ...mail, is_flagged: flagged } })) as never)
  action.mockImplementation((async (options: { body: { kind: string } }) => {
    flagged = options.body.kind === 'flag'
    return { data: { action_id: options.body.kind, message: { ...mail, is_flagged: flagged } }, response: { status: 200 } }
  }) as never)
  const more = await screen.findByRole('button', { name: de.mail.more })
  await waitFor(() => expect(client.getQueryState(['summary'])?.status).toBe('success'))
  await settle()
  fireEvent.click(more)
  fireEvent.click(await screen.findByRole('menuitem', { name: 'Als wichtig markieren' }))
  await waitFor(() => expect(action.mock.calls[0]?.[0]?.body).toEqual({ kind: 'flag' }))
  await waitFor(() => expect(client.getQueryData<{ is_flagged: boolean }>(['message', 'm1'])?.is_flagged).toBe(true))
  fireEvent.click(more)
  fireEvent.click(await screen.findByRole('menuitem', { name: 'Wichtig-Markierung entfernen' }))
  await waitFor(() => expect(action.mock.calls[1]?.[0]?.body).toEqual({ kind: 'unflag' }))
  await settle()
})

test('undoing a flag shows the mark the server kept, not the one the browser had before', async () => {
  const { action, get, client } = setup()
  let flagged = false
  get.mockImplementation((async () => ({ data: { ...mail, is_flagged: flagged } })) as never)
  action.mockImplementation((async () => {
    flagged = true
    return { data: { action_id: 'flag', message: { ...mail, is_flagged: true } }, response: { status: 200 } }
  }) as never)
  // The provider had the star already, so Undo leaves it set.
  const undo = spyOn(sdk, 'mailActionsUndo').mockResolvedValue({ data: { restored: ['flag'], expired: [], skipped: [], failed: [] }, response: { status: 200 } } as never)
  const more = await screen.findByRole('button', { name: de.mail.more })
  await waitFor(() => expect(client.getQueryState(['summary'])?.status).toBe('success'))
  await settle()
  fireEvent.click(more)
  fireEvent.click(await screen.findByRole('menuitem', { name: 'Als wichtig markieren' }))
  fireEvent.click(await screen.findByText('Rückgängig'))
  await waitFor(() => expect(undo).toHaveBeenCalled())
  await settle()
  expect(client.getQueryData<{ is_flagged: boolean }>(['message', 'm1'])?.is_flagged).toBe(true)
  fireEvent.click(more)
  expect(await screen.findByRole('menuitem', { name: 'Wichtig-Markierung entfernen' })).toBeTruthy()
  await settle()
})

test.each(['succeeds', 'fails'])('a refused flag stops being offered when the capability reload %s', async reload => {
  const { action, client } = setup()
  let refused = false
  const summary = spyOn(sdk, 'mailSummary').mockImplementation((async () => {
    if (refused && reload === 'fails') throw new Error('down')
    return { data: { accounts: [{ id: 'a', display_name: '', email_address: 'ich@example.com', provider: 'gmail', connection: 'connector', provider_actions_blocked: false, action_capabilities: { ...mailCapabilities(true), flag: !refused, unflag: !refused }, color_index: 0, state: 'ok' }], unread_total: 0, last_sync_at: null } }
  }) as never)
  action.mockImplementation((async () => {
    refused = true
    return { error: { detail: { code: 'provider_action_unsupported' } }, response: { status: 409 } }
  }) as never)
  const more = await screen.findByRole('button', { name: de.mail.more })
  await waitFor(() => expect(client.getQueryState(['summary'])?.status).toBe('success'))
  await settle()
  fireEvent.click(more)
  fireEvent.click(await screen.findByRole('menuitem', { name: 'Als wichtig markieren' }))
  await waitFor(() => expect(client.getQueryData<{ accounts: { action_capabilities: { flag: boolean } }[] }>(['summary'])?.accounts[0]?.action_capabilities.flag).toBe(false))
  await settle()
  expect(summary.mock.calls.length).toBeGreaterThan(1)
  fireEvent.click(more)
  const item = await screen.findByRole('menuitem', { name: /Als wichtig markieren/ })
  expect(item.getAttribute('aria-disabled') === 'true' || (item as HTMLButtonElement).disabled).toBe(true)
  await settle()
})

test.each(['pending', 'failed'])('the flag action stays disabled while account capabilities are %s', async state => {
  const { action } = setup()
  spyOn(sdk, 'mailSummary').mockImplementation((async () => {
    if (state === 'failed') throw new Error('down')
    return await new Promise(() => {})
  }) as never)
  await screen.findByRole('heading', { name: 'Termin' })
  await settle()
  fireEvent.click(screen.getByRole('button', { name: de.mail.more }))
  const item = await screen.findByRole('menuitem', { name: /Als wichtig markieren/ })
  expect(item.getAttribute('aria-disabled') === 'true' || (item as HTMLButtonElement).disabled).toBe(true)
  fireEvent.click(item)
  expect(action).not.toHaveBeenCalled()
})

test('mobile bars contain the requested actions; desktop has no back button', async () => {
  setup({ mobile: true }); await screen.findByRole('heading', { name: 'Termin' })
  for (const name of ['Zurück zum Posteingang', 'Archivieren', 'Als ungelesen markieren', 'In den Papierkorb', 'Weitere Aktionen', 'Im Chat fragen', 'Antwort entwerfen']) expect(screen.getByRole('button', { name })).toBeTruthy()
  await settle(); cleanup(); mock.restore(); setup(); await screen.findByRole('heading', { name: 'Termin' })
  expect(screen.queryByRole('button', { name: 'Zurück zum Posteingang' })).toBeNull()
  await settle()
})

test.each([{ mobile: false }, { mobile: true }])('"Im Chat fragen" and "Antwort entwerfen" carry their icons in the split view and on mobile (%o)', async ({ mobile }) => {
  setup({ mobile }); await screen.findByRole('heading', { name: 'Termin' })
  expect(screen.getByRole('button', { name: 'Im Chat fragen' }).querySelector('.lucide-message-circle')).toBeTruthy()
  expect(screen.getByRole('button', { name: 'Antwort entwerfen' }).querySelector('.lucide-pencil')).toBeTruthy()
  expect(screen.getByRole('button', { name: 'Antwort entwerfen' }).classList.contains('le-btn--sm')).toBe(!mobile)
  await settle()
})

test('mail body is literal text; without original access an attachment is non-interactive', async () => {
  const { view } = setup({ referenceOnly: true }); await screen.findByRole('heading', { name: 'Termin' })
  expect(screen.getByText('<b>fett</b>')).toBeTruthy()
  expect(view.container.querySelector('b')).toBeNull()
  const chip = screen.getByText('Abrechnung_2025.pdf').closest('.le-mail-attachment') as HTMLElement
  expect(chip).toBeTruthy()
  expect(within(chip).getByText('212 KB')).toBeTruthy()
  expect(chip.querySelector('.lucide-paperclip')).toBeTruthy()
  expect(chip.querySelector('button, a')).toBeNull()
  await settle()
  const css = await Bun.file(new URL('../styles/ds-app.css', import.meta.url)).text()
  const rule = css.match(/\.le-mail-attachment \{([^}]+)\}/u)?.[1]
  for (const property of ['min-height: var(--control-height)', 'border: 1px solid var(--control-border)', 'border-radius: var(--radius-pill)']) expect(rule).toContain(property)
  expect(css).toMatch(/\.le-mail-attachment-name \{[^}]*font-weight: 600;/u)
  expect(css).toMatch(/\.le-mail-attachment-size \{[^}]*color: var\(--ink-muted\);/u)
})

const attachmentAnswer = (type: string) => spyOn(sdk, 'mailMessageAttachmentGet').mockResolvedValue({ data: new Blob(['x'], { type }) } as never)
const openAttachment = async () => {
  await screen.findByRole('heading', { name: 'Termin' })
  fireEvent.click(screen.getByRole('button', { name: /Abrechnung_2025\.pdf/u }))
  await settle()
}
const urls = () => {
  const create = URL.createObjectURL, revoke = URL.revokeObjectURL
  URL.createObjectURL = () => 'blob:test-only'
  URL.revokeObjectURL = () => {}
  return () => { URL.createObjectURL = create; URL.revokeObjectURL = revoke }
}

test('a PDF attachment opens in the tab that the click opened', async () => {
  const restore = urls()
  const tab = { opener: {} as unknown, location: { href: '' }, close: mock() }
  const open = spyOn(window, 'open').mockReturnValue(tab as never)
  const get = attachmentAnswer('application/pdf')
  setup(); await openAttachment()
  expect(open).toHaveBeenCalledWith('', '_blank')
  expect(tab.opener).toBeNull()
  expect(tab.location.href).toBe('blob:test-only')
  expect(get.mock.calls[0]?.[0]).toMatchObject({ path: { message_id: 'm1', index: 0 }, parseAs: 'blob' })
  restore()
})

test('content that is not what its name says is downloaded and the tab is closed', async () => {
  const restore = urls()
  const tab = { opener: null, location: { href: '' }, close: mock() }
  spyOn(window, 'open').mockReturnValue(tab as never)
  const click = spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {})
  attachmentAnswer('application/octet-stream')
  setup(); await openAttachment()
  expect(tab.close).toHaveBeenCalled()
  expect(tab.location.href).toBe('')
  expect((click.mock.contexts.at(-1) as HTMLAnchorElement).download).toBe('Abrechnung_2025.pdf')
  restore()
})

test('an image attachment is shown in a dialog', async () => {
  const restore = urls()
  spyOn(window, 'open').mockReturnValue(null)
  attachmentAnswer('image/png')
  setup(); await openAttachment()
  const dialog = await screen.findByRole('dialog', { name: 'Abrechnung_2025.pdf' })
  expect(within(dialog).getByRole('img').getAttribute('src')).toBe('blob:test-only')
  expect(within(dialog).getByRole('button', { name: de.mail.attachmentDownload })).toBeTruthy()
  restore()
})

test('a PDF that its name did not announce gets a button that opens it', async () => {
  const restore = urls()
  const tab = { opener: {} as unknown, location: { href: '' }, close: mock() }
  const open = spyOn(window, 'open').mockReturnValue(null)
  attachmentAnswer('application/pdf')
  setup({ attachments: [{ name: 'Scan', size: 10, content_type: 'application/octet-stream' }] })
  await screen.findByRole('heading', { name: 'Termin' })
  fireEvent.click(screen.getByRole('button', { name: /Scan/u }))
  const dialog = await screen.findByRole('dialog', { name: 'Scan' })
  // Nothing announced a PDF, so no tab was opened ahead of the download.
  expect(open).not.toHaveBeenCalled()
  open.mockReturnValue(tab as never)
  fireEvent.click(within(dialog).getByRole('button', { name: de.mail.attachmentOpenPdf }))
  expect(tab.location.href).toBe('blob:test-only')
  restore()
})

test('a download takes the file name the API answers', async () => {
  const restore = urls()
  spyOn(window, 'open').mockReturnValue(null)
  const click = spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {})
  spyOn(sdk, 'mailMessageAttachmentGet').mockResolvedValue({ data: new Blob(['x'], { type: 'application/octet-stream' }),
    response: new Response(null, { headers: { 'content-disposition': "attachment; filename*=UTF-8''Gr%C3%BC%C3%9Fe.eml" } }) } as never)
  setup(); await openAttachment()
  expect((click.mock.contexts.at(-1) as HTMLAnchorElement).download).toBe('Grüße.eml')
  restore()
})

test('a failed attachment says so and stays clickable', async () => {
  spyOn(window, 'open').mockReturnValue(null)
  spyOn(sdk, 'mailMessageAttachmentGet').mockResolvedValue({ error: { detail: { code: 'provider_failed', message: 'x' } } } as never)
  setup(); await openAttachment()
  expect(screen.getByText(de.mail.attachmentError)).toBeTruthy()
  expect((screen.getByRole('button', { name: /Abrechnung_2025\.pdf/u }) as HTMLButtonElement).disabled).toBe(false)
})

test('not found offers return to inbox', async () => {
  const { router, get } = setup({ mobile: true, missing: true, path: '/mail/unknown' })
  expect(await screen.findByText('Die Mail ist nicht mehr da.')).toBeTruthy()
  expect(get.mock.calls.length).toBe(1)
  fireEvent.click(screen.getByRole('button', { name: 'Zum Posteingang' }))
  await waitFor(() => expect(router.state.location.pathname).toBe('/mail'))
})

test('draft reply starts a turn with context and opens conversation', async () => {
  const { router, request } = setup({ stream: true }); await screen.findByRole('heading', { name: 'Termin' })
  fireEvent.click(screen.getByRole('button', { name: 'Antwort entwerfen' }))
  await waitFor(() => expect(request()).toMatchObject({ text: 'Entwirf eine Antwort auf diese Mail.', context_message_id: 'm1' }))
  expect(request()?.account_id).toBe('a')
  await waitFor(() => expect(router.state.location.pathname).toBe('/chat/c1'))
})

test('mail reader turns never take the saved task default of new conversations', async () => {
  const { request } = setup({ stream: true, taskDefault: { version: 2, task_source: 'all', task_source_account_id: null, google_tasks_enabled: true } }); await screen.findByRole('heading', { name: 'Termin' })
  fireEvent.click(screen.getByRole('button', { name: 'Antwort entwerfen' }))
  await waitFor(() => expect(request()?.context_message_id).toBe('m1'))
  expect(request()?.task_source).toBe('none')
  expect(request()?.task_source_account_id).toBeUndefined()
  expect(request()?.google_tasks_enabled).toBe(false)
})

test('a preference failure in the mail reader offers an explicit continuation without preferences', async () => {
  const { requests, router } = setup({ stream: true, preferencesFail: true }); await screen.findByRole('heading', { name: 'Termin' })
  fireEvent.click(screen.getByRole('button', { name: 'Antwort entwerfen' }))
  fireEvent.click(await screen.findByRole('button', { name: de.preferences.continueWithout }))
  await waitFor(() => expect(requests).toHaveLength(2))
  expect(requests[0]?.without_preferences).toBeUndefined()
  expect(requests[1]).toMatchObject({ context_message_id: 'm1', without_preferences: true })
  await waitFor(() => expect(router.state.location.pathname).toBe('/chat/c1'))
})

test('ask in chat opens start page with mail reference', async () => {
  const { router } = setup(); await screen.findByRole('heading', { name: 'Termin' })
  fireEvent.click(screen.getByRole('button', { name: 'Im Chat fragen' }))
  await waitFor(() => expect(router.state.location.searchStr).toContain('about=m1'))
})

for (const mobile of [false, true]) test(`${mobile ? 'mobile' : 'desktop'} archive navigates and shows undo`, async () => {
  const { router } = setup({ mobile, path: '/mail/m1?unread=true' }); await screen.findByRole('heading', { name: 'Termin' })
  const actions = mobile ? screen.getByRole('button', { name: 'Archivieren' }) : within(document.querySelector('.le-mail-view') as HTMLElement).getByRole('button', { name: 'Archivieren' })
  fireEvent.click(actions)
  await waitFor(() => expect(router.state.location.pathname).toBe(mobile ? '/mail' : '/mail/m2'))
  expect(router.state.location.searchStr).toContain('unread=true')
  expect(await screen.findByText('Rückgängig')).toBeTruthy()
})

for (const mobile of [false, true]) test(`${mobile ? 'mobile' : 'desktop'} reading view shows a failed read change once`, async () => {
  const { action } = setup({ mobile })
  await screen.findByRole('heading', { name: 'Termin' })
  action.mockImplementation((async () => ({ error: { detail: { code: 'provider_failed' } }, response: { status: 502 } })) as never)
  const view = document.querySelector('.le-mail-view') as HTMLElement
  fireEvent.click(within(view).getByRole('button', { name: 'Als ungelesen markieren' }))
  await waitFor(() => expect(document.querySelectorAll('.le-inbox-toast')).toHaveLength(1))
  const toast = document.querySelector('.le-inbox-toast') as HTMLElement
  expect(toast.classList.contains('le-inbox-toast--inline')).toBe(mobile)
  expect(view.contains(toast)).toBe(mobile)
  expect(toast.textContent).toContain('Der Anbieter hat die Änderung nicht bestätigt. Prüfe die Mail nach dem nächsten Abruf.')
  expect(within(view).getByRole('button', { name: 'Als ungelesen markieren' })).toBeTruthy()
})

test('silent auto read preserves an existing undo toast', async () => {
  const { router, action } = setup({ unread: true, path: '/mail' })
  await screen.findByText('Termin')
  fireEvent.keyDown(document.body, { key: 'j' }); fireEvent.keyDown(document.body, { key: 'e' })
  expect(await screen.findByText('Rückgängig')).toBeTruthy()
  await act(async () => { await router.navigate({ to: '/mail/$messageId', params: { messageId: 'm2' } }) })
  await waitFor(() => expect(action.mock.calls.some(([options]) => options?.path?.message_id === 'm2' && options?.body?.kind === 'mark_read')).toBe(true))
  expect(screen.getByText('Rückgängig')).toBeTruthy()
})


test('loading displays placeholders and mobile back button', async () => {
  const { view } = setup({ mobile: true, loading: true })
  expect(await screen.findByRole('status', { name: '' })).toBeTruthy()
  expect(screen.getByText('Mail wird geladen …')).toBeTruthy()
  expect(view.container.querySelector('.le-mail-placeholder[aria-hidden="true"]')).toBeTruthy()
  expect(screen.getByRole('button', { name: 'Zurück zum Posteingang' })).toBeTruthy()
  await settle()
})

test('forward menu entry asks the assistant to forward this mail', async () => {
  const { request } = setup({ mobile: true }); await screen.findByRole('heading', { name: 'Termin' })
  fireEvent.click(screen.getByRole('button', { name: 'Weitere Aktionen' }))
  fireEvent.click(screen.getByRole('menuitem', { name: 'Weiterleiten' }))
  await waitFor(() => expect(request()).toMatchObject({ text: 'Leite diese Mail weiter.', context_message_id: 'm1' }))
  expect(request()?.account_id).toBe('a')
})

test('spam menu entry marks the mail as spam and leaves the opened mail', async () => {
  const { action, router } = setup({ mobile: true }); await screen.findByRole('heading', { name: 'Termin' })
  fireEvent.click(screen.getByRole('button', { name: 'Weitere Aktionen' }))
  fireEvent.click(screen.getByRole('menuitem', { name: 'Als Spam markieren' }))
  await waitFor(() => expect(action).toHaveBeenCalledWith({ path: { message_id: 'm1' }, body: { kind: 'spam' } }))
  await waitFor(() => expect(router.state.location.pathname).toBe('/mail'))
  expect(await screen.findByText('Mail als Spam markiert.')).toBeTruthy()
})

test('newsletter menu starts the contextual confirmation turn', async () => {
  const { request } = setup({ mobile: true }); await screen.findByRole('heading', { name: 'Termin' })
  fireEvent.click(screen.getByRole('button', { name: 'Weitere Aktionen' }))
  fireEvent.click(screen.getByRole('menuitem', { name: 'Newsletter abbestellen' }))
  await waitFor(() => expect(request()).toMatchObject({ text: 'Bestelle diesen Newsletter ab.', context_message_id: 'm1' }))
  expect(request()?.account_id).toBe('a')
  expect((screen.getByRole('button', { name: 'Antwort entwerfen' }) as HTMLButtonElement).disabled).toBe(true)
})

test.each([{ mobile: false }, { mobile: true }])('the more-actions button is always there; without an unsubscribe route that entry is disabled and explains why (%o)', async ({ mobile }) => {
  const original = mail.can_unsubscribe
  mail.can_unsubscribe = false
  try {
    const { request } = setup({ mobile }); await screen.findByRole('heading', { name: 'Termin' })
    const more = screen.getByRole('button', { name: 'Weitere Aktionen' })
    expect(more.getAttribute('aria-haspopup')).toBe('menu')
    fireEvent.click(more)
    const item = screen.getByRole('menuitem', { name: /Newsletter abbestellen/ })
    expect(item.getAttribute('aria-disabled')).toBe('true')
    expect(within(item).getByText('In dieser Mail steht kein Weg zum Abbestellen.')).toBeTruthy()
    fireEvent.click(item)
    expect(screen.getByRole('menuitem', { name: /Newsletter abbestellen/ })).toBeTruthy()
    await act(async () => { await new Promise(resolve => setTimeout(resolve, 20)) })
    expect(request()).toBeUndefined()
    expect(screen.getByRole('button', { name: 'Antwort entwerfen' }).hasAttribute('disabled')).toBe(false)
    expect(await Bun.file(new URL('../styles/ds-app.css', import.meta.url)).text()).toMatch(/\.le-menu-item\[aria-disabled="true"\][^{]*\{[^}]*cursor: not-allowed/u)
  } finally { mail.can_unsubscribe = original }
})

// Placement comes from floating.ts, which keeps the menu inside the viewport; no CSS rule positions it per context.
test('the "Weitere Aktionen" menu hangs from the start of its trigger in the split view', async () => {
  setup(); await screen.findByRole('heading', { name: 'Termin' })
  fireEvent.click(screen.getByRole('button', { name: 'Weitere Aktionen' }))
  expect(screen.getByRole('menu').classList.contains('le-menu--down-start')).toBe(true)
  expect(await Bun.file(new URL('../styles/ds-app.css', import.meta.url)).text()).not.toMatch(/\.le-mail-topbar[^{]*\.le-menu/u)
})

test('the "Weitere Aktionen" menu hangs from the end of its trigger below desktop, where the actions end the bar', async () => {
  setup({ mobile: true }); await screen.findByRole('heading', { name: 'Termin' })
  fireEvent.click(screen.getByRole('button', { name: 'Weitere Aktionen' }))
  expect(screen.getByRole('menu').classList.contains('le-menu--down-end')).toBe(true)
})

test('with an unsubscribe route the entry is enabled and has no hint', async () => {
  setup(); await screen.findByRole('heading', { name: 'Termin' })
  fireEvent.click(screen.getByRole('button', { name: 'Weitere Aktionen' }))
  const item = screen.getByRole('menuitem', { name: 'Newsletter abbestellen' })
  expect(item.hasAttribute('aria-disabled')).toBe(false)
  expect(item.querySelector('.le-menu-sub')).toBeNull()
  await settle()
})

const source = 'Received: from a\r\nSubject: Termin\r\n\r\n<b>fett</b>'
const originalData = { headers: [{ name: 'Received', value: 'from a' }, { name: 'Subject', value: 'Termin' }], source, truncated: false }
async function openOriginal() {
  await screen.findByRole('heading', { name: 'Termin' })
  const more = screen.getByRole('button', { name: 'Weitere Aktionen' })
  fireEvent.click(more)
  fireEvent.click(screen.getByRole('menuitem', { name: 'Original anzeigen' }))
  return { more, dialog: await screen.findByRole('dialog', { name: 'Original der Mail' }) }
}

test('original shows loading, then headers and literal source, fetched once; Escape closes and returns the focus', async () => {
  let resolve!: (value: unknown) => void
  const fetchOriginal = spyOn(sdk, 'mailMessageOriginal').mockImplementation((() => new Promise(done => { resolve = done })) as never)
  setup()
  const { more, dialog } = await openOriginal()
  // The scrim sits in the body: inside the page it would stack below the sticky label of the sidebar.
  expect(dialog.parentElement?.className).toBe('le-scrim'); expect(dialog.parentElement?.parentElement).toBe(document.body)
  expect(within(dialog).getByRole('status').textContent).toBe('Original wird abgerufen …')
  expect(document.activeElement).toBe(within(dialog).getByRole('button', { name: 'Schließen' }))
  await act(async () => { resolve({ data: originalData, response: { status: 200 } }) })
  expect(await within(dialog).findByText('Received')).toBeTruthy()
  expect(within(dialog).getByText('from a')).toBeTruthy()
  expect(within(dialog).getByRole('heading', { name: 'Kopfzeilen' })).toBeTruthy()
  expect(within(dialog).getByRole('heading', { name: 'Quelltext' })).toBeTruthy()
  expect(dialog.querySelector('pre')?.textContent).toBe(source)
  expect(dialog.querySelector('pre b')).toBeNull()
  expect(within(dialog).queryByRole('status')).toBeNull()
  expect(fetchOriginal.mock.calls).toEqual([[{ path: { message_id: 'm1' } }]])
  fireEvent.keyDown(dialog, { key: 'Escape' })
  await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())
  expect(document.activeElement).toBe(more)
})

test('a truncated original says so, an empty one too, and the close button closes', async () => {
  spyOn(sdk, 'mailMessageOriginal').mockImplementation((async () => ({ data: { headers: [], source: '', truncated: true }, response: { status: 200 } })) as never)
  setup({ mobile: true })
  const { dialog } = await openOriginal()
  expect(await within(dialog).findByText('Die Mail ist groß, deshalb siehst du hier nur den Anfang des Quelltexts.')).toBeTruthy()
  expect(within(dialog).getByText('Der Anbieter hat zu dieser Mail keinen Quelltext geliefert.')).toBeTruthy()
  expect(within(dialog).queryByRole('heading', { name: 'Kopfzeilen' })).toBeNull()
  fireEvent.click(within(dialog).getByRole('button', { name: 'Schließen' }))
  await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())
})

test.each([[409, 'Bei dieser Mail lässt sich das Original nicht abrufen.'], [404, 'Die Mail ist nicht mehr da.']])('a refused original (%i) explains itself and offers no retry', async (status, text) => {
  const fetchOriginal = spyOn(sdk, 'mailMessageOriginal').mockImplementation((async () => ({ error: { detail: { code: 'original_unavailable' } }, response: { status } })) as never)
  setup()
  const { dialog } = await openOriginal()
  expect((await within(dialog).findByRole('alert')).textContent).toBe(text)
  expect(within(dialog).queryByRole('button', { name: 'Noch mal versuchen' })).toBeNull()
  expect(fetchOriginal).toHaveBeenCalledTimes(1)
})

test('a provider failure offers a retry that fetches the original again', async () => {
  let fail = true
  const fetchOriginal = spyOn(sdk, 'mailMessageOriginal').mockImplementation((async () => fail ? { error: { detail: { code: 'provider_failed' } }, response: { status: 502 } } : { data: originalData, response: { status: 200 } }) as never)
  setup()
  const { dialog } = await openOriginal()
  expect(await within(dialog).findByText('Das Original ließ sich beim Anbieter nicht abrufen. Versuch es gleich noch mal.')).toBeTruthy()
  fail = false
  fireEvent.click(within(dialog).getByRole('button', { name: 'Noch mal versuchen' }))
  await waitFor(() => expect(dialog.querySelector('pre')?.textContent).toBe(source))
  expect(within(dialog).queryByRole('alert')).toBeNull()
  expect(fetchOriginal).toHaveBeenCalledTimes(2)
})

test('retrying keeps the focus in the dialog, and list shortcuts do nothing behind it', async () => {
  let answer!: (value: unknown) => void
  let calls = 0
  spyOn(sdk, 'mailMessageOriginal').mockImplementation((() => ++calls === 1 ? Promise.resolve({ error: { detail: { code: 'provider_failed' } }, response: { status: 502 } }) : new Promise(done => { answer = done })) as never)
  const { action } = setup()
  const { dialog } = await openOriginal()
  const retry = await within(dialog).findByRole('button', { name: 'Noch mal versuchen' })
  retry.focus()
  fireEvent.click(retry)
  // The button is gone while the original loads again.
  expect(await within(dialog).findByRole('status')).toBeTruthy()
  expect(within(dialog).queryByRole('button', { name: 'Noch mal versuchen' })).toBeNull()
  expect(document.activeElement).toBe(dialog)
  for (const target of [dialog, document.body]) for (const key of ['e', 'Delete', '#', 'u']) fireEvent.keyDown(target, { key })
  await settle()
  expect(action).not.toHaveBeenCalled()
  await act(async () => { answer({ data: originalData, response: { status: 200 } }) })
  await waitFor(() => expect(dialog.querySelector('pre')?.textContent).toBe(source))
  expect(dialog.contains(document.activeElement)).toBe(true)
})

test('closing drops the original: nothing stays in the cache, and opening again fetches it again', async () => {
  const fetchOriginal = spyOn(sdk, 'mailMessageOriginal').mockImplementation((async () => ({ data: originalData, response: { status: 200 } })) as never)
  const { client } = setup()
  const cached = () => client.getQueryCache().findAll({ queryKey: ['original'] }).length
  const first = await openOriginal()
  await waitFor(() => expect(first.dialog.querySelector('pre')?.textContent).toBe(source))
  expect(cached()).toBe(1)
  fireEvent.keyDown(first.dialog, { key: 'Escape' })
  await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())
  await waitFor(() => expect(cached()).toBe(0))
  const second = await openOriginal()
  await waitFor(() => expect(second.dialog.querySelector('pre')?.textContent).toBe(source))
  expect(fetchOriginal).toHaveBeenCalledTimes(2)
})

test('an answer that arrives after closing is dropped as well', async () => {
  let answer!: (value: unknown) => void
  spyOn(sdk, 'mailMessageOriginal').mockImplementation((() => new Promise(done => { answer = done })) as never)
  const { client } = setup()
  const { dialog } = await openOriginal()
  expect(within(dialog).getByRole('status')).toBeTruthy()
  fireEvent.click(within(dialog).getByRole('button', { name: 'Schließen' }))
  await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())
  await act(async () => { answer({ data: originalData, response: { status: 200 } }) })
  await waitFor(() => expect(client.getQueryCache().findAll({ queryKey: ['original'] })).toHaveLength(0))
  expect(screen.queryByRole('dialog')).toBeNull()
})

test('each mail gets its own original', async () => {
  const fetchOriginal = spyOn(sdk, 'mailMessageOriginal').mockImplementation((async (options: { path: { message_id: string } }) => ({ data: { headers: [], source: `Quelle ${options.path.message_id}`, truncated: false }, response: { status: 200 } })) as never)
  const { router } = setup()
  const first = await openOriginal()
  await waitFor(() => expect(first.dialog.querySelector('pre')?.textContent).toBe('Quelle m1'))
  fireEvent.keyDown(first.dialog, { key: 'Escape' })
  await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())
  await act(async () => { await router.navigate({ to: '/mail/$messageId', params: { messageId: 'm2' } }) })
  await screen.findByRole('heading', { name: 'Zweite' })
  fireEvent.click(screen.getByRole('button', { name: 'Weitere Aktionen' }))
  fireEvent.click(screen.getByRole('menuitem', { name: 'Original anzeigen' }))
  const second = await screen.findByRole('dialog', { name: 'Original der Mail' })
  await waitFor(() => expect(second.querySelector('pre')?.textContent).toBe('Quelle m2'))
  expect(fetchOriginal.mock.calls.map(([options]) => (options as { path: { message_id: string } }).path.message_id)).toEqual(['m1', 'm2'])
})

test('moving to another mail closes the dialog, fetches nothing for that mail and does not reopen on the way back', async () => {
  const fetchOriginal = spyOn(sdk, 'mailMessageOriginal').mockImplementation((async () => ({ error: { detail: { code: 'provider_failed' } }, response: { status: 502 } })) as never)
  const { router } = setup()
  const { dialog } = await openOriginal()
  ;(await within(dialog).findByRole('button', { name: 'Noch mal versuchen' })).focus()
  await act(async () => { await router.navigate({ to: '/mail/$messageId', params: { messageId: 'm2' } }) })
  await screen.findByRole('heading', { name: 'Zweite' })
  expect(screen.queryByRole('dialog')).toBeNull()
  await act(async () => { await router.navigate({ to: '/mail/$messageId', params: { messageId: 'm1' } }) })
  await screen.findByRole('heading', { name: 'Termin' })
  await settle()
  expect(screen.queryByRole('dialog')).toBeNull()
  expect(fetchOriginal.mock.calls.map(([options]) => (options as { path: { message_id: string } }).path.message_id)).toEqual(['m1'])
})

test('where the original cannot be fetched the entry is disabled, explains why and opens nothing', async () => {
  const fetchOriginal = spyOn(sdk, 'mailMessageOriginal')
  mail.can_show_original = false
  try {
    setup(); await screen.findByRole('heading', { name: 'Termin' })
    fireEvent.click(screen.getByRole('button', { name: 'Weitere Aktionen' }))
    const item = screen.getByRole('menuitem', { name: /Original anzeigen/ })
    expect(item.getAttribute('aria-disabled')).toBe('true')
    expect(within(item).getByText('Bei diesem Konto lässt sich das Original nicht abrufen.')).toBeTruthy()
    fireEvent.click(item)
    await settle()
    expect(screen.queryByRole('dialog')).toBeNull()
    expect(fetchOriginal).not.toHaveBeenCalled()
  } finally { mail.can_show_original = true }
})

test('other load errors can retry or return to the filtered inbox', async () => {
  const { router, get } = setup({ mobile: true, failed: true, path: '/mail/m1?unread=true' })
  expect(await screen.findByText('Die Mail konnte nicht geladen werden. Versuch es gleich noch mal.')).toBeTruthy()
  expect(get.mock.calls.length).toBe(3)
  fireEvent.click(screen.getByRole('button', { name: 'Noch mal versuchen' }))
  await waitFor(() => expect(get.mock.calls.length).toBeGreaterThan(3))
  fireEvent.click(await screen.findByRole('button', { name: 'Zum Posteingang' }))
  await waitFor(() => expect(router.state.location.pathname).toBe('/mail'))
  expect(router.state.location.searchStr).toContain('unread=true')
})


const insightData: InsightOut = { points: ['Erster Punkt', '**fett**', 'Dritter Punkt', 'Vierter Punkt'], deadline: '2026-11-20', followups: ['sender_mails', 'add_to_calendar', 'create_task'], needs_reply: false, model: 'm', created_at: '' }

test.each([
  [new Date(2026, 11, 31, 12), 'Frist Fr., 20.11.'],
  [new Date(2027, 0, 1, 12), 'Frist Fr., 20.11.2026'],
] as const)('insight shows loading then up to three literal points and a deadline on %s', async (now, deadline) => {
  setSystemTime(now)
  let finish!: (value: { data: InsightOut }) => void
  const { view } = setup({ insight: () => new Promise(resolve => { finish = resolve }) })
  const section = await screen.findByRole('region', { name: 'Zusammenfassung von liam-e' })
  expect(section.getAttribute('aria-busy')).toBe('true')
  expect(within(section).getByText('Zusammenfassung wird erstellt …')).toBeTruthy()
  expect(section.querySelectorAll('[aria-hidden="true"] .le-insight-placeholder-line')).toHaveLength(3)
  await act(async () => { finish({ data: insightData }) })
  expect(await within(section).findByText('Erster Punkt')).toBeTruthy()
  expect(within(section).getByText('**fett**')).toBeTruthy()
  expect(section.querySelector('strong')).toBeNull()
  expect(within(section).getByText(deadline)).toBeTruthy()
  expect(within(section).queryByText('Vierter Punkt')).toBeNull()
  expect(within(section).getByRole('button', { name: 'Mails vom Absender' })).toBeTruthy()
  expect(within(section).queryByText('Aufgabe anlegen')).toBeNull()
  expect(view.container.querySelector('.le-mail-header')?.nextElementSibling?.classList.contains('le-mail-filing')).toBe(true)
  expect(view.container.querySelector('.le-mail-filing')?.nextElementSibling).toBe(section)
  expect(section.nextElementSibling?.classList.contains('le-mail-text')).toBe(true)
})

test('insight error shows quiet fallback without retry', async () => {
  const { getInsight } = setup({ insight: async () => { throw { detail: { code: 'insight_unavailable' }, status: 503 } } })
  expect(await screen.findByText('Das Modell antwortet gerade nicht, deshalb fehlt die Zusammenfassung. Öffne die Mail gleich noch mal.')).toBeTruthy()
  expect(getInsight.mock.calls.length).toBe(1)
})

test('a model server refusing access names the server, not Mistral', async () => {
  const { getInsight } = setup({ insight: async () => { throw { detail: { code: 'insight_model_server_access' }, status: 503 } } })
  expect(await screen.findByText('Der Modellserver lehnt die Anfrage ab, deshalb fehlt die Zusammenfassung. Die Mail neu zu öffnen hilft erst, wenn LLM_API_KEY oder der Zugang am Server geklärt ist.')).toBeTruthy()
  expect(screen.queryByText(/Mistral/)).toBeNull()
  expect(getInsight.mock.calls.length).toBe(1)
})

test('blocked model access says that reopening will not help, without retry', async () => {
  const { getInsight } = setup({ insight: async () => { throw { detail: { code: 'insight_model_access' }, status: 503 } } })
  expect(await screen.findByText('Mistral sperrt gerade den Zugang zum Modell, deshalb fehlt die Zusammenfassung. Die Mail neu zu öffnen hilft erst, wenn der Zugang in Mistral Studio wieder frei ist.')).toBeTruthy()
  expect(screen.queryByText('Das Modell antwortet gerade nicht, deshalb fehlt die Zusammenfassung. Öffne die Mail gleich noch mal.')).toBeNull()
  expect(getInsight.mock.calls.length).toBe(1)
})

test('insight followup sends its fixed prompt with context and disables chips while working', async () => {
  const { request } = setup({ insight: async () => ({ data: insightData }) })
  fireEvent.click(await screen.findByRole('button', { name: 'Mails vom Absender' }))
  await waitFor(() => expect(request()).toMatchObject({ text: de.mail.senderMailsPrompt, context_message_id: 'm1' }))
  expect(request()?.account_id).toBe('a')
  expect((screen.getByRole('button', { name: 'Termin eintragen' }) as HTMLButtonElement).disabled).toBe(true)
})

test('the task followup starts the task-enabled turn for the mail account', async () => {
  const { request } = setup({ insight: async () => ({ data: { ...insightData, followups: ['create_task'] } }) })
  fireEvent.click(await screen.findByRole('button', { name: 'Aufgabe anlegen' }))
  await waitFor(() => expect(request()).toMatchObject({ text: de.taskChat.prompt, context_message_id: 'm1', task_source: 'account', task_source_account_id: 'a' }))
})

test('the unsubscribe chip starts the unsubscribe turn', async () => {
  const { request } = setup({ insight: async () => ({ data: { ...insightData, followups: ['unsubscribe'] } }) })
  fireEvent.click(await screen.findByRole('button', { name: 'Newsletter abbestellen' }))
  await waitFor(() => expect(request()).toMatchObject({ text: de.mail.unsubscribePrompt, context_message_id: 'm1' }))
})

test('no calendar chip without a writable default calendar', async () => {
  setup({ calendarDefault: null, insight: async () => ({ data: insightData }) })
  const section = await screen.findByRole('region', { name: 'Zusammenfassung von liam-e' })
  expect(await within(section).findByRole('button', { name: 'Mails vom Absender' })).toBeTruthy()
  await settle()
  expect(within(section).queryByRole('button', { name: 'Termin eintragen' })).toBeNull()
})

for (const source of [{ is_active: false, chat_access: 'paused' }, { is_active: true, chat_access: 'read_only' }]) {
  test(`no calendar chip when the default calendar is ${source.chat_access}`, async () => {
    setup({ insight: async () => ({ data: insightData }) })
    spyOn(sdk, 'calendarSourcesList').mockResolvedValue({ data: [{ id: 's', name: 'Planung', capabilities: ['read'], ...source }] } as never)
    const section = await screen.findByRole('region', { name: 'Zusammenfassung von liam-e' })
    expect(await within(section).findByRole('button', { name: 'Mails vom Absender' })).toBeTruthy()
    await settle()
    expect(within(section).queryByRole('button', { name: 'Termin eintragen' })).toBeNull()
  })
}

test('mail outside the chat grant shows no insight chips', async () => {
  setup({ insight: async () => ({ data: insightData }) })
  spyOn(sdk, 'chatSettingsGet').mockResolvedValue({ data: { version: 4, account_ids: [] } } as never)
  const section = await screen.findByRole('region', { name: 'Zusammenfassung von liam-e' })
  await within(section).findByText('Erster Punkt')
  await settle()
  expect(section.querySelector('.le-suggestions')).toBeNull()
})

test('stale free-text followups and an unsubscribe without a route show no chip', async () => {
  const original = mail.can_unsubscribe
  mail.can_unsubscribe = false
  try {
    setup({ insight: async () => ({ data: { ...insightData, points: ['Punkt'], followups: ['Rechnung bezahlen', 'unsubscribe'] as never } }) })
    const section = await screen.findByRole('region', { name: 'Zusammenfassung von liam-e' })
    await within(section).findByText('Punkt')
    expect(section.querySelector('.le-suggestions')).toBeNull()
    expect(within(section).queryByText('Rechnung bezahlen')).toBeNull()
  } finally { mail.can_unsubscribe = original }
})

test('empty insight renders no box', async () => {
  const { getInsight } = setup()
  await screen.findByRole('heading', { name: 'Termin' })
  await waitFor(() => expect(getInsight.mock.calls.length).toBe(1))
  await waitFor(() => expect(screen.queryByRole('region', { name: 'Zusammenfassung von liam-e' })).toBeNull())
})


test('insight followup opens the conversation when the turn starts', async () => {
  const { router, request } = setup({ stream: true, insight: async () => ({ data: insightData }) })
  fireEvent.click(await screen.findByRole('button', { name: 'Termin eintragen' }))
  await waitFor(() => expect(request()).toMatchObject({ text: de.mail.calendarPrompt, context_message_id: 'm1' }))
  await waitFor(() => expect(router.state.location.pathname).toBe('/chat/c1'))
})


test('an excluded mail cannot start a reply from the reader', async () => {
  const { requests } = setup()
  spyOn(sdk, 'chatSettingsGet').mockResolvedValue({ data: { version: 4, account_ids: [] } } as never)
  const draft = await screen.findByRole('button', { name: 'Antwort entwerfen' }) as HTMLButtonElement
  await waitFor(() => expect(draft.disabled).toBe(true))
  expect(screen.getByRole('note').textContent).toBe(de.errors.chat_account_not_granted)
  fireEvent.click(draft)
  await settle()
  expect(requests).toHaveLength(0)
})

test('chat-started menu actions are disabled outside the chat grant, with the reason', async () => {
  setup()
  spyOn(sdk, 'chatSettingsGet').mockResolvedValue({ data: { version: 4, account_ids: [] } } as never)
  await waitFor(() => expect((screen.getByRole('button', { name: 'Antwort entwerfen' }) as HTMLButtonElement).disabled).toBe(true))
  fireEvent.click(screen.getByRole('button', { name: 'Weitere Aktionen' }))
  for (const name of [de.taskChat.ask, 'Weiterleiten', 'Newsletter abbestellen']) {
    const item = await screen.findByRole('menuitem', { name: new RegExp(name) })
    expect(item.getAttribute('aria-disabled') === 'true' || (item as HTMLButtonElement).disabled).toBe(true)
  }
})

test('mail the chat cannot reference disables chat actions and shows no chips, even inside the grant', async () => {
  const original = (mail as { chat_reference?: boolean }).chat_reference
  ;(mail as { chat_reference?: boolean }).chat_reference = false
  try {
    const { requests } = setup({ insight: async () => ({ data: insightData }) })
    const section = await screen.findByRole('region', { name: 'Zusammenfassung von liam-e' })
    await within(section).findByText('Erster Punkt')
    await settle()
    expect(section.querySelector('.le-suggestions')).toBeNull()
    expect(screen.getByRole('note').textContent).toBe(de.mail.chatUnverified)
    for (const name of ['Antwort entwerfen', de.mail.askInChat]) {
      const button = screen.getByRole('button', { name }) as HTMLButtonElement
      expect(button.disabled).toBe(true)
      fireEvent.click(button)
    }
    await settle()
    expect(requests).toHaveLength(0)
  } finally { (mail as { chat_reference?: boolean }).chat_reference = original }
})

test('the ask button is disabled outside the chat grant', async () => {
  setup()
  spyOn(sdk, 'chatSettingsGet').mockResolvedValue({ data: { version: 4, account_ids: [] } } as never)
  await waitFor(() => expect((screen.getByRole('button', { name: de.mail.askInChat }) as HTMLButtonElement).disabled).toBe(true))
})

test('a failed grant refresh keeps chat actions disabled for an excluded account', async () => {
  const { client } = setup()
  spyOn(sdk, 'chatSettingsGet').mockResolvedValue({ data: { version: 4, account_ids: [] } } as never)
  const ask = await screen.findByRole('button', { name: de.mail.askInChat }) as HTMLButtonElement
  await waitFor(() => expect(ask.disabled).toBe(true))
  spyOn(sdk, 'chatSettingsGet').mockRejectedValue(new Error('down') as never)
  await act(async () => { await client.refetchQueries() })
  await settle()
  expect((screen.getByRole('button', { name: de.mail.askInChat }) as HTMLButtonElement).disabled).toBe(true)
  expect(screen.getByRole('note').textContent).toBe(de.errors.chat_account_not_granted)
})

test('refused model access in the reader explains itself without a retry', async () => {
  setup()
  globalThis.fetch = ((_url: unknown, _init: RequestInit) => Promise.resolve(new Response('event: error\ndata: {"event":"error","code":"model_access"}\n\n'))) as typeof fetch
  fireEvent.click(await screen.findByRole('button', { name: 'Antwort entwerfen' }))
  expect(await screen.findByText(de.errors.model_access)).toBeTruthy()
  expect(screen.queryByRole('button', { name: de.chat.retry })).toBeNull()
})

test('reading Gmail Studio mail leaves UNREAD untouched and disables label actions', async () => {
  const { action } = setup({ unread: true, limited: true })
  const notice = 'Mail-Aktionen sind für dieses Gmail-Konto erst nach Prüfung der Verbindung verfügbar.'
  await screen.findByText(notice)
  expect(screen.queryByText('Diese Aktion ist für dieses Gmail-Konto in Mistral Studio nicht verfügbar.')).toBeNull()
  await settle()
  expect(action).not.toHaveBeenCalled()
  const controls = screen.getByRole('button', { name: 'Weitere Aktionen' })
  fireEvent.click(controls)
  expect((await screen.findByRole('menuitem', { name: /Als Spam markieren/ })).getAttribute('aria-disabled')).toBe('true')
})

test('the paused mail notice opens Accounts and Spam keeps its unsupported reason', async () => {
  const { router, action } = setup({ limited: true, paused: true })
  const hint = await screen.findByText('Mail-Aktionen für dieses Konto sind pausiert.')
  const notice = hint.closest<HTMLElement>('[role="status"]')!
  expect(notice.textContent).not.toContain('erneut an')
  fireEvent.click(screen.getByRole('button', { name: 'Weitere Aktionen' }))
  const spam = await screen.findByRole('menuitem', { name: /Als Spam markieren/ })
  expect(spam.getAttribute('aria-disabled')).toBe('true')
  expect(spam.textContent).toContain(de.errors.provider_action_unsupported)
  expect(spam.textContent).not.toContain('pausiert')
  fireEvent.keyDown(spam, { key: 'Escape' })
  fireEvent.click(within(notice).getByRole('button', { name: 'Konten' }))
  await waitFor(() => expect(router.state.location.pathname).toBe('/accounts'))
  expect(action).not.toHaveBeenCalled()
})

test('the reader offers no archive, trash or spam for mail in a named provider folder', async () => {
  const { action } = setup({ folder: 'named' })
  await screen.findByRole('heading', { name: 'Termin' })
  // Scope to the reading pane: the split view mounts the list next to the reader.
  const reading = document.querySelector<HTMLElement>('.le-inbox-reading')!
  // Read status and the star stay offered; archive and trash are not.
  expect(within(reading).getByRole('button', { name: 'Als ungelesen markieren' })).toBeTruthy()
  expect(within(reading).queryByRole('button', { name: 'Archivieren' })).toBeNull()
  expect(within(reading).queryByRole('button', { name: 'In den Papierkorb' })).toBeNull()
  fireEvent.click(within(reading).getByRole('button', { name: 'Weitere Aktionen' }))
  const menu = await screen.findByRole('menu')
  expect(within(menu).queryByRole('menuitem', { name: /Als Spam markieren/ })).toBeNull()
  expect(within(menu).getByRole('menuitem', { name: /Als wichtig markieren/ })).toBeTruthy()
  fireEvent.keyDown(menu, { key: 'Escape' })
  expect(action).not.toHaveBeenCalled()
})

test.each([['archive', true], ['trash', false]] as const)('the reader offers the supported folder actions for %s', async (folder, canTrash) => {
  const { action } = setup({ mobile: true, folder })
  await screen.findByRole('heading', { name: 'Termin' })
  expect(screen.queryByRole('button', { name: de.controls.archive })).toBeNull()
  expect(Boolean(screen.queryByRole('button', { name: de.controls.trash }))).toBe(canTrash)
  expect(screen.getByRole('button', { name: de.controls.markUnread })).toBeTruthy()
  fireEvent.click(screen.getByRole('button', { name: de.mail.more }))
  expect(Boolean(within(await screen.findByRole('menu')).queryByRole('menuitem', { name: de.mail.spam }))).toBe(canTrash)
  expect(action).not.toHaveBeenCalled()
})

test.each(['spam', 'trash'])('imported %s stays plain text without actions, insight or remote content', async folder => {
  const html = spyOn(sdk, 'mailMessageHtmlGet')
  const { action, getInsight, client } = setup({ mobile: true, unread: true, folder, imported: true })
  client.setQueryData(['mail', 'html', 'm1'], { html: '<img src="https://images.example.org/pixel">' })
  await screen.findByText(de.mail.importedReadOnly)
  await settle()
  expect(screen.getByText(mail.body_text)).toBeTruthy()
  expect(document.querySelector('iframe, img')).toBeNull()
  for (const name of [de.mail.askInChat, de.mail.more, de.mail.reply, de.controls.markRead]) {
    expect(screen.queryByRole('button', { name })).toBeNull()
  }
  expect(action).not.toHaveBeenCalled()
  expect(html).not.toHaveBeenCalled()
  expect(getInsight).not.toHaveBeenCalled()
})

test('opening unread sent mail keeps it readable without provider actions', async () => {
  const { action } = setup({ mobile: true, unread: true, folder: 'sent' })
  await screen.findByRole('heading', { name: 'Termin' })
  await settle()
  for (const name of [de.controls.archive, de.controls.trash, de.controls.markRead, de.controls.markUnread, de.mail.draftReply, de.mail.reply]) {
    expect(screen.queryByRole('button', { name })).toBeNull()
  }
  fireEvent.click(screen.getByRole('button', { name: de.mail.more }))
  const menu = await screen.findByRole('menu')
  for (const name of [de.mail.spam, de.mail.flag, de.mail.unflag, de.mail.forward, de.mail.unsubscribe]) {
    expect(within(menu).queryByRole('menuitem', { name })).toBeNull()
  }
  expect(within(menu).getByRole('menuitem', { name: de.mail.original })).toBeTruthy()
  expect(action).not.toHaveBeenCalled()
})

test.each([{ mobile: false, all: false }, { mobile: true, all: true }])('manual reply reviews the envelope and sends once outside the chat grant (%o)', async ({ mobile, all }) => {
  const { requests } = setup({ mobile })
  spyOn(sdk, 'chatSettingsGet').mockResolvedValue({ data: { version: 4, account_ids: [] } } as never)
  let accept!: () => void
  const send = spyOn(sdk, 'mailMessageReply').mockImplementation((() => new Promise(resolve => {
    accept = () => resolve({ data: { status: 'sent' } })
  })) as never)
  const name = all ? de.mail.replyAll : de.mail.reply
  fireEvent.click(await screen.findByRole('button', { name }))
  const editor = within(screen.getByRole('dialog', { name }))
  expect((screen.getByRole('button', { name: de.mail.draftReply }) as HTMLButtonElement).disabled).toBe(true)
  expect(editor.getByText(preview.sender)).toBeTruthy()
  expect(editor.getByText(preview.to[0]!)).toBeTruthy()
  expect(Boolean(editor.queryByText(preview.cc[0]!))).toBe(all)
  expect(editor.getByText(preview.subject)).toBeTruthy()
  expect(editor.getByRole('blockquote').textContent).toBe(preview.quote)
  expect(editor.getByText(de.controls.quoteFormat.html, { exact: false })).toBeTruthy()
  expect(await editor.findByText(de.controls.quoteImages.omitted)).toBeTruthy()
  const button = editor.getByRole('button', { name: de.controls.send }) as HTMLButtonElement
  expect(button.disabled).toBe(true)
  const field = editor.getByLabelText(de.mail.replyBody)
  fireEvent.change(field, { target: { value: 'Eine Antwort' } })
  const file = new File(['abc'], 'Brief.txt')
  const input = document.querySelector('input[type="file"]')!
  fireEvent.change(input, { target: { files: [file, new File(['d'], 'Note.txt')] } })
  fireEvent.click(editor.getByRole('button', { name: de.mail.removeFile('Note.txt') }))
  fireEvent.keyDown(field, { key: 'Enter' })
  expect(send).not.toHaveBeenCalled()
  fireEvent.click(button)
  fireEvent.click(button)
  expect(send).toHaveBeenCalledTimes(1)
  expect(send.mock.calls[0]?.[0]).toEqual({
    path: { message_id: mail.id },
    body: { mode: all ? 'reply_all' : 'reply', body: 'Eine Antwort', files: [file], request_id: expect.any(String), revision: preview.revision },
  })
  expect((field as HTMLTextAreaElement).readOnly).toBe(true)
  expect(requests).toEqual([])
  await act(async () => accept())
  expect(screen.queryByRole('dialog')).toBeNull()
  expect(await screen.findByText(de.mail.replySent)).toBeTruthy()
})

test('no extra recipients hides reply all and a refusal keeps text and files through cancel and navigation', async () => {
  const { router } = setup({ reply: { ...preview, cc: [] } })
  const send = spyOn(sdk, 'mailMessageReply').mockResolvedValue({ data: { status: 'failed' } } as never)
  fireEvent.click(await screen.findByRole('button', { name: de.mail.reply }))
  expect(screen.queryByRole('button', { name: de.mail.replyAll })).toBeNull()
  const field = screen.getByLabelText(de.mail.replyBody) as HTMLTextAreaElement
  fireEvent.change(field, { target: { value: 'Noch da' } })
  fireEvent.change(document.querySelector('input[type="file"]')!, { target: { files: [new File(['abc'], 'Note.txt')] } })
  fireEvent.click(screen.getByRole('button', { name: de.controls.send }))
  await screen.findByText(de.proposalErrors.send_failed)
  expect(field.readOnly).toBe(false)
  fireEvent.keyDown(field, { key: 'Escape' })
  fireEvent.click(screen.getByRole('button', { name: de.settingsUi.keepEditing }))
  act(() => { void router.navigate({ to: '/mail' }) })
  await screen.findByRole('dialog', { name: de.mail.discardReply })
  expect(router.state.location.pathname).toBe('/mail/m1')
  fireEvent.keyDown(document, { key: 'Escape' })
  await settle()
  expect(field.value).toBe('Noch da')
  expect(screen.getByRole('button', { name: de.mail.removeFile('Note.txt') })).toBeTruthy()
  fireEvent.click(screen.getByRole('button', { name: de.controls.cancel }))
  fireEvent.click(screen.getByRole('button', { name: de.mail.discardConfirm }))
  expect(screen.queryByRole('dialog')).toBeNull()
  expect(send).toHaveBeenCalledTimes(1)
})

test.each(['quote_too_large', 'message_too_large', 'attachment_too_large'] as const)('reply names the size refusal (%s) and keeps the editor open', async code => {
  setup()
  spyOn(sdk, 'mailMessageReply').mockResolvedValue({
    error: { detail: { code } }, response: new Response(null, { status: 413 }),
  } as never)
  fireEvent.click(await screen.findByRole('button', { name: de.mail.reply }))
  const field = screen.getByLabelText(de.mail.replyBody) as HTMLTextAreaElement
  fireEvent.change(field, { target: { value: 'Noch da' } })
  fireEvent.click(screen.getByRole('button', { name: de.controls.send }))
  await screen.findByText(de.proposalErrors[code])
  expect(field.value).toBe('Noch da')
  expect(field.readOnly).toBe(false)
})

test.each(['unconfirmed', 'network'])('a lost send outcome keeps a copy without offering another send (%s)', async failure => {
  setup({ mobile: true })
  const send = spyOn(sdk, 'mailMessageReply')
  if (failure === 'network') send.mockRejectedValue(new Error())
  else send.mockResolvedValue({ data: { status: 'unconfirmed' } } as never)
  fireEvent.click(await screen.findByRole('button', { name: de.mail.reply }))
  fireEvent.change(screen.getByLabelText(de.mail.replyBody), { target: { value: 'Zum Kopieren' } })
  fireEvent.click(screen.getByRole('button', { name: de.controls.send }))
  await screen.findByText(de.proposalErrors.send_unconfirmed)
  expect(screen.getByDisplayValue('Zum Kopieren')).toBeTruthy()
  expect(screen.queryByRole('button', { name: de.controls.send })).toBeNull()
  expect(screen.queryByText(de.proposalErrors.send_failed)).toBeNull()
  expect(send).toHaveBeenCalledTimes(1)
})

test('after a rejected upload the owner can remove the file and send the unchanged text', async () => {
  setup({ mobile: true })
  const send = spyOn(sdk, 'mailMessageReply')
    .mockResolvedValueOnce({ response: { status: 413 } } as never)
    .mockResolvedValueOnce({ data: { status: 'sent' } } as never)
  fireEvent.click(await screen.findByRole('button', { name: de.mail.reply }))
  fireEvent.change(screen.getByLabelText(de.mail.replyBody), { target: { value: 'Antwort ohne Datei' } })
  fireEvent.change(document.querySelector('input[type="file"]')!, { target: { files: [new File(['abc'], 'Note.txt')] } })
  fireEvent.click(screen.getByRole('button', { name: de.controls.send }))
  await screen.findByText(de.mail.replyFiles)
  fireEvent.click(screen.getByRole('button', { name: de.mail.removeFile('Note.txt') }))
  fireEvent.click(screen.getByRole('button', { name: de.controls.send }))
  await screen.findByText(de.mail.replySent)
  expect(send.mock.calls[1]?.[0].body).toMatchObject({ body: 'Antwort ohne Datei', files: [] })
})
