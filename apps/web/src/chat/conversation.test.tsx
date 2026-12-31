import { afterEach, expect, mock, spyOn, test } from 'bun:test'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { createMemoryHistory, createRootRoute, createRoute, createRouter, Outlet, RouterProvider } from '@tanstack/react-router'
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import * as sdk from '../api/generated/sdk.gen'
import type { ChatMessageOut, ChatTaskSettingsOut, ConversationOut, MailSummaryOut } from '../api/generated/types.gen'
import { Route as StartRoute } from '../routes/_app/index'
import { de } from '../i18n/de'
import { en } from '../i18n/en'
import { I18nProvider } from '../i18n/I18n'
import { Conversation, Suggestions, turnOrder } from './Conversation'
import { skillsQuery } from '../api/queries'
import { ChatSessionProvider, useChatSession } from './session'

const currentContext = {
  id: 'context', app_prompt_version: '10', mail_scope_version: 4, account_scope_json: '{"selection":null,"account_ids":["a"]}',
  prompt_revision_id: null, prompt_hash: null, preference_revision_id: null, revoked: false,
}
const originalFetch = globalThis.fetch
const originalMatchMedia = window.matchMedia
let stream: ReadableStreamDefaultController<Uint8Array>
let signal: AbortSignal
let history: ChatMessageOut[] = []
let runningUserId: string | null = null
let requestBody: Record<string, unknown>
let summary: MailSummaryOut = { accounts: [], unread_total: 0, newsletter_senders: 0, last_sync_at: null }
// A test can hold the account summary back to see the state while it loads.
let summaryGate: Promise<void> | null = null
// The saved task default of new conversations; a test sets it before `setup`.
const noTasks: ChatTaskSettingsOut = { version: 1, task_source: 'none', task_source_account_id: null, google_tasks_enabled: false }
let taskDefault = noTasks
function setup(path = '/', historyGone = false, selection: string | null = null, voiceTrigger = false, locale: 'de' | 'en' = 'de') {
  history = []
  requestBody = {}
  summary = { mail_scope_version: 4, accounts: [{ id: 'a', display_name: 'Privat', email_address: 'ich@example.com', provider: 'gmail', color_index: 0, state: 'ok' } as MailSummaryOut['accounts'][number]], unread_total: 0, newsletter_senders: 0, last_sync_at: null }
  window.matchMedia = ((query: string) => ({ matches: query !== '(max-width: 639px)' && query !== '(pointer: coarse)', addEventListener() {}, removeEventListener() {} })) as unknown as typeof window.matchMedia
  globalThis.fetch = ((_url: unknown, init: RequestInit) => { signal = init.signal!; requestBody = JSON.parse(String(init.body)) as Record<string, unknown>; return Promise.resolve(new Response(new ReadableStream({ start(c) { stream = c } }))) }) as typeof fetch
  spyOn(sdk, 'calendarSourcesList').mockResolvedValue({ data: [] } as never)
  spyOn(sdk, 'calendarSettingsGet').mockResolvedValue({ data: { version: 1, default_source_id: null } } as never)
  spyOn(sdk, 'promptsList').mockImplementation((async () => ({ data: [] })) as never)
  spyOn(sdk, 'skillsList').mockImplementation((async () => ({ data: [] })) as never)
  spyOn(sdk, 'chatTurnStop').mockResolvedValue({ data: true } as never)
  spyOn(sdk, 'chatHistory').mockImplementation((async () => { if (historyGone) throw { detail: { code: 'conversation_not_found' } }; return { data: history } }) as never)
  spyOn(sdk, 'mailSummary').mockImplementation((async () => { await summaryGate; return { data: summary } }) as never)
  spyOn(sdk, 'chatModelsList').mockImplementation((async () => ({ data: [] })) as never)
  // No owner is bound, so open cards offer no standing approval and look as they always did.
  spyOn(sdk, 'chatApprovalsGet').mockImplementation((async () => ({ data: { kinds: [], revision: 1, changed_at: null, owner_bound: false }, response: { ok: true } })) as never)
  spyOn(sdk, 'googleTasksGet').mockResolvedValue({ data: { binding_id: 'binding', needs_reconnect: false } } as never)
  spyOn(sdk, 'chatTaskSettingsGet').mockImplementation((async () => ({ data: taskDefault })) as never)
  spyOn(sdk, 'chatConversationsList').mockImplementation((async () => ({ data: [{ id: 'c', title: 'Test', model: 'm1', version: 5, running_user_message_id: runningUserId, prompt_revision_id: null, account_scope_json: JSON.stringify({ account_ids: selection ? [selection] : ['a'], selection }), created_at: '', updated_at: '' }] })) as never)
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, retryDelay: 0 } } })
  function VoiceTrigger() {
    const { send } = useChatSession()
    return <><button onClick={() => void send({ text: 'Hallo', conversation_id: 'c', voice_response: true }, { voiceAudio: { push() {}, end: async () => ({ playback: 'complete' as const }), fail() {} } })}>Test voice turn</button>
      <button onClick={() => void send({ text: 'Hallo', conversation_id: 'c', skill_id: 'skill-rules', skill_revision_id: 'rev-1' })}>Test skill turn</button></>
  }
  const root = createRootRoute({ component: () => <I18nProvider locale={locale}><QueryClientProvider client={client}><ChatSessionProvider>{voiceTrigger && <VoiceTrigger />}<Outlet /></ChatSessionProvider></QueryClientProvider></I18nProvider> })
  const start = createRoute({ getParentRoute: () => root, path: '/', validateSearch: StartRoute.options.validateSearch, component: StartRoute.options.component })
  const chat = createRoute({ getParentRoute: () => root, path: '/chat/$conversationId', component: function ChatRoute() { const { conversationId } = chat.useParams(); return <Conversation conversationId={conversationId} /> } })
  const mail = createRoute({ getParentRoute: () => root, path: '/mail/$messageId', component: () => <p>Mail</p> })
  const router = createRouter({ routeTree: root.addChildren([start, chat, mail]), history: createMemoryHistory({ initialEntries: [path] }) })
  render(<RouterProvider router={router} />)
  return { client, router }
}
function frame(value: object) { stream.enqueue(new TextEncoder().encode(`data: ${JSON.stringify(value)}\n\n`)) }
async function send() {
  const input = await screen.findByPlaceholderText('Frag etwas zu deinen Mails …')
  fireEvent.change(input, { target: { value: 'Meine Frage' } })
  fireEvent.click(screen.getByRole('button', { name: 'Senden' }))
}
afterEach(() => { cleanup(); mock.restore(); runningUserId = null; summaryGate = null; taskDefault = noTasks; globalThis.fetch = originalFetch; window.matchMedia = originalMatchMedia })

// A turn's context as history stores it, with the task access the conversation started with.
const scopedContext = (tasks: object, google = false) => ({
  ...currentContext, task_scope_json: JSON.stringify(tasks),
  ...(google ? { google_tasks_scope_json: JSON.stringify({ binding_id: 'binding', revision: 1, list_ids: ['list'] }) } : {}),
}) as ChatMessageOut['context']

test.each(['/', '/chat/c'])('the composer at %s has no favorites, task or Google Tasks control', async path => {
  taskDefault = { ...noTasks, task_source: 'all', google_tasks_enabled: true }
  setup(path)
  await screen.findByPlaceholderText(de.chat.placeholder)
  const composer = (await screen.findByRole('button', { name: de.controls.send })).closest('.le-composer') as HTMLElement
  expect(within(composer).queryAllByRole('button', { name: /Favorit|Aufgaben/u })).toHaveLength(0)
  expect(screen.queryAllByRole('button', { name: de.controls.composerOptions })).toHaveLength(0)
  expect(document.querySelector('.le-composer-options')).toBeNull()
})

test('a new conversation sends the saved task default and Google Tasks switch', async () => {
  taskDefault = { version: 3, task_source: 'unlinked', task_source_account_id: null, google_tasks_enabled: true }
  setup()
  await send()
  expect(requestBody).toMatchObject({ account_id: null, task_source: 'unlinked', google_tasks_enabled: true, expected_mail_scope_version: 4 })
  expect(requestBody.task_source_account_id).toBeUndefined()
  expect(requestBody.conversation_id).toBeUndefined()
})

test.each([null, 'binding'])('the composer leaves Google Tasks off when unavailable (%s)', async binding => {
  taskDefault = { ...noTasks, google_tasks_enabled: true }
  setup()
  spyOn(sdk, 'googleTasksGet').mockResolvedValue({ data: { binding_id: binding, needs_reconnect: !!binding } } as never)
  await send()
  expect(requestBody.google_tasks_enabled).toBe(false)
})

test('a failed Google Tasks status request keeps the saved default on for the first turn', async () => {
  taskDefault = { ...noTasks, google_tasks_enabled: true }
  setup()
  spyOn(sdk, 'googleTasksGet').mockRejectedValue({ detail: { code: 'settings_unavailable' } } as never)
  await send()
  expect(requestBody.google_tasks_enabled).toBe(true)
})

test('a new conversation without a saved default sends no tasks and no Google Tasks', async () => {
  setup()
  await send()
  expect(requestBody).toMatchObject({ task_source: 'none', google_tasks_enabled: false })
})

test('a new conversation sends the saved task account while the chat may use it', async () => {
  taskDefault = { ...noTasks, task_source: 'account', task_source_account_id: 'b' }
  setup()
  summary.accounts.push({ ...summary.accounts[0]!, id: 'b', display_name: 'Arbeit' })
  await send()
  expect(screen.queryByRole('button', { name: 'Alle Konten' })).toBeNull()
  expect(requestBody).toMatchObject({ account_id: null, task_source: 'account', task_source_account_id: 'b', expected_mail_scope_version: 4 })
})

test('with a mail account in focus the default "all" becomes that account plus personal tasks', async () => {
  taskDefault = { ...noTasks, task_source: 'all' }
  setup('/?chatAccount=a')
  summary.accounts.push({ ...summary.accounts[0]!, id: 'b', display_name: 'Arbeit' })
  await send()
  expect(requestBody).toMatchObject({ account_id: 'a', task_source: 'account_and_unlinked', task_source_account_id: 'a', google_tasks_enabled: false })
})

test('without a mail account in focus the default "all" stays "all"', async () => {
  taskDefault = { ...noTasks, task_source: 'all' }
  setup()
  await send()
  expect(requestBody).toMatchObject({ account_id: null, task_source: 'all' })
  expect(requestBody.task_source_account_id).toBeUndefined()
})

test.each([
  ['an unknown account', '/', 'gone'],
  ['another account than the one in focus', '/?chatAccount=a', 'b'],
] as const)('negative case: a default naming %s sends no tasks', async (_case, path, account) => {
  taskDefault = { ...noTasks, task_source: 'account', task_source_account_id: account, google_tasks_enabled: true }
  setup(path)
  // "b" is granted, yet not the account this conversation is limited to; "gone" is not granted at all.
  summary.accounts.push({ ...summary.accounts[0]!, id: 'b', display_name: 'Arbeit' })
  await send()
  expect(requestBody.text).toBe('Meine Frage')
  expect(requestBody.task_source).toBe('none')
  expect(requestBody.task_source_account_id).toBeUndefined()
})

test('negative case: with a mail account in focus a default of personal tasks only sends no tasks', async () => {
  taskDefault = { ...noTasks, task_source: 'unlinked' }
  setup('/?chatAccount=a')
  await send()
  expect(requestBody).toMatchObject({ account_id: 'a', task_source: 'none' })
})

test('a default that cannot be loaded sends no tasks', async () => {
  setup()
  spyOn(sdk, 'googleTasksGet').mockResolvedValue({ data: { binding_id: 'binding', needs_reconnect: false } } as never)
  spyOn(sdk, 'chatTaskSettingsGet').mockRejectedValue({ detail: { code: 'settings_unavailable' } } as never)
  await send()
  expect(requestBody).toMatchObject({ text: 'Meine Frage', task_source: 'none', google_tasks_enabled: false })
})

test.each([
  ['wider', { ...noTasks, task_source: 'all', google_tasks_enabled: true }, scopedContext({ source: 'unlinked' }), { task_source: 'unlinked', google_tasks_enabled: false }],
  ['narrower', noTasks, scopedContext({ source: 'account', account_id: 'a' }, true), { task_source: 'account', task_source_account_id: 'a', google_tasks_enabled: true }],
  ['wider', { ...noTasks, task_source: 'all', google_tasks_enabled: true }, scopedContext({ source: 'none' }), { task_source: 'none', google_tasks_enabled: false }],
] as const)('negative case: a %s default leaves an existing conversation on the task access of its history (%#)', async (_case, saved, context, sent) => {
  taskDefault = saved as ChatTaskSettingsOut
  setup('/chat/c')
  history = [{ ...historyRow('a1', 'assistant'), context }]
  await screen.findByText('Antwort a1')
  await send()
  expect(requestBody).toMatchObject({ conversation_id: 'c', ...sent })
  if (!('task_source_account_id' in sent)) expect(requestBody.task_source_account_id).toBeUndefined()
})

test('negative case: a conversation keeps the task access of its first turn when the default changes afterwards', async () => {
  taskDefault = { ...noTasks, task_source: 'all', google_tasks_enabled: true }
  const { client, router } = setup()
  await send()
  expect(requestBody).toMatchObject({ task_source: 'all', google_tasks_enabled: true })
  await act(async () => { frame({ event: 'start', conversation_id: 'c', user_message_id: 'u' }) })
  await waitFor(() => expect(router.state.location.pathname).toBe('/chat/c'))
  await act(async () => { frame({ event: 'done', conversation_id: 'c', message_id: 'm', stopped: false }) })
  taskDefault = { ...noTasks, version: 2 }
  act(() => { client.setQueryData(['chat-task-settings'], taskDefault) })
  const input = await screen.findByPlaceholderText(de.chat.placeholder)
  await waitFor(() => expect(screen.getByRole('button', { name: de.controls.send })).toBeTruthy())
  fireEvent.change(input, { target: { value: 'Noch eine Frage' } })
  fireEvent.click(screen.getByRole('button', { name: de.controls.send }))
  expect(requestBody).toMatchObject({ text: 'Noch eine Frage', conversation_id: 'c', task_source: 'all', google_tasks_enabled: true })
})

test('shows status, streams text and stops the answer', async () => {
  setup('/chat/c'); await send()
  await act(async () => { frame({ event: 'start', conversation_id: 'c', user_message_id: 'u' }); frame({ event: 'status', code: 'searching', count: 4 }) })
  expect((await screen.findByRole('status')).textContent).toBe('Durchsuche 4 Konten …')
  expect(screen.getByRole('button', { name: 'Anhalten' })).toBeTruthy()
  await act(async () => { frame({ event: 'delta', text: 'Eine Antwort' }) })
  expect(await screen.findByText('Eine Antwort')).toBeTruthy()
  expect(document.querySelector('.le-sr[aria-live="polite"]')?.textContent).toBe('')
  fireEvent.click(screen.getByRole('button', { name: 'Anhalten' }))
  await waitFor(() => expect(signal.aborted).toBe(true))
  expect(sdk.chatTurnStop).toHaveBeenCalledWith({ path: { conversation_id: 'c' }, body: { user_message_id: 'u' }, throwOnError: true })
  expect(await screen.findByText('Angehalten – die Antwort ist unvollständig.')).toBeTruthy()
  expect(screen.getByRole('button', { name: 'Noch mal fragen' }).closest('.le-chat-retry')).toBeTruthy()
})

for (const phase of ['stopped', 'error'] as const) test(`saved partial answer is shown once after ${phase}`, async () => {
  const { client } = setup('/chat/c'); await send()
  await act(async () => { frame({ event: 'start', conversation_id: 'c', user_message_id: 'u' }); frame({ event: 'delta', text: 'Teilantwort' }) })
  expect(await screen.findByText('Teilantwort')).toBeTruthy()
  const row = (id: string, role: 'user' | 'assistant', content: string): ChatMessageOut => ({ id, conversation_id: 'c', role, content, created_at: '', extras: {}, proposal: null, proposal_status: '', stopped: role === 'assistant', context: currentContext, tool_name: '' })
  history = [row('u', 'user', 'Meine Frage'), row('a', 'assistant', 'Teilantwort')]
  if (phase === 'stopped') fireEvent.click(screen.getByRole('button', { name: 'Anhalten' }))
  else await act(async () => { frame({ event: 'error', code: 'aborted' }) })
  await waitFor(() => expect(client.getQueryData(['history', 'c'])).toEqual(history))
  await waitFor(() => expect(screen.getAllByText('Teilantwort')).toHaveLength(1))
  expect(screen.getAllByText('Meine Frage')).toHaveLength(1)
  expect(screen.getByRole('button', { name: phase === 'stopped' ? 'Noch mal fragen' : 'Noch mal versuchen' })).toBeTruthy()
})

test.each([
  [[{ id: 'm2', label: 'Modell Zwei', group: 'general', is_default: false, availability: 'available' }], 'retry'],
  [[{ id: 'm1', label: 'Modell Eins', group: 'general', is_default: true, availability: 'unverified' }], 'new'],
] as const)('a removed model offers a retry only while another model can be chosen (%#)', async (models, action) => {
  const { client } = setup('/chat/c')
  act(() => { client.setQueryData(['models'], models) })
  fireEvent.change(await screen.findByPlaceholderText(de.chat.placeholder), { target: { value: 'Meine Frage' } })
  fireEvent.click(screen.getByRole('button', { name: de.controls.send }))
  await act(async () => { frame({ event: 'start', conversation_id: 'c', user_message_id: 'u' }); frame({ event: 'error', code: 'model_unknown' }) })
  const notice = (await screen.findByText(de.errors.model_unknown)).closest('[role="alert"]') as HTMLElement
  expect(within(notice).queryByRole('button', { name: de.chat.retry }) !== null).toBe(action === 'retry')
  expect(within(notice).queryByRole('button', { name: de.shell.newConversation }) !== null).toBe(action === 'new')
})

test.each([
  ['de', 'model_access', false],
  ['en', 'model_access', false],
  ['de', 'model_server_access', false],
  ['en', 'model_server_access', false],
  ['de', 'context_too_large', false],
  ['en', 'context_too_large', false],
  ['de', 'model_unavailable', true],
  ['en', 'model_unavailable', true],
] as const)('a %s %s error names its cause and offers a retry only when one can help', async (locale, code, retry) => {
  const texts = locale === 'de' ? de : en
  setup('/chat/c', false, null, false, locale)
  fireEvent.change(await screen.findByPlaceholderText(texts.chat.placeholder), { target: { value: 'Meine Frage' } })
  fireEvent.click(screen.getByRole('button', { name: texts.controls.send }))
  await act(async () => { frame({ event: 'start', conversation_id: 'c', user_message_id: 'u' }); frame({ event: 'error', code }) })
  const notice = await screen.findByText(texts.errors[code])
  expect(within(notice.closest('[role="alert"]') as HTMLElement).queryByRole('button', { name: texts.chat.retry }) !== null).toBe(retry)
  expect(screen.queryByRole('button', { name: texts.chat.retry }) !== null).toBe(retry)
  if (!retry) expect(notice.textContent).not.toMatch(/Versuch es gleich|Try again in a moment/u)
})

test('coarse pointer chat controls use the large touch target token', async () => {
  const css = await Bun.file(new URL('../styles/ds-app.css', import.meta.url)).text()
  const rule = css.match(/@media \(pointer: coarse\) \{ ([^{}]+)\{ ([^{}]+) \} \}/u)
  expect(rule).toBeTruthy()
  for (const selector of ['.le-chat-suggestions .le-chip', '.le-chat-header .le-menu-anchor .le-chip', '.le-chat-end .le-btn', '.le-chat-retry .le-btn', '.le-chat-reference .le-icon-btn']) expect(rule?.[1]).toContain(selector)
  expect(rule?.[2]).toContain('min-width: var(--control-height-lg)')
  expect(rule?.[2]).toContain('min-height: var(--control-height-lg)')
})

test('navigation after start preserves the stream through done', async () => {
  const { router } = setup(); await send()
  await act(async () => { frame({ event: 'start', conversation_id: 'c', user_message_id: 'u' }) })
  await waitFor(() => expect(router.state.location.pathname).toBe('/chat/c'))
  expect(signal.aborted).toBe(false)
  await act(async () => { frame({ event: 'delta', text: 'Kommt noch' }); frame({ event: 'done', conversation_id: 'c', message_id: 'm', stopped: false }) })
  expect(await screen.findByText('Kommt noch', { selector: 'p' })).toBeTruthy()
  const announcements = [...document.querySelectorAll('.le-chat-messages [aria-live]')].filter(element => element.textContent?.includes('Kommt noch'))
  expect(announcements).toHaveLength(1)
  expect(announcements[0]?.classList.contains('le-sr')).toBe(true)
  await waitFor(() => expect(screen.getByRole('button', { name: 'Senden' })).toBeTruthy())
  expect(signal.aborted).toBe(false)
})

test('account scope and composer focus survive navigation to the conversation', async () => {
  const { router } = setup()
  await send()
  expect(requestBody.account_id).toBeNull()
  expect(requestBody.expected_mail_scope_version).toBe(4)
  await act(async () => { frame({ event: 'start', conversation_id: 'c', user_message_id: 'u' }) })
  await waitFor(() => expect(router.state.location.pathname).toBe('/chat/c'))
  const input = await screen.findByPlaceholderText('Frag etwas zu deinen Mails …')
  expect(document.activeElement).toBe(input)
  await act(async () => { frame({ event: 'done', conversation_id: 'c', message_id: 'm', stopped: false }) })
  await waitFor(() => expect(screen.getByRole('button', { name: 'Senden' })).toBeTruthy())
  fireEvent.change(input, { target: { value: 'Noch eine Frage' } })
  fireEvent.click(screen.getByRole('button', { name: 'Senden' }))
  expect(requestBody.text).toBe('Noch eine Frage')
  expect(requestBody.account_id).toBeNull()
  expect(requestBody.expected_mail_scope_version).toBe(4)
  expect(requestBody.conversation_id).toBe('c')
})

test('a live follow-up keeps the central mail grant and calendars after navigation', async () => {
  setup()
  spyOn(sdk, 'calendarSourcesList').mockResolvedValue({ data: [{ id: 'work', name: 'Arbeit', is_active: true, chat_access: 'read_only' }] } as never)
  await send()
  await act(async () => { frame({ event: 'start', conversation_id: 'c', user_message_id: 'u' }); frame({ event: 'suggestions', items: ['Weiter fragen'] }); frame({ event: 'done', conversation_id: 'c', message_id: 'm', stopped: false }) })
  fireEvent.click(await screen.findByRole('button', { name: 'Weiter fragen' }))
  expect(requestBody.text).toBe('Weiter fragen')
  expect(requestBody.calendar_source_ids).toBeUndefined()
  expect(requestBody.account_id).toBeNull()
  expect(requestBody.expected_mail_scope_version).toBe(4)
  expect(requestBody.conversation_id).toBe('c')
})

test('a history suggestion after reload uses the saved account', async () => {
  const { client } = setup('/chat/c', false, 'a')
  await screen.findByRole('button', { name: 'Senden' })
  act(() => { client.setQueryData(['history', 'c'], [historyRow('answer', 'assistant', { suggestions: ['Weiter fragen'] })]) })
  fireEvent.click(await screen.findByRole('button', { name: 'Weiter fragen' }))
  expect(requestBody.account_id).toBe('a')
  expect(requestBody.skill_id).toBeUndefined()
})

test('after a reload a saved skill chip stays hidden, since an ended skill looks the same', async () => {
  const { client } = setup('/chat/c', false, 'a')
  await screen.findByRole('button', { name: 'Senden' })
  const skill = { id: 'skill-creator', origin: 'builtin' as const, revision_id: 'rev-1', slug: 'skill-creator', version: 1 }
  const live = [{ id: 'skill-creator', origin: 'builtin', revision_id: 'rev-1', slug: 'skill-creator', status: 'active', name: 'Skill', description: '', instructions: '', allowed_tools: [], content_hash: '' }]
  act(() => { client.setQueryData(skillsQuery().queryKey, live as never); client.setQueryData(['history', 'c'], [historyRow('answer', 'assistant', { suggestions: ['Skill speichern'], skill })]) })
  await act(async () => { await new Promise(resolve => setTimeout(resolve, 0)) })
  expect(screen.queryByRole('button', { name: 'Skill speichern' })).toBeNull()
})

for (const [slug, resent] of [['mail_rules', false], ['daily_briefing', true]] as const) {
  test(`a follow-up suggestion after a ${slug} turn ${resent ? 'repeats' : 'does not repeat'} the skill`, async () => {
    const { client } = setup('/chat/c', false, null, true)
    await screen.findByRole('button', { name: 'Senden' })
    const skill = { id: 'skill-rules', origin: 'builtin', revision_id: 'rev-1', slug, status: 'active', name: 'Skill', description: '', instructions: '', allowed_tools: [], content_hash: '', version: 1 }
    act(() => { client.setQueryData(skillsQuery().queryKey, [skill] as never) })
    fireEvent.click(screen.getByRole('button', { name: 'Test skill turn' }))
    await waitFor(() => expect(requestBody.skill_id).toBe('skill-rules'))
    await act(async () => { frame({ event: 'start', conversation_id: 'c', user_message_id: 'u' }); frame({ event: 'suggestions', items: ['Weiter fragen'] }); frame({ event: 'done', conversation_id: 'c', message_id: 'm', stopped: false }) })
    fireEvent.click(await screen.findByRole('button', { name: 'Weiter fragen' }))
    await waitFor(() => expect(requestBody.text).toBe('Weiter fragen'))
    if (resent) expect(requestBody.skill_id).toBe('skill-rules')
    else expect(requestBody.skill_id).toBeUndefined()
    expect(requestBody.skill_revision_id).toBe(resent ? 'rev-1' : undefined)
  })
}

test('reload restores the saved account for the composer', async () => {
  setup('/chat/c', false, 'a')
  await screen.findByRole('button', { name: 'Senden' })
  await send()
  expect(requestBody.account_id).toBe('a')
})

test('the pencil on a mail card keeps the live calendar scope after navigation', async () => {
  setup()
  spyOn(sdk, 'calendarSourcesList').mockResolvedValue({ data: [{ id: 'work', name: 'Arbeit', is_active: true, chat_access: 'read_only' }] } as never)
  await send()
  await act(async () => { frame({ event: 'start', conversation_id: 'c', user_message_id: 'u' }); frame({ event: 'mails', mails: [{ id: 'mail1', account_id: 'a', color_index: 0, subject: 'Frist', sender_name: 'Anna', snippet: 'Einwände bis Freitag möglich', internal_date: null, deadline: null, is_flagged: true }] }); frame({ event: 'done', conversation_id: 'c', message_id: 'm', stopped: false }) })
  expect(await screen.findByRole('img', { name: 'Dringend' })).toBeTruthy()
  expect(screen.getByText('Einwände bis Freitag möglich').classList.contains('le-mailref-snippet')).toBe(true)
  fireEvent.click(screen.getByRole('button', { name: 'Antwort entwerfen' }))
  expect(requestBody).toMatchObject({ text: 'Entwirf eine Antwort auf diese Mail.', conversation_id: 'c', context_message_id: 'mail1' })
  expect(requestBody.calendar_source_ids).toBeUndefined()
  expect(requestBody.expected_mail_scope_version).toBe(4)
})

test('an answer shows at most three follow-up suggestions', async () => {
  setup('/chat/c'); await send()
  await act(async () => { frame({ event: 'start', conversation_id: 'c', user_message_id: 'u' }); frame({ event: 'suggestions', items: ['Eins', 'Zwei', 'Drei', 'Vier'] }); frame({ event: 'done', conversation_id: 'c', message_id: 'm', stopped: false }) })
  expect(await screen.findByRole('button', { name: 'Drei' })).toBeTruthy()
  expect(screen.queryByRole('button', { name: 'Vier' })).toBeNull()
  expect(document.querySelectorAll('.le-chat-suggestions .le-chip')).toHaveLength(3)
})

test('a follow-up suggestion without a selected account uses the central grant', async () => {
  setup('/chat/c'); await send()
  await act(async () => { frame({ event: 'start', conversation_id: 'c', user_message_id: 'u' }); frame({ event: 'suggestions', items: ['Weiter fragen'] }); frame({ event: 'done', conversation_id: 'c', message_id: 'm', stopped: false }) })
  fireEvent.click(await screen.findByRole('button', { name: 'Weiter fragen' }))
  expect(requestBody.text).toBe('Weiter fragen')
  expect(requestBody.account_id).toBeNull()
})

test('history user message is not duplicated while streaming after navigation', async () => {
  const { client, router } = setup(); await send()
  history = [{ id: 'u', conversation_id: 'c', role: 'user', content: 'Meine Frage', created_at: '', extras: {}, proposal: null, proposal_status: '', stopped: false, context: currentContext, tool_name: '' }]
  await act(async () => { frame({ event: 'start', conversation_id: 'c', user_message_id: 'u' }); frame({ event: 'delta', text: 'Antwort' }) })
  await waitFor(() => expect(router.state.location.pathname).toBe('/chat/c'))
  expect(await screen.findByText('Antwort')).toBeTruthy()
  await waitFor(() => expect(client.getQueryData(['history', 'c'])).toEqual(history))
  expect(screen.getAllByText('Meine Frage')).toHaveLength(1)
})

test('history replaces the live turn when the answer is persisted', async () => {
  const { client } = setup('/chat/c'); await send()
  await act(async () => { frame({ event: 'start', conversation_id: 'c', user_message_id: 'u' }); frame({ event: 'delta', text: 'Gespeichert' }); frame({ event: 'done', conversation_id: 'c', message_id: 'm', stopped: false }) })
  expect(await screen.findByText('Gespeichert', { selector: 'p' })).toBeTruthy()
  const message: ChatMessageOut = { id: 'm', conversation_id: 'c', role: 'assistant', content: 'Gespeichert', created_at: '', extras: {}, proposal: null, proposal_status: '', stopped: false, context: currentContext, tool_name: '' }
  history = [message]
  act(() => { client.setQueryData(['history', 'c'], history) })
  await waitFor(() => expect(screen.queryByText('Meine Frage')).toBeNull())
  expect(screen.getAllByText('Gespeichert', { selector: 'p' })).toHaveLength(1)
})

test('cards a standing approval carried out arrive settled with undo, keep it in history and reload what they changed', async () => {
  const executed = (id: string): ChatMessageOut => ({ id, conversation_id: 'c', role: 'proposal', content: '', created_at: '', extras: {}, proposal_status: 'done', stopped: false, context: currentContext, tool_name: '', proposal: { kind: 'archive', reason: 'Erledigt.', standing_approval: true, items: [{ id: 'm', kind: 'mail', title: 'Rechnung', subtitle: 'Anna' }], result: { done: 1, undo_action_ids: [`undo-${id}`] } } })
  // An earlier turn's card, carried out long ago: the same kind, but not part of the turn that just ended.
  const old: ChatMessageOut = { ...executed('old'), context: { ...currentContext, id: 'earlier-turn' } }
  const answer: ChatMessageOut = { id: 'm', conversation_id: 'c', role: 'assistant', content: 'Fertig', created_at: '', extras: {}, proposal: null, proposal_status: '', stopped: false, context: currentContext, tool_name: '' }
  const confirm = spyOn(sdk, 'chatProposalConfirm')
  const undo = spyOn(sdk, 'mailActionsUndo').mockImplementation((async () => ({ data: { restored: ['undo-first'], skipped: [], expired: [], failed: [] } })) as never)
  const { client } = setup('/chat/c')
  await waitFor(() => expect(client.getQueryData(['history', 'c'])).toEqual([]))
  const invalidate = spyOn(client, 'invalidateQueries')
  let resolveHistory!: (value: { data: ChatMessageOut[] }) => void
  spyOn(sdk, 'chatHistory').mockImplementation((() => new Promise(resolve => { resolveHistory = resolve })) as never)
  await send()
  await act(async () => { frame({ event: 'start', conversation_id: 'c', user_message_id: 'u' }); frame({ event: 'proposal', message: executed('last') }); frame({ event: 'done', conversation_id: 'c', message_id: 'm', stopped: false }) })
  // The stream's card: done, explained, undoable, and never a confirm button or a confirm request.
  expect(await screen.findByText('1 Mail archiviert.')).toBeTruthy()
  expect(screen.getByText(de.chatApprovals.cardExecuted)).toBeTruthy()
  expect(screen.getAllByRole('button', { name: 'Rückgängig' })).toHaveLength(1)
  expect(screen.queryByRole('button', { name: '1 archivieren' })).toBeNull()
  for (const key of ['summary', 'messages', 'message']) expect(invalidate).toHaveBeenCalledWith({ queryKey: [key] })
  // History brings the turn's earlier card and an old one: only this turn's cards offer undo.
  await waitFor(() => expect(resolveHistory).toBeDefined())
  await act(async () => { resolveHistory({ data: [old, executed('first'), answer, executed('last')] }) })
  await waitFor(() => expect(screen.getAllByText('1 Mail archiviert.')).toHaveLength(3))
  expect(screen.getAllByText(de.chatApprovals.cardExecuted)).toHaveLength(3)
  expect(screen.getAllByRole('button', { name: 'Rückgängig' })).toHaveLength(2)
  fireEvent.click(screen.getAllByRole('button', { name: 'Rückgängig' })[0]!)
  await waitFor(() => expect(undo).toHaveBeenCalledWith({ body: { action_ids: ['undo-first'] }, throwOnError: true }))
  expect(await screen.findByText(de.proposal.undone)).toBeTruthy()
  expect(confirm).not.toHaveBeenCalled()
})

test.each(['error', 'stop'] as const)('a card a standing approval carried out keeps its undo when the answer ends with a model %s', async ending => {
  // Regression: only a finished answer delivers its card, so an archive that had already run showed
  // no „Rückgängig“ once the model failed or the owner stopped the answer.
  const turn = { ...currentContext, id: 'this-turn' }
  const row = (id: string, role: string, context: object, over: Partial<ChatMessageOut> = {}): ChatMessageOut => ({ id, conversation_id: 'c', role, content: '', created_at: '', extras: {}, proposal: null, proposal_status: '', stopped: false, context, tool_name: '', ...over } as ChatMessageOut)
  const executed = (id: string, context: object) => row(id, 'proposal', context, { proposal_status: 'done', proposal: { kind: 'archive', reason: 'Erledigt.', standing_approval: true, items: [{ id: 'm', kind: 'mail', title: 'Rechnung', subtitle: 'Anna' }], result: { done: 1, undo_action_ids: [`undo-${id}`] } } })
  const undo = spyOn(sdk, 'mailActionsUndo').mockImplementation((async () => ({ data: { restored: ['undo-ran'], skipped: [], expired: [], failed: [] } })) as never)
  const { client } = setup('/chat/c')
  await waitFor(() => expect(client.getQueryData(['history', 'c'])).toEqual([]))
  const invalidate = spyOn(client, 'invalidateQueries')
  await send()
  await act(async () => { frame({ event: 'start', conversation_id: 'c', user_message_id: 'u' }) })
  // What the server had saved when the answer broke off: the question and the card that already ran.
  history = [executed('old', { ...currentContext, id: 'earlier-turn' }), row('u', 'user', turn, { content: 'Meine Frage' }), executed('ran', turn)]
  if (ending === 'error') await act(async () => { frame({ event: 'error', code: 'model_unavailable' }) })
  else fireEvent.click(await screen.findByRole('button', { name: de.controls.stop }))
  await waitFor(() => expect(screen.getAllByText('1 Mail archiviert.')).toHaveLength(2))
  expect(screen.getAllByText(de.chatApprovals.cardExecuted)).toHaveLength(2)
  // Only the card of the turn that just broke off offers undo, and what it changed is reloaded.
  expect(screen.getAllByRole('button', { name: 'Rückgängig' })).toHaveLength(1)
  for (const key of ['summary', 'messages', 'message']) expect(invalidate).toHaveBeenCalledWith({ queryKey: [key] })
  fireEvent.click(screen.getByRole('button', { name: 'Rückgängig' }))
  await waitFor(() => expect(undo).toHaveBeenCalledWith({ body: { action_ids: ['undo-ran'] }, throwOnError: true }))
})

test.each(['error', 'stop'] as const)('a card a standing approval carried out keeps its undo when the owner retries after a model %s before the history is back', async ending => {
  // Regression: the retry starts a new turn, which used to forget the turn before it. Its card,
  // carried out before the answer broke off, then arrived with the delayed history without „Rückgängig“.
  const turn = { ...currentContext, id: 'this-turn' }
  const row = (id: string, role: string, context: object, over: Partial<ChatMessageOut> = {}): ChatMessageOut => ({ id, conversation_id: 'c', role, content: '', created_at: '', extras: {}, proposal: null, proposal_status: '', stopped: false, context, tool_name: '', ...over } as ChatMessageOut)
  const executed = (id: string, context: object) => row(id, 'proposal', context, { proposal_status: 'done', proposal: { kind: 'archive', reason: 'Erledigt.', standing_approval: true, items: [{ id: 'm', kind: 'mail', title: 'Rechnung', subtitle: 'Anna' }], result: { done: 1, undo_action_ids: [`undo-${id}`] } } })
  const undo = spyOn(sdk, 'mailActionsUndo').mockImplementation((async () => ({ data: { restored: ['undo-ran'], skipped: [], expired: [], failed: [] } })) as never)
  const { client } = setup('/chat/c')
  await waitFor(() => expect(client.getQueryData(['history', 'c'])).toEqual([]))
  const invalidate = spyOn(client, 'invalidateQueries')
  // The history that follows the broken-off answer stays out until the retry is under way.
  let resolveHistory: ((value: { data: ChatMessageOut[] }) => void) | undefined
  spyOn(sdk, 'chatHistory').mockImplementation((() => new Promise(resolve => { resolveHistory = resolve })) as never)
  await send()
  await act(async () => { frame({ event: 'start', conversation_id: 'c', user_message_id: 'u' }) })
  if (ending === 'error') await act(async () => { frame({ event: 'error', code: 'model_unavailable' }) })
  else fireEvent.click(await screen.findByRole('button', { name: de.controls.stop }))
  fireEvent.click(await screen.findByRole('button', { name: ending === 'error' ? 'Noch mal versuchen' : 'Noch mal fragen' }))
  await waitFor(() => expect(screen.getByRole('button', { name: de.controls.stop })).toBeTruthy())
  await act(async () => { frame({ event: 'start', conversation_id: 'c', user_message_id: 'u2' }) })
  expect(screen.queryByText('1 Mail archiviert.')).toBeNull()
  await waitFor(() => expect(resolveHistory).toBeDefined())
  await act(async () => {
    resolveHistory!({ data: [executed('old', { ...currentContext, id: 'earlier-turn' }), row('u', 'user', turn, { content: 'Meine Frage' }), executed('ran', turn),
      row('u2', 'user', { ...currentContext, id: 'retry-turn' }, { content: 'Meine Frage' })] })
  })
  await waitFor(() => expect(screen.getAllByText('1 Mail archiviert.')).toHaveLength(2))
  // The card of the turn before the retry still offers undo and reloads what it changed; old history does not.
  expect(screen.getAllByRole('button', { name: 'Rückgängig' })).toHaveLength(1)
  for (const key of ['summary', 'messages', 'message']) expect(invalidate).toHaveBeenCalledWith({ queryKey: [key] })
  fireEvent.click(screen.getByRole('button', { name: 'Rückgängig' }))
  await waitFor(() => expect(undo).toHaveBeenCalledWith({ body: { action_ids: ['undo-ran'] }, throwOnError: true }))
})

test('shows skipped unsubscribe senders in history even without a proposal card', async () => {
  setup('/chat/c')
  history = [{
    id: 'm', conversation_id: 'c', role: 'assistant', content: 'Fertig', created_at: '',
    proposal: null, proposal_status: '', stopped: false, context: currentContext, tool_name: '',
    extras: { skipped_unsubscribes: [
      { address: 'news@example.test', reason: 'no_usable_route' },
      { address: 'other@example.test', reason: 'item_limit' },
      { reason: 'sender_not_found' },
      { reason: 'no_usable_route', ...{ sender_id: 'a|unresolved model text' } },
    ] },
  }]
  expect(await screen.findByText(/Kein nutzbarer Weg zum Abbestellen für news@example.test./)).toBeTruthy()
  expect(screen.getByText('Ein Absender wurde nicht gefunden.')).toBeTruthy()
  expect(screen.queryByText(/unresolved model text/)).toBeNull()
  expect(screen.getByText('Die Karte ist voll. Für other@example.test brauchst du eine weitere Karte.')).toBeTruthy()
})

test('selection survives the live proposal being replaced by history', async () => {
  const proposal: ChatMessageOut = { id: 'p', conversation_id: 'c', role: 'proposal', content: '', created_at: '', extras: {}, proposal_status: 'pending', stopped: false, context: currentContext, tool_name: '', proposal: { kind: 'unsubscribe', reason: 'Nicht mehr gelesen.', items: [{ id: 'a', kind: 'sender', title: 'Alpha', subtitle: '', method: 'post' }, { id: 'b', kind: 'sender', title: 'Beta', subtitle: '', method: 'post' }] } }
  const answer: ChatMessageOut = { id: 'm', conversation_id: 'c', role: 'assistant', content: 'Fertig', created_at: '', extras: {}, proposal: null, proposal_status: '', stopped: false, context: currentContext, tool_name: '' }
  const confirm = spyOn(sdk, 'chatProposalConfirm').mockImplementation((async () => ({ data: { ...proposal, proposal_status: 'done' } })) as never)
  const { client } = setup('/chat/c')
  await waitFor(() => expect(client.getQueryData(['history', 'c'])).toEqual([]))
  let resolveHistory!: (value: { data: ChatMessageOut[] }) => void
  spyOn(sdk, 'chatHistory').mockImplementation((() => new Promise(resolve => { resolveHistory = resolve })) as never)
  await send()
  await act(async () => { frame({ event: 'start', conversation_id: 'c', user_message_id: 'u' }); frame({ event: 'proposal', message: proposal }); frame({ event: 'done', conversation_id: 'c', message_id: 'm', stopped: false }) })
  fireEvent.click(await screen.findByRole('checkbox', { name: /Beta/ }))
  await waitFor(() => expect(resolveHistory).toBeDefined())
  await act(async () => { resolveHistory({ data: [answer, proposal] }) })
  await waitFor(() => expect(client.getQueryData(['history', 'c'])).toEqual([answer, proposal]))
  const beta = await screen.findByRole('checkbox', { name: /Beta/ })
  expect((beta as HTMLInputElement).checked).toBe(false)
  fireEvent.click(screen.getByRole('button', { name: '1 abbestellen und archivieren' }))
  await waitFor(() => expect(confirm).toHaveBeenCalledWith({ path: { proposal_id: 'p' }, body: { selected_ids: ['a'], body: undefined }, throwOnError: true }))
  // The confirmed card replaces its button with the result; without waiting for that the update lands after the test.
  await waitFor(() => expect(screen.queryByRole('button', { name: '1 abbestellen und archivieren' })).toBeNull())
})

test('composer sends the focused account and grant revision and keeps text until acceptance', async () => {
  setup('/chat/c', false, 'a')
  await send()
  expect(requestBody.account_id).toBe('a')
  expect(requestBody.conversation_id).toBe('c')
  expect((screen.getByPlaceholderText('Frag etwas zu deinen Mails …') as HTMLTextAreaElement).value).toBe('Meine Frage')
  await act(async () => { frame({ event: 'start', conversation_id: 'c', user_message_id: 'u' }) })
  expect((screen.getByPlaceholderText('Frag etwas zu deinen Mails …') as HTMLTextAreaElement).value).toBe('')
})

test('does not follow new text after scrolling up; button resumes following', async () => {
  setup('/chat/c'); await send()
  await act(async () => { frame({ event: 'start', conversation_id: 'c', user_message_id: 'u' }) })
  const container = document.querySelector('.le-chat-messages') as HTMLElement
  Object.defineProperty(container, 'scrollHeight', { configurable: true, value: 1000 })
  Object.defineProperty(container, 'clientHeight', { configurable: true, value: 200 })
  Object.defineProperty(container, 'scrollTop', { configurable: true, writable: true, value: 100 })
  fireEvent.scroll(container)
  await act(async () => { frame({ event: 'delta', text: 'Neuer Text' }) })
  expect(container.scrollTop).toBe(100)
  fireEvent.click(screen.getByRole('button', { name: 'Zum Ende' }))
  expect(container.scrollTop).toBe(1000)
  expect(screen.queryByRole('button', { name: 'Zum Ende' })).toBeNull()
})

test('missing conversation in history offers a new conversation', async () => {
  const { router } = setup('/chat/c', true)
  const notice = (await screen.findByText('Diese Unterhaltung gibt es nicht mehr. Starte eine neue Unterhaltung.')).closest('[role="alert"]') as HTMLElement
  expect(within(notice).queryByRole('button', { name: 'Noch mal versuchen' })).toBeNull()
  fireEvent.click(within(notice).getByRole('button', { name: 'Neue Unterhaltung' }))
  await waitFor(() => expect(router.state.location.pathname).toBe('/'))
})

test('missing conversation in a stream offers a new conversation', async () => {
  const { router } = setup('/chat/c')
  globalThis.fetch = (() => Promise.resolve(new Response(JSON.stringify({ detail: { code: 'conversation_not_found' } }), { status: 404 }))) as unknown as typeof fetch
  await send()
  const notice = (await screen.findByText('Diese Unterhaltung gibt es nicht mehr. Starte eine neue Unterhaltung.')).closest('[role="alert"]') as HTMLElement
  expect(within(notice).queryByRole('button', { name: 'Noch mal versuchen' })).toBeNull()
  fireEvent.click(within(notice).getByRole('button', { name: 'Neue Unterhaltung' }))
  await waitFor(() => expect(router.state.location.pathname).toBe('/'))
})

for (const path of ['/', '/chat/c']) test(`invalid context names both account and calendar selection on ${path}`, async () => {
  setup(path)
  globalThis.fetch = (() => Promise.resolve(Response.json({ detail: { code: 'context_invalid' } }, { status: 422 }))) as unknown as typeof fetch
  await send()
  const notice = (await screen.findByText('Ein Konto oder Kalender aus deiner Auswahl ist nicht verfügbar. Prüfe deine Auswahl und versuch es noch mal.')).closest('[role="alert"]') as HTMLElement
  expect(within(notice).getByRole('button', { name: 'Noch mal versuchen' })).toBeTruthy()
  expect(within(notice).queryByRole('button', { name: 'Neue Unterhaltung' })).toBeNull()
})

for (const [code, action] of [
  ['preferences_unavailable', de.preferences.continueWithout],
  ['conversation_scope_change_requires_new', de.shell.newConversation],
  ['conversation_recipient_change_requires_new', de.shell.newConversation],
] as const) test(`voice refusal ${code} offers the existing recovery action`, async () => {
  const originalSocket = globalThis.WebSocket
  let socket!: FakeSocket
  class FakeSocket {
    static OPEN = 1
    readyState = 1
    onopen?: () => void; onmessage?: (event: { data: string }) => void; onclose?: () => void; onerror?: () => void
    constructor() { socket = this; queueMicrotask(() => this.onopen?.()) }
    send() {} close() { this.readyState = 3; this.onclose?.() }
    emit(value: object) { this.onmessage?.({ data: JSON.stringify(value) }) }
  }
  globalThis.WebSocket = FakeSocket as unknown as typeof WebSocket
  try {
    setup('/chat/c', false, null, true)
    await screen.findByPlaceholderText('Frag etwas zu deinen Mails …')
    fireEvent.click(screen.getByRole('button', { name: 'Test voice turn' }))
    await waitFor(() => expect(socket).toBeDefined())
    await act(async () => { socket.emit({ event: 'refusal', code }) })
    const notice = await screen.findByRole('alert')
    expect(within(notice).getByRole('button', { name: action })).toBeTruthy()
  } finally { globalThis.WebSocket = originalSocket }
})

test.each([
  ['de', 'model_access', false],
  ['en', 'model_access', false],
  ['de', 'context_too_large', false],
  ['en', 'context_too_large', false],
  ['de', 'model_unavailable', true],
  ['en', 'model_unavailable', true],
] as const)('a %s voice turn ending in %s names its cause and offers a retry only when one can help', async (locale, code, retry) => {
  const texts = locale === 'de' ? de : en
  const originalSocket = globalThis.WebSocket
  let socket!: FakeSocket
  class FakeSocket {
    static OPEN = 1
    readyState = 1
    onopen?: () => void; onmessage?: (event: { data: string }) => void; onclose?: () => void; onerror?: () => void
    constructor() { socket = this; queueMicrotask(() => this.onopen?.()) }
    send() {} close() { this.readyState = 3; this.onclose?.() }
    emit(value: object) { this.onmessage?.({ data: JSON.stringify(value) }) }
  }
  globalThis.WebSocket = FakeSocket as unknown as typeof WebSocket
  try {
    setup('/chat/c', false, null, true, locale)
    await screen.findByPlaceholderText(texts.chat.placeholder)
    fireEvent.click(screen.getByRole('button', { name: 'Test voice turn' }))
    await waitFor(() => expect(socket).toBeDefined())
    await act(async () => {
      socket.emit({ event: 'start', conversation_id: 'c', user_message_id: 'u', model: 'm' })
      socket.emit({ event: 'error', code })
    })
    const notice = (await screen.findByText(texts.errors[code])).closest('[role="alert"]') as HTMLElement
    expect(within(notice).queryByRole('button', { name: texts.chat.retry }) !== null).toBe(retry)
    expect(screen.queryByRole('button', { name: texts.chat.retry }) !== null).toBe(retry)
    if (!retry) expect(notice.textContent).not.toMatch(/Versuch es gleich|Try again in a moment/u)
  } finally { globalThis.WebSocket = originalSocket }
})

test.each([
  ['de', 'model_access'],
  ['en', 'model_access'],
  ['de', 'context_too_large'],
  ['en', 'context_too_large'],
  ['de', 'model_unavailable'],
  ['en', 'model_unavailable'],
] as const)('live voice in %s that ends in %s says why in its own status, without a retry', async (locale, code) => {
  const texts = locale === 'de' ? de : en
  const original = { WebSocket: globalThis.WebSocket, AudioContext: globalThis.AudioContext, secure: globalThis.isSecureContext, media: navigator.mediaDevices }
  const sockets: FakeSocket[] = []
  let refuse = false
  class FakeSocket {
    static OPEN = 1
    readyState = 1; bufferedAmount = 0; binaryType = ''
    onopen?: () => void; onmessage?: (event: { data: string }) => void; onclose?: () => void; onerror?: () => void
    constructor(readonly url: URL | string) { sockets.push(this); queueMicrotask(() => refuse ? this.onerror?.() : this.onopen?.()) }
    send() {} close() { this.readyState = 3; this.onclose?.() }
    emit(value: object) { this.onmessage?.({ data: JSON.stringify(value) }) }
  }
  class FakeContext {
    sampleRate = 24000; currentTime = 0; destination = {}
    async resume() {} async close() {}
    createMediaStreamSource() { return { connect() {} } }
    createScriptProcessor() { return { connect() {}, disconnect() {}, onaudioprocess: null } }
  }
  const socket = (path: string) => sockets.find(candidate => String(candidate.url).includes(path))
  spyOn(sdk, 'audioLiveStatus').mockResolvedValue({ data: { available: true } } as never)
  Object.assign(globalThis, { WebSocket: FakeSocket, AudioContext: FakeContext, isSecureContext: true })
  Object.defineProperty(navigator, 'mediaDevices', { configurable: true, value: { getUserMedia: async () => ({ getTracks: () => [{ stop() {} }] }) } })
  try {
    setup('/chat/c', false, null, false, locale)
    const start = await screen.findByRole('button', { name: texts.audio.liveStart })
    await waitFor(() => expect((start as HTMLButtonElement).disabled).toBe(false))
    fireEvent.click(start)
    await screen.findByText(texts.audio.liveListening)
    const input = socket('/audio/live/transcription')!
    await act(async () => {
      input.emit({ type: 'turn.start' }); input.emit({ type: 'transcription.text.delta', text: 'Meine Frage' }); input.emit({ type: 'turn.end' })
      await new Promise(resolve => setTimeout(resolve, 510))
    })
    await waitFor(() => expect(socket('/audio/live/turn')).toBeDefined())
    await act(async () => {
      socket('/audio/live/turn')!.emit({ event: 'start', conversation_id: 'c', user_message_id: 'u', model: 'm' })
      socket('/audio/live/turn')!.emit({ event: 'error', code })
    })
    const status = await waitFor(() => {
      const element = document.querySelector('.le-voice-status')
      expect(element?.textContent).toBe(code === 'model_access' ? texts.audio.liveModelAccess : code === 'context_too_large' ? texts.audio.liveContextTooLarge : texts.audio.liveError)
      return element!
    })
    // The chat notice gives the full reason; only a failure a retry can fix offers one.
    expect(screen.getByText(texts.errors[code]).closest('[role="alert"]')).not.toBeNull()
    expect(screen.queryByRole('button', { name: texts.chat.retry }) !== null).toBe(code === 'model_unavailable')
    // Voice mode's own controls stay its usual entry point and add no retry.
    expect(within(status.closest('.le-audio-controls') as HTMLElement).getAllByRole('button').map(button => button.getAttribute('aria-label'))).toEqual([texts.audio.liveStart])
    // Any other failure afterwards, here the microphone connection, keeps the generic status.
    refuse = true
    fireEvent.click(screen.getByRole('button', { name: texts.audio.liveStart }))
    await waitFor(() => expect(document.querySelector('.le-voice-status')?.textContent).toBe(texts.audio.liveError))
  } finally {
    Object.assign(globalThis, { WebSocket: original.WebSocket, AudioContext: original.AudioContext, isSecureContext: original.secure })
    Object.defineProperty(navigator, 'mediaDevices', { value: original.media, configurable: true })
  }
})

test('account change in a conversation offers a new conversation instead of a retry', async () => {
  const { router } = setup('/chat/c', false, 'a')
  globalThis.fetch = (() => Promise.resolve(new Response(JSON.stringify({ detail: { code: 'conversation_scope_change_requires_new' } }), { status: 409 }))) as unknown as typeof fetch
  await send()
  const notice = (await screen.findByText(/Für andere Konten, Kalender oder Aufgaben/)).closest('[role="alert"]') as HTMLElement
  expect(within(notice).queryByRole('button', { name: 'Noch mal versuchen' })).toBeNull()
  fireEvent.click(within(notice).getByRole('button', { name: 'Neue Unterhaltung' }))
  await waitFor(() => expect(router.state.location.pathname).toBe('/'))
  expect((await screen.findByPlaceholderText('Frag etwas zu deinen Mails …') as HTMLTextAreaElement).value).toBe('Meine Frage')
  expect(screen.queryByRole('button', { name: 'Alle Konten' })).toBeNull()
})

test('a conversation whose preferences went to another model provider offers a new conversation', async () => {
  const { router } = setup('/chat/c', false, 'a')
  globalThis.fetch = (() => Promise.resolve(new Response(JSON.stringify({ detail: { code: 'conversation_recipient_change_requires_new' } }), { status: 409 }))) as unknown as typeof fetch
  await send()
  const notice = (await screen.findByText(/Präferenzen genutzt, die für einen anderen Modellanbieter/)).closest('[role="alert"]') as HTMLElement
  expect(within(notice).queryByRole('button', { name: 'Noch mal versuchen' })).toBeNull()
  fireEvent.click(within(notice).getByRole('button', { name: 'Neue Unterhaltung' }))
  await waitFor(() => expect(router.state.location.pathname).toBe('/'))
})

test('a saved task account the chat no longer offers is still sent as the conversation stored it', async () => {
  // The server decides whether a stored scope still holds; the browser never swaps it for the default.
  taskDefault = { ...noTasks, task_source: 'all' }
  setup('/chat/c')
  history = [{ ...historyRow('a1', 'assistant'), context: scopedContext({ source: 'account', account_id: 'gone' }) }]
  await screen.findByText('Antwort a1')
  await send()
  expect(requestBody).toMatchObject({ conversation_id: 'c', task_source: 'account', task_source_account_id: 'gone' })
})

test.each([null, 'a'])('a restarted chat keeps the permitted mail focus %s and takes the saved task default', async selection => {
  taskDefault = { ...noTasks, task_source: 'all', google_tasks_enabled: true }
  const { router } = setup('/chat/c', false, selection)
  history = [{ ...historyRow('a1', 'assistant'), context: scopedContext({ source: 'none' }) }]
  await screen.findByText('Antwort a1')
  globalThis.fetch = ((_url: unknown, init: RequestInit) => {
    requestBody = JSON.parse(String(init.body))
    return Promise.resolve(Response.json({ detail: { code: 'conversation_scope_change_requires_new' } }, { status: 409 }))
  }) as typeof fetch
  await send()
  const notice = (await screen.findByText(/Für andere Konten, Kalender oder Aufgaben/)).closest('[role="alert"]') as HTMLElement
  // The old conversation asked with its own task access, not with the default.
  expect(requestBody).toMatchObject({ conversation_id: 'c', task_source: 'none', google_tasks_enabled: false })
  fireEvent.click(within(notice).getByRole('button', { name: 'Neue Unterhaltung' }))
  await waitFor(() => expect(router.state.location.pathname).toBe('/'))
  await send()
  await waitFor(() => expect(requestBody.conversation_id).toBeUndefined())
  expect(requestBody.task_source).toBe(selection ? 'account_and_unlinked' : 'all')
  expect(requestBody.google_tasks_enabled).toBe(true)
  expect(requestBody.account_id).toBe(selection)
  if (selection) expect(requestBody.task_source_account_id).toBe(selection)
  expect(requestBody.text).toBe('Meine Frage')
  expect(requestBody.history).toBeUndefined()
})

test('a newly readable calendar requires a fresh chat and keeps the previous turn restricted', async () => {
  const { client, router } = setup('/chat/c', false, 'a')
  const source = { id: 'work', name: 'Arbeitskalender', is_active: true, chat_access: 'read_only' }
  const prior = { ...historyRow('saved', 'assistant'), context: { ...currentContext, calendar_scope_json: '[]' } }
  await screen.findByRole('button', { name: 'Senden' })
  act(() => client.setQueryData(['history', 'c'], [prior]))
  expect(await screen.findByRole('button', { name: 'Senden' })).toBeTruthy()
  spyOn(sdk, 'calendarSourcesList').mockResolvedValue({ data: [source] } as never)
  act(() => client.setQueryData(['calendar', 'sources'], [source]))
  const notice = await screen.findByText(de.calendarSettings.restart)
  expect(screen.queryByRole('button', { name: 'Senden' })).toBeNull()
  fireEvent.click(within(notice.closest('[role="status"], [role="alert"]') ?? notice.parentElement!).getByRole('button', { name: de.prompts.restart }))
  await waitFor(() => expect(router.state.location.pathname).toBe('/'))
  await send()
  expect(requestBody.conversation_id).toBeUndefined()
  expect(requestBody.calendar_source_ids).toBeUndefined()
  expect(requestBody.account_id).toBe('a')
  expect(requestBody.history).toBeUndefined()
  expect(prior.context.calendar_scope_json).toBe('[]')
})

// A routine stores its own calendar selection, so its turn may read fewer calendars than the chat can.
const twoCalendars = ['work', 'home'].map(id => ({ id, name: id, is_active: true, chat_access: 'read_only' }))
const routineAnswer = (context: object) => ({ ...historyRow('answer', 'assistant', { suggestions: ['Weiter fragen'], mails: ['cited-mail'] }), context }) as ChatMessageOut
async function showWithCalendars(context: object, readable = twoCalendars) {
  spyOn(sdk, 'chatMailReferenceGet').mockImplementation((async () => ({ data: { id: 'cited-mail', account_id: 'a', color_index: 0, sender_name: 'Absender', subject: 'Zitierte Mail', internal_date: null, deadline: null, is_flagged: false } })) as never)
  const rendered = setup('/chat/c')
  spyOn(sdk, 'calendarSourcesList').mockResolvedValue({ data: readable } as never)
  await screen.findByRole('button', { name: 'Senden' })
  act(() => {
    rendered.client.setQueryData(['calendar', 'sources'], readable)
    rendered.client.setQueryData(['history', 'c'], [routineAnswer(context), { ...historyRow('card', 'proposal'), context }])
  })
  return rendered
}

// The server refuses a typed turn in such a conversation: it would read the whole selection.
test.each([
  ['reads one of two readable calendars', { ...currentContext, calendar_scope_json: '["work"]', routine_run_id: 'run' }],
  ['is limited to its stored accounts', { ...currentContext, account_scope_json: '{"selection":null,"account_ids":["a"],"limit":["a"]}', calendar_scope_json: '["work","home"]', routine_run_id: 'run' }],
])('a routine result that %s keeps its references and cards and offers a new conversation for follow-ups', async (_label, context) => {
  const confirm = spyOn(sdk, 'chatProposalConfirm').mockImplementation((async () => ({ data: { ...historyRow('card', 'proposal'), context, proposal_status: 'done' } })) as never)
  const { router } = await showWithCalendars(context)
  // It is no changed grant: the cited mail opens and the pending card can be decided.
  expect(await screen.findByText('Zitierte Mail')).toBeTruthy()
  expect(screen.queryByText(de.chat.referenceUnavailable)).toBeNull()
  expect(screen.queryByText(de.calendarSettings.restart)).toBeNull()
  expect(screen.queryByText(de.chatAccounts.restart)).toBeNull()
  // Nothing that would send a typed turn is offered.
  expect(screen.queryByRole('button', { name: 'Weiter fragen' })).toBeNull()
  expect(screen.queryByRole('button', { name: 'Senden' })).toBeNull()
  expect(screen.queryByPlaceholderText('Frag etwas zu deinen Mails …')).toBeNull()
  expect((screen.getByRole('button', { name: de.mail.draftReply }) as HTMLButtonElement).disabled).toBe(true)
  const archive = de.proposal.confirm.archive(1)
  await waitFor(() => expect((screen.getByRole('button', { name: archive }) as HTMLButtonElement).disabled).toBe(false))
  fireEvent.click(screen.getByRole('button', { name: archive }))
  await waitFor(() => expect(confirm).toHaveBeenCalledTimes(1))
  const notice = screen.getByText(de.taskChat.scopeConflict).closest('[role="status"]') as HTMLElement
  fireEvent.click(within(notice).getByRole('button', { name: 'Neue Unterhaltung' }))
  await waitFor(() => expect(router.state.location.pathname).toBe('/'))
})

test('negative case: a routine result that read everything the chat can read is continued like any conversation', async () => {
  await showWithCalendars({ ...currentContext, calendar_scope_json: '["home","work"]', routine_run_id: 'run' })
  expect(await screen.findByText('Zitierte Mail')).toBeTruthy()
  expect(screen.getByRole('button', { name: 'Weiter fragen' })).toBeTruthy()
  expect(screen.getByRole('button', { name: 'Senden' })).toBeTruthy()
  expect((screen.getByRole('button', { name: de.mail.draftReply }) as HTMLButtonElement).disabled).toBe(false)
  expect(screen.queryByText(de.taskChat.scopeConflict)).toBeNull()
  expect(screen.queryByText(de.calendarSettings.restart)).toBeNull()
})

// Whether a typed turn is possible depends on the readable calendars. Until they are known, the
// server might refuse the turn, so nothing that sends one is offered.
async function showWhileCalendarsLoad(context: object) {
  spyOn(sdk, 'chatMailReferenceGet').mockImplementation((async () => ({ data: { id: 'cited-mail', account_id: 'a', color_index: 0, sender_name: 'Absender', subject: 'Zitierte Mail', internal_date: null, deadline: null, is_flagged: false } })) as never)
  const { client } = setup('/chat/c')
  await screen.findByRole('button', { name: 'Senden' })
  let fail!: (error: Error) => void
  const list = spyOn(sdk, 'calendarSourcesList').mockImplementation((() => new Promise((_resolve, reject) => { fail = reject })) as never)
  history = [routineAnswer(context)]
  act(() => {
    client.setQueryData(['history', 'c'], history)
    void client.resetQueries({ queryKey: ['calendar', 'sources'] })
  })
  await waitFor(() => expect(list).toHaveBeenCalled())
  return { list, fail: () => act(async () => { fail(new Error('synthetic failure')) }) }
}

test('a routine result offers no typed turn while its calendar scope is loading or could not be loaded', async () => {
  const { list, fail } = await showWhileCalendarsLoad({ ...currentContext, calendar_scope_json: '["home","work"]', routine_run_id: 'run' })
  const nothingToSend = () => {
    expect(screen.queryByRole('button', { name: 'Senden' })).toBeNull()
    expect(screen.queryByPlaceholderText('Frag etwas zu deinen Mails …')).toBeNull()
    expect(screen.queryByRole('button', { name: 'Weiter fragen' })).toBeNull()
    expect((screen.getByRole('button', { name: de.mail.draftReply }) as HTMLButtonElement).disabled).toBe(true)
  }
  // Loading: the cited mail still opens, and nothing claims the scope changed.
  expect(await screen.findByText(de.calendar.loading)).toBeTruthy()
  expect(await screen.findByText('Zitierte Mail')).toBeTruthy()
  nothingToSend()
  expect(screen.queryByText(de.taskChat.scopeConflict)).toBeNull()
  expect(screen.queryByText(de.calendarSettings.restart)).toBeNull()
  // Failed: still nothing to send, and the list can be loaded again.
  await fail()
  const notice = (await screen.findByText(de.calendar.error)).closest('[role="status"], [role="alert"]') as HTMLElement
  nothingToSend()
  list.mockResolvedValue({ data: twoCalendars } as never)
  fireEvent.click(within(notice).getByRole('button', { name: de.calendar.retry }))
  // Known and equal to what the chat reads: the conversation is continued like any other.
  expect(await screen.findByRole('button', { name: 'Senden' })).toBeTruthy()
  expect(screen.getByRole('button', { name: 'Weiter fragen' })).toBeTruthy()
  expect((screen.getByRole('button', { name: de.mail.draftReply }) as HTMLButtonElement).disabled).toBe(false)
  expect(screen.queryByText(de.calendar.error)).toBeNull()
})

test('a routine result whose calendar scope turns out narrower stays closed after loading', async () => {
  const { list, fail } = await showWhileCalendarsLoad({ ...currentContext, calendar_scope_json: '["work"]', routine_run_id: 'run' })
  await fail()
  const notice = (await screen.findByText(de.calendar.error)).closest('[role="status"], [role="alert"]') as HTMLElement
  list.mockResolvedValue({ data: twoCalendars } as never)
  fireEvent.click(within(notice).getByRole('button', { name: de.calendar.retry }))
  expect(await screen.findByText(de.taskChat.scopeConflict)).toBeTruthy()
  expect(screen.queryByRole('button', { name: 'Senden' })).toBeNull()
  expect(screen.queryByRole('button', { name: 'Weiter fragen' })).toBeNull()
})

test('negative case: a typed conversation keeps its composer while the calendars load', async () => {
  await showWhileCalendarsLoad({ ...currentContext, calendar_scope_json: '[]' })
  expect(await screen.findByText('Zitierte Mail')).toBeTruthy()
  expect(screen.getByRole('button', { name: 'Senden' })).toBeTruthy()
  expect(screen.getByRole('button', { name: 'Weiter fragen' })).toBeTruthy()
  expect(screen.queryByText(de.calendar.loading)).toBeNull()
})

test.each([
  ['a typed turn with fewer calendars than the chat can read', { ...currentContext, calendar_scope_json: '["work"]' }, twoCalendars],
  ['a routine result whose own calendar is gone', { ...currentContext, calendar_scope_json: '["work"]', routine_run_id: 'run' }, twoCalendars.slice(1)],
])('negative case: %s is still a changed grant', async (_label, context, readable) => {
  await showWithCalendars(context, readable)
  expect(await screen.findByText(de.calendarSettings.restart)).toBeTruthy()
  expect(await screen.findByText(de.chat.referenceUnavailable)).toBeTruthy()
  expect(screen.queryByText('Zitierte Mail')).toBeNull()
  expect(screen.queryByRole('button', { name: 'Weiter fragen' })).toBeNull()
  expect(screen.queryByRole('button', { name: 'Senden' })).toBeNull()
})

test('revoked context during an answer offers a fresh conversation', async () => {
  setup('/chat/c')
  const frames = ['event: start\ndata: {"event":"start","conversation_id":"c","user_message_id":"u"}\n\n', 'event: error\ndata: {"event":"error","code":"context_revoked"}\n\n']
  globalThis.fetch = (() => Promise.resolve(new Response(frames.join(''), { status: 200, headers: { 'Content-Type': 'text/event-stream' } }))) as unknown as typeof fetch
  await send()
  const notice = (await screen.findByText(/Die Vorlage, Präferenzen oder die Auswahl von Konten, Kalendern oder Aufgaben sind nicht mehr gültig/)).closest('[role="alert"]') as HTMLElement
  expect(within(notice).getByRole('button', { name: 'Neue Unterhaltung' })).toBeTruthy()
})

test('a conversation renders both header menus without a duplicate key', async () => {
  const error = spyOn(console, 'error').mockImplementation(() => {})
  setup('/chat/c')
  await screen.findByPlaceholderText('Frag etwas zu deinen Mails …')
  const duplicate = error.mock.calls.filter(call => call.some(part => typeof part === 'string' && part.includes('same key')))
  expect(duplicate).toEqual([])
})

test('model selection errors do not follow a conversation switch', async () => {
  spyOn(sdk, 'chatConversationUpdate').mockImplementation((async () => { throw { detail: { code: 'model_unknown' } } }) as never)
  const { client, router } = setup('/chat/c')
  await screen.findByPlaceholderText('Frag etwas zu deinen Mails …')
  act(() => { client.setQueryData(['models'], [{ id: 'm1', label: 'Modell Eins', group: 'general', is_default: true }, { id: 'm2', label: 'Modell Zwei', group: 'general', is_default: false }]) })
  fireEvent.click(await screen.findByRole('button', { name: /Modell Eins/ }))
  fireEvent.click(screen.getByRole('menuitemradio', { name: /Modell Zwei/ }))
  expect(await screen.findByText('Dieses Modell gibt es nicht mehr. Wähle im Modellmenü ein anderes oder starte eine neue Unterhaltung.')).toBeTruthy()
  await act(async () => { await router.navigate({ to: '/chat/$conversationId', params: { conversationId: 'b' } }) })
  expect(screen.queryByText('Dieses Modell gibt es nicht mehr. Wähle im Modellmenü ein anderes oder starte eine neue Unterhaltung.')).toBeNull()
})

test('template selection errors do not follow a conversation switch', async () => {
  spyOn(sdk, 'chatConversationUpdate').mockImplementation((async () => { throw { detail: { code: 'version_conflict' } } }) as never)
  const { client, router } = setup('/chat/c')
  await waitFor(() => expect(client.getQueryData(['conversations'])).toBeTruthy())
  const saved = client.getQueryData<Record<string, unknown>[]>(['conversations'])![0]!
  act(() => {
    client.setQueryData(['conversations'], [saved, { ...saved, id: 'b' }])
    client.setQueryData(['prompts'], [{ id: 't', name: 'Fristen', text: 'Kurz', version: 1, revision_id: 'r1', content_hash: 'h1', updated_at: null }])
  })
  const input = await screen.findByPlaceholderText('Frag etwas zu deinen Mails …')
  fireEvent.change(input, { target: { value: '/', selectionStart: 1 } })
  fireEvent.click(await screen.findByRole('option', { name: /Fristen/ }))
  await screen.findByRole('button', { name: 'Aktuelle Fassung laden' })
  await act(async () => { await router.navigate({ to: '/chat/$conversationId', params: { conversationId: 'b' } }) })
  expect(screen.queryByRole('button', { name: 'Aktuelle Fassung laden' })).toBeNull()
})

test('restart after template removal keeps the unsent text', async () => {
  const { client, router } = setup('/chat/c', false, 'a')
  await screen.findByRole('button', { name: 'Senden' })
  const saved = client.getQueryData<Record<string, unknown>[]>(['conversations'])![0]!
  act(() => { client.setQueryData(['conversations'], [{ ...saved, prompt_revision_id: 'removed' }]) })
  const input = screen.getByPlaceholderText('Frag etwas zu deinen Mails …')
  fireEvent.change(input, { target: { value: 'Noch offen' } })
  fireEvent.click(await screen.findByRole('button', { name: 'Neue Unterhaltung ohne bisherigen Kontext' }))
  await waitFor(() => expect(router.state.location.pathname).toBe('/'))
  expect(screen.queryByRole('button', { name: 'Privat' })).toBeNull()
  expect((screen.getByPlaceholderText('Frag etwas zu deinen Mails …') as HTMLTextAreaElement).value).toBe('Noch offen')
})

test('restart from a revoked answer keeps the unsent text', async () => {
  const { client, router } = setup('/chat/c', false, 'a')
  await screen.findByRole('button', { name: 'Senden' })
  await waitFor(() => expect(client.getQueryData(['history', 'c'])).toEqual([]))
  act(() => { client.setQueryData(['history', 'c'], [{ ...historyRow('revoked', 'assistant'), context: { id: 'ctx', mail_scope_version: 4, account_scope_json: '{}', app_prompt_version: '1', preference_revision_id: null, prompt_hash: null, prompt_revision_id: null, revoked: true } }]) })
  fireEvent.change(screen.getByPlaceholderText('Frag etwas zu deinen Mails …'), { target: { value: 'Noch offen' } })
  const notice = (await screen.findByText(de.prompts.removed)).closest('.le-notice') as HTMLElement
  fireEvent.click(within(notice).getByRole('button', { name: de.shell.newConversation }))
  await waitFor(() => expect(router.state.location.pathname).toBe('/'))
  expect(screen.queryByRole('button', { name: 'Privat' })).toBeNull()
  expect((screen.getByPlaceholderText('Frag etwas zu deinen Mails …') as HTMLTextAreaElement).value).toBe('Noch offen')
})

test('a conversation shows one revoked notice at its first revoked answer, worded for every cause', async () => {
  const { client } = setup('/chat/c', false, 'a')
  await screen.findByRole('button', { name: 'Senden' })
  const revoked = (id: string, extra: Partial<typeof currentContext> & { preferences_enabled?: boolean } = {}) => ({ ...historyRow(id, 'assistant'), context: { ...currentContext, id: `ctx-${id}`, revoked: true, ...extra } })
  const notices = () => screen.queryAllByText(de.prompts.removed).concat(screen.queryAllByText(de.errors.context_revoked))
  act(() => { client.setQueryData(['history', 'c'], [historyRow('kept', 'assistant'), revoked('one'), revoked('two'), revoked('three')]) })
  expect(await screen.findByText('Antwort three')).toBeTruthy()
  expect(notices()).toHaveLength(1)
  // The notice belongs to the first revoked answer, not to the earlier valid one.
  expect(notices()[0]!.closest('.le-chat-entry')?.id).toBe('message-one')
  expect(within(notices()[0]!.closest('.le-notice') as HTMLElement).getByRole('button', { name: de.shell.newConversation })).toBeTruthy()

  // Different causes share one general notice.
  act(() => { client.setQueryData(['history', 'c'], [revoked('one'), revoked('two', { preferences_enabled: true })]) })
  expect(await screen.findByText(de.errors.context_revoked)).toBeTruthy()
  expect(notices()).toHaveLength(1)

  // A changed grant already replaces the composer with its own restart notice; the revoked notice only names its cause.
  act(() => { client.setQueryData(['history', 'c'], [revoked('one', { mail_scope_version: 3 }), revoked('two', { mail_scope_version: 3 })]) })
  expect(await screen.findByText(de.chatAccounts.restart)).toBeTruthy()
  expect(notices()).toHaveLength(1)
  expect(within(notices()[0]!.closest('.le-notice') as HTMLElement).queryByRole('button')).toBeNull()
  expect(screen.getAllByRole('button', { name: de.prompts.restart })).toHaveLength(1)
})

test('unknown model refusal renders its explanation', async () => {
  spyOn(sdk, 'chatConversationUpdate').mockImplementation((async () => { throw { detail: { code: 'model_unknown' } } }) as never)
  const { client } = setup('/chat/c')
  spyOn(sdk, 'chatModelsList').mockResolvedValue({ data: [{ id: 'm1', label: 'Modell Eins', group: 'general', is_default: true }] } as never)
  await screen.findByPlaceholderText('Frag etwas zu deinen Mails …')
  act(() => { client.setQueryData(['models'], [{ id: 'm1', label: 'Modell Eins', group: 'general', is_default: true }, { id: 'm2', label: 'Modell Zwei', group: 'general', is_default: false }]) })
  fireEvent.click(await screen.findByRole('button', { name: /Modell Eins/ }))
  fireEvent.click(screen.getByRole('menuitemradio', { name: /Modell Zwei/ }))
  expect(await screen.findByText('Dieses Modell gibt es nicht mehr. Wähle im Modellmenü ein anderes oder starte eine neue Unterhaltung.')).toBeTruthy()
  expect(screen.getByRole('button', { name: 'Modell Eins' })).toBeTruthy()
  fireEvent.click(screen.getByRole('button', { name: 'Modell Eins' }))
  expect(screen.queryByRole('menuitemradio', { name: /Modell Zwei/ })).toBeNull()
})

const modelChoices = [
  { id: 'm1', label: 'Modell Eins', group: 'general', description: 'Schnell', is_default: true },
  { id: 'm2', label: 'Modell Zwei', group: 'general', description: 'Genau', is_default: false },
]

test('the saved model survives switching conversations and a fresh page with an older answer', async () => {
  let saved: ConversationOut = { id: 'c', title: 'Test', model: 'm1', version: 5, prompt_revision_id: null, account_scope_json: null, created_at: '', updated_at: '' }
  function openPage() {
    const { router } = setup('/chat/c')
    history = [historyRow('old', 'assistant', { model: 'm1' })]
    spyOn(sdk, 'chatHistory').mockImplementation(async options => ({ data: options.query.conversation_id === 'c' ? history : [] }) as never)
    spyOn(sdk, 'chatModelsList').mockResolvedValue({ data: modelChoices } as never)
    spyOn(sdk, 'chatConversationsList').mockImplementation(async () => ({ data: [saved, { ...saved, id: 'other', model: 'retired-model' }] }) as never)
    return router
  }
  openPage()
  const update = spyOn(sdk, 'chatConversationUpdate').mockImplementation(async () => {
    saved = { ...saved, model: 'm2', version: 6 }
    return { data: saved } as never
  })
  fireEvent.click(await screen.findByRole('button', { name: /Modell Eins/ }))
  fireEvent.click(screen.getByRole('menuitemradio', { name: 'Modell Zwei' }))
  await waitFor(() => expect(update).toHaveBeenCalledWith({ path: { conversation_id: 'c' }, body: { model: 'm2', expected_version: 5 }, throwOnError: true }))
  expect(await screen.findByRole('button', { name: 'Modell Zwei' })).toBeTruthy()
  cleanup()
  const router = openPage()
  expect(await screen.findByRole('button', { name: 'Modell Zwei' })).toBeTruthy()
  await screen.findByText('Antwort old')
  expect(document.querySelector('.le-msg-ai small')?.textContent).toBe('Modell Eins')
  await act(async () => { await router.navigate({ to: '/chat/$conversationId', params: { conversationId: 'other' } }) })
  expect(await screen.findByRole('button', { name: 'retired-model' })).toBeTruthy()
  fireEvent.click(screen.getByRole('button', { name: 'retired-model' }))
  const missing = screen.getByRole('menuitemradio', { name: /retired-model/, checked: true })
  expect(missing.getAttribute('aria-disabled')).toBe('true')
  expect(missing.textContent).toContain('In der aktuellen Modellliste nicht verfügbar.')
  fireEvent.keyDown(missing, { key: 'Escape' })
  await act(async () => { await router.navigate({ to: '/chat/$conversationId', params: { conversationId: 'c' } }) })
  expect(await screen.findByRole('button', { name: 'Modell Zwei' })).toBeTruthy()
})

test('a live answer keeps the model announced by the server when the saved choice changes', async () => {
  const { client } = setup('/chat/c')
  spyOn(sdk, 'chatModelsList').mockResolvedValue({ data: modelChoices } as never)
  await send()
  await act(async () => {
    frame({ event: 'start', conversation_id: 'c', user_message_id: 'u', model: 'm2' })
    frame({ event: 'delta', text: 'Laufende Antwort' })
  })
  await screen.findByText('Laufende Antwort')
  expect(document.querySelector('.le-msg-ai small')?.textContent).toBe('Modell Zwei')
  act(() => { client.setQueryData<ConversationOut[]>(['conversations'], rows => rows?.map(row => ({ ...row, model: 'next-model', version: row.version + 1 }))) })
  const chip = await screen.findByRole('button', { name: 'next-model' })
  expect((chip as HTMLButtonElement).disabled).toBe(true)
  expect(document.querySelector('.le-msg-ai small')?.textContent).toBe('Modell Zwei')
})

test('a stream without model metadata shows the answer without guessing a model', async () => {
  setup('/chat/c')
  spyOn(sdk, 'chatModelsList').mockResolvedValue({ data: modelChoices } as never)
  await send()
  await act(async () => {
    frame({ event: 'start', conversation_id: 'c', user_message_id: 'u' })
    frame({ event: 'delta', text: 'Text aus einem älteren Stream' })
  })
  await screen.findByText('Text aus einem älteren Stream')
  expect(document.querySelector('.le-msg-ai small')?.textContent).toBeUndefined()
})

test('a model conflict reloads the conversation and only an explicit retry uses its new version', async () => {
  const { client } = setup('/chat/c')
  let reads = 0
  const refreshed = { id: 'c', title: 'Test', model: 'm3', version: 6, prompt_revision_id: null, account_scope_json: null, created_at: '', updated_at: '' }
  let saved = { ...refreshed, model: 'm1', version: 5 }
  spyOn(sdk, 'chatConversationsList').mockImplementation(async () => { reads++; return { data: [saved] } as never })
  const update = spyOn(sdk, 'chatConversationUpdate').mockImplementationOnce(async () => { saved = refreshed; throw { detail: { code: 'version_conflict' }, status: 409 } })
    .mockImplementation(async () => { saved = { ...refreshed, model: 'm2', version: 7 }; return { data: saved } as never })
  await screen.findByPlaceholderText('Frag etwas zu deinen Mails …')
  act(() => { client.setQueryData(['models'], [{ id: 'm1', label: 'Modell Eins', group: 'general', is_default: true }, { id: 'm2', label: 'Modell Zwei', group: 'general' }, { id: 'm3', label: 'Modell Drei', group: 'general' }]) })
  fireEvent.click(await screen.findByRole('button', { name: /Modell Eins/ }))
  fireEvent.click(screen.getByRole('menuitemradio', { name: /Modell Zwei/ }))
  expect(await screen.findByText('Die Unterhaltung wurde inzwischen geändert. Der aktuelle Stand ist geladen. Prüfe das Modell und wähle bei Bedarf erneut.')).toBeTruthy()
  expect(client.getQueryData(['conversations'])).toEqual([refreshed])
  expect(update).toHaveBeenCalledTimes(1)
  expect(reads).toBeGreaterThanOrEqual(2)
  expect(update).toHaveBeenCalledWith({ path: { conversation_id: 'c' }, body: { model: 'm2', expected_version: 5 }, throwOnError: true })
  fireEvent.click(await screen.findByRole('button', { name: /Modell Drei/ }))
  fireEvent.click(screen.getByRole('menuitemradio', { name: /Modell Zwei/ }))
  await waitFor(() => expect(update).toHaveBeenLastCalledWith({ path: { conversation_id: 'c' }, body: { model: 'm2', expected_version: 6 }, throwOnError: true }))
  expect(await screen.findByRole('button', { name: /Modell Zwei/ })).toBeTruthy()
})

test('older mail references keep their stored answer without opening a live preview', async () => {
  const { client } = setup('/chat/c')
  const scoped = spyOn(sdk, 'chatMailReferenceGet')
  const inbox = spyOn(sdk, 'mailMessageGet')
  await waitFor(() => expect(client.getQueryData(['history', 'c'])).toEqual([]))
  const row = historyRow('previous', 'assistant', { mails: ['old-mail'] })
  act(() => { client.setQueryData(['history', 'c'], [{ ...row, context: { ...currentContext, mail_scope_version: 3 } }]) })
  expect(await screen.findByText('Antwort previous')).toBeTruthy()
  expect(scoped).not.toHaveBeenCalled()
  expect(inbox).not.toHaveBeenCalled()
})

test('a missing history mail reference is requested only once', async () => {
  const get = spyOn(sdk, 'chatMailReferenceGet').mockImplementation((async () => ({ response: new Response(null, { status: 404 }) })) as never)
  const { client } = setup('/chat/c')
  await waitFor(() => expect(client.getQueryData(['history', 'c'])).toEqual([]))
  const row: ChatMessageOut = { id: 'm', conversation_id: 'c', role: 'assistant', content: 'Antwort', created_at: '', extras: { mails: ['missing'] }, proposal: null, proposal_status: '', stopped: false, context: currentContext, tool_name: '' }
  act(() => { client.setQueryData(['history', 'c'], [row]) })
  await waitFor(() => expect(client.getQueryState(['chat-mail-reference', 'missing', 4, currentContext.id])?.status).toBe('error'))
  expect(client.getQueryState(['chat-mail-reference', 'missing', 4, currentContext.id])?.fetchFailureCount).toBe(1)
  expect(get).toHaveBeenCalledTimes(1)
})

const citedAnswer = (context: ChatMessageOut['context']): ChatMessageOut => ({ id: 'cited', conversation_id: 'c', role: 'assistant', content: 'Antwort', created_at: '', extras: { mails: ['cited-mail'] }, proposal: null, proposal_status: '', stopped: false, context, tool_name: '' })
const retryWording = /Versuch es|noch mal|Try again/u

test('a citation that returns 404 is not available in this conversation and invites no retry', async () => {
  spyOn(sdk, 'chatMailReferenceGet').mockImplementation((async () => ({ response: new Response(null, { status: 404 }) })) as never)
  const { client } = setup('/chat/c')
  await waitFor(() => expect(client.getQueryData(['history', 'c'])).toEqual([]))
  act(() => { client.setQueryData(['history', 'c'], [citedAnswer(currentContext)]) })
  const hint = await screen.findByText(de.chat.referenceUnavailable)
  expect(hint.textContent).not.toMatch(retryWording)
  expect(screen.queryByText(de.chat.referenceError)).toBeNull()
  expect(screen.queryByRole('button', { name: de.chat.retry })).toBeNull()
})

test.each([
  ['a revoked context', { ...currentContext, revoked: true }],
  ['an old-grant context', { ...currentContext, mail_scope_version: 3 }],
])('a citation of %s shows the same permanent text without a live read', async (_label, context) => {
  const get = spyOn(sdk, 'chatMailReferenceGet')
  const { client } = setup('/chat/c')
  await waitFor(() => expect(client.getQueryData(['history', 'c'])).toEqual([]))
  act(() => { client.setQueryData(['history', 'c'], [citedAnswer(context)]) })
  expect(await screen.findByText(de.chat.referenceUnavailable)).toBeTruthy()
  expect(screen.queryByText(de.chat.referenceError)).toBeNull()
  expect(get).not.toHaveBeenCalled()
})

test('the English permanent citation text carries no retry wording', async () => {
  spyOn(sdk, 'chatMailReferenceGet').mockImplementation((async () => ({ response: new Response(null, { status: 404 }) })) as never)
  const { client } = setup('/chat/c', false, null, false, 'en')
  await waitFor(() => expect(client.getQueryData(['history', 'c'])).toEqual([]))
  act(() => { client.setQueryData(['history', 'c'], [citedAnswer(currentContext)]) })
  const hint = await screen.findByText(en.chat.referenceUnavailable)
  expect(hint.textContent).not.toMatch(retryWording)
})

test.each([
  ['a server error', async () => ({ error: { detail: { code: 'settings_unavailable' } }, response: new Response(null, { status: 503 }) })],
  ['a network error', async () => { throw new TypeError('Failed to fetch') }],
])('negative case: a citation read failing with %s keeps the retry text', async (_label, failure) => {
  spyOn(sdk, 'chatMailReferenceGet').mockImplementation(failure as never)
  const { client } = setup('/chat/c')
  await waitFor(() => expect(client.getQueryData(['history', 'c'])).toEqual([]))
  act(() => { client.setQueryData(['history', 'c'], [citedAnswer(currentContext)]) })
  expect(await screen.findByText(de.chat.referenceError)).toBeTruthy()
  expect(screen.queryByText(de.chat.referenceUnavailable)).toBeNull()
})

test('negative case: a citation waiting for the chat summary says it is loading, then loads', async () => {
  let release = () => {}
  summaryGate = new Promise<void>(resolve => { release = resolve })
  const get = spyOn(sdk, 'chatMailReferenceGet').mockImplementation((async () => ({ data: { id: 'cited-mail', account_id: 'a', color_index: 0, sender_name: 'Absender', subject: 'Zitierte Mail', internal_date: null, deadline: null, is_flagged: false } })) as never)
  const { client } = setup('/chat/c')
  await waitFor(() => expect(client.getQueryData(['history', 'c'])).toEqual([]))
  act(() => { client.setQueryData(['history', 'c'], [citedAnswer(currentContext)]) })
  // History can arrive before the grant revision: that is not a permanent state.
  expect(await screen.findByText(de.chat.loadingReference)).toBeTruthy()
  expect(screen.queryByText(de.chat.referenceUnavailable)).toBeNull()
  expect(get).not.toHaveBeenCalled()
  await act(async () => { release() })
  expect(await screen.findByText('Zitierte Mail')).toBeTruthy()
  expect(get).toHaveBeenCalled()
  expect(screen.queryByText(de.chat.loadingReference)).toBeNull()
  expect(screen.queryByText(de.chat.referenceUnavailable)).toBeNull()
})

test('negative case: a citation whose chat summary failed keeps the transient error text', async () => {
  const failed = Promise.reject(new TypeError('Failed to fetch'))
  failed.catch(() => {})
  summaryGate = failed
  const get = spyOn(sdk, 'chatMailReferenceGet')
  const { client } = setup('/chat/c')
  await waitFor(() => expect(client.getQueryData(['history', 'c'])).toEqual([]))
  act(() => { client.setQueryData(['history', 'c'], [citedAnswer(currentContext)]) })
  expect(await screen.findByText(de.chat.referenceError)).toBeTruthy()
  expect(screen.queryByText(de.chat.referenceUnavailable)).toBeNull()
  expect(screen.queryByText(de.chat.loadingReference)).toBeNull()
  expect(get).not.toHaveBeenCalled()
})

test('history renders safe text, model, mail account and only the latest suggestions', async () => {
  const { client, router } = setup('/chat/c')
  spyOn(sdk, 'chatMailReferenceGet').mockImplementation((async () => ({ data: { id: 'mail', account_id: 'a', color_index: 0, sender_name: 'Absender', subject: '<b>Betreff</b>', internal_date: null, deadline: null, is_flagged: true } })) as never)
  const row =(id: string, content: string, extras: ChatMessageOut['extras']): ChatMessageOut => ({ id, conversation_id: 'c', role: 'assistant', content, created_at: '', extras, proposal: null, proposal_status: '', stopped: false, context: currentContext, tool_name: '' })
  await screen.findByPlaceholderText('Frag etwas zu deinen Mails …')
  await waitFor(() => expect(screen.queryByText('Unterhaltung wird geladen …')).toBeNull())
  act(() => {
    client.setQueryData(['summary', 'chat'], { ...summary, accounts: [{ id: 'a', display_name: '', email_address: 'ich@example.com', provider: 'gmail' }] })
    client.setQueryData(['models'], [{ id: 'model', label: 'Modellname', group: 'general', description: '', is_default: true }])
    client.setQueryData(['history', 'c'], [row('old', 'Alt', { suggestions: ['Alte Frage'] }), row('new', 'Neu', { model: 'model', mails: ['mail'], suggestions: ['Weiter fragen'] })])
  })
  expect(await screen.findByText('<b>Betreff</b>')).toBeTruthy()
  expect(screen.getByText('Gmail')).toBeTruthy()
  expect(screen.getByRole('img', { name: 'Dringend' })).toBeTruthy()
  expect(screen.getByRole('button', { name: 'Antwort entwerfen' })).toBeTruthy()
  expect(document.querySelector('.le-msg-ai small')?.textContent).toBe('Modellname')
  expect(screen.getByRole('button', { name: 'm1' })).toBeTruthy()
  expect(screen.queryByText('Alte Frage')).toBeNull()
  fireEvent.click(screen.getByRole('button', { name: 'Weiter fragen' }))
  expect(requestBody.text).toBe('Weiter fragen')
  expect(requestBody.conversation_id).toBe('c')
  fireEvent.click(screen.getByRole('button', { name: 'Mail öffnen' }))
  await waitFor(() => expect(router.state.location.pathname).toBe('/mail/mail'))
})

const historyRow = (id: string, role: string, extras: ChatMessageOut['extras'] = {}): ChatMessageOut => ({ id, conversation_id: 'c', role, content: role === 'assistant' ? `Antwort ${id}` : role === 'user' ? `Frage ${id}` : '', created_at: '', extras, proposal: role === 'proposal' ? { kind: 'archive', reason: 'Erledigt.', items: [{ id: 'm', kind: 'mail', title: 'Rechnung', subtitle: 'Anna' }] } : null, proposal_status: role === 'proposal' ? 'pending' : '', stopped: false, context: currentContext, tool_name: '' })


test('history hides question chips saved with the latest answer', async () => {
  const { client } = setup('/chat/c')
  const row = (id: string, content: string, extras: ChatMessageOut['extras']): ChatMessageOut => ({ id, conversation_id: 'c', role: 'assistant', content, created_at: '', extras, proposal: null, proposal_status: '', stopped: false, context: currentContext, tool_name: '' })
  await screen.findByPlaceholderText('Frag etwas zu deinen Mails …')
  await waitFor(() => expect(screen.queryByText('Unterhaltung wird geladen …')).toBeNull())
  act(() => {
    client.setQueryData(['history', 'c'], [row('new', 'Neu', { suggestions: ['Was steht im Angebot?', 'Angebot zusammenfassen'] })])
  })
  expect(await screen.findByRole('button', { name: 'Angebot zusammenfassen' })).toBeTruthy()
  expect(screen.queryByText('Was steht im Angebot?')).toBeNull()
})
test('turn order puts a proposal after the answer of its turn', () => {
  const rows = ['u1:user', 'p1:proposal', 'a1:assistant', 'u2:user', 'a2:assistant', 'u3:user', 'p3:proposal'].map(entry => { const [id, role] = entry.split(':') as [string, string]; return historyRow(id, role) })
  expect(turnOrder(rows).map(row => row.id)).toEqual(['u1', 'a1', 'p1', 'u2', 'a2', 'u3', 'p3'])
  expect(turnOrder([])).toEqual([])
})

test('history shows answer, card and follow-ups in the same order as live', async () => {
  const { client } = setup('/chat/c')
  await screen.findByPlaceholderText('Frag etwas zu deinen Mails …')
  await waitFor(() => expect(screen.queryByText('Unterhaltung wird geladen …')).toBeNull())
  act(() => { client.setQueryData(['history', 'c'], [historyRow('u', 'user'), historyRow('p', 'proposal'), historyRow('a', 'assistant', { suggestions: ['Weiter fragen'] })]) })
  const answer = await screen.findByText('Antwort a')
  const card = screen.getByText('1 Mail archivieren?')
  const chip = screen.getByRole('button', { name: 'Weiter fragen' })
  expect(answer.compareDocumentPosition(card) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()
  expect(card.compareDocumentPosition(chip) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()
  expect(screen.getAllByRole('button', { name: 'Weiter fragen' })).toHaveLength(1)
})


test.each([null, { ...currentContext, mail_scope_version: 3 }])('an earlier or unverified conversation is readable and offers a fresh start', async stale => {
  const { client, router } = setup('/chat/c')
  await screen.findByPlaceholderText(de.chat.placeholder)
  const rows = [historyRow('old', 'assistant', { suggestions: ['Old suggestion'] }), historyRow('card', 'proposal')]
  act(() => { client.setQueryData(['history', 'c'], rows.map(row => ({ ...row, context: stale }))) })
  expect(await screen.findByText('Antwort old')).toBeTruthy()
  expect(await screen.findByText(de.chatAccounts.restart)).toBeTruthy()
  expect(screen.getByText(de.chatAccounts.cancelOnly)).toBeTruthy()
  expect(screen.getByRole('button', { name: de.controls.cancel })).toBeTruthy()
  expect(screen.queryByPlaceholderText(de.chat.placeholder)).toBeNull()
  expect(screen.queryByText('Old suggestion')).toBeNull()
  fireEvent.click(screen.getByRole('button', { name: de.prompts.restart }))
  await waitFor(() => expect(router.state.location.pathname).toBe('/'))
  expect((await screen.findByPlaceholderText(de.chat.placeholder) as HTMLTextAreaElement).value).toBe('')
})


test.each(['loading', 'playing'])('changing a grant stops %s speech', async phase => {
  const previousAudio = Object.getOwnPropertyDescriptor(globalThis, 'Audio')
  const pause = mock(() => {})
  const play = mock(async () => {})
  class FakeAudio extends EventTarget {
    play = play
    pause = pause
    load() {}
    removeAttribute() {}
  }
  Object.defineProperty(globalThis, 'Audio', { value: FakeAudio, configurable: true })
  try {
    let finish!: () => void
    const download = new Promise<void>(resolve => { finish = resolve })
    let requestSignal: AbortSignal | undefined
    const speech = spyOn(sdk, 'audioSpeech').mockImplementation((async ({ signal }: { signal: AbortSignal }) => {
      requestSignal = signal
      await download
      return { data: new Blob(['audio'], { type: 'audio/mpeg' }) }
    }) as never)
    spyOn(sdk, 'audioCapabilitiesGet').mockResolvedValue({ data: { tts: { status: 'available', formats: ['audio/mpeg'] } } } as never)
    const { client } = setup('/chat/c')
    await screen.findByPlaceholderText(de.chat.placeholder)
    act(() => { client.setQueryData(['history', 'c'], [historyRow('answer', 'assistant')]) })
    fireEvent.click(await screen.findByRole('button', { name: de.audio.speech }))
    await waitFor(() => expect(speech).toHaveBeenCalledTimes(1))
    if (phase === 'playing') {
      await act(async () => { finish() })
      await screen.findByText(de.audio.speechPlaying)
    }
    act(() => { client.setQueryData(['summary', 'chat'], { ...summary, mail_scope_version: 5 }) })
    await screen.findByText(de.chatAccounts.restart)
    expect(requestSignal?.aborted).toBe(true)
    expect(screen.queryByRole('button', { name: de.audio.speechStop })).toBeNull()
    await act(async () => { finish() })
    expect(play).toHaveBeenCalledTimes(phase === 'playing' ? 1 : 0)
    expect(pause).toHaveBeenCalledTimes(phase === 'playing' ? 1 : 0)
  } finally {
    if (previousAudio) Object.defineProperty(globalThis, 'Audio', previousAudio)
    else Reflect.deleteProperty(globalThis, 'Audio')
  }
})

test('adding another readable calendar still allows confirmation of the original named target', async () => {
  const { client } = setup('/chat/c')
  await screen.findByPlaceholderText('Frag etwas zu deinen Mails …')
  const sources = ['work', 'second-team'].map(id => ({ id, name: 'Team', is_active: true, chat_access: 'writable' }))
  const card: ChatMessageOut = {
    ...historyRow('bound', 'proposal'), context: { ...currentContext, calendar_scope_json: '["second-team"]' },
    proposal: { kind: 'calendar', reason: 'Test', items: [], calendar: {
      action: 'create', source_id: 'second-team', timezone: 'UTC', after: { title: 'Review', start_date: '2026-11-21', end_date: '2026-11-22' },
    } },
  }
  history = [card]
  spyOn(sdk, 'calendarSourcesList').mockResolvedValue({ data: sources } as never)
  const confirm = spyOn(sdk, 'chatProposalConfirm').mockResolvedValue({ data: { ...card, proposal_status: 'done' }, response: { status: 200 } } as never)
  act(() => {
    client.setQueryData(['calendar', 'sources'], sources)
    client.setQueryData(['history', 'c'], history)
  })
  await screen.findByText(de.calendarSettings.restart)
  expect(screen.queryByPlaceholderText('Frag etwas zu deinen Mails …')).toBeNull()
  await screen.findByText('Team · second-team')
  expect(screen.queryByText('Team · work')).toBeNull()
  fireEvent.click(screen.getByRole('button', { name: de.calendar.cardConfirm }))
  await waitFor(() => expect(confirm).toHaveBeenCalledTimes(1))
  expect(confirm.mock.calls[0]?.[0]).toEqual({ path: { proposal_id: 'bound' }, body: { selected_ids: [] } })
})

test('an unavailable calendar list can be retried before confirming the pending card', async () => {
  const { client } = setup('/chat/c')
  await screen.findByPlaceholderText('Frag etwas zu deinen Mails …')
  const card: ChatMessageOut = {
    ...historyRow('pending', 'proposal'), context: { ...currentContext, calendar_scope_json: '["work"]' },
    proposal: { kind: 'calendar', reason: 'Test', items: [], calendar: { action: 'create', source_id: 'work', timezone: 'UTC' } },
  }
  const sources = [{ id: 'work', name: 'Work', is_active: true, chat_access: 'writable' }]
  const list = spyOn(sdk, 'calendarSourcesList').mockRejectedValue(new Error('synthetic failure'))
  const confirm = spyOn(sdk, 'chatProposalConfirm').mockResolvedValue({ data: { ...card, proposal_status: 'done' }, response: { status: 200 } } as never)
  history = [card]
  act(() => {
    client.setQueryData(['calendar', 'sources'], sources)
    client.setQueryData(['history', 'c'], history)
  })
  await act(() => client.refetchQueries({ queryKey: ['calendar', 'sources'] }))
  await screen.findByText(de.calendar.error)
  expect(screen.getByRole<HTMLButtonElement>('button', { name: de.calendar.cardConfirm }).disabled).toBe(true)
  expect(screen.queryByText(de.calendarSettings.cancelOnly)).toBeNull()
  list.mockResolvedValue({ data: sources } as never)
  fireEvent.click(screen.getByRole('button', { name: de.calendar.retry }))
  await waitFor(() => expect(screen.getByRole<HTMLButtonElement>('button', { name: de.calendar.cardConfirm }).disabled).toBe(false))
  fireEvent.click(screen.getByRole('button', { name: de.calendar.cardConfirm }))
  await waitFor(() => expect(confirm).toHaveBeenCalledTimes(1))
})

test('the original pending card becomes confirmable when a failed mail grant lookup recovers', async () => {
  const { client } = setup('/chat/c')
  const mail = spyOn(sdk, 'mailSummary').mockRejectedValue(new Error('synthetic summary failure'))
  const card = { ...historyRow('original', 'proposal'), context: { ...currentContext, calendar_scope_json: '[]' } }
  const confirm = spyOn(sdk, 'chatProposalConfirm').mockResolvedValue({ data: { ...card, proposal_status: 'done' } } as never)
  history = [card]
  act(() => client.setQueryData(['history', 'c'], [card]))
  await act(() => client.refetchQueries({ queryKey: ['summary'] }))
  const failure = await screen.findByText(de.chat.summaryError)
  expect(screen.queryByText(de.chatAccounts.cancelOnly)).toBeNull()
  expect(screen.queryByRole('button', { name: de.proposal.confirm.archive(1) })).toBeNull()
  mail.mockResolvedValue({ data: summary } as never)
  fireEvent.click(within(failure.closest('[role="alert"]') as HTMLElement).getByRole('button', { name: de.chat.retry }))
  const recovered = await screen.findByRole<HTMLButtonElement>('button', { name: de.proposal.confirm.archive(1) })
  expect(recovered.disabled).toBe(false)
  expect(recovered.closest('.le-chat-entry')?.id).toBe('message-original')
  fireEvent.click(recovered)
  await waitFor(() => expect(confirm.mock.calls[0]?.[0]?.path).toEqual({ proposal_id: 'original' }))
})

test('voice turn displays linked mail references when saved text arrives', async () => {
  const originalSocket = globalThis.WebSocket
  let socket!: FakeSocket
  class FakeSocket {
    static OPEN = 1
    readyState = 1
    onopen?: () => void; onmessage?: (event: { data: string }) => void; onclose?: () => void; onerror?: () => void
    constructor() { socket = this; queueMicrotask(() => this.onopen?.()) }
    send() {} close() { this.readyState = 3; this.onclose?.() }
    emit(value: object) { this.onmessage?.({ data: JSON.stringify(value) }) }
  }
  globalThis.WebSocket = FakeSocket as unknown as typeof WebSocket
  try {
    setup('/chat/c', false, null, true)
    await screen.findByPlaceholderText('Frag etwas zu deinen Mails …')
    fireEvent.click(screen.getByRole('button', { name: 'Test voice turn' }))
    await waitFor(() => expect(socket).toBeDefined())
    await act(async () => {
      socket.emit({ event: 'start', conversation_id: 'c', user_message_id: 'u', model: 'm' })
      socket.emit({ event: 'delta', text: 'Eine wichtige Mail.' })
      socket.emit({ event: 'mails', mails: [{ id: 'mail1', account_id: 'a', color_index: 0, subject: 'Synthetischer Betreff', sender_name: 'Anna', snippet: 'Synthetischer Inhalt', internal_date: null, deadline: null, is_flagged: false }] })
      socket.emit({ event: 'voice_text_done', conversation_id: 'c', message_id: 'new' })
      socket.emit({ event: 'done', conversation_id: 'c', message_id: 'new', stopped: false })
    })
    expect(await screen.findByText('Synthetischer Betreff')).toBeTruthy()
    expect(screen.getByRole('button', { name: 'Antwort entwerfen' })).toBeTruthy()
    expect(screen.getAllByText('Eine wichtige Mail.').length).toBeGreaterThan(0)
  } finally { globalThis.WebSocket = originalSocket }
})

test('a persisted voice reply displays its authorized mail reference in history', async () => {
  const { client, router } = setup('/chat/c')
  spyOn(sdk, 'chatMailReferenceGet').mockResolvedValue({ data: { id: 'voice-mail', account_id: 'a', color_index: 0, sender_name: 'Anna', subject: 'Gespeicherter Mailverweis', snippet: '', internal_date: null, deadline: null, is_flagged: false } } as never)
  await waitFor(() => expect(client.getQueryData(['history', 'c'])).toEqual([]))
  act(() => { client.setQueryData(['history', 'c'], [historyRow('voice-reply', 'assistant', { mails: ['voice-mail'] })]) })
  expect(await screen.findByText('Gespeicherter Mailverweis')).toBeTruthy()
  fireEvent.click(screen.getByRole('button', { name: 'Mail öffnen' }))
  await waitFor(() => expect(router.state.location.pathname).toBe('/mail/voice-mail'))
})

test.each([[['de'], true], [['en'], false], [null, true]] as const)('read-aloud is offered in German only when the speech check covered it (%p)', async (locales, offered) => {
  const previousAudio = Object.getOwnPropertyDescriptor(globalThis, 'Audio')
  Object.defineProperty(globalThis, 'Audio', { value: class extends EventTarget {}, configurable: true })
  try {
    spyOn(sdk, 'audioCapabilitiesGet').mockResolvedValue({ data: { tts: { status: 'available', formats: ['audio/mpeg'], locales } } } as never)
    const { client } = setup('/chat/c')
    await screen.findByPlaceholderText(de.chat.placeholder)
    act(() => { client.setQueryData(['history', 'c'], [historyRow('answer', 'assistant')]) })
    await screen.findByText('Antwort answer')
    await waitFor(() => expect(client.getQueryData(['audio', 'capabilities'])).toBeTruthy())
    if (offered) await screen.findByRole('button', { name: de.audio.speech })
    else expect(screen.queryByRole('button', { name: de.audio.speech })).toBeNull()
  } finally {
    if (previousAudio) Object.defineProperty(globalThis, 'Audio', previousAudio)
    else Reflect.deleteProperty(globalThis, 'Audio')
  }
})

test('an existing conversation restores Google Tasks from its turn history', async () => {
  setup('/chat/c')
  history = [{ ...historyRow('a1', 'assistant'), context: {
    ...currentContext, google_tasks_scope_json: JSON.stringify({ binding_id: 'binding', revision: 1, list_ids: ['list'] }),
  } }]
  await screen.findByText('Antwort a1')
  await send()
  expect(requestBody).toMatchObject({ conversation_id: 'c', google_tasks_enabled: true, task_source: 'none' })
})

test('saved question chips are hidden, steps stay clickable', () => {
  const sent: string[] = []
  const { container, rerender } = render(<Suggestions items={['Antwort entwerfen', 'Was steht drin?', '„Soll ich antworten?“', 'Mails zeigen', 'Rechnung prüfen？']} onSend={text => sent.push(text)} />)
  expect([...container.querySelectorAll('.le-chip')].map(chip => chip.textContent)).toEqual(['Antwort entwerfen', 'Mails zeigen'])
  fireEvent.click(screen.getByRole('button', { name: 'Mails zeigen' }))
  expect(sent).toEqual(['Mails zeigen'])
  rerender(<Suggestions items={['Rechnung bezahlen', 'Open the link', 'Follow the link', 'Link öffnen', 'Pay the invoice', 'Mails zeigen']} onSend={() => {}} />)
  expect([...container.querySelectorAll('.le-chip')].map(chip => chip.textContent)).toEqual(['Mails zeigen'])
  rerender(<Suggestions items={['Nur eine Frage?']} onSend={() => {}} />)
  expect(container.querySelector('.le-chat-suggestions')).toBeNull()
})

test.each(['retry', 'rule'] as const)('newsletter state offers %s as a contextual chat request only', async action => {
  setup('/chat/c')
  const confirm = spyOn(sdk, 'chatProposalConfirm')
  const row = { address: 'news@example.org', account_id: 'a', message_id: 'new-mail', still_sending: true, can_retry: true, outcome: 'done' as const }
  history = [{ ...historyRow('answer', 'assistant'), context: currentContext, extras: { newsletters: [
    row, { ...row, address: 'quiet@example.org', still_sending: false },
    { ...row, address: 'other@example.org', still_sending: false, outcome: 'manual' },
    { ...row, address: 'failed@example.org', still_sending: false, outcome: 'failed' },
  ] } }]
  const t = de.proposal.newsletter
  expect(await screen.findByText(t.stillSending)).toBeTruthy()
  expect(screen.getAllByText('Privat · ' + t.done)).toHaveLength(2)
  expect(screen.getByText('Privat · ' + t.manual)).toBeTruthy()
  expect(screen.getByText('Privat · ' + t.failed)).toBeTruthy()
  expect(screen.getAllByRole('button', { name: t.retry })).toHaveLength(1)
  expect(screen.getAllByRole('button', { name: t.rule })).toHaveLength(1)
  fireEvent.click(screen.getByRole('button', { name: t[action] }))
  await waitFor(() => expect(requestBody).toMatchObject({
    context_message_id: 'new-mail', text: action === 'retry' ? t.retryPrompt : t.rulePrompt,
  }))
  expect(confirm).not.toHaveBeenCalled()
})

test('a sender without a current route only offers a rule, in English', async () => {
  setup('/chat/c', false, null, false, 'en')
  history = [{ ...historyRow('answer', 'assistant'), context: currentContext, extras: { newsletters: [
    { address: 'news@example.org', account_id: 'a', message_id: 'new-mail', still_sending: true, can_retry: false, outcome: 'done' },
  ] } }]
  expect(await screen.findByText('Still sending')).toBeTruthy()
  expect(screen.queryByRole('button', { name: en.proposal.newsletter.retry })).toBeNull()
  expect(screen.getByRole('button', { name: en.proposal.newsletter.rule })).toBeTruthy()
})

test.each(['de', 'en'] as const)('only Continue starts the dependent turn with the saved scope and keeps the draft (%s)', async locale => {
  const texts = locale === 'de' ? de : en
  const { client } = setup('/chat/c', false, 'a', false, locale)
  const input = await screen.findByPlaceholderText(texts.chat.placeholder) as HTMLTextAreaElement
  const context = scopedContext({ source: 'account', account_id: 'a' })
  const card = { ...historyRow('first', 'proposal'), context }
  const done: ChatMessageOut = { ...card, proposal_status: 'done', proposal: { ...card.proposal!, result: { done: 1 } } }
  const confirm = spyOn(sdk, 'chatProposalConfirm').mockImplementation((async () => {
    history = [{ ...done, continuation: 'available' }]
    return { data: done }
  }) as never)
  act(() => { client.setQueryData(['history', 'c'], [card]) })
  fireEvent.change(input, { target: { value: 'Unsent' } })
  expect(screen.queryByRole('button', { name: texts.proposal.continueTask })).toBeNull()
  fireEvent.click(await screen.findByRole('button', { name: texts.proposal.confirm.archive(1) }))
  const next = await screen.findByRole('button', { name: texts.proposal.continueTask })
  expect(requestBody).toEqual({})
  fireEvent.click(next)
  await waitFor(() => expect(requestBody).toMatchObject({
    conversation_id: 'c', continue_proposal_id: 'first', account_id: 'a', expected_mail_scope_version: 4,
    task_source: 'account', task_source_account_id: 'a',
  }))
  expect(requestBody.text).toBeUndefined()
  await act(async () => {
    frame({ event: 'start', conversation_id: 'c', user_message_id: 'click' })
    frame({ event: 'proposal', message: { ...historyRow('second', 'proposal'), context } })
    frame({ event: 'done', conversation_id: 'c', message_id: 'answer', stopped: false })
  })
  expect(await screen.findByRole('button', { name: texts.proposal.confirm.archive(1) })).toBeTruthy()
  expect(input.value).toBe('Unsent')
  expect(confirm).toHaveBeenCalledTimes(1)
  expect(screen.queryByRole('button', { name: texts.proposal.continueTask })).toBeNull()
})

test('a calendar card waits for a verified receipt before offering Continue', async () => {
  const { client } = setup('/chat/c')
  await screen.findByPlaceholderText(de.chat.placeholder)
  const card: ChatMessageOut = {
    ...historyRow('appointment', 'proposal'), context: { ...currentContext, calendar_scope_json: '["team"]' },
    proposal: { kind: 'calendar', reason: '', items: [], calendar: { action: 'create', source_id: 'team', timezone: 'UTC' } },
  }
  const sources = [{ id: 'team', name: 'Team', is_active: true, chat_access: 'writable' }]
  spyOn(sdk, 'calendarSourcesList').mockResolvedValue({ data: sources } as never)
  const confirm = spyOn(sdk, 'chatProposalConfirm').mockImplementation((async () => {
    history = [{ ...card, proposal_status: 'unknown' }]
    return { data: history[0] }
  }) as never)
  spyOn(sdk, 'chatProposalCheck').mockImplementation((async () => {
    history = [{ ...card, proposal_status: 'done', continuation: 'available',
      proposal: { ...card.proposal!, result: { done: 1, calendar_status: 'done' } } }]
    return { data: { ...history[0], continuation: null } }
  }) as never)
  act(() => {
    client.setQueryData(['calendar', 'sources'], sources)
    client.setQueryData(['history', 'c'], [card])
  })
  fireEvent.click(await screen.findByRole('button', { name: de.calendar.cardConfirm }))
  const check = await screen.findByRole('button', { name: de.calendar.check })
  expect(screen.queryByRole('button', { name: de.proposal.continueTask })).toBeNull()
  fireEvent.click(check)
  const next = await screen.findByRole('button', { name: de.proposal.continueTask })
  expect(requestBody).toEqual({})
  fireEvent.click(next)
  await waitFor(() => expect(requestBody.continue_proposal_id).toBe('appointment'))
  await act(async () => { frame({ event: 'error', code: 'continuation_unavailable' }) })
  expect(await screen.findByText(de.errors.continuation_unavailable)).toBeTruthy()
  expect(screen.queryByRole('button', { name: de.proposal.continueTask })).toBeNull()
  expect(confirm).toHaveBeenCalledTimes(1)
})

test('reopening a running conversation polls until the stored answer and its card arrive', async () => {
  runningUserId = 'u'
  setup('/chat/c')
  history = [historyRow('u', 'user', {})]
  expect(await screen.findByText(de.status.thinking)).toBeTruthy()
  expect(await screen.findByRole('button', { name: de.controls.stop })).toBeTruthy()
  expect(screen.queryByRole('button', { name: de.controls.send })).toBeNull()
  history = [...history, historyRow('answer', 'assistant', {}), historyRow('card', 'proposal', {})]
  runningUserId = null
  expect(await screen.findByText('Antwort answer', {}, { timeout: 3500 })).toBeTruthy()
  expect(await screen.findByRole('button', { name: de.controls.send })).toBeTruthy()
  expect(document.getElementById('message-card')).toBeTruthy()
  expect(screen.queryByText(de.status.thinking)).toBeNull()
  expect(sdk.chatTurnStop).not.toHaveBeenCalled()
})

test.each(['disconnect', 'resume'])('an accepted turn switches to stored history on %s and can still be stopped', async reason => {
  setup('/chat/c')
  await send()
  runningUserId = 'u'
  history = [historyRow('u', 'user', {})]
  await act(async () => { frame({ event: 'start', conversation_id: 'c', user_message_id: 'u' }); frame({ event: 'delta', text: 'Teil' }) })
  await screen.findByText('Teil')
  await act(async () => {
    if (reason === 'disconnect') stream.error(new TypeError('network'))
    else document.dispatchEvent(new Event('visibilitychange'))
  })
  expect(await screen.findByText(de.status.thinking)).toBeTruthy()
  expect(screen.queryByText(de.errors.aborted)).toBeNull()
  expect(screen.queryByText('Teil')).toBeNull()
  expect(sdk.chatTurnStop).not.toHaveBeenCalled()
  history = [...history, { ...historyRow('a', 'assistant', {}), stopped: true }]
  runningUserId = null
  fireEvent.click(await screen.findByRole('button', { name: de.controls.stop }))
  expect(await screen.findByText(de.chat.stopped)).toBeTruthy()
  expect(sdk.chatTurnStop).toHaveBeenCalledWith({ path: { conversation_id: 'c' }, body: { user_message_id: 'u' }, throwOnError: true })
})

test('a refused stop leaves the running answer visible and offers another stop', async () => {
  runningUserId = 'u'
  setup('/chat/c')
  spyOn(sdk, 'chatTurnStop').mockRejectedValueOnce(new Error('test-only'))
  fireEvent.click(await screen.findByRole('button', { name: de.controls.stop }))
  expect(await screen.findByText(de.errors.turn_stop_failed)).toBeTruthy()
  expect(screen.queryByText(de.chat.stopped)).toBeNull()
  expect(screen.getByRole('button', { name: de.controls.stop })).toBeTruthy()
})

test('a concurrent turn refusal explains why the message remains in the composer', async () => {
  setup('/chat/c')
  await screen.findByPlaceholderText(de.chat.placeholder)
  globalThis.fetch = (async () => Response.json({ detail: { code: 'turn_running' } }, { status: 409 })) as unknown as typeof fetch
  runningUserId = 'another'
  await send()
  expect(await screen.findByText(de.errors.turn_running)).toBeTruthy()
  expect(await screen.findByText(de.status.thinking)).toBeTruthy()
  expect((screen.getByPlaceholderText(de.chat.placeholder) as HTMLTextAreaElement).value).toBe('Meine Frage')
  expect(screen.queryByRole('button', { name: de.chat.retry })).toBeNull()
  expect(sdk.chatTurnStop).not.toHaveBeenCalled()
})

test('completion while the opening history read is pending still fetches the final answer', async () => {
  runningUserId = 'u'
  const { client } = setup('/chat/c')
  let finish!: () => void
  const gate = new Promise<void>(resolve => { finish = resolve })
  const user = historyRow('u', 'user', {})
  spyOn(sdk, 'chatHistory').mockImplementationOnce(async () => {
    await gate
    return { data: [user] } as never
  })
  await screen.findByText(de.status.thinking)
  history = [user, historyRow('final', 'assistant', {})]
  runningUserId = null
  await act(() => client.refetchQueries({ queryKey: ['conversations'] }))
  await waitFor(() => expect(screen.queryByText(de.status.thinking)).toBeNull())
  await act(async () => { finish() })
  expect(await screen.findByText('Antwort final')).toBeTruthy()
})

test.each(['/', '/chat/c'])('a lost start at %s finds the accepted request without another send', async path => {
  const { router } = setup(path)
  const recover = spyOn(sdk, 'chatTurnRecover').mockResolvedValue({ data: {
    event: 'start', conversation_id: 'c', user_message_id: 'u', model: 'm1',
  } } as never)
  await send()
  const requestId = requestBody.request_id
  expect(typeof requestId).toBe('string')
  runningUserId = 'u'
  history = [historyRow('u', 'user')]
  await act(async () => { stream.error(new TypeError('network')) })
  expect(await screen.findByText(de.status.thinking)).toBeTruthy()
  expect(router.state.location.pathname).toBe('/chat/c')
  expect(recover.mock.calls[0]?.[0].body).toEqual({ request_id: String(requestId), stop: false })
  expect(screen.queryByText(de.errors.aborted)).toBeNull()
  expect(screen.queryByRole('button', { name: de.chat.retry })).toBeNull()
  expect((screen.getByPlaceholderText(de.chat.placeholder) as HTMLTextAreaElement).value).toBe('')
  expect(sdk.chatTurnStop).not.toHaveBeenCalled()
})

test('Stop can reach the submitted request even when start never arrives', async () => {
  setup()
  const recover = spyOn(sdk, 'chatTurnRecover').mockResolvedValue({ data: {
    event: 'start', conversation_id: 'c', user_message_id: 'u', model: 'm1',
  } } as never)
  await send()
  history = [historyRow('u', 'user'), { ...historyRow('a', 'assistant'), stopped: true }]
  fireEvent.click(await screen.findByRole('button', { name: de.controls.stop }))
  await act(async () => { stream.close() })
  expect(await screen.findByText(de.chat.stopped)).toBeTruthy()
  expect(recover.mock.calls[0]?.[0].body).toEqual({ request_id: String(requestBody.request_id), stop: true })
  expect(screen.queryByText(de.errors.aborted)).toBeNull()
  expect(screen.queryByRole('button', { name: de.chat.retry })).toBeNull()
})

test('unknown delivery preserves the draft and offers no resend', async () => {
  setup('/chat/c')
  const recover = spyOn(sdk, 'chatTurnRecover').mockRejectedValue(new Error('offline'))
  await send()
  await act(async () => { stream.close() })
  expect(await screen.findByText(de.errors.turn_unknown, {}, { timeout: 2500 })).toBeTruthy()
  expect(recover).toHaveBeenCalledTimes(3)
  expect(screen.queryByText(de.errors.aborted)).toBeNull()
  expect(screen.queryByRole('button', { name: de.chat.retry })).toBeNull()
  expect((screen.getByPlaceholderText(de.chat.placeholder) as HTMLTextAreaElement).value).toBe('Meine Frage')
})

test.each(['model_unavailable', 'context_revoked', 'context_too_large'] as const)('polling shows a detached %s error', async code => {
  runningUserId = 'u'
  const { client } = setup('/chat/c')
  history = [historyRow('u', 'user')]
  await screen.findByText(de.status.thinking)
  history = [historyRow('u', code === 'context_too_large' ? 'continuation' : 'user', { turn_error: code })]
  runningUserId = null
  await act(async () => { await client.invalidateQueries({ queryKey: ['conversations'] }) })
  expect(await screen.findByText(de.errors[code])).toBeTruthy()
  expect(screen.queryByText(de.status.thinking)).toBeNull()
  expect(screen.queryByRole('button', { name: de.chat.retry })).toBeNull()
})

const routineRequest = (turn_error?: string) => ({
  ...historyRow('u', 'user', { turn_error }),
  context: { ...currentContext, account_scope_json: '{"selection":null,"account_ids":["a"],"limit":["a"]}', routine_run_id: 'run' },
})

test.each(['done', 'failed'])('a reopened routine conversation polls until the run is %s', async outcome => {
  runningUserId = 'u'
  setup('/chat/c')
  history = [routineRequest()]
  expect(await screen.findByText(de.status.thinking)).toBeTruthy()
  expect(await screen.findByText(de.taskChat.scopeConflict)).toBeTruthy()
  expect(screen.queryByRole('button', { name: de.controls.stop })).toBeNull()

  history = outcome === 'done'
    ? [routineRequest(), historyRow('answer', 'assistant')]
    : [routineRequest('time_limit')]
  runningUserId = null
  const result = outcome === 'done' ? 'Antwort answer' : de.routines.runErrors.time_limit
  expect(await screen.findByText(result, {}, { timeout: 3500 })).toBeTruthy()
  expect(screen.queryByText(de.status.thinking)).toBeNull()
})

test.each(['de', 'en'] as const)('stored routine errors use the %s run catalogue with a fallback', async locale => {
  const texts = locale === 'de' ? de : en
  const { client } = setup('/chat/c', false, null, false, locale)
  await screen.findByRole('button', { name: texts.controls.send })
  const errors = {
    ...texts.routines.runErrors,
    preferences_unavailable: texts.errors.preferences_unavailable,
    internal: texts.routines.runFailed,
    unknown_run_error: texts.routines.runFailed,
  }
  for (const [code, reason] of Object.entries(errors)) {
    act(() => client.setQueryData(['history', 'c'], [routineRequest(code)]))
    await waitFor(() => {
      const request = screen.getByText('Frage u').closest<HTMLElement>('#message-u')!
      expect(within(request).getByText(reason)).toBeTruthy()
    })
  }
})

test('Stop overtakes a pending status check and a late result cannot revive the turn', async () => {
  setup('/chat/c')
  let release!: () => void
  const pending = new Promise<void>(resolve => { release = resolve })
  const start = { event: 'start', conversation_id: 'c', user_message_id: 'u', model: 'm1' }
  const recover = spyOn(sdk, 'chatTurnRecover')
    .mockImplementationOnce((async () => { await pending; return { data: 'unknown' } }) as never)
    .mockResolvedValue({ data: start } as never)
  await send()
  await act(async () => { stream.close() })
  expect(recover.mock.calls[0]?.[0].body.stop).toBe(false)
  history = [historyRow('u', 'user'), { ...historyRow('a', 'assistant'), stopped: true }]
  fireEvent.click(await screen.findByRole('button', { name: de.controls.stop }))
  expect(recover.mock.calls[1]?.[0].body.stop).toBe(true)
  expect(await screen.findByText(de.chat.stopped)).toBeTruthy()
  await act(async () => { release() })
  expect(recover).toHaveBeenCalledTimes(2)
  expect(screen.queryByText(de.errors.turn_unknown)).toBeNull()
})

test('the live error and the stored error for the same request appear only once', async () => {
  setup('/chat/c')
  await send()
  history = [historyRow('u', 'user', { turn_error: 'model_unavailable' })]
  await act(async () => {
    frame({ event: 'start', conversation_id: 'c', user_message_id: 'u' })
    frame({ event: 'error', code: 'model_unavailable' })
  })
  await screen.findByText('Frage u')
  expect(screen.getAllByText(de.errors.model_unavailable)).toHaveLength(1)
})

test('a mail card stays while the saved answer reloads it, so the view does not jump up', async () => {
  const { client } = setup('/chat/c'); await send()
  spyOn(sdk, 'chatMailReferenceGet').mockImplementation((() => new Promise(() => {})) as never)
  const mail = { id: 'mail1', account_id: 'a', color_index: 0, subject: 'Frist', sender_name: 'Anna', snippet: 'Einwände bis Freitag möglich', internal_date: null, deadline: null, is_flagged: false }
  await act(async () => { frame({ event: 'start', conversation_id: 'c', user_message_id: 'u' }); frame({ event: 'mails', mails: [mail] }); frame({ event: 'done', conversation_id: 'c', message_id: 'm', stopped: false }) })
  expect(await screen.findByText(mail.snippet)).toBeTruthy()
  history = [{ id: 'm', conversation_id: 'c', role: 'assistant', content: 'Fertig', created_at: '', extras: { mails: ['mail1'] }, proposal: null, proposal_status: '', stopped: false, context: currentContext, tool_name: '' }]
  act(() => { client.setQueryData(['history', 'c'], history) })
  await waitFor(() => expect(screen.queryByText('Meine Frage')).toBeNull())
  expect(screen.getByText(mail.snippet)).toBeTruthy()
})
