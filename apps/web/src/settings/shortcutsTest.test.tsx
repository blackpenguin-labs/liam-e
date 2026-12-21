// Regression test for the removed Apple Shortcuts control: /settings/controls holds the swipe settings only.
import { afterEach, expect, spyOn, test } from 'bun:test'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { createMemoryHistory, createRootRoute, createRouter, RouterProvider } from '@tanstack/react-router'
import { cleanup, render, screen } from '@testing-library/react'
import type { ReactNode } from 'react'
import * as sdk from '../api/generated/sdk.gen'
import { uiSettingsQuery } from '../api/queries'
import { de } from '../i18n/de'
import { en } from '../i18n/en'
import { I18nProvider } from '../i18n/I18n'
import { Route as ControlsRoute } from '../routes/_app/settings/controls/index'

afterEach(cleanup)

test.each([['de', de], ['en', en]] as const)('shows only the swipe settings in %s', async (locale, texts) => {
  spyOn(sdk, 'settingsUiUpdate').mockResolvedValue({ data: undefined } as never)
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } })
  client.setQueryData(uiSettingsQuery().queryKey, {
    locale: 'browser', speech_pace: 'normal', swipe_left: 'archive', swipe_right: 'toggle_read', revision: 1, updated_at: '2026-01-01T00:00:00Z',
  })
  const View = ControlsRoute.options.component as () => ReactNode
  const router = createRouter({ routeTree: createRootRoute({ component: View }), history: createMemoryHistory() })
  const { container } = render(<QueryClientProvider client={client}><I18nProvider locale={locale}><RouterProvider router={router} /></I18nProvider></QueryClientProvider>)
  expect(await screen.findByRole('heading', { name: texts.settingsUi.title })).toBeTruthy()
  expect(container.querySelectorAll('h2')).toHaveLength(1)
  expect(container.querySelector('a[href]')).toBeNull()
})
