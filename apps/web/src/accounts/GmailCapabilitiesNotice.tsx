// i18n-exempt: CSS classes.
import type { AccountOut } from '../api/generated/types.gen'
import { Notice } from '../ds/Notice'
import { useI18n } from '../i18n/I18n'

function GmailCapabilities({ account }: { account?: AccountOut }) {
  const { texts } = useI18n()
  const verified = account?.action_capabilities?.mark_read
  return <span>{texts.accounts.gmailCapabilitiesAvailable}<br />
    {verified ? texts.accounts.gmailCapabilitiesVerified : texts.accounts.gmailCapabilitiesPending}<br />
    {texts.accounts.gmailCapabilitiesUnavailable}</span>
}

// Before connecting, the limits stand open as a notice; a paused permission asks for action.
export function GmailCapabilitiesNotice({ account, retry }: { account?: AccountOut; retry?: () => void }) {
  const { texts } = useI18n()
  if (account?.provider_actions_blocked) {
    return <Notice tone="info" action={retry ? { label: texts.accounts.gmailRetryActions, onClick: retry } : undefined}>{texts.accounts.gmailReauth}</Notice>
  }
  return <Notice tone="info"><GmailCapabilities account={account} /></Notice>
}

// On a connected account the same limits wait in a closed disclosure inside its row.
export function GmailLimits({ account }: { account: AccountOut }) {
  const { texts } = useI18n()
  return <details className="le-account-limits"><summary>{texts.accounts.gmailLimits}</summary><p className="small"><GmailCapabilities account={account} /></p></details>
}
