"""Keyset cursors for chat mail search, preserving the relative date bound and classification filters."""

import base64
from datetime import date, datetime, time, timedelta, timezone

from db.models.mail_message import MailMessage


def _read_timestamp(value: str) -> datetime | None:
    if not value:
        return None
    stamp = datetime.fromisoformat(value)
    if stamp.tzinfo is None:
        raise ValueError("Invalid cursor timestamp")
    return stamp.astimezone(timezone.utc)


def page_bounds(arguments: dict) -> tuple[tuple[datetime | None, str] | None, datetime | None, datetime | None]:
    """Return the cursor and inclusive UTC date bounds for the index query."""
    cursor = arguments.get('cursor')
    since = arguments.get('since_days')
    before = date_from = date_to = None
    if cursor is not None:
        if not isinstance(cursor, str) or not 1 <= len(cursor) <= 512:
            raise ValueError("Invalid cursor")
        raw = base64.b64decode(cursor + "=" * (-len(cursor) % 4), altchars=b"-_", validate=True).decode()
        timestamp, message_id, cutoff, *classification = raw.split("|")
        category, tag = arguments.get('category'), arguments.get('tag')
        expected = [category or "", tag or ""] if category or tag else []
        if classification != expected:
            raise ValueError("Classification filters changed")
        if not message_id or "\x00" in message_id or bool(cutoff) != (since is not None):
            raise ValueError("Invalid cursor key")
        before = (_read_timestamp(timestamp), message_id)
        date_from = _read_timestamp(cutoff)
    elif since is not None:
        date_from = datetime.now(timezone.utc) - timedelta(days=since)
    if 'until_date' in arguments:
        value = arguments['until_date']
        end = date.fromisoformat(value)
        if end.isoformat() != value:
            raise ValueError("Invalid end date")
        date_to = datetime.combine(end, time.max, tzinfo=timezone.utc)
    return before, date_from, date_to


def next_cursor(last: MailMessage, date_from: datetime | None, *,
                category: str | None = None, tag: str | None = None) -> str:
    parts = (last.internal_date.isoformat() if last.internal_date else "", last.id,
             date_from.isoformat() if date_from else "")
    if category or tag:
        parts += (category or "", tag or "")
    return base64.urlsafe_b64encode("|".join(parts).encode()).decode().rstrip("=")
