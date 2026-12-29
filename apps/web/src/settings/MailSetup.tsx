// i18n-exempt: API keys and CSS classes.
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { useId, useRef, useState } from 'react'
import { mailFolderCreate, mailRuleCreate, mailSetupGet, mailSetupTopics } from '../api/generated/sdk.gen'
import type { RuleIn, SetupDestination, SetupRule, SetupTarget, SetupTopic } from '../api/generated/types.gen'
import { errorCode, unwrap } from '../api/unwrap'
import { Button, Checkbox, Notice, TextField } from '../ds'
import { useI18n } from '../i18n/I18n'
import { personalizationQuery } from './preferenceQueries'
import { SetupAutomations } from './SetupAutomations'
import { SetupPreferences } from './SetupPreferences'

type Failure = 'invalidName' | 'duplicate' | 'rejected' | 'missingTarget' | 'unknown'
type Outcome = { id: string; name: string } | { error: Failure }
type Draft<T> = T & { editedName: string; selected: boolean; outcome?: Outcome }
type Selection = { destinations: Draft<SetupDestination>[]; rules: Draft<SetupRule>[] }
type TopicDraft = Draft<SetupTopic> & { destination?: { id: string; name: string } }
type FilingDrafts = { counted?: Selection; topics?: TopicDraft[] }

const draft = <T extends { name: string }>(entry: T): Draft<T> => ({ ...entry, editedName: entry.name, selected: false })
const targetKey = (target: Pick<SetupTarget, 'kind' | 'name'>) => JSON.stringify([target.kind, target.name])
const ruleKey = (rule: SetupRule) => JSON.stringify([rule.condition, rule.value])
const done = ({ outcome }: { outcome?: Outcome }) => outcome && ('id' in outcome || outcome.error === 'unknown')

function overlapsFolderRule(rule: SetupRule, topic: SetupTopic) {
  if (rule.target.kind !== 'folder' || topic.target.kind !== 'folder') return false
  const value = rule.value.toLowerCase()
  return topic.senders.some(address => rule.condition === 'sender_address'
    ? address.toLowerCase() === value
    : rule.condition === 'sender_domain' && address.toLowerCase().split('@').at(-1) === value)
}

function destinationAction(kind: SetupTarget['kind'], id: string) {
  return kind === 'folder' ? { folder_id: id } : { label_ids: [id] }
}

function ruleInput(rule: Draft<SetupRule>, targetId: string): RuleIn {
  const condition = rule.condition === 'newsletter' ? { newsletter: true } : { [rule.condition]: [rule.value] }
  return { name: rule.editedName.trim(), ...condition, ...destinationAction(rule.target.kind, targetId) }
}

async function createEntry(name: string, send: () => Promise<{ data?: { id?: string }; response?: Response; error?: unknown }>): Promise<Outcome> {
  if (!name.trim()) return { error: 'invalidName' }
  try {
    const { data, response, error } = await send()
    if (data?.id) return { id: data.id, name: name.trim() }
    if (errorCode(error) === 'folder_exists') return { error: 'duplicate' }
    if (errorCode(error) === 'folder_invalid') return { error: 'invalidName' }
    if (response && response.status >= 400 && response.status < 500) return { error: 'rejected' }
  } catch {
    // A lost response can follow a successful write. Reanalyse before submitting it again.
  }
  return { error: 'unknown' }
}

export function MailSetup() {
  const { texts, locale } = useI18n(), t = texts.mailSetup, p = texts.preferences
  const client = useQueryClient()
  const queryKey = ['mail-setup-accounts']
  const overview = useQuery({
    queryKey, gcTime: 0,
    queryFn: ({ signal }) => unwrap(mailSetupGet({ signal, throwOnError: true })),
  })
  const [selection, setSelection] = useState<Selection>()
  const [topics, setTopics] = useState<TopicDraft[]>()
  const settings = useQuery(personalizationQuery())
  const recipient = settings.data?.personalization?.recipient
  const to = recipient?.origin ? p.recipientServer(recipient.origin) : recipient?.id === 'mistral' ? p.recipientMistral : undefined
  const transferNotice = useId()
  // Keep the link to any renamed destination for another analysis during this visit.
  const createdTargets = useRef(new Map<string, { id: string; name: string }>())
  const topicTargets = useRef(new Map<string, { id: string; name: string }>())
  const busy = useRef(false)
  const analysis = useMutation({
    gcTime: 0,
    mutationFn: () => unwrap(mailSetupGet({ query: { analyse: true }, throwOnError: true })),
    onSuccess: ({ accounts, destinations, rules }) => {
      client.setQueryData(queryKey, { accounts, destinations: [], rules: [] })
      setSelection({
        destinations: destinations.filter(entry => !createdTargets.current.has(targetKey(entry))).map(draft),
        rules: rules.map(rule => {
          const created = !rule.target.existing_id && createdTargets.current.get(targetKey(rule.target))
          return draft(created ? { ...rule, target: { ...rule.target, name: created.name, existing_id: created.id } } : rule)
        }),
      })
    },
    onSettled: () => { busy.current = false },
  })
  const topicAnalysis = useMutation({
    gcTime: 0, retry: false,
    mutationFn: (id: string) => unwrap(mailSetupTopics({ body: { recipient: id, locale }, throwOnError: true })),
    onSuccess: result => setTopics(result.topics.map(entry => ({
      ...draft(entry),
      destination: entry.target.existing_id
        ? { id: entry.target.existing_id, name: entry.target.name }
        : topicTargets.current.get(targetKey(entry.target)),
    }))),
    onError: () => { void settings.refetch() },
    onSettled: () => { busy.current = false },
  })
  const create = useMutation({
    gcTime: 0, retry: false,
    mutationFn: async (current: FilingDrafts): Promise<FilingDrafts> => {
      const destinations: Selection['destinations'] = []
      for (const entry of current.counted?.destinations ?? []) {
        if (!entry.selected || done(entry)) { destinations.push(entry); continue }
        const outcome = await createEntry(entry.editedName, () => mailFolderCreate({ body: { name: entry.editedName.trim(), kind: entry.kind } }))
        if ('id' in outcome) createdTargets.current.set(targetKey(entry), outcome)
        destinations.push({ ...entry, outcome })
      }
      const rules: Selection['rules'] = []
      for (const entry of current.counted?.rules ?? []) {
        if (!entry.selected || done(entry)) { rules.push(entry); continue }
        const target = destinations.find(destination => targetKey(destination) === targetKey(entry.target))?.outcome
        const targetId = entry.target.existing_id || (target && 'id' in target ? target.id : undefined)
        const outcome = targetId
          ? await createEntry(entry.editedName, () => mailRuleCreate({ body: ruleInput(entry, targetId) }))
          : { error: 'missingTarget' as const }
        rules.push({ ...entry, outcome })
      }
      const topics: TopicDraft[] = []
      for (const entry of current.topics ?? []) {
        if (!entry.selected || done(entry)) { topics.push(entry); continue }
        const name = entry.editedName.trim()
        const kind = entry.target.kind
        const countedTarget = destinations.find(row => row.kind === kind && row.outcome && 'id' in row.outcome &&
          row.outcome.name.toLowerCase() === name.toLowerCase())?.outcome
        const destination = entry.destination ?? (countedTarget && 'id' in countedTarget ? countedTarget : undefined)
          ?? await createEntry(name, () => mailFolderCreate({ body: { name, kind } }))
        if ('error' in destination) { topics.push({ ...entry, outcome: destination }); continue }
        if (!entry.target.existing_id) topicTargets.current.set(targetKey(entry.target), destination)
        const outcome = await createEntry(name, () => mailRuleCreate({ body: {
          name, sender_address: entry.senders, ...destinationAction(kind, destination.id),
        } }))
        topics.push({ ...entry, destination, outcome })
      }
      return {
        counted: current.counted && { destinations, rules },
        topics: current.topics && topics,
      }
    },
    onSuccess: result => {
      setSelection(result.counted)
      setTopics(result.topics)
      void client.invalidateQueries({ queryKey: ['mail-folders'] })
      void client.invalidateQueries({ queryKey: ['mail-rules'] })
    },
    onSettled: () => { busy.current = false },
  })
  const analysed = selection !== undefined
  const entries = [...(selection?.destinations ?? []), ...(selection?.rules ?? [])]
  const locked = analysis.isPending || create.isPending || topicAnalysis.isPending
  const accounts = overview.data?.accounts
  const hasMail = accounts?.some(account => account.count > 0)
  const ruleConflict = (rule: SetupRule) => topics?.some(topic => (topic.selected || done(topic)) && overlapsFolderRule(rule, topic))
  const topicConflict = (topic: SetupTopic) => selection?.rules.some(rule => (rule.selected || done(rule)) && overlapsFolderRule(rule, topic))
  const canCreate = entries.some(entry => entry.selected && !done(entry) && (!('condition' in entry) || !ruleConflict(entry))) ||
    topics?.some(entry => entry.selected && !done(entry) && !topicConflict(entry))
  const chooseDestination = (entry: SetupDestination, selected: boolean) => {
    if (!selection) return
    const key = targetKey(entry)
    setSelection({
      destinations: selection.destinations.map(row => targetKey(row) === key ? { ...row, selected } : row),
      rules: selection.rules.map(rule => !selected && !rule.target.existing_id && targetKey(rule.target) === key && !done(rule)
        ? { ...rule, selected: false } : rule),
    })
  }
  const chooseRule = (entry: SetupRule, selected: boolean) => {
    if (!selection) return
    setSelection({
      destinations: selection.destinations.map(row => selected && !entry.target.existing_id && targetKey(row) === targetKey(entry.target)
        ? { ...row, selected: true } : row),
      rules: selection.rules.map(row => ruleKey(row) === ruleKey(entry) ? { ...row, selected } : row),
    })
  }
  const rename = (entry: SetupDestination | SetupRule, editedName: string) => {
    if (!selection) return
    setSelection('condition' in entry
      ? { ...selection, rules: selection.rules.map(row => ruleKey(row) === ruleKey(entry) ? { ...row, editedName, outcome: undefined } : row) }
      : { ...selection, destinations: selection.destinations.map(row => targetKey(row) === targetKey(entry) ? { ...row, editedName, outcome: undefined } : row) })
  }
  const editTopic = (entry: TopicDraft, patch: Partial<Pick<TopicDraft, 'selected' | 'editedName' | 'outcome'>>) =>
    setTopics(rows => rows?.map(row => targetKey(row.target) === targetKey(entry.target) ? { ...row, ...patch } : row))
  const showResults = analysed && !analysis.isError

  return <><section className="le-prompts">
    <h2 className="heading">{t.accounts}</h2>
    <p>{t.intro}</p>
    {overview.isPending && <p role="status">{t.loading}</p>}
    {overview.isError && <Notice tone="danger" action={{ label: texts.chat.retry, onClick: () => { void overview.refetch() } }}>{t.loadError}</Notice>}
    {accounts?.length === 0 && <p>{t.noAccounts}</p>}
    {!!accounts?.length && <ul className="le-setup-list">
      {accounts.map(account => <li key={account.id}>{t.member(account.name, t.count(account.count))}</li>)}
    </ul>}
    {!!accounts?.length && !hasMail && <p>{t.noMail}</p>}
    <h2 className="heading">{t.suggestions}</h2>
    <div className="le-prompt-actions">
      <Button variant={entries.length || topics?.length ? 'secondary' : 'primary'} onClick={() => {
        if (busy.current) return
        busy.current = true
        setSelection(undefined)
        analysis.mutate()
      }} disabled={locked || !hasMail}>
        {analysis.isPending ? t.analysing : t.analyse}
      </Button>
    </div>
    {analysis.isPending && <p role="status" className="le-sr">{t.analysing}</p>}
    {analysis.isError && <Notice tone="danger">{t.analysisError}</Notice>}
    {(entries.length > 0 || !!topics?.length) && <p>{t.effect}</p>}
    {showResults && (entries.length === 0 ? <p role="status">{t.empty}</p> :
      <ul className="le-setup-list">
        {entries.map(entry => {
          const rule = 'condition' in entry ? entry : undefined
          const kind = 'kind' in entry ? texts.mailFiling[entry.kind] : t.rule
          const target = rule && selection.destinations.find(row => !rule.target.existing_id && targetKey(row) === targetKey(rule.target))
          const reason = 'reason' in entry ? t[entry.reason](t.count(entry.count), entry.name) : t[entry.condition](t.count(entry.count), entry.value)
          const result = entry.outcome
          const disabled = locked || Boolean(done(entry))
          return <li className="le-setup-entry" key={'kind' in entry ? targetKey(entry) : ruleKey(entry)}>
            <Checkbox aria-label={t.select(kind, entry.editedName)} checked={entry.selected}
              disabled={disabled || Boolean(rule && ruleConflict(rule))}
              onChange={event => 'kind' in entry ? chooseDestination(entry, event.target.checked) : chooseRule(entry, event.target.checked)}>
              {kind}
            </Checkbox>
            <TextField label={texts.mailFiling.name} aria-label={t.name(kind, entry.name)} value={entry.editedName} maxLength={120} disabled={disabled}
              onChange={event => rename(entry, event.target.value)} />
            <p className="le-hint">{reason}</p>
            {rule && ruleConflict(rule) && <p className="le-hint">{t.folderConflict}</p>}
            {rule && <p className="le-hint">{t.target(texts.mailFiling[rule.target.kind], target?.editedName ?? rule.target.name)}{target && !target.outcome && <> {t.targetRequired}</>}</p>}
            {result && ('id' in result
              ? <Notice tone="success">{t.created}</Notice>
              : <Notice tone="danger">{result.error === 'duplicate' ? texts.mailFiling.destinationExists : t[result.error]}</Notice>)}
          </li>
        })}
      </ul>
    )}
    {settings.isPending && <p role="status">{t.topicsLoadingRecipient}</p>}
    {settings.isError && <Notice tone="danger" action={{ label: texts.chat.retry, onClick: () => { void settings.refetch() } }}>{t.topicsUnknownRecipient}</Notice>}
    {settings.isSuccess && (!to ? <Notice tone="info">{t.topicsUnknownRecipient}</Notice> : <p id={transferNotice}>{t.topicsTransfer(to)}</p>)}
    <div className="le-prompt-actions">
      <Button variant="secondary" aria-describedby={settings.isSuccess && to ? transferNotice : undefined}
        disabled={locked || !to || !recipient || !hasMail || !settings.isSuccess} onClick={() => {
        if (busy.current || !to || !recipient) return
        busy.current = true
        setTopics(undefined)
        topicAnalysis.mutate(recipient.id)
      }}>{topicAnalysis.isPending ? t.topicsAnalysing : t.topicsAnalyse}</Button>
    </div>
    {topicAnalysis.isPending && <p role="status" className="le-sr">{t.topicsAnalysing}</p>}
    {topicAnalysis.isError && <Notice tone="danger">{t.topicsError}</Notice>}
    {topics?.length === 0 && <p role="status">{t.topicsEmpty}</p>}
    {!!topics?.length && <ul className="le-setup-list">
      {topics.map(entry => {
        const kind = texts.mailFiling[entry.target.kind]
        const conflict = topicConflict(entry)
        const disabled = locked || Boolean(done(entry))
        const result = entry.outcome
        return <li className="le-setup-entry" key={targetKey(entry.target)}>
          <Checkbox aria-label={t.topicSelect(entry.editedName)} checked={entry.selected}
            disabled={disabled || Boolean(conflict)} onChange={event => editTopic(entry, { selected: event.target.checked })}>
            {kind}
          </Checkbox>
          <TextField label={texts.mailFiling.name} aria-label={t.topicName(entry.name)} value={entry.editedName} maxLength={120}
            disabled={disabled} onChange={event => editTopic(entry, { editedName: event.target.value, outcome: undefined })} />
          <p className="le-hint">{entry.reason}</p>
          <p className="le-hint">{t.topicMatches(t.count(entry.count), entry.senders.join(', '))}</p>
          {entry.destination && <p className="le-hint">{t.target(kind, entry.destination.name)}</p>}
          {conflict && <p className="le-hint">{t.folderConflict}</p>}
          {result && ('id' in result
            ? <Notice tone="success">{t.created}</Notice>
            : <Notice tone="danger">{result.error === 'duplicate' ? texts.mailFiling.destinationExists : t[result.error]}</Notice>)}
        </li>
      })}
    </ul>}
    {(entries.length > 0 || !!topics?.length) && <div className="le-prompt-actions">
      <Button variant="primary" disabled={locked || !canCreate} onClick={() => {
        if (busy.current) return
        busy.current = true
        create.mutate({ counted: selection, topics })
      }}>{create.isPending ? t.creating : t.create}</Button>
    </div>}
  </section>
  <SetupPreferences accounts={accounts} />
  <SetupAutomations accounts={accounts} />
  </>
}
