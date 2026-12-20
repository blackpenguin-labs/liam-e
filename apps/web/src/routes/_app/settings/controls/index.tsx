// i18n-exempt: route path and CSS classes.
import { createFileRoute } from '@tanstack/react-router'
import { useI18n } from '../../../../i18n/I18n'
import { SwipeSettings } from '../../../../settings/SwipeSettings'

// i18n-exempt: fixed Apple Shortcuts URL.
const SHORTCUT_URL = 'shortcuts://run-shortcut?name=LIAM%20Notiz&input=text&text=liam-e%20PWA%20%C3%A4%20%26%20Test'

export function ControlsSettings() {
  const { texts } = useI18n()
  return <>
    <SwipeSettings />
    <section className="le-swipe" aria-labelledby="le-shortcuts-test-title">
      <h2 id="le-shortcuts-test-title" className="heading">{texts.shortcutsTest.title}</h2>
      <div className="le-swipe-actions"><a className="le-btn le-btn--secondary" href={SHORTCUT_URL}>{texts.shortcutsTest.action}</a></div>
      <p className="le-swipe-intro">{texts.shortcutsTest.description}</p>
    </section>
  </>
}

export const Route = createFileRoute('/_app/settings/controls/')({ component: ControlsSettings })
