// i18n-exempt: route path.
import { createFileRoute } from '@tanstack/react-router'
import { MailSetup } from '../../../../settings/MailSetup'

export const Route = createFileRoute('/_app/settings/setup/')({
  component: MailSetup,
  staticData: { readOnlyStartup: true },
})
