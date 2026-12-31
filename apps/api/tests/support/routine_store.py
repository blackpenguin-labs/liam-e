"""An in-memory stand-in for the ``routine`` and ``routine_run`` accessors.

It keeps the rules the worker and the routes rely on: the version checks, the limit of active
routines, one open run per routine, one scheduled run per planned time, and claims that name their
attempt. The live contracts for the same rules are in ``packages/py/db/tests/test_routine_pg.py``.
"""

from datetime import UTC, datetime

from db.accessors import chat_conversation, chat_message, routine, routine_run
from db.accessors import notification as notification_access
from db.models.routine import Routine
from db.models.routine_run import RoutineRun

OPEN = ("queued", "running")


class RoutineStore:
    def __init__(self, monkeypatch):
        self.routines: dict[str, Routine] = {}
        self.runs: dict[str, RoutineRun] = {}
        self.removed_conversations: list[str] = []
        self.retention_calls: list[datetime] = []
        for name in ("list_routines", "get", "create", "update", "pause", "resume", "delete_routine", "due", "plan_run", "run_now"):
            monkeypatch.setattr(routine, name, getattr(self, name))
        # The writes of a confirmed chat card run in the card's own transaction (#305).
        for name, write in (("create_in_session", self.create), ("update_in_session", self.update), ("resume_in_session", self.resume),
                            ("delete_in_session", self.delete_routine), ("pause_in_session", self.pause)):
            monkeypatch.setattr(routine, name, lambda session, *args, _write=write, **kwargs: _write(*args, **kwargs))
        for name in ("claim_next", "set_conversation", "running_requests", "finish", "defer", "fail_stale", "list_for_routine", "latest_by_routine", "cleanup"):
            monkeypatch.setattr(routine_run, name, getattr(self, name))
        monkeypatch.setattr(routine_run, "get", self.get_run)
        monkeypatch.setattr(chat_conversation, "delete_routine_conversation", self.delete_routine_conversation)
        monkeypatch.setattr(chat_conversation, "delete_routine_conversations", self.delete_routine_conversations)

    def add(self, **values) -> Routine:
        fields = {"name": "Morgenlage", "prompt": "Was steht heute an?", "start_local": "2027-03-01T07:00",
                  "timezone": "Europe/Berlin", "rrule": "FREQ=DAILY", **values}
        row = Routine(**fields)
        self.routines[row.id] = row
        return row

    def _open(self, routine_id: str) -> bool:
        return any(run.routine_id == routine_id and run.status in OPEN for run in self.runs.values())

    def _locked(self, routine_id: str) -> Routine:
        if routine_id not in self.routines:
            raise LookupError("Routine not found")
        return self.routines[routine_id]

    def _check_limit(self, exclude: str | None = None) -> None:
        if sum(row.is_active and row.id != exclude for row in self.routines.values()) >= routine.MAX_ACTIVE:
            raise routine.ActiveLimit

    async def list_routines(self):
        return sorted(self.routines.values(), key=lambda row: (row.created_at, row.id))

    async def get(self, routine_id):
        return self.routines.get(routine_id)

    async def create(self, *, next_run_at, **values):
        self._check_limit()
        return self.add(next_run_at=next_run_at, **values)

    async def update(self, routine_id, expected_version, *, next_run_at=None, reschedule=True, **values):
        row = self._locked(routine_id)
        if row.version != expected_version:
            raise routine.VersionConflict
        for key, value in values.items():
            setattr(row, key, value)
        if reschedule:
            row.next_run_at = next_run_at if row.is_active else None
        row.version += 1
        return row

    async def pause(self, routine_id, *, expected_version=None):
        row = self._locked(routine_id)
        if expected_version is not None and row.version != expected_version:
            raise routine.VersionConflict
        row.is_active, row.next_run_at, row.version = False, None, row.version + 1
        # Settle queued scheduled runs and mark running ones in case they are deferred.
        for run in self.runs.values():
            if run.routine_id == routine_id and run.status in OPEN and run.origin == "schedule":
                run.error_code = "routine_paused"
                if run.status == "queued":
                    run.status, run.finished_at = "skipped", datetime.now(UTC)
        return row

    async def resume(self, routine_id, expected_version, *, next_run_at):
        self._check_limit(exclude=routine_id)
        row = self._locked(routine_id)
        if row.version != expected_version:
            raise routine.VersionConflict
        row.is_active, row.next_run_at, row.version = True, next_run_at, row.version + 1
        return row

    async def delete_routine(self, routine_id, expected_version):
        if self._locked(routine_id).version != expected_version:
            raise routine.VersionConflict
        del self.routines[routine_id]
        self.runs = {key: run for key, run in self.runs.items() if run.routine_id != routine_id}

    async def due(self, now, *, limit=50):
        rows = [row for row in self.routines.values() if row.is_active and row.next_run_at is not None and row.next_run_at <= now]
        return sorted(rows, key=lambda row: (row.next_run_at, row.id))[:limit]

    async def plan_run(self, routine_id, *, expected_next_run_at, expected_version, planned_at, next_run_at):
        row = self.routines.get(routine_id)
        if row is None or not row.is_active or row.next_run_at != expected_next_run_at or row.version != expected_version:
            return None
        row.next_run_at = next_run_at
        if any(run.routine_id == routine_id and run.origin == "schedule" and run.planned_at == planned_at for run in self.runs.values()):
            return None
        run = RoutineRun(routine_id=routine_id, origin="schedule", planned_at=planned_at)
        if self._open(routine_id):
            run.status, run.error_code, run.finished_at = "skipped", "previous_run_active", datetime.now(UTC)
        self.runs[run.id] = run
        return run

    async def run_now(self, routine_id, *, now=None):
        self._locked(routine_id)
        if self._open(routine_id):
            raise routine.RunActive
        run = RoutineRun(routine_id=routine_id, origin="manual", planned_at=now or datetime.now(UTC))
        self.runs[run.id] = run
        return run

    def _claimed(self, run_id, attempt) -> RoutineRun | None:
        run = self.runs.get(run_id)
        return run if run is not None and run.status == "running" and run.attempts == attempt else None

    async def get_run(self, run_id):
        return self.runs.get(run_id)

    async def claim_next(self, now):
        queued = sorted((run for run in self.runs.values() if run.status == "queued"), key=lambda run: (run.planned_at, run.id))
        if not queued:
            return None
        run = queued[0]
        run.status, run.attempts, run.locked_at, run.started_at = "running", run.attempts + 1, now, now
        return run.model_copy()

    async def set_conversation(self, run_id, attempt, conversation_id):
        run = self._claimed(run_id, attempt)
        if run is None or run.conversation_id is not None:
            return False
        run.conversation_id = conversation_id
        return True

    async def _request(self, run):
        if run.conversation_id is not None:
            return next((row for row in await chat_message.list_messages(run.conversation_id) if row.role == "user"), None)
        return None

    async def running_requests(self, conversation_ids):
        requests = {}
        for run in self.runs.values():
            if run.status == "running" and run.conversation_id in conversation_ids:
                if request := await self._request(run):
                    requests[run.conversation_id] = request.id
        return requests

    async def _record_failure(self, run, code):
        if request := await self._request(run):
            chat_message.set_turn_error(request, code)

    async def finish(self, run_id, attempt, *, status, error_code="", now=None, notification=None, settle_clock=None):
        run = self._claimed(run_id, attempt)
        if run is not None and settle_clock is not None:
            # The time is read at settlement, with the routine locked: a planned time due by then is planned first.
            now = settle_clock()
            row = self.routines.get(run.routine_id)
            if row is not None and row.is_active and row.next_run_at is not None and row.next_run_at <= now:
                raise routine_run.PlanDue
        if run is not None:
            if notification is not None:
                # One transaction: a notification that cannot be stored leaves the run as it was.
                await notification_access.create(*notification[:4], job_kind=notification.job_kind, now=now)
            if status == "failed":
                await self._record_failure(run, error_code)
            run.status, run.error_code, run.locked_at, run.finished_at = status, error_code, None, now or datetime.now(UTC)
        return run is not None

    async def defer(self, run_id, attempt):
        run = self._claimed(run_id, attempt)
        if run is not None:
            run.status, run.locked_at, run.started_at, run.conversation_id = "queued", None, None, None
            row = self.routines.get(run.routine_id)
            if run.origin == "schedule" and (run.error_code == "routine_paused" or (row is not None and not row.is_active)):
                run.status, run.error_code, run.finished_at = "skipped", "routine_paused", datetime.now(UTC)
        return run is not None

    async def fail_stale(self, now, *, stale_after, notification=None):
        stale = [run for run in self.runs.values() if run.status == "running" and run.locked_at < now - stale_after]
        if notification is not None:
            for run in stale:
                entry = notification(run)
                await notification_access.create(*entry[:4], job_kind=entry.job_kind, now=now)
        for run in stale:
            await self._record_failure(run, "interrupted")
            run.status, run.error_code, run.locked_at, run.finished_at = "failed", "interrupted", None, now
        return stale

    async def list_for_routine(self, routine_id, *, limit):
        rows = [run for run in self.runs.values() if run.routine_id == routine_id]
        latest = sorted(rows, key=lambda run: (run.created_at, run.id), reverse=True)[:limit]
        return [routine_run._reported_run(row) for row in latest]

    async def latest_by_routine(self, routine_ids):
        """The open run of each routine, else the one that ended last (``routine_run.latest_by_routine``)."""
        latest = {}
        for routine_id in routine_ids:
            rows = [run for run in self.runs.values() if run.routine_id == routine_id]
            if rows:
                row = max(rows, key=lambda run: (run.status in OPEN, run.finished_at or run.created_at, run.created_at, run.id))
                latest[routine_id] = routine_run._reported_run(row)
        return latest

    async def cleanup(self, before):
        self.retention_calls.append(before)
        return 0

    async def delete_routine_conversation(self, conversation_id):
        self.removed_conversations.append(conversation_id)
        return True

    async def delete_routine_conversations(self, before):
        return 0
