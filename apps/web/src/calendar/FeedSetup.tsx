// i18n-exempt: CSS classes, browser API options, request keys and dialog roles.
import { useEffect, useId, useRef, useState } from 'react'
import { createPortal } from 'react-dom'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { accountOptionsQuery } from '../api/queries'
import { calendarFeedSubscribe, calendarFeedValidate, calendarFeedValidationDiscard } from '../api/generated/sdk.gen'
import type { AccountOptionsOut, CalendarFeedValidateResponse, SourceOut } from '../api/generated/types.gen'
import { Button, Notice, TextField } from '../ds'
import { useFocusTrap } from '../ds/useFocusTrap'
import { useI18n } from '../i18n/I18n'
import { GoogleSetup } from './GoogleSetup'

/** Secret addresses live only in this dialog's state, never in queries or browser storage. */
export function FeedSetup({ source, close, saved }: { source?: SourceOut; close: () => void; saved: () => void }) {
  const { texts, localeTag } = useI18n()
  const [name, setName] = useState(source?.name ?? ''), [url, setUrl] = useState('')
  const [zone, setZone] = useState(source?.timezone ?? Intl.DateTimeFormat().resolvedOptions().timeZone)
  const [preview, setPreview] = useState<CalendarFeedValidateResponse>(), [error, setError] = useState(''), [pending, setPending] = useState(false)
  const proof = useRef<string | undefined>(undefined), busy = useRef(false), mounted = useRef(true)
  const abort = useRef<AbortController | undefined>(undefined), title = useId()
  const dismiss = () => { if (!busy.current) close() }
  const trap = useFocusTrap(true, dismiss)
  const discard = () => {
    const token = proof.current
    proof.current = undefined
    if (token) void calendarFeedValidationDiscard({ body: { validation_id: token } }).catch(() => {})
  }
  useEffect(() => { mounted.current = true; return () => { mounted.current = false; abort.current?.abort(); discard() } }, [])
  const changed = () => { discard(); setPreview(undefined); setError('') }
  const body = () => ({ name, url, timezone: zone, source_id: source?.id, expected_revision: source?.revision })
  const check = async () => {
    if (busy.current) return
    busy.current = true; setPending(true); changed()
    // Display the normalized scheme before sending; the server repeats full validation.
    const normalized = url.replace(/^webcal:/, 'https:')
    setUrl(normalized)
    abort.current = new AbortController()
    try {
      const result = await calendarFeedValidate({ body: { ...body(), url: normalized }, signal: abort.current.signal })
      if (result.error || !result.data) throw new Error()
      if (!mounted.current) {
        void calendarFeedValidationDiscard({ body: { validation_id: result.data.validation_id } })
        return
      }
      proof.current = result.data.validation_id
      setPreview(result.data)
    } catch { if (mounted.current) setError(texts.calendar.feedError) }
    finally { busy.current = false; if (mounted.current) setPending(false) }
  }
  const subscribe = async () => {
    if (busy.current || !preview) return
    busy.current = true; setPending(true); setError('')
    try {
      const result = await calendarFeedSubscribe({ body: { ...body(), validation_id: preview.validation_id } })
      if (result.error || !result.data) throw new Error()
      proof.current = undefined
      saved()
    } catch { changed(); setError(texts.calendar.feedSaveError) }
    finally { busy.current = false; if (mounted.current) setPending(false) }
  }
  const day = (value: string) => new Intl.DateTimeFormat(localeTag, { dateStyle: 'medium', timeZone: 'UTC' }).format(new Date(value))
  return createPortal(<div className="le-scrim"><div className="le-dialog le-feed-form" role="dialog" aria-modal="true" aria-labelledby={title} ref={trap} tabIndex={-1}>
    <h2 className="heading" id={title}>{source ? texts.calendar.replaceAddress : texts.calendar.subscribe}</h2>
    <p>{texts.calendar.feedReadOnly}</p>
    <TextField label={texts.calendar.feedName} hint={texts.calendar.feedNameHint} value={name} maxLength={80} disabled={pending} onChange={event => { changed(); setName(event.target.value) }} />
    <TextField label={texts.calendar.feedAddress} hint={texts.calendar.feedNormalize} value={url} maxLength={4096} autoComplete="off" spellCheck={false} disabled={pending} onChange={event => { changed(); setUrl(event.target.value) }} />
    <TextField label={texts.calendar.feedZone} hint={texts.calendar.feedZoneHint} value={zone} maxLength={100} disabled={pending} onChange={event => { changed(); setZone(event.target.value) }} />
    {pending && <p role="status">{texts.calendar.feedChecking}</p>}
    {error && <Notice tone="danger">{error}</Notice>}
    {preview && <section aria-label={texts.calendar.feedPreview} aria-live="polite">
      <h3 className="heading">{preview.name}</h3><p>{day(preview.coverage_start)} – {day(preview.coverage_end)}</p>
      <p>{texts.calendar.feedCount(preview.occurrence_count)}</p><p>{texts.calendar.feedExpires}</p>
    </section>}
    <div className="le-dialog-actions">
      <Button variant="secondary" disabled={pending} onClick={dismiss}>{texts.calendar.cancel}</Button>
      {preview ? <Button variant="primary" disabled={pending} onClick={() => { void subscribe() }}>{source ? texts.calendar.replaceAddress : texts.calendar.subscribeConfirm}</Button>
        : <Button variant="primary" disabled={pending || !name.trim() || !url || !zone} onClick={() => { void check() }}>{texts.calendar.feedCheck}</Button>}
    </div>
  </div></div>, document.body)
}

/** Shared setup entries on the accounts page and in the empty agenda. */
export function CalendarSetup({ primary = false }: { primary?: boolean }) {
  const { texts } = useI18n()
  const [open, setOpen] = useState<'ics' | 'google'>(), client = useQueryClient()
  // Connector features wait for the account options (#291 follow-up): while they are pending or
  // failed, the Google Calendar button shows for neither deployment. A failed refresh leaves the
  // cache filled but must not serve it, so the options count only after a successful answer. Once
  // they arrived, the Studio connector and the app's own sign-in (#259) are offered as they say.
  // A failed refresh hides the button but unmounts no dialog that is already open: it keeps the
  // options the dialog was opened with, so an in-progress selection survives the failure and the
  // recovery after it.
  const optionsQuery = useQuery(accountOptionsQuery())
  const options = optionsQuery.isError ? undefined : optionsQuery.data
  const [openOptions, setOpenOptions] = useState<AccountOptionsOut | undefined>(undefined)
  const google = options !== undefined && (options.studio_connectors !== false || options.google_calendar_oauth === true)
  const close = () => setOpen(undefined)
  const saved = () => { close(); void client.invalidateQueries({ queryKey: ['calendar'] }) }
  return <><Button variant={primary ? 'primary' : 'secondary'} onClick={() => setOpen('ics')}>{texts.calendar.subscribe}</Button>
    {google && <Button variant="secondary" onClick={() => { setOpenOptions(options); setOpen('google') }}>{texts.calendar.googleConnect}</Button>}
    {open === 'ics' && <FeedSetup close={close} saved={saved} />}
    {open === 'google' && <GoogleSetup close={close} saved={saved} ownSignIn={(options ?? openOptions)?.google_calendar_oauth === true} />}</>
}
