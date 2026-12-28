// i18n-exempt: API keys, route paths, CSS classes and field limits.
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Link } from '@tanstack/react-router'
import { useRef, useState } from 'react'
import { mailSetupSkillsRoutines, routineCreate, skillCreate } from '../api/generated/sdk.gen'
import type {
  RoutineCreateIn,
  SetupAccount,
  SetupRoutineSuggestion,
  SetupSkillSuggestion,
  SkillCreateIn,
} from '../api/generated/types.gen'
import { skillToolsQuery } from '../api/queries'
import { errorCode, unwrap } from '../api/unwrap'
import { SKILL_CREATOR_SLUG } from '../chat/skill-selection'
import { Button, Checkbox, Chip, Notice, Tag, TextField } from '../ds'
import type { Catalogue } from '../i18n/catalogue'
import { useI18n } from '../i18n/I18n'
import { personalizationQuery } from './preferenceQueries'
import {
  DAYS,
  MAX_HOURS,
  MAX_MONTH_DAY,
  defaultSchedule,
  formOf,
  ruleOf,
  startOf,
  validForm,
  type Day,
  type Frequency,
  type ScheduleForm,
} from './routineSchedule'
import { scheduleSummary } from './routineText'
import './routines.css'

const SLUG_PATTERN = /^[a-z0-9][a-z0-9_-]{0,63}$/u
const RESERVED_SLUGS = new Set(['tools', SKILL_CREATOR_SLUG])
const browserZone = () => { try { return Intl.DateTimeFormat().resolvedOptions().timeZone || 'UTC' } catch { return 'UTC' } }

type SkillFailure = 'invalidName' | 'invalidSlug' | 'invalidDescription' | 'invalidInstructions' | 'nameTaken' | 'slugTaken' | 'quota' | 'rejected' | 'unknown'
type SkillOutcome = { id: string; name: string } | { error: SkillFailure }
type SkillDraft = SetupSkillSuggestion & { key: string; originalName: string; selected: boolean; outcome?: SkillOutcome }

type RoutineFailure = 'invalidName' | 'invalidPrompt' | 'invalidSchedule' | 'tooFrequent' | 'limit' | 'rejected' | 'unknown'
type RoutineOutcome = { id: string; name: string } | { error: RoutineFailure }
type RoutineDraft = SetupRoutineSuggestion & {
  key: string
  originalName: string
  schedule: ScheduleForm | null
  selected: boolean
  outcome?: RoutineOutcome
}

const isDone = (entry: { outcome?: SkillOutcome | RoutineOutcome }) =>
  Boolean(entry.outcome && ('id' in entry.outcome || entry.outcome.error === 'unknown'))

const toolName = (name: string, texts: Catalogue) => {
  const names = texts.skillProposal.toolNames
  return Object.hasOwn(names, name) ? names[name as keyof typeof names] : name
}

const numberInRange = (value: string, max: number, fallback: number) =>
  Math.min(max, Math.max(1, Math.floor(Number(value)) || fallback))

async function submitSkill(entry: SkillDraft): Promise<SkillOutcome> {
  const name = entry.name.trim()
  const slug = entry.slug.trim()
  const description = entry.description.trim()
  const instructions = entry.instructions.trim()
  if (!name) return { error: 'invalidName' }
  if (!SLUG_PATTERN.test(slug) || RESERVED_SLUGS.has(slug)) return { error: 'invalidSlug' }
  if (!description) return { error: 'invalidDescription' }
  if (!instructions) return { error: 'invalidInstructions' }
  const body: SkillCreateIn = {
    slug, name, description, instructions,
    workflow_steps: entry.workflow_steps,
    allowed_tools: entry.allowed_tools,
    status: 'active',
  }
  try {
    const { data, response, error } = await skillCreate({ body })
    if (data?.id) return { id: data.id, name }
    const code = errorCode(error)
    if (code === 'skill_name_conflict') return { error: 'nameTaken' }
    if (code === 'skill_conflict') return { error: 'slugTaken' }
    if (code === 'skill_quota') return { error: 'quota' }
    if (response && response.status >= 400 && response.status < 500) return { error: 'rejected' }
  } catch {
    // A lost response can follow a successful write. Check the skill list before submitting again.
  }
  return { error: 'unknown' }
}

async function submitRoutine(entry: RoutineDraft): Promise<RoutineOutcome> {
  const name = entry.name.trim()
  const prompt = entry.prompt.trim()
  const timezone = entry.timezone.trim()
  if (!name) return { error: 'invalidName' }
  if (!prompt) return { error: 'invalidPrompt' }
  const scheduleOk = entry.schedule ? validForm(entry.schedule) : true
  if (!scheduleOk || !timezone || timezone.length > 64) return { error: 'invalidSchedule' }
  const startLocal = entry.schedule ? startOf(entry.schedule, entry.start_local, timezone) : entry.start_local
  const rrule = entry.schedule ? ruleOf(entry.schedule) : entry.rrule
  const body: RoutineCreateIn = {
    name, prompt,
    skill_id: null,
    account_ids: null,
    calendar_source_ids: [],
    task_source: 'none',
    task_source_account_id: null,
    start_local: startLocal,
    timezone,
    rrule,
  }
  try {
    const { data, response, error } = await routineCreate({ body })
    if (data?.id) return { id: data.id, name }
    const code = errorCode(error)
    if (code === 'routine_limit') return { error: 'limit' }
    if (code === 'schedule_too_frequent') return { error: 'tooFrequent' }
    if (code === 'schedule_invalid') return { error: 'invalidSchedule' }
    if (response && response.status >= 400 && response.status < 500) return { error: 'rejected' }
  } catch {
    // A lost response can follow a successful write. Check the routines list before submitting again.
  }
  return { error: 'unknown' }
}

export function SetupAutomations({ accounts }: { accounts?: SetupAccount[] }) {
  const { texts, locale } = useI18n()
  const t = texts.mailSetupAutomations, p = texts.preferences, r = texts.routines
  const client = useQueryClient()
  const settings = useQuery(personalizationQuery())
  const recipient = settings.data?.personalization?.recipient
  const to = recipient?.origin ? p.recipientServer(recipient.origin) : recipient?.id === 'mistral' ? p.recipientMistral : undefined
  const [analysed, setAnalysed] = useState(false)
  const [skills, setSkills] = useState<SkillDraft[]>([])
  const [routines, setRoutines] = useState<RoutineDraft[]>([])
  const tools = useQuery({ ...skillToolsQuery(), enabled: skills.length > 0 })
  const toolKinds = new Map(tools.data?.map(tool => [tool.name, tool.kind]))
  const busy = useRef(false)

  const analysis = useMutation({
    gcTime: 0, retry: false,
    mutationFn: (id: string) => unwrap(mailSetupSkillsRoutines({
      body: { recipient: id, timezone: browserZone(), locale },
      throwOnError: true,
    })),
    onSuccess: result => {
      setSkills(result.skills.map(entry => ({
        ...entry, key: entry.slug, originalName: entry.name, selected: false,
      })))
      setRoutines(result.routines.map(entry => ({
        ...entry, key: entry.name, originalName: entry.name,
        schedule: formOf(entry.start_local, entry.rrule), selected: false,
      })))
      setAnalysed(true)
    },
    onError: () => { void settings.refetch() },
    onSettled: () => { busy.current = false },
  })

  const createSkills = useMutation({
    gcTime: 0, retry: false,
    mutationFn: async (current: SkillDraft[]) => {
      const next: SkillDraft[] = []
      for (const entry of current) {
        if (!entry.selected || isDone(entry)) { next.push(entry); continue }
        next.push({ ...entry, outcome: await submitSkill(entry) })
      }
      return next
    },
    onSuccess: result => {
      setSkills(result)
      void client.invalidateQueries({ queryKey: ['skills'] })
    },
    onSettled: () => { busy.current = false },
  })

  const createRoutines = useMutation({
    gcTime: 0, retry: false,
    mutationFn: async (current: RoutineDraft[]) => {
      const next: RoutineDraft[] = []
      for (const entry of current) {
        if (!entry.selected || isDone(entry)) { next.push(entry); continue }
        next.push({ ...entry, outcome: await submitRoutine(entry) })
      }
      return next
    },
    onSuccess: result => {
      setRoutines(result)
      void client.invalidateQueries({ queryKey: ['routines'] })
    },
    onSettled: () => { busy.current = false },
  })

  const locked = analysis.isPending || createSkills.isPending || createRoutines.isPending
  const hasMail = Boolean(accounts?.some(account => account.count > 0))
  const showResults = analysed && !analysis.isError
  const skippedSkills = analysis.data?.skipped_skills ?? 0
  const skippedRoutines = analysis.data?.skipped_routines ?? 0
  const allSkipped = skippedSkills + skippedRoutines > 0 && skills.length === 0 && routines.length === 0

  const editSkill = (key: string, patch: Partial<Pick<SkillDraft, 'selected' | 'name' | 'slug' | 'description' | 'instructions'>>) =>
    setSkills(current => current.map(row => row.key === key ? { ...row, ...patch, outcome: 'selected' in patch ? row.outcome : undefined } : row))

  const editRoutine = (key: string, patch: Partial<Pick<RoutineDraft, 'selected' | 'name' | 'prompt' | 'schedule' | 'timezone'>>) =>
    setRoutines(current => current.map(row => row.key === key ? { ...row, ...patch, outcome: 'selected' in patch ? row.outcome : undefined } : row))

  const toggleDay = (row: RoutineDraft, day: Day) => {
    if (!row.schedule) return
    const days = row.schedule.days.includes(day) ? row.schedule.days.filter(item => item !== day) : [...row.schedule.days, day]
    editRoutine(row.key, { schedule: { ...row.schedule, days } })
  }

  return <>
    <section className="le-prompts">
      <h2 className="heading">{texts.skillSettings.title}</h2>
      <p>{t.skillsIntro} <Link className="le-link" to="/settings/skills">{t.skillsSettings}</Link></p>
      {settings.isPending && <p role="status">{p.loading}</p>}
      {settings.isError && <Notice tone="danger" action={{ label: texts.chat.retry, onClick: () => { void settings.refetch() } }}>{p.error}</Notice>}
      {settings.isSuccess && (!to ? <Notice tone="info">{t.unknownRecipient}</Notice> : <p>{t.transfer(to)}</p>)}
      <div className="le-prompt-actions">
        <Button variant="secondary" disabled={locked || !to || !recipient || !hasMail || !settings.isSuccess}
          onClick={() => {
            if (busy.current || !to || !recipient) return
            busy.current = true
            setAnalysed(false)
            setSkills([])
            setRoutines([])
            analysis.mutate(recipient.id)
          }}>{analysis.isPending ? t.analysing : t.analyse}</Button>
      </div>
      {analysis.isPending && <p role="status" className="le-sr">{t.analysing}</p>}
      {analysis.isError && <Notice tone="danger">
        {errorCode(analysis.error) === 'mail_setup_suggestions_truncated' ? t.truncated : t.analysisError}
      </Notice>}
      {showResults && allSkipped && <p role="status">{t.allSkipped}</p>}
      {showResults && skippedSkills > 0 && <p role="status">{t.skippedSkills(skippedSkills)}</p>}
      {showResults && !skippedSkills && skills.length === 0 && <p role="status">{t.noSkills}</p>}
      {showResults && skills.length > 0 && <>
        <p>{t.skillsEffect}</p>
        <ul className="le-setup-list">
          {skills.map(entry => {
            const disabled = locked || isDone(entry)
            const result = entry.outcome
            return <li className="le-setup-entry" key={entry.key}>
              <Checkbox aria-label={t.selectSkill(entry.name || entry.originalName)} checked={entry.selected} disabled={disabled}
                onChange={event => editSkill(entry.key, { selected: event.target.checked })}>{t.skill}</Checkbox>
              <TextField label={t.name} aria-label={t.skillName(entry.originalName)} value={entry.name} maxLength={80} disabled={disabled}
                onChange={event => editSkill(entry.key, { name: event.target.value })} />
              <TextField label={t.command} aria-label={t.skillCommand(entry.originalName)} value={entry.slug} maxLength={64} disabled={disabled}
                autoCapitalize="none" autoComplete="off" spellCheck={false} hint={t.commandHint(entry.slug.trim() || '…')}
                onChange={event => editSkill(entry.key, { slug: event.target.value })} />
              <TextField multiline rows={2} label={t.description} aria-label={t.skillDescription(entry.originalName)} value={entry.description}
                maxLength={400} disabled={disabled} onChange={event => editSkill(entry.key, { description: event.target.value })} />
              <TextField multiline rows={6} label={t.instructions} aria-label={t.skillInstructions(entry.originalName)} value={entry.instructions}
                maxLength={8000} disabled={disabled} onChange={event => editSkill(entry.key, { instructions: event.target.value })} />
              <div className="le-setup-meta">
                <span className="le-label">{t.tools}</span>
                {entry.allowed_tools.length === 0 ? <p className="le-hint">{t.noTools}</p> : <ul className="le-setup-tools">
                  {entry.allowed_tools.map(name => {
                    const kind = toolKinds.get(name)
                    return <li key={name}><span>{toolName(name, texts)}</span>{kind && <Tag>{texts.skillProposal.kinds[kind]}</Tag>}</li>
                  })}
                </ul>}
              </div>
              {entry.workflow_steps.length > 0 && <div className="le-setup-meta">
                <span className="le-label">{t.steps}</span>
                <ol className="le-setup-steps">
                  {entry.workflow_steps.map(step => <li key={step.id}><strong>{step.title}</strong>{step.description ? `: ${step.description}` : null}</li>)}
                </ol>
              </div>}
              {result && ('id' in result
                ? <Notice tone="success">{t.created}</Notice>
                : <Notice tone="danger">{t[result.error]}</Notice>)}
            </li>
          })}
        </ul>
        <div className="le-prompt-actions">
          <Button variant="secondary" disabled={locked || !skills.some(entry => entry.selected && !isDone(entry))} onClick={() => {
            if (busy.current) return
            busy.current = true
            createSkills.mutate(skills)
          }}>{createSkills.isPending ? t.creatingSkills : t.createSkills}</Button>
        </div>
      </>}
    </section>

    <section className="le-prompts">
      <h2 className="heading">{r.title}</h2>
      <p>{t.routinesIntro} <Link className="le-link" to="/settings/routines">{t.routinesSettings}</Link></p>
      {!showResults && !analysis.isPending && <p className="le-hint">{t.routinesBeforeAnalysis}</p>}
      {showResults && skippedRoutines > 0 && <p role="status">{t.skippedRoutines(skippedRoutines)}</p>}
      {showResults && !skippedRoutines && routines.length === 0 && <p role="status">{t.noRoutines}</p>}
      {showResults && routines.length > 0 && <>
        <p>{t.routinesEffect}</p>
        <ul className="le-setup-list">
          {routines.map(entry => {
            const disabled = locked || isDone(entry)
            const result = entry.outcome
            const form = entry.schedule
            const currentStart = form ? startOf(form, entry.start_local, entry.timezone) : entry.start_local
            const currentRrule = form ? ruleOf(form) : entry.rrule
            return <li className="le-setup-entry" key={entry.key}>
              <Checkbox aria-label={t.selectRoutine(entry.name || entry.originalName)} checked={entry.selected} disabled={disabled}
                onChange={event => editRoutine(entry.key, { selected: event.target.checked })}>{t.routine}</Checkbox>
              <TextField label={t.name} aria-label={t.routineName(entry.originalName)} value={entry.name} maxLength={80} disabled={disabled}
                onChange={event => editRoutine(entry.key, { name: event.target.value })} />
              <TextField multiline rows={5} label={t.routineInstructions} aria-label={t.routinePrompt(entry.originalName)} value={entry.prompt}
                maxLength={4000} disabled={disabled} onChange={event => editRoutine(entry.key, { prompt: event.target.value })} />
              <div className="le-setup-meta">
                <span className="le-label">{r.schedule}</span>
                <p className="le-hint">{scheduleSummary(texts, locale, currentStart, currentRrule)} · {entry.timezone}</p>
                {form ? <>
                  <div className="le-routine-chips" role="group" aria-label={r.schedule}>
                    {(['daily', 'weekdays', 'weekly', 'monthly', 'hourly'] as const).map(frequency => (
                      <Chip key={frequency} pressed={form.frequency === frequency} disabled={disabled}
                        onClick={() => editRoutine(entry.key, { schedule: { ...form, frequency: frequency as Frequency } })}>
                        {r.frequencies[frequency]}
                      </Chip>
                    ))}
                  </div>
                  {form.frequency !== 'hourly' && <TextField type="time" label={r.time} aria-label={t.routineTime(entry.originalName)}
                    value={form.time} disabled={disabled} onChange={event => editRoutine(entry.key, { schedule: { ...form, time: event.target.value } })} />}
                  {form.frequency === 'weekly' && <div className="le-routine-chips" role="group" aria-label={r.days}>
                    {DAYS.map(day => <Chip key={day} pressed={form.days.includes(day)} aria-label={r.weekdayLong[day]} disabled={disabled}
                      onClick={() => toggleDay(entry, day)}>{r.weekdayShort[day]}</Chip>)}
                  </div>}
                  {form.frequency === 'monthly' && <TextField type="number" label={r.monthDay} aria-label={t.routineMonthDay(entry.originalName)}
                    min={1} max={MAX_MONTH_DAY} value={form.monthDay} disabled={disabled}
                    onChange={event => editRoutine(entry.key, { schedule: { ...form, monthDay: numberInRange(event.target.value, MAX_MONTH_DAY, 1) } })} />}
                  {form.frequency === 'hourly' && <>
                    <TextField type="number" label={r.hours} aria-label={t.routineHours(entry.originalName)}
                      min={1} max={MAX_HOURS} value={form.hours} disabled={disabled}
                      onChange={event => editRoutine(entry.key, { schedule: { ...form, hours: numberInRange(event.target.value, MAX_HOURS, 1) } })} />
                    <TextField type="time" label={r.time} aria-label={t.routineTime(entry.originalName)}
                      value={form.time} disabled={disabled} onChange={event => editRoutine(entry.key, { schedule: { ...form, time: event.target.value } })} />
                  </>}
                </> : <div className="le-prompt-actions">
                  <Button variant="secondary" disabled={disabled} onClick={() => editRoutine(entry.key, { schedule: { ...defaultSchedule } })}>
                    {r.resetSchedule}
                  </Button>
                </div>}
                <TextField label={r.timezone} aria-label={t.routineTimezone(entry.originalName)} value={entry.timezone}
                  maxLength={64} autoCapitalize="none" autoCorrect="off" spellCheck={false} disabled={disabled}
                  onChange={event => editRoutine(entry.key, { timezone: event.target.value })} />
              </div>
              {result && ('id' in result
                ? <Notice tone="success">{t.created}</Notice>
                : <Notice tone="danger">{t[result.error]}</Notice>)}
            </li>
          })}
        </ul>
        <div className="le-prompt-actions">
          <Button variant="secondary" disabled={locked || !routines.some(entry => entry.selected && !isDone(entry))} onClick={() => {
            if (busy.current) return
            busy.current = true
            createRoutines.mutate(routines)
          }}>{createRoutines.isPending ? t.creatingRoutines : t.createRoutines}</Button>
        </div>
      </>}
    </section>
  </>
}
