// i18n-exempt: query keys, OAuth states and CSS classes.
import { queryOptions, useQuery, useQueryClient } from '@tanstack/react-query'
import { useRef, useState } from 'react'
import { calendarGoogleAccountAuthorize, calendarGoogleAccountDisconnect, calendarGoogleAccountGet } from '../api/generated/sdk.gen'
import type { GoogleCalendarAccountOut } from '../api/generated/types.gen'
import { accountOptionsQuery } from '../api/queries'
import { errorCode, unwrap } from '../api/unwrap'
import { Button, Notice } from '../ds'
import { useI18n } from '../i18n/I18n'

export type GoogleCalendarOutcome = 'connected' | 'wrong_account' | 'failed'
export const googleCalendarAccountQuery = () => queryOptions({
  queryKey: ['calendar', 'google-account'],
  queryFn: () => unwrap(calendarGoogleAccountGet({ throwOnError: true })),
})

/** Self-hosted only (#259): the owner's own Google sign-in replaces the Studio connector. */
export function GoogleCalendarAccount({ outcome }: { outcome?: GoogleCalendarOutcome }) {
  const { texts } = useI18n()
  const t = texts.googleCalendarAccount
  const options = useQuery(accountOptionsQuery())
  const account = useQuery({ ...googleCalendarAccountQuery(), enabled: options.data?.google_calendar_oauth === true })
  if (!options.data?.google_calendar_oauth) return null
  return <section className="le-swipe">
    <h2 className="heading">{t.title}</h2>
    <p>{t.description}</p>
    {outcome === 'connected' && account.data?.connected && !account.data.needs_reconnect && <Notice tone="success">{t.connected}</Notice>}
    {outcome === 'wrong_account' && <Notice tone="danger">{t.wrongAccount}</Notice>}
    {outcome === 'failed' && <Notice tone="danger">{t.connectFailed}</Notice>}
    {account.isError && <Notice tone="danger" action={{ label: texts.calendar.retry, onClick: () => { void account.refetch() } }}>{t.error}</Notice>}
    {account.isPending && <p role="status">{t.loading}</p>}
    {account.data && <AccountActions current={account.data} />}
  </section>
}

function AccountActions({ current }: { current: GoogleCalendarAccountOut }) {
  const { texts } = useI18n()
  const t = texts.googleCalendarAccount
  const client = useQueryClient()
  const [status, setStatus] = useState<'stale' | 'error'>()
  const [busy, setBusy] = useState(false)
  const busyRef = useRef(false)

  async function run(action: () => Promise<void>) {
    if (busyRef.current) return
    busyRef.current = true
    setBusy(true)
    setStatus(undefined)
    try { await action() }
    catch (error) {
      const stale = errorCode(error) === 'google_calendar_stale'
      setStatus(stale ? 'stale' : 'error')
      if (stale) await client.invalidateQueries({ queryKey: googleCalendarAccountQuery().queryKey })
    } finally {
      busyRef.current = false
      setBusy(false)
    }
  }

  const connect = () => void run(async () => {
    const result = await unwrap(calendarGoogleAccountAuthorize({ body: { revision: current.revision }, throwOnError: true }))
    window.location.assign(result.url)
  })
  const disconnect = () => void run(async () => {
    const next = await unwrap(calendarGoogleAccountDisconnect({ body: { revision: current.revision }, throwOnError: true }))
    client.setQueryData(googleCalendarAccountQuery().queryKey, next)
    await client.invalidateQueries({ queryKey: ['calendar'] })
  })

  return <>
    {current.connected && !current.needs_reconnect && <p>{t.signedIn}</p>}
    {current.needs_reconnect && <Notice tone="info">{t.reconnect}</Notice>}
    {(!current.connected || current.needs_reconnect) &&
      <Button variant="primary" disabled={busy} onClick={connect}>{current.connected ? t.reconnectAction : t.connect}</Button>}
    {current.connected && <Button variant="secondary" disabled={busy} onClick={disconnect}>{t.disconnect}</Button>}
    {status === 'stale' && <Notice tone="info">{t.stale}</Notice>}
    {status === 'error' && <Notice tone="danger">{t.error}</Notice>}
  </>
}
