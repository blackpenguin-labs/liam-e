import type { AudioCapabilitiesOut } from '../api/generated/types.gen'

export type AudioProvider = AudioCapabilitiesOut['provider']

/** Names the active speech service when known; the generic text covers both while capabilities load. */
export function providerText(generic: string, variants: Record<AudioProvider, string>, provider: AudioProvider | undefined): string {
  return provider ? variants[provider] : generic
}
