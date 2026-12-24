import { useEffect, useRef } from 'react'

interface Trap {
  node: () => HTMLElement | null
  keydown: (event: KeyboardEvent) => void
  /** Where the focus was when the dialog opened, and where it returns when the dialog closes. */
  previous: HTMLElement | null
  /** A dialog that lies above everything else (`hold`), its focus target and the last element focused in it. */
  hold: boolean
  focus: () => void
  inside: HTMLElement | null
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
 * A dialog on top that holds the focus takes it back from anything beneath that claims it: an
 * editor that focuses itself after a failed save, a control that gets the focus back when its own
 * dialog closes, a dialog that opens late. Otherwise the keyboard would act behind a dialog the
 * pointer cannot get past. The claim is not lost: it becomes the place the focus returns to when
 * the dialog on top closes.
 */
const keepFocus = (event: FocusEvent) => {
  const top = traps[traps.length - 1]
  const node = top?.node()
  const target = event.target
  if (!top?.hold || !node || !(target instanceof HTMLElement)) return
  if (node.contains(target)) { top.inside = target; return }
  top.previous = target
  top.focus()
}

/**
 * Whether an open dialog covers `element`, so that a key pressed now is not meant for it. Own
 * `document` key listeners outside a dialog ask this before they act.
 */
export function coveredByDialog(element: Element | null): boolean {
  const top = traps[traps.length - 1]?.node()
  return !!top && !top.contains(element)
}

/**
 * `hold` is for a dialog that lies above every other overlay and can open at any moment, such as
 * the question after a notification click: it stays the dialog on top, also when another dialog
 * opens after it, and the focus stays in it until it closes. A dialog with a menu must not hold,
 * because a menu is attached to `<body>` and takes the focus there.
 */
export function useFocusTrap(open: boolean, onClose: () => void, hold = false) {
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
    const top = traps[traps.length - 1]
    // Under a dialog that holds, this one opens beneath it and starts from where that one started.
    const beneath = !!top?.hold && !hold
    const trap: Trap = {
      node: () => ref.current, keydown, hold, inside: null,
      previous: beneath ? top.previous : document.activeElement as HTMLElement | null,
      focus: () => { ((trap.inside?.isConnected ? trap.inside : focusable()[0]) ?? ref.current)?.focus() },
    }
    traps.splice(beneath ? traps.length - 1 : traps.length, 0, trap)
    if (traps.length === 1) { document.addEventListener('keydown', toTopmost); document.addEventListener('focusin', keepFocus) }
    // Beneath a dialog that holds, `keepFocus` hands this focus back and notes it for later.
    ;(focusable()[0] ?? ref.current)?.focus()
    return () => {
      const index = traps.indexOf(trap)
      traps.splice(index, 1)
      if (!traps.length) { document.removeEventListener('keydown', toTopmost); document.removeEventListener('focusin', keepFocus) }
      const above = traps[index]
      // A dialog that closes beneath another leaves the focus where it is. The one above started
      // from an element that is gone now, so it returns the focus to where this one started.
      if (!above) trap.previous?.focus()
      else if (!above.previous?.isConnected) above.previous = trap.previous
    }
  }, [open, hold])
  return ref
}
