import { afterEach, beforeEach, expect, spyOn, test } from 'bun:test'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import * as sdk from '../api/generated/sdk.gen'
import type { UiSettingsOut } from '../api/generated/types.gen'
import { AppLocale } from '../i18n/AppLocale'
import { de } from '../i18n/de'
import { en } from '../i18n/en'
import { useI18n } from '../i18n/I18n'
import { LOCALE_COOKIE } from '../i18n/locales'
import { LanguageSettings, type LanguageSettingsPart } from './LanguageSettings'

const browserDefaults: UiSettingsOut = {
  locale: 'browser', speech_pace: 'normal', swipe_left: 'archive', swipe_right: 'toggle_read', revision: 1, updated_at: '2026-01-01T00:00:00Z',
}

beforeEach(() => {
  spyOn(sdk, 'chatModelsList').mockResolvedValue({ data: [] } as never)
  spyOn(sdk, 'audioVoicesList').mockResolvedValue({ data: { verified: true, voices: [{ id: 'voice_123', name: 'Example', languages: ['en'] }, { id: 'voice_481', name: 'Heidi', languages: ['de'] }, { id: 'voice_478', name: 'Sheila', languages: ['en'] }], defaults: { de: 'voice_481', en: 'voice_478' } } } as never)
})

// Sprache and the voice part under „Audio“ are separate views of one form (#215); by default both render, as
// two forms with their own save scopes, so a conflict in one shows how the other reloads.
function open(client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } }), parts: LanguageSettingsPart[] = ['language', 'voice']) {
  const view = render(<QueryClientProvider client={client}>
    <AppLocale initial={{ page: 'de', browser: 'de' }}>{parts.map(part => <LanguageSettings key={part} part={part} />)}</AppLocale>
  </QueryClientProvider>)
  return { client, view }
}

afterEach(() => {
  cleanup()
  document.cookie = LOCALE_COOKIE + '=; Max-Age=0; Path=/'
})

test('language changes after the owner setting is saved via the global save bar, with the confirmed revision', async () => {
  spyOn(sdk, 'settingsUiGet').mockImplementation((async () => ({ data: browserDefaults })) as never)
  let resolve!: (value: unknown) => void
  const save = spyOn(sdk, 'settingsUiUpdate').mockImplementation((() => new Promise(done => { resolve = done })) as never)
  open()

  expect(screen.queryByRole('region', { name: 'Ungespeicherte Änderungen' })).toBeNull()
  fireEvent.click(await screen.findByRole('button', { name: /Sprache des Browsers verwenden/ }))
  fireEvent.click(screen.getByRole('menuitemradio', { name: 'Englisch' }))
  expect(screen.getByRole('region', { name: 'Ungespeicherte Änderungen' })).toBeTruthy()
  fireEvent.click(screen.getByRole('button', { name: 'Auswahl speichern' }))
  expect(save.mock.calls[0]?.[0]?.body).toEqual({ locale: 'en', expected_revision: 1 })
  expect(screen.queryByRole('heading', { name: 'App language' })).toBeNull()
  await act(async () => { resolve({ data: { ...browserDefaults, locale: 'en', revision: 2 } }) })

  expect(await screen.findByRole('heading', { name: 'App language' })).toBeTruthy()
  expect(screen.getByText('Language saved.')).toBeTruthy()
  expect(screen.queryByRole('region', { name: 'Unsaved changes' })).toBeNull()
  await waitFor(() => expect(document.cookie).toContain(LOCALE_COOKIE + '=en'))
})

test('a second device applies the saved language without relying on a cookie', async () => {
  spyOn(sdk, 'settingsUiGet').mockImplementation((async () => ({ data: { ...browserDefaults, locale: 'en', revision: 2 } })) as never)
  open()
  expect(await screen.findByRole('heading', { name: 'App language' })).toBeTruthy()
  expect(screen.getByRole('button', { name: /App language English/ })).toBeTruthy()
})

function LocaleProbe() {
  const { locale, browserLocale } = useI18n()
  return <output>{locale}/{browserLocale}</output>
}

test('a stale English mirror stays separate from the German browser hint until settings arrive', async () => {
  document.cookie = LOCALE_COOKIE + '=en; Path=/'
  let confirm!: (value: unknown) => void
  spyOn(sdk, 'settingsUiGet').mockImplementation((() => new Promise(done => { confirm = done })) as never)
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  render(<QueryClientProvider client={client}>
    <AppLocale initial={{ page: 'en', browser: 'de' }}><LocaleProbe /></AppLocale>
  </QueryClientProvider>)
  expect(screen.getByText('en/de')).toBeTruthy()

  await act(async () => { confirm({ data: { ...browserDefaults, revision: 3 } }) })
  expect(await screen.findByText('de/de')).toBeTruthy()
  await waitFor(() => expect(document.cookie).not.toContain(LOCALE_COOKIE + '=en'))
})

test('speech speed saves via the global bar and persists when returning from voice mode', async () => {
  let stored: UiSettingsOut = { ...browserDefaults, locale: 'en' }
  spyOn(sdk, 'settingsUiGet').mockImplementation((async () => ({ data: stored })) as never)
  const save = spyOn(sdk, 'settingsUiUpdate').mockImplementation((async ({ body }: { body: { expected_revision: number; speech_pace?: 'slow' | 'normal' | 'fast'; locale?: 'browser' | 'de' | 'en' } }) => {
    stored = { ...stored, ...body, revision: body.expected_revision + 1 }
    return { data: stored }
  }) as never)
  const { client, view } = open()
  expect(await screen.findByText(en.speechPace.description)).toBeTruthy()
  fireEvent.click(await screen.findByRole('button', { name: /Speech speed Normal/ }))
  fireEvent.click(screen.getByRole('menuitemradio', { name: 'Fast' }))
  expect(screen.getByRole('region', { name: 'Unsaved changes' })).toBeTruthy()
  fireEvent.click(screen.getByRole('button', { name: 'Save choices' }))
  await waitFor(() => expect(save.mock.calls[0]?.[0]?.body).toEqual({ speech_pace: 'fast', expected_revision: 1 }))
  expect(await screen.findByText('Speed saved.')).toBeTruthy()
  expect(screen.queryByRole('region', { name: 'Unsaved changes' })).toBeNull()

  // Simulate navigating away to test voice mode and returning to Settings -> Language.
  view.unmount()
  open(client)
  expect(await screen.findByRole('button', { name: /Speech speed Fast/ })).toBeTruthy()
})

test('the language view and the voice view each show and save only their own fields', async () => {
  spyOn(sdk, 'settingsUiGet').mockResolvedValue({ data: browserDefaults } as never)
  const save = spyOn(sdk, 'settingsUiUpdate').mockResolvedValue({ data: { ...browserDefaults, speech_pace: 'fast', revision: 2 } } as never)
  const { view } = open(undefined, ['language'])
  expect(await screen.findByRole('button', { name: /Sprache des Browsers verwenden/ })).toBeTruthy()
  expect(screen.queryByRole('button', { name: /Sprechtempo/ })).toBeNull()
  expect(screen.queryByRole('heading', { name: 'Modell für Sprachmodus' })).toBeNull()
  view.unmount()

  open(undefined, ['voice'])
  fireEvent.click(await screen.findByRole('button', { name: /Sprechtempo Normal/ }))
  expect(screen.queryByRole('button', { name: /Sprache des Browsers verwenden/ })).toBeNull()
  fireEvent.click(screen.getByRole('menuitemradio', { name: 'Schnell' }))
  fireEvent.click(screen.getByRole('button', { name: 'Verwerfen' }))
  expect(screen.queryByRole('region', { name: 'Ungespeicherte Änderungen' })).toBeNull()
  fireEvent.click(screen.getByRole('button', { name: /Sprechtempo Normal/ }))
  fireEvent.click(screen.getByRole('menuitemradio', { name: 'Schnell' }))
  fireEvent.click(screen.getByRole('button', { name: 'Auswahl speichern' }))
  await waitFor(() => expect(save.mock.calls[0]?.[0]?.body).toEqual({ expected_revision: 1, speech_pace: 'fast' }))
  expect(await screen.findByText(de.speechPace.success)).toBeTruthy()
})

test('a confirmed settings read reports the browser language for background jobs', async () => {
  spyOn(sdk, 'settingsUiGet').mockResolvedValue({ data: browserDefaults } as never)
  const confirm = spyOn(sdk, 'settingsUiBrowserLocaleConfirm').mockResolvedValue({ data: { confirmed: true } } as never)
  open()
  await waitFor(() => expect(confirm.mock.calls[0]?.[0]?.body).toEqual({ locale: 'de' }))
})

test('read-only startup applies a saved language without writing a browser hint', async () => {
  const read = spyOn(sdk, 'settingsUiGet').mockResolvedValue({ data: { ...browserDefaults, locale: 'en' } } as never)
  const confirm = spyOn(sdk, 'settingsUiBrowserLocaleConfirm').mockResolvedValue({ data: { confirmed: true } } as never)
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  render(<QueryClientProvider client={client}>
    <AppLocale initial={{ page: 'de', browser: 'de' }} readOnly><LocaleProbe /></AppLocale>
  </QueryClientProvider>)
  expect(await screen.findByText('en/de')).toBeTruthy()
  expect(read.mock.calls[0]?.[0]?.query).toEqual({ initialize: false })
  expect(confirm).not.toHaveBeenCalled()
})

test('a speech-speed conflict against another device language change never marks the untouched language as edited', async () => {
  let stored: UiSettingsOut = { ...browserDefaults }
  spyOn(sdk, 'settingsUiGet').mockImplementation((async () => ({ data: stored })) as never)
  const save = spyOn(sdk, 'settingsUiUpdate').mockImplementation((async ({ body }: { body: { expected_revision: number; speech_pace?: 'slow' | 'normal' | 'fast'; locale?: 'browser' | 'de' | 'en' } }) => {
    if (body.expected_revision !== stored.revision) {
      return { error: { detail: { code: 'ui_settings_conflict' } } }
    }
    stored = { ...stored, ...body, revision: stored.revision + 1 }
    return { data: stored }
  }) as never)
  open()

  fireEvent.click(await screen.findByRole('button', { name: /Sprechtempo Normal/ }))
  fireEvent.click(screen.getByRole('menuitemradio', { name: 'Schnell' }))

  // Another device changes the language to English before this save lands.
  stored = { ...stored, locale: 'en', revision: 2 }
  fireEvent.click(screen.getByRole('button', { name: 'Auswahl speichern' }))
  expect(await screen.findByText('Settings changed. Reload and review your choice.')).toBeTruthy()
  expect(screen.getByRole('button', { name: /App language English/ })).toBeTruthy()

  // Selecting another speed before resolving the conflict keeps the original baseline revision and never includes locale.
  fireEvent.click(screen.getByRole('button', { name: /Speech speed Fast/ }))
  fireEvent.click(screen.getByRole('menuitemradio', { name: 'Slow' }))
  fireEvent.click(screen.getByRole('button', { name: 'Save choices' }))
  await waitFor(() => expect(save).toHaveBeenCalledTimes(2))
  expect(save.mock.calls[1]?.[0]?.body).toEqual({ expected_revision: 1, speech_pace: 'slow' })
  expect(await screen.findByText('Settings changed. Reload and review your choice.')).toBeTruthy()

  // Explicit reload adopts revision 2; a subsequent speed edit saves only speech_pace at revision 2.
  fireEvent.click(screen.getByRole('button', { name: 'Reload' }))
  expect(await screen.findByRole('button', { name: /App language English/ })).toBeTruthy()
  fireEvent.click(screen.getByRole('button', { name: /Speech speed Normal/ }))
  fireEvent.click(screen.getByRole('menuitemradio', { name: 'Fast' }))
  fireEvent.click(screen.getByRole('button', { name: 'Save choices' }))
  await waitFor(() => expect(save).toHaveBeenCalledTimes(3))
  expect(save.mock.calls[2]?.[0]?.body).toEqual({ expected_revision: 2, speech_pace: 'fast' })
})

test('voice model saves together with pace through the global bar and discard restores both', async () => {
  spyOn(sdk, 'settingsUiGet').mockResolvedValue({ data: browserDefaults } as never)
  spyOn(sdk, 'chatModelsList').mockResolvedValue({ data: [{ id: 'mistral-small-latest', resolved_id: 'mistral-small-2603', label: 'Small 4', availability: 'available', group: 'general', is_default: false }] } as never)
  const save = spyOn(sdk, 'settingsUiUpdate').mockResolvedValue({ data: { ...browserDefaults, voice_model: 'mistral-small-latest', speech_pace: 'fast', revision: 2 } } as never)
  open()
  fireEvent.click(await screen.findByRole('button', { name: /Modell für Sprachmodus Wie im Chat/ }))
  fireEvent.click(await screen.findByRole('menuitemradio', { name: /Small 4.*Empfohlen/ }))
  fireEvent.click(screen.getByRole('button', { name: /Sprechtempo Normal/ }))
  fireEvent.click(screen.getByRole('menuitemradio', { name: 'Schnell' }))
  fireEvent.click(screen.getByRole('button', { name: 'Verwerfen' }))
  expect(screen.getByRole('button', { name: /Modell für Sprachmodus Wie im Chat/ })).toBeTruthy()
  fireEvent.click(screen.getByRole('button', { name: /Modell für Sprachmodus Wie im Chat/ }))
  fireEvent.click(screen.getByRole('menuitemradio', { name: /Small 4.*Empfohlen/ }))
  fireEvent.click(screen.getByRole('button', { name: /Sprechtempo Normal/ }))
  fireEvent.click(screen.getByRole('menuitemradio', { name: 'Schnell' }))
  fireEvent.click(screen.getByRole('button', { name: 'Auswahl speichern' }))
  await waitFor(() => expect(save.mock.calls[0]?.[0]?.body).toEqual({ expected_revision: 1, voice_model: 'mistral-small-latest', speech_pace: 'fast' }))
})

test('an unavailable saved voice model falls back visibly and only one Small 4 entry is recommended', async () => {
  spyOn(sdk, 'settingsUiGet').mockResolvedValue({ data: { ...browserDefaults, voice_model: 'removed-model' } } as never)
  spyOn(sdk, 'chatModelsList').mockResolvedValue({ data: [
    { id: 'mistral-small-latest', resolved_id: 'mistral-small-2603', label: 'Small 4', availability: 'available', group: 'general', is_default: false },
    { id: 'mistral-small-2603', resolved_id: 'mistral-small-2603', label: 'Small 4 fixed', availability: 'available', group: 'general', is_default: false },
  ] } as never)
  open()
  expect(await screen.findByText('Nicht verfügbar. Der Sprachmodus verwendet das Chat-Modell.')).toBeTruthy()
  fireEvent.click(screen.getByRole('button', { name: /Modell für Sprachmodus removed-model/ }))
  expect(screen.getAllByRole('menuitemradio', { name: /Empfohlen/ })).toHaveLength(1)
})

test('a voice model conflict reloads untouched language without silently overwriting it', async () => {
  let stored: UiSettingsOut = { ...browserDefaults, voice_model: 'chat' }
  spyOn(sdk, 'settingsUiGet').mockImplementation((async () => ({ data: stored })) as never)
  spyOn(sdk, 'chatModelsList').mockResolvedValue({ data: [{ id: 'mistral-small-latest', resolved_id: 'mistral-small-2603', label: 'Small 4', availability: 'available', group: 'general', is_default: false }] } as never)
  const save = spyOn(sdk, 'settingsUiUpdate').mockImplementation((async ({ body }: { body: { expected_revision: number } }) => {
    if (body.expected_revision !== stored.revision) return { error: { detail: { code: 'ui_settings_conflict' } } }
    return { data: { ...stored, ...body, revision: stored.revision + 1 } }
  }) as never)
  open()
  fireEvent.click(await screen.findByRole('button', { name: /Modell für Sprachmodus Wie im Chat/ }))
  fireEvent.click(await screen.findByRole('menuitemradio', { name: /Small 4.*Empfohlen/ }))
  stored = { ...stored, locale: 'en', revision: 2 }
  fireEvent.click(screen.getByRole('button', { name: 'Auswahl speichern' }))
  expect(await screen.findByText('Settings changed. Reload and review your choice.')).toBeTruthy()
  expect(screen.getByRole('button', { name: /App language English/ })).toBeTruthy()
  expect(save.mock.calls[0]?.[0]?.body).toEqual({ expected_revision: 1, voice_model: 'mistral-small-latest' })
})


test('voice selection saves with the global revision and warns for another language', async () => {
  spyOn(sdk, 'settingsUiGet').mockResolvedValue({ data: browserDefaults } as never)
  const save = spyOn(sdk, 'settingsUiUpdate').mockResolvedValue({ data: { ...browserDefaults, voice_de: 'voice_123', revision: 2 } } as never)
  open()
  const german = await screen.findByRole('button', { name: 'Deutsch' })
  await waitFor(() => expect(german.textContent).toContain('Heidi (Standard)'))
  expect(screen.getByRole('button', { name: 'Englisch' }).textContent).toContain('Sheila (Standard)')
  fireEvent.click(german)
  fireEvent.click(await screen.findByRole('menuitemradio', { name: 'Example' }))
  expect(screen.getByText('Diese Stimme ist nicht für diese Sprache ausgelegt.')).toBeTruthy()
  fireEvent.click(screen.getByRole('button', { name: 'Auswahl speichern' }))
  await waitFor(() => expect(save.mock.calls[0]?.[0]?.body).toEqual({ expected_revision: 1, voice_de: 'voice_123' }))
})


test('the default appears once in its language group and saves null', async () => {
  spyOn(sdk, 'settingsUiGet').mockResolvedValue({ data: { ...browserDefaults, voice_de: 'voice_123' } } as never)
  const save = spyOn(sdk, 'settingsUiUpdate').mockResolvedValue({ data: { ...browserDefaults, revision: 2 } } as never)
  open()
  const german = await screen.findByRole('button', { name: 'Deutsch' })
  await screen.findByText('Example')
  fireEvent.click(german)
  expect(await screen.findByRole('group', { name: 'Deutsch' })).toBeTruthy()
  expect(screen.getAllByRole('menuitemradio', { name: 'Heidi (Standard)' })).toHaveLength(1)
  fireEvent.click(screen.getByRole('menuitemradio', { name: 'Heidi (Standard)' }))
  fireEvent.click(screen.getByRole('button', { name: 'Auswahl speichern' }))
  await waitFor(() => expect(save.mock.calls[0]?.[0]?.body).toEqual({ expected_revision: 1, voice_de: null }))
})


test('voice catalogue notice appears only after an unsuccessful load', async () => {
  spyOn(sdk, 'settingsUiGet').mockResolvedValue({ data: browserDefaults } as never)
  let resolve!: (value: unknown) => void
  spyOn(sdk, 'audioVoicesList').mockImplementation((() => new Promise(done => { resolve = done })) as never)
  open()
  await screen.findByRole('heading', { name: 'Stimmen' })
  expect(screen.queryByText('Stimmenliste derzeit nicht verfügbar.')).toBeNull()
  await act(async () => { resolve({ data: { verified: false, voices: [] } }) })
  expect(await screen.findByText('Stimmenliste derzeit nicht verfügbar.')).toBeTruthy()
})

test('the preview stays off for a language without a selected voice or a server default', async () => {
  spyOn(sdk, 'settingsUiGet').mockResolvedValue({ data: browserDefaults } as never)
  spyOn(sdk, 'audioVoicesList').mockResolvedValue({ data: { verified: true, voices: [{ id: 'af_example', name: 'Example', languages: ['en'] }], defaults: { de: '', en: 'af_example' } } } as never)
  open(undefined, ['voice'])
  await screen.findByRole('heading', { name: 'Stimmen' })
  await waitFor(() => expect(screen.getAllByRole('button', { name: de.voiceSelection.preview }).map(button => (button as HTMLButtonElement).disabled)).toEqual([true, false]))
})

test('a saved voice that left the catalogue previews the default, or nothing without one', async () => {
  spyOn(sdk, 'settingsUiGet').mockResolvedValue({ data: { ...browserDefaults, voice_de: 'voice_removed', voice_en: 'voice_removed' } } as never)
  spyOn(sdk, 'audioVoicesList').mockResolvedValue({ data: { verified: true, voices: [{ id: 'voice_481', name: 'Heidi', languages: ['de'] }], defaults: { de: 'voice_481', en: '' } } } as never)
  const preview = spyOn(sdk, 'audioVoicePreview').mockImplementation((() => new Promise(() => {})) as never)
  open(undefined, ['voice'])
  await screen.findByRole('heading', { name: 'Stimmen' })
  const buttons = await waitFor(() => {
    const found = screen.getAllByRole('button', { name: de.voiceSelection.preview }) as HTMLButtonElement[]
    expect(found.map(button => button.disabled)).toEqual([false, true])
    return found
  })
  fireEvent.click(buttons[0]!)
  await waitFor(() => expect(preview).toHaveBeenCalledTimes(1))
  expect((preview.mock.calls[0]?.[0] as { body: unknown }).body).toEqual({ locale: 'de', voice: 'voice_481' })
})

test('a default voice missing from the catalogue previews nothing (#309)', async () => {
  spyOn(sdk, 'settingsUiGet').mockResolvedValue({ data: browserDefaults } as never)
  spyOn(sdk, 'audioVoicesList').mockResolvedValue({ data: { verified: true, voices: [{ id: 'voice_478', name: 'Sheila', languages: ['en'] }], defaults: { de: 'voice_unlisted', en: 'voice_478' } } } as never)
  open(undefined, ['voice'])
  await screen.findByRole('heading', { name: 'Stimmen' })
  await waitFor(() => expect(screen.getAllByRole('button', { name: de.voiceSelection.preview }).map(button => (button as HTMLButtonElement).disabled)).toEqual([true, false]))
})

test('the voice sample takes the audio session only for its playback and gives it back when it ends', async () => {
  spyOn(sdk, 'settingsUiGet').mockResolvedValue({ data: browserDefaults } as never)
  spyOn(sdk, 'audioVoicePreview').mockResolvedValue({ data: new Blob(['mp3'], { type: 'audio/mpeg' }) } as never)
  const original = {
    Audio: Object.getOwnPropertyDescriptor(globalThis, 'Audio'),
    create: Object.getOwnPropertyDescriptor(URL, 'createObjectURL'),
    revoke: Object.getOwnPropertyDescriptor(URL, 'revokeObjectURL'),
    hidden: Object.getOwnPropertyDescriptor(document, 'hidden'),
  }
  const session = { type: 'ambient' as string }
  const playTypes: string[] = []
  const listeners = new Map<string, () => void>()
  class FakeAudio {
    constructor(readonly url: string) {}
    addEventListener(name: string, listener: () => void) { listeners.set(name, listener) }
    play() { playTypes.push(session.type); return Promise.resolve() }
    pause() {}
  }
  Object.defineProperty(navigator, 'audioSession', { configurable: true, value: session })
  Object.defineProperty(globalThis, 'Audio', { configurable: true, value: FakeAudio })
  Object.defineProperty(URL, 'createObjectURL', { configurable: true, value: () => 'blob:fake' })
  Object.defineProperty(URL, 'revokeObjectURL', { configurable: true, value: () => {} })
  try {
    open(undefined, ['voice'])
    // The preview buttons render before the voices query resolves; wait until they are enabled.
    const buttons = await waitFor(() => {
      const found = screen.getAllByRole('button', { name: de.voiceSelection.preview }) as HTMLButtonElement[]
      expect(found.map(button => button.disabled)).toEqual([false, false])
      return found
    })
    fireEvent.click(buttons[0]!)
    await waitFor(() => expect(playTypes).toEqual(['playback']))
    expect(session.type).toBe('playback')
    act(() => { listeners.get('ended')?.() })
    expect(session.type).toBe('ambient')
  } finally {
    delete (navigator as { audioSession?: unknown }).audioSession
    if (original.Audio) Object.defineProperty(globalThis, 'Audio', original.Audio)
    else delete (globalThis as Record<string, unknown>).Audio
    if (original.create) Object.defineProperty(URL, 'createObjectURL', original.create)
    else delete (URL as unknown as Record<string, unknown>).createObjectURL
    if (original.revoke) Object.defineProperty(URL, 'revokeObjectURL', original.revoke)
    else delete (URL as unknown as Record<string, unknown>).revokeObjectURL
    if (original.hidden) Object.defineProperty(document, 'hidden', original.hidden)
    else delete (document as unknown as Record<string, unknown>).hidden
  }
})

test('the voice sample gives the audio session back when the media element errors', async () => {
  spyOn(sdk, 'settingsUiGet').mockResolvedValue({ data: browserDefaults } as never)
  spyOn(sdk, 'audioVoicePreview').mockResolvedValue({ data: new Blob(['mp3'], { type: 'audio/mpeg' }) } as never)
  const original = {
    Audio: Object.getOwnPropertyDescriptor(globalThis, 'Audio'),
    create: Object.getOwnPropertyDescriptor(URL, 'createObjectURL'),
    revoke: Object.getOwnPropertyDescriptor(URL, 'revokeObjectURL'),
  }
  const session = { type: 'ambient' as string }
  const playTypes: string[] = []
  const listeners = new Map<string, () => void>()
  class FakeAudio {
    constructor(readonly url: string) {}
    addEventListener(name: string, listener: () => void) { listeners.set(name, listener) }
    play() { playTypes.push(session.type); return Promise.resolve() }
    pause() {}
  }
  Object.defineProperty(navigator, 'audioSession', { configurable: true, value: session })
  Object.defineProperty(globalThis, 'Audio', { configurable: true, value: FakeAudio })
  Object.defineProperty(URL, 'createObjectURL', { configurable: true, value: () => 'blob:fake' })
  Object.defineProperty(URL, 'revokeObjectURL', { configurable: true, value: () => {} })
  try {
    open(undefined, ['voice'])
    const buttons = await waitFor(() => {
      const found = screen.getAllByRole('button', { name: de.voiceSelection.preview }) as HTMLButtonElement[]
      expect(found.map(button => button.disabled)).toEqual([false, false])
      return found
    })
    fireEvent.click(buttons[0]!)
    await waitFor(() => expect(playTypes).toEqual(['playback']))
    expect(session.type).toBe('playback')
    act(() => { listeners.get('error')?.() })
    expect(session.type).toBe('ambient')
  } finally {
    delete (navigator as { audioSession?: unknown }).audioSession
    if (original.Audio) Object.defineProperty(globalThis, 'Audio', original.Audio)
    else delete (globalThis as Record<string, unknown>).Audio
    if (original.create) Object.defineProperty(URL, 'createObjectURL', original.create)
    else delete (URL as unknown as Record<string, unknown>).createObjectURL
    if (original.revoke) Object.defineProperty(URL, 'revokeObjectURL', original.revoke)
    else delete (URL as unknown as Record<string, unknown>).revokeObjectURL
  }
})

test('hiding the page during the voice sample stops it and gives the audio session back', async () => {
  spyOn(sdk, 'settingsUiGet').mockResolvedValue({ data: browserDefaults } as never)
  spyOn(sdk, 'audioVoicePreview').mockResolvedValue({ data: new Blob(['mp3'], { type: 'audio/mpeg' }) } as never)
  const original = {
    Audio: Object.getOwnPropertyDescriptor(globalThis, 'Audio'),
    create: Object.getOwnPropertyDescriptor(URL, 'createObjectURL'),
    revoke: Object.getOwnPropertyDescriptor(URL, 'revokeObjectURL'),
    hidden: Object.getOwnPropertyDescriptor(document, 'hidden'),
  }
  const session = { type: 'ambient' as string }
  const playTypes: string[] = []
  const listeners = new Map<string, () => void>()
  let paused = 0
  class FakeAudio {
    constructor(readonly url: string) {}
    addEventListener(name: string, listener: () => void) { listeners.set(name, listener) }
    play() { playTypes.push(session.type); return Promise.resolve() }
    pause() { paused++ }
  }
  Object.defineProperty(navigator, 'audioSession', { configurable: true, value: session })
  Object.defineProperty(globalThis, 'Audio', { configurable: true, value: FakeAudio })
  Object.defineProperty(URL, 'createObjectURL', { configurable: true, value: () => 'blob:fake' })
  Object.defineProperty(URL, 'revokeObjectURL', { configurable: true, value: () => {} })
  try {
    open(undefined, ['voice'])
    const buttons = await waitFor(() => {
      const found = screen.getAllByRole('button', { name: de.voiceSelection.preview }) as HTMLButtonElement[]
      expect(found.map(button => button.disabled)).toEqual([false, false])
      return found
    })
    fireEvent.click(buttons[0]!)
    await waitFor(() => expect(playTypes).toEqual(['playback']))
    expect(session.type).toBe('playback')
    Object.defineProperty(document, 'hidden', { configurable: true, value: true })
    act(() => { document.dispatchEvent(new Event('visibilitychange')) })
    expect(paused).toBe(1)
    expect(session.type).toBe('ambient')
  } finally {
    delete (navigator as { audioSession?: unknown }).audioSession
    if (original.Audio) Object.defineProperty(globalThis, 'Audio', original.Audio)
    else delete (globalThis as Record<string, unknown>).Audio
    if (original.create) Object.defineProperty(URL, 'createObjectURL', original.create)
    else delete (URL as unknown as Record<string, unknown>).createObjectURL
    if (original.revoke) Object.defineProperty(URL, 'revokeObjectURL', original.revoke)
    else delete (URL as unknown as Record<string, unknown>).revokeObjectURL
    if (original.hidden) Object.defineProperty(document, 'hidden', original.hidden)
    else delete (document as unknown as Record<string, unknown>).hidden
  }
})

test('a voice sample aborted because the page was hidden re-enables the preview buttons', async () => {
  spyOn(sdk, 'settingsUiGet').mockResolvedValue({ data: browserDefaults } as never)
  // The download hangs until the page is hidden and the request is aborted, as a real fetch does.
  spyOn(sdk, 'audioVoicePreview').mockImplementation(((options: { signal: AbortSignal }) => new Promise((_, reject) => {
    options.signal.addEventListener('abort', () => reject(new Error('aborted')), { once: true })
  })) as never)
  const original = { hidden: Object.getOwnPropertyDescriptor(document, 'hidden') }
  const session = { type: 'ambient' as string }
  Object.defineProperty(navigator, 'audioSession', { configurable: true, value: session })
  try {
    open(undefined, ['voice'])
    const buttons = await waitFor(() => {
      const found = screen.getAllByRole('button', { name: de.voiceSelection.preview }) as HTMLButtonElement[]
      expect(found.map(button => button.disabled)).toEqual([false, false])
      return found
    })
    fireEvent.click(buttons[0]!)
    await waitFor(() => expect(screen.getAllByRole('button', { name: de.voiceSelection.preview }).map(button => (button as HTMLButtonElement).disabled)).toEqual([true, true]))
    // The page is hidden mid-download: the visibilitychange handler aborts the request.
    Object.defineProperty(document, 'hidden', { configurable: true, value: true })
    await act(async () => {
      document.dispatchEvent(new Event('visibilitychange'))
      // Let the aborted request's rejection and its finally block run inside act().
      await new Promise(resolve => setTimeout(resolve, 0))
    })
    // Back in the foreground: the abort must not leave both preview buttons disabled.
    Object.defineProperty(document, 'hidden', { configurable: true, value: false })
    await waitFor(() => expect(screen.getAllByRole('button', { name: de.voiceSelection.preview }).map(button => (button as HTMLButtonElement).disabled)).toEqual([false, false]))
    expect(session.type).toBe('ambient')
  } finally {
    delete (navigator as { audioSession?: unknown }).audioSession
    if (original.hidden) Object.defineProperty(document, 'hidden', original.hidden)
    else delete (document as unknown as Record<string, unknown>).hidden
  }
})

test('a voice sample download that finishes while the page is hidden never takes the audio session', async () => {
  spyOn(sdk, 'settingsUiGet').mockResolvedValue({ data: browserDefaults } as never)
  let resolveDownload!: (value: unknown) => void
  spyOn(sdk, 'audioVoicePreview').mockImplementation((() => new Promise(done => { resolveDownload = done })) as never)
  const original = {
    Audio: Object.getOwnPropertyDescriptor(globalThis, 'Audio'),
    create: Object.getOwnPropertyDescriptor(URL, 'createObjectURL'),
    revoke: Object.getOwnPropertyDescriptor(URL, 'revokeObjectURL'),
    hidden: Object.getOwnPropertyDescriptor(document, 'hidden'),
  }
  const session = { type: 'ambient' as string }
  const playTypes: string[] = []
  class FakeAudio {
    constructor(readonly url: string) {}
    addEventListener() {}
    play() { playTypes.push(session.type); return Promise.resolve() }
    pause() {}
  }
  Object.defineProperty(navigator, 'audioSession', { configurable: true, value: session })
  Object.defineProperty(globalThis, 'Audio', { configurable: true, value: FakeAudio })
  Object.defineProperty(URL, 'createObjectURL', { configurable: true, value: () => 'blob:fake' })
  Object.defineProperty(URL, 'revokeObjectURL', { configurable: true, value: () => {} })
  try {
    open(undefined, ['voice'])
    const buttons = await waitFor(() => {
      const found = screen.getAllByRole('button', { name: de.voiceSelection.preview }) as HTMLButtonElement[]
      expect(found.map(button => button.disabled)).toEqual([false, false])
      return found
    })
    fireEvent.click(buttons[0]!)
    await waitFor(() => expect(resolveDownload).toBeDefined())
    // The page becomes hidden before the download completes; no visibilitychange has run yet.
    Object.defineProperty(document, 'hidden', { configurable: true, value: true })
    await act(async () => { resolveDownload({ data: new Blob(['mp3'], { type: 'audio/mpeg' }) }) })
    // The download finished while hidden: play() was never called and the session stays ambient.
    expect(playTypes).toEqual([])
    expect(session.type).toBe('ambient')
  } finally {
    delete (navigator as { audioSession?: unknown }).audioSession
    if (original.Audio) Object.defineProperty(globalThis, 'Audio', original.Audio)
    else delete (globalThis as Record<string, unknown>).Audio
    if (original.create) Object.defineProperty(URL, 'createObjectURL', original.create)
    else delete (URL as unknown as Record<string, unknown>).createObjectURL
    if (original.revoke) Object.defineProperty(URL, 'revokeObjectURL', original.revoke)
    else delete (URL as unknown as Record<string, unknown>).revokeObjectURL
    if (original.hidden) Object.defineProperty(document, 'hidden', original.hidden)
    else delete (document as unknown as Record<string, unknown>).hidden
  }
})

test('unmounting the settings view during a voice sample stops it and gives the audio session back', async () => {
  spyOn(sdk, 'settingsUiGet').mockResolvedValue({ data: browserDefaults } as never)
  spyOn(sdk, 'audioVoicePreview').mockResolvedValue({ data: new Blob(['mp3'], { type: 'audio/mpeg' }) } as never)
  const original = {
    Audio: Object.getOwnPropertyDescriptor(globalThis, 'Audio'),
    create: Object.getOwnPropertyDescriptor(URL, 'createObjectURL'),
    revoke: Object.getOwnPropertyDescriptor(URL, 'revokeObjectURL'),
  }
  const session = { type: 'ambient' as string }
  const playTypes: string[] = []
  const listeners = new Map<string, () => void>()
  let paused = 0
  class FakeAudio {
    constructor(readonly url: string) {}
    addEventListener(name: string, listener: () => void) { listeners.set(name, listener) }
    play() { playTypes.push(session.type); return Promise.resolve() }
    pause() { paused++ }
  }
  Object.defineProperty(navigator, 'audioSession', { configurable: true, value: session })
  Object.defineProperty(globalThis, 'Audio', { configurable: true, value: FakeAudio })
  Object.defineProperty(URL, 'createObjectURL', { configurable: true, value: () => 'blob:fake' })
  Object.defineProperty(URL, 'revokeObjectURL', { configurable: true, value: () => {} })
  try {
    const { view } = open(undefined, ['voice'])
    const buttons = await waitFor(() => {
      const found = screen.getAllByRole('button', { name: de.voiceSelection.preview }) as HTMLButtonElement[]
      expect(found.map(button => button.disabled)).toEqual([false, false])
      return found
    })
    fireEvent.click(buttons[0]!)
    await waitFor(() => expect(playTypes).toEqual(['playback']))
    expect(session.type).toBe('playback')
    // The view unmounts while the sample plays; neither 'ended' nor 'error' fires, so only the
    // unmount cleanup can stop the sample and give the session back.
    view.unmount()
    expect(paused).toBe(1)
    expect(session.type).toBe('ambient')
  } finally {
    delete (navigator as { audioSession?: unknown }).audioSession
    if (original.Audio) Object.defineProperty(globalThis, 'Audio', original.Audio)
    else delete (globalThis as Record<string, unknown>).Audio
    if (original.create) Object.defineProperty(URL, 'createObjectURL', original.create)
    else delete (URL as unknown as Record<string, unknown>).createObjectURL
    if (original.revoke) Object.defineProperty(URL, 'revokeObjectURL', original.revoke)
    else delete (URL as unknown as Record<string, unknown>).revokeObjectURL
  }
})

test('a refused voice sample playback gives the audio session back and shows the error', async () => {
  spyOn(sdk, 'settingsUiGet').mockResolvedValue({ data: browserDefaults } as never)
  spyOn(sdk, 'audioVoicePreview').mockResolvedValue({ data: new Blob(['mp3'], { type: 'audio/mpeg' }) } as never)
  const original = {
    Audio: Object.getOwnPropertyDescriptor(globalThis, 'Audio'),
    create: Object.getOwnPropertyDescriptor(URL, 'createObjectURL'),
    revoke: Object.getOwnPropertyDescriptor(URL, 'revokeObjectURL'),
  }
  const session = { type: 'ambient' as string }
  const playTypes: string[] = []
  class FakeAudio {
    constructor(readonly url: string) {}
    addEventListener() {}
    play() { playTypes.push(session.type); return Promise.reject(new Error('refused')) }
    pause() {}
  }
  Object.defineProperty(navigator, 'audioSession', { configurable: true, value: session })
  Object.defineProperty(globalThis, 'Audio', { configurable: true, value: FakeAudio })
  Object.defineProperty(URL, 'createObjectURL', { configurable: true, value: () => 'blob:fake' })
  Object.defineProperty(URL, 'revokeObjectURL', { configurable: true, value: () => {} })
  try {
    open(undefined, ['voice'])
    const buttons = await waitFor(() => {
      const found = screen.getAllByRole('button', { name: de.voiceSelection.preview }) as HTMLButtonElement[]
      expect(found.map(button => button.disabled)).toEqual([false, false])
      return found
    })
    fireEvent.click(buttons[0]!)
    await waitFor(() => expect(playTypes).toEqual(['playback']))
    // play() was refused while the session was playback (playTypes records the type at play time);
    // the catch gives the session back and shows the preview error.
    await waitFor(() => expect(session.type).toBe('ambient'))
    expect(await screen.findByText(de.voiceSelection.previewError)).toBeTruthy()
  } finally {
    delete (navigator as { audioSession?: unknown }).audioSession
    if (original.Audio) Object.defineProperty(globalThis, 'Audio', original.Audio)
    else delete (globalThis as Record<string, unknown>).Audio
    if (original.create) Object.defineProperty(URL, 'createObjectURL', original.create)
    else delete (URL as unknown as Record<string, unknown>).createObjectURL
    if (original.revoke) Object.defineProperty(URL, 'revokeObjectURL', original.revoke)
    else delete (URL as unknown as Record<string, unknown>).revokeObjectURL
  }
})

test('a second voice sample during active playback gives the audio session back while its download is pending', async () => {
  spyOn(sdk, 'settingsUiGet').mockResolvedValue({ data: browserDefaults } as never)
  let downloads = 0
  let resolveSecondDownload!: (value: unknown) => void
  spyOn(sdk, 'audioVoicePreview').mockImplementation((() => {
    downloads++
    if (downloads === 1) return Promise.resolve({ data: new Blob(['mp3'], { type: 'audio/mpeg' }) })
    // The second download stays pending until the test ends.
    return new Promise(done => { resolveSecondDownload = done })
  }) as never)
  const original = {
    Audio: Object.getOwnPropertyDescriptor(globalThis, 'Audio'),
    create: Object.getOwnPropertyDescriptor(URL, 'createObjectURL'),
    revoke: Object.getOwnPropertyDescriptor(URL, 'revokeObjectURL'),
  }
  const session = { type: 'ambient' as string }
  const playTypes: string[] = []
  class FakeAudio {
    constructor(readonly url: string) {}
    addEventListener() {}
    play() { playTypes.push(session.type); return Promise.resolve() }
    pause() {}
  }
  Object.defineProperty(navigator, 'audioSession', { configurable: true, value: session })
  Object.defineProperty(globalThis, 'Audio', { configurable: true, value: FakeAudio })
  Object.defineProperty(URL, 'createObjectURL', { configurable: true, value: () => 'blob:fake' })
  Object.defineProperty(URL, 'revokeObjectURL', { configurable: true, value: () => {} })
  try {
    open(undefined, ['voice'])
    const buttons = await waitFor(() => {
      const found = screen.getAllByRole('button', { name: de.voiceSelection.preview }) as HTMLButtonElement[]
      expect(found.map(button => button.disabled)).toEqual([false, false])
      return found
    })
    // The first sample plays and keeps the session while its request has finished, so the
    // buttons are enabled again.
    fireEvent.click(buttons[0]!)
    await waitFor(() => expect(playTypes).toEqual(['playback']))
    expect(session.type).toBe('playback')
    await waitFor(() => expect(screen.getAllByRole('button', { name: de.voiceSelection.preview })
      .map(button => (button as HTMLButtonElement).disabled)).toEqual([false, false]))
    // A second sample starts while the first is still playing; its download stays pending.
    fireEvent.click(screen.getAllByRole('button', { name: de.voiceSelection.preview })[0]!)
    await waitFor(() => expect(resolveSecondDownload).toBeDefined())
    // Starting the second sample stopped the previous one and gave the session back before
    // the new download finished — no end, error or catch path has run yet.
    expect(session.type).toBe('ambient')
  } finally {
    delete (navigator as { audioSession?: unknown }).audioSession
    if (original.Audio) Object.defineProperty(globalThis, 'Audio', original.Audio)
    else delete (globalThis as Record<string, unknown>).Audio
    if (original.create) Object.defineProperty(URL, 'createObjectURL', original.create)
    else delete (URL as unknown as Record<string, unknown>).createObjectURL
    if (original.revoke) Object.defineProperty(URL, 'revokeObjectURL', original.revoke)
    else delete (URL as unknown as Record<string, unknown>).revokeObjectURL
  }
})
