// i18n-exempt: API keys, route paths and CSS classes.
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { Link, useNavigate } from '@tanstack/react-router'
import { useEffect, useRef, useState } from 'react'
import { routineCreate, routineDelete, routinePause, routineResume, routineRunNow, routineUpdate } from '../api/generated/sdk.gen'
import type { RoutineCreateIn, RoutineOut, RoutineUpdateIn } from '../api/generated/types.gen'
import { accountsQuery, calendarSourcesQuery, chatSettingsQuery, skillsQuery } from '../api/queries'
import { errorCode, unwrap } from '../api/unwrap'
import { isSkillCreator, skillName } from '../chat/skill-selection'
import { Button, Chip, Menu, Notice, Switch, TextField } from '../ds'
import { useI18n } from '../i18n/I18n'
import { PreferenceDialog } from './Preferences'
import { defaultSchedule, DAYS, MAX_HOURS, MAX_MONTH_DAY, formOf, ruleOf, startOf, validForm, type Day, type Frequency, type ScheduleForm } from './routineSchedule'
import { isOpenRun, routinePreviewQuery, routinesQuery } from './routineQueries'
import { plannedTime, routineError, scheduleSummary } from './routineText'
import './routines.css'

const codeOf = (cause: unknown) => errorCode(cause instanceof Error ? cause.cause : cause)
const NAME_MAX = 80, PROMPT_MAX = 4000
const browserZone = () => { try { return Intl.DateTimeFormat().resolvedOptions().timeZone || 'UTC' } catch { return 'UTC' } }

type Outcome = { tone: 'success' | 'danger'; text: string }

type ActionHooks = {
  /** The routine as the server answered it, or `undefined` for an action that changes none. */
  onChanged?: (row: RoutineOut | undefined) => void
  /** A page with a recovery of its own takes a failed action over by answering `true`; the hook's notice is then left out. */
  onError?: (cause: unknown) => boolean
}

/**
 * Pause, resume and „Jetzt ausführen“ for a routine, shared by the list and the editor.
 *
 * `rows` is the routine list the page reads. A run that ends has left a new conversation, so the
 * sidebar's list is read again then. Two kinds of run are followed: one the list showed as open,
 * and one this page queued itself. The second is followed by its id from the answer of „Jetzt
 * ausführen“, so a run that had already ended when the list was read next is not missed.
 */
function useRoutineActions(rows: readonly RoutineOut[] | undefined, { onChanged, onError }: ActionHooks = {}) {
  const { texts } = useI18n()
  const t = texts.routines
  const client = useQueryClient()
  const lock = useRef(false)
  const [busy, setBusy] = useState(false)
  const [outcome, setOutcome] = useState<Outcome>()
  const seenOpen = useRef(new Set<string>()), started = useRef(new Set<string>())
  useEffect(() => {
    if (!rows) return
    const open = new Set<string>(), ended = new Set<string>()
    for (const row of rows) if (row.last_run) (isOpenRun(row.last_run) ? open : ended).add(row.last_run.id)
    // A run this page queued counts as ended only once the list says so by its id: a list that
    // was read before the run existed does not show it at all.
    const finished = [...seenOpen.current].some(id => !open.has(id)) || [...started.current].some(id => ended.has(id))
    for (const id of [...started.current]) if (open.has(id) || ended.has(id)) started.current.delete(id)
    seenOpen.current = open
    if (finished) void client.invalidateQueries({ queryKey: ['conversations'] })
  }, [client, rows])
  const refresh = () => client.invalidateQueries({ queryKey: ['routines'] })
  const run = async (action: () => Promise<RoutineOut | undefined>, success: string) => {
    if (lock.current) return
    lock.current = true; setBusy(true); setOutcome(undefined)
    try {
      // Awaited first: an optional call would skip its arguments, and so the action, without a listener.
      const changed = await action()
      onChanged?.(changed)
      setOutcome({ tone: 'success', text: success })
    } catch (cause) {
      if (!onError?.(cause)) setOutcome({ tone: 'danger', text: routineError(texts, codeOf(cause), t.actionError) })
    } finally {
      lock.current = false; setBusy(false); void refresh()
    }
  }
  return {
    busy, outcome, clear: () => setOutcome(undefined),
    toggle: (row: RoutineOut) => run(() => row.is_active
      ? unwrap(routinePause({ path: { routine_id: row.id }, throwOnError: true }))
      : unwrap(routineResume({ path: { routine_id: row.id }, body: { expected_version: row.version }, throwOnError: true })),
    row.is_active ? t.pausedDone : t.resumedDone),
    runNow: (row: RoutineOut) => run(async () => {
      const queued = await unwrap(routineRunNow({ path: { routine_id: row.id }, throwOnError: true }))
      started.current.add(queued.id)
      // The answer is the routine's open run. Showing it at once keeps the list polling until the
      // run ends even when the read that follows fails, as that read would be the first to show it.
      if (isOpenRun(queued)) {
        const { queryKey } = routinesQuery()
        await client.cancelQueries({ queryKey, exact: true })
        client.setQueryData<RoutineOut[]>(queryKey, current => current?.map(item => item.id === row.id ? { ...item, last_run: queued } : item))
      }
      return undefined
    }, t.queued),
  }
}

function RunLine({ row }: { row: RoutineOut }) {
  const { texts, locale } = useI18n()
  const t = texts.routines
  const run = row.last_run
  if (!run) return <small>{t.never}</small>
  const when = plannedTime(run.finished_at ?? run.planned_at, row.timezone, locale)
  const errors: Record<string, string> = t.runErrors
  const reason = run.status === 'failed' || run.status === 'skipped' ? errors[run.error_code] ?? (run.status === 'failed' ? t.runFailed : undefined) : undefined
  return <small>{t.lastRun(t.runStatus[run.status], when)}{reason && <> · {reason}</>}{run.conversation_id && <> · <Link className="le-link" to="/chat/$conversationId" params={{ conversationId: run.conversation_id }}>{t.openConversation}</Link></>}</small>
}

export function Routines() {
  const { texts, locale } = useI18n()
  const t = texts.routines
  const query = useQuery(routinesQuery())
  // The list polls while a run is open (`routinesQuery`); the actions follow the runs it shows.
  const actions = useRoutineActions(query.data)
  return <section className="le-prompts le-routines">
    <div className="le-prompt-actions"><h2 className="heading">{t.title}</h2><Link className="le-btn le-btn--primary" to="/settings/routines/new">{t.add}</Link></div>
    <p className="le-hint">{t.description}</p>
    {actions.outcome && <Notice tone={actions.outcome.tone}>{actions.outcome.text}</Notice>}
    {query.isPending && <><p role="status">{t.loading}</p>{[0, 1].map(i => <div className="le-prompt-placeholder" key={i} aria-hidden="true" />)}</>}
    {query.isError && <Notice tone="danger" action={{ label: texts.chat.retry, onClick: () => { void query.refetch() } }}>{t.error}</Notice>}
    {query.data?.length === 0 && <p>{t.empty}</p>}
    {query.data?.map(row => <div className="le-prompt-row le-routine-row" key={row.id}>
      <strong>{row.name}</strong>
      <span className="le-routine-schedule">{scheduleSummary(texts, locale, row.start_local, row.rrule)} · {row.timezone}</span>
      <small>{row.is_active ? row.next_run_at ? t.nextRun(plannedTime(row.next_run_at, row.timezone, locale)) : t.noNextRun : t.paused}</small>
      <RunLine row={row} />
      <div className="le-prompt-actions">
        <Link className="le-btn le-btn--secondary" to="/settings/routines/$routineId" params={{ routineId: row.id }}>{t.edit}</Link>
        <Button variant="secondary" disabled={actions.busy} onClick={() => { void actions.toggle(row) }}>{row.is_active ? t.pause : t.resume}</Button>
        <Button variant="secondary" disabled={actions.busy} onClick={() => { void actions.runNow(row) }}>{t.runNow}</Button>
      </div>
    </div>)}
  </section>
}

type Draft = {
  name: string
  prompt: string
  skillId: string | null
  accounts: string[] | null
  calendars: string[] | null
  taskSource: RoutineOut['task_source']
  taskAccount: string | null
  // `null`: a stored rule the editor cannot show; it is kept as it is.
  schedule: ScheduleForm | null
  timezone: string
}

const draftOf = (row?: RoutineOut): Draft => row
  ? { name: row.name, prompt: row.prompt, skillId: row.skill_id, accounts: row.account_ids, calendars: row.calendar_source_ids,
      taskSource: row.task_source, taskAccount: row.task_source_account_id, schedule: formOf(row.start_local, row.rrule), timezone: row.timezone }
  : { name: '', prompt: '', skillId: null, accounts: null, calendars: null, taskSource: 'none', taskAccount: null, schedule: { ...defaultSchedule }, timezone: browserZone() }

const same = (a: string[] | null, b: string[] | null) => a === b || (a !== null && b !== null && a.length === b.length && [...a].sort().join('\n') === [...b].sort().join('\n'))

/** Whether two versions of a routine hold the same fields the editor shows; state and run data do not count. */
const sameContent = (a: RoutineOut, b: RoutineOut) => a.name === b.name && a.prompt === b.prompt && a.skill_id === b.skill_id
  && same(a.account_ids, b.account_ids) && same(a.calendar_source_ids, b.calendar_source_ids) && a.task_source === b.task_source
  && a.task_source_account_id === b.task_source_account_id && a.start_local === b.start_local && a.rrule === b.rrule && a.timezone === b.timezone

export function RoutineEditor({ id }: { id?: string }) {
  const { texts } = useI18n()
  const t = texts.routines
  const query = useQuery({ ...routinesQuery(), enabled: !!id })
  const [generation, setGeneration] = useState(0)
  const row = query.data?.find(item => item.id === id)
  if (id && !row) return <section className="le-prompts">{query.isPending ? <p role="status">{t.loading}</p> : <Notice tone="danger" action={{ label: t.reload, onClick: () => { void query.refetch() } }}>{query.isError ? t.error : t.unavailable}</Notice>}<Link to="/settings/routines">{t.back}</Link></section>
  return <RoutineForm key={`${id ?? 'new'}-${generation}`} initial={row} reload={async () => { const result = await query.refetch(); if (result.isError) throw result.error; setGeneration(n => n + 1) }} />
}

function RoutineForm({ initial, reload }: { initial?: RoutineOut; reload: () => Promise<void> }) {
  const { texts, locale } = useI18n()
  const t = texts.routines
  const navigate = useNavigate()
  const client = useQueryClient()
  const accountsList = useQuery(accountsQuery()), chatSettings = useQuery(chatSettingsQuery()), calendars = useQuery(calendarSourcesQuery()), skills = useQuery(skillsQuery())
  const [base, setBase] = useState(initial)
  const [draft, setDraft] = useState<Draft>(() => draftOf(initial))
  const [busy, setBusy] = useState(false), [error, setError] = useState<string>(), [conflict, setConflict] = useState(false)
  const [saved, setSaved] = useState(false), [deleting, setDeleting] = useState(false), [templated, setTemplated] = useState(false)
  const [templateMissing, setTemplateMissing] = useState<'off' | 'error'>()
  const lock = useRef(false)
  const outdated = (cause: unknown) => { const code = codeOf(cause); return code === 'routine_version_conflict' || code === 'routine_not_found' }
  const fail = (cause: unknown) => {
    setConflict(outdated(cause))
    setError(routineError(texts, codeOf(cause), t.saveError))
  }
  // The editor holds the routine it read, with its version. A resume that meets a newer version
  // fails like a save does, so it gets the same way out: the notice that loads the current
  // version. Without it every further try would send the same stale version. Any other failed
  // action keeps the hook's own notice.
  const rows = useQuery({ ...routinesQuery(), enabled: !!initial }).data
  const held = useRef(base)
  held.current = base
  const actions = useRoutineActions(rows, {
    // The answer carries the routine as it is now. The draft was made from the version the editor
    // held, so a routine that also changed elsewhere is not adopted: its version would let the
    // next save overwrite that change. It is a conflict like any save that meets a newer version.
    onChanged: row => {
      if (!row) return
      if (held.current && !sameContent(held.current, row)) { setConflict(true); setError(routineError(texts, 'routine_version_conflict', t.saveError)); return }
      setBase(row)
    },
    onError: cause => { if (!outdated(cause)) return false; fail(cause); return true },
  })
  const set = (change: Partial<Draft>) => { setDraft(current => ({ ...current, ...change })); setSaved(false); setTemplated(false); setTemplateMissing(undefined) }

  const granted = new Set(chatSettings.data?.account_ids ?? [])
  const accountOptions = (accountsList.data ?? []).filter(account => granted.has(account.id))
  const calendarOptions = (calendars.data ?? []).filter(source => source.chat_access === 'writable' || source.chat_access === 'read_only')
  const skillOptions = (skills.data ?? []).filter(skill => skill.status === 'active' && !isSkillCreator(skill) || skill.id === draft.skillId)
  const chosenSkill = skills.data?.find(skill => skill.id === draft.skillId)

  const startLocal = draft.schedule ? startOf(draft.schedule, base?.start_local, draft.timezone) : base?.start_local ?? ''
  const rrule = draft.schedule ? ruleOf(draft.schedule) : base?.rrule ?? ''
  const scheduleOk = draft.schedule ? validForm(draft.schedule) : base !== undefined
  const zoneOk = draft.timezone.trim().length > 0 && draft.timezone.length <= 64
  const preview = useQuery({ ...routinePreviewQuery({ start_local: startLocal, timezone: draft.timezone.trim(), rrule }), enabled: scheduleOk && zoneOk })
  // No account is a selection too: a routine for tasks or calendars reads no mail, and with an
  // empty chat grant it is the only kind there is. The editor says what it means and saves it.
  const noAccounts = draft.accounts !== null && draft.accounts.length === 0
  const valid = draft.name.trim().length > 0 && draft.prompt.trim().length > 0 && scheduleOk && zoneOk
  const dirty = !base || draft.name !== base.name || draft.prompt !== base.prompt || draft.skillId !== base.skill_id || !same(draft.accounts, base.account_ids)
    || !same(draft.calendars, base.calendar_source_ids) || draft.taskSource !== base.task_source || draft.taskAccount !== base.task_source_account_id
    || startLocal !== base.start_local || rrule !== base.rrule || draft.timezone.trim() !== base.timezone

  const finish =() => { void client.invalidateQueries({ queryKey: ['routines'] }) }

  const save = async () => {
    // A conflict stays until the current version is loaded: the draft belongs to an older one.
    if (lock.current || !valid || conflict) return
    lock.current = true; setBusy(true); setError(undefined); setSaved(false)
    const fields = {
      name: draft.name.trim(), prompt: draft.prompt.trim(), skill_id: draft.skillId, account_ids: draft.accounts, calendar_source_ids: draft.calendars,
      task_source: draft.taskSource, task_source_account_id: draft.taskSource === 'account' ? draft.taskAccount : null,
      start_local: startLocal, timezone: draft.timezone.trim(), rrule,
    } satisfies RoutineCreateIn
    try {
      if (base) {
        // Only what changed, so a routine can be renamed after one of its accounts lost the chat grant.
        const body: RoutineUpdateIn = { expected_version: base.version }
        if (fields.name !== base.name) body.name = fields.name
        if (fields.prompt !== base.prompt) body.prompt = fields.prompt
        if (fields.skill_id !== base.skill_id) body.skill_id = fields.skill_id
        if (!same(fields.account_ids, base.account_ids)) body.account_ids = fields.account_ids
        if (!same(fields.calendar_source_ids, base.calendar_source_ids)) body.calendar_source_ids = fields.calendar_source_ids
        if (fields.task_source !== base.task_source) body.task_source = fields.task_source
        if (fields.task_source_account_id !== base.task_source_account_id) body.task_source_account_id = fields.task_source_account_id
        if (fields.start_local !== base.start_local) body.start_local = fields.start_local
        if (fields.timezone !== base.timezone) body.timezone = fields.timezone
        if (fields.rrule !== base.rrule) body.rrule = fields.rrule
        setBase(await unwrap(routineUpdate({ path: { routine_id: base.id }, body, throwOnError: true })))
        setSaved(true); finish()
      } else {
        await unwrap(routineCreate({ body: fields, throwOnError: true }))
        finish()
        await navigate({ to: '/settings/routines' })
      }
    } catch (cause) { fail(cause) } finally { lock.current = false; setBusy(false) }
  }
  const remove = async () => {
    if (lock.current || !base) return
    lock.current = true; setBusy(true); setError(undefined)
    try {
      const result = await routineDelete({ path: { routine_id: base.id }, body: { expected_version: base.version } })
      if (!result.response?.ok) throw result.error
      finish()
      await navigate({ to: '/settings/routines' })
    } catch (cause) { fail(cause); setDeleting(false) } finally { lock.current = false; setBusy(false) }
  }
  // The briefing template is the built-in skill plus the tasks its prompt asks about. Without the
  // skill there is no briefing, so nothing is filled in and the reason is said instead.
  const briefingName = texts.skills.builtin.daily_briefing.name
  const applyTemplate = () => {
    const briefing = skills.data?.find(skill => skill.origin === 'builtin' && skill.slug === 'daily_briefing' && skill.status === 'active')
    setSaved(false)
    if (!briefing) { setTemplated(false); setTemplateMissing(skills.data ? 'off' : 'error'); return }
    setDraft(current => ({ ...current, name: t.templateName, prompt: t.templatePrompt, skillId: briefing.id, taskSource: 'all', taskAccount: null, schedule: { ...defaultSchedule } }))
    setTemplateMissing(undefined); setTemplated(true)
  }

  const form = draft.schedule
  const freq = (frequency: Frequency) => set({ schedule: { ...(form ?? defaultSchedule), frequency } })
  const toggleDay = (day: Day) => form && set({ schedule: { ...form, days: form.days.includes(day) ? form.days.filter(item => item !== day) : [...form.days, day] } })
  // Only the chosen entry changes. A saved account or calendar that is not offered right now (a
  // paused calendar, an account without the chat grant) stays in the selection, so it is read
  // again once it is back.
  const toggleId = (list: string[] | null, id: string) => {
    const current = list ?? []
    return current.includes(id) ? current.filter(item => item !== id) : [...current, id]
  }
  const keptCount = (list: string[] | null, options: { id: string }[] | undefined) => options ? (list ?? []).filter(id => !options.some(option => option.id === id)).length : 0
  const keptAccounts = keptCount(draft.accounts, accountsList.data && chatSettings.data ? accountOptions : undefined)
  const keptCalendars = keptCount(draft.calendars, calendars.data ? calendarOptions : undefined)
  const number = (value: string, max: number, fallback: number) => Math.min(max, Math.max(1, Math.floor(Number(value)) || fallback))
  const taskItems = (['none', 'all', 'unlinked'] as const).map(source => ({ label: t.taskSources[source], checked: draft.taskSource === source, onSelect: () => set({ taskSource: source, taskAccount: null }) }))
  if (base?.task_source === 'account') taskItems.push({ label: t.taskSources.account, checked: draft.taskSource === 'account', onSelect: () => set({ taskSource: 'account', taskAccount: base.task_source_account_id }) })

  return <form className="le-prompts le-routine-form" onSubmit={event => { event.preventDefault(); void save() }}>
    <h2 className="heading">{base ? t.editTitle : t.newTitle}</h2>
    {/* The template needs the skill list: the button waits for the first load and for a retry. */}
    {!base && <div className="le-prompt-actions"><Button variant="secondary" disabled={busy || (skills.isFetching && !skills.data)} onClick={applyTemplate}>{t.template}</Button></div>}
    {templated && <Notice tone="info">{t.templateApplied(briefingName)}</Notice>}
    {templateMissing === 'off' && <Notice tone="danger">{t.templateSkillOff(briefingName)}</Notice>}
    {templateMissing === 'error' && <Notice tone="danger" action={{ label: texts.chat.retry, onClick: () => { setTemplateMissing(undefined); void skills.refetch() } }}>{t.templateSkillError(briefingName)}</Notice>}
    <TextField label={t.name} value={draft.name} maxLength={NAME_MAX} required disabled={busy} onChange={event => set({ name: event.target.value })} />
    <TextField multiline rows={6} label={t.prompt} value={draft.prompt} maxLength={PROMPT_MAX} required disabled={busy} onChange={event => set({ prompt: event.target.value })}
      hint={`${t.promptHint} ${t.count(Array.from(draft.prompt).length, PROMPT_MAX)}`} />

    <div className="le-field"><span className="le-label" id="routine-frequency">{t.schedule}</span>
      {form ? <>
        <div className="le-routine-chips" role="group" aria-labelledby="routine-frequency">
          {(['daily', 'weekdays', 'weekly', 'monthly', 'hourly'] as const).map(frequency => <Chip key={frequency} pressed={form.frequency === frequency} disabled={busy} onClick={() => freq(frequency)}>{t.frequencies[frequency]}</Chip>)}
        </div>
        {form.frequency !== 'hourly' && <TextField type="time" label={t.time} value={form.time} required disabled={busy} onChange={event => set({ schedule: { ...form, time: event.target.value } })} />}
        {form.frequency === 'weekly' && <div className="le-field"><span className="le-label" id="routine-days">{t.days}</span>
          <div className="le-routine-chips" role="group" aria-labelledby="routine-days">{DAYS.map(day => <Chip key={day} pressed={form.days.includes(day)} aria-label={t.weekdayLong[day]} disabled={busy} onClick={() => toggleDay(day)}>{t.weekdayShort[day]}</Chip>)}</div></div>}
        {form.frequency === 'monthly' && <TextField type="number" label={t.monthDay} min={1} max={MAX_MONTH_DAY} value={form.monthDay} disabled={busy} onChange={event => set({ schedule: { ...form, monthDay: number(event.target.value, MAX_MONTH_DAY, 1) } })} />}
        {form.frequency === 'hourly' && <>
          <TextField type="number" label={t.hours} min={1} max={MAX_HOURS} value={form.hours} disabled={busy} onChange={event => set({ schedule: { ...form, hours: number(event.target.value, MAX_HOURS, 1) } })} />
          <TextField type="time" label={t.time} value={form.time} required disabled={busy} onChange={event => set({ schedule: { ...form, time: event.target.value } })} />
        </>}
      </> : <>
        <p>{base ? scheduleSummary(texts, locale, base.start_local, base.rrule) : ''}</p>
        <Notice tone="info" action={{ label: t.resetSchedule, onClick: () => set({ schedule: { ...defaultSchedule } }) }}>{t.customSchedule}</Notice>
      </>}
    </div>
    <TextField label={t.timezone} value={draft.timezone} hint={t.timezoneHint} required disabled={busy} maxLength={64} autoCapitalize="none" autoCorrect="off" spellCheck={false}
      onChange={event => set({ timezone: event.target.value })} />
    {scheduleOk && zoneOk && <div className="le-field" aria-live="polite"><span className="le-label">{t.preview}</span>
      {preview.isPending && <span className="le-hint">{t.previewLoading}</span>}
      {preview.isError && <span className="le-error">{t.previewError}</span>}
      {preview.data && (preview.data.times.length === 0 ? <span className="le-hint">{t.previewEmpty}</span>
        : <ul className="le-routine-preview">{preview.data.times.map(time => <li key={time}>{plannedTime(time, draft.timezone.trim(), locale)}</li>)}</ul>)}
    </div>}

    <div className="le-field"><span className="le-label" id="routine-accounts">{t.accounts}</span>
      <Switch checked={draft.accounts === null} label={t.allAccounts} disabled={busy} onChange={all => set({ accounts: all ? null : accountOptions.map(account => account.id) })} />
      {draft.accounts !== null && <div className="le-routine-chips" role="group" aria-labelledby="routine-accounts">
        {accountOptions.map(account => <Chip key={account.id} pressed={draft.accounts?.includes(account.id)} disabled={busy}
          onClick={() => set({ accounts: toggleId(draft.accounts, account.id) })}>{account.display_name || account.email_address}</Chip>)}
      </div>}
      {keptAccounts > 0 && <span className="le-hint">{t.accountsKept(keptAccounts)}</span>}
      {noAccounts && <span className="le-hint">{t.accountsNone}</span>}
    </div>
    <div className="le-field"><span className="le-label" id="routine-calendars">{t.calendars}</span>
      <Switch checked={draft.calendars === null} label={t.allCalendars} disabled={busy} onChange={all => set({ calendars: all ? null : calendarOptions.map(source => source.id) })} />
      {draft.calendars !== null && <div className="le-routine-chips" role="group" aria-labelledby="routine-calendars">
        {calendarOptions.map(source => <Chip key={source.id} pressed={draft.calendars?.includes(source.id)} disabled={busy}
          onClick={() => set({ calendars: toggleId(draft.calendars, source.id) })}>{source.name}</Chip>)}
      </div>}
      {keptCalendars > 0 && <span className="le-hint">{t.calendarsKept(keptCalendars)}</span>}
    </div>
    <div className="le-field"><span className="le-label">{t.tasksLabel}</span>
      <Menu trigger={props => <Chip {...props} quiet disabled={busy} aria-label={`${t.tasksLabel}: ${t.taskSources[draft.taskSource]}`}>{t.taskSources[draft.taskSource]}</Chip>} items={taskItems} /></div>
    <div className="le-field"><span className="le-label">{t.skill}</span>
      <Menu trigger={props => <Chip {...props} quiet disabled={busy} aria-label={`${t.skill}: ${chosenSkill ? skillName(chosenSkill, texts) : t.noSkill}`}>{chosenSkill ? skillName(chosenSkill, texts) : t.noSkill}</Chip>}
        items={[{ label: t.noSkill, checked: draft.skillId === null, onSelect: () => set({ skillId: null }) }, ...skillOptions.map(skill => ({ label: skillName(skill, texts), checked: skill.id === draft.skillId, onSelect: () => set({ skillId: skill.id }) }))]} />
      <span className="le-hint">{t.skillDescription}</span></div>

    {saved && <Notice tone="success">{t.saved}</Notice>}
    {actions.outcome && <Notice tone={actions.outcome.tone}>{actions.outcome.text}</Notice>}
    {error && <Notice tone="danger" action={conflict ? { label: t.reload, onClick: () => { void reload().catch(() => setError(t.error)) } } : undefined}>{error}</Notice>}
    <div className="le-prompt-actions">
      <Button type="submit" variant="primary" disabled={busy || conflict || !valid || !dirty}>{t.save}</Button>
      <Link className="le-btn le-btn--secondary" to="/settings/routines">{t.back}</Link>
      {base && <>
        <Button variant="secondary" disabled={busy || actions.busy || conflict} onClick={() => { void actions.toggle(base) }}>{base.is_active ? t.pause : t.resume}</Button>
        <Button variant="secondary" disabled={busy || actions.busy || conflict} onClick={() => { void actions.runNow(base) }}>{t.runNow}</Button>
        <Button variant="danger" disabled={busy || conflict} onClick={() => setDeleting(true)}>{t.remove}</Button>
      </>}
    </div>
    {deleting && base && <PreferenceDialog title={t.removeTitle(base.name)} close={() => { if (!busy) setDeleting(false) }}>
      <p>{t.removeDescription}</p>
      <div className="le-dialog-actions"><Button variant="secondary" disabled={busy} onClick={() => setDeleting(false)}>{t.cancel}</Button><Button variant="danger" disabled={busy} onClick={() => { void remove() }}>{t.remove}</Button></div>
    </PreferenceDialog>}
  </form>
}
