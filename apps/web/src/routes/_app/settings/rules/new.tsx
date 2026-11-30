// i18n-exempt: route path.
import { createFileRoute } from '@tanstack/react-router'

// `RuleSettings` in the parent route renders the empty editor, prefilled from `?source_mail=`.
export const Route = createFileRoute('/_app/settings/rules/new')({})
