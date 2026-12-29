// i18n-exempt: Route path and HTTP headers.
import { createFileRoute } from '@tanstack/react-router'
import { McpConsent } from '../settings/McpConsent'

export const Route = createFileRoute('/mcp-consent')({
  component: McpConsent,
  staticData: { landing: false, readOnlyStartup: true },
  headers: () => ({ 'Content-Security-Policy': "frame-ancestors 'none'", 'Referrer-Policy': 'same-origin', 'Cache-Control': 'no-store' }),
})
