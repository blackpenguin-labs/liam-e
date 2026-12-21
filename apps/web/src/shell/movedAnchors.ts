// i18n-exempt: route paths and anchor ids.
import { useLocation, useNavigate } from '@tanstack/react-router'
import { useEffect } from 'react'

type MovedTarget = '/settings/calendar' | '/settings/models' | '/settings/audio'

const VOICE_ANCHORS = ['le-voice-model-title', 'le-voice-model-choice', 'le-voices-title', 'le-pace-title', 'le-pace-choice']

// Sections that moved to another page keep their old anchors (#215, #218): a bookmark such as
// /accounts#calendar-sources opens the section's new page at the same anchor. Whole pages that
// moved redirect in their route instead (/settings/mcp, /settings/rules?source_mail=).
const MOVED = new Map<string, { to: MovedTarget; anchors: readonly string[] }>([
  ['/accounts', { to: '/settings/calendar', anchors: ['calendar-sources', 'calendar-sources-title'] }],
  ['/settings/chat', { to: '/settings/models', anchors: ['le-chat-model-title'] }],
  ['/settings/language', { to: '/settings/audio', anchors: VOICE_ANCHORS }],
  ['/settings/models', { to: '/settings/audio', anchors: VOICE_ANCHORS }],
])

/** The new page for an old anchor, or `undefined` when the anchor still lives on this page. */
export function movedAnchor(pathname: string, hash: string): { to: MovedTarget; hash: string } | undefined {
  const moved = MOVED.get(pathname.replace(/\/+$/u, '').toLowerCase())
  return hash && moved?.anchors.includes(hash) ? { to: moved.to, hash } : undefined
}

/** Forwards an old anchor in place, so „Zurück“ does not return to it. A fragment never reaches
 * the server, so the browser forwards it once the page has loaded. */
export function useMovedAnchors() {
  const navigate = useNavigate()
  const pathname = useLocation({ select: location => location.pathname })
  const hash = useLocation({ select: location => location.hash })
  useEffect(() => {
    const target = movedAnchor(pathname, hash)
    if (target) void navigate({ to: target.to, hash: target.hash, replace: true })
  }, [navigate, pathname, hash])
}
