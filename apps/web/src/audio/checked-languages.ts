import type { Catalogue } from '../i18n/catalogue'
import { intlLocale, type Locale } from '../i18n/locales'

const LOCALES = Object.keys(intlLocale) as Locale[]
type Checked = readonly Locale[] | null | undefined

/** The languages a check did not pass for; none for a check that was not run per language (Mistral). */
export function failedLanguages(locales: Checked): Locale[] {
  return locales ? LOCALES.filter(locale => !locales.includes(locale)) : []
}

/** Names the spoken languages that live playback could not decode; empty when voice mode can play them all. */
export function unplayableLine(spoken: Checked, playable: readonly Locale[], texts: Catalogue): string {
  const missing = (spoken ?? []).filter(locale => !playable.includes(locale))
  return missing.length ? texts.audio.checkedLanguages.notPlayable(missing.map(locale => texts.voiceSelection.languages[locale]).join(', ')) : ''
}

/** Names a check's passed and failed languages; empty for a check that was not run per language. */
export function languagesLine(kind: 'stt' | 'tts', locales: Checked, texts: Catalogue): string {
  if (!locales) return ''
  const copy = texts.audio.checkedLanguages
  const names = (list: readonly Locale[]) => list.map(locale => texts.voiceSelection.languages[locale]).join(', ')
  const failed = failedLanguages(locales)
  return [
    locales.length ? copy.passed(names(locales)) : '',
    failed.length ? (kind === 'stt' ? copy.sttFailed : copy.ttsFailed)(names(failed)) : '',
  ].filter(Boolean).join(' ')
}
