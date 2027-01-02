"""Sync Studio inboxes and parse full-content messages without headers.

The Gmail connector returns no Reply-To field, so ``reply_to_json`` stays empty and replies go to
the sender.

Cursors are Unix seconds: newest, optionally followed by :gap_after:gap_before
for an unfinished window. Window boundaries overlap by one second.
"""

import json
import logging
from collections import Counter
from collections.abc import Awaitable, Callable, Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx

from db.accessors import mail_job
from db.accessors import mail_message as message_access
from db.models.mail_account import MailAccount, inbox_only
from db.models.mail_job import MailJob
from db.models.mail_message import MailMessage

from api.mail import connector_mailbox, connectors
from api.mail.sync_types import HTML_VERSION, HistoryPage, HistoryRequest, PollFlag, Reread, SyncChanges, absent_id, attachments, body_text, html_body, common, inbox_labels, one_mail, storable, usable_id


logger = logging.getLogger(__name__)

# The page of changes a connector answer is being parsed for. The places where such an answer
# enters (`_thread_page`, `_indexed_message`) mark it incomplete when they leave
# out an entry whose ID cannot be used (`_left_out`). Empty for the history import and the body
# re-read, which only add.
_page: ContextVar[SyncChanges | None] = ContextVar("connector_sync_page", default=None)


@contextmanager
def _parsing_for(changes: SyncChanges):
    token = _page.set(changes)
    try:
        yield changes
    finally:
        _page.reset(token)


# The flag of the running poll (`flagging`): whether an answer left an entry out. Unlike the page,
# it outlives a read that fails or starts over after the entry was seen.
_poll: ContextVar[PollFlag | None] = ContextVar("connector_sync_poll", default=None)


@contextmanager
def flagging(flag: PollFlag):
    """Set ``flag`` when a connector answer parsed inside leaves an entry out, also when the read
    that parsed it fails afterwards, or starts over, and returns no page. Inside another such
    block, the outer flag is set as well."""
    outer = _poll.get()
    token = _poll.set(flag)
    try:
        yield flag
    finally:
        _poll.reset(token)
        if flag.incomplete and outer is not None:
            outer.left_out()


def _left_out() -> None:
    """An entry of the answer being parsed was left out because its ID cannot be used: the page it
    is parsed for is incomplete (`SyncChanges.incomplete`), and so is the poll."""
    if (changes := _page.get()) is not None:
        changes.incomplete = True
    if (flag := _poll.get()) is not None:
        flag.left_out()
    logger.warning("Connector answer: entry skipped, no usable provider ID")


async def _thread_page(provider: str, args: dict) -> tuple[list[dict], str]:
    page = await connectors.call_read_tool_json(provider, "search_threads", args)
    threads = page.get("threads") if isinstance(page, dict) else None
    if not isinstance(threads, list) or (_page.get() is None and not all(
            isinstance(row, dict) and isinstance(row.get("id"), str) and row["id"] for row in threads)):
        # Outside a live page (the history import) a listing with such an entry is read again.
        raise ValueError("Incomplete connector thread listing")
    token = page.get("nextPageToken")
    if token is None:
        token = ""
    if not isinstance(token, str):
        raise ValueError("Invalid connector page token")
    # A thread without an ID that a request or query can carry (no object, no ID, an empty one, no
    # text, or text the database refuses) only skips its entry, before the thread is read,
    # compared or stored.
    usable = [row for row in threads if isinstance(row, dict) and usable_id(row.get("id"))]
    # A listed member is checked here as well, before its thread is read in full: that read may
    # fail or return nothing, and the listing would then pass for complete.
    # A member that states no ID at all (`_no_member_id`) is skipped without that mark.
    if len(usable) < len(threads) or not all(_usable_members(row, skip_absent=True) for row in usable):
        _left_out()
    return usable, token


def _no_member_id(row: object) -> bool:
    """Whether a thread member is an object that states no message ID (`absent_id`). It is skipped
    and the poll stays complete; nothing is inferred from it."""
    return isinstance(row, dict) and absent_id(row.get("id"))


def _usable_members(thread: dict, *, skip_absent: bool = False) -> bool:
    """Whether every member a listing names for a thread has an ID a query can carry.
    ``skip_absent`` passes over the members that state no ID at all."""
    rows = thread.get("messages")
    return not isinstance(rows, list) or all(
        (skip_absent and _no_member_id(row)) or (isinstance(row, dict) and usable_id(row.get("id"))) for row in rows)


async def _search(provider: str, query: str) -> list[dict[str, Any]]:
    threads = []
    seen = set()
    token = ""
    while True:
        args: dict[str, Any] = {"query": query, "pageSize": 50}
        if token:
            args["pageToken"] = token
        rows, token = await _thread_page(provider, args)
        threads.extend(rows)
        if not token:
            return threads
        if token in seen:
            raise ValueError("Repeated connector page token")
        seen.add(token)


def incremental_cursor(progress: str) -> str:
    """A legacy worker can always resume the numeric new-mail cursor."""
    if progress.startswith("initial:"):
        return str(json.loads(progress.removeprefix("initial:"))[0])
    return progress or "0"


def import_scan_pending(progress: str) -> bool:
    """An initial history page or a bounded overlapping new-mail scan remains unfinished."""
    parts = progress.split(':')
    return progress.startswith('initial:') or (len(parts) == 3 and all(part.isdigit() for part in parts))


async def fetch_changes(
    account: MailAccount, *, cursor: str, folders: list[str], limit: int, max_body_chars: int,
    before_history: Callable[[SyncChanges], Awaitable[None]] | None = None,
) -> SyncChanges:
    if not cursor.startswith("initial:"):
        return await _fetch_page(account, cursor=cursor, limit=limit, max_body_chars=max_body_chars)
    delta, previous_token = json.loads(cursor.removeprefix("initial:"))
    current = await _fetch_page(account, cursor=str(delta), limit=limit, max_body_chars=max_body_chars)
    if before_history is not None and (
        current.cursor != str(delta)
        or current.upserts
        or current.read_updates
        or current.flag_updates
        or current.moved_out
    ):
        checkpoint = deepcopy(current)
        checkpoint.cursor = "initial:" + json.dumps([current.cursor, previous_token])
        await before_history(checkpoint)
    # The historical read may start over after an expired continuation, or fail and be deferred.
    # An entry it left out before that keeps the poll incomplete either way. The mail it read
    # before that is dropped with its page.
    scanned = PollFlag()
    try:
        with flagging(scanned):
            history = await _history_page(account, cursor, limit, max_body_chars)
    except (ValueError, KeyError, TypeError, httpx.HTTPError) as error:
        if isinstance(error, httpx.HTTPStatusError) and error.response.status_code in (401, 403):
            raise
        scanned.mark(current)
        # Keep this exact historical page for retry. The caller still verifies the mailbox
        # identity after this return and fences publication of the independent delta.
        logger.warning("Connector history page deferred: %s", type(error).__name__)
        current.cursor = "initial:" + json.dumps([current.cursor, previous_token])
        return current
    # A UID seen in the historical page remains ambiguous even if the overlapping delta also lists it.
    current.initial_history_uids.update(row['provider_uid'] for row in history.upserts)
    current.initial_deferred_threads.update(history.deferred_threads)
    current.initial_deferred_threads.update(history.restored_members)
    merge_observations(current, history)
    scanned.mark(current)
    if history.cursor.startswith("initial:"):
        _, token = json.loads(history.cursor.removeprefix("initial:"))
        current.cursor = "initial:" + json.dumps([current.cursor, token])
    return current


def merge_observations(current: SyncChanges, later: SyncChanges) -> None:
    """Combine successive reads of the same mailbox. The caller owns pagination."""
    excluded = set(later.moved_out) | later.unconfirmed_uids
    rows = {row["provider_uid"]: row for row in current.upserts if row["provider_uid"] not in excluded}
    returned = set()
    for row in later.upserts:
        uid = row["provider_uid"]
        if uid in excluded:
            continue
        previous = rows.get(uid, {})
        if row["labels_json"] is None:
            # A singleton inbox match proves the folder but says nothing about the flags.
            row = {**row, "labels_json": previous.get("labels_json"),
                   "is_read": current.read_updates.get(uid, previous.get("is_read")),
                   "is_flagged": current.flag_updates.get(uid, previous.get("is_flagged"))}
        else:
            current.read_updates.pop(uid, None)
            current.flag_updates.pop(uid, None)
        rows[uid] = row
        returned.add(uid)
    current.upserts = list(rows.values())
    current.moved_out = list(dict.fromkeys([uid for uid in current.moved_out if uid not in returned] + later.moved_out))
    current.trashed.difference_update(returned | set(later.moved_out))
    current.trashed.update(later.trashed)
    current.unconfirmed_uids.difference_update(returned)
    current.unconfirmed_uids.update(later.unconfirmed_uids)
    current.read_updates.update(later.read_updates)
    current.flag_updates.update(later.flag_updates)
    current.deferred_threads.extend(later.deferred_threads)
    current.incomplete = current.incomplete or later.incomplete
    for thread, labels in later.restored_members.items():
        current.restored_members.setdefault(thread, {}).update(labels)


async def _thread_messages(provider: str, thread_id: str):
    try:
        thread = await connectors.call_read_tool_json(provider, "get_thread",
            {"threadId": thread_id, "messageFormat": "FULL_CONTENT"})
    except httpx.HTTPStatusError as error:
        if error.response.status_code in (401, 403):
            raise
        return [] if error.response.status_code == 404 else None
    except (ValueError, TypeError, httpx.TransportError):
        return None
    if not isinstance(thread, dict):
        return None
    if not usable_id(thread.get("id")):
        # The answer does not say which thread it holds (no ID, an empty one, no text, or text
        # the database refuses): its members are not taken for those of the thread asked for,
        # and the poll is incomplete.
        _left_out()
        return None
    if thread["id"] != thread_id:
        return None
    messages = thread.get("messages")
    return messages if isinstance(messages, list) else None


type LabelCheck = tuple[str, dict[str, str], list[str] | None]


class PendingLabelChecks:
    """Pending delivery checks and point-read results from one verified mailbox poll."""

    def __init__(self, jobs: Sequence[MailJob], binding: str, uncertain_uids: set[str]):
        self.targets = {job.id: json.loads(job.payload_json) for job in jobs}
        self.binding = binding
        self.by_thread: dict[str, set[str]] = {}
        self.protected_uids = uncertain_uids.copy()
        self.point_only_uids: set[str] = set()
        self.observed: dict[str, dict[str, list[str]]] = {}
        for target in self.targets.values():
            if target["binding"] == binding:
                uid = target["provider_uid"]
                self.by_thread.setdefault(target["thread_id"], set()).add(uid)
                self.protected_uids.add(uid)
                if target.get("source") != mail_job.DEFERRED_SYNC_LABEL_CHECK:
                    self.point_only_uids.add(uid)

    def results(self) -> list[LabelCheck]:
        return [
            (job_id, target, self.observed.get(target["thread_id"], {}).get(target["provider_uid"])
             if target["binding"] == self.binding else None)
            for job_id, target in self.targets.items()
        ]


async def confirm_trash_conflicts(
    account: MailAccount, changes: SyncChanges, candidates: dict[str, str], *,
    pending: PendingLabelChecks | None = None, defer_probes: bool = False,
) -> None:
    """Verify Trash conflicts and pending deliveries with one point read per thread."""
    if defer_probes:
        # The checkpoint may publish without a point read. Hold back conflicting rows and flags.
        exclude_label_observations(changes, set(candidates))
        return
    rows = {row["provider_uid"]: row for row in changes.upserts}
    by_thread: dict[str, set[str]] = {}
    uncertain = set()
    for uid, thread in candidates.items():
        by_thread.setdefault(rows.get(uid, {}).get("thread_id") or thread, set()).add(uid)
    if pending is not None:
        for thread in pending.by_thread:
            by_thread.setdefault(thread, set())
    point_only = pending.point_only_uids if pending is not None else set()
    for thread, trash_uids in by_thread.items():
        pending_uids = pending.by_thread.get(thread, set()) if pending is not None else set()
        latest: dict[str, list[str]] = {}
        if thread:
            latest = await _sync_thread_labels(
                account.provider, thread, trash_uids, pending_uids, point_only_uids=pending_uids & point_only)
            if pending is not None and pending_uids:
                pending.observed[thread] = latest
        for uid in trash_uids:
            if uid in latest:
                changes.observe_current_labels(uid, latest[uid], rows.get(uid))
            else:
                uncertain.add(uid)
                changes.read_updates.pop(uid, None)
                changes.flag_updates.pop(uid, None)
    if uncertain:
        # A missing member in an incomplete thread cannot settle a legacy conflict.
        changes.upserts = [row for row in changes.upserts if row["provider_uid"] not in uncertain]
        changes.moved_out = [uid for uid in changes.moved_out if uid not in uncertain]
        changes.trashed.difference_update(uncertain)


async def _sync_thread_labels(
    provider: str, thread: str, trash_uids: set[str], pending_uids: set[str], *, point_only_uids: set[str],
) -> dict[str, list[str]]:
    uids = trash_uids | pending_uids
    point_labels: dict[str, list[str]] | None = None

    def remember_point(fmt: str, observed: dict[str, list[str]]) -> None:
        nonlocal point_labels
        if fmt == "MINIMAL":
            point_labels = observed.copy()

    try:
        return await connectors.thread_labels(provider, thread, uids, point_only_uids=point_only_uids,
            on_read=remember_point if pending_uids else None)
    except httpx.HTTPStatusError as error:
        status = error.response.status_code
        if status == 404:
            if point_labels is None:  # The MINIMAL read itself confirmed the thread is gone.
                return dict.fromkeys(uids, [])
            return dict.fromkeys(uids - point_only_uids, []) | point_labels
        if status in (401, 403) or (trash_uids and status not in (400, 410, 422)):
            raise
    except json.JSONDecodeError:
        # A text tool error leaves unread members inconclusive.
        pass
    except (ValueError, httpx.TransportError):
        if trash_uids:
            raise
    return point_labels or {}


def exclude_label_observations(changes: SyncChanges, uids: set[str]) -> None:
    """Hold back deliveries whose folder and flags require a point read."""
    if not uids:
        return
    changes.upserts = [row for row in changes.upserts if row["provider_uid"] not in uids]
    changes.moved_out = [uid for uid in changes.moved_out if uid not in uids]
    changes.confirmed_inbox.difference_update(uids)
    changes.trashed.difference_update(uids)
    for uid in uids:
        changes.read_updates.pop(uid, None)
        changes.flag_updates.pop(uid, None)


async def apply_label_checks(session, account: MailAccount, binding: str, checked: Sequence[LabelCheck]) -> None:
    completed, pending = [], []
    for job_id, target, labels in checked:
        if target["binding"] != binding:
            completed.append(job_id)
            continue
        row = await message_access.get_message(target["message_id"], session)
        if (row is not None and row.account_id == account.id and not row.unverified_connector
                and row.provider_uid == target["provider_uid"] and row.thread_id == target["thread_id"]):
            if labels is None:
                pending.append(job_id)
                continue
            await message_access.commit_trash_move(row, {
                "folder": connectors.observed_folder(labels), "labels_json": json.dumps(sorted(labels)),
                "is_read": "UNREAD" not in labels, "is_flagged": "STARRED" in labels,
            }, sync_session=session)
        completed.append(job_id)
    await mail_job.finish_connector_label_checks(session, completed, pending)


async def _history_page(account, cursor, limit, max_body_chars):
    try:
        return await _fetch_page(account, cursor=cursor, limit=limit, max_body_chars=max_body_chars)
    except httpx.HTTPStatusError as error:
        if error.response.status_code not in (400, 410):
            raise
        # Restart expired provider pagination independently of the new-mail watermark.
        return await _fetch_page(account, cursor="", limit=limit, max_body_chars=max_body_chars)


async def _fetch_page(account: MailAccount, *, cursor: str, limit: int, max_body_chars: int) -> SyncChanges:
    with _parsing_for(SyncChanges()) as changes:
        await _read_page(account, changes, cursor=cursor, limit=limit, max_body_chars=max_body_chars)
    return changes


async def _read_page(account: MailAccount, changes: SyncChanges, *, cursor: str, limit: int, max_body_chars: int) -> None:
    parts = cursor.split(":")
    valid = len(parts) in (1, 3) and all(part.isdigit() for part in parts)
    newest = int(parts[0]) if valid else 0
    page_token = ""
    if cursor.startswith("initial:"):
        _, page_token = json.loads(cursor.removeprefix("initial:"))
    gap = (int(parts[1]), int(parts[2])) if valid and len(parts) == 3 else None
    # Provider UIDs keep their local IDs, including legacy rows referenced by tasks and history.
    if connectors.mailbox_credential.get() is not None:
        known = await message_access.known_uids(account.id, "INBOX", verified_only=True)
    else:
        known = await message_access.known_uids(account.id, "INBOX")
    seen = set(known) if valid else set()

    async def scan(query: str, lower: int | None, upper: int | None) -> tuple[bool, int | None, int | None]:
        nonlocal page_token
        token = page_token if not valid else ""
        frontier = latest = None
        for _ in range(10):
            args: dict[str, Any] = {"query": query, "pageSize": 50 if valid else min(50, limit)}
            if token:
                args["pageToken"] = token
            threads, next_token = await _thread_page(account.provider, args)
            for thread in threads:
                if valid and len(changes.upserts) >= limit and frontier is not None:
                    return False, frontier, latest
                thread_id = thread["id"]
                messages = await _thread_messages(account.provider, thread_id)
                if messages is None:
                    changes.deferred_threads.append(thread_id)
                    continue
                thread_latest = None
                members = _member_labels(thread)
                for message, parsed in _indexed_members(account, thread_id, messages, max_body_chars):
                    if parsed is None:
                        if thread_id not in changes.deferred_threads:
                            changes.deferred_threads.append(thread_id)
                        continue
                    stamp = int(parsed["internal_date"].timestamp())
                    thread_latest = stamp if thread_latest is None else max(thread_latest, stamp)
                    if (lower is not None and stamp <= lower) or (upper is not None and stamp >= upper):
                        continue
                    latest = stamp if latest is None else max(latest, stamp)
                    uid = parsed["provider_uid"]
                    belongs = _apply_inbox_evidence(parsed, message.get("labelIds"), len(messages), members)
                    if belongs is None:
                        changes.deferred_threads.append(thread_id)
                        changes.unconfirmed_uids.add(uid)
                    elif belongs and uid not in seen:
                        changes.upserts.append(parsed)
                        seen.add(uid)
                    elif not belongs:
                        changes.moved_from_inbox(uid, json.loads(parsed["labels_json"] or "[]"))
                if thread_latest is not None:
                    frontier = min(thread_latest, upper) if upper is not None else thread_latest
            token = next_token
            if not valid:
                page_token = token
            if not token:
                return True, frontier, latest
            if not valid and len(changes.upserts) >= limit:
                return False, frontier, latest
        return False, frontier, latest

    old_newest = newest
    done, frontier, latest = await scan(f"in:inbox after:{newest - 1}" if valid else "in:inbox", newest - 1 if valid else None, None)
    if latest is not None:
        newest = max(newest, latest)
    if not valid and not done:
        # Finish the current page before saving its opaque successor. Equal timestamps do not skip rows.
        changes.cursor = "initial:" + json.dumps([newest, page_token])
        return
    if valid and not done and frontier is not None:
        gap = (gap[0] if gap else old_newest, frontier)
    if gap and gap[1] < gap[0]:
        gap = None
    if valid and gap and len(changes.upserts) < limit:
        done, frontier, _ = await scan(f"in:inbox after:{gap[0] - 1} before:{gap[1] + 1}", gap[0] - 1, gap[1] + 1)
        if done:
            gap = None
        elif frontier is not None:
            gap = (gap[0], frontier)
        if gap and gap[1] < gap[0]:
            gap = None
    changes.cursor = str(newest) + (f":{gap[0]}:{gap[1]}" if gap else "")
    if valid:
        threads = await _search(account.provider, "in:inbox newer_than:14d")
        present = {thread["id"] for thread in threads}
        members_by_thread = {thread["id"]: _member_labels(thread) for thread in threads}
        listed_members = {uid: (thread_id, labels) for thread_id, members in members_by_thread.items()
                          for uid, labels in (members or {}).items()}
        indexed = set(known) | {row["provider_uid"] for row in changes.upserts}
        candidates = [uid for uid, (_, labels) in listed_members.items()
                      if uid not in indexed and (not isinstance(labels, list) or inbox_labels(labels))]
        bare_threads = [thread_id for thread_id, members in members_by_thread.items()
                        if members == {} and not members.partial]
        cutoff = datetime.now(UTC) - timedelta(days=14)
        for uid, stored_thread in await message_access.archived_connector_members(account.id, candidates, bare_threads, cutoff):
            thread_id, labels = listed_members.get(uid, (stored_thread, None))
            if uid not in indexed:
                evidence = changes.restored_members.setdefault(thread_id, {})
                if isinstance(labels, list) and inbox_labels(labels):
                    evidence[uid] = labels
        fallback = {}
        for uid, local_id in known.items():
            message = await message_access.get_message(local_id)
            if message is None:
                continue
            date = message.internal_date
            if date is not None and (date.replace(tzinfo=UTC) if date.tzinfo is None else date) < cutoff:
                continue
            if uid in listed_members and isinstance(listed_members[uid][1], list):
                _, labels = listed_members[uid]
                if not inbox_labels(labels):
                    changes.moved_from_inbox(uid, labels)
                else:
                    changes.read_updates[uid] = "UNREAD" not in labels
                    changes.flag_updates[uid] = "STARRED" in labels
            elif message.thread_id not in present:
                changes.moved_out.append(uid)
            else:
                fallback[uid] = message.thread_id
        if fallback:
            with _parsing_for(SyncChanges()) as search:
                unread = {thread["id"] for thread in await _search(account.provider, "is:unread in:inbox newer_than:14d")}
            changes.incomplete = changes.incomplete or search.incomplete
            # A search that left an entry out names its unread threads but proves no other thread
            # read: the left-out entry may be one of them, and its mail keeps the stored state.
            changes.read_updates.update({uid: thread_id not in unread for uid, thread_id in fallback.items()
                                         if thread_id in unread or not search.incomplete})


def _indexed_members(
    account: MailAccount, thread_id: str, members: list, max_body_chars: int,
) -> Iterator[tuple[Any, dict[str, Any] | None]]:
    counts = Counter()
    if inbox_only(account):
        counts.update(row['id'] for row in members if isinstance(row, dict) and usable_id(row.get('id')))
    for row in members:
        uid = row.get('id') if isinstance(row, dict) else None
        proof_account_id = account.id if isinstance(uid, str) and counts[uid] == 1 else None
        yield row, _indexed_message(row, thread_id, max_body_chars, proof_account_id=proof_account_id)


def _indexed_message(row, thread_id, max_body_chars, *, proof_account_id: str | None = None):
    if _no_member_id(row):
        # The member states no message ID: it is skipped and the poll stays complete.
        return None
    if not isinstance(row, dict) or not usable_id(row.get("id")):
        # A message ID that no query can carry (no text, or text the database refuses): the
        # member is not stored and not taken for moved.
        _left_out()
        return None
    try:
        proof = connector_mailbox.inbox_header_proof(proof_account_id, thread_id, row) if proof_account_id is not None else None
        parsed = parse_message({"htmlBody": None, **row}, thread_id=thread_id, folder="INBOX", max_body_chars=max_body_chars)
        if proof is not None:
            parsed['connector_inbox_header_proof'] = proof
    except (KeyError, TypeError, ValueError):
        return None
    return parsed if parsed["internal_date"] is not None else None


class _Members(dict):
    """The labels a listing gives for the members of one thread, by message ID.

    ``partial``: the listing also named a member without an ID that a query can carry. The labels
    of the other members still hold for exactly those members, but the list no longer says which
    members the thread has: nothing is inferred from its size or from a member it lacks."""

    partial = False


def _member_labels(thread: dict) -> _Members | None:
    rows = thread.get("messages")
    if rows is None:
        return _Members()
    if not isinstance(rows, list):
        return None
    members = _Members({row["id"]: row.get("labelIds") for row in rows
                        if isinstance(row, dict) and usable_id(row.get("id"))})
    # `_thread_page` marked the page incomplete when it parsed the listing, unless every member
    # it skipped states no ID at all. The list is partial either way.
    members.partial = not _usable_members(thread)
    return members


def _label_fields(labels: list) -> dict[str, Any]:
    return {"is_read": "UNREAD" not in labels, "is_flagged": "STARRED" in labels, "labels_json": json.dumps(labels)}


def _apply_inbox_evidence(message, labels, thread_size, members) -> bool | None:
    if isinstance(labels, list):
        return inbox_labels(labels)
    if members is None:
        return None
    uid = message["provider_uid"]
    matched_labels = members.get(uid)
    if isinstance(matched_labels, list):
        message.update(_label_fields(matched_labels))
        return inbox_labels(matched_labels)
    if getattr(members, "partial", False):
        # The member without a usable ID may be this very mail, or the thread's only inbox mail.
        return None
    if thread_size == 1 and (not members or set(members) == {uid}):
        message.update(labels_json=None, is_read=None, is_flagged=None)
        return True
    # The search matched the thread, but a sibling may be its only inbox message.
    return None


async def _inbox_evidence(provider: str, thread_id: str, stamp: int):
    """Check the current inbox near the message date, even for mail outside the recent window."""
    token = ""
    query = f"in:inbox after:{max(0, stamp - 1)} before:{stamp + 2}"
    for _ in range(10):
        args = {"query": query, "pageSize": 50}
        if token:
            args["pageToken"] = token
        threads, token = await _thread_page(provider, args)
        for item in threads:
            if item["id"] != thread_id:
                continue
            return True, _member_labels(item)
        if not token:
            return False, {}
    return None, {}


async def _message_in_inbox(provider, thread_id, message, labels, thread_size, evidence, restored) -> bool | None:
    if isinstance(labels, list):
        return inbox_labels(labels)
    stamp = int(message["internal_date"].timestamp())
    if stamp not in evidence:
        try:
            evidence[stamp] = await _inbox_evidence(provider, thread_id, stamp)
        except httpx.HTTPStatusError as error:
            if error.response.status_code in (401, 403):
                raise
            evidence[stamp] = (None, {})
        except (ValueError, TypeError, httpx.TransportError):
            evidence[stamp] = (None, {})
    listed, members = evidence[stamp]
    if listed is not True:
        return listed
    uid = message["provider_uid"]
    belongs = _apply_inbox_evidence(message, labels, thread_size, members)
    if belongs is True and message["labels_json"] is None and uid in restored:
        message.update(_label_fields(restored[uid]))
    return belongs


async def retry_threads(account: MailAccount, thread_ids: list[str], max_body_chars: int, *, restored_members=None) -> SyncChanges:
    """Direct reads by thread ID need current inbox evidence before restoring messages."""
    with _parsing_for(SyncChanges()) as recovered:
        await _retry_threads(account, recovered, thread_ids, max_body_chars, restored_members)
    return recovered


async def _retry_threads(account: MailAccount, recovered: SyncChanges, thread_ids: list[str], max_body_chars: int, restored_members) -> None:
    recheck = {}
    for thread_id in thread_ids:
        messages = await _thread_messages(account.provider, thread_id)
        pending = messages is None
        evidence = {}
        restored = (restored_members or {}).get(thread_id, {})
        for row, parsed in _indexed_members(account, thread_id, messages or [], max_body_chars):
            if parsed is None:
                pending = True
                continue
            uid = parsed["provider_uid"]
            in_inbox = await _message_in_inbox(account.provider, thread_id, parsed, row.get("labelIds"), len(messages), evidence, restored)
            if in_inbox is None:
                if restored:
                    recheck[thread_id, uid] = parsed
                    continue
                recovered.unconfirmed_uids.add(uid)
                pending = True
            elif in_inbox:
                recovered.upserts.append(parsed)
            else:
                recovered.moved_from_inbox(uid, json.loads(parsed["labels_json"] or "[]"))
        if pending:
            recovered.deferred_threads.append(thread_id)
    if recheck:
        # Some connectors expose message labels only in the recent listing. Reread it
        # after the full threads. A sibling or an earlier positive is never sufficient.
        try:
            threads = await _search(account.provider, "in:inbox newer_than:14d")
        except httpx.HTTPStatusError as error:
            if error.response.status_code in (401, 403):
                raise
            threads = []
        except (ValueError, TypeError, httpx.TransportError):
            threads = []
        labels_by_item = {(thread["id"], uid): labels for thread in threads
                          for uid, labels in (_member_labels(thread) or {}).items() if isinstance(labels, list)}
        for (thread_id, uid), parsed in recheck.items():
            labels = labels_by_item.get((thread_id, uid))
            if labels is None:
                recovered.unconfirmed_uids.add(uid)
                recovered.deferred_threads.append(thread_id)
            elif inbox_labels(labels):
                parsed.update(_label_fields(labels))
                recovered.upserts.append(parsed)
            else:
                recovered.moved_from_inbox(uid, labels)


async def fetch_bodies(account: MailAccount, messages: list[MailMessage], *, max_body_chars: int) -> Reread:
    """Re-read messages thread by thread; see `Reread` for the result."""
    wanted: dict[str, list[str]] = {}
    for message in messages:
        wanted.setdefault(message.thread_id, []).append(message.provider_uid)
    found: Reread = {}
    for thread_id, uids in wanted.items():
        try:
            full = await connectors.call_read_tool_json(account.provider, "get_thread", {"threadId": thread_id, "messageFormat": "FULL_CONTENT"})
        except ValueError:
            # Text instead of JSON: an unknown thread, but also a tool error or rate limit. Not answered,
            # so the mail is asked again later, each time after a longer wait (sync.refresh_bodies).
            continue
        except httpx.HTTPError:
            break  # connector unreachable or refusing: the rest waits for the next run
        items = {item.get("id"): item for item in full.get("messages", []) if isinstance(item, dict)} if isinstance(full, dict) else {}
        for uid in uids:
            found[uid] = parse_message({"htmlBody": None, **items[uid]}, thread_id=thread_id, folder="INBOX", max_body_chars=max_body_chars) if uid in items else None
    return found


def parse_message(message: dict[str, Any], *, thread_id: str, folder: str, max_body_chars: int) -> dict[str, Any]:
    body = body_text([message.get('plaintextBody') or ''], [message.get('htmlBody') or ''])[:max_body_chars]
    html, html_status = html_body([message.get('htmlBody') or ''])
    labels = message.get('labelIds') or []
    sender = message.get('sender') or ''
    try:
        date = datetime.fromisoformat(message['date']) if message.get('date') else None
    except ValueError:
        date = None
    files = attachments(message.get('attachments') or [])
    return storable({**common(sender, {}), 'folder': folder, 'provider_uid': message['id'],
            'thread_id': thread_id, 'subject': message.get('subject') or '', 'sender': sender,
            'recipients_json': json.dumps(message.get('toRecipients') or []), 'cc_json': json.dumps(message.get('ccRecipients') or []),
            'snippet': ' '.join((message.get('snippet') or body).split())[:500], 'body_text': body, 'body_html': html, 'html_status': html_status if 'htmlBody' in message else 'pending', 'html_version': HTML_VERSION if 'htmlBody' in message else None,
            'internal_date': date, 'has_attachments': bool(message.get('attachmentIds') or files),
            'attachments_json': json.dumps(files), **_label_fields(labels)})


async def gone_from(account: MailAccount, folder: str, threads: dict[str, set[str]]) -> set[str]:
    """Which loaded archive or sent mails, given per thread, the mailbox has deleted or moved to trash or spam.

    Called only inside the pinned, verified mailbox. One ``MINIMAL`` thread read per thread: labels,
    no content. Proof is a thread the connector answers ``404`` for, or a mail it lists with the
    TRASH or SPAM label. A mail missing from the members of a thread that still exists proves
    nothing and keeps its row: the answer may be a partial member list, and nothing in it says
    that it is complete. A permanently deleted mail of a thread that still exists therefore
    stays in the index; the connector offers no read of a single mail that could prove it gone.

    A thread whose read fails for a reason of its own only leaves itself out (`one_mail`): the
    connector refuses it (``400``, for example), or answers with something that is no member
    list of that thread (another thread, no members). Nothing is known about its mails, which
    keep their rows, and the threads after it still count. The same holds for a member without
    an ID that can be used: it names no mail, the mail it stands for keeps its row, and the
    other members of the thread still count. A log line gives the reason for each such thread
    and member and nothing of the answer. A failure that concerns the whole account
    (`sync_types.concerns_account`) fails the check, which is then retried.
    """
    gone: set[str] = set()
    unknown: list[str] = []
    for thread_id, uids in threads.items():
        with one_mail(unknown, connector=True):
            try:
                thread = await connectors.call_read_tool_json(account.provider, "get_thread",
                                                              {"threadId": thread_id, "messageFormat": "MINIMAL"})
            except httpx.HTTPStatusError as error:
                if error.response.status_code != 404:
                    raise
                gone.update(uids)
                continue
            listed = thread.get("messages") if isinstance(thread, dict) and thread.get("id") == thread_id else None
            if not isinstance(listed, list) or not listed:
                raise ValueError("Incomplete connector thread")
            members: dict[str, Any] = {}
            for item in listed:
                with one_mail(unknown):
                    members[_member_id(item)] = item.get("labelIds")
            for uid in uids:
                labels = members.get(uid)
                if isinstance(labels, list) and {"TRASH", "SPAM"}.intersection(label for label in labels if isinstance(label, str)):
                    gone.add(uid)
    if unknown:
        logger.warning("Connector history: thread or thread member without a usable answer proves nothing (%s)",
                       ", ".join(sorted(unknown)))
    return gone


def _member_id(item) -> str:
    """The ID of one entry of a thread's member list. Raises for an entry that has none a mail
    could be found by: the entry is no object, or its ID is missing, empty or no text."""
    if not isinstance(item["id"], str) or not item["id"]:
        raise ValueError("Connector message without an ID")
    return item["id"]


async def _history_thread(provider: str, thread_id: str) -> list:
    """The members of one thread of a history page, with their content. A thread that is gone
    since the listing (``404``) has none. Raises for every other refusal, and for an answer
    that is no member list of that thread."""
    try:
        thread = await connectors.call_read_tool_json(provider, "get_thread",
                                                      {"threadId": thread_id, "messageFormat": "FULL_CONTENT"})
    except httpx.HTTPStatusError as error:
        if error.response.status_code != 404:
            raise
        return []
    if not isinstance(thread, dict) or thread.get("id", thread_id) != thread_id or not isinstance(thread.get("messages"), list):
        raise ValueError("Incomplete history thread")
    return thread["messages"]


async def fetch_history(account: MailAccount, request: HistoryRequest) -> HistoryPage:
    """Called only inside the pinned, verified mailbox. A matching thread is not a matching mail.

    A thread whose read fails for a reason of its own only leaves itself out, with all its
    mails (`one_mail`): the connector refuses it (``400``, for example), or answers with
    something that is no member list of that thread. So does a member of a thread answer that
    has no ID or cannot be parsed. A failure that concerns the whole account
    (`sync_types.concerns_account`) fails the page, which is then read again.
    """
    args = {"query": request.gmail_query(), "pageSize": min(request.limit, 10)}
    if request.cursor:
        args["pageToken"] = request.cursor
    with request.listing():
        threads, cursor = await _thread_page(account.provider, args)
    if len(threads) > args["pageSize"]:
        raise ValueError("Oversized connector history page")
    page = HistoryPage(cursor=cursor)
    for thread in threads:
        # No row of the thread is kept before the last loop, so a thread that fails leaves none.
        with one_mail(page.skipped, connector=True):
            thread_id = thread["id"]
            messages = await _history_thread(account.provider, thread_id)
            members = _member_labels(thread) or {}
            listed = []
            for item in messages:
                # Before the labels of the members are looked up by their IDs.
                with one_mail(page.skipped):
                    _member_id(item)
                    listed.append(item)
            missing = {item["id"] for item in listed if item.get("labelIds") is None and members.get(item["id"]) is None}
            if missing:
                members.update(await connectors.thread_labels(account.provider, thread_id, missing, minimal_only=True))
            for item in listed:
                with one_mail(page.skipped):
                    labels = item.get("labelIds")
                    if labels is None:
                        labels = members.get(item["id"])
                    if not isinstance(labels, list) or not request.matches_labels(labels):
                        continue
                    row = parse_message({"htmlBody": None, **item}, thread_id=thread_id, folder="INBOX", max_body_chars=request.max_body_chars)
                    if request.contains(row["internal_date"]):
                        page.rows.append({**row, **_label_fields(labels), "folder": request.folder})
    return page
