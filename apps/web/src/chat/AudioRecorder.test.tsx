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
