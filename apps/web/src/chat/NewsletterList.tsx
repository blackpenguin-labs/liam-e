import type { AccountSummaryOut, NewsletterView } from '../api/generated/types.gen'
import { Chip } from '../ds'
import { useI18n } from '../i18n/I18n'

type Props = {
  rows: NewsletterView[]
  accounts: AccountSummaryOut[]
  onRequest?: (text: string, messageId: string) => void
}

export function NewsletterList({ rows, accounts, onRequest }: Props) {
  const { texts } = useI18n()
  const t = texts.proposal.newsletter
  return <ul className="le-newsletters">{rows.map(row => {
    const account = accounts.find(item => item.id === row.account_id)
    if (!account) return null
    const id = row.message_id
    return <li key={row.account_id + '|' + row.address}>
      <strong>{row.address}</strong>
      <p className="le-hint">{account.display_name || account.email_address} · {t[row.outcome ?? 'none']}</p>
      {row.still_sending && <strong>{t.stillSending}</strong>}
      {row.still_sending && id && onRequest && <div className="le-chat-suggestions">
        {row.can_retry && <Chip onClick={() => onRequest(t.retryPrompt, id)}>{t.retry}</Chip>}
        <Chip onClick={() => onRequest(t.rulePrompt, id)}>{t.rule}</Chip>
      </div>}
    </li>
  })}</ul>
}
