"""Parse RFC 822 messages fetched over IMAP."""

import asyncio
import email
import imaplib
import json
import logging
import re
from collections.abc import Callable
from datetime import UTC, datetime, timedelta, timezone
from email import policy
from email.utils import parsedate_to_datetime
from threading import Event
from typing import Any

from db.accessors import mail_message as message_access
from db.models.mail_account import MailAccount
from db.models.mail_message import HTML_IDENTITY_VERSION, IMPORTED_FOLDERS, PROVIDER_FOLDER, MailMessage

from api.mail import service, transport
from api.mail.headers import sender_address
from api.mail.provider_folders import imap_history_folders, imap_import_mailbox
from api.mail.sync_types import FolderPage, HistoryPage, HistoryRequest, Reread, SyncChanges, addresses, body_text, html_body, common, one_mail, storable, unstorable

logger = logging.getLogger(__name__)

# How a server words a limit or a quota when it refuses a command for the time being.
_LIMIT_WORDS = ("OVERQUOTA", "RATE LIMIT", "THROTTL", "TOO MANY", "[LIMIT]")


def _open_inbox(connection, email_address: str, password: str) -> None:
    try:
        connection.login(email_address, password)
    except imaplib.IMAP4.abort:
        raise
    except UnicodeError:
        # imaplib encodes the LOGIN command as ASCII; the codec error quotes the offending
        # character of the password, so answer like a rejected login without chaining it.
        raise service.CredentialError("IMAP login rejected") from None
    except imaplib.IMAP4.error as error:
        if any(reason in str(error).upper() for reason in _LIMIT_WORDS):
            raise RuntimeError("IMAP temporarily refused login") from None
        raise service.CredentialError("IMAP login rejected") from error
    status, _ = connection.select('"INBOX"', readonly=True)
    if status != "OK":
        raise RuntimeError("IMAP select failed")


def _logout(connection) -> None:
    try:
        connection.logout()
    except (imaplib.IMAP4.error, OSError):
        pass


def _inbox_flags(connection, uid_set: str) -> dict[str, list[bytes]]:
    status, data = connection.uid("fetch", uid_set, "(FLAGS)")
    if status != "OK":
        raise RuntimeError("IMAP flags fetch failed")
    result = {}
    for entry in data or []:
        raw = entry[0] if isinstance(entry, tuple) else entry
        if not isinstance(raw, bytes):
            continue
        uid = re.search(rb"\bUID\s+(\d+)", raw, re.I)
        if uid:
            match = re.search(rb"\bFLAGS\s*\(([^)]*)\)", raw, re.I)
            if not match:
                raise RuntimeError("IMAP flags missing")
            flags = match[1].lower().split()
            result[uid[1].decode()] = flags
    return result


# RFC 3501 date-time: "17-Jul-2026 02:44:25 -0700", a one-digit day padded with a space.
_INTERNALDATE = re.compile(rb'\bINTERNALDATE\s+"\s?(\d{1,2})-([A-Za-z]{3})-(\d{4}) (\d{2}):(\d{2}):(\d{2}) ([+-])(\d{2})(\d{2})"', re.I)
_MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")


def _internal_date(data) -> datetime | None:
    """When the server took the mail in (INTERNALDATE), from the fetch answer's own items.

    The sender writes the ``Date`` header; this time is the server's. Only the items around the
    message literal are read, never the message, which could quote such an item. The month names
    are parsed here, so the process locale does not matter.
    """
    for entry in data or []:
        items = entry[0] if isinstance(entry, tuple) else entry
        match = _INTERNALDATE.search(items) if isinstance(items, bytes) else None
        if match is None:
            continue
        day, month, year, hour, minute, second, sign, offset_hours, offset_minutes = (group.decode("ascii") for group in match.groups())
        try:
            offset = timedelta(hours=int(offset_hours), minutes=int(offset_minutes)) * (-1 if sign == "-" else 1)
            local = datetime(int(year), _MONTHS.index(month.lower()) + 1, int(day), int(hour), int(minute), int(second), tzinfo=timezone(offset))
        except ValueError:
            return None
        return local.astimezone(UTC)
    return None


def _message_part(data) -> tuple[bytes, bytes] | None:
    """FETCH attributes may follow the literal. Never search the mail itself for flags or UID."""
    for index, entry in enumerate(data or []):
        if isinstance(entry, tuple) and entry[1]:
            suffix = data[index + 1] if index + 1 < len(data) else None
            metadata = entry[0] + b" " + suffix if isinstance(suffix, bytes) else entry[0]
            return metadata, entry[1]
    return None


_FLAG_RECENT = 200
# Older indexed inbox mail checked per poll, and the polls after which all of it has been checked.
_FLAG_OLDER = 2_000
FLAG_ROTATION_POLLS = 6


def _flag_windows(numeric: list[int], poll: int) -> list[list[int]]:
    """The UIDs whose flags and presence this poll checks: the newest ones, and a slice of the older ones.

    An inbox of up to ``_FLAG_RECENT + _FLAG_OLDER`` indexed mails is checked completely on every
    poll. A larger one is checked in slices that grow with it, so reading, moving or deleting an
    older mail elsewhere reaches the index within ``FLAG_ROTATION_POLLS`` polls, whatever the size.
    """
    if len(numeric) <= 2 * _FLAG_RECENT:
        return [numeric]
    ordered = sorted(numeric, reverse=True)
    older = ordered[_FLAG_RECENT:]
    size = max(_FLAG_OLDER, -(-len(older) // FLAG_ROTATION_POLLS))
    start = (poll % -(-len(older) // size)) * size
    return [ordered[:_FLAG_RECENT], older[start:start + size]]


def _uid_set(window: list[int]) -> str:
    # A long list of single UIDs can exceed a server's command length; a range has no such limit.
    if max(window) - min(window) < 500 or len(window) > 2 * _FLAG_RECENT:
        return f"{min(window)}:{max(window)}"
    return ",".join(map(str, window))


def _fetch(host: str, port: int, email_address: str, password: str, cursor: str, known: dict[str, str], hidden: dict[str, str], limit: int, max_body_chars: int, poll: int = 0) -> SyncChanges:
    connection = transport.open_imap(host, port)
    try:
        _open_inbox(connection, email_address, password)
        _, values = connection.response("UIDVALIDITY")
        validity = values[0].decode() if values and values[0] else ""
        if not validity:
            raise RuntimeError("IMAP UIDVALIDITY missing")
        previous_validity, separator, position = cursor.partition(":")
        previous_uid, _, pending_json = position.partition(":")
        rebuild = not separator or previous_validity != validity or not previous_uid.isdigit()
        # Read suffixes from earlier draft workers once. New cursors stay readable by the base API.
        pending = {}
        if pending_json and not rebuild:
            try:
                pending = json.loads(pending_json)
                if not isinstance(pending, dict) or not all(uid.isascii() and uid.isdigit() and isinstance(local_id, str)
                                                           for uid, local_id in pending.items()):
                    raise ValueError("Invalid deferred IMAP UIDs")
            except ValueError:
                rebuild, pending = True, {}
        prefix = f"{validity}:"
        current_hidden = {key[len(prefix):]: local_id for key, local_id in hidden.items() if key.startswith(prefix)}
        pending.update(current_hidden)
        if rebuild:
            known = {}
        last = 0 if rebuild else int(previous_uid)
        status, data = connection.uid("search", None, "ALL" if rebuild else "UID", *(() if rebuild else (f"{last + 1}:*",)))
        if status != "OK":
            raise RuntimeError("IMAP search failed")
        uids = []
        skipped = 0
        for line in data or []:
            for token in (line or b"").split():
                # IMAP UIDs are nonzero unsigned 32-bit numbers.
                uid = int(token) if len(token) <= 10 and token.isdigit() else 0
                if not 0 < uid <= 0xFFFFFFFF:
                    skipped += 1
                elif uid > last:
                    uids.append(uid)
        if skipped:
            logger.warning("IMAP inbox search skipped %d malformed UID tokens", skipped)
            if rebuild and not uids:
                # Publishing an empty rebuild would delete the indexed inbox.
                raise RuntimeError("IMAP inbox search returned no valid UIDs")
        uids.sort()
        selected = uids[-limit:] if rebuild else uids[:limit]
        changes = SyncChanges(full_rebuild=rebuild, cursor=f"{validity}:{selected[-1] if selected else last}")
        # A UID token that is no UID was left out above, before any FETCH named it: the search
        # answer is incomplete. This poll reads one search answer and builds one page from it,
        # with no restart or fallback in between, so the page's own flag is the poll's.
        changes.incomplete = bool(skipped)
        changes.imap_retired = {key: local_id for key, local_id in hidden.items() if not key.startswith(prefix)}
        numeric = [int(uid) for uid in known.keys() | pending.keys() if uid.isdigit()]
        recheck = []
        if numeric:
            checked: set[str] = set()
            flags_by_uid: dict[str, list[bytes]] = {}
            for window in _flag_windows(numeric, poll):
                checked.update(map(str, window))
                flags_by_uid.update(_inbox_flags(connection, _uid_set(window)))
            # Absence means expunged only inside the range we actually requested.
            known = {uid: known[uid] for uid in checked & known.keys()}
            current_hidden = {uid: current_hidden[uid] for uid in checked & current_hidden.keys()}
            present = {uid for uid, flags in flags_by_uid.items() if b"\\deleted" not in flags}
            for uid in known.keys() & present:
                changes.read_updates[uid] = b"\\seen" in flags_by_uid[uid]
                changes.flag_updates[uid] = b"\\flagged" in flags_by_uid[uid]
            changes.moved_out = [uid for uid in known if uid.isdigit() and uid not in present]
            for uid in current_hidden.keys() - flags_by_uid.keys():
                changes.imap_retired[f"{validity}:{uid}"] = current_hidden[uid]
            for uid in known.keys() & (flags_by_uid.keys() - present):
                pending[uid] = known[uid]
            changes.imap_hidden = {uid: pending[uid] for uid in pending.keys() & (flags_by_uid.keys() - present)
                                   if pending[uid] and uid not in current_hidden}
            recheck = sorted(int(uid) for uid in pending.keys() & flags_by_uid.keys()
                             if uid in present or not pending[uid])[:limit]
        for uid in dict.fromkeys([*selected, *recheck]):
            status, data = connection.uid("fetch", str(uid), "(UID FLAGS INTERNALDATE RFC822.SIZE BODY.PEEK[])")
            if status != "OK":
                raise RuntimeError("IMAP message fetch failed")
            part = _message_part(data)
            if part is None:
                raise RuntimeError("IMAP message missing from fetch")
            if delivered_at := _internal_date(data):
                changes.imap_delivered_at[str(uid)] = delivered_at
            flags_match = re.search(rb"\bFLAGS\s*\(([^)]*)\)", part[0], re.I)
            flags = flags_match.group(1).lower().split() if flags_match else []
            parsed = parse_rfc822(part[1], max_body_chars=max_body_chars)
            parsed.update(folder="INBOX", provider_uid=str(uid), imap_uidvalidity=validity,
                          is_read=b"\\seen" in flags, is_flagged=b"\\flagged" in flags)
            if b"\\deleted" in flags:
                changes.moved_out.append(str(uid))
                local_id = pending.get(str(uid)) or known.get(str(uid))
                if local_id:
                    changes.imap_hidden[str(uid)] = local_id
                else:
                    parsed.update(folder="IMAP_DELETED", provider_uid=f"{validity}:{uid}")
                    changes.imap_new_hidden.append(parsed)
                continue
            # The full message read is later than the range FLAGS response.
            changes.imap_hidden.pop(str(uid), None)
            changes.imap_retired.pop(f"{validity}:{uid}", None)
            if str(uid) in changes.read_updates:
                changes.read_updates[str(uid)] = parsed["is_read"]
                changes.flag_updates[str(uid)] = parsed["is_flagged"]
            changes.upserts.append(parsed)
            if local_id := pending.pop(str(uid), None):
                changes.imap_undeleted[str(uid)] = local_id
        returned = {row["provider_uid"] for row in changes.upserts}
        changes.moved_out = [uid for uid in changes.moved_out if uid not in returned]
        return changes
    finally:
        _logout(connection)


def _fetch_bodies(host: str, port: int, email_address: str, password: str, wanted: list[tuple[str, str | None]], max_body_chars: int) -> Reread:
    """Read each ``(uid, generation)`` whose generation is the live INBOX UIDVALIDITY."""
    connection = transport.open_imap(host, port)
    try:
        _open_inbox(connection, email_address, password)
        _, values = connection.response("UIDVALIDITY")
        live = values[0].decode() if values and values[0] else ""
        found: Reread = {}
        for uid, generation in wanted:
            if not uid.isdigit():
                found[uid] = None  # not an IMAP UID: never readable
                continue
            if not live or generation != live:
                # The UID may name another mail in this generation: keep the stored text and ask
                # again after a sync has caught up with the mailbox.
                continue
            try:
                status, data = connection.uid("fetch", uid, "(UID BODY.PEEK[])")
            except (imaplib.IMAP4.error, OSError):
                break  # connection lost: the rest waits for the next run
            if status != "OK":
                continue  # this mail failed now; asked again next run
            part = next((entry for entry in data or [] if isinstance(entry, tuple) and entry[1]), None)
            # No data: the server no longer has this UID.
            found[uid] = parse_rfc822(part[1], max_body_chars=max_body_chars) if part is not None else None
        return found
    finally:
        _logout(connection)


async def fetch_changes(account: MailAccount, *, cursor: str, folders: list[str], limit: int, max_body_chars: int, poll: int = 0) -> SyncChanges:
    credentials = await service.load_credentials(account)
    host = credentials["imap_host"]
    await transport.check_mail_host(host)
    password = await service.imap_password(credentials)
    known = await message_access.known_uids(account.id, "INBOX") if cursor else {}
    hidden = await message_access.known_uids(account.id, "IMAP_DELETED")
    return await asyncio.to_thread(_fetch, host, int(credentials.get("imap_port", 993)), account.email_address, password,
                                   cursor, known, hidden, limit, max_body_chars, poll)


async def confirm_inbox(account: MailAccount, uids, cursor: str) -> set[str]:
    """Resolve replays without treating a UID reused in another UIDVALIDITY as the old mail."""
    credentials = await service.load_credentials(account)
    host = credentials["imap_host"]
    await transport.check_mail_host(host)
    password = await service.imap_password(credentials)

    def read():
        connection = transport.open_imap(host, int(credentials.get("imap_port", 993)))
        try:
            _open_inbox(connection, account.email_address, password)
            _, values = connection.response("UIDVALIDITY")
            if not values or values[0] != cursor.partition(":")[0].encode():
                raise RuntimeError("IMAP UIDVALIDITY changed during poll")
            flags = _inbox_flags(connection, ",".join(uids))
            return {uid for uid in uids if uid in flags and b"\\deleted" not in flags[uid]}
        finally:
            _logout(connection)
    return await asyncio.to_thread(read)


async def fetch_bodies(account: MailAccount, messages: list[MailMessage], *, max_body_chars: int) -> Reread:
    """Re-read INBOX messages by UID without marking them read (BODY.PEEK); see `Reread` for the result.

    Only rows of the live mailbox generation (UIDVALIDITY) are read; rows of another or an unknown
    generation get no entry, so their stored text stays and they are asked for again later.
    """
    wanted = [(message.provider_uid, message.imap_uidvalidity or await message_access.legacy_imap_uidvalidity(message))
              for message in messages]
    credentials = await service.load_credentials(account)
    host = credentials["imap_host"]
    await transport.check_mail_host(host)
    password = await service.imap_password(credentials)
    return await asyncio.to_thread(_fetch_bodies, host, int(credentials.get("imap_port", 993)), account.email_address, password, wanted, max_body_chars)


def _part_text(part) -> tuple[str, bool]:
    """A text part's content, and whether decoding kept all of it.

    The email package replaces every byte the part's charset cannot decode by U+FFFD, so two
    parts with different bytes read the same afterwards. Decoding kept everything only when the
    same part also decodes with errors refused and passes the exact transfer encoding and charset
    checks. A part in an unknown charset is decoded as a guess, which proves nothing either.
    """
    try:
        content = part.get_content()
    except LookupError:
        # An unknown charset must not cost the text; undecodable bytes become replacement characters.
        payload = part.get_payload(decode=True)
        return (payload.decode("utf-8", errors="replace") if isinstance(payload, bytes) else ""), False
    if not isinstance(content, str):
        return "", False
    try:
        kept = part.get_content(errors="strict") == content and _exact_text(part, content)
    except Exception:
        kept = False
    return content, kept


def _exact_text(part, text: str) -> bool:
    """Do the transfer encoding and charset preserve this decoded part for comparison?"""
    encoding = str(part.get("Content-Transfer-Encoding", "7bit")).lower()
    if encoding == "quoted-printable":
        # get_payload() can apply the charset when the wire payload contains 8-bit bytes.
        # Recover those bytes from the parser's surrogate-escaped payload before inspecting
        # soft line breaks and trailing "=", which the transfer decoder may silently discard.
        raw = part._payload.encode("ascii", "surrogateescape")
        if re.search(rb"=(?![0-9a-fA-F]{2}|\r?\n)", raw):
            return False
    elif encoding not in ("7bit", "8bit", "binary", "base64"):
        return False
    try:
        return text.encode(part.get_content_charset() or "ascii") == part.get_payload(decode=True) and not part.defects
    except (LookupError, UnicodeError):
        return False


def _attached(part) -> bool:
    """Whether the extraction files this part as an attachment: it has a file name or says so."""
    return bool(part.get_filename()) or part.get_content_disposition() == "attachment"


def _lossless(msg, *, allow_html: bool = False) -> bool:
    """Whether all MIME leaves contribute body text or are attachments.

    Current parses can also compare HTML when it is stored exactly. Older text extractions
    cannot. Extraction files named text leaves as attachments, but a name alone does not
    establish that their content belongs outside the body.

    Every other structure leaves the proof off, whether or not a loss is known for it, because
    something the mail says may be missing from the text: a part of another type that is no
    attachment (the ``text/calendar`` of an invitation, an image without a file name, a
    signature, a delivery report), an attached mail, whose headers are no part of the text,
    and a container that is itself marked as an attachment. Part decoding and the storage
    limits are checked separately.
    """
    try:
        for part in msg.walk():
            if part.defects:
                return False
            if part.is_multipart():
                if part.get_content_maintype() != "multipart" or _attached(part):
                    return False
            elif _attached(part):
                if part.get_content_maintype() == "text" and part.get_content_disposition() != "attachment":
                    return False
            elif part.get_content_type() != "text/plain" and (not allow_html or part.get_content_type() != "text/html"):
                return False
    except Exception:
        return False
    return True


def parse_rfc822(raw: bytes, *, max_body_chars: int) -> dict[str, Any]:
    msg = email.message_from_bytes(raw, policy=policy.default)
    texts: dict[str, list[str]] = {"text/plain": [], "text/html": []}
    files = []
    kept = _lossless(msg, allow_html=True)
    for part in msg.walk():
        try:
            filename = part.get_filename()
            if filename or part.get_content_disposition() == "attachment":
                payload = part.get_payload(decode=True) or b""
                files.append({"name": filename or "", "size": len(payload), "content_type": part.get_content_type()})
            elif part.get_content_type() in texts:
                text, whole_part = _part_text(part)
                texts[part.get_content_type()].append(text)
                kept = kept and whole_part
        except Exception:
            # The part that failed may have been text, which is then missing below.
            kept = False
    whole = body_text(texts["text/plain"], texts["text/html"])
    body = whole[:max_body_chars]
    html, html_status = html_body(texts["text/html"])
    kept = kept and len(whole) <= max_body_chars
    if kept and texts["text/html"]:
        # Joining HTML parts loses their boundaries. An alternative must retain its plain
        # part exactly too, since the text extractor can trim it or replace it with HTML.
        kept = html_status == "available" and len(texts["text/html"]) == 1 and texts["text/plain"] in ([], [whole])

    def header(key: str) -> str:
        try:
            return str(msg.get(key, ""))
        except Exception:
            return ""

    def mailbox_addresses(key: str) -> list[str] | None:
        try:
            values = msg.get_all(key, [])
            if not all(hasattr(value, "addresses") for value in values):
                return None
            return [address.addr_spec for value in values for address in value.addresses if address.username and address.domain]
        except Exception:
            return None

    try:
        date = parsedate_to_datetime(header("date"))
        if date and date.tzinfo is None:
            date = date.replace(tzinfo=UTC)
    except (TypeError, ValueError):
        date = None
    hdr = {key.lower(): header(key) for key, _ in msg.raw_items()}
    raw_from = next((value for key, value in msg.raw_items() if key.lower() == "from"), "")
    sender = header("from")
    sender_fields = common(raw_from, hdr)
    sender_fields["sender_address"] = sender_address(raw_from)
    to_addresses = mailbox_addresses("to")
    cc_addresses = mailbox_addresses("cc")
    reply_to_addresses = mailbox_addresses("reply-to")
    # IMAP has no thread id: the Message-ID header stands in for one. It is what the mail claims,
    # not an id of the server, so one the index cannot hold is left out and the mail is stored
    # without it. It is never cleaned: a changed value would link the mail to another thread.
    thread_id = hdr.get("message-id", "")
    return storable({**sender_fields, "thread_id": "" if unstorable(thread_id) else thread_id,
            "subject": header("subject"), "sender": sender,
            "recipients_json": json.dumps(to_addresses) if to_addresses is not None else addresses(header("to")),
            "cc_json": json.dumps(cc_addresses) if cc_addresses is not None else addresses(header("cc")),
            "reply_to_json": json.dumps(reply_to_addresses) if reply_to_addresses is not None else addresses(header("reply-to")),
            # Whole only for a structure known to keep everything (`_lossless`), and when nothing
            # was lost on the way: not to decoding, not to the limit.
            'snippet': ' '.join(body.split())[:500], 'body_text': body, 'body_complete': kept,
            'body_html': html, 'html_status': html_status, 'html_version': HTML_IDENTITY_VERSION,
            'internal_date': date, 'has_attachments': bool(files),
            'attachments_json': json.dumps(files), 'is_read': False,
            'is_flagged': False, 'labels_json': '[]'})


def earlier_texts(raw: bytes, *, max_body_chars: int) -> dict[int, str]:
    """The whole text of a mail as each extraction before ``BODY_VERSION`` stored it, by version.

    Version 0 joined the text/plain parts as they were, skipped a part in an unknown charset
    and ignored HTML. A text the limit would cut is left out, and so is the text of a mail
    whose structure is not known to keep everything (`_lossless`) and one that lost something
    to decoding or to a part that could not be read (`_part_text`): a text that is not whole
    is compared with nothing (`mail_message._same_mail`).
    """
    msg = email.message_from_bytes(raw, policy=policy.default)
    parts = []
    kept = _lossless(msg)
    for part in msg.walk():
        try:
            if part.get_filename() or part.get_content_disposition() == "attachment":
                continue
            if part.get_content_type() == "text/plain":
                content, whole_part = _part_text(part)
                parts.append(content)
                kept = kept and whole_part
        except Exception:
            kept = False
    text = "\n".join(parts)
    return {0: text} if kept and len(text) <= max_body_chars else {}


def _imap_date(date: datetime) -> str:
    return f"{date.day:02}-{_MONTHS[date.month - 1].title()}-{date.year}"


_HISTORY_UID_RANGE = 4096


def _inventory(connection) -> tuple[set[str], list[str]]:
    from api.mail.action_backends import _listing_with_roles

    return imap_history_folders(_listing_with_roles(connection))


def _history_mailbox(connection, folder: str) -> str | None:
    from api.mail.action_backends import ActionUnsupportedError, _folder, _listing_with_roles

    if folder == "INBOX":
        return folder
    listing = _listing_with_roles(connection)
    if folder in IMPORTED_FOLDERS:
        return imap_import_mailbox(listing, IMPORTED_FOLDERS[folder])
    try:
        return _folder(folder, listing)
    except ActionUnsupportedError:
        return None


def _history(connection, request: HistoryRequest, inbox_cursor: str, watermark: str,
             known_inbox: frozenset[int] = frozenset(), cancelled: Event | None = None) -> HistoryPage:
    from api.mail.action_backends import _ok, _quoted, _uidvalidity

    def check_cancelled():
        if cancelled is not None and cancelled.is_set():
            raise TimeoutError

    check_cancelled()
    named = request.folder.startswith(PROVIDER_FOLDER)
    imported = request.folder in IMPORTED_FOLDERS
    if named:
        if request.folder not in _inventory(connection)[1]:
            return HistoryPage()
        mailbox = request.folder.removeprefix(PROVIDER_FOLDER)
    else:
        mailbox = _history_mailbox(connection, request.folder)
        if mailbox is None:
            return HistoryPage()
    check_cancelled()
    counts = _ok(connection.select(_quoted(mailbox), readonly=True))
    check_cancelled()
    validity = _uidvalidity(connection)
    if request.folder == "INBOX":
        live, _, last = inbox_cursor.partition(":")
        if live != validity:
            raise RuntimeError("IMAP inbox generation changed")
        # Never consume a delivery that live sync has yet to see.
        high = int(last.partition(":")[0])
    else:
        _, values = connection.response("UIDNEXT")
        if values and values[0] and values[0].isdigit():
            high = int(values[0]) - 1
        elif counts and counts[0] == b"0":
            high = 0
        else:
            # UIDNEXT is optional. Ask for the last message number only.
            last_uid = _ok(connection.uid("fetch", "*", "(UID)"))
            match = re.search(rb"\bUID\s+(\d+)", b" ".join(line for line in last_uid if isinstance(line, bytes)), re.I)
            if not match:
                raise RuntimeError("Missing IMAP high UID")
            high = int(match[1])
    generation, _, position = request.cursor.partition(":")
    if generation == validity:
        high = int(position)
    previous, _, first = watermark.partition(":")
    floor = int(first) if previous == validity else 1
    low = max(floor, high - _HISTORY_UID_RANGE + 1)
    page = HistoryPage(watermark=f"{validity}:{high + 1}", generation="" if request.folder == "INBOX" else validity)
    if high < low:
        return page
    # SINCE compares calendar days without time zones. Check the precise INTERNALDATE
    # below. UIDNEXT bounds the other end, including arrivals since the round started.
    criteria = ["UID", f"{low}:{high}", "UNDELETED"]
    if named or imported:
        criteria.append("UNDRAFT")
    if request.since is not None:
        since = datetime.fromtimestamp(request.since, UTC) - timedelta(days=1)
        criteria.extend(["SINCE", _imap_date(since)])
    check_cancelled()
    result = _ok(connection.uid("search", None, *criteria))
    found = set()
    for line in result:
        for token in (line or b"").split():
            with one_mail(page.skipped):
                if not token.isdigit():
                    raise ValueError("Invalid IMAP search UID")
                uid = int(token)
                if low <= uid <= high:
                    found.add(uid)
    uids = sorted(found - known_inbox, reverse=True)
    selected = uids[:request.limit]
    upper = selected[-1] - 1 if len(uids) > len(selected) else low - 1
    if upper >= floor:
        page.cursor = f"{validity}:{upper}"
    for uid in selected:
        check_cancelled()
        # A mail the server refuses to return, or one that cannot be parsed, only leaves itself
        # out. A lost connection or a command the server rejects as such (BAD) ends the page.
        with one_mail(page.skipped):
            data = _history_mail(connection, uid)
            part = _message_part(data)
            if part is None:
                continue  # expunged after SEARCH
            if not re.search(rb"\bUID\s+" + str(uid).encode() + rb"\b", part[0], re.I):
                raise ValueError("Unexpected IMAP history UID")
            delivered = _internal_date(data)
            flags_match = re.search(rb"\bFLAGS\s*\(([^)]*)\)", part[0], re.I)
            flags = flags_match[1].lower().split() if flags_match else []
            if delivered is None:
                raise ValueError("Missing IMAP history delivery time")
            if b"\\deleted" in flags or ((named or imported) and b"\\draft" in flags) or (request.since is not None and delivered.timestamp() < request.since):
                continue
            row = parse_rfc822(part[1], max_body_chars=request.max_body_chars)
            row.update(folder=request.folder, provider_uid=str(uid) if request.folder == "INBOX" else f"{validity}:{uid}",
                       imap_uidvalidity=validity, internal_date=row["internal_date"] or delivered,
                       is_read=b"\\seen" in flags, is_flagged=b"\\flagged" in flags)
            if request.folder != "INBOX":
                # A mail outside the inbox is compared with stored rows: an archive copy with the row
                # that lost its ID, and both with rows of an earlier generation of the mailbox.
                row[message_access.EARLIER_TEXTS] = earlier_texts(part[1], max_body_chars=request.max_body_chars)
            page.rows.append(row)
    return page


def _history_mail(connection, uid: int) -> list:
    """The answer to the FETCH of one mail of a history page.

    A ``NO`` to this command is that mail's failure, and the page goes on without it
    (`one_mail`), unless it speaks of the server, the account or the mailbox: it carries a
    response code (``[UNAVAILABLE]``, ``[SERVERBUG]``, ...) or the wording of a limit, or the
    server refuses the flags of the same mail as well. Such a ``NO`` ends the page like a lost
    connection, and the page is read again later.
    """
    status, data = connection.uid("fetch", str(uid), "(UID FLAGS INTERNALDATE BODY.PEEK[])")
    if status == "OK":
        return data
    said = b" ".join(line for line in data or [] if isinstance(line, bytes)).decode("ascii", "replace").upper()
    if "[" in said or any(word in said for word in _LIMIT_WORDS):
        raise imaplib.IMAP4.error("IMAP history fetch refused by the server")
    # A server that answers nothing for this mailbox any more refuses this read too.
    if connection.uid("fetch", str(uid), "(UID FLAGS)")[0] != "OK":
        raise imaplib.IMAP4.error("IMAP history fetch refused by the server")
    raise FetchRefused


class FetchRefused(Exception):
    """The server answered the FETCH of one mail with a plain ``NO``."""


async def fetch_history(account: MailAccount, request: HistoryRequest, inbox_cursor: str, watermark: str) -> HistoryPage:
    credentials = await service.load_credentials(account)
    host = credentials["imap_host"]
    await transport.check_mail_host(host)
    password = await service.imap_password(credentials)

    # The live poll already indexed the latest inbox page. Skip those bodies, including
    # non-contiguous UIDs, without assuming that every older UID is present.
    known_inbox = frozenset()
    if request.folder == "INBOX":
        high = int((request.cursor or inbox_cursor).split(":")[1])
        candidates = [str(uid) for uid in range(high, max(0, high - _HISTORY_UID_RANGE), -1)]
        known = await message_access.known_uids(account.id, "INBOX", candidates=candidates)
        known_inbox = frozenset(map(int, known))

    # Cancelling to_thread alone leaves the thread issuing FETCH commands.
    cancelled = Event()

    def read():
        connection = transport.open_imap(host, int(credentials.get("imap_port", 993)))
        try:
            if cancelled.is_set():
                raise TimeoutError
            connection.login(account.email_address, password)
            return _history(connection, request, inbox_cursor, watermark, known_inbox, cancelled)
        finally:
            _logout(connection)

    try:
        return await asyncio.to_thread(read)
    finally:
        cancelled.set()


def _item_uid(item: bytes) -> str:
    """The UID one item of a FETCH answer names. Raises for an item that names none."""
    match = re.search(rb"\bUID\s+(\d+)", item, re.I)
    if match is None:
        raise ValueError("IMAP FETCH item without a UID")
    return match[1].decode()


def _gone(connection, folder: str, uids: list[str]) -> set[str]:
    """Which of these loaded UIDs the mailbox no longer holds, from one FLAGS range read.

    Only presence counts. A mail flagged ``\\Deleted`` still exists and can be restored, so
    only an expunged UID is gone, and the flags themselves are not read: an item that names
    its UID stands for a mail that exists, also when the server left its FLAGS out. An item
    that names no UID cannot be placed (`one_mail`), and a UID missing from the answer may be
    the mail it stands for. Such an answer proves no mail gone: every row of the batch stays,
    a log line counts those items, and the next check asks again. A refused range read fails
    the check.
    """
    from api.mail.action_backends import _ok, _quoted, _uidvalidity

    if folder.startswith(PROVIDER_FOLDER):
        names, keys = _inventory(connection)
        mailbox = folder.removeprefix(PROVIDER_FOLDER)
        if mailbox not in names:
            return set(uids)
        if folder not in keys:
            return set()
    else:
        mailbox = _history_mailbox(connection, folder)
        if mailbox is None:
            return set()  # Without a recognized mailbox nothing is proven.
    _ok(connection.select(_quoted(mailbox), readonly=True))
    prefix = _uidvalidity(connection) + ":"
    # The UID of another generation names no mail here, so nothing is proven for its row. The
    # scan replaces such a row when it stores the mail again.
    wanted = sorted(int(uid.removeprefix(prefix)) for uid in uids
                    if uid.startswith(prefix) and uid.removeprefix(prefix).isdigit())
    if not wanted:
        return set()
    status, data = connection.uid("fetch", f"{wanted[0]}:{wanted[-1]}", "(FLAGS)")
    if status != "OK":
        raise RuntimeError("IMAP flags fetch failed")
    present: set[str] = set()
    unplaced: list[str] = []
    for entry in data or []:
        item = entry[0] if isinstance(entry, tuple) else entry
        if isinstance(item, bytes):
            with one_mail(unplaced):
                present.add(_item_uid(item))
    if unplaced:
        logger.warning("IMAP history: FLAGS answer with items that name no UID proves no mail gone (%d)", len(unplaced))
        return set()
    return {f"{prefix}{uid}" for uid in wanted if str(uid) not in present}


async def _read_mailbox[T](account: MailAccount, operation: Callable[[imaplib.IMAP4], T]) -> T:
    credentials = await service.load_credentials(account)
    host = credentials["imap_host"]
    await transport.check_mail_host(host)
    password = await service.imap_password(credentials)

    def read():
        connection = transport.open_imap(host, int(credentials.get("imap_port", 993)))
        try:
            connection.login(account.email_address, password)
            return operation(connection)
        finally:
            _logout(connection)

    return await asyncio.to_thread(read)


async def history_folders(account: MailAccount) -> FolderPage:
    _, keys = await _read_mailbox(account, _inventory)
    return FolderPage(keys=keys)


async def gone_from(account: MailAccount, folder: str, uids: list[str]) -> set[str]:
    """Which of these indexed UIDs the mailbox no longer holds."""
    return await _read_mailbox(account, lambda connection: _gone(connection, folder, uids))
