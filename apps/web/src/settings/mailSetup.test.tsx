// i18n-exempt: API paths and synthetic fixtures.
import { afterEach, expect, test } from 'bun:test'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { createMemoryHistory, createRootRoute, createRouter, RouterProvider } from '@tanstack/react-router'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { client as api } from '../api/generated/client.gen'
import type { MailSetup as SetupResponse, SetupSuggestions, SetupTopics } from '../api/generated/types.gen'
import { I18nProvider } from '../i18n/I18n'
import { en } from '../i18n/en'
import { de } from '../i18n/de'
import { MailSetup } from './MailSetup'

const originalFetch = globalThis.fetch, originalConfig = api.getConfig()
afterEach(() => { cleanup(); globalThis.fetch = originalFetch; api.setConfig(originalConfig) })

const fixture: SetupResponse = {
  accounts: [{ id: 'one', name: 'Work', count: 7, has_sent_mail: true }, { id: 'empty', name: 'Empty', count: 0, has_sent_mail: false }],
  destinations: [
    { kind: 'folder', name: 'example.org', reason: 'sender_domain', count: 4 },
    { kind: 'label', name: 'Newsletter', reason: 'newsletter', count: 2 },
    { kind: 'label', name: 'Travel', reason: 'provider_label', count: 1 },
  ],
  rules: [
    { name: 'example.org', condition: 'sender_domain', value: 'example.org', count: 4,
      target: { kind: 'folder', name: 'example.org', existing_id: null } },
    { name: 'Newsletter', condition: 'newsletter', value: '', count: 2,
      target: { kind: 'label', name: 'Newsletter', existing_id: null } },
  ],
}

const analysisPath = '/api/v1/settings/setup/preferences'
const topicsPath = '/api/v1/settings/setup/topics'
const automationsPath = '/api/v1/settings/setup/skills-routines'
const preferencesPath = '/api/v1/preferences'
const skillsPath = '/api/v1/skills'
const skillToolsPath = '/api/v1/skills/tools'
const routinesPath = '/api/v1/routines'
const existing = { id: 'existing', scope: 'one', key: 'signature', value: 'Regards\nAlex\nExample', status: 'active' }

function open(locale: 'de' | 'en', post: (path: string, body: Record<string, unknown>) => Response,
  initial = [existing], accounts = fixture.accounts, analyse = () => Response.json(fixture)) {
  api.setConfig({ baseUrl: 'https://api.example.test' })
  const methods: string[] = []
  const writes: [string, Record<string, unknown>][] = []
  const preferences = [...initial]
  globalThis.fetch = (async (input, init) => {
    const request = input instanceof Request ? input : new Request(input, init)
    const url = new URL(request.url)
    methods.push(`${request.method} ${url.pathname}${url.search}`)
    if (request.method === 'GET') {
      if (url.pathname === preferencesPath) return Response.json(preferences)
      if (url.pathname === skillToolsPath) return Response.json([
        { name: 'search_messages', kind: 'read', description: 'Search mail', skill_only: false, authorable: true },
        { name: 'get_message', kind: 'read', description: 'Read mail', skill_only: false, authorable: true },
        { name: 'show_mails', kind: 'ui', description: 'Show mails', skill_only: false, authorable: true },
      ])
      if (url.pathname === '/api/v1/settings') return Response.json({ personalization: {
        recipient: { id: 'mistral', provider: 'mistral' }, use_preferences: false, suggest_preferences: false, version: 1,
      } })
      return url.searchParams.has('analyse') ? analyse() : Response.json({ accounts, destinations: [], rules: [] })
    }
    const body = await request.json() as Record<string, unknown>
    writes.push([url.pathname, body])
    const response = post(url.pathname, body)
    if (url.pathname === preferencesPath && response.ok) preferences.push(await response.clone().json())
    return response
  }) as typeof fetch
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const router = createRouter({ routeTree: createRootRoute({ component: MailSetup }), history: createMemoryHistory() })
  render(<QueryClientProvider client={client}><I18nProvider locale={locale}><RouterProvider router={router} /></I18nProvider></QueryClientProvider>)
  return { methods, writes }
}

test.each([['de', de], ['en', en]] as const)('opens read-only and creates exactly the selection with edited names (%s)', async (locale, texts) => {
  const t = texts.mailSetup
  const folders = '/api/v1/mail/folders', rules = '/api/v1/mail/rules'
  const { methods, writes } = open(locale, path => Response.json({ id: path === folders ? 'new-folder' : 'new-rule' }))
  await screen.findByText(t.member('Work', t.count(7)))
  expect(screen.getByText(t.member('Empty', t.count(0)))).toBeTruthy()
  expect(methods.sort()).toEqual(['GET /api/v1/preferences', 'GET /api/v1/settings', 'GET /api/v1/settings/setup'])
  expect(screen.queryAllByRole('checkbox')).toHaveLength(0)
  fireEvent.click(screen.getByRole('button', { name: t.analyse }))
  expect(await screen.findAllByText(t.sender_domain(t.count(4), 'example.org'))).toHaveLength(2)
  expect(writes).toEqual([])
  const checks = screen.getAllByRole<HTMLInputElement>('checkbox')
  expect(checks).toHaveLength(5)
  expect(checks.every(check => !check.checked)).toBe(true)
  const folder = screen.getByRole<HTMLInputElement>('checkbox', { name: t.select(texts.mailFiling.folder, 'example.org') })
  const rule = screen.getByRole<HTMLInputElement>('checkbox', { name: t.select(t.rule, 'example.org') })
  fireEvent.click(rule)
  expect(folder.checked).toBe(true)
  fireEvent.click(folder)
  expect(rule.checked).toBe(false)
  fireEvent.click(rule)
  fireEvent.change(screen.getByRole('textbox', { name: t.name(texts.mailFiling.folder, 'example.org') }), { target: { value: 'Projects' } })
  fireEvent.change(screen.getByRole('textbox', { name: t.name(t.rule, 'example.org') }), { target: { value: 'File projects' } })
  expect(screen.getByText(t.target(texts.mailFiling.folder, 'Projects'), { exact: false })).toBeTruthy()
  fireEvent.click(screen.getByRole('button', { name: t.create }))
  await waitFor(() => expect(screen.getAllByText(t.created)).toHaveLength(2))
  expect(writes).toEqual([
    [folders, { name: 'Projects', kind: 'folder' }],
    [rules, { name: 'File projects', sender_domain: ['example.org'], folder_id: 'new-folder' }],
  ])
})

test.each([['de', de], ['en', en]] as const)('reports an unavailable filing analysis and allows retry (%s)', async (locale, texts) => {
  const t = texts.mailSetup
  let unavailable = false
  const { writes } = open(locale, () => { throw new Error('unexpected write') }, [], fixture.accounts,
    () => unavailable ? Response.json({ detail: 'mail_setup_unavailable' }, { status: 503 }) : Response.json(fixture))
  await screen.findByText(t.member('Work', t.count(7)))
  fireEvent.click(screen.getByRole('button', { name: t.analyse }))
  const rule = t.select(t.rule, 'Newsletter')
  await screen.findByRole('checkbox', { name: rule })

  unavailable = true
  fireEvent.click(screen.getByRole('button', { name: t.analyse }))
  await screen.findByText(t.analysisError)
  expect(screen.queryByRole('checkbox', { name: rule })).toBeNull()

  unavailable = false
  fireEvent.click(screen.getByRole('button', { name: t.analyse }))
  await screen.findByRole('checkbox', { name: rule })
  expect(screen.queryByText(t.analysisError)).toBeNull()
  expect(writes).toEqual([])
})

const style = {
  accounts: [
    { account_id: 'one', sample: 'ready', suggestions: [
      { key: 'salutation', value: 'Hello,', source_message_id: 'sent-one' },
      { key: 'signature', value: 'Cheers\nAlex', source_message_id: 'sent-one' },
    ] },
    { account_id: 'empty', sample: 'empty', suggestions: [] },
  ],
  answer_length: 'short',
}

test.each([['de', de], ['en', en]] as const)('names the recipient, then saves only checked and edited values (%s)', async (locale, texts) => {
  const t = texts.mailSetupPreferences, p = texts.preferences
  const { writes } = open(locale, (path, body) => path === analysisPath
    ? Response.json(style) : Response.json({ ...body, id: 'created', status: 'active' }))
  await screen.findByText(t.transfer(p.recipientMistral))
  expect(await screen.findByText(t.empty('Empty'))).toBeTruthy()
  expect(await screen.findByText(existing.value.replaceAll('\n', ' '))).toBeTruthy()
  expect(screen.getByRole('link', { name: t.settings }).getAttribute('href')).toBe('/settings/preferences')
  expect(writes).toEqual([])

  const analyse = screen.getByRole('button', { name: t.analyse })
  await waitFor(() => expect(analyse).toHaveProperty('disabled', false))
  fireEvent.click(analyse)
  const label = t.field(p.keys.salutation, 'Work')
  const greeting = await screen.findByRole<HTMLInputElement>('checkbox', { name: t.select(label) })
  const length = screen.getByRole<HTMLInputElement>('checkbox', { name: t.select(t.field(p.keys.answer_length, p.global)) })
  expect(greeting.checked).toBe(false)
  expect(length.checked).toBe(false)
  expect(screen.queryByRole('textbox', { name: t.field(p.keys.signature, 'Work') })).toBeNull()
  expect(screen.getByRole('link', { name: t.sourceFor(label) }).getAttribute('href')).toBe('/mail/sent-one')
  expect(writes).toEqual([[analysisPath, { recipient: 'mistral' }]])
  fireEvent.change(screen.getByRole('textbox', { name: label }), { target: { value: 'Hello everyone,' } })
  fireEvent.click(greeting)
  fireEvent.click(screen.getByRole('button', { name: t.save }))
  await screen.findByText(t.saved(1))
  expect(screen.getByText('Hello everyone,')).toBeTruthy()
  expect(writes).toEqual([
    [analysisPath, { recipient: 'mistral' }],
    [preferencesPath, { key: 'salutation', scope: 'one', value: 'Hello everyone,' }],
  ])
})

test('a failed model request leaves filing analysis and previously saved preferences available', async () => {
  const { writes } = open('en', () => Response.json({}, { status: 504 }))
  const t = en.mailSetupPreferences, filing = en.mailSetup
  await screen.findByText(t.transfer(en.preferences.recipientMistral))
  const analyse = screen.getByRole('button', { name: t.analyse })
  await waitFor(() => expect(analyse).toHaveProperty('disabled', false))
  fireEvent.click(analyse)
  await screen.findByText(t.analysisError)
  expect(await screen.findByText(existing.value.replaceAll('\n', ' '))).toBeTruthy()
  fireEvent.click(screen.getByRole('button', { name: filing.analyse }))
  expect(await screen.findAllByText(filing.sender_domain(filing.count(4), 'example.org'))).toHaveLength(2)
  expect(writes).toEqual([[analysisPath, { recipient: 'mistral' }]])
})

test('a failed retry hides the previous no-suggestions notice', async () => {
  const t = en.mailSetupPreferences
  let attempts = 0
  open('en', () => ++attempts === 1 ? Response.json({
    accounts: style.accounts.map(account => ({ ...account, suggestions: [] })), answer_length: null,
  }) : Response.json({}, { status: 504 }))
  const analyse = await screen.findByRole('button', { name: t.analyse })
  await waitFor(() => expect(analyse).toHaveProperty('disabled', false))
  fireEvent.click(analyse)
  await screen.findByText(t.noSuggestions)
  await waitFor(() => expect(analyse).toHaveProperty('disabled', false))
  fireEvent.click(analyse)
  await screen.findByText(t.analysisError)
  expect(screen.queryByText(t.noSuggestions)).toBeNull()
})

test.each([['de', de], ['en', en]] as const)('a missing account has an unknown result until a later analysis reports it (%s)', async (locale, texts) => {
  const t = texts.mailSetupPreferences
  const accounts = [...fixture.accounts, { id: 'later', name: 'Club', count: 4, has_sent_mail: true }]
  let includeAccount = false
  open(locale, () => Response.json(includeAccount ? {
    ...style, accounts: [...style.accounts, { account_id: 'later', sample: 'unusable', suggestions: [] }],
  } : style), [existing], accounts)
  const analyse = await screen.findByRole('button', { name: t.analyse })
  await waitFor(() => expect(analyse).toHaveProperty('disabled', false))
  fireEvent.click(analyse)
  await screen.findByText(t.unknown('Club'))
  expect(screen.getByText(t.empty('Empty'))).toBeTruthy()
  expect(screen.getByRole('textbox', { name: t.field(texts.preferences.keys.salutation, 'Work') })).toBeTruthy()

  includeAccount = true
  fireEvent.click(screen.getByRole('button', { name: t.analyse }))
  await screen.findByText(t.unusable('Club'))
  expect(screen.queryByText(t.unknown('Club'))).toBeNull()
})

test('a partial save retries only the selected preference still missing', async () => {
  const t = en.mailSetupPreferences
  let reject = true
  const { writes } = open('en', (path, body) => {
    if (path === analysisPath) return Response.json(style)
    if (body.key === 'signature' && reject) return Response.json({}, { status: 409 })
    return Response.json({ ...body, id: body.key, status: 'active' })
  }, [])
  const analyse = await screen.findByRole('button', { name: t.analyse })
  await waitFor(() => expect(analyse).toHaveProperty('disabled', false))
  fireEvent.click(analyse)
  fireEvent.click(await screen.findByRole('checkbox', { name: t.select(t.field(en.preferences.keys.salutation, 'Work')) }))
  const signature = t.field(en.preferences.keys.signature, 'Work')
  fireEvent.click(screen.getByRole('checkbox', { name: t.select(signature) }))
  fireEvent.click(screen.getByRole('button', { name: t.save }))
  await screen.findByText(t.saveError)
  expect(screen.getByText('Hello,')).toBeTruthy()
  await waitFor(() => expect(screen.getByRole('button', { name: t.save })).toHaveProperty('disabled', false))
  reject = false
  fireEvent.click(screen.getByRole('button', { name: t.save }))
  await waitFor(() => expect(screen.queryByRole('textbox', { name: signature })).toBeNull())
  expect(writes.filter(([path]) => path === preferencesPath).map(([, body]) => body.key))
    .toEqual(['salutation', 'signature', 'signature'])
})

test('reports individual failures, skips a dependent rule, and retries with the corrected destination', async () => {
  const t = en.mailSetup
  const { writes } = open('en', (_path, body) => body.name === 'Newsletter'
    ? Response.json({ detail: { code: 'folder_exists' } }, { status: 409 })
    : Response.json({ id: `created-${body.name}` }))
  await screen.findByText(t.member('Work', t.count(7)))
  fireEvent.click(screen.getByRole('button', { name: t.analyse }))
  fireEvent.click(await screen.findByRole('checkbox', { name: t.select(t.rule, 'Newsletter') }))
  fireEvent.click(screen.getByRole('checkbox', { name: t.select(en.mailFiling.label, 'Travel') }))
  fireEvent.change(screen.getByRole('textbox', { name: t.name(en.mailFiling.label, 'Travel') }), { target: { value: 'Trips' } })
  fireEvent.click(screen.getByRole('button', { name: t.create }))
  await screen.findByText(t.missingTarget)
  expect(screen.getByText(en.mailFiling.destinationExists)).toBeTruthy()
  expect(screen.getByText(t.created)).toBeTruthy()
  expect(writes.map(([, body]) => body.name)).toEqual(['Newsletter', 'Trips'])

  fireEvent.change(screen.getByRole('textbox', { name: t.name(en.mailFiling.label, 'Newsletter') }), { target: { value: 'Subscriptions' } })
  fireEvent.change(screen.getByRole('textbox', { name: t.name(t.rule, 'Newsletter') }), { target: { value: 'Tag newsletters' } })
  fireEvent.click(screen.getByRole('button', { name: t.create }))
  await waitFor(() => expect(screen.getAllByText(t.created)).toHaveLength(3))
  expect(writes.slice(2)).toEqual([
    ['/api/v1/mail/folders', { name: 'Subscriptions', kind: 'label' }],
    ['/api/v1/mail/rules', { name: 'Tag newsletters', newsletter: true, label_ids: ['created-Subscriptions'] }],
  ])
  fireEvent.click(screen.getByRole('button', { name: t.analyse }))
  await screen.findByRole('checkbox', { name: t.select(en.mailFiling.folder, 'example.org') })
  expect(screen.queryByRole('checkbox', { name: t.select(en.mailFiling.label, 'Travel') })).toBeNull()
})

const topicFixture: SetupTopics = { topics: [
  { name: 'Trips', target: { kind: 'folder', name: 'Trips', existing_id: null }, reason: 'Travel bookings',
    senders: ['x@gmail.com', 'rail@example.org'], count: 6 },
  { name: 'Receipts', target: { kind: 'label', name: 'Receipts', existing_id: 'receipts' }, reason: 'Purchase receipts',
    senders: ['shop@example.test'], count: 2 },
] }

test.each([['de', de], ['en', en]] as const)('shows the transfer notice and saves only the checked, renamed topic (%s)', async (locale, texts) => {
  const t = texts.mailSetup
  const { writes } = open(locale, path => {
    if (path === topicsPath) return Response.json(topicFixture)
    return Response.json({ id: path.endsWith('/folders') ? 'new-folder' : 'new-rule' })
  })
  await screen.findByText(t.topicsTransfer(texts.preferences.recipientMistral))
  expect(writes).toEqual([])
  fireEvent.click(screen.getByRole('button', { name: t.topicsAnalyse }))
  expect(await screen.findByText('Travel bookings')).toBeTruthy()
  expect(screen.getByText(t.topicMatches(t.count(6), 'x@gmail.com, rail@example.org'))).toBeTruthy()
  expect(writes).toEqual([[topicsPath, { recipient: 'mistral', locale }]])
  expect(screen.getByRole<HTMLButtonElement>('button', { name: t.create }).disabled).toBe(true)
  expect(screen.getByRole<HTMLInputElement>('checkbox', { name: t.topicSelect('Receipts') }).checked).toBe(false)
  fireEvent.click(screen.getByRole('checkbox', { name: t.topicSelect('Trips') }))
  fireEvent.change(screen.getByRole('textbox', { name: t.topicName('Trips') }), { target: { value: 'Transport' } })
  fireEvent.click(screen.getByRole('button', { name: t.create }))
  await screen.findByText(t.created)
  expect(writes.slice(1)).toEqual([
    ['/api/v1/mail/folders', { name: 'Transport', kind: 'folder' }],
    ['/api/v1/mail/rules', { name: 'Transport', sender_address: ['x@gmail.com', 'rail@example.org'], folder_id: 'new-folder' }],
  ])
})

test('a topic analysis failure keeps edited counted suggestions and a retry can reuse a destination', async () => {
  const t = en.mailSetup
  let attempts = 0
  const { writes } = open('en', path => path !== topicsPath ? Response.json({ id: 'new-rule' })
    : ++attempts === 1 ? Response.json({ detail: 'mail_setup_topics_unavailable' }, { status: 503 })
    : Response.json(topicFixture))
  await screen.findByText(t.topicsTransfer(en.preferences.recipientMistral))
  fireEvent.click(screen.getByRole('button', { name: t.analyse }))
  const counted = await screen.findByRole<HTMLInputElement>('textbox', { name: t.name(t.rule, 'example.org') })
  fireEvent.change(counted, { target: { value: 'Projects' } })
  fireEvent.click(screen.getByRole('button', { name: t.topicsAnalyse }))
  await screen.findByText(t.topicsError)
  expect(counted.value).toBe('Projects')
  fireEvent.click(screen.getByRole('button', { name: t.topicsAnalyse }))
  fireEvent.click(await screen.findByRole('checkbox', { name: t.topicSelect('Receipts') }))
  expect(screen.getByText(t.target(en.mailFiling.label, 'Receipts'))).toBeTruthy()
  fireEvent.click(screen.getByRole('button', { name: t.create }))
  await screen.findByText(t.created)
  expect(writes.slice(2)).toEqual([
    ['/api/v1/mail/rules', { name: 'Receipts', sender_address: ['shop@example.test'], label_ids: ['receipts'] }],
  ])
})

test('competing counted and topic rules cannot both be selected for a sender', async () => {
  const t = en.mailSetup
  open('en', () => Response.json(topicFixture))
  await screen.findByText(t.topicsTransfer(en.preferences.recipientMistral))
  fireEvent.click(screen.getByRole('button', { name: t.analyse }))
  const counted = await screen.findByRole<HTMLInputElement>('checkbox', { name: t.select(t.rule, 'example.org') })
  fireEvent.click(screen.getByRole('button', { name: t.topicsAnalyse }))
  const topic = await screen.findByRole<HTMLInputElement>('checkbox', { name: t.topicSelect('Trips') })
  fireEvent.click(counted)
  expect(topic.disabled).toBe(true)
  fireEvent.click(counted)
  expect(topic.disabled).toBe(false)
  fireEvent.click(topic)
  expect(counted.disabled).toBe(true)
})

test('retrying a rejected topic rule reuses its confirmed destination', async () => {
  const t = en.mailSetup
  let attempts = 0
  const { writes } = open('en', path => {
    if (path === topicsPath) return Response.json(topicFixture)
    if (path.endsWith('/folders')) return Response.json({ id: 'trip-folder' })
    if (++attempts === 1) return Response.json({ detail: 'rule_invalid' }, { status: 422 })
    return Response.json({ id: 'trip-rule' })
  })
  await screen.findByText(t.topicsTransfer(en.preferences.recipientMistral))
  fireEvent.click(screen.getByRole('button', { name: t.topicsAnalyse }))
  fireEvent.click(await screen.findByRole('checkbox', { name: t.topicSelect('Trips') }))
  fireEvent.click(screen.getByRole('button', { name: t.create }))
  await screen.findByText(t.rejected)
  expect(screen.getByText(t.target(en.mailFiling.folder, 'Trips'))).toBeTruthy()
  fireEvent.change(screen.getByRole('textbox', { name: t.topicName('Trips') }), { target: { value: 'File travel mail' } })
  fireEvent.click(screen.getByRole('button', { name: t.create }))
  await screen.findByText(t.created)
  expect(writes.filter(([path]) => path.endsWith('/folders'))).toHaveLength(1)
  expect(writes.at(-1)).toEqual([
    '/api/v1/mail/rules', { name: 'File travel mail', sender_address: ['x@gmail.com', 'rail@example.org'], folder_id: 'trip-folder' },
  ])
})

const automationsFixture: SetupSuggestions = {
  skills: [
    {
      slug: 'review-quotes',
      name: 'Review quotes',
      description: 'Summarizes open client quotes from your inbox.',
      instructions: 'Search for quote emails with search_messages, read them with get_message, and display them with show_mails.',
      workflow_steps: [
        { id: 'find', title: 'Find quotes', description: 'Look up open quotes.', tool_names: ['search_messages'] },
      ],
      allowed_tools: ['search_messages', 'get_message', 'show_mails'],
    },
    {
      slug: 'club-updates',
      name: 'Club updates',
      description: 'Collects club schedule updates.',
      instructions: 'Search club messages with search_messages and list schedule changes.',
      workflow_steps: [],
      allowed_tools: ['search_messages'],
    },
  ],
  routines: [
    {
      name: 'Weekly newsletter summary',
      prompt: 'Summarize the key topics from newsletters received in the last seven days.',
      start_local: '2026-12-28T08:00',
      timezone: 'Europe/Berlin',
      rrule: 'FREQ=WEEKLY;BYDAY=MO',
    },
    {
      name: 'Daily mail check',
      prompt: 'List unread emails that need a reply today.',
      start_local: '2026-12-28T07:30',
      timezone: 'Europe/Berlin',
      rrule: 'FREQ=DAILY',
    },
  ],
}

test.each([['de', de], ['en', en]] as const)('names the recipient, displays full skill and routine text, and creates only checked entries (%s)', async (locale, texts) => {
  const t = texts.mailSetupAutomations, p = texts.preferences
  const { writes } = open(locale, (path, body) => {
    if (path === automationsPath) return Response.json(automationsFixture)
    if (path === skillsPath) return Response.json({ id: 'skill-1', ...body })
    if (path === routinesPath) return Response.json({ id: 'routine-1', ...body })
    return Response.json({})
  })
  await screen.findByText(t.transfer(p.recipientMistral))
  expect(screen.getByRole('link', { name: t.skillsSettings }).getAttribute('href')).toBe('/settings/skills')
  expect(screen.getByRole('link', { name: t.routinesSettings }).getAttribute('href')).toBe('/settings/routines')
  expect(writes).toEqual([])

  const analyse = screen.getByRole('button', { name: t.analyse })
  await waitFor(() => expect(analyse).toHaveProperty('disabled', false))
  fireEvent.click(analyse)

  const skillBox = await screen.findByRole<HTMLInputElement>('checkbox', { name: t.selectSkill('Review quotes') })
  const otherSkillBox = screen.getByRole<HTMLInputElement>('checkbox', { name: t.selectSkill('Club updates') })
  const routineBox = screen.getByRole<HTMLInputElement>('checkbox', { name: t.selectRoutine('Weekly newsletter summary') })
  const otherRoutineBox = screen.getByRole<HTMLInputElement>('checkbox', { name: t.selectRoutine('Daily mail check') })
  expect([skillBox.checked, otherSkillBox.checked, routineBox.checked, otherRoutineBox.checked]).toEqual([false, false, false, false])

  // Full instructions and routine prompt are visible directly before creating.
  const skillInstructions = screen.getByRole<HTMLTextAreaElement>('textbox', { name: t.skillInstructions('Review quotes') })
  expect(skillInstructions.value).toBe(automationsFixture.skills[0]!.instructions)
  const routinePrompt = screen.getByRole<HTMLTextAreaElement>('textbox', { name: t.routinePrompt('Weekly newsletter summary') })
  expect(routinePrompt.value).toBe(automationsFixture.routines[0]!.prompt)
  expect(screen.getAllByText(texts.skillProposal.toolNames.search_messages)).toHaveLength(2)
  expect(writes).toHaveLength(1)
  expect(writes[0]![0]).toBe(automationsPath)
  expect(writes[0]![1]).toMatchObject({ recipient: 'mistral', locale })

  // Edit and create only the first skill.
  fireEvent.change(screen.getByRole('textbox', { name: t.skillName('Review quotes') }), { target: { value: 'Client quotes' } })
  fireEvent.change(screen.getByRole('textbox', { name: t.skillDescription('Review quotes') }), { target: { value: 'Tracks open client quotes.' } })
  fireEvent.change(skillInstructions, { target: { value: 'Check quote emails and summarize deadlines.' } })
  fireEvent.click(skillBox)
  fireEvent.click(screen.getByRole('button', { name: t.createSkills }))
  await screen.findByText(t.created)
  expect(writes.filter(([path]) => path === skillsPath)).toEqual([[skillsPath, {
    slug: 'review-quotes',
    name: 'Client quotes',
    description: 'Tracks open client quotes.',
    instructions: 'Check quote emails and summarize deadlines.',
    workflow_steps: automationsFixture.skills[0]!.workflow_steps,
    allowed_tools: automationsFixture.skills[0]!.allowed_tools,
    status: 'active',
  }]])

  // Edit name, prompt and schedule of the first routine and create only that routine.
  fireEvent.change(screen.getByRole('textbox', { name: t.routineName('Weekly newsletter summary') }), { target: { value: 'Morning newsletter brief' } })
  fireEvent.change(routinePrompt, { target: { value: 'Summarize unread newsletters briefly.' } })
  fireEvent.click(screen.getAllByRole('button', { name: texts.routines.frequencies.daily })[0]!)
  fireEvent.change(screen.getByLabelText(t.routineTime('Weekly newsletter summary')), { target: { value: '09:15' } })
  fireEvent.click(routineBox)
  fireEvent.click(screen.getByRole('button', { name: t.createRoutines }))
  await waitFor(() => expect(screen.getAllByText(t.created)).toHaveLength(2))
  expect(writes.filter(([path]) => path === routinesPath)).toEqual([[routinesPath, {
    name: 'Morning newsletter brief',
    prompt: 'Summarize unread newsletters briefly.',
    skill_id: null,
    account_ids: null,
    calendar_source_ids: [],
    task_source: 'none',
    task_source_account_id: null,
    start_local: '2026-12-28T09:15',
    timezone: 'Europe/Berlin',
    rrule: 'FREQ=DAILY',
  }]])
})

test('reports skill name conflicts and allows editing and retrying only the failed skill', async () => {
  const t = en.mailSetupAutomations
  let conflict = true
  const { writes } = open('en', (path, body) => {
    if (path === automationsPath) return Response.json(automationsFixture)
    if (path === skillsPath && conflict) return Response.json({ detail: { code: 'skill_name_conflict' } }, { status: 409 })
    return Response.json({ id: 'skill-ok', ...body })
  })
  const analyse = await screen.findByRole('button', { name: t.analyse })
  await waitFor(() => expect(analyse).toHaveProperty('disabled', false))
  fireEvent.click(analyse)
  fireEvent.click(await screen.findByRole('checkbox', { name: t.selectSkill('Review quotes') }))
  fireEvent.click(screen.getByRole('button', { name: t.createSkills }))
  await screen.findByText(t.nameTaken)

  conflict = false
  fireEvent.change(screen.getByRole('textbox', { name: t.skillName('Review quotes') }), { target: { value: 'Open quotes' } })
  fireEvent.click(screen.getByRole('button', { name: t.createSkills }))
  await screen.findByText(t.created)
  expect(writes.filter(([path]) => path === skillsPath).map(([, body]) => body.name)).toEqual(['Review quotes', 'Open quotes'])
})

test.each([['de', de], ['en', en]] as const)('reports truncation and filtered suggestions separately (%s)', async (locale, texts) => {
  const t = texts.mailSetupAutomations
  let truncated = true
  const { writes } = open(locale, path => {
    if (path !== automationsPath) throw new Error('Unexpected request')
    if (truncated) return Response.json({ detail: { code: 'mail_setup_suggestions_truncated' } }, { status: 503 })
    return Response.json({ skills: [], routines: [automationsFixture.routines[0]], skipped_skills: 2, skipped_routines: 1 })
  })
  const button = await screen.findByRole('button', { name: t.analyse })
  await waitFor(() => expect(button).toHaveProperty('disabled', false))
  fireEvent.click(button)
  await screen.findByText(t.truncated)
  expect(screen.queryByText(t.analysisError)).toBeNull()
  truncated = false
  await waitFor(() => expect(button).toHaveProperty('disabled', false))
  fireEvent.click(button)
  await screen.findByText(t.skippedSkills(2))
  expect(screen.queryByText(t.truncated)).toBeNull()
  expect(screen.queryByText(t.noSkills)).toBeNull()
  expect(screen.queryByText(t.allSkipped)).toBeNull()
  expect(screen.getByText(t.skippedRoutines(1))).toBeTruthy()
  expect(screen.getByRole<HTMLInputElement>('checkbox', { name: t.selectRoutine('Weekly newsletter summary') }).checked).toBe(false)
  expect(writes).toHaveLength(2)
})

test.each([['de', de], ['en', en]] as const)('offers a retry only when every suggestion was skipped (%s)', async (locale, texts) => {
  const t = texts.mailSetupAutomations
  const { writes } = open(locale, path => {
    if (path !== automationsPath) throw new Error('Unexpected request')
    return Response.json({ skills: [], routines: [], skipped_skills: 1, skipped_routines: 2 })
  })
  const button = await screen.findByRole('button', { name: t.analyse })
  await waitFor(() => expect(button).toHaveProperty('disabled', false))
  fireEvent.click(button)
  await screen.findByText(t.allSkipped)
  expect(screen.getByText(t.skippedSkills(1))).toBeTruthy()
  expect(screen.getByText(t.skippedRoutines(2))).toBeTruthy()
  expect(screen.getByRole('button', { name: t.analyse })).toHaveProperty('disabled', false)
  expect(writes).toHaveLength(1)
})
