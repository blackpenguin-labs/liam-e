// i18n-exempt: OAuth form protocol fields, route paths and CSS classes.
import { useQuery } from '@tanstack/react-query'
import { createFileRoute } from '@tanstack/react-router'
import { useEffect, useState } from 'react'
import { mcpConsentGet } from '../api/generated/sdk.gen'
import { unwrap } from '../api/unwrap'
import { Button, Notice } from '../ds'
import { HiddenField } from '../ds/HiddenField'
import { useI18n } from '../i18n/I18n'
import '../settings/settings.css'

export function McpConsent() {
  const { texts } = useI18n()
  const t = texts.agentAccess
  const [id, setId] = useState<string>()
  useEffect(() => { setId(window.location.hash.slice(1)) }, [])
  const { data, isError } = useQuery({
    queryKey: ['mcp', 'consent', id],
    queryFn: ({ signal }) => unwrap(mcpConsentGet({ query: { request_id: id! }, signal, throwOnError: true })),
    enabled: Boolean(id),
    retry: false,
    gcTime: 0,
  })
  return <main className="le-device-page wrap-anywhere">
    <h1>{t.consent}</h1>
    {isError || id === '' ? <Notice tone="danger">{t.invalid}</Notice>
      : !data || !id ? <p role="status">{t.loading}</p>
      : <>
        <dl className="le-access-card le-mcp-identity">
          <dt>{t.name}</dt><dd><strong><bdi>{data.name}</bdi></strong></dd>
          <dt>{t.destination}</dt><dd dir="ltr"><strong>{data.redirect_host}</strong></dd>
        </dl>
        <p>{t.warning}</p>
        <Notice tone="info" live={false}>{texts.mcpAccounts.privacyNotice}</Notice>
        <form className="le-access-actions" method="post" action="/api/oauth/authorize">
          <HiddenField name="request_id" value={id} />
          <Button type="submit" name="decision" value="deny" variant="secondary">{t.deny}</Button>
          <Button type="submit" name="decision" value="allow" variant="primary">{t.allow}</Button>
        </form>
      </>}
  </main>
}

export const Route = createFileRoute('/mcp-consent')({
  component: McpConsent,
  staticData: { landing: false, readOnlyStartup: true },
  headers: () => ({ 'Content-Security-Policy': "frame-ancestors 'none'", 'Referrer-Policy': 'same-origin', 'Cache-Control': 'no-store' }),
})
