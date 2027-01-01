// i18n-exempt: API keys and CSS classes.
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { Link, redirect, useLocation, useNavigate, useSearch } from '@tanstack/react-router'
import { useCallback, useEffect, useId, useRef, useState } from 'react'
import { mailFolderCreate, mailFolderDelete, mailFolderUpdate, mailRulesList, mailRuleCreate, mailRuleCreateFromMessage, mailRuleUpdate, mailRuleDelete, mailRulesPreview, mailRuleApply, mailRuleRunsList } from '../api/generated/sdk.gen'
import type { ApplyOut, MailFolder, MailRule, RuleIn } from '../api/generated/types.gen'
import { errorCode, unwrap } from '../api/unwrap'
import { accountsQuery, messageQuery, providerFoldersQuery, providerLabelsQuery, MessageNotFoundError } from '../api/queries'
import { folderInventoryQuery, foldersQuery } from './mailQueries'
import { Button, Chip, Icon, IconButton, Menu, Notice, Switch, Tag, TextField } from '../ds'
import { useI18n } from '../i18n/I18n'
import { PreferenceDialog } from './Preferences'
import { SettingsSaveScope, useSettingsSlice } from './SettingsSave'
import { conditionFields, describeConditions, valueFields } from '../mail/ruleConditions'
import { sortDestinations, sortNamed } from '../mail/filingOrder'
import { useCoarsePointer } from '../shell/useBreakpoint'

const destinationColors = ['none', 'moss', 'olive', 'teal', 'lake', 'denim', 'indigo', 'plum', 'berry'] as const satisfies readonly NonNullable<MailFolder['color']>[]

// „Ordner anlegen“ and „Label anlegen“ open the form with its kind; „Umbenennen“ opens it for a row. The
// form takes the focus and gives it back to the button that opened it (#220).
export function FolderSettings() {
  const { texts, locale } = useI18n(), t = texts.mailFiling
  const client = useQueryClient(), query = useQuery(folderInventoryQuery())
  const [name, setName] = useState(''), [kind, setKind] = useState<'folder' | 'label'>()
  const [restore, setRestore] = useState<string>()
  const sectionRef = useRef<HTMLElement>(null), formRef = useRef<HTMLFormElement>(null)
  const [color, setColor] = useState<NonNullable<MailFolder['color']>>('none')
  const [search, setSearch] = useState(''), [filter, setFilter] = useState<'all' | 'folder' | 'label'>('all'), [page, setPage] = useState(0)
  const [editing, setEditing] = useState<MailFolder>(), [deleting, setDeleting] = useState<MailFolder>()
  const [busy, setBusy] = useState(false), [error, setError] = useState(false)
  const [deleted, setDeleted] = useState<{ kind: string; unassigned: number; rules: string[] }>()
  const refresh = () => { void client.invalidateQueries({ queryKey: ['mail-folders'] }); void client.invalidateQueries({ queryKey: ['mail-rules'] }); void client.invalidateQueries({ queryKey: ['messages'] }); void client.invalidateQueries({ queryKey: ['mail-navigation'] }); void client.invalidateQueries({ queryKey: ['mail-quick-actions'] }) }
  const formOpen = Boolean(editing || kind)
  useEffect(() => { if (formOpen) formRef.current?.querySelector('input')?.focus() }, [formOpen, editing?.id])
  useEffect(() => {
    if (!restore) return
    const opener = [...(sectionRef.current?.querySelectorAll<HTMLElement>('[data-restore]') ?? [])].find(element => element.dataset.restore === restore)
    opener?.focus()
    setRestore(undefined)
  }, [restore])
  const openCreate = (next: 'folder' | 'label') => { setEditing(undefined); setKind(next); setName(''); setColor('none'); setError(false) }
  const closeForm = () => { setRestore(editing?.id ? `rename-${editing.id}` : kind ? `create-${kind}` : undefined); setEditing(undefined); setKind(undefined); setName(''); setColor('none') }
  const save = async () => {
    if (busy || !name.trim()) return
    setBusy(true); setError(false)
    try {
      if (editing?.id) await unwrap(mailFolderUpdate({ path: { destination_id: editing.id }, body: { name, color }, throwOnError: true }))
      else if (kind) await unwrap(mailFolderCreate({ body: { name, kind, color }, throwOnError: true }))
      closeForm(); refresh()
    } catch { setError(true) } finally { setBusy(false) }
  }
  const remove = async () => {
    if (!deleting?.id || busy) return
    setBusy(true); setError(false)
    try {
      const outcome = await unwrap(mailFolderDelete({ path: { destination_id: deleting.id }, query: { confirm_delete: true }, throwOnError: true }))
      const kind = deleting.kind
      setDeleting(undefined)
      // The report fields are read defensively: the list refresh below must run whatever the answer holds.
      setDeleted({ kind, unassigned: outcome.unassigned ?? 0, rules: (outcome.rules ?? []).map(rule => rule.name) })
      refresh()
    }
    catch { setError(true) } finally { setBusy(false) }
  }
  const fold = (value: string) => value.normalize('NFD').replace(/\p{Diacritic}/gu, '').toLocaleLowerCase(locale)
  const matches = sortDestinations(query.data ?? [], locale).filter(row => (filter === 'all' || row.kind === filter) && fold(row.name).includes(fold(search.trim())))
  const totalPages = Math.max(1, Math.ceil(matches.length / 20))
  const currentPage = Math.min(page, totalPages - 1)
  const visible = matches.slice(currentPage * 20, (currentPage + 1) * 20)
  useEffect(() => { setPage(previous => Math.min(previous, totalPages - 1)) }, [totalPages])
  return <section className="le-prompts" ref={sectionRef}><h2 className="heading">{t.folders}</h2><p>{t.localOnly}</p>
    <div className="le-prompt-actions">
      <Button variant="secondary" icon="plus" data-restore="create-folder" aria-expanded={kind === 'folder'} disabled={busy} onClick={() => openCreate('folder')}>{t.createFolder}</Button>
      <Button variant="secondary" icon="plus" data-restore="create-label" aria-expanded={kind === 'label'} disabled={busy} onClick={() => openCreate('label')}>{t.createLabel}</Button>
    </div>
    {formOpen && <form ref={formRef} className="le-filing-form le-filing-editor" aria-label={editing ? t.renameName(editing.name) : kind === 'label' ? t.createLabel : t.createFolder} onSubmit={event => { event.preventDefault(); void save() }} onKeyDown={event => { if (event.key === 'Escape' && !busy) { event.preventDefault(); closeForm() } }}>
      <TextField label={t.name} value={name} maxLength={120} onChange={event => setName(event.target.value)} required />
      <div className="le-field"><span className="le-label">{t.color}</span><Menu trigger={props => <Chip {...props} quiet aria-label={`${t.color}: ${t.colors[color]}`}><span aria-hidden="true" className={`le-filing-swatch${color === 'none' ? '' : ` le-destination-${color}`}`} />{t.colors[color]}<Icon name="chevron-down" size="sm" /></Chip>} items={destinationColors.map(value => ({ label: t.colors[value], leading: <span aria-hidden="true" className={`le-filing-swatch${value === 'none' ? '' : ` le-destination-${value}`}`} />, checked: color === value, onSelect: () => setColor(value) }))} /></div>
      <div className="le-prompt-actions"><Button type="submit" variant="primary" disabled={busy || !name.trim()}>{editing ? t.save : t.add}</Button>
      <Button type="button" variant="ghost" disabled={busy} onClick={closeForm}>{t.cancel}</Button></div>
    </form>}
    {query.isPending && <p role="status">{t.loading}</p>}
    {(query.isError || error) && <Notice tone="danger" action={{ label: texts.chat.retry, onClick: () => { setError(false); void query.refetch() } }}>{t.error}</Notice>}
    {deleted && <Notice tone="info" action={{ label: texts.shell.close, onClick: () => setDeleted(undefined) }}>
      {/* A deleted label never leaves mail without a folder; it only loses the label. */}
      <span>{deleted.kind === 'label' ? t.deletedLabelRemoved(deleted.unassigned) : t.deletedUnassigned(deleted.unassigned)}{deleted.rules.length > 0 && <> {t.deletedRules(deleted.rules.join(', '))}</>}</span>
    </Notice>}
    {query.data?.length === 0 && <p>{t.empty}</p>}
    {query.data && query.data.length > 0 && <><div className="le-filing-form"><TextField type="search" label={t.searchDestinations} value={search} onChange={event => { setSearch(event.target.value); setPage(0) }} />
      {search && <Button variant="secondary" onClick={() => { setSearch(''); setPage(0) }}>{t.clearSearch}</Button>}
      <Menu trigger={props => <Chip {...props} quiet>{filter === 'folder' ? t.foldersOnly : filter === 'label' ? t.labelsOnly : t.allKinds}<Icon name="chevron-down" size="sm" /></Chip>} items={([
        ['all', t.allKinds], ['folder', t.foldersOnly], ['label', t.labelsOnly],
      ] as const).map(([value, label]) => ({ label, checked: filter === value, onSelect: () => { setFilter(value); setPage(0) } }))} /></div>
      {!matches.length && <p>{t.noMatches}</p>}</>}
    {visible.map(row => <div className="le-prompt-row le-filing-row" key={row.id}><div className="le-filing-row-info"><span className="le-filing-row-name" title={row.name}><Icon name={row.kind === 'folder' ? 'folder' : 'tag'} size="sm" /><strong>{row.name}</strong></span><small><span>{row.kind === 'folder' ? t.folder : t.label} ·</span><span aria-hidden="true" className={`le-filing-swatch${row.color && row.color !== 'none' ? ` le-destination-${row.color}` : ''}`} /><span>{t.colors[row.color ?? 'none']}</span></small></div>
      <div className="le-filing-row-actions"><Button variant="secondary" data-restore={`rename-${row.id}`} onClick={() => { setKind(undefined); setEditing(row); setName(row.name); setColor(row.color ?? 'none') }}>{t.rename}</Button>
      <Button variant="secondary" aria-label={t.removeName(row.name)} onClick={() => setDeleting(row)}>{t.remove}</Button></div></div>)}
    {totalPages > 1 && <div className="le-prompt-actions"><Button variant="secondary" disabled={currentPage === 0} onClick={() => setPage(currentPage - 1)}>{t.previousPage}</Button><span aria-live="polite">{t.page(currentPage + 1, totalPages)}</span><Button variant="secondary" disabled={currentPage + 1 >= totalPages} onClick={() => setPage(currentPage + 1)}>{t.nextPage}</Button></div>}
    {deleting && <PreferenceDialog title={t.removeTitle} close={() => { if (!busy) setDeleting(undefined) }}><p>{deleting.name}. {deleting.kind === 'label' ? t.labelRemoveDescription : t.removeDescription}</p><div className="le-dialog-actions"><Button variant="secondary" disabled={busy} onClick={() => setDeleting(undefined)}>{t.cancel}</Button><Button variant="danger" disabled={busy} onClick={() => { void remove() }}>{t.remove}</Button></div></PreferenceDialog>}
  </section>
}


/** Which rules view the path shows: the list, an empty editor or the editor of a saved rule. */
export type RuleView = { kind: 'list' } | { kind: 'new' } | { kind: 'edit'; ruleId: string }
export function ruleView(pathname: string): RuleView {
  const segment = /\/settings\/rules\/([^/]+)\/?$/u.exec(pathname)?.[1]
  if (!segment) return { kind: 'list' }
  if (segment === 'new') return { kind: 'new' }
  try { return { kind: 'edit', ruleId: decodeURIComponent(segment) } } catch { return { kind: 'edit', ruleId: segment } }
}
export const validateRuleSearch = (search: Record<string, unknown>): { source_mail?: string } => ({ source_mail: typeof search.source_mail === 'string' && search.source_mail.length <= 100 ? search.source_mail : undefined })
/** `/settings/rules?source_mail=<id>` is the older link from a mail: it still opens the prefilled editor. */
export function forwardRuleSource({ search }: { search: { source_mail?: string } }) {
  if (search.source_mail) throw redirect({ to: '/settings/rules/new', search: { source_mail: search.source_mail }, replace: true })
}

const maxConditionValues = 20
const ruleDraft = (row: MailRule): RuleIn => ({
  name: row.name, account_id: row.account_id, newsletter: row.newsletter,
  ...Object.fromEntries(valueFields.map(key => [key, row[key]])),
  folder_id: row.folder_id, label_ids: row.label_ids ?? [], mark_read: row.mark_read, mark_unread: row.mark_unread,
  archive: row.archive, trash: row.trash, flag: row.flag, provider_folder: row.provider_folder ?? null,
  provider_folder_name: row.provider_folder_name ?? '', provider_label_id: row.provider_label_id ?? null,
  provider_label_name: row.provider_label_name ?? '', position: row.position, is_active: row.is_active,
})
const emptyDraft = (): RuleIn => ({ name: '', is_active: true })
// Opening a saved rule is not an edit: compare what the owner can change, with empty and missing values alike.
const comparable = (draft: RuleIn) => JSON.stringify([draft.name, draft.account_id || '', Boolean(draft.newsletter), ...valueFields.map(key => draft[key] ?? []), draft.folder_id || '',
  [...(draft.label_ids ?? [])].sort(), Boolean(draft.mark_read), Boolean(draft.mark_unread), Boolean(draft.archive), Boolean(draft.trash), Boolean(draft.flag), draft.provider_folder || '', draft.provider_folder_name || '', draft.provider_label_id || '', draft.provider_label_name || '', draft.position ?? 0, draft.is_active ?? true])
// A rule needs at least one action of any kind; an app folder or label is no longer mandatory.
const hasAction = (draft: RuleIn) => Boolean(draft.folder_id || draft.label_ids?.length || draft.mark_read || draft.mark_unread || draft.archive || draft.trash || draft.flag || draft.provider_folder || draft.provider_label_id)

/**
 * `/settings/rules` lists the rules first; `/settings/rules/new` and `/settings/rules/$ruleId` show the
 * editor on its own. One component serves all three paths, so a draft survives the step from a deleted
 * rule to „Als neue Regel behalten“. Saving and „Abbrechen“ return to the list without the leave
 * dialog; every other way out of an edited draft asks first.
 */
export function RuleSettings() {
  return <SettingsSaveScope><RuleSettingsForm /></SettingsSaveScope>
}

function RuleSettingsForm() {
  const { texts, locale } = useI18n(), t = texts.mailFiling
  const view = ruleView(useLocation({ select: location => location.pathname }))
  const editorOpen = view.kind !== 'list', viewRuleId = view.kind === 'edit' ? view.ruleId : undefined
  const search: { source_mail?: string } = useSearch({ strict: false })
  const sourceMessageId = view.kind === 'new' ? search.source_mail : undefined
  const navigate = useNavigate(), coarse = useCoarsePointer()
  const toList = () => { void navigate({ to: '/settings/rules', replace: true, ignoreBlocker: true }) }
  const sourceParam = search.source_mail !== undefined
  const onSourceUsed = useCallback(() => { if (sourceParam) void navigate({ to: '.', search: {}, replace: true }) }, [navigate, sourceParam])
  const client = useQueryClient(), destinations = useQuery(foldersQuery()), accounts = useQuery(accountsQuery())
  const rules = useQuery({ queryKey: ['mail-rules'], queryFn: () => unwrap(mailRulesList({ throwOnError: true })) })
  const [draft, setDraft] = useState<RuleIn>(emptyDraft)
  const [sourceActive, setSourceActive] = useState(Boolean(sourceMessageId))
  const [sourceMissing, setSourceMissing] = useState(false)
  const [sourceLoadFailed, setSourceLoadFailed] = useState(false)
  const draftTouched = useRef(false)
  const [sourceEnabled, setSourceEnabled] = useState({ sender_address: true, sender_domain: false, subject_contains: false })
  const targetHintId = useId(), labelHintId = useId(), rowIds = useId()
  const sourceLoaded = useRef<string | undefined>(undefined)
  const [sourceReadyId, setSourceReadyId] = useState<string>()
  const source = useQuery({ ...messageQuery(sourceMessageId ?? ''), enabled: Boolean(sourceMessageId && sourceActive), retry: false })
  const readOnlySource = source.data?.local_reference_only || source.data?.imported_read_only
  const [editing, setEditing] = useState<MailRule>(), [applying, setApplying] = useState<MailRule>(), [deleting, setDeleting] = useState<MailRule>()
  const [showRuns, setShowRuns] = useState<string>(), [matched, setMatched] = useState<{ matched: number; already_filed: number }>()
  const [queued, setQueued] = useState<ApplyOut>()
  const [applyConflict, setApplyConflict] = useState(false)
  const [applyStale, setApplyStale] = useState(false)
  const [inactiveError, setInactiveError] = useState(false)
  const [editorConflict, setEditorConflict] = useState(false), [conflictLoadError, setConflictLoadError] = useState(false)
  // The edited rule was deleted elsewhere (404 on save or preview, or gone on a conflict reload).
  const [editorMissing, setEditorMissing] = useState(false)
  const editorBlocked = editorConflict || editorMissing
  const editorNotice = editorMissing ? 'missing' : editorConflict ? 'conflict' : undefined
  const editorNoticeRef = useRef<HTMLDivElement>(null), editorNoticeId = useId()
  // The notice sits at the top of the form, the Save and Preview that raise it at the bottom: bring it
  // into view and move the focus to it, which announces it once (it has no live role).
  useEffect(() => {
    const node = editorNoticeRef.current
    if (!editorNotice || !node) return
    const reduced = typeof window.matchMedia === 'function' && window.matchMedia('(prefers-reduced-motion: reduce)').matches
    node.focus({ preventScroll: true })
    node.scrollIntoView?.({ block: 'nearest', behavior: reduced ? 'auto' : 'smooth' })
  }, [editorNotice])
  const [busy, setBusy] = useState(false), [error, setError] = useState(false)
  const executing = useRef(false)
  useEffect(() => {
    if (!sourceActive || !sourceMessageId || sourceLoaded.current === sourceMessageId) return
    if (source.isError || readOnlySource) {
      sourceLoaded.current = sourceMessageId
      setSourceReadyId(sourceMessageId)
      setSourceLoadFailed(true); setSourceActive(false); onSourceUsed()
      return
    }
    if (!source.data) return
    sourceLoaded.current = sourceMessageId
    setSourceReadyId(sourceMessageId)
    if (editing || draftTouched.current) return
    const address = source.data.sender_address.trim(), domain = address.includes('@') ? address.slice(address.lastIndexOf('@') + 1) : ''
    setDraft({ name: (source.data.sender_name || address).slice(0, 120), is_active: true, account_id: source.data.account_id, sender_address: [address], sender_domain: [domain], subject_contains: [source.data.subject.slice(0, 200)] })
  }, [sourceActive, sourceMessageId, source.data, readOnlySource, source.isError, editing, onSourceUsed])
  const sourceInitializing = Boolean(sourceActive && sourceMessageId && !source.isError && sourceReadyId !== sourceMessageId)
  const runs = useQuery({ queryKey: ['mail-rule-runs', showRuns], enabled: Boolean(showRuns), refetchInterval: showRuns ? 3000 : false, queryFn: () => unwrap(mailRuleRunsList({ path: { rule_id: showRuns! }, throwOnError: true })) })
  const applyPreview = useQuery({
    queryKey: ['mail-rule-apply-preview', applying?.id, applying?.version], enabled: Boolean(applying?.id && applying.version), retry: false, staleTime: 0,
    queryFn: () => unwrap(mailRulesPreview({ body: { ...ruleDraft(applying!), saved_rule_id: applying!.id, expected_version: applying!.version }, throwOnError: true })),
  })
  const refresh = () => { void client.invalidateQueries({ queryKey: ['mail-rules'] }); void client.invalidateQueries({ queryKey: ['messages'] }); void client.invalidateQueries({ queryKey: ['mail-navigation'] }); void client.invalidateQueries({ queryKey: ['mail-rule-runs'] }) }
  const update = (part: Partial<RuleIn>) => { draftTouched.current = true; setDraft(old => ({ ...old, ...part })); setMatched(undefined) }
  const prepared = { ...draft }
  for (const key of valueFields) {
    if (prepared[key]) prepared[key] = prepared[key].filter(value => value.trim())
  }
  if (sourceActive && !editing) {
    for (const [key] of conditionFields) {
      if (key !== 'recipient' && !sourceEnabled[key]) prepared[key] = []
    }
  }
  const hasCondition = Boolean(prepared.account_id || prepared.newsletter || conditionFields.some(([key]) => prepared[key]?.length))
  const exceedsLimit = (key: typeof valueFields[number]) => (prepared[key]?.length ?? 0) > maxConditionValues
  const tooManyValues = valueFields.some(exceedsLimit)
  const valueInput = (key: typeof valueFields[number], label: string) => (
    <TextField key={key} multiline rows={2} label={label} value={draft[key]?.join('\n') ?? ''}
      error={exceedsLimit(key) ? t.valueLimit : undefined}
      onChange={event => update({ [key]: event.target.value ? event.target.value.split('\n') : [] })} />
  )
  const invalidConditions = !hasCondition || tooManyValues
  // Resets the editor without navigating; the leave dialog calls it before it moves on itself.
  const discard = () => { draftTouched.current = false; setDraft(emptyDraft()); setEditing(undefined); setMatched(undefined); setEditorConflict(false); setConflictLoadError(false); setEditorMissing(false); setSourceActive(false); setSourceMissing(false) }
  const cancel = () => { discard(); toList() }
  const execute = async (action: 'save' | 'preview' | 'apply' | 'delete') => {
    if (executing.current || sourceInitializing || (editorBlocked && (action === 'save' || action === 'preview'))) return
    if ((action === 'save' || action === 'preview') && invalidConditions) return
    if (action === 'save' && !hasAction(draft)) return
    if (action === 'save' && sourceActive && !editing && (!source.data || readOnlySource || sourceMissing || !sourceAccountAvailable)) return
    executing.current = true; setBusy(true); setError(false); setInactiveError(false)
    if (action === 'preview' || action === 'apply') { setQueued(undefined); setApplyConflict(false) }
    try {
      if (action === 'preview') {
        setMatched(undefined)
        setMatched(await unwrap(mailRulesPreview({ body: { ...prepared, ...(editing?.id && editing.version ? { saved_rule_id: editing.id, expected_version: editing.version, preview_draft: true } : {}) }, throwOnError: true })))
      }
      if (action === 'save') {
        if (editing?.id && editing.version) await unwrap(mailRuleUpdate({ path: { rule_id: editing.id }, body: { ...prepared, expected_version: editing.version }, throwOnError: true }))
        else if (sourceActive && sourceMessageId && source.data && !readOnlySource) await unwrap(mailRuleCreateFromMessage({ body: { ...prepared, source_message_id: sourceMessageId, source_account_id: source.data.account_id }, throwOnError: true }))
        else if (!sourceActive) await unwrap(mailRuleCreate({ body: prepared, throwOnError: true }))
        else throw new Error('Source unavailable')
        discard(); refresh(); toList()
      }
      if (action === 'apply' && applying?.id && applying.version) {
        const result = await unwrap(mailRuleApply({ path: { rule_id: applying.id }, body: { expected_version: applying.version, confirm_apply: true, preview_message_ids: applyPreview.data?.message_ids }, throwOnError: true }))
        setQueued(result)
        setApplying(undefined); refresh()
      }
      if (action === 'delete' && deleting?.id && deleting.version) {
        await unwrap(mailRuleDelete({ path: { rule_id: deleting.id }, query: { expected_version: deleting.version }, throwOnError: true }))
        setDeleting(undefined); refresh()
      }
    } catch (failure) { if (sourceActive && errorCode(failure) === 'message_not_found') setSourceMissing(true); else if ((action === 'apply' || action === 'preview') && errorCode(failure) === 'rule_inactive') { setApplying(undefined); setInactiveError(true); refresh() } else if (action === 'apply' && errorCode(failure) === 'rule_version_conflict') { setApplyStale(true); refresh() } else if ((action === 'preview' || action === 'save') && editing && errorCode(failure) === 'rule_version_conflict') { setMatched(undefined); setEditorConflict(true); setConflictLoadError(false); refresh() } else if ((action === 'preview' || action === 'save') && editing && errorCode(failure) === 'rule_not_found') { setMatched(undefined); setEditorMissing(true); refresh() } else setError(true) } finally { executing.current = false; setBusy(false) }
  }
  const resolveEditorConflict = async (keepDraft: boolean) => {
    if (!editing?.id || executing.current) return
    executing.current = true; setBusy(true); setConflictLoadError(false)
    try {
      const latestRows = await unwrap(mailRulesList({ throwOnError: true }))
      const latest = latestRows.find(row => row.id === editing.id)
      if (!latest?.version) { client.setQueryData(['mail-rules'], latestRows); setMatched(undefined); setEditorConflict(false); setEditorMissing(true); return }
      client.setQueryData(['mail-rules'], latestRows)
      setEditing(latest)
      if (!keepDraft) setDraft(ruleDraft(latest))
      setMatched(undefined); setEditorConflict(false)
    } catch { setConflictLoadError(true) } finally { executing.current = false; setBusy(false) }
  }
  // Keeps the draft of a deleted rule as a new, unsaved rule; the owner still saves it explicitly.
  const keepAsNewRule = () => { setEditing(undefined); setEditorMissing(false); setMatched(undefined); setSourceActive(false); setSourceMissing(false); void navigate({ to: '/settings/rules/new', replace: true, ignoreBlocker: true }) }
  const retryApplyPreview = async () => {
    const latest = (await rules.refetch()).data?.find(row => row.id === applying?.id)
    if (!latest) { setApplying(undefined); setApplyConflict(true); return }
    if (latest.is_active === false) { setApplying(undefined); setInactiveError(true); return }
    if (latest.version !== applying?.version) { setApplyStale(false); setApplying(latest) }
    else if ((await applyPreview.refetch()).isSuccess) setApplyStale(false)
  }
  // A saved rule opens in its editor once the list has it; results of the other view do not carry over.
  useEffect(() => {
    if (!viewRuleId || editing?.id === viewRuleId) return
    const row = rules.data?.find(item => item.id === viewRuleId)
    if (!row) return
    draftTouched.current = true; setEditing(row); setDraft(ruleDraft(row)); setMatched(undefined)
  }, [viewRuleId, rules.data, editing?.id])
  const discardRef = useRef(discard)
  discardRef.current = discard
  useEffect(() => {
    setQueued(undefined); setApplyConflict(false); setInactiveError(false); setError(false)
    if (view.kind === 'list') discardRef.current()
  }, [view.kind, viewRuleId])
  const dirty = editorOpen && (editing ? comparable(draft) !== comparable(ruleDraft(editing)) : comparable(draft) !== comparable(emptyDraft()))
  const sourceAccountAvailable = Boolean(source.data && accounts.data?.some(account => account.id === source.data?.account_id))
  const saveBlocked = Boolean(sourceActive && !editing && (!source.data || readOnlySource || sourceMissing || !sourceAccountAvailable))
  useSettingsSlice('mail-rule-form', { dirty, hideBar: true, canSave: Boolean(!editorBlocked && draft.name.trim() && !invalidConditions && hasAction(draft) && !saveBlocked), busy, save: () => execute('save'), discard })
  const rows = sortDestinations(destinations.data ?? [], locale)
  const selectedAccount = (accounts.data ?? []).find(account => account.id === draft.account_id)
  // A provider destination is bound to one account, so its picker follows the chosen account:
  // named folders for Outlook and IMAP, one Gmail label for a Gmail OAuth account.
  const accountHasFolders = Boolean(selectedAccount && selectedAccount.provider !== 'google' && selectedAccount.action_capabilities?.move)
  const accountHasLabels = Boolean(selectedAccount && selectedAccount.provider === 'google' && selectedAccount.action_capabilities?.label)
  const providerFolders = useQuery({ ...providerFoldersQuery(selectedAccount?.id ?? '', true), enabled: accountHasFolders })
  const providerLabels = useQuery({ ...providerLabelsQuery(selectedAccount?.id ?? ''), enabled: accountHasLabels })
  const clearProviderDestination = { provider_folder: null, provider_folder_name: '', provider_label_id: null, provider_label_name: '' } as const
  const choose = (key: 'account_id' | 'folder_id', label: string, options: { id?: string; name: string }[]) => {
    const selected = options.find(row => row.id === draft[key])?.name ?? (key === 'account_id' ? t.allAccounts : t.none)
    return <div className="le-field"><span className="le-label">{label}</span><Menu trigger={props => <Chip {...props} quiet aria-label={`${label}: ${selected}`}>{selected}<Icon name="chevron-down" size="sm" /></Chip>} items={[
      { label: key === 'account_id' ? t.allAccounts : t.none, checked: !draft[key], onSelect: () => update(key === 'account_id' ? { account_id: null, ...clearProviderDestination } : { [key]: null }) },
      ...options.filter(row => row.id).map(row => ({ label: row.name, checked: row.id === draft[key], onSelect: () => update(key === 'account_id' ? { account_id: row.id, ...clearProviderDestination } : { [key]: row.id }) })),
    ]} /></div>
  }
  const providerDestinationPicker = (label: string, hint: string | undefined, options: { key: string; name: string }[], selectedKey: string | null, onSelect: (key: string, name: string) => void) => {
    const selected = options.find(option => option.key === selectedKey)?.name ?? t.none
    return <div className="le-field"><span className="le-label">{label}</span>{hint && <span className="le-hint">{hint}</span>}<Menu trigger={props => <Chip {...props} quiet aria-label={`${label}: ${selected}`}>{selected}<Icon name="chevron-down" size="sm" /></Chip>} items={[
      { label: t.none, checked: !selectedKey, onSelect: () => onSelect('', '') },
      ...sortNamed(options.map(option => ({ id: option.key, name: option.name })), locale).map(option => ({ label: option.name, checked: option.id === selectedKey, onSelect: () => onSelect(option.id!, option.name) })),
    ]} /></div>
  }
  const ruleSummary = (row: MailRule, id: string) => {
    const account = (accounts.data ?? []).find(item => item.id === row.account_id)
    const folder = rows.find(item => item.id === row.folder_id), labels = rows.filter(item => row.label_ids?.includes(item.id ?? ''))
    const { conditions, exceptions } = describeConditions(row, t, locale)
    if (row.account_id) conditions.unshift(`${t.account}: ${account?.display_name || account?.email_address || t.none}`)
    const actions = [folder && `${t.folder}: ${folder.name}`, ...labels.map(label => `${t.label}: ${label.name}`),
      row.mark_read && t.markRead, row.mark_unread && t.markUnread, row.archive && t.archive, row.trash && t.trash, row.flag && t.flag,
      row.provider_folder && `${t.providerFolder}: ${row.provider_folder_name || row.provider_folder}`,
      row.provider_label_id && `${t.providerLabel}: ${row.provider_label_name || row.provider_label_id}`].filter(Boolean)
    return <div id={id} className="le-filing-summary"><small>{t.conditions}: {conditions.join(' · ')}</small>{exceptions.length > 0 && <small>{t.exceptions}: {exceptions.join(' · ')}</small>}{actions.length > 0 && <small>{t.targets}: {actions.join(' · ')}</small>}<small>{t.priority}: {row.position ?? 0}</small></div>
  }
  const providerOutcomes = (value: string | undefined, row: MailRule) => {
    try {
      const parsed: unknown = JSON.parse(value || '{}')
      if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) return []
      return Object.entries(parsed).flatMap(([kind, status]) => {
        const destination = kind === 'move' ? (row.provider_folder_name || row.provider_folder || '')
          : kind === 'label' ? (row.provider_label_name || row.provider_label_id || '') : ''
        const label = kind === 'mark_read' ? t.markRead : kind === 'mark_unread' ? t.markUnread : kind === 'archive' ? t.archive
          : kind === 'trash' ? t.trash : kind === 'flag' ? t.flag
          : kind === 'move' ? `${t.providerFolder}: ${destination}` : kind === 'label' ? `${t.providerLabel}: ${destination}` : null
        if (label && status === 'skipped_permission') return [`${label}: ${texts.errors.provider_permission_missing}`]
        if (label && (status === 'reconciled' || status === 'reconciled_permission' || status === 'partial' || status === 'partial_permission')) {
          const detail = status === 'reconciled' || status === 'reconciled_permission' ? t.providerReconciled : texts.errors.provider_partial
          const reason = status.endsWith('_permission') ? ` ${texts.errors.provider_permission_missing}` : ''
          return [`${label}: ${detail}${reason}`]
        }
        return label && (status === 'skipped_unsupported' || status === 'skipped_inventory' || status === 'unknown' || status === 'overridden')
          ? [`${label}: ${status === 'unknown' ? t.unknown : status === 'overridden' ? t.moveOverridden : t.skipped}`] : []
      })
    } catch { return [] }
  }
  // A run's results mark an overridden app folder with "_folder" and a moving provider action
  // with its kind; the first matching rule in priority order decides where the mail moves.
  const overriddenKind = (value: string | undefined) => {
    try {
      const parsed: unknown = JSON.parse(value || '{}')
      if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) return null
      if ((parsed as Record<string, unknown>)['_folder'] === 'overridden') return 'folder' as const
      return (['archive', 'trash', 'move'] as const).find(kind => (parsed as Record<string, unknown>)[kind] === 'overridden') ?? null
    } catch { return null }
  }
  const runAccount = (accountId: string) => {
    const account = (accounts.data ?? []).find(item => item.id === accountId)
    return account?.display_name || account?.email_address || t.none
  }
  const listNotices = <>
    {queued !== undefined && <p role="status">{t.applyResult(queued.app_changed, queued.provider_skipped, queued.provider_queued, queued.conflicts)}</p>}
    {applyConflict && <Notice tone="danger">{t.applyConflict}</Notice>}
    {inactiveError && <Notice tone="danger">{t.ruleInactive}</Notice>}
  </>
  if (editorOpen) {
    const ruleGone = view.kind === 'edit' && rules.isSuccess && !editing && !rules.data.some(row => row.id === viewRuleId)
    return <section className="le-prompts"><h2 className="heading">{view.kind === 'edit' ? t.editRule : t.newRule}</h2>
      {view.kind === 'edit' && !editing && rules.isPending && <p role="status">{t.loading}</p>}
      {ruleGone && <Notice tone="danger" action={{ label: texts.settingsNav.back, onClick: toList }}>{t.ruleNotFound}</Notice>}
      {(error || (view.kind === 'edit' && !editing && rules.isError) || destinations.isError || accounts.isError) && <Notice tone="danger">{t.error}</Notice>}
      {inactiveError && <Notice tone="danger">{t.ruleInactive}</Notice>}
      {(view.kind === 'new' || editing) && <form className="le-filing-form" onSubmit={event => { event.preventDefault(); void execute('save') }}>
        {sourceActive && !editing && <p>{t.sourceRuleHint}</p>}
        {sourceInitializing && <p role="status">{t.loading}</p>}
        {sourceLoadFailed && <Notice tone="info">{t.sourceLoadManual}</Notice>}
        {sourceActive && !editing && (sourceMissing || source.error instanceof MessageNotFoundError || readOnlySource) && <Notice tone="danger">{t.sourceGone}</Notice>}
        {sourceActive && !editing && source.isError && !(source.error instanceof MessageNotFoundError) && <Notice tone="danger" action={{ label: texts.chat.retry, onClick: () => { void source.refetch() } }}>{t.error}</Notice>}
        {sourceActive && !editing && source.data && accounts.isSuccess && !sourceAccountAvailable && <Notice tone="danger">{t.sourceAccountGone}</Notice>}
        {editorNotice && <div ref={editorNoticeRef} className="le-filing-notice" tabIndex={-1} role="group" aria-labelledby={editorNoticeId}>
        {editorConflict && <Notice tone="danger" live={false}><span id={editorNoticeId}>{t.editorConflict}</span><div className="le-prompt-actions"><Button type="button" variant="secondary" disabled={busy} onClick={() => { void resolveEditorConflict(false) }}>{t.editorLoadSaved}</Button><Button type="button" variant="secondary" disabled={busy} onClick={() => { void resolveEditorConflict(true) }}>{t.editorKeepDraft}</Button></div>{conflictLoadError && <span role="alert">{t.editorLoadFailed}</span>}</Notice>}
        {editorMissing && <Notice tone="danger" live={false}><span id={editorNoticeId}>{t.editorRuleMissing}</span><div className="le-prompt-actions"><Button type="button" variant="secondary" disabled={busy} onClick={cancel}>{t.editorDiscardDraft}</Button><Button type="button" variant="secondary" disabled={busy} onClick={keepAsNewRule}>{t.editorKeepAsNew}</Button></div></Notice>}
        </div>}
        <fieldset className="le-filing-fields" disabled={sourceInitializing}>
        <TextField label={t.ruleName} value={draft.name} onChange={event => update({ name: event.target.value })} maxLength={120} required />
        {choose('account_id', t.account, (accounts.data ?? []).map(account => ({ id: account.id, name: account.display_name || account.email_address })))}
        <span className="le-hint">{t.conditionHint}</span>
        <span className="le-hint">{t.senderPatternHint}</span>
        {conditionFields.map(([key, , label]) => <div key={key} className="le-rule-condition">
          {valueInput(key, t[label])}
          {sourceActive && !editing && key !== 'recipient' && <Switch checked={sourceEnabled[key]} label={t.useCondition(t[label])} onChange={next => { setSourceEnabled(old => ({ ...old, [key]: next })); setMatched(undefined) }} />}
        </div>)}
        <Switch label={t.newsletter} description={t.newsletterHint} checked={draft.newsletter ?? false} onChange={newsletter => update({ newsletter })} />
        <fieldset className="le-filing-fields"><legend className="le-label">{t.exceptions}</legend>
          <span className="le-hint">{t.exceptionHint}</span>
          {conditionFields.map(([, key, label]) => valueInput(key, t.exceptionField(t[label])))}
        </fieldset>
        {choose('folder_id', t.folder, rows.filter(row => row.kind === 'folder'))}
        {/* ds/ has no checkbox component; a native checkbox with the ds `le-check` style keeps its label and keyboard behaviour. */}
        <fieldset className="le-field le-rule-labels"aria-describedby={labelHintId}><legend className="le-label">{t.ruleLabels}</legend><span id={labelHintId} className="le-hint">{t.ruleLabelsHint}</span>{rows.filter(row => row.kind === 'label' && row.id).map(row => <label key={row.id}><input className="le-check" type="checkbox" checked={draft.label_ids?.includes(row.id!) ?? false} disabled={!draft.label_ids?.includes(row.id!) && (draft.label_ids?.length ?? 0) >= 20} onChange={event => update({ label_ids: event.target.checked ? [...(draft.label_ids ?? []), row.id!] : (draft.label_ids ?? []).filter(id => id !== row.id) })} /><span>{row.name}</span></label>)}</fieldset>
        {accountHasFolders && providerDestinationPicker(t.providerFolder, t.providerFolderHint,
          (providerFolders.data ?? []).filter(folder => folder.name), draft.provider_folder ?? null,
          (key, name) => update({ provider_folder: key || null, provider_folder_name: name, archive: false, trash: false }))}
        {accountHasLabels && providerDestinationPicker(t.providerLabel, t.providerLabelHint,
          (providerLabels.data ?? []).map(label => ({ key: label.id, name: label.name })), draft.provider_label_id ?? null,
          (key, name) => update({ provider_label_id: key || null, provider_label_name: name }))}
        <div className="le-rule-switches">{([['mark_read', t.markRead], ['mark_unread', t.markUnread], ['archive', t.archive], ['trash', t.trash], ['flag', t.flag], ['is_active', t.active]] as const).map(([key, label]) => {
          const checked = key === 'is_active' ? draft.is_active ?? true : draft[key] ?? false
          return <Switch key={key} checked={checked} label={label} onChange={next => update(key === 'mark_read' ? { mark_read: next, mark_unread: false } : key === 'mark_unread' ? { mark_unread: next, mark_read: false } : key === 'archive' ? { archive: next, trash: false, ...(next ? clearProviderDestination : {}) } : key === 'trash' ? { trash: next, archive: false, ...(next ? clearProviderDestination : {}) } : { [key]: next })} />
        })}</div>
        <TextField type="number" label={t.priority} value={draft.position ?? 0} onChange={event => update({ position: Number(event.target.value) })} />
        </fieldset>
        {/* Keep focus on Save or Preview during the request. The executing guard blocks repeat actions. */}
        <div className="le-prompt-actions"><Button type="submit" variant="primary" aria-disabled={busy || undefined} aria-describedby={!hasAction(draft) ? targetHintId : undefined} disabled={sourceInitializing || editorBlocked || invalidConditions || !draft.name.trim() || !hasAction(draft) || saveBlocked}>{editing ? t.save : t.addRule}</Button>
        <Button type="button" variant="secondary" aria-disabled={busy || undefined} disabled={sourceInitializing || editorBlocked || invalidConditions || !draft.name.trim()} onClick={() => { void execute('preview') }}>{t.preview}</Button>
        <Button type="button" variant="ghost" disabled={busy} onClick={cancel}>{t.cancel}</Button></div>
        {!hasCondition && <p className="le-hint">{t.conditionRequired}</p>}
        {!hasAction(draft) && <p id={targetHintId} className="le-hint">{editing ? t.ruleTargetRequiredEdit : t.ruleTargetRequired}</p>}
        {matched !== undefined && <div role="status"><p>{t.matches(matched.matched)}</p>{matched.already_filed > 0 && <p>{t.alreadyFiledMatches(matched.already_filed)}</p>}</div>}
      </form>}
    </section>
  }
  return <section className="le-prompts"><div className="le-prompt-actions"><h2 className="heading">{t.rules}</h2><Link className="le-btn le-btn--primary" to="/settings/rules/new">{t.addRule}</Link></div><p>{t.ruleDelay}</p>
    {listNotices}
    {rules.isPending && <p role="status">{t.loading}</p>}{(error || rules.isError || destinations.isError || accounts.isError) && <Notice tone="danger">{t.error}</Notice>}
    {rules.data?.length === 0 && <p>{t.ruleEmpty}</p>}
    {rules.data && rules.data.length > 0 && <ul className="le-rule-list">{sortNamed(rules.data, locale).map((row, index) => {
      const ids = `${rowIds}-${index}`, paused = row.is_active === false
      return <li className="le-prompt-row le-rule-row" key={row.id}>
        <div className="le-rule-head"><Link className="le-rule-link" to="/settings/rules/$ruleId" params={{ ruleId: row.id ?? '' }} aria-describedby={`${ids}-state ${ids}-summary`}><strong>{row.name}</strong></Link><Tag className="le-rule-state"><span id={`${ids}-state`}>{paused ? t.disabled : t.enabled}</span></Tag></div>
        <Menu placement="down-end" trigger={props => <IconButton {...props} className="le-rule-more" label={t.moreRule(row.name)} icon="more-horizontal" size={coarse ? 'lg' : 'md'} />} items={[
          { label: t.apply, icon: 'play', disabled: paused, hint: paused ? t.ruleInactive : undefined, onSelect: () => { setQueued(undefined); setApplyConflict(false); setApplyStale(false); setInactiveError(false); setApplying(row) } },
          { label: t.outcomes, icon: 'list-checks', checkable: 'checkbox', checked: showRuns === row.id, onSelect: () => setShowRuns(showRuns === row.id ? undefined : row.id) },
          { label: t.deleteRule, icon: 'trash-2', tone: 'danger', onSelect: () => setDeleting(row) },
        ]} />
        {ruleSummary(row, `${ids}-summary`)}
        {showRuns === row.id && <div className="le-rule-runs" aria-label={t.outcomes} role="group">
        {runs.isPending && <p role="status">{t.loading}</p>}
        {runs.isError && <p role="alert">{t.error}</p>}
        {runs.data?.length === 0 && <p>{t.noRuns}</p>}
        {runs.data?.map(run => <div key={run.id} className="le-filing-summary"><p>{run.status === 'unknown' ? t.unknown : run.status === 'skipped_stale' ? t.stale : run.status === 'skipped_conflict' ? t.conflict : run.status === 'skipped_imap_rebuild' ? `${t.imapRebuild} ${t.account}: ${runAccount(run.account_id)}` : run.status === 'skipped_initial_import' ? `${t.initialImport} ${t.account}: ${runAccount(run.account_id)}` : run.status !== 'done' ? t.pending : overriddenKind(run.provider_results_json) ? (overriddenKind(run.provider_results_json) === 'folder' ? t.folderOverridden : t.moveOverridden) : /"skipped_(?:unsupported|inventory|permission)"/u.test(run.provider_results_json ?? '') ? t.skipped : /"(?:reconciled|partial)(?:_permission)?"/u.test(run.provider_results_json ?? '') ? t.providerIncomplete : t.completed}</p>
          {run.status !== 'done' && overriddenKind(run.provider_results_json) && <small>{overriddenKind(run.provider_results_json) === 'folder' ? t.folderOverridden : t.moveOverridden}</small>}
          {['done', 'local_done', 'unknown'].includes(run.status ?? '') && (!run.provider_results_json?.includes('overridden') || row.label_ids?.length) && <small>{t.localDone}</small>}
          {providerOutcomes(run.provider_results_json, row).map(detail => <small key={detail}>{detail}</small>)}</div>)}
        </div>}
      </li>
    })}</ul>}
    {applying && <PreferenceDialog title={t.applyTitle} close={() => { if (!busy) setApplying(undefined) }}><p>{applying.name}. {t.applyDescription}</p>{applyPreview.isPending && <p role="status">{t.loading}</p>}{(applyStale || applyPreview.isError) && <Notice tone="danger" action={{ label: t.retryPreview, onClick: () => { void retryApplyPreview() } }}>{errorCode(applyPreview.error) === 'rule_inactive' ? t.ruleInactive : t.applyConflict}</Notice>}{!applyStale && !applyPreview.isError && applyPreview.data && <div role="status"><p>{t.matches(applyPreview.data.matched)}</p>{applyPreview.data.already_filed > 0 && <p>{t.alreadyFiledMatches(applyPreview.data.already_filed)}</p>}</div>}<div className="le-dialog-actions"><Button variant="secondary" onClick={() => setApplying(undefined)}>{t.cancel}</Button><Button variant="primary" disabled={busy || applyStale || applyPreview.isError || !applyPreview.data || applyPreview.isFetching} onClick={() => { void execute('apply') }}>{t.apply}</Button></div></PreferenceDialog>}
    {deleting && <PreferenceDialog title={t.deleteRule} close={() => { if (!busy) setDeleting(undefined) }}><p>{deleting.name}</p><div className="le-dialog-actions"><Button variant="secondary" onClick={() => setDeleting(undefined)}>{t.cancel}</Button><Button variant="danger" disabled={busy} onClick={() => { void execute('delete') }}>{t.remove}</Button></div></PreferenceDialog>}
  </section>
}
