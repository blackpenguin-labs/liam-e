// i18n-exempt: synthetic API fixtures, model IDs and test labels.
import { afterEach, expect, spyOn, test } from 'bun:test'
import { onlineManager, QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { client as api } from '../api/generated/client.gen'
import { createQueryClient } from '../api/queryClient'
import type { AudioSettingsOut, LiveProbeOut, ProbeOut } from '../api/generated/types.gen'
import { de } from '../i18n/de'
import { en } from '../i18n/en'
import { formatStamp } from '../i18n/format'
import { I18nProvider } from '../i18n/I18n'
import { AudioSettings } from './AudioSettings'
import { audioSettingsQuery } from './audioSettingsApi'
import { settingsGroups } from './sections'
import { SettingsSaveBar, SettingsSaveProvider } from './SettingsSave'

const original = globalThis.fetch
const config = api.getConfig()
const STT = 'voxtral-mini-transcribe-3'
const TTS = 'voxtral-mini-tts-3-0'
const CHECKED = '2026-01-01T10:00:00Z'
type Feature = 'voice_mode' | 'dictation' | 'read_aloud'

const probe = (model: string, over: Partial<ProbeOut> = {}): ProbeOut => ({
  status: 'not_run', model, probed_model: null, resolved_model: null, checked_at: null, code: null, ...over,
})

const off = (over: Partial<AudioSettingsOut> = {}): AudioSettingsOut => ({
  revision: 1,
  changed_at: null,
  owner_bound: true,
  voice_mode_supported: true,
  voice_mode: { enabled: false, ready: true },
  dictation: { enabled: false, ready: false },
  read_aloud: { enabled: false, ready: false },
  stt: probe(STT),
  tts: probe(TTS),
  live: null,
  upload_limit: { status: 'not_run', max_upload_bytes: 10_485_760, checked_at: null },
  ...over,
})

const checked = (over: Partial<AudioSettingsOut> = {}): AudioSettingsOut => off({
  dictation: { enabled: false, ready: true },
  read_aloud: { enabled: false, ready: true },
  stt: probe(STT, { status: 'passed', probed_model: STT, checked_at: CHECKED }),
  tts: probe(TTS, { status: 'passed', probed_model: TTS, checked_at: CHECKED }),
  upload_limit: { status: 'passed', max_upload_bytes: 10_485_760, checked_at: CHECKED },
  ...over,
})

type RecordedRequest = { method: string; path: string; body: unknown; signal?: AbortSignal }
let requests: RecordedRequest[]

function setup({ initial = off(), respond, locale = 'de', reuse, readTimeoutMs }: {
  reuse?: QueryClient
  initial?: AudioSettingsOut
  respond?: (request: RecordedRequest) => Response | Promise<Response | undefined> | undefined
  locale?: 'de' | 'en'
  readTimeoutMs?: number
} = {}) {
  requests = []
  let current = structuredClone(initial)
  api.setConfig({ baseUrl: 'https://api.example.test' })
  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const req = input instanceof Request ? input : new Request(input, init)
    const url = new URL(req.url)
    const raw = req.method === 'POST' ? await req.clone().text() : ''
    const request: RecordedRequest = { method: req.method, path: url.pathname, body: raw ? JSON.parse(raw) as unknown : undefined, signal: req.signal }
    requests.push(request)
    const custom = await respond?.(request)
    if (custom) return custom
    const body = request.body as { feature: Feature; expected_revision?: number } | undefined
    if (req.method === 'POST' && url.pathname.endsWith('/disable') && body) {
      // Like the server: every turn-off advances the revision, so a pending turn-on goes stale.
      current = { ...current, [body.feature]: { ...current[body.feature], enabled: false }, revision: current.revision + 1 }
      return Response.json({ feature: body.feature, revision: current.revision })
    }
    if (req.method === 'POST' && url.pathname.endsWith('/enable') && body) {
      if (body.expected_revision !== current.revision) return refused(409, 'audio_settings_conflict')
      if (!current[body.feature].ready) return refused(409, 'audio_check_required')
      current = { ...current, [body.feature]: { ...current[body.feature], enabled: true }, revision: current.revision + 1, changed_at: CHECKED }
      return Response.json(current)
    }
    return Response.json(current)
  }) as typeof fetch

  const client = reuse ?? new QueryClient({ defaultOptions: { queries: { retry: false } } })
  client.setQueryData(['audio', 'capabilities'], { stt: null, tts: null })
  const view = render(
    <I18nProvider locale={locale}>
      <QueryClientProvider client={client}>
        <SettingsSaveProvider>
          <AudioSettings readTimeoutMs={readTimeoutMs} />
          <SettingsSaveBar />
        </SettingsSaveProvider>
      </QueryClientProvider>
    </I18nProvider>,
  )
  return { client, unmount: view.unmount, setState: (next: AudioSettingsOut) => { current = structuredClone(next) } }
}

const refused = (status: number, code: string) => Response.json({ detail: { code, message: 'test-only' } }, { status })
const labels = (texts: typeof de | typeof en = de) => ({
  voice_mode: texts.audioSettings.voiceMode.label, dictation: texts.audioSettings.dictation.label, read_aloud: texts.audioSettings.readAloud.label,
})
const toggle = (feature: Feature, texts: typeof de | typeof en = de) => screen.findByRole('switch', { name: labels(texts)[feature] })
const isOn = (element: HTMLElement) => element.getAttribute('aria-checked') === 'true'
const isDisabled = (element: HTMLElement) => (element as HTMLButtonElement).disabled
const description = (element: HTMLElement) => (element.getAttribute('aria-describedby') ?? '').split(' ')
  .map(id => document.getElementById(id)?.textContent ?? '').join(' ')
const stamp = (value: string, locale: 'de' | 'en' = 'de') => formatStamp(new Date(value), new Date(), undefined, locale)
const posts = () => requests.filter(request => request.method === 'POST').map(({ method, path, body }) => ({ method, path, body }))

afterEach(() => {
  cleanup()
  onlineManager.setOnline(true)
  globalThis.fetch = original
  api.setConfig(config)
})

test('settings navigation lists Audio under Assistent, after Modell, in both languages', () => {
  for (const texts of [de, en]) {
    const assistant = settingsGroups(texts).find(group => group.id === 'assistant')
    const ids = assistant?.items.map(item => item.id) ?? []
    expect(ids.slice(0, 2)).toEqual(['models', 'audio'])
    expect(assistant?.items[1]).toEqual(expect.objectContaining({ to: '/settings/audio', label: texts.settingsNav.items.audio.label }))
  }
})

test('by default everything is off: voice mode can turn on, dictation and read-aloud wait for their checks', async () => {
  setup()
  const voice = await toggle('voice_mode')
  const dictation = await toggle('dictation')
  const readAloud = await toggle('read_aloud')
  expect([voice, dictation, readAloud].map(isOn)).toEqual([false, false, false])
  expect(isDisabled(voice)).toBe(false)
  // Negative cases: neither switch can turn on before its check has passed for the configured model.
  expect(isDisabled(dictation)).toBe(true)
  expect(isDisabled(readAloud)).toBe(true)
  expect(description(dictation)).toContain(de.audioSettings.sttNotRun)
  expect(description(dictation)).toContain(de.audioSettings.uploadNotRun)
  expect(description(readAloud)).toContain(de.audioSettings.ttsNotRun)
  expect(description(voice)).not.toContain(de.audioSettings.sttNotRun)
  expect(screen.getByRole('link', { name: de.audioSettings.openDeviceTest }).getAttribute('href')).toBe('/audio-device-test')
  expect(screen.queryByText(de.settingsUi.unsaved)).toBeNull()
  expect(posts()).toEqual([])
})

test('turning voice mode on sends the shown revision, reads „an“ only after the answer and refreshes the composer', async () => {
  let release: () => void = () => {}
  const held = new Promise<void>(resolve => { release = resolve })
  const { client } = setup({ respond: async request => { if (request.path.endsWith('/enable')) await held; return undefined } })
  const voice = await toggle('voice_mode')
  fireEvent.click(voice)
  await waitFor(() => expect(posts()).toHaveLength(1))
  expect(posts()[0]).toEqual({ method: 'POST', path: '/api/v1/settings/audio/enable', body: { feature: 'voice_mode', expected_revision: 1 } })
  expect(isOn(voice)).toBe(false)
  expect(voice.getAttribute('aria-busy')).toBe('true')
  release()
  await waitFor(() => expect(isOn(voice)).toBe(true))
  expect(await screen.findByText(de.audioSettings.turnedOn(de.audioSettings.voiceMode.label))).toBeTruthy()
  // The page shows the active speech service, so it observes the preset capabilities: invalidating refetches them.
  await waitFor(() => expect(requests.some(request => request.path === '/api/v1/audio/capabilities')).toBe(true))
  expect(client.getQueryData<AudioSettingsOut>(audioSettingsQuery().queryKey)?.revision).toBe(2)
})

test('turning a switch off needs no revision and no confirmation', async () => {
  setup({ initial: checked({ revision: 4, dictation: { enabled: true, ready: true } }) })
  const dictation = await toggle('dictation')
  expect(isOn(dictation)).toBe(true)
  fireEvent.click(dictation)
  await waitFor(() => expect(isOn(dictation)).toBe(false))
  expect(posts()).toEqual([{ method: 'POST', path: '/api/v1/settings/audio/disable', body: { feature: 'dictation' } }])
  expect(screen.queryByRole('dialog')).toBeNull()
  expect(await screen.findByText(de.audioSettings.turnedOff(de.audioSettings.dictation.label))).toBeTruthy()
})

test('a confirmed turn-off reads „aus“ even when the follow-up read fails', async () => {
  let disabled = false
  setup({
    initial: checked({ revision: 4, dictation: { enabled: true, ready: true } }),
    respond: request => {
      if (request.path.endsWith('/disable')) disabled = true
      else if (disabled && request.method === 'GET' && request.path.endsWith('/settings/audio')) return Response.json({ detail: 'test-only' }, { status: 500 })
      return undefined
    },
  })
  const dictation = await toggle('dictation')
  fireEvent.click(dictation)
  await waitFor(() => expect(isOn(dictation)).toBe(false))
  expect(await screen.findByText(de.audioSettings.turnedOff(de.audioSettings.dictation.label))).toBeTruthy()
  expect(isOn(await toggle('dictation'))).toBe(false)
})

test('a delayed turn-off acknowledgement does not overwrite a newer snapshot or stamp it with an older revision', async () => {
  let release: () => void = () => {}
  const held = new Promise<void>(resolve => { release = resolve })
  let released = false
  const { client } = setup({
    initial: checked({ revision: 4, dictation: { enabled: true, ready: true } }),
    respond: async request => {
      if (request.path.endsWith('/disable')) { await held; return Response.json({ feature: 'dictation', revision: 5 }) }
      // The follow-up read fails once released, so only the cache decides what shows.
      if (released && request.method === 'GET' && request.path.endsWith('/settings/audio')) return Response.json({ detail: 'test-only' }, { status: 500 })
      return undefined
    },
  })
  const dictation = await toggle('dictation')
  fireEvent.click(dictation)
  await waitFor(() => expect(posts()).toHaveLength(1))
  // Meanwhile another switch changed: a newer snapshot (revision 7) has read-aloud on.
  const key = audioSettingsQuery().queryKey
  client.setQueryData<AudioSettingsOut>(key, checked({ revision: 7, dictation: { enabled: true, ready: true }, read_aloud: { enabled: true, ready: true } }))
  released = true
  release()
  expect(await screen.findByText(de.audioSettings.turnedOff(de.audioSettings.dictation.label))).toBeTruthy()
  const cached = client.getQueryData<AudioSettingsOut>(key)
  // The older acknowledgement (revision 5) neither lowers the revision nor undoes the newer snapshot.
  expect(cached?.revision).toBe(7)
  expect(cached?.read_aloud.enabled).toBe(true)
  expect(cached?.dictation.enabled).toBe(true)
})

test('a delayed enable response after a confirmed turn-off does not turn the switch back on', async () => {
  let release: () => void = () => {}
  const held = new Promise<void>(resolve => { release = resolve })
  let failReads = false
  const respond = (request: RecordedRequest) => {
    if (request.path.endsWith('/enable')) {
      // Dictation was on at revision 4; this enable (read-aloud) is answered late with revision 5.
      return held.then(() => Response.json(checked({ revision: 5, dictation: { enabled: true, ready: true }, read_aloud: { enabled: true, ready: true } })))
    }
    if (request.path.endsWith('/disable')) { failReads = true; return Response.json({ feature: 'dictation', revision: 6 }) }
    if (failReads && request.method === 'GET' && request.path.endsWith('/settings/audio')) return Response.json({ detail: 'test-only' }, { status: 500 })
    return undefined
  }
  const { client } = setup({ initial: checked({ revision: 4, dictation: { enabled: true, ready: true } }), respond })
  fireEvent.click(await toggle('read_aloud'))
  await waitFor(() => expect(posts()).toHaveLength(1))
  // Remount the page on the same cache while the enable is still pending.
  cleanup()
  setup({ initial: checked({ revision: 4, dictation: { enabled: true, ready: true } }), respond, reuse: client })
  fireEvent.click(await toggle('dictation'))
  await waitFor(() => expect(posts().some(request => request.path.endsWith('/disable'))).toBe(true))
  await waitFor(() => expect(client.getQueryData<AudioSettingsOut>(audioSettingsQuery().queryKey)?.dictation.enabled).toBe(false))
  release()
  await waitFor(() => expect(client.getQueryData<AudioSettingsOut>(audioSettingsQuery().queryKey)?.read_aloud.enabled).toBe(true))
  // The late response (revision 5) is older than the turn-off (revision 6): dictation stays off.
  expect(client.getQueryData<AudioSettingsOut>(audioSettingsQuery().queryKey)?.dictation.enabled).toBe(false)
})

test('a delayed enable response does not cancel the follow-up read after a confirmed turn-off', async () => {
  let releaseEnable: () => void = () => {}
  const heldEnable = new Promise<void>(resolve => { releaseEnable = resolve })
  let releaseRead: () => void = () => {}
  const heldRead = new Promise<void>(resolve => { releaseRead = resolve })
  let disabled = false
  let followUpStarted = false
  let serverState = checked({ revision: 4, dictation: { enabled: true, ready: true } })
  const respond = (request: RecordedRequest) => {
    const body = request.body as { feature: Feature; expected_revision?: number } | undefined
    if (request.path.endsWith('/enable') && body) {
      if (body.feature === 'read_aloud') {
        // Server committed revision 5 for read-aloud, but the response arrives late.
        return heldEnable.then(() => Response.json(checked({ revision: 5, dictation: { enabled: true, ready: true }, read_aloud: { enabled: true, ready: true } })))
      }
      if (body.expected_revision !== serverState.revision) return refused(409, 'audio_settings_conflict')
      serverState = { ...serverState, [body.feature]: { ...serverState[body.feature], enabled: true }, revision: serverState.revision + 1, changed_at: CHECKED }
      return Response.json(serverState)
    }
    if (request.path.endsWith('/disable') && body) {
      disabled = true
      serverState = checked({ revision: 6, dictation: { enabled: false, ready: true }, read_aloud: { enabled: true, ready: true } })
      return Response.json({ feature: body.feature, revision: serverState.revision })
    }
    if (disabled && request.method === 'GET' && request.path.endsWith('/settings/audio')) {
      followUpStarted = true
      const snapshot = structuredClone(serverState)
      return heldRead.then(() => Response.json(snapshot))
    }
    return Response.json(serverState)
  }
  const { client } = setup({ initial: serverState, respond })
  fireEvent.click(await toggle('read_aloud'))
  await waitFor(() => expect(posts()).toHaveLength(1))
  // Remount the page on the same cache while the enable is still pending.
  cleanup()
  setup({ initial: serverState, respond, reuse: client })
  fireEvent.click(await toggle('dictation'))
  await waitFor(() => expect(followUpStarted).toBe(true))
  // The delayed enable arrives while the disable's follow-up read is still in flight.
  releaseEnable()
  await waitFor(() => expect(client.getQueryData<AudioSettingsOut>(audioSettingsQuery().queryKey)?.read_aloud.enabled).toBe(true))
  expect(client.getQueryData<AudioSettingsOut>(audioSettingsQuery().queryKey)?.dictation.enabled).toBe(false)
  // Let the follow-up read finish: it must not have been cancelled and must supply revision 6.
  releaseRead()
  expect(await screen.findByText(de.audioSettings.turnedOff(de.audioSettings.dictation.label))).toBeTruthy()
  await waitFor(() => expect(client.getQueryData<AudioSettingsOut>(audioSettingsQuery().queryKey)?.revision).toBe(6))
  // The next enable uses revision 6 instead of getting a 409 conflict with revision 5.
  fireEvent.click(await toggle('voice_mode'))
  expect(await screen.findByText(de.audioSettings.turnedOn(de.audioSettings.voiceMode.label))).toBeTruthy()
  expect(isOn(await toggle('voice_mode'))).toBe(true)
  expect(posts().at(-1)).toEqual({ method: 'POST', path: '/api/v1/settings/audio/enable', body: { feature: 'voice_mode', expected_revision: 6 } })
})

test('an older settings read finishing after an enable does not discard the newer state', async () => {
  let releaseRead: () => void = () => {}
  const heldRead = new Promise<void>(resolve => { releaseRead = resolve })
  let reads = 0
  let readFinished = false
  let readSignal: AbortSignal | undefined
  const { client } = setup({
    initial: off({ revision: 1 }),
    respond: request => {
      if (request.method === 'GET' && request.path.endsWith('/settings/audio')) {
        reads += 1
        if (reads === 2) {
          readSignal = request.signal
          return heldRead.then(() => {
            readFinished = true
            return Response.json(off({ revision: 1 }))
          })
        }
      }
      return undefined
    },
  })
  const voice = await toggle('voice_mode')
  const refetch = client.refetchQueries({ queryKey: audioSettingsQuery().queryKey })
  await waitFor(() => expect(reads).toBe(2))
  fireEvent.click(voice)
  await waitFor(() => expect(isOn(voice)).toBe(true))
  expect(client.getQueryData<AudioSettingsOut>(audioSettingsQuery().queryKey)?.revision).toBe(2)
  expect(readSignal?.aborted).toBe(false)
  releaseRead()
  await refetch
  expect(readFinished).toBe(true)
  expect(readSignal?.aborted).toBe(false)
  expect(client.getQueryData<AudioSettingsOut>(audioSettingsQuery().queryKey)?.revision).toBe(2)
  expect(isOn(await toggle('voice_mode'))).toBe(true)
})

test('a held read cancelled by a turn-off with a failed follow-up keeps the newer revision and confirmed enable', async () => {
  let releaseRead: () => void = () => {}
  const heldRead = new Promise<void>(resolve => { releaseRead = resolve })
  let reads = 0
  let readSignal: AbortSignal | undefined
  let failReads = false
  let serverState = checked({ revision: 4, dictation: { enabled: true, ready: true } })
  const { client } = setup({
    initial: serverState,
    respond: request => {
      const body = request.body as { feature: Feature; expected_revision?: number } | undefined
      if (request.method === 'GET' && request.path.endsWith('/settings/audio')) {
        reads += 1
        if (reads === 2) {
          readSignal = request.signal
          const snapshot = structuredClone(serverState)
          return heldRead.then(() => Response.json(snapshot))
        }
        if (failReads) return Response.json({ detail: 'test-only' }, { status: 500 })
        return Response.json(serverState)
      }
      if (request.path.endsWith('/enable') && body) {
        if (body.expected_revision !== serverState.revision) return refused(409, 'audio_settings_conflict')
        serverState = { ...serverState, [body.feature]: { ...serverState[body.feature], enabled: true }, revision: serverState.revision + 1, changed_at: CHECKED }
        return Response.json(serverState)
      }
      if (request.path.endsWith('/disable') && body) {
        failReads = true
        serverState = { ...serverState, [body.feature]: { ...serverState[body.feature], enabled: false }, revision: serverState.revision + 1 }
        return Response.json({ feature: body.feature, revision: serverState.revision })
      }
      return undefined
    },
  })
  const cancelSpy = spyOn(client, 'cancelQueries')
  try {
    await toggle('dictation')
    const refetch = client.refetchQueries({ queryKey: audioSettingsQuery().queryKey })
    await waitFor(() => expect(reads).toBe(2))
    // Confirm an enable (revision 5) while the older read (started at revision 4) is still held.
    fireEvent.click(await toggle('read_aloud'))
    await waitFor(() => expect(isOn(screen.getByRole('switch', { name: labels().read_aloud }))).toBe(true))
    expect(client.getQueryData<AudioSettingsOut>(audioSettingsQuery().queryKey)?.revision).toBe(5)
    expect(readSignal?.aborted).toBe(false)
    // A confirmed turn-off cancels the held read without reverting; the follow-up read fails.
    fireEvent.click(await toggle('dictation'))
    expect(await screen.findByText(de.audioSettings.turnedOff(de.audioSettings.dictation.label))).toBeTruthy()
    expect(reads).toBe(3)
    expect(readSignal?.aborted).toBe(true)
    expect(cancelSpy).toHaveBeenCalledWith({ queryKey: audioSettingsQuery().queryKey, exact: true }, { revert: false })
    const cached = client.getQueryData<AudioSettingsOut>(audioSettingsQuery().queryKey)
    expect(cached?.revision).toBe(5)
    expect(cached?.read_aloud.enabled).toBe(true)
    expect(cached?.dictation.enabled).toBe(false)
    expect(isOn(await toggle('read_aloud'))).toBe(true)
    expect(isOn(await toggle('dictation'))).toBe(false)
    releaseRead()
    await refetch
    expect(client.getQueryData<AudioSettingsOut>(audioSettingsQuery().queryKey)?.revision).toBe(5)
    expect(isOn(await toggle('read_aloud'))).toBe(true)
    expect(isOn(await toggle('dictation'))).toBe(false)
    // A subsequent enable sends the surviving revision 5 rather than the older snapshot's revision 4.
    fireEvent.click(await toggle('voice_mode'))
    await waitFor(() => expect(posts().at(-1)).toEqual({ method: 'POST', path: '/api/v1/settings/audio/enable', body: { feature: 'voice_mode', expected_revision: 5 } }))
  } finally {
    cancelSpy.mockRestore()
  }
})

test('leaving the page while a settings read is held does not roll back a confirmed enable', async () => {
  let releaseRead: () => void = () => {}
  const heldRead = new Promise<void>(resolve => { releaseRead = resolve })
  let reads = 0
  let readSignal: AbortSignal | undefined
  let failReads = false
  let serverState = checked({ revision: 4, dictation: { enabled: true, ready: true } })
  const respond = (request: RecordedRequest) => {
    const body = request.body as { feature: Feature; expected_revision?: number } | undefined
    if (request.method === 'GET' && request.path.endsWith('/settings/audio')) {
      reads += 1
      if (reads === 2) {
        readSignal = request.signal
        const snapshot = structuredClone(serverState)
        return heldRead.then(() => Response.json(snapshot))
      }
      if (failReads) return Response.json({ detail: 'test-only' }, { status: 500 })
      return Response.json(serverState)
    }
    if (request.path.endsWith('/enable') && body) {
      if (body.expected_revision !== serverState.revision) return refused(409, 'audio_settings_conflict')
      serverState = { ...serverState, [body.feature]: { ...serverState[body.feature], enabled: true }, revision: serverState.revision + 1, changed_at: CHECKED }
      return Response.json(serverState)
    }
    return undefined
  }
  const { client, unmount } = setup({ initial: serverState, respond })
  const key = audioSettingsQuery().queryKey
  await toggle('dictation')
  const refetch = client.refetchQueries({ queryKey: key })
  await waitFor(() => expect(reads).toBe(2))
  // Confirm an enable (revision 5) while the older read (started at revision 4) is still held.
  fireEvent.click(await toggle('read_aloud'))
  await waitFor(() => expect(isOn(screen.getByRole('switch', { name: labels().read_aloud }))).toBe(true))
  expect(client.getQueryData<AudioSettingsOut>(key)?.revision).toBe(5)
  // Leaving the page cancels the held read without rolling back the confirmed enable.
  unmount()
  expect(readSignal?.aborted).toBe(true)
  expect(client.getQueryState(key)?.fetchStatus).toBe('idle')
  expect(client.getQueryData<AudioSettingsOut>(key)?.revision).toBe(5)
  expect(client.getQueryData<AudioSettingsOut>(key)?.read_aloud.enabled).toBe(true)
  // Even after the held older read resolves, revision 5 and the confirmed enable survive.
  releaseRead()
  await refetch
  expect(client.getQueryData<AudioSettingsOut>(key)?.revision).toBe(5)
  expect(client.getQueryData<AudioSettingsOut>(key)?.read_aloud.enabled).toBe(true)
  // Returning to the page (even if the remount read fails) keeps the confirmed enable and revision 5.
  failReads = true
  setup({ initial: serverState, respond, reuse: client })
  expect(isOn(await toggle('read_aloud'))).toBe(true)
  fireEvent.click(await toggle('voice_mode'))
  expect(await screen.findByText(de.audioSettings.turnedOn(de.audioSettings.voiceMode.label))).toBeTruthy()
  expect(isOn(await toggle('voice_mode'))).toBe(true)
  expect(posts().at(-1)).toEqual({ method: 'POST', path: '/api/v1/settings/audio/enable', body: { feature: 'voice_mode', expected_revision: 5 } })
})

test('leaving while the first settings read stalls aborts it so reopening can retry and load', async () => {
  let releaseFirst: () => void = () => {}
  const heldFirst = new Promise<void>(resolve => { releaseFirst = resolve })
  let reads = 0
  let firstSignal: AbortSignal | undefined
  const respond = (request: RecordedRequest) => {
    if (request.method !== 'GET' || !request.path.endsWith('/settings/audio')) return undefined
    reads += 1
    if (reads === 1) {
      firstSignal = request.signal
      return heldFirst.then(() => Response.json(off({ revision: 1 })))
    }
    if (reads === 2) return refused(503, 'audio_settings_unavailable')
    return Response.json(checked({ revision: 2 }))
  }
  const { client, unmount } = setup({ respond })
  const key = audioSettingsQuery().queryKey
  expect(await screen.findByText(de.audioSettings.loading)).toBeTruthy()
  await waitFor(() => expect(reads).toBe(1))
  expect(screen.queryByRole('button', { name: de.chat.retry })).toBeNull()

  // Leaving the page aborts the stalled first read instead of keeping it alive across remounts.
  unmount()
  expect(firstSignal?.aborted).toBe(true)
  expect(client.getQueryState(key)?.fetchStatus).toBe('idle')

  // Opening Audio again starts a fresh read; if it fails, retry and turn-off-all are offered.
  setup({ respond, reuse: client })
  await waitFor(() => expect(reads).toBe(2))
  expect(await screen.findByText(de.audioSettings.errorUnavailable)).toBeTruthy()
  expect(screen.getByRole('button', { name: de.audioSettings.turnOffAll })).toBeTruthy()

  // Retrying starts another read and loads the switches without waiting for the stalled first read.
  fireEvent.click(screen.getByRole('button', { name: de.chat.retry }))
  expect(await toggle('dictation')).toBeTruthy()
  expect(reads).toBe(3)
  expect(client.getQueryData<AudioSettingsOut>(key)?.revision).toBe(2)

  // Even if the stalled first read resolves later with an older revision, revision 2 survives.
  releaseFirst()
  await Promise.resolve()
  expect(client.getQueryData<AudioSettingsOut>(key)?.revision).toBe(2)
})

test('a replacement settings read that never settles times out so retry and turn-off-all appear', async () => {
  let reads = 0
  let firstSignal: AbortSignal | undefined
  let secondSignal: AbortSignal | undefined
  const respond = (request: RecordedRequest) => {
    if (request.method !== 'GET' || !request.path.endsWith('/settings/audio')) return undefined
    reads += 1
    if (reads === 1) {
      firstSignal = request.signal
      return new Promise<Response>(() => {})
    }
    if (reads === 2) {
      secondSignal = request.signal
      return new Promise<Response>(() => {})
    }
    return Response.json(checked({ revision: 2 }))
  }
  // Use the production QueryClient (with browser retries enabled) so a timed-out read must surface
  // retry right away instead of hanging behind automatic retries.
  const productionClient = createQueryClient()
  const { client, unmount } = setup({ respond, reuse: productionClient, readTimeoutMs: 40 })
  const key = audioSettingsQuery().queryKey
  expect(await screen.findByText(de.audioSettings.loading)).toBeTruthy()
  await waitFor(() => expect(reads).toBe(1))

  // Leaving aborts the stalled first read.
  unmount()
  expect(firstSignal?.aborted).toBe(true)
  expect(client.getQueryState(key)?.fetchStatus).toBe('idle')

  // Reopening starts a replacement read that never settles; its deadline aborts it and offers retry.
  setup({ respond, reuse: client, readTimeoutMs: 40 })
  await waitFor(() => expect(reads).toBe(2))
  expect(await screen.findByText(de.audioSettings.errorUnavailable)).toBeTruthy()
  expect(secondSignal?.aborted).toBe(true)
  expect(reads).toBe(2)
  expect(client.getQueryState(key)?.fetchStatus).toBe('idle')
  expect(screen.getByRole('button', { name: de.audioSettings.turnOffAll })).toBeTruthy()

  // Clicking retry starts a fresh read and loads the switches.
  fireEvent.click(screen.getByRole('button', { name: de.chat.retry }))
  expect(await toggle('dictation')).toBeTruthy()
  expect(reads).toBe(3)
  expect(client.getQueryData<AudioSettingsOut>(key)?.revision).toBe(2)
})

test('when the browser is considered offline with an empty cache, the paused read still offers Retry and recovers', async () => {
  let reads = 0
  const respond = (request: RecordedRequest) => {
    if (request.method !== 'GET' || !request.path.endsWith('/settings/audio')) return undefined
    reads += 1
    if (reads === 1) return refused(503, 'audio_settings_unavailable')
    return undefined
  }
  onlineManager.setOnline(false)
  const { client } = setup({
    initial: checked({ revision: 2, dictation: { enabled: true, ready: true } }),
    respond,
    reuse: createQueryClient(),
  })
  const key = audioSettingsQuery().queryKey

  // The read is paused while offline, yet the page never stays stuck on loading without Retry.
  expect(await screen.findByText(de.audioSettings.errorUnavailable)).toBeTruthy()
  expect(screen.queryByText(de.audioSettings.loading)).toBeNull()
  expect(client.getQueryState(key)?.fetchStatus).toBe('paused')
  expect(reads).toBe(0)
  expect(screen.getByRole('button', { name: de.audioSettings.turnOffAll })).toBeTruthy()

  // Clicking Retry while still offline tries once; if that fails, Retry stays offered.
  fireEvent.click(screen.getByRole('button', { name: de.chat.retry }))
  await waitFor(() => expect(reads).toBe(1))
  expect(await screen.findByText(de.audioSettings.errorUnavailable)).toBeTruthy()
  expect(screen.getByRole('button', { name: de.chat.retry })).toBeTruthy()
  expect(client.getQueryState(key)?.fetchStatus).toBe('idle')

  // Clicking Retry again while still offline (e.g. local server reachable despite stale offline flag) loads.
  fireEvent.click(screen.getByRole('button', { name: de.chat.retry }))
  expect(await toggle('dictation')).toBeTruthy()
  expect(reads).toBe(2)
  expect(client.getQueryData<AudioSettingsOut>(key)?.revision).toBe(2)

  const dictation = await toggle('dictation')
  fireEvent.click(dictation)
  expect(await screen.findByText(de.audioSettings.turnedOff(labels().dictation))).toBeTruthy()
  expect(isOn(dictation)).toBe(false)
  fireEvent.click(dictation)
  expect(await screen.findByText(de.audioSettings.turnedOn(labels().dictation))).toBeTruthy()
  expect(posts().at(-1)?.body).toEqual({ feature: 'dictation', expected_revision: 3 })
  expect(isOn(dictation)).toBe(true)
  expect(reads).toBe(3)
})

test('when offline with a paused read, „Audio ausschalten“ completes without hanging on a paused refetch', async () => {
  let reads = 0
  const respond = (request: RecordedRequest) => {
    if (request.method === 'GET' && request.path.endsWith('/settings/audio')) {
      reads += 1
      return Response.json(checked({ revision: 3 }))
    }
    return undefined
  }
  onlineManager.setOnline(false)
  const { client } = setup({ respond, reuse: createQueryClient() })
  const key = audioSettingsQuery().queryKey
  expect(await screen.findByText(de.audioSettings.errorUnavailable)).toBeTruthy()
  expect(client.getQueryState(key)?.fetchStatus).toBe('paused')

  fireEvent.click(screen.getByRole('button', { name: de.audioSettings.turnOffAll }))
  expect(await screen.findByText(de.audioSettings.turnedOffAll)).toBeTruthy()
  expect(reads).toBe(0)
  expect(posts()).toEqual(['voice_mode', 'dictation', 'read_aloud'].map(feature => ({ method: 'POST', path: '/api/v1/settings/audio/disable', body: { feature } })))
  expect(isDisabled(screen.getByRole('button', { name: de.audioSettings.turnOffAll }))).toBe(false)

  // Once the browser comes back online, the settings load cleanly.
  onlineManager.setOnline(true)
  expect(await toggle('dictation')).toBeTruthy()
  expect(reads).toBe(1)
})

test('a late disable response after unmount updates the cache without starting a settings read', async () => {
  let releaseDisable: () => void = () => {}
  const heldDisable = new Promise<void>(resolve => { releaseDisable = resolve })
  let reads = 0
  const respond = (request: RecordedRequest) => {
    if (request.method === 'GET' && request.path.endsWith('/settings/audio')) {
      reads += 1
      return Response.json(checked({ revision: 4, dictation: { enabled: true, ready: true } }))
    }
    if (request.path.endsWith('/disable')) {
      return heldDisable.then(() => Response.json({ feature: 'dictation', revision: 5 }))
    }
    return undefined
  }
  const { client, unmount } = setup({ respond })
  const key = audioSettingsQuery().queryKey
  fireEvent.click(await toggle('dictation'))
  await waitFor(() => expect(posts()).toHaveLength(1))
  expect(reads).toBe(1)

  unmount()
  releaseDisable()
  await waitFor(() => expect(client.getQueryData<AudioSettingsOut>(key)?.dictation.enabled).toBe(false))
  await new Promise(resolve => setTimeout(resolve, 25))
  expect(reads).toBe(1)
  expect(client.getQueryState(key)?.fetchStatus).toBe('idle')

  // Reopening reads fresh, and even an older snapshot (revision 4) keeps dictation off.
  setup({ respond, reuse: client })
  expect(isOn(await toggle('dictation'))).toBe(false)
  await waitFor(() => expect(reads).toBe(2))
  expect(isOn(await toggle('dictation'))).toBe(false)
})

test('a late turn-off-all response after unmount starts no read and does not cancel a reopened page’s read', async () => {
  let releaseDisable: () => void = () => {}
  const heldDisable = new Promise<void>(resolve => { releaseDisable = resolve })
  let releaseReopenRead: () => void = () => {}
  const heldReopenRead = new Promise<void>(resolve => { releaseReopenRead = resolve })
  let reads = 0
  let disableRev = 4
  let reopenSignal: AbortSignal | undefined
  const disables: Feature[] = []
  const respond = (request: RecordedRequest) => {
    if (request.method === 'GET' && request.path.endsWith('/settings/audio')) {
      reads += 1
      if (reads === 1) return refused(503, 'audio_settings_unavailable')
      reopenSignal = request.signal
      // Older server snapshot taken before turn-off-all settled.
      return heldReopenRead.then(() => Response.json(checked({
        revision: 4,
        voice_mode: { enabled: true, ready: true },
        dictation: { enabled: true, ready: true },
        read_aloud: { enabled: true, ready: true },
      })))
    }
    if (request.path.endsWith('/disable')) {
      const body = request.body as { feature: Feature }
      disables.push(body.feature)
      const answer = () => {
        disableRev += 1
        return Response.json({ feature: body.feature, revision: disableRev })
      }
      return body.feature === 'voice_mode' ? heldDisable.then(answer) : answer()
    }
    return undefined
  }
  const { client, unmount } = setup({ respond })
  expect(await screen.findByText(de.audioSettings.errorUnavailable)).toBeTruthy()
  fireEvent.click(screen.getByRole('button', { name: de.audioSettings.turnOffAll }))
  await waitFor(() => expect(disables).toEqual(['voice_mode']))
  expect(reads).toBe(1)

  // Leave while turn-off-all is still in flight, then reopen before it answers.
  unmount()
  setup({ respond, reuse: client })
  await waitFor(() => expect(reads).toBe(2))

  // The unmounted page's turn-off-all finishes: it neither starts a third read nor cancels the reopened read.
  releaseDisable()
  await waitFor(() => expect(disables).toEqual(['voice_mode', 'dictation', 'read_aloud']))
  await new Promise(resolve => setTimeout(resolve, 25))
  expect(reads).toBe(2)
  expect(reopenSignal?.aborted).toBe(false)

  // When the reopened read finishes with the older snapshot, every disabled switch stays off.
  releaseReopenRead()
  expect(isOn(await toggle('voice_mode'))).toBe(false)
  expect(isOn(await toggle('dictation'))).toBe(false)
  expect(isOn(await toggle('read_aloud'))).toBe(false)
})

test('a late failed disable response after unmount starts no settings read', async () => {
  let releaseDisable: () => void = () => {}
  const heldDisable = new Promise<void>(resolve => { releaseDisable = resolve })
  let reads = 0
  const respond = (request: RecordedRequest) => {
    if (request.method === 'GET' && request.path.endsWith('/settings/audio')) {
      reads += 1
      return Response.json(checked({ revision: 4, dictation: { enabled: true, ready: true } }))
    }
    if (request.path.endsWith('/disable')) {
      return heldDisable.then(() => refused(503, 'audio_settings_unavailable'))
    }
    return undefined
  }
  const { client, unmount } = setup({ respond })
  const key = audioSettingsQuery().queryKey
  fireEvent.click(await toggle('dictation'))
  await waitFor(() => expect(posts()).toHaveLength(1))
  expect(reads).toBe(1)

  unmount()
  releaseDisable()
  await new Promise(resolve => setTimeout(resolve, 25))
  expect(reads).toBe(1)
  expect(client.getQueryState(key)?.fetchStatus).toBe('idle')
})

test('passed checks show model and stand, and dictation and read-aloud can turn on', async () => {
  setup({ initial: checked() })
  const dictation = await toggle('dictation')
  expect(description(dictation)).toContain(de.audioSettings.sttPassed(stamp(CHECKED)))
  expect(description(dictation)).toContain(de.audioSettings.uploadPassed(stamp(CHECKED)))
  expect(description(await toggle('read_aloud'))).toContain(de.audioSettings.ttsPassed(stamp(CHECKED)))
  fireEvent.click(dictation)
  await waitFor(() => expect(isOn(dictation)).toBe(true))
  expect(posts()[0]?.body).toEqual({ feature: 'dictation', expected_revision: 1 })
})

test('a changed model names both models, blocks turning on and marks a switch that is on as not working', async () => {
  setup({ initial: checked({
    read_aloud: { enabled: true, ready: false },
    dictation: { enabled: false, ready: false },
    tts: probe('voxtral-mini-tts-4', { status: 'model_changed', probed_model: TTS, checked_at: CHECKED }),
    stt: probe('voxtral-mini-transcribe-4', { status: 'model_changed', probed_model: STT, checked_at: CHECKED }),
  }) })
  const readAloud = await toggle('read_aloud')
  const dictation = await toggle('dictation')
  expect(description(readAloud)).toContain(de.audioSettings.modelChanged)
  expect(description(readAloud)).toContain(de.audioSettings.blocked)
  expect(description(dictation)).toContain(de.audioSettings.modelChanged)
  expect(description(dictation)).not.toContain(de.audioSettings.blocked)
  expect(isDisabled(dictation)).toBe(true)
  // A switch that is on stays offered so it can be turned off.
  expect(isDisabled(readAloud)).toBe(false)
  fireEvent.click(readAloud)
  await waitFor(() => expect(isOn(readAloud)).toBe(false))
  expect(posts().map(request => request.path)).toEqual(['/api/v1/settings/audio/disable'])
})

test('failed checks, invalid models and a changed upload limit are named honestly', async () => {
  setup({ initial: off({
    stt: probe(STT, { status: 'failed', probed_model: STT, checked_at: CHECKED, code: 'transcript_mismatch' }),
    tts: probe(null as unknown as string, { status: 'invalid_model_configuration', model: null }),
    upload_limit: { status: 'limits_changed', max_upload_bytes: 10_485_760, checked_at: CHECKED },
  }) })
  const dictation = await toggle('dictation')
  expect(description(dictation)).toContain(de.audioSettings.sttFailed(stamp(CHECKED)))
  expect(description(dictation)).toContain(de.audioSettings.uploadChanged)
  expect(description(await toggle('read_aloud'))).toContain(de.audioSettings.invalidModel)
})

test('without an owner binding nothing can turn on, but a switch that is on can still turn off', async () => {
  setup({ initial: checked({ owner_bound: false, voice_mode: { enabled: true, ready: true } }) })
  const voice = await toggle('voice_mode')
  const dictation = await toggle('dictation')
  expect(isDisabled(dictation)).toBe(true)
  expect(description(dictation)).toContain(de.audioSettings.errorUnbound)
  expect(isDisabled(voice)).toBe(false)
  expect(description(voice)).not.toContain(de.audioSettings.errorUnbound)
})

test('a check from another speech server asks for a new check', async () => {
  setup({ initial: off({ tts: probe(TTS, { status: 'server_changed', probed_model: TTS, checked_at: CHECKED }) }) })
  expect(description(await toggle('read_aloud'))).toContain(de.audioSettings.serverChanged)
})

test.each(['de', 'en'] as const)('an own speech server’s checks name passed and failed languages (%s)', async locale => {
  const texts = { de, en }[locale]
  const { checkedLanguages } = texts.audio
  const { languages } = texts.voiceSelection
  setup({ locale, initial: checked({
    stt: probe(STT, { status: 'passed', probed_model: STT, checked_at: CHECKED, locales: ['en'] }),
    tts: probe(TTS, { status: 'failed', probed_model: TTS, checked_at: CHECKED, code: 'audio_timeout', locales: [] }),
  }) })
  expect(description(await toggle('dictation', texts))).toContain(`${checkedLanguages.passed(languages.en)} ${checkedLanguages.sttFailed(languages.de)}`)
  expect(description(await toggle('read_aloud', texts))).toContain(checkedLanguages.ttsFailed(`${languages.de}, ${languages.en}`))
})

test('the languages of an outdated check are not shown', async () => {
  setup({ initial: checked({ stt: probe(STT, { status: 'server_changed', probed_model: STT, checked_at: CHECKED, locales: ['en'] }) }) })
  expect(description(await toggle('dictation'))).not.toContain(de.audio.checkedLanguages.passed(de.voiceSelection.languages.en))
})

test.each(['de', 'en'] as const)('without a live speech server voice mode says why and cannot turn on, but can still turn off (%s)', async locale => {
  const texts = { de, en }[locale]
  setup({ locale, initial: checked({ voice_mode_supported: false, voice_mode: { enabled: false, ready: false } }) })
  const voice = await toggle('voice_mode', texts)
  expect(isDisabled(voice)).toBe(true)
  expect(description(voice)).toContain(texts.audioSettings.voiceModeUnsupported)
  expect(description(voice)).not.toContain('AUDIO_REALTIME')
  expect(description(voice)).not.toContain(texts.audioSettings.blocked)
  expect(isDisabled(await toggle('dictation', texts))).toBe(false)
})

const LIVE = 'voxtral-realtime-test'
test.each(['de', 'en'] as const)('voice mode on own servers names what its checks are missing (%s)', async locale => {
  const texts = { de, en }[locale]
  const { languages } = texts.voiceSelection
  const t = texts.audioSettings
  const live = (over: Partial<LiveProbeOut>): LiveProbeOut => ({ ...probe(LIVE, { probed_model: LIVE, checked_at: CHECKED }), playable_locales: ['de', 'en'], ...over })
  const speech = probe(TTS, { status: 'passed', probed_model: TTS, checked_at: CHECKED, locales: ['en'] })
  const shown = async (state: Partial<AudioSettingsOut>) => {
    cleanup()
    setup({ locale, initial: checked({ voice_mode: { enabled: false, ready: false }, tts: speech, ...state }) })
    const voice = await toggle('voice_mode', texts)
    return { text: description(voice), disabled: isDisabled(voice) }
  }

  const notRun = await shown({ live: probe(LIVE) })
  expect(notRun.disabled).toBe(true)
  expect(notRun.text).toContain(t.liveNotRun)

  const failed = await shown({ live: live({ status: 'failed', code: 'transcript_mismatch', locales: [] }) })
  expect(failed.disabled).toBe(true)
  expect(failed.text).toContain(texts.audio.checkedLanguages.sttFailed(`${languages.de}, ${languages.en}`))

  const apart = await shown({ live: live({ status: 'passed', locales: ['de'] }) })
  expect(apart.disabled).toBe(true)
  expect(apart.text).toContain(t.liveNoCommonLanguage)

  const unplayable = await shown({ live: live({ status: 'passed', locales: ['en'], playable_locales: [] }) })
  expect(unplayable.disabled).toBe(true)
  expect(unplayable.text).toContain(texts.audio.checkedLanguages.notPlayable(languages.en))
  expect(unplayable.text).not.toContain(t.liveNoCommonLanguage)

  const ready = await shown({ voice_mode: { enabled: false, ready: true }, live: live({ status: 'passed', locales: ['en'] }) })
  expect(ready.disabled).toBe(false)
  expect(ready.text).toContain(`${texts.audio.checkedLanguages.passed(languages.en)} ${texts.audio.checkedLanguages.sttFailed(languages.de)}`)
  expect(ready.text).not.toContain(t.liveNoCommonLanguage)
})

test.each([
  ['the owner check', () => refused(403, 'audio_settings_owner_required'), de.audioSettings.errorOwner],
  ['the caller gate', () => Response.json({ detail: 'agent_access_disabled' }, { status: 403 }), de.audioSettings.errorOwner],
  ['an unconfirmed sign-in', () => Response.json({ detail: 'caller_identity_unavailable' }, { status: 503 }), de.errors.caller_identity_unavailable],
  ['a missing binding', () => refused(409, 'audio_settings_owner_unbound'), de.audioSettings.errorUnbound],
  ['a speech server without voice mode', () => refused(409, 'audio_voice_mode_unsupported'), de.audioSettings.voiceModeUnsupported],
  ['the storage', () => refused(503, 'audio_settings_unavailable'), de.audioSettings.errorUnavailable],
])('a turn-on refused by %s says why and stays off', async (_: string, answer: () => Response, text: string) => {
  setup({ respond: request => request.path.endsWith('/enable') ? answer() : undefined })
  const voice = await toggle('voice_mode')
  fireEvent.click(voice)
  expect(await screen.findByText(text)).toBeTruthy()
  expect(isOn(voice)).toBe(false)
  expect(isDisabled(voice)).toBe(false)
})

test('a stale page gets a conflict with „Neu laden“, which shows the current state', async () => {
  const { setState } = setup()
  const voice = await toggle('voice_mode')
  setState(off({ revision: 3, voice_mode: { enabled: false, ready: true } }))
  fireEvent.click(voice)
  const notice = (await screen.findByText(de.audioSettings.errorConflict)).closest('.le-notice') as HTMLElement
  expect(isOn(voice)).toBe(false)
  fireEvent.click(within(notice).getByRole('button', { name: de.settingsUi.reload }))
  await waitFor(() => expect(screen.queryByText(de.audioSettings.errorConflict)).toBeNull())
  fireEvent.click(await toggle('voice_mode'))
  await waitFor(() => expect(posts().at(-1)?.body).toEqual({ feature: 'voice_mode', expected_revision: 3 }))
})

test('a check that went stale under the page is refused and the page reloads where the checks stand', async () => {
  const { setState } = setup({ initial: checked() })
  const dictation = await toggle('dictation')
  // Meanwhile the model changed on the server; the page still shows the passed check.
  setState(checked({ dictation: { enabled: false, ready: false }, stt: probe('voxtral-mini-transcribe-4', { status: 'model_changed', probed_model: STT, checked_at: CHECKED }) }))
  const reads = requests.filter(request => request.method === 'GET').length
  fireEvent.click(dictation)
  expect(await screen.findByText(de.audioSettings.errorCheckRequired)).toBeTruthy()
  await waitFor(() => expect(requests.filter(request => request.method === 'GET').length).toBeGreaterThan(reads))
  expect(description(await toggle('dictation'))).toContain(de.audioSettings.modelChanged)
  expect(isOn(await toggle('dictation'))).toBe(false)
})

test('while the state cannot load, „Audio ausschalten“ still turns every switch off', async () => {
  setup({ respond: request => request.method === 'GET' ? refused(503, 'audio_settings_unavailable') : undefined })
  expect(await screen.findByText(de.audioSettings.errorUnavailable)).toBeTruthy()
  expect(screen.queryByRole('switch')).toBeNull()
  fireEvent.click(screen.getByRole('button', { name: de.audioSettings.turnOffAll }))
  expect(await screen.findByText(de.audioSettings.turnedOffAll)).toBeTruthy()
  expect(posts()).toEqual(['voice_mode', 'dictation', 'read_aloud'].map(feature => ({ method: 'POST', path: '/api/v1/settings/audio/disable', body: { feature } })))
})

test('the section reads in English', async () => {
  setup({ locale: 'en', initial: checked() })
  expect(await screen.findByRole('heading', { name: en.audioSettings.title })).toBeTruthy()
  expect(description(await toggle('dictation', en))).toContain(en.audioSettings.sttPassed(stamp(CHECKED, 'en')))
  expect(await toggle('read_aloud', en)).toBeTruthy()
  expect(screen.getByRole('link', { name: en.audioSettings.openDeviceTest })).toBeTruthy()
})
