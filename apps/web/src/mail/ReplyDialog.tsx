// i18n-exempt: browser events, API status values and design system classes.
import { useBlocker } from '@tanstack/react-router'
import { useEffect, useId, useRef, useState } from 'react'
import { createPortal } from 'react-dom'
import { isIdentityRefusal } from '../api/callerIdentity'
import { mailMessageReply } from '../api/generated/sdk.gen'
import type { MailMessageReplyData, ReplyPreview } from '../api/generated/types.gen'
import { errorCode } from '../api/unwrap'
import { Button, IconButton, Notice, TextField } from '../ds'
import { FilePicker } from '../ds/FilePicker'
import { QuotePreview } from '../ds/QuotePreview'
import { useFocusTrap } from '../ds/useFocusTrap'
import { useI18n } from '../i18n/I18n'
import { formatBytes } from '../i18n/format'
import { useRestorePageAfterKeyboard } from '../shell/useRestorePageAfterKeyboard'

export type ReplyEditor = { id: string; preview: ReplyPreview; mode: MailMessageReplyData['body']['mode'] }

// A phone keyboard can shrink and pan the visible viewport without changing the layout viewport.
function useKeyboardViewport() {
  const overlay = useRef<HTMLDivElement>(null)
  useRestorePageAfterKeyboard()
  useEffect(() => {
    const viewport = window.visualViewport, element = overlay.current
    if (!viewport || !element) return
    const resize = () => {
      if (viewport.scale > 1) return
      element.style.top = `${viewport.offsetTop}px`
      element.style.height = `${viewport.height}px`
    }
    resize()
    viewport.addEventListener('resize', resize)
    viewport.addEventListener('scroll', resize)
    return () => {
      viewport.removeEventListener('resize', resize)
      viewport.removeEventListener('scroll', resize)
    }
  }, [])
  return overlay
}

export function ReplyDialog({ editor, onClose, onSent }: { editor: ReplyEditor; onClose: () => void; onSent: () => void }) {
  const { texts, locale } = useI18n()
  const { id, preview, mode } = editor
  const all = mode === 'reply_all'
  const title = useId(), discardTitle = useId()
  const overlay = useKeyboardViewport()
  const [body, setBody] = useState('')
  const [files, setFiles] = useState<File[]>([])
  const [error, setError] = useState<string>()
  const [busy, setBusy] = useState(false)
  const [unconfirmed, setUnconfirmed] = useState(false)
  const [discard, setDiscard] = useState(false)
  const sending = useRef(false)
  const dirty = Boolean(body || files.length)
  const locked = busy || unconfirmed
  const blocker = useBlocker({
    disabled: !dirty, enableBeforeUnload: true, withResolver: true,
    shouldBlockFn: ({ current, next }) => current.pathname !== next.pathname,
  })
  const close = () => {
    if (sending.current) return
    if (dirty) setDiscard(true)
    else onClose()
  }
  const stay = () => {
    if (blocker.status === 'blocked') blocker.reset()
    setDiscard(false)
  }
  const leave = () => {
    if (blocker.status === 'blocked') blocker.proceed()
    onClose()
  }
  const dialog = useFocusTrap(true, close)
  const asking = !busy && (discard || blocker.status === 'blocked')
  const question = useFocusTrap(asking, stay)
  useEffect(() => {
    if (busy && blocker.status === 'blocked') blocker.reset()
  }, [busy, blocker])

  const send = async () => {
    if (!body.trim() || sending.current || locked) return
    sending.current = true
    setBusy(true)
    setError(undefined)
    try {
      const result = await mailMessageReply({
        path: { message_id: id },
        body: { mode, revision: preview.revision, request_id: crypto.randomUUID(), body, files },
      })
      const status = result.data?.status
      if (status === 'sent') { onSent(); return }
      const code = errorCode(result.error)
      const http = result.response?.status
      if (status === 'failed') setError(texts.proposalErrors.send_failed)
      else if (status === 'provider_rate_limited') setError(texts.errors.provider_rate_limited)
      else if (status === 'provider_timeout' || status === 'quote_read_failed' || status === 'quote_unavailable') setError(texts.proposalErrors[status])
      else if (status === 'attachment_unsupported') setError(texts.proposalErrors.attachment_unsupported)
      else if (status === 'credentials_invalid') setError(texts.proposalErrors.credentials_invalid)
      else if (status === 'host_not_allowed') setError(texts.errors.host_not_allowed)
      else if (isIdentityRefusal(result.error)) setError(texts.errors.caller_identity_unavailable)
      else if (code === 'quote_too_large' || code === 'message_too_large' || code === 'attachment_too_large') setError(texts.proposalErrors[code])
      else if (http === 413 || code === 'attachment_limit') setError(texts.mail.replyFiles)
      else if (http === 404 || http === 409) setError(texts.mail.replyChanged)
      else if (http === 403 || http === 401) setError(texts.proposalErrors.credentials_invalid)
      else if (http === 422) setError(texts.mail.replyInvalid)
      else setUnconfirmed(true)
    } catch {
      // The response can disappear after acceptance. Never offer a second send in this editor.
      setUnconfirmed(true)
    } finally {
      sending.current = false
      setBusy(false)
    }
  }

  return createPortal(<div className="le-scrim le-reply-overlay" ref={overlay} onMouseDown={event => {
    if (event.target === event.currentTarget) close()
  }}>
    <div ref={dialog} className="le-dialog le-dialog--wide le-reply" role="dialog" aria-modal="true" aria-labelledby={title} tabIndex={-1}>
      <div className="le-dialog-head">
        <h2 className="heading" id={title}>{all ? texts.mail.replyAll : texts.mail.reply}</h2>
        <IconButton icon="x" label={texts.shell.close} disabled={busy} onClick={close} />
      </div>
      <div className="le-reply-scroll">
        <dl className="le-reply-fields small">
          <dt>{texts.mail.replyFrom}</dt><dd>{preview.sender}</dd>
          <dt>{texts.controls.recipient}</dt><dd>{preview.to.join(', ')}</dd>
          {all && <><dt>{texts.controls.copy}</dt><dd>{preview.cc.join(', ')}</dd></>}
          <dt>{texts.controls.subject}</dt><dd>{preview.subject}</dd>
        </dl>
        <TextField label={texts.mail.replyBody} multiline rows={7} maxLength={100000} value={body} readOnly={locked} onChange={event => setBody(event.target.value)} />
        {files.length > 0 && <ul aria-label={texts.controls.attachments}>
          {files.map((file, index) => <li className="le-reply-file small" key={index}>
            <span>{file.name} ({formatBytes(file.size, locale)})</span>
            <IconButton icon="x" label={texts.mail.removeFile(file.name)} disabled={locked} onClick={() => setFiles(files.filter((_, n) => n !== index))} />
          </li>)}
        </ul>}
        <QuotePreview messageId={id} revision={preview.revision} quote={preview.quote} format={preview.quote_format} />
      </div>
      {unconfirmed && <Notice tone="info">{texts.proposalErrors.send_unconfirmed}</Notice>}
      {error && <Notice tone="danger">{error}</Notice>}
      <div className="le-reply-foot">
        <FilePicker label={texts.controls.addAttachment} disabled={locked} onPick={picked => setFiles([...files, ...picked])} />
        <span className="le-grow" />
        <Button variant="ghost" disabled={busy} onClick={close}>{unconfirmed ? texts.shell.close : texts.controls.cancel}</Button>
        {!unconfirmed && <Button variant="primary" icon="arrow-up" disabled={busy || !body.trim()} onClick={() => { void send() }}>
          {busy ? texts.mail.replySending : texts.controls.send}
        </Button>}
      </div>
    </div>
    {asking && <div className="le-scrim le-reply-question" onMouseDown={event => { if (event.target === event.currentTarget) stay() }}>
      <div ref={question} className="le-dialog" role="dialog" aria-modal="true" aria-labelledby={discardTitle} tabIndex={-1}>
        <h2 className="heading" id={discardTitle}>{texts.mail.discardReply}</h2>
        <p>{texts.mail.discardExplanation}</p>
        <div className="le-dialog-actions">
          <Button variant="secondary" onClick={stay}>{texts.settingsUi.keepEditing}</Button>
          <Button variant="danger" onClick={leave}>{texts.mail.discardConfirm}</Button>
        </div>
      </div>
    </div>}
  </div>, document.body)
}
