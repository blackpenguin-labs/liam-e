import { useMutation, useQueryClient } from '@tanstack/react-query'
import { mailAccountUpdate } from '../api/generated/sdk.gen'
import type { AccountOut, BackfillChoice } from '../api/generated/types.gen'
import { accountsQuery } from '../api/queries'
import { apiErrorMessage, unwrap } from '../api/unwrap'
import { Chip, Icon, Menu, Notice, Switch } from '../ds'
import { useI18n } from '../i18n/I18n'

const spans: BackfillChoice['span'][] = [null, '30d', '90d', '1y', '5y', 'all'] // i18n-exempt

export function AccountBackfill({ account }: { account: AccountOut }) {
  const { texts } = useI18n()
  const t = texts.accounts.history
  const client = useQueryClient()
  const save = useMutation({
    mutationFn: (backfill: BackfillChoice) => unwrap(mailAccountUpdate({
      path: { account_id: account.id }, body: { backfill }, throwOnError: true,
    })),
    onSuccess: async updated => {
      const { queryKey } = accountsQuery()
      await client.cancelQueries({ queryKey })
      client.setQueryData(queryKey, current => current?.map(row =>
        row.id === account.id ? { ...row, backfill: updated.backfill } : row))
    },
  })

  const choice = account.backfill
  if (!choice) {
    // Chat access and import use the same Gmail connector verification.
    const awaitingVerification = account.chat_eligibility === 'awaiting_verification'
      && (account.provider === 'gmail' || account.provider === 'google_mail') // i18n-exempt
    return <div className="le-account-history small le-muted">
      {awaitingVerification ? t.awaitingVerification : texts.errors.backfill_unavailable}
    </div>
  }
  if (!choice.default_days) return <div className="le-account-history small le-muted">{t.off}</div>

  const title = account.display_name || account.email_address
  const label = (span: BackfillChoice['span']) => span === null ? t.defaultSpan(choice.default_days) : t.spans[span]
  return <div className="le-account-history">
    <Switch label={t.label} name={t.forAccount(title)} checked={choice.enabled} disabled={save.isPending}
      busy={save.isPending} description={t.hint} onChange={enabled => save.mutate({ enabled, span: choice.span })} />
    <div className="le-history-span">
      <span className="small le-muted">{t.range}</span>
      <Menu label={t.rangeFor(title)} trigger={props => <Chip {...props} disabled={save.isPending}
        aria-label={t.selected(title, label(choice.span))}>{label(choice.span)}<Icon name="chevron-down" size="sm" /></Chip>}
        items={spans.map(span => ({
          label: label(span), checked: choice.span === span,
          onSelect: () => { if (span !== choice.span) save.mutate({ enabled: choice.enabled, span }) },
        }))} />
    </div>
    {save.isError && <Notice tone="danger">{apiErrorMessage(save.error, texts, t.failed)}</Notice>}
  </div>
}
