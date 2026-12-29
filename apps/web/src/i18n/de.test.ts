import { expect, test } from 'bun:test'
import { readFileSync } from 'node:fs'
import { join } from 'node:path'
import { settingsViews, source } from '../test/settingsViews'
import { de } from './de'
import { en } from './en'

// Match complete words so that ordinary German words are not rejected as substrings.
const forbidden = /(?:\b(?:OK|Absenden|Account|Postfach|Inbox|Thread|Konversation|Session|Draft|Sync|Synchronisieren|Refresh|Ablegen|Verschieben|Abmelden|Unsubscribe|Hinzufügen|Einloggen|Login|Undo|Zurücknehmen|KI|LLM|Geheimnis|Token|Bot|Agent|Nachricht)\b|Chat-Verlauf|E-Mail\(s\)|Mail\(s\)|\.\.\.|!)/i // i18n-exempt
// English shares the punctuation and jargon rules; words such as „draft“ or „sync“ are ordinary English.
const forbiddenEnglish = /(?:\b(?:OK|LLM|Bot)\b|\b(?:email|mail)\(s\)|\.\.\.|!)/i // i18n-exempt

// „Nachricht“ names the owner's own chat message (a turn), never a mail (DESIGN §2.4, owner decision D9 in #83).
const turnCopy = new Set<unknown>([de.prompts.next, de.prompts.durationNext, de.skills.activeDuration, de.skills.removeSelectionTip, de.errors.chat_invalid])

// Arguments for text functions: one item, several items, and an action name with counts.
const samples: unknown[][] = [[1, 1, 1], [4, 4, 4], ['trash', 1, 4], ['trash', 4]]

/** Every text below `value`; a text function must accept at least one of the samples. */
function texts(value: unknown, path: string): [string, string][] {
  if (typeof value === 'string') return [[path, value]]
  if (typeof value === 'function') {
    const results = samples.flatMap((args) => {
      try { return [value(...args) as unknown] } catch { return [] }
    })
    if (results.length === 0) throw new Error(`${path} accepts none of the sample arguments`)
    return results.flatMap((result) => texts(result, `${path}()`))
  }
  if (value && typeof value === 'object') return Object.entries(value).flatMap(([key, child]) => texts(child, `${path}.${key}`))
  return []
}

test.each([['de', de, forbidden], ['en', en, forbiddenEnglish]] as const)('the %s catalogue text follows the language guide', (_locale, catalogue, rule) => {
  const broken = texts(catalogue, 'catalogue').filter(([, text]) => {
    // Issue #38 explicitly requires this action label; it does not refer to connecting accounts.
    if (text === de.preferences.add) return false
    // Turn copy may say „Nachricht“ but follows every other rule.
    return rule.test(turnCopy.has(text) ? text.replace(/\bNachricht\b/g, '') : text)
  })
  expect(broken).toEqual([])
})

test('only chat-turn copy may say „Nachricht“', () => {
  for (const value of turnCopy) expect(String(value)).toMatch(/\bNachricht\b/)
  expect('Neue Nachricht von Anna').toMatch(forbidden)
})

// Settings pages use the owner's words only: nothing from the code, the platform or a developer's desk (DESIGN §9.7).
const settingsForbidden: [string, RegExp][] = [
  ['an UPPER_SNAKE identifier', /\b[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+\b/],
  ['a snake_case identifier', /\b[a-z][a-z0-9]*(?:_[a-z0-9]+)+\b/],
  ['„Experimentell“', /experiment/i],
  ['platform internals', /studio|workspace/i],
  ['a model name', /\b(?:voxtral|magistral|ministral|codestral|pixtral|devstral)\b|\b(?:medium|large|small)\s?\d/i],
  ['a model ID', /\b(?:mistral|voxtral)-(?:[a-z]+-)*(?:latest|\d)/i],
  ['a test control', /\btest|testen\b/i],
  ['a probe', /probe/i],
  ['debugging', /debug/i],
]

// A settings text that really needs one of these goes here, each with a one-line reason.
const settingsExceptions = new Set<string>([
  // „Test senden“ is the control the owner approved for notifications on this device (#468).
  de.pushSettings.sendTest, en.pushSettings.sendTest,
])

// Every top-level namespace belongs to exactly one of the next two lists.
// The namespaces settings pages take their text from: the wording rules check all their texts.
const settingsNamespaces = [
  'settingsNav', 'settingsUi', 'language', 'chatModel', 'voiceModel', 'voiceSelection', 'speechPace', 'audioSettings',
  'agentAccess', 'mcpAccounts', 'chatAccounts', 'chatApprovals', 'calendarSettings', 'calendar', 'googleCalendarAccount', 'googleTasks', 'chatTasks', 'notesSettings',
  'skills', 'skillSettings', 'preferences', 'preferenceCandidates', 'mailFiling', 'mailSetup', 'mailSetupAutomations', 'mailSetupPreferences', 'prompts', 'controls', 'pushSettings', 'notificationKinds', 'routines',
] as const
// The namespaces of other pages. Those in `settingsKeys` lend settings pages single keys.
const otherNamespaces = [
  'offline', 'push', 'mailShortcuts', 'taskChat', 'tasks', 'skillProposal', 'mailHtml', 'rootScreens', 'shell', 'audio', 'chat',
  'status', 'errors', 'accountCard', 'proposal', 'proposalErrors', 'assistant', 'inbox', 'mail', 'accounts', 'notifications', 'quickActions', 'date',
] as const
// Settings pages take only some keys from these shared namespaces: list every key a settings view renders,
// also one it reaches through a helper or an alias. Direct `texts.<namespace>.<key>` uses are checked below.
const settingsKeys = [
  ['accounts', /^connect$/],
  ['audio', /^checkedLanguages$/],
  ['chat', /^(?:model|noMailModels$|retry$)/],
  ['date', /^(?:today|yesterday)$/],
  ['errors', /^(?:audio_|caller_identity|calendar_|chat_settings|google_|mcp_|model_unknown|model_catalog|preference|prompt|provider_p|push_|request_failed|settings_unavailable|skill|ui_settings)/],
  ['shell', /^close$/],
  ['skillProposal', /^(?:kinds|toolNames)$/],
  ['taskChat', /^accountLoading$/],
  ['tasks', /^(?:allSources|loading|retry|unlinked)$/],
] as const

function settingsTexts(catalogue: typeof de | typeof en): [string, string][] {
  return [
    ...settingsNamespaces.flatMap((name) => texts(catalogue[name], name)),
    ...settingsKeys.flatMap(([name, keys]) => Object.entries(catalogue[name]).filter(([key]) => keys.test(key)).flatMap(([key, value]) => texts(value, `${name}.${key}`))),
  ]
}

function broken(text: string): string[] {
  return settingsForbidden.filter(([, rule]) => rule.test(text)).map(([reason]) => reason)
}

test.each([['de', de], ['en', en]] as const)('every %s namespace is classified as settings or other text', (_locale, catalogue) => {
  expect(Object.keys(catalogue).sort()).toEqual([...settingsNamespaces, ...otherNamespaces].sort())
})

test.each([['de', de], ['en', en]] as const)('the %s settings text holds no developer wording', (_locale, catalogue) => {
  const found = settingsTexts(catalogue)
    .filter(([, text]) => !settingsExceptions.has(text))
    .flatMap(([path, text]) => broken(text).map((reason) => `${path}: ${reason} in „${text}“`))
  expect(found).toEqual([])
})

test('every shared key a settings view names is linted', () => {
  const shared = new RegExp(`\\btexts\\.(${otherNamespaces.join('|')})\\.(\\w+)`, 'g')
  const missing = settingsViews().flatMap((file) => [...readFileSync(join(source, file), 'utf8').matchAll(shared)]
    .filter(([, name, key]) => !settingsKeys.some(([listed, keys]) => listed === name && keys.test(key!)))
    .map(([use]) => `${file}: ${use}`))
  expect(missing).toEqual([])
})

test('the settings rules reject developer wording', () => {
  for (const text of ['AUDIO_X fehlt', 'Experimentell: schneller vorlesen', 'liam_mail_read', 'Voxtral', 'Mistral Medium 3', 'mistral-small-latest', 'In Studio fehlt eine Angabe', 'Apple Kurzbefehle testen', 'Audio-Geräteprobe']) {
    expect(broken(text)).not.toEqual([])
  }
  expect(broken('Wähle eine Stimme für jede Sprache.')).toEqual([])
  // Every listed exception still has a text that needs it.
  const used = new Set([...settingsTexts(de), ...settingsTexts(en)].map(([, text]) => text))
  for (const text of settingsExceptions) expect(used).toContain(text)
})
