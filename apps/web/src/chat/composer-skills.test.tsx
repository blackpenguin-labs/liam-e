// i18n-exempt: synthetic fixtures and route tests.
import { afterEach, expect, mock, spyOn, test } from 'bun:test'
import { readFileSync } from 'node:fs'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { createMemoryHistory, createRootRoute, createRoute, createRouter, Outlet, RouterProvider } from '@tanstack/react-router'
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import * as sdk from '../api/generated/sdk.gen'
import type { ChatMessageOut, ChatModelOut, ConversationOut, PromptDetailOut, PromptOut, SkillOut } from '../api/generated/types.gen'
import { Route as StartRoute } from '../routes/_app/index'
import { de } from '../i18n/de'
import { en } from '../i18n/en'
import { I18nProvider } from '../i18n/I18n'
import { ActiveSkillBanner } from './ActiveSkillBanner'
import { Conversation } from './Conversation'
import { ChatSessionProvider } from './session'
import { SKILL_FAVORITES_STORAGE_KEY } from './skill-favorites'
import { buildSlashOptions, detectSlashQuery, skillStep, stripSlashToken } from './skill-selection'

const originalFetch = globalThis.fetch
const originalMatchMedia = window.matchMedia
const originalAudio = { AudioContext: globalThis.AudioContext, WebSocket: globalThis.WebSocket, secure: globalThis.isSecureContext, media: navigator.mediaDevices }

const dailySkill: SkillOut = {
  id: 'sk-daily',
  slug: 'daily_briefing',
  origin: 'builtin',
  status: 'active',
  // Built-in names are localized by slug; German matches the server name.
  name: 'Tagesüberblick',
  description: 'Führt freigegebene Termine, fällige Aufgaben und bekannte Mailfristen für einen Tag strukturiert zusammen.',
  version: 2,
  revision_id: 'skrev-daily-2',
  instructions: 'Erstelle einen kompakten Tagesüberblick.',
  workflow_steps: [
    { id: 'collect', title: 'Tagesdaten sammeln', description: 'Kalender, Fristen und Aufgaben prüfen.', tool_names: ['collect_daily_briefing'] },
  ],
  allowed_tools: ['collect_daily_briefing', 'get_task'],
  content_hash: 'h-daily-2',
  updated_at: '2026-11-21T08:00:00Z',
}

const digestSkill: SkillOut = {
  id: 'sk-digest',
  slug: 'postfach_digest',
  origin: 'custom',
  status: 'active',
  name: 'Postfach-Digest',
  description: 'Ordnet ungelesene Nachrichten nach Dringlichkeit.',
  version: 1,
  revision_id: 'skrev-digest-1',
  instructions: 'Gruppiere ungelesene Nachrichten.',
  workflow_steps: [],
  allowed_tools: ['search_messages'],
  content_hash: 'h-digest-1',
  updated_at: '2026-11-21T08:00:00Z',
}

const disabledSkill: SkillOut = {
  id: 'sk-old',
  slug: 'archiv_helfer',
  origin: 'custom',
  status: 'disabled',
  name: 'Archivhelfer',
  description: 'Deaktivierter Helfer.',
  version: 1,
  revision_id: 'skrev-old-1',
  instructions: 'Alt',
  workflow_steps: [],
  allowed_tools: [],
  content_hash: 'h-old-1',
  updated_at: '2026-11-21T08:00:00Z',
}

const creatorSkill: SkillOut = {
  id: 'sk-creator',
  slug: 'skill_creator',
  origin: 'builtin',
  status: 'active',
  name: 'Skill erstellen',
  description: 'Entwirft im Gespräch einen eigenen Skill und legt ihn erst nach deiner Bestätigung an.',
  version: 1,
  revision_id: 'skrev-creator-1',
  instructions: 'Synthetic creator instructions.',
  workflow_steps: [{ id: 'clarify_purpose', title: 'Zweck klären', description: 'Kurz nachfragen.', tool_names: [] }],
  allowed_tools: ['list_authorable_tools', 'propose_skill', 'suggest_followups'],
  content_hash: 'h-creator-1',
  updated_at: '2026-11-21T08:00:00Z',
}

const promptTemplate: PromptOut = {
  id: 'pr-1',
  name: 'Fristen',
  text: 'Fasse offene Fristen mit Datum zusammen.',
  version: 2,
  revision_id: 'pr-rev-2',
  content_hash: 'p-hash-2',
  updated_at: '2026-11-20T12:00:00Z',
}

const promptDetail: PromptDetailOut = {
  ...promptTemplate,
  revisions: [
    { id: 'pr-rev-2', number: 2, content: promptTemplate.text, content_hash: 'p-hash-2' },
    { id: 'pr-rev-1', number: 1, content: 'Nenne alle Fristen kurz.', content_hash: 'p-hash-1' },
  ],
}

const defaultModels: ChatModelOut[] = [
  { id: 'm1', label: 'Small', description: '', is_default: true, group: 'general' },
]

let streamController: ReadableStreamDefaultController<Uint8Array> | null = null
let sentBodies: Record<string, unknown>[] = []
let storedHistory: ChatMessageOut[] = []
let storedConversations: ConversationOut[] = []

function emitFrame(frame: object) {
  streamController?.enqueue(new TextEncoder().encode(`data: ${JSON.stringify(frame)}\n\n`))
}

function setup({
  path = '/',
  locale = 'de',
  skills = [dailySkill, digestSkill],
  prompts = [promptTemplate],
  details = [promptDetail],
  conversations,
  history = [],
  compact = false,
}: {
  path?: string
  locale?: 'de' | 'en'
  skills?: SkillOut[]
  prompts?: PromptOut[]
  details?: PromptDetailOut[]
  conversations?: ConversationOut[]
  history?: ChatMessageOut[]
  compact?: boolean
} = {}) {
  sentBodies = []
  streamController = null
  storedHistory = history
  storedConversations = conversations ?? [{
    id: 'c1',
    title: 'Bestehende Unterhaltung',
    model: 'm1',
    version: 3,
    prompt_revision_id: null,
    account_scope_json: JSON.stringify({ selection: null, account_ids: ['a'] }),
    created_at: '2026-11-21T08:00:00Z',
    updated_at: '2026-11-21T08:00:00Z',
  }]

  window.matchMedia = ((query: string) => ({ matches: query === '(max-width: 639px)' ? compact : true, addEventListener() {}, removeEventListener() {} })) as unknown as typeof window.matchMedia
  globalThis.fetch = ((_url: unknown, init?: RequestInit) => {
    sentBodies.push(JSON.parse(String(init?.body ?? '{}')) as Record<string, unknown>)
    return Promise.resolve(new Response(new ReadableStream({ start(c) { streamController = c } })))
  }) as typeof fetch

  spyOn(sdk, 'skillsList').mockImplementation((async () => ({ data: skills })) as never)
  spyOn(sdk, 'promptsList').mockImplementation((async () => ({ data: prompts })) as never)
  spyOn(sdk, 'promptGet').mockImplementation((async ({ path }: { path: { id: string } }) => {
    const found = details.find(item => item.id === path.id)
    if (!found) throw { detail: { code: 'prompt_unavailable' } }
    return { data: found }
  }) as never)
  spyOn(sdk, 'calendarSourcesList').mockResolvedValue({ data: [{ id: 'cal-1', name: 'Arbeit', is_active: true, chat_access: 'read_only' }] } as never)
  spyOn(sdk, 'calendarSettingsGet').mockResolvedValue({ data: { version: 1, default_source_id: null } } as never)
  spyOn(sdk, 'mailSummary').mockImplementation((async () => ({
    data: {
      mail_scope_version: 7,
      accounts: [{ id: 'a', display_name: 'Privat', provider: 'gmail', email_address: 'ich@example.org', color_index: 0, state: 'ok' }],
      unread_total: 2,
      newsletter_senders: 1,
      last_sync_at: null,
    },
  })) as never)
  spyOn(sdk, 'chatSettingsGet').mockResolvedValue({ data: { version: 7, account_ids: ['a'] } } as never)
  spyOn(sdk, 'chatTaskSettingsGet').mockResolvedValue({ data: { version: 1, task_source: 'none', task_source_account_id: null, google_tasks_enabled: false } } as never)
  spyOn(sdk, 'chatModelsList').mockResolvedValue({ data: defaultModels } as never)
  spyOn(sdk, 'chatHistory').mockImplementation((async () => ({ data: storedHistory })) as never)
  spyOn(sdk, 'chatConversationsList').mockImplementation((async () => ({ data: storedConversations })) as never)
  spyOn(sdk, 'chatConversationUpdate').mockImplementation((async ({ path, body }: { path: { conversation_id: string }; body: { prompt_revision_id?: string | null } }) => {
    const updated: ConversationOut = {
      ...(storedConversations.find(c => c.id === path.conversation_id) ?? storedConversations[0]!),
      version: 4,
      prompt_revision_id: body.prompt_revision_id ?? null,
    }
    storedConversations = [updated]
    return { data: updated }
  }) as never)
  spyOn(sdk, 'chatMailReferenceGet').mockImplementation((async () => ({
    data: { id: 'mail1', account_id: 'a', color_index: 0, sender_name: 'Anna', subject: 'Quartalsplan', internal_date: null, deadline: null },
  })) as never)
  spyOn(sdk, 'audioCapabilitiesGet').mockResolvedValue({ data: { stt: null, tts: null } } as never)

  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const root = createRootRoute({
    component: () => (
      <I18nProvider locale={locale}>
        <QueryClientProvider client={client}>
          <ChatSessionProvider>
            <Outlet />
          </ChatSessionProvider>
        </QueryClientProvider>
      </I18nProvider>
    ),
  })
  const start = createRoute({ getParentRoute: () => root, path: '/', validateSearch: StartRoute.options.validateSearch, component: StartRoute.options.component })
  const chat = createRoute({
    getParentRoute: () => root,
    path: '/chat/$conversationId',
    component: function ChatRoute() {
      const { conversationId } = chat.useParams()
      return <Conversation conversationId={conversationId} />
    },
  })
  const promptsRoute = createRoute({ getParentRoute: () => root, path: '/settings/prompts', component: () => <p>Vorlagenliste</p> })
  const mailRoute = createRoute({ getParentRoute: () => root, path: '/mail/$messageId', component: () => <p>Mail</p> })
  const router = createRouter({
    routeTree: root.addChildren([start, chat, promptsRoute, mailRoute]),
    history: createMemoryHistory({ initialEntries: [path] }),
  })
  const rendered = render(<RouterProvider router={router} />)
  return { client, router, unmount: rendered.unmount }
}

/** Keeps the attached skill for follow-ups through its duration menu. */
function keepSkill() {
  fireEvent.click(screen.getByRole('button', { name: de.skills.activeDuration }))
  fireEvent.click(screen.getByRole('menuitemradio', { name: new RegExp(de.skills.durationUntilStopped) }))
}

afterEach(() => {
  cleanup()
  mock.restore()
  window.localStorage.clear()
  globalThis.fetch = originalFetch
  window.matchMedia = originalMatchMedia
  Object.assign(globalThis, { AudioContext: originalAudio.AudioContext, WebSocket: originalAudio.WebSocket, isSecureContext: originalAudio.secure })
  Object.defineProperty(navigator, 'mediaDevices', { value: originalAudio.media, configurable: true })
})

test('voice survives automatic one-turn skill consumption but stops on an explicit skill change', async () => {
  let socket!: { onmessage?: (event: { data: string }) => void }, voiceSocket!: FakeSocket, stopped = 0, played = 0
  class FakeSocket {
    static OPEN = 1
    readyState = 1; bufferedAmount = 0; binaryType = ''
    onopen?: () => void; onclose?: () => void; onmessage?: (event: { data: string }) => void
    constructor(url: string) { if (new URL(url).pathname.endsWith('/transcription')) socket = this; else voiceSocket = this; queueMicrotask(() => this.onopen?.()) }
    send(data: string | ArrayBuffer) { if (typeof data === 'string') { const value = JSON.parse(data); if (value.text) sentBodies.push(value) } } close() { this.readyState = 3; this.onclose?.() }
  }
  class FakeContext {
    sampleRate = 24000; currentTime = 0; destination = {}
    async resume() {} async close() {}
    createMediaStreamSource() { return { connect() {} } }
    createScriptProcessor() { return { connect() {}, disconnect() {}, onaudioprocess: null } }
    createBuffer(_channels: number, length: number) { return { duration: 0, getChannelData: () => new Float32Array(length) } }
    createBufferSource() { return { connect() {}, start() { played++; queueMicrotask(() => this.onended?.()) }, stop() {}, onended: null as (() => void) | null, buffer: null } }
  }
  Object.assign(globalThis, { AudioContext: FakeContext, WebSocket: FakeSocket, isSecureContext: true })
  Object.defineProperty(navigator, 'mediaDevices', { configurable: true, value: { getUserMedia: async () => ({ getTracks: () => [{ stop: () => { stopped++ } }] }) } })
  const { client } = setup({ path: '/chat/c1' })
  spyOn(sdk, 'audioLiveStatus').mockResolvedValue({ data: { available: true } } as never)
  const field = await screen.findByPlaceholderText(de.chat.placeholder)
  fireEvent.change(field, { target: { value: '/daily', selectionStart: 6 } })
  await screen.findByRole('listbox')
  fireEvent.keyDown(field, { key: 'Enter' })
  await screen.findByText(de.skills.activeSkill(dailySkill.name))
  fireEvent.click(await screen.findByLabelText('Sprachmodus starten'))
  await screen.findByText('Zuhören')
  await act(async () => {
    for (const event of [{ type: 'turn.start' }, { type: 'transcription.text.delta', text: 'Hallo' }, { type: 'turn.end' }]) socket.onmessage?.({ data: JSON.stringify(event) })
    await new Promise(resolve => setTimeout(resolve, 510))
  })
  expect(sentBodies[0]?.skill_id).toBe(dailySkill.id)
  await act(async () => { voiceSocket.onmessage?.({ data: JSON.stringify({ event: 'start', conversation_id: 'c1', user_message_id: 'u1', model: 'm1' }) }) })
  await waitFor(() => expect(screen.queryByText(de.skills.activeSkill(dailySkill.name))).toBeNull())
  expect(stopped).toBe(0)
  await act(async () => { for (const event of [{ event: 'voice_audio', audio: 'AAAAPw==' }, { event: 'voice_audio_end' }, { event: 'done', conversation_id: 'c1', message_id: 'a1', stopped: false }]) voiceSocket.onmessage?.({ data: JSON.stringify(event) }) })
  await waitFor(() => expect(played).toBe(1))
  expect(screen.getByLabelText('Sprachmodus beenden')).toBeTruthy()
  fireEvent.change(field, { target: { value: '/daily', selectionStart: 6 } })
  await screen.findByRole('listbox')
  fireEvent.keyDown(field, { key: 'Enter' })
  await waitFor(() => expect(stopped).toBe(1))
  expect(screen.getByLabelText('Sprachmodus starten')).toBeTruthy()
  for (const change of [{ model: 'm2' }, { prompt_revision_id: 'pr-rev-2' }]) {
    fireEvent.click(screen.getByLabelText('Sprachmodus starten'))
    await screen.findByText('Zuhören')
    await act(async () => {
      for (const event of [{ type: 'turn.start' }, { type: 'transcription.text.delta', text: 'Alter Kontext' }, { type: 'turn.end' }]) socket.onmessage?.({ data: JSON.stringify(event) })
      client.setQueryData<ConversationOut[]>(['conversations'], previous => previous?.map(item => ({ ...item, ...change })))
    })
    await waitFor(() => expect(screen.getByLabelText('Sprachmodus starten')).toBeTruthy())
    await act(async () => { await new Promise(resolve => setTimeout(resolve, 510)) })
    expect(sentBodies).toHaveLength(1)
  }
  expect(stopped).toBe(3)
})

test('detectSlashQuery ignores ordinary slash text and strips only the active slash command token', () => {
  for (const plain of ['21/11', 'und/oder', 'https://example.org/a', '/usr/bin', '/ ', 'Termin am 21/11 um 10:00']) {
    expect(detectSlashQuery(plain, plain.length)).toBeNull()
  }

  const startSlash = detectSlashQuery('/', 1)
  expect(startSlash).toEqual({ start: 0, end: 1, query: '', bare: true })

  const inline = detectSlashQuery('Für heute /daily prüfen', 16)
  expect(inline).toEqual({ start: 10, end: 16, query: 'daily', bare: false })
  expect(stripSlashToken('Für heute /daily prüfen', inline!)).toEqual({ nextText: 'Für heute prüfen', nextCursor: 10 })

  const onlyToken = detectSlashQuery('/brief', 6)
  expect(stripSlashToken('/brief', onlyToken!)).toEqual({ nextText: '', nextCursor: 0 })

  const options = buildSlashOptions({
    query: '',
    skills: [disabledSkill, digestSkill, dailySkill],
    prompts: [promptTemplate],
    promptDetails: [promptDetail],
    favoriteIds: [digestSkill.id],
    selectedSkillId: null,
    selectedPromptRevisionId: null,
    busy: false,
    texts: de,
  })
  expect(options.map(item => item.key)).toEqual([
    `skill:${digestSkill.id}`,
    `skill:${dailySkill.id}`,
    `template:${promptTemplate.revision_id}`,
    'template-rev:pr-rev-1',
    'action:manage-templates',
  ])
})

test('the composer has neither a template nor a favorites button; a stored favorite comes first in the / menu and selects without auto-sending', async () => {
  window.localStorage.setItem(SKILL_FAVORITES_STORAGE_KEY, JSON.stringify([digestSkill.id]))
  setup()
  const field = await screen.findByPlaceholderText(de.chat.placeholder)
  expect(screen.queryByRole('button', { name: /Vorlage:/ })).toBeNull()
  // Favorites are managed under Einstellungen → Skills; the composer offers no control for them.
  expect(screen.queryByRole('button', { name: /Favorit/ })).toBeNull()
  expect(screen.queryByRole('button', { name: de.controls.composerOptions })).toBeNull()

  fireEvent.change(field, { target: { value: '/', selectionStart: 1 } })
  const options = await screen.findAllByRole('option')
  expect(options[0]!.textContent).toContain(digestSkill.name)
  expect(options[0]!.textContent).toContain(de.skills.favoriteBadge)
  expect(options[1]!.textContent).not.toContain(de.skills.favoriteBadge)
  fireEvent.click(options[0]!)

  expect(await screen.findByText(de.skills.activeSkill(digestSkill.name))).toBeTruthy()
  expect(screen.getByText(de.skills.activeDuration)).toBeTruthy()
  expect(sentBodies).toHaveLength(0)
  // Choosing a skill never changes the stored favorites.
  expect(JSON.parse(window.localStorage.getItem(SKILL_FAVORITES_STORAGE_KEY) ?? '[]')).toEqual([digestSkill.id])
})

test('slash picker dismisses via Close button and outside pointer tap on touch/mouse', async () => {
  setup()
  const field = await screen.findByPlaceholderText(de.chat.placeholder)
  fireEvent.change(field, { target: { value: '/', selectionStart: 1 } })
  expect(await screen.findByRole('listbox')).toBeTruthy()
  fireEvent.click(screen.getByRole('button', { name: de.shell.close }))
  expect(screen.queryByRole('listbox')).toBeNull()

  fireEvent.change(field, { target: { value: '/daily', selectionStart: 6 } })
  expect(await screen.findByRole('listbox')).toBeTruthy()
  fireEvent.pointerDown(document.body)
  await waitFor(() => expect(screen.queryByRole('listbox')).toBeNull())
})

test('arrow navigation reveals the active option in a long picker and keeps focus in the composer', async () => {
  const skills = Array.from({ length: 24 }, (_, i) => ({
    ...dailySkill, id: `skill-${i}`, slug: `long_${i}`, name: `Long ${String(i).padStart(2, '0')}`,
  }))
  setup({ skills })
  const field = await screen.findByPlaceholderText(de.chat.placeholder)
  field.focus()
  fireEvent.change(field, { target: { value: '/long', selectionStart: 5 } })
  const options = await screen.findAllByRole('option')
  expect(options).toHaveLength(skills.length)
  const first = options[0]!, last = options.at(-1)!
  first.scrollIntoView = mock()
  last.scrollIntoView = mock()
  fireEvent.keyDown(field, { key: 'ArrowUp' })
  expect(field.getAttribute('aria-activedescendant')).toBe(last.id)
  expect(last.scrollIntoView).toHaveBeenCalledWith(expect.objectContaining({ block: 'nearest' }))
  fireEvent.keyDown(field, { key: 'ArrowDown' })
  expect(field.getAttribute('aria-activedescendant')).toBe(first.id)
  expect(first.scrollIntoView).toHaveBeenCalledWith(expect.objectContaining({ block: 'nearest' }))
  expect(document.activeElement).toBe(field)
  fireEvent.keyDown(field, { key: 'Enter' })
  expect(await screen.findByText(de.skills.activeSkill(skills[0]!.name))).toBeTruthy()
  expect(sentBodies).toHaveLength(0)
})

test.each(['skills', 'templates', 'revision'])('the slash picker keeps loaded options usable and retries a failed %s request', async failed => {
  setup()
  const skillError = failed === 'skills'
  const request = failed === 'skills' ? spyOn(sdk, 'skillsList') : failed === 'templates' ? spyOn(sdk, 'promptsList') : spyOn(sdk, 'promptGet')
  request.mockRejectedValue(new Error('synthetic catalogue failure'))
  const errorText = skillError ? de.skills.loadError : de.prompts.error
  const openPicker = () => fireEvent.change(screen.getByRole('combobox'), { target: { value: '/', selectionStart: 1 } })
  await screen.findByPlaceholderText(de.chat.placeholder)
  openPicker()
  const currentTemplate = (name: string) => name.startsWith(promptTemplate.name) && !name.includes(de.prompts.version(1))
  const available = await screen.findByRole('option', { name: skillError ? currentTemplate : new RegExp(dailySkill.name) })
  expect(await screen.findByText(errorText)).toBeTruthy()
  if (failed === 'revision') expect(screen.getByRole('option', { name: currentTemplate })).toBeTruthy()
  expect(screen.queryByRole('option', { name: skillError ? new RegExp(dailySkill.name) : /Version 1/ })).toBeNull()
  fireEvent.click(available)
  expect(await screen.findByText(skillError ? de.prompts.chip(promptTemplate.name) : de.skills.activeSkill(dailySkill.name))).toBeTruthy()

  openPicker()
  const retry = await screen.findByRole('button', { name: de.chat.retry })
  const calls = request.mock.calls.length
  request.mockResolvedValue({ data: skillError ? [dailySkill] : failed === 'templates' ? [promptTemplate] : promptDetail } as never)
  fireEvent.click(retry)
  await waitFor(() => expect(screen.queryByText(errorText)).toBeNull())
  expect(request.mock.calls.length).toBeGreaterThan(calls)
  const restored = await screen.findByRole('option', { name: skillError ? new RegExp(dailySkill.name) : /Version 1/ })
  fireEvent.click(restored)
  expect(await screen.findByText(skillError ? de.skills.activeSkill(dailySkill.name) : /Vorlage: Fristen · Version 1/)).toBeTruthy()
  expect(sentBodies).toHaveLength(0)
})

test('slash picker supports keyboard navigation, empty/unknown handling, dismiss and explicit send', async () => {
  setup()
  const field = await screen.findByPlaceholderText(de.chat.placeholder)

  // Ordinary slash text does not open the menu
  fireEvent.change(field, { target: { value: 'Bitte 21/11 und/oder https://example.org/a prüfen', selectionStart: 47 } })
  expect(screen.queryByRole('listbox')).toBeNull()

  // Unknown /command never sends implicitly and can be dismissed to send plain text
  fireEvent.change(field, { target: { value: '/unknown', selectionStart: 8 } })
  expect(await screen.findByText(de.skills.slashNoMatch('unknown'))).toBeTruthy()
  fireEvent.keyDown(field, { key: 'Enter' })
  expect(sentBodies).toHaveLength(0)
  fireEvent.keyDown(field, { key: 'Escape' })
  expect(screen.queryByRole('listbox')).toBeNull()
  fireEvent.click(screen.getByRole('button', { name: de.controls.send }))
  expect(sentBodies).toHaveLength(1)
  expect(sentBodies[0]!.skill_id).toBeUndefined()
  expect(sentBodies[0]!.text).toBe('/unknown')
})

test('slash keyboard selection picks second skill, keeps typed prefix text, expands steps, and clears after single turn', async () => {
  setup()
  const field = await screen.findByPlaceholderText(de.chat.placeholder)
  fireEvent.change(field, { target: { value: 'Bitte prüfen /', selectionStart: 14 } })
  expect(await screen.findByRole('listbox')).toBeTruthy()

  // Move down to template/second skill and back up to Tagesbriefing (index 1) and select with Enter
  fireEvent.keyDown(field, { key: 'ArrowDown' })
  fireEvent.keyDown(field, { key: 'ArrowDown' })
  fireEvent.keyDown(field, { key: 'ArrowUp' })
  fireEvent.keyDown(field, { key: 'Enter' })

  expect(sentBodies).toHaveLength(0)
  expect(await screen.findByText(de.skills.activeSkill(dailySkill.name))).toBeTruthy()
  expect((field as HTMLTextAreaElement).value).toBe('Bitte prüfen ')

  fireEvent.click(screen.getByRole('button', { name: de.skills.showSteps(1) }))
  expect(screen.getByText('Tagesdaten sammeln')).toBeTruthy()

  fireEvent.click(screen.getByRole('button', { name: de.controls.send }))
  expect(sentBodies[0]!.skill_id).toBe(dailySkill.id)
  expect(sentBodies[0]!.skill_revision_id).toBe(dailySkill.revision_id)

  await act(async () => {
    emitFrame({ event: 'start', conversation_id: 'c1', user_message_id: 'u1', model: 'm1' })
    emitFrame({ event: 'done', conversation_id: 'c1', message_id: 'a1' })
  })
  // Single-turn default resets immediately upon turn start, leaving conversation without implicit skill carryover
  await waitFor(() => expect(screen.queryByText(de.skills.activeSkill(dailySkill.name))).toBeNull())
})

test('sticky persistence keeps active skill across follow-up clarifying turns until explicitly ended', async () => {
  setup()
  const field = await screen.findByPlaceholderText(de.chat.placeholder)
  fireEvent.change(field, { target: { value: '/daily', selectionStart: 6 } })
  fireEvent.click(await screen.findByRole('option', { name: new RegExp(dailySkill.name) }))

  await screen.findByRole('button', { name: de.skills.activeDuration })
  keepSkill()
  expect(screen.getByRole('button', { name: de.skills.durationUntilStopped })).toBeTruthy()

  const activeField = screen.getByPlaceholderText(de.skills.placeholderWithSkill(dailySkill.name))
  fireEvent.change(activeField, { target: { value: 'Gib mir das Briefing', selectionStart: 20 } })
  fireEvent.click(screen.getByRole('button', { name: de.controls.send }))

  await act(async () => {
    emitFrame({ event: 'start', conversation_id: 'c1', user_message_id: 'u1', model: 'm1' })
    emitFrame({ event: 'done', conversation_id: 'c1', message_id: 'a1' })
  })

  // Navigated to /chat/c1 and sticky skill stays visible and endable for clarifying follow-up questions
  expect(await screen.findByText(de.skills.activeSkill(dailySkill.name))).toBeTruthy()
  expect(screen.getByText(de.skills.durationUntilStopped)).toBeTruthy()

  const followupField = screen.getByPlaceholderText(de.skills.placeholderWithSkill(dailySkill.name))
  fireEvent.change(followupField, { target: { value: 'Ja, inklusive Kalender', selectionStart: 22 } })
  fireEvent.click(screen.getByRole('button', { name: de.controls.send }))
  expect(sentBodies).toHaveLength(2)
  expect(sentBodies[1]!.skill_id).toBe(dailySkill.id)
  expect(sentBodies[1]!.skill_revision_id).toBe(dailySkill.revision_id)

  await act(async () => {
    emitFrame({ event: 'start', conversation_id: 'c1', user_message_id: 'u2', model: 'm1' })
    emitFrame({ event: 'done', conversation_id: 'c1', message_id: 'a2' })
  })

  // Explicit end resets cleanly so next turn carries no skill_id
  fireEvent.click(await screen.findByRole('button', { name: de.skills.endSkill }))
  expect(screen.queryByText(de.skills.activeSkill(dailySkill.name))).toBeNull()

  const plainField = screen.getByPlaceholderText(de.chat.placeholder)
  fireEvent.change(plainField, { target: { value: 'Normale Frage danach', selectionStart: 20 } })
  fireEvent.click(screen.getByRole('button', { name: de.controls.send }))
  expect(sentBodies).toHaveLength(3)
  expect(sentBodies[2]!.skill_id).toBeUndefined()
})

test.each(['suggestion', 'mail reference'])('a %s sends the conversation’s exact skill until the owner ends it', async action => {
  const { router } = setup({ path: '/?about=mail1' })
  const mailField = await screen.findByPlaceholderText(de.inbox.mailQuestionPlaceholder)
  fireEvent.change(mailField, { target: { value: '/postfach', selectionStart: 9 } })
  fireEvent.click(await screen.findByRole('option', { name: new RegExp(digestSkill.name) }))
  await act(() => router.navigate({ to: '/' }))
  const field = await screen.findByPlaceholderText(de.chat.placeholder)
  fireEvent.change(field, { target: { value: '/daily', selectionStart: 6 } })
  fireEvent.click(await screen.findByRole('option', { name: new RegExp(dailySkill.name) }))
  keepSkill()
  fireEvent.change(field, { target: { value: 'Briefing' } })
  fireEvent.click(screen.getByRole('button', { name: de.controls.send }))

  const suggestion = 'Morgen Fälliges zeigen'
  const mail = { id: 'mail1', account_id: 'a', color_index: 0, sender_name: 'Anna', subject: 'Anfrage', snippet: '', is_flagged: false, internal_date: null, deadline: null }
  const finish = (turn: number) => act(async () => {
    emitFrame({ event: 'start', conversation_id: 'c1', user_message_id: `u${turn}`, model: 'm1' })
    emitFrame({ event: 'suggestions', items: [suggestion] })
    emitFrame({ event: 'mails', mails: [mail] })
    emitFrame({ event: 'done', conversation_id: 'c1', message_id: `a${turn}` })
  })
  const label = action === 'suggestion' ? suggestion : de.mail.draftReply
  await finish(1)
  expect(await screen.findByText(de.skills.durationUntilStopped)).toBeTruthy()
  fireEvent.click(await screen.findByRole('button', { name: label }))
  expect(sentBodies).toHaveLength(2)
  expect(sentBodies[1]).toMatchObject({ conversation_id: 'c1', expected_mail_scope_version: 7, text: action === 'suggestion' ? suggestion : de.mail.draftPrompt })
  expect(sentBodies[1]!.context_message_id).toBe(action === 'suggestion' ? undefined : mail.id)
  expect(sentBodies[1]).toMatchObject({ skill_id: dailySkill.id, skill_revision_id: dailySkill.revision_id })

  await finish(2)
  fireEvent.click(screen.getByRole('button', { name: de.skills.endSkill }))
  if (action === 'suggestion') {
    // Ending the skill takes its chips with it; they never run without the tools they need.
    await waitFor(() => expect(screen.queryByRole('button', { name: label })).toBeNull())
  } else {
    fireEvent.click(await screen.findByRole('button', { name: label }))
    expect(sentBodies).toHaveLength(3)
    expect(sentBodies[2]!.skill_id).toBeUndefined()
    expect(sentBodies[2]!.skill_revision_id).toBeUndefined()
  }
  await act(() => router.navigate({ to: '/', search: { about: 'mail1' } }))
  expect(await screen.findByText(de.skills.activeSkill(digestSkill.name))).toBeTruthy()
})

test('a live chip after a one-turn skill keeps that skill and its tools', async () => {
  setup()
  const field = await screen.findByPlaceholderText(de.chat.placeholder)
  fireEvent.change(field, { target: { value: '/daily', selectionStart: 6 } })
  fireEvent.click(await screen.findByRole('option', { name: new RegExp(dailySkill.name) }))
  fireEvent.change(field, { target: { value: 'Briefing' } })
  fireEvent.click(screen.getByRole('button', { name: de.controls.send }))
  const suggestion = 'Morgen Fälliges zeigen'
  await act(async () => {
    emitFrame({ event: 'start', conversation_id: 'c1', user_message_id: 'u1', model: 'm1' })
    emitFrame({ event: 'suggestions', items: [suggestion] })
    emitFrame({ event: 'done', conversation_id: 'c1', message_id: 'a1' })
  })
  fireEvent.click(await screen.findByRole('button', { name: suggestion }))
  expect(sentBodies).toHaveLength(2)
  expect(sentBodies[1]).toMatchObject({ skill_id: dailySkill.id, skill_revision_id: dailySkill.revision_id })
  await act(async () => {
    emitFrame({ event: 'start', conversation_id: 'c1', user_message_id: 'u2', model: 'm1' })
    emitFrame({ event: 'suggestions', items: [suggestion] })
    emitFrame({ event: 'done', conversation_id: 'c1', message_id: 'a2' })
  })
  fireEvent.click(await screen.findByRole('button', { name: suggestion }))
  expect(sentBodies).toHaveLength(3)
  expect(sentBodies[2]).toMatchObject({ skill_id: dailySkill.id, skill_revision_id: dailySkill.revision_id })
})

test.each(['home', 'conversation'])('context_revoked clears only the sticky skill used in the turn from %s', async origin => {
  const { router } = setup({ path: '/?about=mail1' })
  const home = { to: '/' } as const
  const conversation = { to: '/chat/$conversationId', params: { conversationId: 'c1' } } as const
  const fromHome = origin === 'home'
  const other = fromHome ? conversation : home
  const targetId = fromHome ? 'c2' : 'c1'
  async function choose(placeholder: string, command: string, skill: SkillOut) {
    const field = await screen.findByPlaceholderText(placeholder)
    fireEvent.change(field, { target: { value: command, selectionStart: command.length } })
    fireEvent.click(await screen.findByRole('option', { name: new RegExp(skill.name) }))
  }

  await choose(de.inbox.mailQuestionPlaceholder, '/postfach', digestSkill)
  await act(() => router.navigate(other))
  await choose(de.chat.placeholder, '/daily', dailySkill)
  await act(() => router.navigate(fromHome ? home : conversation))
  await choose(de.chat.placeholder, '/daily', dailySkill)
  keepSkill()
  fireEvent.change(screen.getByPlaceholderText(de.skills.placeholderWithSkill(dailySkill.name)), { target: { value: 'Briefing' } })
  fireEvent.click(screen.getByRole('button', { name: de.controls.send }))
  expect(sentBodies[0]).toMatchObject({ skill_id: dailySkill.id, skill_revision_id: dailySkill.revision_id })
  expect(sentBodies[0]?.conversation_id).toBe(fromHome ? undefined : targetId)

  await act(async () => {
    emitFrame({ event: 'start', conversation_id: targetId, user_message_id: 'u1', model: 'm1' })
    emitFrame({ event: 'delta', text: 'Angefangen' })
  })
  await waitFor(() => expect(router.state.location.pathname).toBe(`/chat/${targetId}`))
  expect(await screen.findByText(de.skills.durationUntilStopped)).toBeTruthy()
  spyOn(sdk, 'skillsList').mockResolvedValue({ data: [{ ...dailySkill, status: 'disabled' }, digestSkill] } as never)
  await act(async () => { emitFrame({ event: 'error', code: 'context_revoked' }) })
  expect(await screen.findByText(de.errors.context_revoked)).toBeTruthy()
  expect(screen.queryByText(de.skills.activeSkill(dailySkill.name))).toBeNull()
  expect(screen.queryByText(de.skills.unavailableSelection)).toBeNull()

  await act(() => router.navigate(other))
  expect(await screen.findByText(de.skills.activeSkill(dailySkill.name))).toBeTruthy()
  await act(() => router.navigate({ to: '/', search: { about: 'mail1' } }))
  expect(await screen.findByText(de.skills.activeSkill(digestSkill.name))).toBeTruthy()
})

test('quick action and mail-context route both forward an explicitly selected skill', async () => {
  setup()
  const field = await screen.findByPlaceholderText(de.chat.placeholder)
  fireEvent.change(field, { target: { value: '/daily', selectionStart: 6 } })
  fireEvent.click(await screen.findByRole('option', { name: new RegExp(dailySkill.name) }))
  fireEvent.click(screen.getByText(de.quickActions.dueToday.title))
  expect(sentBodies).toHaveLength(1)
  expect(sentBodies[0]!.skill_id).toBe(dailySkill.id)
  expect(sentBodies[0]!.skill_revision_id).toBe(dailySkill.revision_id)
})

test('templates and older revisions combine cleanly with skills and mail-about route', async () => {
  setup({ path: '/?about=mail1' })
  const field = await screen.findByPlaceholderText(de.inbox.mailQuestionPlaceholder)
  fireEvent.change(field, { target: { value: '/Fristen', selectionStart: 8 } })
  fireEvent.click(await screen.findByRole('option', { name: /Version 1/ }))
  expect(await screen.findByText(/Vorlage: Fristen · Version 1/)).toBeTruthy()
  expect(await screen.findByRole('button', { name: de.prompts.adopt })).toBeTruthy()

  fireEvent.change(field, { target: { value: '/', selectionStart: 1 } })
  expect(await screen.findByRole('listbox')).toBeTruthy()
  fireEvent.click(await screen.findByRole('option', { name: new RegExp(digestSkill.name) }))
  expect(await screen.findByText(de.skills.activeSkill(digestSkill.name))).toBeTruthy()

  const activeField = screen.getByPlaceholderText(de.skills.placeholderWithSkill(digestSkill.name))
  fireEvent.change(activeField, { target: { value: 'Zusammenfassen', selectionStart: 14 } })
  fireEvent.click(screen.getByRole('button', { name: de.controls.send }))
  expect(sentBodies).toHaveLength(1)
  expect(sentBodies[0]).toMatchObject({
    context_message_id: 'mail1',
    prompt_revision_id: 'pr-rev-1',
    skill_id: digestSkill.id,
    skill_revision_id: digestSkill.revision_id,
  })
})

test('historical skill provenance badge never breaks model label and revoked skill blocks confirmation', async () => {
  const revokedSkillContext = {
    id: 'ctx-sk-1',
    app_prompt_version: '15',
    mail_scope_version: 7,
    account_scope_json: JSON.stringify({ selection: null, account_ids: ['a'] }),
    prompt_revision_id: null,
    prompt_hash: null,
    preference_revision_id: null,
    preferences_enabled: false,
    skill_id: dailySkill.id,
    skill_revision_id: dailySkill.revision_id,
    skill_hash: dailySkill.content_hash,
    revoked: true,
  }
  const msgAssistant: ChatMessageOut = {
    id: 'a-skill',
    conversation_id: 'c1',
    role: 'assistant',
    content: 'Hier ist das Tagesbriefing.',
    created_at: '',
    extras: {
      model: 'm1',
      skill: { id: dailySkill.id, slug: dailySkill.slug, origin: 'builtin', revision_id: dailySkill.revision_id, version: dailySkill.version },
    },
    proposal: null,
    proposal_status: '',
    stopped: false,
    context: revokedSkillContext,
    tool_name: '',
  }
  const msgProposal: ChatMessageOut = {
    id: 'p-skill',
    conversation_id: 'c1',
    role: 'proposal',
    content: '',
    created_at: '',
    extras: {},
    proposal_status: 'pending',
    stopped: false,
    context: revokedSkillContext,
    tool_name: '',
    proposal: {
      kind: 'task',
      reason: 'Abhaken',
      items: [],
      task: {
        action: 'complete',
        title: 'Abnahme',
        series_id: 's1',
        occurrence_id: 'o1',
        expected_version: 1,
        expected_occurrence_version: 1,
      },
    } as unknown as ChatMessageOut['proposal'],
  }

  setup({ path: '/chat/c1', history: [msgAssistant, msgProposal] })
  expect(await screen.findByText(`Skill: ${dailySkill.name} · Version 2`)).toBeTruthy()
  expect(screen.queryByText(/· v2/)).toBeNull()
  expect(document.querySelector('.le-msg-ai small')?.textContent).toBe('Small')
  expect(screen.getByText(de.skills.revoked)).toBeTruthy()
  expect(screen.getByText(de.skills.cancelOnly)).toBeTruthy()
  expect(screen.queryByRole('button', { name: de.taskChat.confirm })).toBeNull()
})

test('skill_disabled refusal clears stale selection and renders English labels cleanly', async () => {
  setup({ locale: 'en' })
  globalThis.fetch = (() => Promise.resolve(Response.json({ detail: { code: 'skill_disabled' } }, { status: 409 }))) as unknown as typeof fetch
  const field = await screen.findByPlaceholderText(en.chat.placeholder)
  fireEvent.change(field, { target: { value: '/daily', selectionStart: 6 } })
  fireEvent.click(await screen.findByRole('option', { name: new RegExp(en.skills.builtin.daily_briefing.name) }))
  expect(await screen.findByText(en.skills.activeDuration)).toBeTruthy()

  const activeField = screen.getByPlaceholderText(en.skills.placeholderWithSkill(en.skills.builtin.daily_briefing.name))
  fireEvent.change(activeField, { target: { value: 'Run briefing', selectionStart: 12 } })
  fireEvent.click(screen.getByRole('button', { name: en.controls.send }))

  expect(await screen.findByText(en.errors.skill_disabled)).toBeTruthy()
  expect(screen.queryByRole('button', { name: en.chat.retry })).toBeNull()
  expect(screen.queryByText(en.skills.activeSkill(en.skills.builtin.daily_briefing.name))).toBeNull()
})

test('actively selected skill warns and can be removed when disabled, and conversation restart clears it', async () => {
  const { client } = setup({ path: '/chat/c1' })
  const field = await screen.findByPlaceholderText(de.chat.placeholder)
  fireEvent.change(field, { target: { value: '/daily', selectionStart: 6 } })
  fireEvent.click(await screen.findByRole('option', { name: new RegExp(dailySkill.name) }))
  expect(await screen.findByText(de.skills.activeSkill(dailySkill.name))).toBeTruthy()

  // Simulate skill becoming disabled while active in the composer
  act(() => {
    client.setQueryData(['skills'], [{ ...dailySkill, status: 'disabled' }, digestSkill])
  })
  expect(await screen.findByText(de.skills.unavailableSelection)).toBeTruthy()
  fireEvent.click(screen.getAllByRole('button', { name: de.skills.removeSelection }).at(-1)!)
  expect(screen.queryByText(de.skills.activeSkill(dailySkill.name))).toBeNull()

  // Re-select on conversation, then click + Neue Unterhaltung: selection is cleared across restart
  const plainField = await screen.findByPlaceholderText(de.chat.placeholder)
  fireEvent.change(plainField, { target: { value: '/postfach', selectionStart: 9 } })
  fireEvent.click(await screen.findByRole('option', { name: new RegExp(digestSkill.name) }))
  expect(await screen.findByText(de.skills.activeSkill(digestSkill.name))).toBeTruthy()

  fireEvent.click(screen.getByRole('button', { name: de.shell.newConversation }))
  expect(await screen.findByText(de.chat.greetingFirst)).toBeTruthy()
  expect(screen.queryByText(de.skills.activeSkill(digestSkill.name))).toBeNull()
})

test('the skill creator is only a slash action, hidden while active, and built-in names are localized by slug', () => {
  const build = (overrides: Partial<Parameters<typeof buildSlashOptions>[0]> = {}) => buildSlashOptions({
    query: '', skills: [creatorSkill, dailySkill, digestSkill], prompts: [], promptDetails: [], favoriteIds: [creatorSkill.id],
    selectedSkillId: null, selectedPromptRevisionId: null, busy: false, texts: de, ...overrides,
  })
  const has = (options: ReturnType<typeof buildSlashOptions>) => options.some(option => option.kind === 'create-skill')
  const options = build()
  expect(options.some(option => option.kind === 'skill' && option.skill.id === creatorSkill.id)).toBe(false)
  const action = options.find(option => option.kind === 'create-skill')
  expect(action).toMatchObject({ group: 'actions', label: de.skills.builtin.skill_creator.name, hint: de.skills.createSkillHint, disabled: false })
  for (const query of ['neu', 'erstellen', 'skill_creator']) expect(has(build({ query }))).toBe(true)
  expect(has(build({ query: 'postfach' }))).toBe(false)
  expect(has(build({ selectedSkillId: creatorSkill.id }))).toBe(false)
  expect(has(build({ skills: [{ ...creatorSkill, status: 'disabled' }, dailySkill] }))).toBe(false)

  const english = build({ texts: en })
  expect(has(build({ texts: en, query: 'create' }))).toBe(true)
  // Keywords and the action name match in either language, whatever the app language.
  for (const query of ['create', 'new', 'add']) expect(has(build({ query }))).toBe(true)
  for (const query of ['erstellen', 'neu', 'anlegen']) expect(has(build({ texts: en, query }))).toBe(true)
  expect(has(build({ texts: en, query: 'postfach' }))).toBe(false)
  expect(english.find(option => option.kind === 'create-skill')?.label).toBe(en.skills.builtin.skill_creator.name)
  expect(english.find(option => option.kind === 'skill' && option.skill.id === dailySkill.id)).toMatchObject({ label: en.skills.builtin.daily_briefing.name, hint: en.skills.builtin.daily_briefing.description })
  expect(english.find(option => option.kind === 'skill' && option.skill.id === digestSkill.id)?.label).toBe(digestSkill.name)
  // A custom skill never takes a built-in display name.
  expect(build({ texts: en, skills: [{ ...digestSkill, slug: 'daily_briefing' }] }).find(option => option.kind === 'skill')?.label).toBe(digestSkill.name)
})

test('creating a skill starts a fresh conversation that keeps the creator until it is ended', async () => {
  const { router } = setup({ path: '/chat/c1', skills: [creatorSkill, dailySkill, digestSkill] })
  const field = await screen.findByPlaceholderText(de.chat.placeholder)
  fireEvent.change(field, { target: { value: 'Wochenbericht /erstellen', selectionStart: 24 } })
  const action = await screen.findByRole('option', { name: new RegExp(de.skills.createSkillHint) })
  // The consequence of the action wraps rather than being cut off.
  expect(action.querySelector('.le-menu-meta--wrap')?.textContent).toBe(de.skills.createSkillHint)
  fireEvent.click(action)

  await waitFor(() => expect(router.state.location.pathname).toBe('/'))
  const creatorField = await screen.findByPlaceholderText(de.skills.creatorPlaceholder) as HTMLTextAreaElement
  expect(creatorField.value).toBe('Wochenbericht ')
  expect(screen.getByText(de.skills.builtin.skill_creator.name)).toBeTruthy()
  // The creator row holds only its name, the short note and the end button: no duration or steps controls.
  expect(screen.getByText(de.skills.creatorNote)).toBeTruthy()
  expect(screen.getByRole('button', { name: de.skills.endSkill })).toBeTruthy()
  expect(screen.queryByRole('button', { name: de.skills.activeDuration })).toBeNull()
  expect(screen.queryByRole('button', { name: de.skills.durationUntilStopped })).toBeNull()
  expect(screen.queryByRole('button', { name: de.skills.showSteps(1) })).toBeNull()
  expect(sentBodies).toHaveLength(0)

  fireEvent.click(screen.getByRole('button', { name: de.controls.send }))
  expect(sentBodies[0]).toMatchObject({ text: 'Wochenbericht ', skill_id: creatorSkill.id, skill_revision_id: creatorSkill.revision_id })
  expect(sentBodies[0]!.conversation_id).toBeUndefined()
  await act(async () => {
    emitFrame({ event: 'start', conversation_id: 'c2', user_message_id: 'u1', model: 'm1' })
    emitFrame({ event: 'done', conversation_id: 'c2', message_id: 'a1' })
  })
  await waitFor(() => expect(router.state.location.pathname).toBe('/chat/c2'))
  expect(await screen.findByPlaceholderText(de.skills.creatorPlaceholder)).toBeTruthy()
  fireEvent.click(screen.getByRole('button', { name: de.skills.endSkill }))
  expect(await screen.findByPlaceholderText(de.chat.placeholder)).toBeTruthy()
  expect(screen.queryByText(de.skills.creatorNote)).toBeNull()
})

test('built-in steps are localized by slug and step ID, while other steps show as stored', async () => {
  const daily: SkillOut = { ...dailySkill, workflow_steps: [
    { id: 'collect_agenda', title: 'Domänendaten einsammeln', description: 'Synthetische Serverbeschreibung.', tool_names: ['collect_daily_briefing'] },
    { id: 'synthetic_step', title: 'Eigener Schritt', description: 'Wie gespeichert.', tool_names: [] },
  ] }
  setup({ locale: 'en', skills: [daily, digestSkill] })
  const field = await screen.findByPlaceholderText(en.chat.placeholder)
  fireEvent.change(field, { target: { value: '/daily', selectionStart: 6 } })
  const option = await screen.findByRole('option', { name: new RegExp(en.skills.builtin.daily_briefing.name) })
  // A skill's hint keeps the single-line style.
  expect(option.querySelector('.le-menu-meta--wrap')).toBeNull()
  fireEvent.click(option)
  fireEvent.click(await screen.findByRole('button', { name: en.skills.showSteps(2) }))
  const localized = en.skills.builtin.daily_briefing.steps.collect_agenda
  expect(screen.getByText(localized.title)).toBeTruthy()
  expect(screen.getByText(`: ${localized.description}`, { exact: false })).toBeTruthy()
  expect(screen.queryByText('Domänendaten einsammeln')).toBeNull()
  expect(screen.getByText('Eigener Schritt')).toBeTruthy()

  // A custom skill reusing a built-in slug or step ID never takes the built-in text.
  const stored = { id: 'collect_agenda', title: 'Eigene Sammlung', description: 'Bleibt wie gespeichert.' }
  expect(skillStep({ ...digestSkill, slug: 'daily_briefing' }, stored, en)).toEqual({ title: stored.title, description: stored.description })
  expect(skillStep(daily, stored, de)).toEqual(de.skills.builtin.daily_briefing.steps.collect_agenda)
  expect(skillStep(creatorSkill, { ...stored, id: 'clarify_purpose' }, en)).toEqual({ title: stored.title, description: stored.description })
})

test('an attached skill and template each take one row, the duration note is a lasting description and steps keep their label', async () => {
  setup()
  const field = await screen.findByPlaceholderText(de.chat.placeholder)
  fireEvent.change(field, { target: { value: '/Fristen', selectionStart: 8 } })
  // The older revision of the template matches the same query, so the name rules it out.
  fireEvent.click(await screen.findByRole('option', { name: new RegExp(`^${promptTemplate.name}(?!.*${de.prompts.version(1)})`) }))
  const template = (await screen.findByText(de.prompts.chip(promptTemplate.name))).closest('.le-composer-active-row') as HTMLElement
  expect(within(template).getByText(de.prompts.durationNew)).toBeTruthy()
  expect(within(template).getByRole('button', { name: de.prompts.clearSelection }).closest('.le-composer-active-close')).toBeTruthy()

  fireEvent.change(field, { target: { value: '/daily', selectionStart: 6 } })
  fireEvent.click(await screen.findByRole('option', { name: new RegExp(dailySkill.name) }))
  const row = (await screen.findByText(de.skills.activeSkill(dailySkill.name))).closest('.le-composer-active-row') as HTMLElement
  const duration = within(row).getByRole('button', { name: de.skills.activeDuration })
  const steps = within(row).getByRole('button', { name: de.skills.showSteps(1) })
  expect(within(row).getByRole('button', { name: de.skills.removeSelection }).closest('.le-composer-active-close')).toBeTruthy()
  // The note no longer takes its own row; it describes the duration control instead.
  const banner = row.closest('.le-composer-active') as HTMLElement
  expect(within(banner).queryByText(de.skills.activeScopeNote, { selector: ':not(.le-sr)' })).toBeNull()
  const description = () => document.getElementById(duration.getAttribute('aria-describedby') ?? '')?.textContent
  expect(description()).toBe(de.skills.activeScopeNote)

  // Hovering shows the same note as a tooltip without announcing it a second time.
  fireEvent.mouseEnter(duration)
  expect((await screen.findByRole('tooltip')).textContent).toBe(de.skills.activeScopeNote)
  expect(duration.getAttribute('aria-describedby')?.split(' ')).toHaveLength(1)
  fireEvent.mouseLeave(duration)

  fireEvent.click(duration)
  const choices = screen.getAllByRole('menuitemradio')
  expect(choices.map(item => item.getAttribute('aria-checked'))).toEqual(['true', 'false'])
  expect(choices[0]!.textContent).toContain(de.skills.durationTurnHint)
  expect(choices[1]!.textContent).toContain(de.skills.durationStickyHint)
  fireEvent.click(choices[1]!)
  const sticky = within(row).getByRole('button', { name: de.skills.durationUntilStopped })
  expect(document.getElementById(sticky.getAttribute('aria-describedby') ?? '')?.textContent).toBe(de.skills.activeStickyNote)
  expect(within(row).getByRole('button', { name: de.skills.endSkill })).toBeTruthy()

  // The steps chip keeps its label; its state and target are announced instead.
  expect(steps.getAttribute('aria-expanded')).toBe('false')
  const user = userEvent.setup()
  act(() => steps.focus())
  expect(document.activeElement).toBe(steps)
  await user.keyboard('{Enter}')
  expect(steps.getAttribute('aria-label')).toBe(de.skills.showSteps(1))
  expect(steps.querySelector('.le-steps-full')?.textContent).toBe(de.skills.showSteps(1))
  expect(steps.querySelector('.le-steps-short')?.textContent).toBe('1')
  expect(steps.getAttribute('aria-expanded')).toBe('true')
  expect(document.getElementById(steps.getAttribute('aria-controls') ?? '')?.textContent).toContain(dailySkill.workflow_steps[0]!.title)
  await user.keyboard(' ')
  expect(steps.getAttribute('aria-expanded')).toBe('false')
  expect(steps.getAttribute('aria-controls')).toBeNull()
  expect(screen.queryByText(dailySkill.workflow_steps[0]!.title)).toBeNull()
})

test('on phones the x stays beside the tag and the banner chips are tightened so both fit the second row', () => {
  const css = readFileSync(new URL('./composer-skills.css', import.meta.url), 'utf8')
  const phone = css.match(/@media \(max-width: 639px\) \{([\s\S]*?)\n\}/u)?.[1] ?? ''
  const rule = (body: string, selector: string) => body.match(new RegExp(`${selector.replaceAll('.', '\\.')} \\{([^}]*)\\}`, 'u'))?.[1] ?? ''
  expect(rule(phone, '.le-composer-active-row')).toContain(`grid-template-areas: 'tag close' 'actions actions'`)
  const chips = rule(phone, '.le-composer-active-actions .le-chip')
  expect(chips).toContain('gap: var(--space-1)')
  expect(chips).toContain('padding-inline: var(--space-2)')
  // Wider screens keep the default chip spacing.
  expect(rule(css.replace(phone, ''), '.le-composer-active-actions .le-chip')).toBe('')
})

// Measured in a browser with the seed data (#163): body text takes about 6 to 7 px per character; a
// 320 px phone field holds 146 px and a 375 px banner row 293 px. These budgets keep the compact
// placeholder on one line and the sticky duration chip beside „3 Schritte“ without truncating either.
test.each([['de', de], ['en', en]] as const)('phone-sized skill labels stay within their measured budgets (%s)', (_locale, texts) => {
  for (const placeholder of [texts.skills.compactPlaceholder, texts.skills.creatorCompactPlaceholder]) expect(placeholder.length).toBeLessThanOrEqual(20)
  expect(texts.skills.durationUntilStopped.length + texts.skills.showSteps(3).length).toBeLessThanOrEqual(30)
})

// Below 375 px the steps chip shows the list icon and the count; a two-digit count ("12") measured
// 70.9 px in Chromium (Plus Jakarta Sans 600 at 13 px, ~6.5 px/char). The measured actions row holds
// 238 px at 320 px and 278 px at 360 px. Derive chip padding, border, and gaps from the stylesheets
// so CSS spacing changes are caught alongside label growth.
const CHAR_PX = 6.5
const TWO_DIGIT_STEPS_MEASURED_PX = 70.9

type CssRule = { selector: string; declarations: [string, string][]; maxWidth: number }

function splitSelectors(header: string): string[] {
  const selectors: string[] = []
  let depth = 0
  let start = 0
  for (let i = 0; i < header.length; i++) {
    const ch = header[i]
    if (ch === '(') depth++
    else if (ch === ')') depth = Math.max(0, depth - 1)
    else if (ch === ',' && depth === 0) {
      selectors.push(header.slice(start, i))
      start = i + 1
    }
  }
  selectors.push(header.slice(start))
  return selectors.map(s => s.trim().replace(/\s+/gu, ' ')).filter(Boolean)
}

function parseCssRules(css: string, maxWidth = Number.POSITIVE_INFINITY): CssRule[] {
  const clean = css.replace(/\/\*[\s\S]*?\*\//gu, '')
  const rules: CssRule[] = []
  let index = 0
  while (index < clean.length) {
    const open = clean.indexOf('{', index)
    if (open === -1) break
    const semi = clean.indexOf(';', index)
    if (semi !== -1 && semi < open) {
      index = semi + 1
      continue
    }
    const header = clean.slice(index, open).trim()
    let depth = 1
    let close = open + 1
    while (close < clean.length && depth > 0) {
      if (clean[close] === '{') depth++
      else if (clean[close] === '}') depth--
      close++
    }
    const body = clean.slice(open + 1, close - 1)
    index = close
    if (!header) continue
    if (header.startsWith('@media')) {
      const mediaMax = header.match(/^@media\s*\(\s*max-width:\s*(\d+(?:\.\d+)?)px\s*\)$/u)
      if (mediaMax) rules.push(...parseCssRules(body, Math.min(maxWidth, Number(mediaMax[1]))))
      continue
    }
    if (header.startsWith('@')) continue
    const declarations: [string, string][] = []
    for (const part of body.split(';')) {
      const colon = part.indexOf(':')
      if (colon === -1) continue
      const property = part.slice(0, colon).trim().toLowerCase()
      const value = part.slice(colon + 1).trim()
      if (property && value) declarations.push([property, value])
    }
    for (const selector of splitSelectors(header)) {
      rules.push({ selector, declarations, maxWidth })
    }
  }
  return rules
}

function readCompactBannerGeometry({
  viewport = 320,
  tokens = readFileSync(new URL('../styles/tokens.css', import.meta.url), 'utf8'),
  ds = readFileSync(new URL('../styles/ds.css', import.meta.url), 'utf8'),
  skills = readFileSync(new URL('./composer-skills.css', import.meta.url), 'utf8'),
}: {
  viewport?: number
  tokens?: string
  ds?: string
  skills?: string
} = {}) {
  const tokenValues = new Map<string, number>()
  for (const [, name, value] of tokens.replace(/\/\*[\s\S]*?\*\//gu, '').matchAll(/(--[a-z0-9-]+):\s*(\d+(?:\.\d+)?)px\b/gu)) {
    tokenValues.set(name!, Number(value))
  }
  const resolvePx = (raw: string) => {
    const value = raw.trim()
    if (value === '0') return 0
    const literal = value.match(/^(\d+(?:\.\d+)?)px$/u)
    if (literal) return Number(literal[1])
    const token = value.match(/^var\(\s*(--[a-z0-9-]+)\s*\)$/u)
    const resolved = token ? tokenValues.get(token[1]!) : undefined
    expect(resolved !== undefined && Number.isFinite(resolved)).toBe(true)
    return resolved!
  }
  const cssValues = (raw: string) => raw.match(/var\([^)]*\)|\S+/gu) ?? []
  const parseBorderWidth = (parts: string[]) => {
    if (parts.includes('none')) return 0
    const widthToken = parts.find(part => /^(?:0|\d+(?:\.\d+)?px|var\(\s*--[a-z0-9-]+\s*\))$/u.test(part))
    return widthToken ? resolvePx(widthToken) : undefined
  }

  const dsRules = parseCssRules(ds).filter(rule => rule.maxWidth >= viewport)
  const allSkillsRules = parseCssRules(skills)
  const narrowRule = allSkillsRules.find(
    rule =>
      Number.isFinite(rule.maxWidth) &&
      (rule.selector === '.le-composer-active-actions .le-steps-full' || rule.selector === '.le-steps-full') &&
      rule.declarations.some(([prop, val]) => prop === 'display' && val === 'none'),
  )
  expect(narrowRule).toBeDefined()
  const compactMaxWidth = narrowRule!.maxWidth
  const skillsRules = allSkillsRules.filter(rule => rule.maxWidth >= viewport)

  const iconSmDecl = dsRules
    .filter(rule => rule.selector === '.le-ico--sm')
    .flatMap(rule => rule.declarations)
    .filter(([prop]) => prop === 'width')
    .at(-1)
  expect(iconSmDecl).toBeDefined()
  const iconSm = resolvePx(iconSmDecl![1])

  const chipSelectors = new Set([
    '.le-composer-active-actions .le-chip',
    '.le-composer-active-actions > .le-chip',
    '.le-composer-active-actions .le-chip--quiet',
    '.le-composer-active-actions .le-chip.le-chip--quiet',
  ])
  const chipDecls = [
    ...dsRules.filter(rule => rule.selector === '.le-chip'),
    ...dsRules.filter(rule => rule.selector === '.le-chip--quiet'),
    ...skillsRules.filter(rule => chipSelectors.has(rule.selector)),
  ].flatMap(rule => rule.declarations)

  let chipPadStart: number | undefined
  let chipPadEnd: number | undefined
  let chipBorderStart: number | undefined
  let chipBorderEnd: number | undefined
  let chipGap: number | undefined
  for (const [prop, raw] of chipDecls) {
    const parts = cssValues(raw)
    if (prop === 'padding') {
      expect(parts.length >= 1 && parts.length <= 4).toBe(true)
      if (parts.length === 1) chipPadStart = chipPadEnd = resolvePx(parts[0]!)
      else if (parts.length === 2 || parts.length === 3) chipPadStart = chipPadEnd = resolvePx(parts[1]!)
      else { chipPadEnd = resolvePx(parts[1]!); chipPadStart = resolvePx(parts[3]!) }
    } else if (prop === 'padding-inline') {
      expect(parts.length === 1 || parts.length === 2).toBe(true)
      if (parts.length === 1) chipPadStart = chipPadEnd = resolvePx(parts[0]!)
      else { chipPadStart = resolvePx(parts[0]!); chipPadEnd = resolvePx(parts[1]!) }
    } else if (prop === 'padding-inline-start' || prop === 'padding-left') {
      chipPadStart = resolvePx(raw)
    } else if (prop === 'padding-inline-end' || prop === 'padding-right') {
      chipPadEnd = resolvePx(raw)
    } else if (prop === 'gap') {
      expect(parts.length === 1 || parts.length === 2).toBe(true)
      chipGap = resolvePx(parts.length === 2 ? parts[1]! : parts[0]!)
    } else if (prop === 'column-gap') {
      chipGap = resolvePx(raw)
    } else if (prop === 'border' || prop === 'border-inline') {
      const width = parseBorderWidth(parts)
      if (width !== undefined) chipBorderStart = chipBorderEnd = width
    } else if (prop === 'border-left' || prop === 'border-inline-start') {
      const width = parseBorderWidth(parts)
      if (width !== undefined) chipBorderStart = width
    } else if (prop === 'border-right' || prop === 'border-inline-end') {
      const width = parseBorderWidth(parts)
      if (width !== undefined) chipBorderEnd = width
    } else if (prop === 'border-width') {
      expect(parts.length >= 1 && parts.length <= 4).toBe(true)
      if (parts.length === 1) chipBorderStart = chipBorderEnd = resolvePx(parts[0]!)
      else if (parts.length === 2 || parts.length === 3) chipBorderStart = chipBorderEnd = resolvePx(parts[1]!)
      else { chipBorderEnd = resolvePx(parts[1]!); chipBorderStart = resolvePx(parts[3]!) }
    } else if (prop === 'border-inline-width') {
      expect(parts.length === 1 || parts.length === 2).toBe(true)
      if (parts.length === 1) chipBorderStart = chipBorderEnd = resolvePx(parts[0]!)
      else { chipBorderStart = resolvePx(parts[0]!); chipBorderEnd = resolvePx(parts[1]!) }
    } else if (prop === 'border-left-width' || prop === 'border-inline-start-width') {
      chipBorderStart = resolvePx(raw)
    } else if (prop === 'border-right-width' || prop === 'border-inline-end-width') {
      chipBorderEnd = resolvePx(raw)
    }
  }
  expect(chipPadStart).toBeDefined()
  expect(chipPadEnd).toBeDefined()
  expect(chipBorderStart).toBeDefined()
  expect(chipBorderEnd).toBeDefined()
  expect(chipGap).toBeDefined()

  const readColumnGap = (decls: [string, string][]) => {
    let gap: number | undefined
    for (const [prop, raw] of decls) {
      const parts = cssValues(raw)
      if (prop === 'gap') {
        expect(parts.length === 1 || parts.length === 2).toBe(true)
        gap = resolvePx(parts.length === 2 ? parts[1]! : parts[0]!)
      } else if (prop === 'column-gap') {
        gap = resolvePx(raw)
      }
    }
    expect(gap).toBeDefined()
    return gap!
  }

  const rowGap = readColumnGap(
    skillsRules.filter(rule => rule.selector === '.le-composer-active-actions').flatMap(rule => rule.declarations),
  )
  const shortGap = readColumnGap(
    skillsRules
      .filter(rule => rule.selector === '.le-composer-active-actions .le-steps-short' || rule.selector === '.le-steps-short')
      .flatMap(rule => rule.declarations),
  )

  const chipFrame = chipPadStart! + chipPadEnd! + chipBorderStart! + chipBorderEnd!
  const durationChipWidth = (label: string) => chipFrame + label.length * CHAR_PX + chipGap! + iconSm
  const computedStepsChipWidth = (countText: string) =>
    chipFrame + iconSm + shortGap + countText.length * CHAR_PX + chipGap! + iconSm
  const compactStepsChipWidth = (countText: string) => Math.max(
    computedStepsChipWidth(countText),
    countText.length >= 2 ? TWO_DIGIT_STEPS_MEASURED_PX : 0,
  )
  return { compactMaxWidth, rowGap, durationChipWidth, computedStepsChipWidth, compactStepsChipWidth }
}

const twelveStepSkill: SkillOut = {
  ...dailySkill,
  workflow_steps: Array.from({ length: 12 }, (_, index) => ({
    id: `step_${index + 1}`,
    title: `Step ${index + 1}`,
    description: `Synthetic step ${index + 1}.`,
    tool_names: [],
  })),
}

test.each([
  [320, 'de', 238, de],
  [360, 'de', 278, de],
  [320, 'en', 238, en],
  [360, 'en', 278, en],
] as const)('duration labels leave room for a two-digit compact steps chip at %i px (%s)', (viewport, locale, rowWidth, texts) => {
  const { compactMaxWidth, rowGap, durationChipWidth, computedStepsChipWidth, compactStepsChipWidth } = readCompactBannerGeometry({ viewport })
  expect(viewport).toBeLessThanOrEqual(compactMaxWidth)

  const states = [
    ['turn', texts.skills.activeDuration],
    ['until_stopped', texts.skills.durationUntilStopped],
  ] as const

  const view = render(
    <I18nProvider locale={locale}>
      <ActiveSkillBanner entry={{ skill: twelveStepSkill, persistence: 'turn' }} skillsLoaded onChangePersistence={() => {}} onRemove={() => {}} />
    </I18nProvider>,
  )

  for (const [persistence, expectedLabel] of states) {
    view.rerender(
      <I18nProvider locale={locale}>
        <ActiveSkillBanner entry={{ skill: twelveStepSkill, persistence }} skillsLoaded onChangePersistence={() => {}} onRemove={() => {}} />
      </I18nProvider>,
    )
    const durationButton = screen.getByRole('button', { name: expectedLabel })
    expect(durationButton.textContent).toBe(expectedLabel)
    const stepsButton = screen.getByRole('button', { name: texts.skills.showSteps(12) })
    const shortText = stepsButton.querySelector('.le-steps-short')?.textContent ?? ''
    expect(shortText).toBe('12')
    expect(stepsButton.querySelector('.le-steps-full')?.textContent).toBe(texts.skills.showSteps(12))

    // Compare the unclamped width against the measured floor and single-digit / old 64 px baselines
    // before applying the measured floor to the row budget check.
    const rawStepsWidth = computedStepsChipWidth(shortText)
    expect(rawStepsWidth).toBeGreaterThanOrEqual(TWO_DIGIT_STEPS_MEASURED_PX)
    expect(rawStepsWidth).toBeGreaterThan(computedStepsChipWidth('3'))
    expect(rawStepsWidth + rowGap).toBeGreaterThan(64)
    expect(durationChipWidth(expectedLabel) + rowGap + compactStepsChipWidth(shortText)).toBeLessThanOrEqual(rowWidth)
  }
})

test('two-digit steps width budget rejects a 320 px duration label that only fit the old 64 px reservation', () => {
  const { rowGap, durationChipWidth, compactStepsChipWidth } = readCompactBannerGeometry({ viewport: 320 })
  const overlongLabel = 'x'.repeat(20)
  // Under the previous fixed 64 px reservation (238 - 64 = 174 px), a 20-char label appeared to fit.
  expect(durationChipWidth(overlongLabel)).toBeLessThanOrEqual(238 - 64)
  // With a two-digit steps chip (70.9+ px plus 4 px gap), the same label overflows the 320 px row.
  expect(durationChipWidth(overlongLabel) + rowGap + compactStepsChipWidth('12')).toBeGreaterThan(238)
})

test('composer chip width budget catches stylesheet padding or gap growth and compares before clamping', () => {
  const skills = readFileSync(new URL('./composer-skills.css', import.meta.url), 'utf8')
  const totalAt320 = (css: string) => {
    const { rowGap, durationChipWidth, compactStepsChipWidth } = readCompactBannerGeometry({ viewport: 320, skills: css })
    return durationChipWidth(de.skills.durationUntilStopped) + rowGap + compactStepsChipWidth('12')
  }

  // Raising padding-inline or inner gap on .le-composer-active-actions .le-chip overflows 320 px.
  const widerPadding = skills.replace('padding-inline: var(--space-2);', 'padding-inline: var(--space-3);')
  expect(widerPadding).not.toBe(skills)
  expect(totalAt320(widerPadding)).toBeGreaterThan(238)

  const widerChipGap = skills.replace(
    /(\.le-composer-active-actions \.le-chip\s*\{[^}]*)gap: var\(--space-1\);/u,
    '$1gap: var(--space-2);',
  )
  expect(widerChipGap).not.toBe(skills)
  expect(totalAt320(widerChipGap)).toBeGreaterThan(238)

  const widerRowGap = skills.replace(
    /(\.le-composer-active-actions\s*\{[^}]*)gap: var\(--space-1\);/u,
    '$1gap: var(--space-2);',
  )
  expect(widerRowGap).not.toBe(skills)
  expect(totalAt320(widerRowGap)).toBeGreaterThan(238)

  const widerShortGap = skills.replace(
    /(\.le-composer-active-actions \.le-steps-short\s*\{[^}]*)gap: var\(--space-1\);/u,
    '$1gap: var(--space-2);',
  )
  expect(widerShortGap).not.toBe(skills)
  expect(totalAt320(widerShortGap)).toBeGreaterThan(238)

  // Dropping the phone rule falls back to .le-chip--quiet padding and .le-chip gap, overflowing 320 px.
  const withoutPhoneChipRule = skills.replace(/\.le-composer-active-actions \.le-chip\s*\{[^}]*\}/u, '')
  expect(withoutPhoneChipRule).not.toBe(skills)
  expect(totalAt320(withoutPhoneChipRule)).toBeGreaterThan(238)

  // Shrinking chip padding drops the unclamped computed width below the measured floor and 64 px
  // baseline, while the clamped width still keeps the measured floor.
  const zeroPadding = skills.replace('padding-inline: var(--space-2);', 'padding-inline: 0;')
  const narrowed = readCompactBannerGeometry({ viewport: 320, skills: zeroPadding })
  expect(narrowed.computedStepsChipWidth('12')).toBeLessThan(TWO_DIGIT_STEPS_MEASURED_PX)
  expect(narrowed.computedStepsChipWidth('12') + narrowed.rowGap).toBeLessThan(64)
  expect(narrowed.compactStepsChipWidth('12')).toBe(TWO_DIGIT_STEPS_MEASURED_PX)
})

test('the compact steps chip has responsive CSS rules', () => {
  const css = readFileSync(new URL('./composer-skills.css', import.meta.url), 'utf8')
  const narrow = css.match(/@media \(max-width: 374px\) \{([\s\S]*?)\n\}/u)?.[1] ?? ''
  expect(narrow).toContain('.le-steps-full { display: none; }')
  expect(narrow).toContain('display: inline-flex')
  // Outside that query the short form stays hidden, so 640 px and wider shows the full label.
  expect(css.replace(narrow, '')).toContain('.le-steps-short { display: none; }')
})

test('the compact phone composer shows a short skill or creator placeholder and keeps the full one as the field name', async () => {
  setup({ compact: true, skills: [creatorSkill, dailySkill, digestSkill] })
  const field = await screen.findByPlaceholderText(de.controls.composerPlaceholder)
  expect(field.getAttribute('aria-label')).toBe(de.chat.placeholder)
  fireEvent.change(field, { target: { value: '/daily', selectionStart: 6 } })
  fireEvent.click(await screen.findByRole('option', { name: new RegExp(dailySkill.name) }))
  expect(await screen.findByPlaceholderText(de.skills.compactPlaceholder)).toBe(field)
  expect(field.getAttribute('aria-label')).toBe(de.skills.placeholderWithSkill(dailySkill.name))

  fireEvent.click(screen.getByRole('button', { name: de.skills.removeSelection }))
  expect(await screen.findByPlaceholderText(de.controls.composerPlaceholder)).toBe(field)
  fireEvent.change(field, { target: { value: '/erstellen', selectionStart: 10 } })
  fireEvent.click(await screen.findByRole('option', { name: new RegExp(de.skills.createSkillHint) }))
  const creatorField = await screen.findByPlaceholderText(de.skills.creatorCompactPlaceholder)
  expect(creatorField.getAttribute('aria-label')).toBe(de.skills.creatorPlaceholder)
})

test.each([
  ['skill', '/daily', (): RegExp => new RegExp(dailySkill.name), (): string => de.skills.removeSelection],
  ['skill creator', '/erstellen', (): RegExp => new RegExp(de.skills.createSkillHint), (): string => de.skills.endSkill],
  ['template', '/Fristen', (): RegExp => new RegExp(`^${promptTemplate.name}(?!.*${de.prompts.version(1)})`), (): string => de.prompts.clearSelection],
] as const)('removing the %s banner with its x moves the focus to the message field', async (_kind, command, option, close) => {
  setup({ skills: [creatorSkill, dailySkill, digestSkill] })
  const field = await screen.findByPlaceholderText(de.chat.placeholder)
  fireEvent.change(field, { target: { value: command, selectionStart: command.length } })
  fireEvent.click(await screen.findByRole('option', { name: option() }))
  const x = await screen.findByRole('button', { name: close() })
  // Space or Enter on a focused button fires its click.
  act(() => x.focus())
  fireEvent.click(x)
  await waitFor(() => expect(screen.queryByRole('button', { name: close() })).toBeNull())
  await waitFor(() => expect(document.activeElement).toBe(field))
  expect(field.getAttribute('role')).toBe('combobox')
})
