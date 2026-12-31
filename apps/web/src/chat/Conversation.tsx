import { useQuery } from '@tanstack/react-query'
import { useNavigate } from '@tanstack/react-router'
import { useCallback, useEffect, useId, useMemo, useRef, useState, type KeyboardEvent } from 'react'
import { chatCalendarSourcesQuery, chatMailReferenceQuery, historyQuery, MessageNotFoundError, modelsQuery, skillsQuery, summaryQuery } from '../api/queries'
import { errorCode } from '../api/unwrap'
import type { AccountSummaryOut, ChatMessageOut, MailRefOut } from '../api/generated/types.gen'
import { Button, ChatMessage, Chip, Composer, MailReference, Notice, Tag } from '../ds'
import { providerLabel } from '../ds/providerLabel'
import { useI18n } from '../i18n/I18n'
import { ModelMenu } from './ModelMenu'
import { ActiveTemplateBanner, useTemplateSelection } from '../prompts/TemplateMenu'
import { ChatHeader } from './ChatHeader'
import { NewsletterList } from './NewsletterList'
import { ProposalCard } from './ProposalCard'
import { useFollowScroll } from './useFollowScroll'
import { SafeMarkdown } from './SafeMarkdown'
import { CalendarReference, calendarScopeAvailable, readableCalendar } from './CalendarContext'
import { composerDraftKey, retryHelps, useChatSession, useConversationScope, useRestartConversation, useTaskScope, type ComposerMail } from './session'
import { PreferenceContext } from './PreferenceContext'
import { AudioRecorder, supportedAudioFormat } from './AudioRecorder'
import { LiveVoice } from './LiveVoice'
import { coversLocale, useAudioCapabilities } from './audio-capabilities'
import { SpeechControls, useSpeechPlayback } from './SpeechPlayback'
import { ActiveSkillBanner } from './ActiveSkillBanner'
import { SlashPicker } from './SlashPicker'
import { useFavoriteSkills } from './skill-favorites'
import { buildSlashOptions, detectSlashQuery, isSkillCreator, isTurnOnlySkill, skillName, stripSlashToken, toActiveSkillSelection, type SlashOption } from './skill-selection'
import { SKILL_REFUSALS } from './transport'
import { routineRunError } from '../settings/routineText'

type Accounts = AccountSummaryOut[]
// A retry would send the same request and be refused again. A removed model (`model_unknown`) is not
// here: choosing another one in the model menu changes this conversation, and a retry then works.
const NEEDS_NEW_CONVERSATION = new Set(['conversation_not_found', 'conversation_scope_change_requires_new', 'conversation_recipient_change_requires_new', 'context_unavailable', 'context_revoked', 'chat_account_not_granted', 'chat_settings_changed'])

export function ChatComposer({ conversationId, contextMail, contextOccurrenceId, model, promptRevisionId, onPromptRevisionChange, onSend, autoFocus, onRecordingStart, onVoiceActiveChange }: { conversationId?: string; contextMail?: ComposerMail; contextOccurrenceId?: string; model?: string; promptRevisionId?: string | null; onPromptRevisionChange?: (id: string | null) => void; onSend?: () => void; autoFocus?: boolean; onRecordingStart?: () => void; onVoiceActiveChange?: (active: boolean) => void }) {
  const { texts, locale } = useI18n()
  const navigate = useNavigate()
  const { state, send, stop, stopRunning, stopFailed, composerTexts, setComposerText, selectedSkills, setSelectedSkill, setSkillPersistence, audioDraftLocked, setAudioDraftLocked } = useChatSession()
  const contextMessageId = contextMail?.id
  const { scope, ready, saved } = useConversationScope(conversationId, contextMail)
  const tasks = useTaskScope(conversationId, scope)
  const stt = useAudioCapabilities()?.stt
  const format = supportedAudioFormat(stt)
  // The server refuses a language the device check did not cover, so no new recording starts in it;
  // the recorder stays mounted so a capture under way survives a language switch (#309).
  const recordable = coversLocale(stt, locale)
  const stopLiveVoice = useRef<(() => void) | null>(null)
  const registerVoiceStop = useCallback((stop: (() => void) | null) => { stopLiveVoice.current = stop }, [])
  const lockDraft = useCallback((locked: boolean) => {
    if (locked) { stopLiveVoice.current?.(); onRecordingStart?.() }
    setAudioDraftLocked(locked)
  }, [onRecordingStart, setAudioDraftLocked])
  const draftKey = composerDraftKey(conversationId, contextMessageId)
  const value = composerTexts[draftKey] ?? ''
  const setValue = (text: string) => setComposerText(draftKey, text)
  const appendTranscript = (text: string) => setComposerText(draftKey, previous =>
    previous ? previous + (previous.endsWith('\n\n') ? '' : previous.endsWith('\n') ? '\n' : '\n\n') + text : text)
  const activeSkillEntry = selectedSkills[draftKey] ?? null
  const { favoriteIds } = useFavoriteSkills()
  const skills = useQuery(skillsQuery())
  const templateSelection = useTemplateSelection({ conversationId, revision: promptRevisionId, onChange: onPromptRevisionChange })
  const restartConversation = useRestartConversation(conversationId)

  const containerRef = useRef<HTMLDivElement>(null)
  const textareaRef = useRef<HTMLTextAreaElement>(null)
  const slashListId = useId()
  const [cursorPos, setCursorPos] = useState(0)
  const [dismissedToken, setDismissedToken] = useState<string | null>(null)
  const [activeIndex, setActiveIndex] = useState(0)

  const voiceContext = JSON.stringify([draftKey, contextOccurrenceId, scope, model, promptRevisionId, activeSkillEntry?.skill.revision_id,
    tasks.scope.source, tasks.scope.account_id, tasks.scope.google, format])
  // A turn-scoped skill is consumed when the stream starts; that must not stop the answer.
  const liveVoiceContext = JSON.stringify([draftKey, contextOccurrenceId, scope, conversationId ? saved?.model : model, templateSelection.selected,
    tasks.scope.source, tasks.scope.account_id, tasks.scope.google, format])
  const running = saved?.running_user_message_id
  const answering = state.phase === 'working' || state.phase === 'streaming'
  const local = answering && state.conversationId === conversationId
  const busy = !!running || answering

  const safeCursor = Math.min(cursorPos, value.length)
  const slashMatch = detectSlashQuery(value, safeCursor)
  const tokenKey = slashMatch ? `${slashMatch.start}:${slashMatch.query}` : null
  const slashOpen = !audioDraftLocked && !busy && slashMatch !== null && dismissedToken !== tokenKey

  useEffect(() => {
    if (tokenKey === null && dismissedToken !== null) setDismissedToken(null)
  }, [tokenKey, dismissedToken])

  useEffect(() => {
    setDismissedToken(null)
    setActiveIndex(0)
  }, [draftKey])

  const slashOptions = useMemo(() => buildSlashOptions({
    query: slashMatch?.query ?? '',
    skills: skills.data ?? [],
    prompts: templateSelection.prompts,
    promptDetails: templateSelection.promptDetails,
    favoriteIds,
    selectedSkillId: activeSkillEntry?.skill.id ?? null,
    selectedPromptRevisionId: templateSelection.selected,
    busy: templateSelection.busy || busy,
    texts,
  }), [slashMatch?.query, skills.data, templateSelection.prompts, templateSelection.promptDetails, favoriteIds, activeSkillEntry?.skill.id, templateSelection.selected, templateSelection.busy, busy, texts])

  const clampedActiveIndex = slashOptions.length === 0 ? -1 : Math.min(Math.max(activeIndex, 0), slashOptions.length - 1)
  const activeOption = clampedActiveIndex >= 0 ? slashOptions[clampedActiveIndex] : undefined
  const optionId = (option: SlashOption) => `${slashListId}-${option.key}`

  const closeSlash = useCallback(() => {
    if (tokenKey !== null) setDismissedToken(tokenKey)
  }, [tokenKey])

  // Removing a banner unmounts its focused x; the message field is where the owner continues.
  const focusField = () => { requestAnimationFrame(() => textareaRef.current?.focus()) }

  const restoreFocusAt = (cursor: number) => {
    requestAnimationFrame(() => {
      const el = textareaRef.current
      if (!el) return
      el.focus()
      try { el.setSelectionRange(cursor, cursor) } catch { /* noop */ }
    })
  }

  const handleSelectSlashOption = (option: SlashOption) => {
    if (option.disabled) return
    setDismissedToken(null)
    let nextText = value
    if (slashMatch) {
      const stripped = stripSlashToken(value, slashMatch)
      nextText = stripped.nextText
      setValue(stripped.nextText)
      setCursorPos(stripped.nextCursor)
      restoreFocusAt(stripped.nextCursor)
    } else {
      requestAnimationFrame(() => textareaRef.current?.focus())
    }
    if (option.kind === 'skill') {
      stopLiveVoice.current?.()
      setSelectedSkill(
        draftKey,
        toActiveSkillSelection(option.skill),
        activeSkillEntry?.skill.id === option.skill.id ? activeSkillEntry.persistence : 'turn',
      )
    } else if (option.kind === 'template') {
      void templateSelection.choose(option.revisionId)
    } else if (option.kind === 'clear-skill') {
      stopLiveVoice.current?.()
      setSelectedSkill(draftKey, null)
    } else if (option.kind === 'clear-template') {
      void templateSelection.choose(null)
    } else if (option.kind === 'manage-templates') {
      void navigate({ to: '/settings/prompts' })
    } else if (option.kind === 'create-skill') {
      stopLiveVoice.current?.()
      // A skill is drafted in its own conversation, without mail or calendar context; the draft moves along.
      if (draftKey !== 'new' || contextOccurrenceId) {
        restartConversation()
        setComposerText(draftKey, '')
      }
      setComposerText('new', nextText)
      setSelectedSkill('new', toActiveSkillSelection(option.skill), 'until_stopped')
    }
  }

  const onTextareaKeyDown = (event: KeyboardEvent<HTMLTextAreaElement>) => {
    if (!slashOpen) return
    if (event.key === 'Escape') {
      event.preventDefault()
      closeSlash()
      return
    }
    if (event.key === 'ArrowDown' && slashOptions.length > 0) {
      event.preventDefault()
      setActiveIndex((clampedActiveIndex + 1) % slashOptions.length)
      return
    }
    if (event.key === 'ArrowUp' && slashOptions.length > 0) {
      event.preventDefault()
      setActiveIndex((clampedActiveIndex - 1 + slashOptions.length) % slashOptions.length)
      return
    }
    if ((event.key === 'Enter' && !event.shiftKey && !event.nativeEvent.isComposing) || event.key === 'Tab') {
      if (slashOptions.length > 0 && activeOption) {
        event.preventDefault()
        if (!activeOption.disabled) handleSelectSlashOption(activeOption)
      } else if (event.key === 'Enter' && !event.shiftKey && !event.nativeEvent.isComposing) {
        event.preventDefault()
      }
    }
  }

  const hasTopContext = Boolean(
    activeSkillEntry
    || templateSelection.selected !== null
    || templateSelection.error,
  )
  const topContext = hasTopContext ? (
    <div className="le-composer-selection">
      {activeSkillEntry && (
        <ActiveSkillBanner
          entry={activeSkillEntry}
          liveSkill={skills.data?.find(item => item.id === activeSkillEntry.skill.id)}
          skillsLoaded={skills.isSuccess}
          disabled={busy || audioDraftLocked}
          onChangePersistence={persistence => { stopLiveVoice.current?.(); setSkillPersistence(draftKey, persistence) }}
          onRemove={() => { stopLiveVoice.current?.(); setSelectedSkill(draftKey, null); focusField() }}
        />
      )}
      <ActiveTemplateBanner
        conversationId={conversationId}
        selection={templateSelection}
        onClear={() => { void templateSelection.choose(null); focusField() }}
      />
    </div>
  ) : undefined

  return <>
    {stopFailed && (stopFailed === running || (state.conversationId === conversationId && state.userMessageId === stopFailed && busy)) &&
      <Notice tone="danger">{texts.errors.turn_stop_failed}</Notice>}
    <Composer
      value={value}
      locked={audioDraftLocked || (answering && !local)}
      onChange={nextValue => {
        setValue(nextValue)
        setActiveIndex(0)
      }}
      onSubmit={() => {
        if (busy || audioDraftLocked || !ready || !tasks.ready || !value.trim()) return
        stopLiveVoice.current?.()
        onSend?.()
        void send({
          text: value,
          account_id: scope,
          conversation_id: conversationId,
          context_message_id: contextMessageId,
          context_occurrence_id: contextOccurrenceId,
          google_tasks_enabled: !!tasks.scope.google,
          task_source: tasks.scope.source,
          task_source_account_id: tasks.scope.account_id,
          model,
          ...(!conversationId ? { prompt_revision_id: promptRevisionId } : {}),
          ...(activeSkillEntry ? { skill_id: activeSkillEntry.skill.id, skill_revision_id: activeSkillEntry.skill.revision_id } : {}),
        })
      }}
      onStop={!local && running && conversationId ? () => stopRunning(conversationId, running) : stop}
      busy={local || !!running}
      placeholder={activeSkillEntry ? isSkillCreator(activeSkillEntry.skill) ? texts.skills.creatorPlaceholder : texts.skills.placeholderWithSkill(skillName(activeSkillEntry.skill, texts)) : contextMessageId ? texts.inbox.mailQuestionPlaceholder : texts.chat.placeholder}
      compactPlaceholder={activeSkillEntry ? isSkillCreator(activeSkillEntry.skill) ? texts.skills.creatorCompactPlaceholder : texts.skills.compactPlaceholder : undefined}
      autoFocus={autoFocus}
      topContext={topContext}
      containerRef={containerRef}
      textareaRef={textareaRef}
      onTextareaKeyDown={onTextareaKeyDown}
      onCursorChange={setCursorPos}
      textareaProps={{
        role: 'combobox',
        'aria-autocomplete': 'list',
        'aria-expanded': slashOpen,
        'aria-controls': slashOpen ? slashListId : undefined,
        'aria-activedescendant': slashOpen && activeOption ? optionId(activeOption) : undefined,
      }}
      audioControls={<><LiveVoice conversationId={conversationId} contextKey={liveVoiceContext} disabled={busy || !ready || !tasks.ready || audioDraftLocked} registerStop={registerVoiceStop} onStart={onRecordingStart} onActiveChange={onVoiceActiveChange}
        stopChat={stop} send={(text, voiceAudio, sttElapsedMs, targetConversationId, onConversationId, onError) => {
          const currentConversationId = targetConversationId ?? conversationId
          // A conversation this composer started keeps the scope of its first turn, whatever the default is by now.
          const ownTasks = currentConversationId === conversationId
          const skillEntry = (currentConversationId ? selectedSkills[currentConversationId] : undefined) ?? activeSkillEntry
          if (!currentConversationId) onSend?.()
          return send({
            text,
            voice_response: true,
            voice_stt_elapsed_ms: sttElapsedMs,
            account_id: scope,
            conversation_id: currentConversationId,
            context_message_id: contextMessageId,
            context_occurrence_id: contextOccurrenceId,
            ...(ownTasks ? { google_tasks_enabled: !!tasks.scope.google, task_source: tasks.scope.source, task_source_account_id: tasks.scope.account_id } : {}),
            ...(!currentConversationId ? { model, prompt_revision_id: promptRevisionId } : {}),
            ...(skillEntry ? { skill_id: skillEntry.skill.id, skill_revision_id: skillEntry.skill.revision_id } : {}),
          }, { preserveDraft: true, voiceAudio, onConversationCreated: onConversationId, onError })
        }} />
        {stt && format && <AudioRecorder key={voiceContext} format={format}
        limits={stt.app_limits} disabled={busy || !ready || !tasks.ready} available={recordable}
        onLock={lockDraft} onTranscript={appendTranscript} />}</>}
    />
    <SlashPicker
      open={slashOpen}
      id={slashListId}
      anchorRef={containerRef}
      query={slashMatch?.query ?? ''}
      options={slashOptions}
      activeIndex={clampedActiveIndex}
      onActiveIndexChange={setActiveIndex}
      loading={skills.isPending || templateSelection.isPending}
      skillError={skills.isError}
      templateError={templateSelection.isError}
      onRetry={() => {
        if (skills.isError) void skills.refetch()
        if (templateSelection.isError) templateSelection.refetchPrompts()
      }}
      onSelect={handleSelectSlashOption}
      onClose={closeSlash}
      optionId={optionId}
    />
  </>
}

type Draft = { onDraft: (id: string) => void; disabled: boolean }
function Reference({ mail, accounts, draft }: { mail: MailRefOut; accounts: Accounts; draft: Draft }) {
  const navigate = useNavigate()
  return <MailReference mail={mail} accountLabel={accounts.filter(account => account.id === mail.account_id).map(providerLabel)[0]} onOpen={() => { void navigate({ to: '/mail/$messageId', params: { messageId: mail.id } }) }} onDraft={() => draft.onDraft(mail.id)} draftDisabled={draft.disabled || !accounts.some(account => account.id === mail.account_id)} />
}
// `shown` is the card the live answer already showed: it stays until the saved answer's own copy has
// loaded, so the thread does not shrink and jump to its start in between.
function HistoryReference({ id, accounts, draft, version, contextId, shown }: { id: string; accounts: Accounts; draft: Draft; version: number; contextId: string; shown?: MailRefOut }) {
  const { texts } = useI18n()
  const { data, isError, error } = useQuery(chatMailReferenceQuery(id, version, contextId))
  // A 404 stays a 404 for this conversation, so only transient failures invite another try.
  if (isError) return <p className="le-hint">{error instanceof MessageNotFoundError ? texts.chat.referenceUnavailable : texts.chat.referenceError}</p>
  const mail = data ?? shown
  return mail && accounts.some(account => account.id === mail.account_id) ? <Reference mail={mail} accounts={accounts} draft={draft} /> : null
}
// DESIGN.md §9.1: at most three follow-up suggestions, whatever the model sent.
// A chip is sent as the next user message, so a question is no step; the server drops them since
// #342, and this also hides those saved with older answers.
const isQuestion = (text: string) => /[?？]\s*["'»«„“”‚‘’)\]]*\s*$/.test(text) // i18n-exempt
// Mirrors the server backstop for steps no tool can carry out (payments, calls, websites, opening links),
// so chips saved before it are hidden too.
const OFF_APP_STEP = /(?<!\p{L})(bezahlen|bezahle|zahlen|überweisen|überweise|anrufen|telefonieren|webseite|website|pay|call|phone|visit)(?!\p{L})|(?<!\p{L})(open|follow|öffne|öffnen|folge|folgen)(?!\p{L}).*(?<!\p{L})link(?!\p{L})|(?<!\p{L})link(?!\p{L}).*(?<!\p{L})(öffnen|aufrufen|anklicken|folgen)(?!\p{L})|(?<!\p{L})click(?!\p{L})|(?<!\p{L})klicke?n?(?!\p{L})/iu // i18n-exempt
export function Suggestions({ items, onSend }: { items: string[]; onSend: (text: string) => void }) {
  const steps = items.filter(text => !isQuestion(text) && !OFF_APP_STEP.test(text)).slice(0, 3)
  if (!steps.length) return null
  return <div className="le-chat-suggestions">{steps.map(text => <Chip key={text} onClick={() => onSend(text)}>{text}</Chip>)}</div>
}

// The agent saves a proposal while it works and its answer at the end of the turn. Live, the card
// follows the answer; the history shows it there too, so nothing jumps once the history reloads.
export function turnOrder(messages: ChatMessageOut[]): ChatMessageOut[] {
  const ordered: ChatMessageOut[] = []
  let held: ChatMessageOut[] = []
  const flush = () => { ordered.push(...held); held = [] }
  for (const message of messages) {
    if (message.role === 'proposal' || message.role === 'draft') { held.push(message); continue }
    if (message.role === 'user' || message.role === 'continuation') flush()
    ordered.push(message)
    if (message.role === 'assistant') flush()
  }
  flush()
  return ordered
}

// The turn of a routine run records the routine's stored accounts as `limit` in its account scope.
function accountScopeLimited(snapshot: string | undefined) {
  try {
    const scope: unknown = JSON.parse(snapshot ?? '{}')
    return typeof scope === 'object' && scope !== null && 'limit' in scope // i18n-exempt
  } catch { return false }
}

export function Conversation({ conversationId }: { conversationId: string }) {
  const { texts, locale } = useI18n()
  const history = useQuery({ ...historyQuery(conversationId), refetchOnMount: 'always', refetchOnWindowFocus: 'always' })
  const mailSummary = useQuery(summaryQuery(true))
  const summary = mailSummary.isSuccess ? mailSummary.data : undefined
  const { data: models = [] } = useQuery(modelsQuery())
  // Without a selectable model (an empty LLM_CHAT_MODELS), a removed model cannot be replaced here:
  // a new conversation gets the app default instead.
  const canPickModel = models.some(item => (item.availability ?? 'available') === 'available')
  const skills = useQuery(skillsQuery())
  const { state, ownTurns, send, retry, retryWithoutPreferences, audioDraftLocked, selectedSkills } = useChatSession()
  const tts = useAudioCapabilities()?.tts
  const local = state.conversationId === conversationId && (state.phase === 'working' || state.phase === 'streaming')
  const { scope, ready, saved } = useConversationScope(conversationId, undefined, { watchTurn: !local })
  const running = saved?.running_user_message_id
  const { refetch, isPending } = history
  const watchedConversation = useRef<string | null>(null)
  useEffect(() => {
    // Refetching during the initial read would reuse its possibly incomplete snapshot.
    if (!local && watchedConversation.current === conversationId && !running) {
      if (isPending) return
      void refetch()
    }
    watchedConversation.current = !local && running ? conversationId : null
  }, [conversationId, running, local, refetch, isPending])
  const sources = useQuery(chatCalendarSourcesQuery())
  const restart = useRestartConversation(conversationId)
  const scrollRef = useRef<HTMLDivElement>(null)
  const { showEnd, scrollToEnd } = useFollowScroll(scrollRef, [history.data, state, conversationId])
  const accounts = summary?.accounts ?? []
  const messages = history.data ?? []
  const runningRequest = running ? messages.find(message => message.id === running) : undefined
  const routineRunning = running && (runningRequest ? runningRequest.context?.routine_run_id : saved?.routine_id)
  const grantVersion = summary?.mail_scope_version
  const readable = new Set(sources.isSuccess ? sources.data.filter(readableCalendar).map(source => source.id) : [])
  // A typed turn reads every readable calendar, so any other set means the calendars changed. The
  // turn of a routine run reads the routine's stored selection, which may be fewer: it is old only
  // once one of its own calendars is gone.
  const oldCalendar = messages.some(message => message.context?.calendar_sources_replaced ||
    (sources.isSuccess && !calendarScopeAvailable(message.context?.calendar_scope_json, readable, !message.context?.routine_run_id)))
  const oldGrant = oldCalendar || grantVersion != null && messages.some(message => message.context?.mail_scope_version !== grantVersion)
  // A routine turn that read less than a typed turn would (fewer calendars than the chat can read,
  // or accounts under the routine's own limit) cannot be continued here: a typed turn reads the
  // whole selection, and the server refuses that change (`conversation_scope_change_requires_new`).
  // Its references and cards stay usable; a follow-up needs a new conversation.
  const routineContexts = messages.flatMap(message => message.context?.routine_run_id != null ? [message.context] : [])
  const routineScoped = !oldGrant && routineContexts.some(context => accountScopeLimited(context.account_scope_json) ||
    (sources.isSuccess && !calendarScopeAvailable(context.calendar_scope_json, readable, true)))
  // The calendar comparison needs the readable calendars. While they are loading, or could not be
  // loaded, nothing says whether the server would take a typed turn here, so none is offered yet.
  const routineScopeUnknown = !oldGrant && !routineScoped && routineContexts.length > 0 && !sources.isSuccess
  const followUps = !oldGrant && !routineScoped && !routineScopeUnknown
  const isSkillRevokedOnly = (context: ChatMessageOut['context'] | null | undefined) => Boolean(
    context?.revoked
    && context.skill_revision_id
    && !context.prompt_revision_id
    && !context.preferences_enabled
    && !context.calendar_sources_replaced
    && (grantVersion == null || context.mail_scope_version === grantVersion)
    && (!sources.isSuccess || calendarScopeAvailable(context.calendar_scope_json, readable)),
  )
  // The cards of a turn this session ran share that turn's context, however the turn ended.
  // A finished answer delivers its card with the context. A stopped or failed answer delivers no
  // card, though a standing approval may already have carried one out: the history then shows it,
  // and the turn's own message there names the context. That holds for every turn of the session,
  // not only the latest: a retry can start the next turn before the history shows the card.
  const ownTurn = state.conversationId === conversationId
  const deliveredTurnContext = ownTurn && state.phase === 'done' ? state.proposal?.context?.id : undefined
  const savedTurnContexts = new Set(messages.filter(message => ownTurns.has(message.id)).map(message => message.context?.id))
  const freshTurn = (contextId?: string) => Boolean(contextId && (contextId === deliveredTurnContext || savedTurnContexts.has(contextId)))
  const renderProposal = (message: ChatMessageOut) => {
    const context = message.context
    const revoked = !context || context.revoked || context.calendar_sources_replaced ||
      context.mail_scope_version == null || (grantVersion != null && context.mail_scope_version !== grantVersion) ||
      (sources.isSuccess && !calendarScopeAvailable(context.calendar_scope_json, readable))
    if (!revoked && message.proposal_status === 'pending' && grantVersion == null) {
      return mailSummary.isPending
        ? <p role="status">{texts.chat.loadingSummary}</p>
        : <Notice tone="danger" action={{ label: texts.chat.retry, onClick: () => { void mailSummary.refetch() } }}>{texts.chat.summaryError}</Notice>
    }
    const needsCalendars = !calendarScopeAvailable(context?.calendar_scope_json, new Set<string>())
    if (!revoked && needsCalendars && message.proposal_status === 'pending' && !sources.isSuccess && message.proposal?.kind !== 'calendar') {
      return sources.isError
        ? <Notice tone="danger" action={{ label: texts.calendar.retry, onClick: () => { void sources.refetch() } }}>{texts.calendar.error}</Notice>
        : <p role="status">{texts.calendar.loading}</p>
    }
    const canContinue = message.continuation && context && !revoked && followUps && !routineContexts.length
      && grantVersion != null && ready && !busy && !audioDraftLocked && history.isSuccess
      && !(ownTurn && state.request?.continue_proposal_id === message.id
        && (state.userMessageId || state.errorCode === 'continuation_unavailable' || state.errorCode === 'continuation_limit'))
      && (!context.skill_revision_id || (selection !== null && (!selection || selection.skill.revision_id === context.skill_revision_id)))
    const onContinue = canContinue ? () => {
      void send({
        conversation_id: conversationId, account_id: scope, continue_proposal_id: message.id,
        skill_id: context.skill_id, skill_revision_id: context.skill_revision_id,
      }, { preserveDraft: true })
    } : undefined
    return <ProposalCard key={message.id} onContinue={onContinue} message={message} oldGrant={revoked} grantVersion={grantVersion} skillRevoked={isSkillRevokedOnly(context)} composer={followUps} fresh={freshTurn(context?.id)} />
  }
  const speechEnabled = grantVersion != null && !oldGrant && tts?.status === 'available' && tts.formats.includes('audio/mpeg') && coversLocale(tts, locale) &&
    typeof Audio !== 'undefined' && typeof URL.createObjectURL === 'function'
  const speech = useSpeechPlayback(conversationId, speechEnabled, audioDraftLocked)
  const ordered = turnOrder(messages)
  const lastAssistant = messages.findLast(message => message.role === 'assistant')
  // Follow-ups come after the last answer and the cards of its turn.
  let suggestionsAfter = lastAssistant ? ordered.indexOf(lastAssistant) : -1
  while (suggestionsAfter >= 0 && (ordered[suggestionsAfter + 1]?.role === 'proposal' || ordered[suggestionsAfter + 1]?.role === 'draft')) suggestionsAfter += 1
  const live = ownTurn && state.phase !== 'idle' && !(state.errorCode === 'aborted' && running)
    && !(state.phase === 'done' && state.messageId && messages.some(message => message.id === state.messageId))
  const userIndex = state.userMessageId ? messages.findIndex(message => message.id === state.userMessageId) : -1
  const savedPartial = (state.phase === 'stopped' || state.phase === 'error') && userIndex >= 0 && messages.slice(userIndex + 1).some(message => message.role === 'assistant')
  const busy = !!running || state.phase === 'working' || state.phase === 'streaming'
  // A chip belongs to the turn that offered it, so it runs with that turn's skill (or none).
  const sendFollowUp = (text: string, contextMessageId?: string, turnSkill?: { id: string; revision_id: string } | null) => {
    if (busy || audioDraftLocked || !ready || !followUps) return
    const skill = turnSkill === undefined ? selectedSkills[conversationId]?.skill : turnSkill
    void send({
      text, account_id: scope, conversation_id: conversationId, context_message_id: contextMessageId,
      ...(skill ? { skill_id: skill.id, skill_revision_id: skill.revision_id } : {}),
    })
  }
  // A chip runs with exactly the skill revision of the turn that offered it, never with another
  // selection. It stays hidden while that revision is not the skill's active one, or while the owner
  // has chosen a different skill for this conversation or ended it.
  const selection = selectedSkills[conversationId]
  const chipSkill = (ref?: { id: string; revision_id: string } | null): { id: string; revision_id: string } | null | 'unavailable' => {
    if (!ref) return null
    const current = skills.data?.find(item => item.id === ref.id && item.status === 'active')
    // null: the owner ended or removed the skill, so its chips go with it (DESIGN.md).
    if (!current || current.revision_id !== ref.revision_id || selection === null || (selection && selection.skill.id !== ref.id)) return 'unavailable'
    // A one-turn skill is never sent again: its chips continue in the standard chat.
    if (isTurnOnlySkill(current)) return null
    return { id: ref.id, revision_id: ref.revision_id }
  }
  // A saved answer's skill chips run only while the owner still has that skill selected, or for the
  // answer this session just received; after a reload nothing tells an ended skill from an active one.
  const savedRef = lastAssistant?.extras.skill
  const savedOwn = savedRef && ((selection && selection.skill.id === savedRef.id) ||
    (selection === undefined && state.messageId === lastAssistant?.id && state.request?.skill_id === savedRef.id))
  const savedChipSkill = savedRef && !savedOwn ? 'unavailable' : chipSkill(savedRef)
  const liveChipSkill = chipSkill(state.request?.skill_id && state.request.skill_revision_id ? { id: state.request.skill_id, revision_id: state.request.skill_revision_id } : null)
  const draft: Draft = { onDraft: id => sendFollowUp(texts.mail.draftPrompt, id), disabled: !followUps || !ready || busy || audioDraftLocked }
  const modelLabel = (id?: string) => id ? models.find(model => model.id === id)?.label ?? id : undefined
  const skillLabel = (skill?: { id: string; slug: string; version: number } | null) => {
    if (!skill) return undefined
    const found = skills.data?.find(item => item.id === skill.id)
    return texts.skills.usedTag(found ? skillName(found, texts) : skill.slug, skill.version)
  }
  const liveSkillId = state.request?.skill_id
  const liveSkillRevisionId = state.request?.skill_revision_id
  const liveSkillMeta = liveSkillId
    ? (skills.data?.find(item => item.id === liveSkillId && (!liveSkillRevisionId || item.revision_id === liveSkillRevisionId))
      ?? skills.data?.find(item => item.id === liveSkillId))
    : undefined
  // One revoked notice per conversation, at its first revoked answer. When the grant or calendars changed,
  // the notice in place of the composer already offers the new conversation, so this one only names the cause.
  const revokedAnswers = ordered.filter(message => message.role === 'assistant' && message.context?.revoked)
  const revokedKinds = new Set(revokedAnswers.map(message => message.context?.preferences_enabled ? 'preferences' : isSkillRevokedOnly(message.context) ? 'skill' : 'template'))
  const revokedText = revokedKinds.size === 1 && revokedKinds.has('skill') ? texts.skills.revoked
    : revokedKinds.size === 1 && revokedKinds.has('template') ? texts.prompts.removed
    : texts.errors.context_revoked
  const firstRevokedId = revokedAnswers[0]?.id
  const restartAction = { label: texts.shell.newConversation, onClick: restart }
  const renderMessage = (message: ChatMessageOut) => {
    if (message.role === 'user' || message.role === 'continuation') {
      const code = message.extras.turn_error
      const shownLive = live && state.phase === 'error' && state.userMessageId === message.id
      const routine = message.context?.routine_run_id
      const shownRevoked = !routine && code === 'context_revoked' && message.context?.revoked && firstRevokedId
      const chatError = code && Object.hasOwn(texts.errors, code) ? texts.errors[code as keyof typeof texts.errors] : undefined
      const errorText = code && ((routine ? routineRunError(texts, code) : undefined)
        ?? ((!routine || code !== 'internal') && typeof chatError === 'string' ? chatError : undefined)
        ?? (routine ? texts.routines.runFailed : texts.errors.internal))
      return <>
        <ChatMessage role="user">{message.role === 'continuation' ? texts.proposal.continueTask : message.content}</ChatMessage>
        {code && !shownLive && !shownRevoked && <Notice tone="danger" action={followUps && NEEDS_NEW_CONVERSATION.has(code) ? restartAction : undefined}>{errorText}</Notice>}
      </>
    }
    if (message.role === 'proposal' || message.role === 'draft') return renderProposal(message)
    if (message.role !== 'assistant') return null
    const usedSkillLabel = skillLabel(message.extras.skill)
    return <>{message.context && <PreferenceContext context={message.context} />}{usedSkillLabel && <div><Tag tone="on-surface" icon="sparkle">{usedSkillLabel}</Tag></div>}{message.id === firstRevokedId && <Notice tone="info" action={followUps ? restartAction : undefined}>{revokedText}</Notice>}<ChatMessage role="assistant" model={modelLabel(message.extras.model)} stopped={message.stopped}><SafeMarkdown text={message.content} /></ChatMessage>
      {speechEnabled && !message.stopped && !message.context?.revoked && message.content.trim() &&
        <SpeechControls messageId={message.id} player={speech} disabled={audioDraftLocked} />}
      {!oldGrant && grantVersion != null && message.context && !message.context.revoked &&
        (['no_usable_route', 'item_limit', 'sender_not_found', 'proposal_not_pending'] as const).map(reason => {
          const entries = message.extras.skipped_unsubscribes?.filter(entry => entry.reason === reason)
          if (!entries?.length) return null
          const notice = texts.chat.skippedUnsubscribes[reason]
          const addresses = entries.flatMap(entry => entry.address ? [entry.address] : [])
          return <Notice key={reason} tone="info">{addresses.length > 0 && notice.named(addresses.join(', '))}
            {addresses.length > 0 && addresses.length < entries.length && ' '}
            {addresses.length < entries.length && notice.unnamed(entries.length - addresses.length)}
          </Notice>
        })}
      {!oldGrant && grantVersion != null && message.context && !message.context.revoked && message.extras.newsletters?.length ? (
        <NewsletterList rows={message.extras.newsletters} accounts={accounts}
          onRequest={message === lastAssistant && !message.extras.skill && !live && !draft.disabled
            ? (text, id) => sendFollowUp(text, id, null) : undefined} />
      ) : null}
      {message.extras.mails?.map(id => {
        // Only a missing or revoked context or an old grant is permanent for this conversation.
        if (oldGrant || !message.context || message.context.revoked) return <p className="le-hint" key={id}>{texts.chat.referenceUnavailable}</p>
        // Without the grant revision the chat summary is still loading or failed; neither says the mail is gone.
        if (grantVersion == null) return <p className="le-hint" key={id}>{mailSummary.isError ? texts.chat.referenceError : texts.chat.loadingReference}</p>
        return <HistoryReference key={id} id={id} accounts={accounts} draft={draft} version={grantVersion} contextId={message.context.id} shown={message.id === state.messageId ? state.mails.find(mail => mail.id === id) : undefined} />
      })}{!oldGrant && message.extras.calendars?.map(ref => <CalendarReference key={ref.occurrence_id} occurrenceId={ref.occurrence_id} sourceId={ref.source_id} />)}</>
  }
  const status = state.status?.code === 'searching' ? texts.status.searching(state.status.count ?? 0) : state.status ? texts.status[state.status.code] : null
  const historyGone = errorCode(history.error instanceof Error ? history.error.cause : history.error) === 'conversation_not_found'
  const newConversation = restartAction
  // Once the server accepted the click it cannot be replayed, even after a stream failure.
  const consumed = Boolean(state.request?.continue_proposal_id && state.userMessageId)
  const skillFailure = Boolean(state.errorCode && SKILL_REFUSALS.has(state.errorCode))
  return <div className="le-chat-view"><ChatHeader conversationId={conversationId} modelMenu={<ModelMenu disabled={audioDraftLocked} key={`${conversationId}:model`} conversationId={conversationId} />} /><div className="le-chat-messages le-chat-thread" ref={scrollRef}>
    {history.isPending && <p className="le-hint">{texts.chat.loadingHistory}</p>}
    {history.isError && (!running || historyGone) && <Notice tone="danger" action={historyGone ? newConversation : { label: texts.chat.retry, onClick: () => { void history.refetch() } }}>{historyGone ? texts.errors.conversation_not_found : texts.chat.historyError}</Notice>}
    {ordered.map((message, index) => <div className="le-chat-entry" id={`message-${message.id}`} key={message.id}>{renderMessage(message)}{index === suggestionsAfter && !live && !busy && followUps && savedChipSkill !== 'unavailable' && <Suggestions items={lastAssistant?.extras.suggestions ?? []} onSend={text => sendFollowUp(text, undefined, savedChipSkill)} />}</div>)}
    {running && !local && <div className="le-working" role="status">{texts.status.thinking}</div>}
    {live && <div className="le-chat-entry">{!savedPartial && state.errorCode !== 'turn_running' && state.errorCode !== 'turn_unknown' && <>{!messages.some(message => message.id === state.userMessageId) && <ChatMessage role="user">{state.request?.continue_proposal_id ? texts.proposal.continueTask : state.request?.text}</ChatMessage>}{status && <div className="le-working" role="status">{status}</div>}{liveSkillMeta && <div><Tag tone="on-surface" icon="sparkle">{texts.skills.usedTag(skillName(liveSkillMeta, texts), liveSkillMeta.version)}</Tag></div>}<div aria-hidden={busy || undefined}><ChatMessage role="assistant" model={modelLabel(state.model)} streaming={busy} stopped={state.phase === 'stopped'} live={false}><SafeMarkdown text={state.text} /></ChatMessage></div></>}
      {state.phase === 'stopped' && !consumed && <div className="le-chat-retry"><Button variant="ghost" onClick={() => { void retry() }}>{texts.chat.askAgain}</Button></div>}
      {state.phase === 'error' && <Notice tone="danger" action={state.errorCode === 'preferences_unavailable' ? { label: texts.preferences.continueWithout, onClick: () => { void retryWithoutPreferences() } } : consumed || skillFailure || !retryHelps(state.errorCode) ? undefined : state.errorCode && (NEEDS_NEW_CONVERSATION.has(state.errorCode) || (state.errorCode === 'model_unknown' && !canPickModel)) ? newConversation : { label: texts.chat.retry, onClick: () => { void retry() } }}>{state.errorCode === 'conversation_scope_change_requires_new' ? texts.taskChat.scopeConflict : texts.errors[state.errorCode ?? 'internal']}</Notice>}
      {state.phase === 'done' && <>{!oldGrant && state.calendars?.map(ref => <CalendarReference key={ref.occurrence_id} occurrenceId={ref.occurrence_id} sourceId={ref.source_id} />)}{state.mails.map(mail => <Reference key={mail.id} mail={mail} accounts={accounts} draft={draft} />)}{state.proposal && renderProposal(state.proposal)}{followUps && liveChipSkill !== 'unavailable' && <Suggestions items={state.suggestions} onSend={text => sendFollowUp(text, undefined, liveChipSkill)} />}</>}
    </div>}
    <div className="le-sr" aria-live="polite">{state.conversationId === conversationId && state.phase === 'done' ? state.text : ''}</div>
  </div>{showEnd && <div className="le-chat-end"><Button variant="secondary" onClick={scrollToEnd}>{texts.chat.toEnd}</Button></div>}<div className="le-chat-composer">{oldGrant ? <Notice tone="info" action={{ label: texts.prompts.restart, onClick: restart }}>{oldCalendar ? texts.calendarSettings.restart : texts.chatAccounts.restart}</Notice> : routineScoped ? <Notice tone="info" action={restartAction}>{texts.taskChat.scopeConflict}</Notice> : routineScopeUnknown ? (sources.isError ? <Notice tone="danger" action={{ label: texts.calendar.retry, onClick: () => { void sources.refetch() } }}>{texts.calendar.error}</Notice> : <p role="status">{texts.calendar.loading}</p>) : routineRunning ? null : <ChatComposer conversationId={conversationId} onRecordingStart={speech.stop} autoFocus={busy && state.conversationId === conversationId} />}</div></div>
}
