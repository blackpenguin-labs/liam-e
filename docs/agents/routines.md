# Routines: scheduled read-only chat runs (#304)

Part of the agent instructions: [AGENTS.md](../../AGENTS.md) links here from its index, and its rules apply here too.

A routine is a stored prompt that the worker runs as an ordinary chat turn on a schedule, for
example a briefing every morning. Each run starts its own new conversation and ends with one
notification that opens it. The web pages for routines are a separate issue; today the feature is
the tables, the worker lane and the browser-only API.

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
    every readable calendar).
  - `task_source` and `task_source_account_id`: the local task scope of a turn (`none`, `all`,
    `unlinked`, `account`); a task account outside the run's accounts fails the run.
  - A change of the grant, a calendar or the skill while the run is under way revokes its context
    like any other turn's, and the run fails with `context_revoked`.
- **No tools that need the owner.** Google Tasks needs the bound owner's session, so a routine
  turn never has a Google Tasks scope, and `search_google_tasks`, `propose_google_task` and
  `propose_preference` are neither offered nor executed (`UNATTENDED_EXCLUDED_TOOLS`).
- **No preference from a routine prompt.** The prompt is stored text, not the owner's new
  message: the turn schedules no extraction, and `preference_candidate.source` refuses a message
  of a routine turn as the source of a candidate.
- **A skill is resolved per run.** `skill_id` names a skill definition; the run uses its active
  revision and fails with the skill's code (`skill_not_found`, `skill_disabled`, …) when it is
  gone. The skill creator cannot be stored on a routine.

The system prompt of a routine turn says that nobody is present, so the model asks no questions
back and presents nothing as done.

A conversation of a routine whose account scope carries a `limit` cannot be continued by a typed
turn (`conversation_scope_change_requires_new`): the owner reads it, decides its cards and starts a
new conversation for anything else.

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
   `next_run_at`, so two replicas queue one run). After downtime that is one catch-up run, however
   many times were missed. A planned time that arrives while an earlier run of the routine is
   still open is recorded as `skipped` (`previous_run_active`).
2. **Sweep** (every minute). A run that is `running` for longer than `STALE_AFTER` lost its
   worker; it fails as `interrupted` and is not run again.
3. **Run** at most one queued run (`routine_run.claim_next`, `FOR UPDATE SKIP LOCKED`). The claim
   counts `attempts`; settling names the attempt, so a swept claim can change nothing.

Limits: at most `routine.MAX_ACTIVE` (20) active routines, one open run per routine (a partial
unique index), `RUN_TIME_LIMIT` (10 minutes) per run (`time_limit`).

A run ends `done` or `failed` with a fixed `error_code`, never text: the code of the refusal a chat
request would get (`chat_account_not_granted`, `skill_disabled`, …), the turn's error code
(`context_revoked`, `model_unavailable`, `model_unknown`, `internal`), `time_limit`, `interrupted`
or `routine_missing`. A scheduled run of a routine that was paused after planning ends `skipped`
(`routine_paused`).

**Model access errors.** HTTP 401, 402 or 403 from the model (`model_access`,
`model_server_access`) pause the lane like insight jobs: five minutes, doubling per consecutive
access error, at most an hour, remembered in the process. The run drops the conversation of that
attempt and goes back into the queue without being settled; it runs once access is back. A
finished run clears the pause. A run the shutdown interrupts is given back the same way.

**Notification.** A settled run stores one entry (`routine_run_done` or `routine_run_failed`,
key `routine_run:<run>`) whose target is the run's conversation, or the chat or skill settings
when the run failed before it had one. Its subject is the routine's current name. The web
catalogue has no sentence for these kinds yet, so the list shows its generic text until the web
issue adds one.

**Retention.** Hourly, the lane removes routine conversations 30 days after their last change,
with their messages, contexts, open uploads and candidates, and settled runs after the same time
(`chat_conversation.delete_routine_conversations`). Only conversations with a `routine_id` are
ever removed. A notification that is still unread then opens a conversation that is gone.

## API

`/api/v1/routines` is browser-only. `routines_list` and `routine_runs_list` are in
`BROWSER_ONLY_GET_OPERATIONS`; `routine_create`, `routine_update`, `routine_delete`,
`routine_pause`, `routine_resume` and `routine_run_now` are in `MUTATING_OPERATIONS`. Agent
callers get 403 on all of them, and `/api/mcp` serves none.

Updating, resuming and deleting name the version the caller read (409
`routine_version_conflict`). Pausing takes none and always advances the version. `routine_run_now`
queues one run for the lane (202) and answers 409 `routine_run_active` while the routine has an
open run; it also works for a paused routine. An update checks only the scopes it changes against
the current grant, so a routine can be renamed after one of its accounts lost its grant.

## Tests

`apps/api/tests/test_routine_schedule.py`, `test_routines_worker.py` (fake chat provider,
controlled clock, in-memory accessors in `support/routine_store.py`) and `test_routines_api.py`;
the live contracts for planning, claiming, the scope ceiling and the refused standing claim are in
`packages/py/db/tests/test_routine_pg.py`.
