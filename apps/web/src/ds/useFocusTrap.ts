import { useEffect, useRef } from 'react'

interface Trap {
  node: () => HTMLElement | null
  keydown: (event: KeyboardEvent) => void
  /** Where the focus was when the dialog opened, and where it returns when the dialog closes. */
  previous: HTMLElement | null
}

/**
 * The open dialogs in the order they opened; the last one is on top. Dialogs stack, for example a
 * question over an editor, and the keyboard belongs to the one on top alone: an Escape meant for
 * the question must not close the editor underneath and discard what was entered there. So the
 * document has one listener, and it asks only the last trap.
 */
const traps: Trap[] = []
const toTopmost = (event: KeyboardEvent) => { traps[traps.length - 1]?.keydown(event) }

/**
 * Whether an open dialog covers `element`, so that a key pressed now is not meant for it. Own
 * `document` key listeners outside a dialog ask this before they act.
 */
export function coveredByDialog(element: Element | null): boolean {
  const top = traps[traps.length - 1]?.node()
  return !!top && !top.contains(element)
}

export function useFocusTrap(open: boolean, onClose: () => void) {
  const ref = useRef<HTMLDivElement>(null)
  const closeRef = useRef(onClose)
  closeRef.current = onClose
  useEffect(() => {
    if (!open) return
    const focusable = () => Array.from(ref.current?.querySelectorAll<HTMLElement>('a[href], button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])') ?? [])
    const keydown = (event: KeyboardEvent) => {
      // An Escape that something inside already handled (an open menu) closes only that.
      if (event.key === 'Escape') { if (!event.defaultPrevented) { event.preventDefault(); closeRef.current() } return }
      if (event.key !== 'Tab') return
      const nodes = focusable()
      if (!nodes.length) { event.preventDefault(); ref.current?.focus(); return }
      const index = nodes.indexOf(document.activeElement as HTMLElement)
      if (event.shiftKey && index <= 0) { event.preventDefault(); nodes[nodes.length - 1]?.focus() }
      else if (!event.shiftKey && (index === nodes.length - 1 || index === -1)) { event.preventDefault(); nodes[0]?.focus() }
    }
    const trap: Trap = { node: () => ref.current, keydown, previous: document.activeElement as HTMLElement | null }
    ;(focusable()[0] ?? ref.current)?.focus()
    traps.push(trap)
    if (traps.length === 1) document.addEventListener('keydown', toTopmost)
    return () => {
      const index = traps.indexOf(trap)
      traps.splice(index, 1)
      if (!traps.length) document.removeEventListener('keydown', toTopmost)
      const above = traps[index]
      // A dialog that closes beneath another leaves the focus where it is. The one above started
      // from an element that is gone now, so it returns the focus to where this one started.
      if (!above) trap.previous?.focus()
      else if (!above.previous?.isConnected) above.previous = trap.previous
    }
  }, [open])
  return ref
}
