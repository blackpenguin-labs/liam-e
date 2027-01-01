import { mailCapabilities } from '../test/mailCapabilities'
import { afterEach, expect, mock, spyOn, test } from 'bun:test'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { createMemoryHistory, createRootRoute, createRoute, createRouter, Outlet, RouterProvider } from '@tanstack/react-router'
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import * as sdk from '../api/generated/sdk.gen'
import { Route } from '../routes/_app/mail'
import { inboxSearchSchema } from './filters'
import { shortcutHint } from './inboxShortcuts'

const originalMatchMedia = window.matchMedia
const row = { id: 'm1', account_id: 'a', folder: 'INBOX', color_index: 0, sender_name: 'Anna', sender_address: 'anna@example.com', subject: 'Termin', snippet: '', internal_date: null, deadline: null, has_attachments: false, is_flagged: false, is_read: false, needs_reply: false }
// `width` is the viewport in px for min-width queries (640, 1024, 1440); a phone (`mobile`) matches none.
function setup(mode: 'empty' | 'error' | 'loading' | 'row' | 'rows' | 'many' | 'mixedTrash' = 'empty', path = '/mail', coarse = false, mobile = false, limited = false, paused = false, synced = false, width = 1280, folders: Record<string, { key: string; name: string }[]> = {}, mailFolder?: string) {
  spyOn(sdk, 'mailFilingQuickActions').mockResolvedValue({ data: [] } as never)
  spyOn(sdk, 'mailFoldersList').mockImplementation((async () => ({ data: [{ id: 'folder', name: 'Projects', kind: 'folder' }, { id: 'label', name: 'Projects', kind: 'label' }] })) as never)
  const providerFolders = spyOn(sdk, 'mailNavigationAccount').mockImplementation((async (options: { path: { account_id: string } }) => {
    const listed = folders[options.path.account_id]
    return { data: {
      status: listed ? 'ready' : 'unsupported',
      nodes: (listed ?? []).map(({ key, name }) => ({
        id: key, target: key, name, path: name, kind: key.startsWith('Label_') ? 'label' : 'folder',
      })),
    } }
  }) as never)
  window.matchMedia = ((query: string) => {
    const min = /min-width: (\d+)px/u.exec(query)
    return { matches: min ? !mobile && width >= Number(min[1]) : coarse && query.includes('pointer: coarse'), addEventListener() {}, removeEventListener() {} }
  }) as unknown as typeof window.matchMedia
  spyOn(sdk, 'mailSummary').mockImplementation((async () => ({ data: { accounts: [{ id: 'a', display_name: '', email_address: 'ich@example.com', provider: 'gmail', color_index: 0, state: 'ok' }, ...(limited ? [{ id: 'limited', display_name: 'Studio', email_address: 'studio@example.test', provider: 'gmail', connection: 'connector', color_index: 1, state: 'ok', provider_actions_blocked: paused, action_capabilities: mailCapabilities(false) }] : [])], unread_total: 1, last_sync_at: synced ? '2026-12-21T08:00:00Z' : null } })) as never)
  const listed = mailFolder ? { ...row, folder: mailFolder } : row
  const list = spyOn(sdk, 'mailMessagesList').mockImplementation((async () => {
    if (mode === 'mixedTrash') return { data: { items: [
      { ...row, folder: 'TRASH', imported_read_only: true, provider_actions_read_only: true },
      { ...row, id: 'm2', folder: 'TRASH', subject: 'Zweite' },
    ], next_cursor: null } }
    if (mode === 'loading') return await new Promise(() => {})
    if (mode === 'error') throw new Error('unavailable')
    return { data: { items: mode === 'row' ? [listed] : mode === 'rows' ? [listed, { ...listed, id: 'm2', account_id: limited ? 'limited' : listed.account_id, subject: 'Zweite' }, { ...listed, id: 'm3', subject: 'Dritte' }] : mode === 'many' ? Array.from({ length: 101 }, (_, i) => ({ ...listed, id: `m${i}`, subject: `Mail ${i}` })) : [], next_cursor: null } }
  }) as never)
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const root = createRootRoute({ component: () => <QueryClientProvider client={client}><Outlet /></QueryClientProvider> })
  const mail = createRoute({ getParentRoute: () => root, path: '/mail', validateSearch: inboxSearchSchema, component: Route.options.component })
  const index = createRoute({ getParentRoute: () => mail, path: '/', component: () => <div /> })
  const message = createRoute({ getParentRoute: () => mail, path: '$messageId', component: () => <div /> })
  const router = createRouter({ routeTree: root.addChildren([mail.addChildren([index, message])]), history: createMemoryHistory({ initialEntries: [path] }) })
  const view = render(<RouterProvider router={router} />)
  return { router, list, view, client, providerFolders }
}
afterEach(() => { cleanup(); mock.restore(); window.matchMedia = originalMatchMedia })
// Lets queries a view starts on mount settle inside act() before the test moves on or ends.
const settle = () => act(async () => { await new Promise(resolve => setTimeout(resolve, 0)) })
// Waits until a removal's follow-up refetches are done, then lets their renders settle.
const settleFetches = async (client: QueryClient) => { await waitFor(() => expect(client.isFetching()).toBe(0)); await settle() }

test('a long URL query and an oversized search edit are capped before loading mail', async () => {
  const { client, list, router } = setup('row', `/mail?q=${'x'.repeat(501)}&unread=true`)
  const input = await screen.findByRole('searchbox', { name: 'Suchen' }) as HTMLInputElement
  await waitFor(() => expect(list.mock.calls[0]?.[0]?.query?.q).toBe('x'.repeat(500)))
  expect(new URLSearchParams(router.state.location.searchStr).get('q')).toBe('x'.repeat(500))
  expect(input.value).toBe('x'.repeat(500))

  const edited = `${'y'.repeat(499)}😀`
  await act(async () => {
    fireEvent.change(input, { target: { value: `${edited}y` } })
    await new Promise(resolve => setTimeout(resolve, 300))
  })
  await waitFor(() => expect(list.mock.lastCall?.[0]?.query?.q).toBe(edited))
  expect(input.value).toBe(edited)
  expect(router.state.location.search.unread).toBe(true)
  await settleFetches(client)
})

test('shortcut overview is visible by button and the question-mark key', async () => {
  setup('row')
  await screen.findByText('Termin')
  const button = screen.getByRole('button', { name: 'Tastenkürzel' })
  fireEvent.click(button)
  expect(screen.getByRole('dialog', { name: 'Tastenkürzel' })).toBeTruthy()
  fireEvent.keyDown(document, { key: 'Escape' })
  await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())
  fireEvent.keyDown(document.body, { key: '?', shiftKey: true })
  expect(await screen.findByRole('dialog', { name: 'Tastenkürzel' })).toBeTruthy()
})

test.each([['a coarse pointer', true, false], ['a phone', false, true], ['a touch phone', true, true]])('the toolbar shows no shortcuts button with %s', async (_name, coarse, mobile) => {
  setup('row', '/mail', coarse, mobile)
  await screen.findByText('Termin')
  expect(screen.queryByRole('button', { name: 'Tastenkürzel' })).toBeNull()
  fireEvent.click(screen.getByRole('button', { name: 'Auswählen' }))
  expect(screen.getByRole('button', { name: 'Auswahl beenden' })).toBeTruthy()
  expect(screen.queryByRole('button', { name: 'Tastenkürzel' })).toBeNull()
  await settle()
})

test('filing shortcuts open the matching choices for current and selected mail', async () => {
  const assign = spyOn(sdk, 'mailFilingAssign').mockResolvedValue({ data: { ok: true } } as never)
  setup('row')
  await screen.findByText('Termin')
  fireEvent.keyDown(document.body, { key: 'j' })
  fireEvent.keyDown(document.body, { key: 'v' })
  expect(await screen.findByRole('menuitemradio', { name: 'Ordner: Projects' })).toBeTruthy()
  expect(screen.queryByRole('menuitemcheckbox', { name: 'Label: Projects' })).toBeNull()
  fireEvent.keyDown(screen.getByRole('menu'), { key: 'Escape' })
  fireEvent.click(screen.getByRole('button', { name: 'Auswählen: Termin' }))
  fireEvent.keyDown(document.body, { key: 'l' })
  fireEvent.click(await screen.findByRole('menuitemcheckbox', { name: 'Label: Projects' }))
  await waitFor(() => expect(assign.mock.calls[0]?.[0]?.body).toEqual({ message_ids: ['m1'], add_labels: ['label'] }))
})

test('filing shortcut uses the opened mail even when it is outside the loaded list', async () => {
  const assign = spyOn(sdk, 'mailFilingAssign').mockResolvedValue({ data: { ok: true } } as never)
  spyOn(sdk, 'mailMessageGet').mockResolvedValue({ data: { ...row, id: 'canonical', body_text: '', attachments: [], to: [], cc: [], thread_id: '', can_show_original: false, can_unsubscribe: false } } as never)
  setup('empty', '/mail/alias')
  const trigger = await screen.findByRole('button', { name: 'Zuordnen' }) as HTMLButtonElement
  await waitFor(() => expect(trigger.disabled).toBe(false))
  fireEvent.keyDown(document.body, { key: 'v' })
  fireEvent.click(await screen.findByRole('menuitemradio', { name: 'Ordner: Projects' }))
  await waitFor(() => expect(assign.mock.calls[0]?.[0]?.body).toEqual({ message_ids: ['canonical'], folder_id: 'folder' }))
})

test('a quick action in a list row files without opening it', async () => {
  const assign = spyOn(sdk, 'mailFilingAssign').mockResolvedValue({ data: { ok: true } } as never)
  const { client, router } = setup('row')
  await screen.findByText('Termin')
  await waitFor(() => expect(client.getQueryState(['mail-quick-actions'])?.status).toBe('success'))
  client.setQueryData(['mail-quick-actions'], [{ destination: { id: 'folder', name: 'Projects', kind: 'folder' }, use_count: 2, last_used_at: '2026-11-23T00:00:00Z', score: 2 }])
  fireEvent.click(await screen.findByRole('button', { name: 'Ordner: Projects' }))
  await waitFor(() => expect(assign.mock.calls[0]?.[0]?.body).toEqual({ message_ids: ['m1'], folder_id: 'folder' }))
  expect(await screen.findByText('In Ordner „Projects“ gelegt.')).toBeTruthy()
  expect(screen.getByRole('button', { name: 'Rückgängig' })).toBeTruthy()
  expect(router.state.location.pathname).toBe('/mail')
})

test('the row quick bar shows only the top suggestion with a focus tooltip', async () => {
  const { client } = setup('row')
  await screen.findByText('Termin')
  await waitFor(() => expect(client.getQueryState(['mail-quick-actions'])?.status).toBe('success'))
  act(() => client.setQueryData(['mail-quick-actions'], [
    { destination: { id: 'folder', name: 'Long project destination', kind: 'folder' }, score: 5 },
    { destination: { id: 'label', name: 'Other', kind: 'label' }, score: 3 },
  ]))
  const bar = document.querySelector('.le-mailrow-actions') as HTMLElement
  const quick = await within(bar).findByRole('button', { name: 'Ordner: Long project destination' })
  expect(within(bar).queryByRole('button', { name: 'Label: Other' })).toBeNull()
  expect(quick.hasAttribute('title')).toBe(false)
  fireEvent.mouseEnter(quick)
  expect(await screen.findByRole('tooltip')).toHaveProperty('textContent', 'Long project destination')
  fireEvent.mouseLeave(quick)
  fireEvent.keyDown(document.body, { key: 'Tab' })
  act(() => quick.focus())
  expect(await screen.findByRole('tooltip')).toHaveProperty('textContent', 'Long project destination')
})

test('mobile row menu offers a quick action without opening the mail', async () => {
  const assign = spyOn(sdk, 'mailFilingAssign').mockResolvedValue({ data: { ok: true } } as never)
  const { client, router } = setup('row', '/mail', true, true)
  await screen.findByText('Termin')
  await waitFor(() => expect(client.getQueryState(['mail-quick-actions'])?.status).toBe('success'))
  act(() => client.setQueryData(['mail-quick-actions'], [{ destination: { id: 'folder', name: 'Projects', kind: 'folder' }, score: 2 }]))
  fireEvent.click(screen.getByRole('button', { name: 'Weitere Aktionen zu Termin' }))
  fireEvent.click(await screen.findByRole('menuitem', { name: 'Ordner: Projects' }))
  await waitFor(() => expect(assign.mock.calls[0]?.[0]?.body).toEqual({ message_ids: ['m1'], folder_id: 'folder' }))
  expect(router.state.location.pathname).toBe('/mail')
})

test('inbox swipe uses the confirmed assignment and the shared action path', async () => {
  spyOn(sdk, 'settingsUiGet').mockImplementation((async () => ({ data: { swipe_left: 'archive', swipe_right: 'toggle_read', revision: 1 }, response: { ok: true } })) as never)
  const action = spyOn(sdk, 'mailMessageAction').mockImplementation((async () => ({ data: { action_id: 'act', message: row }, response: { status: 200 } })) as never)
  const { client } = setup('row', '/mail', true)
  const element = (await screen.findByText('Termin')).closest<HTMLElement>('.le-mailrow')!
  await waitFor(() => expect(client.getQueryState(['ui-settings'])?.status).toBe('success'))
  element.getBoundingClientRect = () => ({ width: 300, height: 100, left: 0, right: 300, top: 0, bottom: 100, x: 0, y: 0, toJSON() {} })
  const pointer = (type: string, x: number) => {
    const event = new MouseEvent(type, { bubbles: true, clientX: x, clientY: 100 })
    Object.defineProperties(event, { pointerId: { value: 1 }, pointerType: { value: 'touch' }, isPrimary: { value: true } })
    fireEvent(element, event)
  }
  pointer('pointerdown', 200); pointer('pointermove', 300); pointer('pointerup', 300)
  await waitFor(() => expect(action).toHaveBeenCalledTimes(1))
  expect(action.mock.calls[0]?.[0]).toEqual({ path: { message_id: 'm1' }, body: { kind: 'mark_read' } })
  expect(await screen.findByText('„Termin“ als gelesen markiert.')).toBeTruthy()
})

test('two disabled swipe directions do not capture a touch', async () => {
  spyOn(sdk, 'settingsUiGet').mockImplementation((async () => ({ data: { swipe_left: 'none', swipe_right: 'none', revision: 1 }, response: { ok: true } })) as never)
  const { client } = setup('row', '/mail', true)
  const element = (await screen.findByText('Termin')).closest<HTMLElement>('.le-mailrow')!
  await waitFor(() => expect(client.getQueryState(['ui-settings'])?.status).toBe('success'))
  await settle()
  const capture = spyOn(element, 'setPointerCapture')
  const event = new MouseEvent('pointerdown', { bubbles: true, clientX: 200, clientY: 100 })
  Object.defineProperties(event, { pointerId: { value: 1 }, pointerType: { value: 'touch' }, isPrimary: { value: true } })
  fireEvent(element, event)
  expect(capture).not.toHaveBeenCalled()
})

test('coarse pointer inbox controls use the large touch target token', async () => {
  const css = await Bun.file(new URL('../styles/ds-app.css', import.meta.url)).text()
  const rule = css.match(/@media \(pointer: coarse\) \{ (\.le-inbox-filters[^{}]+)\{ ([^{}]+) \} \}/u)
  expect(rule).toBeTruthy()
  for (const selector of ['.le-inbox-filters .le-chip', '.le-inbox-control']) expect(rule?.[1]).toContain(selector)
  expect(rule?.[2]).toContain('min-width: var(--control-height-lg)')
  expect(rule?.[2]).toContain('min-height: var(--control-height-lg)')
  // The toast's undo link is a notice link (#373): 44 px hit area, kept out of the layout by a
  // negative block margin so its label stays on the text line. tests/pwa_matrix.cjs (case 5b)
  // measures the drawn result.
  const link = css.match(/\.le-notice \.le-link \{ ([^{}]+) \}/u)?.[1]
  for (const property of ['display: inline-flex', 'align-items: center', 'justify-content: center', 'min-width: var(--control-height-lg)',
    'min-height: var(--control-height-lg)', 'margin-block: calc((1lh - var(--control-height-lg)) / 2)']) expect(link).toContain(property)
  expect(css).toMatch(/\.le-inbox-scroll \{[^}]*padding-bottom: calc\(var\(--control-height-lg\) \+ 2 \* var\(--space-4\)\)/u)
  setup('row', '/mail', true)
  await screen.findByText('Termin')
  for (const name of ['Suchen', 'Jetzt abrufen']) expect(screen.getByRole('button', { name }).classList.contains('le-icon-btn--lg')).toBe(true)
})

test('rows show provider tags and account filters fall back to the address', async () => {
  setup('row')
  const subject = await screen.findByText('Termin')
  expect(subject.closest('.le-mailrow')?.querySelector('.le-mailrow-top .le-tag')?.textContent).toBe('Gmail')
  const filter = screen.getByRole('button', { name: 'Alle Konten' })
  const chevron = filter.querySelector('.lucide-chevron-down')
  expect(chevron?.getAttribute('aria-hidden')).toBe('true')
  expect(filter.lastElementChild).toBe(chevron)
  fireEvent.click(filter)
  fireEvent.click(screen.getByRole('menuitem', { name: 'ich@example.com' }))
  expect(await screen.findByRole('button', { name: 'ich@example.com' })).toBeTruthy()
  await settle()
})

test('unread filter updates URL and query', async () => {
  const { router, list } = setup()
  fireEvent.click(await screen.findByRole('button', { name: 'Ungelesen' }))
  await waitFor(() => expect(router.state.location.searchStr).toContain('unread=true'))
  await waitFor(() => expect(list.mock.calls.some(([options]) => options?.query?.unread === true)).toBe(true))
})

test('shows the unfiltered empty state', async () => {
  setup(); expect(await screen.findByText('Keine Mails im Posteingang. Neue erscheinen nach dem nächsten Abruf.')).toBeTruthy()
})
test('shows the filtered empty state', async () => {
  setup('empty', '/mail?unread=true'); expect(await screen.findByText('Keine Mails passen zu diesen Filtern. Nimm einen Filter heraus, um mehr zu sehen.')).toBeTruthy()
})
test('error notice retries the query', async () => {
  const { list } = setup('error')
  expect(await screen.findByText('Die Mails konnten nicht geladen werden. Versuch es gleich noch mal.')).toBeTruthy()
  fireEvent.click(screen.getByRole('button', { name: 'Noch mal versuchen' }))
  await waitFor(() => expect(list.mock.calls.length).toBe(2))
})
test('archive toast replaces a failed refresh notice', async () => {
  spyOn(sdk, 'mailSyncAll').mockImplementation((async () => ({ error: {}, response: { ok: false } })) as never)
  spyOn(sdk, 'mailMessageAction').mockImplementation((async () => ({ data: { action_id: 'act', message: row }, response: { status: 200 } })) as never)
  setup('row'); await screen.findByText('Termin')
  fireEvent.click(screen.getByRole('button', { name: 'Jetzt abrufen' }))
  expect(await screen.findByText('Die Mails konnten nicht abgerufen werden. Versuch es gleich noch mal.')).toBeTruthy()
  fireEvent.keyDown(document.body, { key: 'j' }); fireEvent.keyDown(document.body, { key: 'e' })
  expect(await screen.findByText('„Termin“ archiviert.')).toBeTruthy()
  expect(screen.getByText('Rückgängig')).toBeTruthy()
  expect(screen.queryByText('Die Mails konnten nicht abgerufen werden. Versuch es gleich noch mal.')).toBeNull()
})

test('shows six placeholder rows while loading', async () => {
  const { view, client } = setup('loading')
  await screen.findByText('Mails werden geladen …')
  expect(view.container.querySelectorAll('.le-mailrow--placeholder').length).toBe(6)
  // The list stays pending on purpose; only the summary settles.
  await waitFor(() => expect(client.getQueryState(['summary'])?.status).toBe('success'))
  await settle()
})
test('archiving an open mail selects and opens the next mail with filters', async () => {
  const action = spyOn(sdk, 'mailMessageAction').mockImplementation((async () => ({ data: { action_id: 'act', message: row }, response: { status: 200 } })) as never)
  const { router } = setup('rows', '/mail/m1?unread=true')
  await screen.findByText('Termin')
  expect(screen.getByText('Termin').closest('.le-mailrow')?.getAttribute('aria-current')).toBe('true')
  fireEvent.keyDown(document.body, { key: 'e' })
  await waitFor(() => expect(router.state.location.pathname).toBe('/mail/m2'))
  expect(router.state.location.searchStr).toContain('unread=true')
  await waitFor(() => expect(action.mock.calls[0]?.[0]?.path).toEqual({ message_id: 'm1' }))
  expect(screen.getByText('Zweite').closest('.le-mailrow')?.getAttribute('aria-current')).toBe('true')
})

test('failed removal of an open mail returns to it if navigation has not changed', async () => {
  let fail!: (value: unknown) => void
  spyOn(sdk, 'mailMessageAction').mockImplementation((() => new Promise(resolve => { fail = resolve })) as never)
  const { router } = setup('rows', '/mail/m1?unread=true')
  await screen.findByText('Termin')
  fireEvent.keyDown(document.body, { key: 'e' })
  await waitFor(() => expect(router.state.location.pathname).toBe('/mail/m2'))
  await waitFor(() => expect(fail).toBeDefined())
  fail({ response: { status: 502 } })
  await waitFor(() => expect(router.state.location.pathname).toBe('/mail/m1'))
  expect(router.state.location.searchStr).toContain('unread=true')
})

test('archiving the only open mail returns to the filtered list', async () => {
  spyOn(sdk, 'mailMessageAction').mockImplementation((async () => ({ data: { action_id: 'act', message: row }, response: { status: 200 } })) as never)
  const { router } = setup('row', '/mail/m1?unread=true')
  await screen.findByText('Termin')
  fireEvent.keyDown(document.body, { key: 'e' })
  await waitFor(() => expect(router.state.location.pathname).toBe('/mail'))
  expect(router.state.location.searchStr).toContain('unread=true')
})

test('j and k open adjacent mails while preserving filters', async () => {
  const { router } = setup('rows', '/mail/m1?unread=true')
  await screen.findByText('Termin')
  fireEvent.keyDown(document.body, { key: 'j' })
  await waitFor(() => expect(router.state.location.pathname).toBe('/mail/m2'))
  expect(router.state.location.searchStr).toContain('unread=true')
  fireEvent.keyDown(document.body, { key: 'k' })
  await waitFor(() => expect(router.state.location.pathname).toBe('/mail/m1'))
})

test('trashing the last open mail by its row button opens the previous mail', async () => {
  const action = spyOn(sdk, 'mailMessageAction').mockImplementation((async () => ({ data: { action_id: 'act', message: row }, response: { status: 200 } })) as never)
  const { router } = setup('rows', '/mail/m3')
  const rowElement = (await screen.findByText('Dritte')).closest('.le-mailrow')!
  fireEvent.click(rowElement.querySelector('button[aria-label="In den Papierkorb"]')!)
  await waitFor(() => expect(router.state.location.pathname).toBe('/mail/m2'))
  await waitFor(() => expect(action.mock.calls[0]?.[0]?.path).toEqual({ message_id: 'm3' }))
})

test('failed archive restores the highlight and the next archive targets the restored row', async () => {
  let fail!: (value: unknown) => void
  const action = spyOn(sdk, 'mailMessageAction').mockImplementation((() => new Promise(resolve => { fail = resolve })) as never)
  setup('rows'); await screen.findByText('Termin')
  fireEvent.keyDown(document.body, { key: 'j' })
  expect(screen.getByText('Termin').closest('.le-mailrow')?.getAttribute('aria-current')).toBe('true')
  fireEvent.keyDown(document.body, { key: 'e' })
  await waitFor(() => expect(action).toHaveBeenCalledTimes(1))
  await waitFor(() => expect(screen.getByText('Zweite').closest('.le-mailrow')?.getAttribute('aria-current')).toBe('true'))
  fail({ response: { status: 502 } })
  await screen.findByText('Das hat nicht geklappt. Lade den Posteingang neu, um zu sehen, wo die Mail jetzt liegt.')
  await waitFor(() => expect(screen.getByText('Termin').closest('.le-mailrow')?.getAttribute('aria-current')).toBe('true'))
  fireEvent.keyDown(document.body, { key: 'e' })
  await waitFor(() => expect(action).toHaveBeenCalledTimes(2))
  expect(action.mock.calls[1]?.[0]?.path).toEqual({ message_id: 'm1' })
})

test('failed removal does not replace a highlight moved by the user', async () => {
  let fail!: (value: unknown) => void
  spyOn(sdk, 'mailMessageAction').mockImplementation((() => new Promise(resolve => { fail = resolve })) as never)
  setup('rows'); await screen.findByText('Termin')
  fireEvent.keyDown(document.body, { key: 'j' })
  fireEvent.keyDown(document.body, { key: 'e' })
  await waitFor(() => expect(screen.getByText('Zweite').closest('.le-mailrow')?.getAttribute('aria-current')).toBe('true'))
  fireEvent.keyDown(document.body, { key: 'j' })
  expect(screen.getByText('Dritte').closest('.le-mailrow')?.getAttribute('aria-current')).toBe('true')
  fail({ response: { status: 502 } })
  await screen.findByText('Das hat nicht geklappt. Lade den Posteingang neu, um zu sehen, wo die Mail jetzt liegt.')
  expect(screen.getByText('Dritte').closest('.le-mailrow')?.getAttribute('aria-current')).toBe('true')
})

test('keyboard archives the selected row but not while typing search', async () => {
  const action = spyOn(sdk, 'mailMessageAction').mockImplementation((async () => ({ data: { action_id: 'act', message: row }, response: { status: 200 } })) as never)
  setup('row'); await screen.findByText('Termin')
  fireEvent.click(screen.getByRole('button', { name: 'Suchen' }))
  const input = screen.getByPlaceholderText('In allen Konten suchen …')
  fireEvent.keyDown(input, { key: 'e' }); expect(action).toHaveBeenCalledTimes(0)
  fireEvent.keyDown(document.body, { key: 'j' }); fireEvent.keyDown(document.body, { key: 'e' })
  await waitFor(() => expect(action).toHaveBeenCalledTimes(1))
  expect(action.mock.calls[0]?.[0]?.body).toEqual({ kind: 'archive' })
})

const rowOf = async (subject: string) => (await screen.findByText(subject)).closest('.le-mailrow') as HTMLElement
const linkOf = (subject: string) => (screen.getByText(subject).closest('.le-mailrow') as HTMLElement).querySelector('.le-mailrow-link')
const archiveFrom = (element: HTMLElement) => { const button = element.querySelector<HTMLButtonElement>('button[aria-label="Archivieren"]')!; act(() => { button.focus() }); fireEvent.click(button) }
// Like the server: an archived mail no longer comes back from the list.
function archivingServer(list: ReturnType<typeof setup>['list'], mode: 'row' | 'rows') {
  const removed = new Set<string>()
  const all = mode === 'row' ? [row] : [row, { ...row, id: 'm2', subject: 'Zweite' }, { ...row, id: 'm3', subject: 'Dritte' }]
  list.mockImplementation((async () => ({ data: { items: all.filter(item => !removed.has(item.id)), next_cursor: null } })) as never)
  return spyOn(sdk, 'mailMessageAction').mockImplementation((async (options: { path: { message_id: string } }) => { removed.add(options.path.message_id); return { data: { action_id: 'act', message: row }, response: { status: 200 } } }) as never)
}

test.each([false, true])('a refused archive restores focus to its row and wraps the permission toast (mobile: %s)', async mobile => {
  let refuse!: () => void
  spyOn(sdk, 'mailMessageAction').mockImplementation((() => new Promise(resolve => {
    refuse = () => resolve({ error: { detail: { code: 'provider_permission_missing' } }, response: { status: 403 } })
  })) as never)
  const { client } = setup('rows', '/mail', mobile, mobile)
  await rowOf('Zweite')
  await settleFetches(client)
  const row = await rowOf('Zweite')
  if (mobile) {
    fireEvent.click(within(row).getByRole('button', { name: 'Weitere Aktionen zu Zweite' }))
    fireEvent.click(await screen.findByRole('menuitem', { name: 'Archivieren' }))
  } else archiveFrom(row)
  await waitFor(() => expect(screen.queryByText('Zweite') === null).toBe(true))
  act(() => refuse())
  await rowOf('Zweite')
  await waitFor(() => expect(document.activeElement === linkOf('Zweite')).toBe(true))
  const toast = await screen.findByRole('alert')
  expect(toast.querySelector('.le-inbox-toast-text--wrap')?.textContent).toContain('unter Konten')
  const close = within(toast).getByRole('button', { name: 'Hinweis schließen' })
  close.focus()
  fireEvent.click(close)
  await waitFor(() => expect(screen.queryByRole('alert')).toBeNull())
  expect(document.activeElement === document.querySelector('.le-inbox-scroll')).toBe(true)
  await settleFetches(client)
})

test.each([false, true])('the mobile row menu shows one shared Gmail hint (paused: %s)', async paused => {
  setup('rows', '/mail', true, true, true, paused)
  const row = await rowOf('Zweite')
  fireEvent.click(within(row).getByRole('button', { name: 'Weitere Aktionen zu Zweite' }))
  const menu = await screen.findByRole('menu')
  const hint = paused ? 'Mail-Aktionen für dieses Konto sind pausiert.' : 'Verfügbar, sobald die Verbindung geprüft ist.'
  expect(within(menu).getAllByText(hint)).toHaveLength(1)
  for (const label of ['Archivieren', 'Als gelesen markieren', 'In den Papierkorb']) {
    expect(within(menu).getByRole('menuitem', { name: label }).getAttribute('aria-disabled')).toBe('true')
  }
})


test('removing a focused row moves the focus to the next row', async () => {
  const { list, client } = setup('rows'); archivingServer(list, 'rows')
  archiveFrom(await rowOf('Zweite'))
  await waitFor(() => expect(screen.queryByText('Zweite')).toBeNull())
  await waitFor(() => expect(document.activeElement).toBe(linkOf('Dritte')))
  await settleFetches(client)
})

test('removing the focused last row moves the focus to the previous row', async () => {
  const { list, client } = setup('rows'); archivingServer(list, 'rows')
  archiveFrom(await rowOf('Dritte'))
  await waitFor(() => expect(screen.queryByText('Dritte')).toBeNull())
  await waitFor(() => expect(document.activeElement).toBe(linkOf('Zweite')))
  await settleFetches(client)
})

test('removing the only focused row moves the focus to the list', async () => {
  const { list, client } = setup('row'); archivingServer(list, 'row')
  archiveFrom(await rowOf('Termin'))
  await waitFor(() => expect(screen.queryByText('Termin')).toBeNull())
  await waitFor(() => expect(document.activeElement?.classList.contains('le-inbox-scroll')).toBe(true))
  await settleFetches(client)
})

test('a keyboard removal without focus in the row leaves the focus alone', async () => {
  const { list } = setup('rows'); const action = archivingServer(list, 'rows')
  await rowOf('Termin')
  ;(document.activeElement as HTMLElement | null)?.blur()
  fireEvent.keyDown(document.body, { key: 'j' }); fireEvent.keyDown(document.body, { key: 'e' })
  await waitFor(() => expect(action).toHaveBeenCalledTimes(1))
  await waitFor(() => expect(screen.queryByText('Termin')).toBeNull())
  expect(document.activeElement).toBe(document.body)
})

test('selection mode, row tap, avatar range and escape', async () => {
  const { router } = setup('rows')
  await screen.findByText('Termin')
  fireEvent.click(screen.getByRole('button', { name: 'Auswählen' }))
  expect(screen.getByText('Keine ausgewählt')).toBeTruthy()
  fireEvent.click(screen.getByText('Termin'))
  expect(screen.getByText('1 ausgewählt')).toBeTruthy()
  fireEvent.click(screen.getByRole('button', { name: 'Auswählen: Dritte' }), { shiftKey: true })
  expect(screen.getByText('3 ausgewählt')).toBeTruthy()
  expect(router.state.location.pathname).toBe('/mail')
  fireEvent.keyDown(document.body, { key: 'Escape' })
  expect(screen.queryByText('3 ausgewählt')).toBeNull()
  fireEvent.click(screen.getByRole('button', { name: 'Auswählen: Zweite' }))
  expect(screen.getByText('1 ausgewählt')).toBeTruthy()
  expect(screen.getByRole('button', { name: 'Auswählen: Zweite' }).getAttribute('aria-pressed')).toBe('true')
  fireEvent.click(screen.getByRole('button', { name: 'Auswahl beenden' }))
  expect(screen.queryByText('1 ausgewählt')).toBeNull()
  // Outside the selection mode the list leaves Escape to the browser.
  expect(fireEvent.keyDown(document.body, { key: 'Escape' })).toBe(true)
})

test('select all in trash skips provider imports and keeps local actions', async () => {
  setup('mixedTrash', '/mail?folder=TRASH')
  const imported = await rowOf('Termin')
  expect(imported.querySelector('button:not(.le-mailrow-link)')).toBeNull()
  fireEvent.click(screen.getByRole('button', { name: 'Auswählen' }))
  fireEvent.click(screen.getByRole('button', { name: 'Alle auswählen' }))
  expect(screen.getByText('1 ausgewählt')).toBeTruthy()
  expect(imported.querySelector('button:not(.le-mailrow-link)')).toBeNull()
  expect(screen.getByRole('button', { name: 'Als gelesen markieren' }).hasAttribute('disabled')).toBe(false)
})

test('select all caps at 100 and coarse controls are large', async () => {
  setup('many', '/mail', true)
  await screen.findByText('Mail 0')
  expect(screen.getByRole('button', { name: 'Auswählen' }).classList.contains('le-icon-btn--lg')).toBe(true)
  fireEvent.click(screen.getByRole('button', { name: 'Auswählen' }))
  for (const name of ['Auswahl beenden', 'Archivieren', 'Als gelesen markieren', 'In den Papierkorb', 'Als Spam markieren']) expect(screen.getByRole('button', { name }).classList.contains('le-icon-btn--lg')).toBe(true)
  fireEvent.click(screen.getByRole('button', { name: 'Alle auswählen' }))
  expect(screen.getByText('100 ausgewählt')).toBeTruthy()
  expect(screen.getByText('Höchstens 100 Mails auf einmal.')).toBeTruthy()
})

test('mobile selection bar uses large icon targets', async () => {
  setup('row', '/mail', false, true)
  await screen.findByText('Termin')
  fireEvent.click(screen.getByRole('button', { name: 'Auswählen' }))
  for (const name of ['Auswahl beenden', 'Archivieren', 'Als gelesen markieren', 'In den Papierkorb', 'Als Spam markieren']) expect(screen.getByRole('button', { name }).classList.contains('le-icon-btn--lg')).toBe(true)
})

test('keyboard selection and bulk archive remove optimistically and undo as a group', async () => {
  let finish!: (value: unknown) => void
  const action = spyOn(sdk, 'mailMessagesBulkAction').mockImplementation((() => new Promise(resolve => { finish = resolve })) as never)
  const undo = spyOn(sdk, 'mailActionsUndo').mockImplementation((async () => ({ data: { restored: ['a1', 'a2'], skipped: [], expired: [], failed: [] } })) as never)
  setup('rows')
  await screen.findByText('Termin')
  fireEvent.keyDown(document.body, { key: 'j' }); fireEvent.keyDown(document.body, { key: 'x' })
  fireEvent.keyDown(document.body, { key: 'j' }); fireEvent.keyDown(document.body, { key: 'x' })
  expect(screen.getByText('2 ausgewählt')).toBeTruthy()
  fireEvent.keyDown(document.body, { key: 'e' })
  await waitFor(() => expect(action).toHaveBeenCalledTimes(1))
  expect(screen.queryByText('Termin')).toBeNull()
  expect(screen.queryByText('Zweite')).toBeNull()
  expect(action.mock.calls[0]?.[0]?.body).toEqual({ message_ids: ['m1', 'm2'], kind: 'archive' })
  await act(async () => finish({ data: { results: [{ message_id: 'm1', status: 'done', action_id: 'a1', message: row }, { message_id: 'm2', status: 'done', action_id: 'a2', message: row }] }, response: { ok: true } }))
  expect(await screen.findByText('2 Mails archiviert.')).toBeTruthy()
  fireEvent.click(screen.getByText('Rückgängig'))
  await waitFor(() => expect(undo).toHaveBeenCalledTimes(1))
  expect(undo.mock.calls[0]?.[0]?.body).toEqual({ action_ids: ['a1', 'a2'] })
})

test('read action follows the selected read states', async () => {
  const action = spyOn(sdk, 'mailMessagesBulkAction').mockImplementation((async () => ({ data: { results: [{ message_id: 'm1', status: 'done', action_id: 'a1', message: { ...row, is_read: true } }] }, response: { ok: true } })) as never)
  const { client } = setup('row')
  await screen.findByText('Termin')
  fireEvent.click(screen.getByRole('button', { name: 'Auswählen: Termin' }))
  fireEvent.click(screen.getByRole('button', { name: 'Als gelesen markieren' }))
  await waitFor(() => expect(action.mock.calls[0]?.[0]?.body.kind).toBe('mark_read'))
  await screen.findByText('1 Mail als gelesen markiert.')
  // Set the current cache explicitly, independent of the mocked server's refetch.
  const matches = client.getQueriesData<{ pages: { items: (typeof row)[] }[] }>({ queryKey: ['messages'] })
  for (const [key, data] of matches) if (data) client.setQueryData(key, { ...data, pages: data.pages.map(page => ({ ...page, items: page.items.map(item => ({ ...item, is_read: true })) })) })
  await waitFor(() => expect(screen.getByRole('button', { name: 'Auswählen: Termin' })).toBeTruthy())
  fireEvent.click(screen.getByRole('button', { name: 'Auswählen: Termin' }))
  fireEvent.click(screen.getByRole('button', { name: 'Als ungelesen markieren' }))
  await waitFor(() => expect(action.mock.calls[1]?.[0]?.body.kind).toBe('mark_unread'))
})

test('changing filters clears the selection', async () => {
  setup('row')
  await screen.findByText('Termin')
  fireEvent.click(screen.getByRole('button', { name: 'Auswählen: Termin' }))
  expect(screen.getByText('1 ausgewählt')).toBeTruthy()
  fireEvent.click(screen.getByRole('button', { name: 'Ungelesen' }))
  await waitFor(() => expect(screen.queryByText('1 ausgewählt')).toBeNull())
  expect(screen.getByRole('button', { name: 'Auswählen' })).toBeTruthy()
})

test('selection mode disables swipe and hides row actions', async () => {
  spyOn(sdk, 'settingsUiGet').mockImplementation((async () => ({ data: { swipe_left: 'archive', swipe_right: 'toggle_read', revision: 1 }, response: { ok: true } })) as never)
  const action = spyOn(sdk, 'mailMessageAction')
  const { client } = setup('row', '/mail', true)
  const element = (await screen.findByText('Termin')).closest<HTMLElement>('.le-mailrow')!
  await waitFor(() => expect(client.getQueryState(['ui-settings'])?.status).toBe('success'))
  fireEvent.click(screen.getByRole('button', { name: 'Auswählen' }))
  expect(element.querySelector('.le-mailrow-more')).toBeNull()
  const event = new MouseEvent('pointerdown', { bubbles: true, clientX: 200, clientY: 100 })
  Object.defineProperties(event, { pointerId: { value: 1 }, pointerType: { value: 'touch' }, isPrimary: { value: true } })
  const capture = spyOn(element, 'setPointerCapture')
  fireEvent(element, event)
  expect(capture).not.toHaveBeenCalled()
  expect(action).not.toHaveBeenCalled()
})

test('a mixed selection keeps every message and explains why actions are blocked', async () => {
  const bulk = spyOn(sdk, 'mailMessagesBulkAction')
  setup('rows', '/mail', false, false, true)
  await screen.findByText('Zweite')
  fireEvent.click(screen.getByRole('button', { name: 'Auswählen: Termin' }))
  fireEvent.click(screen.getByRole('button', { name: 'Auswählen: Zweite' }))
  expect(await screen.findByText(/Einige Aktionen sind für die ausgewählten Mails nicht verfügbar/)).toBeTruthy()
  const trash = screen.getByRole('button', { name: 'In den Papierkorb' })
  expect(trash.hasAttribute('disabled')).toBe(true)
  fireEvent.click(trash)
  fireEvent.keyDown(document.body, { key: 'Delete' })
  expect(bulk).not.toHaveBeenCalled()
  expect(screen.getByText('2 ausgewählt')).toBeTruthy()
})

const unsupportedSelection = 'Einige Aktionen sind für die ausgewählten Mails nicht verfügbar. Wähle dafür nur Mails aus Konten aus, die die Aktion unterstützen.'
const toastText = () => document.querySelector<HTMLElement>('.le-inbox-toast .le-inbox-toast-text')

test.each([['E', 'e'], ['U', 'u'], ['#', '#'], ['Delete', 'Delete']])('the %s shortcut on an unsupported, unpaused selection wraps the full guidance in the toast', async (_name, key) => {
  const bulk = spyOn(sdk, 'mailMessagesBulkAction')
  setup('rows', '/mail', false, false, true)
  await screen.findByText('Zweite')
  fireEvent.click(screen.getByRole('button', { name: 'Auswählen: Termin' }))
  fireEvent.click(screen.getByRole('button', { name: 'Auswählen: Zweite' }))
  fireEvent.keyDown(document.body, { key, shiftKey: key === '#' })
  await waitFor(() => expect(toastText()?.textContent).toBe(unsupportedSelection))
  expect(toastText()?.classList.contains('le-inbox-toast-text--wrap')).toBe(true)
  expect(bulk).not.toHaveBeenCalled()
})

test('negative case: a short selection notice keeps its single line', async () => {
  setup('rows', '/mail', false, false, true)
  await screen.findByText('Zweite')
  fireEvent.click(screen.getByRole('button', { name: 'Auswählen' }))
  fireEvent.keyDown(document.body, { key: 'v' })
  await waitFor(() => expect(toastText()?.textContent).toBe('Wähle zuerst eine Mail.'))
  expect(toastText()?.classList.contains('le-inbox-toast-text--wrap')).toBe(false)
})

test('a Gmail Studio row explains unavailable actions on hover and focus', async () => {
  const action = spyOn(sdk, 'mailMessageAction')
  setup('rows', '/mail', false, false, true)
  const row = (await screen.findByText('Zweite')).closest<HTMLElement>('.le-mailrow')!
  const hint = 'Verfügbar, sobald die Verbindung geprüft ist.'
  expect(within(row).queryByText(hint)).toBeNull()
  const archive = within(row).getByRole('button', { name: 'Archivieren' })
  expect(archive.getAttribute('aria-disabled')).toBe('true')
  fireEvent.mouseEnter(archive)
  expect((await screen.findByRole('tooltip')).textContent).toBe(hint)
  fireEvent.mouseLeave(archive)
  expect(screen.queryByRole('tooltip')).toBeNull()
  fireEvent.keyDown(document.body, { key: 'Tab' })
  act(() => { archive.focus() })
  expect(document.activeElement).toBe(archive)
  const tooltip = screen.getByRole('tooltip')
  expect(tooltip.textContent).toBe(hint)
  expect(archive.getAttribute('aria-describedby')).toBe(tooltip.id)
  fireEvent.click(archive)
  expect(action).not.toHaveBeenCalled()
  expect(screen.getByText('Zweite')).toBeTruthy()
})

test('a swipe on Gmail Studio explains the restriction without an action', async () => {
  spyOn(sdk, 'settingsUiGet').mockImplementation((async () => ({ data: { swipe_left: 'trash', swipe_right: 'archive', revision: 1 }, response: { ok: true } })) as never)
  const action = spyOn(sdk, 'mailMessageAction')
  const { client } = setup('rows', '/mail', true, true, true)
  const element = (await screen.findByText('Zweite')).closest<HTMLElement>('.le-mailrow')!
  await waitFor(() => expect(client.getQueryState(['ui-settings'])?.status).toBe('success'))
  element.getBoundingClientRect = () => ({ width: 300, height: 100, left: 0, right: 300, top: 0, bottom: 100, x: 0, y: 0, toJSON() {} })
  const pointer = (type: string, x: number) => {
    const event = new MouseEvent(type, { bubbles: true, clientX: x, clientY: 100 })
    Object.defineProperties(event, { pointerId: { value: 1 }, pointerType: { value: 'touch' }, isPrimary: { value: true } })
    fireEvent(element, event)
  }
  pointer('pointerdown', 200); pointer('pointermove', 300); pointer('pointerup', 300)
  const hint = 'Verfügbar, sobald die Verbindung geprüft ist.'
  expect((await screen.findByRole('alert')).textContent).toBe(hint)
  expect(screen.getAllByText(hint)).toHaveLength(1)
  expect(action).not.toHaveBeenCalled()
  expect(screen.getByText('Zweite')).toBeTruthy()
})

// The sync time sits in the list header, except where the sidebar already shows it (desktop and wide).
test.each([['a phone', true, 1280, true], ['a tablet', false, 800, true], ['a desktop', false, 1280, false], ['a wide screen', false, 1600, false]] as const)('"Stand" is shown on %s', async (_name, mobile, width, shows) => {
  const { client } = setup('row', '/mail', false, mobile, false, false, true, width)
  await screen.findByText('Termin')
  await waitFor(() => expect(client.getQueryState(['summary'])?.status).toBe('success'))
  await settle()
  expect(screen.queryAllByText(/Stand /u)).toHaveLength(shows ? 1 : 0)
})

test.each([false, true])('the folder menu switches between indexed folders and inbox (phone: %s)', async mobile => {
  const account = mobile ? ['a'] : undefined
  const path = '/mail?app_folder=folder' + (account ? '&account=' + encodeURIComponent(JSON.stringify(account)) : '')
  const { list } = setup('empty', path, mobile, mobile)
  let current = 'Ordner: Projects'
  for (const [name, folder] of [['Gesendet', 'SENT'], ['Archiv', 'ARCHIVE'], ['Spam', 'SPAM'], ['Papierkorb', 'TRASH'], ['Posteingang', undefined]] as const) {
    fireEvent.click(await screen.findByRole('button', { name: current }))
    fireEvent.click(await within(screen.getByRole('menu')).findByText(name, { exact: true }))
    await waitFor(() => expect(list.mock.lastCall?.[0]?.query).toEqual({
      cursor: undefined, ...(folder ? { folder } : {}), ...(account ? { account_id: account } : {}),
    }))
    if (!mobile) expect(await screen.findByRole('heading', { name })).toBeTruthy()
    current = name
  }
  if (mobile) expect(screen.getByText(/^1 ungelesen/u)).toBeTruthy()
})

test.each([
  ['SENT', false, false, false],
  ['ARCHIVE', false, true, true],
  ['TRASH', false, false, true],
] as const)('%s rows and selection offer only the actions for that folder', async (folder, archive, trash, read) => {
  const action = spyOn(sdk, 'mailMessageAction')
  const bulk = spyOn(sdk, 'mailMessagesBulkAction')
  setup('row', '/mail?folder=' + folder, false, false, false, false, false, 1280, {}, folder)
  await screen.findByText('Termin')
  const buttons = [['Archivieren', archive], ['In den Papierkorb', trash], ['Als gelesen markieren', read]] as const
  for (const [name, shown] of buttons) expect(Boolean(screen.queryByRole('button', { name }))).toBe(shown)
  fireEvent.click(screen.getByRole('button', { name: 'Auswählen: Termin' }))
  for (const [name, shown] of buttons) expect(Boolean(screen.queryByRole('button', { name }))).toBe(shown)
  if (folder === 'SENT') {
    for (const key of ['e', 'u', '#']) fireEvent.keyDown(document.body, { key })
  }
  expect(action).not.toHaveBeenCalled()
  expect(bulk).not.toHaveBeenCalled()
})

test('folder filter selects the global app-side folder', async () => {
  const { router, list } = setup('row')
  fireEvent.click(await screen.findByRole('button', { name: 'Ordner und Labels' }))
  expect(await screen.findByRole('menuitem', { name: 'Label: Projects' })).toBeTruthy()
  fireEvent.click(await screen.findByRole('menuitem', { name: 'Ordner: Projects' }))
  await waitFor(() => expect(router.state.location.searchStr).toContain('app_folder='))
  expect(await screen.findByRole('heading', { name: 'Ordner: Projects' })).toBeTruthy()
  await waitFor(() => expect(list.mock.calls.some(([options]) => options?.query?.app_folder_id === 'folder')).toBe(true))
})

test('named provider folders filter the list per account, unsupported accounts show no group', async () => {
  // Account "a" has a named folder; the second account (limited) has no folder support.
  const { router, list, client } = setup('rows', '/mail', false, false, true, false, false, 1280, { a: [{ key: 'PROVIDER:child', name: 'April' }] })
  fireEvent.click(await screen.findByRole('button', { name: 'Anbieter-Ordner und Labels' }))
  const menu = await screen.findByRole('menu', { name: 'Anbieter-Ordner und Labels' })
  expect(within(menu).getByRole('group', { name: 'ich@example.com' })).toBeTruthy()
  expect(within(menu).queryByRole('group', { name: 'Studio' })).toBeNull()
  fireEvent.click(within(menu).getByRole('menuitemradio', { name: 'April' }))
  await waitFor(() => expect(router.state.location.searchStr).toContain('provider_folder='))
  expect(await screen.findByRole('heading', { name: 'April' })).toBeTruthy()
  await waitFor(() => expect(list.mock.calls.some(([options]) => options?.query?.folder === 'PROVIDER:child' && options?.query?.account_id?.[0] === 'a')).toBe(true))
  // Back to the inbox through the same menu.
  fireEvent.click(await screen.findByRole('button', { name: 'April' }))
  fireEvent.click(await screen.findByRole('menuitem', { name: 'Posteingang' }))
  await waitFor(() => expect(router.state.location.searchStr).not.toContain('provider_folder='))
  await settleFetches(client)
})

test('an indexed provider folder with no known name stays selectable without showing its key', async () => {
  const { client, list } = setup('row', '/mail', false, false, false, false, false, 1280, {
    a: [{ key: 'PROVIDER:opaque-one', name: '' }, { key: 'PROVIDER:opaque-two', name: '' }],
  })
  fireEvent.click(await screen.findByRole('button', { name: 'Anbieter-Ordner und Labels' }))
  expect(await screen.findByRole('menuitemradio', { name: 'Ordner ohne verfügbaren Namen · 1' })).toBeTruthy()
  fireEvent.click(screen.getByRole('menuitemradio', { name: 'Ordner ohne verfügbaren Namen · 2' }))
  expect(await screen.findByRole('heading', { name: 'Ordner ohne verfügbaren Namen · 2' })).toBeTruthy()
  expect(screen.queryByText(/opaque-/u)).toBeNull()
  await waitFor(() => expect(list.mock.calls.some(([options]) => options?.query?.folder === 'PROVIDER:opaque-two' && options?.query?.account_id?.[0] === 'a')).toBe(true))
  await settleFetches(client)
})

test('no provider folder menu while no account has a named folder', async () => {
  const { client } = setup('row', '/mail', false, false, true)
  await screen.findByText('Termin')
  await settleFetches(client)
  expect(screen.queryByRole('button', { name: 'Anbieter-Ordner und Labels' })).toBeNull()
})

test('the inbox refresh reloads the provider folder list without waiting for its cache', async () => {
  spyOn(sdk, 'mailSyncAll').mockImplementation((async () => ({ data: {}, response: { ok: true, status: 202 } })) as never)
  const { providerFolders } = setup('row', '/mail', false, false, false, false, false, 1280, { a: [{ key: 'PROVIDER:child', name: 'April' }] })
  await screen.findByText('Termin')
  await waitFor(() => expect(providerFolders.mock.calls.length).toBeGreaterThan(0))
  const before = providerFolders.mock.calls.length
  fireEvent.click(screen.getByRole('button', { name: 'Jetzt abrufen' }))
  // The refresh invalidates the folder queries, so a folder that appeared at the provider shows up now.
  await waitFor(() => expect(providerFolders.mock.calls.length).toBeGreaterThan(before))
})

test('two accounts with the same mailbox name keep heading and checked state per account', async () => {
  // Both accounts have a folder with the same key and name; only the account disambiguates.
  const folders = { a: [{ key: 'PROVIDER:Projects', name: 'Projects' }], limited: [{ key: 'PROVIDER:Projects', name: 'Projects' }] }
  const { router, list } = setup('rows', '/mail', false, false, true, false, false, 1280, folders)
  fireEvent.click(await screen.findByRole('button', { name: 'Anbieter-Ordner und Labels' }))
  const menu = await screen.findByRole('menu', { name: 'Anbieter-Ordner und Labels' })
  fireEvent.click(within(within(menu).getByRole('group', { name: 'Studio' })).getByRole('menuitemradio', { name: 'Projects' }))
  await waitFor(() => expect(router.state.location.searchStr).toContain('provider_folder='))
  expect(router.state.location.search).toMatchObject({ provider_folder: 'PROVIDER:Projects', account: ['limited'] })
  expect(await screen.findByRole('heading', { name: 'Projects' })).toBeTruthy()
  await waitFor(() => expect(list.mock.calls.some(([options]) => options?.query?.folder === 'PROVIDER:Projects' && options?.query?.account_id?.[0] === 'limited')).toBe(true))
  // The checked item belongs to the chosen account, not to every account with that key.
  fireEvent.click(await screen.findByRole('button', { name: 'Projects' }))
  const reopened = await screen.findByRole('menu', { name: 'Anbieter-Ordner und Labels' })
  const mine = within(within(reopened).getByRole('group', { name: 'Studio' })).getByRole('menuitemradio', { name: 'Projects' })
  const other = within(within(reopened).getByRole('group', { name: 'ich@example.com' })).getByRole('menuitemradio', { name: 'Projects' })
  expect(mine.getAttribute('aria-checked')).toBe('true')
  expect(other.getAttribute('aria-checked')).toBe('false')
})

test('a stored folder whose key exceeds the byte limit stays selectable in the browser', async () => {
  // The folder endpoint merges folders that already hold indexed mail even above the shared byte
  // limit (synthetic 2,049-byte key); the browser offers them like any other folder and filters
  // the list by them. New moves to such a key stay refused in the API.
  const key = 'PROVIDER:' + 'z'.repeat(2049 - 'PROVIDER:'.length)
  expect(key.length).toBe(2049)
  const { router, list } = setup('rows', '/mail', false, false, false, false, false, 1280, { a: [{ key, name: 'Sehr langer Ordner' }] })
  fireEvent.click(await screen.findByRole('button', { name: 'Anbieter-Ordner und Labels' }))
  const menu = await screen.findByRole('menu', { name: 'Anbieter-Ordner und Labels' })
  fireEvent.click(within(menu).getByRole('menuitemradio', { name: 'Sehr langer Ordner' }))
  await waitFor(() => expect(router.state.location.searchStr).toContain('provider_folder='))
  expect(router.state.location.search).toMatchObject({ provider_folder: key, account: ['a'] })
  expect(await screen.findByRole('heading', { name: 'Sehr langer Ordner' })).toBeTruthy()
  await waitFor(() => expect(list.mock.calls.some(([options]) => options?.query?.folder === key && options?.query?.account_id?.[0] === 'a')).toBe(true))
})

test('mail in a named provider folder offers no archive, trash or spam in the list', async () => {
  // The list answers mail whose indexed folder is a named provider folder.
  setup('row', '/mail', false, false, false, false, false, 1280, {}, 'PROVIDER:child')
  const element = (await screen.findByText('Termin')).closest<HTMLElement>('.le-mailrow')!
  // The inline row actions keep the read toggle but drop archive and trash.
  expect(within(element).getByRole('button', { name: 'Als gelesen markieren' })).toBeTruthy()
  expect(within(element).queryByRole('button', { name: 'Archivieren' })).toBeNull()
  expect(within(element).queryByRole('button', { name: 'In den Papierkorb' })).toBeNull()
  // The row menu offers the same reduced set (menu names carry their shortcut hints).
  fireEvent.click(within(element).getByRole('button', { name: 'Weitere Aktionen zu Termin' }))
  const menu = await screen.findByRole('menu')
  expect(within(menu).queryByRole('menuitem', { name: `Archivieren (${shortcutHint('archive', 'de')})` })).toBeNull()
  expect(within(menu).queryByRole('menuitem', { name: `In den Papierkorb (${shortcutHint('trash', 'de')})` })).toBeNull()
  expect(within(menu).getByRole('menuitem', { name: `Als gelesen markieren (${shortcutHint('read', 'de')})` })).toBeTruthy()
  fireEvent.keyDown(menu, { key: 'Escape' })
  // The selection bar drops archive, trash and spam for such a selection.
  fireEvent.click(await screen.findByRole('button', { name: 'Auswählen' }))
  fireEvent.click(await screen.findByRole('button', { name: 'Auswählen: Termin' }))
  expect(await screen.findByRole('button', { name: 'Auswahl beenden' })).toBeTruthy()
  expect(screen.queryByRole('button', { name: 'Archivieren' })).toBeNull()
  expect(screen.queryByRole('button', { name: 'In den Papierkorb' })).toBeNull()
  expect(screen.queryByRole('button', { name: 'Als Spam markieren' })).toBeNull()
  expect(screen.getByRole('button', { name: 'Als gelesen markieren' })).toBeTruthy()
})

test('the provider picker opens an account-scoped Gmail label and resets it with the account filter', async () => {
  const { router, list } = setup('empty', '/mail', false, false, false, false, false, 800, {
    a: [{ key: 'Label_4', name: 'Projects/Spring' }],
  })
  fireEvent.click(await screen.findByRole('button', { name: 'Anbieter-Ordner und Labels' }))
  fireEvent.click(await screen.findByText('Projects/Spring'))
  await waitFor(() => expect(router.state.location.search).toEqual({ account: ['a'], provider_label: 'Label_4' }))
  await waitFor(() => expect(list.mock.lastCall?.[0]?.query).toMatchObject({ account_id: ['a'], provider_label_id: 'Label_4' }))
  expect(await screen.findByRole('heading', { name: 'Projects/Spring' })).toBeTruthy()
  fireEvent.click(screen.getByRole('button', { name: 'ich@example.com' }))
  fireEvent.click(await screen.findByText('Alle Konten'))
  await waitFor(() => expect(router.state.location.search).toEqual({}))
})

test('read and unread actions refresh the selected Gmail label count from the server', async () => {
  let unread = 1
  const action = spyOn(sdk, 'mailMessageAction').mockImplementation((async (options: { body: { kind: string } }) => {
    unread = options.body.kind === 'mark_read' ? 0 : 1
    return { data: { action_id: `changed-${unread}`, message: { ...row, is_read: unread === 0 } }, response: { status: 200 } }
  }) as never)
  const { client, providerFolders, router } = setup('row', '/mail?account=%5B%22a%22%5D&provider_label=Label_1')
  const inventory = ['mail-navigation', 'account', 'a']
  providerFolders.mockImplementation(async () => ({
    data: { status: 'ready', unread, nodes: [{ id: 'Label_1', target: 'Label_1', kind: 'label', name: 'Projects', path: 'Projects', unread }] },
  }) as never)
  await screen.findByText('Termin')
  await waitFor(() => expect(client.getQueryData(inventory)).toMatchObject({ unread: 1 }))
  for (const [label, count] of [['Als gelesen markieren', 0], ['Als ungelesen markieren', 1]] as const) {
    fireEvent.click(screen.getByRole('button', { name: 'Weitere Aktionen zu Termin' }))
    fireEvent.click(await screen.findByRole('menuitem', { name: new RegExp(`^${label}`, 'u') }))
    await waitFor(() => expect(client.getQueryData(inventory)).toMatchObject({ unread: count }))
    expect(router.state.location.search).toEqual({ account: ['a'], provider_label: 'Label_1' })
  }
  expect(action).toHaveBeenCalledTimes(2)
})
