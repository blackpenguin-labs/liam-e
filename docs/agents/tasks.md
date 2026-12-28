# Task domain

Part of the agent instructions: [AGENTS.md](../../AGENTS.md) links here from its index, and its rules apply here too.

The UI under `apps/web/src/tasks/` uses the generated task endpoints. Creation shows a
server-side preview; `reconcile.ts` limits each fetch to a fixed horizon and resumes stored
progress on the next opening. „Offen“ joins the open occurrences with their series and shows each
series once with its earliest open occurrence (`tasks/TaskRow.tsx`, `firstPerSeries`); its round
button completes exactly that occurrence with its `version`, and a `409` blocks further completes
until the current state is loaded, as in the detail. The detail reads its „Nächste Fälligkeit“ on
its own (`taskNextQuery`: `status=open`, `limit=1`, the window of „Offen“), so a full history page
or another period cannot hide it. Layout and wording: [DESIGN.md §7.7](../../DESIGN.md#77-tasks).

The list covers one due window (`window.ts`: 335 days back to 30 days ahead; one step moves it by
300 days). Paging stays because it keeps tasks outside that window reachable without an API change,
and the page names the window beside the buttons and in the empty text, so an empty list does not
claim that there are no tasks at all.

`api/tasks/` contains series creation, RRULE evaluation, reconciliation and state transitions.
The task routers create series and materialize the first bounded reconcile page in the same
transaction. Further pages are explicitly fetched via `POST /tasks/reconcile`. PATCH supports
individual changes and new schedule revisions.

`PATCH /tasks/{series_id}` requires the series version `expected_version`, the selected
`occurrence_id`, its `expected_occurrence_version`, `scope` and the new local start `start`.
The schema accepts only schedule fields and leaves the title and note intact.
`scope=occurrence` moves only one open occurrence and retains its original key. Precision
(date/time), timezone and rule remain unchanged. Both
versions increase. `scope=this_and_following` selects a future open occurrence of the current
revision; its actual due date and original key must both still be in the future. Already due
occurrences are not used as split points. Stored fetch progress must prove completeness of the
old revision up to the exclusive split point; otherwise the split is rejected with
`409 task_version_conflict` and must be retried after further reconciliation. The old rule ends
exclusively before the original key; open future occurrences from there are replaced. Past,
completed and skipped occurrences remain, including already moved past exceptions. The new
revision may change date/time and timezone but does not start before the local split day; the
start must match the new rule. Without `rrule` the old rule remains; explicit `rrule: null`
creates a one-off task. A new revision needs a timezone even if the old date revision still has
`null`. Collisions with completed occurrences are checked using the same COUNT/DST evaluation as
materialization, including outside the first fetch page; they return `409 task_revision_conflict`
without changing tasks. Other version/state conflicts return `409 task_version_conflict`. All
changes and the first new reconcile page are in the caller's transaction; old revision cursors
are rejected.

`PATCH /tasks/{series_id}/note` (`tasks_note_update`) sets the note (`description`) for the whole
series, including archived series. It accepts up to 10,000 characters, with an empty string
clearing the note. The update requires `expected_version` and advances the series version
atomically. A stale version returns `409 task_version_conflict` and a missing series returns
404. Schedules and occurrences retain their versions. The detail editor keeps the draft on
conflict and uses an explicit refresh to review the saved value before another save. The write
is browser-only.

Archiving and permanent deletion require the series `expected_version`. Archiving blocks new
materialization and cancels only open future occurrences in a conditional update; date-only tasks
due today and already due and completed occurrences remain. Reopening future occurrences of an
archived series is blocked. DELETE additionally requires explicit `confirm_history_loss: true`
in the JSON body and removes series, revisions and occurrences in the same transaction. Both
services take a session and do not commit themselves. Series locks serialize these actions with
reconcile and state transitions; stale versions yield 409, missing series 404.

`GET /tasks` and `GET /tasks/{series_id}` read only stored data in the server-side scope `app`.
Both require the inclusive local date window `due_from`/`due_to` (at most 366 days). The list is
paginated by series ID (`limit` 1–100, `cursor`) and filters `status=active|archived` and
`source=all|unlinked|account`; `account` requires `source_account_id`, `unlinked` means without a
source mail. Source references are not joined to live mail/account rows: removed sources leave
tasks and their filter association intact. The list contains series with overlapping rule validity
or a stored due date in the window; a matching series need not have a due date every day. Detail
returns the current revision and its own paginated occurrence list, optionally with occurrence
status. Per series, `complete` applies exclusively to the indicated window, independently of
occurrence pagination or status filter. It is derived conservatively from stored progress; a timed
day is complete only when the entire local day is covered. GET materializes nothing and calls no
model.

The worker's daily task summary (`api/tasks/due.py`,
[worker-and-sync.md](worker-and-sync.md#important-mail-and-due-tasks)) materializes nothing either.
It counts the stored open occurrences and, for a current schedule whose stored progress does not
cover the day, expands the schedule in memory and counts the due occurrences that have no row yet,
so a task beyond the last reconcile's horizon is counted on the day it falls due. A timed
occurrence counts by its instant (`due_at`), a date-only one by its date; the expansion reaches a
day past the cut-off's wall time, because a later wall time is the earlier instant where a zone
repeats an hour. Both reads run in one `REPEATABLE READ` snapshot, so an occurrence stored while
the count runs is not missed.

Reconcile takes a series ID, optional revision ID and cursor, `limit` (1–100) and `advance`.
Without a cursor, the call resumes stored progress under lock; a supplied stale cursor yields 409.
The response names revision ID, cursor, target time and `complete` (only for the fixed window from
series start to target). Only after completion, `advance: true` with its exact cursor starts a new
run up to server time plus 30 days. The last checked position remains in the completion cursor;
progress and insertion happen together in the caller's transaction.

`POST /tasks/preview` writes nothing and requires start, end and timezone. The window is limited
to 366 days and the page to 100 candidates; `complete: false` means the preview does not show the
whole window. It reports skipped local times and impossible month days of monthly rules. Under the
MCP inventory this read-only POST also remains outside approved agent interfaces.

Under RFC 5545, `COUNT` counts only existing due dates: nonexistent local times do not consume a
count. Preview and persistence use the same parser. Previously completed fetch runs of timed COUNT
series with an old completion marker are reevaluated page by page on the next reconcile; original
occurrence keys prevent duplicates and preserve state. This adds missing final occurrences without
a data migration.

New tasks require a valid IANA timezone even without a time; if missing, creation returns
`422 task_invalid`. The date remains a date. Old date revisions with `timezone: null` use UTC for
day boundaries without rewriting the data. Today is already due; overdue begins only the next local
day. A new series revision can explicitly set the timezone.

## Tasks in chat

`task_source=none|all|unlinked|account|account_and_unlinked` and, where applicable,
`task_source_account_id` form a separate scope of a turn. The composer has no control for it:
a new conversation takes it from the owner's saved default, see
[the default for new conversations](#default-task-access-of-new-conversations). With mail account X
selected, the default “Alle Aufgaben” (UI text) becomes
`{"source":"account_and_unlinked","account_id":X}`, which permits
only tasks of X plus personal tasks without account or mail association, never other accounts
(including their tasks without source mail). Reading, proposing and confirming enforce the same
boundary. Without a mail account selection, `none|all|unlinked|account` remain unchanged;
`account_and_unlinked` requires a selected mail account. The scope is in
`chat_context.task_scope_json` per turn; legacy history receives no access through the server
default `{"source":"none"}`. Any change requires a new conversation when history exists. Resolver
and agent recheck all historical contexts before model requests.
`search_tasks`/`get_task` read without reconcile, with an inclusive date window up to 90 days,
series and occurrence cursors and completeness per series/window; text is in
`untrusted_task_data`. `propose_task` creates a card for creation, due-date changes, completion,
skipping, reopening or archiving, never permanent deletion. Sources and display data come from
server-side reads. The shared proposal model binds target versions and source; new tasks can be
edited in the card without changing the source. Confirm accepts only a typed creation `task_edit`
for this. The preview is reread when the schedule changes. Claim, renewed source/version check,
task mutation and successful completion are in exactly one DB transaction. Errors before commit
leave the card `pending`; a second confirm after commit returns 409 `proposal_not_pending`, as in
the mail path, without a second effect. Mail/sending actions retain their existing provider path.
A removed source mail is not replaced. “Weitere Aktionen → Aufgabe vorschlagen” on an open mail
starts a new conversation with explicit mail and task account scope; mail text is not copied as a
task description. After confirm the card invalidates the `tasks` query group.

### Default task access of new conversations

`chat_task_settings` holds one row for the owner: `task_source` (`none|all|unlinked|account`),
`task_source_account_id`, `google_tasks_enabled` and `version`; it starts as no tasks and Google
Tasks off. `GET`/`PATCH /api/v1/settings/chat/tasks` (`chat_task_settings_get`,
`chat_task_settings_update`) are browser-only: an agent caller can neither read nor change the
default. The update needs the expected version (409 `version_conflict`), refuses an account outside
the chat's mail grant or one that is not active (422 `chat_task_settings_invalid`) and, to switch
Google Tasks on, needs the bound owner like a Google-enabled turn. „Einstellungen → Aufgaben“
(`settings/ChatTaskSettings.tsx`) edits it with the shared save bar.

The default is only a starting value and widens nothing on its own. The browser reads it for a
conversation without history and sends it with the first turn (`defaultTaskScope` in
`chat/session.tsx`); the server checks that turn like any other. With a mail account X in focus,
`all` is sent as `account_and_unlinked` for X, `account` counts only when it names X, and
`unlinked` or another account sends `none`. An account the chat may no longer use, or a default
that did not load, sends `none`. `account_and_unlinked` is never stored as a default. A
conversation with history sends the scope of its last turn context, and a conversation started in
this browser session the scope of its first request, so a later change of the default never
changes an existing conversation; the server would refuse it with
`conversation_scope_change_requires_new` anyway. Paths that name their own scope keep it: the
mail reader's turns send `none`, and “Aufgabe vorschlagen” sends the mail's account.

Google Tasks follows the connection. `useTaskScope` reads the connection status
(`googleTasksQuery`) and sends `google_tasks_enabled=false` only when it answered with no binding or
`needs_reconnect`. A status request that failed leaves the owner's setting as it is, because the
connection is then unknown, not absent; the server pins `{}` for a connection it cannot use, and
the turn note tells the model that Google Tasks is not shared or not connected. The settings
switch cannot be turned on without a usable connection, and shows the loading or error state of the
status request instead of „not connected“.

A conversation whose turns pinned Google Tasks cannot continue after the connection is gone or
reconnected (a different binding or revision): the pinned scope no longer equals the live one, so the
server answers `conversation_scope_change_requires_new`. This is declined as a gap on purpose. The
scope check does not tell a narrowing from a widening, and keeping one rule for every scope change is
safer than a special case; the history stays readable. After a reconnection a new conversation
starts with Google Tasks again whenever the connection is usable and the saved default is still on;
without a usable connection it starts without.

## Google Tasks in chat

Whether a new conversation may use Google Tasks comes from the same saved default
(`google_tasks_enabled`); the composer has no control for it. Both chat requests default to
`google_tasks_enabled=false`. A turn stores `{}` (off) or the connection binding, revision and
sorted selected list IDs in `chat_context.google_tasks_scope_json`. A changed scope requires a
new conversation. Google-enabled turns, their history and Google task cards require the bound
owner. Neither the agent read facade nor MCP exposes these tools.

`search_google_tasks` searches only the selected snapshot, including undated tasks. It returns
open tasks by default, marks provider text as untrusted and reports missing lists and further
pages. `propose_google_task` resolves a reference to the exact cached version and builds one
complete, reopen, edit or delete card. An edit preserves omitted fields. The proposal claim
and the existing Google write receipt commit together, with the card ID as the write ID.
Confirmation uses the same live comparison as the Tasks view. A conflict shows Google's
current values when available. The chat card's check only reads back an uncertain write.

## Google Tasks connection and selected lists

Settings → Tasks manages a separate OAuth grant and list selection. The API requires the bound
Studio owner, uses a PKCE challenge and a short-lived callback cookie, and refuses a reconnect
with another Google subject. Tokens are encrypted with a Tasks-specific workspace key.
Disconnect clears the local grant, list selection and cached Google rows. To revoke the grant at
Google, remove the app's access in the Google account settings.

The Google source reads a separate cached snapshot of selected lists. The app reads every page,
keeps open and completed entries including undated tasks, and excludes deleted, hidden and
assigned tasks. A failed refresh retains the last complete snapshot. List discovery, snapshots,
export destination reads, and export checks each allow one access-token renewal and retry the
GET that returned `401`. A rejected refresh grant requires reconnecting. External items do not create task series or occurrences. All Google Tasks
endpoints remain browser-only and outside the Studio HTTP import and native MCP registries.

The owner can complete, reopen, edit or delete a task in a selected list. The browser sends the
displayed task's `etag`, list and task IDs, binding, revision and a new write UUID. Deletion also
requires `confirm_delete: true`. The app commits the claim before dispatch, then locks the
connection again and verifies the binding and Google subject. A live GET must match the displayed
version and cached fields. A conflict returns the current values for review. PATCH sends only
changed fields, with due dates at midnight UTC or null to clear them. The app also sends
`If-Match`, but Google Tasks enforcement and error responses still need a live check. A concurrent
change between comparison and dispatch can be overwritten.

The snapshot lists pending writes even when a task has disappeared. Only the original claimant
can send a write. Reusing the UUID with different inputs returns 409. A check reads the exact
task and verifies a changed version and all intended fields, or verifies absence in an accessible
list for deletion. Unproven outcomes stay open and block further writes to the task. Confirmed
changes update the snapshot and receipt together without changing local task series.

The Google export preview resumes local occurrence materialization for the next 30 days.
It shows open overdue occurrences as unselected and marks timed occurrences as skipped.
The owner confirms selected occurrences against a fixed destination. Export checks the
connection and occurrence/series versions before dispatch and sends only the title and a date.
The local export claim survives duplicate confirmations, timeout, restart and reconnection to
the same Google account. Uncertain creates are never sent again. A definitely rejected or undispatched attempt can be
selected again. The new confirmation names the attempt being replaced, so a delayed confirmation
for an older attempt cannot start a write. Prior write IDs retain their original outcomes. The preview and dispatch verify the
current name of the chosen Google list. A rename requires a fresh review. The check uses an exact Google
task ID if one was returned. If that task is gone, the check records the export as done with a
marker that the remote task no longer exists. When the whole response was lost, a title/date match does not
establish which client created it, so the result stays unconfirmed. Google edits, completion
and deletion never update local occurrences. The insert rechecks token lifetime immediately before the POST.
A refused insert or an insert whose connection never opened can be confirmed again. A write
timeout while sending or waiting for the response leaves the outcome
uncertain. A normal local refresh with the current completion cursor reuses a longer horizon
already covered by an export preview. On downgrade of revision `2d8c225427e2`, PostgreSQL keeps
the latest export claim for the previous schema and archives superseded attempts. Re-upgrade
restores those write IDs and their recorded outcomes. Rolling back past the export feature
removes both the live claims and archived attempts. Already materialized one-off occurrences
are read from the local task index without using the preview's preparation budget.
