import { expect, test } from 'bun:test'
import { de } from '../i18n/de'
import { en } from '../i18n/en'
import { providerText } from './provider-text'

test('names only the active speech service, generic while unknown', () => {
  for (const texts of [de, en]) {
    const { recording, recordingFor } = texts.audio
    expect(providerText(recording, recordingFor, undefined)).toBe(recording)
    expect(providerText(recording, recordingFor, 'mistral')).toContain('Mistral')
    expect(providerText(recording, recordingFor, 'openai_compatible')).not.toContain('Mistral')
    const intro = texts.audio.deviceTest
    expect(providerText(intro.inferenceIntro, intro.inferenceIntroFor, 'openai_compatible')).not.toContain('Mistral')
    expect(providerText(texts.audioSettings.description, texts.audioSettings.descriptionFor, 'openai_compatible')).not.toContain('Mistral')
  }
})
