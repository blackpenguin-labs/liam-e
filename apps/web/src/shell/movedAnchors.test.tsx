import { afterAll, afterEach, expect, mock, spyOn, test } from 'bun:test'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { createMemoryHistory, createRootRoute, createRoute, createRouter, RouterProvider } from '@tanstack/react-router'
import { cleanup, render, screen, waitFor } from '@testing-library/react'
import * as sdk from '../api/generated/sdk.gen'
import { Shell, resetShellSyncForTest } from '../routes/_app'
import { movedAnchor } from './movedAnchors'

window.matchMedia = ((query: string) => ({ matches: query.includes('640') || query.includes('1024'), media: query, addEventListener() {}, removeEventListener() {} })) as unknown as typeof window.matchMedia
// Uncover the stand-in screen from the test setup again for the files that follow.
afterAll(() => { delete (window as { matchMedia?: unknown }).matchMedia })
afterEach(() => { cleanup(); mock.restore(); resetShellSyncForTest() })

function setup(path: string) {
  spyOn(sdk, 'mailSyncAll').mockResolvedValue({ data: {} } as never)
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } })
  client.setQueryData(['summary'], { accounts: [], unread_total: 0, last_sync_at: null })
  client.setQueryData(['conversations'], [])
  const root = createRootRoute({ component: Shell })
  const page = (route: string, text: string) => createRoute({ getParentRoute: () => root, path: route, component: () => <p>{text}</p> })
  const router = createRouter({
    routeTree: root.addChildren([page('/accounts', 'Mailkonten'), page('/settings/calendar', 'Kalender-Einstellungen'), page('/settings/models', 'Modell-Einstellungen'), page('/settings/audio', 'Audio-Einstellungen'),page('/settings/language', 'Sprache'), page('/settings/chat', 'Chat')]),
    history: createMemoryHistory({ initialEntries: [path] }),
  })
  render(<QueryClientProvider client={client}><RouterProvider router={router} /></QueryClientProvider>)
  return router
}

test('old anchors of moved sections point to the section’s new page and keep the anchor', () => {
  expect(movedAnchor('/accounts', 'calendar-sources')).toEqual({ to: '/settings/calendar', hash: 'calendar-sources' })
  expect(movedAnchor('/accounts/', 'calendar-sources-title')).toEqual({ to: '/settings/calendar', hash: 'calendar-sources-title' })
  expect(movedAnchor('/settings/chat', 'le-chat-model-title')).toEqual({ to: '/settings/models', hash: 'le-chat-model-title' })
  for (const anchor of ['le-voice-model-title', 'le-voice-model-choice', 'le-voices-title', 'le-pace-title', 'le-pace-choice']) {
    expect(movedAnchor('/SETTINGS/Language', anchor)).toEqual({ to: '/settings/audio', hash: anchor })
    expect(movedAnchor('/settings/models', anchor)).toEqual({ to: '/settings/audio', hash: anchor })
  }
})

test('anchors that stayed, empty anchors and other pages are not forwarded', () => {
  expect(movedAnchor('/accounts', '')).toBeUndefined()
  expect(movedAnchor('/accounts', 'accounts-heading')).toBeUndefined()
  expect(movedAnchor('/settings/language', 'le-language-title')).toBeUndefined()
  expect(movedAnchor('/settings/chat', 'le-chat-accounts-title')).toBeUndefined()
  // The new pages never forward again, and an anchor only counts on the page it came from.
  expect(movedAnchor('/settings/calendar', 'calendar-sources')).toBeUndefined()
  expect(movedAnchor('/settings/audio', 'le-voices-title')).toBeUndefined()
  expect(movedAnchor('/settings/models', 'le-chat-model-title')).toBeUndefined()
  expect(movedAnchor('/mail', 'calendar-sources')).toBeUndefined()
  expect(movedAnchor('/constructor', 'calendar-sources')).toBeUndefined()
})

test('the forwarded anchors still exist on the new pages', async () => {
  const source = async (file: string) => await Bun.file(new URL(file, import.meta.url)).text()
  const calendar = await source('../calendar/CalendarSources.tsx'), settings = await source('../settings/CalendarSettings.tsx')
  expect(settings).toContain('<CalendarSources />')
  for (const id of ['calendar-sources', 'calendar-sources-title']) expect(calendar).toContain(`id="${id}"`)
  expect(await source('../routes/_app/settings/models/index.tsx')).toContain('component: ChatModelSettings')
  expect(await source('../routes/_app/settings/audio/index.tsx')).toContain('<LanguageSettings part="voice" />')
  expect(await source('../settings/ChatModelSettings.tsx')).toContain('id="le-chat-model-title"')
  const language = await source('../settings/LanguageSettings.tsx')
  for (const id of ['le-voice-model-title', 'le-voice-model-choice', 'le-voices-title', 'le-pace-title', 'le-pace-choice']) expect(language).toContain(`id="${id}"`)
})

test('a bookmark to the calendars on „Konten“ opens the calendar settings in place', async () => {
  const router = setup('/accounts#calendar-sources')
  expect(await screen.findByText('Kalender-Einstellungen')).toBeTruthy()
  expect(router.state.location.pathname).toBe('/settings/calendar')
  expect(router.state.location.hash).toBe('calendar-sources')
  expect(router.history.length).toBe(1)
})

test.each(['/settings/language', '/settings/models'])('a bookmark to the voices on %s opens „Audio“', async page => {
  const router = setup(`${page}#le-voices-title`)
  expect(await screen.findByText('Audio-Einstellungen')).toBeTruthy()
  expect(router.state.location.pathname).toBe('/settings/audio')
  expect(router.state.location.hash).toBe('le-voices-title')
})

test('pages keep their own anchors and plain links', async () => {
  const router = setup('/settings/language#le-language-title')
  expect(await screen.findByText('Sprache')).toBeTruthy()
  cleanup(); mock.restore(); resetShellSyncForTest()
  const accounts = setup('/accounts')
  expect(await screen.findByText('Mailkonten')).toBeTruthy()
  await new Promise(resolve => setTimeout(resolve, 20))
  await waitFor(() => expect(accounts.state.location.pathname).toBe('/accounts'))
  expect(router.state.location.pathname).toBe('/settings/language')
  expect(router.state.location.hash).toBe('le-language-title')
})
