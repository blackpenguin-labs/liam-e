import { afterEach, expect, test } from 'bun:test'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { de } from '../i18n/de'
import { en } from '../i18n/en'
import { I18nProvider } from '../i18n/I18n'
import { AudioRecorder } from './AudioRecorder'

const limits = { max_upload_bytes: 1_000_000, max_duration_seconds: 60 } as never

afterEach(() => cleanup())

test('a capture under way survives the language losing its check and uploads its bytes; no new one starts (#309, #311)', async () => {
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
    const uploads: string[] = []
    const submit = async (body: { file: Blob; request_id: string }) => {
      uploads.push(await body.file.text())
      return { request_id: body.request_id, text: 'Synthetischer Satz.' }
    }
    // Stable callbacks, as the composer's useCallback ones: a rerender must not reset the capture.
    const onLock = () => {}
    const transcripts: string[] = []
    const onTranscript = (text: string) => { transcripts.push(text) }
    const client = new QueryClient()
    client.setQueryData(['audio', 'capabilities'], null)
    const view = (locale: 'de' | 'en', available: boolean) => <QueryClientProvider client={client}><I18nProvider locale={locale}>
      <AudioRecorder format="audio/webm" limits={limits} disabled={false} available={available}
        onLock={onLock} onTranscript={onTranscript} submit={submit as never} /></I18nProvider></QueryClientProvider>
    const { rerender } = render(view('de', true))
    fireEvent.click(screen.getByRole('button', { name: de.audio.record }))
    await screen.findByRole('button', { name: de.audio.stopAndUpload })
    // The app language switches from German to English mid-capture, and English has no passed check (#311).
    rerender(view('en', false))
    await act(async () => { fireEvent.click(screen.getByRole('button', { name: en.audio.stopAndUpload })) })
    await waitFor(() => expect(uploads).toEqual(['synthetic-capture']))
    expect(transcripts).toEqual(['Synthetischer Satz.'])
    expect(screen.queryByRole('button', { name: en.audio.record })).toBeNull()
  } finally {
    Object.assign(globalThis, { MediaRecorder: original.recorder })
    Object.defineProperty(navigator, 'mediaDevices', { configurable: true, value: original.media })
  }
})

test('dictation takes the audio session only while the microphone runs and gives it back on every end path', async () => {
  const original = { recorder: globalThis.MediaRecorder, media: navigator.mediaDevices, hidden: Object.getOwnPropertyDescriptor(document, 'hidden') }
  const session = { type: 'ambient' as string }
  const atMicrophone: string[] = []
  let deny = false
  Object.defineProperty(navigator, 'audioSession', { configurable: true, value: session })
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
  Object.defineProperty(navigator, 'mediaDevices', { configurable: true, value: { getUserMedia: async () => {
    atMicrophone.push(session.type)
    if (deny) throw new Error('denied')
    return { getTracks: () => [{ stop() {} }] }
  } } })
  try {
    const uploads: string[] = []
    // The upload stays pending until the test opens the gate, so the session can be
    // asserted while the upload is still in flight.
    let openUploadGate!: () => void
    const uploadGate = new Promise<void>(resolve => { openUploadGate = resolve })
    const submit = async (body: { file: Blob; request_id: string }) => {
      uploads.push(await body.file.text())
      await uploadGate
      return { request_id: body.request_id, text: 'Synthetischer Satz.' }
    }
    const onLock = () => {}
    const transcripts: string[] = []
    const onTranscript = (text: string) => { transcripts.push(text) }
    const client = new QueryClient()
    client.setQueryData(['audio', 'capabilities'], null)
    render(<QueryClientProvider client={client}><I18nProvider locale="de">
      <AudioRecorder format="audio/webm" limits={limits} disabled={false}
        onLock={onLock} onTranscript={onTranscript} submit={submit as never} /></I18nProvider></QueryClientProvider>)

    // Start: the session is taken before the microphone opens.
    fireEvent.click(screen.getByRole('button', { name: de.audio.record }))
    await screen.findByRole('button', { name: de.audio.stopAndUpload })
    expect(atMicrophone).toEqual(['play-and-record'])
    expect(session.type).toBe('play-and-record')

    // Stop and upload: the session is given back when the microphone stops. The upload
    // promise is still pending here, so only the reset at stop time can satisfy this —
    // the reset when the upload completes runs later.
    fireEvent.click(screen.getByRole('button', { name: de.audio.stopAndUpload }))
    await waitFor(() => expect(uploads).toEqual(['synthetic-capture']))
    expect(session.type).toBe('ambient')
    openUploadGate()
    await waitFor(() => expect(transcripts).toEqual(['Synthetischer Satz.']))
    expect(session.type).toBe('ambient')

    // Discard gives it back too.
    fireEvent.click(screen.getByRole('button', { name: de.audio.record }))
    await screen.findByRole('button', { name: de.audio.stopAndUpload })
    expect(session.type).toBe('play-and-record')
    fireEvent.click(screen.getByRole('button', { name: de.audio.discard }))
    expect(session.type).toBe('ambient')

    // Hiding the page mid-recording stops the microphone and gives the session back.
    fireEvent.click(screen.getByRole('button', { name: de.audio.record }))
    await screen.findByRole('button', { name: de.audio.stopAndUpload })
    expect(session.type).toBe('play-and-record')
    Object.defineProperty(document, 'hidden', { configurable: true, value: true })
    await act(async () => { document.dispatchEvent(new Event('visibilitychange')) })
    expect(session.type).toBe('ambient')
    Object.defineProperty(document, 'hidden', { configurable: true, value: false })
    fireEvent.click(screen.getByRole('button', { name: de.audio.discard }))

    // A refused microphone ends the attempt and gives the session back.
    deny = true
    fireEvent.click(screen.getByRole('button', { name: de.audio.record }))
    expect(await screen.findByText(de.audio.microphoneError)).toBeTruthy()
    expect(session.type).toBe('ambient')
  } finally {
    Object.assign(globalThis, { MediaRecorder: original.recorder })
    Object.defineProperty(navigator, 'mediaDevices', { configurable: true, value: original.media })
    delete (navigator as { audioSession?: unknown }).audioSession
    if (original.hidden) Object.defineProperty(document, 'hidden', original.hidden)
    else delete (document as unknown as Record<string, unknown>).hidden
  }
})

test('a stale dictation attempt whose microphone resolves late does not reset a newer attempt\'s audio session', async () => {
  const original = { recorder: globalThis.MediaRecorder, media: navigator.mediaDevices }
  const session = { type: 'ambient' as string }
  Object.defineProperty(navigator, 'audioSession', { configurable: true, value: session })
  const permissionResolvers: ((stream: unknown) => void)[] = []
  const stopped: string[] = []
  const track = (name: string) => ({ stop: () => { stopped.push(name) } })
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
  Object.defineProperty(navigator, 'mediaDevices', { configurable: true, value: { getUserMedia: () =>
    new Promise(resolve => { permissionResolvers.push(resolve) }),
  } })
  try {
    // Stable callbacks, as the composer's useCallback ones: a rerender must not reset the capture.
    const onLock = () => {}
    const onTranscript = () => {}
    const client = new QueryClient()
    client.setQueryData(['audio', 'capabilities'], null)
    render(<QueryClientProvider client={client}><I18nProvider locale="de">
      <AudioRecorder format="audio/webm" limits={limits} disabled={false}
        onLock={onLock} onTranscript={onTranscript} /></I18nProvider></QueryClientProvider>)

    // First attempt: the microphone request stays pending.
    fireEvent.click(screen.getByRole('button', { name: de.audio.record }))
    await waitFor(() => expect(permissionResolvers).toHaveLength(1))
    expect(session.type).toBe('play-and-record')
    // Cancel it while the microphone request is still pending.
    fireEvent.click(screen.getByRole('button', { name: de.audio.cancel }))
    expect(session.type).toBe('ambient')
    // Second attempt: starts and takes the session again.
    fireEvent.click(screen.getByRole('button', { name: de.audio.record }))
    await waitFor(() => expect(permissionResolvers).toHaveLength(2))
    expect(session.type).toBe('play-and-record')
    // The second attempt's microphone resolves; it is now the active capture.
    await act(async () => { permissionResolvers[1]!({ getTracks: () => [track('second')] }) })
    await screen.findByRole('button', { name: de.audio.stopAndUpload })
    expect(session.type).toBe('play-and-record')
    // The first (stale) attempt's microphone resolves late. It must stop its own track but must
    // not reset the second attempt's session to ambient.
    await act(async () => { permissionResolvers[0]!({ getTracks: () => [track('first')] }) })
    expect(stopped).toEqual(['first'])
    expect(session.type).toBe('play-and-record')
    // Ending the second attempt gives the session back.
    fireEvent.click(screen.getByRole('button', { name: de.audio.discard }))
    expect(session.type).toBe('ambient')
  } finally {
    Object.assign(globalThis, { MediaRecorder: original.recorder })
    Object.defineProperty(navigator, 'mediaDevices', { configurable: true, value: original.media })
    delete (navigator as { audioSession?: unknown }).audioSession
  }
})

test('a recorder error during dictation gives the audio session back', async () => {
  const original = { recorder: globalThis.MediaRecorder, media: navigator.mediaDevices }
  const session = { type: 'ambient' as string }
  Object.defineProperty(navigator, 'audioSession', { configurable: true, value: session })
  const recorders: FakeRecorder[] = []
  class FakeRecorder {
    state = 'inactive'; mimeType = 'audio/webm'
    listeners = new Map<string, ((event: { data?: Blob }) => void)[]>()
    constructor() { recorders.push(this) }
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
    const onLock = () => {}
    const onTranscript = () => {}
    const client = new QueryClient()
    client.setQueryData(['audio', 'capabilities'], null)
    render(<QueryClientProvider client={client}><I18nProvider locale="de">
      <AudioRecorder format="audio/webm" limits={limits} disabled={false}
        onLock={onLock} onTranscript={onTranscript} /></I18nProvider></QueryClientProvider>)
    // Capture starts successfully and takes the session.
    fireEvent.click(screen.getByRole('button', { name: de.audio.record }))
    await screen.findByRole('button', { name: de.audio.stopAndUpload })
    expect(session.type).toBe('play-and-record')
    // The recorder reports an error mid-capture: the attempt fails and gives the session back.
    act(() => { recorders[0]!.emit('error') })
    expect(session.type).toBe('ambient')
    expect(await screen.findByText(de.audio.microphoneError)).toBeTruthy()
  } finally {
    Object.assign(globalThis, { MediaRecorder: original.recorder })
    Object.defineProperty(navigator, 'mediaDevices', { configurable: true, value: original.media })
    delete (navigator as { audioSession?: unknown }).audioSession
  }
})
