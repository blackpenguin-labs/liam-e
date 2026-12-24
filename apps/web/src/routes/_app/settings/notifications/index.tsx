// i18n-exempt: route path.
import { createFileRoute } from '@tanstack/react-router'
import { NotificationKinds } from '../../../../settings/NotificationKinds'
import { NotificationSettings } from '../../../../settings/NotificationSettings'

function NotificationsSettings() {
  return <>
    <NotificationSettings />
    <NotificationKinds />
  </>
}

export const Route = createFileRoute('/_app/settings/notifications/')({ component: NotificationsSettings })
