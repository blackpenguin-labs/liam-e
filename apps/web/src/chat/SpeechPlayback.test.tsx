import { afterEach, beforeEach, expect, test } from 'bun:test'
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { useSpeechPlayback } from './SpeechPlayback'

// Read-aloud takes the audio session only for the playback itself and gives it back on every end
// path (stop, end, error, abort, unmount); see audio/session.ts.
const session = { type: 'ambient' as string }
const original = {
  Audio: Object.getOwnPropertyDescriptor(globalThis, 'Audio'),
  create: Object.getOwnPropertyDescriptor(URL, 'createObjectURL'),
  revoke: Object.getOwnPropertyDescriptor(URL, 'revokeObjectURL'),
}

class FakeAudio {
  static instances: FakeAudio[] = []
  static playTypes: string[] = []
  static playError: Error | null = null
  private listeners = new Map<string, () => void>()
  pauses = 0
  removedSrc = false
  constructor(readonly url: string) { FakeAudio.instances.push(this) }
  addEventListener(name: string, listener: () => void) { this.listeners.set(name, listener) }
  emit(name: string) { this.listeners.get(name)?.() }
  play() {
    FakeAudio.playTypes.push(session.type)
    return FakeAudio.playError ? Promise.reject(FakeAudio.playError) : Promise.resolve()
  }
  pause() { this.pauses++ }
  removeAttribute(name: string) { if (name === 'src') this.removedSrc = true }
  load() {}
}

function Harness({ load }: { load: (messageId: string, signal: AbortSignal) => Promise<Blob> }) {
  const player = useSpeechPlayback('c', true, false, load)
  return <>
    <button onClick={() => void player.start('m')}>read</button>
    <button onClick={player.stop}>stop</button>
    <output aria-label="phase">{player.state?.phase ?? 'idle'}</output>
  </>
}

const load = async () => new Blob(['mp3'], { type: 'audio/mpeg' })

beforeEach(() => {
  session.type = 'ambient'
  FakeAudio.instances = []; FakeAudio.playTypes = []; FakeAudio.playError = null
  Object.defineProperty(navigator, 'audioSession', { configurable: true, value: session })
  Object.assign(globalThis, { Audio: FakeAudio })
  Object.defineProperty(URL, 'createObjectURL', { configurable: true, value: () => 'blob:fake' })
  Object.defineProperty(URL, 'revokeObjectURL', { configurable: true, value: () => {} })
})

afterEach(() => {
  cleanup()
  delete (navigator as { audioSession?: unknown }).audioSession
  if (original.Audio) Object.defineProperty(globalThis, 'Audio', original.Audio)
  else delete (globalThis as Record<string, unknown>).Audio
  if (original.create) Object.defineProperty(URL, 'createObjectURL', original.create)
  else delete (URL as unknown as Record<string, unknown>).createObjectURL
  if (original.revoke) Object.defineProperty(URL, 'revokeObjectURL', original.revoke)
  else delete (URL as unknown as Record<string, unknown>).revokeObjectURL
})

test('read-aloud sets playback before play and ambient when the audio ends', async () => {
  render(<Harness load={load} />)
  fireEvent.click(screen.getByRole('button', { name: 'read' }))
  await waitFor(() => expect(FakeAudio.playTypes).toEqual(['playback']))
  expect(session.type).toBe('playback')
  act(() => { FakeAudio.instances[0]!.emit('ended') })
  expect(session.type).toBe('ambient')
  expect(screen.getByLabelText('phase').textContent).toBe('finished')
})

test('a media error during read-aloud gives the audio session back', async () => {
  render(<Harness load={load} />)
  fireEvent.click(screen.getByRole('button', { name: 'read' }))
  await waitFor(() => expect(session.type).toBe('playback'))
  act(() => { FakeAudio.instances[0]!.emit('error') })
  expect(session.type).toBe('ambient')
  expect(screen.getByLabelText('phase').textContent).toBe('error')
})

test('stopping read-aloud gives the audio session back', async () => {
  render(<Harness load={load} />)
  fireEvent.click(screen.getByRole('button', { name: 'read' }))
  await waitFor(() => expect(session.type).toBe('playback'))
  fireEvent.click(screen.getByRole('button', { name: 'stop' }))
  expect(session.type).toBe('ambient')
  expect(screen.getByLabelText('phase').textContent).toBe('idle')
})

test('a refused play keeps the bytes and gives the session back until the next tap', async () => {
  FakeAudio.playError = new DOMException('gesture required', 'NotAllowedError')
  render(<Harness load={load} />)
  fireEvent.click(screen.getByRole('button', { name: 'read' }))
  await waitFor(() => expect(screen.getByLabelText('phase').textContent).toBe('ready'))
  expect(FakeAudio.playTypes).toEqual(['playback'])
  expect(session.type).toBe('ambient')
})

test('leaving the conversation gives the audio session back', async () => {
  const view = render(<Harness load={load} />)
  fireEvent.click(screen.getByRole('button', { name: 'read' }))
  await waitFor(() => expect(session.type).toBe('playback'))
  view.unmount()
  expect(session.type).toBe('ambient')
})

test('hiding the page stops read-aloud and gives the audio session back', async () => {
  const originalHidden = Object.getOwnPropertyDescriptor(document, 'hidden')
  try {
    render(<Harness load={load} />)
    fireEvent.click(screen.getByRole('button', { name: 'read' }))
    await waitFor(() => expect(session.type).toBe('playback'))
    Object.defineProperty(document, 'hidden', { configurable: true, value: true })
    act(() => { document.dispatchEvent(new Event('visibilitychange')) })
    expect(session.type).toBe('ambient')
    expect(screen.getByLabelText('phase').textContent).toBe('idle')
    // The playback itself was stopped, not only the session reset: the element was paused
    // and its source removed.
    expect(FakeAudio.instances[0]!.pauses).toBe(1)
    expect(FakeAudio.instances[0]!.removedSrc).toBe(true)
  } finally {
    if (originalHidden) Object.defineProperty(document, 'hidden', originalHidden)
    else delete (document as unknown as Record<string, unknown>).hidden
  }
})

test('a download that finishes while the page is hidden never takes the audio session', async () => {
  const originalHidden = Object.getOwnPropertyDescriptor(document, 'hidden')
  let resolveLoad!: (blob: Blob) => void
  const slowLoad = () => new Promise<Blob>(resolve => { resolveLoad = resolve })
  try {
    render(<Harness load={slowLoad} />)
    fireEvent.click(screen.getByRole('button', { name: 'read' }))
    await waitFor(() => expect(resolveLoad).toBeDefined())
    // The page becomes hidden before the download completes; no visibilitychange has run yet.
    Object.defineProperty(document, 'hidden', { configurable: true, value: true })
    await act(async () => { resolveLoad(new Blob(['mp3'], { type: 'audio/mpeg' })) })
    expect(FakeAudio.playTypes).toEqual([])
    expect(session.type).toBe('ambient')
    expect(screen.getByLabelText('phase').textContent).toBe('idle')
  } finally {
    if (originalHidden) Object.defineProperty(document, 'hidden', originalHidden)
    else delete (document as unknown as Record<string, unknown>).hidden
  }
})
