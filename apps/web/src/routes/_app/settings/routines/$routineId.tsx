// i18n-exempt: route path.
import { createFileRoute } from '@tanstack/react-router'
import { RoutineEditor } from '../../../../settings/Routines'
export const Route = createFileRoute('/_app/settings/routines/$routineId')({ component: Screen })
function Screen() { const { routineId } = Route.useParams(); return <RoutineEditor key={routineId} id={routineId} /> }
