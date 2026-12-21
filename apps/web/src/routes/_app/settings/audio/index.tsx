// i18n-exempt: route path.
import { createFileRoute } from '@tanstack/react-router'
import { AudioSettings } from '../../../../settings/AudioSettings'
import { LanguageSettings } from '../../../../settings/LanguageSettings'

// „Audio“: the speech switches, then the voice model, voices and pace (#215).
function SpeechSettings() {
  return <>
    <AudioSettings />
    <LanguageSettings part="voice" />
  </>
}

export const Route = createFileRoute('/_app/settings/audio/')({ component: SpeechSettings })
