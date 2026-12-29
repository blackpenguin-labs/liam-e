// i18n-exempt: API query keys and error codes.
import { queryOptions, type QueryClient } from '@tanstack/react-query'
import { audioSettingsDisable, audioSettingsEnable, audioSettingsGet } from '../api/generated/sdk.gen'
import type { AudioSettingsOut, AudioSwitchDisabled, AudioSwitchEnable } from '../api/generated/types.gen'
import { ApiError } from '../api/unwrap'

export type { AudioSettingsOut, AudioSwitchDisabled }
export type AudioFeature = AudioSwitchEnable['feature']
export const AUDIO_FEATURES: readonly AudioFeature[] = ['voice_mode', 'dictation', 'read_aloud']
export const AUDIO_SETTINGS_READ_TIMEOUT_MS = 15_000
const AUDIO_SETTINGS_KEY = ['audio-settings'] as const

/** Revision of the last confirmed turn-off per switch; outlives a remount of the page, like the cache. */
const disabledAt = new WeakMap<QueryClient, Map<AudioFeature, number>>()

export function latestDisabledAudioRevision(client: QueryClient): number {
  const acknowledged = disabledAt.get(client)
  return acknowledged ? Math.max(-1, ...acknowledged.values()) : -1
}

export function recordDisabledAudioRevision(client: QueryClient, feature: AudioFeature, revision: number): void {
  const acknowledged = disabledAt.get(client) ?? new Map<AudioFeature, number>()
  acknowledged.set(feature, Math.max(acknowledged.get(feature) ?? -1, revision))
  disabledAt.set(client, acknowledged)
}

/**
 * Combine an incoming snapshot with the cached state and confirmed turn-offs. An older snapshot
 * never discards a newer cached revision, and a snapshot older than a confirmed turn-off never
 * turns that switch back on.
 */
export function mergeAudioSettings(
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

export class AudioSettingsError extends ApiError {
  readonly status?: number

  constructor(status: number | undefined, cause: unknown) {
    super(cause)
    this.status = status
  }
}

async function callSettings<T>(
  promise: Promise<{ data?: T; error?: unknown; response?: Response }>,
): Promise<T> {
  const result = await promise
  if (result.response?.ok && result.data !== undefined) return result.data
  throw new AudioSettingsError(result.response?.status, result.error)
}

function readAudioSettings(signal: AbortSignal, timeoutMs: number): Promise<AudioSettingsOut> {
  const controller = new AbortController()
  let timer: ReturnType<typeof setTimeout> | undefined
  let onAbort: (() => void) | undefined

  const cleanup = () => {
    if (timer !== undefined) {
      clearTimeout(timer)
      timer = undefined
    }
    if (onAbort) {
      signal.removeEventListener('abort', onAbort)
      onAbort = undefined
    }
  }

  return new Promise<AudioSettingsOut>((resolve, reject) => {
    const fail = (cause: unknown) => {
      cleanup()
      reject(cause)
    }

    onAbort = () => {
      controller.abort(signal.reason)
      fail(signal.reason ?? new DOMException('Aborted', 'AbortError'))
    }

    if (signal.aborted) {
      onAbort()
      return
    }
    signal.addEventListener('abort', onAbort, { once: true })

    timer = setTimeout(() => {
      const timeoutError = new AudioSettingsError(undefined, { detail: { code: 'audio_settings_unavailable' } })
      controller.abort(timeoutError)
      fail(timeoutError)
    }, timeoutMs)

    try {
      void callSettings(audioSettingsGet({ signal: controller.signal })).then(
        data => {
          cleanup()
          resolve(data)
        },
        cause => {
          fail(cause)
        },
      )
    } catch (cause) {
      fail(cause)
    }
  })
}

// Refetch on focus: the owner usually comes back from the device check in another tab.
// Pass a combined abort/deadline signal so leaving the page aborts a stalled read, a read that
// never settles still times out into the retry/turn-off state, and TanStack Query updates its
// revert snapshot on `setQueryData`, so unmount cancellation does not roll back a confirmed write.
export const audioSettingsQuery = (timeoutMs: number = AUDIO_SETTINGS_READ_TIMEOUT_MS) => queryOptions({
  queryKey: AUDIO_SETTINGS_KEY,
  refetchOnMount: 'always',
  refetchOnWindowFocus: 'always',
  retry: false,
  queryFn: async ({ client, signal }) => {
    const next = await readAudioSettings(signal, timeoutMs)
    return mergeAudioSettings(client, client.getQueryData<AudioSettingsOut>(AUDIO_SETTINGS_KEY), next)
  },
})

export const disableAudioFeature = (feature: AudioFeature): Promise<AudioSwitchDisabled> =>
  callSettings(audioSettingsDisable({ body: { feature } }))

export const enableAudioFeature = (feature: AudioFeature, expectedRevision: number): Promise<AudioSettingsOut> =>
  callSettings(audioSettingsEnable({ body: { feature, expected_revision: expectedRevision } }))
