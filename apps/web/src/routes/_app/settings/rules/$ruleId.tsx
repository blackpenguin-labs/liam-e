// i18n-exempt: route path.
import { createFileRoute } from '@tanstack/react-router'

// `RuleSettings` in the parent route renders the editor of this saved rule.
export const Route = createFileRoute('/_app/settings/rules/$ruleId')({})
