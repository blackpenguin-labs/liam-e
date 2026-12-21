// i18n-exempt: route path.
import { createFileRoute } from '@tanstack/react-router'
import { ChatModelSettings } from '../../../../settings/ChatModelSettings'

// „Modell“: only the default chat model. Everything about speech lives under „Audio“.
export const Route = createFileRoute('/_app/settings/models/')({ component: ChatModelSettings })
