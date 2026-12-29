// i18n-exempt: API states, query key and design system classes.
import { useQuery } from '@tanstack/react-query'
import { mailMessageQuoteImages } from '../api/generated/sdk.gen'
import type { SendDraft } from '../api/generated/types.gen'
import { unwrap } from '../api/unwrap'
import { useI18n } from '../i18n/I18n'

function ImageCheck({ messageId, revision, proposalId }: { messageId: string; revision: string; proposalId?: string }) {
  const { texts } = useI18n()
  const check = useQuery({
    queryKey: ['quote-images', messageId, revision, proposalId],
    queryFn: ({ signal }) => unwrap(mailMessageQuoteImages({
      path: { message_id: messageId }, query: { revision, proposal_id: proposalId }, signal, throwOnError: true,
    })),
    retry: false, refetchOnWindowFocus: false, refetchOnReconnect: false, gcTime: 0,
  })
  const status = check.isPending ? 'checking' : check.data ?? 'unknown'
  const hints = {
    ...texts.controls.quoteImages,
    checked: '',
    credentials_invalid: texts.errors.auth_expired,
    host_not_allowed: texts.errors.host_not_allowed,
    provider_rate_limited: texts.errors.provider_rate_limited,
    provider_timeout: texts.proposalErrors.provider_timeout,
    quote_read_failed: texts.proposalErrors.quote_read_failed,
  }
  return <span role="status"> {hints[status]}</span>
}

export function QuotePreview({ quote, format = 'plain', forward, messageId, revision, proposalId, excluded }: {
  quote: string
  format: SendDraft['quote_format']
  forward?: boolean
  messageId: string | null
  revision?: string | null
  proposalId?: string
  excluded?: boolean
}) {
  const { texts } = useI18n()
  const label = forward ? texts.controls.forwarded : texts.controls.quoted
  return <figure className="le-confirm-quote">
    <figcaption className="le-hint">{label}<br />{texts.controls.quoteFormat[format]}
      {format !== 'plain' && <>
        {messageId && revision && <ImageCheck messageId={messageId} revision={revision} proposalId={proposalId} />}
        {excluded && <> {texts.controls.quoteImages.excluded}</>}
      </>}
    </figcaption>
    <blockquote tabIndex={0} aria-label={label}>{quote}</blockquote>
  </figure>
}
