// i18n-exempt: synthetic API fixtures and test labels.
import { afterEach, expect, test } from 'bun:test'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { readFileSync } from 'node:fs'
import { client as api } from '../api/generated/client.gen'
import type { AgentAccessOut } from '../api/generated/types.gen'
import { de } from '../i18n/de'
import { en } from '../i18n/en'
import { formatListDate } from '../i18n/format'
import { I18nProvider } from '../i18n/I18n'
import { settingsGroups } from './sections'
import { AgentAccess } from './AgentAccess'
import { AGENT_ACCESS_POLL_MS, agentAccessQuery } from './agentAccessApi'
import { SettingsSaveBar, SettingsSaveProvider } from './SettingsSave'

const original = globalThis.fetch
const config = api.getConfig()

const defaultState = (over: Partial<AgentAccessOut> = {}): AgentAccessOut => ({
  enabled: false,
  revision: 1,
  changed_at: null,
  verifier_configured: false,
  owner_bound: true,
  selfhosted: false,
  ...over,
})

type RecordedRequest = { method: string; path: string; body: unknown }
let requests: RecordedRequest[]

function setup({
  initial = defaultState(),
  respond,
  locale = 'de',
  pollIntervalMs = AGENT_ACCESS_POLL_MS,
  seedCache,
}: {
  initial?: AgentAccessOut
  respond?: (request: RecordedRequest) => Response | Promise<Response> | undefined
  locale?: 'de' | 'en'
  pollIntervalMs?: number | false
  seedCache?: AgentAccessOut
} = {}) {
  requests = []
  let current = { ...initial }
  api.setConfig({ baseUrl: 'https://api.example.test' })
  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const req = input instanceof Request ? input : new Request(input, init)
    const url = new URL(req.url)
    const rawText = req.method === 'POST' ? await req.clone().text() : ''
    const request: RecordedRequest = {
      method: req.method,
      path: url.pathname,
      body: rawText ? (JSON.parse(rawText) as unknown) : undefined,
    }
    requests.push(request)
    const custom = await respond?.(request)
    if (custom) return custom
    if (req.method === 'POST' && url.pathname.endsWith('/disable')) {
      // Like the server: every turn-off advances the revision, so a pending turn-on goes stale.
      current = {
        ...current,
        enabled: false,
        revision: current.revision + 1,
        changed_at: current.enabled ? new Date().toISOString() : current.changed_at,
      }
      return Response.json(current)
    }
    if (req.method === 'POST' && url.pathname.endsWith('/enable')) {
      if ((request.body as { expected_revision: number }).expected_revision !== current.revision) {
        return refused(409, 'agent_access_conflict')
      }
      current = {
        ...current,
        enabled: true,
        revision: current.revision + 1,
        changed_at: new Date().toISOString(),
      }
      return Response.json(current)
    }
    return Response.json(current)
  }) as typeof fetch

  const client = new QueryClient({
    defaultOptions: { queries: { retry: false, staleTime: seedCache ? 60_000 : 0 } },
  })
  if (seedCache) client.setQueryData(agentAccessQuery().queryKey, seedCache)
  render(
    <I18nProvider locale={locale}>
      <QueryClientProvider client={client}>
        <SettingsSaveProvider>
          <AgentAccess pollIntervalMs={pollIntervalMs} />
          <SettingsSaveBar />
        </SettingsSaveProvider>
      </QueryClientProvider>
    </I18nProvider>,
  )
  return { client, setState: (next: AgentAccessOut) => { current = { ...next } } }
}

const refused = (status: number, code: string) => Response.json({ detail: { code, message: 'test-only' } }, { status })
const accessSwitch = (texts: typeof de | typeof en = de) => screen.findByRole('switch', { name: texts.agentAccess.switchLabel })
const isOn = (element: HTMLElement) => element.getAttribute('aria-checked') === 'true'

afterEach(() => {
  cleanup()
  globalThis.fetch = original
  api.setConfig(config)
})

test('settings navigation lists Zugriff von außen under Zugriff und Datenschutz in both languages', () => {
  for (const texts of [de, en]) {
    const privacy = settingsGroups(texts).find(group => group.id === 'privacy')
    expect(privacy?.label).toBe(texts.settingsNav.groups.privacy)
    expect(privacy?.items.some(item => item.to === '/settings/access' && item.label === texts.settingsNav.items.access.label)).toBe(true)
  }
})

test('shows the switch off by default with explanation, state line and limits, and offers no turn-off or save bar', async () => {
  setup()
  const toggle = await accessSwitch()
  expect(isOn(toggle)).toBe(false)
  expect(screen.getByText(de.agentAccess.statusOff)).toBeTruthy()
  expect(screen.getByText(de.agentAccess.description)).toBeTruthy()
  expect(screen.getByText(de.agentAccess.limits)).toBeTruthy()
  // Negative cases: the switch replaces both buttons, no connection notice while off, no shared save bar.
  expect(screen.queryByRole('button', { name: de.agentAccess.turnOn })).toBeNull()
  expect(screen.queryByRole('button', { name: de.agentAccess.turnOff })).toBeNull()
  expect(screen.queryByText(de.agentAccess.noConnection)).toBeNull()
  expect(screen.queryByText(de.settingsUi.unsaved)).toBeNull()
})

test('self-hosted switch explains MCP access and disconnecting clients in both languages', async () => {
  for (const [locale, texts] of [['de', de], ['en', en]] as const) {
    cleanup()
    setup({ initial: defaultState({ selfhosted: true }), locale })
    expect(await screen.findByText(texts.agentAccess.selfhosted)).toBeTruthy()
    fireEvent.click(await accessSwitch(texts))
    expect(screen.getByText(texts.agentAccess.localConfirm)).toBeTruthy()
    expect(screen.getByText(texts.agentAccess.localLimits)).toBeTruthy()
    expect(screen.queryByText(texts.agentAccess.description)).toBeNull()
    expect(screen.queryByText(texts.agentAccess.limits)).toBeNull()
  }
})

test('query refetches on mount and polls while visible so another device turning access on is shown', async () => {
  const defaults = agentAccessQuery()
  expect(defaults.refetchOnMount).toBe('always')
  expect(defaults.refetchOnWindowFocus).toBe('always')
  expect(defaults.refetchInterval).toBe(AGENT_ACCESS_POLL_MS)
  expect(defaults.refetchIntervalInBackground).toBe(false)

  // Poll picks up a server flip from off to on without user interaction.
  const changedAt = new Date().toISOString()
  const expectedWhen = formatListDate(new Date(changedAt), new Date(), undefined, 'de')
  const { setState } = setup({ initial: defaultState({ enabled: false, revision: 1 }), pollIntervalMs: 25 })
  expect(await screen.findByText(de.agentAccess.statusOff)).toBeTruthy()
  setState(defaultState({ enabled: true, revision: 2, changed_at: changedAt, verifier_configured: false }))
  expect(await screen.findByText(de.agentAccess.statusOnSince(expectedWhen))).toBeTruthy()
  expect(isOn(await accessSwitch())).toBe(true)

  // Mounting over stale cached "Aus" data immediately refetches the server's "An" state.
  cleanup()
  setup({
    initial: defaultState({ enabled: true, revision: 5, changed_at: changedAt }),
    seedCache: defaultState({ enabled: false, revision: 4 }),
    pollIntervalMs: false,
  })
  expect(await screen.findByText(de.agentAccess.statusOnSince(expectedWhen))).toBeTruthy()
})

test('shows loading placeholder and unavailable error with retry on GET failure', async () => {
  let release = () => {}
  setup({
    respond: request =>
      request.method === 'GET'
        ? new Promise(resolve => { release = () => resolve(Response.json(defaultState())) })
        : undefined,
  })
  expect((await screen.findByRole('status')).textContent).toBe(de.agentAccess.loading)
  await act(async () => { release() })
  expect(await screen.findByText(de.agentAccess.statusOff)).toBeTruthy()

  cleanup()
  let fail = true
  setup({
    respond: request =>
      request.method === 'GET' && fail
        ? refused(503, 'agent_access_unavailable')
        : undefined,
  })
  expect((await screen.findByRole('alert')).textContent).toContain(de.agentAccess.errorUnavailable)
  fail = false
  fireEvent.click(screen.getByRole('button', { name: de.chat.retry }))
  expect(await screen.findByText(de.agentAccess.statusOff)).toBeTruthy()
})

test('when on, shows formatted "An seit …" date and noConnection notice if verifier is not configured', async () => {
  const changedAt = new Date().toISOString()
  const expectedWhen = formatListDate(new Date(changedAt), new Date(), undefined, 'de')
  setup({ initial: defaultState({ enabled: true, revision: 2, changed_at: changedAt, verifier_configured: false }) })
  expect(await screen.findByText(de.agentAccess.statusOnSince(expectedWhen))).toBeTruthy()
  expect(screen.getByText(de.agentAccess.noConnection)).toBeTruthy()
  expect(isOn(await accessSwitch())).toBe(true)

  cleanup()
  setup({ initial: defaultState({ enabled: true, revision: 2, changed_at: changedAt, verifier_configured: true }) })
  expect(await screen.findByText(de.agentAccess.statusOnSince(expectedWhen))).toBeTruthy()
  expect(screen.queryByText(de.agentAccess.noConnection)).toBeNull()
})

test('turning off acts with one click, no dialog, and shows the notice even when owner is unbound', async () => {
  setup({ initial: defaultState({ enabled: true, revision: 3, changed_at: new Date().toISOString(), owner_bound: false }) })
  const toggle = await accessSwitch()
  expect((toggle as HTMLButtonElement).disabled).toBe(false)
  fireEvent.click(toggle)

  expect(screen.queryByRole('dialog')).toBeNull()
  expect(await screen.findByText(de.agentAccess.turnedOff)).toBeTruthy()
  expect(screen.getByText(de.agentAccess.statusOff)).toBeTruthy()
  expect(isOn(await accessSwitch())).toBe(false)
  expect(requests.filter(r => r.method === 'POST')).toEqual([
    { method: 'POST', path: '/api/v1/settings/agent-access/disable', body: undefined },
  ])
  expect(screen.queryByText(de.settingsUi.unsaved)).toBeNull()
})

test('turning on after turning off sends the revision the turn-off returned', async () => {
  setup({ initial: defaultState({ enabled: true, revision: 6, changed_at: new Date().toISOString() }) })
  fireEvent.click(await accessSwitch())
  expect(await screen.findByText(de.agentAccess.turnedOff)).toBeTruthy()

  fireEvent.click(await accessSwitch())
  fireEvent.click(within(await screen.findByRole('dialog')).getByRole('button', { name: de.agentAccess.turnOn }))
  expect(await screen.findByText(de.agentAccess.turnedOn)).toBeTruthy()
  expect(requests.filter(r => r.method === 'POST')).toEqual([
    { method: 'POST', path: '/api/v1/settings/agent-access/disable', body: undefined },
    { method: 'POST', path: '/api/v1/settings/agent-access/enable', body: { expected_revision: 7 } },
  ])
})

test('turning on opens confirmation dialog; "Abbrechen" and Escape send nothing, keep access off and return focus', async () => {
  setup()
  const toggle = await accessSwitch()
  act(() => toggle.focus())
  fireEvent.click(toggle)

  const dialog = await screen.findByRole('dialog', { name: de.agentAccess.confirmTitle })
  expect(dialog.textContent).toContain(de.agentAccess.confirmBody)
  expect(dialog.contains(document.activeElement)).toBe(true)
  // The switch stays off while the owner decides.
  expect(isOn(toggle)).toBe(false)

  // Negative case: Cancel sends no POST.
  fireEvent.click(within(dialog).getByRole('button', { name: de.agentAccess.confirmCancel }))
  await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())
  expect(document.activeElement).toBe(toggle)
  expect(isOn(toggle)).toBe(false)
  expect(requests.some(r => r.method === 'POST')).toBe(false)

  // Negative case: Escape sends no POST.
  fireEvent.click(toggle)
  await screen.findByRole('dialog', { name: de.agentAccess.confirmTitle })
  fireEvent.keyDown(document, { key: 'Escape' })
  await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())
  expect(document.activeElement).toBe(toggle)
  expect(isOn(toggle)).toBe(false)
  expect(requests.some(r => r.method === 'POST')).toBe(false)
})

test('confirming turn-on sends expected_revision, shows „an“ only once the API answers, and shows notice', async () => {
  let release = () => {}
  setup({
    initial: defaultState({ enabled: false, revision: 1 }),
    respond: request => request.path.endsWith('/enable')
      ? new Promise(resolve => { release = () => resolve(Response.json(defaultState({ enabled: true, revision: 2, changed_at: new Date().toISOString() }))) })
      : undefined,
  })
  fireEvent.click(await accessSwitch())
  const dialog = await screen.findByRole('dialog', { name: de.agentAccess.confirmTitle })
  fireEvent.click(within(dialog).getByRole('button', { name: de.agentAccess.turnOn }))

  // Negative case: while the request runs the switch is busy and still off.
  await waitFor(() => expect(requests.some(r => r.method === 'POST')).toBe(true))
  const pending = await accessSwitch()
  expect(isOn(pending)).toBe(false)
  expect(pending.getAttribute('aria-busy')).toBe('true')
  expect((pending as HTMLButtonElement).disabled).toBe(true)

  await act(async () => { release() })
  expect(await screen.findByText(de.agentAccess.turnedOn)).toBeTruthy()
  await waitFor(async () => expect(isOn(await accessSwitch())).toBe(true))
  expect(screen.queryByRole('dialog')).toBeNull()
  expect(requests.filter(r => r.method === 'POST')).toEqual([
    { method: 'POST', path: '/api/v1/settings/agent-access/enable', body: { expected_revision: 1 } },
  ])
})

test('an open confirmation keeps its revision after a background refetch and conflicts without retrying', async () => {
  const { client, setState } = setup({ pollIntervalMs: false })
  fireEvent.click(await accessSwitch())
  const dialog = await screen.findByRole('dialog', { name: de.agentAccess.confirmTitle })
  setState(defaultState({ revision: 2 }))
  // Deterministically run the same query refetch used by polling and focus changes.
  await act(async () => { await client.refetchQueries({ queryKey: agentAccessQuery().queryKey }); await new Promise(resolve => setTimeout(resolve, 0)) })
  expect(client.getQueryData<AgentAccessOut>(agentAccessQuery().queryKey)?.revision).toBe(2)
  fireEvent.click(within(dialog).getByRole('button', { name: de.agentAccess.turnOn }))
  expect((await screen.findByRole('alert')).textContent).toContain(de.agentAccess.errorConflict)
  expect(screen.getByText(de.agentAccess.statusOff)).toBeTruthy()
  expect(client.getQueryData<AgentAccessOut>(agentAccessQuery().queryKey)?.enabled).toBe(false)
  expect(requests.filter(r => r.method === 'POST')).toEqual([
    { method: 'POST', path: '/api/v1/settings/agent-access/enable', body: { expected_revision: 1 } },
  ])

  fireEvent.click(screen.getByRole('button', { name: de.settingsUi.reload }))
  await act(async () => { await client.refetchQueries({ queryKey: agentAccessQuery().queryKey }); await new Promise(resolve => setTimeout(resolve, 0)) })
  fireEvent.click(await accessSwitch())
  fireEvent.click(within(await screen.findByRole('dialog')).getByRole('button', { name: de.agentAccess.turnOn }))
  expect(await screen.findByText(de.agentAccess.turnedOn)).toBeTruthy()
  expect(requests.filter(r => r.method === 'POST').at(-1)?.body).toEqual({ expected_revision: 2 })
})

test('cancel and reopen captures the current revision instead of the discarded dialog revision', async () => {
  const { client, setState } = setup({ pollIntervalMs: false })
  fireEvent.click(await accessSwitch())
  fireEvent.click(within(await screen.findByRole('dialog')).getByRole('button', { name: de.agentAccess.confirmCancel }))
  expect(requests.some(r => r.method === 'POST')).toBe(false)
  setState(defaultState({ revision: 2 }))
  await act(async () => { await client.refetchQueries({ queryKey: agentAccessQuery().queryKey }); await new Promise(resolve => setTimeout(resolve, 0)) })
  fireEvent.click(await accessSwitch())
  fireEvent.click(within(await screen.findByRole('dialog')).getByRole('button', { name: de.agentAccess.turnOn }))
  expect(await screen.findByText(de.agentAccess.turnedOn)).toBeTruthy()
  expect(requests.filter(r => r.method === 'POST')).toEqual([
    { method: 'POST', path: '/api/v1/settings/agent-access/enable', body: { expected_revision: 2 } },
  ])
})

test('a turn-on Mistral cannot confirm names the sign-in, not the switch state (#200)', async () => {
  setup({
    respond: request =>
      request.method === 'POST'
        ? Response.json({ detail: 'caller_identity_unavailable' }, { status: 503, headers: { 'Retry-After': '5' } })
        : undefined,
  })
  fireEvent.click(await accessSwitch())
  fireEvent.click(within(await screen.findByRole('dialog')).getByRole('button', { name: de.agentAccess.turnOn }))
  const alert = (await screen.findByRole('alert')).textContent
  expect(alert).toContain(de.errors.caller_identity_unavailable)
  expect(alert).not.toContain(de.agentAccess.errorUnavailable)
  const toggle = await accessSwitch()
  expect(isOn(toggle)).toBe(false)
  expect((toggle as HTMLButtonElement).disabled).toBe(false)
})

test('a page that cannot load the switch still turns access off (#200)', async () => {
  setup({
    initial: defaultState({ enabled: true, revision: 4, changed_at: new Date().toISOString() }),
    respond: request =>
      request.method === 'GET'
        ? Response.json({ detail: 'caller_identity_unavailable' }, { status: 503, headers: { 'Retry-After': '5' } })
        : undefined,
  })
  const alert = (await screen.findByRole('alert')).textContent
  expect(alert).toContain(de.errors.caller_identity_unavailable)
  expect(alert).not.toContain(de.agentAccess.errorUnavailable)
  // Without a state there is no switch to show, only the turn-off.
  expect(screen.queryByRole('switch')).toBeNull()
  expect(screen.getByRole('button', { name: de.chat.retry })).toBeTruthy()
  fireEvent.click(screen.getByRole('button', { name: de.agentAccess.turnOff }))
  // The turn-off answer is the new state, so the page shows it while the GET still fails.
  expect(await screen.findByText(de.agentAccess.statusOff)).toBeTruthy()
  expect(isOn(await accessSwitch())).toBe(false)
  expect(screen.getByRole('status').textContent).toContain(de.agentAccess.turnedOff)
  expect(requests.filter(r => r.method === 'POST').map(r => r.path.split('/').pop())).toEqual(['disable'])

  // A turn-off that fails too keeps the button and says why.
  cleanup()
  setup({ respond: () => refused(503, 'agent_access_unavailable') })
  expect((await screen.findByRole('alert')).textContent).toContain(de.agentAccess.errorUnavailable)
  fireEvent.click(screen.getByRole('button', { name: de.agentAccess.turnOff }))
  await waitFor(() => expect(screen.getAllByRole('alert')).toHaveLength(2))
  expect((screen.getByRole('button', { name: de.agentAccess.turnOff }) as HTMLButtonElement).disabled).toBe(false)
})

test('maps 409 conflict, 409 owner_unbound, 403 owner error, and 503 unavailable to catalogue texts', async () => {
  // 409 agent_access_conflict (with reload)
  const { setState } = setup({
    respond: request =>
      request.method === 'POST'
        ? refused(409, 'agent_access_conflict')
        : undefined,
  })
  fireEvent.click(await accessSwitch())
  fireEvent.click(within(await screen.findByRole('dialog')).getByRole('button', { name: de.agentAccess.turnOn }))
  expect((await screen.findByRole('alert')).textContent).toContain(de.agentAccess.errorConflict)
  setState(defaultState({ enabled: true, revision: 5, changed_at: new Date().toISOString() }))
  fireEvent.click(screen.getByRole('button', { name: de.settingsUi.reload }))
  await waitFor(async () => expect(isOn(await accessSwitch())).toBe(true))

  // 409 agent_access_owner_unbound
  cleanup()
  setup({
    respond: request =>
      request.method === 'POST'
        ? refused(409, 'agent_access_owner_unbound')
        : undefined,
  })
  fireEvent.click(await accessSwitch())
  fireEvent.click(within(await screen.findByRole('dialog')).getByRole('button', { name: de.agentAccess.turnOn }))
  expect((await screen.findByRole('alert')).textContent).toContain(de.agentAccess.errorUnbound)

  // 403 non-owner / wrong origin / x-api-key
  cleanup()
  setup({
    respond: request =>
      request.method === 'POST'
        ? refused(403, 'agent_access_owner_required')
        : undefined,
  })
  fireEvent.click(await accessSwitch())
  fireEvent.click(within(await screen.findByRole('dialog')).getByRole('button', { name: de.agentAccess.turnOn }))
  expect((await screen.findByRole('alert')).textContent).toContain(de.agentAccess.errorOwner)

  // 503 unavailable on disable
  cleanup()
  setup({
    initial: defaultState({ enabled: true, revision: 2, changed_at: new Date().toISOString() }),
    respond: request =>
      request.method === 'POST'
        ? refused(503, 'agent_access_unavailable')
        : undefined,
  })
  fireEvent.click(await accessSwitch())
  expect((await screen.findByRole('alert')).textContent).toContain(de.agentAccess.errorUnavailable)
  expect(isOn(await accessSwitch())).toBe(true)
})

test('without a bound owner the switch cannot be turned on and says why', async () => {
  setup({ initial: defaultState({ enabled: false, owner_bound: false }) })
  const toggle = await accessSwitch()
  expect((toggle as HTMLButtonElement).disabled).toBe(true)
  const hintIds = toggle.getAttribute('aria-describedby')?.split(' ') ?? []
  expect(hintIds.map(id => document.getElementById(id)?.textContent)).toContain(de.agentAccess.errorUnbound)
  // Negative case: a click opens no dialog and sends nothing.
  fireEvent.click(toggle)
  expect(screen.queryByRole('dialog')).toBeNull()
  expect(requests.some(r => r.method === 'POST')).toBe(false)
})

test('English locale renders all texts and confirmation dialog', async () => {
  const changedAt = new Date().toISOString()
  const expectedWhen = formatListDate(new Date(changedAt), new Date(), undefined, 'en')
  setup({ locale: 'en', initial: defaultState({ enabled: true, changed_at: changedAt, verifier_configured: false }) })
  expect(await screen.findByText(en.agentAccess.statusOnSince(expectedWhen))).toBeTruthy()
  expect(screen.getByText(en.agentAccess.noConnection)).toBeTruthy()
  expect(screen.getByText(en.agentAccess.limits)).toBeTruthy()

  fireEvent.click(await accessSwitch(en))
  expect(await screen.findByText(en.agentAccess.turnedOff)).toBeTruthy()
  expect(screen.getByText(en.agentAccess.statusOff)).toBeTruthy()

  fireEvent.click(await accessSwitch(en))
  const dialog = await screen.findByRole('dialog', { name: en.agentAccess.confirmTitle })
  expect(dialog.textContent).toContain(en.agentAccess.confirmBody)
  expect(within(dialog).getByRole('button', { name: en.agentAccess.confirmCancel })).toBeTruthy()
})

test('the switch sits on a soft card and the turn-off button keeps 44 px on touch screens', () => {
  const css = readFileSync(new URL('./settings.css', import.meta.url), 'utf8')
  expect(css).toMatch(/\.le-access-card \{[^}]*background: var\(--surface-soft\)/u)
  expect(css).toMatch(/@media \(pointer: coarse\) \{ \.le-access-actions \.le-btn \{ min-height: var\(--control-height-lg\); \} \}/u)
})

test('„Zugriff von außen“ shows the switch first and the MCP accounts below it', async () => {
  const { AccessSettings } = await import('./AgentAccess')
  requests = []
  api.setConfig({ baseUrl: 'https://api.example.test' })
  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const req = input instanceof Request ? input : new Request(input, init)
    const url = new URL(req.url)
    if (url.pathname.endsWith('/mail/accounts')) return Response.json([])
    if (url.pathname.endsWith('/settings/mcp')) return Response.json({ account_ids: [], version: 1 })
    return Response.json(defaultState())
  }) as typeof fetch
  const { createMemoryHistory, createRootRoute, createRouter, RouterProvider } = await import('@tanstack/react-router')
  const root = createRootRoute({ component: () => <I18nProvider locale="de"><QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}><SettingsSaveProvider><AccessSettings /><SettingsSaveBar /></SettingsSaveProvider></QueryClientProvider></I18nProvider> })
  render(<RouterProvider router={createRouter({ routeTree: root, history: createMemoryHistory({ initialEntries: ['/settings/access'] }) })} />)
  const toggle = await accessSwitch()
  const mcp = await screen.findByRole('heading', { name: de.mcpAccounts.title })
  expect(toggle.compareDocumentPosition(mcp) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()
  // The settings page supplies the one heading; the section only carries it as its name.
  expect(screen.getByRole('region', { name: de.agentAccess.title })).toBeTruthy()
  expect(screen.queryByRole('heading', { name: de.agentAccess.title })).toBeNull()
})

test('a failed background poll keeps the MCP account panel mounted', async () => {
  const { AccessSettings } = await import('./AgentAccess')
  requests = []
  let failing = false
  api.setConfig({ baseUrl: 'https://api.example.test' })
  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const req = input instanceof Request ? input : new Request(input, init)
    const url = new URL(req.url)
    const raw = req.method === 'GET' ? '' : await req.clone().text()
    requests.push({ method: req.method, path: url.pathname, body: raw ? (JSON.parse(raw) as unknown) : undefined })
    if (url.pathname.endsWith('/mail/accounts')) return Response.json([{ id: 'work', display_name: 'Work', email_address: 'work@example.test', is_active: true, chat_eligibility: 'eligible' }])
    if (url.pathname.endsWith('/settings/mcp')) return Response.json({ account_ids: [], version: 1 })
    if (failing) return Response.json({ detail: 'test-only' }, { status: 500 })
    return Response.json(defaultState())
  }) as typeof fetch
  const { createMemoryHistory, createRootRoute, createRouter, RouterProvider } = await import('@tanstack/react-router')
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const root = createRootRoute({ component: () => <I18nProvider locale="de"><QueryClientProvider client={queryClient}><SettingsSaveProvider><AccessSettings /><SettingsSaveBar /></SettingsSaveProvider></QueryClientProvider></I18nProvider> })
  render(<RouterProvider router={createRouter({ routeTree: root, history: createMemoryHistory({ initialEntries: ['/settings/access'] }) })} />)
  const heading = await screen.findByRole('heading', { name: de.mcpAccounts.title })
  const box = await screen.findByRole('checkbox', { name: /Work/u })
  fireEvent.click(box)
  expect((box as HTMLInputElement).checked).toBe(true)
  expect(screen.getByRole('region', { name: de.settingsUi.unsaved })).toBeTruthy()
  failing = true
  await act(async () => { await queryClient.refetchQueries({ queryKey: agentAccessQuery().queryKey }) })
  expect(queryClient.getQueryState(agentAccessQuery().queryKey)?.status).toBe('error')
  // The unsaved selection and save bar survive the failed poll, and nothing was written.
  expect((screen.getByRole('checkbox', { name: /Work/u }) as HTMLInputElement).checked).toBe(true)
  const saveBar = screen.getByRole('region', { name: de.settingsUi.unsaved })
  expect((within(saveBar).getByRole('button', { name: de.settingsUi.save }) as HTMLButtonElement).disabled).toBe(false)
  expect(requests.filter(request => request.method !== 'GET')).toEqual([])
  // The same node survives: the panel was not unmounted, so its local state is not discarded.
  expect(screen.getByRole('heading', { name: de.mcpAccounts.title })).toBe(heading)
})

test('self-hosted settings show the account grant and revoke only the chosen client', async () => {
  const { AccessSettings } = await import('./AgentAccess')
  const { createMemoryHistory, createRootRoute, createRouter, RouterProvider } = await import('@tanstack/react-router')
  const connected = [{ client_id: 'test-only', name: 'Test CLI', redirect_host: 'localhost' }]
  api.setConfig({ baseUrl: 'https://api.example.test' })
  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const req = input instanceof Request ? input : new Request(input, init)
    const path = new URL(req.url).pathname
    if (path.endsWith('/mail/accounts')) return Response.json([])
    if (path.endsWith('/settings/mcp')) return Response.json({ account_ids: [], version: 1 })
    if (path.endsWith('/settings/mcp/clients')) return Response.json(connected)
    if (path.endsWith('/settings/mcp/revoke')) {
      expect(req.method).toBe('POST')
      expect(await req.json()).toEqual({ client_id: 'test-only' })
      connected.pop()
      return Response.json(true)
    }
    return Response.json(defaultState({ selfhosted: true, enabled: true, verifier_configured: true }))
  }) as typeof fetch
  const root = createRootRoute({ component: () => <I18nProvider locale="en"><QueryClientProvider client={new QueryClient()}><SettingsSaveProvider><AccessSettings /></SettingsSaveProvider></QueryClientProvider></I18nProvider> })
  render(<RouterProvider router={createRouter({ routeTree: root, history: createMemoryHistory({ initialEntries: ['/settings/access'] }) })} />)
  expect(await screen.findByText(en.mcpAccounts.title)).toBeTruthy()
  expect(screen.queryByText(en.mcpAccounts.revokeBody)).toBeNull()
  fireEvent.click(await screen.findByRole('button', { name: /Revoke access · Test CLI/ }))
  expect(await screen.findByText(en.agentAccess.empty)).toBeTruthy()
  expect(await screen.findByText(en.agentAccess.revoked)).toBeTruthy()
})

test('consent shows the server-bound destination and posts only the request reference and decision', async () => {
  const { McpConsent } = await import('../routes/mcp-consent')
  api.setConfig({ baseUrl: 'https://api.example.test' })
  const before = window.location.hash
  window.location.hash = '#test-only'
  try {
    globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
      const req = input instanceof Request ? input : new Request(input, init)
      expect(new URL(req.url).searchParams.get('request_id')).toBe('test-only')
      return Response.json({ client_id: 'test-only', name: 'Test CLI', redirect_host: 'app.example.test' })
    }) as typeof fetch
    render(<I18nProvider locale="de"><QueryClientProvider client={new QueryClient()}><McpConsent /></QueryClientProvider></I18nProvider>)
    expect(await screen.findByText('app.example.test')).toBeTruthy()
    expect(screen.getByText('Test CLI')).toBeTruthy()
    const form = screen.getByRole('button', { name: de.agentAccess.allow }).closest('form')!
    expect(form.method).toBe('post')
    expect(form.getAttribute('action')).toBe('/api/oauth/authorize')
    expect(Array.from(form.elements, el => el.getAttribute('name'))).toEqual(['request_id', 'decision', 'decision'])
  } finally {
    window.location.hash = before
  }
})
