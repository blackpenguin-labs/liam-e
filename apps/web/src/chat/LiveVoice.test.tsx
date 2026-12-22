import { afterEach, beforeEach, expect, mock, spyOn, test } from 'bun:test'
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import * as sdk from '../api/generated/sdk.gen'
import { unwrap } from '../api/unwrap'
import { I18nProvider } from '../i18n/I18n'
import { LiveVoice, liveAudio, playReply } from './LiveVoice'
import type { PlaybackReport } from './transport'

const original = { fetch: globalThis.fetch, AudioContext: globalThis.AudioContext, WebSocket: globalThis.WebSocket, secure: globalThis.isSecureContext, media: navigator.mediaDevices }
beforeEach(() => { spyOn(sdk, 'audioLiveStatus').mockResolvedValue({ data: { available: true } } as never) })
afterEach(() => { cleanup(); mock.restore(); Object.assign(globalThis, { fetch: original.fetch, AudioContext: original.AudioContext, WebSocket: original.WebSocket, isSecureContext: original.secure }); Object.defineProperty(navigator, 'mediaDevices', { value: original.media, configurable: true }) })

test('status uses the generated client and cancels its request on unmount', async () => {
  let signal: AbortSignal | undefined
  spyOn(sdk, 'audioLiveStatus').mockImplementation(((options: { signal: AbortSignal }) => {
    signal = options.signal
    return new Promise(() => {})
  }) as never)
  Object.assign(globalThis, { AudioContext: class {}, isSecureContext: true })
  Object.defineProperty(navigator, 'mediaDevices', { configurable: true, value: { getUserMedia: () => {} } })
  const view = render(<LiveVoice conversationId="c" contextKey="c" disabled={false} registerStop={() => {}} stopChat={() => {}} send={async () => undefined} />)
  await waitFor(() => expect(signal).toBeDefined())
  expect(signal?.aborted).toBe(false)
  view.unmount()
  expect(signal?.aborted).toBe(true)
})

test('voice controls use the English catalogue', async () => {
  Object.assign(globalThis, { AudioContext: class {}, isSecureContext: true })
  Object.defineProperty(navigator, 'mediaDevices', { configurable: true, value: { getUserMedia: () => {} } })
  render(<I18nProvider locale="en"><LiveVoice conversationId="c" contextKey="c" disabled={false} registerStop={() => {}} stopChat={() => {}} send={async () => undefined} /></I18nProvider>)
  expect(await screen.findByLabelText('Start voice mode')).toBeTruthy()
})

test('generated speech client returns chunks without buffering and respects cancellation', async () => {
  let canceled = false
  const controller = new AbortController()
  const source = new ReadableStream<Uint8Array>({ start(stream) { stream.enqueue(new Uint8Array([1, 2])) }, cancel() { canceled = true } })
  const fetchStream = (async (request: Request) => {
    expect(request.signal.aborted).toBe(false)
    expect(await request.json()).toEqual({ conversation_id: 'c', message_id: 'm' })
    return new Response(source, { headers: { 'Content-Type': 'application/octet-stream' } })
  }) as typeof fetch
  const result = await unwrap(sdk.audioLiveSpeech({ body: { conversation_id: 'c', message_id: 'm' }, baseUrl: 'http://localhost', parseAs: 'stream', signal: controller.signal, throwOnError: true, fetch: fetchStream })) as unknown as ReadableStream<Uint8Array>
  const reader = result.getReader()
  expect((await reader.read()).value).toEqual(new Uint8Array([1, 2]))
  await reader.cancel()
  controller.abort()
  expect(canceled).toBe(true)
})

test('suspends microphone transport and ignores late events until explicit interruption and reconnect', async () => {
  const sockets: FakeSocket[] = [], sent: string[] = []
  let stoppedChat = 0, frames = 0
  let processor!: { onaudioprocess: ((event: { inputBuffer: { getChannelData: () => Float32Array } }) => void) | null; connect: () => void; disconnect: () => void }
  class FakeSocket {
    static OPEN = 1
    readyState = 1; bufferedAmount = 0; binaryType = ''
    onopen?: () => void; onerror?: () => void; onclose?: () => void; onmessage?: (e: { data: string }) => void
    constructor() { sockets.push(this); queueMicrotask(() => this.onopen?.()) }
    send() { frames++ } close() { this.readyState = 3; this.onclose?.() }
    emit(value: object) { this.onmessage?.({ data: JSON.stringify(value) }) }
  }
  class FakeContext {
    sampleRate = 24000; destination = {}
    async resume() {} async close() {}
    createMediaStreamSource() { return { connect() {} } }
    createScriptProcessor() { processor = { connect() {}, disconnect() {}, onaudioprocess: null }; return processor }
  }
  Object.assign(globalThis, { AudioContext: FakeContext, WebSocket: FakeSocket, isSecureContext: true })
  Object.defineProperty(navigator, 'mediaDevices', { configurable: true, value: { getUserMedia: async () => ({ getTracks: () => [{ stop() {} }] }) } })
  render(<LiveVoice conversationId="c" contextKey="c" disabled={false} registerStop={() => {}} stopChat={() => { stoppedChat++ }} send={text => { sent.push(text); return new Promise(() => {}) }} />)
  fireEvent.click(await screen.findByLabelText('Sprachmodus starten'))
  await screen.findByText('Zuhören')
  const process = () => processor.onaudioprocess?.({ inputBuffer: { getChannelData: () => new Float32Array([0.5, -0.5]) } })
  process(); expect(frames).toBe(1)
  const first = sockets[0]!
  await act(async () => { first.emit({ type: 'turn.start' }); first.emit({ type: 'transcription.text.delta', text: 'Hallo' }); first.emit({ type: 'turn.end' }); await new Promise(resolve => setTimeout(resolve, 510)) })
  expect(sent).toEqual(['Hallo']); expect(first.readyState).toBe(3)
  process(); first.emit({ type: 'turn.start' }); first.emit({ type: 'transcription.text.delta', text: 'Echo' }); first.emit({ type: 'turn.end' })
  expect(frames).toBe(1); expect(stoppedChat).toBe(0)
  fireEvent.click(screen.getByRole('button', { name: 'Antwort unterbrechen' }))
  expect(document.activeElement).toBe(screen.getByRole('button', { name: 'Sprachmodus beenden' }))
  expect(screen.getByText('Zuhören wird fortgesetzt')).toBeTruthy()
  expect(screen.queryByText('Mikrofon wird gestartet')).toBeNull()
  expect(stoppedChat).toBe(1); process(); expect(frames).toBe(1)
  await waitFor(() => expect(sockets.length).toBe(2), { timeout: 1500 })
  await screen.findByText('Zuhören'); process(); expect(frames).toBe(2)
  first.emit({ type: 'turn.start' }); first.emit({ type: 'transcription.text.delta', text: 'late' }); first.emit({ type: 'turn.end' })
  expect(sent).toEqual(['Hallo'])
  fireEvent.click(screen.getByLabelText('Sprachmodus beenden'))
})

test.each([true, undefined])('words appear while they are spoken only with an own recognizer (shows_words: %p)', async shows_words => {
  const status = spyOn(sdk, 'audioLiveStatus').mockResolvedValue({ data: { available: true, shows_words } } as never)
  let ws!: FakeSocket
  class FakeSocket {
    static OPEN = 1
    readyState = 1; bufferedAmount = 0; binaryType = ''
    onopen?: () => void; onerror?: () => void; onclose?: () => void; onmessage?: (e: { data: string }) => void
    constructor() { ws = this; queueMicrotask(() => this.onopen?.()) }
    send() {} close() { this.readyState = 3; this.onclose?.() }
    emit(value: object) { this.onmessage?.({ data: JSON.stringify(value) }) }
  }
  class FakeContext {
    sampleRate = 24000; destination = {}
    async resume() {} async close() {}
    createMediaStreamSource() { return { connect() {} } }
    createScriptProcessor() { return { connect() {}, disconnect() {}, onaudioprocess: null } }
  }
  Object.assign(globalThis, { AudioContext: FakeContext, WebSocket: FakeSocket, isSecureContext: true })
  Object.defineProperty(navigator, 'mediaDevices', { configurable: true, value: { getUserMedia: async () => ({ getTracks: () => [{ stop() {} }] }) } })
  render(<LiveVoice conversationId="c" contextKey="c" disabled={false} registerStop={() => {}} stopChat={() => {}} send={() => new Promise(() => {})} />)
  fireEvent.click(await screen.findByLabelText('Sprachmodus starten'))
  await screen.findByText('Zuhören')
  expect(['de', 'en']).toContain((status.mock.calls[0]![0] as { query: { locale: string } }).query.locale)
  const words = () => document.querySelector('.le-voice-words')?.textContent
  act(() => { ws.emit({ type: 'turn.start' }); ws.emit({ type: 'transcription.text.delta', text: ' Was steht' }) })
  expect(words()).toBe(shows_words ? 'Was steht' : undefined)
  act(() => { ws.emit({ type: 'transcription.text.delta', text: ' heute an' }) })
  expect(words()).toBe(shows_words ? 'Was steht heute an' : undefined)
  await act(async () => { ws.emit({ type: 'turn.end' }); await new Promise(resolve => setTimeout(resolve, 510)) })
  // The question stays in view while liam-e thinks, and goes once listening resumes.
  expect(words()).toBe(shows_words ? 'Was steht heute an' : undefined)
  fireEvent.click(screen.getByRole('button', { name: 'Antwort unterbrechen' }))
  expect(words()).toBeUndefined()
  fireEvent.click(screen.getByLabelText('Sprachmodus beenden'))
})

test('two synthetic turns play audio, interruption and ending release resources', async () => {
  let ws: FakeSocket, stopped = 0, played = 0, closed = 0
  const decoded: Float32Array[] = []
  const requests: string[] = []
  class FakeSocket {
    static OPEN = 1
    readyState = 1; bufferedAmount = 0; binaryType = ''
    onopen?: () => void; onerror?: () => void; onclose?: () => void; onmessage?: (e: { data: string }) => void
    constructor() { ws = this; queueMicrotask(() => this.onopen?.()) }
    send() {} close() { closed++; this.onclose?.() }
    emit(value: object) { this.onmessage?.({ data: JSON.stringify(value) }) }
  }
  class FakeContext {
    sampleRate = 24000; currentTime = 0; destination = {}
    async resume() {} async close() { closed++ }
    createMediaStreamSource() { return { connect() {} } }
    createScriptProcessor() { return { connect() {}, disconnect() {}, onaudioprocess: null } }
    createBuffer(_channels: number, length: number, rate: number) { expect(rate).toBe(24000); const samples = new Float32Array(length); decoded.push(samples); return { duration: 0, getChannelData: () => samples } }
    createBufferSource() { return { connect() {}, start() { played++; queueMicrotask(() => this.onended?.()) }, stop() {}, onended: null as (() => void) | null, buffer: null } }
  }
  Object.assign(globalThis, { AudioContext: FakeContext, WebSocket: FakeSocket, isSecureContext: true })
  Object.defineProperty(navigator, 'mediaDevices', { configurable: true, value: { getUserMedia: async () => ({ getTracks: () => [{ stop: () => { stopped++ } }] }) } })
  render(<LiveVoice conversationId="c1" contextKey="c1" disabled={false} registerStop={() => {}} stopChat={() => {}} send={async (text, audio) => { requests.push(text); audio!.push('AAA='); audio!.push('AD8='); await audio!.end(); return { conversationId: 'c1', messageId: `m${requests.length}` } }} />)
  fireEvent.click(await screen.findByLabelText('Sprachmodus starten'))
  await waitFor(() => expect(screen.getByText('Zuhören')).toBeTruthy())
  expect(screen.getByRole('dialog', { name: 'Sprachmodus' })).toBeTruthy()
  expect(document.activeElement).toBe(screen.getByLabelText('Sprachmodus beenden'))
  const turn = async (text: string) => { await act(async () => { ws.emit({ type: 'turn.start' }); ws.emit({ type: 'transcription.text.delta', text }); ws.emit({ type: 'turn.end' }); await new Promise(resolve => setTimeout(resolve, 510)) }) }
  await turn('Merk dir: Die Testente ist gelb.')
  await waitFor(() => expect(played).toBe(1))
  await waitFor(() => expect(screen.getByText('Zuhören')).toBeTruthy())
  await turn('Welche Farbe hat die Testente?')
  await waitFor(() => expect(played).toBe(2))
  expect(decoded.map(samples => [...samples])).toEqual([[0.5], [0.5]])
  expect(requests).toEqual(['Merk dir: Die Testente ist gelb.', 'Welche Farbe hat die Testente?'])
  fireEvent.click(screen.getByLabelText('Sprachmodus beenden'))
  expect(stopped).toBe(1); expect(closed).toBeGreaterThanOrEqual(2)
})

test('denied microphone permission leaves no running session', async () => {
  class FakeContext { async resume() {} async close() {} }
  Object.assign(globalThis, { AudioContext: FakeContext, isSecureContext: true })
  Object.defineProperty(navigator, 'mediaDevices', { configurable: true, value: { getUserMedia: async () => { throw new Error('denied') } } })
  globalThis.fetch = (async () => Response.json({ available: true })) as unknown as typeof fetch
  render(<LiveVoice conversationId="c" contextKey="c" disabled={false} registerStop={() => {}} stopChat={() => {}} send={async () => undefined} />)
  fireEvent.click(await screen.findByLabelText('Sprachmodus starten'))
  expect(await screen.findByText('Sprachmodus nicht verfügbar')).toBeTruthy()
})

test('navigation while microphone permission is pending stops the late track', async () => {
  let resolvePermission!: (stream: unknown) => void, stopped = 0
  class FakeContext { async resume() {} async close() {} }
  Object.assign(globalThis, { AudioContext: FakeContext, isSecureContext: true })
  Object.defineProperty(navigator, 'mediaDevices', { configurable: true, value: { getUserMedia: () => new Promise(resolve => { resolvePermission = resolve }) } })
  globalThis.fetch = (async () => Response.json({ available: true })) as unknown as typeof fetch
  const view = render(<LiveVoice conversationId="c" contextKey="c" disabled={false} registerStop={() => {}} stopChat={() => {}} send={async () => undefined} />)
  fireEvent.click(await screen.findByLabelText('Sprachmodus starten'))
  await waitFor(() => expect(resolvePermission).toBeDefined())
  view.unmount()
  await act(async () => { resolvePermission({ getTracks: () => [{ stop: () => { stopped++ } }] }) })
  expect(stopped).toBe(1)
})

test('the mode can be ended while permission is pending', async () => {
  let resolvePermission!: (stream: unknown) => void, stopped = 0
  class FakeContext { async resume() {} async close() {} }
  Object.assign(globalThis, { AudioContext: FakeContext, isSecureContext: true })
  Object.defineProperty(navigator, 'mediaDevices', { configurable: true, value: { getUserMedia: () => new Promise(resolve => { resolvePermission = resolve }) } })
  globalThis.fetch = (async () => Response.json({ available: true })) as unknown as typeof fetch
  render(<LiveVoice conversationId="c" contextKey="c" disabled={false} registerStop={() => {}} stopChat={() => {}} send={async () => undefined} />)
  fireEvent.click(await screen.findByLabelText('Sprachmodus starten'))
  await waitFor(() => expect(resolvePermission).toBeDefined())
  fireEvent.keyDown(document.body, { key: 'Escape' })
  await act(async () => { resolvePermission({ getTracks: () => [{ stop: () => { stopped++ } }] }) })
  expect(stopped).toBe(1)
  expect(screen.getByLabelText('Sprachmodus starten')).toBeTruthy()
  expect(document.activeElement).toBe(screen.getByLabelText('Sprachmodus starten'))
})


test('playback stays active until the audio source actually ends', async () => {
  const node = { buffer: null, onended: null as (() => void) | null, connect() {}, start() {}, stop() {} }
  const context = { currentTime: 0, destination: {}, createBuffer: () => ({ duration: 0.01, getChannelData: () => new Float32Array(1) }), createBufferSource: () => node }
  spyOn(sdk, 'audioLiveSpeech').mockResolvedValue({ data: new ReadableStream({ start(c) { c.enqueue(new Uint8Array([0, 0, 0, 63])); c.close() } }) } as never)
  let finished = false
  const playing = playReply(context as unknown as AudioContext, { conversationId: 'c', messageId: 'm' }, new AbortController().signal).then(() => { finished = true })
  await new Promise(resolve => setTimeout(resolve, 40))
  expect(finished).toBe(false)
  node.onended?.()
  await playing
  expect(finished).toBe(true)
})

// Synthetic float32 PCM in little-endian base64: 0.5, 0.5 followed by one stray byte, and a NaN.
const HALF = 'AAAAPw==', HALF_AND_STRAY_BYTE = 'AAAAPwE=', NOT_A_NUMBER = 'AADAfw=='

/**
 * A fake audio context whose sources end only when the test says so. Its clock follows
 * `performance.now()`; `seconds` overrides each buffer's length, per buffer when it is a list.
 */
function fakePlayback(seconds?: number | number[]) {
  const nodes: { started: number; stopped: number; onended: (() => void) | null }[] = []
  let listeners: (() => void)[] = []
  let resumes = 0
  const context = {
    get currentTime() { return performance.now() / 1000 }, destination: {}, state: 'running',
    addEventListener: (_type: string, listener: () => void) => { listeners.push(listener) },
    removeEventListener: (_type: string, listener: () => void) => { listeners = listeners.filter(other => other !== listener) },
    resume: async () => { resumes++ },
    createBuffer: (_channels: number, length: number) => ({ duration: (Array.isArray(seconds) ? seconds[nodes.length] : seconds) ?? length / 24000, getChannelData: () => new Float32Array(length) }),
    createBufferSource: () => {
      const node = { started: 0, stopped: 0, onended: null as (() => void) | null, buffer: null, connect() {}, start() { node.started++ }, stop() { node.stopped++ } }
      nodes.push(node); return node
    },
  }
  const endAll = () => nodes.forEach(node => node.onended?.())
  const setState = (state: string) => { context.state = state; [...listeners].forEach(listener => listener()) }
  return { context: context as unknown as AudioContext, nodes, endAll, setState, resumes: () => resumes, listeners: () => listeners.length }
}

const settle = () => new Promise(resolve => setTimeout(resolve, 10))
const bytes = (encoded: string) => Uint8Array.from(atob(encoded), char => char.charCodeAt(0))

test('a trailing partial sample is dropped without cutting audio that is already scheduled (#232)', async () => {
  const { context, nodes, endAll } = fakePlayback()
  spyOn(sdk, 'audioLiveSpeech').mockResolvedValue({ data: new ReadableStream({ start(c) { c.enqueue(new Uint8Array([0, 0, 0, 63, 1])); c.close() } }) } as never)
  let finished = false
  const playing = playReply(context, { conversationId: 'c', messageId: 'm' }, new AbortController().signal).then(() => { finished = true })
  await settle()
  expect(nodes.map(node => [node.started, node.stopped])).toEqual([[1, 0]])
  expect(finished).toBe(false)
  endAll(); await playing
  expect(nodes[0]?.stopped).toBe(0)
})

test('a decoding error keeps the audio already scheduled and fails only after it ended (#232)', async () => {
  const { context, nodes, endAll } = fakePlayback()
  spyOn(sdk, 'audioLiveSpeech').mockResolvedValue({ data: new ReadableStream({ start(c) { c.enqueue(new Uint8Array([0, 0, 0, 63])); c.enqueue(new Uint8Array([0, 0, 192, 127])); c.close() } }) } as never)
  let outcome: unknown
  const playing = playReply(context, { conversationId: 'c', messageId: 'm' }, new AbortController().signal).then(() => { outcome = 'resolved' }, error => { outcome = (error as Error).message })
  await settle()
  expect(nodes.map(node => [node.started, node.stopped])).toEqual([[1, 0]])  // the bad chunk is never scheduled
  expect(outcome).toBeUndefined()
  endAll(); await playing
  expect(outcome).toBe('audio_unavailable')
  expect(nodes[0]?.stopped).toBe(0)
})

test('a queue that drains between the filler and the answer does not end playback early (#232)', async () => {
  const { context, nodes, endAll } = fakePlayback()
  let stream!: ReadableStreamDefaultController<Uint8Array>
  spyOn(sdk, 'audioLiveSpeech').mockResolvedValue({ data: new ReadableStream({ start(c) { stream = c } }) } as never)
  let finished = false
  const playing = playReply(context, { conversationId: 'c', messageId: 'm' }, new AbortController().signal).then(() => { finished = true })
  await settle()
  stream.enqueue(bytes(HALF)); await settle()
  nodes[0]?.onended?.(); await settle()  // the filler has played out, the answer is still on its way
  expect(finished).toBe(false)
  stream.enqueue(bytes(HALF)); stream.close(); await settle()
  expect(nodes.map(node => node.started)).toEqual([1, 1])
  expect(finished).toBe(false)
  endAll(); await playing
  expect(finished).toBe(true)
})

test.each([
  [{ playback: 'complete' }, [HALF, HALF]],
  [{ playback: 'complete', reason: 'trailing_bytes' }, [HALF, HALF_AND_STRAY_BYTE]],
  [{ playback: 'cut', reason: 'playback_error' }, [HALF, NOT_A_NUMBER, HALF]],
  [{ playback: 'complete', reason: 'no_audio' }, []],
] as [PlaybackReport, string[]][])('live playback reports %o with its acknowledgement and never cuts scheduled audio (#232)', async (expected, chunks) => {
  const { context, nodes, endAll } = fakePlayback()
  const audio = liveAudio(context, new AbortController().signal, () => {})
  for (const chunk of chunks) { audio.push(chunk); await settle() }  // a chunk after a decoding error is ignored, not thrown
  const ended = audio.end()
  await settle()
  endAll()
  expect(await ended).toEqual(expected)
  expect(nodes.every(node => node.stopped === 0)).toBe(true)
})

test('live playback reports a speech failure from the server as audio_failed (#232)', async () => {
  const { context, nodes } = fakePlayback()
  const audio = liveAudio(context, new AbortController().signal, () => {})
  audio.push(HALF); await settle()
  audio.fail(false)
  expect(await audio.end()).toEqual({ playback: 'cut', reason: 'audio_failed' })
  expect(nodes[0]?.stopped).toBe(1)
})

test.each(['interrupted', 'suspended'])('an iOS audio context that becomes %s while audio is queued reports a cut (#232)', async state => {
  const { context, endAll, setState } = fakePlayback()
  const audio = liveAudio(context, new AbortController().signal, () => {})
  setState(state); setState('running')  // before any audio is queued: nothing was cut
  audio.push(HALF); await settle()
  setState(state); setState('running')
  const ended = audio.end()
  await settle(); endAll()
  expect(await ended).toEqual({ playback: 'cut', reason: state })
})

test('an interruption with no audio queued is not reported as a cut (#232)', async () => {
  const { context, endAll, setState } = fakePlayback()
  const audio = liveAudio(context, new AbortController().signal, () => {})
  setState('interrupted'); setState('running')
  audio.push(HALF); await settle()
  const ended = audio.end()
  await settle(); endAll()
  expect(await ended).toEqual({ playback: 'complete' })
})

test('scheduled audio that ends sooner than its length reports ended_early (#232)', async () => {
  // Two seconds of audio whose sources all report their end at once, as when a platform stops them silently.
  const { context, nodes, endAll } = fakePlayback(1)
  const audio = liveAudio(context, new AbortController().signal, () => {})
  audio.push(HALF); audio.push(HALF); await settle()
  const ended = audio.end()
  await settle(); endAll()
  expect(await ended).toEqual({ playback: 'cut', reason: 'ended_early' })
  expect(nodes.every(node => node.stopped === 0)).toBe(true)
})

test.each([
  ['cut at once', 0, { playback: 'cut', reason: 'ended_early' }],
  ['played to its end', 2000, { playback: 'complete' }],
] as [string, number, PlaybackReport][])('a reply after a pause behind the filler that is %s is judged against its own end (#232)', async (_case, replyPlays, expected) => {
  let now = 1000
  spyOn(performance, 'now').mockImplementation(() => now)
  const { context, nodes } = fakePlayback([1, 2])  // a one-second filler, then a two-second reply
  const audio = liveAudio(context, new AbortController().signal, () => {})
  audio.push(HALF); await settle()
  now += 1000; nodes[0]?.onended?.()  // the filler played to its end
  now += 5000  // the model needs five seconds for the reply
  audio.push(HALF); await settle()
  const ended = audio.end(); await settle()
  now += replyPlays; nodes[1]?.onended?.()
  expect(await ended).toEqual(expected)
})

test('a queued source that ends early is reported even when the queue still plays to its end (#232)', async () => {
  let now = 1000
  spyOn(performance, 'now').mockImplementation(() => now)
  const { context, nodes } = fakePlayback(1)
  const audio = liveAudio(context, new AbortController().signal, () => {})
  audio.push(HALF); audio.push(HALF); audio.push(HALF); await settle()  // three seconds queued at once
  const ended = audio.end(); await settle()
  now = 1500; nodes[1]?.onended?.()  // the second second is dropped before it even starts
  now = 2000; nodes[0]?.onended?.()
  now = 4000; nodes[2]?.onended?.()  // the last source still ends on time
  expect(await ended).toEqual({ playback: 'cut', reason: 'ended_early' })
})

test.each([
  ['every piece ends at once', [0, 0, 0, 0], { playback: 'cut', reason: 'ended_early' }],
  ['one piece ends at once', [250, 0, 250, 250], { playback: 'cut', reason: 'ended_early' }],
  ['every piece plays to its end', [250, 250, 250, 250], { playback: 'complete' }],
  ['every end is reported late', [260, 260, 260, 260], { playback: 'complete' }],
  // A render callback renders the last frames of each piece one callback ahead of real time: 10 ms
  // (480 frames at 48 kHz), or about 21 ms (1,024 frames at 48 kHz) as is plausible on iOS.
  ['each of forty pieces ends one callback early', Array<number>(40).fill(240), { playback: 'complete' }],
  ['each of forty pieces ends one iOS-sized callback early', Array<number>(40).fill(250 - 1024 / 48), { playback: 'complete' }],
] as [string, number[], PlaybackReport][])('quarter-second pieces arriving at playback rate are judged per pending period when %s (#232)', async (_case, plays, expected) => {
  let now = 1000
  spyOn(performance, 'now').mockImplementation(() => now)
  // The server sends at most 24,000 bytes per piece, 250 ms of audio. Arriving at playback rate, no
  // piece waits behind another, so one that ends at once is no more than its own length early.
  const { context, nodes } = fakePlayback(0.25)
  const audio = liveAudio(context, new AbortController().signal, () => {})
  for (const [piece, played] of plays.entries()) {
    audio.push(HALF); await settle()
    now += played; nodes[piece]?.onended?.()
    now += Math.max(0, 250 - played)  // the next piece arrives a quarter second after this one
  }
  expect(await audio.end()).toEqual(expected)
})

test('submitting a voice turn closes only the transcription socket, and an iOS interruption is reported (#232)', async () => {
  let ws!: FakeSocket, microphones = 0, trackStops = 0, contextCloses = 0, resumes = 0, processorStops = 0
  const sockets: FakeSocket[] = []
  const nodes: { onended: (() => void) | null }[] = []
  const contexts: FakeContext[] = []
  const reports: unknown[] = []
  const atSubmit: unknown[] = []
  class FakeSocket {
    static OPEN = 1
    readyState = 1; bufferedAmount = 0; binaryType = ''
    onopen?: () => void; onerror?: () => void; onclose?: () => void; onmessage?: (e: { data: string }) => void
    constructor() { ws = this; sockets.push(this); queueMicrotask(() => this.onopen?.()) }
    send() {} close() { this.readyState = 3; this.onclose?.() }
    emit(value: object) { this.onmessage?.({ data: JSON.stringify(value) }) }
  }
  class FakeContext {
    sampleRate = 24000; currentTime = 0; destination = {}; state = 'running'
    listeners: (() => void)[] = []
    constructor() { contexts.push(this) }
    addEventListener(_type: string, listener: () => void) { this.listeners.push(listener) }
    removeEventListener(_type: string, listener: () => void) { this.listeners = this.listeners.filter(other => other !== listener) }
    setState(state: string) { this.state = state; [...this.listeners].forEach(listener => listener()) }
    async resume() { resumes++ }
    async suspend() { throw new Error('a voice turn must never suspend the context') }
    async close() { contextCloses++ }
    createMediaStreamSource() { return { connect() {} } }
    createScriptProcessor() { return { connect() {}, disconnect() { processorStops++ }, onaudioprocess: null } }
    createBuffer(_channels: number, length: number) { return { duration: length / 24000, getChannelData: () => new Float32Array(length) } }
    createBufferSource() { const node = { connect() {}, start() {}, stop() {}, onended: null as (() => void) | null, buffer: null }; nodes.push(node); return node }
  }
  Object.assign(globalThis, { AudioContext: FakeContext, WebSocket: FakeSocket, isSecureContext: true })
  Object.defineProperty(navigator, 'mediaDevices', { configurable: true, value: { getUserMedia: async () => { microphones++; return { getTracks: () => [{ stop: () => { trackStops++ } }] } } } })
  render(<LiveVoice conversationId="c1" contextKey="c1" disabled={false} registerStop={() => {}} stopChat={() => {}} send={async (_text, audio) => {
    atSubmit.push([sockets[0]!.readyState, contexts[0]!.state, trackStops, processorStops, contextCloses])
    audio!.push(HALF); await settle()
    // An iOS audio-session interruption pauses the queued audio; when it ends, the context runs on.
    contexts[0]!.setState('interrupted'); contexts[0]!.setState('running')
    const ended = audio!.end(); await settle()
    nodes.forEach(node => node.onended?.())
    reports.push(await ended)
    return { conversationId: 'c1', messageId: 'm1' }
  }} />)
  fireEvent.click(await screen.findByLabelText('Sprachmodus starten'))
  await waitFor(() => expect(screen.getByText('Zuhören')).toBeTruthy())
  const resumesAtStart = resumes
  await act(async () => { ws.emit({ type: 'turn.start' }); ws.emit({ type: 'transcription.text.delta', text: 'Wie heißt die Testente?' }); ws.emit({ type: 'turn.end' }); await new Promise(resolve => setTimeout(resolve, 510)) })
  await waitFor(() => expect(reports).toHaveLength(1))
  // At submit the transcription socket was closed; the context, microphone and processor were untouched.
  expect(atSubmit).toEqual([[3, 'running', 0, 0, 0]])
  expect(reports[0]).toEqual({ playback: 'cut', reason: 'interrupted' })
  expect(resumes).toBe(resumesAtStart)
  await waitFor(() => expect(screen.getByText('Zuhören')).toBeTruthy())
  expect(sockets).toHaveLength(2)
  expect([contexts.length, microphones, trackStops, processorStops, contextCloses]).toEqual([1, 1, 0, 0, 0])
  fireEvent.click(screen.getByLabelText('Sprachmodus beenden'))
  expect([trackStops, contextCloses]).toEqual([1, 1])
})

test('a transient STT reconnect failure is retried without ending voice mode', async () => {
  const sockets: FakeSocket[] = []
  class FakeSocket {
    static OPEN = 1
    readyState = 1; bufferedAmount = 0; binaryType = ''
    onopen?: () => void; onerror?: () => void; onclose?: (event?: { code: number }) => void; onmessage?: (e: { data: string }) => void
    constructor() { sockets.push(this); const n = sockets.length; queueMicrotask(() => { if (n === 2) { this.onerror?.(); this.onclose?.({ code: 1013 }) } else this.onopen?.() }) }
    send() {} close() { this.readyState = 3; this.onclose?.({ code: 1000 }) }
  }
  class FakeContext {
    sampleRate = 24000; destination = {}
    async resume() {} async close() {}
    createMediaStreamSource() { return { connect() {} } }
    createScriptProcessor() { return { connect() {}, disconnect() {}, onaudioprocess: null } }
  }
  Object.assign(globalThis, { AudioContext: FakeContext, WebSocket: FakeSocket, isSecureContext: true })
  Object.defineProperty(navigator, 'mediaDevices', { configurable: true, value: { getUserMedia: async () => ({ getTracks: () => [{ stop() {} }] }) } })
  render(<LiveVoice conversationId="c" contextKey="c" disabled={false} registerStop={() => {}} stopChat={() => {}} send={async () => undefined} />)
  fireEvent.click(await screen.findByLabelText('Sprachmodus starten'))
  await screen.findByText('Zuhören')
  await act(async () => { sockets[0]!.onclose?.({ code: 1011 }) })
  await waitFor(() => expect(sockets.length).toBe(3), { timeout: 2500 })
  await screen.findByText('Zuhören')
  expect(screen.queryByText('Sprachmodus nicht verfügbar')).toBeNull()
  fireEvent.click(screen.getByLabelText('Sprachmodus beenden'))
})

test('interrupting streamed speech stops both the current chat and queued audio', async () => {
  let ws!: FakeSocket, stops = 0, audioStops = 0
  class FakeSocket {
    static OPEN = 1
    readyState = 1; bufferedAmount = 0; binaryType = ''
    onopen?: () => void; onclose?: (event?: { code: number }) => void; onmessage?: (event: { data: string }) => void
    constructor() { ws = this; queueMicrotask(() => this.onopen?.()) }
    send() {} close() { this.readyState = 3; this.onclose?.({ code: 1000 }) }
    emit(event: object) { this.onmessage?.({ data: JSON.stringify(event) }) }
  }
  class FakeContext {
    sampleRate = 24000; currentTime = 0; destination = {}
    async resume() {} async close() {}
    createMediaStreamSource() { return { connect() {} } }
    createScriptProcessor() { return { connect() {}, disconnect() {}, onaudioprocess: null } }
    createBuffer() { return { duration: 5, getChannelData: () => new Float32Array(1) } }
    createBufferSource() { return { connect() {}, start() {}, stop() { audioStops++ }, onended: null, buffer: null } }
  }
  Object.assign(globalThis, { AudioContext: FakeContext, WebSocket: FakeSocket, isSecureContext: true })
  Object.defineProperty(navigator, 'mediaDevices', { configurable: true, value: { getUserMedia: async () => ({ getTracks: () => [{ stop() {} }] }) } })
  render(<LiveVoice conversationId="c" contextKey="c" disabled={false} registerStop={() => {}} stopChat={() => { stops++ }} send={(_text, audio) => { audio!.push('AAAAPw=='); return new Promise(() => {}) }} />)
  fireEvent.click(await screen.findByLabelText('Sprachmodus starten'))
  await screen.findByText('Zuhören')
  await act(async () => { ws.emit({ type: 'turn.start' }); ws.emit({ type: 'transcription.text.delta', text: 'Hallo' }); ws.emit({ type: 'turn.end' }); await new Promise(resolve => setTimeout(resolve, 510)) })
  await screen.findByText('Antwortet')
  fireEvent.click(screen.getByRole('button', { name: 'Antwort unterbrechen' }))
  expect(stops).toBe(1); expect(audioStops).toBe(1)
  fireEvent.click(screen.getByLabelText('Sprachmodus beenden'))
})

test('an explicit STT policy close ends voice mode without retrying', async () => {
  let socket!: FakeSocket, count = 0
  class FakeSocket {
    static OPEN = 1
    readyState = 1; bufferedAmount = 0; binaryType = ''
    onopen?: () => void; onclose?: (event?: { code: number }) => void
    constructor() { socket = this; count++; queueMicrotask(() => this.onopen?.()) }
    send() {} close() { this.readyState = 3; this.onclose?.({ code: 1000 }) }
  }
  class FakeContext {
    sampleRate = 24000; destination = {}
    async resume() {} async close() {}
    createMediaStreamSource() { return { connect() {} } }
    createScriptProcessor() { return { connect() {}, disconnect() {}, onaudioprocess: null } }
  }
  Object.assign(globalThis, { AudioContext: FakeContext, WebSocket: FakeSocket, isSecureContext: true })
  Object.defineProperty(navigator, 'mediaDevices', { configurable: true, value: { getUserMedia: async () => ({ getTracks: () => [{ stop() {} }] }) } })
  render(<LiveVoice conversationId="c" contextKey="c" disabled={false} registerStop={() => {}} stopChat={() => {}} send={async () => undefined} />)
  fireEvent.click(await screen.findByLabelText('Sprachmodus starten'))
  await screen.findByText('Zuhören')
  await act(async () => { socket.onclose?.({ code: 1008 }) })
  expect(await screen.findByText('Sprachmodus nicht verfügbar')).toBeTruthy()
  expect(count).toBe(1)
})

test('repeated post-open provider failures stop after three silent sockets', async () => {
  let first!: FakeSocket, count = 0, stopped = 0
  class FakeSocket {
    static OPEN = 1
    readyState = 1; bufferedAmount = 0; binaryType = ''
    onopen?: () => void; onclose?: (event?: { code: number }) => void; onmessage?: (event: { data: string }) => void
    constructor() { const n = ++count; if (n === 1) first = this; queueMicrotask(() => { this.onopen?.(); if (n > 1) setTimeout(() => this.onclose?.({ code: 1011 }), 20) }) }
    send() {} close() { this.readyState = 3; this.onclose?.({ code: 1000 }) }
  }
  class FakeContext {
    sampleRate = 24000; destination = {}
    async resume() {} async close() {}
    createMediaStreamSource() { return { connect() {} } }
    createScriptProcessor() { return { connect() {}, disconnect() {}, onaudioprocess: null } }
  }
  Object.assign(globalThis, { AudioContext: FakeContext, WebSocket: FakeSocket, isSecureContext: true })
  Object.defineProperty(navigator, 'mediaDevices', { configurable: true, value: { getUserMedia: async () => ({ getTracks: () => [{ stop: () => { stopped++ } }] }) } })
  render(<LiveVoice conversationId="c" contextKey="c" disabled={false} registerStop={() => {}} stopChat={() => {}} send={async () => undefined} />)
  fireEvent.click(await screen.findByLabelText('Sprachmodus starten'))
  await screen.findByText('Zuhören')
  await act(async () => { first.onclose?.({ code: 1011 }) })
  await screen.findByText('Sprachmodus nicht verfügbar', {}, { timeout: 5000 })
  expect(count).toBe(3); expect(stopped).toBe(1)
})

test('a valid transcription event resets the post-open failure count', async () => {
  const sockets: FakeSocket[] = []
  class FakeSocket {
    static OPEN = 1
    readyState = 1; bufferedAmount = 0; binaryType = ''
    onopen?: () => void; onclose?: (event?: { code: number }) => void; onmessage?: (event: { data: string }) => void
    constructor() { sockets.push(this); queueMicrotask(() => this.onopen?.()) }
    send() {} close() { this.readyState = 3; this.onclose?.({ code: 1000 }) }
    emit(value: object) { this.onmessage?.({ data: JSON.stringify(value) }) }
  }
  class FakeContext {
    sampleRate = 24000; destination = {}
    async resume() {} async close() {}
    createMediaStreamSource() { return { connect() {} } }
    createScriptProcessor() { return { connect() {}, disconnect() {}, onaudioprocess: null } }
  }
  Object.assign(globalThis, { AudioContext: FakeContext, WebSocket: FakeSocket, isSecureContext: true })
  Object.defineProperty(navigator, 'mediaDevices', { configurable: true, value: { getUserMedia: async () => ({ getTracks: () => [{ stop() {} }] }) } })
  render(<LiveVoice conversationId="c" contextKey="c" disabled={false} registerStop={() => {}} stopChat={() => {}} send={async () => undefined} />)
  fireEvent.click(await screen.findByLabelText('Sprachmodus starten'))
  await screen.findByText('Zuhören')
  await act(async () => { sockets[0]!.onclose?.({ code: 1011 }) })
  await waitFor(() => expect(sockets.length).toBe(2), { timeout: 2000 })
  await screen.findByText('Zuhören')
  await act(async () => { sockets[1]!.emit({ type: 'turn.start' }); sockets[1]!.onclose?.({ code: 1011 }) })
  await waitFor(() => expect(sockets.length).toBe(3), { timeout: 2000 })
  await screen.findByText('Zuhören')
  await act(async () => { sockets[2]!.onclose?.({ code: 1011 }) })
  await waitFor(() => expect(sockets.length).toBe(4), { timeout: 2500 })
  expect(screen.queryByText('Sprachmodus nicht verfügbar')).toBeNull()
  fireEvent.click(screen.getByLabelText('Sprachmodus beenden'))
}, 7000)

test('voice mode takes the audio session before the microphone opens and gives it back when the start fails', async () => {
  const session = { type: 'ambient' as string }
  const atMicrophone: string[] = []
  Object.defineProperty(navigator, 'audioSession', { configurable: true, value: session })
  class FakeContext { async resume() {} async close() {} }
  Object.assign(globalThis, { AudioContext: FakeContext, isSecureContext: true })
  Object.defineProperty(navigator, 'mediaDevices', { configurable: true, value: { getUserMedia: async () => {
    atMicrophone.push(session.type)
    throw new Error('denied')
  } } })
  try {
    render(<LiveVoice conversationId="c" contextKey="c" disabled={false} registerStop={() => {}} stopChat={() => {}} send={async () => undefined} />)
    fireEvent.click(await screen.findByLabelText('Sprachmodus starten'))
    expect(await screen.findByText('Sprachmodus nicht verfügbar')).toBeTruthy()
    expect(atMicrophone).toEqual(['play-and-record'])
    expect(session.type).toBe('ambient')
  } finally {
    delete (navigator as { audioSession?: unknown }).audioSession
  }
})

test('voice mode holds the audio session only while it runs', async () => {
  const session = { type: 'ambient' as string }
  const atMicrophone: string[] = []
  Object.defineProperty(navigator, 'audioSession', { configurable: true, value: session })
  class FakeSocket {
    static OPEN = 1
    readyState = 1; bufferedAmount = 0; binaryType = ''
    onopen?: () => void; onerror?: () => void; onclose?: () => void; onmessage?: (e: { data: string }) => void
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
  Object.defineProperty(navigator, 'mediaDevices', { configurable: true, value: { getUserMedia: async () => {
    atMicrophone.push(session.type)
    return { getTracks: () => [{ stop() {} }] }
  } } })
  try {
    render(<LiveVoice conversationId="c" contextKey="c" disabled={false} registerStop={() => {}} stopChat={() => {}} send={() => new Promise(() => {})} />)
    fireEvent.click(await screen.findByLabelText('Sprachmodus starten'))
    await screen.findByText('Zuhören')
    expect(atMicrophone).toEqual(['play-and-record'])
    expect(session.type).toBe('play-and-record')
    fireEvent.click(screen.getByLabelText('Sprachmodus beenden'))
    expect(session.type).toBe('ambient')
  } finally {
    delete (navigator as { audioSession?: unknown }).audioSession
  }
})

test('a stale voice attempt whose microphone resolves late does not reset a newer attempt\'s audio session', async () => {
  const session = { type: 'ambient' as string }
  Object.defineProperty(navigator, 'audioSession', { configurable: true, value: session })
  const permissionResolvers: ((stream: unknown) => void)[] = []
  class FakeSocket {
    static OPEN = 1
    readyState = 1; bufferedAmount = 0; binaryType = ''
    onopen?: () => void; onerror?: () => void; onclose?: () => void; onmessage?: (e: { data: string }) => void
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
  Object.defineProperty(navigator, 'mediaDevices', { configurable: true, value: { getUserMedia: () =>
    new Promise(resolve => { permissionResolvers.push(resolve) })
  } })
  try {
    render(<LiveVoice conversationId="c" contextKey="c" disabled={false} registerStop={() => {}} stopChat={() => {}} send={() => new Promise(() => {})} />)
    // First attempt: the microphone request stays pending.
    fireEvent.click(await screen.findByLabelText('Sprachmodus starten'))
    await waitFor(() => expect(permissionResolvers).toHaveLength(1))
    expect(session.type).toBe('play-and-record')
    // End the first attempt while its microphone request is still pending.
    fireEvent.click(screen.getByLabelText('Sprachmodus beenden'))
    expect(session.type).toBe('ambient')
    // Second attempt: starts and takes the session again.
    fireEvent.click(await screen.findByLabelText('Sprachmodus starten'))
    await waitFor(() => expect(permissionResolvers).toHaveLength(2))
    expect(session.type).toBe('play-and-record')
    // The second attempt's microphone resolves; it is now the active session.
    await act(async () => { permissionResolvers[1]!({ getTracks: () => [{ stop() {} }] }) })
    await screen.findByText('Zuhören')
    expect(session.type).toBe('play-and-record')
    // The first (stale) attempt's microphone now resolves late. It must stop its own track but
    // must not reset the second attempt's session to ambient.
    await act(async () => { permissionResolvers[0]!({ getTracks: () => [{ stop() {} }] }) })
    expect(session.type).toBe('play-and-record')
    fireEvent.click(screen.getByLabelText('Sprachmodus beenden'))
    expect(session.type).toBe('ambient')
  } finally {
    delete (navigator as { audioSession?: unknown }).audioSession
  }
})

test('a microphone request that resolves while the page is hidden gives the audio session back', async () => {
  const session = { type: 'ambient' as string }
  Object.defineProperty(navigator, 'audioSession', { configurable: true, value: session })
  let resolvePermission!: (stream: unknown) => void
  const stopped: string[] = []
  const originalHidden = Object.getOwnPropertyDescriptor(document, 'hidden')
  class FakeContext { async resume() {} async close() {} }
  Object.assign(globalThis, { AudioContext: FakeContext, isSecureContext: true })
  Object.defineProperty(navigator, 'mediaDevices', { configurable: true, value: { getUserMedia: () =>
    new Promise(resolve => { resolvePermission = resolve }),
  } })
  try {
    render(<LiveVoice conversationId="c" contextKey="c" disabled={false} registerStop={() => {}} stopChat={() => {}} send={() => new Promise(() => {})} />)
    fireEvent.click(await screen.findByLabelText('Sprachmodus starten'))
    await waitFor(() => expect(resolvePermission).toBeDefined())
    expect(session.type).toBe('play-and-record')
    // The page becomes hidden while this attempt's microphone request is pending; no
    // visibilitychange is dispatched, so only the hidden check after the request resolves
    // can stop the track and give the session back.
    Object.defineProperty(document, 'hidden', { configurable: true, value: true })
    await act(async () => { resolvePermission({ getTracks: () => [{ stop: () => { stopped.push('mic') } }] }) })
    expect(stopped).toEqual(['mic'])
    expect(session.type).toBe('ambient')
  } finally {
    delete (navigator as { audioSession?: unknown }).audioSession
    if (originalHidden) Object.defineProperty(document, 'hidden', originalHidden)
    else delete (document as unknown as Record<string, unknown>).hidden
  }
})
