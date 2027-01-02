"""Parse Gmail API full-format messages."""

import base64
import json
import logging
from collections.abc import AsyncGenerator
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote

import httpx
from db.accessors import mail_message
from db.models.mail_account import MailAccount
from db.models.mail_message import IMPORTED_FOLDERS, MailMessage

from api.mail import gmail_requests, providers, service
from api.mail.sync_types import HTML_VERSION, HistoryPage, HistoryRequest, PollFlag, Reread, SyncChanges, absent_id, addresses, body_text, html_body, common, gmail_attachment_key, gmail_folder, inbox_labels, one_mail, reread_http, storable, unstorable, usable_id

logger = logging.getLogger(__name__)


@gmail_requests.private_transport()
async def fetch_changes(account: MailAccount, *, cursor: str, folders: list[str], limit: int, max_body_chars: int) -> SyncChanges:
    credentials = await service.load_credentials(account)
    token = await service.valid_access_token(account, credentials)
    headers = {"Authorization": f"Bearer {token}"}
    changes = SyncChanges(cursor=cursor)
    # One flag for the whole poll: it outlives the history pages a rebuild starts over from.
    poll = PollFlag()
    async with httpx.AsyncClient(timeout=30, base_url=providers.GMAIL_API, headers=headers) as client:
        ids: set[str] = set()
        deleted: set[str] = set()
        added: set[str] = set()
        rebuild = not cursor
        if cursor:
            page_token = ""
            while True:
                params: dict[str, Any] = {"startHistoryId": cursor, "maxResults": max(1, min(limit, 500)), "historyTypes": ["messageAdded", "labelAdded", "labelRemoved", "messageDeleted"]}
                if page_token:
                    params["pageToken"] = page_token
                response = await client.get("/history", params=params)
                if response.status_code == 404:
                    rebuild = True
                    break
                gmail_requests.raise_for_status(response)
                page = response.json()
                changes.cursor = page.get("historyId", changes.cursor)
                for event in page.get("history") or []:
                    if not isinstance(event, dict):
                        _usable(None, poll)
                        continue
                    for kind in ("messagesAdded", "labelsAdded", "labelsRemoved", "messagesDeleted"):
                        for entry in event.get(kind) or []:
                            if _names_no_message(entry):
                                continue
                            if _usable(uid := _field(entry, "message", "id"), poll):
                                ids.add(uid)
                                if kind == "messagesDeleted":
                                    deleted.add(uid)
                                elif kind == "messagesAdded":
                                    added.add(uid)
                page_token = page.get("nextPageToken", "")
                if not page_token:
                    break
                history = page.get("history") or []
                if len(ids) >= limit and history and _field(history[-1], "id"):
                    changes.cursor = str(history[-1]["id"])
                    break
        if rebuild:
            ids.clear()
            deleted.clear()
            # An entry a history page left out keeps the rebuild incomplete (`poll.mark` below):
            # its listing proves no stored mail gone, and the cursor stays.
            changes = SyncChanges(full_rebuild=True)
            profile = await client.get("/profile")
            gmail_requests.raise_for_status(profile)
            changes.cursor = profile.json().get("historyId", "")
            page_token = ""
            while len(ids) < limit:
                params = {"q": "in:inbox", "maxResults": min(500, limit - len(ids))}
                if page_token:
                    params["pageToken"] = page_token
                response = await client.get("/messages", params=params)
                gmail_requests.raise_for_status(response)
                page = response.json()
                ids.update(uid for ref in page.get("messages") or [] if _usable(uid := _field(ref, "id"), poll))
                page_token = page.get("nextPageToken", "")
                if not page_token:
                    break
        # A deletion is final: asking for those mails would only spend the per-minute quota.
        changes.moved_out.extend(deleted)
        changes.deleted = deleted
        label_only = ids - deleted - added if not rebuild else set()
        stored = await mail_message.held_uids(account.id, label_only, include_archive_refs=False) if label_only else set()
        for uid in ids - deleted:
            if uid in stored:
                try:
                    labels = await _labels(client, uid)
                except ValueError:
                    poll.left_out()
                    logger.warning("Gmail poll: entry skipped, invalid message labels")
                    continue
                if labels is None:
                    changes.moved_out.append(uid)
                    continue
                changes.label_updates[uid] = labels
                if inbox_labels(labels):
                    changes.confirmed_inbox.add(uid)
                else:
                    changes.moved_from_inbox(uid, labels)
                continue
            response = await client.get(f"/messages/{quote(uid, safe='')}", params={"format": "full"})
            if response.status_code == 404:
                changes.moved_out.append(uid)
                continue
            gmail_requests.raise_for_status(response)
            message = response.json()
            if not _usable(_field(message, "id"), poll):
                # The answer names its mail by an ID no request or row can carry: nothing is asked
                # for under it, and its labels move no stored mail.
                continue
            labels = message.get("labelIds") or []
            if not inbox_labels(labels):
                changes.moved_from_inbox(uid, labels)
                continue
            await _hydrate_html_parts(client, message, headers)
            changes.upserts.append(parse_message(message, max_body_chars=max_body_chars))
    poll.mark(changes)
    return changes


def _field(entry: object, *path: str) -> object:
    """The value under ``path`` in an answer, or None where the answer has another shape."""
    for key in path:
        entry = entry.get(key) if isinstance(entry, dict) else None
    return entry


def _names_no_message(entry: object) -> bool:
    """Whether a history entry is an object that states no message ID (`absent_id`): no message,
    or a message whose ID is missing, null or empty. It is skipped and the poll stays complete."""
    if not isinstance(entry, dict):
        return False
    message = entry.get("message", {})
    return isinstance(message, dict) and absent_id(message.get("id"))


def _usable(uid: object, poll: PollFlag) -> bool:
    """Whether the message ID of an entry (of a history page, of the inbox listing, or the full
    message answer) can be put into a request and bound in a query (`usable_id`).

    An entry without such an ID (missing, empty, no text, or text the database refuses) is left
    out here, before the ID is asked for, looked up or taken for a deletion, and makes the poll
    incomplete (`PollFlag`). The one exception is a history entry that states no message ID
    (`_names_no_message`), which is skipped before it gets here."""
    if usable_id(uid):
        return True
    poll.left_out()
    logger.warning("Gmail poll: entry skipped, no usable message ID")
    return False


async def current_labels(account: MailAccount, candidates: set[str]) -> dict[str, list[str]]:
    if not candidates:
        return {}
    credentials = await service.load_credentials(account)
    token = await service.valid_access_token(account, credentials)
    labels = {}
    async with httpx.AsyncClient(timeout=30, base_url=providers.GMAIL_API, headers={"Authorization": f"Bearer {token}"}) as client:
        for uid in candidates:
            if (found := await _labels(client, uid)) is not None:
                labels[uid] = found
    return labels


@gmail_requests.private_transport()
async def _labels(client: httpx.AsyncClient, uid: str, *, require_labels: bool = False) -> list[str] | None:
    """The labels of one mail, from a ``format=minimal`` read; None when Gmail no longer has it."""
    response = await client.get(f"/messages/{quote(uid, safe='')}", params={"format": "minimal"})
    if response.status_code == 404:
        return None
    gmail_requests.raise_for_status(response)
    item = response.json()
    labels = item.get("labelIds", None if require_labels else []) if isinstance(item, dict) else None
    if not isinstance(labels, list) or not all(isinstance(label, str) for label in labels) or item.get("id") != uid:
        raise ValueError("Missing Gmail message labels")
    return labels


async def gone_from(account: MailAccount, folder: str, uids: list[str], *, present: set[str] | None = None) -> set[str]:
    """Which loaded messages Gmail no longer holds in the indexed scope.

    One ``format=minimal`` read per mail: labels only, no content. The history delta reports the
    same changes sooner; this covers what a history gap lost. A mail whose question fails for a
    reason of its own has no answer: it keeps its row and is counted in a log line (`one_mail`).
    A failure that concerns the whole account fails the whole check, which is then retried.
    ``present`` collects positive proof of the exact folder for a subsequent body reread.
    """
    token = await service.valid_access_token(account, await service.load_credentials(account))
    gone: set[str] = set()
    unanswered: list[str] = []
    async with httpx.AsyncClient(timeout=30, base_url=providers.GMAIL_API, headers={"Authorization": f"Bearer {token}"}) as client:
        for uid in dict.fromkeys(uids):
            with one_mail(unanswered):
                labels = await _labels(client, uid, require_labels=folder in IMPORTED_FOLDERS)
                if labels is None:
                    gone.add(uid)
                elif folder in IMPORTED_FOLDERS:
                    if gmail_folder(labels) != folder:
                        gone.add(uid)
                elif {"TRASH", "SPAM"}.intersection(labels):
                    gone.add(uid)
                if labels is not None and present is not None and gmail_folder(labels) == folder:
                    present.add(uid)
    if unanswered:
        logger.warning("Gmail history: stored mail without an answer keeps its row (%s)", ", ".join(sorted(unanswered)))
    return gone


async def fetch_bodies(account: MailAccount, messages: list[MailMessage], *, max_body_chars: int) -> Reread:
    """Re-read messages by id (format=full does not mark them read); see `Reread` for the result."""
    credentials = await service.load_credentials(account)
    token = await service.valid_access_token(account, credentials)
    async with httpx.AsyncClient(timeout=30, base_url=providers.GMAIL_API) as client:
        return await reread_http(
            [message.provider_uid for message in messages],
            lambda uid: client.get(f"/messages/{quote(uid, safe='')}", params={"format": "full"}, headers={"Authorization": f"Bearer {token}"}),
            lambda data: parse_message(data, max_body_chars=max_body_chars),
            prepare=lambda data: _hydrate_html_parts(client, data, {"Authorization": f"Bearer {token}"}),
        )


async def reread_history_bodies(
    account: MailAccount, messages: list[MailMessage], *, max_body_chars: int,
) -> AsyncGenerator[tuple[MailMessage, dict[str, Any] | None, str | None], None]:
    """Re-read eligible stored history rows, yielding each outcome before asking for the next."""
    async with gmail_requests.private_transport():
        token = await service.valid_access_token(account, await service.load_credentials(account))
        headers = {"Authorization": f"Bearer {token}"}
        async with httpx.AsyncClient(timeout=30, base_url=providers.GMAIL_API, headers=headers) as client:
            for stored in messages:
                skipped: list[str] = []
                parsed = None
                with one_mail(skipped):
                    uid = stored.provider_uid
                    response = await client.get(f"/messages/{quote(uid, safe='')}", params={"format": "full"})
                    response.raise_for_status()
                    message = response.json()
                    labels = message.get("labelIds", [])
                    if (message.get("id") != uid or not isinstance(labels, list)
                            or not all(isinstance(label, str) for label in labels) or gmail_folder(labels) != stored.folder
                            or (stored.thread_id and message.get("threadId") != stored.thread_id)
                            or (stored.rfc_message_id and _headers(message).get("message-id") != stored.rfc_message_id)):
                        logger.warning("Gmail history body reread skipped: message identity or folder changed")
                        continue
                    await _hydrate_html_parts(client, message, headers, history=True)
                    parsed = parse_message(message, max_body_chars=max_body_chars)
                    if parsed["html_status"] == "pending":
                        raise ValueError("Gmail HTML body still pending")
                yield stored, None if skipped else parsed, skipped[0] if skipped else None


async def _hydrate_html_parts(client: httpx.AsyncClient, message: dict[str, Any], headers: dict[str, str], *, history: bool = False) -> None:
    """Fetch only HTML body parts referenced by Gmail, with bounded bytes and part count.

    A part that cannot be fetched leaves ``html_status`` pending in the live poll. The history
    import and the legacy reread use ``history`` to raise part failures, including an answer
    without content. The item guard (`sync_types.one_mail`) passes account-wide failures to
    the worker's backoff and records individual refusals for the caller. The part and byte
    bounds apply to every read.
    """
    pending = [message.get('payload') or {}]
    checked = 0
    while pending:
        part = pending.pop()
        if not isinstance(part, dict):
            continue
        pending.extend(part.get('parts') or [])
        body = part.get('body') or {}
        attachment = body.get('attachmentId')
        if part.get('mimeType') != 'text/html' or part.get('filename') or not attachment or body.get('data'):
            continue
        checked += 1
        if checked > 20:
            return  # unresolved parts remain pending for a later attempt
        if isinstance(body.get('size'), int) and body['size'] > 800_000:
            body['_html_too_large'] = True
            continue
        try:
            uid, aid = quote(str(message['id']), safe=''), quote(str(attachment), safe='')
            async with client.stream('GET', f'/messages/{uid}/attachments/{aid}', headers=headers) as response:
                response.raise_for_status()
                payload = bytearray()
                async for chunk in response.aiter_bytes():
                    if len(payload) + len(chunk) > 1_100_000:
                        body['_html_too_large'] = True
                        break
                    payload.extend(chunk)
                else:
                    result = json.loads(payload)
                    data = result.get('data') if isinstance(result, dict) else None
                    if isinstance(data, str): body['data'] = data
                    elif history: raise ValueError("Gmail HTML part without content")
        except (httpx.HTTPError, ValueError, KeyError):
            if history:
                raise
            continue  # do not silently mark a failed HTML fetch as absent


def _headers(message: dict[str, Any]) -> dict[str, str]:
    return {h["name"].lower(): h["value"] for h in (message.get("payload") or {}).get("headers", [])}


def parse_message(message: dict[str, Any], *, max_body_chars: int) -> dict[str, Any]:
    payload = message.get('payload') or {}
    headers = _headers(message)
    files: list[dict[str, Any]] = []
    texts: dict[str, list[str]] = {'text/plain': [], 'text/html': []}
    missing_html = False
    oversized_html = False

    def walk(part: dict[str, Any]) -> None:
        nonlocal missing_html, oversized_html
        filename = part.get('filename')
        body = part.get('body') or {}
        if filename:
            files.append({'id': gmail_attachment_key(part), 'name': filename, 'size': body.get('size', 0), 'content_type': part.get('mimeType', '')})
        elif part.get('mimeType') == 'text/html' and body.get('attachmentId') and not body.get('data'):
            if body.get('_html_too_large'): oversized_html = True
            else: missing_html = True
        elif part.get('mimeType') in texts and body.get('data'):
            data = body['data']
            texts[part['mimeType']].append(base64.urlsafe_b64decode(data + '=' * (-len(data) % 4)).decode(errors='replace'))
        for child in part.get('parts') or []:
            walk(child)

    walk(payload)
    body = body_text(texts['text/plain'], texts['text/html'])[:max_body_chars]
    html, html_status = html_body(texts['text/html'])
    labels = message.get('labelIds') or []
    sender = headers.get('from', '')
    return storable({**common(sender, headers), 'folder': 'INBOX', 'provider_uid': message['id'],
            'thread_id': message.get('threadId', ''), 'subject': headers.get('subject', ''),
            'sender': sender, 'recipients_json': addresses(headers.get('to', '')),
            'cc_json': addresses(headers.get('cc', '')), 'reply_to_json': addresses(headers.get('reply-to', '')),
            'snippet': ' '.join((message.get('snippet') or body).split())[:500],
            'body_text': body, 'body_html': None if oversized_html else html, 'html_status': 'pending' if missing_html else 'too_large' if oversized_html else html_status, 'html_version': None if missing_html else HTML_VERSION, 'internal_date': datetime.fromtimestamp(int(message['internalDate']) / 1000, tz=UTC) if message.get('internalDate') else None,
            'has_attachments': bool(files), 'attachments_json': json.dumps(files),
            'is_read': 'UNREAD' not in labels, 'is_flagged': 'STARRED' in labels, 'labels_json': json.dumps(labels)})


async def fetch_history(account: MailAccount, request: HistoryRequest) -> HistoryPage:
    """Follow a messages.list continuation independently of the live historyId."""
    token = await service.valid_access_token(account, await service.load_credentials(account))
    headers = {"Authorization": f"Bearer {token}"}
    params = {"q": request.gmail_query(), "maxResults": str(request.limit)}
    if request.folder in IMPORTED_FOLDERS:
        params["includeSpamTrash"] = "true"
    if request.cursor:
        params["pageToken"] = request.cursor
    async with httpx.AsyncClient(timeout=30, base_url=providers.GMAIL_API) as client:
        with request.listing():
            response = await client.get("/messages", params=params, headers=headers)
            response.raise_for_status()
        listing = response.json()
        page = HistoryPage(cursor=listing.get("nextPageToken", ""))
        ids: dict[str, None] = {}
        for ref in listing.get("messages", []):
            # Before the lookup below binds the IDs of the whole page and a request names one.
            with one_mail(page.skipped):
                if unstorable(ref["id"]) or not ref["id"]:
                    raise ValueError("Invalid Gmail message ID")
                ids[ref["id"]] = None
        if len(ids) > request.limit:
            raise ValueError("Oversized Gmail history page")
        known = await mail_message.known_uids(account.id, request.folder, candidates=list(ids)) if ids else {}
        for uid in ids:
            if uid in known:
                continue
            # A mail Gmail refuses to return, or one that cannot be parsed, only leaves itself out.
            with one_mail(page.skipped):
                response = await client.get(f"/messages/{quote(uid, safe='')}", params={"format": "full"}, headers=headers)
                if response.status_code == 404:
                    continue
                response.raise_for_status()
                message = response.json()
                if message["id"] != uid:
                    raise ValueError("Unexpected Gmail message")
                if not request.matches_labels(message.get("labelIds", [])):
                    continue
                await _hydrate_html_parts(client, message, headers, history=True)
                row = parse_message(message, max_body_chars=request.max_body_chars)
                if request.contains(row["internal_date"]):
                    page.rows.append({**row, "folder": request.folder})
        return page
