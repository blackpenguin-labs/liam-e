import { useQuery } from '@tanstack/react-query'
import type { InsightOut } from '../api/generated/types.gen'
import { insightQuery } from '../api/queries'
import { errorCode } from '../api/unwrap'
import { useChatSession } from '../chat/session'
import { Chip, Icon, Tag } from '../ds'
import { useI18n } from '../i18n/I18n'
import { formatDeadline } from '../i18n/format'
import { useBreakpoint } from '../shell/useBreakpoint'

export type InsightFollowup = InsightOut['followups'][number]
// Follow-ups are fixed keys (#341): a chip shows only where the mail view can carry out its key.
export type FollowupHandlers = Partial<Record<InsightFollowup, () => void>>

export function InsightBox({ id, followups }: { id: string; followups: FollowupHandlers }) {
  const { texts, locale, browserLocale, localeReady } = useI18n()
  const insight = useQuery({ ...insightQuery(id, browserLocale), enabled: localeReady, retry: false })
  const { state } = useChatSession()
  const breakpoint = useBreakpoint()
  const busy = state.phase === 'working' || state.phase === 'streaming'
  const data = insight.data
  const offered = (data?.followups ?? []).filter(key => followups[key]).slice(0, 2)
  if (!insight.isPending && !insight.isError && data && !data.points.length && !data.deadline && !offered.length) return null
  return <section aria-label={texts.mail.insightLabel} aria-busy={insight.isPending || undefined} className="le-insight">
    <div className="le-ai-meta"><span className="le-ai-mark"><Icon name="sparkle" size="sm" /></span>{texts.mail.summary}{breakpoint !== 'mobile' && <small>{texts.assistant.name}</small>}<span className="le-grow" />{data?.deadline && !insight.isError && <Tag tone="warm" icon="clock">{texts.controls.deadline(formatDeadline(data.deadline, undefined, locale))}</Tag>}</div>
    {insight.isPending && <><span className="le-sr" role="status">{texts.mail.insightLoading}</span><div className="le-insight-placeholder" aria-hidden="true"><span className="le-insight-placeholder-line" /><span className="le-insight-placeholder-line" /><span className="le-insight-placeholder-line" /></div></>}
    {insight.isError && <div className="le-hint">{errorCode(insight.error) === 'insight_model_access' ? texts.errors.insight_model_access : errorCode(insight.error) === 'insight_model_server_access' ? texts.errors.insight_model_server_access : texts.mail.insightError}</div>}
    {!insight.isError && data && <>{data.points.length > 0 && <ul className="le-insight-points">{data.points.slice(0, 3).map((point, index) => <li key={index}>{point}</li>)}</ul>}{offered.length > 0 && <div className="le-suggestions">{offered.map(key => <Chip key={key} disabled={busy} onClick={() => followups[key]?.()}>{texts.mail.followups[key]}</Chip>)}</div>}</>}
  </section>
}
