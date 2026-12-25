"""The schedule of a routine: validation and the planned times around a moment.

A schedule is a local start (``YYYY-MM-DDTHH:MM``, naive wall time), an IANA time zone and a
recurrence rule, the shape tasks use. Two families of rules exist:

- ``FREQ=DAILY``, ``WEEKLY`` or ``MONTHLY`` with the fields ``api.tasks.recurrence`` accepts, except
  ``COUNT`` and ``UNTIL`` (a routine ends by being paused or deleted). These repeat by wall time: a
  routine at 07:00 runs at 07:00 local time before and after a clock change. A wall time that a
  clock change skips runs once at the same distance after the gap (02:30 becomes 03:30), and one
  that occurs twice runs at its first occurrence, so every planned day has exactly one run.
- ``FREQ=HOURLY`` with an optional ``INTERVAL``. These repeat by elapsed time from the start, so a
  clock change neither doubles nor drops a run.

Anything more frequent is refused: one hour is the shortest interval between two planned runs.
"""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from dateutil.rrule import rrulestr

from api.tasks import recurrence

START_FORMAT = "%Y-%m-%dT%H:%M"
_MAX_HOURLY_INTERVAL = 24 * 366
_TOO_FREQUENT = frozenset({"SECONDLY", "MINUTELY"})


class ScheduleError(ValueError):
    """The schedule cannot be stored; ``code`` is ``schedule_invalid`` or ``schedule_too_frequent``."""

    def __init__(self, code: str = "schedule_invalid"):
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class Schedule:
    start: datetime  # naive local wall time
    zone: ZoneInfo
    rule: str
    hours: int | None  # the interval of an hourly rule, else None

    def _instant(self, wall: datetime) -> datetime:
        # fold=0: the first of two occurrences; for a skipped wall time the offset before the gap,
        # which lands the same distance after it.
        return wall.replace(tzinfo=self.zone, fold=0).astimezone(UTC)

    def _wall(self, instant: datetime) -> datetime:
        return instant.astimezone(self.zone).replace(tzinfo=None)

    def next_after(self, after: datetime) -> datetime | None:
        """The first planned time later than ``after`` (aware)."""
        if self.hours is not None:
            anchor, step = self._instant(self.start), timedelta(hours=self.hours)
            return anchor if after < anchor else anchor + ((after - anchor) // step + 1) * step
        rule = rrulestr(self.rule, dtstart=self.start)
        # A day earlier, so a wall time the clock change moved is still found.
        for wall in rule.xafter(self._wall(after) - timedelta(days=1), inc=True):
            instant = self._instant(wall)
            if instant > after:
                return instant
        return None

    def latest_at_or_before(self, now: datetime) -> datetime | None:
        """The last planned time that is not later than ``now`` (aware), if the schedule has started."""
        if self.hours is not None:
            anchor, step = self._instant(self.start), timedelta(hours=self.hours)
            return None if now < anchor else anchor + ((now - anchor) // step) * step
        rule = rrulestr(self.rule, dtstart=self.start)
        wall = rule.before(self._wall(now) + timedelta(days=1), inc=True)
        while wall is not None:
            instant = self._instant(wall)
            if instant <= now:
                return instant
            wall = rule.before(wall, inc=False)
        return None


def parse(start_local: str, timezone: str, rrule: str) -> Schedule:
    """Validate the three stored fields; raises :class:`ScheduleError`."""
    try:
        zone = ZoneInfo(timezone)
        start = datetime.strptime(start_local, START_FORMAT)
    except (ZoneInfoNotFoundError, ValueError, TypeError, OSError):
        raise ScheduleError from None
    if start.strftime(START_FORMAT) != start_local:
        raise ScheduleError
    parts: dict[str, str] = {}
    for part in rrule.split(";"):
        key, separator, value = part.partition("=")
        if not separator or not value or key in parts:
            raise ScheduleError
        parts[key] = value
    frequency = parts.get("FREQ")
    if frequency in _TOO_FREQUENT:
        raise ScheduleError("schedule_too_frequent")
    if frequency == "HOURLY":
        interval = parts.get("INTERVAL", "1")
        if set(parts) - {"FREQ", "INTERVAL"} or not interval.isascii() or not interval.isdigit() \
                or not 1 <= int(interval) <= _MAX_HOURLY_INTERVAL:
            raise ScheduleError
        return Schedule(start, zone, rrule, int(interval))
    if "COUNT" in parts or "UNTIL" in parts:
        raise ScheduleError
    try:
        # The task recurrence rules: allowed fields and limits, a start that exists, and no rule
        # that never occurs.
        recurrence.expand_page(start, rrule, start, timezone, limit=1)
    except (ValueError, TypeError, OverflowError):
        raise ScheduleError from None
    return Schedule(start, zone, rrule, None)
