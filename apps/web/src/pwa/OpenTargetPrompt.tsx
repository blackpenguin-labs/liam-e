// i18n-exempt: CSS classes.
import { useId } from 'react'
import { createPortal } from 'react-dom'
import { Button } from '../ds'
import { useFocusTrap } from '../ds/useFocusTrap'
import { useI18n } from '../i18n/I18n'
import { useOpenTarget } from './useOpenTarget'

/**
 * The window's side of a notification click (`useOpenTarget.ts`). It renders nothing unless the
 * click reached a window that shows another page than the target: then the owner chooses between
 * staying and opening the notification, and Escape or a click beside the dialog stays. The click
 * can arrive while any other overlay is open, so the question lies above all of them
 * (`le-scrim--top`) and holds the keyboard focus until it is answered (`hold` in `useFocusTrap`).
 */
export function OpenTargetPrompt() {
  const { waiting, stay, leave } = useOpenTarget()
  if (waiting === undefined) return null
  return <Prompt stay={stay} leave={leave} />
}

function Prompt({ stay, leave }: { stay: () => void; leave: () => void }) {
  const { texts } = useI18n()
  const titleId = useId()
  const descriptionId = useId()
  const trap = useFocusTrap(true, stay, true)
  return createPortal(
    <div className="le-scrim le-scrim--top" onMouseDown={event => { if (event.target === event.currentTarget) stay() }}>
      <div className="le-dialog" role="dialog" aria-modal="true" aria-labelledby={titleId} aria-describedby={descriptionId} ref={trap} tabIndex={-1}>
        <h2 id={titleId} className="heading">{texts.notifications.openTitle}</h2>
        <p id={descriptionId}>{texts.notifications.openDescription}</p>
        <div className="le-dialog-actions">
          <Button variant="secondary" onClick={stay}>{texts.notifications.openStay}</Button>
          <Button variant="danger" onClick={leave}>{texts.notifications.openLeave}</Button>
        </div>
      </div>
    </div>,
    document.body,
  )
}
