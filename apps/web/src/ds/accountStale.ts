// i18n-exempt: account states.
const DAY = 86_400_000

/** An account that counts as fine but has not been fetched for more than a day. */
export const staleAccount = (account: { state: string; last_sync_at?: string | null }, now = Date.now()) =>
  account.state === 'ok' && Boolean(account.last_sync_at) && now - Date.parse(account.last_sync_at!) > DAY
