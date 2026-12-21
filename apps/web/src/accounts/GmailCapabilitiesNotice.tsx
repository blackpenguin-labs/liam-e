// i18n-exempt: CSS classes.
import type { AccountOut } from '../api/generated/types.gen'
import { Notice } from '../ds/Notice'
import { useI18n } from '../i18n/I18n'

// Before connecting, the limits stand open as a notice; a paused permission asks for action.
export function GmailCapabilitiesNotice({ account, retry }: { account?: AccountOut; retry?: () => void }) {
  const { texts } = useI18n()
  if (account?.provider_actions_blocked) {
    return <Notice tone="info" action={retry ? { label: texts.accounts.gmailRetryActions, onClick: retry } : undefined}>{texts.accounts.gmailReauth}</Notice>
  }
  return <Notice tone="info"><span>{texts.accounts.gmailCapabilitiesAvailable}<br />
    {texts.accounts.gmailCapabilitiesPending}<br />
    {texts.accounts.gmailCapabilitiesUnavailable}</span></Notice>
}
