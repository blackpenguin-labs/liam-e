// i18n-exempt: route paths and test fixtures.
import { afterAll, afterEach, expect, test } from 'bun:test'
import { readFileSync } from 'node:fs'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { createMemoryHistory, createRootRoute, createRoute, createRouter, Outlet, RouterProvider } from '@tanstack/react-router'
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { Settings, SettingsIndex } from '../prompts/Settings'
import { de } from '../i18n/de'
import { en } from '../i18n/en'
import { designTable } from '../test/designTable'
import { settingsGroups, settingsLocation, settingsSections } from './sections'

let width = 1280
window.matchMedia = ((query: string) => ({ matches: query.includes('640') ? width >= 640 : query.includes('1024') ? width >= 1024 : query.includes('1440') ? width >= 1440 : false, media: query, addEventListener() {}, removeEventListener() {} })) as unknown as typeof window.matchMedia
// Uncover the stand-in screen from the test setup again for the files that follow.
afterAll(() => { delete (window as { matchMedia?: unknown }).matchMedia })
afterEach(() => { cleanup(); width = 1280 })

function setup(path: string) {
  const query = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } })
  const root = createRootRoute({ component: () => <QueryClientProvider client={query}><Outlet /></QueryClientProvider> })
  const settings = createRoute({ getParentRoute: () => root, path: '/settings', component: Settings })
  const index = createRoute({ getParentRoute: () => settings, path: '/', component: SettingsIndex })
  const areas = settingsSections(de).map(item => createRoute({ getParentRoute: () => settings, path: item.to.replace('/settings', ''), component: () => <p>{`Bereich ${item.id}`}</p> }))
  const editor = createRoute({ getParentRoute: () => settings, path: '/prompts/$promptId', component: () => <p>Vorlage bearbeiten</p> })
  const accounts = createRoute({ getParentRoute: () => root, path: '/accounts', component: () => <p>Konten</p> })
  const router = createRouter({ routeTree: root.addChildren([settings.addChildren([index, ...areas, editor]), accounts]), history: createMemoryHistory({ initialEntries: [path] }) })
  render(<RouterProvider router={router} />)
  return router
}

test('the four groups name every area once, in both languages', () => {
  for (const texts of [de, en]) {
    const groups = settingsGroups(texts)
    expect(groups.map(group => group.label)).toEqual([texts.settingsNav.groups.general, texts.settingsNav.groups.data, texts.settingsNav.groups.assistant, texts.settingsNav.groups.privacy])
    const ids = groups.flatMap(group => group.items.map(item => item.id))
    expect(new Set(ids).size).toBe(ids.length)
    for (const item of groups.flatMap(group => group.items)) {
      expect(item.label.length).toBeGreaterThan(0)
      expect(item.description.length).toBeGreaterThan(0)
    }
  }
})

// A new or renamed entry needs the owner's approval in its issue and its row in DESIGN.md §9.7.
test('the menu is exactly the „Settings menu“ table in DESIGN.md', () => {
  const english = settingsGroups(en)
  const menu = settingsGroups(de).flatMap((group, g) => group.items.map((item, i) => {
    const other = english[g]!.items[i]!
    return [group.id, group.label, english[g]!.label, item.id, item.to, item.label, other.label, item.description, other.description]
  }))
  expect(menu).toEqual(designTable('Settings menu'))
})

test('every settings destination is a real route, so there are no placeholder areas', () => {
  const tree = readFileSync(new URL('../routeTree.gen.ts', import.meta.url), 'utf8')
  for (const item of settingsSections(de)) expect(tree).toContain(`'${item.to}'`)
  expect(settingsSections(de).some(item => item.to === '/accounts')).toBe(false)
})

test('„Zurück“ leads from an area to the list and from an editor to its area', () => {
  expect(settingsLocation('/settings/controls', de)).toEqual({ item: expect.objectContaining({ id: 'controls' }), back: '/settings' })
  expect(settingsLocation('/settings/controls/', de)?.back).toBe('/settings')
  expect(settingsLocation('/settings/prompts/abc', de)).toEqual({ item: expect.objectContaining({ id: 'prompts' }), back: '/settings/prompts' })
  expect(settingsLocation('/settings/rules/new', de)?.back).toBe('/settings/rules')
  expect(settingsLocation('/settings', de)).toBeUndefined()
  expect(settingsLocation('/settings/promptsx', de)).toBeUndefined()
})

test('on desktop the settings column marks the current area quietly and no entry looks like a button', async () => {
  setup('/settings/controls')
  const nav = await screen.findByRole('navigation', { name: de.prompts.settings })
  expect(within(nav).getByRole('heading', { level: 1, name: de.prompts.settings })).toBeTruthy()
  for (const label of Object.values(de.settingsNav.groups)) expect(within(nav).getByRole('heading', { name: label })).toBeTruthy()
  const current = within(nav).getAllByRole('link').filter(link => link.getAttribute('aria-current') === 'page')
  expect(current.map(link => link.textContent)).toEqual([de.settingsNav.items.controls.label])
  expect(nav.querySelector('.le-btn')).toBeNull()
  expect(screen.getByText('Bereich controls')).toBeTruthy()
})

test('an editor keeps its area marked in the settings column', async () => {
  setup('/settings/prompts/abc')
  const link = await screen.findByRole('link', { name: de.settingsNav.items.prompts.label })
  expect(link.getAttribute('aria-current')).toBe('page')
})

test('on desktop /settings opens Sprache instead of an empty landing page', async () => {
  const router = setup('/settings')
  await waitFor(() => expect(router.state.location.pathname).toBe('/settings/language'))
  expect((await screen.findByRole('link', { name: de.settingsNav.items.language.label })).getAttribute('aria-current')).toBe('page')
})

test('on a phone /settings lists the areas in groups and a row opens its area', async () => {
  width = 375
  const router = setup('/settings')
  expect(await screen.findByRole('heading', { name: de.settingsNav.groups.privacy })).toBeTruthy()
  expect(screen.queryByRole('navigation', { name: de.prompts.settings })).toBeNull()
  expect(screen.getByRole('heading', { level: 1, name: de.prompts.settings }).className).toBe('le-sr')
  const rows = screen.getAllByRole('link')
  expect(rows).toHaveLength(settingsGroups(de).flatMap(group => group.items).length)
  const rules = screen.getByRole('link', { name: new RegExp(de.settingsNav.items.rules.label) })
  expect(rules.textContent).toContain(de.settingsNav.items.rules.description)
  fireEvent.click(rules)
  await waitFor(() => expect(router.state.location.pathname).toBe('/settings/rules'))
  expect(await screen.findByText('Bereich rules')).toBeTruthy()
  expect(screen.getByRole('heading', { level: 1, name: de.settingsNav.items.rules.label }).className).toBe('le-sr')
  expect(screen.queryByRole('button', { name: de.settingsNav.back })).toBeNull()
})

test('on a tablet an area shows its title and „Zurück“ to the list', async () => {
  width = 800
  const router = setup('/settings/skills')
  expect((await screen.findByRole('heading', { level: 1, name: de.settingsNav.items.skills.label })).className).toBe('title')
  fireEvent.click(screen.getByRole('button', { name: de.settingsNav.back }))
  await waitFor(() => expect(router.state.location.pathname).toBe('/settings'))
  expect(await screen.findByRole('heading', { name: de.settingsNav.groups.general })).toBeTruthy()
})
