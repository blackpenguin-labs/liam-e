import { useEffect } from 'react'

const TEXT_FIELD = 'input, textarea, [contenteditable="true"]'
/** Long enough for focus to reach the next field and for the closing keyboard to report its resize. */
const SETTLE_MS = 100

/**
 * On a touch screen the on-screen keyboard scrolls the page to show the focused field. An iOS Home
 * Screen app can keep that offset after the keyboard is gone, above all when the field it belonged
 * to was removed: the view then starts above the screen and a blank strip fills the bottom. The chat
 * page never scrolls on its own, so once no field has focus any offset is such a leftover.
 */
export function useRestorePageAfterKeyboard() {
  useEffect(() => {
    if (!window.matchMedia?.('(pointer: coarse)').matches) return
    const viewport = window.visualViewport
    let timer: ReturnType<typeof setTimeout> | undefined
    const restore = () => {
      if (document.activeElement?.matches(TEXT_FIELD)) return
      // A pinch zoom moves the visual viewport on purpose.
      if (viewport && viewport.scale > 1) return
      if (window.scrollY > 0 || (viewport?.offsetTop ?? 0) > 0) window.scrollTo(0, 0)
    }
    const later = () => { clearTimeout(timer); timer = setTimeout(restore, SETTLE_MS) }
    later()
    document.addEventListener('focusout', later)
    viewport?.addEventListener('resize', later)
    return () => {
      clearTimeout(timer)
      document.removeEventListener('focusout', later)
      viewport?.removeEventListener('resize', later)
    }
  }, [])
}
