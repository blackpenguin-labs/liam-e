// i18n-exempt: synthetic fixtures and route tests.
import { afterEach, expect, mock, spyOn, test } from 'bun:test'
import { readFileSync } from 'node:fs'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { createMemoryHistory, createRootRoute, createRoute, createRouter, Outlet, RouterProvider } from '@tanstack/react-router'
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import postcss, { type Container } from 'postcss'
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
// 238 px at 320 px and 278 px at 360 px.
//
// Scope of this jsdom guard:
// Resolves chip and container spacing with jsdom `getComputedStyle` over `tokens.css`, `ds.css`,
// `ds-app.css`, and `composer-skills.css` on the fixed chat-route wrapper chain (`.le-app >
// .le-sheet > .le-page-fade > .le-chat-view > .le-chat-composer > .le-composer >
// .le-composer-selection > ActiveSkillBanner`), after unwrapping `@media` rules for the tested
// light-scheme, portrait, no-reduced-motion profiles at 320 px and 360 px (`coarse`/`none` and
// `fine`/`hover`). Within that harness and those profiles it catches base-rule, specificity,
// `!important`, and matching `@media` spacing changes.
//
// What this guard does not see (cannot model the full browser cascade or layout engine):
// - Dark-scheme and other untested media/theme profiles: rules inside
//   `@media (prefers-color-scheme: dark)`, `[data-theme="dark"]`,
//   `@media (prefers-reduced-motion: reduce)`, or `@media (orientation: landscape)` are not
//   evaluated, so spacing changes gated on them will not fail this test.
// - Unrelated ancestors, route variants, and interactive states: selectors that depend on ancestors
//   outside the fixed chat-route wrapper chain above, variant classes (e.g.
//   `.le-chat-view--mail-question`), sibling combinators, or pseudo-states (`:focus-within`,
//   `:hover`) do not match this harness and are not seen.
// - Styles outside the four loaded CSS files (e.g. build-time Tailwind utility classes or other
//   component stylesheets) are not loaded here.
// - Browser font metrics and flex/grid layout: text glyph widths remain estimated from the
//   Chromium-measured 6.5 px/char at 13 px (scaled with computed `font-size` and `letter-spacing`)
//   plus the 70.9 px floor; font-family/font-weight glyph shifts and real wrapping still require a
//   browser check. Layout-dependent spacing (`%`, `@container`, non-zero `env(safe-area-inset-*)`,
//   `vw`) cannot be laid out by jsdom; non-`px` computed spacing, `@container`, and unknown `@media`
//   features throw instead of silently passing.
const CHAR_PX = 6.5
const BASE_CHIP_FONT_PX = 13
const ROOT_FONT_PX = 16
const TWO_DIGIT_STEPS_MEASURED_PX = 70.9

const DEFAULT_TOKENS_CSS = readFileSync(new URL('../styles/tokens.css', import.meta.url), 'utf8')
const DEFAULT_DS_CSS = readFileSync(new URL('../styles/ds.css', import.meta.url), 'utf8')
const DEFAULT_DS_APP_CSS = readFileSync(new URL('../styles/ds-app.css', import.meta.url), 'utf8')
const DEFAULT_SKILLS_CSS = readFileSync(new URL('./composer-skills.css', import.meta.url), 'utf8')

type MediaEnv = {
  width: number
  pointer: 'coarse' | 'fine'
  hover: 'hover' | 'none'
}

type StylesheetOverrides = {
  tokens?: string
  ds?: string
  dsApp?: string
  skills?: string
}

function parseMediaLength(raw: string): number | undefined {
  const value = raw.trim().toLowerCase()
  if (value === '0') return 0
  const match = value.match(/^(\d+(?:\.\d+)?)(px|rem|em)$/u)
  if (!match) return undefined
  const amount = Number(match[1])
  return match[2] === 'px' ? amount : amount * ROOT_FONT_PX
}

function splitTopLevel(input: string, separator: ',' | 'and' | 'or'): string[] {
  const parts: string[] = []
  let depth = 0
  let start = 0
  const lower = input.toLowerCase()
  for (let i = 0; i < input.length; i++) {
    const ch = input[i]
    if (ch === '(') {
      depth++
      continue
    }
    if (ch === ')') {
      depth = Math.max(0, depth - 1)
      continue
    }
    if (depth !== 0) continue
    if (separator === ',') {
      if (ch === ',') {
        parts.push(input.slice(start, i).trim())
        start = i + 1
      }
      continue
    }
    if (
      lower.startsWith(separator, i) &&
      (i === 0 || /[\s)]/u.test(input[i - 1]!)) &&
      (i + separator.length === input.length || /[\s(]/u.test(input[i + separator.length]!))
    ) {
      parts.push(input.slice(start, i).trim())
      i += separator.length - 1
      start = i + 1
    }
  }
  parts.push(input.slice(start).trim())
  return parts
}

function hasWrappingParens(raw: string): boolean {
  if (!raw.startsWith('(') || !raw.endsWith(')')) return false
  let depth = 0
  for (let i = 0; i < raw.length; i++) {
    if (raw[i] === '(') depth++
    else if (raw[i] === ')') {
      depth--
      if (depth === 0 && i < raw.length - 1) return false
    }
  }
  return depth === 0
}

function compareRange(left: number, op: string, right: number): boolean {
  if (op === '<') return left < right
  if (op === '<=') return left <= right
  if (op === '>') return left > right
  if (op === '>=') return left >= right
  return left === right
}

function evaluateMediaFeature(inner: string, env: MediaEnv, source: string): boolean {
  const expr = inner.trim()

  const doubleRange = expr.match(
    /^(\d+(?:\.\d+)?(?:px|rem|em)|0)\s*(<=|<|>=|>)\s*width\s*(<=|<|>=|>)\s*(\d+(?:\.\d+)?(?:px|rem|em)|0)$/iu,
  )
  if (doubleRange) {
    const low = parseMediaLength(doubleRange[1]!)
    const high = parseMediaLength(doubleRange[4]!)
    if (low !== undefined && high !== undefined) {
      return compareRange(low, doubleRange[2]!, env.width) && compareRange(env.width, doubleRange[3]!, high)
    }
  }

  const leftRange = expr.match(/^width\s*(<=|<|>=|>|=)\s*(\d+(?:\.\d+)?(?:px|rem|em)|0)$/iu)
  if (leftRange) {
    const bound = parseMediaLength(leftRange[2]!)
    if (bound !== undefined) return compareRange(env.width, leftRange[1]!, bound)
  }

  const rightRange = expr.match(/^(\d+(?:\.\d+)?(?:px|rem|em)|0)\s*(<=|<|>=|>|=)\s*width$/iu)
  if (rightRange) {
    const bound = parseMediaLength(rightRange[1]!)
    if (bound !== undefined) return compareRange(bound, rightRange[2]!, env.width)
  }

  const colon = expr.indexOf(':')
  if (colon !== -1) {
    const feature = expr.slice(0, colon).trim().toLowerCase()
    const value = expr.slice(colon + 1).trim().toLowerCase()
    if (feature === 'max-width' || feature === 'min-width' || feature === 'width') {
      const bound = parseMediaLength(value)
      if (bound !== undefined) {
        if (feature === 'max-width') return env.width <= bound
        if (feature === 'min-width') return env.width >= bound
        return env.width === bound
      }
    }
    if ((feature === 'pointer' || feature === 'any-pointer') && (value === 'coarse' || value === 'fine' || value === 'none')) {
      return env.pointer === value
    }
    if ((feature === 'hover' || feature === 'any-hover') && (value === 'hover' || value === 'none')) {
      return env.hover === value
    }
    // Only the default light / no-reduced-motion / portrait profile is evaluated here;
    // dark-scheme, reduced-motion, and landscape media rules are dropped rather than checked.
    if (feature === 'prefers-color-scheme' && (value === 'light' || value === 'dark')) {
      return value === 'light'
    }
    if (feature === 'prefers-reduced-motion' && (value === 'reduce' || value === 'no-preference')) {
      return value === 'no-preference'
    }
    if (feature === 'orientation' && (value === 'portrait' || value === 'landscape')) {
      return value === 'portrait'
    }
  }

  throw new Error(`Unsupported @media feature "${expr}" in "${source}"`)
}

function evaluateMediaCondition(raw: string, env: MediaEnv, source: string): boolean {
  const expr = raw.trim()
  const orParts = splitTopLevel(expr, 'or')
  if (orParts.length > 1) return orParts.some(part => evaluateMediaCondition(part, env, source))
  const andParts = splitTopLevel(expr, 'and')
  if (andParts.length > 1) return andParts.every(part => evaluateMediaCondition(part, env, source))
  const notMatch = expr.match(/^not(?:\s+|(?=\())(.*)$/iu)
  if (notMatch) return !evaluateMediaCondition(notMatch[1]!, env, source)
  if (hasWrappingParens(expr)) {
    const inner = expr.slice(1, -1).trim()
    if (
      inner.startsWith('(') ||
      /^not(?:\s+|\()/iu.test(inner) ||
      splitTopLevel(inner, 'and').length > 1 ||
      splitTopLevel(inner, 'or').length > 1
    ) {
      return evaluateMediaCondition(inner, env, source)
    }
    return evaluateMediaFeature(inner, env, source)
  }
  throw new Error(`Unsupported @media condition "${expr}" in "${source}"`)
}

function evaluateSingleMediaQuery(raw: string, env: MediaEnv): boolean {
  let rest = raw.replace(/\s+/gu, ' ').trim()
  if (!rest) return true
  let negated = false
  const prefix = rest.match(/^(not|only)(?:\s+|(?=\())(.*)$/iu)
  if (prefix) {
    negated = prefix[1]!.toLowerCase() === 'not'
    rest = prefix[2]!.trim()
  }
  const typeMatch = rest.match(/^(all|screen|print)(?:\s+and\s+(.*))?$/iu)
  let matched: boolean
  if (typeMatch) {
    const typeMatches = typeMatch[1]!.toLowerCase() !== 'print'
    matched = typeMatch[2] ? typeMatches && evaluateMediaCondition(typeMatch[2], env, raw) : typeMatches
  } else {
    matched = evaluateMediaCondition(rest, env, raw)
  }
  return negated ? !matched : matched
}

function evaluateMediaQueryList(params: string, env: MediaEnv): boolean {
  return splitTopLevel(params, ',').some(query => evaluateSingleMediaQuery(query, env))
}

function flattenContainer(container: Container, env: MediaEnv): void {
  for (const node of [...(container.nodes ?? [])]) {
    if (node.type === 'atrule') {
      const name = node.name.toLowerCase()
      if (name === 'container') {
        throw new Error(`Unsupported @container query in banner width guard: @${node.name} ${node.params}`)
      }
      if (name === 'media') {
        if (evaluateMediaQueryList(node.params, env)) {
          flattenContainer(node, env)
          node.replaceWith(node.nodes ?? [])
        } else {
          node.remove()
        }
        continue
      }
      if (node.nodes) flattenContainer(node, env)
    } else if (node.type === 'rule' && node.nodes) {
      flattenContainer(node, env)
    }
  }
}

function flattenMediaForEnvironment(css: string, env: MediaEnv): string {
  const root = postcss.parse(css)
  flattenContainer(root, env)
  return root.toString()
}

function parseComputedPx(
  raw: string,
  label: string,
  { allowNormal = false, allowAuto = false }: { allowNormal?: boolean; allowAuto?: boolean } = {},
): number {
  const value = raw.trim().toLowerCase()
  if (allowNormal && value === 'normal') return 0
  if (allowAuto && (value === 'auto' || value === 'none')) return 0
  const match = value.match(/^(-?\d+(?:\.\d+)?)px$/u)
  if (!match) throw new Error(`Expected resolved px value for ${label}, got "${raw}"`)
  return Number(match[1])
}

function inlineChrome(el: Element): number {
  const cs = getComputedStyle(el)
  return (
    parseComputedPx(cs.paddingLeft, 'padding-left') +
    parseComputedPx(cs.paddingRight, 'padding-right') +
    parseComputedPx(cs.borderLeftWidth, 'border-left-width') +
    parseComputedPx(cs.borderRightWidth, 'border-right-width') +
    parseComputedPx(cs.marginLeft, 'margin-left') +
    parseComputedPx(cs.marginRight, 'margin-right')
  )
}

function anchorChrome(chip: HTMLElement, boundary: HTMLElement): number {
  let total = 0
  let current = chip.parentElement
  while (current && current !== boundary) {
    total += inlineChrome(current)
    current = current.parentElement
  }
  expect(current).toBe(boundary)
  return total
}

function iconOuterWidth(icon: Element): number {
  const cs = getComputedStyle(icon)
  const width = parseComputedPx(cs.width, 'icon width')
  const margins =
    parseComputedPx(cs.marginLeft, 'icon margin-left') +
    parseComputedPx(cs.marginRight, 'icon margin-right')
  const padBorder = cs.boxSizing === 'content-box'
    ? parseComputedPx(cs.paddingLeft, 'icon padding-left') +
      parseComputedPx(cs.paddingRight, 'icon padding-right') +
      parseComputedPx(cs.borderLeftWidth, 'icon border-left-width') +
      parseComputedPx(cs.borderRightWidth, 'icon border-right-width')
    : 0
  return width + padBorder + margins
}

function createChipMeasurer(chip: HTMLElement, actionsEl: HTMLElement) {
  const cs = getComputedStyle(chip)
  const padBorder =
    parseComputedPx(cs.paddingLeft, 'chip padding-left') +
    parseComputedPx(cs.paddingRight, 'chip padding-right') +
    parseComputedPx(cs.borderLeftWidth, 'chip border-left-width') +
    parseComputedPx(cs.borderRightWidth, 'chip border-right-width')
  const margins =
    parseComputedPx(cs.marginLeft, 'chip margin-left') +
    parseComputedPx(cs.marginRight, 'chip margin-right')
  const chipGap = parseComputedPx(cs.columnGap, 'chip column-gap', { allowNormal: true })
  const minWidth = parseComputedPx(cs.minWidth, 'chip min-width', { allowAuto: true })
  const explicitWidth = cs.width === 'auto' ? 0 : parseComputedPx(cs.width, 'chip width')
  const fontSize = parseComputedPx(cs.fontSize, 'chip font-size')
  const letterSpacing = parseComputedPx(cs.letterSpacing, 'chip letter-spacing', { allowNormal: true })
  const charPx = CHAR_PX * (fontSize / BASE_CHIP_FONT_PX)
  const wrapperChrome = anchorChrome(chip, actionsEl)
  const contentBox = cs.boxSizing === 'content-box'

  const textWidth = (text: string) =>
    text.length * charPx + Math.max(0, text.length - 1) * letterSpacing

  const outerWidth = (contentWidth: number) => {
    const intrinsic = padBorder + contentWidth
    const minBox = contentBox && minWidth > 0 ? minWidth + padBorder : minWidth
    const explicitBox = contentBox && explicitWidth > 0 ? explicitWidth + padBorder : explicitWidth
    return Math.max(intrinsic, minBox, explicitBox) + margins + wrapperChrome
  }

  return { chipGap, textWidth, outerWidth }
}

const COMPOSER_ANCESTOR_SELECTORS = [
  '.le-app',
  '.le-sheet',
  '.le-page-fade',
  '.le-chat-view',
  '.le-chat-composer',
  '.le-composer',
  '.le-composer-selection',
  '.le-composer-active',
  '.le-composer-active-row',
  '.le-composer-active-actions',
] as const

function withBannerStylesheets<T>(
  {
    viewport = 320,
    pointer = 'coarse',
    hover = pointer === 'fine' ? 'hover' : 'none',
    tokens = DEFAULT_TOKENS_CSS,
    ds = DEFAULT_DS_CSS,
    dsApp = DEFAULT_DS_APP_CSS,
    skills = DEFAULT_SKILLS_CSS,
  }: StylesheetOverrides & {
    viewport?: number
    pointer?: 'coarse' | 'fine'
    hover?: 'hover' | 'none'
  },
  run: () => T,
): T {
  const env: MediaEnv = { width: viewport, pointer, hover }
  const style = document.createElement('style')
  style.textContent = [tokens, ds, dsApp, skills].map(css => flattenMediaForEnvironment(css, env)).join('\n')
  document.head.appendChild(style)
  try {
    return run()
  } finally {
    style.remove()
  }
}

function ComposerBannerHarness({
  locale,
  persistence,
}: {
  locale: 'de' | 'en'
  persistence: 'turn' | 'until_stopped'
}) {
  return (
    <I18nProvider locale={locale}>
      <div className="le-app">
        <main className="le-sheet">
          <div className="le-page-fade">
            <div className="le-chat-view">
              <div className="le-chat-composer">
                <div className="le-composer">
                  <div className="le-composer-selection">
                    <ActiveSkillBanner
                      entry={{ skill: twelveStepSkill, persistence }}
                      skillsLoaded
                      onChangePersistence={() => {}}
                      onRemove={() => {}}
                    />
                  </div>
                </div>
              </div>
            </div>
          </div>
        </main>
      </div>
    </I18nProvider>
  )
}

function measureRenderedBannerRow(
  container: HTMLElement,
  {
    viewport,
    durationButton,
    stepsButton,
  }: {
    viewport: number
    durationButton: HTMLElement
    stepsButton: HTMLElement
  },
) {
  let ancestorChrome = 0
  for (const selector of COMPOSER_ANCESTOR_SELECTORS) {
    const el = container.querySelector(selector)
    expect(el).not.toBeNull()
    ancestorChrome += inlineChrome(el!)
  }
  const rowEl = container.querySelector<HTMLElement>('.le-composer-active-row')!
  expect(getComputedStyle(rowEl).gridTemplateAreas).toContain('"actions actions"')

  const actionsEl = container.querySelector<HTMLElement>('.le-composer-active-actions')!
  const rowWidth = viewport - ancestorChrome
  const rowGap = parseComputedPx(getComputedStyle(actionsEl).columnGap, 'actions column-gap', { allowNormal: true })

  const stepsShort = stepsButton.querySelector<HTMLElement>('.le-steps-short')
  const stepsFull = stepsButton.querySelector<HTMLElement>('.le-steps-full')
  expect(stepsShort).not.toBeNull()
  expect(stepsFull).not.toBeNull()
  expect(getComputedStyle(stepsFull!).display).toBe('none')
  expect(getComputedStyle(stepsShort!).display).not.toBe('none')

  const durationIcon = durationButton.querySelector('.le-ico')
  const shortIcon = stepsShort!.querySelector('.le-ico')
  const chevronIcon = stepsButton.querySelector(':scope > .le-ico')
  expect(durationIcon).not.toBeNull()
  expect(shortIcon).not.toBeNull()
  expect(chevronIcon).not.toBeNull()

  const durationChip = createChipMeasurer(durationButton, actionsEl)
  const stepsChip = createChipMeasurer(stepsButton, actionsEl)
  const shortGap = parseComputedPx(getComputedStyle(stepsShort!).columnGap, 'steps-short column-gap', { allowNormal: true })
  const shortChrome = inlineChrome(stepsShort!)
  const durationIconWidth = iconOuterWidth(durationIcon!)
  const shortIconWidth = iconOuterWidth(shortIcon!)
  const chevronIconWidth = iconOuterWidth(chevronIcon!)

  const durationChipWidth = (label: string) =>
    durationChip.outerWidth(durationChip.textWidth(label) + durationChip.chipGap + durationIconWidth)
  const computedStepsChipWidth = (countText: string) =>
    stepsChip.outerWidth(
      shortChrome + shortIconWidth + shortGap + stepsChip.textWidth(countText) + stepsChip.chipGap + chevronIconWidth,
    )
  const compactStepsChipWidth = (countText: string) => Math.max(
    computedStepsChipWidth(countText),
    countText.length >= 2 ? TWO_DIGIT_STEPS_MEASURED_PX : 0,
  )

  return { rowWidth, rowGap, durationChipWidth, computedStepsChipWidth, compactStepsChipWidth }
}

function readCompactBannerGeometry(
  options: StylesheetOverrides & {
    viewport?: number
    pointer?: 'coarse' | 'fine'
    locale?: 'de' | 'en'
    persistence?: 'turn' | 'until_stopped'
  } = {},
) {
  const viewport = options.viewport ?? 320
  const locale = options.locale ?? 'de'
  const persistence = options.persistence ?? 'until_stopped'
  const texts = locale === 'de' ? de : en
  const expectedDurationLabel = persistence === 'until_stopped' ? texts.skills.durationUntilStopped : texts.skills.activeDuration
  const view = render(<ComposerBannerHarness locale={locale} persistence={persistence} />)
  try {
    return withBannerStylesheets(options, () => {
      const durationButton = within(view.container).getByRole('button', { name: expectedDurationLabel })
      const stepsButton = within(view.container).getByRole('button', { name: texts.skills.showSteps(12) })
      return measureRenderedBannerRow(view.container, { viewport, durationButton, stepsButton })
    })
  } finally {
    view.unmount()
  }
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
] as const)('duration labels leave room for a two-digit compact steps chip at %i px (%s)', (viewport, locale, measuredRowWidth, texts) => {
  const states = [
    ['turn', texts.skills.activeDuration],
    ['until_stopped', texts.skills.durationUntilStopped],
  ] as const

  const view = render(<ComposerBannerHarness locale={locale} persistence="turn" />)

  for (const pointer of ['coarse', 'fine'] as const) {
    withBannerStylesheets({ viewport, pointer }, () => {
      for (const [persistence, expectedLabel] of states) {
        view.rerender(<ComposerBannerHarness locale={locale} persistence={persistence} />)
        const durationButton = screen.getByRole('button', { name: expectedLabel })
        expect(durationButton.textContent).toBe(expectedLabel)
        const stepsButton = screen.getByRole('button', { name: texts.skills.showSteps(12) })
        const shortText = stepsButton.querySelector('.le-steps-short')?.textContent ?? ''
        expect(shortText).toBe('12')
        expect(stepsButton.querySelector('.le-steps-full')?.textContent).toBe(texts.skills.showSteps(12))

        const { rowWidth, rowGap, durationChipWidth, computedStepsChipWidth, compactStepsChipWidth } =
          measureRenderedBannerRow(view.container, { viewport, durationButton, stepsButton })
        // Compare the unclamped width against the measured floor and single-digit / old 64 px baselines
        // before applying the measured floor to the row budget check.
        const rawStepsWidth = computedStepsChipWidth(shortText)
        expect(rawStepsWidth).toBeGreaterThanOrEqual(TWO_DIGIT_STEPS_MEASURED_PX)
        expect(rawStepsWidth).toBeGreaterThan(computedStepsChipWidth('3'))
        expect(rawStepsWidth + rowGap).toBeGreaterThan(64)
        expect(durationChipWidth(expectedLabel) + rowGap + compactStepsChipWidth(shortText)).toBeLessThanOrEqual(
          Math.min(measuredRowWidth, rowWidth),
        )
      }
    })
  }
})

test('two-digit steps width budget rejects a 320 px duration label that only fit the old 64 px reservation', () => {
  const { rowWidth, rowGap, durationChipWidth, compactStepsChipWidth } = readCompactBannerGeometry({ viewport: 320 })
  expect(rowWidth).toBe(238)
  const overlongLabel = 'x'.repeat(20)
  // Under the previous fixed 64 px reservation (238 - 64 = 174 px), a 20-char label appeared to fit.
  expect(durationChipWidth(overlongLabel)).toBeLessThanOrEqual(rowWidth - 64)
  // With a two-digit steps chip (70.9+ px plus 4 px gap), the same label overflows the 320 px row.
  expect(durationChipWidth(overlongLabel) + rowGap + compactStepsChipWidth('12')).toBeGreaterThan(rowWidth)
})

test('composer chip width budget catches overflows within the tested profiles and chat-route wrapper chain and compares before clamping', () => {
  const overflowsAt320 = (overrides: StylesheetOverrides & { pointer?: 'coarse' | 'fine' }) => {
    const { rowWidth, rowGap, durationChipWidth, compactStepsChipWidth } = readCompactBannerGeometry({
      viewport: 320,
      ...overrides,
    })
    return durationChipWidth(de.skills.durationUntilStopped) + rowGap + compactStepsChipWidth('12') > Math.min(238, rowWidth)
  }

  // Baseline fits at 320 px under both coarse and fine pointer profiles.
  expect(overflowsAt320({ pointer: 'coarse' })).toBe(false)
  expect(overflowsAt320({ pointer: 'fine' })).toBe(false)

  // Direct phone-rule padding and gap growth overflows 320 px.
  const widerPadding = DEFAULT_SKILLS_CSS.replace('padding-inline: var(--space-2);', 'padding-inline: var(--space-3);')
  expect(widerPadding).not.toBe(DEFAULT_SKILLS_CSS)
  expect(overflowsAt320({ skills: widerPadding })).toBe(true)

  const widerChipGap = DEFAULT_SKILLS_CSS.replace(
    /(\.le-composer-active-actions \.le-chip\s*\{[^}]*)gap: var\(--space-1\);/u,
    '$1gap: var(--space-2);',
  )
  expect(widerChipGap).not.toBe(DEFAULT_SKILLS_CSS)
  expect(overflowsAt320({ skills: widerChipGap })).toBe(true)

  const widerRowGap = DEFAULT_SKILLS_CSS.replace(
    /(\.le-composer-active-actions\s*\{[^}]*)gap: var\(--space-1\);/u,
    '$1gap: var(--space-2);',
  )
  expect(widerRowGap).not.toBe(DEFAULT_SKILLS_CSS)
  expect(overflowsAt320({ skills: widerRowGap })).toBe(true)

  const widerShortGap = DEFAULT_SKILLS_CSS.replace(
    /(\.le-composer-active-actions \.le-steps-short\s*\{[^}]*)gap: var\(--space-1\);/u,
    '$1gap: var(--space-2);',
  )
  expect(widerShortGap).not.toBe(DEFAULT_SKILLS_CSS)
  expect(overflowsAt320({ skills: widerShortGap })).toBe(true)

  // Dropping the phone rule falls back to .le-chip--quiet padding and .le-chip gap, overflowing 320 px.
  const withoutPhoneChipRule = DEFAULT_SKILLS_CSS.replace(/\.le-composer-active-actions \.le-chip\s*\{[^}]*\}/u, '')
  expect(withoutPhoneChipRule).not.toBe(DEFAULT_SKILLS_CSS)
  expect(overflowsAt320({ skills: withoutPhoneChipRule })).toBe(true)

  // Changed base rules: chip border/!important padding in ds.css, later base rule in composer-skills.css,
  // container padding in composer-skills.css or ds-app.css, and token growth in tokens.css.
  const widerBaseBorder = DEFAULT_DS_CSS.replace(
    /(\.le-chip \{[^}]*)border: 1px solid var\(--control-border\);/u,
    '$1border: 2px solid var(--control-border);',
  )
  expect(widerBaseBorder).not.toBe(DEFAULT_DS_CSS)
  expect(overflowsAt320({ ds: widerBaseBorder })).toBe(true)

  const importantBasePadding = DEFAULT_DS_CSS.replace(
    /(\.le-chip--quiet \{[^}]*)padding: var\(--space-1\) var\(--space-3\);/u,
    '$1padding: var(--space-1) var(--space-3) !important;',
  )
  expect(importantBasePadding).not.toBe(DEFAULT_DS_CSS)
  expect(overflowsAt320({ ds: importantBasePadding })).toBe(true)

  expect(overflowsAt320({
    skills: `${DEFAULT_SKILLS_CSS}\n.le-composer-active .le-chip { padding-inline: var(--space-3); }`,
  })).toBe(true)

  const widerSelectionPadding = DEFAULT_SKILLS_CSS.replace(
    /(\.le-composer-selection\s*\{[^}]*)padding: var\(--space-3\) var\(--space-4\) 0;/u,
    '$1padding: var(--space-3) var(--space-5) 0;',
  )
  expect(widerSelectionPadding).not.toBe(DEFAULT_SKILLS_CSS)
  expect(overflowsAt320({ skills: widerSelectionPadding })).toBe(true)

  const widerComposerPadding = DEFAULT_DS_APP_CSS.replace(
    '.le-chat-composer { width: 100%; max-width: var(--chat-width); box-sizing: border-box; align-self: center; padding: var(--space-3) var(--space-5); }',
    '.le-chat-composer { width: 100%; max-width: var(--chat-width); box-sizing: border-box; align-self: center; padding: var(--space-3) var(--space-6); }',
  )
  expect(widerComposerPadding).not.toBe(DEFAULT_DS_APP_CSS)
  expect(overflowsAt320({ dsApp: widerComposerPadding })).toBe(true)

  const widerSpaceToken = DEFAULT_TOKENS_CSS.replace('--space-2: 8px;', '--space-2: 10px;')
  expect(widerSpaceToken).not.toBe(DEFAULT_TOKENS_CSS)
  expect(overflowsAt320({ tokens: widerSpaceToken })).toBe(true)

  // Later matching media queries (within the tested light/portrait/no-reduced-motion profiles)
  // in Level 3, Level 4 range, rem, compound, comma-list, coarse-pointer, and nested forms.
  for (const mediaHeader of [
    '@media (max-width: 374px)',
    '@media (width <= 639px)',
    '@media (max-width: 40rem)',
    '@media screen and (min-width: 300px) and (max-width: 639px)',
    '@media (max-width: 639px), (pointer: coarse)',
    '@media (pointer: coarse)',
    '@media not (min-width: 640px)',
  ]) {
    expect(overflowsAt320({
      pointer: 'coarse',
      skills: `${DEFAULT_SKILLS_CSS}\n${mediaHeader} { .le-composer-active-actions .le-chip { padding-inline: var(--space-3); } }`,
    })).toBe(true)
  }

  expect(overflowsAt320({
    pointer: 'coarse',
    skills: `${DEFAULT_SKILLS_CSS}\n@media (max-width: 639px) { @media (pointer: coarse) { .le-composer-active-actions .le-chip { padding-inline: var(--space-3); } } }`,
  })).toBe(true)

  // Non-matching media queries do not trigger false overflows at 320 px.
  expect(overflowsAt320({
    pointer: 'coarse',
    skills: `${DEFAULT_SKILLS_CSS}\n@media (min-width: 640px) { .le-composer-active-actions .le-chip { padding-inline: var(--space-6); } }`,
  })).toBe(false)
  expect(overflowsAt320({
    pointer: 'coarse',
    skills: `${DEFAULT_SKILLS_CSS}\n@media (pointer: fine) { .le-composer-active-actions .le-chip { padding-inline: var(--space-6); } }`,
  })).toBe(false)

  expect(overflowsAt320({
    pointer: 'coarse',
    dsApp: `${DEFAULT_DS_APP_CSS}\n@media (pointer: coarse) { .le-composer .le-chip { min-width: 100px; } }`,
  })).toBe(true)

  // More specific selectors within the harness DOM — earlier in the same file, in an earlier
  // stylesheet, with tag/attribute qualifiers, via inner wrappers like .le-menu-anchor, or via
  // the live route wrapper .le-page-fade.
  expect(overflowsAt320({
    skills: `.le-composer-active-actions .le-chip.le-chip--quiet { padding-inline: var(--space-3); }\n${DEFAULT_SKILLS_CSS}`,
  })).toBe(true)

  expect(overflowsAt320({
    ds: `${DEFAULT_DS_CSS}\n.le-composer .le-chip.le-chip--quiet { padding-inline: var(--space-3); }`,
  })).toBe(true)

  expect(overflowsAt320({
    skills: `.le-composer-active-actions button.le-chip { padding-inline: var(--space-3); }\n${DEFAULT_SKILLS_CSS}`,
  })).toBe(true)

  expect(overflowsAt320({
    skills: `${DEFAULT_SKILLS_CSS}\n.le-composer-active-actions .le-menu-anchor .le-chip { padding-inline: var(--space-4); }`,
  })).toBe(true)

  expect(overflowsAt320({
    skills: `${DEFAULT_SKILLS_CSS}\n.le-composer-active-actions .le-chip[aria-label] { padding-inline: var(--space-4); }`,
  })).toBe(true)

  expect(overflowsAt320({
    dsApp: `${DEFAULT_DS_APP_CSS}\n.le-page-fade { padding-inline: var(--space-3); }`,
  })).toBe(true)

  expect(overflowsAt320({
    skills: `${DEFAULT_SKILLS_CSS}\n.le-page-fade .le-composer-active-actions .le-chip { padding-inline: var(--space-3); }`,
  })).toBe(true)

  // Unsupported @media features, @container queries, and non-px computed spacing fail loudly instead of silently passing.
  expect(() => readCompactBannerGeometry({
    viewport: 320,
    skills: `${DEFAULT_SKILLS_CSS}\n@media (aspect-ratio: 1/1) { .le-composer-active-actions .le-chip { padding-inline: var(--space-4); } }`,
  })).toThrow(/Unsupported @media/u)

  expect(() => readCompactBannerGeometry({
    viewport: 320,
    skills: `${DEFAULT_SKILLS_CSS}\n@container (max-width: 400px) { .le-composer-active-actions .le-chip { padding-inline: var(--space-4); } }`,
  })).toThrow(/Unsupported @container/u)

  expect(() => readCompactBannerGeometry({
    viewport: 320,
    skills: `${DEFAULT_SKILLS_CSS}\n@media (max-width: 639px) { .le-composer-active-actions .le-chip { padding-inline: 10%; } }`,
  })).toThrow(/Expected resolved px value/u)

  // Shrinking chip padding drops the unclamped computed width below the measured floor and 64 px
  // baseline, while the clamped width still keeps the measured floor.
  const zeroPadding = DEFAULT_SKILLS_CSS.replace('padding-inline: var(--space-2);', 'padding-inline: 0;')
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
