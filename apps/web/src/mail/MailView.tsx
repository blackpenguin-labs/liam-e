import { useQuery, useQueryClient, type InfiniteData } from '@tanstack/react-query'
import { useNavigate, useRouter, useSearch } from '@tanstack/react-router'
import { useEffect, useRef, useState } from 'react'
import { retryUnlessIdentityRefused } from '../api/callerIdentity'
import type { MessagePageOut } from '../api/generated/types.gen'
import { calendarSettingsQuery, chatCalendarSourcesQuery, chatSettingsQuery, MessageNotFoundError, messageQuery, messagesInfiniteQuery, summaryQuery } from '../api/queries'
import { retryHelps, useChatSession } from '../chat/session'
import { Avatar, Button, IconButton, Menu, Notice, Tag, Tooltip } from '../ds'
import { providerLabel } from '../ds/providerLabel'
import { useI18n } from '../i18n/I18n'
import { formatMailTime } from '../i18n/format'
import { useBreakpoint, useCoarsePointer } from '../shell/useBreakpoint'
import { toMessageFilters, isNamedFolderCategory, type InboxSearch } from './filters'
import { InsightBox, type FollowupHandlers } from './InsightBox'
import { ReplyDialog, type ReplyEditor } from './ReplyDialog'
import { OriginalDialog } from './OriginalDialog'
import { gmailActionHint } from './gmailActionHint'
import { ActionToast } from './ActionToast'
import { Attachments } from './Attachments'
import { MailHtml } from './MailHtml'
import { useMailActionsContext } from './useMailActions'
import { FilingMenu } from './FilingMenu'
import { FilingTags } from './FilingTags'
import { foldersQuery } from '../settings/mailQueries'
import { shortcutHint } from './inboxShortcuts'
import { QuickActions } from './QuickActions'
import { CreateFilingDialog } from './CreateFilingDialog'

export function MailView({ id }: { id: string }) {
  const { texts, locale } = useI18n()
  const client = useQueryClient(), router = useRouter(), navigate = useNavigate()
  const search = useSearch({ strict: false }) as InboxSearch
  const breakpoint = useBreakpoint(), coarse = useCoarsePointer()
  const split = breakpoint === 'desktop' || breakpoint === 'wide'
  const message = useQuery({ ...messageQuery(id), retry: retryUnlessIdentityRefused(2, error => !(error instanceof MessageNotFoundError)) })
  const summary = useQuery(summaryQuery())
  const destinations = useQuery(foldersQuery())
  // Insight chips start a chat turn about this mail: offer them only where that turn can act (#341).
  const chatGrant = useQuery(chatSettingsQuery())
  const calendarSettings = useQuery(calendarSettingsQuery()), calendarSources = useQuery(chatCalendarSourcesQuery())
  const { run, checkCapacity, notify } = useMailActionsContext()
  const { state, send, retry, retryWithoutPreferences } = useChatSession()
  const [started, setStarted] = useState(false)
  const [editor, setEditor] = useState<ReplyEditor>()
  const [original, setOriginal] = useState<string | null>(null)
  const [createFiling, setCreateFiling] = useState<{ messageId: string; kind: 'folder' | 'label' }>()
  // The dialog belongs to the mail it was opened for: moving to another mail (browser back) closes it.
  if (editor && editor.id !== id) setEditor(undefined)
  if (original !== null && original !== id) setOriginal(null)
  if (createFiling && createFiling.messageId !== id) setCreateFiling(undefined)
  const opened = useRef(new Set<string>())
  const busy = state.phase === 'working' || state.phase === 'streaming'
  const data = message.data
  const account = summary.data?.accounts.find(item => item.id === data?.account_id)
  const capabilities = account?.action_capabilities
  // The detail returns the folder as a category, never the raw PROVIDER: key. The backend
  // refuses archive, trash and spam for mail in a named provider folder, so the reader does
  // not offer them there; read status, star and undo of the move stay available.
  const namedFolder = isNamedFolderCategory(data?.folder)
  const sent = data?.folder === 'sent'
  const readKind = data?.is_read ? 'mark_unread' : 'mark_read'
  const flagKind = data?.is_flagged ? 'unflag' : 'flag'
  const actionHint = gmailActionHint(account, texts)
  const unsupported = texts.errors.provider_action_unsupported
  const hint = actionHint ?? unsupported
  useEffect(() => {
    if (!data || !summary.data || sent || data.local_reference_only || opened.current.has(id)) return
    opened.current.add(id)
    if (!data.is_read && capabilities?.mark_read !== false) void run(id, 'mark_read', { silent: true })
  }, [id, data, sent, summary.data, capabilities, run])
  useEffect(() => {
    if (started && state.conversationId) {
      setStarted(false)
      void navigate({ to: '/chat/$conversationId', params: { conversationId: state.conversationId } })
    }
  }, [started, state.conversationId, navigate])
  const back = () => { void navigate({ to: '/mail', search }) }
  const start = (text: string) => {
    if (busy || !data) return
    setStarted(true)
    // Mail reader turns name their task access: a choice left on the start page belongs to that composer.
    void send({ text, context_message_id: id, account_id: data.account_id, task_source: 'none' })
  }
  const remove = (kind: 'archive' | 'trash' | 'spam') => {
    if (sent || namedFolder) { notify(texts.proposalErrors.action_unsupported); return }
    if (capabilities?.[kind] === false) { notify(kind === 'spam' ? unsupported : hint); return }
    if (!checkCapacity()) return
    const list = client.getQueryData<InfiniteData<MessagePageOut>>(messagesInfiniteQuery(toMessageFilters(search)).queryKey)
    const items = list?.pages.flatMap(page => page.items) ?? []
    const index = items.findIndex(item => item.id === id)
    const next = split && index >= 0 ? items[index + 1]?.id ?? items[index - 1]?.id : undefined
    const destination = next ? `/mail/${encodeURIComponent(next)}` : '/mail'
    if (next) void navigate({ to: '/mail/$messageId', params: { messageId: next }, search })
    else back()
    void run(id, kind).then(restored => {
      if (split && restored && router.state.location.pathname === destination) void navigate({ to: '/mail/$messageId', params: { messageId: id }, search: true })
    })
  }
  const ask = () => { void navigate({ to: '/', search: { about: id } }) }
  const proposeTask = () => {
    if (busy || !data) return
    setStarted(true)
    void send({ text: texts.taskChat.prompt, context_message_id: id, account_id: data.account_id,
      task_source: 'account', task_source_account_id: data.account_id })
  }
  const iconSize = !split || coarse ? 'lg' : 'md'
  const inChat = Boolean(data && chatGrant.data?.account_ids.includes(data.account_id))
  // Known to be outside the chat grant: chat-started actions are disabled with the reason instead of failing on click.
  // Cached grant data still counts after a failed refresh.
  const unverified = data?.chat_reference === false
  const outsideChat = (chatGrant.data !== undefined && !inChat) || unverified
  const outsideReason = unverified ? texts.mail.chatUnverified : texts.errors.chat_account_not_granted
  const defaultCalendar = calendarSources.data?.find(source => source.id === calendarSettings.data?.default_source_id)
  const calendarWritable = Boolean(defaultCalendar?.is_active && defaultCalendar.chat_access === 'writable')
  const followups: FollowupHandlers = !inChat || outsideChat ? {} : {
    create_task: proposeTask, sender_mails: () => start(texts.mail.senderMailsPrompt),
    ...(calendarWritable ? { add_to_calendar: () => start(texts.mail.calendarPrompt) } : {}),
    ...(data?.can_unsubscribe ? { unsubscribe: () => start(texts.mail.unsubscribePrompt) } : {}),
  }
  const actions = data && !data.local_reference_only && <>
    <FilingMenu ids={[id]} messages={[data]} compact iconSize={iconSize} showShortcuts={split} create={[{ label: texts.mailFiling.createFolderForMail, icon: 'folder', onSelect: () => setCreateFiling({ messageId: id, kind: 'folder' }) }, { label: texts.mailFiling.createLabelForMail, icon: 'tag', onSelect: () => setCreateFiling({ messageId: id, kind: 'label' }) }, { label: texts.mailFiling.createRuleForMail, icon: 'list-checks', onSelect: () => { void navigate({ to: '/settings/rules/new', search: { source_mail: id } }) } }]} />
    {!sent && !namedFolder && <IconButton label={texts.controls.archive} icon="archive" size={iconSize} shortcut={split ? shortcutHint('archive', locale) : undefined} disabled={capabilities?.archive === false} tip={capabilities?.archive === false ? hint : undefined} onClick={() => remove('archive')} />}
    {!sent && <IconButton label={data.is_read ? texts.controls.markUnread : texts.controls.markRead} icon="mail-open" size={iconSize} shortcut={split ? shortcutHint('read', locale) : undefined} disabled={capabilities?.[readKind] === false} tip={capabilities?.[readKind] === false ? hint : undefined} onClick={() => { void run(id, readKind) }} />}
    {!sent && !namedFolder && <IconButton label={texts.controls.trash} icon="trash-2" size={iconSize} tone="danger" shortcut={split ? shortcutHint('trash', locale) : undefined} disabled={capabilities?.trash === false} tip={capabilities?.trash === false ? hint : undefined} onClick={() => remove('trash')} />}
    <Menu placement={split ? 'down-start' : 'down-end'} trigger={props => <IconButton {...props} label={texts.mail.more} icon="more-horizontal" size={iconSize} disabled={busy} />} items={[{ label: texts.taskChat.ask, icon: 'check', disabled: outsideChat, hint: outsideChat ? outsideReason : undefined, onSelect: proposeTask }, ...(!sent ? [{ label: texts.mail[flagKind], icon: 'flag' as const, disabled: capabilities?.[flagKind] !== true, hint: capabilities?.[flagKind] === false ? hint : undefined, onSelect: () => { void run(id, flagKind) } }] : []), { label: texts.mail.forward, icon: 'forward', disabled: outsideChat, hint: outsideChat ? outsideReason : undefined, onSelect: () => start(texts.mail.forwardPrompt) }, { label: texts.mail.unsubscribe, icon: 'newspaper', disabled: outsideChat || !data.can_unsubscribe, hint: outsideChat ? outsideReason : data.can_unsubscribe ? undefined : texts.mail.unsubscribeUnavailable, onSelect: () => start(texts.mail.unsubscribePrompt) }, ...(!sent && !namedFolder ? [{ label: texts.mail.spam, icon: 'ban' as const, disabled: capabilities?.spam === false, hint: capabilities?.spam === false ? unsupported : undefined, onSelect: () => remove('spam') }] : []), { label: texts.mail.original, icon: 'file-code', disabled: !data.can_show_original, hint: data.can_show_original ? undefined : texts.mail.originalUnavailable, onSelect: () => setOriginal(id) }]} />
  </>
  // Keep the reviewed envelope fixed even if the message refreshes behind the dialog.
  const reply = data && !data.local_reference_only && !sent ? data.reply : null
  const replyButtons = reply && <div className="le-reply-actions">
    <Button variant="primary" icon="reply" onClick={() => setEditor({ id, preview: reply, mode: 'reply' })}>{texts.mail.reply}</Button>
    {reply.cc.length > 0 && <Button variant="secondary" onClick={() => setEditor({ id, preview: reply, mode: 'reply_all' })}>{texts.mail.replyAll}</Button>}
  </div>
  const chatButtons = data && !data.local_reference_only && <>
    <Tooltip content={outsideChat ? outsideReason : texts.mail.askTip}><Button variant="secondary" icon="message-circle" className={split ? 'le-btn--sm' : ''} disabled={busy || outsideChat} onClick={ask}>{texts.mail.askInChat}</Button></Tooltip>
    <Tooltip content={outsideChat ? outsideReason : texts.mail.draftTip}><Button variant={reply ? 'secondary' : 'primary'} icon="pencil" className={split ? 'le-btn--sm' : ''} disabled={busy || outsideChat} onClick={() => start(texts.mail.draftPrompt)}>{texts.mail.draftReply}</Button></Tooltip>
  </>
  // Phones put account and time below the sender, so the name keeps the first line.
  const meta = data && <>{account && <Tag tone="on-surface" dot={data.color_index}>{providerLabel(account)}</Tag>}{data.internal_date && <time className="small le-muted le-num" dateTime={data.internal_date}>{formatMailTime(new Date(data.internal_date), new Date(), undefined, locale)}</time>}</>
  return <div className="le-mail-view">
    <div className="le-topbar le-mail-topbar">{!split && <IconButton label={texts.mail.back} icon="arrow-left" size="lg" onClick={back} />}{!split && <span className="le-grow" />}{actions}{split && <><span className="le-grow" />{data && chatButtons}</>}</div>
    <div className="le-mail-scroll">
      {data && !sent && !data.local_reference_only && actionHint && capabilities && Object.values(capabilities).every(supported => !supported) && <div className="le-mail-action-notice">
        <Notice tone="info" action={account?.provider_actions_blocked ? { label: texts.shell.accounts, onClick: () => { void navigate({ to: '/accounts' }) } } : undefined}>
          {account?.provider_actions_blocked ? actionHint : texts.mail.studioGmailActionsUnavailable}
        </Notice>
      </div>}
      {started && state.phase === 'error' && !state.conversationId && <Notice tone="danger" action={state.errorCode === 'preferences_unavailable' ? { label: texts.preferences.continueWithout, onClick: () => { void retryWithoutPreferences() } } : state.errorCode === 'chat_account_not_granted' ? { label: texts.chatAccounts.section, onClick: () => { void navigate({ to: '/settings/chat' }) } } : !retryHelps(state.errorCode) ? undefined : { label: texts.chat.retry, onClick: () => { void retry() } }}>{texts.errors[state.errorCode ?? 'internal']}</Notice>}
      {message.isPending && <><span className="le-sr" role="status">{texts.mail.loading}</span><div className="le-mail-placeholder" aria-hidden="true"><div className="le-mail-placeholder-head"><span /><div><span /><span /></div></div><span /><span /><span /><span /></div></>}
      {message.isError && <div className="le-mail-error">{message.error instanceof MessageNotFoundError ? <Notice tone="danger" action={{ label: texts.mail.toInbox, onClick: back }}>{texts.proposalErrors.item_gone}</Notice> : <><Notice tone="danger" action={{ label: texts.chat.retry, onClick: () => { void message.refetch() } }}>{texts.mail.loadError}</Notice><Button variant="secondary" className="le-mail-to-inbox" onClick={back}>{texts.mail.toInbox}</Button></>}</div>}
      {data && <article className="le-mail-article"><h1 className="title">{texts.mail.subjectText(data.subject)}</h1><div className="le-mail-header"><Avatar name={data.sender_name || data.sender_address} address={data.sender_address} colorIndex={data.color_index} size="lg" /><div className="le-mail-sender"><div className="body-strong">{data.sender_name || data.sender_address}</div>{breakpoint === 'mobile' ? <div className="le-mail-meta">{meta}</div> : <div className="small le-muted le-mail-address">{data.to.length ? texts.mail.addressTo(data.sender_address, data.to.join(', ')) : data.sender_address}</div>}</div>{breakpoint !== 'mobile' && meta}</div>
        <div className="le-mail-filing"><FilingTags folderId={data.app_folder_id} labelIds={data.app_label_ids} destinations={destinations.data ?? []} />{!data.local_reference_only && <QuickActions messages={[data]} showEmpty labelled onSuccess={() => notify(texts.mailFiling.done, 'success')} />}</div>
        {outsideChat && !data.local_reference_only && <p className="le-hint" role="note">{outsideReason}</p>}
        {data.local_reference_only ? <Notice tone="info">{texts.mail.localReference}</Notice> : <InsightBox id={id} followups={followups} />}
        <MailHtml key={id} id={id} text={data.body_text} localOnly={data.local_reference_only ?? false} />
        {/* Attachments are readable exactly where the original is (the API applies the same rule). */}
        {data.attachments.length > 0 && <Attachments key={id} messageId={id} items={data.attachments} downloadable={data.can_show_original ?? false} />}
      </article>}
    </div>
    {editor?.id === id && <ReplyDialog editor={editor} onClose={() => setEditor(undefined)} onSent={() => {
      setEditor(undefined)
      notify(texts.mail.replySent, 'success')
    }} />}
    {original === id && data?.can_show_original && <OriginalDialog id={id} onClose={() => setOriginal(null)} />}
    {createFiling?.messageId === id && <CreateFilingDialog messageId={id} kind={createFiling.kind} onClose={() => setCreateFiling(undefined)} onSuccess={() => notify(texts.mailFiling.done, 'success')} />}
    {!split && <ActionToast inline />}
    {!split && chatButtons && <div className="le-mail-bottom">{chatButtons}</div>}
    {replyButtons}
  </div>
}
