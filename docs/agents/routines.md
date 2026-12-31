# Routines: scheduled read-only chat runs (#304)

Part of the agent instructions: [AGENTS.md](../../AGENTS.md) links here from its index, and its rules apply here too.

A routine is a stored prompt that the worker runs as an ordinary chat turn on a schedule, for
example a briefing every morning. Each run starts its own new conversation and ends with one
notification that opens it. The feature is the tables, the worker lane, the browser-only API, the
settings pages (#305, [Web and chat](#web-and-chat)) and the chat card that proposes a routine.

## What a routine turn may do

A routine turn goes through the same path as a turn the owner types: `resolve_context`, then
`run_turn_events`. Nothing in that path needs a request or a caller identity. The turn context is
marked with the run (`chat_context.routine_run_id`), and the conversation with the routine
(`chat_conversation.routine_id`). That marker is what limits the turn:

- **It never executes anything.** A proposal is stored as a pending card and stays one. The turn
  does not call `proposals.confirm_by_standing_approval` (`agent_tools._proposal`), and the claim
  refuses a standing claim for a card of a routine turn in its own transaction
  (`chat_message.claim_proposal_in_session`), whatever is approved. The owner's later click
  confirms the card through the normal confirm path.
- **No more than the chat may read now, and no more than the routine stores.** The scopes stored
  on the routine are a ceiling, checked when the routine is saved (`api/routines/service.py`) and
  again by every run (`chat_context.resolve` with `routine=`):
  - `account_ids`: the run reads the stored accounts that the chat grant holds at that moment
    (`null` means the whole grant). The stored list is recorded as `limit` in the turn's account
    scope, and `chat_settings.permits_context` compares the granted accounts within it. If none of
    the stored accounts is granted any more, the run fails with `chat_account_not_granted`. It
    never falls back to other accounts.
  - `calendar_source_ids`: stored calendars that are no longer readable are left out (`null` means
    every readable calendar). The stored selection also bounds what the turn learns about calendars
    it cannot read (`TurnContext.calendar_source_limit`). The lane reads the routine once per run
    and hands that row to both `resolve_context` and `run_turn_events(routine_row=)`, so the
    calendars the turn reads and this ceiling come from one version of the routine, whatever the
    owner saves meanwhile; a routine turn started without the row of its own routine gets an empty
    ceiling. `search_calendar`, `get_calendar_occurrence` and `collect_daily_briefing` count a
    paused, disconnected or unreadable calendar only if the routine stores it, and a write default
    outside the selection reads as not set (`write_default_status: missing`,
    `calendar_default_missing`). `propose_calendar_change` resolves the default within the stored
    selection before it compares anything with it (`calendar/chat.py`, `scoped_default`): a
    `source_id` the model names on its own gets `calendar_default_missing` or
    `calendar_default_unavailable` exactly like a call without one, `calendar_not_writable` where the
    default is readable but no longer writable, and `calendar_name_required` only where a usable
    default exists and is another calendar. The other reads of the default on
    the create path look it up among the turn's own calendars
    (`chat_target.appointment_destination`, `choice_for_clarification`), and update and delete read
    no default. The names that are recognized as calendars in the prompt are the
    names of the stored calendars and no other (`chat_target.name_limit`,
    `calendar_source.configured_names(ids)`), so the prompt is read the same whether or not a
    calendar outside the selection exists. An appointment that `propose_calendar_change` is to
    update or delete is looked up within the turn's calendars
    (`calendar_occurrence.get_visible(source_ids=)`): outside them it answers `calendar_event_gone`
    like one that does not exist, whatever source the model names. With zero stored calendars the
    turn learns nothing about the installation's calendars. A routine that follows every calendar
    gets what the owner's own turn gets.
  - `task_source` and `task_source_account_id`: the local task scope of a turn (`none`, `all`,
    `unlinked`, `account`); a task account outside the run's accounts fails the run.
  - App folders and labels belong to no account, so the account scope does not cover them: a
    routine turn without a mail account gets no name from `list_folders`, and `propose_filing`
    answers `no_valid_items` before a destination id is read.
  - A rule without an account applies to every active account, so `list_rules` shows it only
    while the turn's accounts are all the active ones (`rule_tools._scope`). For a routine run that
    would depend on the accounts outside its own: outside the stored `account_ids`, and outside
    the chat grant for a routine that follows the whole grant (`null`), because the grant need not
    hold every active account. No routine turn (`TurnContext.unattended`) therefore lists a rule
    for every account, and none reads the accounts to decide it. Only the owner's own turn
    reaches such a rule.
  - Nothing else in a run depends on whether a stored scope list is `null`, beyond what the list
    itself selects. `account_ids`: `null` selects the granted accounts, a list the granted ones
    within it, and every lookup reads through the resulting accounts; the `limit` in the account
    scope only tells `permits_context` which granted accounts the turn must still hold, and a
    stored list with no granted account left fails the run where `null` with an empty grant runs
    without mail. Both read the grant and nothing outside it. `calendar_source_ids`: there is no
    grant for calendars, so `null` stores every calendar of the installation and no calendar is
    outside it; the counts, names and write default a `null` routine learns are those of
    calendars it follows.
  - Every other lookup a routine turn can reach already answers for excluded data as for missing
    data, because it reads through the turn's accounts, calendars and task scope and has one code
    for both: mail and senders (`message_not_found`, `sender_not_found`), an account id the model
    names (`account_out_of_scope`), tasks (`task_not_found`, `task_invalid_or_out_of_scope`),
    a calendar id (`calendar_out_of_scope`) and an occurrence (`occurrence_not_found`). Account
    states, newsletter senders, the briefing and the scope note of the system prompt count only
    what is in scope.
  - A change of the grant, a calendar or the skill while the run is under way revokes its context
    like any other turn's, and the run fails with `context_revoked`.
- **Only changes inside its scopes.** It stores a card only for a change that stays inside the
  accounts, calendars and tasks it reads; the kinds are listed under
  [What a routine turn may propose](#what-a-routine-turn-may-propose).
- **No tools that need the owner.** Google Tasks needs the bound owner's session, so a routine
  turn never has a Google Tasks scope, and `search_google_tasks` and `propose_google_task` are
  neither offered nor executed (`UNATTENDED_EXCLUDED_TOOLS`).
- **No preference from a routine prompt.** The prompt is stored text, not the owner's new
  message: the turn schedules no extraction, and `preference_candidate.source` refuses a message
  of a routine turn as the source of a candidate.
- **A skill is resolved per run.** `skill_id` names a skill definition; the run uses its active
  revision and fails with the skill's code (`skill_not_found`, `skill_disabled`, …) when it is
  gone. The skill creator cannot be stored on a routine.

The system prompt of a routine turn says that nobody is present, so the model asks no questions
back and presents nothing as done.

## What a routine turn may propose

A card of a routine run waits for the owner's click, but the click must not reach further than the
run could read. `proposals.ROUTINE_PROPOSAL_KINDS` is the one list of the card kinds such a turn
may store; every other kind is refused, and a new kind is refused until someone adds it there.

| Kinds | Routine run | Why |
| --- | --- | --- |
| `archive`, `trash`, `mark_read`, `mark_unread`, `spam`, `restore`, `move`, `label`, `flag`, `unflag`, `delete`, `empty_trash` | allowed | Mail of the run's accounts; the claim checks the accounts again. |
| `send`, `unsubscribe` | allowed | Sent from, or unsubscribed in, one of the run's accounts. |
| `filing` | allowed for existing destinations | Changes the filing of mail in the run's accounts. With `new_destination` it would create an app folder or label, which every account shares, so that is refused. |
| `provider_destination`, `provider_destination_rename`, `provider_destination_delete` | allowed | A folder or label at the provider of one of the run's accounts. |
| `task` | allowed | A task inside the run's task scope. |
| `calendar` | allowed | An appointment in one of the run's calendars. |
| `destination_rename`, `destination_delete` | refused | App folders and labels are shared: deleting one unassigns mail of every account and disables rules of every account. |
| `rule` | refused | A rule keeps acting on later mail without a click and may create a shared destination; without an account it applies to every account. |
| `preference`, `skill` | refused | Both change every later turn. |
| `routine` | refused | A routine run could otherwise create or change routines, and with them its own schedule and scope (#305). |
| `google_task` | refused | Needs the bound owner's session. |

It is enforced in two places in `api/mail/agent_tools.py`:

- **By tool.** `PROPOSAL_TOOL_KINDS` maps every proposing tool to the kinds it stores. A tool
  none of whose kinds is in the list is in `UNATTENDED_EXCLUDED_TOOLS`: `propose_destination_rename`,
  `propose_destination_delete`, `propose_rule`, `propose_preference`, `propose_skill`,
  `propose_google_task` and `propose_routine`; `list_routines` is withheld as well, so a run reads
  no routine. Such a tool is not offered, and `execute_tool` answers
  `tool_unavailable_in_routine` before it reads anything and before it looks at the skill, so the
  answer says nothing about folders, rules or accounts.
- **By card.** `_proposal`, which stores every card of a turn, refuses a card that
  `proposals.routine_may_propose` rejects (`proposal_unavailable_in_routine`). That also covers
  the one kind that is allowed only in part: `propose_filing` is offered without
  `new_destination` and refuses the argument.

`propose_skill` stores its card itself; the tool check above is what keeps it out.

A conversation of a routine whose account scope carries a `limit`, or whose stored calendars are
fewer than the chat can read, cannot be continued by a typed turn
(`conversation_scope_change_requires_new`): the owner reads it, decides its cards and starts a
new conversation for anything else. The web app does not offer what the server would refuse
(`Conversation.tsx`, `routineScoped`): in such a conversation the cited mails and calendar entries
still open and a pending card can still be confirmed or cancelled, while the composer, the
follow-up chips and the reply draft button of a cited mail are gone. In place of the composer a
notice offers a new conversation. It reads the two conditions from the history: `limit` in the
turn's `account_scope_json`, and a calendar scope smaller than the readable calendars. The second
needs the list of readable calendars. While that list is loading or could not be loaded
(`routineScopeUnknown`), the same three are withheld, and the place of the composer shows the
loading state or the error with a retry; a conversation without a routine turn is not affected.

The history marks the turn of a routine run (`ContextOut.routine_run_id`). The web app needs that
to read the turn's calendar scope: a typed turn reads every readable calendar, so any other set
means the calendars changed and the conversation is shown as outdated. A routine turn reads the
stored selection, so fewer calendars are no change of the grant; it is outdated only once one of
its own calendars is no longer readable (`Conversation.tsx`).

## Schedule

`start_local` (naive wall time `YYYY-MM-DDTHH:MM`), `timezone` (IANA) and `rrule`, the shape tasks
use (`api/routines/schedule.py`):

- `FREQ=DAILY`, `WEEKLY` or `MONTHLY` with the fields `api/tasks/recurrence.py` accepts, without
  `COUNT` and `UNTIL`. These repeat by wall time: 07:00 stays 07:00 across a clock change. A wall
  time the change skips runs once at the same distance after the gap; one that occurs twice runs
  at its first occurrence.
- `FREQ=HOURLY` with an optional `INTERVAL`, counted in elapsed hours from the start.
- Anything more frequent is refused (`schedule_too_frequent`): one hour is the shortest interval.

`routine.next_run_at` holds the next planned time in UTC and is all the planner reads. Saving a
new schedule and resuming set it to the first planned time after now; a change that leaves the
schedule alone keeps it.

## The lane

`api/routines/worker.py` `routine_loop` is its own task beside the mail worker
(`lifespan/startup/mail_worker.py`, both under `MAIL_WORKER_ENABLED`), so a run that waits for the
model never holds up a mail job. `routine_run` rows are the queue. Each tick:

1. **Plan.** Every due routine gets one run for its latest planned time that has passed, and
   `next_run_at` moves to the first one in the future (`routine.plan_run`, a compare-and-swap on
   `next_run_at` and `version`, so two replicas queue one run, and times computed from a schedule
   the owner changed meanwhile are dropped even when the new schedule has the same next
   occurrence; the next tick plans from the stored schedule). After downtime that is one catch-up
   run, however many times were missed. A planned time that arrives while an earlier run of the
   routine is still open is recorded as `skipped` (`previous_run_active`). The lane plans nothing
   while it runs a turn, so `execute` plans once more right before it settles a run: a planned
   time that arrived during the run, scheduled or manual, meets the run still open and is skipped
   instead of queued behind it. Planning takes time too, and so does the commit, so the settlement
   reads its own time inside its transaction, under the routine's row lock
   (`routine_run.finish(settle_clock=)`, `_settle_after_planning`): if the routine has a planned
   time at or before that read, the settlement is refused (`routine_run.PlanDue`) and the lane
   plans again first, at most `SETTLE_PLANS` (3) times. A planned time that is queued behind a run
   is therefore later than the run's `finished_at`. A run that is requeued (access pause,
   shutdown) stays open, so the next tick skips the same way.
2. **Sweep** (every minute). A run that is `running` for longer than `STALE_AFTER` lost its
   worker; it fails as `interrupted` and is not run again.
3. **Run** at most one queued run (`routine_run.claim_next`, `FOR UPDATE SKIP LOCKED`). The claim
   counts `attempts`; settling names the attempt, so a swept claim can change nothing.

Limits: at most `routine.MAX_ACTIVE` (20) active routines, one open run per routine (a partial
unique index), `RUN_TIME_LIMIT` (10 minutes) per run (`time_limit`).

A run ends `done` or `failed` with a fixed `error_code`, never text: the code of the refusal a chat
request would get (`chat_account_not_granted`, `skill_disabled`, …), the turn's error code
(`context_revoked`, `context_too_large`, `model_unavailable`, `model_unknown`, `internal`), `time_limit`,
`interrupted` or `routine_missing`. Pausing a routine settles its queued scheduled runs as `skipped`
(`routine_paused`) in the pause's own transaction (`routine.pause_in_session`), so resuming before
a claim executes nothing planned before the pause. A queued manual run stays queued and runs, and a
scheduled run claimed just before the pause still ends `skipped` (`routine_paused`) in the lane.

The chat shows the request and its working indicator while the run is active, including when
the owner opens or reloads the conversation. The conversation list reports the running request
from the database, and the open chat polls until the run ends and then reloads its history.
When a failed run keeps its conversation, settlement saves the code on the request in the same
transaction as the run status and notification. The sweep does the same for an interrupted
run. The chat shows the localized reason below the request and can read it from an older run
that still stores its failure. Failures before a conversation exists still report their reason
in the routine's run history.

**Model access errors.** HTTP 401, 402 or 403 from the model (`model_access`,
`model_server_access`) pause the lane like insight jobs: five minutes, doubling per consecutive
access error, at most an hour, remembered in the process. The run drops the conversation of that
attempt and goes back into the queue; it runs once access is back. Pausing marks an open scheduled
claim so a later deferral settles it as `skipped` (`routine_paused`), even if the routine has since
resumed. Deferral and pause use the same routine lock. A finished run clears the access pause.
A run the shutdown interrupts is given back the same way.

The same holds for a model call inside a tool. `get_insights` computes a missing summary with the
insight model; in the owner's own turn a refused call is a tool result (`unavailable`) the answer
can mention. In a routine turn nobody reads along, and the chat model could repeat the refused
calls and the run would end `done`. There the first refusal raises
`agent_tools.ModelAccessRefused`, the turn ends with the access code, and the lane pauses as
above. Other insight failures stay tool results.

**Notification.** A settled run stores one entry (`routine_run_done` or `routine_run_failed`,
key `routine_run:<run>`) whose target is the run's conversation, or the chat or skill settings
when the run failed before it had one. Its subject is the routine's current name. The entry is
written in the transaction that settles the run (`routine_run.finish`, and `routine_run.fail_stale`
for the sweep), so no run is settled without it. If that transaction fails, the run stays
`running`; the sweep later fails it as `interrupted` with its entry and tries again every minute
until that commits. The web catalogue words both kinds (`notifications.kinds`).

**Retention.** Hourly, the lane removes routine conversations 30 days after their last change,
with their messages, contexts, open uploads and candidates, and settled runs after the same time
(`chat_conversation.delete_routine_conversations`). Only conversations with a `routine_id` are
ever removed, and never one the owner continued: once a conversation holds a turn context that
names no routine run (a turn the owner typed), it stays like any other conversation, and a run
that gives up its attempt does not remove it either. A notification that is still unread then
opens a conversation that is gone.

## API

`/api/v1/routines` is browser-only. `routines_list` and `routine_runs_list` are in
`BROWSER_ONLY_GET_OPERATIONS`; `routine_create`, `routine_update`, `routine_delete`,
`routine_pause`, `routine_resume` and `routine_run_now` are in `MUTATING_OPERATIONS`. Agent
callers get 403 on all of them, and `/api/mcp` serves none.

A routine conversation is browser-only too, although the two chat reads stay open to agent
callers while outside access is on. Its first message is the routine's stored prompt, its title
the routine's name, and its turn context the routine's scopes. For an agent caller
`chat_conversations_list` leaves out every conversation with a `routine_id`, and `chat_history`
answers 403 `agent_operation_refused` for one before it reads a message. That holds after the
owner continued the conversation: the marker stays.

Updating, resuming and deleting name the version the caller read (409
`routine_version_conflict`). Pausing takes none and always advances the version. `routine_run_now`
queues one run for the lane (202) and answers 409 `routine_run_active` while the routine has an
open run; it also works for a paused routine. An update checks only the scopes it changes against
the current grant, so a routine can be renamed after one of its accounts lost its grant. Within a
changed selection, an account or calendar the routine already stores is kept without a new check
(`service.checked(stored=)`): taking one calendar off neither fails on nor drops another that is
paused at the moment, and its runs leave it out until it is readable again. Whatever the update
adds is checked, also an entry that was taken off earlier.

`last_run` on a routine (`routines_list`, and `list_routines` in the chat) is the run that says
where the routine stands (`routine_run.latest_by_routine`): its open run while it has one, whatever
was recorded after it, and otherwise the run that ended last. A planned time that arrives during a
run is stored as a newer `skipped` row; it never hides the run that is still open, and once that
run has ended it is the one shown, because the skip was recorded before. `routine_runs_list` keeps
listing every run, newest first.

`account_ids` may be `[]`: a routine without a mail account, for tasks or calendars. Its runs
start without mail whatever the grant holds, where `null` follows the grant.

`routine_preview` (`POST /api/v1/routines/preview`, in `MUTATING_OPERATIONS` because it is a POST,
although it reads and stores nothing) answers the next planned times of a schedule through the
same `service.checked_schedule` the worker uses, so the editor and the card never compute a
recurrence in the browser.

## Web and chat

**Settings** (`/settings/routines`, `/new`, `/$routineId`; `apps/web/src/settings/Routines.tsx`):
the list shows each routine's schedule in words, its next run and its last result with a link to
the run's conversation, and offers edit, pause or resume and „Jetzt ausführen“. While a routine
shows a run that waits or runs, the list is read again every few seconds
(`routineQueries.runPollInterval`), so the result appears without a reload; the worker tells the
browser nothing. The list follows the open run and not merely the newest row: `last_run` is the
routine's open run while it has one and then the run that ended last
([API](#api), `routine_run.latest_by_routine`), so a planned time that is skipped while the
owner's own run is under way neither stops the reading nor replaces that run's result. When a run
has ended, the conversation list of the sidebar is read again too, because the run left a new
conversation (`useRoutineActions`, in the list and in the editor). That covers a run the page saw
open and a run it queued itself: the second is followed by the id „Jetzt ausführen“ answers, so
one that had already ended at the next read is not missed, and a read from before the run existed
counts it neither as open nor as ended. The page cancels any in-flight list read before showing
the queued run, then refreshes the list. A resume that meets a newer version puts the editor into
the same state as a refused save: the notice offers „Aktuelle Fassung laden“ and the actions wait
for it, because the editor would send its stale version again. The editor takes a
name, the prompt, a schedule (daily, weekdays, weekly, monthly or every N hours; a stored rule it
cannot show is kept as it is until the owner replaces it), a time zone with a server-computed
preview, accounts and calendars (all, or a chosen subset of the chat grant), the task source and a
skill. No account is a selection too: the editor says that the routine then reads no mail and
saves it, so a routine for tasks or calendars works with an empty chat grant. Choosing an account
or calendar changes only that entry: a saved one that is not offered at
the moment (an account without the chat grant, a paused calendar) stays in the selection, and a
line under the chips says how many there are. „Vorlage: Tagesbriefing“ fills a starting point with
the built-in `daily_briefing` skill and the task scope „Alle Aufgaben“, because its prompt asks for
due tasks. While that skill is turned off or the skill list did not load, the template fills in
nothing and says why. An update sends only the changed fields and the version it read.

**The schedule in words.** `routineText.scheduleSummary` puts every rule the API stores into
words (`routineSchedule.parseRule`): the interval, weekdays, days of the month counted from either
end, months, and for an hourly rule the time it counts from. The list, the editor and the card use
it. A rule of any other shape is shown as it is stored („Eigener Zeitplan (…)“).

**Chat.** A routine the chat lists, proposes or confirms never reads more than the turn does
(`routines/chat.py`, `TurnScopes` and `scope_refusal`):

- accounts: a list inside the turn's accounts; „every account of the grant“ (`null`) only in a turn
  that follows the whole grant, never in a chat focused on one account;
- calendars: a list inside the turn's calendars; „every readable calendar“ (`null`) only while the
  turn reads every calendar the chat can read;
- tasks: a task scope that reads no task the turn's task scope leaves out.

`list_routines` leaves out every routine outside these scopes, and a change, pause, resume or
deletion of one answers `routine_not_found` as for a routine that does not exist. The check covers
the complete values of the card, whether the model supplied them, a default filled them in or the
stored routine carried them forward. Defaults come from the turn: its accounts, its calendars
(named one by one when the turn reads fewer than are readable), its time zone, no task source.
The same check runs again at the click against the scopes stored on the turn context
(`_confirm_routine`), for the card's values and for the routine it changes: a card whose routine
reaches beyond its own turn is refused with the context error and stays pending. That includes a
card for „every calendar“ once the chat can read a calendar its turn did not.

`propose_routine` stores a `routine` card (create, update, pause, resume, delete) only behind a
word gate (`explicit_routine_request_required` otherwise), as `propose_rule` does. Two things are
checked. The stored message of the turn is a `user` message of this conversation and context, so
mail text and tool results never count. And that message holds one of these (`routines/chat.py`,
`requested`):

- a routine word: „Routine“, „Routinen“, “routines”, also at the end of a compound;
- a recurrence word from a fixed German and English list (`_RECURRENCE_WORD`): a frequency
  („täglich“, “weekly”), „jeden“, “every”, “each”, „immer“, “always”, a weekday, the working week
  or the weekend („werktags“, “business days”), a time of day said as a habit („morgens“,
  “evenings”) and the interval „alle … Stunden“ (or „Tage“, „Wochen“, „Monate“);
- for a change, pause, resume or deletion: the whole name of the saved routine the card is about,
  as words of its own and for a routine the turn may see, together with an action word from a
  fixed list (`_ACTION_WORD`: „pausiere“, „anhalten“, „lösche“, “rename”, “delete” …). Separated
  forms like „mach … weiter“ and „führe … weiter“ count when both parts are in the same
  sentence. A name of any length counts, because the editor accepts it.

The server reads no sentence and does not decide what the message asks for. A message that only
happens to hold a weekday, or asks which routines exist, passes the gate; whether to call the tool
is the model's decision (system prompt), and the card it may then store does nothing before the
owner's click and is never covered by a standing approval. What the gate keeps out is a turn whose
message holds none of these words, such as one that reads a mail: it stores no card for any
action. A follow-up without such a word („um 7“) needs the request repeated in one message.

A routine may name **no mail account** (`account_ids` `[]`): it reads tasks or calendars only, and
its runs start without mail. That is inside every turn. With an empty chat grant it is what a new
routine gets by default, and such a routine can be changed, paused, resumed and deleted from the
chat and from the settings page like any other.

Nothing exists before the click. Every card, whether it creates, changes, pauses, resumes or
deletes, says the complete schedule in words, the start and the time zone from its own values,
next to the accounts and the prompt. The next runs from `routine_preview` are an addition for
create, update and resume cards; when they are missing or failed the card says so and stays
complete. A change shows the stored values next to the proposed ones with the version they were
read at, so a stale card answers 409 `routine_version_conflict`.

The three scopes are on every card, also where they are empty („Keine Mailkonten“, „Keine
Kalender“, „Keine Aufgaben“), and they read differently whenever they differ
(`RoutineProposal.tsx`): the tasks of one account name that account, and two accounts or calendars
of the same name get what tells them apart, the address or provider and otherwise the id
(`distinctLabels`). A task account that no longer exists blocks the card like a missing mail
account.

A `routine` card is **never approvable**: it is not in `APPROVABLE_KINDS`, so neither the settings
route nor the execution check lets a standing approval reach it, and the card offers no „Ab jetzt
immer erlauben“. It is not in `ROUTINE_PROPOSAL_KINDS` either, and its tools are in
`UNATTENDED_EXCLUDED_TOOLS`. For an agent caller, `chat_history` answers 403
`agent_operation_refused` for a conversation holding `list_routines`, `propose_routine` or a
`routine` card.

**Conversation list.** The sidebar lists the owner's own conversations first, then the latest five
routine runs under their own label with a clock icon (and the open one, wherever it is), so a
routine that runs every hour never crowds the owner's conversations out.

## Tests

`apps/api/tests/test_routine_proposals.py` stores its cards through the real `create_proposal` and
confirms them through the real `confirm` on in-memory rows: card creation and defaults, a stored
standing approval run through the real automatic path (the card stays pending and nothing is
written), the word gate by its contract (every routine, recurrence and action word of the lists,
messages that hold none for every action, and the saved routine's name with and without an action
word), a chat without a mail account through create, change, pause, resume and delete, listing,
proposing and confirming from a turn with narrower account, calendar
and task scopes, change cards with versions, a routine run that can neither list nor propose, and
the preview route. `apps/web/src/settings/routines.test.tsx` covers the list, the editor, the
template with and without its skill, a selection with entries that are not offered, a routine
without a mail account with and without a chat grant, the refresh while a run is open, the
conversation list after a run that had already ended (in the list and in the editor), a resume
conflict with its reload, and the schedule in words; the routine cards, with every scope change
read on both sides, are in
`apps/web/src/chat/proposal.test.tsx` and the sidebar grouping in
`apps/web/src/shell/shell.test.tsx`.
`apps/api/tests/test_routine_schedule.py`, `test_routines_worker.py` (fake chat provider,
controlled clock, in-memory accessors in `support/routine_store.py`) and `test_routines_api.py`
(the routes, the run a routine shows while a planned time is skipped behind it, the order of the
stored query for it, a routine without a mail account, and both chat reads for an agent caller
with outside access on);
the live contracts for planning (with the version check), claiming, settling together with the
notification, the scope ceiling, the refused standing claim and retention are in
`packages/py/db/tests/test_routine_pg.py`. The calendar ceiling of a routine turn is covered in
`test_calendar_chat_tools.py` (counts, write default, briefing), `test_calendar_proposals.py` (the
default of a proposed appointment, with and without a `source_id` from the model, the calendar
names recognized in the prompt, and the lookup of an appointment to update or delete) and
`test_routines_worker.py` (through the lane with one read of the routine, and the app folders and filing of a turn without a mail account). The rules for
every account are covered in `test_mail_rule_request_gate.py` (with and without an active account
outside the turn's accounts) and through the lane (for a routine with stored accounts and for one
that follows the whole grant), the two scoped accessors live in `test_routine_pg.py`. The list of
card kinds a routine run may store is pinned in `test_routines_worker.py`: every kind is either
allowed or named as installation-wide, every proposing tool is mapped to its kinds, the refused
tools answer before any read, `_proposal` refuses a card outside the list, and a run through the
lane stores no card for a shared folder. The same file covers a planned time that arrives while
the lane runs the routine, and one that arrives while it plans before the settlement. The narrowed
calendar scope, the account limit and the calendar list that is still loading or failed in the web
app are covered in `apps/web/src/chat/conversation.test.tsx`.
