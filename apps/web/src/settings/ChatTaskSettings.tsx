// i18n-exempt: API codes, source values, element ids and CSS classes.
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { useRef, useState } from 'react'
import { chatTaskSettingsUpdate } from '../api/generated/sdk.gen'
import type { ChatTaskSettingsOut } from '../api/generated/types.gen'
import { chatTaskSettingsQuery, summaryQuery } from '../api/queries'
import { errorCode } from '../api/unwrap'
import { Notice, Switch } from '../ds'
import { useI18n } from '../i18n/I18n'
import { googleTasksQuery } from '../tasks/googleTasksApi'
import { TaskSelect } from '../tasks/TaskSelect'
import { SettingsSaveScope, useSettingsSlice } from './SettingsSave'
import './settings.css'

type Status = 'saving' | 'saved' | 'conflict' | 'invalid' | 'owner' | 'error'
const ACCOUNT = 'account:'

/**
 * The task access a new conversation starts with (`chat_task_settings`): which liam-e tasks and
 * whether Google Tasks. The save bar commits the choice with the version it was made from. The
 * chat reads it only for a new conversation (`chat/session.tsx`, `defaultTaskScope`); a conversation
 * with history keeps the scope of its turns.
 */
export function ChatTaskSettings() {
  return <SettingsSaveScope><ChatTaskSettingsForm /></SettingsSaveScope>
}

function ChatTaskSettingsForm() {
  const { texts } = useI18n()
  const t = texts.chatTasks
  const client = useQueryClient()
  const settings = useQuery(chatTaskSettingsQuery())
  // The accounts a turn may name: active and granted to the chat.
  const summary = useQuery(summaryQuery(true))
  const google = useQuery(googleTasksQuery())
  const googleAvailable = google.isSuccess && !google.isError && !!google.data.binding_id && !google.data.needs_reconnect
  const [edit, setEdit] = useState<ChatTaskSettingsOut>()
  const [status, setStatus] = useState<Status>()
  const saving = useRef(false)
  const shown = edit ?? settings.data
  const accounts = summary.data?.accounts ?? []
  const account = shown?.task_source === 'account' ? accounts.find(item => item.id === shown.task_source_account_id) : undefined
  const missing = shown?.task_source === 'account' && summary.isSuccess && !account
  const same = (left: ChatTaskSettingsOut, right: ChatTaskSettingsOut) => left.version === right.version && left.task_source === right.task_source &&
    left.task_source_account_id === right.task_source_account_id && left.google_tasks_enabled === right.google_tasks_enabled
  const hasChange = Boolean(edit && (!settings.data || !same(edit, settings.data)))
  const failed = status === 'conflict' || status === 'invalid' || status === 'owner' || status === 'error'
  const dirty = hasChange || failed
  const canSave = hasChange && status !== 'saving' && status !== 'conflict' && !missing

  async function reload() {
    const [config] = await Promise.all([settings.refetch(), summary.refetch()])
    if (config.isSuccess) {
      setEdit(undefined)
      setStatus(undefined)
    }
  }

  function discard() {
    if (saving.current) return
    setEdit(undefined)
    setStatus(undefined)
    if (failed) void reload()
  }

  async function save() {
    if (!edit || !canSave || saving.current) return
    saving.current = true
    setStatus('saving')
    try {
      const result = await chatTaskSettingsUpdate({ body: {
        expected_version: edit.version, task_source: edit.task_source,
        task_source_account_id: edit.task_source_account_id, google_tasks_enabled: edit.google_tasks_enabled,
      } })
      if (!result.data) {
        const code = errorCode(result.error)
        setStatus(code === 'version_conflict' ? 'conflict' : code === 'chat_task_settings_invalid' ? 'invalid'
          : code === 'google_tasks_owner_required' ? 'owner' : 'error')
        return
      }
      const saved = result.data
      await client.cancelQueries({ queryKey: chatTaskSettingsQuery().queryKey })
      client.setQueryData(chatTaskSettingsQuery().queryKey, current => current && current.version > saved.version ? current : saved)
      setEdit(undefined)
      setStatus('saved')
    } catch {
      setStatus('error')
    } finally {
      saving.current = false
    }
  }

  useSettingsSlice('chat-tasks', { dirty, canSave, busy: status === 'saving', save, discard })

  function change(fields: Partial<Pick<ChatTaskSettingsOut, 'task_source' | 'task_source_account_id' | 'google_tasks_enabled'>>) {
    if (!shown) return
    const next = { ...shown, ...fields }
    setEdit(settings.data && same(next, settings.data) ? undefined : next)
    setStatus(undefined)
  }

  const retry = { label: texts.settingsUi.reload, onClick: () => { void reload() } }
  const locked = status === 'saving' || status === 'conflict'
  const value = shown?.task_source === 'account' ? ACCOUNT + (shown.task_source_account_id ?? '') : shown?.task_source ?? 'none'
  const label = (item: typeof accounts[number]) => t.account(item.display_name || item.email_address)
  return <section className="le-swipe" aria-labelledby="le-chat-tasks-title">
    <h2 className="heading" id="le-chat-tasks-title">{t.title}</h2>
    <p className="le-swipe-intro">{t.description}</p>
    {settings.isError ? <Notice tone="danger" action={retry}>{texts.settingsUi.error}</Notice>
      : !shown || summary.isPending ? <p role="status">{texts.settingsUi.loading}</p>
      : <div className="le-swipe-fields">
        <div className="le-swipe-field">
          {locked ? <p>{t.source} · {account ? label(account) : missing ? t.account(texts.prompts.scopeUnavailable) : shown.task_source === 'all' ? texts.tasks.allSources : shown.task_source === 'unlinked' ? texts.tasks.unlinked : t.none}</p>
            : <TaskSelect label={t.source} value={value} fallback={t.account(texts.prompts.scopeUnavailable)}
              options={[{ value: 'none', label: t.none }, { value: 'all', label: texts.tasks.allSources }, { value: 'unlinked', label: texts.tasks.unlinked },
                ...accounts.map(item => ({ value: ACCOUNT + item.id, label: label(item) }))]}
              onChange={next => change(next.startsWith(ACCOUNT)
                ? { task_source: 'account', task_source_account_id: next.slice(ACCOUNT.length) }
                : { task_source: next as 'none' | 'all' | 'unlinked', task_source_account_id: null })} />}
          <p className="le-swipe-intro">{t.focusHint}</p>
        </div>
        {missing && <Notice tone="info">{t.unavailableNotice}</Notice>}
        <Switch checked={shown.google_tasks_enabled} label={t.google} description={t.googleDescription} disabled={locked || (!shown.google_tasks_enabled && !googleAvailable)}
          onChange={next => change({ google_tasks_enabled: next })} />
        {!googleAvailable && <Notice tone="info">{google.isPending ? texts.settingsUi.loading : google.isError ? texts.googleTasks.error : t.googleUnavailable}</Notice>}
        {status === 'conflict' && <Notice tone="danger" action={retry}>{t.conflict}</Notice>}
        {status === 'invalid' && <Notice tone="danger" action={retry}>{t.invalid}</Notice>}
        {status === 'owner' && <Notice tone="danger">{t.ownerRequired}</Notice>}
        {status === 'error' && <Notice tone="danger">{texts.settingsUi.saveError}</Notice>}
        {status === 'saved' && <Notice tone="success">{texts.settingsUi.saved}</Notice>}
      </div>}
  </section>
}
