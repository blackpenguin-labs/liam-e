import type { SendDraft } from '../api/generated/types.gen'
import { useI18n } from '../i18n/I18n'

export function QuotePreview({ quote, format = 'plain', forward }: {
  quote: string
  format: SendDraft['quote_format']
  forward?: boolean
}) {
  const { texts } = useI18n()
  const label = forward ? texts.controls.forwarded : texts.controls.quoted
  return <figure className="le-confirm-quote">
    <figcaption className="le-hint">{label}<br />{texts.controls.quoteFormat[format]}</figcaption>
    <blockquote tabIndex={0} aria-label={label}>{quote}</blockquote>
  </figure>
}
