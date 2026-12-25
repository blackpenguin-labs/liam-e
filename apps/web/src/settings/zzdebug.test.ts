// i18n-exempt: synthetic API fixtures.
import { afterEach, expect, test } from 'bun:test'
import { client as api } from '../api/generated/client.gen'
import { routinePause } from '../api/generated/sdk.gen'

const original = globalThis.fetch, config = api.getConfig()
afterEach(() => { globalThis.fetch = original; api.setConfig(config) })

test('pausing a routine posts to the routine path', async () => {
  const seen: string[] = []
  api.setConfig({ baseUrl: 'https://api.example.test' })
  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const req = input instanceof Request ? input : new Request(input, init)
    seen.push(`${req.method} ${new URL(req.url).pathname}`)
    return Response.json({ id: 'r1' })
  }) as typeof fetch
  const result = await routinePause({ path: { routine_id: 'r1' } })
  expect(seen).toEqual(['POST /api/v1/routines/r1/pause'])
  expect(result.response?.status).toBe(200)
})
