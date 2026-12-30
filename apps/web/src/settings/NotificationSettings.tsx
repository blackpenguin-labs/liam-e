// i18n-exempt: API error codes, query keys and CSS classes.
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { useRef, useState } from 'react'
import { summaryQuery } from '../api/queries'
import { apiErrorMessage, errorCode } from '../api/unwrap'
import { Button, Notice, Switch } from '../ds'
import { useI18n } from '../i18n/I18n'
import { writeAppBadge } from '../pwa/appBadge'
import { useHydrated } from '../shell/useHydrated'
import { PushRefused, pushDeviceQuery, sendTest, showPushDetails, turnOffPush, turnOnPush, type PushDevice } from './pushDevice'
import './settings.css'

type Outcome = { tone: 'success' | 'danger'; text: string }

/**
 * „Benachrichtigungen“ (#468): Web Push for the device the page is open on. Every control applies
 * at once. Turning on is a button, because the browser asks for permission only as the direct
 * result of a click; without keys on the server the page explains that and offers no control.
 */
export function NotificationSettings() {
  const { texts } = useI18n()
  const t = texts.pushSettings
  const client = useQueryClient()
  // The server knows nothing about this browser: it renders the loading state.
  const hydrated = useHydrated()
  const query = useQuery({ ...pushDeviceQuery(), enabled: hydrated })
  const [busy, setBusy] = useState(false)
  const [outcome, setOutcome] = useState<Outcome>()
  const lock = useRef(false)

  const show = (next: PushDevice) => { client.setQueryData(pushDeviceQuery().queryKey, next) }
  const run = async (step: () => Promise<Outcome | undefined>) => {
    if (lock.current) return
    lock.current = true; setBusy(true); setOutcome(undefined)
    try {
      setOutcome(await step())
    } catch (cause) {
      if (cause instanceof PushRefused) {
        // A closed permission question leaves the button; a refusal or a missing worker changes the
        // page itself, which then says why.
        if (cause.reason === 'notAllowed') setOutcome({ tone: 'danger', text: t.notAllowed })
        else await query.refetch()
        return
      }
      setOutcome({ tone: 'danger', text: apiErrorMessage(cause, texts, t.errorUnavailable) })
      // The API no longer holds this device or lost its keys: show what is true now.
      if (['push_not_subscribed', 'push_subscription_gone', 'push_unavailable'].includes(errorCode(cause) ?? '')) await query.refetch()
    } finally {
      lock.current = false; setBusy(false)
    }
  }

  const device = query.data
  // The app shell writes the badge only when the count changes, and every write without permission
  // was refused: write it once the permission is there.
  const showBadge = () => {
    const count = client.getQueryData(summaryQuery().queryKey)?.unread_total
    if (count !== undefined && window.Notification?.permission === 'granted') writeAppBadge(count)
  }

  const body = () => {
    if (!hydrated || query.isPending) return <><p role="status">{t.loading}</p><div className="le-access-placeholder" aria-hidden="true" /></>
    if (!device) return <Notice tone="danger" action={{ label: texts.chat.retry, onClick: () => { void query.refetch() } }}>{t.loadError}</Notice>
    if (device.kind === 'notSetUp') return <Notice tone="info" live={false}>{t.notSetUp}</Notice>
    if (device.kind === 'unsupported') return <Notice tone="info" live={false}>{device.homeScreen ? t.homeScreen : t.unsupported}</Notice>
    if (device.kind === 'blocked') return <Notice tone="info" live={false}>{t.blocked}</Notice>
    if (device.kind === 'off') return <>
      <p className="le-access-status">{t.statusOff}</p>
      <div className="le-access-actions">
        {/* No await before the permission question: `turnOnPush` asks first. */}
        <Button variant="primary" disabled={busy} onClick={() => { void run(async () => {
          try { show(await turnOnPush(device.publicKey)) } finally { showBadge() }
          return { tone: 'success', text: t.turnedOn }
        }) }}>{t.turnOn}</Button>
      </div>
    </>
    return <>
      <p className="le-access-status">{t.statusOn}</p>
      <Switch className="le-access-card" checked={device.details} label={t.details.label} description={t.details.description} disabled={busy} busy={busy}
        onChange={next => { void run(async () => {
          const details = await showPushDetails(device.endpoint, next)
          show({ ...device, details })
          return { tone: 'success', text: details ? t.detailsOn : t.detailsOff }
        }) }} />
      <div className="le-access-actions">
        <Button variant="secondary" disabled={busy} onClick={() => { void run(async () => { await sendTest(device.endpoint); return { tone: 'success', text: t.testSent } }) }}>{t.sendTest}</Button>
        <Button variant="secondary" disabled={busy} onClick={() => { void run(async () => {
          await turnOffPush(device.endpoint)
          show({ kind: 'off', publicKey: device.publicKey })
          return { tone: 'success', text: t.turnedOff }
        }) }}>{t.turnOff}</Button>
      </div>
    </>
  }

  return <section className="le-access" aria-labelledby="le-push-title">
    <h2 id="le-push-title" className="heading">{t.title}</h2>
    <p className="le-access-description">{t.description}</p>
    {body()}
    {outcome && <Notice tone={outcome.tone}>{outcome.text}</Notice>}
  </section>
}
