// i18n-exempt: route path.
import { createFileRoute } from '@tanstack/react-router'
import { RuleSettings, validateRuleSearch } from '../../../../settings/MailFiling'

// The list and both editor paths share one component, so a draft survives a step between them.
export const Route = createFileRoute('/_app/settings/rules')({
  validateSearch: validateRuleSearch,
  component: RuleSettings,
})
