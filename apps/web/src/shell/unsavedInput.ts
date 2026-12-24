// i18n-exempt: DOM event names, a selector and a data attribute.
/**
 * Whether going to another page could cost the owner something they entered.
 *
 * A notification click moves an open window (`pwa/useOpenTarget.ts`). Unlike a link, the owner did
 * not choose that moment inside the app, so the window first asks whenever this module says it
 * may hold unsaved input. The answer errs towards asking and needs no entry per form:
 *
 * - Anything typed, chosen, pasted or dropped anywhere in the document counts, and so does a click
 *   inside a `<form>`, which covers controls that hold their choice without a field, such as chips.
 * - Work no such event shows registers itself with `useUnsavedInput`, such as a recording.
 * - An element marked `KEPT_INPUT` does not count: its content is kept above the pages and
 *   survives the move, like the chat composer's text in the chat session.
 *
 * What was entered belongs to the page it was entered on. The app shell renders `PageInput` inside
 * the element it keys per area (`routes/_app.tsx`), so the note is dropped exactly when React
 * discards that area's state: on the owner's own way to another area. Until then a saved or sent
 * form still counts, which only means one question too many.
 */
import { useEffect } from 'react'

const EVENTS = ['input', 'change', 'paste', 'drop', 'click'] as const
export const KEPT_INPUT = 'data-input-kept'

let entered = false
const holds = new Set<symbol>()

export function hasUnsavedInput(): boolean {
  return entered || holds.size > 0
}

export function forgetInput(): void {
  entered = false
}

function note(event: Event): void {
  const target = event.target
  if (!(target instanceof Element) || target.closest(`[${KEPT_INPUT}]`)) return
  if (event.type === 'click' && !target.closest('form')) return
  entered = true
}

/** Notes input anywhere in the document, dialogs attached to `<body>` included, until the returned function is called. */
export function watchInput(): () => void {
  for (const type of EVENTS) document.addEventListener(type, note, true)
  return () => { for (const type of EVENTS) document.removeEventListener(type, note, true) }
}

/** Holds the window while `active`, for work that no field shows. */
export function useUnsavedInput(active: boolean): void {
  useEffect(() => {
    if (!active) return
    const hold = Symbol('unsaved input') // i18n-exempt
    holds.add(hold)
    return () => { holds.delete(hold) }
  }, [active])
}

/** Marks the lifetime of one page's state: render it inside the element that is keyed per page. */
export function PageInput(): null {
  useEffect(() => {
    forgetInput()
    return forgetInput
  }, [])
  return null
}
