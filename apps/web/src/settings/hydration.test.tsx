/**
 * A direct load of a settings page hydrates the view from the server's HTML. The app shell starts
 * the UI settings (`AppLocale`), the mail summary and the conversations (`_app`, `Sidebar`), and the
 * settings views are lazy route chunks, so those queries are often cached before the chunk hydrates;
 * the server never has them. The first client render must still match the server's loading state.
 *
 * The views are the route components themselves, so /settings/models includes the chat model
 * settings next to the voice settings (#223, #226). A direct load of every settings page in
 * headless Chromium, with the route chunks delayed until the shell's queries had answered, showed
 * no other view that renders from these queries during hydration (#226).
 */
import { afterEach, beforeEach, expect, spyOn, test } from 'bun:test'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { act, waitFor } from '@testing-library/react'
import type { ComponentType } from 'react'
import { hydrateRoot, type Root } from 'react-dom/client'
import { renderToString } from 'react-dom/server'
import * as sdk from '../api/generated/sdk.gen'
import type { AudioSettingsOut, ChatModelSettingsOut, MailSummaryOut, UiSettingsOut } from '../api/generated/types.gen'
import { chatModelSettingsQuery, conversationsQuery, summaryQuery, uiSettingsQuery } from '../api/queries'
import { de } from '../i18n/de'
import { I18nProvider } from '../i18n/I18n'
import { audioSettingsQuery } from './audioSettingsApi'
import { Route as AudioRoute } from '../routes/_app/settings/audio/index'
import { Route as ControlsRoute } from '../routes/_app/settings/controls/index'
import { Route as LanguageRoute } from '../routes/_app/settings/language/index'
import { Route as ModelsRoute } from '../routes/_app/settings/models/index'

const settings: UiSettingsOut = {
  locale: 'browser', speech_pace: 'normal', swipe_left: 'archive', swipe_right: 'toggle_read', revision: 1, updated_at: '2026-01-01T00:00:00Z',
}
const summary: MailSummaryOut = { accounts: [], unread_total: 0, newsletter_senders: 0, last_sync_at: null, mail_scope_version: 1 }
const modelSettings: ChatModelSettingsOut = {
  app_default_model: 'mistral-medium-latest', default_model: null, effective_default_model: 'mistral-medium-latest', status: 'app_default', version: 1,
}

let mounted: { root: Root; container: HTMLElement } | undefined

beforeEach(() => {
  spyOn(sdk, 'chatModelsList').mockResolvedValue({ data: [] } as never)
  spyOn(sdk, 'chatModelSettingsGet').mockResolvedValue({ data: modelSettings } as never)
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

const component = (route: { options: { component?: unknown } }) => route.options.component as ComponentType
const views: [string, ComponentType][] = [
  ['/settings/controls', component(ControlsRoute)],
  ['/settings/language', component(LanguageRoute)],
  ['/settings/models', component(ModelsRoute)],
]

test.each(views)('%s hydrates the loading state the server rendered, then shows the cached settings', async (_: string, View: ComponentType) => {
  const tree = (client: QueryClient) => <QueryClientProvider client={client}>
    <I18nProvider locale="de"><View /></I18nProvider>
  </QueryClientProvider>
  const html = renderToString(tree(new QueryClient()))
  expect(html).toContain(de.settingsUi.loading)

  const container = document.createElement('div')
  container.innerHTML = html
  document.body.append(container)
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } })
  // Everything the shell may have cached before this lazy view hydrates.
  client.setQueryData(uiSettingsQuery().queryKey, settings)
  client.setQueryData(summaryQuery().queryKey, summary)
  client.setQueryData(conversationsQuery().queryKey, [])
  const mismatches: unknown[] = []
  await act(async () => {
    mounted = { container, root: hydrateRoot(container, tree(client), { onRecoverableError: error => { mismatches.push(error) } }) }
  })

  expect(mismatches).toEqual([])
  // The chat model settings are not a shell query: they load only after hydration.
  await waitFor(() => expect(container.textContent).not.toContain(de.settingsUi.loading))
  expect(container.querySelector('.le-swipe-fields, .le-swipe button')).not.toBeNull()
  if (View === component(ModelsRoute)) expect(client.getQueryData(chatModelSettingsQuery().queryKey)).toEqual(modelSettings)
})

const audio: AudioSettingsOut = {
  revision: 2, changed_at: '2026-01-01T00:00:00Z', owner_bound: true, voice_mode_supported: true,
  voice_mode: { enabled: true, ready: true }, dictation: { enabled: false, ready: false }, read_aloud: { enabled: false, ready: false },
  stt: { status: 'not_run', model: 'voxtral-mini-transcribe-3' }, tts: { status: 'not_run', model: 'voxtral-mini-tts-3-0' },
  live: null,
  upload_limit: { status: 'not_run', max_upload_bytes: 10_485_760, checked_at: null },
}

test('/settings/audio hydrates the loading state the server rendered even when its state is already cached (#228)', async () => {
  const View = component(AudioRoute)
  spyOn(sdk, 'audioSettingsGet').mockResolvedValue({ data: audio, response: new Response(null, { status: 200 }) } as never)
  const tree = (client: QueryClient) => <QueryClientProvider client={client}>
    <I18nProvider locale="de"><View /></I18nProvider>
  </QueryClientProvider>
  const html = renderToString(tree(new QueryClient()))
  expect(html).toContain(de.audioSettings.loading)

  const container = document.createElement('div')
  container.innerHTML = html
  document.body.append(container)
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } })
  // A visit to another settings page could have cached the shell queries and this state already.
  client.setQueryData(uiSettingsQuery().queryKey, settings)
  client.setQueryData(summaryQuery().queryKey, summary)
  client.setQueryData(conversationsQuery().queryKey, [])
  client.setQueryData(audioSettingsQuery().queryKey, audio)
  const mismatches: unknown[] = []
  await act(async () => {
    mounted = { container, root: hydrateRoot(container, tree(client), { onRecoverableError: error => { mismatches.push(error) } }) }
  })

  expect(mismatches).toEqual([])
  await waitFor(() => expect(container.textContent).not.toContain(de.audioSettings.loading))
  expect(container.querySelector('[role="switch"][aria-checked="true"]')).not.toBeNull()
  expect(container.querySelectorAll('[role="switch"]')).toHaveLength(3)
})
