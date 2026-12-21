import { useEffect, useRef, useState } from 'react'
import { mailAccountConnectImap } from '../api/generated/sdk.gen'
import type { AccountOut, ImapPresetOut } from '../api/generated/types.gen'
import { apiErrorMessage, errorCode } from '../api/unwrap'
import { Button, Notice, TextField, Tooltip } from '../ds'
import { useI18n } from '../i18n/I18n'

type FieldErrors = { email?: string; imap?: string; smtp?: string; password?: string }
export function ImapForm({ presets, initialAddress = '', focusPassword = false, onCancel, onConnected, onBusyChange }: { presets: ImapPresetOut[]; initialAddress?: string; focusPassword?: boolean; onCancel: () => void; onConnected: (account: AccountOut) => void; onBusyChange: (busy: boolean) => void }) {
  const { texts } = useI18n()
  const [email, setEmail] = useState(initialAddress), [imap, setImap] = useState(''), [smtp, setSmtp] = useState(''), [password, setPassword] = useState('')
  const [errors, setErrors] = useState<FieldErrors>({}), [notice, setNotice] = useState<string>(), [pending, setPending] = useState(false)
  const editedImap = useRef(false), editedSmtp = useRef(false), pendingRef = useRef(false), formRef = useRef<HTMLFormElement>(null)
  const domain = email.trim().split('@')[1]?.toLowerCase() ?? ''
  const preset = presets.find(item => item.domain.toLowerCase() === domain)
  // i18n-exempt: the preset's hosts identify the provider the hint names.
  const hintProvider = preset?.imap_host === 'imap.mail.me.com' ? 'icloud' : preset?.imap_host === 'imap.mail.yahoo.com' ? 'yahoo' : 'other'
  useEffect(() => {
    if (preset) { if (!editedImap.current) setImap(preset.imap_host); if (!editedSmtp.current) setSmtp(preset.smtp_host) }
  }, [domain, presets])
  useEffect(() => { if (focusPassword) formRef.current?.querySelector<HTMLInputElement>('[name="password"]')?.focus() }, [focusPassword])
  const submit = async () => {
    if (pendingRef.current) return
    const parts = email.trim().split('@'), problems: FieldErrors = {}
    if (parts.length !== 2 || !parts[0]?.trim() || !parts[1]?.trim()) problems.email = texts.accounts.emailInvalid
    if (!imap.trim()) problems.imap = texts.accounts.serverInvalid
    if (!smtp.trim()) problems.smtp = texts.accounts.serverInvalid
    if (!password.trim()) problems.password = texts.accounts.passwordInvalid
    setErrors(problems); setNotice(undefined)
    if (Object.keys(problems).length) return
    pendingRef.current = true; setPending(true); onBusyChange(true)
    try {
      const imapHost = imap.trim(), smtpHost = smtp.trim()
      const result = await mailAccountConnectImap({ body: { email_address: email.trim(), ...(imapHost.toLowerCase() !== preset?.imap_host.toLowerCase() && { imap_host: imapHost }), ...(smtpHost.toLowerCase() !== preset?.smtp_host.toLowerCase() && { smtp_host: smtpHost }), password } })
      if (result.error || !result.data) throw result.error
      onConnected(result.data)
    } catch (error) {
      const code = errorCode(error)
      // A refused login keeps the address and servers and clears the password for a new try.
      if (code === 'login_failed') { setPassword(''); setNotice(apiErrorMessage(error, texts, texts.accounts.actionError)) }
      // These refusals name Studio operating steps the form does not show; the form answers them
      // with its own wording, which names no Studio or secret.
      else if (code === 'host_not_allowed') setNotice(texts.accounts.hostNotAllowed)
      else if (code === 'encryption_not_configured') setNotice(texts.accounts.encryptionUnavailable)
      else setNotice(apiErrorMessage(error, texts, texts.accounts.actionError))
    } finally { pendingRef.current = false; setPending(false); onBusyChange(false) }
  }
  return <form ref={formRef} className="le-imap-form" noValidate onSubmit={event => { event.preventDefault(); void submit() }}>
    <TextField label={texts.accounts.email} type="email" autoComplete="off" value={email} onChange={event => setEmail(event.target.value)} error={errors.email} />
    <div className="le-imap-servers"><TextField label={texts.accounts.imapServer} value={imap} onChange={event => { editedImap.current = true; setImap(event.target.value) }} error={errors.imap} /><TextField label={texts.accounts.smtpServer} value={smtp} onChange={event => { editedSmtp.current = true; setSmtp(event.target.value) }} error={errors.smtp} /></div>
    <TextField label={texts.accounts.appPassword} type="password" name="password" autoComplete="off" hint={texts.accounts.passwordHint(hintProvider)} value={password} onChange={event => setPassword(event.target.value)} error={errors.password} />
    {notice && <Notice tone="danger">{notice}</Notice>}
    <div className="le-connect-actions"><Tooltip content={texts.accounts.imapTip}><Button variant="primary" type="submit" disabled={pending} aria-busy={pending}>{texts.accounts.connect}</Button></Tooltip><Button variant="ghost" disabled={pending} onClick={onCancel}>{texts.controls.cancel}</Button></div>
    <Notice tone="info">{texts.accounts.passwordNotice}</Notice>
  </form>
}
