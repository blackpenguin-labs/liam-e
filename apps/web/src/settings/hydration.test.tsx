/**
 * A direct load of /settings/controls, /settings/language or /settings/models hydrates the view
 * from the server's HTML. `AppLocale` fetches the same UI settings at the app root, and these views
 * are lazy route chunks, so the settings are often cached before the chunk hydrates; the server
 * never has them. The first client render must still match the server's loading state.
 */
import { afterEach, beforeEach, expect, spyOn, test } from 'bun:test'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { act } from '@testing-library/react'
import type { ReactNode } from 'react'
import { hydrateRoot, type Root } from 'react-dom/client'
import { renderToString } from 'react-dom/server'
import * as sdk from '../api/generated/sdk.gen'
import type { UiSettingsOut } from '../api/generated/types.gen'
import { uiSettingsQuery } from '../api/queries'
import { de } from '../i18n/de'
import { I18nProvider } from '../i18n/I18n'
import { LanguageSettings } from './LanguageSettings'
import { SwipeSettings } from './SwipeSettings'

const settings: UiSettingsOut = {
  locale: 'browser', speech_pace: 'normal', swipe_left: 'archive', swipe_right: 'toggle_read', revision: 1, updated_at: '2026-01-01T00:00:00Z',
}

let mounted: { root: Root; container: HTMLElement } | undefined

beforeEach(() => {
  spyOn(sdk, 'chatModelsList').mockResolvedValue({ data: [] } as never)
  spyOn(sdk, 'audioVoicesList').mockResolvedValue({ data: { verified: true, voices: [] } } as never)
})

afterEach(() => {
  if (mounted) {
    const { root, container } = mounted
    act(() => { root.unmount() })
    container.remove()
    mounted = undefined
  }
})

const views: [string, () => ReactNode][] = [
  ['/settings/controls', () => <SwipeSettings />],
  ['/settings/language', () => <LanguageSettings />],
  ['/settings/models', () => <LanguageSettings part="voice" />],
]

test.each(views)('%s hydrates the loading state the server rendered, then shows the cached settings', async (_: string, view: () => ReactNode) => {
  const tree = (client: QueryClient) => <QueryClientProvider client={client}>
    <I18nProvider locale="de">{view()}</I18nProvider>
  </QueryClientProvider>
  const html = renderToString(tree(new QueryClient()))
  expect(html).toContain(de.settingsUi.loading)

  const container = document.createElement('div')
  container.innerHTML = html
  document.body.append(container)
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } })
  client.setQueryData(uiSettingsQuery().queryKey, settings)
  const mismatches: unknown[] = []
  await act(async () => {
    mounted = { container, root: hydrateRoot(container, tree(client), { onRecoverableError: error => { mismatches.push(error) } }) }
  })

  expect(mismatches).toEqual([])
  expect(container.textContent).not.toContain(de.settingsUi.loading)
  expect(container.querySelector('.le-swipe-fields, .le-swipe button')).not.toBeNull()
})
