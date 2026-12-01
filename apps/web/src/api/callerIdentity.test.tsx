import { afterEach, beforeEach, describe, expect, test } from 'bun:test'
import { environmentManager, QueryClient, QueryClientProvider, useQuery, type Query } from '@tanstack/react-query'
import { act, cleanup, render, screen } from '@testing-library/react'
import { ChatStreamError, streamChatTurn } from '../chat/transport'
import { de } from '../i18n/de'
import { en } from '../i18n/en'
import { I18nProvider } from '../i18n/I18n'
import { IdentityPauseNotice } from '../shell/IdentityPauseNotice'
import {
  CALLER_PASS_HEADER,
  callerPass,
  identityPauseRemaining,
  installCallerIdentity,
  isIdentityRefusal,
  noteIdentityRefusal,
  resetCallerIdentityForTest,
  retryUnlessIdentityRefused,
} from './callerIdentity'
import { createClient } from './generated/client'
import type { MailSummaryOut } from './generated/types.gen'
import { createQueryClient } from './queryClient'
import { summaryQuery, SUMMARY_IDLE_POLL_MS } from './queries'
import { ApiError, unwrap } from './unwrap'

const originalFetch = globalThis.fetch
const REFUSAL = { detail: 'caller_identity_unavailable' }
const refused = (retryAfter?: string) =>
  Response.json(REFUSAL, { status: 503, headers: retryAfter ? { 'Retry-After': retryAfter } : {} })

/** A fetch stand-in that records each request and answers with `answer`. */
function recordFetch(answer: (request: Request) => Response) {
  const seen: Request[] = []
  const fetch = Object.assign(async (input: RequestInfo | URL, init?: RequestInit) => {
    // The chat stream asks for a path on the page's own origin; give it one to resolve against.
    const request = input instanceof Request ? input : new Request(new URL(String(input), 'https://app.example.test'), init)
    seen.push(request)
    return answer(request)
  }, { preconnect: () => { /* no connection to warm */ } })
  return { seen, fetch: fetch as typeof globalThis.fetch }
}

function apiClient(answer: (request: Request) => Response) {
  const recorded = recordFetch(answer)
  const client = createClient({ baseUrl: 'https://api.example.test', fetch: recorded.fetch })
  installCallerIdentity(client)
  return { client, seen: recorded.seen }
}

beforeEach(() => resetCallerIdentityForTest())
afterEach(() => {
  cleanup()
  globalThis.fetch = originalFetch
  resetCallerIdentityForTest()
})

describe('the caller pass (#229)', () => {
  test('is 32 random bytes in base64url, kept for the tab and new for each tab', () => {
    const first = callerPass()!
    expect(first).toMatch(/^[A-Za-z0-9_-]{43}$/u)
    expect(callerPass()).toBe(first)
    resetCallerIdentityForTest()
    expect(callerPass()).not.toBe(first)
  })

  test('goes with every request of the generated client, once', async () => {
    const { client, seen } = apiClient(() => Response.json([]))
    installCallerIdentity(client)
    await client.get({ url: '/api/v1/prompts' })
    await client.post({ url: '/api/v1/prompts', body: {} })
    expect(seen.map(request => request.headers.get(CALLER_PASS_HEADER))).toEqual([callerPass()!, callerPass()!])
  })

  test('goes with the chat stream, and its identity refusal starts the pause', async () => {
    const recorded = recordFetch(() => refused('20'))
    globalThis.fetch = recorded.fetch
    let error: unknown
    try { await Array.fromAsync(streamChatTurn({ text: 'Hallo' }, new AbortController().signal)) } catch (caught) { error = caught }
    expect(error instanceof ChatStreamError).toBe(true)
    expect(recorded.seen[0]?.headers.get(CALLER_PASS_HEADER)).toBe(callerPass()!)
    expect(identityPauseRemaining()).toBeGreaterThan(19_000)
  })
})

describe('the identity pause', () => {
  test('starts on the refusal and lasts its Retry-After', async () => {
    const { client } = apiClient(() => refused('30'))
    const result = await client.get({ url: '/api/v1/mail/summary' })
    expect(result.error).toEqual(REFUSAL)
    expect(identityPauseRemaining()).toBeGreaterThan(29_000)
    expect(identityPauseRemaining()).toBeLessThanOrEqual(30_000)
  })

  test('takes an HTTP date, defaults to 5 seconds and never exceeds 2 minutes', () => {
    const now = 1_000_000
    noteIdentityRefusal(null, now)
    expect(identityPauseRemaining(now)).toBe(5_000)
    noteIdentityRefusal(new Date(now + 45_000).toUTCString(), now)
    expect(identityPauseRemaining(now)).toBe(45_000)
    noteIdentityRefusal('86400', now)
    expect(identityPauseRemaining(now)).toBe(120_000)
  })

  test('a shorter refusal never shortens a running pause', () => {
    noteIdentityRefusal('60', 0)
    noteIdentityRefusal('5', 0)
    expect(identityPauseRemaining(0)).toBe(60_000)
  })

  test('other refusals start no pause', async () => {
    const answers = [
      Response.json({ detail: 'agent_access_unavailable' }, { status: 503, headers: { 'Retry-After': '30' } }),
      new Response('<html>gateway</html>', { status: 503 }),
      Response.json(REFUSAL, { status: 500 }),
    ]
    const { client } = apiClient(() => answers.shift()!)
    for (let i = 0; i < 3; i++) await client.get({ url: '/api/v1/mail/summary' })
    expect(identityPauseRemaining()).toBe(0)
  })
})

describe('retries', () => {
  test('an identity refusal is never retried; other failures still are', () => {
    const retry = retryUnlessIdentityRefused()
    expect(retry(0, REFUSAL as unknown as Error)).toBe(false)
    expect(retry(0, new ApiError(REFUSAL))).toBe(false)
    expect(retry(0, new ApiError({ detail: 'request_failed' }))).toBe(true)
    expect(retry(2, new ApiError({ detail: 'request_failed' }))).toBe(true)
    expect(retry(3, new ApiError({ detail: 'request_failed' }))).toBe(false)
    expect(isIdentityRefusal(new Error('plain'))).toBe(false)
  })

  test('the app\'s queries do not retry a 503 caller_identity_unavailable', async () => {
    const queryClient = createQueryClient()
    const { client, seen } = apiClient(() => refused('5'))
    await expect(queryClient.fetchQuery({
      queryKey: ['probe'],
      queryFn: () => unwrap(client.get({ url: '/api/v1/mail/summary', throwOnError: true })),
      retryDelay: 1,
    })).rejects.toBeInstanceOf(ApiError)
    expect(seen).toHaveLength(1)
  })

  test('server rendering never retries a read, as TanStack Query\'s own default', async () => {
    environmentManager.setIsServer(() => true)
    try {
      const queryClient = createQueryClient()
      const { client, seen } = apiClient(() => Response.json({ detail: 'request_failed' }, { status: 500 }))
      await expect(queryClient.fetchQuery({
        queryKey: ['probe-server'],
        queryFn: () => unwrap(client.get({ url: '/api/v1/mail/summary', throwOnError: true })),
        retryDelay: 1,
      })).rejects.toBeDefined()
      expect(seen).toHaveLength(1)
    } finally {
      environmentManager.setIsServer(() => false)
    }
  })

  test('the app\'s queries still retry other failures', async () => {
    const queryClient = createQueryClient()
    const { client, seen } = apiClient(() => Response.json({ detail: 'request_failed' }, { status: 500 }))
    await expect(queryClient.fetchQuery({
      queryKey: ['probe-other'],
      queryFn: () => unwrap(client.get({ url: '/api/v1/mail/summary', throwOnError: true })),
      retryDelay: 1,
    })).rejects.toBeDefined()
    expect(seen).toHaveLength(4)
  })
})

describe('polling', () => {
  const interval = summaryQuery().refetchInterval as unknown as (query: Query<MailSummaryOut>) => number | false
  const idle = { state: { data: { accounts: [{ id: '1', state: 'ok' }], unread_total: 0, last_sync_at: null } } } as unknown as Query<MailSummaryOut>

  test('the summary waits for the end of the pause, then polls as before', () => {
    noteIdentityRefusal('30')
    const wait = interval(idle) as number
    expect(wait).toBeGreaterThan(29_000)
    expect(wait).toBeLessThanOrEqual(30_000)
    resetCallerIdentityForTest()
    expect(interval(idle)).toBe(SUMMARY_IDLE_POLL_MS)
  })

  test('the summary never polls a hidden tab', () => {
    // TanStack Query pauses an interval while the window is unfocused unless this is set.
    expect(summaryQuery().refetchIntervalInBackground).not.toBe(true)
  })
})

describe('the notice', () => {
  function Probe({ answers }: { answers: Array<() => Promise<string>> }) {
    const query = useQuery({ queryKey: ['notice-probe'], retry: false, queryFn: () => answers.shift()!() })
    return <span>{query.data ?? (query.isError ? 'failed' : 'loading')}</span>
  }

  function show(locale: 'de' | 'en', answers: Array<() => Promise<string>> = []) {
    const client = new QueryClient()
    render(<I18nProvider locale={locale}><QueryClientProvider client={client}><IdentityPauseNotice /><Probe answers={answers} /></QueryClientProvider></I18nProvider>)
  }

  test('says calmly in German that liam-e tries again, then reloads what failed', async () => {
    show('de', [() => Promise.reject(new ApiError(REFUSAL)), () => Promise.resolve('loaded')])
    expect(await screen.findByText('failed')).toBeTruthy()
    expect(screen.queryByRole('status')).toBeNull()
    act(() => noteIdentityRefusal('1'))
    expect((await screen.findByRole('status')).textContent).toBe(de.shell.identityPaused)
    expect(await screen.findByText('loaded', undefined, { timeout: 2_000 })).toBeTruthy()
    expect(screen.queryByText(de.shell.identityPaused)).toBeNull()
  })

  test('says the same in English', async () => {
    show('en')
    act(() => noteIdentityRefusal('30'))
    expect((await screen.findByRole('status')).textContent).toBe(en.shell.identityPaused)
  })
})
