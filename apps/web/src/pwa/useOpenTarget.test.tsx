// i18n-exempt: synthetic routes, browser API names and test labels.
import { afterEach, expect, spyOn, test } from 'bun:test'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { createMemoryHistory, createRootRoute, createRoute, createRouter, Outlet, RouterProvider, useBlocker, useLocation } from '@tanstack/react-router'
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { readFileSync } from 'node:fs'
import { useState, type ReactNode } from 'react'
import * as sdk from '../api/generated/sdk.gen'
import type { SourceOut } from '../api/generated/types.gen'
import { EventDialog } from '../calendar/EventDialog'
import { LiveVoice } from '../chat/LiveVoice'
import { de } from '../i18n/de'
import { en } from '../i18n/en'
import { I18nProvider } from '../i18n/I18n'
import { OpenTargetPrompt } from './OpenTargetPrompt'
import { OPEN_TARGET_MESSAGE } from './target'

type Listener = (event: MessageEvent) => void

let listeners: Set<Listener>
let startedMessages = 0
const t = de.notifications

/** A page that keeps what is typed in its own state, as a form does. */
function FormPage() {
  const [note, setNote] = useState('')
  return <><p>Form</p><input aria-label="note" value={note} onChange={event => setNote(event.target.value)} /></>
}

/**
 * A page whose state no field shows and no input event announces: a choice made with a button
 * outside any form, like a chosen model or prompt template, and text that arrived without typing,
 * like a dictation's transcript.
 */
function ChoicePage() {
  const [choice, setChoice] = useState('none')
  const [transcript, setTranscript] = useState('')
  return <><p>Choice: {choice}</p><p>Transcript: {transcript}</p>
    <button onClick={() => setChoice('large model')}>Choose</button>
    <button onClick={() => setTranscript('a dictated sentence')}>Dictate</button></>
}

/** A page with its own leave guard, like a settings page with unsaved changes. */
function GuardedPage() {
  useBlocker({ shouldBlockFn: () => true, withResolver: true })
  return <><p>Guarded</p><input aria-label="setting" defaultValue="" /></>
}

function setup(path: string, pages: Record<string, () => ReactNode> = {}, locale: 'de' | 'en' = 'de') {
  listeners = new Set()
  startedMessages = 0
  Object.defineProperty(navigator, 'serviceWorker', {
    configurable: true,
    value: {
      addEventListener: (type: string, listener: Listener) => { if (type === 'message') listeners.add(listener) },
      removeEventListener: (type: string, listener: Listener) => { if (type === 'message') listeners.delete(listener) },
      startMessages: () => { startedMessages += 1 },
    },
  })
  // As in the app: the prompt sits in the document, the chat text lives above the pages
  // (`chat/session.tsx`), and each page's own state is keyed by its path (`routes/_app.tsx`).
  function Layout() {
    const [draft, setDraft] = useState('')
    const pathname = useLocation({ select: location => location.pathname })
    return <>
      <textarea aria-label="chat" value={draft} onChange={event => setDraft(event.target.value)} />
      <div key={pathname}><Outlet /></div>
      <OpenTargetPrompt />
    </>
  }
  const root = createRootRoute({ component: Layout })
  const page = (route: string, component: () => ReactNode) => createRoute({ getParentRoute: () => root, path: route, component })
  const text = (label: string) => () => <p>{label}</p>
  const all: Record<string, () => ReactNode> = { '/': text('Chat'), '/accounts': text('Accounts'), '/notifications': text('Notifications'), '/form': FormPage, '/choice': ChoicePage, '/guarded': GuardedPage, ...pages }
  const router = createRouter({
    routeTree: root.addChildren(Object.entries(all).map(([route, component]) => page(route, component))),
    history: createMemoryHistory({ initialEntries: [path] }),
  })
  const query = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  query.setQueryData(['audio', 'capabilities'], null)
  return { router, view: render(<QueryClientProvider client={query}><I18nProvider locale={locale}><RouterProvider router={router} /></I18nProvider></QueryClientProvider>) }
}

/** Deliver one worker message to the mounted page. */
async function workerSays(data: unknown): Promise<void> {
  await act(async () => { for (const listener of listeners) listener({ data } as MessageEvent) })
}

const click = (target: string) => workerSays({ type: OPEN_TARGET_MESSAGE, target })

/**
 * The `--le-z-*` layer tokens as an element can see them: only those declared on `:root` count.
 * A token declared on another selector is invisible to elements outside it, so its `var()` is invalid there.
 */
function visibleLayers(css: string) {
  const layers = new Map<string, number>()
  // Only top-level rules count: a `:root` block inside `@media` and other at-rules applies conditionally.
  const stack: string[] = []
  let buffer = ''
  for (const char of css.replace(/\/\*[\s\S]*?\*\//gu, '')) {
    if (char === '{') { stack.push(buffer.trim()); buffer = '' }
    else if (char === '}') {
      const selector = stack.pop()
      if (selector === ':root' && stack.length === 0) for (const [, name = '', number = ''] of buffer.matchAll(/(--le-z-[\w-]+)\s*:\s*(\d+)\s*;/gu)) layers.set(name, Number(number))
      buffer = ''
    } else buffer += char
  }
  return layers
}

test('a layer token counts only where it is declared on :root', () => {
  expect([...visibleLayers(':root { --le-z-top: 80; --le-z-bar: 5; }')]).toEqual([['--le-z-top', 80], ['--le-z-bar', 5]])
  expect([...visibleLayers('.le-panel { --le-z-top: 80; }')]).toEqual([])
  expect([...visibleLayers('/* :root { --le-z-top: 80; } */ .x { --le-z-top: 80; }')]).toEqual([])
  expect([...visibleLayers('@media (min-width: 640px) { :root { --le-z-top: 80; } }')]).toEqual([])
  expect([...visibleLayers('@media print { :root { --le-z-top: 80; } } :root { --le-z-bar: 5; }')]).toEqual([['--le-z-bar', 5]])
})

afterEach(() => {
  cleanup()
  delete (navigator as { serviceWorker?: unknown }).serviceWorker
})

test('a window on another page asks even when nothing was entered, and the owner’s choice goes through the router', async () => {
  const { router } = setup('/')
  await screen.findByText('Chat')
  expect(startedMessages).toBe(1)

  await click('/accounts?from=push')

  // The window did not move: no check decides what a page holds, so the owner does.
  await screen.findByRole('dialog', { name: t.openTitle })
  await waitFor(() => expect(router.state.status).toBe('idle'))
  expect(router.state.location.href).toBe('/')
  expect(screen.getByText('Chat')).toBeTruthy()
  fireEvent.input(screen.getByLabelText('chat'), { target: { value: 'not sent yet' } })

  fireEvent.click(screen.getByRole('button', { name: t.openLeave }))

  await screen.findByText('Accounts')
  expect(router.state.location.href).toBe('/accounts?from=push')
  expect(screen.queryByRole('dialog')).toBeNull()
  // The same document and the same component instances: nothing was reloaded.
  expect((screen.getByLabelText('chat') as HTMLTextAreaElement).value).toBe('not sent yet')
})

test('a page keeps what no input event shows: a choice made with a button and text that was not typed', async () => {
  const { router } = setup('/choice')
  // Nothing typed, chosen in a field, pasted or clicked inside a form: only the page knows its state.
  fireEvent.click(await screen.findByRole('button', { name: 'Choose' }))
  fireEvent.click(screen.getByRole('button', { name: 'Dictate' }))

  await click('/accounts')

  await screen.findByRole('dialog', { name: t.openTitle })
  fireEvent.click(screen.getByRole('button', { name: t.openStay }))
  await waitFor(() => expect(router.state.status).toBe('idle'))
  expect(router.state.location.pathname).toBe('/choice')
  expect(screen.getByText('Choice: large model')).toBeTruthy()
  expect(screen.getByText('Transcript: a dictated sentence')).toBeTruthy()
})

test('a window with typed input stays where it is and asks; staying keeps the input', async () => {
  const { router } = setup('/form')
  await screen.findByText('Form')
  fireEvent.input(screen.getByLabelText('note'), { target: { value: 'half a thought' } })

  await click('/accounts')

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
  // The next click asks again, and Escape stays too.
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
  // The page the owner opened is a page like any other: the next click asks there too.
  await click('/notifications')
  await screen.findByRole('dialog', { name: en.notifications.openTitle })
  expect(router.state.location.pathname).toBe('/accounts')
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

test('a save that fails in the calendar editor does not take the focus from the question above it', async () => {
  const sources = [{ id: 's', name: 'Planung', is_active: true, capabilities: ['read', 'write'] }] as SourceOut[]
  const CalendarPage = () => <EventDialog mode="create" initial={{ date: '2026-11-20', minute: 540 }} sources={sources} onClose={() => {}} />
  let fail!: (reason: Error) => void
  const create = spyOn(sdk, 'calendarEventCreate').mockImplementation(() => new Promise((_, reject) => { fail = reject }) as never)
  try {
    setup('/calendar', { '/calendar': CalendarPage })
    const editor = await screen.findByRole('dialog', { name: de.calendar.newEvent })
    fireEvent.change(screen.getByLabelText(de.calendar.eventTitle), { target: { value: 'Not saved yet' } })
    fireEvent.click(screen.getByRole('button', { name: de.calendar.eventSave }))
    await waitFor(() => expect(create).toHaveBeenCalledTimes(1))

    // The notification is clicked while the save is under way.
    await click('/accounts')
    const question = await screen.findByRole('dialog', { name: t.openTitle })
    const open = screen.getByRole('button', { name: t.openLeave })
    open.focus()

    // The save fails, and the editor focuses itself to show the outcome (`EventDialog.tsx`).
    await act(async () => { fail(new Error('offline')) })
    await within(editor).findByText(de.calendar.check)

    // The focus is still in the question, on the button it was on. Enter or Space act there and not behind it.
    expect(question.contains(document.activeElement)).toBe(true)
    expect(document.activeElement).toBe(open)

    // The editor's claim is kept for when the question is answered.
    fireEvent.click(screen.getByRole('button', { name: t.openStay }))
    expect(screen.getAllByRole('dialog')).toEqual([editor])
    expect(document.activeElement).toBe(editor)
  } finally {
    create.mockRestore()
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

/** Runs `run` with a voice conversation under way on `/voice`, in a document that carries the app's style sheet. */
async function withVoice(run: (voice: HTMLElement, router: ReturnType<typeof setup>['router']) => Promise<void>) {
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
    await run(screen.getByRole('dialog', { name: de.audio.liveTitle }), router)
  } finally {
    styles.remove()
    status.mockRestore()
    Object.assign(globalThis, { AudioContext: original.context, WebSocket: original.socket, isSecureContext: original.secure })
    Object.defineProperty(navigator, 'mediaDevices', { configurable: true, value: original.media })
  }
}

test('over the running voice dialog the question lies on top, and staying keeps the conversation', () => withVoice(async (voice, router) => {
  await click('/accounts')

  const question = await screen.findByRole('dialog', { name: t.openTitle })
  // Both layers cover the whole window and hang in <body>, so their levels compare directly: the
  // higher one is seen and takes the pointer. The voice dialog used to lie over the question.
  const layers = [voice.parentElement!, question.parentElement!]
  for (const layer of layers) expect(layer.parentElement).toBe(document.body)
  // jsdom does not resolve `var()`, so the level is read as the style sheets state it and the
  // `--le-z-*` variable is looked up in ds.css.
  const variables = visibleLayers(readFileSync(new URL('../styles/ds.css', import.meta.url), 'utf8'))
  const rules = [...readFileSync(new URL('../styles/ds-app.css', import.meta.url), 'utf8').replace(/\/\*[\s\S]*?\*\//gu, '').matchAll(/([^{}]+)\{([^{}]*)\}/gu)]
  const levelOf = (layer: HTMLElement) => {
    // The computed value if jsdom keeps it, otherwise the last matching rule of the style sheet.
    let raw = getComputedStyle(layer).zIndex.trim()
    if (!/^-?\d+$/u.test(raw) && !raw.startsWith('var(')) {
      for (const [, selector = '', body = ''] of rules) {
        const value = /(?:^|;)\s*z-index\s*:\s*([^;]+)/u.exec(body)?.[1]?.trim()
        if (value !== undefined && selector.split(',').some(part => /^\s*\.[\w-]+\s*$/u.test(part) && layer.matches(part.trim()))) raw = value
      }
    }
    const name = /^var\((--le-z-[\w-]+)\)$/u.exec(raw)?.[1]
    return name ? (variables.get(name) ?? Number.NaN) : Number(raw)
  }
  const [voiceLevel, questionLevel] = layers.map(levelOf)
  expect(voiceLevel).toBeGreaterThan(0)
  expect(questionLevel).toBeGreaterThan(voiceLevel!)
  // Pointer and keyboard agree: the focus is in the question too.
  expect(question.contains(document.activeElement)).toBe(true)

  fireEvent.click(screen.getByRole('button', { name: t.openStay }))

  expect(screen.getAllByRole('dialog')).toEqual([voice])
  expect(screen.getByText(de.audio.liveListening)).toBeTruthy()
  expect(router.state.location.pathname).toBe('/voice')
}))

test('a voice conversation that ends beneath the question does not take the focus from it', () => withVoice(async () => {
  await click('/accounts')
  const question = await screen.findByRole('dialog', { name: t.openTitle })
  const hidden = Object.getOwnPropertyDescriptor(document, 'hidden')
  try {
    // The window goes to the background, which ends the conversation (`LiveVoice.tsx`).
    Object.defineProperty(document, 'hidden', { configurable: true, get: () => true })
    await act(async () => { document.dispatchEvent(new Event('visibilitychange')) })
  } finally {
    if (hidden) Object.defineProperty(document, 'hidden', hidden)
    else delete (document as { hidden?: boolean }).hidden
  }

  // The voice dialog is gone and wants the focus back on its button, behind the question.
  expect(screen.getAllByRole('dialog')).toEqual([question])
  const start = screen.getByLabelText(de.audio.liveStart)
  expect(question.contains(document.activeElement)).toBe(true)
  expect(document.activeElement).toBe(screen.getByRole('button', { name: t.openStay }))

  // Once the question is answered the focus goes where the voice dialog returned it.
  fireEvent.click(screen.getByRole('button', { name: t.openStay }))
  expect(screen.queryByRole('dialog')).toBeNull()
  expect(document.activeElement).toBe(start)
}))

test('the question’s level is above every other level of the app', async () => {
  const root = new URL('..', import.meta.url).pathname
  const levels: { file: string; selector: string; level: number }[] = []
  // Levels are literals or `--le-z-*` variables defined once in ds.css; resolve both to numbers.
  const variables = visibleLayers(readFileSync(`${root}styles/ds.css`, 'utf8'))
  expect([...variables.keys()].length).toBeGreaterThan(0)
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
      const name = value === undefined ? undefined : /^var\((--le-z-[\w-]+)\)$/u.exec(value)?.[1]
      if (value !== undefined) levels.push({ file, selector: selector.trim(), level: name ? (variables.get(name) ?? Number.NaN) : Number(value) })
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

test('a window that already shows the target stays as it is and asks nothing', async () => {
  const { router } = setup('/form')
  await screen.findByText('Form')
  fireEvent.input(screen.getByLabelText('note'), { target: { value: 'half a thought' } })

  await click('/form')

  expect(screen.queryByRole('dialog')).toBeNull()
  await waitFor(() => expect(router.state.status).toBe('idle'))
  expect((screen.getByLabelText('note') as HTMLInputElement).value).toBe('half a thought')

  // A question that was still open is settled by a click that leads to this very page.
  await click('/accounts')
  await screen.findByRole('dialog', { name: t.openTitle })
  await click('/form')
  expect(screen.queryByRole('dialog')).toBeNull()
  expect(router.state.location.pathname).toBe('/form')
})

test('a push about important mail opens the inbox with its account, unread and important filters', async () => {
  // The target as `mail_target` in `api/notifications/triggers.py` stores it.
  const target = '/mail?account=%5B%22acc-1%22%5D&unread=true&important=true'
  const { router } = setup('/', { '/mail': () => <p>Inbox</p> })
  await screen.findByText('Chat')

  await click(target)
  fireEvent.click(await screen.findByRole('button', { name: t.openLeave }))

  await screen.findByText('Inbox')
  expect(router.state.location.pathname).toBe('/mail')
  expect(router.state.location.search).toEqual({ account: ['acc-1'], unread: true, important: true })
  // The window shows that filtered inbox now, so the same click again has nothing to ask.
  await waitFor(() => expect(router.state.status).toBe('idle'))
  await click(target)
  expect(screen.queryByRole('dialog')).toBeNull()
})

test('a target that would leave the app leads to the notification list instead', async () => {
  const { router } = setup('/')
  await screen.findByText('Chat')

  for (const target of ['/\t/other.example.test/', '/.//other.example.test/']) {
    await act(async () => { await router.navigate({ to: '/' }) })
    await click(target)
    fireEvent.click(await screen.findByRole('button', { name: t.openLeave }))
    await screen.findByText('Notifications')
    expect(router.state.location.pathname).toBe('/notifications')
  }
})

test('other messages move nothing, and the listener goes with the page', async () => {
  const { router, view } = setup('/')
  await screen.findByText('Chat')

  for (const data of [null, 'text', { target: '/accounts' }, { type: 'other', target: '/accounts' }]) await workerSays(data)
  expect(screen.queryByRole('dialog')).toBeNull()
  await waitFor(() => expect(router.state.status).toBe('idle'))
  expect(router.state.location.pathname).toBe('/')

  expect(listeners.size).toBe(1)
  view.unmount()
  expect(listeners.size).toBe(0)
})
