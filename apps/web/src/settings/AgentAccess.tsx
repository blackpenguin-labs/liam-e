// i18n-exempt: API error codes, query keys and CSS classes.
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { useRef, useState } from 'react'
import { apiErrorMessage, errorCode } from '../api/unwrap'
import { Button, Notice, Switch, Tooltip } from '../ds'
import { formatListDate } from '../i18n/format'
import { useI18n } from '../i18n/I18n'
import {
  AGENT_ACCESS_POLL_MS,
  AgentAccessError,
  agentAccessQuery,
  disableAgentAccess,
  enableAgentAccess,
  type AgentAccessOut,
} from './agentAccessApi'
import { McpAccountSettings } from './McpAccountSettings'
import { PreferenceDialog } from './Preferences'
import './settings.css'

type Outcome = { tone: 'success' | 'danger'; text: string; reload?: boolean }

function formatStatus(state: AgentAccessOut, texts: ReturnType<typeof useI18n>['texts'], locale: ReturnType<typeof useI18n>['locale']): string {
  const t = texts.agentAccess
  if (!state.enabled) return t.statusOff
  if (state.changed_at) {
    const changed = new Date(state.changed_at)
    if (!Number.isNaN(changed.getTime())) {
      return t.statusOnSince(formatListDate(changed, new Date(), undefined, locale))
    }
  }
  return t.statusOn
}

/** The caller gate's and the turn-on's refusal while Mistral can't confirm the sign-in (#200). */
function identityUnconfirmed(cause: unknown): boolean {
  const body: unknown = cause instanceof AgentAccessError ? cause.cause : undefined
  return typeof body === 'object' && body !== null && (body as { detail?: unknown }).detail === 'caller_identity_unavailable'
}

function mapAccessError(cause: unknown, texts: ReturnType<typeof useI18n>['texts']): Outcome {
  const t = texts.agentAccess
  const status = cause instanceof AgentAccessError ? cause.status : undefined
  const code = errorCode(cause)
  if (code === 'agent_access_owner_unbound') return { tone: 'danger', text: t.errorUnbound }
  if (code === 'agent_access_conflict') return { tone: 'danger', text: t.errorConflict, reload: true }
  if (identityUnconfirmed(cause)) return { tone: 'danger', text: texts.errors.caller_identity_unavailable }
  if (code === 'agent_access_unavailable' || status === 503) return { tone: 'danger', text: t.errorUnavailable }
  if (status === 409) return { tone: 'danger', text: t.errorConflict, reload: true }
  if (status === 403 || status === 401 || code === 'agent_access_owner_required') {
    return { tone: 'danger', text: t.errorOwner }
  }
  return { tone: 'danger', text: apiErrorMessage(cause, texts, t.errorUnavailable) }
}

/** „Zugriff von außen“: the switch first, then the mail accounts an MCP client may read (#219). */
export function AccessSettings() {
  const query = useQuery(agentAccessQuery())
  // Self-hosted installations have no outside access, so the account list is as moot as the switch.
  // The panel waits for the profile: until it is known the installation may still turn out self-hosted.
  // A failed background poll keeps the last data, so test the data (not isSuccess) to keep the form mounted.
  return <><AgentAccess />{query.data && !query.data.selfhosted && <McpAccountSettings />}</>
}

/**
 * Owner-controlled switch for outside assistants. It applies at once without the shared settings
 * save bar and shows „an“ only once the API confirms: turning off needs no confirmation; turning on
 * asks first and sends the revision the dialog opened with.
 */
export function AgentAccess({ pollIntervalMs = AGENT_ACCESS_POLL_MS }: { pollIntervalMs?: number | false } = {}) {
  const { texts, locale } = useI18n()
  const t = texts.agentAccess
  const client = useQueryClient()
  const query = useQuery(agentAccessQuery(pollIntervalMs))
  const [busy, setBusy] = useState(false)
  const [confirmRevision, setConfirmRevision] = useState<number | null>(null)
  const [outcome, setOutcome] = useState<Outcome>()
  const lock = useRef(false)

  const updateCache = async (next: AgentAccessOut) => {
    const { queryKey } = agentAccessQuery()
    await client.cancelQueries({ queryKey, exact: true })
    client.setQueryData<AgentAccessOut>(queryKey, cached =>
      cached && cached.revision > next.revision ? cached : next,
    )
  }

  const disable = async () => {
    if (lock.current) return
    lock.current = true; setBusy(true); setOutcome(undefined)
    try {
      const next = await disableAgentAccess()
      await updateCache(next)
      setOutcome({ tone: 'success', text: t.turnedOff })
    } catch (cause) {
      setOutcome(mapAccessError(cause, texts))
    } finally {
      lock.current = false; setBusy(false)
    }
  }

  const outcomeNotice = outcome && <Notice tone={outcome.tone} action={outcome.reload ? { label: texts.settingsUi.reload, onClick: () => { setOutcome(undefined); void query.refetch() } } : undefined}>{outcome.text}</Notice>

  if (!query.data) {
    // Turning off needs neither the state nor a confirmed identity, so it stays offered when the
    // state can't be loaded, such as while Mistral can't confirm the sign-in (#200).
    return <section className="le-access" aria-label={t.title}>
      <p className="le-access-description">{t.description}</p>
      {query.isPending
        ? <><p role="status">{t.loading}</p><div className="le-access-placeholder" aria-hidden="true" /></>
        : <>
            <Notice tone="danger" action={{ label: texts.chat.retry, onClick: () => { void query.refetch() } }}>{identityUnconfirmed(query.error) ? texts.errors.caller_identity_unavailable : t.errorUnavailable}</Notice>
            <div className="le-access-actions">
              <Tooltip content={t.turnOffTip}><Button variant="secondary" disabled={busy} onClick={() => { void disable() }}>{t.turnOff}</Button></Tooltip>
            </div>
            {outcomeNotice}
          </>}
    </section>
  }

  const state = query.data
  if (state.selfhosted) {
    return <section className="le-access" aria-label={t.title}>
      <Notice tone="info" live={false}>{t.selfhosted}</Notice>
    </section>
  }
  const statusText = formatStatus(state, texts, locale)

  const enable = async () => {
    if (lock.current || confirmRevision === null) return
    lock.current = true; setBusy(true); setOutcome(undefined)
    try {
      const next = await enableAgentAccess(confirmRevision)
      await updateCache(next)
      setOutcome({ tone: 'success', text: t.turnedOn })
    } catch (cause) {
      setOutcome(mapAccessError(cause, texts))
    } finally {
      setConfirmRevision(null); lock.current = false; setBusy(false)
    }
  }

  const unbound = !state.enabled && !state.owner_bound
  // The page heading already names this area, so the section repeats it only as its accessible name.
  return <section className="le-access" aria-label={t.title}>
    <p className="le-access-description">{t.description}</p>
    <Switch className="le-access-card" checked={state.enabled} label={t.switchLabel} description={<span className="le-num">{statusText}</span>}
      hint={unbound ? t.errorUnbound : undefined} disabled={busy || unbound} busy={busy}
      onChange={next => { if (next) setConfirmRevision(state.revision); else void disable() }} />
    {state.enabled && !state.verifier_configured && <Notice tone="info" live={false}>{t.noConnection}</Notice>}
    {outcomeNotice}
    <p className="le-access-limits">{t.limits}</p>
    {confirmRevision !== null && <PreferenceDialog title={t.confirmTitle} close={() => { if (!busy) setConfirmRevision(null) }}>
      <p>{t.confirmBody}</p>
      <div className="le-dialog-actions">
        <Button variant="secondary" disabled={busy} onClick={() => setConfirmRevision(null)}>{t.confirmCancel}</Button>
        <Button variant="primary" disabled={busy} onClick={() => { void enable() }}>{t.turnOn}</Button>
      </div>
    </PreferenceDialog>}
  </section>
}
