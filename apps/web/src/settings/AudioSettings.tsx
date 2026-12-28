// i18n-exempt: API error codes, feature keys, query keys and CSS classes.
import { replaceEqualDeep, useQuery, useQueryClient, type QueryClient } from '@tanstack/react-query'
import { useRef, useState } from 'react'
import type { ProbeOut, UploadLimitOut } from '../api/generated/types.gen'
import { apiErrorMessage, errorCode } from '../api/unwrap'
import { Button, Notice, Switch, Tooltip } from '../ds'
import { formatStamp } from '../i18n/format'
import { useI18n } from '../i18n/I18n'
import { useHydrated } from '../shell/useHydrated'
import { languagesLine, unplayableLine } from '../audio/checked-languages'
import { providerText } from '../audio/provider-text'
import { useAudioCapabilities } from '../chat/audio-capabilities'
import {
  AUDIO_FEATURES,
  AudioSettingsError,
  audioSettingsQuery,
  disableAudioFeature,
  enableAudioFeature,
  type AudioFeature,
  type AudioSettingsOut,
  type AudioSwitchDisabled,
} from './audioSettingsApi'
import './settings.css'

type Texts = ReturnType<typeof useI18n>['texts']
type Locale = ReturnType<typeof useI18n>['locale']
type Outcome = { tone: 'success' | 'danger'; text: string; reload?: boolean }

/** Revision of the last confirmed turn-off per switch; outlives a remount of the page, like the cache. */
const disabledAt = new WeakMap<QueryClient, Map<AudioFeature, number>>()

function latestDisabled(client: QueryClient): number {
  const acknowledged = disabledAt.get(client)
  return acknowledged ? Math.max(-1, ...acknowledged.values()) : -1
}

/**
 * Combine an incoming snapshot with the cached state and confirmed turn-offs. An older snapshot
 * never discards a newer cached revision, and a snapshot older than a confirmed turn-off never
 * turns that switch back on.
 */
function mergeAudioSettings(
  client: QueryClient,
  cached: AudioSettingsOut | undefined,
  next: AudioSettingsOut,
): AudioSettingsOut {
  if (cached && cached.revision > next.revision) return cached
  const acknowledged = disabledAt.get(client)
  if (!acknowledged) return next
  let result = next
  for (const feature of AUDIO_FEATURES) {
    if (result[feature].enabled && (acknowledged.get(feature) ?? -1) > next.revision) {
      result = { ...result, [feature]: { ...result[feature], enabled: false } }
    }
  }
  return result
}

const COPY = { voice_mode: 'voiceMode', dictation: 'dictation', read_aloud: 'readAloud' } as const

function stamp(value: string | null | undefined, locale: Locale): string {
  const date = value ? new Date(value) : undefined
  return date && !Number.isNaN(date.getTime()) ? formatStamp(date, new Date(), undefined, locale) : ''
}

type Check = 'stt' | 'tts' | 'live'

function probeLine(kind: Check, probe: ProbeOut, texts: Texts, locale: Locale): string {
  const t = texts.audioSettings
  const when = stamp(probe.checked_at, locale)
  switch (probe.status) {
    case 'passed': return t[`${kind}Passed`](when)
    case 'failed': return t[`${kind}Failed`](when)
    case 'model_changed': return t.modelChanged
    case 'server_changed': return t.serverChanged
    case 'invalid_model_configuration': return t.invalidModel
    case 'not_run': return t[`${kind}NotRun`]
  }
}

/** The result and, for an own speech server's current check, the languages that passed and failed. */
function probeLines(kind: Check, probe: ProbeOut, texts: Texts, locale: Locale): string[] {
  const current = probe.status === 'passed' || probe.status === 'failed'
  const languages = current ? languagesLine(kind === 'tts' ? 'tts' : 'stt', probe.locales, texts) : ''
  return [probeLine(kind, probe, texts, locale), ...(languages ? [languages] : [])]
}

function uploadLine(upload: UploadLimitOut, texts: Texts, locale: Locale): string {
  const t = texts.audioSettings
  switch (upload.status) {
    case 'passed': return t.uploadPassed(stamp(upload.checked_at, locale))
    case 'limits_changed': return t.uploadChanged
    case 'not_run': return t.uploadNotRun
  }
}

/** What a switch needs before it can turn on: Mistral's voice mode needs no stored check, so `live` is empty. */
function checkLines(feature: AudioFeature, state: AudioSettingsOut, texts: Texts, locale: Locale): string[] {
  if (feature === 'dictation') return [...probeLines('stt', state.stt, texts, locale), uploadLine(state.upload_limit, texts, locale)]
  if (feature === 'read_aloud') return probeLines('tts', state.tts, texts, locale)
  if (!state.live) return []
  const { live, tts } = state
  // Both checks passed, but for different languages: voice mode needs one language that passed both.
  const apart = !state.voice_mode.ready && live.status === 'passed' && tts.status === 'passed'
    && !live.locales?.some(checked => tts.locales?.includes(checked))
  // The speech check passed, but live playback could not decode the sample.
  const current = live.status === 'passed' || live.status === 'failed'
  const unplayable = current && tts.status === 'passed' ? unplayableLine(tts.locales, live.playable_locales ?? [], texts) : ''
  return [...new Set([
    ...(apart ? [texts.audioSettings.liveNoCommonLanguage] : []),
    ...(unplayable ? [unplayable] : []),
    ...probeLines('live', state.live, texts, locale), ...probeLines('tts', state.tts, texts, locale),
  ])]
}

/** The caller gate's and the turn-on's refusal while Mistral can't confirm the sign-in (#200). */
function identityUnconfirmed(cause: unknown): boolean {
  const body: unknown = cause instanceof AudioSettingsError ? cause.cause : undefined
  return typeof body === 'object' && body !== null && (body as { detail?: unknown }).detail === 'caller_identity_unavailable'
}

function mapError(cause: unknown, texts: Texts): Outcome {
  const t = texts.audioSettings
  const status = cause instanceof AudioSettingsError ? cause.status : undefined
  const code = errorCode(cause)
  if (code === 'audio_settings_owner_unbound') return { tone: 'danger', text: t.errorUnbound }
  if (code === 'audio_settings_conflict') return { tone: 'danger', text: t.errorConflict, reload: true }
  if (code === 'audio_check_required') return { tone: 'danger', text: t.errorCheckRequired }
  if (code === 'audio_voice_mode_unsupported') return { tone: 'danger', text: t.voiceModeUnsupported }
  if (identityUnconfirmed(cause)) return { tone: 'danger', text: texts.errors.caller_identity_unavailable }
  if (code === 'audio_settings_unavailable' || status === 503) return { tone: 'danger', text: t.errorUnavailable }
  if (status === 409) return { tone: 'danger', text: t.errorConflict, reload: true }
  if (status === 403 || status === 401 || code === 'audio_settings_owner_required') return { tone: 'danger', text: t.errorOwner }
  return { tone: 'danger', text: apiErrorMessage(cause, texts, t.errorUnavailable) }
}

/**
 * „Audio“ (#228): the owner's switches for voice mode, dictation and read-aloud. They apply at once
 * without the shared save bar and read „an“ only once the API confirms. Turning off is always
 * offered, even while the state cannot load; turning on sends the revision the page shows and, for
 * dictation, read-aloud and voice mode on own servers, needs the device check's stored results for
 * the configured model.
 */
export function AudioSettings() {
  const provider = useAudioCapabilities()?.provider
  const { texts, locale } = useI18n()
  const t = texts.audioSettings
  const client = useQueryClient()
  const query = useQuery({
    ...audioSettingsQuery(),
    // Every read merges against the cached revision and confirmed turn-offs, so a stale read
    // cannot overwrite a newer state and `settle` does not have to cancel an in-flight read.
    structuralSharing: (prev, next) =>
      next === undefined
        ? next
        : replaceEqualDeep(prev, mergeAudioSettings(client, prev as AudioSettingsOut | undefined, next as AudioSettingsOut)),
  })
  // The server never has this query; render its loading state until hydration is done (#223).
  const hydrated = useHydrated()
  const [busy, setBusy] = useState<AudioFeature | 'all' | null>(null)
  const [outcome, setOutcome] = useState<Outcome>()
  const lock = useRef(false)

  const settle = (next: AudioSettingsOut) => {
    const { queryKey } = audioSettingsQuery()
    client.setQueryData<AudioSettingsOut>(queryKey, cached => mergeAudioSettings(client, cached, next))
  }

  const run = async (target: AudioFeature | 'all', action: () => Promise<string>) => {
    if (lock.current) return
    lock.current = true; setBusy(target); setOutcome(undefined)
    try {
      setOutcome({ tone: 'success', text: await action() })
    } catch (cause) {
      setOutcome(mapError(cause, texts))
      // The checks changed under the page: show where they stand now.
      if (errorCode(cause) === 'audio_check_required') void query.refetch()
    } finally {
      lock.current = false; setBusy(null)
      // The composer reads what is available from the capabilities, not from this page.
      void client.invalidateQueries({ queryKey: ['audio', 'capabilities'] })
    }
  }

  const label = (feature: AudioFeature) => t[COPY[feature]].label
  // A confirmed turn-off shows as off at once, so a follow-up read that fails cannot leave the stale "on".
  const markOff = async (feature: AudioFeature, done: AudioSwitchDisabled): Promise<boolean> => {
    const { queryKey } = audioSettingsQuery()
    const revision = done.revision ?? 0
    const cached = client.getQueryData<AudioSettingsOut>(queryKey)
    const stale = (cached !== undefined && cached.revision > revision) || latestDisabled(client) > revision
    // Remember the confirmed turn-off apart from the snapshot revision, so a later, older enable response cannot undo it.
    const acknowledged = disabledAt.get(client) ?? new Map<AudioFeature, number>()
    acknowledged.set(feature, Math.max(acknowledged.get(feature) ?? -1, revision))
    disabledAt.set(client, acknowledged)
    // Cancel without reverting so a pending read's older snapshot cannot undo a newer confirmed enable.
    if (!stale) await client.cancelQueries({ queryKey, exact: true }, { revert: false })
    // A newer cached state (a later enable or a change to another switch) wins over this older
    // acknowledgement. Otherwise only the confirmed switch flips and the revision is never stamped,
    // because the snapshot may miss changes between; the refetch that follows supplies it.
    client.setQueryData<AudioSettingsOut>(queryKey, current => {
      if (!current || current.revision > revision) return current
      return { ...current, [feature]: { ...current[feature], enabled: false } }
    })
    return !stale
  }
  const disable = (feature: AudioFeature) => run(feature, async () => {
    let cancelRefetch = true
    try { cancelRefetch = await markOff(feature, await disableAudioFeature(feature)) }
    finally { await query.refetch({ cancelRefetch }) }
    return t.turnedOff(label(feature))
  })
  const disableAll = () => run('all', async () => {
    let ran = false
    let fresh = false
    try {
      for (const feature of AUDIO_FEATURES) {
        const current = await markOff(feature, await disableAudioFeature(feature))
        ran = true
        fresh = fresh || current
      }
    } finally { await query.refetch({ cancelRefetch: !ran || fresh }) }
    return t.turnedOffAll
  })
  const enable = (feature: AudioFeature, revision: number) => run(feature, async () => {
    settle(await enableAudioFeature(feature, revision))
    return t.turnedOn(label(feature))
  })

  const outcomeNotice = outcome && <Notice tone={outcome.tone} action={outcome.reload ? { label: texts.settingsUi.reload, onClick: () => { setOutcome(undefined); void query.refetch() } } : undefined}>{outcome.text}</Notice>
  const header = <>
    <h2 id="le-audio-title" className="heading">{t.title}</h2>
    <p className="le-access-description">{providerText(t.description, t.descriptionFor, provider)}</p>
  </>

  if (!hydrated || !query.data) {
    return <section className="le-access" aria-labelledby="le-audio-title">
      {header}
      {!hydrated || query.isPending
        ? <><p role="status">{t.loading}</p><div className="le-access-placeholder" aria-hidden="true" /></>
        : <>
            <Notice tone="danger" action={{ label: texts.chat.retry, onClick: () => { void query.refetch() } }}>{identityUnconfirmed(query.error) ? texts.errors.caller_identity_unavailable : t.errorUnavailable}</Notice>
            <div className="le-access-actions">
              <Tooltip content={t.turnOffAllTip}><Button variant="secondary" disabled={busy !== null} onClick={() => { void disableAll() }}>{t.turnOffAll}</Button></Tooltip>
            </div>
            {outcomeNotice}
          </>}
    </section>
  }

  const state = query.data
  return <section className="le-access" aria-labelledby="le-audio-title">
    {header}
    <div className="le-audio-switches">
      {AUDIO_FEATURES.map(feature => {
        const current = state[feature]
        const unbound = !current.enabled && !state.owner_bound
        // An own speech server offers voice mode only with a streaming recognizer beside it.
        const unsupported = feature === 'voice_mode' && !state.voice_mode_supported
        const lines = [
          ...(unsupported ? [t.voiceModeUnsupported] : []),
          ...(unbound && !unsupported ? [t.errorUnbound] : []),
          ...(current.enabled && !current.ready && !unsupported ? [t.blocked] : []),
          ...checkLines(feature, state, texts, locale),
        ]
        return <Switch key={feature} className="le-access-card" checked={current.enabled} label={label(feature)}
          description={t[COPY[feature]].description}
          hint={lines.length ? lines.map(line => <span key={line} className="le-audio-line">{line}</span>) : undefined}
          disabled={busy !== null || (!current.enabled && (unbound || !current.ready))} busy={busy === feature}
          onChange={next => { if (next) void enable(feature, state.revision); else void disable(feature) }} />
      })}
    </div>
    {outcomeNotice}
    <div className="le-audio-device">
      <h3 className="le-audio-device-title">{t.deviceTest}</h3>
      <p className="le-access-description">{t.deviceTestIntro}</p>
      {/* The device check is a page of its own outside the app shell, so it loads as a document. */}
      <a className="le-btn le-btn--secondary" href="/audio-device-test">{t.openDeviceTest}</a>
    </div>
  </section>
}
