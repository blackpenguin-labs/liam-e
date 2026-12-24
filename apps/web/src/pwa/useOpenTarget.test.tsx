// i18n-exempt: synthetic routes, browser API names and test labels.
import { afterEach, expect, spyOn, test } from 'bun:test'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { createMemoryHistory, createRootRoute, createRoute, createRouter, Outlet, RouterProvider, useBlocker, useLocation } from '@tanstack/react-router'
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { readFileSync } from 'node:fs'
import { useState, type ReactNode } from 'react'
import * as sdk from '../api/generated/sdk.gen'
import type { SourceOut } from '../api/generated/types.gen'
import { EventDialog } from '../calendar/EventDialog'
import { AudioRecorder } from '../chat/AudioRecorder'
import { LiveVoice } from '../chat/LiveVoice'
import { de } from '../i18n/de'
import { en } from '../i18n/en'
import { I18nProvider } from '../i18n/I18n'
import { forgetInput, hasUnsavedInput, KEPT_INPUT, PageInput } from '../shell/unsavedInput'
import { TaskForm } from '../tasks/TaskForm'
import { OpenTargetPrompt } from './OpenTargetPrompt'
import { OPEN_TARGET_ACK, OPEN_TARGET_MESSAGE } from './target'

type Listener = (event: MessageEvent) => void

let listeners: Set<Listener>
const t = de.notifications

/** A page that keeps what is typed in its own state, as a form does. */
function FormPage() {
  const [note, setNote] = useState('')
  return <><p>Form</p><input aria-label="note" value={note} onChange={event => setNote(event.target.value)} /></>
}

/** A page with its own leave guard, like a settings page with unsaved changes. */
function GuardedPage() {
  useBlocker({ shouldBlockFn: () => true, withResolver: true })
  return <><p>Guarded</p><input aria-label="setting" defaultValue="" /></>
}

function setup(path: string, pages: Record<string, () => ReactNode> = {}, locale: 'de' | 'en' = 'de') {
  listeners = new Set()
  Object.defineProperty(navigator, 'serviceWorker', {
    configurable: true,
    value: {
      addEventListener: (type: string, listener: Listener) => { if (type === 'message') listeners.add(listener) },
      removeEventListener: (type: string, listener: Listener) => { if (type === 'message') listeners.delete(listener) },
    },
  })
  // As in the app: the prompt sits in the document, the chat text lives above the pages
  // (`chat/session.tsx`), and each page's own state is keyed by its path (`routes/_app.tsx`).
  function Layout() {
    const [draft, setDraft] = useState('')
    const pathname = useLocation({ select: location => location.pathname })
    return <>
      <textarea aria-label="chat" {...{ [KEPT_INPUT]: '' }} value={draft} onChange={event => setDraft(event.target.value)} />
      <div key={pathname}><PageInput /><Outlet /></div>
      <OpenTargetPrompt />
    </>
  }
  const root = createRootRoute({ component: Layout })
  const page = (route: string, component: () => ReactNode) => createRoute({ getParentRoute: () => root, path: route, component })
  const text = (label: string) => () => <p>{label}</p>
  const all: Record<string, () => ReactNode> = { '/': text('Chat'), '/accounts': text('Accounts'), '/notifications': text('Notifications'), '/form': FormPage, '/guarded': GuardedPage, ...pages }
  const router = createRouter({
    routeTree: root.addChildren(Object.entries(all).map(([route, component]) => page(route, component))),
    history: createMemoryHistory({ initialEntries: [path] }),
  })
  const query = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  query.setQueryData(['audio', 'capabilities'], null)
  return { router, view: render(<QueryClientProvider client={query}><I18nProvider locale={locale}><RouterProvider router={router} /></I18nProvider></QueryClientProvider>) }
}

/** The worker's message; the answers the page sent back on its port. */
async function workerSays(data: unknown): Promise<unknown[]> {
  const answers: unknown[] = []
  const port = { postMessage: (answer: unknown) => { answers.push(answer) } }
  await act(async () => { for (const listener of listeners) listener({ data, ports: [port] } as unknown as MessageEvent) })
  return answers
}

const click = (target: string) => workerSays({ type: OPEN_TARGET_MESSAGE, target })
const taken = [{ type: OPEN_TARGET_ACK }]

afterEach(() => {
  cleanup()
  forgetInput()
  delete (navigator as { serviceWorker?: unknown }).serviceWorker
})

test('a notification click moves an open window through the router, answers the worker and keeps the chat text', async () => {
  const { router } = setup('/')
  await screen.findByText('Chat')
  // Text in the chat field is kept above the pages, so it is no reason to ask.
  fireEvent.input(screen.getByLabelText('chat'), { target: { value: 'not sent yet' } })
  expect(hasUnsavedInput()).toBe(false)

  expect(await click('/accounts?from=push')).toEqual(taken)

  await screen.findByText('Accounts')
  expect(router.state.location.href).toBe('/accounts?from=push')
  expect(screen.queryByRole('dialog')).toBeNull()
  // The same document and the same component instances: nothing was reloaded.
  expect((screen.getByLabelText('chat') as HTMLTextAreaElement).value).toBe('not sent yet')
})

test('a window with typed input stays where it is and asks; staying keeps the input', async () => {
  const { router } = setup('/form')
  await screen.findByText('Form')
  fireEvent.input(screen.getByLabelText('note'), { target: { value: 'half a thought' } })

  // The worker still gets its answer: the window took the target over and opens no second one.
  expect(await click('/accounts')).toEqual(taken)

  const dialog = await screen.findByRole('dialog', { name: t.openTitle })
  expect(dialog.textContent).toContain(t.openDescription)
  expect(router.state.location.pathname).toBe('/form')
  expect((screen.getByLabelText('note') as HTMLInputElement).value).toBe('half a thought')
  // Focus starts on the choice that loses nothing.
  expect(document.activeElement).toBe(screen.getByRole('button', { name: t.openStay }))

  fireEvent.click(screen.getByRole('button', { name: t.openStay }))

  expect(screen.queryByRole('dialog')).toBeNull()
  await waitFor(() => expect(router.state.status).toBe('idle'))
  expect(router.state.location.pathname).toBe('/form')
  expect((screen.getByLabelText('note') as HTMLInputElement).value).toBe('half a thought')
  // Still unsaved: the next click asks again, and Escape stays too.
  await click('/accounts')
  fireEvent.keyDown(await screen.findByRole('dialog'), { key: 'Escape' })
  expect(screen.queryByRole('dialog')).toBeNull()
  expect(router.state.location.pathname).toBe('/form')
})

test('only the owner’s choice opens the notification, in the app language', async () => {
  const { router } = setup('/form', {}, 'en')
  await screen.findByText('Form')
  fireEvent.input(screen.getByLabelText('note'), { target: { value: 'half a thought' } })
  await click('/accounts')

  await screen.findByRole('dialog', { name: en.notifications.openTitle })
  fireEvent.click(screen.getByRole('button', { name: en.notifications.openLeave }))

  await screen.findByText('Accounts')
  expect(router.state.location.pathname).toBe('/accounts')
  expect(screen.queryByRole('dialog')).toBeNull()
  // The page and its input are gone with the owner's consent; the next page starts clean.
  expect(hasUnsavedInput()).toBe(false)
  await click('/notifications')
  await screen.findByText('Notifications')
})

test('the choice to open is asked once: a page’s own leave guard does not ask again', async () => {
  const { router } = setup('/guarded')
  await screen.findByText('Guarded')
  fireEvent.change(screen.getByLabelText('setting'), { target: { value: 'changed' } })
  await click('/accounts')

  fireEvent.click(await screen.findByRole('button', { name: t.openLeave }))

  await screen.findByText('Accounts')
  expect(router.state.location.pathname).toBe('/accounts')
})

test('the task form is not left without the owner’s choice, whether they typed or only chose', async () => {
  const TaskPage = () => <TaskForm busy={false} save={() => {}} />
  for (const enter of [
    () => fireEvent.input(screen.getByLabelText(de.tasks.name), { target: { value: 'Call the plumber' } }),
    // A chip or menu holds its choice without a field: a click inside the form counts.
    () => fireEvent.click(screen.getByRole('button', { name: de.tasks.recurrence })),
  ]) {
    const { router, view } = setup('/tasks', { '/tasks': TaskPage })
    await screen.findByLabelText(de.tasks.name)
    expect(hasUnsavedInput()).toBe(false)
    enter()

    await click('/accounts')

    await screen.findByRole('dialog', { name: t.openTitle })
    expect(router.state.location.pathname).toBe('/tasks')
    expect(screen.getByLabelText(de.tasks.name)).toBeTruthy()
    view.unmount()
    forgetInput()
  }
})

test('a dictation that is not sent yet holds the window, and a sent one lets it go', async () => {
  const original = { recorder: globalThis.MediaRecorder, media: navigator.mediaDevices }
  class FakeRecorder {
    state = 'inactive'; mimeType = 'audio/webm'
    listeners = new Map<string, ((event: { data?: Blob }) => void)[]>()
    addEventListener(name: string, listener: (event: { data?: Blob }) => void) {
      this.listeners.set(name, [...(this.listeners.get(name) ?? []), listener])
    }
    emit(name: string, event: { data?: Blob } = {}) { for (const listener of this.listeners.get(name) ?? []) listener(event) }
    start() {
      this.state = 'recording'
      queueMicrotask(() => this.emit('dataavailable', { data: new Blob(['synthetic-capture'], { type: 'audio/webm' }) }))
    }
    stop() { this.state = 'inactive'; queueMicrotask(() => this.emit('stop')) }
    static isTypeSupported() { return true }
  }
  Object.assign(globalThis, { MediaRecorder: FakeRecorder })
  Object.defineProperty(navigator, 'mediaDevices', { configurable: true, value: { getUserMedia: async () => ({ getTracks: () => [{ stop() {} }] }) } })
  try {
    const onLock = () => {}, onTranscript = () => {}
    const submit = async (body: { request_id: string }) => ({ request_id: body.request_id, text: 'Synthetischer Satz.' })
    const Dictation = () => <AudioRecorder format="audio/webm" limits={{ max_upload_bytes: 1_000_000, max_duration_seconds: 60 } as never}
      disabled={false} onLock={onLock} onTranscript={onTranscript} submit={submit as never} />
    const { router } = setup('/dictation', { '/dictation': Dictation })
    // The microphone button is no form field and sits in no form: the recorder itself holds the window.
    fireEvent.click(await screen.findByRole('button', { name: de.audio.record }))
    await screen.findByRole('button', { name: de.audio.stopAndUpload })

    await click('/accounts')

    await screen.findByRole('dialog', { name: t.openTitle })
    expect(router.state.location.pathname).toBe('/dictation')
    fireEvent.click(screen.getByRole('button', { name: t.openStay }))
    // The recording is still there and can be sent.
    await act(async () => { fireEvent.click(screen.getByRole('button', { name: de.audio.stopAndUpload })) })
    await screen.findByRole('button', { name: de.audio.record })

    await click('/accounts')

    await screen.findByText('Accounts')
    expect(screen.queryByRole('dialog')).toBeNull()
  } finally {
    Object.assign(globalThis, { MediaRecorder: original.recorder })
    Object.defineProperty(navigator, 'mediaDevices', { configurable: true, value: original.media })
  }
})

test('over the open calendar editor, Escape and a click beside the question answer only the question', async () => {
  const closed: string[] = []
  const sources = [{ id: 's', name: 'Planung', is_active: true, capabilities: ['read', 'write'] }] as SourceOut[]
  const CalendarPage = () => <EventDialog mode="create" initial={{ date: '2026-11-20', minute: 540 }} sources={sources} onClose={() => { closed.push('editor') }} />
  const { router } = setup('/calendar', { '/calendar': CalendarPage })
  const editor = await screen.findByRole('dialog', { name: de.calendar.newEvent })
  const title = () => screen.getByLabelText(de.calendar.eventTitle) as HTMLInputElement
  fireEvent.change(title(), { target: { value: 'Not saved yet' } })
  title().focus()

  for (const answer of [
    (question: HTMLElement) => fireEvent.keyDown(question, { key: 'Escape' }),
    (question: HTMLElement) => fireEvent.mouseDown(question.parentElement!),
  ]) {
    await click('/accounts')
    const question = await screen.findByRole('dialog', { name: t.openTitle })
    // The question is on top and holds the focus; the editor beneath is the older dialog.
    expect(screen.getAllByRole('dialog')).toEqual([editor, question])
    expect(question.contains(document.activeElement)).toBe(true)

    answer(question)

    // Only the question is gone. The editor is still open with what was entered, and has the focus back.
    expect(screen.getAllByRole('dialog')).toEqual([editor])
    expect(closed).toEqual([])
    expect(title().value).toBe('Not saved yet')
    expect(document.activeElement).toBe(title())
    expect(router.state.location.pathname).toBe('/calendar')
  }

  // With the question gone the key is the editor's own again.
  fireEvent.keyDown(title(), { key: 'Escape' })
  expect(closed).toEqual(['editor'])
})

test('over the running voice dialog the question lies on top, and staying keeps the conversation', async () => {
  const original = { context: globalThis.AudioContext, socket: globalThis.WebSocket, secure: globalThis.isSecureContext, media: navigator.mediaDevices }
  class FakeSocket {
    static OPEN = 1
    readyState = 1; bufferedAmount = 0; binaryType = ''
    onopen?: () => void; onclose?: () => void
    constructor() { queueMicrotask(() => this.onopen?.()) }
    send() {} close() { this.readyState = 3; this.onclose?.() }
  }
  class FakeContext {
    sampleRate = 24000; destination = {}
    async resume() {} async close() {}
    createMediaStreamSource() { return { connect() {} } }
    createScriptProcessor() { return { connect() {}, disconnect() {}, onaudioprocess: null } }
  }
  Object.assign(globalThis, { AudioContext: FakeContext, WebSocket: FakeSocket, isSecureContext: true })
  Object.defineProperty(navigator, 'mediaDevices', { configurable: true, value: { getUserMedia: async () => ({ getTracks: () => [{ stop() {} }] }) } })
  const status = spyOn(sdk, 'audioLiveStatus').mockResolvedValue({ data: { available: true } } as never)
  // The app's own rules decide which of the two covers the other.
  const styles = document.createElement('style')
  styles.textContent = readFileSync(new URL('../styles/ds-app.css', import.meta.url), 'utf8')
  document.head.append(styles)
  try {
    const Voice = () => <LiveVoice conversationId="c" contextKey="c" disabled={false} registerStop={() => {}} stopChat={() => {}} send={async () => undefined} />
    const { router } = setup('/voice', { '/voice': Voice })
    fireEvent.click(await screen.findByLabelText(de.audio.liveStart))
    await screen.findByText(de.audio.liveListening)
    const voice = screen.getByRole('dialog', { name: de.audio.liveTitle })

    await click('/accounts')

    const question = await screen.findByRole('dialog', { name: t.openTitle })
    // Both layers cover the whole window and hang in <body>, so their levels compare directly: the
    // higher one is seen and takes the pointer. The voice dialog used to lie over the question.
    const layers = [voice.parentElement!, question.parentElement!]
    for (const layer of layers) expect(layer.parentElement).toBe(document.body)
    const [voiceLevel, questionLevel] = layers.map(layer => Number(getComputedStyle(layer).zIndex))
    expect(voiceLevel).toBeGreaterThan(0)
    expect(questionLevel).toBeGreaterThan(voiceLevel!)
    // Pointer and keyboard agree: the focus is in the question too.
    expect(question.contains(document.activeElement)).toBe(true)

    fireEvent.click(screen.getByRole('button', { name: t.openStay }))

    expect(screen.getAllByRole('dialog')).toEqual([voice])
    expect(screen.getByText(de.audio.liveListening)).toBeTruthy()
    expect(router.state.location.pathname).toBe('/voice')
  } finally {
    styles.remove()
    status.mockRestore()
    Object.assign(globalThis, { AudioContext: original.context, WebSocket: original.socket, isSecureContext: original.secure })
    Object.defineProperty(navigator, 'mediaDevices', { configurable: true, value: original.media })
  }
})

test('the question’s level is above every other level of the app', async () => {
  const root = new URL('..', import.meta.url).pathname
  const levels: { file: string; selector: string; level: number }[] = []
  for await (const file of new Bun.Glob('**/*.{css,ts,tsx}').scan({ cwd: root })) {
    if (file.includes('.test.')) continue
    const source = readFileSync(`${root}${file}`, 'utf8')
    if (!file.endsWith('.css')) {
      // A level set in code, or an element in the browser's top layer, would escape the style sheets below.
      expect({ file, outsideStyleSheets: /zIndex|z-\[|showModal\(|requestFullscreen\(/u.test(source) }).toEqual({ file, outsideStyleSheets: false })
      continue
    }
    for (const [, selector = '', body = ''] of source.replace(/\/\*[\s\S]*?\*\//gu, '').matchAll(/([^{}]+)\{([^{}]*)\}/gu)) {
      const value = /(?:^|;)\s*z-index\s*:\s*([^;]+)/u.exec(body)?.[1]?.trim()
      if (value !== undefined) levels.push({ file, selector: selector.trim(), level: Number(value) })
    }
  }
  const level = (selector: string) => levels.filter(item => item.selector === selector).map(item => item.level)
  // Every level is a plain number, so the comparison below misses none.
  expect(levels.filter(item => !Number.isInteger(item.level))).toEqual([])
  const [top, ...more] = level('.le-scrim--top')
  expect(more).toEqual([])
  // The overlays the question can open over: dialogs and the drawer, menus, tooltips, the voice dialog.
  expect([level('.le-scrim'), level('.le-menu'), level('.le-tooltip'), level('.le-voice-overlay')]).toEqual([[50], [55], [60], [70]])
  expect(levels.filter(item => item.selector !== '.le-scrim--top' && item.level >= top!)).toEqual([])
})

test('what was entered counts until the owner leaves that page themselves', async () => {
  const { router } = setup('/form')
  await screen.findByText('Form')
  fireEvent.input(screen.getByLabelText('note'), { target: { value: 'half a thought' } })
  expect(hasUnsavedInput()).toBe(true)

  // Their own way to another page discards the page's state, and the note of it with it.
  await act(async () => { await router.navigate({ to: '/' }) })
  await screen.findByText('Chat')
  expect(hasUnsavedInput()).toBe(false)

  await click('/accounts')
  await screen.findByText('Accounts')
  expect(screen.queryByRole('dialog')).toBeNull()
})

test('a window that already shows the target stays as it is', async () => {
  const { router } = setup('/form')
  await screen.findByText('Form')
  fireEvent.input(screen.getByLabelText('note'), { target: { value: 'half a thought' } })

  expect(await click('/form')).toEqual(taken)

  expect(screen.queryByRole('dialog')).toBeNull()
  await waitFor(() => expect(router.state.status).toBe('idle'))
  expect((screen.getByLabelText('note') as HTMLInputElement).value).toBe('half a thought')
})

test('a target that would leave the app leads to the notification list instead', async () => {
  const { router } = setup('/')
  await screen.findByText('Chat')

  for (const target of ['/\t/other.example.test/', '/.//other.example.test/']) {
    await act(async () => { await router.navigate({ to: '/' }) })
    await click(target)
    await screen.findByText('Notifications')
    expect(router.state.location.pathname).toBe('/notifications')
  }
})

test('other messages move nothing and get no answer, and the listener goes with the page', async () => {
  const { router, view } = setup('/')
  await screen.findByText('Chat')

  for (const data of [null, 'text', { target: '/accounts' }, { type: 'other', target: '/accounts' }]) expect(await workerSays(data)).toEqual([])
  await waitFor(() => expect(router.state.status).toBe('idle'))
  expect(router.state.location.pathname).toBe('/')

  expect(listeners.size).toBe(1)
  view.unmount()
  expect(listeners.size).toBe(0)
})
