// i18n-exempt: route path and fixed OAuth result values.
import { createFileRoute } from '@tanstack/react-router'
import { ChatTaskSettings } from '../../../../settings/ChatTaskSettings'
import { GoogleTasksSettings } from '../../../../settings/GoogleTasksSettings'

export const Route = createFileRoute('/_app/settings/tasks/')({
  validateSearch: (search: Record<string, unknown>): { google?: 'connected' | 'wrong_account' | 'failed' } => ({
    google: search.google === 'connected' || search.google === 'wrong_account' || search.google === 'failed'
      ? search.google : undefined,
  }),
  component: SettingsRoute,
})

function SettingsRoute() {
  return <><ChatTaskSettings /><GoogleTasksSettings outcome={Route.useSearch().google} /></>
}
