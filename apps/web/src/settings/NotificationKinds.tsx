// i18n-exempt: API error codes, query keys and CSS classes.
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { useRef, useState } from 'react'
import { notificationSettingsGet, notificationSettingsUpdate } from '../api/generated/sdk.gen'
import type { NotificationSettingsOut, NotificationSettingsUpdate } from '../api/generated/types.gen'
import { apiErrorMessage, errorCode, unwrap } from '../api/unwrap'
import { Notice, Switch } from '../ds'
import { useI18n } from '../i18n/I18n'
import './settings.css'

type Kind = 'important_mail' | 'due_tasks'
type Outcome = { tone: 'success' | 'danger'; text: string }

const QUERY_KEY = ['notification-settings']

/** The owner's time zone as the browser reports it; the daily summary needs it to find the local day. */
function browserZone(): string | undefined {
  try { return Intl.DateTimeFormat().resolvedOptions().timeZone || undefined } catch { return undefined }
}

/**
 * „Worüber du Bescheid bekommst“: one switch per kind of notification, all off until the owner turns
 * them on. Every switch applies at once and answers with a notice; the page never shows the save bar.
 */
export function NotificationKinds() {
  const { texts } = useI18n()
  const t = texts.notificationKinds
  const client = useQueryClient()
  const query = useQuery<NotificationSettingsOut>({ queryKey: QUERY_KEY, queryFn: () => unwrap(notificationSettingsGet({ throwOnError: true })) })
  const [busy, setBusy] = useState(false)
  const [outcome, setOutcome] = useState<Outcome>()
  const lock = useRef(false)

  const change = async (current: NotificationSettingsOut, kind: Kind, next: boolean) => {
    if (lock.current) return
    lock.current = true; setBusy(true); setOutcome(undefined)
    const zone = browserZone()
    const body: NotificationSettingsUpdate = { expected_version: current.version, [kind]: next, ...(zone ? { timezone: zone } : {}) }
    try {
      const saved = await unwrap(notificationSettingsUpdate({ body, throwOnError: true }))
      client.setQueryData(QUERY_KEY, saved)
      const messages = { important_mail: { on: t.importantMailOn, off: t.importantMailOff }, due_tasks: { on: t.dueTasksOn, off: t.dueTasksOff } }
      setOutcome({ tone: 'success', text: messages[kind][next ? 'on' : 'off'] })
    } catch (cause) {
      setOutcome({ tone: 'danger', text: apiErrorMessage(cause, texts, t.errorUnavailable) })
      // Another device changed the settings: show what is stored now.
      if (errorCode(cause) === 'notification_settings_conflict') await query.refetch()
    } finally {
      lock.current = false; setBusy(false)
    }
  }

  const settings = query.data
  const body = () => {
    if (query.isPending) return <><p role="status">{t.loading}</p><div className="le-access-placeholder" aria-hidden="true" /></>
    if (!settings) return <Notice tone="danger" action={{ label: texts.chat.retry, onClick: () => { void query.refetch() } }}>{t.loadError}</Notice>
    return <>
      <Switch className="le-access-card" checked={settings.important_mail} label={t.importantMail.label} description={t.importantMail.description} disabled={busy} busy={busy}
        onChange={next => { void change(settings, 'important_mail', next) }} />
      <Switch className="le-access-card" checked={settings.due_tasks} label={t.dueTasks.label} description={t.dueTasks.description} disabled={busy} busy={busy}
        onChange={next => { void change(settings, 'due_tasks', next) }} />
    </>
  }

  return <section className="le-access" aria-labelledby="le-notification-kinds-title">
    <h2 id="le-notification-kinds-title" className="heading">{t.title}</h2>
    <p className="le-access-description">{t.description}</p>
    {body()}
    {outcome && <Notice tone={outcome.tone}>{outcome.text}</Notice>}
  </section>
}
