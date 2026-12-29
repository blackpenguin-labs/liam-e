"""List the notifications and mark all of them read.

Nothing here is an agent read: the list is not in the read-only inventory
(``BROWSER_ONLY_GET_OPERATIONS``), so agent callers on ``/api/v1`` are refused, and ``/api/mcp``
serves only its four mail tools. The text of an entry is not stored; each entry carries the
current ``subject`` it is about (``null`` once that is gone), and the web app renders the sentence.
The page and the unread count of one response come from one database snapshot
(``notification.listing``), so they describe the same moment.
"""

import base64
import binascii
from datetime import datetime

from db.accessors import notification
from fastapi import APIRouter, Query
from pydantic import BaseModel

from api.errors import quiet_validation_route, refuse
from api.notifications import count_of, subjects_of

router = APIRouter(route_class=quiet_validation_route("notification_invalid", "Diese Anfrage ist ungültig."))
# The web app shows the list and the unread count from one response: it asks for the newest
# entries again with a larger limit instead of paging. Nothing caps how far that goes, so every
# entry stays reachable; this bound only keeps ``limit + 1`` inside a 32-bit integer.
MAX_LIMIT = 2**31 - 2


class NotificationOut(BaseModel):
    id: str
    kind: str
    target: str
    created_at: datetime
    read_at: datetime | None
    subject: str | None
    # How many mails or tasks the entry reports; null for a kind that counts nothing.
    count: int | None = None


class NotificationPageOut(BaseModel):
    items: list[NotificationOut]
    next_cursor: str | None
    # Across all pages and from the same snapshot as ``items``.
    unread_count: int


class ReadAllOut(BaseModel):
    marked: int


def encode_cursor(row: notification.Notification) -> str:
    return base64.urlsafe_b64encode(f"{row.created_at.isoformat()}|{row.id}".encode()).decode().rstrip("=")


def decode_cursor(cursor: str) -> tuple[datetime, str]:
    try:
        raw = base64.b64decode(cursor + "=" * (-len(cursor) % 4), altchars=b"-_", validate=True).decode()
        date_text, row_id = raw.split("|")
        created_at = datetime.fromisoformat(date_text)
        if not row_id or created_at.tzinfo is None:
            raise ValueError("Invalid cursor key")
        return created_at, row_id
    except (ValueError, UnicodeError, binascii.Error) as error:
        raise refuse(422, "cursor_invalid", "Diese Seite konnte nicht geladen werden. Lade die Benachrichtigungen noch einmal.") from error


@router.get("", operation_id="notifications_list", summary="List notifications, newest first, with the unread count")
async def notifications_list(cursor: str | None = Query(default=None, max_length=200), limit: int = Query(default=20, ge=1, le=MAX_LIMIT)) -> NotificationPageOut:
    rows, more, unread = await notification.listing(decode_cursor(cursor) if cursor else None, limit)
    subjects = await subjects_of(rows)
    items = [NotificationOut(id=row.id, kind=row.kind, target=row.target, created_at=row.created_at, read_at=row.read_at, subject=subjects[row.id],
                             count=count_of(row)) for row in rows]
    return NotificationPageOut(items=items, next_cursor=encode_cursor(rows[-1]) if more and rows else None, unread_count=unread)


@router.post("/read-all", operation_id="notifications_read_all", summary="Mark every unread notification read")
async def notifications_read_all() -> ReadAllOut:
    return ReadAllOut(marked=await notification.mark_all_read())
