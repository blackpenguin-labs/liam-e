// i18n-exempt: synthetic API fixtures and test labels.
import { afterEach, expect, test } from 'bun:test'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { hydrateRoot, type Root } from 'react-dom/client'
import { renderToString } from 'react-dom/server'
import { client as api } from '../api/generated/client.gen'
import type { ChatApprovalsOut } from '../api/generated/types.gen'
import { de } from '../i18n/de'
import { en } from '../i18n/en'
import { I18nProvider } from '../i18n/I18n'
import { ChatApprovals } from './ChatApprovals'
import { APPROVAL_GROUPS, approvableKind, chatApprovalsQuery, enableChatApproval, type ApprovableKind } from './chatApprovalsApi'
import { settingsGroups } from './sections'
import { SettingsSaveBar, SettingsSaveProvider } from './SettingsSave'

const original = globalThis.fetch
const config = api.getConfig()

const stateOf = (over: Partial<ChatApprovalsOut> = {}): ChatApprovalsOut => ({ kinds: [], revision: 1, changed_at: null, owner_bound: true, ...over })

type RecordedRequest = { method: string; path: string; body: unknown }
let requests: RecordedRequest[]

function setup({ initial = stateOf(), respond, locale = 'de' }: {
  initial?: ChatApprovalsOut
  respond?: (request: RecordedRequest) => Response | Promise<Response> | undefined
  locale?: 'de' | 'en'
} = {}) {
  requests = []
  let current = { ...initial }
  api.setConfig({ baseUrl: 'https://api.example.test' })
  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const req = input instanceof Request ? input : new Request(input, init)
    const url = new URL(req.url)
    const rawText = req.method === 'POST' ? await req.clone().text() : ''
    const request: RecordedRequest = { method: req.method, path: url.pathname, body: rawText ? (JSON.parse(rawText) as unknown) : undefined }
    requests.push(request)
    const custom = await respond?.(request)
    if (custom) return custom
    const body = request.body as { kind: ApprovableKind; expected_revision?: number } | undefined
    if (req.method === 'POST' && url.pathname.endsWith('/disable')) {
      // Like the server: every turn-off advances the revision, so a pending turn-on goes stale,
      // and the answer names only the kind, never the state.
      current = { ...current, kinds: current.kinds.filter(kind => kind !== body!.kind), revision: current.revision + 1 }
      return Response.json({ kind: body!.kind, approved: false })
    }
    if (req.method === 'POST' && url.pathname.endsWith('/enable')) {
      if (body!.expected_revision !== current.revision) return refused(409, 'chat_approval_conflict')
      current = { ...current, kinds: [...current.kinds, body!.kind], revision: current.revision + 1, changed_at: new Date().toISOString() }
      return Response.json(current)
    }
    return Response.json(current)
  }) as typeof fetch
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  render(<I18nProvider locale={locale}>
    <QueryClientProvider client={client}>
      <SettingsSaveProvider><ChatApprovals /><SettingsSaveBar /></SettingsSaveProvider>
    </QueryClientProvider>
  </I18nProvider>)
  return { client, setState: (next: ChatApprovalsOut) => { current = { ...next } } }
}

const refused = (status: number, code: string) => Response.json({ detail: { code, message: 'test-only' } }, { status })
const kindSwitch = (kind: ApprovableKind, texts: typeof de | typeof en = de) => screen.findByRole('switch', { name: texts.chatApprovals.kinds[kind] })
const isOn = (element: HTMLElement) => element.getAttribute('aria-checked') === 'true'
const posts = () => requests.filter(request => request.method === 'POST')

afterEach(() => {
  cleanup()
  globalThis.fetch = original
  api.setConfig(config)
  window.sessionStorage.clear()
})

test('settings navigation leads to Chat, which holds the approvals, in both languages', () => {
  for (const texts of [de, en]) {
    const privacy = settingsGroups(texts).find(group => group.id === 'privacy')
    expect(privacy?.items.some(item => item.to === '/settings/chat' && item.label === texts.settingsNav.items.chat.label)).toBe(true)
  }
  expect(de.settingsNav.items.chat.label).toBe('Chat')
  expect(de.chatApprovals.title).toBe('Freigaben')
})

test('every kind starts without approval and the section names what always needs a click', async () => {
  setup()
  for (const group of APPROVAL_GROUPS) {
    const region = await screen.findByRole('group', { name: de.chatApprovals.groups[group.id] })
    for (const kind of group.kinds) expect(isOn(within(region).getByRole('switch', { name: de.chatApprovals.kinds[kind] }))).toBe(false)
  }
  expect(screen.getAllByRole('switch').length).toBe(14)
  expect(screen.getByText(de.chatApprovals.description)).toBeTruthy()
  expect(screen.getByText(de.chatApprovals.limits)).toBeTruthy()
  // Filing has no undo, and the settings say so before the owner approves it.
  expect(screen.getByText(de.chatApprovals.noUndo.filing)).toBeTruthy()
  // Applies at once: the shared save bar never appears, and nothing was sent by rendering.
  expect(screen.queryByText(de.settingsUi.unsaved)).toBeNull()
  expect(posts()).toEqual([])
})

test('the excluded kinds are never offered as a switch or as an approvable card', async () => {
  setup()
  await kindSwitch('archive')
  const offered = new Set<string>(APPROVAL_GROUPS.flatMap(group => group.kinds))
  for (const kind of ['send', 'unsubscribe', 'rule', 'preference', 'skill']) {
    expect(offered.has(kind)).toBe(false)
    expect(approvableKind({ kind: kind as 'send', irreversible: kind === 'send' || kind === 'unsubscribe' })).toBeUndefined()
  }
  // A deletion that cannot be undone is never approvable, even under an approvable kind.
  expect(approvableKind({ kind: 'calendar', irreversible: true })).toBeUndefined()
  expect(approvableKind({ kind: 'google_task', irreversible: true })).toBeUndefined()
  expect(approvableKind({ kind: 'calendar', irreversible: false })).toBe('calendar')
  expect(approvableKind({ kind: 'archive' })).toBe('archive')
})

test('turning a kind on asks first, sends the revision the dialog opened with and reads on only after the answer', async () => {
  setup({ initial: stateOf({ revision: 4 }) })
  const toggle = await kindSwitch('archive')
  fireEvent.click(toggle)
  // Nothing is sent and nothing reads on while the dialog is open.
  const dialog = await screen.findByRole('dialog', { name: de.chatApprovals.confirmTitle(de.chatApprovals.kinds.archive) })
  expect(within(dialog).getByText(de.chatApprovals.confirmBody)).toBeTruthy()
  expect(within(dialog).getByText(de.chatApprovals.confirmUndo)).toBeTruthy()
  expect(posts()).toEqual([])
  expect(isOn(toggle)).toBe(false)
  fireEvent.click(within(dialog).getByRole('button', { name: de.chatApprovals.allow }))
  await waitFor(() => expect(isOn(screen.getByRole('switch', { name: de.chatApprovals.kinds.archive }))).toBe(true))
  expect(posts()).toEqual([{ method: 'POST', path: '/api/v1/settings/chat/approvals/enable', body: { kind: 'archive', expected_revision: 4 } }])
  expect(screen.getByText(de.chatApprovals.turnedOn(de.chatApprovals.kinds.archive))).toBeTruthy()
  expect(screen.queryByRole('dialog')).toBeNull()
  // Only the approved kind changed.
  expect(isOn(screen.getByRole('switch', { name: de.chatApprovals.kinds.trash }))).toBe(false)
})

test('the dialog for a kind without undo says so, and cancelling sends nothing', async () => {
  setup()
  fireEvent.click(await kindSwitch('filing'))
  const dialog = await screen.findByRole('dialog')
  expect(within(dialog).getByText(de.chatApprovals.noUndo.filing)).toBeTruthy()
  expect(within(dialog).queryByText(de.chatApprovals.confirmUndo)).toBeNull()
  fireEvent.click(within(dialog).getByRole('button', { name: de.chatApprovals.confirmCancel }))
  await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())
  expect(posts()).toEqual([])
  expect(isOn(await kindSwitch('filing'))).toBe(false)
})

test('turning a kind off acts at once without a dialog or a revision', async () => {
  setup({ initial: stateOf({ kinds: ['archive', 'calendar'], revision: 7 }) })
  const toggle = await kindSwitch('calendar')
  expect(isOn(toggle)).toBe(true)
  fireEvent.click(toggle)
  await waitFor(() => expect(isOn(screen.getByRole('switch', { name: de.chatApprovals.kinds.calendar }))).toBe(false))
  expect(screen.queryByRole('dialog')).toBeNull()
  expect(posts()).toEqual([{ method: 'POST', path: '/api/v1/settings/chat/approvals/disable', body: { kind: 'calendar' } }])
  expect(isOn(screen.getByRole('switch', { name: de.chatApprovals.kinds.archive }))).toBe(true)
  expect(screen.getByText(de.chatApprovals.turnedOff(de.chatApprovals.kinds.calendar))).toBeTruthy()
})

test('a turn-off is answered without the state, so the section reads it again and the next turn-on sends the new revision', async () => {
  const { client } = setup({ initial: stateOf({ kinds: ['archive', 'calendar'], revision: 7 }) })
  fireEvent.click(await kindSwitch('calendar'))
  expect(await screen.findByText(de.chatApprovals.turnedOff(de.chatApprovals.kinds.calendar))).toBeTruthy()
  // The acknowledgement carried no revision: it comes from the read that follows the turn-off.
  expect(requests.map(request => request.method)).toEqual(['GET', 'POST', 'GET'])
  expect(client.getQueryData(chatApprovalsQuery().queryKey)).toEqual(stateOf({ kinds: ['archive'], revision: 8 }))
  fireEvent.click(await kindSwitch('task'))
  fireEvent.click(within(await screen.findByRole('dialog')).getByRole('button', { name: de.chatApprovals.allow }))
  await waitFor(() => expect(isOn(screen.getByRole('switch', { name: de.chatApprovals.kinds.task }))).toBe(true))
  expect(posts().at(-1)).toEqual({ method: 'POST', path: '/api/v1/settings/chat/approvals/enable', body: { kind: 'task', expected_revision: 8 } })
})

test('a turn-off whose state cannot be read again is reported, and the state then counts as unknown', async () => {
  let reads = 0
  setup({ initial: stateOf({ kinds: ['archive', 'calendar'], revision: 7 }), respond: request => request.method === 'GET' && ++reads > 1 ? refused(503, 'chat_approval_unavailable') : undefined })
  fireEvent.click(await kindSwitch('calendar'))
  expect(await screen.findByText(de.chatApprovals.turnedOff(de.chatApprovals.kinds.calendar))).toBeTruthy()
  // What was read before the turn-off is no longer shown as the state: no switch reads on or off.
  expect(await screen.findByText(de.chatApprovals.errorUnavailable)).toBeTruthy()
  expect(screen.queryByRole('switch')).toBeNull()
  expect(screen.getByRole('button', { name: de.chatApprovals.turnOffKind(de.chatApprovals.kinds.archive) })).toBeTruthy()
  expect(screen.getByText(de.chatApprovals.turnedOff(de.chatApprovals.kinds.calendar))).toBeTruthy()
})

test('a state that was read once and then cannot be read again counts as unknown: every kind keeps its turn-off', async () => {
  // Regression: the switches kept showing the remembered state, so a kind approved on another
  // device meanwhile read as off and could not be turned off here.
  let fail = false
  const { client } = setup({ initial: stateOf({ kinds: ['archive'], revision: 7 }), respond: request => request.method === 'GET' && fail ? refused(503, 'chat_approval_unavailable') : undefined })
  expect(isOn(await kindSwitch('archive'))).toBe(true)
  expect(isOn(screen.getByRole('switch', { name: de.chatApprovals.kinds.calendar }))).toBe(false)
  fail = true
  await act(async () => { await client.refetchQueries({ queryKey: chatApprovalsQuery().queryKey, exact: true }) })
  expect(await screen.findByText(de.chatApprovals.errorUnavailable)).toBeTruthy()
  expect(screen.getByText(de.chatApprovals.unknownState)).toBeTruthy()
  expect(screen.queryByRole('switch')).toBeNull()
  fireEvent.click(screen.getByRole('button', { name: de.chatApprovals.turnOffKind(de.chatApprovals.kinds.calendar) }))
  expect(await screen.findByText(de.chatApprovals.turnedOff(de.chatApprovals.kinds.calendar))).toBeTruthy()
  expect(posts()).toEqual([{ method: 'POST', path: '/api/v1/settings/chat/approvals/disable', body: { kind: 'calendar' } }])
  // The state is still unreadable after the turn-off, so nothing reads as on or off.
  await waitFor(() => expect(screen.getByText(de.chatApprovals.errorUnavailable)).toBeTruthy())
  expect(screen.queryByRole('switch')).toBeNull()
  fail = false
  fireEvent.click(screen.getByRole('button', { name: de.chat.retry }))
  expect(isOn(await kindSwitch('archive'))).toBe(true)
})

test('a state changed elsewhere refuses the turn-on, keeps the switch off and offers a reload', async () => {
  const { setState } = setup({ initial: stateOf({ revision: 2 }) })
  fireEvent.click(await kindSwitch('task'))
  const dialog = await screen.findByRole('dialog')
  setState(stateOf({ kinds: ['archive'], revision: 3 }))
  fireEvent.click(within(dialog).getByRole('button', { name: de.chatApprovals.allow }))
  expect(await screen.findByText(de.chatApprovals.errorConflict)).toBeTruthy()
  expect(isOn(screen.getByRole('switch', { name: de.chatApprovals.kinds.task }))).toBe(false)
  fireEvent.click(screen.getByRole('button', { name: de.settingsUi.reload }))
  await waitFor(() => expect(isOn(screen.getByRole('switch', { name: de.chatApprovals.kinds.archive }))).toBe(true))
  expect(isOn(screen.getByRole('switch', { name: de.chatApprovals.kinds.task }))).toBe(false)
})

for (const [status, code, text] of [
  [403, 'chat_approval_owner_required', de.chatApprovals.errorOwner],
  [409, 'chat_approval_owner_unbound', de.chatApprovals.errorUnbound],
] as const) test(`a refused turn-on (${code}) explains itself and leaves the kind without approval`, async () => {
  setup({ respond: request => request.path.endsWith('/enable') ? refused(status, code) : undefined })
  fireEvent.click(await kindSwitch('archive'))
  fireEvent.click(within(await screen.findByRole('dialog')).getByRole('button', { name: de.chatApprovals.allow }))
  expect(await screen.findByRole('alert')).toBeTruthy()
  expect(within(screen.getByRole('alert')).getByText(text)).toBeTruthy()
  expect(isOn(screen.getByRole('switch', { name: de.chatApprovals.kinds.archive }))).toBe(false)
})

test('a server error on the turn-on is no refusal: the kind keeps its turn-off while the revision is unchanged', async () => {
  // Storage errors answer this too, also one that hits after the commit.
  setup({ respond: request => request.path.endsWith('/enable') ? refused(503, 'chat_approval_unavailable') : undefined })
  fireEvent.click(await kindSwitch('archive'))
  fireEvent.click(within(await screen.findByRole('dialog')).getByRole('button', { name: de.chatApprovals.allow }))
  expect(await screen.findByText(de.chatApprovals.enableUnknown(de.chatApprovals.kinds.archive))).toBeTruthy()
  expect(screen.queryByRole('switch', { name: de.chatApprovals.kinds.archive })).toBeNull()
  expect(screen.getByRole('button', { name: de.chatApprovals.turnOffKind(de.chatApprovals.kinds.archive) })).toBeTruthy()
})

test('an unconfirmed sign-in refuses the turn-on with the identity message', async () => {
  setup({ respond: request => request.path.endsWith('/enable') ? Response.json({ detail: 'caller_identity_unavailable' }, { status: 503 }) : undefined })
  fireEvent.click(await kindSwitch('archive'))
  fireEvent.click(within(await screen.findByRole('dialog')).getByRole('button', { name: de.chatApprovals.allow }))
  expect(await screen.findByText(de.errors.caller_identity_unavailable)).toBeTruthy()
  expect(isOn(screen.getByRole('switch', { name: de.chatApprovals.kinds.archive }))).toBe(false)
})

/** A turn-on whose answer never arrives; `commit` is what the server did before the connection broke. */
function loseEnable(commit: () => void = () => {}) {
  return (request: RecordedRequest) => {
    if (!request.path.endsWith('/enable')) return undefined
    commit()
    return Promise.reject(new TypeError('test-only'))
  }
}

async function allow(kind: ApprovableKind) {
  fireEvent.click(await kindSwitch(kind))
  fireEvent.click(within(await screen.findByRole('dialog')).getByRole('button', { name: de.chatApprovals.allow }))
}

const turnOffButton = (kind: ApprovableKind) => screen.queryByRole('button', { name: de.chatApprovals.turnOffKind(de.chatApprovals.kinds[kind]) })
const openNotice = (kind: ApprovableKind) => screen.queryByText(de.chatApprovals.enableUnknown(de.chatApprovals.kinds[kind]))

test('a lost turn-on answer the server had stored ends with the switch on', async () => {
  let commit = () => {}
  const { setState } = setup({ respond: request => loseEnable(commit)(request) })
  commit = () => setState(stateOf({ kinds: ['archive'], revision: 2 }))
  await allow('archive')
  expect(await screen.findByText(de.chatApprovals.turnedOn(de.chatApprovals.kinds.archive))).toBeTruthy()
  expect(isOn(screen.getByRole('switch', { name: de.chatApprovals.kinds.archive }))).toBe(true)
  expect(openNotice('archive')).toBeNull()
})

test('a lost turn-on answer with an unchanged revision shows the turn-off instead of an off switch until a newer revision settles it', async () => {
  // The read after the failure overtook the turn-on, which is stored only afterwards.
  const { setState } = setup({ respond: loseEnable() })
  await allow('archive')
  await waitFor(() => expect(openNotice('archive')).toBeTruthy())
  expect(screen.queryByRole('switch', { name: de.chatApprovals.kinds.archive })).toBeNull()
  expect(turnOffButton('archive')).toBeTruthy()
  // Only the kind in question: the others keep their switch.
  expect(isOn(screen.getByRole('switch', { name: de.chatApprovals.kinds.trash }))).toBe(false)
  setState(stateOf({ kinds: ['archive'], revision: 2 }))
  fireEvent.click(screen.getByRole('button', { name: de.settingsUi.reload }))
  expect(isOn(await kindSwitch('archive'))).toBe(true)
  expect(turnOffButton('archive')).toBeNull()
  expect(openNotice('archive')).toBeNull()
})

test('turning off a kind whose turn-on is still open settles it', async () => {
  setup({ respond: loseEnable() })
  await allow('archive')
  await waitFor(() => expect(turnOffButton('archive')).toBeTruthy())
  fireEvent.click(turnOffButton('archive')!)
  expect(isOn(await kindSwitch('archive'))).toBe(false)
  expect(openNotice('archive')).toBeNull()
  expect(posts().at(-1)).toEqual({ method: 'POST', path: '/api/v1/settings/chat/approvals/disable', body: { kind: 'archive' } })
})

test('a lost turn-on answer whose state cannot be read keeps the turn-off, also after a retry that reads the old revision', async () => {
  let fail = false
  setup({ respond: request => loseEnable(() => { fail = true })(request) ?? (request.method === 'GET' && fail ? refused(503, 'chat_approval_unavailable') : undefined) })
  await allow('archive')
  expect(await screen.findByText(de.chatApprovals.unknownState)).toBeTruthy()
  expect(screen.queryByRole('switch')).toBeNull()
  expect(turnOffButton('archive')).toBeTruthy()
  fail = false
  fireEvent.click(screen.getByRole('button', { name: de.chat.retry }))
  expect(await kindSwitch('trash')).toBeTruthy()
  expect(screen.queryByRole('switch', { name: de.chatApprovals.kinds.archive })).toBeNull()
  expect(turnOffButton('archive')).toBeTruthy()
})

test('a lost turn-on answer followed by a newer revision without the kind reads off and says the approvals changed', async () => {
  let commit = () => {}
  const { setState } = setup({ respond: request => loseEnable(commit)(request) })
  commit = () => setState(stateOf({ revision: 2 }))
  await allow('archive')
  expect(await screen.findByText(de.chatApprovals.errorConflict)).toBeTruthy()
  expect(isOn(screen.getByRole('switch', { name: de.chatApprovals.kinds.archive }))).toBe(false)
  expect(openNotice('archive')).toBeNull()
})

/** A reload: the page and its query client are gone, the tab's session storage stays. */
function reload(options: Parameters<typeof setup>[0] = {}) {
  cleanup()
  return setup(options)
}

for (const [when, respond] of [
  ['after the answer was lost', loseEnable()],
  ['while the request is under way', (request: RecordedRequest) => request.path.endsWith('/enable') ? new Promise<Response>(() => {}) : undefined],
] as const) test(`a reload ${when} keeps the turn-on open when the first read still has the old revision`, async () => {
  setup({ respond })
  await allow('archive')
  await waitFor(() => expect(posts().length).toBe(1))
  const { setState } = reload()
  await waitFor(() => expect(openNotice('archive')).toBeTruthy())
  expect(screen.queryByRole('switch', { name: de.chatApprovals.kinds.archive })).toBeNull()
  expect(turnOffButton('archive')).toBeTruthy()
  // The turn-on is committed only now.
  setState(stateOf({ kinds: ['archive'], revision: 2 }))
  fireEvent.click(screen.getByRole('button', { name: de.settingsUi.reload }))
  expect(isOn(await kindSwitch('archive'))).toBe(true)
  expect(openNotice('archive')).toBeNull()
})

test('an answered or refused turn-on leaves nothing open after a reload', async () => {
  setup({ respond: request => request.path.endsWith('/enable') ? refused(403, 'chat_approval_owner_required') : undefined })
  await allow('archive')
  expect(await screen.findByText(de.chatApprovals.errorOwner)).toBeTruthy()
  reload()
  expect(isOn(await kindSwitch('archive'))).toBe(false)
  expect(openNotice('archive')).toBeNull()
  await allow('archive')
  expect(await screen.findByText(de.chatApprovals.turnedOn(de.chatApprovals.kinds.archive))).toBeTruthy()
  // The answer removed it: even a read at the revision it was sent with shows nothing open.
  reload()
  expect(isOn(await kindSwitch('archive'))).toBe(false)
  expect(openNotice('archive')).toBeNull()
})

test('a stalled read after a lost turn-on answer closes the dialog and leaves turning off available', async () => {
  let lost = false, stalled = false
  setup({ respond: request => {
    if (request.path.endsWith('/enable')) { lost = true; return Promise.reject(new TypeError('test-only')) }
    if (request.method === 'GET' && lost && !stalled) { stalled = true; return new Promise<Response>(() => {}) }
    return undefined
  } })
  await allow('archive')
  await waitFor(() => expect(stalled).toBe(true))
  expect(screen.queryByRole('dialog')).toBeNull()
  expect((turnOffButton('archive') as HTMLButtonElement).disabled).toBe(false)
  fireEvent.click(turnOffButton('archive')!)
  expect(await screen.findByText(de.chatApprovals.turnedOff(de.chatApprovals.kinds.archive))).toBeTruthy()
  expect(posts().at(-1)).toEqual({ method: 'POST', path: '/api/v1/settings/chat/approvals/disable', body: { kind: 'archive' } })
  expect(isOn(await kindSwitch('archive'))).toBe(false)
  expect(openNotice('archive')).toBeNull()
})

test('after a reload a stalled first read still offers the turn-off of every unanswered turn-on', async () => {
  setup({ respond: loseEnable() })
  await allow('archive')
  await waitFor(() => expect(openNotice('archive')).toBeTruthy())
  await allow('calendar')
  await waitFor(() => expect(openNotice('calendar')).toBeTruthy())
  reload({ respond: request => request.method === 'GET' ? new Promise<Response>(() => {}) : undefined })
  expect(screen.getByText(de.chatApprovals.loading)).toBeTruthy()
  expect(screen.queryByRole('switch')).toBeNull()
  // Only the kinds in question.
  expect(turnOffButton('trash')).toBeNull()
  fireEvent.click(turnOffButton('archive')!)
  expect(await screen.findByText(de.chatApprovals.turnedOff(de.chatApprovals.kinds.archive))).toBeTruthy()
  // The read that follows stalls too and holds up no further turn-off.
  expect((turnOffButton('calendar') as HTMLButtonElement).disabled).toBe(false)
  fireEvent.click(turnOffButton('calendar')!)
  expect(await screen.findByText(de.chatApprovals.turnedOff(de.chatApprovals.kinds.calendar))).toBeTruthy()
  expect(posts()).toEqual(['archive', 'calendar'].map(kind => ({ method: 'POST', path: '/api/v1/settings/chat/approvals/disable', body: { kind } })))
})

test('a full reload with an unanswered turn-on hydrates the server render, then offers the turn-off while the first read stalls', async () => {
  // An enable whose answer was lost stays in the tab's session storage across a reload.
  setup({ respond: loseEnable() })
  await allow('archive')
  await waitFor(() => expect(openNotice('archive')).toBeTruthy())
  cleanup()

  const tree = (client: QueryClient) => <I18nProvider locale="de">
    <QueryClientProvider client={client}><ChatApprovals /></QueryClientProvider>
  </I18nProvider>
  // The server cannot see the tab's session storage: hide it for the server render, like a real
  // server, which has no window at all. Left visible, even the mismatched first render would match.
  const stored: [string, string][] = []
  for (let index = 0; index < window.sessionStorage.length; index += 1) {
    const key = window.sessionStorage.key(index)!
    stored.push([key, window.sessionStorage.getItem(key)!])
  }
  window.sessionStorage.clear()
  const html = renderToString(tree(new QueryClient()))
  for (const [key, value] of stored) window.sessionStorage.setItem(key, value)
  expect(html).toContain(de.chatApprovals.loading)
  expect(html).not.toContain(de.chatApprovals.turnOff)

  // The browser hydrates with the unanswered turn-on back in session storage and a first read that never answers.
  globalThis.fetch = (() => new Promise<Response>(() => {})) as unknown as typeof fetch
  const container = document.createElement('div')
  container.innerHTML = html
  document.body.append(container)
  const mismatches: unknown[] = []
  let mounted: { root: Root; container: HTMLElement } | undefined
  await act(async () => {
    mounted = { container, root: hydrateRoot(container, tree(new QueryClient({ defaultOptions: { queries: { retry: false } } })), {
      onRecoverableError: error => { mismatches.push(error) },
    }) }
  })
  try {
    // The first client render matched the server's HTML, even with the turn-on in session storage.
    expect(mismatches).toEqual([])
    expect(container.textContent).toContain(de.chatApprovals.loading)
    // After mount the stored turn-on shows its turn-off, while the first read is still pending.
    await waitFor(() => expect(container.textContent).toContain(de.chatApprovals.turnOff))
    expect(container.querySelector('[role="switch"]')).toBeNull()
    expect(within(container).getByRole('button', { name: de.chatApprovals.turnOffKind(de.chatApprovals.kinds.archive) })).toBeTruthy()
    expect(within(container).queryByRole('button', { name: de.chatApprovals.turnOffKind(de.chatApprovals.kinds.trash) })).toBeNull()
  } finally {
    if (mounted) {
      const { root, container: mountedContainer } = mounted
      act(() => { root.unmount() })
      mountedContainer.remove()
    }
  }
})

test('an older turn-on that fails last never replaces the newer unanswered one', async () => {
  const fail = new Map<number, () => void>()
  const { client } = setup({ initial: stateOf({ revision: 2 }), respond: request => request.path.endsWith('/enable')
    ? new Promise<Response>((_, reject) => fail.set((request.body as { expected_revision: number }).expected_revision, () => reject(new TypeError('test-only'))))
    : undefined })
  await kindSwitch('archive')
  // Sent from two chat cards: the first under revision 1, the second under revision 2.
  const older = enableChatApproval(client, 'archive', 1).catch(() => {})
  const newer = enableChatApproval(client, 'archive', 2).catch(() => {})
  await waitFor(() => expect(fail.size).toBe(2))
  await act(async () => { fail.get(2)!(); await newer })
  await act(async () => { fail.get(1)!(); await older })
  expect(openNotice('archive')).toBeTruthy()
  expect(screen.queryByRole('switch', { name: de.chatApprovals.kinds.archive })).toBeNull()
  expect(turnOffButton('archive')).toBeTruthy()
  reload({ initial: stateOf({ revision: 2 }) })
  await waitFor(() => expect(openNotice('archive')).toBeTruthy())
  expect(turnOffButton('archive')).toBeTruthy()
})

test('a turn-on that cannot be kept in session storage is not sent and shows the save error', async () => {
  setup()
  await kindSwitch('archive')
  const storage = window.sessionStorage
  const own = Object.getOwnPropertyDescriptor(window, 'sessionStorage')
  Object.defineProperty(window, 'sessionStorage', { configurable: true, value: {
    getItem: (key: string) => storage.getItem(key),
    setItem: () => { throw new DOMException('test-only', 'QuotaExceededError') },
    clear: () => storage.clear(),
  } })
  try {
    await allow('archive')
    expect(await screen.findByText(de.settingsUi.saveError)).toBeTruthy()
  } finally {
    if (own) Object.defineProperty(window, 'sessionStorage', own)
    else delete (window as { sessionStorage?: Storage }).sessionStorage
  }
  expect(posts()).toEqual([])
  expect(screen.queryByRole('dialog')).toBeNull()
  expect(isOn(screen.getByRole('switch', { name: de.chatApprovals.kinds.archive }))).toBe(false)
  expect(openNotice('archive')).toBeNull()
})

test('without a bound owner nothing can be turned on, but a stored approval can still be turned off', async () => {
  setup({ initial: stateOf({ owner_bound: false, kinds: ['archive'], revision: 3 }) })
  const off = await kindSwitch('trash')
  expect((off as HTMLButtonElement).disabled).toBe(true)
  expect(screen.getByText(de.chatApprovals.errorUnbound)).toBeTruthy()
  const on = await kindSwitch('archive')
  expect((on as HTMLButtonElement).disabled).toBe(false)
  fireEvent.click(on)
  await waitFor(() => expect(isOn(screen.getByRole('switch', { name: de.chatApprovals.kinds.archive }))).toBe(false))
  expect(posts().map(request => request.path)).toEqual(['/api/v1/settings/chat/approvals/disable'])
})

test('an unreadable state shows no switch as on and offers a retry', async () => {
  let fail = true
  setup({ initial: stateOf({ kinds: ['archive'] }), respond: request => request.method === 'GET' && fail ? refused(503, 'chat_approval_unavailable') : undefined })
  expect(await screen.findByText(de.chatApprovals.errorUnavailable)).toBeTruthy()
  expect(screen.queryByRole('switch')).toBeNull()
  fail = false
  fireEvent.click(screen.getByRole('button', { name: de.chat.retry }))
  expect(isOn(await kindSwitch('archive'))).toBe(true)
})

test('while the state is unknown nothing promises a click for every proposal, and every kind can still be turned off', async () => {
  // An approval given earlier may still apply while the browser cannot read the state.
  for (const texts of [de, en]) {
    expect(texts.chatApprovals.errorUnavailable).not.toMatch(/jeder Vorschlag|every proposal/u)
    expect(texts.chatApprovals.errorUnavailable).toMatch(/können weiter gelten|may still apply/u)
  }
  const turnOff = (kind: ApprovableKind) => screen.getByRole('button', { name: de.chatApprovals.turnOffKind(de.chatApprovals.kinds[kind]) })
  setup({ initial: stateOf({ kinds: ['archive', 'calendar'], revision: 5 }), respond: request => request.method === 'GET' ? refused(503, 'chat_approval_unavailable') : undefined })
  expect(await screen.findByText(de.chatApprovals.errorUnavailable)).toBeTruthy()
  expect(screen.getByText(de.chatApprovals.unknownState)).toBeTruthy()
  // One turn-off per kind in its group; none reads as on or off, and nothing can be turned on.
  for (const group of APPROVAL_GROUPS) {
    const region = screen.getByRole('group', { name: de.chatApprovals.groups[group.id] })
    for (const kind of group.kinds) expect(within(region).getByRole('button', { name: de.chatApprovals.turnOffKind(de.chatApprovals.kinds[kind]) }).textContent).toBe(de.chatApprovals.turnOff)
  }
  expect(screen.queryByRole('switch')).toBeNull()
  fireEvent.click(turnOff('archive'))
  expect(await screen.findByText(de.chatApprovals.turnedOff(de.chatApprovals.kinds.archive))).toBeTruthy()
  expect(posts()).toEqual([{ method: 'POST', path: '/api/v1/settings/chat/approvals/disable', body: { kind: 'archive' } }])
  expect(screen.queryByRole('dialog')).toBeNull()
  // The state stays unknown, so the other kinds keep their turn-off.
  expect((turnOff('calendar') as HTMLButtonElement).disabled).toBe(false)
})

test('a turn-off that fails while the state is unknown says so and stays offered', async () => {
  setup({ respond: () => refused(503, 'chat_approval_unavailable') })
  const button = await screen.findByRole('button', { name: de.chatApprovals.turnOffKind(de.chatApprovals.kinds.trash) })
  fireEvent.click(button)
  await waitFor(() => expect(screen.getAllByText(de.chatApprovals.errorUnavailable)).toHaveLength(2))
  expect((screen.getByRole('button', { name: de.chatApprovals.turnOffKind(de.chatApprovals.kinds.trash) }) as HTMLButtonElement).disabled).toBe(false)
  expect(screen.queryByText(de.chatApprovals.turnedOff(de.chatApprovals.kinds.trash))).toBeNull()
})

test('the section reads in English and the query never trusts a remembered state', async () => {
  setup({ locale: 'en', initial: stateOf({ kinds: ['google_task'] }) })
  expect(isOn(await kindSwitch('google_task', en))).toBe(true)
  expect(screen.getByRole('heading', { name: en.chatApprovals.title })).toBeTruthy()
  expect(screen.getByText(en.chatApprovals.limits)).toBeTruthy()
  const defaults = chatApprovalsQuery()
  expect(defaults.refetchOnMount).toBe('always')
  expect(defaults.refetchOnWindowFocus).toBe('always')
})
