// i18n-exempt: synthetic data.
import { afterEach, expect, mock, spyOn, test } from 'bun:test'
import { QueryClient, QueryClientProvider, useInfiniteQuery, useQuery } from '@tanstack/react-query'
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import * as sdk from '../api/generated/sdk.gen'
import { QuickActions } from './QuickActions'
import { FilingMenu } from './FilingMenu'
import { FilingTags } from './FilingTags'
import { ActionToast } from './ActionToast'
import { RemovableFilingTags } from './RemovableFilingTags'
import { MailActionsProvider } from './useMailActions'
import { revertSteps } from './useFilingUndo'
import { shortcutHint } from './inboxShortcuts'
import type { MessageListItemOut } from '../api/generated/types.gen'
import { I18nProvider } from '../i18n/I18n'

const originalTimeout = globalThis.setTimeout
afterEach(() => { cleanup(); mock.restore(); globalThis.setTimeout = originalTimeout })

test('filing and undoing a selection resolves an uncached alias and deduplicates canonical IDs', async () => {
  const folders = spyOn(sdk, 'mailFoldersList').mockResolvedValue({ data: [{ id: 'f', name: 'Projects', kind: 'folder' }] } as never)
  const assign = spyOn(sdk, 'mailFilingAssign').mockResolvedValue({ data: { ok: true } } as never)
  const messages = [{ id: 'a', app_folder_id: null }, { id: 'b', app_folder_id: null }] as MessageListItemOut[]
  const read = spyOn(sdk, 'mailMessageGet').mockResolvedValue({ data: messages[0] } as never)
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  render(<QueryClientProvider client={client}><MailActionsProvider>
    <FilingMenu ids={['alias', 'a', 'b']} messages={messages} /><ActionToast />
  </MailActionsProvider></QueryClientProvider>)
  const trigger = await screen.findByRole('button', { name: 'Zuordnen' }) as HTMLButtonElement
  await waitFor(() => expect(trigger.disabled).toBe(false))
  fireEvent.click(trigger)
  fireEvent.click(await screen.findByRole('menuitem', { name: 'Ordner: Projects' }))
  await waitFor(() => expect(assign.mock.calls[0]?.[0]?.body).toEqual({ message_ids: ['a', 'b'], folder_id: 'f' }))
  expect(read).toHaveBeenCalledTimes(1)
  expect(read.mock.calls[0]?.[0]?.path).toEqual({ message_id: 'alias' })
  fireEvent.click(await screen.findByRole('button', { name: 'Rückgängig' }))
  await waitFor(() => expect(assign.mock.calls[1]?.[0]?.body).toEqual({ message_ids: ['a', 'b'], folder_id: null }))
  folders.mockRestore(); assign.mockRestore()
})

test('a bulk selection containing a read-only reference writes nothing', async () => {
  spyOn(sdk, 'mailFoldersList').mockResolvedValue({ data: [{ id: 'f', name: 'Projects', kind: 'folder' }] } as never)
  spyOn(sdk, 'mailMessageGet').mockResolvedValue({ data: { id: 'alias', local_reference_only: true } } as never)
  const assign = spyOn(sdk, 'mailFilingAssign').mockResolvedValue({ data: { ok: true } } as never)
  const client = new QueryClient()
  const mail = { id: 'a', app_folder_id: null } as MessageListItemOut
  render(<QueryClientProvider client={client}><FilingMenu ids={['alias', 'a']} messages={[mail]} /></QueryClientProvider>)
  const trigger = await screen.findByRole('button', { name: 'Zuordnen' }) as HTMLButtonElement
  await waitFor(() => expect(trigger.disabled).toBe(false))
  fireEvent.click(trigger)
  fireEvent.click(await screen.findByRole('menuitem', { name: 'Ordner: Projects' }))
  expect(await screen.findByRole('alert')).toBeTruthy()
  expect(assign).not.toHaveBeenCalled()
})

test('a stalled assignment releases queued filing for the same mail and ignores a late success', async () => {
  const folder = { id: 'b', name: 'Quick', kind: 'folder' }
  spyOn(sdk, 'mailFilingQuickActions').mockResolvedValue({ data: [{ destination: folder, score: 1 }] } as never)
  spyOn(sdk, 'mailFoldersList').mockResolvedValue({ data: [{ id: 'c', name: 'Menu', kind: 'folder' }] } as never)
  const late = Promise.withResolvers<never>()
  const assign = spyOn(sdk, 'mailFilingAssign').mockReturnValueOnce(late.promise).mockResolvedValue({ data: { ok: true } } as never)
  let expire: () => void = () => {}
  globalThis.setTimeout = ((fn: () => void, ms: number) => {
    if (ms === 15_000) {
      expire = fn
      return undefined
    }
    return originalTimeout(fn, ms)
  }) as typeof setTimeout
  const client = new QueryClient()
  const mail = { id: 'a', app_folder_id: null } as MessageListItemOut
  client.setQueryData(['message', mail.id], mail)
  render(<QueryClientProvider client={client}><QuickActions messages={[mail]} /><FilingMenu ids={[mail.id]} messages={[mail]} /></QueryClientProvider>)
  fireEvent.click(await screen.findByRole('button', { name: 'Ordner: Quick' }))
  await waitFor(() => expect(assign).toHaveBeenCalledTimes(1))
  const trigger = screen.getByRole('button', { name: 'Zuordnen' }) as HTMLButtonElement
  await waitFor(() => expect(trigger.disabled).toBe(false))
  fireEvent.click(trigger)
  fireEvent.click(await screen.findByRole('menuitemradio', { name: 'Ordner: Menu' }))
  expect(assign).toHaveBeenCalledTimes(1)
  await act(async () => { expire() })
  expect(await screen.findByText(/Die Antwort fehlt/)).toBeTruthy()
  expect(assign.mock.calls[0]?.[0]?.signal?.aborted).toBe(true)
  await waitFor(() => expect(assign.mock.calls[1]?.[0]?.body).toEqual({ message_ids: ['a'], folder_id: 'c' }))
  expect(await screen.findByText('Zuordnung gespeichert.')).toBeTruthy()
  await act(async () => { late.resolve({ data: { ok: true } } as never) })
  expect(client.getQueryData(['message', 'a'])).toMatchObject({ app_folder_id: 'c' })
})

test('filing tags show the assigned folder and labels', () => {
  render(<FilingTags folderId="f" labelIds={['l']} destinations={[
    { id: 'f', name: 'Projects', kind: 'folder' }, { id: 'l', name: 'Work', kind: 'label' },
  ]} />)
  expect(screen.getByText('Ordner: Projects')).toBeTruthy()
  expect(screen.getByText('Label: Work')).toBeTruthy()
})

test('same-named folder and label remain identifiable and deleted assignments stay hidden', () => {
  render(<FilingTags folderId="f" labelIds={['l', 'deleted']} destinations={[
    { id: 'f', name: 'Projects', kind: 'folder' }, { id: 'l', name: 'Projects', kind: 'label' },
  ]} />)
  expect(screen.getByText('Ordner: Projects').parentElement?.querySelector('.lucide-folder')).toBeTruthy()
  expect(screen.getByText('Label: Projects').parentElement?.querySelector('.lucide-tag')).toBeTruthy()
  expect(screen.queryByText(/deleted/u)).toBeNull()
})

test('assigned destinations retain type text and show their individual palette colours', () => {
  render(<FilingTags folderId="f" labelIds={['l', 'n']} destinations={[
    { id: 'f', name: 'Projects', kind: 'folder', color: 'moss' },
    { id: 'l', name: 'Important', kind: 'label', color: 'teal' },
    { id: 'n', name: 'Neutral', kind: 'label', color: 'none' },
  ]} />)
  expect(screen.getByText('Ordner: Projects').parentElement?.classList.contains('le-destination-moss')).toBe(true)
  expect(screen.getByText('Label: Important').parentElement?.classList.contains('le-destination-teal')).toBe(true)
  expect(screen.getByText('Label: Neutral').parentElement?.className).not.toContain('le-destination-')
})

test('filing choices identify same-named destinations by kind', async () => {
  const folders = spyOn(sdk, 'mailFoldersList').mockResolvedValue({ data: [
    { id: 'f', name: 'Projects', kind: 'folder' }, { id: 'l', name: 'Projects', kind: 'label' },
  ] } as never)
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  render(<QueryClientProvider client={client}><FilingMenu ids={['a']} /></QueryClientProvider>)
  const trigger = await screen.findByRole('button', { name: 'Zuordnen' }) as HTMLButtonElement
  await waitFor(() => expect(trigger.disabled).toBe(false))
  fireEvent.click(trigger)
  expect(await screen.findByRole('menuitem', { name: 'Ordner: Projects' })).toBeTruthy()
  expect(screen.getByRole('menuitem', { name: 'Label: Projects' })).toBeTruthy()
  folders.mockRestore()
})

test.each(['de', 'en'] as const)('filing choices and tags share the active locale order (%s)', async locale => {
  const data = [
    { id: 'z', name: 'Zebra', kind: 'folder' }, { id: 'a', name: 'Äpfel', kind: 'folder' },
    { id: 'l2', name: 'zeta', kind: 'label' }, { id: 'l1', name: 'Alpha', kind: 'label' },
  ] as const
  const folders = spyOn(sdk, 'mailFoldersList').mockResolvedValue({ data } as never)
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  render(<I18nProvider locale={locale}><QueryClientProvider client={client}><FilingMenu ids={['a']} /><FilingTags folderId="a" labelIds={['l2', 'l1']} destinations={[...data]} /></QueryClientProvider></I18nProvider>)
  const trigger = await screen.findByRole('button', { name: locale === 'de' ? 'Zuordnen' : 'File' }) as HTMLButtonElement
  await waitFor(() => expect(trigger.disabled).toBe(false))
  fireEvent.click(trigger)
  const choices = screen.getAllByRole('menuitem').map(row => row.textContent)
  expect(choices.slice(1)).toEqual(locale === 'de' ? ['Ordner: Äpfel', 'Ordner: Zebra', 'Label: Alpha', 'Label: zeta'] : ['Folder: Äpfel', 'Folder: Zebra', 'Label: Alpha', 'Label: zeta'])
  expect(Array.from(document.querySelectorAll('.le-filing-tags .le-tag')).map(row => row.textContent)).toEqual(locale === 'de' ? ['Ordner: Äpfel', 'Label: Alpha', 'Label: zeta'] : ['Folder: Äpfel', 'Label: Alpha', 'Label: zeta'])
  folders.mockRestore()
})

test('filing menu marks common assignments and names a mixed label selection', async () => {
  const folders = spyOn(sdk, 'mailFoldersList').mockResolvedValue({ data: [
    { id: 'f', name: 'Projects', kind: 'folder' }, { id: 'l', name: 'Work', kind: 'label' },
  ] } as never)
  const assign = spyOn(sdk, 'mailFilingAssign').mockResolvedValue({ data: { ok: true } } as never)
  const messages = [{ id: 'a', app_folder_id: 'f', app_label_ids: ['l'] }, { id: 'b', app_folder_id: 'f', app_label_ids: [] }] as MessageListItemOut[]
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  render(<QueryClientProvider client={client}><FilingMenu ids={['a', 'b']} messages={messages} /></QueryClientProvider>)
  const trigger = await screen.findByRole('button', { name: 'Zuordnen' }) as HTMLButtonElement
  await waitFor(() => expect(trigger.disabled).toBe(false))
  fireEvent.click(trigger)
  expect((await screen.findByRole('menuitemradio', { name: 'Ordner: Projects' })).getAttribute('aria-checked')).toBe('true')
  const label = screen.getByRole('menuitemcheckbox', { name: 'Label: Work (teilweise zugeordnet)' })
  expect(label.getAttribute('aria-checked')).toBe('mixed')
  fireEvent.click(label)
  await waitFor(() => expect(assign.mock.calls[0]?.[0]?.body).toEqual({ message_ids: ['a', 'b'], add_labels: ['l'] }))
  folders.mockRestore(); assign.mockRestore()
})

test('filing menu removes an already assigned label', async () => {
  const folders = spyOn(sdk, 'mailFoldersList').mockResolvedValue({ data: [{ id: 'l', name: 'Work', kind: 'label' }] } as never)
  const assign = spyOn(sdk, 'mailFilingAssign').mockResolvedValue({ data: { ok: true } } as never)
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const message = { id: 'a', app_folder_id: null, app_label_ids: ['l'] } as MessageListItemOut
  render(<QueryClientProvider client={client}><FilingMenu ids={['a']} messages={[message]} /></QueryClientProvider>)
  const trigger = await screen.findByRole('button', { name: 'Zuordnen' }) as HTMLButtonElement
  await waitFor(() => expect(trigger.disabled).toBe(false))
  fireEvent.click(trigger)
  const label = await screen.findByRole('menuitemcheckbox', { name: /^Label: Work/ })
  expect(label.getAttribute('aria-checked')).toBe('true')
  expect(label.textContent).toContain('Zum Entfernen wählen')
  expect(label.querySelector('.lucide-tag')).toBeTruthy()
  expect(label.querySelector('.lucide-check')).toBeTruthy()
  fireEvent.click(label)
  await waitFor(() => expect(assign.mock.calls[0]?.[0]?.body).toEqual({ message_ids: ['a'], remove_labels: ['l'] }))
  folders.mockRestore(); assign.mockRestore()
})

test('add-label shortcut never removes a label already assigned', async () => {
  const folders = spyOn(sdk, 'mailFoldersList').mockResolvedValue({ data: [{ id: 'l', name: 'Work', kind: 'label' }] } as never)
  const assign = spyOn(sdk, 'mailFilingAssign').mockResolvedValue({ data: { ok: true } } as never)
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const message = { id: 'a', app_label_ids: ['l'] } as MessageListItemOut
  const { rerender } = render(<QueryClientProvider client={client}><FilingMenu ids={['a']} messages={[message]} /></QueryClientProvider>)
  await waitFor(() => expect((screen.getByRole('button', { name: 'Zuordnen' }) as HTMLButtonElement).disabled).toBe(false))
  rerender(<QueryClientProvider client={client}><FilingMenu ids={['a']} messages={[message]} request={{ kind: 'label', serial: 1 }} /></QueryClientProvider>)
  const item = await screen.findByRole('menuitemcheckbox', { name: /Label: Work/ })
  expect(item.getAttribute('aria-disabled')).toBe('true')
  expect(item.textContent).toContain('Bereits gesetzt')
  fireEvent.click(item)
  expect(assign).not.toHaveBeenCalled()
  folders.mockRestore(); assign.mockRestore()
})


test('filing menu header exposes registry shortcut hints without changing destination names', async () => {
  const folders = spyOn(sdk, 'mailFoldersList').mockResolvedValue({ data: [{ id: 'f', name: 'Projects', kind: 'folder' }, { id: 'l', name: 'Work', kind: 'label' }] } as never)
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  render(<QueryClientProvider client={client}><FilingMenu ids={['a']} showShortcuts /></QueryClientProvider>)
  const trigger = await screen.findByRole('button', { name: 'Zuordnen' }) as HTMLButtonElement
  await waitFor(() => expect(trigger.disabled).toBe(false))
  fireEvent.click(trigger)
  expect(await screen.findByRole('menuitem', { name: 'Ordner: Projects' })).toBeTruthy()
  expect(screen.getByRole('menuitem', { name: 'Label: Work' })).toBeTruthy()
  const header = document.querySelector('.le-filing-shortcuts')!
  expect(header.textContent).toContain(`Ordner zuordnen ${shortcutHint('folder', 'de')}`)
  expect(header.textContent).toContain(`Label zuordnen ${shortcutHint('label', 'de')}`)
  folders.mockRestore()
})


test('label shortcut focuses and roves only through available labels', async () => {
  const folders = spyOn(sdk, 'mailFoldersList').mockResolvedValue({ data: [
    { id: 'a', name: 'Alpha', kind: 'label' }, { id: 'b', name: 'Beta', kind: 'label' }, { id: 'z', name: 'Zeta', kind: 'label' },
  ] } as never)
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const message = { id: 'mail', app_label_ids: ['a'] } as MessageListItemOut
  const { rerender } = render(<QueryClientProvider client={client}><FilingMenu ids={['mail']} messages={[message]} /></QueryClientProvider>)
  await waitFor(() => expect((screen.getByRole('button', { name: 'Zuordnen' }) as HTMLButtonElement).disabled).toBe(false))
  rerender(<QueryClientProvider client={client}><FilingMenu ids={['mail']} messages={[message]} request={{ kind: 'label', serial: 1 }} /></QueryClientProvider>)
  const disabled = await screen.findByRole('menuitemcheckbox', { name: /Label: Alpha/ })
  const beta = screen.getByRole('menuitemcheckbox', { name: 'Label: Beta' })
  const zeta = screen.getByRole('menuitemcheckbox', { name: 'Label: Zeta' })
  expect(disabled.textContent).toContain('Bereits gesetzt')
  await waitFor(() => expect(document.activeElement).toBe(beta))
  fireEvent.keyDown(screen.getByRole('menu'), { key: 'ArrowDown' })
  expect(document.activeElement).toBe(zeta)
  fireEvent.keyDown(screen.getByRole('menu'), { key: 'ArrowDown' })
  expect(document.activeElement).toBe(beta)
  folders.mockRestore()
})


test('a filing tag exposes its full name on keyboard focus', async () => {
  const name = 'A very long synthetic destination name'
  render(<FilingTags labelIds={['l']} destinations={[{ id: 'l', name, kind: 'label' }]} />)
  const tag = screen.getByRole('img', { name: `Label: ${name}` })
  fireEvent.mouseEnter(tag)
  expect(await screen.findByRole('tooltip')).toHaveProperty('textContent', `Label: ${name}`)
  fireEvent.mouseLeave(tag)
  fireEvent.keyDown(document.body, { key: 'Tab' })
  act(() => tag.focus())
  expect(await screen.findByRole('tooltip')).toHaveProperty('textContent', `Label: ${name}`)
  const css = await Bun.file(new URL('../styles/ds-app.css', import.meta.url)).text()
  expect(css).toMatch(/\.le-filing-tags \.le-tag \{[^}]*white-space: nowrap;/u)
  expect(css).toMatch(/\.le-filing-tags \.le-tag > span \{[^}]*text-overflow: ellipsis;/u)
})

const destinations = [{ id: 'f', name: 'Projects', kind: 'folder' as const }, { id: 'l', name: 'Work', kind: 'label' as const }]

test('undo restores the folder each mail had before', () => {
  expect(revertSteps([{ id: 'a', app_folder_id: 'old' }, { id: 'b' }, { id: 'c', app_folder_id: 'f' }], { folder_id: 'f' }))
    .toEqual([{ message_ids: ['a'], folder_id: 'old' }, { message_ids: ['b'], folder_id: null }])
})

test('undo removes an added label only from mails that did not have it', () => {
  expect(revertSteps([{ id: 'a', app_label_ids: ['l'] }, { id: 'b', app_label_ids: [] }], { add_labels: ['l'] }))
    .toEqual([{ message_ids: ['b'], remove_labels: ['l'] }])
})

function tags(message: { id: string; app_folder_id?: string; app_label_ids?: string[] }) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  render(<QueryClientProvider client={client}><MailActionsProvider>
    <RemovableFilingTags message={message} destinations={destinations} /><ActionToast />
  </MailActionsProvider></QueryClientProvider>)
}

test('a removed tag comes back with undo', async () => {
  const assign = spyOn(sdk, 'mailFilingAssign').mockResolvedValue({ data: { ok: true } } as never)
  tags({ id: 'a', app_folder_id: 'f' })
  fireEvent.click(screen.getByRole('button', { name: 'Aus Ordner Projects entfernen' }))
  await waitFor(() => expect(assign.mock.calls[0]?.[0]?.body).toEqual({ message_ids: ['a'], folder_id: null }))
  expect(await screen.findByText('Aus dem Ordner entfernt.')).toBeTruthy()
  fireEvent.click(screen.getByRole('button', { name: 'Rückgängig' }))
  await waitFor(() => expect(assign.mock.calls[1]?.[0]?.body).toEqual({ message_ids: ['a'], folder_id: 'f' }))
  await waitFor(() => expect(screen.queryByRole('button', { name: 'Rückgängig' })).toBeNull())
  assign.mockRestore()
})

test('a newer filing change of the same mail replaces the older undo', async () => {
  const assign = spyOn(sdk, 'mailFilingAssign').mockResolvedValue({ data: { ok: true } } as never)
  tags({ id: 'a', app_folder_id: 'f', app_label_ids: ['l'] })
  fireEvent.click(screen.getByRole('button', { name: 'Aus Ordner Projects entfernen' }))
  expect(await screen.findByText('Aus dem Ordner entfernt.')).toBeTruthy()
  fireEvent.click(screen.getByRole('button', { name: 'Label Work entfernen' }))
  expect(await screen.findByText('Label „Work“ entfernt.')).toBeTruthy()
  expect(screen.queryByRole('button', { name: /Letzte Aktionen/ })).toBeNull()
  fireEvent.click(screen.getByRole('button', { name: 'Rückgängig' }))
  await waitFor(() => expect(assign.mock.calls[2]?.[0]?.body).toEqual({ message_ids: ['a'], add_labels: ['l'] }))
  assign.mockRestore()
})

test('a failed removal offers no undo and can be retried', async () => {
  const assign = spyOn(sdk, 'mailFilingAssign')
    .mockRejectedValueOnce(new Error('offline'))
    .mockResolvedValue({ data: { ok: true } } as never)
  tags({ id: 'a', app_label_ids: ['l'] })
  const remove = screen.getByRole('button', { name: 'Label Work entfernen' })
  fireEvent.click(remove)
  expect(await screen.findByRole('alert')).toBeTruthy()
  expect(screen.queryByRole('button', { name: 'Rückgängig' })).toBeNull()
  fireEvent.click(remove)
  expect(await screen.findByText('Label „Work“ entfernt.')).toBeTruthy()
  expect(assign).toHaveBeenCalledTimes(2)
  assign.mockRestore()
})

test('a second move through an alias restores the folder after the first move', async () => {
  const folders = spyOn(sdk, 'mailFoldersList').mockResolvedValue({ data: [{ id: 'b', name: 'B', kind: 'folder' }, { id: 'c', name: 'C', kind: 'folder' }] } as never)
  const assign = spyOn(sdk, 'mailFilingAssign').mockResolvedValue({ data: { ok: true } } as never)
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  client.setQueryData(['message', 'alias'], { id: 'a', app_folder_id: 'a', app_label_ids: [] })
  function Menu() {
    const { data } = useQuery({ queryKey: ['message', 'alias'], queryFn: () => new Promise<MessageListItemOut>(() => {}), staleTime: Infinity })
    return <FilingMenu ids={['alias']} messages={[data!]} />
  }
  render(<QueryClientProvider client={client}><MailActionsProvider><Menu /><ActionToast /></MailActionsProvider></QueryClientProvider>)
  const trigger = await screen.findByRole('button', { name: 'Zuordnen' }) as HTMLButtonElement
  await waitFor(() => expect(trigger.disabled).toBe(false))
  for (const name of ['B', 'C']) {
    fireEvent.click(trigger)
    fireEvent.click(await screen.findByRole('menuitemradio', { name: `Ordner: ${name}` }))
    expect(await screen.findByText(`In Ordner „${name}“ gelegt.`)).toBeTruthy()
  }
  fireEvent.click(screen.getByRole('button', { name: 'Rückgängig' }))
  await waitFor(() => expect(assign.mock.calls[2]?.[0]?.body).toEqual({ message_ids: ['a'], folder_id: 'b' }))
  folders.mockRestore(); assign.mockRestore()
})

test('a quick action and a menu move of the same mail settle in order', async () => {
  const folder = { id: 'b', name: 'Quick', kind: 'folder' }
  spyOn(sdk, 'mailFilingQuickActions').mockResolvedValue({ data: [{ destination: folder, score: 1 }] } as never)
  spyOn(sdk, 'mailFoldersList').mockResolvedValue({ data: [{ id: 'c', name: 'Menu', kind: 'folder' }] } as never)
  const older = Promise.withResolvers<never>(), newer = Promise.withResolvers<never>()
  const assign = spyOn(sdk, 'mailFilingAssign').mockReturnValueOnce(older.promise).mockReturnValueOnce(newer.promise)
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const mail = { id: 'a', app_folder_id: 'a' } as MessageListItemOut
  client.setQueryData(['message', 'alias'], mail)
  render(<QueryClientProvider client={client}><QuickActions messages={[mail]} /><FilingMenu ids={['alias']} messages={[mail]} /></QueryClientProvider>)
  fireEvent.click(await screen.findByRole('button', { name: 'Ordner: Quick' }))
  await waitFor(() => expect(assign).toHaveBeenCalledTimes(1))
  const trigger = screen.getByRole('button', { name: 'Zuordnen' }) as HTMLButtonElement
  await waitFor(() => expect(trigger.disabled).toBe(false))
  fireEvent.click(trigger)
  fireEvent.click(await screen.findByRole('menuitemradio', { name: 'Ordner: Menu' }))
  await act(async () => { newer.resolve({ data: { ok: true } } as never) })
  expect(assign).toHaveBeenCalledTimes(1)
  await act(async () => { older.resolve({ data: { ok: true } } as never) })
  await waitFor(() => expect(assign).toHaveBeenCalledTimes(2))
  expect(client.getQueryData(['message', 'alias'])).toMatchObject({ app_folder_id: 'c' })
})

test('filing drops rows from folder, label and inbox filters when reloads fail', async () => {
  spyOn(sdk, 'mailFilingAssign').mockResolvedValue({ data: { ok: true } } as never)
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } })
  const filed = { id: 'a', app_folder_id: 'f', app_label_ids: ['l'] }
  const unfiled = { id: 'b', app_folder_id: null, app_label_ids: [] }
  const filters = [
    { folder: 'INBOX', app_folder_id: 'f' },
    { folder: 'INBOX', app_label_id: 'l' },
    { folder: 'INBOX' },
    { folder: 'ARCHIVE' },
  ]
  const reload = async () => { throw new Error('offline') }
  function List({ filter }: { filter: typeof filters[number] }) {
    useInfiniteQuery({ queryKey: ['messages', filter], queryFn: reload, initialPageParam: undefined, getNextPageParam: () => undefined })
    return null
  }
  const lists = filters.map((filter, index) => {
    const key = ['messages', filter]
    client.setQueryData(key, { pages: [{ items: index < 2 ? [filed] : index === 2 ? [unfiled] : [filed, unfiled], next_cursor: null }], pageParams: [undefined] })
    return key
  })
  spyOn(sdk, 'mailFilingQuickActions').mockResolvedValue({ data: [{ destination: destinations[0], score: 1 }] } as never)
  render(<QueryClientProvider client={client}>
    {filters.map((filter, index) => <List key={index} filter={filter} />)}
    <RemovableFilingTags message={filed} destinations={destinations} />
    <QuickActions messages={[unfiled]} />
  </QueryClientProvider>)
  const quickActions = await screen.findByRole('group', { name: 'Schnell zuordnen' })
  for (const [index, button] of [
    screen.getByRole('button', { name: 'Aus Ordner Projects entfernen' }),
    screen.getByRole('button', { name: 'Label Work entfernen' }),
    within(quickActions).getByRole('button', { name: 'Ordner: Projects' }),
  ].entries()) {
    await act(async () => { fireEvent.click(button) })
    await waitFor(() => {
      for (const key of lists) {
        expect(client.getQueryState(key)).toMatchObject({ status: 'error', fetchStatus: 'idle' })
      }
      expect(client.getQueryData(lists[index]!)).toMatchObject({ pages: [{ items: [] }] })
    })
  }
  expect(lists.map(key => client.getQueryData(key))).toEqual([
    ...filters.slice(0, 3).map(() => ({ pages: [{ items: [], next_cursor: null }], pageParams: [undefined] })),
    { pages: [{ items: [{ ...filed, app_folder_id: null, app_label_ids: [] }, { ...unfiled, app_folder_id: 'f' }], next_cursor: null }], pageParams: [undefined] },
  ])
})

test.each(['refused', 'stalled'] as const)('a %s undo step does not keep the other mails filed', async failure => {
  if (failure === 'stalled') {
    globalThis.setTimeout = ((fn: () => void, ms: number) =>
      originalTimeout(fn, ms === 15_000 ? 10 : ms)) as typeof setTimeout
  }
  const folders = spyOn(sdk, 'mailFoldersList').mockResolvedValue({ data: [{ id: 'f', name: 'Projects', kind: 'folder' }] } as never)
  const assign = spyOn(sdk, 'mailFilingAssign').mockImplementation((async ({ body }: { body: { folder_id?: string | null } }) => {
    if (body.folder_id === 'gone') {
      if (failure === 'stalled') return new Promise(() => {})
      throw new Error('refused')
    }
    return { data: { ok: true } }
  }) as never)
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const messages = [{ id: 'a', app_folder_id: 'gone' }, { id: 'b', app_folder_id: null }] as MessageListItemOut[]
  render(<QueryClientProvider client={client}><MailActionsProvider><FilingMenu ids={['a', 'b']} messages={messages} /><ActionToast /></MailActionsProvider></QueryClientProvider>)
  const trigger = await screen.findByRole('button', { name: 'Zuordnen' }) as HTMLButtonElement
  await waitFor(() => expect(trigger.disabled).toBe(false))
  fireEvent.click(trigger)
  fireEvent.click(await screen.findByRole('menuitemradio', { name: 'Ordner: Projects' }))
  fireEvent.click(await screen.findByRole('button', { name: 'Rückgängig' }))
  await waitFor(() => expect(assign.mock.calls[2]?.[0]?.body).toEqual({ message_ids: ['b'], folder_id: null }))
  expect(await screen.findByText(/nicht vollständig geklappt/)).toBeTruthy()
  if (failure === 'stalled') expect(assign.mock.calls[1]?.[0]?.signal?.aborted).toBe(true)
  folders.mockRestore(); assign.mockRestore()
})
