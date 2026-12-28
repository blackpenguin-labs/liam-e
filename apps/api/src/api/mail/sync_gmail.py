"""Parse Gmail API full-format messages."""

import base64
import json
import logging
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote

import httpx
from db.accessors import mail_message
from db.models.mail_account import MailAccount
from db.models.mail_message import MailMessage

from api.mail import providers, service
from api.mail.sync_types import HTML_VERSION, HistoryPage, HistoryRequest, Reread, SyncChanges, addresses, body_text, html_body, common, gmail_attachment_key, inbox_labels, one_mail, reread_http, storable, unstorable, usable_id, usable_thread_id

logger = logging.getLogger(__name__)


async def fetch_changes(account: MailAccount, *, cursor: str, folders: list[str], limit: int, max_body_chars: int) -> SyncChanges:
    credentials = await service.load_credentials(account)
    token = await service.valid_access_token(account, credentials)
    headers = {"Authorization": f"Bearer {token}"}
    changes = SyncChanges(cursor=cursor)
    async with httpx.AsyncClient(timeout=30, base_url=providers.GMAIL_API) as client:
        ids: set[str] = set()
        deleted: set[str] = set()
        rebuild = not cursor
        skipped = 0
        if cursor:
            page_token = ""
            while True:
                params: dict[str, Any] = {"startHistoryId": cursor, "maxResults": max(1, min(limit, 500)), "historyTypes": ["messageAdded", "labelAdded", "labelRemoved", "messageDeleted"]}
                if page_token:
                    params["pageToken"] = page_token
                response = await client.get("/history", params=params, headers=headers)
                if response.status_code == 404:
                    rebuild = True
                    break
                response.raise_for_status()
                page = response.json()
                changes.cursor = page.get("historyId", changes.cursor)
                for kind, uid in _history_entries(page):
                    if uid is None:
                        skipped += 1
                        continue
                    ids.add(uid)
                    if kind == "messagesDeleted":
                        deleted.add(uid)
                page_token = page.get("nextPageToken", "")
                if not page_token:
                    break
                history = page.get("history")
                last = history[-1] if isinstance(history, list) and history else None
                if len(ids) >= limit and isinstance(last, dict) and last.get("id"):
                    changes.cursor = str(last["id"])
                    break
        if rebuild:
            ids.clear()
            deleted.clear()
            skipped = 0
            changes = SyncChanges(full_rebuild=True)
            profile = await client.get("/profile", headers=headers)
            profile.raise_for_status()
            changes.cursor = profile.json().get("historyId", "")
            page_token = ""
            while len(ids) < limit:
                params = {"q": "in:inbox", "maxResults": min(500, limit - len(ids))}
                if page_token:
                    params["pageToken"] = page_token
                response = await client.get("/messages", params=params, headers=headers)
                response.raise_for_status()
                page = response.json()
                refs = page.get("messages") or []
                # A listing that is no list is one entry that cannot be used.
                usable = [uid for ref in (refs if isinstance(refs, list) else [None]) if (uid := _listed(ref)) is not None]
                skipped += (len(refs) if isinstance(refs, list) else 1) - len(usable)
                ids.update(usable)
                page_token = page.get("nextPageToken", "")
                if not page_token:
                    break
            # A rebuild replaces the indexed inbox by what was listed. One that stopped at its
            # limit has not read the rest of the listing, which may hold any stored mail and any
            # entry that cannot be used: it is unfinished, adds what it lists and deletes nothing.
            changes.incomplete = bool(page_token)
        if skipped:
            # The left-out entry may have named any stored mail: nothing leaves because of this answer.
            changes.incomplete = True
            logger.warning("Gmail poll: listed entries skipped, no usable message or thread ID (%d)", skipped)
        # A deletion is final: asking for those mails would only spend the per-minute quota.
        changes.moved_out.extend(deleted)
        changes.deleted = deleted
        unanswered: set[str] = set()
        for uid in ids - deleted:
            response = await client.get(f"/messages/{quote(uid, safe='')}", params={"format": "full"}, headers=headers)
            if response.status_code == 404:
                changes.moved_out.append(uid)
                continue
            response.raise_for_status()
            message = response.json()
            # Before anything is recorded for this mail: the answer has to be the mail asked for,
            # with a thread ID the index can hold (text, or none at all). Any other answer says
            # nothing about it, so the mail is neither stored nor taken for moved or trashed, and a
            # rebuild keeps its row.
            if not _answers(message, uid):
                unanswered.add(uid)
                continue
            await _hydrate_html_parts(client, message, headers)
            labels = message.get("labelIds") or []
            if not inbox_labels(labels):
                changes.moved_from_inbox(uid, labels)
                continue
            changes.upserts.append(parse_message(message, max_body_chars=max_body_chars))
        if unanswered:
            changes.no_answer(unanswered)
            logger.warning("Gmail poll: mails skipped, the answer names another mail or no usable thread ID (%d)", len(unanswered))
    return changes


_HISTORY_KINDS = ("messagesAdded", "labelsAdded", "labelsRemoved", "messagesDeleted")


def _listed(ref: object) -> str | None:
    """The message ID of one listed entry: the message of a history entry, or a line of the inbox
    listing. None for an entry that is no object, has no message ID a request or a query can
    carry, or names a thread ID the index cannot hold.

    Every listed entry enters here, before anything is done for it. Such an entry only skips
    itself: it is not asked for, not taken for a deletion or a move, and does not count toward the
    page limit. Its answer is then incomplete (`SyncChanges.incomplete`)."""
    if isinstance(ref, dict) and usable_id(ref.get("id")) and usable_thread_id(ref.get("threadId")):
        return ref["id"]
    return None


def _history_entries(page: dict):
    """Every entry of a history page as its kind and its message ID (`_listed`); the ID is None
    for an entry to leave out. A part of the page that has another shape than a history has (an
    event or an entry that is null or no object, a value that is no list) is one such entry."""
    history = page.get("history")
    if history is None:
        return
    if not isinstance(history, list):
        yield "", None
        return
    for event in history:
        if not isinstance(event, dict):
            yield "", None
            continue
        for kind in _HISTORY_KINDS:
            entries = event.get(kind)
            if entries is None:
                continue
            if not isinstance(entries, list):
                yield kind, None
                continue
            for entry in entries:
                yield kind, _listed(entry.get("message") if isinstance(entry, dict) else None)


def _answers(message: object, uid: str) -> bool:
    """Whether the answer to the read of one mail is that mail, with a thread ID the index can
    hold (text, or none at all). Every answer to such a read is checked here before it is used."""
    return isinstance(message, dict) and message.get("id") == uid and usable_thread_id(message.get("threadId"))


async def current_labels(account: MailAccount, candidates: set[str]) -> tuple[dict[str, list[str]], set[str]]:
    """The current labels of these mails, and the mails whose read gave no answer that can be used.

    A mail in neither is gone (404). A mail of the second set is not: nothing is known about it."""
    if not candidates:
        return {}, set()
    credentials = await service.load_credentials(account)
    token = await service.valid_access_token(account, credentials)
    labels = {}
    unanswered = set()
    async with httpx.AsyncClient(timeout=30, base_url=providers.GMAIL_API, headers={"Authorization": f"Bearer {token}"}) as client:
        for uid in candidates:
            try:
                found = await _labels(client, uid)
            except ValueError:
                # Not that mail, no label list, or no JSON at all: the mail's own, not the account's.
                unanswered.add(uid)
                continue
            if found is not None:
                labels[uid] = found
    if unanswered:
        logger.warning("Gmail poll: label reads skipped, the answer names another mail or no usable thread ID (%d)", len(unanswered))
    return labels, unanswered


async def _labels(client: httpx.AsyncClient, uid: str) -> list[str] | None:
    """The labels of one mail, from a ``format=minimal`` read; None when Gmail no longer has it.

    Raises ``ValueError`` for an answer that is not that mail (`_answers`) or has no label list:
    it proves the mail neither present nor gone."""
    response = await client.get(f"/messages/{quote(uid, safe='')}", params={"format": "minimal"})
    if response.status_code == 404:
        return None
    response.raise_for_status()
    item = response.json()
    if not _answers(item, uid) or not isinstance(item.get("labelIds"), list):
        raise ValueError("Missing Gmail message labels")
    return item["labelIds"]


async def gone_from(account: MailAccount, folder: str, uids: list[str]) -> set[str]:
    """Which of these loaded archive or sent mails Gmail has deleted or moved to trash or spam.

    One ``format=minimal`` read per mail: labels only, no content. The history delta reports the
    same changes sooner; this covers what a history gap lost. A mail whose question fails for a
    reason of its own has no answer: it keeps its row and is counted in a log line (`one_mail`).
    A failure that concerns the whole account fails the whole check, which is then retried.
    """
    token = await service.valid_access_token(account, await service.load_credentials(account))
    gone: set[str] = set()
    unanswered: list[str] = []
    async with httpx.AsyncClient(timeout=30, base_url=providers.GMAIL_API, headers={"Authorization": f"Bearer {token}"}) as client:
        for uid in dict.fromkeys(uids):
            with one_mail(unanswered):
                labels = await _labels(client, uid)
                if labels is None or {"TRASH", "SPAM"}.intersection(labels):
                    gone.add(uid)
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


async def _hydrate_html_parts(client: httpx.AsyncClient, message: dict[str, Any], headers: dict[str, str], *, history: bool = False) -> None:
    """Fetch only HTML body parts referenced by Gmail, with bounded bytes and part count.

    A part that cannot be fetched stays without its content, and the mail is stored with
    ``html_status`` ``pending``. The history import (``history``) stores a mail once and never
    reads it again: a mail whose only text is that part would keep an empty text for good. There
    every failure to fetch a part is raised, also an answer without the content, and the guard
    around the mail decides (`sync_types.one_mail`): a failure that concerns the whole account
    fails the page, which is then read again, and any other one leaves the mail out of the
    page and reports it. The two bounds below are no failures and apply there too.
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


def parse_message(message: dict[str, Any], *, max_body_chars: int) -> dict[str, Any]:
    payload = message.get('payload') or {}
    headers = {h['name'].lower(): h['value'] for h in payload.get('headers', [])}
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
