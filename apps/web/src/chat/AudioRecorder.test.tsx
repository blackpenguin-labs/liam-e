import { afterEach, expect, test } from 'bun:test'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { de } from '../i18n/de'
import { I18nProvider } from '../i18n/I18n'
import { AudioRecorder } from './AudioRecorder'

const limits = { max_upload_bytes: 1_000_000, max_duration_seconds: 60 } as never

afterEach(() => cleanup())

test('a capture under way survives the language losing its check; no new one starts (#309)', async () => {
  const original = { recorder: globalThis.MediaRecorder, media: navigator.mediaDevices }
  class FakeRecorder extends EventTarget {
    state = 'inactive'; mimeType = 'audio/webm'
    start() { this.state = 'recording' }
    stop() { this.state = 'inactive' }
    static isTypeSupported() { return true }
  }
  Object.assign(globalThis, { MediaRecorder: FakeRecorder })
  Object.defineProperty(navigator, 'mediaDevices', { configurable: true, value: { getUserMedia: async () => ({ getTracks: () => [{ stop() {} }] }) } })
  try {
    const client = new QueryClient()
    client.setQueryData(['audio', 'capabilities'], null)
    const view = (available: boolean) => <QueryClientProvider client={client}><I18nProvider locale="de"><AudioRecorder format="audio/webm" limits={limits} disabled={false}
      available={available} onLock={() => {}} onTranscript={() => {}} /></I18nProvider></QueryClientProvider>
    const { rerender } = render(view(true))
    fireEvent.click(screen.getByRole('button', { name: de.audio.record }))
    await screen.findByRole('button', { name: de.audio.stopAndUpload })
    rerender(view(false))
    expect(screen.getByRole('button', { name: de.audio.stopAndUpload })).toBeTruthy()
    fireEvent.click(screen.getByRole('button', { name: de.audio.discard }))
    expect(screen.queryByRole('button', { name: de.audio.record })).toBeNull()
  } finally {
    Object.assign(globalThis, { MediaRecorder: original.recorder })
    Object.defineProperty(navigator, 'mediaDevices', { configurable: true, value: original.media })
  }
})
