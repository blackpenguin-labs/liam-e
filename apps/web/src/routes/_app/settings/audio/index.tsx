import { createFileRoute } from '@tanstack/react-router'
import { AudioSettings } from '../../../../settings/AudioSettings'

export const Route = createFileRoute('/_app/settings/audio/')({ component: AudioSettings })
