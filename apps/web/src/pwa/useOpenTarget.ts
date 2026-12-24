// i18n-exempt: browser API names.
import { useRouter } from '@tanstack/react-router'
import { useCallback, useEffect, useState } from 'react'
import { hasUnsavedInput, watchInput } from '../shell/unsavedInput'
import { OPEN_TARGET_ACK, openTargetOf } from './target'

export interface OpenTarget {
  /** A target the owner has to decide about, because this window may hold unsaved input. */
  waiting: string | undefined
  stay: () => void
  leave: () => void
}

/**
 * Follows a notification click in the window that is already open. The service worker only brings
 * this window to the front and names the target (`service-worker.ts`); the page answers that it
 * took the target over and goes there through the router, which keeps the document.
 *
 * The router still replaces the page, and with it everything entered there that lives in the page:
 * a half-filled form, an edited proposal, a recording. The owner clicked a notification, not a link
 * on that page, so the window never leaves such a page on its own. While it may hold unsaved input
 * (`shell/unsavedInput.ts`), the target waits for the owner's choice (`OpenTargetPrompt.tsx`):
 * staying keeps everything, leaving is their decision and skips a second question from a page's own
 * leave guard. A window that already shows the target stays as it is.
 */
export function useOpenTarget(): OpenTarget {
  const router = useRouter({ warn: false })
  const [waiting, setWaiting] = useState<string>()
  useEffect(() => watchInput(), [])
  useEffect(() => {
    const container = typeof navigator !== 'undefined' ? navigator.serviceWorker : undefined
    if (!container || !router) return
    const onMessage = (event: MessageEvent) => {
      // The worker checked the target; the page checks it again, because it is what acts on it.
      const target = openTargetOf(event.data, window.location.origin)
      if (target === undefined) return
      // From here the target is this window's: the worker opens no second one.
      event.ports?.[0]?.postMessage({ type: OPEN_TARGET_ACK })
      if (target === router.state.location.href) setWaiting(undefined)
      else if (hasUnsavedInput()) setWaiting(target)
      else {
        setWaiting(undefined)
        void router.navigate({ href: target })
      }
    }
    container.addEventListener('message', onMessage)
    return () => container.removeEventListener('message', onMessage)
  }, [router])
  const stay = useCallback(() => setWaiting(undefined), [])
  const leave = useCallback(() => {
    setWaiting(undefined)
    if (waiting !== undefined && router) void router.navigate({ href: waiting, ignoreBlocker: true })
  }, [router, waiting])
  return { waiting, stay, leave }
}
