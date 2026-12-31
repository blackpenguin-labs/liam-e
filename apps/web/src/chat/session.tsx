import { chatTurnRecover, chatTurnStop } from '../api/generated/sdk.gen'
import { unwrap } from '../api/unwrap'
import { googleTasksQuery } from '../tasks/googleTasksApi'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { useNavigate, useSearch } from '@tanstack/react-router'
import { createContext, useCallback, useContext, useEffect, useRef, useState, type ReactNode } from 'react'
import type { ChatMessageOut, ChatStreamRequest, ChatTaskSettingsOut, ConversationOut, ErrorEvent, MailRefOut, StartEvent, StatusEvent, CalendarRefOut } from '../api/generated/types.gen'
import { ChatStreamError, SKILL_REFUSALS, streamChatTurn, streamVoiceChatTurn, type ChatRefusal, type VoiceAudio } from './transport'
import { useI18n } from '../i18n/I18n'
import { createTypewriter } from './typewriter'
import { chatSettingsQuery, chatTaskSettingsQuery, conversationsQuery, historyQuery, skillsQuery, summaryQuery } from '../api/queries'
import { isTurnOnlySkill, type ActiveSkillSelection } from './skill-selection'

type ErrorCode = ErrorEvent['code'] | ChatRefusal
/** Whether sending the same turn again could succeed. Refused model access lasts until it is fixed in the Mistral account. */
export const retryHelps = (code: ErrorCode | undefined) => code !== 'turn_unknown' && code !== 'turn_running' && code !== 'continuation_limit' && code !== 'continuation_unavailable' && code !== 'context_too_large' && code !== 'model_access' && code !== 'model_server_access' && code !== 'google_tasks_owner_required'
type State = { phase: 'idle' | 'working' | 'streaming' | 'done' | 'stopped' | 'error'; status?: StatusEvent; text: string; mails: MailRefOut[]; calendars?: CalendarRefOut[]; proposal: ChatMessageOut | null; suggestions: string[]; errorCode?: ErrorCode; conversationId?: string; messageId?: string; userMessageId?: string; model?: string; request?: ChatStreamRequest }
export type TaskScope = { google?: boolean; source: 'none' | 'all' | 'unlinked' | 'account' | 'account_and_unlinked'; account_id?: string }
export type SkillPersistence = 'turn' | 'until_stopped'
export type SelectedSkillEntry = { skill: ActiveSkillSelection; persistence: SkillPersistence }
/** `onError` receives the code a failed turn ends with; a stopped turn reports none. */
type SendOptions = { preserveDraft?: boolean; voiceAudio?: VoiceAudio; onConversationCreated?: (id: string) => void; onError?: (code: ErrorCode) => void }
/**
 * `ownTurns`: the user message IDs of every turn this session started. `state` describes only the
 * latest turn and starts over with each send, so a retry right after a stopped or failed answer
 * would otherwise forget the turn before it, whose cards the history has yet to show.
 */
type Session = { composerTexts: Record<string, string>; setComposerText: (id: string, text: string | ((previous: string) => string)) => void; selectedSkills: Record<string, SelectedSkillEntry | null>; setSelectedSkill: (id: string, skill: ActiveSkillSelection | null, persistence?: SkillPersistence) => void; setSkillPersistence: (id: string, persistence: SkillPersistence) => void; audioDraftLocked: boolean; setAudioDraftLocked: (locked: boolean) => void; state: State; ownTurns: ReadonlySet<string>; send: (request: ChatStreamRequest, options?: SendOptions) => Promise<{ conversationId: string; messageId: string } | undefined>; stop: () => void; stopRunning: (id: string, userId: string) => void; stopFailed?: string; retry: () => Promise<void>; retryWithoutPreferences: () => Promise<void> }
const initial = (): State => ({ phase: 'idle', text: '', mails: [], proposal: null, suggestions: [] })
const Context = createContext<Session | null>(null)

type ActiveTurn = {
  controller: AbortController
  writer: ReturnType<typeof createTypewriter>
  conversationId?: string
  userId?: string
  voice: boolean
  submitted: boolean
  stopRequested: boolean
  recover?: () => void
  complete: boolean
}

// Only repeat the lookup. A request may still be in preflight or have finished
// before the browser received even the response headers.
async function recoverStart(requestId: string, stop: boolean, current: () => boolean) {
  const deadline = Date.now() + 15 * 60_000
  let misses = 0
  while (current() && Date.now() < deadline) {
    const first = await unwrap(chatTurnRecover({
      body: { request_id: requestId, stop }, signal: AbortSignal.timeout(5000), throwOnError: true,
    })).catch(() => 'unknown' as const)
    if (first === 'pending') misses = 0
    else if (first && typeof first !== 'string' && (first.event === 'start' || first.event === 'error')) return first
    else if (++misses >= 3) return
    await new Promise(resolve => setTimeout(resolve, 500))
  }
}

export type ComposerMail = Pick<MailRefOut, 'id' | 'account_id'>

export function composerDraftKey(conversationId?: string | null, messageId?: string | null) {
  return conversationId ?? (messageId ? 'mail:' + messageId : 'new')
}

// The account selection a conversation was saved with; undefined until its conversation is known.
function savedSelection(saved?: ConversationOut): string | null | undefined {
  if (!saved) return undefined
  try {
    const parsed = JSON.parse(saved.account_scope_json ?? '{}') as { selection?: unknown }
    if (typeof parsed.selection === 'string' || parsed.selection === null) return parsed.selection
    return null // Legacy conversations have no pinned selection.
  } catch { return undefined } // Malformed persisted scope keeps sending unavailable.
}

export function ChatSessionProvider({ children }: { children: ReactNode }) {
  const client = useQueryClient()
  const { browserLocale } = useI18n()
  const [state, setState] = useState<State>(initial)
  const [ownTurns, setOwnTurns] = useState<ReadonlySet<string>>(() => new Set())
  const [composerTexts, setComposerTexts] = useState<Record<string, string>>({})
  const setComposerText = (id: string, text: string | ((previous: string) => string)) =>
    setComposerTexts(previous => ({ ...previous, [id]: typeof text === 'function' ? text(previous[id] ?? '') : text }))
  const [selectedSkills, setSelectedSkills] = useState<Record<string, SelectedSkillEntry | null>>({})
  const setSelectedSkill = useCallback((id: string, skill: ActiveSkillSelection | null, persistence: SkillPersistence = 'turn') => {
    setSelectedSkills(previous => ({ ...previous, [id]: skill ? { skill, persistence: isTurnOnlySkill(skill) ? 'turn' : persistence } : null }))
  }, [])
  const setSkillPersistence = useCallback((id: string, persistence: SkillPersistence) => {
    setSelectedSkills(previous => {
      const current = previous[id]
      if (!current || current.persistence === persistence || isTurnOnlySkill(current.skill)) return previous
      return { ...previous, [id]: { ...current, persistence } }
    })
  }, [])
  const [audioDraftLocked, setAudioDraftLocked] = useState(false)
  const active = useRef<ActiveTurn | null>(null)
  const [stopFailed, setStopFailed] = useState<string>()
  const last = useRef<ChatStreamRequest | null>(null)
  const conversation = useRef<string | undefined>(undefined)
  const invalidate = useCallback((id?: string) => {
    void client.invalidateQueries({ queryKey: ['conversations'] })
    if (id) void client.invalidateQueries({ queryKey: ['history', id] })
  }, [client])
  const detach = useCallback((turn: ActiveTurn) => {
    if (active.current !== turn) return
    active.current = null
    turn.controller.abort()
    turn.writer.cancel()
    // Keep the accepted conversation for navigation even if start and disconnect arrived together.
    setState({ ...initial(), conversationId: turn.conversationId })
    // Keep polling even if the first status read fails while the browser is offline.
    client.setQueryData(conversationsQuery().queryKey, rows => rows?.map(row =>
      row.id === turn.conversationId && !row.running_user_message_id ? { ...row, running_user_message_id: turn.userId } : row))
    invalidate(turn.conversationId)
  }, [client, invalidate])
  const stopRunning = useCallback(async (id: string, userId: string) => {
    setStopFailed(undefined)
    try {
      const stopped = await unwrap(chatTurnStop({ path: { conversation_id: id }, body: { user_message_id: userId }, throwOnError: true }))
      const turn = active.current
      if (turn?.conversationId === id && turn.userId === userId) {
        if (!stopped) { detach(turn); return }
        active.current = null
        turn.controller.abort()
        turn.writer.flushNow()
        turn.writer.cancel()
        setState(s => ({ ...s, phase: 'stopped', status: undefined }))
      }
    } catch {
      setStopFailed(userId)
    } finally {
      invalidate(id)
    }
  }, [detach, invalidate])
  const stop = useCallback(() => {
    const turn = active.current
    if (!turn) return
    if (!turn.voice && turn.submitted) {
      // The server may have accepted the message even if start has not reached us yet.
      if (turn.complete) { turn.writer.flushNow(); return }
      if (turn.conversationId && turn.userId) void stopRunning(turn.conversationId, turn.userId)
      else {
        turn.stopRequested = true
        turn.recover?.()
      }
      return
    }
    active.current = null
    turn.controller.abort(); turn.writer.flushNow(); turn.writer.cancel()
    if (!turn.complete) setState(s => ({ ...s, phase: 'stopped', status: undefined, mails: [], proposal: null, suggestions: [] }))
    invalidate(turn.conversationId)
  }, [invalidate, stopRunning])
  useEffect(() => {
    // A suspended browser can retain a dead reader without receiving EOF.
    const resume = () => {
      const turn = active.current
      if (!document.hidden && turn?.submitted && !turn.voice && !turn.complete) {
        if (turn.userId) detach(turn)
        else turn.recover?.()
      }
    }
    document.addEventListener('visibilitychange', resume)
    return () => document.removeEventListener('visibilitychange', resume)
  }, [detach])
  useEffect(() => () => { const turn = active.current; active.current = null; turn?.controller.abort(); turn?.writer.cancel() }, [])
  const send = useCallback(async (request: ChatStreamRequest, options?: SendOptions) => {
    if (active.current) return
    const composerKey = composerDraftKey(request.conversation_id, request.context_message_id)
    const liveTasks = request.conversation_id && conversation.current === request.conversation_id ? last.current : undefined
    // A request that names no task access keeps its conversation's own; a new conversation then gets none.
    const tasks = liveTasks ? requestTaskScope(liveTasks) : savedTaskScope(request.conversation_id ? client.getQueryData(historyQuery(request.conversation_id).queryKey) : undefined)
    request = { ...request, locale: browserLocale, google_tasks_enabled: request.google_tasks_enabled ?? (!!request.conversation_id && !!tasks.google), task_source: request.task_source ?? tasks.source, task_source_account_id: request.task_source !== undefined ? request.task_source_account_id : tasks.account_id, calendar_timezone: Intl.DateTimeFormat().resolvedOptions().timeZone }
    last.current = request
    conversation.current = request.conversation_id ?? undefined
    setState({ ...initial(), phase: 'working', request, conversationId: request.conversation_id ?? undefined })
    const controller = new AbortController()
    const writer = createTypewriter({ reducedMotion: typeof window !== 'undefined' && typeof window.matchMedia === 'function' && window.matchMedia('(prefers-reduced-motion: reduce)').matches, onText: text => setState(s => ({ ...s, text, phase: 'streaming', status: undefined })) })
    const turn: ActiveTurn = { controller, writer, conversationId: conversation.current, voice: !!options?.voiceAudio, submitted: false, stopRequested: false, complete: false }
    active.current = turn
    const accept = (event: StartEvent) => {
      if (!options?.preserveDraft) setComposerTexts(previous => {
        return previous[composerKey] === request.text ? { ...previous, [composerKey]: '' } : previous
      })
      if (request.skill_id && !request.continue_proposal_id) {
        setSelectedSkills(previous => {
          const current = previous[composerKey]
          if (!current || current.skill.id !== request.skill_id) return previous
          // Consumed, not ended: the key goes away, so null keeps meaning the owner cleared it.
          const next: Record<string, SelectedSkillEntry | null> = { ...previous }
          delete next[composerKey]
          if (current.persistence === 'until_stopped') next[event.conversation_id] = current
          return next
        })
      }
      turn.conversationId = conversation.current = event.conversation_id
      turn.userId = event.user_message_id
      options?.onConversationCreated?.(event.conversation_id)
      setState(s => ({ ...s, conversationId: event.conversation_id, userMessageId: event.user_message_id, model: event.model }))
      setOwnTurns(previous => new Set(previous).add(event.user_message_id))
    }
    let calendars: CalendarRefOut[] = []
    let mails: MailRefOut[] = [], proposal: ChatMessageOut | null = null, suggestions: string[] = []
    try {
      // Direct replies and quick actions use the same grant as the composer.
      let version: number | null | undefined
      try {
        const summary = client.getQueryData(summaryQuery(true).queryKey)
        const grant = summary?.mail_scope_version == null ? await client.fetchQuery(chatSettingsQuery()) : undefined
        version = grant?.version ?? summary?.mail_scope_version
        if (request.account_id && !(grant ? grant.account_ids.includes(request.account_id) : summary?.accounts.some(account => account.id === request.account_id))) {
          throw new ChatStreamError('chat_account_not_granted')
        }
      } catch (error) {
        if (error instanceof ChatStreamError) throw error
        throw new ChatStreamError('settings_unavailable')
      }
      if (active.current !== turn) return
      if (version == null) throw new ChatStreamError('settings_unavailable')
      request = { ...request, expected_mail_scope_version: version }
      if (!turn.voice) {
        const requestId = crypto.randomUUID()
        request = { ...request, request_id: requestId }
        // Keep listening while looking up a missing start. Either path can win.
        let recovering: boolean | undefined
        turn.recover = async () => {
          const stop = turn.stopRequested
          if (recovering === stop) return
          // Stop takes precedence over an outstanding status check.
          recovering = stop
          const current = () => active.current === turn && !turn.userId && recovering === stop
          const first = await recoverStart(requestId, stop, current)
          if (!current()) return
          if (first?.event === 'start') {
            accept(first)
            detach(turn)
            return
          }
          const code = first?.code ?? 'turn_unknown'
          active.current = null
          controller.abort()
          writer.cancel()
          setState(s => ({ ...s, phase: 'error', status: undefined, errorCode: code }))
          options?.onError?.(code)
          invalidate(turn.conversationId)
        }
      }
      turn.submitted = true
      for await (const event of options?.voiceAudio ? streamVoiceChatTurn(request, controller.signal, options.voiceAudio) : streamChatTurn(request, controller.signal)) {
        if (active.current !== turn) return
        switch (event.event) {
          case 'start':
            accept(event)
            if (turn.stopRequested) void stopRunning(event.conversation_id, event.user_message_id)
            void client.invalidateQueries({ queryKey: ['conversations'] }); break
          case 'status': setState(s => ({ ...s, status: event })); break
          case 'delta': writer.push(event.text); break
          case 'mails': mails = event.mails; break
          case 'calendars': calendars = event.calendars; break
          case 'proposal': proposal = event.message; break
          case 'suggestions': suggestions = event.items; break
          case 'voice_text_done':
            writer.flushNow()
            turn.complete = true
            setState(s => ({ ...s, phase: 'done', status: undefined, mails, calendars, proposal, suggestions, conversationId: event.conversation_id, messageId: event.message_id }))
            invalidate(event.conversation_id)
            break
          case 'done':
            turn.complete = true
            // Voice playback waits for the saved reply, not for the text animation.
            if (request.voice_response) writer.flushNow()
            await writer.finish()
            if (active.current !== turn) return
            active.current = null
            setState(s => ({ ...s, phase: event.stopped ? 'stopped' : 'done', status: undefined, mails: event.stopped ? [] : mails, calendars: event.stopped ? [] : calendars, proposal: event.stopped ? null : proposal, suggestions: event.stopped ? [] : suggestions, conversationId: event.conversation_id, messageId: event.message_id }))
            invalidate(event.conversation_id)
            return event.stopped ? undefined : { conversationId: event.conversation_id, messageId: event.message_id }
          case 'error':
            writer.flushNow(); writer.cancel(); active.current = null
            if (event.code === 'context_revoked' && request.skill_id) {
              const key = turn.conversationId ?? composerKey
              setSelectedSkills(previous => {
                const skill = previous[key]?.skill
                if (skill?.id !== request.skill_id || (request.skill_revision_id != null && skill?.revision_id !== request.skill_revision_id)) return previous
                return { ...previous, [key]: null }
              })
              void client.invalidateQueries({ queryKey: skillsQuery().queryKey })
            }
            setState(s => ({ ...s, phase: 'error', status: undefined, errorCode: event.code }))
            options?.onError?.(event.code)
            invalidate(turn.conversationId); return
        }
      }
    } catch (error) {
      if (active.current !== turn) return
      if (turn.recover && (!(error instanceof ChatStreamError) || error.code === 'aborted')) {
        if (turn.userId) detach(turn)
        else turn.recover()
        return
      }
      writer.flushNow(); writer.cancel(); active.current = null
      if (error instanceof ChatStreamError && ['chat_settings_changed', 'chat_account_not_granted'].includes(error.code)) {
        void client.resetQueries({ queryKey: summaryQuery(true).queryKey, exact: true })
        void client.resetQueries({ queryKey: chatSettingsQuery().queryKey, exact: true })
      }
      if (error instanceof ChatStreamError && SKILL_REFUSALS.has(error.code)) {
        setSelectedSkills(previous => ({ ...previous, [composerKey]: null }))
        void client.invalidateQueries({ queryKey: skillsQuery().queryKey })
      }
      const code = error instanceof ChatStreamError ? error.code : 'aborted'
      setState(s => ({ ...s, phase: 'error', status: undefined, errorCode: code }))
      options?.onError?.(code)
      invalidate(turn.conversationId)
    }
  }, [client, invalidate, browserLocale, detach, stopRunning])
  const retry = useCallback(async () => { if (last.current) await send({ ...last.current, ...(conversation.current ? { conversation_id: conversation.current } : {}) }) }, [send])
  const retryWithoutPreferences = useCallback(async () => { if (last.current) await send({ ...last.current, without_preferences: true, ...(conversation.current ? { conversation_id: conversation.current } : {}) }) }, [send])
  return <Context.Provider value={{ state, ownTurns, composerTexts, setComposerText, selectedSkills, setSelectedSkill, setSkillPersistence, audioDraftLocked, setAudioDraftLocked, send, stop, stopRunning, stopFailed, retry, retryWithoutPreferences }}>{children}</Context.Provider>
}
// A mail entry point narrows the central grant. Existing conversations retain that focus.
export function useConversationScope(id?: string, mail?: ComposerMail, { watchTurn = false } = {}) {
  const session = useChatSession()
  const conversations = useQuery({
    ...conversationsQuery(), enabled: !!id,
    refetchOnMount: watchTurn ? 'always' : true,
    refetchInterval: query => watchTurn && query.state.data?.some(item => item.id === id && item.running_user_message_id) ? 2000 : false,
  })
  const focus = useSearch({ strict: false }).chatAccount
  const saved = conversations.data?.find(item => item.id === id)
  const live = id && session.state.conversationId === id ? session.state.request : undefined
  const scope = id ? (live ? live.account_id ?? null : savedSelection(saved)) : mail?.account_id ?? (typeof focus === 'string' ? focus : null)
  return { saved, scope: scope ?? null, ready: scope !== undefined }
}

// Start with the current central grant and carry the unsent draft.
export function useRestartConversation(id?: string) {
  const session = useChatSession()
  const client = useQueryClient()
  const navigate = useNavigate()
  return () => {
    let focus: string | undefined
    if (id) {
      const live = session.state.conversationId === id ? session.state.request : undefined
      const allowed = client.getQueryData(summaryQuery(true).queryKey)?.accounts
      const previous = live?.account_id ?? savedSelection(client.getQueryData(conversationsQuery().queryKey)?.find(item => item.id === id))
      focus = previous && allowed?.some(account => account.id === previous) ? previous : undefined
      session.setSelectedSkill(id, null)
      session.setSelectedSkill('new', null)
      const text = session.composerTexts[id]
      if (text) session.setComposerText('new', text)
    } else {
      session.setSelectedSkill('new', null)
    }
    void navigate({ to: '/', search: { chatAccount: focus } })
  }
}

function requestTaskScope(request: ChatStreamRequest): TaskScope {
  return { source: request.task_source ?? 'none', account_id: request.task_source_account_id ?? undefined, google: request.google_tasks_enabled }
}

function savedTaskScope(messages?: ChatMessageOut[]): TaskScope {
  try {
    const context = messages?.findLast(message => message.context)?.context
    const google = Array.isArray(JSON.parse(context?.google_tasks_scope_json ?? '{}')?.list_ids)
    const raw = JSON.parse(context?.task_scope_json ?? '{"source":"none"}') as TaskScope
    if (['none', 'all', 'unlinked'].includes(raw.source)) return { source: raw.source, google }
    if (['account', 'account_and_unlinked'].includes(raw.source) && typeof raw.account_id === 'string') return { ...raw, google }
  } catch { /* Unknown provenance grants no access. */ }
  return { source: 'none' }
}

/**
 * The task access a new conversation starts with: the owner's saved default, narrowed to what the
 * conversation's mail account selection allows. With an account in focus, "all" means that account's
 * tasks plus personal ones, and any other source must name that same account. An account the chat
 * may not use, or a default that has not loaded, grants nothing.
 */
export function defaultTaskScope(settings: ChatTaskSettingsOut | undefined, focus: string | null | undefined, accounts: { id: string }[] | undefined): TaskScope {
  if (!settings) return { source: 'none' }
  const google = settings.google_tasks_enabled
  const account = settings.task_source_account_id ?? undefined
  if (settings.task_source === 'all') return focus ? { source: 'account_and_unlinked', account_id: focus, google } : { source: 'all', google }
  if (settings.task_source === 'unlinked' && !focus) return { source: 'unlinked', google }
  if (settings.task_source === 'account' && account && (!focus || focus === account) && accounts?.some(item => item.id === account)) return { source: 'account', account_id: account, google }
  return { source: 'none', google }
}

// A conversation with history keeps the scope of its turns; only a new one reads the saved default.
// `focus` is the mail account a new conversation is limited to, if any.
export function useTaskScope(id?: string, focus?: string | null) {
  const session = useChatSession()
  const history = useQuery({ ...historyQuery(id ?? ''), enabled: !!id })
  const defaults = useQuery({ ...chatTaskSettingsQuery(), enabled: !id })
  const summary = useQuery({ ...summaryQuery(true), enabled: !id })
  const google = useQuery({ ...googleTasksQuery(), enabled: !id && !!defaults.data?.google_tasks_enabled })
  const live = id && session.state.conversationId === id ? session.state.request : undefined
  if (id) return { scope: live ? requestTaskScope(live) : savedTaskScope(history.data), ready: live !== undefined || history.isSuccess }
  // A connection known to be missing or broken turns Google Tasks off. When the status request fails the
  // connection is unknown, not absent: keep the owner's setting and let the server pin what it can reach.
  const unconnected = google.isSuccess && (!google.data?.binding_id || google.data.needs_reconnect)
  return {
    scope: defaultTaskScope(defaults.data && { ...defaults.data, google_tasks_enabled: defaults.data.google_tasks_enabled && !unconnected }, focus, summary.data?.accounts),
    // An account default needs the chat's account list before it can count.
    ready: !defaults.isPending && (!defaults.data?.google_tasks_enabled || !google.isPending) && (defaults.data?.task_source !== 'account' || !summary.isPending),
  }
}

export function useChatSession(): Session {
  const context = useContext(Context)
  if (!context) throw new Error('useChatSession must be used within ChatSessionProvider')
  return context
}
