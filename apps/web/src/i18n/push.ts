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
      // `items` is how many mails or tasks a single entry reports; several entries lead to the list.
      important_mail: (count: number, subject: string | null, items: number | null) => count === 1
        ? `${plural(items ?? 1, { one: '# wichtige Mail', other: '# wichtige Mails' }, 'de')}${subject ? ` in „${subject}“` : ''}.`
        : plural(count, { one: 'Es gibt wichtige Mails.', other: 'Es gibt # Meldungen zu wichtigen Mails.' }, 'de'),
      due_tasks: (count: number, _subject: string | null, items: number | null) => count === 1
        ? plural(items ?? 1, { one: '# Aufgabe ist fällig oder überfällig.', other: '# Aufgaben sind fällig oder überfällig.' }, 'de')
        : plural(count, { one: 'Es gibt fällige Aufgaben.', other: 'Es gibt # Meldungen zu fälligen Aufgaben.' }, 'de'),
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
      important_mail: (count: number, subject: string | null, items: number | null) => count === 1
        ? `${plural(items ?? 1, { one: '# important email', other: '# important emails' }, 'en')}${subject ? ` in “${subject}”` : ''}.`
        : plural(count, { one: 'There is important mail.', other: 'There are # notifications about important mail.' }, 'en'),
      due_tasks: (count: number, _subject: string | null, items: number | null) => count === 1
        ? plural(items ?? 1, { one: '# task is due or overdue.', other: '# tasks are due or overdue.' }, 'en')
        : plural(count, { one: 'There are tasks due.', other: 'There are # notifications about due tasks.' }, 'en'),
      test: () => 'This is what a notification from liam-e looks like.',
      unknown: (count: number) => plural(count, { one: 'Something new happened.', other: 'There are # new notifications.' }, 'en'),
    },
  },
}
