// i18n-exempt: browser API names.
import { useRouter } from '@tanstack/react-router'
import { useCallback, useEffect, useState } from 'react'
import { OPEN_TARGET_ACK, openTargetOf } from './target'

export interface OpenTarget {
  /** A target the owner has to decide about, because this window shows another page. */
  waiting: string | undefined
  stay: () => void
  leave: () => void
}

/**
 * Follows a notification click in the window that is already open. The service worker only brings
 * this window to the front and names the target (`service-worker.ts`); the page answers that it
 * took the target over.
 *
 * The rule is one line: a window that shows another page never leaves it on its own. Going to the
 * target through the router keeps the document but replaces the page, and with it whatever lives
 * in the page: a half-filled form, an edited proposal, a dictation, a chosen model. The owner
 * clicked a notification, not a link on that page, and no check can know everything a page holds.
 * So the target always waits for their choice (`OpenTargetPrompt.tsx`): staying keeps everything,
 * leaving is their decision and skips a second question from a page's own leave guard. Only a
 * window that already shows the target has nothing to ask, and it stays as it is.
 */
export function useOpenTarget(): OpenTarget {
  const router = useRouter({ warn: false })
  const [waiting, setWaiting] = useState<string>()
  useEffect(() => {
    const container = typeof navigator !== 'undefined' ? navigator.serviceWorker : undefined
    if (!container || !router) return
    const onMessage = (event: MessageEvent) => {
      // The worker checked the target; the page checks it again, because it is what acts on it.
      const target = openTargetOf(event.data, window.location.origin)
      if (target === undefined) return
      // From here the target is this window's: the worker opens no second one.
      event.ports?.[0]?.postMessage({ type: OPEN_TARGET_ACK })
      setWaiting(target === router.state.location.href ? undefined : target)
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
