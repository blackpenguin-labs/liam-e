// i18n-exempt: route paths, API paths and synthetic fixtures.
/**
 * Every settings route renders exactly the section headings of the „Settings sections“ table in
 * DESIGN.md §9.7, in German and English. A new heading needs the owner's approval in its issue and
 * its row there.
 */
import { afterEach, expect, spyOn, test } from 'bun:test'
import { readdirSync } from 'node:fs'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { createMemoryHistory, createRootRoute, createRouter, RouterProvider } from '@tanstack/react-router'
import { cleanup, render, waitFor } from '@testing-library/react'
import type { ReactNode } from 'react'
import { client as api } from '../api/generated/client.gen'
import { I18nProvider } from '../i18n/I18n'
import { Route as Access } from '../routes/_app/settings/access/index'
import { Route as Audio } from '../routes/_app/settings/audio/index'
import { Route as Calendar } from '../routes/_app/settings/calendar/index'
import { Route as Chat } from '../routes/_app/settings/chat/index'
import { Route as Controls } from '../routes/_app/settings/controls/index'
import { Route as Folders } from '../routes/_app/settings/folders/index'
import { Route as Language } from '../routes/_app/settings/language/index'
import { Route as Models } from '../routes/_app/settings/models/index'
import { Route as Notes } from '../routes/_app/settings/notes/index'
import { Route as Notifications } from '../routes/_app/settings/notifications/index'
import { Route as Preference } from '../routes/_app/settings/preferences/$preferenceId'
import { Route as Preferences } from '../routes/_app/settings/preferences/index'
import { Route as NewPreference } from '../routes/_app/settings/preferences/new'
import { Route as Prompt } from '../routes/_app/settings/prompts/$promptId'
import { Route as Prompts } from '../routes/_app/settings/prompts/index'
import { Route as NewPrompt } from '../routes/_app/settings/prompts/new'
import { Route as RuleEditor } from '../routes/_app/settings/rules/$ruleId'
import { Route as RuleForward } from '../routes/_app/settings/rules/index'
import { Route as NewRule } from '../routes/_app/settings/rules/new'
import { Route as Rules } from '../routes/_app/settings/rules/route'
import { Route as Routine } from '../routes/_app/settings/routines/$routineId'
import { Route as Routines } from '../routes/_app/settings/routines/index'
import { Route as NewRoutine } from '../routes/_app/settings/routines/new'
import { Route as Skills } from '../routes/_app/settings/skills/index'
import { Route as Setup } from '../routes/_app/settings/setup/index'
import { Route as Tasks } from '../routes/_app/settings/tasks/index'
import { designTable } from '../test/designTable'

type FileRoute = { options: { component?: unknown } }
// Area id, the path in the table, the route file and its component; `url` fills in path parameters.
const views: { area: string; path: string; file: string; route: FileRoute; url?: string }[] = [
  { area: 'language', path: '/settings/language', file: 'language/index.tsx', route: Language },
  { area: 'controls', path: '/settings/controls', file: 'controls/index.tsx', route: Controls },
  { area: 'notifications', path: '/settings/notifications', file: 'notifications/index.tsx', route: Notifications },
  { area: 'setup', path: '/settings/setup', file: 'setup/index.tsx', route: Setup },
  { area: 'folders', path: '/settings/folders', file: 'folders/index.tsx', route: Folders },
  { area: 'rules', path: '/settings/rules', file: 'rules/route.tsx', route: Rules },
  { area: 'rules', path: '/settings/rules/new', file: 'rules/route.tsx', route: Rules },
  { area: 'rules', path: '/settings/rules/$ruleId', file: 'rules/route.tsx', route: Rules, url: '/settings/rules/rule' },
  { area: 'calendar', path: '/settings/calendar', file: 'calendar/index.tsx', route: Calendar },
  { area: 'tasks', path: '/settings/tasks', file: 'tasks/index.tsx', route: Tasks },
  { area: 'notes', path: '/settings/notes', file: 'notes/index.tsx', route: Notes },
  { area: 'models', path: '/settings/models', file: 'models/index.tsx', route: Models },
  { area: 'audio', path: '/settings/audio', file: 'audio/index.tsx', route: Audio },
  { area: 'prompts', path: '/settings/prompts', file: 'prompts/index.tsx', route: Prompts },
  { area: 'prompts', path: '/settings/prompts/new', file: 'prompts/new.tsx', route: NewPrompt },
  { area: 'prompts', path: '/settings/prompts/$promptId', file: 'prompts/$promptId.tsx', route: Prompt, url: '/settings/prompts/p' },
  { area: 'skills', path: '/settings/skills', file: 'skills/index.tsx', route: Skills },
  { area: 'preferences', path: '/settings/preferences', file: 'preferences/index.tsx', route: Preferences },
  { area: 'preferences', path: '/settings/preferences/new', file: 'preferences/new.tsx', route: NewPreference },
  { area: 'preferences', path: '/settings/preferences/$preferenceId', file: 'preferences/$preferenceId.tsx', route: Preference, url: '/settings/preferences/p' },
  { area: 'routines', path: '/settings/routines', file: 'routines/index.tsx', route: Routines },
  { area: 'routines', path: '/settings/routines/new', file: 'routines/new.tsx', route: NewRoutine },
  { area: 'routines', path: '/settings/routines/$routineId', file: 'routines/$routineId.tsx', route: Routine, url: '/settings/routines/r' },
  { area: 'chat', path: '/settings/chat', file: 'chat/index.tsx', route: Chat },
  { area: 'access', path: '/settings/access', file: 'access/index.tsx', route: Access },
]

// Route files without a page of their own: the area list (the menu table covers it), a redirect and
// the paths the rules layout renders.
const withoutPage = ['index.tsx', 'mcp/index.tsx', 'rules/index.tsx', 'rules/new.tsx', 'rules/$ruleId.tsx']

// Enough stored data for every conditional section of a page to show.
const ui = { locale: 'browser', speech_pace: 'normal', swipe_left: 'archive', swipe_right: 'toggle_read', revision: 1, updated_at: '2026-01-01T00:00:00Z' }
const probe = { status: 'not_run', model: 'test-only' }
const responses: Record<string, unknown> = {
  '/settings/ui': ui,
  '/settings': { personalization: { use_preferences: false, suggest_preferences: false, version: 1, recipient: { id: 'mistral', provider: 'mistral', origin: null } } },
  '/settings/audio': {
    revision: 1, changed_at: '2026-01-01T00:00:00Z', owner_bound: true, voice_mode_supported: true,
    voice_mode: { enabled: false, ready: true }, dictation: { enabled: false, ready: false }, read_aloud: { enabled: false, ready: false },
    stt: probe, tts: probe, live: null, upload_limit: { status: 'not_run', max_upload_bytes: 1, checked_at: null },
  },
  '/audio/voices': { verified: true, voices: [], defaults: { de: '', en: '' } },
  '/settings/chat': { account_ids: [], version: 1 },
  '/settings/setup': { accounts: [], destinations: [], rules: [] },
  '/settings/chat/tasks': { version: 1, task_source: 'all', task_source_account_id: null, google_tasks_enabled: false },
  '/settings/chat/model': { app_default_model: 'test-only', default_model: null, effective_default_model: 'test-only', status: 'app_default', version: 1 },
  '/settings/mcp': { account_ids: [], version: 1 },
  '/notifications/push': { available: false, public_key: null },
  '/notifications/settings': { important_mail: false, due_tasks: false, timezone: null, version: 1 },
  '/settings/agent-access': { enabled: true, owner_bound: true, selfhosted: true, verifier_configured: true, revision: 1, changed_at: null },
  '/settings/calendar': { default_source_id: null, version: 1 },
  '/calendar/google-account': { configured: true, connected: false, needs_reconnect: false, revision: 1 },
  '/google-tasks': { configured: true, binding_id: 'b', revision: 1, needs_reconnect: false, import_list_ids: [], export_list_id: null },
  '/google-tasks/lists': [{ id: 'list', title: 'test-only' }],
  '/mail/accounts': [{ id: 'account', display_name: 'test-only', email_address: 'me@example.test', is_active: true, chat_eligibility: 'eligible' }],
  '/mail/accounts/options': { google_calendar_oauth: true },
  '/mail/summary': { accounts: [], unread_total: 0, newsletter_senders: 0, last_sync_at: null, mail_scope_version: 1 },
  '/mail/folders': [{ id: 'label', name: 'test-only', kind: 'label' }],
  '/mail/rules': [{ id: 'rule', name: 'test-only', is_active: true, label_ids: [], version: 1 }],
  '/prompts': [{ id: 'p', name: 'test-only', text: 'test-only', version: 1 }],
  '/prompts/p': { id: 'p', name: 'test-only', text: 'test-only', version: 1, content_hash: 'test-only', revision_id: 'r', revisions: [], created_at: '2026-01-01T00:00:00Z', updated_at: '2026-01-01T00:00:00Z' },
  '/routines': [{ id: 'r', name: 'test-only', prompt: 'test-only', skill_id: null, account_ids: null, calendar_source_ids: null, task_source: 'none',
    task_source_account_id: null, start_local: '2027-03-01T07:00', timezone: 'Europe/Berlin', rrule: 'FREQ=DAILY', is_active: true, version: 1,
    next_run_at: '2027-03-02T06:00:00Z', created_at: '2026-01-01T00:00:00Z', updated_at: '2026-01-01T00:00:00Z', last_run: null }],
  '/routines/preview': { times: ['2027-03-02T06:00:00Z'] },
  '/preferences': [{ id: 'p', key: 'answer_length', scope: '*', value: 'test-only', status: 'active', source: 'manual', version: 1 }],
}

const originalFetch = globalThis.fetch, originalConfig = api.getConfig()
afterEach(() => { cleanup(); globalThis.fetch = originalFetch; api.setConfig(originalConfig) })

function headings(container: HTMLElement): string[] {
  return [...container.querySelectorAll('h1, h2, h3, h4, h5, h6, summary, legend')]
    .filter(element => !element.classList.contains('le-sr'))
    .map(element => element.textContent ?? '')
}

const table = designTable('Settings sections')

test('every settings route with a page is covered', () => {
  const root = new URL('../routes/_app/settings/', import.meta.url)
  const files = (readdirSync(root, { recursive: true }) as string[]).filter(file => file.endsWith('.tsx') || file.endsWith('.ts'))
  expect(files.sort()).toEqual([...new Set(views.map(view => view.file)), ...withoutPage].sort())
  for (const route of [RuleForward, NewRule, RuleEditor]) expect((route as FileRoute).options.component).toBeUndefined()
})

test('the table names only pages that exist, under their own area', () => {
  const known = new Set(views.map(view => `${view.area} ${view.path}`))
  for (const [area, path] of table) expect(known).toContain(`${area} ${path}`)
})

test.each(views.flatMap(view => (['de', 'en'] as const).map(locale => [view.path, locale, view] as const)))('%s shows exactly its headings (%s)', async (_path, locale, view) => {
  api.setConfig({ baseUrl: 'https://api.example.test' })
  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const request = input instanceof Request ? input : new Request(input, init)
    return Response.json(responses[new URL(request.url).pathname.replace('/api/v1', '')] ?? [])
  }) as typeof fetch
  // The pages with path or search parameters read them from their route, which this router does not mount.
  if (view.route === Prompt) spyOn(Prompt, 'useParams').mockReturnValue({ promptId: 'p' } as never)
  if (view.route === Preference) spyOn(Preference, 'useParams').mockReturnValue({ preferenceId: 'p' } as never)
  if (view.route === Routine) spyOn(Routine, 'useParams').mockReturnValue({ routineId: 'r' } as never)
  if (view.route === Calendar) spyOn(Calendar, 'useSearch').mockReturnValue({} as never)
  if (view.route === Tasks) spyOn(Tasks, 'useSearch').mockReturnValue({} as never)
  const View = view.route.options.component as () => ReactNode
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } })
  const router = createRouter({ routeTree: createRootRoute({ component: View }), history: createMemoryHistory({ initialEntries: [view.url ?? view.path] }) })
  const { container } = render(<QueryClientProvider client={client}><I18nProvider locale={locale}><RouterProvider router={router} /></I18nProvider></QueryClientProvider>)
  const expected = table.filter(row => row[1] === view.path).map(row => row[locale === 'de' ? 2 : 3])
  expect(expected.length).toBeGreaterThan(0)
  await waitFor(() => expect(headings(container)).toEqual(expected as string[]))
  // Late answers must not add a section either.
  await new Promise(resolve => setTimeout(resolve, 30))
  expect(headings(container)).toEqual(expected as string[])
})
