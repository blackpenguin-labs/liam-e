import { afterEach, expect, test } from 'bun:test'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { cleanup, render, screen } from '@testing-library/react'
import { I18nProvider } from '../i18n/I18n'
import { ControlsSettings } from '../routes/_app/settings/controls/index'

afterEach(cleanup)

test.each([
  ['de', 'Kurzbefehl starten', 'Kehre danach zur App zurück und füge das Ergebnis ein.'],
  ['en', 'Start shortcut', 'Then return to the app and paste the result.'],
] as const)('shows the fixed shortcut test in %s', (locale, label, instruction) => {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  render(<QueryClientProvider client={client}><I18nProvider locale={locale}><ControlsSettings /></I18nProvider></QueryClientProvider>)
  expect(screen.getByRole('link', { name: label }).getAttribute('href')).toBe('shortcuts://run-shortcut?name=LIAM%20Notiz&input=text&text=liam-e%20PWA%20%C3%A4%20%26%20Test')
  expect(screen.getByText((text) => text.includes(instruction))).toBeTruthy()
})
