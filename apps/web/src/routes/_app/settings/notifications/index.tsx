// i18n-exempt: route path.
import { createFileRoute } from '@tanstack/react-router'
import { NotificationSettings } from '../../../../settings/NotificationSettings'

export const Route = createFileRoute('/_app/settings/notifications/')({ component: NotificationSettings })
