// i18n-exempt: route path.
import { createFileRoute } from '@tanstack/react-router'
import { ChatSettings } from '../../../../settings/ChatAccountSettings'

export const Route = createFileRoute('/_app/settings/chat/')({ component: ChatSettings })
