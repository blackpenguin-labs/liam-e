import { useQuery } from '@tanstack/react-query'
import { useEffect, useRef, useState, type Ref } from 'react'
import { mailAccountConnectConnector, mailAccountOauthAuthorize } from '../api/generated/sdk.gen'
import type { AccountOut, ImapPresetOut } from '../api/generated/types.gen'
import { accountOptionsQuery, connectorsQuery } from '../api/queries'
import { apiErrorMessage } from '../api/unwrap'
import { Button, Icon, Notice, Tooltip } from '../ds'
import { GmailCapabilitiesNotice } from './GmailCapabilitiesNotice'
import { useI18n } from '../i18n/I18n'
import { ImapForm } from './ImapForm'
import { redirect } from './redirect'

type Choice = 'gmail' | 'outlook' | 'other'
const noPresets: ImapPresetOut[] = []
export function ConnectPanel({ headingRef, reconnect, onConnected }: { headingRef: Ref<HTMLHeadingElement>; reconnect?: { address: string; sequence: number }; onConnected: (account: AccountOut) => void }) {
  const { texts } = useI18n()
  // Connector features wait for the account options (#291 follow-up): while they are pending or
  // failed, no connector list is requested, so a self-hosted refusal never reaches the panel. A
  // failed refresh leaves the cache filled but must not serve it: the features count as available
  // only after a successful answer — and no provider that depends on them may be submitted
  // without it, not even through the own OAuth. A connector list that fails loading says so with
  // a retry; connect stays disabled only while a list is on its way and submits the canonical
  // name after a failure, as `main` did.
  const options = useQuery(accountOptionsQuery())
  const available = options.isError ? undefined : options.data
  // The IMAP presets are static configuration and no Studio service (#291 follow-up): a failed
  // refresh keeps serving the cached presets, while the connector features count only after a
  // successful answer.
  const presets = options.data?.imap_presets ?? noPresets
  const connectors = useQuery({ ...connectorsQuery(), enabled: available !== undefined && available.studio_connectors !== false })
  // A connector connect may leave only while the connector list is on its way (#291 follow-up):
  // loading must not submit the `gmail` default into an installation that offers only
  // `google_mail`, and a retry after a failure disables connect again until it has answered.
  const connectorsLoading = connectors.isPending || (connectors.isError && connectors.isFetching)
  const [choice, setChoice] = useState<Choice>(), [initialAddress, setInitialAddress] = useState(''), [reconnectKey, setReconnectKey] = useState(0)
  const [pending, setPending] = useState(false), [error, setError] = useState<string>()
  const pendingRef = useRef(false), panelRef = useRef<HTMLElement>(null)
  useEffect(() => {
    if (!reconnect) return
    setChoice('other'); setInitialAddress(reconnect.address); setReconnectKey(reconnect.sequence); setError(undefined)
    panelRef.current?.scrollIntoView?.({ block: 'nearest' })
  }, [reconnect])
  const choose = (next: Choice) => { setChoice(next); setInitialAddress(''); setReconnectKey(0); setError(undefined) }
  const cancel = () => { const previous = choice; setChoice(undefined); setError(undefined); if (previous) panelRef.current?.querySelector<HTMLButtonElement>(`[data-choice="${previous}"]`)?.focus() }
  const connector = choice === 'gmail' ? available?.gmail_connector : choice === 'outlook' ? available?.outlook_connector : false
  const provider = choice === 'outlook' ? texts.accounts.outlook : texts.accounts.gmail
  const company = choice === 'outlook' ? 'Microsoft' : 'Google' // i18n-exempt
  const connect = async () => {
    if (pendingRef.current || !choice || choice === 'other') return
    // Without current account options no provider that depends on them may be submitted
    // (#291 follow-up): a failed refresh must not fall through to the own OAuth.
    if (!available) return
    // A connector connect may leave only while the connector list is on its way (#291 follow-up):
    // loading must not submit the `gmail` default into an installation that offers only
    // `google_mail`. A failed list connects with the canonical name, as `main` did.
    if (connector && connectorsLoading) return
    pendingRef.current = true; setPending(true); setError(undefined)
    try {
      if (connector) {
        const names = choice === 'gmail' ? ['gmail', 'google_mail'] : ['outlook']
        const name = connectors.data?.find(item => names.includes(item.name))?.name ?? names[0]!
        const result = await mailAccountConnectConnector({ path: { name } })
        if (result.error || !result.data) throw result.error
        setChoice(undefined); onConnected(result.data)
      } else {
        const result = await mailAccountOauthAuthorize({ path: { provider: choice === 'gmail' ? 'google' : 'microsoft' } })
        if (result.error || !result.data) throw result.error
        redirect.to(result.data.authorization_url)
      }
    } catch (cause) {
      setError(apiErrorMessage(cause, texts, texts.accounts.actionError))
    } finally { pendingRef.current = false; setPending(false) }
  }
  const rows: { key: Choice; title: string; sub: string }[] = []
  if (available?.gmail_connector || available?.google_oauth) rows.push({ key: 'gmail', title: texts.accounts.gmail, sub: available.gmail_connector ? texts.accounts.gmailConnectorSub : texts.accounts.googleSub })
  if (available?.outlook_connector || available?.microsoft_oauth) rows.push({ key: 'outlook', title: texts.accounts.outlook, sub: available.outlook_connector ? texts.accounts.outlookConnectorSub : texts.accounts.microsoftSub })
  if (!options.isPending || choice === 'other') rows.push({ key: 'other', title: texts.accounts.other, sub: texts.accounts.otherSub })
  const gmailConnector = choice === 'gmail' && connector
  const providersError = <Notice tone="danger" action={{ label: texts.chat.retry, onClick: () => { void options.refetch() } }}>{texts.accounts.providersError}</Notice>
  return <section className="le-accounts-connect" ref={panelRef}><h2 className="heading" ref={headingRef} tabIndex={-1}>{texts.accounts.connect}</h2>
    {options.isPending && <><span className="le-sr" role="status">{texts.accounts.providersLoading}</span><div aria-hidden="true">{Array.from({ length: 3 }, (_, i) => <div key={i} className="le-connect-placeholder"><span /></div>)}</div></>}
    {/* The notice stands above the provider rows, or inside the open provider detail in their place. */}
    {options.isError && !(choice && choice !== 'other') && providersError}
    {/* The connector list may fail while the options arrived: offer the same notice with a retry that reloads the list. */}
    {connectors.isError && (available?.gmail_connector || available?.outlook_connector) && <Notice tone="danger" action={{ label: texts.chat.retry, onClick: () => { void connectors.refetch() } }}>{texts.accounts.providersError}</Notice>}
    <div className="le-connect-options" role="group" aria-label={texts.accounts.providersLabel}>{rows.map(row => <Button key={row.key} data-choice={row.key} variant="secondary" className="le-connect-option" aria-pressed={choice === row.key} disabled={pending} onClick={() => choose(row.key)}><span className="le-connect-icon"><Icon name={row.key === 'other' ? 'at-sign' : 'mail-open'} /></span><span className="le-connect-option-text"><strong>{row.title}</strong><small className="le-muted">{row.sub}</small></span></Button>)}</div>
    {choice === 'other' ? <ImapForm key={reconnectKey} presets={presets} initialAddress={initialAddress} focusPassword={Boolean(reconnectKey)} onBusyChange={setPending} onCancel={cancel} onConnected={account => { setChoice(undefined); onConnected(account) }} /> : choice && <div className="le-connect-detail">{available === undefined
      // Without current options the open provider detail must not offer the own OAuth either
      // (#291 follow-up): the error with its retry stands in until options arrive again.
      ? providersError
      : <><p>{gmailConnector ? texts.accounts.gmailConnectorLogin : connector ? texts.accounts.connectorDescription(provider, company) : texts.accounts.loginDescription(company)}</p>{gmailConnector && <GmailCapabilitiesNotice />}{error && <Notice tone="danger">{error}</Notice>}<div className="le-connect-actions"><Tooltip content={connector ? texts.accounts.connectorTip(provider) : texts.accounts.loginTip(company)}><Button variant="primary" disabled={pending || (connector && connectorsLoading)} aria-busy={pending} onClick={() => { void connect() }}>{connector ? texts.accounts.connectProvider(provider) : texts.accounts.loginProvider(company)}</Button></Tooltip><Button variant="ghost" disabled={pending} onClick={cancel}>{texts.controls.cancel}</Button></div></>}</div>}
  </section>
}
