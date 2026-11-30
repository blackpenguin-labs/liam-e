// i18n-exempt: route path.
import { createFileRoute } from '@tanstack/react-router'
import { ChatModelSettings } from '../../../../settings/ChatModelSettings'
import { LanguageSettings } from '../../../../settings/LanguageSettings'

// „Modelle und Stimme“ (#215): the default chat model, then the voice model, voices and pace.
function ModelSettings() {
  return <>
    <ChatModelSettings />
    <LanguageSettings part="voice" />
  </>
}

export const Route = createFileRoute('/_app/settings/models/')({ component: ModelSettings })
