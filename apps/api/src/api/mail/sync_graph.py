"""Parse Microsoft Graph messages."""

import asyncio
import json
import logging
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote, unquote, urlsplit

import httpx
from db.accessors import mail_message as message_access
from db.models.mail_account import MailAccount
from db.models.mail_message import HTML_IDENTITY_VERSION, IMPORTED_FOLDERS, PROVIDER_FOLDER, MailMessage, folder_key_within_limit

from api.mail import provider_folders, service
from api.mail.providers import GRAPH_API
from api.mail.sync_types import FolderPage, HistoryCursorExpired, HistoryPage, HistoryRequest, PollFlag, Reread, SyncChanges, addresses, attachments, body_text, html_body, common, one_mail, reread_http, storable, usable_id

logger = logging.getLogger(__name__)


def _safe_delta_url(url: str) -> bool:
    parsed = httpx.URL(url)
    base = httpx.URL(GRAPH_API)
    return (parsed.scheme == "https" and parsed.host == base.host
            and (parsed.port or 443) == (base.port or 443)
            and "@" not in urlsplit(url).netloc)


_DELTA_START = "/me/mailFolders/inbox/messages/delta"
_DELTA_SELECT = "id,conversationId,subject,from,toRecipients,ccRecipients,replyTo,receivedDateTime,body,hasAttachments,isRead,internetMessageId,internetMessageHeaders,flag"
# Error codes with which Graph rejects a delta or next link it no longer knows.
_RESET_CODES = frozenset({"syncStateNotFound", "resyncRequired"})
# After a reset, later delta rounds never report a stored mail that left before the new round.
# The sync therefore checks the stored INBOX mails one by one, this many per poll; a cursor
# "inbox-check:<last checked id>|<Graph link>" says where the next poll continues.
INBOX_CHECK = "inbox-check:"
INBOX_CHECKS_PER_POLL = 200
_INBOX_CHECK_CONCURRENCY = 4
# Wall-clock budget for one poll's checks, so they never hold up the delta commit or other jobs for long.
INBOX_CHECK_SECONDS = 30
# A mail Graph refuses on this many polls in a row (a client error, 4xx) keeps its row, like an id Graph
# cannot read, so one refused mail cannot hold up the check for good. Server errors, 408, 429 and
# timeouts say nothing about the mail: they only pause the check and never count.
INBOX_CHECK_FAILED_POLLS = 3
_TRANSIENT_CLIENT_STATUSES = frozenset({408, 429})


@dataclass
class _InboxCheck:
    """An owed inbox check: it continues after ``after``; Graph refused ``stuck`` on ``failed_polls`` polls in a row."""

    after: str = ""
    stuck: str = ""
    failed_polls: int = 0

    def cursor(self, link: str) -> str:
        # Quoting keeps ";" and "|" out of the ids, so everything up to the first "|" is this record.
        head = quote(self.after, safe="")
        if self.failed_polls:
            head += f";{quote(self.stuck, safe='')};{self.failed_polls}"
        return f"{INBOX_CHECK}{head}|{link}"


class _ResetRequired(Exception):
    """Graph asks for a full synchronization: the stored link cannot be continued."""


def _reset_requested(response: httpx.Response) -> bool:
    if response.status_code == 410:
        return True
    if response.status_code < 400 or response.status_code >= 500 or response.status_code in (401, 403, 429):
        return False
    try:
        error = response.json().get("error") or {}
    except (ValueError, AttributeError):
        return False
    return isinstance(error, dict) and error.get("code") in _RESET_CODES


async def fetch_changes(account: MailAccount, *, cursor: str, folders: list[str], limit: int, max_body_chars: int) -> SyncChanges:
    credentials = await service.load_credentials(account)
    token = await service.valid_access_token(account, credentials)
    headers = {"Authorization": f"Bearer {token}", "Prefer": f"odata.maxpagesize={max(1, limit)}"}
    pending, link = _split_cursor(cursor)
    # One flag for the whole poll: it outlives the round a reset request ends, so the round that
    # starts over is incomplete when the first one left an entry out.
    poll = PollFlag()
    async with httpx.AsyncClient(timeout=30, base_url=GRAPH_API) as client:
        try:
            changes = await _delta(client, headers, link, poll, limit=limit, max_body_chars=max_body_chars)
        except _ResetRequired:
            if not link:
                raise ValueError("Graph refused a fresh delta enumeration") from None
            # Start over without dropping stored mail; the inbox check below finds what already left.
            changes = await _delta(client, headers, "", poll, limit=limit, max_body_chars=max_body_chars)
            changes.full_rebuild = False
            pending = _InboxCheck()
        poll.mark(changes)
        # Check only once the round has reached its delta link: a stored mail that leaves before the
        # round returns it may never come back as a removal, and one that leaves after a check does.
        if pending is not None and not changes.initial_pending:
            pending = await _check_inbox(client, headers, account, changes, pending)
        if pending is not None and changes.cursor:
            changes.cursor = pending.cursor(changes.cursor)
        return changes


def _split_cursor(cursor: str) -> tuple[_InboxCheck | None, str]:
    """Return the owed inbox check (None when nothing is owed) and the Graph link."""
    if not cursor.startswith(INBOX_CHECK):
        return None, cursor
    head, _, link = cursor.removeprefix(INBOX_CHECK).partition("|")
    after, _, refusal = head.partition(";")
    stuck, _, polls = refusal.partition(";")
    return _InboxCheck(unquote(after), unquote(stuck), int(polls) if polls.isdecimal() else 0), link


def _refused(error: Exception | None) -> bool:
    """Whether Graph refused this one mail with a client error; server errors and timeouts say nothing about it."""
    if not isinstance(error, httpx.HTTPStatusError):
        return False
    status = error.response.status_code
    return 400 <= status < 500 and status not in _TRANSIENT_CLIENT_STATUSES


async def _check_inbox(client: httpx.AsyncClient, headers: dict[str, str], account: MailAccount, changes: SyncChanges,
                       pending: _InboxCheck) -> _InboxCheck | None:
    """Check the next stored INBOX mails after ``pending.after`` and move out those Graph no longer has there.

    Returns where the check continues while stored mails remain, or None once every one has been
    checked. A Graph error, a timeout or the end of the time budget pauses the check instead of
    failing the poll, so its delta still counts: no further check starts, and the next poll continues
    at the first unanswered mail. A mail Graph refuses with a client error on ``INBOX_CHECK_FAILED_POLLS``
    polls in a row keeps its row, and the check goes on after it; a server error never moves it on.
    """
    settled = {row["provider_uid"] for row in changes.upserts} | set(changes.moved_out)
    waiting = sorted(uid for uid in await message_access.known_uids(account.id, "INBOX") if uid > pending.after and uid not in settled)
    batch = waiting[:INBOX_CHECKS_PER_POLL]
    queue = iter(batch)
    answers: dict[str, bool] = {}
    errors: dict[str, Exception] = {}

    async def still_there(uid: str) -> bool:
        response = await client.get(f"/me/mailFolders/inbox/messages/{quote(uid, safe='')}", params={"$select": "id"},
                                    headers={"Authorization": headers["Authorization"]}, follow_redirects=False)
        if response.status_code == 404:
            return False
        if response.status_code == 400:
            return True  # An id Graph cannot read proves nothing; keep the stored mail.
        response.raise_for_status()
        return response.json().get("id") == uid

    async def check_next() -> None:
        # Take the next id until the batch ends or any check fails; checks already sent may still finish.
        while not errors and (uid := next(queue, None)) is not None:
            try:
                answers[uid] = await still_there(uid)
            except Exception as error:
                errors[uid] = error

    try:
        async with asyncio.timeout(INBOX_CHECK_SECONDS):
            await asyncio.gather(*(check_next() for _ in range(_INBOX_CHECK_CONCURRENCY)))
    except TimeoutError:
        pass  # The checks still open are cancelled; their mails come first on the next poll.
    for error in errors.values():
        if not isinstance(error, httpx.HTTPError):
            raise error
    changes.moved_out = sorted(set(changes.moved_out) | {uid for uid, there in answers.items() if not there})
    done = _InboxCheck(batch[-1]) if len(waiting) > len(batch) else None
    first = next((index for index, uid in enumerate(batch) if uid not in answers), None)
    if first is None:
        return done
    # The first unanswered mail failed, or its check was still open when the budget ran out.
    stuck, error = batch[first], errors.get(batch[first])
    refused = _refused(error)
    polls = (pending.failed_polls if stuck == pending.stuck else 0) + (1 if refused else 0)
    if not refused or polls < INBOX_CHECK_FAILED_POLLS:
        logger.warning("Graph inbox check paused: %s", type(error).__name__ if error else "time budget")
        return _InboxCheck(batch[first - 1] if first else pending.after, stuck if polls else "", polls)
    logger.warning("Graph inbox check skipped a mail Graph refused on %d polls: %s", polls, type(error).__name__)
    return _InboxCheck(stuck) if any(uid not in answers for uid in batch[first + 1:]) else done


async def _delta(client: httpx.AsyncClient, headers: dict[str, str], cursor: str, poll: PollFlag, *, limit: int, max_body_chars: int) -> SyncChanges:
    changes = SyncChanges(cursor=cursor, full_rebuild=not cursor)
    url = cursor or _DELTA_START
    params = None if cursor else {"$top": str(limit), "$select": _DELTA_SELECT}
    latest: dict[str, dict[str, Any] | None] = {}
    while url:
        if url != _DELTA_START and not _safe_delta_url(url):
            raise ValueError("Invalid Graph delta URL")
        response = await client.get(url, params=params, headers=headers, follow_redirects=False)
        if _reset_requested(response):
            raise _ResetRequired()
        response.raise_for_status()
        page = response.json()
        for item in page.get("value", []):
            if not (isinstance(item, dict) and usable_id(item.get("id"))):
                # An ID that no request or query can carry: the entry is left out before the ID
                # is asked for, looked up or taken for a removal, and the poll is incomplete.
                poll.left_out()
                logger.warning("Graph poll: listed entry skipped, no usable message ID")
                continue
            if "@removed" in item:
                latest[item["id"]] = None
            else:
                if item.get("hasAttachments"):
                    item["attachments"] = await fetch_attachments(client, item["id"], headers)
                latest[item["id"]] = parse_message(item, folder="INBOX", max_body_chars=max_body_chars)
        url = page.get("@odata.nextLink", "")
        params = None
        if url and len(latest) >= limit:
            if not _safe_delta_url(url):
                raise ValueError("Invalid Graph next link")
            changes.cursor = url
            changes.initial_pending = True
            break
        if not url:
            changes.cursor = page.get("@odata.deltaLink", "")
            if not changes.cursor or not _safe_delta_url(changes.cursor):
                raise ValueError("Missing or invalid Graph delta link")
    changes.upserts = [item for item in latest.values() if item is not None]
    changes.moved_out = [uid for uid, item in latest.items() if item is None]
    return changes


async def confirm_inbox(account: MailAccount, uids) -> set[str]:
    credentials = await service.load_credentials(account)
    token = await service.valid_access_token(account, credentials)
    confirmed = set()
    async with httpx.AsyncClient(timeout=30, base_url=GRAPH_API, headers={"Authorization": f"Bearer {token}"}) as client:
        for uid in uids:
            response = await client.get(f"/me/mailFolders/inbox/messages/{quote(uid, safe='')}", params={"$select": "id"})
            if response.status_code == 404:
                continue
            response.raise_for_status()
            if response.json().get("id") == uid:
                confirmed.add(uid)
    return confirmed


async def fetch_attachments(
    client: httpx.AsyncClient, message_id: str, headers: dict[str, str]
) -> list[dict[str, Any]] | None:
    url = f"/me/messages/{message_id}/attachments"
    params: dict[str, str] | None = {"$select": "id,name,size,contentType"}
    items: list[dict[str, Any]] = []
    try:
        for _ in range(5):
            response = await client.get(url, params=params, headers=headers, follow_redirects=False)
            response.raise_for_status()
            page = response.json()
            items.extend(page.get("value", []))
            url = page.get("@odata.nextLink")
            if not url:
                break
            next_url = httpx.URL(url)
            base_url = httpx.URL(GRAPH_API)
            next_port = next_url.port if next_url.port is not None else 443
            base_port = base_url.port if base_url.port is not None else 443
            if (next_url.scheme != "https" or next_url.host != base_url.host
                    or next_port != base_port or "@" in urlsplit(url).netloc):
                return None
            params = None
    except Exception:
        return None
    return items


async def fetch_bodies(account: MailAccount, messages: list[MailMessage], *, max_body_chars: int) -> Reread:
    """Re-read message bodies by id; see `Reread` for the result."""
    credentials = await service.load_credentials(account)
    token = await service.valid_access_token(account, credentials)
    async with httpx.AsyncClient(timeout=30, base_url=GRAPH_API) as client:
        return await reread_http(
            [message.provider_uid for message in messages],
            lambda uid: client.get(f"/me/messages/{quote(uid, safe='')}", params={"$select": "id,body"}, headers={"Authorization": f"Bearer {token}"}, follow_redirects=False),
            lambda data: parse_message(data, folder="INBOX", max_body_chars=max_body_chars),
        )


_PLAIN_MESSAGE = "#microsoft.graph.message"


def _lossless(message: dict[str, Any], kind: str) -> bool:
    """Whether Graph returned the requested body kind for an ordinary message.

    A meeting request, response or cancellation (``eventMessage`` and its kinds) keeps its
    time and place in separate fields, so invitations that differ there can have matching
    bodies. The proof requires a body with content of the expected kind.
    """
    body = message.get('body')
    if not isinstance(body, dict) or message.get('@odata.type', _PLAIN_MESSAGE) != _PLAIN_MESSAGE:
        return False
    content_type = body.get('contentType')
    return isinstance(body.get('content'), str) and isinstance(content_type, str) and content_type.lower() == kind


def parse_message(message: dict[str, Any], *, folder: str, max_body_chars: int) -> dict[str, Any]:
    body = message.get('body') or {}
    content = body.get('content') or ''
    html = body.get('contentType', '').lower() == 'html'
    whole = body_text([] if html else [content], [content] if html else [])
    text = whole[:max_body_chars]
    html_content, html_status = html_body([content] if html else [])
    sender = (message.get('from') or {}).get('emailAddress', {}).get('address', '')
    headers = {h['name'].lower(): h['value'] for h in message.get('internetMessageHeaders') or []}
    headers['message-id'] = message.get('internetMessageId') or headers.get('message-id', '')
    def recipients(key: str) -> str:
        return json.dumps([r.get('emailAddress', {}).get('address', '') for r in message.get(key) or [] if r.get('emailAddress', {}).get('address')])
    received = message.get('receivedDateTime')
    # A delta cursor from before replyTo joined $select keeps its old projection; its headers still carry Reply-To.
    reply_to = recipients('replyTo') if 'replyTo' in message else addresses(headers.get('reply-to', ''))
    return storable({**common(sender, headers), 'folder': folder, 'provider_uid': message['id'],
            'thread_id': message.get('conversationId', ''), 'subject': message.get('subject') or '',
            'sender': sender, 'recipients_json': recipients('toRecipients'), 'cc_json': recipients('ccRecipients'), 'reply_to_json': reply_to,
            'snippet': ' '.join(text.split())[:500], 'body_text': text,
            # Whole only for an answer of a known shape (`_lossless`) whose text the limit did not cut.
            'body_complete': len(whole) <= max_body_chars and (
                _lossless(message, 'html') if html_status == 'available' else _lossless(message, 'text')),
            'body_html': html_content, 'html_status': html_status if 'body' in message else 'pending', 'html_version': HTML_IDENTITY_VERSION if 'body' in message else None,
            'internal_date': datetime.fromisoformat(received) if received else None,
            'has_attachments': bool(message.get('hasAttachments')), 'attachments_json': json.dumps(attachments(message.get('attachments') or [])),
            'is_read': bool(message.get('isRead')), 'is_flagged': (message.get('flag') or {}).get('flagStatus', '').lower() == 'flagged', 'labels_json': '[]'})


_HISTORY_FOLDERS = {"SENT": "sentitems", "ARCHIVE": "archive",
                    **{key: provider_folders.GRAPH_FOLDERS[role] for key, role in IMPORTED_FOLDERS.items()}}


def _history_folder(key: str) -> str:
    if key.startswith(PROVIDER_FOLDER):
        uid = key.removeprefix(PROVIDER_FOLDER)
        if uid in ("", ".", ".."):
            raise ValueError("Invalid Graph folder")
        return quote(uid, safe="")
    return _HISTORY_FOLDERS[key]


async def history_folders(account: MailAccount, parent: str, cursor: str, systems: dict[str, str]) -> FolderPage:
    """One collection per turn. A refused child listing can retry independently of its siblings."""
    def valid(link: str) -> bool:
        return _safe_delta_url(link) and provider_folders.graph_folder_page_matches(link, parent or None)

    if cursor and not valid(cursor):
        raise ValueError("Invalid Graph folder continuation")
    token = await service.valid_access_token(account, await service.load_credentials(account))
    async with httpx.AsyncClient(timeout=30, base_url=GRAPH_API, headers={"Authorization": f"Bearer {token}"},
                                 limits=httpx.Limits(max_connections=4)) as client:
        if not parent and not cursor:
            aliases = [*provider_folders.GRAPH_FOLDERS.values(), *provider_folders._GRAPH_NON_BROWSABLE,
                       *(name for name in provider_folders._GRAPH_OTHER_SYSTEM_FOLDERS if name != "msgfolderroot")]
            resolved, _ = await provider_folders.graph_system_folders(client, aliases)
            systems = {uid: alias for alias, (uid, _) in resolved.items() if uid}
        url = "/me/mailFolders"
        if parent:
            url += f"/{quote(parent, safe='')}/childFolders"
        params = {"$top": "100", "$select": "id,childFolderCount,isHidden"}
        response = await client.get(cursor or url, params=None if cursor else params)
        if cursor and response.status_code in (400, 410):
            raise HistoryCursorExpired
        if parent and response.status_code == 404:
            return FolderPage(systems=systems)
        response.raise_for_status()
        data = response.json()
    if response.status_code != 200 or not isinstance(data["value"], list):
        raise ValueError("Incomplete Graph folder listing")
    page = FolderPage(systems=systems)
    if "@odata.nextLink" in data:
        page.cursor = data["@odata.nextLink"]
        if not page.cursor or not valid(page.cursor):
            raise ValueError("Invalid Graph folder continuation")
    for item in data["value"]:
        uid, count = item["id"], item["childFolderCount"]
        if not isinstance(uid, str) or uid in ("", ".", "..") or "\x00" in uid or type(count) is not int or count < 0:
            raise ValueError("Invalid Graph folder")
        if (item.get("isHidden") or item.get("@odata.type") == "#microsoft.graph.mailSearchFolder"
                or systems.get(uid) in {"deleteditems", "junkemail", "drafts", "searchfolders", "recoverableitemsdeletions"}):
            continue
        if count:
            page.children.append(uid)
        key = PROVIDER_FOLDER + uid
        if uid not in systems and folder_key_within_limit(key):
            page.keys.append(key)
    return page


def earlier_texts(message: dict[str, Any], *, max_body_chars: int) -> dict[int, str]:
    """The whole text of a mail as each extraction before ``BODY_VERSION`` stored it, by version.

    Version 0 kept a plain-text body as it was. A text the limit would cut is left out, as is
    any body whose shape is not known to hold all the mail says (`_lossless`).
    """
    if not _lossless(message, 'text'):
        return {}
    text = message['body']['content']
    return {0: text} if len(text) <= max_body_chars else {}


async def gone_from(account: MailAccount, folder: str, uids: list[str]) -> set[str]:
    """Which of these indexed mails Graph no longer has in that folder.

    One ``$select=id`` read per mail, four at a time. Graph renumbers a mail that moves, so a
    ``404`` in the folder means deleted or moved away. A mail whose question fails for a reason
    of its own, such as an id Graph cannot read (``400``), has no answer: it proves nothing,
    keeps its row and is counted in a log line (`one_mail`). A failure that concerns the whole
    account fails the whole check, which is then retried.
    """
    token = await service.valid_access_token(account, await service.load_credentials(account))
    gone: set[str] = set()
    unanswered: list[str] = []
    limit = asyncio.Semaphore(_INBOX_CHECK_CONCURRENCY)
    async with httpx.AsyncClient(timeout=30, base_url=GRAPH_API, headers={"Authorization": f"Bearer {token}"}) as client:
        async def check(uid: str) -> None:
            with one_mail(unanswered):
                async with limit:
                    response = await client.get(f"/me/mailFolders/{_history_folder(folder)}/messages/{quote(uid, safe='')}",
                                                params={"$select": "id"}, follow_redirects=False)
                if response.status_code == 404:
                    gone.add(uid)
                    return
                response.raise_for_status()
                if response.json().get("id") != uid:
                    raise ValueError("Unexpected Graph message")

        # Let every request finish before the client closes, then report the first failure.
        for result in await asyncio.gather(*(check(uid) for uid in uids), return_exceptions=True):
            if isinstance(result, BaseException):
                raise result
    if unanswered:
        logger.warning("Graph history: stored mail without an answer keeps its row (%s)", ", ".join(sorted(unanswered)))
    return gone


_HISTORY_CONTENT = {"$select": f"{_DELTA_SELECT},sentDateTime,isDraft",
                    "$expand": "attachments($select=id,name,size,contentType)"}
# A Graph message ID is Base64 text, in the URL-safe alphabet or the plain one, with "=" padding,
# and about 150 characters long. A listed value of any other form names no mail: no query could
# bind it or no request could ask for it, and either failure would cost the whole page.
_MESSAGE_ID = re.compile(r"[A-Za-z0-9+/_=-]{1,1024}")


def _listed(items: list[Any]) -> list[dict[str, Any]]:
    """The entries of a history listing that carry a Graph message ID (`_MESSAGE_ID`).

    Every other entry is left out here, before its ID is bound in a query, put into a URL or
    stored: it only skips itself, and the page goes on with the mail after it.
    """
    listed = [item for item in items if isinstance(item, dict) and isinstance(item.get("id"), str)
              and _MESSAGE_ID.fullmatch(item["id"])]
    if len(listed) < len(items):
        logger.warning("Graph history: listed entries skipped, no valid message ID (%d)", len(items) - len(listed))
    return listed


async def _unheld(client: httpx.AsyncClient, headers: dict[str, str], account: MailAccount, folder: str,
                  items: list[dict[str, Any]], skipped: list[str]) -> list[dict[str, Any]]:
    """Of a sweep's listed IDs, the mail the index does not hold yet, read in full from ``folder``.

    ``items`` come from `_listed`, so every ID can be bound and asked for. The index holds a mail
    under its own ID or as the copy an archive row remembers. A mail that left the folder since
    the listing (``404``) is skipped; a later sweep meets it where it is. A mail Graph refuses
    to read for a reason of its own, such as an ID of the right form that names no mail
    (``400``), is left out with a reason in ``skipped``, and the next one is read (`one_mail`).
    """
    uids = [item["id"] for item in items if not item.get("isDraft") and "@removed" not in item]
    if folder.startswith(PROVIDER_FOLDER) or folder in IMPORTED_FOLDERS:
        held = await message_access.known_uids(account.id, folder, candidates=uids)
    else:
        held = await message_access.held_uids(account.id, uids)
    path = _history_folder(folder)
    found = []
    for uid in uids:
        if uid in held:
            continue
        with one_mail(skipped):
            response = await client.get(f"/me/mailFolders/{path}/messages/{quote(uid, safe='')}", params=_HISTORY_CONTENT,
                                        headers=headers, follow_redirects=False)
            if response.status_code == 404:
                continue
            response.raise_for_status()
            item = response.json()
            if item.get("id") != uid:
                raise ValueError("Unexpected Graph message")
            found.append(item)
    return found


async def fetch_history(account: MailAccount, request: HistoryRequest) -> HistoryPage:
    """The inbox already has a paged delta. Read the other folders by date.

    A move into a folder leaves a mail's date as it was, so a listing of the time since the
    last round never meets it. A sweep (``request.sweep``) lists the whole span again, IDs and
    dates only, and reads the content of the mail the index does not hold yet.
    """
    folder = _history_folder(request.folder)
    url = f"/me/mailFolders/{folder}/messages"
    date_field = "sentDateTime" if request.folder == "SENT" else "receivedDateTime"

    def stamp(seconds: int) -> str:
        return datetime.fromtimestamp(seconds, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")

    def valid(link: str) -> bool:
        return _safe_delta_url(link) and (not request.folder.startswith(PROVIDER_FOLDER)
            or provider_folders.graph_folder_page_matches(link, request.folder.removeprefix(PROVIDER_FOLDER), messages=True))

    lower = f"{date_field} ge {stamp(request.since)} and " if request.since is not None else ""
    params = {
        "$top": str(request.limit), "$orderby": f"{date_field} desc",
        "$filter": f"{lower}{date_field} lt {stamp(request.until)}",
        **({"$select": f"id,isDraft,{date_field}"} if request.sweep else _HISTORY_CONTENT),
    }
    if request.cursor and not valid(request.cursor):
        raise ValueError("Invalid Graph history link")
    token = await service.valid_access_token(account, await service.load_credentials(account))
    headers = {"Authorization": f"Bearer {token}"}
    async with httpx.AsyncClient(timeout=30, base_url=GRAPH_API) as client:
        with request.listing():
            response = await client.get(request.cursor or url, params=None if request.cursor else params,
                                        headers=headers, follow_redirects=False)
            if response.status_code == 404 and (not request.cursor or request.folder.startswith(PROVIDER_FOLDER)):
                return HistoryPage()  # A mailbox can have no archive.
            response.raise_for_status()
        listing = response.json()
        if len(listing["value"]) > request.limit:
            raise ValueError("Oversized Graph history page")
        page = HistoryPage(cursor=listing.get("@odata.nextLink", ""))
        if page.cursor and not valid(page.cursor):
            raise ValueError("Invalid Graph history link")
        items = _listed(listing["value"])
        if request.sweep:
            items = await _unheld(client, headers, account, request.folder, items, page.skipped)
        for item in items:
            # A mail that cannot be parsed, for example for the ID of one of its attachments,
            # only leaves itself out.
            with one_mail(page.skipped):
                if item.get("isDraft") or "@removed" in item:
                    continue
                if request.folder == "SENT" and item.get("sentDateTime"):
                    item["receivedDateTime"] = item["sentDateTime"]
                row = parse_message(item, folder=request.folder, max_body_chars=request.max_body_chars)
                if request.contains(row["internal_date"]):
                    if request.folder in ("ARCHIVE", *IMPORTED_FOLDERS) or request.folder.startswith(PROVIDER_FOLDER):
                        # The live poll may already have seen this mail leave the inbox.
                        row[message_access.EARLIER_TEXTS] = earlier_texts(item, max_body_chars=request.max_body_chars)
                    page.rows.append(row)
        return page
