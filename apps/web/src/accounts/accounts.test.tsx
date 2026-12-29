import { mailCapabilities } from '../test/mailCapabilities'
import { afterEach, expect, mock, spyOn, test } from 'bun:test'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { createMemoryHistory, createRootRoute, createRoute, createRouter, Outlet, RouterProvider } from '@tanstack/react-router'
import { act, render, screen, cleanup, fireEvent, waitFor, within } from '@testing-library/react'
import * as sdk from '../api/generated/sdk.gen'
import type { AccountOptionsOut, AccountOut } from '../api/generated/types.gen'
import { AccountCard } from '../ds/AccountCard'
import { AccountsPage } from './AccountsPage'
import { AccountBackfill } from './AccountBackfill'
import { I18nProvider } from '../i18n/I18n'
import { redirect } from './redirect'

const account: AccountOut = { action_capabilities: mailCapabilities(), id: 'a1', email_address: 'x@yahoo.com', display_name: 'Privat', provider: 'imap', auth_type: 'imap_password', connection: 'imap', state: 'never', error_code: '', last_sync_at: null, message_count: 0, unread: 0, color_index: 0, is_active: true, created_at: '', updated_at: '' }
const originalMatchMedia = window.matchMedia
afterEach(() => { cleanup(); mock.restore(); window.matchMedia = originalMatchMedia })
// Lets queries the page starts on mount settle inside act() before the test ends.
const settle = () => act(async () => { await new Promise(resolve => setTimeout(resolve, 0)) })
const props = { onSync: () => {}, onReconnect: () => {}, onRename: () => {}, onRemove: () => {} }
const options: AccountOptionsOut = { gmail_connector: false, outlook_connector: false, google_oauth: true, microsoft_oauth: false, imap_presets: [{ domain: 'yahoo.com', imap_host: 'imap.mail.yahoo.com', smtp_host: 'smtp.mail.yahoo.com' }] }
function setup(mode: 'row' | 'empty' | 'error' | 'loading' = 'row', path = '/accounts', item = account, extra: AccountOut[] = [], available = options, connectorNames: string[] = [], optionsMode: 'ready' | 'error' | 'loading' = 'ready', connectorsMode: 'ready' | 'loading' | 'error' = 'ready') {
  window.matchMedia = (() => ({ matches: true, addEventListener() {}, removeEventListener() {} })) as unknown as typeof window.matchMedia
  spyOn(sdk, 'calendarSourcesList').mockResolvedValue({ data: [] } as never)
  const list = spyOn(sdk, 'mailAccountsList').mockImplementation((async () => { if (mode === 'loading') return await new Promise(() => {}); if (mode === 'error') throw new Error('offline'); return { data: mode === 'empty' ? [] : [item, ...extra] } }) as never)
  const optionList = spyOn(sdk, 'mailAccountOptions').mockImplementation((async () => { if (optionsMode === 'loading') return await new Promise(() => {}); if (optionsMode === 'error') throw new Error('offline'); return { data: available } }) as never)
  let releaseConnectors!: (names: string[]) => void
  const connectorList = spyOn(sdk, 'mailConnectorsList').mockImplementation((async () => {
    if (connectorsMode === 'loading') return await new Promise(resolve => { releaseConnectors = names => resolve({ data: names.map(name => ({ id: name, name })) }) })
    if (connectorsMode === 'error') throw new Error('offline')
    return { data: connectorNames.map(name => ({ id: name, name })) }
  }) as never)
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const root = createRootRoute({ component: () => <QueryClientProvider client={client}><Outlet /></QueryClientProvider> })
  const page = createRoute({ getParentRoute: () => root, path: '/accounts', validateSearch: (search: Record<string, unknown>) => search, component: AccountsPage })
  const router = createRouter({ routeTree: root.addChildren([page]), history: createMemoryHistory({ initialEntries: [path] }) })
  const view = render(<RouterProvider router={router} />)
  // `releaseConnectors` is assigned only when the panel requests the connector list, so hand out a
  // function that reads the current value instead of the value at setup time.
  return { router, list, view, client, optionList, connectorList, releaseConnectors: (names: string[]) => releaseConnectors(names) }
}

test('accounts hold only mail accounts: no calendar heading, source or request', async () => {
  setup()
  await screen.findByRole('heading', { name: 'Verbundene Konten' })
  await settle()
  expect(screen.queryByRole('heading', { name: /Kalender/u })).toBeNull()
  expect(screen.queryByRole('button', { name: 'Kalender abonnieren' })).toBeNull()
  expect(document.getElementById('calendar-sources')).toBeNull()
  expect(sdk.calendarSourcesList).not.toHaveBeenCalled()
})

test('the provider choice is the only entry to connecting an account', async () => {
  setup()
  await screen.findByRole('button', { name: /Anderer Anbieter/u })
  await screen.findByRole('button', { name: 'Alle abrufen' })
  expect(screen.getAllByRole('heading', { name: 'Konto verbinden' })).toHaveLength(1)
  expect(screen.queryByRole('button', { name: 'Konto verbinden' })).toBeNull()
  await settle()
})

test('coarse pointer account actions and notice links use large touch targets', async () => {
  const css = await Bun.file(new URL('../styles/ds-app.css', import.meta.url)).text()
  const rule = css.match(/@media \(pointer: coarse\) \{ (\.le-accounts-refresh[^{}]+)\{ ([^{}]+) \} \.le-notice \.le-link \{ ([^{}]+) \} \}/u)
  expect(rule).toBeTruthy()
  expect(rule?.[1]).toContain('.le-account-actions .le-btn')
  expect(rule?.[2]).toContain('min-height: var(--control-height-lg)')
  for (const property of ['display: inline-flex', 'align-items: center', 'min-width: var(--control-height-lg)', 'min-height: var(--control-height-lg)']) expect(rule?.[3]).toContain(property)
})

test('the provider subtitles may wrap inside their option, although buttons do not wrap', async () => {
  // At 13 px "iCloud, Yahoo und andere über IMAP mit App-Passwort" needs 343 px; beside an account list the option is 316 px wide.
  const [ds, app] = await Promise.all(['ds.css', 'ds-app.css'].map(name => Bun.file(new URL(`../styles/${name}`, import.meta.url)).text()))
  expect(ds).toMatch(/^\.le-btn \{[^}]*white-space: nowrap;/mu)
  expect(app).toMatch(/^\.le-connect-option-text \{[^}]*white-space: normal;/mu)
})

test('accounts scroll area is bounded by the viewport', async () => {
  const css = await Bun.file(new URL('../styles/ds-app.css', import.meta.url)).text()
  const app = css.match(/\.le-app:has\(\.le-accounts-scroll\)[^{]*\{([^}]*)\}/u)?.[1]
  const sheet = css.match(/\.le-sheet:has\(\.le-accounts-scroll\) \{([^}]*)\}/u)?.[1]
  const scroll = css.match(/\.le-accounts-scroll \{([^}]*)\}/u)?.[1]
  for (const property of ['height: 100dvh', 'overflow: hidden']) expect(app).toContain(property)
  expect(sheet).toContain('min-height: 0')
  for (const property of ['flex: 1', 'min-height: 0', 'overflow-y: auto']) expect(scroll).toContain(property)
})

test('the footnote is a small block paragraph below the list and the connect panel is as tall as its content', async () => {
  const css = await Bun.file(new URL('../styles/ds-app.css', import.meta.url)).text()
  expect(css).toMatch(/\.le-accounts-layout \{[^}]*display: flex;[^}]*align-items: flex-start;/u)
  expect(css).toMatch(/\.le-accounts-note \{[^}]*margin: var\(--space-4\) var\(--space-1\) 0;/u)
  setup('row')
  const note = await screen.findByText('Entfernst du ein Konto, löscht liam-e nur seine Kopie der Mails. Beim Anbieter bleibt alles, wie es ist.')
  expect(note.tagName).toBe('P')
  expect(note.classList.contains('small')).toBe(true)
  expect(note.classList.contains('le-muted')).toBe(true)
  expect(note.previousElementSibling?.tagName).toBe('UL')
  await settle()
})

test('the connect panel has 20 px inner padding on the 4 px grid', async () => {
  const css = await Bun.file(new URL('../styles/ds-app.css', import.meta.url)).text()
  expect(css).toMatch(/\.le-accounts-connect \{[^}]*padding: calc\(var\(--space-4\) \+ var\(--space-1\)\);/u)
})

test('account cards have spaced lists, and on phones only a visible button moves the actions below the content', async () => {
  const css = await Bun.file(new URL('../styles/ds-app.css', import.meta.url)).text()
  expect(css).toMatch(/\.le-accounts-list > h2 \{[^}]*margin: 0 0 var\(--space-5\);/u)
  expect(css).toMatch(/\.le-accounts-list ul \{[^}]*display: flex;[^}]*flex-direction: column;[^}]*gap: var\(--space-3\);/u)
  expect(css).toMatch(/@media \(max-width: 639px\) \{ \.le-account:has\(\.le-account-actions \.le-btn\) \{ grid-template-columns: auto minmax\(0, 1fr\); \} \.le-account-actions:has\(\.le-btn\) \{ grid-column: 2; flex-direction: row; \} \}/u)
  const { container } = render(<AccountCard account={{ ...account, unread: 7, message_count: 23 }} {...props} />)
  expect(container.querySelector('.le-account-meta .le-badge')).toBeNull()
  expect(screen.getByText('23 Mails')).toBeTruthy()
  expect(screen.queryByText('IMAP')).toBeNull()
})

test('the provider tag lines up with the address, and every card keeps one meta order', async () => {
  const css = await Bun.file(new URL('../styles/ds-app.css', import.meta.url)).text()
  expect(css).toMatch(/^\.le-account-meta \.le-tag \{ padding-inline: 0; \}$/mu)
  const meta = (item: AccountOut) => {
    const { container } = render(<AccountCard account={item} {...props} />)
    const parts = [...container.querySelector('.le-account-meta')!.children].map(node => node.className.split(' ')[0])
    cleanup()
    return parts
  }
  const fresh = new Date().toISOString()
  expect(meta({ ...account, state: 'ok', last_sync_at: fresh })).toEqual(['le-tag', 'le-num'])
  for (const item of [{ ...account, state: 'error', error_code: 'login_failed' }, { ...account, state: 'ok', last_sync_at: '2026-01-01T12:00:00Z' }] as AccountOut[]) {
    expect(meta(item)).toEqual(['le-tag', 'le-status', 'le-num'])
  }
})

test('„Abrufen“ waits for a new sign-in and says so, an account that is fine still fetches', () => {
  const onSync = mock(() => {})
  const { rerender } = render(<AccountCard account={{ ...account, state: 'auth_expired', error_code: 'auth_expired', connection: 'oauth', provider: 'google' }} {...props} onSync={onSync} />)
  fireEvent.click(screen.getByRole('button', { name: 'Weitere Aktionen zu Privat' }))
  const blocked = screen.getByRole('menuitem', { name: /^Abrufen/u })
  expect(blocked.getAttribute('aria-disabled')).toBe('true')
  expect(blocked.textContent).toContain('Erst nach einer neuen Anmeldung möglich')
  fireEvent.click(blocked)
  expect(onSync).not.toHaveBeenCalled()
  expect(screen.getByRole('button', { name: 'Erneut anmelden' })).toBeTruthy()
  fireEvent.keyDown(blocked, { key: 'Escape' })
  // An expired sign-in reported only as the error code blocks the same way.
  rerender(<AccountCard account={{ ...account, state: 'error', error_code: 'auth_expired' }} {...props} onSync={onSync} />)
  fireEvent.click(screen.getByRole('button', { name: 'Weitere Aktionen zu Privat' }))
  expect(screen.getByRole('menuitem', { name: /^Abrufen/u }).getAttribute('aria-disabled')).toBe('true')
  fireEvent.keyDown(screen.getByRole('menuitem', { name: /^Abrufen/u }), { key: 'Escape' })
  rerender(<AccountCard account={{ ...account, state: 'ok', error_code: '' }} {...props} onSync={onSync} />)
  fireEvent.click(screen.getByRole('button', { name: 'Weitere Aktionen zu Privat' }))
  const ready = screen.getByRole('menuitem', { name: 'Abrufen' })
  expect(ready.getAttribute('aria-disabled')).toBeNull()
  fireEvent.click(ready)
  expect(onSync).toHaveBeenCalledTimes(1)
})

test('card shows each state, and no connection wording', () => {
  const { rerender } = render(<AccountCard account={account} {...props} />)
  expect(screen.getByText('Yahoo')).toBeTruthy(); expect(screen.queryByText('IMAP')).toBeNull(); expect(screen.getByText('Noch nicht abgerufen')).toBeTruthy()
  rerender(<AccountCard account={{ ...account, state: 'syncing', connection: 'connector' }} {...props} />)
  expect(screen.getByText('Wird abgerufen …')).toBeTruthy(); expect(screen.queryByText('über Connector')).toBeNull()
  fireEvent.click(screen.getByRole('button', { name: 'Weitere Aktionen zu Privat' }))
  const fetching = screen.getByRole('menuitem', { name: /^Abrufen/u })
  expect(fetching.getAttribute('aria-disabled')).toBe('true'); expect(fetching.textContent).toContain('Wird gerade abgerufen')
  fireEvent.keyDown(fetching, { key: 'Escape' })
  rerender(<AccountCard account={{ ...account, state: 'auth_expired', connection: 'oauth', provider: 'microsoft' }} {...props} />)
  expect(screen.getByText('Anmeldung abgelaufen')).toBeTruthy(); expect(screen.getByText('Outlook')).toBeTruthy(); expect(screen.queryByText('mit Anmeldung')).toBeNull()
  rerender(<AccountCard account={{ ...account, state: 'error', error_code: 'login_failed', provider: 'gmail' }} {...props} />)
  expect(screen.getByText('Gmail')).toBeTruthy(); expect(screen.getByText('Die Anmeldung beim Mailserver hat nicht geklappt. Prüfe die Serveradresse und das App-Passwort.')).toBeTruthy()
  rerender(<AccountCard account={{ ...account, state: 'error', error_code: 'unknown', email_address: 'a@icloud.com' }} {...props} />)
  expect(screen.getByText('iCloud')).toBeTruthy(); expect(screen.getByText('Beim letzten Abruf ist etwas schiefgegangen. Versuch es gleich noch mal.')).toBeTruthy()
  rerender(<AccountCard account={{ ...account, state: 'ok', last_sync_at: '2026-01-01T12:00:00Z', email_address: 'a@example.com' }} {...props} />)
  expect(screen.getByText('example.com')).toBeTruthy(); expect(screen.getByText('Seit über einem Tag nicht abgerufen')).toBeTruthy()
  rerender(<AccountCard account={{ ...account, state: 'ok', last_sync_at: new Date().toISOString() }} {...props} />)
  expect(document.querySelector('.le-status')).toBeNull()
  expect(screen.queryByText(/Stand /u)).toBeNull()
})
test('return error is shown and removed from URL', async () => {
  const { router } = setup('empty', '/accounts?error=oauth_denied')
  expect(await screen.findByText('Die Anmeldung wurde abgebrochen, es ist kein Konto verbunden. Du kannst sie jederzeit neu starten.')).toBeTruthy()
  await waitFor(() => expect(router.state.location.searchStr).toBe(''))
})
test('connected return syncs once and clears URL', async () => {
  const sync = spyOn(sdk, 'mailAccountSync').mockImplementation((async () => ({ response: { ok: true } })) as never)
  const { router } = setup('empty', '/accounts?connected=a1')
  expect(await screen.findByText('Konto verbunden.')).toBeTruthy()
  await waitFor(() => expect(router.state.location.searchStr).toBe(''))
  expect(sync).toHaveBeenCalledTimes(1); expect(sync.mock.calls[0]?.[0]?.path).toEqual({ account_id: 'a1' })
})
test('sync one and all', async () => {
  const sync = spyOn(sdk, 'mailAccountSync').mockImplementation((async () => ({ response: { ok: true } })) as never)
  const all = spyOn(sdk, 'mailSyncAll').mockImplementation((async () => ({ response: { ok: true } })) as never)
  setup()
  // Fetching one account waits in „Weitere Aktionen“; the row has no own refresh button.
  expect(screen.queryByRole('button', { name: 'x@yahoo.com jetzt abrufen' })).toBeNull()
  fireEvent.click(await screen.findByRole('button', { name: 'Weitere Aktionen zu Privat' }))
  fireEvent.click(screen.getByRole('menuitem', { name: 'Abrufen' })); await waitFor(() => expect(sync).toHaveBeenCalledTimes(1))
  expect(sync.mock.calls[0]?.[0]?.path).toEqual({ account_id: 'a1' }); fireEvent.click(screen.getByRole('button', { name: 'Alle abrufen' })); await waitFor(() => expect(all).toHaveBeenCalledTimes(1))
})
test('oauth reconnect redirects and connector reconnect shows Studio notice', async () => {
  const authorize = spyOn(sdk, 'mailAccountOauthAuthorize').mockImplementation((async () => ({ data: { authorization_url: 'https://example.com' } })) as never)
  const go = spyOn(redirect, 'to').mockImplementation(() => {})
  setup('row', '/accounts', { ...account, provider: 'google', connection: 'oauth', state: 'auth_expired' })
  fireEvent.click(await screen.findByRole('button', { name: 'Erneut anmelden' })); await waitFor(() => expect(go).toHaveBeenCalledWith('https://example.com'))
  expect(authorize.mock.calls[0]?.[0]?.query).toEqual({ account_id: 'a1' }); cleanup(); mock.restore()
  const noAuthorize = spyOn(sdk, 'mailAccountOauthAuthorize')
  setup('row', '/accounts', { ...account, provider: 'gmail', connection: 'connector', state: 'auth_expired' })
  fireEvent.click(await screen.findByRole('button', { name: 'Erneut anmelden' })); expect(screen.getByText(/Die Anmeldung für diesen Connector liegt/)).toBeTruthy(); expect(noAuthorize).not.toHaveBeenCalled()
})
async function openAction(action: 'Umbenennen' | 'Entfernen') {
  const trigger = await screen.findByRole('button', { name: 'Weitere Aktionen zu Privat' })
  act(() => { trigger.focus() }); fireEvent.click(trigger); fireEvent.click(screen.getByRole('menuitem', { name: action }))
  return trigger
}

test('rename selects the current name and saves trimmed input on Enter', async () => {
  const update = spyOn(sdk, 'mailAccountUpdate').mockImplementation((async () => ({ data: { ...account, display_name: 'Arbeit' }, response: { ok: true } })) as never)
  const { client } = setup(); const invalidate = spyOn(client, 'invalidateQueries'); await openAction('Umbenennen')
  const field = screen.getByRole('textbox', { name: 'Name des Kontos' }) as HTMLInputElement
  expect(document.activeElement).toBe(field); expect(field.selectionStart).toBe(0); expect(field.selectionEnd).toBe(6)
  fireEvent.change(field, { target: { value: '  Arbeit  ' } }); fireEvent.submit(field.closest('form')!)
  await waitFor(() => expect(update).toHaveBeenCalledTimes(1))
  expect(update.mock.calls[0]?.[0]).toMatchObject({ path: { account_id: 'a1' }, body: { display_name: 'Arbeit' } })
  await waitFor(() => expect(screen.getByText('Arbeit')).toBeTruthy())
  expect(client.getQueryData<AccountOut[]>(['accounts'])?.[0]?.display_name).toBe('Arbeit'); expect(invalidate.mock.calls.map(call => call[0]?.queryKey)).toContainEqual(['summary'])
  // A notification about this account reads with the new name at once, not after the next poll.
  expect(invalidate.mock.calls.map(call => call[0]?.queryKey)).toContainEqual(['notifications'])
  expect(document.activeElement).toBe(screen.getByRole('button', { name: 'Weitere Aktionen zu Arbeit' }))
})

test('rename Escape cancels and returns focus without a request', async () => {
  const update = spyOn(sdk, 'mailAccountUpdate')
  setup(); const trigger = await openAction('Umbenennen')
  fireEvent.keyDown(screen.getByRole('textbox', { name: 'Name des Kontos' }), { key: 'Escape' })
  expect(screen.queryByRole('textbox', { name: 'Name des Kontos' })).toBeNull(); expect(update).not.toHaveBeenCalled(); expect(document.activeElement).toBe(trigger)
})

test('rename rejects empty and overly long names', async () => {
  const update = spyOn(sdk, 'mailAccountUpdate')
  setup(); await openAction('Umbenennen')
  const field = screen.getByRole('textbox', { name: 'Name des Kontos' }) as HTMLInputElement
  for (const value of ['  ', 'x'.repeat(81)]) {
    fireEvent.change(field, { target: { value } }); fireEvent.submit(field.closest('form')!)
    expect(screen.getByText('Gib einen Namen mit bis zu 80 Zeichen ein.')).toBeTruthy()
  }
  expect(update).not.toHaveBeenCalled()
})

test('rename keeps the form and shows an API refusal', async () => {
  spyOn(sdk, 'mailAccountUpdate').mockImplementation((async () => ({ error: { detail: { code: 'account_not_found' } } })) as never)
  setup(); await openAction('Umbenennen'); fireEvent.submit(screen.getByRole('textbox', { name: 'Name des Kontos' }).closest('form')!)
  expect(await screen.findByText('Das Konto gibt es nicht mehr.')).toBeTruthy(); expect(screen.getByRole('textbox', { name: 'Name des Kontos' })).toBeTruthy()
})

test('remove traps focus and Escape returns it without deleting', async () => {
  const remove = spyOn(sdk, 'mailAccountDelete')
  setup(); const trigger = await openAction('Entfernen')
  const dialog = screen.getByRole('dialog', { name: 'Privat entfernen?' })
  // The scrim sits in the body: inside the page it would stack below the sticky label of the sidebar.
  expect(dialog.parentElement?.className).toBe('le-scrim'); expect(dialog.parentElement?.parentElement).toBe(document.body)
  expect(screen.getAllByText('liam-e löscht nur die eigene Kopie der Mails. Beim Anbieter bleibt alles, wie es ist.')).toHaveLength(1)
  expect(screen.getByText('Entfernst du ein Konto, löscht liam-e nur seine Kopie der Mails. Beim Anbieter bleibt alles, wie es ist.')).toBeTruthy()
  expect(within(dialog).getByText(/liam-e löscht nur die eigene Kopie der Mails/)).toBeTruthy()
  const cancel = within(dialog).getByRole('button', { name: 'Abbrechen' }), confirm = within(dialog).getByRole('button', { name: 'Konto entfernen' })
  expect(document.activeElement).toBe(cancel)
  fireEvent.keyDown(document, { key: 'Tab', shiftKey: true }); expect(document.activeElement).toBe(confirm)
  fireEvent.keyDown(document, { key: 'Tab' }); expect(document.activeElement).toBe(cancel)
  fireEvent.keyDown(document, { key: 'Escape' }); expect(screen.queryByRole('dialog')).toBeNull(); expect(document.activeElement).toBe(trigger); expect(remove).not.toHaveBeenCalled()
})

test('remove confirms once, removes the card and focuses the connect heading', async () => {
  const remove = spyOn(sdk, 'mailAccountDelete').mockImplementation((async () => ({ response: { ok: true, status: 204 } })) as never)
  setup(); await openAction('Entfernen'); fireEvent.click(screen.getByRole('button', { name: 'Konto entfernen' }))
  await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull()); expect(remove).toHaveBeenCalledTimes(1)
  expect(remove.mock.calls[0]?.[0]?.path).toEqual({ account_id: 'a1' }); expect(screen.queryByText('Privat')).toBeNull(); expect(screen.getByText('Privat entfernt.')).toBeTruthy()
  expect(document.activeElement).toBe(screen.getByRole('heading', { name: 'Konto verbinden' }))
})

test('remove waits for confirmation and prevents duplicate requests while pending', async () => {
  let resolve!: (result: unknown) => void
  const remove = spyOn(sdk, 'mailAccountDelete').mockImplementation((() => new Promise(done => { resolve = done })) as never)
  setup(); await openAction('Entfernen'); expect(remove).not.toHaveBeenCalled()
  const button = screen.getByRole('button', { name: 'Konto entfernen' }) as HTMLButtonElement
  fireEvent.click(button); expect(button.disabled).toBe(true); fireEvent.click(button); expect(remove).toHaveBeenCalledTimes(1)
  resolve({ response: { ok: true, status: 204 } }); await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())
})

test('remove focuses the remaining accounts heading and invalidates related queries', async () => {
  spyOn(sdk, 'mailAccountDelete').mockImplementation((async () => ({ response: { ok: true, status: 204 } })) as never)
  const { client } = setup('row', '/accounts', account, [{ ...account, id: 'a2', display_name: 'Arbeit' }])
  const invalidate = spyOn(client, 'invalidateQueries')
  await openAction('Entfernen'); fireEvent.click(screen.getByRole('button', { name: 'Konto entfernen' }))
  await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())
  expect(document.activeElement).toBe(screen.getByRole('heading', { name: 'Verbundene Konten' }))
  expect(screen.getByText('Arbeit')).toBeTruthy(); expect(invalidate.mock.calls.map(call => call[0]?.queryKey)).toContainEqual(['summary']); expect(invalidate.mock.calls.map(call => call[0]?.queryKey)).toContainEqual(['messages'])
  expect(invalidate.mock.calls.map(call => call[0]?.queryKey)).toContainEqual(['notifications'])
})

test('remove failure keeps the dialog open with a notice', async () => {
  spyOn(sdk, 'mailAccountDelete').mockImplementation((async () => ({ error: { detail: { code: 'account_not_found' } } })) as never)
  setup(); await openAction('Entfernen'); fireEvent.click(screen.getByRole('button', { name: 'Konto entfernen' }))
  const dialog = screen.getByRole('dialog'); expect(await within(dialog).findByText('Das Konto gibt es nicht mehr.')).toBeTruthy()
})

async function openImap() {
  fireEvent.click(await screen.findByRole('button', { name: /Anderer Anbieter/ }))
  await screen.findByLabelText('E-Mail-Adresse')
}
function fillImap() {
  fireEvent.change(screen.getByLabelText('E-Mail-Adresse'), { target: { value: 'x@yahoo.com' } })
  fireEvent.change(screen.getByLabelText('App-Passwort'), { target: { value: 'test-only-app-password' } })
}
test('gmail connector suppresses own Google login', async () => {
  setup('empty', '/accounts', account, [], { ...options, gmail_connector: true, google_oauth: true })
  fireEvent.click(await screen.findByRole('button', { name: /Gmail/ }))
  expect(screen.getByText('Melde Gmail in Mistral Studio an. Hier musst du keine Zugangsdaten eingeben.')).toBeTruthy()
  expect(screen.queryByRole('button', { name: 'Bei Google anmelden' })).toBeNull()
  expect(screen.getByRole('button', { name: 'Gmail verbinden' })).toBeTruthy()
})
test('pending or failed account options fetch no connector list', async () => {
  // Connector features wait for the account options (#291 follow-up): a self-hosted refusal (503)
  // must not be requested while they are pending, and a failed answer offers no connectors either.
  setup('empty', '/accounts', account, [], options, [], 'loading')
  await settle()
  expect(sdk.mailConnectorsList).not.toHaveBeenCalled()
  expect(screen.queryByRole('button', { name: /Gmail/ })).toBeNull()
  cleanup(); mock.restore()
  setup('empty', '/accounts', account, [], options, [], 'error')
  expect(await screen.findByText('Die Anbieter konnten nicht geladen werden. Versuch es gleich noch mal.')).toBeTruthy()
  await settle()
  expect(sdk.mailConnectorsList).not.toHaveBeenCalled()
  expect(screen.queryByRole('button', { name: /Gmail/ })).toBeNull()
  expect(screen.getByRole('button', { name: /Anderer Anbieter/ })).toBeTruthy()
})
test('Google login authorizes without account id and redirects', async () => {
  const authorize = spyOn(sdk, 'mailAccountOauthAuthorize').mockImplementation((async () => ({ data: { authorization_url: 'https://example.com' } })) as never)
  const go = spyOn(redirect, 'to').mockImplementation(() => {})
  setup('empty'); fireEvent.click(await screen.findByRole('button', { name: /Gmail/ })); fireEvent.click(screen.getByRole('button', { name: 'Bei Google anmelden' }))
  await waitFor(() => expect(go).toHaveBeenCalledWith('https://example.com'))
  expect(authorize.mock.calls[0]?.[0]).toEqual({ path: { provider: 'google' } })
})
test('IMAP presets populate both servers without overwriting typed server fields', async () => {
  setup('empty'); await openImap()
  fireEvent.change(screen.getByLabelText('IMAP-Server'), { target: { value: 'custom.example' } }); fillImap()
  expect((screen.getByLabelText('IMAP-Server') as HTMLInputElement).value).toBe('custom.example')
  expect((screen.getByLabelText('SMTP-Server') as HTMLInputElement).value).toBe('smtp.mail.yahoo.com')
  cleanup(); mock.restore(); setup('empty'); await openImap(); fillImap()
  expect((screen.getByLabelText('IMAP-Server') as HTMLInputElement).value).toBe('imap.mail.yahoo.com')
  expect((screen.getByLabelText('SMTP-Server') as HTMLInputElement).value).toBe('smtp.mail.yahoo.com')
})
test('IMAP password field is a password input, disables autofill and shows the provider hint', async () => {
  setup('empty', '/accounts', account, [], { ...options, imap_presets: [...options.imap_presets, { domain: 'icloud.com', imap_host: 'imap.mail.me.com', smtp_host: 'smtp.mail.me.com' }] })
  await openImap()
  const field = screen.getByLabelText('App-Passwort')
  expect(field.getAttribute('type')).toBe('password')
  expect(field.getAttribute('autocomplete')).toBe('off')
  // The hint names the provider whose preset matches the address, and stays generic otherwise.
  fireEvent.change(screen.getByLabelText('E-Mail-Adresse'), { target: { value: 'x@yahoo.com' } })
  expect(screen.getByText('Erstelle es in deinem Yahoo-Konto unter Kontosicherheit → App-Passwort generieren.')).toBeTruthy()
  fireEvent.change(screen.getByLabelText('E-Mail-Adresse'), { target: { value: 'x@icloud.com' } })
  expect(screen.getByText('Erstelle es in deinem Apple-Konto unter Anmeldung und Sicherheit → App-spezifische Passwörter.')).toBeTruthy()
  fireEvent.change(screen.getByLabelText('E-Mail-Adresse'), { target: { value: 'x@example.org' } })
  expect(screen.getByText('Erstelle es in den Sicherheitseinstellungen deines Mail-Anbieters.')).toBeTruthy()
})
test('IMAP submits the app password, syncs new account and shows success', async () => {
  const connect = spyOn(sdk, 'mailAccountConnectImap').mockImplementation((async () => ({ data: account })) as never)
  const sync = spyOn(sdk, 'mailAccountSync').mockImplementation((async () => ({ response: { ok: true } })) as never)
  setup('empty'); await openImap(); fillImap(); fireEvent.click(screen.getByRole('button', { name: 'Konto verbinden' }))
  await waitFor(() => expect(sync).toHaveBeenCalledTimes(1))
  expect(connect.mock.calls[0]?.[0]?.body).toEqual({ email_address: 'x@yahoo.com', password: 'test-only-app-password' })
  expect(sync.mock.calls[0]?.[0]?.path).toEqual({ account_id: 'a1' }); expect(await screen.findByText('Konto verbunden.')).toBeTruthy()
})
test('IMAP submits only a server changed from its preset', async () => {
  const connect = spyOn(sdk, 'mailAccountConnectImap').mockImplementation((async () => ({ data: account })) as never)
  spyOn(sdk, 'mailAccountSync').mockImplementation((async () => ({ response: { ok: true } })) as never)
  setup('empty'); await openImap(); fillImap()
  fireEvent.change(screen.getByLabelText('IMAP-Server'), { target: { value: 'imap.example.net' } })
  fireEvent.change(screen.getByLabelText('SMTP-Server'), { target: { value: ' SMTP.MAIL.YAHOO.COM ' } })
  fireEvent.click(screen.getByRole('button', { name: 'Konto verbinden' }))
  await waitFor(() => expect(connect).toHaveBeenCalledTimes(1))
  expect(connect.mock.calls[0]?.[0]?.body).toEqual({ email_address: 'x@yahoo.com', imap_host: 'imap.example.net', password: 'test-only-app-password' })
})
test('IMAP submits both servers for a domain without a preset', async () => {
  const connect = spyOn(sdk, 'mailAccountConnectImap').mockImplementation((async () => ({ data: account })) as never)
  spyOn(sdk, 'mailAccountSync').mockImplementation((async () => ({ response: { ok: true } })) as never)
  setup('empty'); await openImap()
  fireEvent.change(screen.getByLabelText('E-Mail-Adresse'), { target: { value: 'x@example.org' } })
  fireEvent.change(screen.getByLabelText('IMAP-Server'), { target: { value: 'imap.example.org' } })
  fireEvent.change(screen.getByLabelText('SMTP-Server'), { target: { value: 'smtp.example.org' } })
  fireEvent.change(screen.getByLabelText('App-Passwort'), { target: { value: 'test-only-app-password' } })
  fireEvent.click(screen.getByRole('button', { name: 'Konto verbinden' }))
  await waitFor(() => expect(connect).toHaveBeenCalledTimes(1))
  expect(connect.mock.calls[0]?.[0]?.body).toEqual({ email_address: 'x@example.org', imap_host: 'imap.example.org', smtp_host: 'smtp.example.org', password: 'test-only-app-password' })
})
test('a regional Yahoo preset fills both Yahoo servers', async () => {
  setup('empty', '/accounts', account, [], { ...options, imap_presets: [...options.imap_presets, { domain: 'yahoo.de', imap_host: 'imap.mail.yahoo.com', smtp_host: 'smtp.mail.yahoo.com' }] })
  await openImap()
  fireEvent.change(screen.getByLabelText('E-Mail-Adresse'), { target: { value: 'x@yahoo.de' } })
  expect((screen.getByLabelText('IMAP-Server') as HTMLInputElement).value).toBe('imap.mail.yahoo.com')
  expect((screen.getByLabelText('SMTP-Server') as HTMLInputElement).value).toBe('smtp.mail.yahoo.com')
})
test('the IMAP form names no Studio, workspace or secret wording', async () => {
  setup('empty'); await openImap()
  const form = document.querySelector('form.le-imap-form') as HTMLElement
  expect(within(form).queryByText(/Mistral Studio|Workspace|Secret/u)).toBeNull()
  // The field errors stay free of it too.
  fireEvent.click(screen.getByRole('button', { name: 'Konto verbinden' }))
  expect(await within(form).findByText('Gib das App-Passwort ein.')).toBeTruthy()
  expect(within(form).queryByText(/Mistral Studio|Workspace|Secret/u)).toBeNull()
})
for (const [code, text] of [
  ['host_not_allowed', 'liam-e darf diesen Server nicht ansprechen. Prüfe die Serveradresse.'],
  ['encryption_not_configured', 'liam-e kann das Passwort gerade nicht verschlüsselt speichern. Versuch es später noch mal.'],
] as const) test(`IMAP displays ${code} refusal without Studio wording`, async () => {
  spyOn(sdk, 'mailAccountConnectImap').mockImplementation((async () => ({ error: { detail: { code } } })) as never)
  setup('empty'); await openImap(); fillImap(); fireEvent.click(screen.getByRole('button', { name: 'Konto verbinden' }))
  expect(await screen.findByText(text)).toBeTruthy()
  expect(screen.getByRole('alert').textContent).toContain(text)
})
test('IMAP displays account_request_invalid refusal without secret-name wording', async () => {
  spyOn(sdk, 'mailAccountConnectImap').mockImplementation((async () => ({ error: { detail: { code: 'account_request_invalid' } } })) as never)
  setup('empty'); await openImap(); fillImap(); fireEvent.click(screen.getByRole('button', { name: 'Konto verbinden' }))
  const text = 'Prüfe die Angaben zum Konto: Adresse, beide Server und das App-Passwort.'
  expect(await screen.findByText(text)).toBeTruthy()
  const refusal = screen.getByRole('alert').textContent ?? ''
  expect(refusal).toContain(text)
  expect(refusal).not.toMatch(/secret|geheimnis|studio|workspace/i)
})
test('IMAP login_failed keeps address and servers and clears the password', async () => {
  spyOn(sdk, 'mailAccountConnectImap').mockImplementation((async () => ({ error: { detail: { code: 'login_failed' } } })) as never)
  setup('empty'); await openImap(); fillImap(); fireEvent.click(screen.getByRole('button', { name: 'Konto verbinden' }))
  expect(await screen.findByText('Die Anmeldung beim Mailserver hat nicht geklappt. Prüfe die Serveradresse und das App-Passwort.')).toBeTruthy()
  expect((screen.getByLabelText('E-Mail-Adresse') as HTMLInputElement).value).toBe('x@yahoo.com')
  expect((screen.getByLabelText('IMAP-Server') as HTMLInputElement).value).toBe('imap.mail.yahoo.com')
  expect((screen.getByLabelText('SMTP-Server') as HTMLInputElement).value).toBe('smtp.mail.yahoo.com')
  expect((screen.getByLabelText('App-Passwort') as HTMLInputElement).value).toBe('')
})
test('Gmail connector uses listed google_mail name', async () => {
  const connect = spyOn(sdk, 'mailAccountConnectConnector').mockImplementation((async () => ({ data: account })) as never)
  spyOn(sdk, 'mailAccountSync').mockImplementation((async () => ({ response: { ok: true } })) as never)
  setup('empty', '/accounts', account, [], { ...options, gmail_connector: true }, ['google_mail'])
  fireEvent.click(await screen.findByRole('button', { name: /Gmail/ }))
  // The connect action leaves only once the connector list has arrived (#291 follow-up).
  const button = screen.getByRole('button', { name: 'Gmail verbinden' }) as HTMLButtonElement
  await waitFor(() => expect(button.disabled).toBe(false))
  fireEvent.click(button)
  await waitFor(() => expect(connect).toHaveBeenCalledTimes(1)); expect(connect.mock.calls[0]?.[0]?.path).toEqual({ name: 'google_mail' }); expect(await screen.findByText('Konto verbunden.')).toBeTruthy()
})
test('gmail connector connect stays disabled while the connector list is loading', async () => {
  // An installation that offers only `google_mail` must not be submitted the `gmail` default
  // (#291 follow-up): the connect action leaves only with the arrived list, then uses its name.
  const connect = spyOn(sdk, 'mailAccountConnectConnector').mockImplementation((async () => ({ data: account })) as never)
  const { releaseConnectors } = setup('empty', '/accounts', account, [], { ...options, gmail_connector: true }, [], 'ready', 'loading')
  fireEvent.click(await screen.findByRole('button', { name: /Gmail/ }))
  const button = screen.getByRole('button', { name: 'Gmail verbinden' }) as HTMLButtonElement
  expect(button.disabled).toBe(true)
  fireEvent.click(button)
  expect(connect).not.toHaveBeenCalled()
  releaseConnectors(['google_mail'])
  await waitFor(() => expect(button.disabled).toBe(false))
  fireEvent.click(button)
  await waitFor(() => expect(connect).toHaveBeenCalledTimes(1))
  expect(connect.mock.calls[0]?.[0]?.path).toEqual({ name: 'google_mail' })
})
test('a failed connector list shows the panel error, connects with the canonical name and disables for a retry', async () => {
  // The options arrived, but their connector list did not (#291 follow-up): Gmail and Outlook
  // must not stay disabled without a word. The panel shows the error notice with a retry that
  // loads the list again. Connect stays disabled only while a list is on its way: after a
  // failure it submits the canonical name, as `main` did, and a retry disables connect again
  // until it has answered.
  const connect = spyOn(sdk, 'mailAccountConnectConnector').mockImplementation((async () => ({ data: account })) as never)
  spyOn(sdk, 'mailAccountSync').mockImplementation((async () => ({ response: { ok: true } })) as never)
  const { connectorList } = setup('empty', '/accounts', account, [], { ...options, gmail_connector: true }, [], 'ready', 'error')
  fireEvent.click(await screen.findByRole('button', { name: /Gmail/ }))
  expect(await screen.findByText('Die Anbieter konnten nicht geladen werden. Versuch es gleich noch mal.')).toBeTruthy()
  const button = screen.getByRole('button', { name: 'Gmail verbinden' }) as HTMLButtonElement
  await waitFor(() => expect(button.disabled).toBe(false))
  fireEvent.click(button)
  await waitFor(() => expect(connect).toHaveBeenCalledTimes(1))
  expect(connect.mock.calls[0]?.[0]?.path).toEqual({ name: 'gmail' })
  let release!: (names: string[]) => void
  connectorList.mockImplementation((async () => await new Promise(resolve => { release = names => resolve({ data: names.map(name => ({ id: name, name })) }) })) as never)
  fireEvent.click(await screen.findByRole('button', { name: /Gmail/ }))
  const retrying = screen.getByRole('button', { name: 'Gmail verbinden' }) as HTMLButtonElement
  fireEvent.click(screen.getByRole('button', { name: 'Noch mal versuchen' }))
  await waitFor(() => expect(retrying.disabled).toBe(true))
  release(['google_mail'])
  await waitFor(() => expect(retrying.disabled).toBe(false))
  fireEvent.click(retrying)
  await waitFor(() => expect(connect).toHaveBeenCalledTimes(2))
  expect(connect.mock.calls[1]?.[0]?.path).toEqual({ name: 'google_mail' })
})
test('a failed options refresh while a provider is open replaces its connect with the error', async () => {
  // Without current options no provider that depends on them may be submitted (#291 follow-up):
  // the open detail must not fall through to the own OAuth. The error with retry stands in, and
  // IMAP stays available.
  const { client, optionList } = setup('empty', '/accounts', account, [], options, [])
  fireEvent.click(await screen.findByRole('button', { name: /Gmail/ }))
  expect(screen.getByRole('button', { name: 'Bei Google anmelden' })).toBeTruthy()
  optionList.mockRejectedValue(new Error('offline'))
  await act(async () => { await client.refetchQueries({ queryKey: ['account-options'] }) })
  await waitFor(() => expect(screen.queryByRole('button', { name: 'Bei Google anmelden' })).toBeNull())
  expect(screen.getByText('Die Anbieter konnten nicht geladen werden. Versuch es gleich noch mal.')).toBeTruthy()
  fireEvent.click(screen.getByRole('button', { name: 'Noch mal versuchen' }))
  await waitFor(() => expect(optionList).toHaveBeenCalledTimes(3))
  expect(screen.getByRole('button', { name: /Anderer Anbieter/ })).toBeTruthy()
})
test('a failed options refresh hides connector features despite a filled cache', async () => {
  // A cached answer must not survive its failed refresh (#291 follow-up): the connector features
  // count only after a successful answer, so the provider rows vanish and IMAP stays.
  const { client, optionList } = setup('empty', '/accounts', account, [], { ...options, gmail_connector: true }, ['gmail'])
  await screen.findByRole('button', { name: /Gmail/ })
  optionList.mockRejectedValue(new Error('offline'))
  await act(async () => { await client.refetchQueries({ queryKey: ['account-options'] }) })
  // The error state reaches the panel one render after the refetch resolves.
  await waitFor(() => expect(screen.queryByRole('button', { name: /Gmail/ })).toBeNull())
  expect(screen.getByText('Die Anbieter konnten nicht geladen werden. Versuch es gleich noch mal.')).toBeTruthy()
  expect(screen.getByRole('button', { name: /Anderer Anbieter/ })).toBeTruthy()
})
test('a failed options refresh keeps the cached IMAP presets', async () => {
  // The IMAP presets are static configuration and do not depend on Studio (#291 follow-up): after
  // a failed refresh over a filled cache the form still fills them, and it submits without the
  // servers because the preset still matches.
  const connect = spyOn(sdk, 'mailAccountConnectImap').mockImplementation((async () => ({ data: account })) as never)
  const { client, optionList } = setup('empty')
  await openImap()
  optionList.mockRejectedValue(new Error('offline'))
  await act(async () => { await client.refetchQueries({ queryKey: ['account-options'] }) })
  await waitFor(() => expect(screen.queryByRole('button', { name: /Gmail/ })).toBeNull())
  fireEvent.click(screen.getByRole('button', { name: 'Abbrechen' }))
  await openImap(); fillImap()
  expect((screen.getByLabelText('IMAP-Server') as HTMLInputElement).value).toBe('imap.mail.yahoo.com')
  expect((screen.getByLabelText('SMTP-Server') as HTMLInputElement).value).toBe('smtp.mail.yahoo.com')
  fireEvent.click(screen.getByRole('button', { name: 'Konto verbinden' }))
  await waitFor(() => expect(connect).toHaveBeenCalledTimes(1))
  expect(connect.mock.calls[0]?.[0]?.body).toEqual({ email_address: 'x@yahoo.com', password: 'test-only-app-password' })
})
test('provider loading and failure offer retry and IMAP fallback', async () => {
  const loading = setup('empty', '/accounts', account, [], options, [], 'loading')
  await screen.findByText('Anbieter werden geladen …'); expect(loading.view.container.querySelectorAll('.le-connect-placeholder')).toHaveLength(3)
  cleanup(); mock.restore()
  const failed = setup('empty', '/accounts', account, [], options, [], 'error')
  expect(await screen.findByText('Die Anbieter konnten nicht geladen werden. Versuch es gleich noch mal.')).toBeTruthy()
  expect(screen.getByRole('button', { name: /Anderer Anbieter/ })).toBeTruthy()
  fireEvent.click(screen.getByRole('button', { name: 'Noch mal versuchen' })); await waitFor(() => expect(failed.optionList).toHaveBeenCalledTimes(2))
  await openImap(); expect((screen.getByLabelText('IMAP-Server') as HTMLInputElement).value).toBe('')
})
test('IMAP validates required fields before connecting', async () => {
  const connect = spyOn(sdk, 'mailAccountConnectImap')
  setup('empty'); await openImap(); fireEvent.click(screen.getByRole('button', { name: 'Konto verbinden' }))
  expect(screen.getByText('Gib eine E-Mail-Adresse ein.')).toBeTruthy(); expect(screen.getAllByText('Gib den Server ein.')).toHaveLength(2); expect(screen.getByText('Gib das App-Passwort ein.')).toBeTruthy()
  expect(connect).not.toHaveBeenCalled()
  fireEvent.change(screen.getByLabelText('E-Mail-Adresse'), { target: { value: 'x@@y' } }); fireEvent.click(screen.getByRole('button', { name: 'Konto verbinden' }))
  expect(screen.getByText('Gib eine E-Mail-Adresse ein.')).toBeTruthy(); expect(connect).not.toHaveBeenCalled()
  // A valid address with an empty password still sends no request.
  fireEvent.change(screen.getByLabelText('E-Mail-Adresse'), { target: { value: 'x@yahoo.com' } })
  fireEvent.click(screen.getByRole('button', { name: 'Konto verbinden' }))
  expect(screen.getByText('Gib das App-Passwort ein.')).toBeTruthy(); expect(connect).not.toHaveBeenCalled()
})
test('cancel returns focus to provider option', async () => {
  setup('empty'); await openImap()
  const option = screen.getByRole('button', { name: /Anderer Anbieter/ })
  expect(option.getAttribute('aria-pressed')).toBe('true'); fireEvent.click(screen.getByRole('button', { name: 'Abbrechen' }))
  expect(option.getAttribute('aria-pressed')).toBe('false'); expect(document.activeElement).toBe(option); expect(screen.queryByLabelText('E-Mail-Adresse')).toBeNull()
})
test('connector refusal remains in panel and pending requests cannot be repeated', async () => {
  let finish!: (result: unknown) => void
  const connect = spyOn(sdk, 'mailAccountConnectConnector').mockImplementation((() => new Promise(resolve => { finish = resolve })) as never)
  setup('empty', '/accounts', account, [], { ...options, gmail_connector: true })
  fireEvent.click(await screen.findByRole('button', { name: /Gmail/ }))
  const button = screen.getByRole('button', { name: 'Gmail verbinden' }) as HTMLButtonElement
  // Wait for the connector list, then a pending request disables the button again.
  await waitFor(() => expect(button.disabled).toBe(false))
  fireEvent.click(button); expect(button.disabled).toBe(true); expect(button.getAttribute('aria-busy')).toBe('true'); fireEvent.click(button); expect(connect).toHaveBeenCalledTimes(1)
  finish({ error: { detail: { code: 'connector_auth_required' } } }); expect(await screen.findByText('Der Connector ist in Mistral Studio nicht angemeldet. Melde ihn dort unter Connector → Auth an und versuch es dann noch mal.')).toBeTruthy()
})
test('IMAP reconnect selects provider and focuses the password field', async () => {
  setup('row', '/accounts', { ...account, state: 'auth_expired' })
  fireEvent.click(await screen.findByRole('button', { name: 'Erneut anmelden' }))
  expect((await screen.findByLabelText('E-Mail-Adresse') as HTMLInputElement).value).toBe('x@yahoo.com')
  await waitFor(() => expect((screen.getByLabelText('IMAP-Server') as HTMLInputElement).value).toBe('imap.mail.yahoo.com'))
  expect(document.activeElement).toBe(screen.getByLabelText('App-Passwort'))
})

test('loading, retry and empty states', async () => {
  const loading = setup('loading'); await screen.findByText('Konten werden geladen …'); expect(loading.view.container.querySelectorAll('.le-account--placeholder')).toHaveLength(3); cleanup(); mock.restore()
  const failed = setup('error'); await screen.findByText('Die Konten konnten nicht geladen werden. Versuch es gleich noch mal.'); fireEvent.click(screen.getByRole('button', { name: 'Noch mal versuchen' })); await waitFor(() => expect(failed.list).toHaveBeenCalledTimes(2)); cleanup(); mock.restore()
  setup('empty'); await screen.findByText('Noch kein Konto verbunden. Wähle einen Anbieter, dann holt liam-e deine Mails.'); expect(screen.queryByRole('list', { name: 'Verbundene Konten' })).toBeNull()
})

test('Gmail connector limitations are visible before connecting, not on the account', async () => {
  const gmail = { ...account, provider: 'gmail', connection: 'connector' as const, auth_type: 'mistral_connector', action_capabilities: mailCapabilities(false) }
  setup('row', '/accounts', gmail, [], { ...options, gmail_connector: true }, ['gmail'])
  const choice = await screen.findByRole('button', { name: /Über den Gmail-Connector/u })
  await screen.findByRole('list', { name: 'Verbundene Konten' })
  expect(screen.queryByText(/Lesen, suchen, zusammenfassen/u)).toBeNull()
  fireEvent.click(choice)
  expect((await screen.findByText(/Lesen, suchen, zusammenfassen und nach Bestätigung senden/u)).closest('.le-account')).toBeNull()
  expect(screen.getByText(/Spam sowie andere Ordner und Labels beim Anbieter/u)).toBeTruthy()
})

test('a permission pause gives Gmail reconnection instructions and an explicit local retry', async () => {
  const gmail = { ...account, provider: 'gmail', connection: 'connector' as const, auth_type: 'mistral_connector',
    provider_actions_blocked: true, action_capabilities: mailCapabilities(false) }
  const { client } = setup('row', '/accounts', gmail)
  const retry = spyOn(sdk, 'mailAccountRetryProviderActions').mockResolvedValue({
    data: { ...gmail, provider_actions_blocked: false, action_capabilities: { ...mailCapabilities(false), mark_read: true } },
    response: new Response(),
  } as never)
  const action = await screen.findByRole('button', { name: 'Mail-Aktionen erneut erlauben' })
  expect(screen.getByText(/Kontext\s→\sConnectors\s→\sGmail/).textContent).toContain('Kontext\u00a0→\u00a0Connectors\u00a0→\u00a0Gmail')
  expect(retry).not.toHaveBeenCalled()
  fireEvent.click(action)
  await waitFor(() => expect(retry).toHaveBeenCalledWith({ path: { account_id: gmail.id } }))
  expect((client.getQueryData<AccountOut[]>(['accounts']) ?? [])[0]?.provider_actions_blocked).toBe(false)
  expect(await screen.findByText('Mail-Aktionen wieder erlaubt.')).toBeTruthy()
})

test('Gmail OAuth explains how to unlock permanent deletion until full access is granted', async () => {
  const gmail: AccountOut = { ...account, provider: 'google', connection: 'oauth', auth_type: 'oauth2',
    state: 'ok', action_capabilities: { ...mailCapabilities(), delete: false } }
  const { client } = setup('row', '/accounts', gmail)
  const notice = /Endgültiges Löschen und das Leeren des Papierkorbs brauchen vollen Gmail-Zugriff/u
  expect(await screen.findByText(notice)).toBeTruthy()
  fireEvent.click(await screen.findByRole('button', { name: 'Weitere Aktionen zu Privat' }))
  expect(screen.getByRole('menuitem', { name: 'Erneut anmelden' })).toBeTruthy()
  act(() => { client.setQueryData(['accounts'], [{ ...gmail, action_capabilities: { ...gmail.action_capabilities, delete: true } }]) })
  await waitFor(() => expect(screen.queryByText(notice)).toBeNull())
})

test('the history switch and span save only this account and keep its choice while off', async () => {
  const backfill = { enabled: true, span: null, default_days: 42 }
  const update = spyOn(sdk, 'mailAccountUpdate').mockImplementation((async ({ body }: { body: { backfill: object } }) =>
    ({ data: { ...account, backfill: { ...backfill, ...body.backfill } } })) as never)
  setup('row', '/accounts', { ...account, backfill }, [{ ...account, id: 'a2', display_name: 'Arbeit', backfill }])
  const toggle = await screen.findByRole('switch', { name: /Privat/ })
  fireEvent.click(screen.getByRole('button', { name: /Zeitraum für „Privat“, Standard \(42\sTage\)/ }))
  expect(screen.getAllByRole('menuitemradio').map(item => item.textContent?.replaceAll(' ', ' ')))
    .toEqual(['Standard (42 Tage)', '30 Tage', '90 Tage', '1 Jahr', '5 Jahre', 'Alles'])
  fireEvent.click(screen.getByRole('menuitemradio', { name: 'Alles' }))
  await screen.findByRole('button', { name: /Zeitraum für „Privat“, Alles/ })
  fireEvent.click(toggle)
  await waitFor(() => expect(toggle.getAttribute('aria-checked')).toBe('false'))
  expect(screen.getByRole('switch', { name: /Arbeit/ }).getAttribute('aria-checked')).toBe('true')
  fireEvent.click(toggle)
  await waitFor(() => expect(toggle.getAttribute('aria-checked')).toBe('true'))
  fireEvent.click(screen.getByRole('button', { name: /Zeitraum für „Privat“, Alles/ }))
  fireEvent.click(screen.getByRole('menuitemradio', { name: /Standard/ }))
  await screen.findByRole('button', { name: /Zeitraum für „Privat“, Standard/ })
  expect(update.mock.calls.map(([options]) => options.body)).toEqual([
    { backfill: { enabled: true, span: 'all' } }, { backfill: { enabled: false, span: 'all' } },
    { backfill: { enabled: true, span: 'all' } }, { backfill: { enabled: true, span: null } },
  ])
  expect(update.mock.calls.every(([options]) => options.path.account_id === 'a1')).toBe(true)
})

test('global off and unsupported accounts explain why no import controls are available', async () => {
  setup('row', '/accounts', { ...account, backfill: { enabled: true, span: 'all', default_days: 0 } },
    [{ ...account, id: 'a2', backfill: null }])
  await screen.findByText('Der Abruf älterer Mails ist für alle Konten ausgeschaltet.')
  expect(screen.getByText('Für dieses Konto kannst du keine älteren Mails abrufen.')).toBeTruthy()
  expect(screen.queryByRole('switch')).toBeNull()
  expect(screen.queryByRole('button', { name: /Zeitraum/ })).toBeNull()
  await settle()
})

test.each(['gmail', 'google_mail'])('the %s connector gets import controls after verification', async provider => {
  const gmail: AccountOut = { ...account, provider, connection: 'connector', auth_type: 'mistral_connector',
    chat_eligibility: 'awaiting_verification', backfill: null }
  const { client } = setup('row', '/accounts', gmail, [
    { ...gmail, id: 'a2', display_name: 'Arbeit', chat_eligibility: 'inbox_only' },
    { ...gmail, id: 'a3', display_name: 'Verein', provider: 'outlook' },
  ])
  const hint = 'Das Konto muss bestätigt sein, bevor du ältere Mails abrufen kannst.'
  const unsupported = 'Für dieses Konto kannst du keine älteren Mails abrufen.'
  const waiting = (await screen.findByText(hint)).closest('li')!
  expect(within(waiting).queryByText(unsupported)).toBeNull()
  expect(screen.getAllByText(unsupported)).toHaveLength(2)
  expect(screen.queryByRole('switch')).toBeNull()
  expect(screen.queryByRole('button', { name: /Zeitraum/ })).toBeNull()

  act(() => { client.setQueryData<AccountOut[]>(['accounts'], current => current?.map(row => row.id === gmail.id
    ? { ...row, chat_eligibility: 'eligible', backfill: { enabled: true, span: null, default_days: 42 } }
    : row)) })
  expect(await screen.findByRole('switch', { name: 'Ältere Mails für „Privat“ abrufen' })).toBeTruthy()
  expect(screen.getByRole('button', { name: /Zeitraum für „Privat“/ })).toBeTruthy()
  expect(screen.queryByText(hint)).toBeNull()
})

test('failed update leaves the last saved choice visible in English', async () => {
  spyOn(sdk, 'mailAccountUpdate').mockRejectedValue(new Error())
  const backfill = { enabled: false, span: null, default_days: 1 }
  render(<QueryClientProvider client={new QueryClient()}><I18nProvider locale="en">
    <AccountBackfill account={{ ...account, backfill }} />
  </I18nProvider></QueryClientProvider>)
  const toggle = screen.getByRole('switch', { name: /Import older email for/ })
  fireEvent.click(toggle)
  expect((await screen.findByRole('alert')).textContent).toContain('Couldn’t save your change.')
  expect(toggle.getAttribute('aria-checked')).toBe('false')
  expect(screen.getByRole('button', { name: /Default \(1\sday\)/ })).toBeTruthy()
})
