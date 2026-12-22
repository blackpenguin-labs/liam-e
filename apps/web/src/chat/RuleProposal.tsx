// i18n-exempt: protocol literals and CSS classes.
import { useQuery } from '@tanstack/react-query'
import type { RuleCommand } from '../api/generated/types.gen'
import { accountsQuery } from '../api/queries'
import { Button, Notice } from '../ds'
import { useI18n } from '../i18n/I18n'
import { foldersQuery } from '../settings/mailQueries'
import './rule-proposal.css'

type Props = {
  rule: RuleCommand
  reason: string
  busy: boolean
  error?: string
  stale: boolean
  confirm: () => void
  cancel: () => void
}

export function RuleProposal({ rule, reason, busy, error, stale, confirm, cancel }: Props) {
  const { texts, localeTag } = useI18n()
  const t = texts.mailFiling
  const action = rule.action ?? 'create'
  const before = action === 'update' ? rule.previous : null
  const versions = before ? [before, rule] : [rule]
  const needsTargets = versions.some(value => value.folder_id || value.label_ids?.length)
  const needsAccounts = versions.some(value => value.account_id)
  const destinations = useQuery({ ...foldersQuery(), enabled: needsTargets })
  const accounts = useQuery({ ...accountsQuery(), enabled: needsAccounts })
  const loading = (needsTargets && destinations.isPending) || (needsAccounts && accounts.isPending)
  const loadError = (needsTargets && destinations.isError) || (needsAccounts && accounts.isError)
  const account = (id: string) => accounts.data?.find(row => row.id === id)
  const target = (id: string, kind: 'folder' | 'label') => destinations.data?.find(row => row.id === id && row.kind === kind)
  const missingDestination = !loading && !loadError && versions.some(value =>
    (value.folder_id && !target(value.folder_id, 'folder')) || value.label_ids?.some(id => !target(id, 'label')))
  const missingAccount = !loading && !loadError && versions.some(value => value.account_id && !account(value.account_id))
  const unavailable = loading || loadError || missingDestination || missingAccount || stale
  const details = (value: RuleCommand, heading?: string) => {
    const owner = value.account_id && account(value.account_id)
    const named = value.new_destination
    return <section>
      {heading && <h4>{heading}</h4>}
      <strong>{value.name}</strong>
      <p>{value.is_active === false ? t.disabled : t.enabled} · {t.priority}: {(value.position ?? 0).toLocaleString(localeTag)}</p>
      <p>{t.account}: {owner ? owner.display_name || owner.email_address : value.account_id ? t.none : t.allAccounts}</p>
      {value.sender_address && <p>{t.sender}: {value.sender_address}</p>}
      {value.sender_domain && <p>{t.domain}: {value.sender_domain}</p>}
      {value.subject_contains && <p>{t.subject}: {value.subject_contains}</p>}
      {value.recipient && <p>{t.recipient}: {value.recipient}</p>}
      {value.folder_id && <p>{t.folder}: {target(value.folder_id, 'folder')?.name}</p>}
      {value.label_ids?.map(id => <p key={id}>{t.label}: {target(id, 'label')?.name}</p>)}
      {named && <><p>{named.kind === 'folder' ? t.folder : t.label}: {named.name}</p>
        <p>{named.kind === 'folder' ? t.createFolderIfMissing : t.createLabelIfMissing}</p></>}
      {value.mark_read && <p>{t.markRead}</p>}
      {value.mark_unread && <p>{t.markUnread}</p>}
      {value.archive && <p>{t.archive}</p>}
      {value.trash && <p>{t.trash}</p>}
      {value.flag && <p>{t.flag}</p>}
      {value.provider_folder && <p>{t.providerFolder}: {value.provider_folder_name || value.provider_folder}</p>}
      {value.provider_label_id && <p>{t.providerLabel}: {value.provider_label_name || value.provider_label_id}</p>}
    </section>
  }
  return <section className="le-confirm le-rule-proposal">
    <div className="le-confirm-head"><h3 className="le-confirm-title">{t.ruleConfirm[action]}</h3><span>{reason}</span></div>
    {loading ? <p role="status">{t.loading}</p> : <div className="le-rule-values">
      {before && details(before, t.ruleBefore)}
      {details(rule, action === 'create' || action === 'delete' ? undefined : t.ruleProposed)}
    </div>}
    {action === 'delete' && <Notice tone="danger">{t.ruleDeleteWarning}</Notice>}
    {loadError && <Notice tone="danger">{t.error}</Notice>}
    {missingDestination && <Notice tone="info">{t.missingDestination}</Notice>}
    {missingAccount && <Notice tone="info">{t.missingAccount}</Notice>}
    {error && <Notice tone="danger">{error}</Notice>}
    <div className="le-confirm-foot">
      <Button variant={action === 'delete' ? 'danger' : 'primary'} disabled={busy || unavailable} onClick={confirm}>{t.ruleAction[action]}</Button>
      <Button variant="ghost" disabled={busy} onClick={cancel}>{texts.controls.cancel}</Button>
    </div>
  </section>
}
