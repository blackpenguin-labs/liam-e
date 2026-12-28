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
from db.models.mail_message import HTML_IDENTITY_VERSION, MailMessage

from api.mail import service
from api.mail.providers import GRAPH_API
from api.mail.sync_types import HistoryPage, HistoryRequest, Reread, SyncChanges, addresses, attachments, body_text, html_body, common, one_mail, reread_http, storable, usable_thread_id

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
    async with httpx.AsyncClient(timeout=30, base_url=GRAPH_API) as client:
        try:
            changes = await _delta(client, headers, link, limit=limit, max_body_chars=max_body_chars)
            if changes.full_rebuild and (changes.incomplete or changes.initial_pending):
                # A fresh enumeration that left an entry out, or that stopped at its limit with
                # pages still to read, says nothing about the stored mails it does not list: the
                # pages to come may hold any of them, and any entry that cannot be used. Drop
                # none; the inbox check asks for each stored mail instead, once the round is read.
                changes.full_rebuild = False
                listed = {row["provider_uid"] for row in changes.upserts}
                if changes.incomplete or set(await message_access.known_uids(account.id, "INBOX")) - listed:
                    pending = _InboxCheck()
        except _ResetRequired:
            if not link:
                raise ValueError("Graph refused a fresh delta enumeration") from None
            # Start over without dropping stored mail; the inbox check below finds what already left.
            changes = await _delta(client, headers, "", limit=limit, max_body_chars=max_body_chars)
            changes.full_rebuild = False
            pending = _InboxCheck()
        if changes.incomplete and pending is None:
            # An incomplete page removes nothing (`SyncChanges.removals`), and Graph reports a
            # removal only once. The inbox check finds the mails that left with this page.
            pending = _InboxCheck()
        # Check only once the round has reached its delta link: a stored mail that leaves before the
        # round returns it may never come back as a removal, and one that leaves after a check does.
        # Not with an incomplete page either: what the check found gone would not be applied.
        if pending is not None and not changes.initial_pending and not changes.incomplete:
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
    # A mail the round listed without a usable thread ID is in the inbox as well: nothing to ask.
    settled = {row["provider_uid"] for row in changes.upserts} | set(changes.moved_out) | changes.unanswered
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
        # Only the 404 above proves the mail gone. An id Graph cannot read (400) proves nothing, and
        # neither does an answer that names another mail or none: the stored mail keeps its row.
        if response.status_code != 400:
            response.raise_for_status()
        return True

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


async def _delta(client: httpx.AsyncClient, headers: dict[str, str], cursor: str, *, limit: int, max_body_chars: int) -> SyncChanges:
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
        # Only entries with a Graph message ID: any other one is left out before its ID is used.
        items = page.get("value", [])
        listed = _listed(items, "poll")
        if len(listed) < len(items):
            changes.incomplete = True
        for item in listed:
            # Before anything is done for the entry, a removal included.
            if not usable_thread_id(item.get("conversationId")):
                # A thread ID the index cannot hold: the mail is not stored and not taken for removed.
                changes.unanswered.add(item["id"])
                changes.incomplete = True
                logger.warning("Graph poll: entry skipped, no usable thread ID")
            elif "@removed" in item:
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
    # A later entry of the same round that could be used decides for its mail.
    changes.unanswered.difference_update(latest)
    return changes


async def confirm_inbox(account: MailAccount, uids, unanswered: set[str] | None = None) -> set[str]:
    """Which of these mails Graph holds in the inbox. Only a 404 proves a mail gone from it: one
    whose answer names another mail or none is added to ``unanswered``, and nothing is known
    about it."""
    credentials = await service.load_credentials(account)
    token = await service.valid_access_token(account, credentials)
    confirmed = set()
    async with httpx.AsyncClient(timeout=30, base_url=GRAPH_API, headers={"Authorization": f"Bearer {token}"}) as client:
        for uid in uids:
            response = await client.get(f"/me/mailFolders/inbox/messages/{quote(uid, safe='')}", params={"$select": "id"})
            if response.status_code == 404:
                continue
            response.raise_for_status()
            answer = response.json()
            if isinstance(answer, dict) and answer.get("id") == uid:
                confirmed.add(uid)
            elif unanswered is not None:
                unanswered.add(uid)
    return confirmed


async def fetch_attachments(
    client: httpx.AsyncClient, message_id: str, headers: dict[str, str]
) -> list[dict[str, Any]] | None:
    url = f"/me/messages/{quote(message_id, safe='')}/attachments"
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


_HISTORY_FOLDERS = {"SENT": "sentitems", "ARCHIVE": "archive"}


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
    """Which of these loaded archive or sent mails Graph no longer has in that folder.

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
                    response = await client.get(f"/me/mailFolders/{_HISTORY_FOLDERS[folder]}/messages/{quote(uid, safe='')}",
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


def _listed(items: list[Any], step: str = "history") -> list[dict[str, Any]]:
    """The entries of a listing (a history page or sweep, a page of the live delta) that carry a
    Graph message ID (`_MESSAGE_ID`).

    Every other entry is left out here, before its ID is bound in a query, put into a URL or
    stored: it only skips itself, and the page goes on with the mail after it.
    """
    listed = [item for item in items if isinstance(item, dict) and isinstance(item.get("id"), str)
              and _MESSAGE_ID.fullmatch(item["id"])]
    if len(listed) < len(items):
        logger.warning("Graph %s: listed entries skipped, no valid message ID (%d)", step, len(items) - len(listed))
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
    held = await message_access.held_uids(account.id, uids)
    found = []
    for uid in uids:
        if uid in held:
            continue
        with one_mail(skipped):
            response = await client.get(f"/me/mailFolders/{folder}/messages/{quote(uid, safe='')}", params=_HISTORY_CONTENT,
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
    """The inbox already has a paged delta. Read the other two well-known folders by date.

    A move into a folder leaves a mail's date as it was, so a listing of the time since the
    last round never meets it. A sweep (``request.sweep``) lists the whole span again, IDs and
    dates only, and reads the content of the mail the index does not hold yet.
    """
    folder = _HISTORY_FOLDERS[request.folder]
    url = f"/me/mailFolders/{folder}/messages"
    date_field = "sentDateTime" if request.folder == "SENT" else "receivedDateTime"

    def stamp(seconds: int) -> str:
        return datetime.fromtimestamp(seconds, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")

    lower = f"{date_field} ge {stamp(request.since)} and " if request.since is not None else ""
    params = {
        "$top": str(request.limit), "$orderby": f"{date_field} desc",
        "$filter": f"{lower}{date_field} lt {stamp(request.until)}",
        **({"$select": f"id,isDraft,{date_field}"} if request.sweep else _HISTORY_CONTENT),
    }
    if request.cursor and not _safe_delta_url(request.cursor):
        raise ValueError("Invalid Graph history link")
    token = await service.valid_access_token(account, await service.load_credentials(account))
    headers = {"Authorization": f"Bearer {token}"}
    async with httpx.AsyncClient(timeout=30, base_url=GRAPH_API) as client:
        with request.listing():
            response = await client.get(request.cursor or url, params=None if request.cursor else params,
                                        headers=headers, follow_redirects=False)
            if response.status_code == 404 and not request.cursor:
                return HistoryPage()  # A mailbox can have no archive.
            response.raise_for_status()
        listing = response.json()
        if len(listing["value"]) > request.limit:
            raise ValueError("Oversized Graph history page")
        page = HistoryPage(cursor=listing.get("@odata.nextLink", ""))
        if page.cursor and not _safe_delta_url(page.cursor):
            raise ValueError("Invalid Graph history link")
        items = _listed(listing["value"])
        if request.sweep:
            items = await _unheld(client, headers, account, folder, items, page.skipped)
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
                    if request.folder == "ARCHIVE":
                        # Only an archive copy is compared with a stored row.
                        row[message_access.EARLIER_TEXTS] = earlier_texts(item, max_body_chars=request.max_body_chars)
                    page.rows.append(row)
        return page
