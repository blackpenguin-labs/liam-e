"""How many open tasks are due, for the daily summary; nothing is materialized here.

Occurrences exist only up to the horizon of the last explicit reconcile (30 days after that run,
:mod:`api.tasks.reconcile`), and only the Tasks page asks for one. A task scheduled beyond that
horizon therefore has no stored occurrence on the day it falls due when the page was not opened in
between. The count covers it anyway: next to the stored open occurrences it expands every current
schedule whose stored progress does not prove coverage and counts the due occurrences that were
never stored. Such an occurrence has no state yet, so it is open.

Due means due by the end of the owner's local day. A timed occurrence is compared by its instant,
whatever zone its schedule is in; a date-only occurrence has no instant and counts when its date is
that day or earlier. A schedule is expanded by wall time, and wall time runs backwards where a zone
repeats an hour, so the expansion reaches :data:`_OVERLAP` past the wall time of the cut-off and
the instant alone decides what is due.

Stored and never stored occurrences are read from one snapshot. A reconcile that stores an
occurrence while the count runs is then either seen by both reads or by neither, so the occurrence
is counted once, never left out as "stored meanwhile".
"""

import logging
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from db.accessors import task_occurrence, task_schedule_revision
from db.engine import get_session_maker
from db.models.task_schedule_revision import TaskScheduleRevision

from api.tasks.reading import complete_in_window
from api.tasks.recurrence import expand_page

_LOG = logging.getLogger(__name__)
_SCOPE = "app"
_PAGE = 1000
# A daily rule reaches this after more than a century; a stored rule cannot ask for more work.
_MAX_PAGES = 50
# No zone has ever set its clock back by more than a day: an occurrence that is due before an
# instant has a wall time at most this far past the wall time of that instant.
_OVERLAP = timedelta(days=1)


def day_end(day: date, zone: ZoneInfo) -> datetime:
    """The instant the owner's local ``day`` ends."""
    return datetime.combine(day + timedelta(days=1), time.min, zone).astimezone(UTC)


def due_keys(revision: TaskScheduleRevision, *, day: date, end: datetime) -> list[str] | None:
    """Occurrence keys of this schedule that are due before ``end``, the end of the owner's ``day``.

    ``None`` when the stored progress proves that every such occurrence is materialized, so nothing
    has to be expanded. Raises ``ValueError`` for a stored rule that cannot be expanded.
    """
    timed = "T" in revision.start_local.upper()
    zone = ZoneInfo(revision.timezone or "UTC")
    # Where the zone repeats an hour, the wall time of ``end`` can be earlier than the wall time of
    # an occurrence that is due before it. Expand past it; the instants are compared below.
    through = end.astimezone(zone).replace(tzinfo=None) + _OVERLAP if timed else day
    last_date = through.date() if timed else day
    if complete_in_window([revision], last_date, last_date):
        return None
    start = (datetime if timed else date).fromisoformat(revision.start_local)
    values: list = []
    cursor = None
    for _ in range(_MAX_PAGES):
        page, cursor = expand_page(start, revision.rrule or "FREQ=DAILY;COUNT=1", through, revision.timezone, cursor=cursor, limit=_PAGE)
        values.extend(page)
        if cursor is None:
            break
    if timed:
        # The same instant the reconcile stores as ``due_at``.
        values = [value for value in values if value.replace(tzinfo=zone).astimezone(UTC) < end]
    return [value.isoformat() for value in values]


async def count_open_due(*, day: date, zone: ZoneInfo) -> int:
    """Open tasks of live series due on the owner's local ``day`` or earlier, stored or not."""
    end = day_end(day, zone)
    async with get_session_maker()() as session:
        # Every read below must see the same rows, whatever a reconcile stores in between.
        await session.connection(execution_options={"isolation_level": "REPEATABLE READ"})
        count = await task_occurrence.count_open_due(session, scope=_SCOPE, before=end, before_date=(day + timedelta(days=1)).isoformat())
        # No zone is more than two local dates ahead of the owner's: a later start cannot be due yet.
        revisions = await task_schedule_revision.open_ended(session, scope=_SCOPE, starts_before=(day + timedelta(days=3)).isoformat())
        for revision in revisions:
            try:
                keys = due_keys(revision, day=day, end=end)
            except (ValueError, OverflowError, ZoneInfoNotFoundError) as error:
                # One schedule that cannot be expanded must not cost the summary of the others.
                _LOG.warning("task_summary=skipped_schedule cause=%s", type(error).__name__)
                continue
            if keys:
                count += len(set(keys) - await task_occurrence.existing_keys(session, revision.id, keys))
    return count
