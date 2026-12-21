// i18n-exempt: no user-facing text, only the audio session type names of the W3C Audio Session API.

/** The audio session types this app uses; `navigator.audioSession` knows more (W3C Audio Session API). */
export type AudioSessionType = 'ambient' | 'playback' | 'play-and-record'

type AudioSessionLike = { type: AudioSessionType }

function audioSession(): AudioSessionLike | undefined {
  if (typeof navigator === 'undefined') return undefined
  return (navigator as Navigator & { audioSession?: AudioSessionLike }).audioSession
}

/**
 * Sets the page's audio session type where the W3C Audio Session API exists and does nothing
 * anywhere else. The setter can refuse a type (for example without transient activation); that
 * must not break the audio action itself, so the assignment is guarded.
 */
export function setAudioSessionType(type: AudioSessionType): void {
  try {
    const session = audioSession()
    if (session) session.type = type
  } catch {
    // The API refused the type; the audio action still runs with the session as it is.
  }
}

/**
 * App start: mix with other apps' audio instead of interrupting it. A Home Screen web app
 * otherwise takes the audio session at launch and pauses whatever else is playing; only an
 * explicit audio action may switch to `playback` or `play-and-record` and must switch back to
 * `ambient` when it ends.
 */
export function initAudioSession(): void {
  setAudioSessionType('ambient')
}
