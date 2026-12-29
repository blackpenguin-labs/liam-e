import { useEffect, useId, useRef, useState } from 'react'
import { createPortal } from 'react-dom'
import { mailMessageAttachmentGet } from '../api/generated/sdk.gen'
import { apiErrorMessage, errorCode } from '../api/unwrap'
import { Button, Icon, IconButton, Notice } from '../ds'
import { useFocusTrap } from '../ds/useFocusTrap'
import { useI18n } from '../i18n/I18n'
import { formatBytes } from '../i18n/format'

type Attachment = { name?: string; size?: number; content_type?: string }

// The sender's declaration only decides whether a tab is opened ahead of the download; what is
// shown follows the type the API answers, which it takes from the content. A PDF that nothing
// announced gets a dialog whose button opens it, since only a click may open a tab.
const looksLikePdf = (item: Attachment) => item.content_type === 'application/pdf' || Boolean(item.name?.toLowerCase().endsWith('.pdf'))

// The API names the file where the index cannot, such as an attached mail that needs ".eml".
function servedName(response: Response | undefined) {
  const encoded = response?.headers.get('content-disposition')?.split("filename*=UTF-8''")[1]
  try {
    return encoded ? decodeURIComponent(encoded) : undefined
  } catch {
    return undefined
  }
}

// An opened tab reads its blob URL after the click returns, so the URL outlives it for a while.
const REVOKE_AFTER_MS = 60_000

function openInTab(blob: Blob, tab: Window) {
  const url = URL.createObjectURL(blob)
  tab.location.href = url
  setTimeout(() => URL.revokeObjectURL(url), REVOKE_AFTER_MS)
}

function save(blob: Blob, name: string) {
  const url = URL.createObjectURL(blob)
  const link = document.createElement('a')
  link.href = url
  link.download = name
  link.click()
  setTimeout(() => URL.revokeObjectURL(url), REVOKE_AFTER_MS)
}

export function Attachments({ messageId, items, downloadable }: { messageId: string; items: Attachment[]; downloadable: boolean }) {
  const { texts, locale } = useI18n()
  const [busy, setBusy] = useState<number | null>(null)
  const [failure, setFailure] = useState<string | null>(null)
  const [preview, setPreview] = useState<{ blob: Blob; name: string } | null>(null)
  const mounted = useRef(true)
  useEffect(() => {
    mounted.current = true
    return () => { mounted.current = false }
  }, [])
  const open = async (item: Attachment, index: number) => {
    let name = item.name || texts.controls.attachment
    // Browsers only allow a new tab directly from the click, so it is opened before the download.
    const tab = looksLikePdf(item) ? window.open('', '_blank') : null
    if (tab) tab.opener = null
    setBusy(index)
    setFailure(null)
    try {
      const result = await mailMessageAttachmentGet({ path: { message_id: messageId, index }, parseAs: 'blob' })
      if (!(result.data instanceof Blob)) throw result.error
      if (!mounted.current) { tab?.close(); return }
      const blob = result.data
      name = servedName(result.response) ?? name
      if (tab && blob.type === 'application/pdf') openInTab(blob, tab)
      else {
        tab?.close()
        if (blob.type === 'application/pdf' || blob.type.startsWith('image/')) setPreview({ blob, name })
        else save(blob, name)
      }
    } catch (error) {
      tab?.close()
      const code = errorCode(error)
      setFailure(code === 'attachment_unretrievable' ? texts.mail.attachmentGone : code === 'provider_failed' ? texts.mail.attachmentError : apiErrorMessage(error, texts, texts.mail.attachmentError))
    } finally {
      if (mounted.current) setBusy(null)
    }
  }
  return <>
    <div className="le-mail-attachments">{items.map((item, index) => {
      const label = <><span className="le-mail-attachment-name">{item.name}</span><span className="le-mail-attachment-size">{formatBytes(item.size ?? 0, locale)}</span></>
      if (!downloadable) return <span key={index} className="le-mail-attachment"><Icon name="paperclip" size="sm" />{label}</span>
      return <Button key={index} variant="secondary" icon="paperclip" className="le-mail-attachment" disabled={busy !== null} aria-busy={busy === index} onClick={() => { void open(item, index) }}>{label}</Button>
    })}</div>
    {busy !== null && <p className="le-hint" role="status">{texts.mail.attachmentLoading}</p>}
    {failure && <Notice tone="danger">{failure}</Notice>}
    {preview && <PreviewDialog blob={preview.blob} name={preview.name} onClose={() => setPreview(null)} />}
  </>
}

function PreviewDialog({ blob, name, onClose }: { blob: Blob; name: string; onClose: () => void }) {
  const { texts } = useI18n()
  const ref = useFocusTrap(true, onClose)
  const titleId = useId()
  const pdf = blob.type === 'application/pdf'
  const [url, setUrl] = useState<string>()
  const openPdf = () => {
    const tab = window.open('', '_blank')
    if (!tab) return
    tab.opener = null
    openInTab(blob, tab)
  }
  useEffect(() => {
    const next = URL.createObjectURL(blob)
    setUrl(next)
    return () => URL.revokeObjectURL(next)
  }, [blob])
  return createPortal(<div className="le-scrim" onMouseDown={event => { if (event.target === event.currentTarget) onClose() }}><div className="le-dialog le-dialog--wide" role="dialog" aria-modal="true" aria-labelledby={titleId} tabIndex={-1} ref={ref}>
    <div className="le-dialog-head"><h2 className="heading" id={titleId}>{name}</h2><IconButton label={texts.shell.close} icon="x" onClick={onClose} /></div>
    {!pdf && <div className="le-attachment-preview">{url && <img src={url} alt={name} />}</div>}
    <div className="le-dialog-actions">{pdf && <Button variant="primary" icon="external-link" onClick={openPdf}>{texts.mail.attachmentOpenPdf}</Button>}<Button variant="secondary" icon="download" onClick={() => save(blob, name)}>{texts.mail.attachmentDownload}</Button></div>
  </div></div>, document.body)
}
