// i18n-exempt: API query keys and CSS classes.
import { useMutation, useQuery } from '@tanstack/react-query'
import { mcpClientRevoke, mcpClientsList } from '../api/generated/sdk.gen'
import { unwrap } from '../api/unwrap'
import { Button, Notice } from '../ds'
import { useI18n } from '../i18n/I18n'
import { AGENT_ACCESS_POLL_MS } from './agentAccessApi'

export function McpClients() {
  const { texts } = useI18n()
  const t = texts.agentAccess
  const clients = useQuery({
    queryKey: ['mcp', 'clients'],
    queryFn: ({ signal }) => unwrap(mcpClientsList({ signal, throwOnError: true })),
    refetchInterval: AGENT_ACCESS_POLL_MS,
  })
  const revoke = useMutation({
    mutationFn: (id: string) => unwrap(mcpClientRevoke({ body: { client_id: id }, throwOnError: true })),
    onSuccess: async () => { await clients.refetch() },
  })
  return <section className="le-access" aria-label={t.clients}>
    <h2 className="heading">{t.clients}</h2>
    {clients.isError
      ? <Notice tone="danger" action={{ label: texts.settingsUi.reload, onClick: () => { void clients.refetch() } }}>{texts.settingsUi.error}</Notice>
      : clients.isPending ? <p role="status">{texts.settingsUi.loading}</p>
      : clients.data.length === 0 ? <p>{t.empty}</p>
      : clients.data.map(client => <div key={client.client_id} className="le-access-card le-access-actions items-center justify-between">
        <div className="le-mcp-identity">
          <strong><bdi>{client.name}</bdi></strong>
          <div dir="ltr">{client.redirect_host}</div>
          <small dir="ltr">{client.client_id}</small>
        </div>
        <Button variant="secondary" disabled={revoke.isPending} aria-label={`${t.revoke} · ${client.name} · ${client.redirect_host}`}
          onClick={() => revoke.mutate(client.client_id)}>{t.revoke}</Button>
      </div>)}
    {revoke.isError && <Notice tone="danger">{t.revokeFailed}</Notice>}
    {revoke.isSuccess && <Notice tone="success">{t.revoked}</Notice>}
  </section>
}
