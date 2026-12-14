// i18n-exempt: route path and fixed OAuth result values.
import { createFileRoute } from '@tanstack/react-router'
import { CalendarSettings } from '../../../../settings/CalendarSettings'

export const Route = createFileRoute('/_app/settings/calendar/')({
  validateSearch: (search: Record<string, unknown>): { google?: 'connected' | 'wrong_account' | 'failed' } => ({
    google: search.google === 'connected' || search.google === 'wrong_account' || search.google === 'failed'
      ? search.google : undefined,
  }),
  component: SettingsRoute,
})

function SettingsRoute() {
  return <CalendarSettings outcome={Route.useSearch().google} />
}
