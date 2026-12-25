// i18n-exempt: route path.
import { createFileRoute } from '@tanstack/react-router'
import { Routines } from '../../../../settings/Routines'
export const Route = createFileRoute('/_app/settings/routines/')({ component: Routines })
