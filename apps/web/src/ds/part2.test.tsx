import { mailCapabilities } from '../test/mailCapabilities'
import { afterEach, expect, mock, test } from 'bun:test'
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react'
import type { AccountOut, MessageListItemOut, ProposalItem, SendDraft } from '../api/generated/types.gen'
import { ConfirmCard } from './ConfirmCard'
import { MailRow } from './MailRow'
import { Composer } from './Composer'
import { AccountCard } from './AccountCard'
import { shortcutHint } from '../mail/inboxShortcuts'

afterEach(cleanup)
const items: ProposalItem[] = ['a', 'b', 'c', 'd'].map(id => ({ id, kind: 'mail', title: id, subtitle: '' }))
const draft: SendDraft = { account_id: '1', body: 'Alt', cc: [], mode: 'new', quote: '', reply_to_message_id: null, subject: 'Betreff', to: ['max@example.org'] }
const mail: MessageListItemOut = { id: '1', account_id: '1', folder: 'INBOX', color_index: 0, deadline: '2026-11-21', has_attachments: true, internal_date: null, is_flagged: false, is_read: false, needs_reply: false, sender_address: 'a@example.org', sender_name: 'Anna', snippet: '', subject: 'Nebenkostenabrechnung 2025' }

test('confirmation uses selection count and edited draft', () => {
  const confirm = mock(() => {})
  const label = mock((n: number) => `${n} bestätigen`)
  render(<ConfirmCard title="Bestätigen?" reason="Grund" items={items} irreversibleNote="Nicht umkehrbar" confirmLabel={label} draft={draft} onConfirm={confirm} onCancel={() => {}} />)
  fireEvent.click(screen.getByLabelText('a'))
  expect(label).toHaveBeenLastCalledWith(3)
  expect(screen.getByText('Nicht umkehrbar')).toBeTruthy()
  fireEvent.change(screen.getByDisplayValue('Alt'), { target: { value: 'Neu' } })
  fireEvent.click(screen.getByRole('button', { name: '3 bestätigen' }))
  expect(confirm).toHaveBeenCalledWith(['b', 'c', 'd'], 'Neu', [])
  for (const id of ['b', 'c', 'd']) fireEvent.click(screen.getByLabelText(id))
  expect((screen.getByRole('button', { name: '0 bestätigen' }) as HTMLButtonElement).disabled).toBe(true)
})

test('a send draft confirms without items, an item list without a draft needs a selection', () => {
  const confirm = mock(() => {})
  render(<ConfirmCard title="Mail senden?" reason="" items={[]} confirmLabel={() => 'Senden'} draft={draft} onConfirm={confirm} onCancel={() => {}} />)
  fireEvent.click(screen.getByRole('button', { name: 'Senden' }))
  expect(confirm).toHaveBeenCalledWith([], 'Alt', [])
  cleanup()
  render(<ConfirmCard title="Archivieren?" reason="" items={[]} confirmLabel={n => `${n} archivieren`} onConfirm={confirm} onCancel={() => {}} />)
  expect((screen.getByRole('button', { name: '0 archivieren' }) as HTMLButtonElement).disabled).toBe(true)
})

test('confirm checkbox alignment and coarse mail reference targets', async () => {
  const css = await Bun.file(new URL('../styles/ds.css', import.meta.url)).text()
  const appCss = await Bun.file(new URL('../styles/ds-app.css', import.meta.url)).text()
  const nameRule = css.match(/\.le-confirm-item-name \{([^}]+)\}/u)?.[1]
  for (const property of ['display: inline-flex', 'align-items: center', 'gap: var(--space-3)']) expect(nameRule).toContain(property)
  const touchRule = appCss.match(/@media \(pointer: coarse\) \{ \.le-mailref-actions \.le-icon-btn, \.le-confirm-item label \{([^}]+)\} \}/u)?.[1]
  expect(touchRule).toContain('min-width: var(--control-height-lg)')
  expect(touchRule).toContain('min-height: var(--control-height-lg)')
  render(<ConfirmCard title="Bestätigen?" reason="Grund" items={items} confirmLabel={n => `${n} bestätigen`} onConfirm={() => {}} onCancel={() => {}} />)
  const name = screen.getByLabelText('a').closest('.le-confirm-item-name')
  expect(name?.querySelector('strong')?.textContent).toBe('a')
})

test('confirmation rows allow long titles, details and attachment names to wrap', async () => {
  const css = await Bun.file(new URL('../styles/ds.css', import.meta.url)).text()
  const labelRule = css.match(/\.le-confirm-item label \{([^}]+)\}/u)?.[1]
  expect(labelRule).toContain('min-width: 0')
  expect(labelRule).toContain('overflow-wrap: anywhere')
  expect(css.match(/\.le-confirm-item-name \{([^}]+)\}/u)?.[1]).toContain('min-width: 0')
})

test('confirmation head and draft wrap unbroken text', async () => {
  const css = await Bun.file(new URL('../styles/ds.css', import.meta.url)).text()
  const appCss = await Bun.file(new URL('../styles/ds-app.css', import.meta.url)).text()
  expect(css.match(/\.le-confirm-head \{([^}]+)\}/u)?.[1]).toContain('overflow-wrap: anywhere')
  expect(appCss.match(/\.le-confirm-draft \{([^}]+)\}/u)?.[1]).toContain('overflow-wrap: anywhere')
})

test('the "more" button of a row names the subject for screen readers, its tooltip says only what it does', () => {
  const subject = Array(20).fill('Sehr langer Betreff').join(' ')
  render(<MailRow mail={{ ...mail, subject }} selected={false} coarse onOpen={() => {}} onArchive={() => {}} onToggleRead={() => {}} onTrash={() => {}} />)
  const more = screen.getByRole('button', { name: `Weitere Aktionen zu ${subject}` })
  fireEvent.keyDown(document.body, { key: 'Tab' })
  act(() => more.focus())
  expect(screen.getByRole('tooltip').textContent).toBe('Weitere Aktionen')
})

test('unread coarse mail exposes its actions and markers', () => {
  render(<MailRow mail={mail} selected={false} coarse onOpen={() => {}} onArchive={() => {}} onToggleRead={() => {}} onTrash={() => {}} />)
  expect(document.querySelector('.le-mailrow.is-unread')).toBeTruthy()
  fireEvent.click(screen.getByRole('button', { name: 'Weitere Aktionen zu Nebenkostenabrechnung 2025' }))
  expect(screen.getByRole('menu')).toBeTruthy()
  fireEvent.keyDown(screen.getByRole('menu'), { key: 'Escape' })
  expect(document.activeElement).toBe(screen.getByRole('button', { name: 'Weitere Aktionen zu Nebenkostenabrechnung 2025' }))
  expect(document.querySelector('.le-tag--warm')).toBeTruthy()
  expect(screen.getByRole('img', { name: 'Anhang' }).querySelector('.lucide-paperclip')).toBeTruthy()
})

test('the trash action of a mail row names the same shortcut as the open mail', async () => {
  render(<MailRow mail={mail} selected={false} coarse={false} onOpen={() => {}} onArchive={() => {}} onToggleRead={() => {}} onTrash={() => {}} />)
  fireEvent.mouseEnter(screen.getByRole('button', { name: 'In den Papierkorb' }))
  expect(await screen.findByRole('tooltip')).toHaveProperty('textContent', `In den Papierkorb (${shortcutHint('trash', 'de')})`)
})

test('mail action menu displays the same keys as the shortcut registry', () => {
  render(<MailRow mail={mail} selected={false} coarse onOpen={() => {}} onArchive={() => {}} onToggleRead={() => {}} onTrash={() => {}} />)
  fireEvent.click(screen.getByRole('button', { name: 'Weitere Aktionen zu Nebenkostenabrechnung 2025' }))
  expect(screen.getByRole('menuitem', { name: `Archivieren (${shortcutHint('archive', 'de')})` })).toBeTruthy()
  expect(screen.getByRole('menuitem', { name: `In den Papierkorb (${shortcutHint('trash', 'de')})` })).toBeTruthy()
})

test('a flagged mail row shows the warm urgency dot with a name and a tooltip', async () => {
  const { rerender } = render(<MailRow mail={{ ...mail, is_flagged: true }} selected={false} coarse={false} onOpen={() => {}} onArchive={() => {}} onToggleRead={() => {}} onTrash={() => {}} />)
  const dot = screen.getByRole('img', { name: 'Dringend' })
  expect(dot.classList.contains('le-dot--warm')).toBe(true)
  expect(dot.closest('.le-mailrow-side')).toBeTruthy()
  fireEvent.mouseEnter(dot)
  expect(await screen.findByRole('tooltip')).toHaveProperty('textContent', 'Dringend')
  rerender(<MailRow mail={{ ...mail, is_flagged: false }} selected={false} coarse={false} onOpen={() => {}} onArchive={() => {}} onToggleRead={() => {}} onTrash={() => {}} />)
  expect(screen.queryByRole('img', { name: 'Dringend' })).toBeNull()
})

test('the urgency dot stays visible and reachable while the row shows its action bar', async () => {
  // jsdom has no layout and no :hover; `is-hover` is the state class that shares the hover rules.
  const style = document.createElement('style')
  style.textContent = await Bun.file(new URL('../styles/ds.css', import.meta.url)).text()
  document.head.append(style)
  try {
    const { container } = render(<MailRow mail={{ ...mail, is_flagged: true, internal_date: '2026-11-14T08:57:00Z' }} selected={false} coarse={false} onOpen={() => {}} onArchive={() => {}} onToggleRead={() => {}} onTrash={() => {}} />)
    const row = container.querySelector('.le-mailrow')!
    const actions = container.querySelector('.le-mailrow-actions')!
    row.classList.add('is-hover')
    expect(getComputedStyle(actions).display).toBe('flex')
    expect(getComputedStyle(screen.getByRole('img', { name: 'Dringend' })).visibility).toBe('visible')
    expect(getComputedStyle(container.querySelector('time')!).visibility).toBe('visible')
    // A fixed-height snippet slot contains the absolute toolbar, leaving subject, tags and side outside it.
    const slot = container.querySelector('.le-mailrow-snippet-slot')!
    expect(slot.contains(actions)).toBe(true)
    expect(slot.contains(container.querySelector('.le-mailrow-subject'))).toBe(false)
    expect(slot.contains(container.querySelector('.le-mailrow-side'))).toBe(false)
    expect(style.textContent).toMatch(/\.le-mailrow-snippet-slot \{ position: relative;[^}]*height: 24px;/u)
    expect(style.textContent).toMatch(/^\.le-mailrow-actions \{ position: absolute;[^}]*inset: 0;[^}]*flex-wrap: nowrap;/mu)
    expect(style.textContent).toMatch(/\.le-mailrow-actions \.le-icon-btn \{ width: 24px; height: 24px; \}/u)
    fireEvent.mouseEnter(screen.getByRole('img', { name: 'Dringend' }))
    expect(await screen.findByRole('tooltip')).toHaveProperty('textContent', 'Dringend')
  } finally {
    style.remove()
  }
})

test('a long subject ends with an ellipsis on an inner block, since a button ignores text-overflow on its own text', async () => {
  const css = await Bun.file(new URL('../styles/ds.css', import.meta.url)).text()
  const { container } = render(<MailRow mail={mail} selected={false} coarse={false} onOpen={() => {}} onArchive={() => {}} onToggleRead={() => {}} onTrash={() => {}} />)
  const subject = container.querySelector('button.le-mailrow-subject')!
  expect(subject.firstElementChild?.className).toBe('le-mailrow-subject-text')
  expect(css).toMatch(/\.le-mailrow-subject-text \{ display: block; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; \}/u)
  expect(css).toMatch(/\.le-mailrow-subject \{ display: block; width: 100%; min-width: 0;/u)
})

test('selected mail row is current and keeps its selected styling', async () => {
  const props = { mail, coarse: true, onOpen: () => {}, onArchive: () => {}, onToggleRead: () => {}, onTrash: () => {} }
  const { container, rerender } = render(<MailRow {...props} selected />)
  const row = container.querySelector('.le-mailrow')!
  expect(row.getAttribute('aria-current')).toBe('true')
  expect(row.hasAttribute('aria-selected')).toBe(false)
  const css = await Bun.file(new URL('../styles/ds.css', import.meta.url)).text()
  expect(css).toContain('.le-mailrow[aria-current="true"] { background: var(--accent-soft); }')
  rerender(<MailRow {...props} selected={false} />)
  expect(row.hasAttribute('aria-current')).toBe(false)
})

test('touch chat and actions share the right-hand time column', async () => {
  const css = await Bun.file(new URL('../styles/ds-app.css', import.meta.url)).text()
  expect(css).toMatch(/\.le-mailrow-side \{[^}]*grid-column: 3;/u)
  expect(css).toMatch(/\.le-mailrow-more \{[^}]*align-self: flex-end;/u)
  expect(css).toMatch(/@media \(max-width: 639px\), \(pointer: coarse\) \{[^\n]*\.le-mailrow-more \{ display: flex; \}/u)
  render(<MailRow mail={{ ...mail, internal_date: '2026-11-13T08:00:00Z' }} selected={false} coarse onAsk={() => {}} onOpen={() => {}} onArchive={() => {}} onToggleRead={() => {}} onTrash={() => {}} />)
  const side = document.querySelector('.le-mailrow-side')!
  expect(side.querySelector('time')).toBeTruthy()
  expect(side.contains(screen.getByRole('button', { name: /Im Chat zu/ }))).toBe(true)
  expect(side.querySelector('.le-mailrow-more')?.contains(screen.getByRole('button', { name: 'Weitere Aktionen zu Nebenkostenabrechnung 2025' }))).toBe(true)
})

test('mail row shows a missing subject', () => {
  render(<MailRow mail={{ ...mail, subject: '' }} selected={false} coarse onOpen={() => {}} onArchive={() => {}} onToggleRead={() => {}} onTrash={() => {}} />)
  expect(screen.getByRole('button', { name: 'Ohne Betreff' })).toBeTruthy()
  expect(screen.getByRole('button', { name: 'Weitere Aktionen zu Ohne Betreff' })).toBeTruthy()
})

test('composer submits on Enter and stops while busy', () => {
  const submit = mock(() => {}), stop = mock(() => {})
  const props = { value: 'Hallo', onChange: () => {}, onSubmit: submit, onStop: stop, placeholder: 'Frage' }
  const { rerender } = render(<Composer {...props} busy={false} />)
  fireEvent.keyDown(screen.getByPlaceholderText('Frage'), { key: 'Enter', shiftKey: true })
  expect(submit).toHaveBeenCalledTimes(0)
  fireEvent.keyDown(screen.getByPlaceholderText('Frage'), { key: 'Enter' })
  expect(submit).toHaveBeenCalledTimes(1)
  expect(screen.queryByRole('button', { name: 'Alle Konten' })).toBeNull()
  rerender(<Composer {...props} busy />)
  const button = screen.getByRole('button', { name: 'Anhalten' })
  expect(button.className).toContain('le-send--stop')
  fireEvent.click(button)
  expect(stop).toHaveBeenCalledTimes(1)
  rerender(<Composer {...props} value="" busy={false} />)
  expect((screen.getByRole('button', { name: 'Senden' }) as HTMLButtonElement).disabled).toBe(true)
})

test('IMAP account reports a rejected password and points to reconnecting', () => {
  const account: AccountOut = { action_capabilities: mailCapabilities(), id: '1', auth_type: 'imap_password', color_index: 0, connection: 'imap', created_at: '', display_name: 'Privat', email_address: 'a@example.org', error_code: 'auth_expired', is_active: true, last_sync_at: null, message_count: 1, provider: 'imap', state: 'auth_expired', unread: 0, updated_at: '' }
  const props = { onSync: () => {}, onReconnect: () => {}, onRename: () => {}, onRemove: () => {} }
  const { rerender } = render(<AccountCard account={account} {...props} />)
  expect(screen.getByText('Anmeldung abgelehnt')).toBeTruthy()
  expect(screen.getByText('Der Mailserver lehnt das App-Passwort ab. Verbinde das Konto erneut und gib das neue App-Passwort ein.')).toBeTruthy()
  expect(screen.getByRole('button', { name: 'Erneut anmelden' })).toBeTruthy()
  rerender(<AccountCard account={{ ...account, state: 'error', error_code: 'secret_not_found' }} {...props} />)
  expect(screen.getByText('Das Secret wurde nicht gefunden oder ist nicht lesbar. Prüfe den Namen und die Freigabe in Mistral Studio.')).toBeTruthy()
})

test('account status reflects syncing and login errors', () => {
  const account: AccountOut = { action_capabilities: mailCapabilities(), id: '1', auth_type: 'oauth2', color_index: 0, connection: 'oauth', created_at: '', display_name: 'Privat', email_address: 'a@example.org', error_code: '', is_active: true, last_sync_at: null, message_count: 1, provider: 'Gmail', state: 'syncing', unread: 0, updated_at: '' }
  const reconnect = mock(() => {})
  const props = { onSync: () => {}, onReconnect: reconnect, onRename: () => {}, onRemove: () => {} }
  const { rerender } = render(<AccountCard account={account} {...props} />)
  expect(screen.getByText('Wird abgerufen …')).toBeTruthy()
  fireEvent.click(screen.getByRole('button', { name: 'Weitere Aktionen zu Privat' }))
  expect(screen.getByRole('menuitem', { name: /^Abrufen/u }).getAttribute('aria-disabled')).toBe('true')
  rerender(<AccountCard account={{ ...account, state: 'error', error_code: 'auth_expired' }} {...props} />)
  expect(screen.getByText('Die Anmeldung ist abgelaufen. Melde dich noch mal beim Anbieter an.')).toBeTruthy()
  fireEvent.click(screen.getByRole('button', { name: 'Erneut anmelden' }))
  expect(reconnect).toHaveBeenCalledTimes(1)
})

test('input and composer show the standard 2 px focus ring instead of their own glow', async () => {
  const css = await Bun.file(new URL('../styles/ds.css', import.meta.url)).text()
  const rule = (selector: string) => css.split(`${selector} {`)[1]?.split('}')[0] ?? ''
  expect(rule(':focus-visible')).toContain('outline: 2px solid var(--focus-ring); outline-offset: 2px')
  expect(rule('.le-composer:has(textarea:focus-visible)')).toContain('outline: 2px solid var(--focus-ring); outline-offset: 2px')
  expect(rule('.le-input:focus')).not.toContain('outline')
  expect(css).not.toContain('0 0 0 4px var(--accent-soft)')
  expect(rule('.le-composer:focus-within, .le-composer.is-focus')).toContain('border-color: var(--control-border)')
})

function withPointer(coarse: boolean, run: () => void | Promise<void>) {
  const original = window.matchMedia
  window.matchMedia = ((query: string) => ({ matches: coarse && query === '(pointer: coarse)', addEventListener() {}, removeEventListener() {} })) as unknown as typeof window.matchMedia
  return Promise.resolve().then(run).finally(() => { window.matchMedia = original })
}
const composer = <Composer value="" onChange={() => {}} onSubmit={() => {}} onStop={() => {}} busy={false} placeholder="Frage" autoFocus />

test('the composer takes focus by itself with a mouse, never on a touch screen', async () => {
  await withPointer(false, () => { render(composer); expect(document.activeElement).toBe(screen.getByRole('textbox')) })
  cleanup()
  await withPointer(true, () => { render(composer); expect(document.activeElement).toBe(document.body) })
})

test('a page the keyboard left shifted returns to the top once no field has focus', async () => {
  const originalScrollTo = window.scrollTo, scrollTo = mock(() => {})
  window.scrollTo = scrollTo as unknown as typeof window.scrollTo
  Object.defineProperty(window, 'scrollY', { configurable: true, value: 336 })
  const later = () => act(() => new Promise<void>(resolve => setTimeout(resolve, 150)))
  try {
    await withPointer(true, async () => {
      render(composer)
      const field = screen.getByRole('textbox')
      await later(); scrollTo.mockClear()
      field.focus(); await later()
      fireEvent.focusOut(field); await later()
      expect(scrollTo).not.toHaveBeenCalled()
      field.blur(); await later()
      expect(scrollTo).toHaveBeenCalledWith(0, 0)
    })
  } finally {
    window.scrollTo = originalScrollTo
    Object.defineProperty(window, 'scrollY', { configurable: true, value: 0 })
  }
})

test('a keyboard resize returns a shifted viewport to the top, but leaves a pinch zoom alone', async () => {
  const originalScrollTo = window.scrollTo, originalViewport = window.visualViewport, scrollTo = mock(() => {})
  const viewport = Object.assign(new window.EventTarget(), { scale: 2, offsetTop: 336 })
  window.scrollTo = scrollTo as unknown as typeof window.scrollTo
  Object.defineProperty(window, 'visualViewport', { configurable: true, value: viewport })
  const resize = () => act(async () => { viewport.dispatchEvent(new window.Event('resize')); await new Promise<void>(resolve => setTimeout(resolve, 150)) })
  try {
    await withPointer(true, async () => {
      render(composer)
      await resize()
      expect(scrollTo).not.toHaveBeenCalled()
      viewport.scale = 1
      await resize()
      expect(scrollTo).toHaveBeenCalledWith(0, 0)
    })
  } finally {
    window.scrollTo = originalScrollTo
    Object.defineProperty(window, 'visualViewport', { configurable: true, value: originalViewport })
  }
})

test('mobile composer options are portaled and return focus on Escape', async () => {
  const original = window.matchMedia
  window.matchMedia = (() => ({ matches: true, addEventListener() {}, removeEventListener() {} })) as unknown as typeof window.matchMedia
  try {
    const view = render(<Composer value="" onChange={() => {}} onSubmit={() => {}} onStop={() => {}} busy={false} placeholder="Frage" controls={<><button>Favoriten</button><button>Aufgaben</button></>} />)
    const trigger = screen.getByRole('button', { name: 'Weitere Optionen' })
    fireEvent.click(trigger)
    const popup = await screen.findByRole('group', { name: 'Weitere Optionen' })
    expect(popup.parentElement).toBe(document.body)
    expect(view.container.contains(popup)).toBe(false)
    expect(document.activeElement).toBe(screen.getByRole('button', { name: 'Favoriten' }))
    const last = screen.getByRole('button', { name: 'Aufgaben' }); last.focus()
    fireEvent.keyDown(last, { key: 'Tab' })
    expect(screen.queryByRole('group', { name: 'Weitere Optionen' })).toBeNull()
    expect(document.activeElement).toBe(trigger)
    fireEvent.click(trigger)
    await screen.findByRole('group', { name: 'Weitere Optionen' })
    fireEvent.keyDown(document.body, { key: 'Escape' })
    expect(screen.queryByRole('group', { name: 'Weitere Optionen' })).toBeNull()
    expect(document.activeElement).toBe(trigger)
  } finally { window.matchMedia = original }
})

test('mobile single-line composer centers its 20 px line box inside the 54 px height', async () => {
  const appCss = await Bun.file(new URL('../styles/ds-app.css', import.meta.url)).text()
  const mobileBlock = appCss.match(/@media \(max-width: 639px\) \{([\s\S]*?)\n\}/u)?.[1] ?? ''
  expect(mobileBlock).toContain('.le-composer { position: relative; display: grid; grid-template-columns: minmax(0, 1fr) auto; align-items: center; }')
  expect(mobileBlock).toContain('.le-composer textarea { min-width: 0; padding: var(--space-4) var(--space-3) var(--space-4) var(--space-4); line-height: 20px; }')
  expect(mobileBlock).toContain('.le-composer-bar { align-self: end; flex-wrap: nowrap; gap: var(--space-1); padding: var(--space-1); }')
})


test('mobile rows hide the desktop action bar in every active state', async () => {
  const css = await Bun.file(new URL('../styles/ds-app.css', import.meta.url)).text()
  expect(css).toMatch(/@media \(max-width: 639px\), \(pointer: coarse\) \{[^\n]*\.le-mailrow:hover \.le-mailrow-actions[^\n]*\.le-mailrow:focus-within \.le-mailrow-actions[^\n]*\.le-mailrow\.is-hover \.le-mailrow-actions[^\n]*\.le-mailrow\[aria-current="true"\] \.le-mailrow-actions \{ display: none; \}/u)
})


test('the empty snippet still has the stable toolbar slot', async () => {
  const { container } = render(<MailRow mail={{ ...mail, snippet: '' }} selected coarse={false} onOpen={() => {}} onArchive={() => {}} onToggleRead={() => {}} onTrash={() => {}} />)
  const slot = container.querySelector('.le-mailrow-snippet-slot')!
  expect(slot.querySelector('.le-mailrow-actions')).toBeTruthy()
  expect(slot.querySelector('.le-mailrow-snippet')?.textContent).toBe('')
  const css = await Bun.file(new URL('../styles/ds.css', import.meta.url)).text()
  expect(css).toMatch(/\.le-mailrow-snippet-slot \{[^}]*height: 24px;/u)
  expect(css).toMatch(/\.le-mailrow-actions \{ position: absolute;[^}]*inset: 0;/u)
})


test('the snippet toolbar uses each row state background with a soft fade', async () => {
  const css = await Bun.file(new URL('../styles/ds.css', import.meta.url)).text()
  const app = await Bun.file(new URL('../styles/ds-app.css', import.meta.url)).text()
  expect(css).toContain('--le-row-bg: var(--surface)')
  expect(css).toContain('--le-row-bg: var(--surface-soft)')
  expect(css).toContain('--le-row-bg: var(--accent-soft)')
  expect(app).toMatch(/\.le-mailrow-swipe \.le-mailrow\.is-checked \{ --le-row-bg: var\(--accent-soft\);/u)
  expect(css).toMatch(/\.le-mailrow-actions \{[^}]*linear-gradient\(to right, transparent, var\(--le-row-bg\) 12px\)/u)
})


test('row filing tags expose names without adding tab stops', () => {
  render(<MailRow mail={{ ...mail, app_label_ids: ['label'] }} filingDestinations={[{ id: 'label', name: 'Example', kind: 'label' }]} selected={false} coarse={false} onOpen={() => {}} onArchive={() => {}} onToggleRead={() => {}} onTrash={() => {}} />)
  const tag = screen.getByRole('img', { name: 'Label: Example' })
  expect(tag.tabIndex).toBe(-1)
  expect(tag.hasAttribute('aria-label')).toBe(true)
})

test('the row quick-action focus ring is inset and the snippet stays accessible', async () => {
  const css = await Bun.file(new URL('../styles/ds.css', import.meta.url)).text()
  expect(css).toMatch(/\.le-mailrow-actions \.le-quick-actions \.le-btn:focus-visible \{[^}]*outline-offset: -2px;/u)
  expect(css).toMatch(/\.le-mailrow:hover[^\n]*\.le-mailrow-snippet[^\n]*opacity: 0;/u)
  const { container } = render(<MailRow mail={{ ...mail, snippet: 'Synthetic snippet' }} selected coarse={false} onOpen={() => {}} onArchive={() => {}} onToggleRead={() => {}} onTrash={() => {}} />)
  expect(container.querySelector('.le-mailrow-snippet')?.textContent).toBe('Synthetic snippet')
  expect(container.querySelector('.le-mailrow-snippet')?.hasAttribute('aria-hidden')).toBe(false)
})
