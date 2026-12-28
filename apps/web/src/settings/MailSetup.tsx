// i18n-exempt: API keys and CSS classes.
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { useRef, useState } from 'react'
import { mailFolderCreate, mailRuleCreate, mailSetupGet } from '../api/generated/sdk.gen'
import type { RuleIn, SetupDestination, SetupRule, SetupTarget } from '../api/generated/types.gen'
import { errorCode, unwrap } from '../api/unwrap'
import { Button, Checkbox, Notice, TextField } from '../ds'
import { useI18n } from '../i18n/I18n'
import { SetupAutomations } from './SetupAutomations'
import { SetupPreferences } from './SetupPreferences'

type Failure = 'invalidName' | 'duplicate' | 'rejected' | 'missingTarget' | 'unknown'
type Outcome = { id: string; name: string } | { error: Failure }
type Draft<T> = T & { editedName: string; selected: boolean; outcome?: Outcome }
type Selection = { destinations: Draft<SetupDestination>[]; rules: Draft<SetupRule>[] }

const draft = <T extends { name: string }>(entry: T): Draft<T> => ({ ...entry, editedName: entry.name, selected: false })
const targetKey = (target: Pick<SetupTarget, 'kind' | 'name'>) => JSON.stringify([target.kind, target.name])
const ruleKey = (rule: SetupRule) => JSON.stringify([rule.condition, rule.value])
const done = (entry: Draft<SetupDestination | SetupRule>) => entry.outcome && ('id' in entry.outcome || entry.outcome.error === 'unknown')

function ruleInput(rule: Draft<SetupRule>, targetId: string): RuleIn {
  const condition = rule.condition === 'newsletter' ? { newsletter: true } : { [rule.condition]: [rule.value] }
  const action = rule.target.kind === 'folder' ? { folder_id: targetId } : { label_ids: [targetId] }
  return { name: rule.editedName.trim(), ...condition, ...action }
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
  const { texts } = useI18n(), t = texts.mailSetup
  const client = useQueryClient()
  const queryKey = ['mail-setup-accounts']
  const overview = useQuery({
    queryKey, gcTime: 0,
    queryFn: ({ signal }) => unwrap(mailSetupGet({ signal, throwOnError: true })),
  })
  const [selection, setSelection] = useState<Selection>()
  // Keep the link to any renamed destination for another analysis during this visit.
  const createdTargets = useRef(new Map<string, { id: string; name: string }>())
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
  const create = useMutation({
    gcTime: 0,
    mutationFn: async (current: Selection): Promise<Selection> => {
      const destinations: Selection['destinations'] = []
      for (const entry of current.destinations) {
        if (!entry.selected || done(entry)) { destinations.push(entry); continue }
        const outcome = await createEntry(entry.editedName, () => mailFolderCreate({ body: { name: entry.editedName.trim(), kind: entry.kind } }))
        if ('id' in outcome) createdTargets.current.set(targetKey(entry), outcome)
        destinations.push({ ...entry, outcome })
      }
      const rules: Selection['rules'] = []
      for (const entry of current.rules) {
        if (!entry.selected || done(entry)) { rules.push(entry); continue }
        const target = destinations.find(destination => targetKey(destination) === targetKey(entry.target))?.outcome
        const targetId = entry.target.existing_id || (target && 'id' in target ? target.id : undefined)
        const outcome = targetId
          ? await createEntry(entry.editedName, () => mailRuleCreate({ body: ruleInput(entry, targetId) }))
          : { error: 'missingTarget' as const }
        rules.push({ ...entry, outcome })
      }
      return { destinations, rules }
    },
    onSuccess: result => {
      setSelection(result)
      void client.invalidateQueries({ queryKey: ['mail-folders'] })
      void client.invalidateQueries({ queryKey: ['mail-rules'] })
    },
    onSettled: () => { busy.current = false },
  })
  const analysed = selection !== undefined
  const entries = [...(selection?.destinations ?? []), ...(selection?.rules ?? [])]
  const locked = analysis.isPending || create.isPending
  const accounts = overview.data?.accounts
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
    {!!accounts?.length && !accounts.some(account => account.count > 0) && <p>{t.noMail}</p>}
    <h2 className="heading">{t.suggestions}</h2>
    <div className="le-prompt-actions">
      <Button variant={showResults && entries.length ? 'secondary' : 'primary'} onClick={() => {
        if (busy.current) return
        busy.current = true
        setSelection(undefined)
        analysis.mutate()
      }} disabled={locked || !accounts?.some(account => account.count > 0)}>
        {analysis.isPending ? t.analysing : t.analyse}
      </Button>
    </div>
    {analysis.isPending && <p role="status" className="le-sr">{t.analysing}</p>}
    {analysis.isError && <Notice tone="danger">{t.analysisError}</Notice>}
    {showResults && (entries.length === 0 ? <p role="status">{t.empty}</p> : <>
      <p>{t.effect}</p>
      <ul className="le-setup-list">
        {entries.map(entry => {
          const rule = 'condition' in entry ? entry : undefined
          const kind = 'kind' in entry ? texts.mailFiling[entry.kind] : t.rule
          const target = rule && selection.destinations.find(row => !rule.target.existing_id && targetKey(row) === targetKey(rule.target))
          const reason = 'reason' in entry ? t[entry.reason](t.count(entry.count), entry.name) : t[entry.condition](t.count(entry.count), entry.value)
          const result = entry.outcome
          const disabled = locked || Boolean(done(entry))
          return <li className="le-setup-entry" key={'kind' in entry ? targetKey(entry) : ruleKey(entry)}>
            <Checkbox aria-label={t.select(kind, entry.editedName)} checked={entry.selected} disabled={disabled}
              onChange={event => 'kind' in entry ? chooseDestination(entry, event.target.checked) : chooseRule(entry, event.target.checked)}>
              {kind}
            </Checkbox>
            <TextField label={texts.mailFiling.name} aria-label={t.name(kind, entry.name)} value={entry.editedName} maxLength={120} disabled={disabled}
              onChange={event => rename(entry, event.target.value)} />
            <p className="le-hint">{reason}</p>
            {rule && <p className="le-hint">{t.target(texts.mailFiling[rule.target.kind], target?.editedName ?? rule.target.name)}{target && !target.outcome && <> {t.targetRequired}</>}</p>}
            {result && ('id' in result
              ? <Notice tone="success">{t.created}</Notice>
              : <Notice tone="danger">{result.error === 'duplicate' ? texts.mailFiling.destinationExists : t[result.error]}</Notice>)}
          </li>
        })}
      </ul>
      <div className="le-prompt-actions">
        <Button variant="primary" disabled={locked || !entries.some(entry => entry.selected && !done(entry))} onClick={() => {
          if (busy.current) return
          busy.current = true
          create.mutate(selection)
        }}>{create.isPending ? t.creating : t.create}</Button>
      </div>
    </>)}
  </section>
  <SetupPreferences accounts={accounts} />
  <SetupAutomations accounts={accounts} />
  </>
}
