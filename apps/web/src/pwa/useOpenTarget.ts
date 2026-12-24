// i18n-exempt: browser API names.
import { useRouter } from '@tanstack/react-router'
import { useEffect } from 'react'
import { openTargetOf } from './target'

/**
 * Follows a notification click in the window that is already open. The service worker only brings
 * this window to the front and names the target (`service-worker.ts`); going there through the
 * router keeps the document, so an unsent chat message survives and a page with unsaved changes
 * still asks before it is left, as with any link inside the app.
 */
export function useOpenTarget(): void {
  const router = useRouter({ warn: false })
  useEffect(() => {
    const container = typeof navigator !== 'undefined' ? navigator.serviceWorker : undefined
    if (!container || !router) return
    const onMessage = (event: MessageEvent) => {
      // The worker checked the target; the page checks it again, because it is what acts on it.
      const target = openTargetOf(event.data, window.location.origin)
      if (target !== undefined) void router.navigate({ href: target })
    }
    container.addEventListener('message', onMessage)
    return () => container.removeEventListener('message', onMessage)
  }, [router])
}
