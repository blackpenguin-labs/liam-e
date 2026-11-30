import { createFileRoute } from '@tanstack/react-router'
import { AccessSettings } from '../../../../settings/AgentAccess'

export const Route = createFileRoute('/_app/settings/access/')({ component: AccessSettings })
