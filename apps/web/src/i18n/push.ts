import { plural } from './numbers'

// The service worker ships just the copy of a push notification. A message names a kind and how
// many unread entries of that kind exist. A name arrives only on a device whose owner turned on
// details for its lock screen, and only for a single entry.
export const push = {
  de: {
    title: 'liam-e',
    kinds: {
      account_auth_expired: (count: number, subject: string | null) => count === 1 && subject
        ? `Für „${subject}“ ist eine neue Anmeldung nötig.`
        : plural(count, { one: 'Für ein Konto ist eine neue Anmeldung nötig.', other: 'Für # Konten ist eine neue Anmeldung nötig.' }, 'de'),
      test: () => 'So sieht eine Benachrichtigung von liam-e aus.',
      unknown: (count: number) => plural(count, { one: 'Es gibt etwas Neues.', other: 'Es gibt # neue Benachrichtigungen.' }, 'de'),
    },
  },
  en: {
    title: 'liam-e',
    kinds: {
      account_auth_expired: (count: number, subject: string | null) => count === 1 && subject
        ? `“${subject}” needs a new sign-in.`
        : plural(count, { one: 'An account needs a new sign-in.', other: '# accounts need a new sign-in.' }, 'en'),
      test: () => 'This is what a notification from liam-e looks like.',
      unknown: (count: number) => plural(count, { one: 'Something new happened.', other: 'There are # new notifications.' }, 'en'),
    },
  },
}
