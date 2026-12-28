"""Shared helpers for provider message parsers."""

import hashlib
import imaplib
import json
import re
from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal
from email.utils import getaddresses
from collections.abc import Awaitable, Callable
from html.parser import HTMLParser
from typing import Any

import httpx

from api.mail import connector_throttle
from api.mail.headers import sender_address


@dataclass
class SyncChanges:
    upserts: list[dict[str, Any]] = field(default_factory=list)
    read_updates: dict[str, bool] = field(default_factory=dict)
    flag_updates: dict[str, bool] = field(default_factory=dict)
    moved_out: list[str] = field(default_factory=list)
    # The part of moved_out the provider reports as gone for good.
    deleted: set[str] = field(default_factory=set)
    cursor: str = ""
    full_rebuild: bool = False
    initial_pending: bool = False
    initial_history_uids: set[str] = field(default_factory=set)
    initial_deferred_threads: set[str] = field(default_factory=set)
    deferred_threads: list[str] = field(default_factory=list)
    unconfirmed_uids: set[str] = field(default_factory=set)
    restored_members: dict[str, dict[str, list[str]]] = field(default_factory=dict)
    confirmed_inbox: set[str] = field(default_factory=set)
    trashed: set[str] = field(default_factory=set)
    # Mails the provider lists but whose read gave no answer that can be used. Nothing is known
    # about them: they are neither stored nor moved, and a rebuild keeps their stored rows.
    unanswered: set[str] = field(default_factory=set)
    # The one flag for "this answer is incomplete". A provider sets it where it parses its answer:
    # an entry was left out because an ID in it cannot be used, a read gave no answer that can be
    # used, or a rebuild stopped before the end of its listing. The page still says what it saw,
    # but an entry it left out may have named any stored mail. Every step that removes, moves or
    # archives a stored mail asks `removals`, which gives none for such a page, and a rebuild
    # deletes no stored row.
    incomplete: bool = False
    imap_undeleted: dict[str, str] = field(default_factory=dict)
    # A reversible IMAP flag keeps its physical INBOX identity outside the visible lists.
    imap_hidden: dict[str, str] = field(default_factory=dict)
    imap_new_hidden: list[dict[str, Any]] = field(default_factory=list)
    imap_retired: dict[str, str] = field(default_factory=dict)
    # IMAP only, by UID: when the server took the mail in (INTERNALDATE). A row's ``internal_date``
    # is the sender's ``Date`` header there, which says nothing about delivery.
    imap_delivered_at: dict[str, datetime] = field(default_factory=dict)

    def drop_unusable(self) -> int:
        """Leave out every entry whose provider message ID no request or query can carry (`usable_id`).

        Each provider leaves such an entry out where its answer enters the app; this is the same
        rule for a whole page, applied before a query binds its IDs. Such an ID names no mail the
        index or the provider could be asked about, so its entry only skips itself: it is neither
        stored nor treated as moved, trashed or deleted, so no stored row changes folder because
        of it. The cursor stays as it is. A row with a usable message ID keeps its place whatever
        its thread ID is: the database refuses that row by itself (``upsert_message``), and a
        rebuild still knows its mail is in the inbox. Returns how many entries were left out."""
        usable = usable_id
        left_out = 0
        kept = [row for row in self.upserts if usable(row.get("provider_uid"))]
        left_out += len(self.upserts) - len(kept)
        self.upserts = kept
        for name in ("read_updates", "flag_updates", "restored_members", "imap_undeleted", "imap_hidden",
                     "imap_retired", "imap_delivered_at"):
            mapping = getattr(self, name)
            bad = [key for key in mapping if not usable(key)]
            left_out += len(bad)
            for key in bad:
                del mapping[key]
        for members in self.restored_members.values():
            bad = [uid for uid in members if not usable(uid)]
            left_out += len(bad)
            for uid in bad:
                del members[uid]
        for name in ("deleted", "initial_history_uids", "initial_deferred_threads", "unconfirmed_uids",
                     "confirmed_inbox", "trashed", "unanswered"):
            values = getattr(self, name)
            bad = {value for value in values if not usable(value)}
            left_out += len(bad)
            values.difference_update(bad)
        for name in ("moved_out", "deferred_threads"):
            values = getattr(self, name)
            kept_values = [value for value in values if usable(value)]
            left_out += len(values) - len(kept_values)
            setattr(self, name, kept_values)
        kept_hidden = [row for row in self.imap_new_hidden if usable(row.get("provider_uid"))]
        left_out += len(self.imap_new_hidden) - len(kept_hidden)
        self.imap_new_hidden = kept_hidden
        return left_out

    def removals(self) -> tuple[set[str], set[str], set[str]]:
        """The mails this page takes out of the inbox, those of them the provider deleted for good,
        and those it put into the trash. Every step that removes, moves or archives a stored mail
        takes them from here, and an incomplete page gives none: no stored row leaves its folder
        because of an answer that left something out."""
        if self.incomplete:
            return set(), set(), set()
        return set(self.moved_out) - self.confirmed_inbox, set(self.deleted), set(self.trashed)

    def no_answer(self, uids) -> None:
        """A read of these mails gave no answer that can be used (it names another mail, or an ID
        the index cannot hold). Nothing is known about them: whatever the page recorded for them is
        taken back, a rebuild keeps their rows, and the page is incomplete."""
        uids = set(uids)
        if not uids:
            return
        self.incomplete = True
        self.unanswered |= uids
        self.upserts = [row for row in self.upserts if row["provider_uid"] not in uids]
        self.moved_out = [uid for uid in self.moved_out if uid not in uids]
        self.confirmed_inbox -= uids
        self.trashed -= uids
        for uid in uids:
            self.read_updates.pop(uid, None)
            self.flag_updates.pop(uid, None)

    def moved_from_inbox(self, uid: str, labels) -> None:
        self.moved_out.append(uid)
        if isinstance(labels, list) and "TRASH" in labels:
            self.trashed.add(uid)

    def observe_current_labels(self, uid: str, labels: list[str] | None, row: dict | None) -> None:
        """A point read supersedes the folder and flags from a search or history page."""
        self.trashed.discard(uid)
        if labels is not None and inbox_labels(labels):
            self.confirmed_inbox.add(uid)
            self.read_updates[uid] = "UNREAD" not in labels
            self.flag_updates[uid] = "STARRED" in labels
            if row is not None:
                row.update(labels_json=json.dumps(labels), is_read=self.read_updates[uid], is_flagged=self.flag_updates[uid])
        else:
            self.moved_from_inbox(uid, labels)
            self.read_updates.pop(uid, None)
            self.flag_updates.pop(uid, None)


def inbox_labels(labels) -> bool:
    return "INBOX" in labels and "TRASH" not in labels


@dataclass
class SyncResult:
    status: Literal["ok", "error"]
    synced: int
    cursor: str
    error_code: str
    new_message_ids: list[str] = field(default_factory=list)
    refresh_insights: bool = False


def addresses(value: str) -> str:
    return json.dumps([address for _, address in getaddresses([value]) if address])


# What no Postgres text value takes: U+0000, and a surrogate, which is half a character and has no
# UTF-8 form. The JSON columns never hold either: ``json.dumps`` writes both as escapes.
_UNSTORABLE = re.compile("[\x00\ud800-\udfff]")
# Subject and From are part of every search vector, and a vector has a size limit.
MAX_HEADER_CHARS = 2_000
# An address has at most 64 characters before the "@" and 255 after it (RFC 5321). The column has a
# B-tree index, whose entries are bounded, so anything longer is no address and is stored as none.
MAX_ADDRESS_CHARS = 320
# The provider's own ids. They are compared with the provider's answers and sent back to it (a
# Studio connector reads a mail again by its thread, a reply names its thread), so they are never
# cleaned: a changed id would name another mail or none.
_IDENTITY = frozenset({"folder", "provider_uid", "imap_uidvalidity", "thread_id"})
# The ids a mail states in its own headers: its Message-ID and the Message-IDs it refers to. A
# stored mail is recognised by them (a copy in another folder, a moved mail) and a reply names
# them, always by comparing whole values. Without the characters the database refuses, two
# different values could become the same one, so a value the index cannot hold is stored as none.
_STATED_IDS = ("rfc_message_id", "references")


def unstorable(value: object) -> bool:
    """Whether the value is no text, or holds a character no Postgres text value takes."""
    return not isinstance(value, str) or bool(_UNSTORABLE.search(value))


def usable_id(value: object) -> bool:
    """Whether a provider's message or thread ID can be put into a request and bound in a query:
    text that is not empty and holds no character Postgres refuses. Every provider answer is
    checked with this where it enters the app, before the ID is used anywhere."""
    return isinstance(value, str) and bool(value) and not _UNSTORABLE.search(value)


def usable_thread_id(value: object) -> bool:
    """Whether a provider answer names its mail's thread in a way the index can hold: text without
    a character Postgres refuses, or no thread at all. Any other value (a number, a list, text
    with U+0000) makes the answer unusable, whether it is falsey or not."""
    return value is None or not unstorable(value)


def storable(row: dict[str, Any]) -> dict[str, Any]:
    """The parsed mail as the index can hold it. Every provider parser returns its row through this:
    mail is untrusted input, and the database refuses a row it cannot hold.

    The provider's ids stay as they came; the sync does nothing about one the database cannot
    take. The ids the mail states itself are stored as they came or not at all (``_STATED_IDS``).
    A row the database refuses all the same is left out by the write
    (``mail_message.upsert_message``).

    A body that loses characters here is no longer proven whole: two mails whose bodies differ
    only in those characters are stored with the same text. Such a row loses ``body_complete``,
    the proof by which two rows are taken for one mail (``mail_message._same_mail``)."""
    if row.get("body_complete") and (unstorable(row.get("body_text"))
                                     or (row.get("html_status") == "available" and unstorable(row.get("body_html")))):
        row["body_complete"] = False
    for key in _STATED_IDS:
        if key in row and unstorable(row[key]):
            row[key] = ""
    for key, value in row.items():
        if isinstance(value, str) and key not in _IDENTITY:
            row[key] = _UNSTORABLE.sub("", value)
    for key in ("subject", "sender"):
        if key in row:
            row[key] = row[key][:MAX_HEADER_CHARS]
    if len(row.get("sender_address", "")) > MAX_ADDRESS_CHARS:
        row["sender_address"] = ""
    return row


def common(sender: str, headers: dict[str, str]) -> dict[str, Any]:
    return {
        # Read from the header as it is stored: the header parser gives up on half a surrogate pair.
        'sender_address': sender_address(_UNSTORABLE.sub("", sender)),
        'rfc_message_id': headers.get('message-id', ''),
        'references': headers.get('references', ''),
        'list_unsubscribe': headers.get('list-unsubscribe', ''),
        'list_unsubscribe_post': headers.get('list-unsubscribe-post', ''),
    }


# Bump whenever body extraction changes: sync re-reads indexed bodies stored with an older version.
# An archive row without a provider ID is never re-read and keeps its old text. The history scan
# recognizes its mail only by comparing texts of one extraction, so a history row of IMAP or Graph
# also carries its text as each earlier version stored it (`mail_message.EARLIER_TEXTS`, by
# version; `earlier_texts` in sync_imap and sync_graph; whole texts only, never one the limit
# cuts). Keep the extraction a bump replaces available there; without it such a mail gets a
# second archive row.
BODY_VERSION = 1
# Minimum revision for the independent HTML display refresh. Full IMAP and Graph parses
# record HTML_IDENTITY_VERSION so history can distinguish evidence from a display refresh.
HTML_VERSION = 1
HTML_MAX_CHARS = 200_000


def html_body(parts: list[str]) -> tuple[str | None, str]:
    present = [part for part in parts if part.strip()]
    if not present:
        return None, "absent"
    if sum(map(len, present)) + len(present) - 1 > HTML_MAX_CHARS:
        return None, "too_large"
    content = "\n".join(present)
    return content, "available"

# Elements whose content is never readable text (style sheets, scripts, the document title). Mail
# clients run no scripts, so <noscript> content is text.
_SKIPPED = frozenset({"style", "script", "title", "template", "head"})
# What may stand in <head>; any other element ends a <head> that broken markup left open.
_HEAD_CONTENT = frozenset({"title", "style", "script", "meta", "link", "base", "template", "noscript"})
_PARAGRAPH = frozenset({"p", "h1", "h2", "h3", "h4", "h5", "h6", "table", "ul", "ol", "blockquote", "hr", "pre", "dl"})
_LINE = frozenset({"div", "tr", "li", "section", "article", "header", "footer", "center", "address", "dt", "dd", "body"})
# Zero-width and filler characters that mail templates use to pad the preview line.
_INVISIBLE = re.compile(r"[\u00ad\u034f\u200b-\u200d\u2060\ufeff]")
# Marks lines from <pre>, whose spacing is text and survives the final clean-up (private use area).
_PRE = "\ue000"
# Mail is untrusted input, and every end tag searches the stack of open skipped elements: deeper
# nesting is no real mail, only work. Openings beyond it are only counted (`overflow`), so their end
# tags close them and not the tracked ones around them. The rest of the parse is linear.
_MAX_SKIP_DEPTH = 32
_QUOTE_MARKERS = frozenset({
    "gmail_quote", "gmail_quote_container", "yahoo_quoted", "moz-cite-prefix", "moz-forward-container", "protonmail_quote",
})


class _TextExtractor(HTMLParser):
    """Collects text; block elements owe line breaks that are written only before the next text."""

    def __init__(self, *, omit_quotes: bool = False) -> None:
        super().__init__(convert_charrefs=True)
        self.out: list[str] = []
        self.skip: list[str] = []
        self.overflow: Counter[str] = Counter()  # skipped elements opened beyond _MAX_SKIP_DEPTH, inside all tracked ones
        self.pre = 0
        self.breaks = 0  # 1 = new line, 2 = new paragraph
        self.bullet = False
        self.started = False  # body content has begun: a stray <head> after it is ignored
        self.omit_quotes = omit_quotes
        self.quote_tag = ""
        self.quote_depth = 0
        self.quote_tail = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if self.omit_quotes:
            if self.quote_tail:
                return
            if self.quote_depth:
                self.quote_depth += tag == self.quote_tag
                return
            markers = {word.lower() for key, value in attrs if key in ("class", "id") for word in (value or "").split()}
            if "divrplyfwdmsg" in markers:
                self.out.append("\n>\n")
                self.quote_tail = True  # Outlook's reply header can end before the quoted body.
                return
            if tag == "blockquote" or not _QUOTE_MARKERS.isdisjoint(markers):
                self.quote_tag = tag
                self.quote_depth = 1
                # Preserve the boundary so evidence cannot span across a removed quotation.
                self.out.append("\n>\n")
                return
        if tag == "body":
            # A <head> left open by broken markup must not hide the whole mail.
            self.skip.clear()
            self.overflow.clear()
            self.started = True
        elif self.skip and self.skip[-1] == "head" and not self.overflow and tag not in _HEAD_CONTENT:
            self.skip.pop()  # body content without <body>: the browser ends <head> here too
        if tag == "head" and self.started:
            return
        if tag in _SKIPPED:
            if len(self.skip) < _MAX_SKIP_DEPTH:
                self.skip.append(tag)
            else:
                self.overflow[tag] += 1
        elif tag == "br":
            self.breaks = min(self.breaks + 1, 2)  # <br><br> is a blank line
        elif tag in _PARAGRAPH:
            self.breaks = 2
        elif tag in _LINE:
            self.breaks = max(self.breaks, 1)
        elif tag in ("td", "th"):
            self.out.append(" ")
        if tag == "li":
            self.bullet = True
        if tag == "pre":
            self.pre += 1

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        # A self-closed <style/> or <pre/> holds nothing; opening it would hide or reflow the rest.
        if tag not in _SKIPPED and tag != "pre":
            depth = self.quote_depth
            self.handle_starttag(tag, attrs)
            self.quote_depth = depth

    def handle_endtag(self, tag: str) -> None:
        if self.quote_tail:
            return
        if self.quote_depth:
            self.quote_depth -= tag == self.quote_tag
            return
        if tag in _SKIPPED:
            if self.overflow[tag]:
                self.overflow[tag] -= 1  # the innermost such element is an untracked one
            elif tag in self.skip:
                # Closes it and everything opened inside it, untracked ones included.
                del self.skip[len(self.skip) - 1 - self.skip[::-1].index(tag):]
                self.overflow.clear()
        elif tag in _PARAGRAPH:
            self.breaks = 2
        elif tag in _LINE:
            self.breaks = max(self.breaks, 1)
        if tag == "pre" and self.pre:
            self.pre -= 1
        if tag in ("li", "ul", "ol"):
            self.bullet = False  # an item without text (an image) leaves no bullet behind

    def handle_data(self, data: str) -> None:
        if self.skip or self.quote_depth or self.quote_tail:
            return
        # Outside <pre>, source line breaks and indentation are layout, not text.
        text = _PRE + data.replace("\r\n", "\n").replace("\n", "\n" + _PRE) if self.pre else re.sub(r"[ \t\r\n\f]+", " ", data)
        self.started = True
        if not _INVISIBLE.sub("", text).replace("\xa0", " ").replace(_PRE, "").strip():
            if not self.breaks:
                self.out.append(text)
            return
        if self.breaks:
            self.out.append("\n" * self.breaks)
            self.breaks = 0
        if self.bullet:
            self.out.append("• ")
            self.bullet = False
        self.out.append(text)


def html_to_text(html: str, *, omit_quotes: bool = False, _retries: int = 2) -> str:
    """Readable plain text from mail HTML. With omit_quotes, a '>' line marks each removed quote."""
    parser = _TextExtractor(omit_quotes=omit_quotes)
    parser.feed(html)
    parser.close()
    text = _INVISIBLE.sub("", "".join(parser.out)).replace("\xa0", " ")
    lines = [line.replace(_PRE, "").rstrip() if _PRE in line else re.sub(r"[ \t]+", " ", line).strip()
             for line in text.replace("\r\n", "\n").split("\n")]
    # Only a leading <pre> line may start with spaces: its indentation is text.
    result = re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip("\n").rstrip()
    if not result and _retries and parser.skip and parser.skip[0] in ("title", "head"):
        # An unclosed <title> swallows everything after it (browsers do the same); a mail without
        # any text is worse than one whose title shows up as its first line.
        return html_to_text(re.sub(rf"<{parser.skip[0]}\b[^>]*>", "", html, count=1, flags=re.IGNORECASE),
                            omit_quotes=omit_quotes, _retries=_retries - 1)
    return result


# Re-read bodies (sync.refresh_bodies), keyed by provider id: the parsed mail; None when the provider
# no longer has it or can never deliver it (the stored text stays and it is not asked for again); no
# entry when this run could not read it (the next run asks again).
Reread = dict[str, dict[str, Any] | None]


async def reread_http(uids: list[str], get: Callable[[str], Awaitable[httpx.Response]], parse: Callable[[Any], dict[str, Any]], *, prepare: Callable[[dict], Awaitable[None]] | None = None) -> Reread:
    """Ask a REST provider for each mail; one failing mail never costs the others their result."""
    found: Reread = {}
    for uid in uids:
        try:
            response = await get(uid)
        except httpx.TransportError:
            break  # provider unreachable: the rest waits for the next run
        status = response.status_code
        if status in (401, 403, 429):
            break  # token rejected or rate limited (Gmail limits with 403): stop asking
        if 400 <= status < 500 and status != 408:
            found[uid] = None  # gone (404, 410) or an id the provider rejects for good
            continue
        if not response.is_success:
            continue  # server error or timeout for this mail: asked again next run
        try:
            payload = response.json()
            if prepare is not None:
                await prepare(payload)
            found[uid] = parse(payload)
        except (ValueError, httpx.HTTPError):
            continue
    return found


# A plain-text part this short next to a much longer HTML part is a stub ("View this email in your browser").
_STUB_CHARS = 200


def body_text(plain: list[str], html: list[str]) -> str:
    """The text of a mail: its plain-text parts, or its HTML parts as text when the plain ones are empty or a stub."""
    text = "\n".join(part for part in plain if part.strip()).strip()
    if len(text) >= _STUB_CHARS or not any(part.strip() for part in html):
        return text
    converted = html_to_text("\n".join(html))
    return converted if len(converted) > 4 * len(text) else text


def attachment_key(provider_id: Any) -> str | None:
    """Bind the card to an opaque provider ID without exposing that ID to the browser."""
    if not isinstance(provider_id, str) or not provider_id:
        return None
    return "original-id-" + hashlib.sha256(provider_id.encode()).hexdigest()


def gmail_legacy_attachment_key(part: dict[str, Any]) -> str | None:
    """The key older cards carry: Gmail's ``attachmentId``, which Gmail does not promise to keep stable."""
    attachment_id = (part.get("body") or {}).get("attachmentId")
    if isinstance(attachment_id, str) and attachment_id:
        return attachment_key("attachment:" + attachment_id)
    return None


def gmail_attachment_key(part: dict[str, Any]) -> str | None:
    """Key a Gmail file by its MIME ``partId``, which is fixed by the message structure.

    Only a part without a ``partId`` falls back to the ``attachmentId``.
    """
    part_id = part.get("partId")
    if isinstance(part_id, str) and part_id:
        return attachment_key("part:" + part_id)
    return gmail_legacy_attachment_key(part)


def attachments(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{'id': attachment_key(item.get('id')), 'name': item.get('name') or item.get('filename') or '',
             'size': item.get('size', 0),
             'content_type': item.get('contentType') or item.get('content_type') or ''} for item in items]


class HistoryCursorExpired(Exception):
    """Only a rejected listing continuation can restart a folder scan."""


# Client errors (4xx) in answer to the request for one mail that speak of the account or the
# provider all the same: the sign-in (Gmail also refuses a quota with 403), a timeout and a rate
# limit.
_ACCOUNT_STATUSES = frozenset({401, 403, 408, 429})
# Failures that never belong to one mail or thread, whatever was being read:
# - a request that got no answer (timeout, lost connection, any other transport failure);
# - an IMAP command the server rejects as such (BAD) and a connection it closed;
# - a Studio connector that is rate limited (the pause after a 429 or 503).
_ACCOUNT_ERRORS = (httpx.HTTPError, OSError, imaplib.IMAP4.error, connector_throttle.RateLimited)


def concerns_account(error: Exception, *, connector: bool = False) -> bool:
    """Whether a failure while one mail or thread was read says something about the whole account.

    This is the one place that decides it, for every provider and for every step of the history
    import: a page, a sweep and the check of loaded mail. Only these stop a step: a refused
    sign-in, a rate limit, a server error and a transport failure (`_ACCOUNT_STATUSES`, every
    status outside 4xx, `_ACCOUNT_ERRORS`). The step is retried, since the next item would fail
    the same way. Any other failure belongs to the item that was being read: a client error the
    provider answers for it alone, an answer of another shape than the one owed, or an ID or
    content the code cannot handle.
    """
    if isinstance(error, httpx.HTTPStatusError):
        status = error.response.status_code
        return not 400 <= status < 500 or status in _ACCOUNT_STATUSES
    # Studio can report a missing permission as non-JSON text with HTTP 200.
    if connector and isinstance(error, json.JSONDecodeError):
        return True
    return isinstance(error, _ACCOUNT_ERRORS)


@contextmanager
def one_mail(skipped: list[str], *, connector: bool = False):
    """Everything the history import does for one item of a page, a sweep or a check runs in here.

    An item is one mail, one thread of a Studio connector with all its mails, or one entry of an
    answer that lists several. An item whose read, ID or parsing fails for a reason of its own
    is left out: the block ends, ``skipped`` gains a reason code that holds nothing of the mail,
    and the caller goes on with the next item. On a page or a sweep the item is not loaded; in a
    check nothing is known about it and its rows stay. The step itself goes through, so what it
    did for the other items and its position are stored. A failure that concerns the whole
    account (`concerns_account`) is raised and fails the step, which is then retried.
    """
    try:
        yield
    except Exception as error:
        if concerns_account(error, connector=connector):
            raise
        status = f" {error.response.status_code}" if isinstance(error, httpx.HTTPStatusError) else ""
        skipped.append(type(error).__name__ + status)


@dataclass(frozen=True)
class HistoryRequest:
    """One bounded page of a fixed [since, until) window, in Unix seconds."""

    folder: str
    since: int | None
    until: int
    limit: int
    max_body_chars: int
    cursor: str = ""
    # Graph only: the window was listed before. The listing asks for IDs and dates, and the
    # page holds only the mail the index does not hold yet (`backfill.SWEEP_INTERVAL`).
    sweep: bool = False

    @contextmanager
    def listing(self):
        try:
            yield
        except httpx.HTTPStatusError as error:
            if self.cursor and error.response.status_code in (400, 410):
                raise HistoryCursorExpired from None
            raise

    def contains(self, date: datetime | None) -> bool:
        return bool(date and date.tzinfo and date.timestamp() < self.until
                    and (self.since is None or self.since <= date.timestamp()))

    def gmail_query(self) -> str:
        scope = {"INBOX": "in:inbox", "SENT": "in:sent", "ARCHIVE": "-in:inbox -in:sent"}[self.folder]
        after = f" after:{self.since - 1}" if self.since is not None else ""
        return f"{scope} -in:drafts -in:chats -in:spam -in:trash{after} before:{self.until}"

    def matches_labels(self, labels: list[str]) -> bool:
        if {"TRASH", "SPAM", "DRAFT", "CHAT"}.intersection(labels):
            return False
        return self.folder == ("INBOX" if "INBOX" in labels else "SENT" if "SENT" in labels else "ARCHIVE")


@dataclass
class HistoryPage:
    # Columns of the mail. An IMAP row outside the inbox and a Graph archive row also have
    # `mail_message.EARLIER_TEXTS`, which is no column.
    rows: list[dict[str, Any]] = field(default_factory=list)
    cursor: str = ""
    watermark: str = ""
    # IMAP archive and sent only: the UIDVALIDITY the page was read in. Rows the index holds
    # from another generation of that mailbox no longer name a mail
    # (`mail_message.retire_imap_generation`).
    generation: str = ""
    # One reason code for each mail or thread the page left out because it could not be read (`one_mail`).
    skipped: list[str] = field(default_factory=list)
