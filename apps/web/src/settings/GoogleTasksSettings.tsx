// i18n-exempt: query keys, OAuth states and CSS classes.
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { useRef, useState } from 'react'
import { googleTasksAuthorize, googleTasksDisconnect, googleTasksSelect } from '../api/generated/sdk.gen'
import type { ConnectionOut } from '../api/generated/types.gen'
import { unwrap } from '../api/unwrap'
import { Button, Notice } from '../ds'
import { useI18n } from '../i18n/I18n'
import { TaskSelect } from '../tasks/TaskSelect'
import { googleExportQueryKey, googleListsQuery, googleTasksError, googleTasksQuery } from '../tasks/googleTasksApi'
import { SettingsSaveScope, useSettingsSlice } from './SettingsSave'

type Selection = { binding_id: string; revision: number; import_list_ids: string[]; export_list_id: string | null }
type Outcome = 'connected' | 'wrong_account' | 'failed'

export function GoogleTasksSettings({ outcome }: { outcome?: Outcome }) {
  const { texts } = useI18n()
  const t = texts.googleTasks
  const query = useQuery(googleTasksQuery())
  return <section className="le-swipe">
    <h2 className="heading">{t.title}</h2>
    {outcome === 'connected' && query.data?.binding_id && !query.data.needs_reconnect && <Notice tone="success">{t.connected}</Notice>}
    {outcome === 'wrong_account' && <Notice tone="danger">{t.wrongAccount}</Notice>}
    {outcome === 'failed' && <Notice tone="danger">{t.connectFailed}</Notice>}
    {query.isError && <Notice tone="danger" action={{ label: texts.tasks.retry, onClick: () => { void query.refetch() } }}>{t.settingsError}</Notice>}
    {query.isPending && <p role="status">{texts.tasks.loading}</p>}
    {query.data && <SettingsSaveScope><GoogleConnectionForm current={query.data} /></SettingsSaveScope>}
  </section>
}

function GoogleConnectionForm({ current }: { current: ConnectionOut }) {
  const { texts } = useI18n()
  const t = texts.googleTasks
  const client = useQueryClient()
  const [edit, setEdit] = useState<Selection>()
  const [status, setStatus] = useState<ReturnType<typeof googleTasksError> | 'saved'>()
  const [busy, setBusy] = useState(false)
  const busyRef = useRef(false)
  const invalidated = current.needs_reconnect || status === 'reconnect'
  const choices = useQuery({ ...googleListsQuery(), enabled: Boolean(current.configured && current.binding_id && !invalidated) })
  const selected: Selection | undefined = edit ?? (current.binding_id ? {
    binding_id: current.binding_id,
    revision: current.revision,
    import_list_ids: current.import_list_ids,
    export_list_id: current.export_list_id,
  } : undefined)
  const listUnavailable = choices.isError && googleTasksError(choices.error) === 'reconnect'
  const stale = Boolean(edit && edit.revision !== current.revision)

  function update(fields: Partial<Pick<Selection, 'import_list_ids' | 'export_list_id'>>) {
    if (!selected) return
    const next = { ...selected, ...fields }
    const sameImports = next.import_list_ids.length === current.import_list_ids.length &&
      next.import_list_ids.every(id => current.import_list_ids.includes(id))
    setEdit(sameImports && next.export_list_id === current.export_list_id ? undefined : next)
    setStatus(undefined)
  }

  async function run(action: () => Promise<void>) {
    if (busyRef.current) return
    busyRef.current = true
    setBusy(true)
    setStatus(undefined)
    try { await action() }
    catch (error) {
      const code = googleTasksError(error)
      setStatus(code)
      if (code !== 'error') await client.invalidateQueries({ queryKey: googleTasksQuery().queryKey })
    } finally {
      busyRef.current = false
      setBusy(false)
    }
  }

  async function save() {
    if (!edit || stale || !choices.isSuccess) return
    const availableIds = new Set(choices.data.map(item => item.id))
    const body = { ...edit, import_list_ids: edit.import_list_ids.filter(id => availableIds.has(id)) }
    await run(async () => {
      const next = await unwrap(googleTasksSelect({ body, throwOnError: true }))
      await client.cancelQueries({ queryKey: googleTasksQuery().queryKey })
      client.setQueryData(googleTasksQuery().queryKey, next)
      setEdit(undefined)
      setStatus('saved')
    })
  }

  useSettingsSlice('google-tasks', {
    dirty: Boolean(edit), canSave: Boolean(edit && !stale && !invalidated && choices.isSuccess), busy, save,
    discard: () => { setEdit(undefined); setStatus(undefined) },
  })

  function connect() {
    void run(async () => {
      const result = await unwrap(googleTasksAuthorize({ body: { revision: current.revision }, throwOnError: true }))
      window.location.assign(result.url)
    })
  }

  function disconnect() {
    if (!current.binding_id) return
    const body = { binding_id: current.binding_id, revision: current.revision }
    void run(async () => {
      const next = await unwrap(googleTasksDisconnect({ body, throwOnError: true }))
      await client.cancelQueries({ queryKey: ['google-tasks'] })
      client.removeQueries({ queryKey: googleListsQuery().queryKey })
      client.removeQueries({ queryKey: ['google-tasks', 'snapshot'] })
      client.removeQueries({ queryKey: googleExportQueryKey })
      client.setQueryData(googleTasksQuery().queryKey, next)
      setEdit(undefined)
    })
  }

  return <>
    {!current.configured && <Notice tone="info">{t.unconfigured}</Notice>}
    {(invalidated || listUnavailable) && <Notice tone="info">{t.reconnect}</Notice>}
    {current.configured && (!selected || invalidated || listUnavailable) &&
      <Button variant="primary" disabled={busy || Boolean(edit)} onClick={connect}>{selected ? t.reconnectAction : t.connect}</Button>}
    {selected && choices.isSuccess && !invalidated && <div className="le-settings-panel">
      {busy || stale ? <p>{t.exportList} · {choices.data.find(item => item.id === selected.export_list_id)?.title ?? t.noExportList}</p>
        : <TaskSelect label={t.exportList} value={selected.export_list_id ?? ''} fallback={t.unavailableList}
          options={[{ value: '', label: t.noExportList }, ...choices.data.map(item => ({ value: item.id, label: item.title }))]}
          onChange={value => update({ export_list_id: value || null })} />}
      <fieldset className="le-chat-account-list" disabled={busy || stale}>
        <legend>{t.importLists}</legend>
        {choices.data.map(item => <label key={item.id}>
          {/* ds/ has no checkbox component; a native checkbox with the ds `le-check` style keeps its label and keyboard behaviour. */}
          <input className="le-check" type="checkbox" checked={selected.import_list_ids.includes(item.id)} onChange={event =>
            update({ import_list_ids: event.target.checked
              ? [...selected.import_list_ids, item.id]
              : selected.import_list_ids.filter(id => id !== item.id) })}
          />
          <span>{item.title}</span>
        </label>)}
        {!choices.data.length && <p>{t.noLists}</p>}
      </fieldset>
    </div>}
    {current.binding_id && <Button variant="secondary" disabled={busy || Boolean(edit)} onClick={disconnect}>{t.disconnect}</Button>}
    {choices.isFetching && <p role="status">{texts.tasks.loading}</p>}
    {choices.isError && !listUnavailable && <Notice tone="danger" action={{ label: texts.tasks.retry, onClick: () => { void choices.refetch() } }}>{t.error}</Notice>}
    {(status === 'stale' || stale) && <Notice tone="info">{t.stale}</Notice>}
    {status === 'saved' && <Notice tone="success">{texts.settingsUi.saved}</Notice>}
    {status === 'error' && <Notice tone="danger">{t.error}</Notice>}
  </>
}
