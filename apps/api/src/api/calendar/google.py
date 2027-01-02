"""Read-only Studio Google Calendar connector, bounded snapshots and identity binding.

The primary listing's summary is the connector identity signal available in Studio.
It is hashed, never exposed as connection data, and checked before each snapshot.
Calendar tool permissions are deliberately separate from the mail allowlists.
"""

from __future__ import annotations

import hashlib
import json
import random
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx

from api.calendar.adapters import Event, Occurrence, Snapshot, display_text, normalize, timed_overlaps, valid_identity

READ_TOOLS = frozenset({"list_calendars", "list_events"})
Call = Callable[[str, dict[str, Any]], Awaitable[Any]]


class GoogleError(ValueError, LookupError):
    """Fixed public code only; LookupError prevents generic mail-worker retries."""

    def __init__(self, code: str = "provider_unavailable") -> None:
        self.code = code
        super().__init__(code)


# The probe's public exception name is retained for compatibility.
ProbeError = GoogleError


async def live_call(tool: str, arguments: dict[str, Any]) -> Any:
    """Reuse the connector REST transport, never the mail capability allowlists."""
    if tool not in READ_TOOLS:
        raise GoogleError()
    from api.calendar import google_oauth

    if google_oauth.active():
        # Self-hosted (#259): the owner's own Google sign-in answers in the connector's shape.
        return await google_oauth.read(tool, arguments)
    from api.mail.connectors import ConnectorsUnavailableError, _call_tool

    try:
        return json.loads(await _call_tool("google_calendar", tool, arguments))
    except ConnectorsUnavailableError:
        raise GoogleError("connectors_unavailable") from None
    except httpx.HTTPStatusError as error:
        status = error.response.status_code
        code = "provider_unavailable"
        if status in (401, 403) or (status == 404 and tool == "list_calendars"):
            code = "reconnect_required"
        elif status == 404:
            code = "calendar_unavailable"
        raise GoogleError(code) from None
    except Exception:
        raise GoogleError() from None


async def pages(call: Call, tool: str, arguments: dict[str, Any]) -> list[dict]:
    """Require every bounded page; filters remain identical when following a token."""
    if tool not in READ_TOOLS:
        raise GoogleError()
    key, cap = ("events", 40) if tool == "list_events" else ("calendars", 10)
    result: list[dict] = []
    tokens: set[str] = set()
    token = None
    count = 0
    for _ in range(cap):
        page = await call(tool, {**arguments, **({"pageToken": token} if token else {})})
        if not isinstance(page, dict) or not isinstance(page.get(key), list):
            raise GoogleError()
        if any(not isinstance(item, dict) for item in page[key]):
            raise GoogleError()
        count += len(page[key])
        if key == "events" and count > 10_000:
            raise GoogleError()
        result.append(page)
        token = page.get("nextPageToken")
        if token is None or token == "":
            return result
        if not isinstance(token, str) or token in tokens:
            raise GoogleError()
        tokens.add(token)
    raise GoogleError()


def timezone(value: Any) -> str:
    try:
        if isinstance(value, str):
            ZoneInfo(value)
            return value
    except (ValueError, ZoneInfoNotFoundError):
        pass
    return "UTC"


def instant(value: Any) -> datetime:
    if not isinstance(value, str):
        raise GoogleError()
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise GoogleError()
    return parsed.astimezone(UTC)


def editable(raw: dict) -> tuple[bool, str | None]:
    """Conservatively allow only own, ordinary single appointments."""
    if raw.get("status") == "cancelled":
        return False, "cancelled"
    if raw.get("recurringEventId") or raw.get("recurrence"):
        return False, "series"
    attendees = raw.get("attendees") or []
    if not isinstance(attendees, list) or any(not isinstance(a, dict) or a.get("self") is not True for a in attendees):
        return False, "guests"
    organizer = raw.get("organizer")
    if organizer is not None and (not isinstance(organizer, dict) or organizer.get("self") is not True):
        return False, "organizer"
    # The connector reports the enum in capitals ("DEFAULT"); the Google REST API in lowercase.
    event_type = raw.get("eventType")
    if event_type is not None and (not isinstance(event_type, str) or event_type.lower() != "default"):
        return False, "event_type"
    return True, None


def _event_ids(raw: dict) -> tuple[str, str]:
    oid, series = raw.get("id"), raw.get("recurringEventId")
    if not valid_identity(oid) or (series is not None and not valid_identity(series)):
        raise GoogleError()
    return oid, oid if series is None else series


def map_event(raw: dict, page_timezone: str | None, source_timezone: str) -> Occurrence:
    """Map a single provider event, retaining its stable instance identity."""
    try:
        oid, eid = _event_ids(raw)
        title = raw.get("summary") or ""
        if not isinstance(title, str):
            raise GoogleError()
        title = display_text(title)
        begin, finish = raw["start"], raw["end"]
        allowed = editable(raw)[0]
        if begin.get("date") is not None:
            first, last = date.fromisoformat(begin["date"]), date.fromisoformat(finish["date"])
            if last <= first:
                last = first + timedelta(days=1)
            return Occurrence(oid, eid, title, start_date=first, end_date=last, editable=allowed)
        return normalize(Occurrence(
            oid, eid, title, start_at=instant(begin["dateTime"]), end_at=instant(finish["dateTime"]),
            timezone=timezone(begin.get("timeZone") or page_timezone or source_timezone), editable=allowed,
        ))
    except (KeyError, TypeError, ValueError, AttributeError):
        raise GoogleError() from None


def map_pages(listing: list[dict], start: datetime, end: datetime,
              source_timezone: str = "UTC") -> GoogleSnapshot:
    """Map already expanded provider instances to the existing snapshot contract."""
    events: dict[str, Event] = {}
    occurrences: list[Occurrence] = []
    ids: set[str] = set()
    series_ids: set[str] = set()
    try:
        for page in listing:
            if not isinstance(page.get("events"), list):
                raise GoogleError()
            for raw in page["events"]:
                if raw.get("status") == "cancelled":
                    oid, eid = _event_ids(raw)
                    row = None
                else:
                    row = map_event(raw, page.get("timeZone"), source_timezone)
                    oid, eid = row.external_id, row.event_external_id
                if oid in ids:
                    raise GoogleError()
                ids.add(oid)
                recurring = raw.get("recurringEventId") is not None
                if recurring:
                    series_ids.add(eid)
                if row is None:
                    continue
                if row.start_date is not None:
                    overlaps = row.start_date < end.date() and row.end_date > start.date()
                else:
                    overlaps = timed_overlaps(row.start_at, row.end_at, start, end)
                if overlaps:
                    occurrences.append(row)
                    events.setdefault(eid, Event(eid, row.title, {
                        "schema": "google-1", "recurring": recurring,
                    }))
        if len(ids) > 10_000 or ids & series_ids:
            raise GoogleError()
    except (KeyError, TypeError, ValueError, AttributeError):
        raise GoogleError() from None
    roles = {page.get("accessRole") for page in listing}
    role = next(iter(roles)) if len(roles) == 1 else None
    return GoogleSnapshot(list(events.values()), occurrences, True, access_role=role)


async def identity(*, call: Call | None = None, now: datetime | None = None) -> str:
    """Read a tiny primary window without calendarId; never persist its summary.

    With the app's own sign-in (#259) the identity is the bound OpenID subject instead.
    """
    if call is None:
        from api.calendar import google_oauth

        if google_oauth.active():
            return await google_oauth.identity()
    now = now or datetime.now(UTC)
    page = await (call or live_call)("list_events", {
        "startTime": now.astimezone(UTC).isoformat(),
        "endTime": (now.astimezone(UTC) + timedelta(seconds=1)).isoformat(), "pageSize": 1,
    })
    if (not isinstance(page, dict) or not isinstance(page.get("summary"), str)
            or not page["summary"] or not isinstance(page.get("events"), list)):
        raise GoogleError()
    digest = hashlib.sha256(("google_calendar:" + page["summary"]).encode()).hexdigest()[:16]
    return f"google_calendar#{digest}"


async def calendars() -> tuple[str, list[dict]]:
    """Discover calendars under the current connector identity; no descriptions escape."""
    try:
        ref = await identity()
    except GoogleError as error:
        if error.code == "calendar_unavailable":
            # A missing primary calendar and a missing connector both produce 404 on
            # list_events. The calendar-list tool distinguishes a missing connector.
            await live_call("list_calendars", {"pageSize": 1})
        raise
    listing = await pages(live_call, "list_calendars", {"pageSize": 250})
    result = []
    ids: set[str] = set()
    for page in listing:
        for raw in page["calendars"]:
            identifier, name = raw.get("id"), raw.get("summary")
            if (not isinstance(identifier, str) or not identifier or identifier in ids
                    or not isinstance(name, str)):
                raise GoogleError()
            ids.add(identifier)
            # list_calendars carries no per-calendar access role, so none is reported.
            result.append({"id": identifier, "name": name, "timezone": timezone(raw.get("timeZone"))})
    # A connector switched during discovery must not attach old selections to a new identity.
    if await identity() != ref:
        raise GoogleError("reconnect_required")
    return ref, result


@dataclass(frozen=True)
class GoogleSnapshot(Snapshot):
    source_revision: int = 0
    access_role: str | None = None


class GoogleConnectorAdapter:
    def __init__(self, *, call: Call | None = None, clock=None, jitter=None):
        self.call = call
        self.clock = clock or (lambda: datetime.now(UTC))
        self.jitter = jitter or random.uniform

    async def snapshot(self, source_id: str, start: datetime, end: datetime) -> GoogleSnapshot:
        from db.accessors import calendar_feed_sync, calendar_source, calendar_sync_state

        source = await calendar_source.get(source_id)
        if source is None or not source.is_active or source.provider != "google":
            raise GoogleError("calendar_unavailable")
        state = await calendar_sync_state.get(source_id)
        call = self.call or live_call
        try:
            if await identity(call=self.call, now=self.clock()) != source.connection_ref:
                raise GoogleError("reconnect_required")
            try:
                listing = await pages(call, "list_events", {
                    "calendarId": source.external_id, "startTime": start.astimezone(UTC).isoformat(),
                    "endTime": end.astimezone(UTC).isoformat(), "pageSize": 250,
                })
            except GoogleError as error:
                # A connector switched mid-listing usually surfaces as a missing calendar.
                if error.code == "calendar_unavailable" and await identity(call=self.call, now=self.clock()) != source.connection_ref:
                    raise GoogleError("reconnect_required") from None
                raise
            # Check again after the listing: pages read under another account must never be stored.
            if await identity(call=self.call, now=self.clock()) != source.connection_ref:
                raise GoogleError("reconnect_required")
            snapshot = map_pages(listing, start, end, source.timezone)
            return GoogleSnapshot(snapshot.events, snapshot.occurrences, True, source.revision, snapshot.access_role)
        except Exception as error:
            code = error.code if isinstance(error, GoogleError) else "provider_unavailable"
            failures = state.failure_count if state else 0
            await calendar_feed_sync.failure(
                source_id, revision=source.revision, now=self.clock(), code=code,
                delay_seconds=self.jitter(30, 60) * 2 ** min(failures, 2) if code == "provider_unavailable" else None,
            )
            raise GoogleError(code) from None
