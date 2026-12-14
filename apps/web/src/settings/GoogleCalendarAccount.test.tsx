import { afterEach, expect, mock, spyOn, test } from 'bun:test'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import * as sdk from '../api/generated/sdk.gen'
import { de } from '../i18n/de'
import { GoogleCalendarAccount } from './GoogleCalendarAccount'

afterEach(() => { cleanup(); mock.restore() })

const options = (google_calendar_oauth: boolean) => spyOn(sdk, 'mailAccountOptions').mockResolvedValue({ data: {
  gmail_connector: false, outlook_connector: false, google_oauth: true, microsoft_oauth: false, imap_presets: [],
  studio_connectors: !google_calendar_oauth, google_calendar_oauth } } as never)
const account = (fields: Partial<{ connected: boolean; needs_reconnect: boolean; revision: number }> = {}) =>
  ({ active: true, configured: true, connected: false, needs_reconnect: false, revision: 4, ...fields })
const view = (outcome?: 'connected' | 'wrong_account' | 'failed') =>
  render(<QueryClientProvider client={new QueryClient()}><GoogleCalendarAccount outcome={outcome} /></QueryClientProvider>)

test('stays hidden without the own Google sign-in', async () => {
  const opts = options(false)
  const get = spyOn(sdk, 'calendarGoogleAccountGet')
  view()
  await waitFor(() => expect(opts).toHaveBeenCalled())
  expect(screen.queryByRole('heading', { name: de.googleCalendarAccount.title })).toBeNull()
  expect(get).not.toHaveBeenCalled()
})

test('signs in through Google with the current revision', async () => {
  options(true)
  spyOn(sdk, 'calendarGoogleAccountGet').mockResolvedValue({ data: account() } as never)
  const authorize = spyOn(sdk, 'calendarGoogleAccountAuthorize').mockResolvedValue({ data: { url: 'https://accounts.example.test/consent' } } as never)
  const assign = spyOn(window.location, 'assign').mockImplementation(() => {})
  view()
  fireEvent.click(await screen.findByRole('button', { name: de.googleCalendarAccount.connect }))
  await waitFor(() => expect(assign).toHaveBeenCalledWith('https://accounts.example.test/consent'))
  expect(authorize.mock.calls[0]?.[0]).toMatchObject({ body: { revision: 4 } })
})

test('a revoked sign-in asks to sign in again and can be removed', async () => {
  options(true)
  spyOn(sdk, 'calendarGoogleAccountGet').mockResolvedValueOnce({ data: account({ connected: true, needs_reconnect: true }) } as never)
    .mockResolvedValue({ data: account({ revision: 5 }) } as never)
  const disconnect = spyOn(sdk, 'calendarGoogleAccountDisconnect').mockResolvedValue({ data: account({ revision: 5 }) } as never)
  view()
  expect(await screen.findByText(de.googleCalendarAccount.reconnect)).toBeTruthy()
  expect(screen.getByRole('button', { name: de.googleCalendarAccount.reconnectAction })).toBeTruthy()
  fireEvent.click(screen.getByRole('button', { name: de.googleCalendarAccount.disconnect }))
  expect(await screen.findByRole('button', { name: de.googleCalendarAccount.connect })).toBeTruthy()
  expect(disconnect.mock.calls[0]?.[0]).toMatchObject({ body: { revision: 4 } })
})

test.each([['wrong_account', de.googleCalendarAccount.wrongAccount], ['failed', de.googleCalendarAccount.connectFailed]] as const)(
  'callback outcome %s is explained', async (outcome, text) => {
    options(true)
    spyOn(sdk, 'calendarGoogleAccountGet').mockResolvedValue({ data: account() } as never)
    view(outcome)
    expect(await screen.findByText(text)).toBeTruthy()
  })

test('a successful sign-in is confirmed', async () => {
  options(true)
  spyOn(sdk, 'calendarGoogleAccountGet').mockResolvedValue({ data: account({ connected: true }) } as never)
  view('connected')
  expect(await screen.findByText(de.googleCalendarAccount.connected)).toBeTruthy()
  expect(screen.getByText(de.googleCalendarAccount.signedIn)).toBeTruthy()
})
