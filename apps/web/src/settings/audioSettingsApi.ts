// i18n-exempt: API query keys and error codes.
import { queryOptions } from '@tanstack/react-query'
import { audioSettingsDisable, audioSettingsEnable, audioSettingsGet } from '../api/generated/sdk.gen'
import type { AudioSettingsOut, AudioSwitchDisabled, AudioSwitchEnable } from '../api/generated/types.gen'
import { ApiError } from '../api/unwrap'

export type { AudioSettingsOut, AudioSwitchDisabled }
export type AudioFeature = AudioSwitchEnable['feature']
export const AUDIO_FEATURES: readonly AudioFeature[] = ['voice_mode', 'dictation', 'read_aloud']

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

// Refetch on focus: the owner usually comes back from the device check in another tab.
export const audioSettingsQuery = () => queryOptions({
  queryKey: ['audio-settings'],
  refetchOnMount: 'always',
  refetchOnWindowFocus: 'always',
  queryFn: ({ signal }) => callSettings(audioSettingsGet({ signal })),
})

export const disableAudioFeature = (feature: AudioFeature): Promise<AudioSwitchDisabled> =>
  callSettings(audioSettingsDisable({ body: { feature } }))

export const enableAudioFeature = (feature: AudioFeature, expectedRevision: number): Promise<AudioSettingsOut> =>
  callSettings(audioSettingsEnable({ body: { feature, expected_revision: expectedRevision } }))
