// i18n-exempt: API keys, route paths and CSS classes.
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Link } from '@tanstack/react-router'
import { useRef, useState } from 'react'
import { mailSetupPreferences, preferenceCreate } from '../api/generated/sdk.gen'
import type { PreferenceCreate, PreferenceOut, SentMailPreferences, SetupAccount } from '../api/generated/types.gen'
import { unwrap } from '../api/unwrap'
import { Button, Checkbox, Notice, TextField } from '../ds'
import { useI18n } from '../i18n/I18n'
import { personalizationQuery, preferencesQuery } from './preferenceQueries'

type Draft = PreferenceCreate & { scope: string; selected: boolean; sourceId?: string }
const slot = (entry: Pick<Draft, 'scope' | 'key'>) => JSON.stringify([entry.scope, entry.key])

export function SetupPreferences({ accounts }: { accounts?: SetupAccount[] }) {
  const { texts } = useI18n(), t = texts.mailSetupPreferences, p = texts.preferences
  const client = useQueryClient()
  const preferences = useQuery(preferencesQuery())
  const settings = useQuery(personalizationQuery())
  const recipient = settings.data?.personalization?.recipient
  const to = recipient?.origin ? p.recipientServer(recipient.origin) : recipient?.id === 'mistral' ? p.recipientMistral : undefined
  const [samples, setSamples] = useState<Map<string, SentMailPreferences['accounts'][number]['sample']>>()
  const [drafts, setDrafts] = useState<Draft[]>([])
  const [saved, setSaved] = useState(0)
  const [failed, setFailed] = useState(false)
  const busy = useRef(false)
  const active = (preferences.data ?? []).filter(entry => entry.status === 'active')
  const activeSlots = new Set(active.map(slot))
  const names = new Map(accounts?.map(account => [account.id, account.name]))
  const visible = (entry: Pick<Draft, 'scope'>) => entry.scope === '*' || names.has(entry.scope)
  const label = (entry: Pick<Draft, 'scope' | 'key'>) => t.field(p.keys[entry.key], names.get(entry.scope) ?? p.global)
  const stored = active.filter(visible)
  const suggestions = drafts.filter(entry => visible(entry) && !activeSlots.has(slot(entry)))
  const selected = suggestions.filter(entry => entry.selected)

  const analysis = useMutation({
    gcTime: 0, retry: false,
    mutationFn: (id: string) => unwrap(mailSetupPreferences({ body: { recipient: id }, throwOnError: true })),
    onSuccess: result => {
      setSamples(new Map(result.accounts.map(account => [account.account_id, account.sample])))
      const next: Draft[] = result.accounts.flatMap(account => account.suggestions.map(entry => ({
        scope: account.account_id, key: entry.key, value: entry.value, sourceId: entry.source_message_id, selected: false,
      })))
      if (result.answer_length) next.unshift({
        scope: '*', key: 'answer_length', value: t.length[result.answer_length], selected: false,
      })
      setDrafts(next)
    },
    onError: () => { void settings.refetch() },
    onSettled: () => { busy.current = false },
  })
  const save = useMutation({
    gcTime: 0, retry: false,
    mutationFn: async (entries: Draft[]) => {
      const confirmed: PreferenceOut[] = []
      for (const { key, scope, value } of entries) {
        try {
          confirmed.push(await unwrap(preferenceCreate({ body: { key, scope, value }, throwOnError: true })))
        } catch {
          // A lost response can follow a successful write. Refresh the active values before retrying.
        }
      }
      return confirmed
    },
    onSuccess: async (confirmed, submitted) => {
      const savedIds = new Set(confirmed.map(entry => entry.id))
      client.setQueryData(preferencesQuery().queryKey, current => [
        ...(current ?? []).filter(entry => !savedIds.has(entry.id)), ...confirmed,
      ])
      const created = new Set(confirmed.map(slot))
      setDrafts(current => current.filter(entry => !created.has(slot(entry))))
      setSaved(confirmed.length)
      setFailed(confirmed.length !== submitted.length)
      await client.invalidateQueries({ queryKey: preferencesQuery().queryKey })
    },
    onSettled: () => { busy.current = false },
  })
  const locked = analysis.isPending || save.isPending
  const edit = (entry: Draft, change: Partial<Pick<Draft, 'selected' | 'value'>>) =>
    setDrafts(current => current.map(row => slot(row) === slot(entry) ? { ...row, ...change } : row))

  return <section className="le-prompts">
    <h2 className="heading">{p.title}</h2>
    <p>{t.usage} <Link className="le-link" to="/settings/preferences">{t.settings}</Link></p>
    {(settings.isPending || preferences.isPending) && <p role="status">{p.loading}</p>}
    {(settings.isError || preferences.isError) && <Notice tone="danger" action={{ label: texts.chat.retry, onClick: () => {
      void settings.refetch()
      void preferences.refetch()
    } }}>{p.error}</Notice>}
    {settings.isSuccess && (!to ? <Notice tone="info">{t.unknownRecipient}</Notice> : <p>{t.transfer(to)}</p>)}
    <div className="le-prompt-actions">
      <Button variant="secondary" disabled={locked || !to || !recipient || !accounts?.some(account => account.has_sent_mail) || !preferences.isSuccess || !settings.isSuccess}
        onClick={() => {
          if (busy.current || !to || !recipient) return
          busy.current = true
          setSamples(undefined)
          setDrafts([])
          setSaved(0)
          setFailed(false)
          analysis.mutate(recipient.id)
        }}>{analysis.isPending ? t.analysing : t.analyse}</Button>
    </div>
    {analysis.isPending && <p role="status" className="le-sr">{t.analysing}</p>}
    {analysis.isError && <Notice tone="danger">{t.analysisError}</Notice>}
    {accounts?.map(account => {
      const sample = samples ? samples.get(account.id) ?? 'unknown' : account.has_sent_mail === false ? 'empty' : undefined
      return sample && sample !== 'ready' && <p key={account.id} role={sample === 'unknown' ? 'status' : undefined}>{t[sample](account.name)}</p>
    })}
    {!analysis.isError && samples && accounts?.every(account => samples.has(account.id)) && Array.from(samples.values()).includes('ready') &&
      !suggestions.length && !saved && <p role="status">{t.noSuggestions}</p>}
    {!!(stored.length || suggestions.length) && <ul className="le-setup-list">
      {stored.map(entry => <li className="le-setup-entry" key={entry.id}>
        <p><strong>{label(entry)}</strong> · {t.current}</p>
        <p className="whitespace-pre-wrap">{entry.value}</p>
      </li>)}
      {suggestions.map(entry => <li className="le-setup-entry" key={slot(entry)}>
        <Checkbox checked={entry.selected} disabled={locked} onChange={event => edit(entry, { selected: event.target.checked })}>
          {t.select(label(entry))}
        </Checkbox>
        <TextField multiline rows={entry.key === 'signature' ? 3 : 2} label={label(entry)} value={entry.value} maxLength={500}
          disabled={locked} onChange={event => edit(entry, { value: event.target.value })} />
        {entry.sourceId && <p><Link className="le-link" to="/mail/$messageId" params={{ messageId: entry.sourceId }}
          search={{}} aria-label={t.sourceFor(label(entry))}>{t.source}</Link></p>}
      </li>)}
    </ul>}
    {!!suggestions.length && <div className="le-prompt-actions">
      <Button variant="secondary" disabled={locked || !preferences.isSuccess || !selected.length || selected.some(entry => !entry.value.trim())} onClick={() => {
        if (busy.current) return
        busy.current = true
        setSaved(0)
        setFailed(false)
        save.mutate(selected)
      }}>{save.isPending ? t.saving : t.save}</Button>
    </div>}
    {saved > 0 && <Notice tone="success">{t.saved(saved)}</Notice>}
    {failed && <Notice tone="danger">{t.saveError}</Notice>}
  </section>
}
