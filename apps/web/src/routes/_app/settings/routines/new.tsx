// i18n-exempt: route path.
import { createFileRoute } from '@tanstack/react-router'
import { RoutineEditor } from '../../../../settings/Routines'
export const Route = createFileRoute('/_app/settings/routines/new')({ component: RoutineEditor })
