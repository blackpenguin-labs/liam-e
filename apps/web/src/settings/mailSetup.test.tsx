// i18n-exempt: API paths and synthetic fixtures.
import { afterEach, expect, test } from 'bun:test'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { client as api } from '../api/generated/client.gen'
import type { MailSetup as SetupResponse } from '../api/generated/types.gen'
import { I18nProvider } from '../i18n/I18n'
import { en } from '../i18n/en'
import { de } from '../i18n/de'
import { MailSetup } from './MailSetup'

const originalFetch = globalThis.fetch, originalConfig = api.getConfig()
afterEach(() => { cleanup(); globalThis.fetch = originalFetch; api.setConfig(originalConfig) })

const fixture: SetupResponse = {
  accounts: [{ id: 'one', name: 'Work', count: 7 }, { id: 'empty', name: 'Empty', count: 0 }],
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

function open(locale: 'de' | 'en', post: (path: string, body: Record<string, unknown>) => Response) {
  api.setConfig({ baseUrl: 'https://api.example.test' })
  const methods: string[] = []
  const writes: [string, Record<string, unknown>][] = []
  globalThis.fetch = (async (input, init) => {
    const request = input instanceof Request ? input : new Request(input, init)
    const url = new URL(request.url)
    methods.push(`${request.method} ${url.pathname}${url.search}`)
    if (request.method === 'GET') return Response.json(url.searchParams.has('analyse')
      ? fixture : { accounts: fixture.accounts, destinations: [], rules: [] })
    const body = await request.json() as Record<string, unknown>
    writes.push([url.pathname, body])
    return post(url.pathname, body)
  }) as typeof fetch
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  render(<QueryClientProvider client={client}><I18nProvider locale={locale}><MailSetup /></I18nProvider></QueryClientProvider>)
  return { methods, writes }
}

test.each([['de', de], ['en', en]] as const)('opens read-only and creates exactly the selection with edited names (%s)', async (locale, texts) => {
  const t = texts.mailSetup
  const folders = '/api/v1/mail/folders', rules = '/api/v1/mail/rules'
  const { methods, writes } = open(locale, path => Response.json({ id: path === folders ? 'new-folder' : 'new-rule' }))
  await screen.findByText(t.member('Work', t.count(7)))
  expect(screen.getByText(t.member('Empty', t.count(0)))).toBeTruthy()
  expect(methods).toEqual(['GET /api/v1/settings/setup'])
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
