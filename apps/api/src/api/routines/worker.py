"""Plan the due runs of routines and execute them, in a lane apart from the mail jobs.

The mail worker (``api.mail.jobs.worker_loop``) runs one job at a time, so a model call that takes
minutes would hold up mail sync. Routine runs therefore have their own loop and their own queue:
the ``routine_run`` rows. Each tick plans what is due, fails claims that died, and runs at most one
queued run.

**Planning.** A due routine gets one run for its latest planned time that has passed, and its
``next_run_at`` moves to the first planned time in the future. After downtime that is one catch-up
run, however many times were missed. While an earlier run of the routine is still open, the new
one is recorded as ``skipped`` (``db.accessors.routine.plan_run``). The lane plans nothing while
it runs a turn, so it plans once more before it settles a run: a planned time that arrived during
the run, also during a manual one, meets the run still open. The time of the settlement is read
inside its transaction, under the routine's row lock, and a planned time at or before it is planned
first (:func:`_settle_after_planning`).

**Running.** The run is an ordinary turn in a new conversation: ``resolve_context`` with the
routine marker, then ``run_turn_events``. No request and no caller identity are involved; the
scopes stored on the routine are intersected with the chat grant as it stands now, and the turn
context is marked with the run, which keeps standing approvals, preference extraction and Google
Tasks out of it. A run ends ``done`` or ``failed`` with a fixed code and stores one notification
that opens its conversation, in the transaction that settles it. It has a time limit
(:data:`RUN_TIME_LIMIT`).

**Model access errors.** HTTP 401, 402 or 403 from the model means no call can succeed until
someone restores access. Like insight jobs (``api.mail.insights``), the lane then pauses: five
minutes, doubling per consecutive access error, at most an hour, forgotten on restart. The run
that met the error drops the conversation of its attempt and goes back into the queue without
being settled, so it runs once access is back.

**Stopping.** A run the shutdown interrupts is given back the same way. A claim whose process
died stays ``running`` until :data:`STALE_AFTER` and is then failed as ``interrupted``, never run
again.

**Retention.** Conversations that routine runs started are removed :data:`RETENTION` after their
last change, and settled runs after the same time.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from contextlib import aclosing
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from db.accessors import chat_conversation, routine, routine_run
from db.accessors.notification import Entry
from db.models.routine import Routine
from db.models.routine_run import RoutineRun
from env.mail import env as mail_env
from fastapi import HTTPException

from api.mail.insights import ACCESS_PAUSE, ACCESS_PAUSE_MAX
from api.notifications import ROUTINE_RUN_DONE, ROUTINE_RUN_FAILED, entry
from api.routines.schedule import ScheduleError, parse

_LOG = logging.getLogger(__name__)

RUN_TIME_LIMIT = timedelta(minutes=10)
STALE_AFTER = RUN_TIME_LIMIT + timedelta(minutes=5)
RETENTION = timedelta(days=30)
# How often a run plans before it is settled; more than one only when a planned time arrives meanwhile.
SETTLE_PLANS = 3
ACCESS_ERROR_CODES = frozenset({"model_access", "model_server_access"})
# Consecutive access errors and when the lane may call the model again.
_access_pause: dict[str, tuple[int, datetime]] = {}


def access_paused(now: datetime) -> bool:
    entry = _access_pause.get("model")
    return entry is not None and entry[1] > now


def _note_access_error(now: datetime) -> None:
    failures = _access_pause.get("model", (0, now))[0] + 1
    _access_pause["model"] = (failures, now + min(ACCESS_PAUSE * 2 ** min(failures - 1, 5), ACCESS_PAUSE_MAX))


def clear_access_pause() -> None:
    _access_pause.clear()


async def plan_due(now: datetime) -> int:
    """Queue one run for every routine whose planned time has passed; returns how many were queued."""
    queued = 0
    for row in await routine.due(now):
        try:
            schedule = parse(row.start_local, row.timezone, row.rrule)
        except ScheduleError:
            # A stored schedule that no longer parses (time zone data changed) cannot be planned.
            _LOG.warning("routine=paused reason=schedule_invalid")
            await routine.pause(row.id)
            continue
        planned_at = schedule.latest_at_or_before(now) or row.next_run_at
        run = await routine.plan_run(row.id, expected_next_run_at=row.next_run_at, expected_version=row.version,
                                     planned_at=planned_at, next_run_at=schedule.next_after(now))
        queued += int(run is not None and run.status == "queued")
    return queued


def _target(conversation_id: str | None, code: str) -> str:
    """The in-app path a run's notification opens: its conversation, else the settings that explain the code."""
    if conversation_id:
        return f"/chat/{conversation_id}"
    return "/settings/skills" if code.startswith("skill_") else "/settings/chat"


def _entry(run: RoutineRun, status: str, code: str, conversation_id: str | None) -> Entry:
    return entry(ROUTINE_RUN_DONE if status == "done" else ROUTINE_RUN_FAILED,
                 {"routine_id": run.routine_id, "run_id": run.id, "error_code": code},
                 _target(conversation_id, code), f"routine_run:{run.id}")


async def _settle(run: RoutineRun, status: str, code: str, conversation_id: str | None, now: datetime, *,
                  settle_clock: Callable[[], datetime] | None = None) -> None:
    """Settle the run and store its notification in one transaction, so neither exists without the
    other. If that transaction fails, the run stays ``running`` and the sweep reports it. With
    ``settle_clock`` the settlement time is read inside that transaction and refused with
    :class:`routine_run.PlanDue` while the routine has a planned time at or before it."""
    await routine_run.finish(run.id, run.attempts, status=status, error_code=code, now=now, settle_clock=settle_clock,
                             notification=None if status == "skipped" else _entry(run, status, code, conversation_id))


@dataclass
class _Attempt:
    """What one attempt has produced so far; readable after a timeout or a cancellation."""

    conversation_id: str | None = None
    code: str = "internal"


async def _turn(row: Routine, run: RoutineRun, attempt: _Attempt) -> None:
    from api.mail.agent import run_turn_events
    from api.mail.chat_events import DoneEvent, ErrorEvent
    from api.mail.context_resolver import resolve_context

    try:
        resolved = await resolve_context(
            text=row.prompt, title=row.name, skill_id=row.skill_id, calendar_source_ids=row.calendar_source_ids,
            calendar_timezone=row.timezone, task_source=row.task_source, task_source_account_id=row.task_source_account_id,
            routine=(row.id, run.id, row.account_ids))
    except HTTPException as refusal:
        # The fixed code of the refusal a chat request would get; its text stays behind.
        detail = refusal.detail
        attempt.code = str(detail.get("code") or "internal") if isinstance(detail, dict) else "internal"
        return
    attempt.conversation_id = resolved[0].id
    if not await routine_run.set_conversation(run.id, run.attempts, resolved[0].id):
        # The claim was swept or the routine deleted meanwhile: this attempt owns nothing any more.
        await chat_conversation.delete_routine_conversation(resolved[0].id)
        attempt.conversation_id, attempt.code = None, "interrupted"
        return
    # The same row as for the context above: the calendars the turn reads and the ceiling for what
    # it learns about other calendars come from one version of the routine.
    events = run_turn_events(conversation_id=None, text=row.prompt, calendar_timezone=row.timezone, resolved_context=resolved,
                             routine_row=row)
    async with aclosing(events) as stream:
        async for event in stream:
            if isinstance(event, DoneEvent):
                attempt.code = ""
            elif isinstance(event, ErrorEvent):
                attempt.code = event.code


async def _give_back(run: RoutineRun, attempt: _Attempt) -> None:
    """Discard the attempt's conversation before deferring the run or settling it after a pause."""
    if attempt.conversation_id is not None:
        await chat_conversation.delete_routine_conversation(attempt.conversation_id)
    await routine_run.defer(run.id, run.attempts)


async def execute(run: RoutineRun, stop: asyncio.Event, *, clock: Callable[[], datetime]) -> None:
    """Run one claimed run to its settled state, or give it back when access or the worker is gone."""
    row = await routine.get(run.routine_id)
    if row is None:
        await routine_run.finish(run.id, run.attempts, status="failed", error_code="routine_missing", now=clock())
        return
    if run.origin == "schedule" and not row.is_active:
        # Paused after the run was planned: the owner's pause wins. A manual run is their own request.
        await _settle(run, "skipped", "routine_paused", None, clock())
        return
    attempt = _Attempt()

    async def limited() -> None:
        try:
            async with asyncio.timeout(RUN_TIME_LIMIT.total_seconds()):
                await _turn(row, run, attempt)
        except TimeoutError:
            attempt.code = "time_limit"
        except Exception as error:  # noqa: BLE001 — a run always ends with a code, never with a dead lane
            _LOG.warning("routine_run=failed cause=%s", type(error).__name__)
            attempt.code = "internal"

    work, stopping = asyncio.create_task(limited()), asyncio.create_task(stop.wait())
    try:
        await asyncio.wait((work, stopping), return_when=asyncio.FIRST_COMPLETED)
        if not work.done():
            work.cancel()
            await asyncio.gather(work, return_exceptions=True)
            await _give_back(run, attempt)
            return
        await work
    finally:
        stopping.cancel()
        if not work.done():
            work.cancel()
        await asyncio.gather(work, stopping, return_exceptions=True)
    now = clock()
    if attempt.code in ACCESS_ERROR_CODES:
        _note_access_error(now)
        await _give_back(run, attempt)
        return
    if not attempt.code:
        clear_access_pause()
    await _settle_after_planning(run, "failed" if attempt.code else "done", attempt.code, attempt.conversation_id, clock)


async def _settle_after_planning(run: RoutineRun, status: str, code: str, conversation_id: str | None,
                                 clock: Callable[[], datetime]) -> None:
    """Plan what became due during the run, then settle it.

    The lane plans nothing while it runs a turn. A planned time of this routine that arrived
    meanwhile is therefore planned here, while the run is still open, and recorded as skipped
    (``previous_run_active``). Planned after the settlement it would be a second run right behind.

    Planning takes time itself, and so does the commit. The settlement therefore reads its own
    time inside its transaction, under the routine's row lock, and is refused
    (:class:`routine_run.PlanDue`) while the routine has a planned time at or before that read; the
    lane then plans again, at most :data:`SETTLE_PLANS` times. A planned time that is queued behind
    the run is thus always later than the run's ``finished_at``. If planning fails or never
    advances the routine, the run is settled without the check rather than left open.
    """
    for _ in range(SETTLE_PLANS):
        try:
            await plan_due(clock())
        except Exception as error:  # noqa: BLE001 — a planning failure must not leave the run unsettled
            _LOG.warning("routine_lane=failed cause=%s", type(error).__name__)
            break
        try:
            await _settle(run, status, code, conversation_id, clock(), settle_clock=clock)
            return
        except routine_run.PlanDue:
            continue
    await _settle(run, status, code, conversation_id, clock())


async def run_next(stop: asyncio.Event, *, clock: Callable[[], datetime]) -> bool:
    """Claim and execute the oldest queued run; ``False`` when there is none or the lane is paused."""
    now = clock()
    if access_paused(now):
        return False
    run = await routine_run.claim_next(now)
    if run is None:
        return False
    await execute(run, stop, clock=clock)
    return True


async def sweep_stale(now: datetime) -> int:
    """Fail the runs whose worker died and tell the owner about each, in one transaction."""
    return len(await routine_run.fail_stale(
        now, stale_after=STALE_AFTER, notification=lambda row: _entry(row, "failed", "interrupted", row.conversation_id)))


async def cleanup(now: datetime) -> None:
    await chat_conversation.delete_routine_conversations(now - RETENTION)
    await routine_run.cleanup(now - RETENTION)


async def routine_loop(
    stop: asyncio.Event, *, clock: Callable[[], datetime] | None = None,
    wait: Callable[[asyncio.Event, float], Awaitable[None]] | None = None,
) -> None:
    from api.mail.jobs import _wait_for_stop, poll_due

    clock = clock or (lambda: datetime.now(UTC))
    wait = wait or _wait_for_stop
    last_cleanup = last_sweep = None
    while not stop.is_set():
        now = clock()
        if poll_due(now, last_cleanup, 60):
            last_cleanup = now
            try:
                await cleanup(now)
            except Exception:  # noqa: BLE001
                _LOG.warning("Routine cleanup failed")
        try:
            if poll_due(now, last_sweep, 1):
                last_sweep = now
                await sweep_stale(now)
            await plan_due(now)
            if await run_next(stop, clock=clock):
                continue
        except Exception as error:  # noqa: BLE001 — database failures must not terminate the lane
            _LOG.warning("routine_lane=failed cause=%s", type(error).__name__)
        await wait(stop, max(0.01, mail_env.mail_worker_poll_seconds))
