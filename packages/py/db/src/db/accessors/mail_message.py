"""Accessor for ``mail_message`` rows: upsert during sync, search for the chat agent."""

import json
import re
from collections.abc import Callable, Collection, Mapping, Sequence
from contextlib import asynccontextmanager, nullcontext
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from itertools import accumulate, batched

from sqlalchemy import (
    DateTime, Integer, SmallInteger, String, and_, any_, bindparam, case, cast, column, delete, exists, false, func, literal,
    literal_column, not_, or_, select, table, text, tuple_, update,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, REGCONFIG, TSQUERY, aggregate_order_by, distinct_on, insert
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import aliased, load_only, undefer
from sqlmodel.ext.asyncio.session import AsyncSession

from db.accessors import mail_account, mail_classification, mail_reference_snapshot, mail_rule_run, mail_sync_state, mail_unsubscribe_verdict, notification
from db.models.mail_insight import MailInsight
from db.models.mail_action import MailAction
from db.models.mail_account import MailAccount
from db.models.mail_classification import MailClassification
from db.models.mail_filing import MailFiling
from db.models.mail_label_assignment import MailLabelAssignment

from db.engine import get_session_maker
from db.models._common import new_id
from db.models.mail_message import (
    HTML_IDENTITY_VERSION, IMAP_RETIRED, IMPORTED_FOLDERS, LIST_DATE_EPOCH, LIST_DATE_SQL, LIST_FOLDER_SQL, PROVIDER_FOLDER,
    READ_ONLY_FOLDERS, SEARCH_JSON_CHARS, SEARCH_PUNCTUATION, MailMessage,
)
from db.models.mail_sync_state import MailSyncState
from db.models.notification_settings import NotificationSettings
from db.models.prompt_template import OWNER_SCOPE


IMAP_FOLDER_ALIASES = ("ARCHIVE", "TRASH", "SENT", "SPAM")


@asynccontextmanager
async def _writer(session):
    if session is None:
        async with get_session_maker().begin() as owned:
            yield owned
    else:
        yield session


def _connector_labels(stored: str, *, folder: str | None = None, is_read: bool | None = None, is_flagged: bool | None = None) -> str:
    try:
        labels = json.loads(stored)
    except (TypeError, ValueError):
        labels = []
    labels = [label for label in labels if isinstance(label, str)] if isinstance(labels, list) else []
    for label, present in (("INBOX", folder == "INBOX" if folder is not None else None),
                           ("TRASH", folder == "TRASH" if folder is not None else None),
                           ("UNREAD", not is_read if is_read is not None else None), ("STARRED", is_flagged)):
        if present and label not in labels:
            labels.append(label)
        elif present is False:
            labels = [value for value in labels if value != label]
    return json.dumps(labels)


_HTML_UNSET = object()


class UnstorableMessage(Exception):
    """The database refused the values of one mail; the caller's transaction goes on without it.

    ``reason`` is the SQLSTATE. It never holds a value, and neither does the exception: the cause
    is dropped, because a driver error quotes the value it refused.
    """

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _refused_values(error: DBAPIError) -> str | None:
    """Why the database could not take one row's values, or None for every other failure.

    Class 22 is a data exception (a character outside the encoding, a value too long for its
    column) and 54000 a program limit (an index entry or a search vector above its maximum size).
    A value the driver cannot encode (half a surrogate pair) never reaches the server: asyncpg
    raises its own data exception for it, which carries the class's general state, 22000. Locks,
    conflicts, constraint violations and connection errors say nothing about the mail and are
    raised unchanged.
    """
    state = str(getattr(error.orig, "sqlstate", "") or "")
    return state if state.startswith("22") or state == "54000" else None


async def upsert_message(
    *,
    account_id: str,
    folder: str,
    provider_uid: str,
    imap_uidvalidity: str | None = None,
    thread_id: str = "",
    subject: str = "",
    sender: str = "",
    recipients_json: str = "[]",
    snippet: str = "",
    body_text: str = "",
    body_html: str | None = None,
    html_version: int | None | object = _HTML_UNSET,
    html_status: str = "pending",
    internal_date: datetime | None = None,
    has_attachments: bool = False,
    is_read: bool | None = False,
    labels_json: str | None = "[]",
    sender_address: str = "",
    list_unsubscribe: str = "",
    list_unsubscribe_post: str = "",
    rfc_message_id: str = "",
    references: str = "",
    cc_json: str = "[]",
    reply_to_json: str = "[]",
    attachments_json: str = "[]",
    is_flagged: bool | None = False,
    body_version: int = 0,
    body_complete: bool = False,
    drop_insight: bool = False,
    unverified_connector: bool = False,
    session: AsyncSession | None = None,
    invalidated_insights: list[str] | None = None,
    created: set[str] | None = None,
) -> MailMessage:
    """Insert the message, or refresh it when (account, folder, uid) already exists. `drop_insight`
    removes its insight in the same transaction (the summarized text changed). `created` collects
    the ID when the row was inserted: a refreshed row is mail the index already held, in whatever
    folder it was before. `body_complete` attests to the body fields supplied by one extraction.

    The row is written inside a savepoint. When the database refuses its values, only the
    savepoint is rolled back and ``UnstorableMessage`` is raised: nothing of this mail is stored
    or changed, and the caller's transaction, with every other row of the page, is intact.
    """
    async with _writer(session) as session:
        # What is pending so far belongs to earlier rows: a failure there is not this mail's.
        await session.flush()
        try:
            async with session.begin_nested():
                result = await session.execute(
                    select(MailMessage).where(
                        MailMessage.account_id == account_id,
                        MailMessage.folder == folder,
                        MailMessage.provider_uid == provider_uid,
                    ).with_for_update().execution_options(populate_existing=True)
                )
                message = result.scalar_one_or_none()
                new = message is None
                if message is None:
                    message = MailMessage(
                        account_id=account_id, folder=folder, provider_uid=provider_uid
                    )
                reverified = message.unverified_connector and not unverified_connector
                drop_insight = drop_insight or reverified or (not new and message.body_text != body_text)
                message.unverified_connector = unverified_connector
                if imap_uidvalidity is not None:
                    message.imap_uidvalidity = imap_uidvalidity
                message.thread_id = thread_id
                message.subject = subject
                message.sender = sender
                message.sender_address = sender_address.lower()
                message.list_unsubscribe = list_unsubscribe
                message.list_unsubscribe_post = list_unsubscribe_post
                message.rfc_message_id = rfc_message_id
                message.references = references
                message.cc_json = cc_json
                message.reply_to_json = reply_to_json
                message.attachments_json = attachments_json
                # A connector can prove inbox membership without returning its flags. Preserve
                # trusted flags on an existing row, and never carry unverified labels into chat.
                if is_flagged is not None or new or reverified:
                    message.is_flagged = is_flagged if is_flagged is not None else False
                message.recipients_json = recipients_json
                message.snippet = snippet
                message.body_text = body_text
                message.body_version = body_version
                message.body_complete = body_complete and (
                    html_version is not _HTML_UNSET or message.html_status != "available")
                if html_version is None:
                    message.body_html, message.html_status, message.html_version = None, "pending", 0
                elif html_version is not _HTML_UNSET:
                    message.body_html, message.html_status, message.html_version = body_html, html_status, html_version
                message.internal_date = internal_date
                message.has_attachments = has_attachments
                if is_read is not None or new or reverified:
                    message.is_read = is_read if is_read is not None else True
                message.labels_json = (labels_json if labels_json is not None else
                    _connector_labels("[]" if new or reverified else message.labels_json,
                                      folder=folder, is_read=is_read, is_flagged=is_flagged))
                session.add(message)
                await session.flush()
        except DBAPIError as error:
            reason = _refused_values(error)
            if reason is None:
                raise
            raise UnstorableMessage(reason) from None
        if new and created is not None:
            created.add(message.id)
        if drop_insight and message.id:
            removed = await _drop_insight(session, message.id)
            if (removed or reverified) and not message.backfilled and not message.is_read and invalidated_insights is not None:
                invalidated_insights.append(message.id)
        return message


async def search_messages(
    *, query: str = "", account_id: str = "", limit: int = 50
) -> list[MailMessage]:
    """Case-insensitive substring search over subject, sender, and body across accounts."""
    stmt = select(MailMessage).where(MailMessage.folder.not_in(("SENT", *READ_ONLY_FOLDERS)))
    if account_id:
        stmt = stmt.where(MailMessage.account_id == account_id)
    if query:
        pattern = f"%{query}%"
        stmt = stmt.where(
            or_(
                MailMessage.subject.ilike(pattern),
                MailMessage.sender.ilike(pattern),
                MailMessage.body_text.ilike(pattern),
            )
        )
    stmt = stmt.order_by(MailMessage.internal_date.desc().nullslast()).limit(limit)
    async with get_session_maker()() as session:
        result = await session.execute(stmt)
        return list(result.scalars().all())


def matches_ids(message_ids: Collection[str]):
    """Match public local IDs, including links retained on a proven connector message."""
    ids = list(message_ids)
    alias = and_(MailMessage.unverified_connector.is_(False),
                 func.cardinality(MailMessage.connector_alias_ids) > 0, MailMessage.connector_alias_ids.overlap(ids))
    return and_(MailMessage.folder.not_in(READ_ONLY_FOLDERS), or_(MailMessage.id.in_(ids), alias))


async def get_message(message_id: str, session: AsyncSession | None = None, *, include_html: bool = False,
                      owner_view: bool = False, local_spam: bool = False) -> MailMessage | None:
    async with (nullcontext(session) if session is not None else get_session_maker()()) as reader:
        match = matches_ids([message_id])
        if owner_view:
            # Browser detail only, never resolve an alias to an imported message.
            match = or_(match, MailMessage.id == message_id)
        elif local_spam:
            # Publication, rollback and Undo of a local spam action.
            match = or_(match, and_(MailMessage.id == message_id, MailMessage.folder == "SPAM"))
        stmt = select(MailMessage).where(match)
        if include_html:
            stmt = stmt.options(undefer(MailMessage.body_html))
        return (await reader.execute(stmt)).scalar_one_or_none()


async def legacy_imap_uidvalidity(message: MailMessage) -> str | None:
    """Bind the pre-upgrade INBOX row and its committed sync cursor in the same read."""
    stmt = select(MailSyncState.cursor).join(MailMessage, MailMessage.account_id == MailSyncState.account_id).where(
        MailMessage.id == message.id, MailMessage.account_id == message.account_id, MailMessage.folder == "INBOX",
        MailMessage.provider_uid == message.provider_uid, MailMessage.rfc_message_id == message.rfc_message_id)
    async with get_session_maker()() as session:
        cursor = await session.scalar(stmt)
    validity, _, position = (cursor or "").partition(":")
    return validity if validity.isdigit() and position.partition(":")[0].isdigit() else None


async def resolve_aliases(message_ids: Collection[str]) -> dict[str, str]:
    """Resolve former local IDs for a single batch before dispatching provider actions."""
    ids = set(message_ids)
    stmt = select(MailMessage.id, MailMessage.connector_alias_ids).where(
        MailMessage.unverified_connector.is_(False), func.cardinality(MailMessage.connector_alias_ids) > 0,
        MailMessage.connector_alias_ids.overlap(list(ids)),
    )
    async with get_session_maker()() as session:
        return {alias: target for target, aliases in await session.execute(stmt) for alias in ids.intersection(aliases)}


async def has_messages_from_accounts(message_ids: Collection[str], account_ids: Collection[str]) -> bool:
    """Check real message IDs and verified aliases in a single read before a bulk write."""
    stmt = select(MailMessage.id).where(matches_ids(message_ids), MailMessage.account_id.in_(account_ids)).limit(1)
    async with get_session_maker()() as session:
        return await session.scalar(stmt) is not None


async def get_scoped_message(message_id: str, account_ids: list[str], *, folder: str,
                              verified_only: bool = False) -> MailMessage | None:
    """Read a single indexed row of one folder without probing outside the authorized scope."""
    stmt = select(MailMessage).where(
        matches_ids([message_id]), MailMessage.account_id.in_(account_ids), MailMessage.folder == folder
    )
    if verified_only:
        stmt = stmt.where(MailMessage.unverified_connector.is_(False))
    async with get_session_maker()() as session:
        return (await session.execute(stmt)).scalar_one_or_none()


async def inbox_counts(account_ids: list[str], *, verified_only: bool = False) -> dict[str, tuple[int, int]]:
    """Count stored inbox rows and unread rows, restricted in the query itself."""
    stmt = (select(MailMessage.account_id, func.count(), func.count().filter(MailMessage.is_read.is_(False)))
            .where(MailMessage.folder == "INBOX", MailMessage.account_id.in_(account_ids))
            .group_by(MailMessage.account_id))
    if verified_only:
        stmt = stmt.where(MailMessage.unverified_connector.is_(False))
    async with get_session_maker()() as session:
        return {account_id: (total, unread) for account_id, total, unread in (await session.execute(stmt)).all()}


async def count_for_account(account_id: str) -> int:
    from sqlalchemy import func

    async with get_session_maker()() as session:
        result = await session.execute(
            select(func.count())
            .select_from(MailMessage)
            .where(MailMessage.account_id == account_id)
        )
        return int(result.scalar_one())


@dataclass(frozen=True)
class SetupMailStats:
    senders: Sequence[tuple[str, int]]
    domains: Sequence[tuple[str, int]]
    provider_labels: Sequence[tuple[str, int]]
    newsletters: int


_SETUP_STATEMENT_TIMEOUT_MS = 5_000


@asynccontextmanager
async def _setup_read_session():
    async with get_session_maker()() as session:
        # Bound each scan for this transaction only, keeping any stricter database timeout.
        # pg_settings reports the value in milliseconds and uses zero for no timeout.
        await session.execute(text("""
            SELECT set_config('statement_timeout',
                              CAST(LEAST(NULLIF(setting::integer, 0), :timeout_ms) AS text), true)
            FROM pg_settings WHERE name = 'statement_timeout'
        """), {"timeout_ms": _SETUP_STATEMENT_TIMEOUT_MS})
        yield session


def _setup_scope(account_ids: list[str]):
    # Match the archive view. History keeps the retired row when it recognizes its archive copy.
    return (
        MailMessage.account_id.in_(account_ids),
        MailMessage.unverified_connector.is_(False),
        or_(MailMessage.folder.in_(("INBOX", "ARCHIVE", IMAP_RETIRED)), MailMessage.folder.startswith(PROVIDER_FOLDER)),
        # Gmail can retain a Sent or Draft label on an inbox/archive row.
        ~_indexed_labels().bool_op("?|")(cast(["SENT", "DRAFT", "TRASH", "SPAM"], ARRAY(String))),
    )


async def setup_counts(account_ids: list[str]) -> dict[str, int]:
    if not account_ids:
        return {}
    stmt = select(MailMessage.account_id, func.count()).where(*_setup_scope(account_ids)).group_by(MailMessage.account_id)
    async with _setup_read_session() as session:
        return {account_id: count for account_id, count in await session.execute(stmt)}


@dataclass(frozen=True)
class SetupSentMail:
    id: str
    text: str
    html: str | None
    html_status: str
    reply_or_forward: bool = False


def _setup_sent_scope():
    sender = func.lower(func.btrim(MailMessage.sender_address))
    address = func.lower(func.btrim(MailAccount.email_address))
    return (MailMessage.account_id == MailAccount.id, MailMessage.folder == "SENT",
            MailMessage.unverified_connector.is_(False), sender != "", sender == address)


async def setup_sent_accounts(account_ids: list[str]) -> set[str]:
    if not account_ids:
        return set()
    stmt = select(MailAccount.id).where(
        MailAccount.id.in_(account_ids), exists(select(MailMessage.id).where(*_setup_sent_scope())),
    )
    async with _setup_read_session() as session:
        return set((await session.scalars(stmt)).all())


async def setup_sent_mail(account_id: str, *, limit: int, text_chars: int, html_chars: int) -> list[SetupSentMail]:
    """Only indexed Sent rows from the account's own address, excluding unverified copies."""
    stmt = (
        select(MailMessage.id, func.left(MailMessage.body_text, text_chars),
               func.left(MailMessage.body_html, html_chars), MailMessage.html_status,
               or_(MailMessage.references != "",
                   MailMessage.subject.op("~*")("^[[:space:]]*(re|aw|sv|fwd?|wg|tr)[[:space:]]*:")))
        .join(MailAccount, MailAccount.id == MailMessage.account_id)
        .where(MailAccount.id == account_id, *_setup_sent_scope())
        .order_by(MailMessage.internal_date.desc().nulls_last(), MailMessage.id.desc())
        .limit(limit)
    )
    async with get_session_maker()() as session:
        return [SetupSentMail(*row) for row in await session.execute(stmt)]


_GMAIL_LABELS = ("INBOX", "UNREAD", "STARRED", "IMPORTANT", "SENT", "DRAFT", "TRASH", "SPAM", "CHAT", "ALL", "ARCHIVE")
_SETUP_CANDIDATE_LIMIT = 30


def _indexed_labels():
    raw = MailMessage.labels_json
    # Older rows may contain malformed JSON, non-arrays or escapes that jsonb cannot store.
    parsed = case((case((func.length(raw) <= SEARCH_JSON_CHARS,
                         func.pg_input_is_valid(raw, "jsonb")), else_=false()), cast(raw, JSONB)))
    empty = literal_column("'[]'::jsonb")
    return case((raw == "[]", empty), (func.jsonb_typeof(parsed) == "array", parsed), else_=empty)


def _setup_label_names():
    entries = func.jsonb_array_elements(_indexed_labels()).table_valued(column("value", JSONB), joins_implicitly=True)
    label = func.btrim(entries.c.value.op("#>>")(literal_column("'{}'")))
    return label, (
        func.jsonb_typeof(entries.c.value) == "string",
        func.length(label).between(1, 120), ~label.op("~")("[[:cntrl:]]"),
        ~func.upper(label).in_(_GMAIL_LABELS), ~label.op("~*")("^Label_[0-9]+$"),
    )


def _setup_sender():
    sender = func.lower(func.btrim(MailMessage.sender_address))
    return sender, sender.op("~")(r"^[^@[:space:][:cntrl:]]+@[^@[:space:][:cntrl:]]+$")


async def _top_setup_values(session: AsyncSession, value, count, scope, *conditions, minimum: int = 1) -> list[tuple[str, int]]:
    stmt = (select(value, count).where(*scope, *conditions)
            .group_by(value).having(count >= minimum).order_by(count.desc(), value).limit(_SETUP_CANDIDATE_LIMIT))
    return [(name, total) for name, total in await session.execute(stmt)]


async def setup_mail_stats(account_ids: list[str]) -> SetupMailStats:
    """Rank indexed metadata in SQL; each ranked result has a fixed limit."""
    if not account_ids:
        return SetupMailStats([], [], [], 0)
    scope = _setup_scope(account_ids)
    sender, valid_sender = _setup_sender()
    domain = func.regexp_replace(sender, "^.*@", "")
    label, valid_label = _setup_label_names()
    total = func.count()
    newsletters = (select(total).select_from(MailMessage)
                   .where(*scope, MailMessage.list_unsubscribe.op("~")("[^[:space:]]")))
    async with _setup_read_session() as session:
        return SetupMailStats(
            await _top_setup_values(session, sender, total, scope, valid_sender, func.length(sender) <= 120, minimum=2),
            await _top_setup_values(session, domain, total, scope, valid_sender, func.length(domain) <= 120, minimum=2),
            await _top_setup_values(session, label, func.count(MailMessage.id.distinct()), scope, *valid_label),
            await session.scalar(newsletters) or 0,
        )


@dataclass(frozen=True)
class SetupTopicSender:
    address: str
    count: int
    newsletter: bool
    sender_header: str
    subjects: list[str]
    folder: str


async def setup_topic_senders(account_ids: list[str]) -> list[SetupTopicSender]:
    """Rank received senders and sample their metadata inside the database."""
    if not account_ids:
        return []
    sender, valid_sender = _setup_sender()
    scope = _setup_scope(account_ids)
    total = func.count()
    top = (
        select(sender.label("address"), total.label("count"),
               func.bool_or(MailMessage.list_unsubscribe.op("~")("[^[:space:]]")).label("newsletter"))
        .where(*scope, valid_sender, func.length(sender) <= 320)
        .group_by(sender).order_by(total.desc(), sender).limit(40).cte()
    )
    metadata = (
        select(
            top.c.address, func.left(MailMessage.sender, 512).label("header"),
            func.left(func.btrim(MailMessage.subject), 120).label("subject"),
            case((MailMessage.folder == IMAP_RETIRED, "ARCHIVE"), else_=MailMessage.folder).label("folder"),
            MailMessage.internal_date.label("received"), MailMessage.id.label("id"),
        )
        .join(top, top.c.address == sender)
        .where(*scope)
        .cte()
    )
    folders = (
        select(metadata.c.address, metadata.c.folder, func.row_number().over(
            partition_by=metadata.c.address, order_by=(func.count().desc(), metadata.c.folder),
        ).label("rank"))
        .group_by(metadata.c.address, metadata.c.folder).subquery()
    )
    recent = (
        select(metadata.c.address, metadata.c.header, metadata.c.subject, func.row_number().over(
            partition_by=metadata.c.address,
            order_by=(metadata.c.subject == "", metadata.c.received.desc().nulls_last(), metadata.c.id),
        ).label("rank"))
        .subquery()
    )
    stmt = (
        select(top.c.address, top.c.count, top.c.newsletter, recent.c.header, recent.c.subject, folders.c.folder)
        .join(recent, and_(recent.c.address == top.c.address, recent.c.rank <= 3))
        .join(folders, and_(folders.c.address == top.c.address, folders.c.rank == 1))
        .order_by(top.c.count.desc(), top.c.address, recent.c.rank)
    )
    senders: dict[str, SetupTopicSender] = {}
    async with _setup_read_session() as session:
        for address, count, newsletter, header, subject, folder in await session.execute(stmt):
            entry = senders.setdefault(address, SetupTopicSender(address, count, newsletter, header, [], folder))
            if subject:
                entry.subjects.append(subject)
    return list(senders.values())


async def setup_provider_names(account_ids: list[str]) -> tuple[list[tuple[str, str]], list[str]]:
    """Indexed account/folder keys and provider label names in the granted received mail."""
    scope = _setup_scope(account_ids)
    label, valid_label = _setup_label_names()
    async with _setup_read_session() as session:
        folders = await session.execute(select(MailMessage.account_id, MailMessage.folder).where(*scope).distinct())
        labels = await session.scalars(select(label).select_from(MailMessage).where(*scope, *valid_label).distinct())
        return [(account_id, folder) for account_id, folder in folders], list(labels)


async def setup_recent_subjects(account_ids: list[str], *, limit: int = 12, max_chars: int = 120) -> list[str]:
    """Bounded sample of distinct recent received subjects in chat-granted accounts."""
    if not account_ids or limit <= 0 or max_chars <= 0:
        return []
    subject = func.left(func.btrim(MailMessage.subject), max_chars)
    stmt = (
        select(subject)
        .where(*_setup_scope(account_ids), subject != "")
        .group_by(subject)
        .order_by(func.max(MailMessage.internal_date).desc().nulls_last(), subject)
        .limit(limit)
    )
    async with _setup_read_session() as session:
        return list((await session.scalars(stmt)).all())


async def stored_provider_folders(
    account_id: str, *, imap_aliases: Collection[str] = (), alias_indexed_before: datetime | None = None,
) -> list[str]:
    """Distinct named provider folder keys that hold indexed mail of the account, however long.

    The shared byte limit (MAX_FOLDER_KEY_BYTES) guards new moves and discovery, not reading: a
    key above it that was indexed before the limit stays listed, so the mail in it stays
    reachable through the browser's folder choices. A delete receipt can also ask which of
    its IMAP aliases still have rows eligible for cleanup.
    """
    folder_match = MailMessage.folder.startswith(PROVIDER_FOLDER)
    if imap_aliases and alias_indexed_before is not None:
        folder_match = or_(folder_match, and_(_imap_alias_mail(imap_aliases), MailMessage.created_at <= alias_indexed_before))
    async with get_session_maker()() as session:
        rows = await session.execute(
            select(MailMessage.folder)
            .where(MailMessage.account_id == account_id, folder_match)
            .distinct()
        )
        return sorted(rows.scalars().all())


async def delete_for_account(account_id: str) -> None:
    async with get_session_maker()() as session:
        ids = select(MailMessage.id).where(MailMessage.account_id == account_id)
        await session.execute(ids.order_by(MailMessage.id).with_for_update())
        await session.execute(delete(MailFiling).where(MailFiling.message_id.in_(ids)))
        await session.execute(delete(MailLabelAssignment).where(MailLabelAssignment.message_id.in_(ids)))
        result = await session.execute(
            select(MailMessage).where(MailMessage.account_id == account_id).order_by(MailMessage.id).with_for_update()
        )
        messages = result.scalars().all()
        removed = [message.id for message in messages]
        await mail_classification.delete_for_messages(session, removed)
        await mail_unsubscribe_verdict.delete_for_messages(session, removed)
        for message in messages:
            await session.delete(message)
        await session.commit()


@dataclass
class NewsletterRow:
    account_id: str
    sender_address: str
    sender_display: str
    total: int
    unread: int
    last_read_at: datetime | None
    list_unsubscribe: str
    list_unsubscribe_post: str
    labels_json: str
    # (List-Unsubscribe, List-Unsubscribe-Post) of older inbox mail with a header, newest first.
    older_headers: tuple[tuple[str, str], ...] = ()
    # Same order as older_headers: (message_id, provider_uid, folder) of each older mail, so a
    # fallback route can be verified against that exact mail's original.
    older_mails: tuple[tuple[str, str, str], ...] = ()


NEWSLETTER_FALLBACK_MAILS = 20


def _listed_folder(folder: str):
    return MailMessage.folder.in_(("ARCHIVE", IMAP_RETIRED)) if folder == "ARCHIVE" else MailMessage.folder == folder


def _important():
    """What the Important filter shows: mail the provider flags, or mail whose stored insight names a
    deadline or asks for a reply. The "important mail" notification uses the same rule."""
    insight = select(MailInsight.id).where(MailInsight.message_id == MailMessage.id, or_(MailInsight.deadline.is_not(None), MailInsight.needs_reply.is_(True)))
    return or_(MailMessage.is_flagged.is_(True), exists(insight))


# The number of the matching below. A bulk search card stores the number it was previewed with and
# is confirmed only while that is still this one (api.mail.proposals): a card previewed with
# another matching, or stored before the number existed, asks for a new preview instead of acting
# on mail its preview never counted. A change that lets a query find other mail needs a new number.
#   1: subject, sender and body in the German configuration, whole words only.
#   2: every search field, plus word beginnings, parts of addresses and codes, and parts of words.
#   3: phrases and codes stay within one value, and an unsafe exclusion run only drops its alternative.
#   4: phrases and codes keep their positions beyond the body vector's limits.
#   5: colon-separated codes stay within one value.
SEARCH_MATCHER = 5
# A query with more terms than this is matched by whole words only, which bounds the statement.
MAX_SEARCH_ITEMS = 12
# pg_trgm needs three characters to narrow a search inside words.
MIN_SUBSTRING_CHARS = 3
# websearch_to_tsquery keeps at most 32 operators waiting and fails beyond that: with the internal
# error "tsquery stack too small" on PostgreSQL 16.4, with "tsquery is too complex" on 16.16. Only
# exclusion signs pile up, because each "-" waits for the term it excludes; every other operator is
# settled by the term before it. A run the server certainly reads as exclusion signs (after a
# space or one of the characters it skips) is shortened by its meaning, a run that only may be one
# is counted, and an alternative above this many is dropped.
MAX_EXCLUSION_RUN = 16
_QUOTED = re.compile(r'("[^"]*"?)')
_ASCII_SPACE = " \t\n\r\f\v"
_WEB_OPERATORS = "!&|()<"
_SKIPPED = r' \t\n\r\f\v' + _WEB_OPERATORS
_CERTAIN_EXCLUSION_RUN = re.compile(rf'(?:^|(?<=[{_SKIPPED}]))-(?:[{_SKIPPED}]*-)+')
_POSSIBLE_EXCLUSION_RUN = re.compile(r'(?:^|(?<=[^\w\-]))-(?:[^\w\-]*-)*')
# Consume each skipped run once, including an optional following dash. Whitespace outside
# _ASCII_SPACE makes the dash ambiguous because servers can disagree about where a word ends.
_SKIPPED_RUN = re.compile(r'[\s!&|()<]+-?')
# A quoted phrase or a word. The server ends a word at the characters it skips, too.
_QUERY_TOKEN = re.compile(r'"([^"]*)"?|([^\s"!&|()<]+)')
_OR_EDGES = _ASCII_SPACE + '"'
_COLON_CODE = re.compile(r"-*[^\W_][\w.-]*(?::[^\W_][\w.-]*)+")
# PostgreSQL can read OR after a colon as an operator.
_COLON_OR = re.compile(r":or(?:[^\w-]|$)", re.IGNORECASE)


def _quote_colon_codes(query: str) -> str:
    """Keep a colon code together in websearch, where a colon normally separates operands."""
    def quote(match: re.Match[str]) -> str:
        word = match[2]
        if word is None or not _COLON_CODE.fullmatch(word) or _COLON_OR.search(word):
            return match[0]
        code = word.lstrip("-")
        return word[:-len(code)] + f'"{code}"'

    return _QUERY_TOKEN.sub(quote, query) if ":" in query else query


@dataclass(frozen=True)
class _SearchItem:
    text: str
    phrase: bool = False
    negated: bool = False

    @property
    def websearch(self) -> str:
        """The item alone in websearch syntax. A word holds no quote, no space and no leading
        ``-``, and a phrase no quote, so neither can add an operator of its own."""
        return f'"{self.text}"' if self.phrase else self.text

    @property
    def parts(self) -> list[str]:
        """The letter and digit runs used to build the wider query. PostgreSQL applies its own
        tokenizer to those runs when building a tsquery."""
        return "".join(char if char.isalnum() else " " for char in self.text).split()


def _parse_search(query: str) -> list[list[_SearchItem]]:
    """Read a query the way ``websearch_to_tsquery`` does: quoted phrases, ``-`` exclusion and
    ``or`` between alternatives. Returns the alternatives, each a list of terms that must all hold.

    This reading only ever adds matches to the former whole-word match, so where it cannot be sure
    it adds nothing: every term the server would exclude is excluded here too, and the wider
    matching never returns mail an exclusion rules out. An alternative with a doubled exclusion
    sign, which the server reads as no exclusion, is left out. A query with an exclusion sign whose
    meaning depends on the server has no alternatives at all. ``or`` only separates alternatives
    where every server reads it so: between spaces or quotes, with a term on either side.
    """
    for part in _QUOTED.split(query)[::2]:
        for run in _SKIPPED_RUN.finditer(part):
            if part[run.end() - 1] == "-" and run[0][:-1].strip(_ASCII_SPACE + _WEB_OPERATORS):
                return []
    groups: list[list[_SearchItem]] = [[]]
    doubled = [False]
    dashes = 0
    for match in _QUERY_TOKEN.finditer(query):
        phrase, word = match.group(1), match.group(2)
        if word is not None:
            text = word.lstrip("-")
            dashes += len(word) - len(text)
            if not text:
                continue
            before, after = query[max(match.start() - 1, 0):match.start()], query[match.end():match.end() + 1]
            if (word.lower() == "or" and not dashes and groups[-1] and before and before in _OR_EDGES
                    and after and after in _OR_EDGES):
                groups.append([])
                doubled.append(False)
                continue
            groups[-1].append(_SearchItem(text, negated=bool(dashes)))
        elif phrase.strip():
            groups[-1].append(_SearchItem(phrase, phrase=True, negated=bool(dashes)))
        doubled[-1] = doubled[-1] or dashes > 1
        dashes = 0
    if len(groups) > 1 and not groups[-1]:
        # Nothing follows the last "or", so the server reads it as a word.
        groups.pop()
        doubled.pop()
        groups[-1].append(_SearchItem("or"))
    return [group for group, unclear in zip(groups, doubled, strict=True) if group and not unclear]


def _server_query(query: str) -> str | None:
    """The query as the server gets it, or None if it could exhaust the server's parser.

    Outside quotes, several exclusion signs in a row mean what one or two of them mean (an odd
    number excludes, an even number does not), so a certain run is cut down to that. Nothing else
    changes: a query without such a run reaches the server as typed.
    """
    parts = _QUOTED.split(query)
    for index in range(0, len(parts), 2):
        part = _CERTAIN_EXCLUSION_RUN.sub(lambda run: "-" * (2 - run.group().count("-") % 2), parts[index])
        if any(run.group().count("-") > MAX_EXCLUSION_RUN for run in _POSSIBLE_EXCLUSION_RUN.finditer(part)):
            return None
        parts[index] = part
    return "".join(parts)


def _websearch(text):
    return cast(func.websearch_to_tsquery("german", text), String)


async def _safe_alternatives(query: str, session: AsyncSession | None) -> list[str]:
    """Recover independent alternatives when the full query cannot go to the server.

    Scan the websearch token boundaries, including a pending ``-`` and punctuation such as the
    colon that ends a word. Only an ``or`` after an operand can start an alternative. In particular,
    skipping an unsafe run must not turn a following literal ``or`` into an operator. PostgreSQL
    skips ``_WEB_OPERATORS`` without changing whether it's waiting for an operand or an operator.
    """
    if "or" not in query.lower():
        return []
    spaces = set(_ASCII_SPACE)
    non_or_edges = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_")
    non_ascii = sorted({char for char in query if not char.isascii()})
    if non_ascii:
        # Probe how this server classifies the characters in its websearch tokenizer. Python and
        # PostgreSQL need not agree about Unicode whitespace or which characters can follow OR.
        char = func.unnest(cast(non_ascii, ARRAY(String))).column_valued("search_char")
        space = _websearch(literal("leftprobe") + char + "-rightprobe").contains("!")
        or_edge = _websearch(literal("leftprobe or") + char + " rightprobe").contains(" | ")
        rows = await _search_read(select(char, space, or_edge), session)
        if rows is None:
            return []
        spaces.update(char for char, space, _ in rows if space)
        non_or_edges.update(char for char, _, or_edge in rows if not or_edge)

    delimiters = spaces | set(_WEB_OPERATORS + '":')
    end = len(query.rstrip("".join(spaces)))
    alternatives = []
    start = position = 0
    after_operand = False
    while position < end:
        char = query[position]
        if char in spaces or char in _WEB_OPERATORS:
            position += 1
            continue
        if (after_operand and position + 3 < end and query[position:position + 2].lower() == "or"
                and query[position + 2] not in non_or_edges):
            alternatives.append(query[start:position])
            position += 2
            start = position
            after_operand = False
        elif char == "-":
            after_operand = False
            position += 1
        elif char == '"':
            close = query.find('"', position + 1)
            position = end if close == -1 else close + 1
            after_operand = True
        else:
            position += 1
            while position < end and query[position] not in delimiters:
                position += 1
            after_operand = True
    alternatives.append(query[start:])
    return [safe for alternative in alternatives if (safe := _server_query(alternative)) is not None]


# A tsvector clamps positions at 16383 and to_tsvector stores up to 255 positions per lexeme.
_MAX_VECTOR_POSITION = 16_383
_MAX_LEXEME_POSITIONS = 255
# PostgreSQL skips parser tokens of 2047 bytes or more.
_MAX_TOKEN_BYTES = 2_047


def _phrase_word_matches(word, lexeme: str, prefix: bool):
    return func.starts_with(word, lexeme) if prefix else word == lexeme


def _search_vector_for_words(vector, exact_words: list[str]):
    # The stored vectors have only the default D weight. PostgreSQL can look up exact
    # lexemes before expanding position arrays.
    marked = func.setweight(vector, literal_column("'A'"), literal(exact_words, ARRAY(String)))
    return func.ts_filter(marked, literal_column("""'{A}'::"char"[]"""))


def _search_positions(vector, exact_words: list[str] | None = None):
    if exact_words is not None:
        vector = _search_vector_for_words(vector, exact_words)
    return func.unnest(vector).table_valued(column("lexeme", String), column("positions", ARRAY(SmallInteger)))


def _search_positions_at_limit(vector, words, *, check_count=True, filtered=False):
    has_prefix = any(prefix for _, prefix in words)
    exact = None if filtered or has_prefix else list(dict.fromkeys(word for word, _ in words))
    lexemes = _search_positions(vector, exact)
    positions = lexemes.c.positions
    count = func.cardinality(positions)
    return exists(select(1).where(
        or_(positions[count] == _MAX_VECTOR_POSITION, and_(count == _MAX_LEXEME_POSITIONS, check_count)),
        or_(*(_phrase_word_matches(lexemes.c.lexeme, lexeme, prefix) for lexeme, prefix in words)),
    ))


def _indexed_phrase_candidate(vector, query, words, *, bytes_bound):
    if any(prefix for _, prefix in words):
        return case(
            (vector.bool_op("@@")(query), True),
            (bytes_bound >= _MAX_LEXEME_POSITIONS, _search_positions_at_limit(vector, words)),
            else_=False,
        )
    # Keep one filtered vector for both checks so they share a single read of the stored vector.
    exact_words = list(dict.fromkeys(word for word, _ in words))
    filtered = (
        select(_search_vector_for_words(vector, exact_words).label("value"))
        .correlate(MailMessage)
        .offset(0)
        .subquery()
    )
    value = filtered.c.value
    # Each stored position needs two bytes. The result of ts_filter is uncompressed,
    # so a smaller result rules out a full position array for every requested lexeme.
    maybe_full = func.pg_column_size(value) >= 2 * _MAX_LEXEME_POSITIONS
    checked = select(case(
        (value.bool_op("@@")(query), True),
        (or_(bytes_bound >= _MAX_VECTOR_POSITION, maybe_full),
         _search_positions_at_limit(value, words, filtered=True)),
        else_=False,
    )).select_from(filtered).correlate(MailMessage).scalar_subquery()
    return case((bytes_bound < _MAX_LEXEME_POSITIONS, vector.bool_op("@@")(query)), else_=checked)


def _body_phrase_from_tokens(words: list[tuple[str, bool]], distances: list[int], value, *, config: str):
    """Check relative positions directly in the parser's token stream. The built-in German and
    simple configs use one dictionary per mapped token type and produce one lexeme or a stop word.
    Unmapped tokens take no position, while stop words still take one."""
    tokens = func.ts_parse("default", value).table_valued(
        column("tokid", Integer), column("token", String), with_ordinality="ordinality")
    mapping = table("pg_ts_config_map", column("mapcfg"), column("maptokentype"), column("mapdict"), schema="pg_catalog")
    lexeme = func.array_to_string(func.ts_lexize(mapping.c.mapdict, tokens.c.token), "")
    stream = (
        select(lexeme.label("word"), tokens.c.ordinality)
        .select_from(tokens.join(mapping, tokens.c.tokid == mapping.c.maptokentype))
        .where(mapping.c.mapcfg == cast(config, REGCONFIG), func.octet_length(tokens.c.token) < _MAX_TOKEN_BYTES)
        .correlate(MailMessage)
        .subquery()
    )

    checks = []
    for (lexeme, prefix), offset in zip(words, accumulate(distances, initial=0), strict=True):
        word = stream.c.word if offset == 0 else func.lead(stream.c.word, offset).over(order_by=stream.c.ordinality)
        checks.append(_phrase_word_matches(word, lexeme, prefix))
    positions = select(and_(*checks).label("matches")).select_from(stream).subquery()
    return exists(select(1).where(positions.c.matches))


def _same_search_value(query, candidate, words, distances, *, config: str, all_fields: bool):
    """Recheck an indexed candidate on its individual field values, each with its own positions."""
    def normalized(value):
        return func.regexp_replace(value, SEARCH_PUNCTUATION, " ", "g") if config == "simple" else value

    def matches(value):
        return func.to_tsvector(config, normalized(value)).bool_op("@@")(query)

    body = MailMessage.search_body_parts if config == "simple" else MailMessage.search_body_words
    vector_match = body.bool_op("@@")(query)
    body_bytes = func.octet_length(MailMessage.body_text)
    has_prefix = any(prefix for _, prefix in words)
    # Only the query's lexemes can affect the result. Clamping can give a false match, while
    # dropping repeated positions can only hide a match.
    at_limit = _search_positions_at_limit(body, words, check_count=not_(vector_match))
    can_use_match = body_bytes < _MAX_VECTOR_POSITION
    if has_prefix and words[-1][1] and not words[-2][1] and distances[-1] > 0:
        # A code's last word is a prefix. A match ending at the clamp must have its exact
        # predecessor at this position, so most hits need no scan for matching prefixes.
        previous = _search_positions(body, [words[-2][0]])
        near_clamp = exists(select(1).where(_MAX_VECTOR_POSITION - distances[-1] == any_(previous.c.positions)))
        can_use_match = or_(can_use_match, not_(near_clamp))
    # Byte length can rule out a limit. The stored positions decide whether parsing is needed.
    in_body = case(
        (and_(vector_match, can_use_match), True),
        (body_bytes < _MAX_LEXEME_POSITIONS, False),
        (not_(body.bool_op("@@")(candidate)), False),
        (at_limit, _body_phrase_from_tokens(words, distances, normalized(MailMessage.body_text), config=config)),
        else_=vector_match,
    )
    headers = [MailMessage.subject, MailMessage.sender]
    if not all_fields:
        return or_(in_body, *(matches(field) for field in headers))
    # Keep the JSON quoting and escapes the generated columns index. Extract each string from the
    # same flat, sanitized array used at index time, so older or malformed rows are safe to read.
    value = func.jsonb_array_elements(MailMessage.search_json_values).column_valued("search_value")
    json_match = exists(select(1).where(matches(cast(value, String))))
    in_scalar_field = or_(in_body, *(matches(field) for field in (*headers, MailMessage.sender_address)))
    return case((in_scalar_field, True), else_=json_match)


# The server's canonical tsquery output quotes every lexeme, doubles quotes and escapes backslashes.
# Read its separators outside those lexemes. The websearch grammar joins operands with AND or OR.
# A whole quoted phrase or compound term occupies one operand, even inside parentheses under NOT.
_TSQUERY_TOKENS = re.compile(r"'(?:''|\\.|[^'\\])*'(?::\*)?|[()&|]|<->|<\d+>")


def _german_alternatives(normalized: str):
    """Yield each alternative's ordinary and positional operands separately."""
    operand = depth = 0
    positional = False
    words, phrases = [], []
    for token in _TSQUERY_TOKENS.finditer(normalized):
        symbol = token[0]
        if symbol == "(":
            depth += 1
        elif symbol == ")":
            depth -= 1
        elif symbol.startswith("<"):
            positional = True
        elif not depth and symbol in ("&", "|"):
            (phrases if positional else words).append(normalized[operand:token.start()].strip())
            positional = False
            operand = token.end()
            if symbol == "|":
                yield words, phrases
                words, phrases = [], []
    (phrases if positional else words).append(normalized[operand:].strip())
    yield words, phrases


def _german_match(normalized: str):
    """Keep the German whole-word logic, with a field check on each positional operand."""
    def indexed(value):
        return MailMessage.search_tsv.bool_op("@@")(cast(value, TSQUERY))

    if "<" not in normalized:
        return indexed(normalized)
    matches = []
    for words, phrases in _german_alternatives(normalized):
        checks = [indexed(" & ".join(words))] if words else []
        for phrase in phrases:
            positive = phrase.lstrip("!")
            match = _indexed_match(positive, config="german", all_fields=False)
            negated = (len(phrase) - len(positive)) % 2
            checks.append(not_(match) if negated else match)
        matches.append(and_(*checks))
    return or_(*matches)


def _indexed_match(normalized: str, *, config: str, all_fields: bool = True):
    query = cast(normalized, TSQUERY)
    if config == "simple":
        indexes = [MailMessage.search_parts]
    else:
        indexes = [MailMessage.search_tsv, MailMessage.search_words] if all_fields else [MailMessage.search_tsv]

    # One positive positional operand from these configurations is a chain of lexemes and distances.
    # Require the same lexemes in the GIN indexes, then check their actual positions in one value.
    tokens = [token[0] for token in _TSQUERY_TOKENS.finditer(normalized) if token[0] not in "()"]
    operators = tokens[1::2]
    if not operators or any(not operator.startswith("<") for operator in operators):
        return or_(*(index.bool_op("@@")(query) for index in indexes))
    words = tokens[::2]
    distances = [1 if operator == "<->" else int(operator[1:-1]) for operator in operators]
    candidate = cast(" & ".join(words), TSQUERY)
    lexemes = []
    for word in words:
        prefix = word.endswith(":*")
        quoted = word[:-2] if prefix else word
        lexeme = re.sub(r"''|\\(.)", lambda escape: escape[1] or "'", quoted[1:-1])
        lexemes.append((lexeme, prefix))
    # A phrase miss can hide a match only when a query lexeme has capped positions.
    # Check the combined vectors here, since an earlier field can consume positions
    # even when the matching field's own vector is well within the limits.
    def bytes_in(*fields):
        return sum(func.coalesce(func.octet_length(field), 0) for field in fields)

    main_bytes = 2 + bytes_in(MailMessage.subject, MailMessage.sender, MailMessage.body_text)
    # JSON normalization may add a space per separator and pad the three arrays.
    other_bytes = 40 + bytes_in(MailMessage.sender_address) + 2 * bytes_in(
        MailMessage.recipients_json, MailMessage.cc_json, MailMessage.attachments_json)
    bounds = {
        "simple": [main_bytes + other_bytes],
        "german": [main_bytes, other_bytes] if all_fields else [main_bytes],
    }
    positional_candidate = or_(*(
        _indexed_phrase_candidate(index, query, lexemes, bytes_bound=bound)
        for index, bound in zip(indexes, bounds[config], strict=True)
    ))
    return and_(
        or_(*(index.bool_op("@@")(candidate) for index in indexes)),
        case((positional_candidate,
              _same_search_value(query, candidate, lexemes, distances, config=config, all_fields=all_fields)),
             else_=False),
    )


def _simple_query(item: _SearchItem):
    if item.negated:
        return None
    parts = item.parts
    if parts and item.phrase:
        return func.phraseto_tsquery("simple", " ".join(parts))
    if parts and (len(parts) > 1 or len(parts[0]) < MIN_SUBSTRING_CHARS):
        # Each part is letters and digits in quotes, so no user input reaches the tsquery syntax.
        prefix = " <-> ".join(f"'{part}'" for part in parts) + ":*"
        return func.to_tsquery("simple", prefix)
    return None


def _wider_match(item: _SearchItem, *, whole: str, simple: str | None):
    """One wanted term: as a part of a word (from three characters, which covers its beginning), as
    the beginning of a word, as an address or code given by its parts, or as whole words. None if
    nothing can match it."""
    ways = []
    parts = item.parts
    if simple:
        ways.append(_indexed_match(simple, config="simple"))
    elif not item.phrase and len(parts) == 1 and len(parts[0]) >= MIN_SUBSTRING_CHARS:
        # search_terms holds lowercase words, so the server lowercases the term the same way and
        # compares with LIKE: ILIKE would lowercase the whole column value for every row it checks.
        ways.append(MailMessage.search_terms.like(literal("%") + func.lower(parts[0]) + "%"))
    if whole:
        # Try an indexed single word first so an exact email address skips the positional check.
        ways.insert(len(ways) if "<" in whole else 0, _indexed_match(whole, config="german"))
    return or_(*ways) if ways else None


async def _search_read(statement, session: AsyncSession | None):
    """Read how PostgreSQL parses query text, or None on a parser limit (54 or XX000).

    A plain read in a session of its own, so a refusal ends no caller's transaction and read-only
    callers still send nothing but SELECT. A caller that passes its session holds a transaction and
    a lock, so the read stays on its connection and a refusal is raised: it acts on a stored card,
    whose query the server accepted when the card was previewed.
    """
    try:
        async with (nullcontext(session) if session is not None else get_session_maker()()) as reader:
            return (await reader.execute(statement)).all()
    except DBAPIError as error:
        state = str(getattr(error.orig, "sqlstate", ""))
        if session is not None or not (state.startswith("54") or state == "XX000"):
            raise
        return None


async def _text_matches(query: str, *, session: AsyncSession | None = None):
    """Match German whole words and wider forms, keeping multipart terms inside one value.

    Ask PostgreSQL what it keeps of the query and each term before searching. A stop word is ignored
    beside other terms and alone matches by its letters. If a possible exclusion run risks the
    parser's limit, keep the remaining alternatives.
    """
    raw_query = query.replace("\x00", "")
    query = _server_query(raw_query)
    if query is None:
        query = " or ".join(await _safe_alternatives(raw_query, session))
    if not query:
        return false()

    groups = _parse_search(query)
    items = [item for group in groups for item in group]
    if len(items) > MAX_SEARCH_ITEMS:
        groups, items = [], []
    item_queries = [expression for item in items for expression in (
        _websearch(_quote_colon_codes(item.websearch)), cast(_simple_query(item), String))]
    rows = await _search_read(select(_websearch(_quote_colon_codes(query)), *item_queries), session)
    if rows is None:
        return false()
    whole_query, *normalized = rows[0]
    indexed = list(batched(normalized, 2))
    # A single wanted term is the whole query: its own whole-word match below covers the former one.
    alone = len(items) == 1 and not items[0].negated and items[0].websearch == query.strip()
    matches = []
    position = 0
    for group in groups:
        known = list(zip(group, indexed[position:position + len(group)], strict=True))
        position += len(group)
        wanted = [(item, whole, simple) for item, (whole, simple) in known if not item.negated]
        # Stop words beside other terms are ignored; alone they can only match by their letters.
        required = [pair for pair in wanted if pair[1]] or wanted
        ways = [_wider_match(item, whole=whole, simple=simple) for item, whole, simple in required]
        if not ways or any(way is None for way in ways):
            continue
        # Exclusions retain their original scope and German whole-word meaning.
        excluded = [not_(_german_match(whole)) for item, (whole, _) in known if item.negated and whole]
        matches.append(and_(*ways, *excluded))
    if whole_query and not alone:
        matches.append(_german_match(whole_query))
    return or_(*matches) if matches else false()


def _attention():
    return or_(MailMessage.is_flagged.is_(True), MailInsight.deadline.is_not(None), MailInsight.needs_reply.is_(True))


async def unread_inbox_senders(account_ids: list[str], *, after: tuple[str, str] | None, limit: int) -> list[dict]:
    """Page verified inbox groups with unread mail. Compute coverage before applying the cursor."""
    address = func.lower(MailMessage.sender_address)
    partition = (MailMessage.account_id, address)
    recent = (MailMessage.is_read, MailMessage.internal_date.desc().nulls_last(), MailMessage.id.desc())
    ranked = (select(MailMessage.account_id, address.label("address"), MailMessage.id,
                     func.left(MailMessage.subject, 160).label("subject"), MailMessage.internal_date,
                     MailMessage.is_read, MailMessage.is_flagged, MailInsight.deadline, MailInsight.needs_reply,
                     MailInsight.id.is_(None).label("missing"), _attention().label("attention"),
                     func.row_number().over(partition_by=partition, order_by=recent).label("rank"),
                     func.row_number().over(partition_by=(*partition, _attention()), order_by=recent).label("priority_rank"))
              .join(MailAccount, MailAccount.id == MailMessage.account_id)
              .outerjoin(MailInsight, MailInsight.message_id == MailMessage.id)
              .where(MailAccount.is_active.is_(True), MailMessage.account_id.in_(account_ids),
                     MailMessage.folder == "INBOX", MailMessage.unverified_connector.is_(False)).subquery())
    r = ranked.c
    unread = r.is_read.is_(False)
    top = and_(unread, r.rank <= 3)
    groups = (select(r.account_id, r.address, func.count().label("total"),
                     func.count().filter(unread).label("unread"),
                     func.max(r.internal_date).filter(unread).label("newest"),
                     func.array_agg(aggregate_order_by(r.subject, r.rank)).filter(top).label("subjects"),
                     func.max(r.id).filter(r.rank == 1).label("newest_id"),
                     func.count().filter(r.is_flagged).label("flagged"),
                     func.count().filter(r.deadline.is_not(None)).label("deadlines"),
                     func.count().filter(r.needs_reply).label("needs_reply"),
                     func.count().filter(r.attention).label("attention"),
                     func.array_agg(aggregate_order_by(r.id, r.rank)).filter(and_(r.attention, r.priority_rank <= 10)).label("attention_ids"),
                     func.count().filter(and_(unread, r.missing)).label("missing_insights"))
              .group_by(r.account_id, r.address).having(func.bool_or(unread)).subquery())
    page = select(groups, func.count().over().label("sender_count"),
                  func.sum(groups.c.missing_insights).over().label("missing_count")).subquery()
    statement = select(page).order_by(page.c.account_id, page.c.address).limit(limit)
    if after is not None:
        statement = statement.where(tuple_(page.c.account_id, page.c.address) > after)
    async with get_session_maker()() as session:
        return [dict(row) for row in (await session.execute(statement)).mappings()]


@dataclass(frozen=True)
class ProposalSearchFilters:
    account_ids: list[str]
    folder: str
    query: str
    sender_address: str | None
    include_retired: bool
    is_read: bool | None = None
    is_flagged: bool | None = None

    sender_addresses: tuple[str, ...] | None = None
    created_before: datetime | None = None

    async def conditions(self, session: AsyncSession | None = None) -> list:
        """Every condition of the search. Resolving the text query takes one read (``_text_matches``),
        on the given session or else on a short one of its own."""
        found = list(self._conditions())
        if self.query:
            found.append(await _text_matches(self.query, session=session))
        return found

    def _conditions(self):
        yield MailMessage.folder.not_in(READ_ONLY_FOLDERS)
        yield _listed_folder(self.folder)
        yield MailMessage.account_id.in_(self.account_ids)
        yield MailMessage.unverified_connector.is_(False)
        yield exists(select(MailAccount.id).where(MailAccount.id == MailMessage.account_id, MailAccount.is_active.is_(True)))
        if not self.include_retired:
            yield MailMessage.folder != IMAP_RETIRED
        if self.sender_address is not None:
            yield func.lower(MailMessage.sender_address) == self.sender_address.lower()
        if self.sender_addresses is not None:
            address = func.lower(MailMessage.sender_address)
            yield address.in_(self.sender_addresses)
            # Protect the whole sender, even when the important mail itself misses the
            # text or unread filter. An unverified row cannot influence the selection.
            protected = (select(MailMessage.account_id, address)
                         .outerjoin(MailInsight, MailInsight.message_id == MailMessage.id)
                         .where(MailMessage.account_id.in_(self.account_ids), MailMessage.folder == "INBOX",
                                MailMessage.unverified_connector.is_(False), address.in_(self.sender_addresses),
                                _attention()).correlate(None))
            yield tuple_(MailMessage.account_id, address).not_in(protected)
        if self.created_before is not None:
            yield MailMessage.created_at <= self.created_before
        if self.is_read is not None:
            yield MailMessage.is_read.is_(self.is_read)
        if self.is_flagged is not None:
            yield MailMessage.is_flagged.is_(self.is_flagged)


async def proposal_sender_preview(filters: ProposalSearchFilters, *, limit: int) -> tuple[dict[str, int], list[MailMessage]]:
    """One snapshot for the selectable senders, their counts and the ordinary search sample."""
    matches = (select(MailMessage.id, func.lower(MailMessage.sender_address).label("address"))
               .where(*await filters.conditions()).cte())
    counts = select(matches.c.address, func.count().label("n")).group_by(matches.c.address).subquery()
    totals = select(func.jsonb_object_agg(counts.c.address, counts.c.n)).scalar_subquery()
    statement = (select(MailMessage, totals).join(matches, matches.c.id == MailMessage.id)
                 .options(load_only(MailMessage.id, MailMessage.account_id, MailMessage.subject, MailMessage.sender))
                 .order_by(MailMessage.internal_date.desc().nulls_last(), MailMessage.id.desc()).limit(limit))
    async with get_session_maker()() as session:
        rows = (await session.execute(statement)).all()
    return (rows[0][1] if rows else {}), [mail for mail, _ in rows]


async def proposal_search_preview(filters: ProposalSearchFilters, *, limit: int) -> tuple[int, list[MailMessage]]:
    """Count and sample the same index snapshot."""
    statement = (select(MailMessage, func.count().over())
                 .options(load_only(MailMessage.id, MailMessage.account_id, MailMessage.subject, MailMessage.sender))
                 .where(*await filters.conditions())
                 .order_by(MailMessage.internal_date.desc().nulls_last(), MailMessage.id.desc()).limit(limit))
    async with get_session_maker()() as session:
        rows = (await session.execute(statement)).all()
    return (rows[0][1] if rows else 0), [mail for mail, _ in rows]


async def proposal_search_ids(filters: ProposalSearchFilters, *, ids: Collection[str] | None = None,
                              session: AsyncSession | None = None) -> list[str]:
    """Freeze the candidates at confirmation, or recheck exact IDs before acting on them."""
    statement = select(MailMessage.id).where(*await filters.conditions(session)).order_by(MailMessage.id)
    if ids is not None:
        statement = statement.where(MailMessage.id.in_(ids))
    if session is not None:
        return list((await session.scalars(statement.with_for_update())).all())
    async with get_session_maker()() as session:
        return list((await session.scalars(statement)).all())


def _list_folder_key():
    return literal_column(LIST_FOLDER_SQL, String)


def _provider_label_scope():
    labels = _indexed_labels()
    return and_(
        _list_folder_key().in_(("INBOX", "ARCHIVE", "SENT")),
        MailMessage.unverified_connector.is_(False),
        ~labels.bool_op("?|")(cast(["TRASH", "SPAM", "DRAFT"], ARRAY(String))),
    )


async def navigation_unread(account_id: str, keys: Collection[str], *, labels: bool) -> list[tuple[list[str], int]]:
    """One indexed aggregate per account, grouped by the membership of each unread row."""
    if not keys:
        return []
    folder = _list_folder_key()
    membership = _indexed_labels() if labels else folder
    scope = (_provider_label_scope() & membership.bool_op("?|")(cast(list(keys), ARRAY(String)))
             if labels else folder.in_(keys))
    query = select(membership, func.count()).where(
        MailMessage.account_id == account_id, MailMessage.is_read.is_(False), scope,
    ).group_by(membership)
    async with get_session_maker()() as session:
        return [(value if labels else [value], count) for value, count in (await session.execute(query)).all()]


async def navigation_local_unread(account_ids: list[str]) -> tuple[dict[str, dict[str, int]], dict[str, int]]:
    """Built-in counts per account and installation-wide app folder counts."""
    folder = _list_folder_key()
    builtin = case({stored: public for stored, public in IMPORTED_FOLDERS.items()}, value=folder, else_=folder)
    scope = (MailMessage.account_id.in_(account_ids), MailMessage.is_read.is_(False))
    by_folder = select(MailMessage.account_id, builtin, func.count()).where(
        *scope, builtin.in_(("SENT", "ARCHIVE", "SPAM", "TRASH")),
    ).group_by(MailMessage.account_id, builtin)
    by_filing = select(literal(""), MailFiling.folder_id, func.count()).join(
        MailMessage, MailMessage.id == MailFiling.message_id,
    ).where(*scope, folder.in_(("INBOX", "ARCHIVE")), MailFiling.folder_id.is_not(None)).group_by(MailFiling.folder_id)
    accounts: dict[str, dict[str, int]] = {account_id: {} for account_id in account_ids}
    app: dict[str, int] = {}
    async with get_session_maker()() as session:
        for account, key, count in (await session.execute(by_folder.union_all(by_filing))).all():
            (accounts[account] if account else app)[key] = count
    return accounts, app


async def _page_statement(*, chat_only, folder, account_ids, unread_only, important_only, query, before,
                          limit, sender_address, date_from, date_to, include_archive=False, owner_view=False, provider_label_id=None):
    # Keep both index expressions literal so they also match under a generic prepared plan.
    date_key = literal_column(LIST_DATE_SQL, DateTime(timezone=True))
    folder_key = _list_folder_key()
    indexed = folder_key == ("ARCHIVE" if folder == IMAP_RETIRED else folder)
    # App classifications span the locally indexed inbox and archive; trash remains separate.
    if folder == "INBOX" and include_archive:
        indexed = folder_key.in_(("INBOX", "ARCHIVE"))
    if owner_view and not chat_only and folder in IMPORTED_FOLDERS.values():
        indexed = folder_key.in_((folder, "IMPORTED_" + folder))
    elif folder in READ_ONLY_FOLDERS:
        indexed = false()
    if provider_label_id is not None:
        indexed = _provider_label_scope() & _indexed_labels().bool_op("?")(provider_label_id)
    stmt = select(MailMessage).where(indexed)
    if folder == IMAP_RETIRED:
        stmt = stmt.where(MailMessage.folder == IMAP_RETIRED)
    if account_ids is not None:
        stmt = stmt.where(MailMessage.account_id.in_(account_ids))
    if chat_only:
        stmt = stmt.where(MailMessage.unverified_connector.is_(False))
    if unread_only:
        stmt = stmt.where(MailMessage.is_read.is_(False))
    if important_only:
        stmt = stmt.where(_important())
    if sender_address is not None:
        stmt = stmt.where(func.lower(MailMessage.sender_address) == sender_address.lower())
    if date_from is not None:
        stmt = stmt.where(MailMessage.internal_date >= date_from)
    if date_to is not None:
        stmt = stmt.where(MailMessage.internal_date <= date_to)
    if before is not None:
        stmt = stmt.where(tuple_(date_key, MailMessage.id) < tuple_(before[0] or LIST_DATE_EPOCH, before[1]))
    if query:
        stmt = stmt.where(await _text_matches(query))
    return stmt.order_by(date_key.desc(), MailMessage.id.desc()).limit(limit)


async def list_page(*, owner_view: bool = False, chat_only: bool = False, folder: str = "INBOX", account_ids: list[str] | None = None, unread_only: bool = False, important_only: bool = False, with_attachments: bool = False, query: str = "", before: tuple[datetime | None, str] | None = None, limit: int = 50, hide_filed: bool = False, app_folder_id: str | None = None, app_label_id: str | None = None, provider_label_id: str | None = None, sender_address: str | None = None, date_from: datetime | None = None, date_to: datetime | None = None) -> list[MailMessage]:
    stmt = await _page_statement(
        chat_only=chat_only, folder=folder, account_ids=account_ids, unread_only=unread_only,
        important_only=important_only, query=query, before=before, limit=limit, sender_address=sender_address,
        date_from=date_from, date_to=date_to, include_archive=bool(app_folder_id or app_label_id), owner_view=owner_view, provider_label_id=provider_label_id,
    )
    filing = select(MailFiling.message_id).where(MailFiling.message_id == MailMessage.id)
    if app_folder_id is not None:
        stmt = stmt.where(exists(filing.where(MailFiling.folder_id == app_folder_id)))
    elif hide_filed:
        stmt = stmt.where(~exists(filing.where(MailFiling.folder_id.is_not(None))))
    if app_label_id is not None:
        stmt = stmt.where(exists(select(MailLabelAssignment.message_id).where(
            MailLabelAssignment.message_id == MailMessage.id, MailLabelAssignment.label_id == app_label_id)))
    if with_attachments:
        stmt = stmt.where(MailMessage.has_attachments.is_(True))
    async with get_session_maker()() as session:
        return list((await session.execute(stmt)).scalars().all())


async def list_chat_page(*, account_ids: list[str], folder: str, unread_only: bool, important_only: bool,
                         query: str, before: tuple[datetime | None, str] | None, limit: int,
                         sender_address: str | None, date_from: datetime | None, date_to: datetime | None,
                         category: str | None, tag: str | None) -> list[tuple[MailMessage, MailClassification | None]]:
    """Read verified mail and its classification from the same statement."""
    stmt = await _page_statement(
        chat_only=True, folder=folder, account_ids=account_ids, unread_only=unread_only,
        important_only=important_only, query=query, before=before, limit=limit, sender_address=sender_address,
        date_from=date_from, date_to=date_to,
    )
    stmt = stmt.add_columns(MailClassification).join(
        MailClassification, MailClassification.message_id == MailMessage.id,
        isouter=category is None and tag is None,
    )
    if category is not None:
        stmt = stmt.where(MailClassification.category == category)
    if tag is not None:
        stmt = stmt.where(MailClassification.tags.contains([tag]))
    async with get_session_maker()() as session:
        return [(message, classification) for message, classification in await session.execute(stmt)]


async def list_chat_thread(message_id: str, account_ids: list[str], *, limit: int) -> list[MailMessage]:
    """Resolve a visible anchor and its account-local thread in the same read."""
    anchor = select(MailMessage.account_id, MailMessage.thread_id).where(
        matches_ids([message_id]), MailMessage.account_id.in_(account_ids),
        MailMessage.unverified_connector.is_(False), MailMessage.thread_id != "",
    ).subquery()
    stmt = select(MailMessage).join(anchor, and_(
        MailMessage.account_id == anchor.c.account_id, MailMessage.thread_id == anchor.c.thread_id,
    )).where(MailMessage.unverified_connector.is_(False), MailMessage.folder.not_in(READ_ONLY_FOLDERS)).order_by(
        MailMessage.internal_date.asc().nulls_last(), MailMessage.id.asc(),
    ).limit(limit)
    async with get_session_maker()() as session:
        return list((await session.scalars(stmt)).all())


async def count_unread(*, chat_only: bool = False, folder: str = "INBOX", account_ids: list[str] | None = None) -> dict[str, int]:
    """Unread mail per account. Mail filed into an app folder is still inbox mail and counts."""
    if folder == "SENT":
        return {}
    async with get_session_maker()() as session:
        query = select(MailMessage.account_id, func.count()).where(_listed_folder(folder), MailMessage.is_read.is_(False))
        if account_ids is not None:
            query = query.where(MailMessage.account_id.in_(account_ids))
        if chat_only:
            query = query.where(MailMessage.unverified_connector.is_(False))
        rows = await session.execute(query.group_by(MailMessage.account_id))
        return dict(rows.all())


async def set_state(message_id: str, *, session: AsyncSession | None = None, folder: str | None = None, is_read: bool | None = None, is_flagged: bool | None = None, provider_uid: str | None = None, imap_uidvalidity: str | None = None, labels_json: str | None = None, connector_labels: bool = False) -> MailMessage | None:
    async with _writer(session) as session:
        row = await get_message(message_id, session, local_spam=True)
        if row is None:
            return None
        if connector_labels and labels_json is None:
            labels_json = _connector_labels(row.labels_json, folder=folder, is_read=is_read, is_flagged=is_flagged)
        for name, value in (("folder", folder), ("is_read", is_read), ("is_flagged", is_flagged), ("provider_uid", provider_uid),
                            ("imap_uidvalidity", imap_uidvalidity), ("labels_json", labels_json)):
            if value is not None:
                setattr(row, name, value)
        return row


async def publish_flag(message: MailMessage, updates: dict) -> None:
    """Publish a confirmed flag change and discard a poll that may still carry the old flag."""
    async with get_session_maker().begin() as session:
        await mail_sync_state.fence_folder_change(session, message.account_id)
        await set_state(message.id, session=session, **updates)


def _imap_alias_mail(aliases: Collection[str]):
    # Inbox disappearance markers belong to the local archive view and have no archive mailbox.
    return and_(MailMessage.folder.in_(set(IMAP_FOLDER_ALIASES).intersection(aliases)), or_(
        MailMessage.folder != "ARCHIVE", and_(~MailMessage.provider_uid.startswith("inbox:"),
                                               ~MailMessage.provider_uid.startswith("retired:")),
    ))


async def rename_provider_folder_key(
    account_id: str, old_key: str, new_key: str, *, session: AsyncSession | None = None,
    imap_aliases: Collection[str] = (),
) -> int:
    """Move the indexed keys for a renamed mailbox, including its IMAP aliases when used."""
    folder_match = MailMessage.folder == old_key
    if imap_aliases:
        folder_match = or_(folder_match, _imap_alias_mail(imap_aliases))
    account_match = MailMessage.account_id == account_id
    async with _writer(session) as session:
        await mail_sync_state.fence_folder_change(session, account_id)
        if imap_aliases:
            candidates = or_(folder_match, MailMessage.folder == new_key)
            collisions = select(MailMessage.provider_uid).where(account_match, candidates).group_by(
                MailMessage.provider_uid).having(func.count() > 1)
            copies = await session.scalars(select(MailMessage).where(
                account_match, candidates, MailMessage.provider_uid.in_(collisions),
            ).order_by(MailMessage.id).with_for_update())
            # A UID collision alone cannot prove identity across keys that may once have
            # mapped to different mailboxes. Keep the extra rows as read-only references.
            kept = {}
            for row in sorted(copies, key=lambda row: (row.folder != new_key, row.folder != old_key)):
                keep = kept.setdefault(row.provider_uid, row)
                if keep is not row:
                    await _merge_copy(session, keep, row, verified=False)
            await session.flush()
        return (await session.execute(update(MailMessage).where(account_match, folder_match)
                                      .values(folder=new_key))).rowcount


async def delete_duplicate(account_id: str, folder: str, provider_uid: str, *, keep_id: str, rfc_message_id: str) -> bool:
    """Remove only a sync copy of the same identified message, never another mail."""
    if not rfc_message_id:
        return False
    async with get_session_maker().begin() as session:
        rows = (await session.scalars(select(MailMessage).where(
            MailMessage.account_id == account_id,
            or_(MailMessage.id == keep_id, and_(
                MailMessage.folder == folder, MailMessage.provider_uid == provider_uid,
                MailMessage.rfc_message_id == rfc_message_id,
            )),
        ).order_by(MailMessage.id).with_for_update())).all()
        keep = next((row for row in rows if row.id == keep_id), None)
        duplicate = next((row for row in rows if row.id != keep_id), None)
        if keep is None or duplicate is None:
            return False
        await _merge_copy(session, keep, duplicate, verified=True, redirect=False)
        return True


async def count_newsletter_senders(*, chat_only: bool = False, account_ids: list[str] | None = None) -> int:
    """Count inbox account/sender pairs from stored headers and connector promotions."""
    sender = (MailMessage.account_id, MailMessage.sender_address)
    # Keep the fixed predicates literal so a generic Postgres plan can use the partial index.
    inbox = select(*sender).where(MailMessage.folder == literal("INBOX", literal_execute=True),
                                  MailMessage.sender_address != literal("", literal_execute=True))
    if account_ids is not None:
        inbox = inbox.where(MailMessage.account_id.in_(account_ids))
    if chat_only:
        inbox = inbox.where(MailMessage.unverified_connector.is_(False))
    with_header = inbox.where(MailMessage.list_unsubscribe != literal("", literal_execute=True))

    # The promotions fallback only uses the newest visible inbox mail of each connector sender.
    date_key = func.coalesce(MailMessage.internal_date, datetime(1970, 1, 1, tzinfo=UTC))
    newest = (inbox.add_columns(MailMessage.labels_json)
              .join(MailAccount, MailAccount.id == MailMessage.account_id)
              .where(MailAccount.auth_type == "mistral_connector")
              .ext(distinct_on(*sender)).order_by(*sender, date_key.desc(), MailMessage.id.desc())
              .subquery())
    raw = newest.c.labels_json
    # Legacy labels are stored as text and may not be valid JSON.
    labels = case((func.pg_input_is_valid(raw, "jsonb"), cast(raw, JSONB)))
    promotions = select(newest.c.account_id, newest.c.sender_address).where(labels.contains(["CATEGORY_PROMOTIONS"]))
    senders = with_header.union(promotions).subquery()
    async with get_session_maker()() as session:
        return (await session.execute(select(func.count()).select_from(senders))).scalar_one()


async def newsletter_senders(*, chat_only: bool = False, account_ids: list[str] | None = None,
                             sender_address: str | None = None,
                             sender_keys: Collection[tuple[str, str]] | None = None) -> list[NewsletterRow]:
    partition = (MailMessage.account_id, MailMessage.sender_address)
    date_key = func.coalesce(MailMessage.internal_date, datetime(1970, 1, 1, tzinfo=UTC))
    ranked = select(
        MailMessage.account_id, MailMessage.sender_address, MailMessage.sender,
        func.count().over(partition_by=partition).label("total"),
        func.count().filter(MailMessage.is_read.is_(False)).over(partition_by=partition).label("unread"),
        func.max(MailMessage.internal_date).filter(MailMessage.is_read.is_(True)).over(partition_by=partition).label("last_read_at"),
        MailMessage.list_unsubscribe, MailMessage.list_unsubscribe_post, MailMessage.labels_json,
        MailMessage.id, MailMessage.provider_uid, MailMessage.folder,
        func.row_number().over(partition_by=partition, order_by=(date_key.desc(), MailMessage.id.desc())).label("rank"),
        # Ranks mail with and without the header separately, so headerless mail does not use up the fallback cap.
        func.row_number().over(partition_by=(*partition, MailMessage.list_unsubscribe != ""),
                               order_by=(date_key.desc(), MailMessage.id.desc())).label("header_rank"),
    ).where(MailMessage.folder == "INBOX", MailMessage.sender_address != "")
    if account_ids is not None:
        ranked = ranked.where(MailMessage.account_id.in_(account_ids))
    if sender_address is not None:
        ranked = ranked.where(MailMessage.sender_address == sender_address)
    if sender_keys is not None:
        ranked = ranked.where(tuple_(*partition).in_(sender_keys))
    if chat_only:
        ranked = ranked.where(MailMessage.unverified_connector.is_(False))
    ranked = ranked.subquery()
    older = (ranked.c.rank > 1) & (ranked.c.header_rank <= NEWSLETTER_FALLBACK_MAILS) & (ranked.c.list_unsubscribe != "")
    stmt = select(ranked.c.account_id, ranked.c.sender_address, ranked.c.sender, ranked.c.total, ranked.c.unread, ranked.c.last_read_at, ranked.c.list_unsubscribe, ranked.c.list_unsubscribe_post, ranked.c.labels_json, ranked.c.id, ranked.c.provider_uid, ranked.c.folder, ranked.c.rank).where((ranked.c.rank == 1) | older).order_by(ranked.c.total.desc(), ranked.c.sender_address, ranked.c.account_id, ranked.c.rank)
    async with get_session_maker()() as session:
        found = (await session.execute(stmt)).all()
    rows: list[NewsletterRow] = []
    by_sender: dict[tuple[str, str], list[tuple[tuple[str, str], tuple[str, str, str]]]] = {}
    for *values, message_id, provider_uid, folder, rank in found:
        if rank == 1:
            rows.append(NewsletterRow(*values))
            by_sender[(values[0], values[1])] = []
        else:
            by_sender[(values[0], values[1])].append(((values[6], values[7]), (message_id, provider_uid, folder)))
    for row in rows:
        pairs = by_sender[(row.account_id, row.sender_address)]
        row.older_headers = tuple(pair[0] for pair in pairs)
        row.older_mails = tuple(pair[1] for pair in pairs)
    return rows


async def newest_inbox_from_sender(account_id: str, sender_address: str, *, chat_only: bool = False) -> MailMessage | None:
    """The sender's newest inbox mail with the same ordering as ``newsletter_senders``' rank 1,
    so the message whose headers produced the unsubscribe route is the one that gets checked."""
    date_key = func.coalesce(MailMessage.internal_date, datetime(1970, 1, 1, tzinfo=UTC))
    stmt = select(MailMessage).where(
        MailMessage.account_id == account_id,
        MailMessage.sender_address == sender_address.lower(),
        MailMessage.folder == "INBOX",
    ).order_by(date_key.desc(), MailMessage.id.desc()).limit(1)
    if chat_only:
        stmt = stmt.where(MailMessage.unverified_connector.is_(False))
    async with get_session_maker()() as session:
        return await session.scalar(stmt)


async def newest_unsubscribe_mails(account_id: str, *, after_sender: str, limit: int) -> list[MailMessage]:
    """Newest eligible inbox mail per sender, retaining only mails with both headers."""
    date_key = func.coalesce(MailMessage.internal_date, datetime(1970, 1, 1, tzinfo=UTC))
    newest = select(MailMessage.id).where(
        MailMessage.account_id == account_id, MailMessage.folder == "INBOX",
        MailMessage.sender_address > after_sender, MailMessage.unverified_connector.is_(False),
    ).ext(distinct_on(MailMessage.sender_address)).order_by(
        MailMessage.sender_address, date_key.desc(), MailMessage.id.desc(),
    ).subquery()
    stmt = select(MailMessage).join(newest, newest.c.id == MailMessage.id).where(
        MailMessage.list_unsubscribe != "", MailMessage.list_unsubscribe_post != "",
    ).options(load_only(
        MailMessage.id, MailMessage.account_id, MailMessage.folder, MailMessage.provider_uid,
        MailMessage.imap_uidvalidity, MailMessage.rfc_message_id, MailMessage.sender_address, MailMessage.list_unsubscribe,
        MailMessage.list_unsubscribe_post,
    )).order_by(MailMessage.sender_address).limit(limit)
    async with get_session_maker()() as session:
        return list((await session.scalars(stmt)).all())


async def message_ids_from_sender(account_id: str, sender_address: str, *, folder: str = "INBOX") -> list[str]:
    async with get_session_maker()() as session:
        return list((await session.execute(select(MailMessage.id).where(MailMessage.account_id == account_id, MailMessage.sender_address == sender_address.lower(), MailMessage.folder == folder, MailMessage.folder.not_in(READ_ONLY_FOLDERS), MailMessage.unverified_connector.is_(False)))).scalars().all())


async def unread_without_insight(*, since: datetime, limit: int, exclude_account_ids: Collection[str] = (),
                                 account_id: str | None = None, verified_ids: Collection[str] | None = None) -> list[MailMessage]:
    """Unread mail without an insight; what the "important mail" notification waits for comes first.

    ``since`` bounds ordinary mail by its date, which is the sender's ``Date`` header for IMAP. A
    candidate of the notification is read whatever that date says: its marker holds the provider's
    delivery time, and a late delivery carries an old date or none at all.
    """
    candidate = MailMessage.important_candidate_at.is_not(None)
    stmt = select(MailMessage).where(MailMessage.backfilled.is_(False), MailMessage.folder.not_in(("SENT", *READ_ONLY_FOLDERS)), MailMessage.is_read.is_(False), or_(MailMessage.internal_date >= since, candidate), ~exists(select(MailInsight.id).where(MailInsight.message_id == MailMessage.id)))
    if account_id is not None:
        stmt = stmt.where(MailMessage.account_id == account_id)
    if verified_ids is not None:
        stmt = stmt.where(matches_ids(verified_ids), MailMessage.unverified_connector.is_(False))
    if exclude_account_ids:
        stmt = stmt.where(MailMessage.account_id.not_in(list(exclude_account_ids)))
    stmt = stmt.order_by(candidate.desc(), MailMessage.internal_date.desc().nulls_last()).limit(limit)
    async with get_session_maker()() as session:
        return list((await session.execute(stmt)).scalars().all())


@asynccontextmanager
async def writing(*, account_id: str | None = None):
    """One transaction for a caller that stores several rows and the job for them together."""
    async with get_session_maker().begin() as session:
        if account_id is not None:
            await mail_account.lock_for_write(session, account_id)
        yield session


@asynccontextmanager
async def savepoint(session: AsyncSession):
    """Everything the block writes is taken back when it raises; the caller's transaction goes on.

    The sync applies a page inside one. A page moves stored rows before it writes its mails, so a
    page with a mail the database refuses is taken back and applied again without that mail.
    """
    # What is pending so far is not the block's: a failure there must not be taken for one of its own.
    await session.flush()
    async with session.begin_nested():
        yield


async def known_uids(account_id: str, folder: str, *, verified_only: bool = False, session: AsyncSession | None = None,
                     candidates: Collection[str] | None = None) -> dict[str, str]:
    query = select(MailMessage.provider_uid, MailMessage.id).where(MailMessage.account_id == account_id, MailMessage.folder == folder)
    if candidates is not None:
        query = query.where(MailMessage.provider_uid == any_(bindparam("uids", list(candidates), type_=ARRAY(String))))
    if verified_only:
        query = query.where(MailMessage.unverified_connector.is_(False))
    async with (nullcontext(session) if session is not None else get_session_maker()()) as session:
        return dict((await session.execute(query)).all())


async def inbox_only_connector_deliveries(
    session: AsyncSession, account_id: str, uids: set[str],
) -> list[tuple[str, str, str]]:
    """Find held-back deliveries that cannot be rediscovered by the Trash rotation."""
    trash = aliased(MailMessage)
    stmt = select(MailMessage.id, MailMessage.thread_id, MailMessage.provider_uid).where(
        MailMessage.account_id == account_id, MailMessage.folder == "INBOX",
        MailMessage.unverified_connector.is_(False), MailMessage.provider_uid.in_(uids),
        MailMessage.thread_id != "",
        ~exists(select(trash.id).where(trash.account_id == account_id, trash.folder == "TRASH",
                                      trash.provider_uid == MailMessage.provider_uid)),
    )
    return [(message_id, thread_id, uid) for message_id, thread_id, uid in (await session.execute(stmt)).all()]


async def rebuild_imap_uids(session: AsyncSession, account_id: str, candidates: set[str], generation: str) -> set[str]:
    """Keep a UID only when its mailbox generation is known to match."""
    if not candidates:
        return set()
    cursor = await session.scalar(select(MailSyncState.cursor).where(MailSyncState.account_id == account_id))
    legacy_same_generation = (cursor or '').partition(':')[0] == generation
    valid = MailMessage.imap_uidvalidity == generation
    if legacy_same_generation:
        valid = or_(valid, MailMessage.imap_uidvalidity.is_(None))
    rows = await session.scalars(select(MailMessage.provider_uid).where(
        MailMessage.account_id == account_id, MailMessage.folder == 'INBOX',
        MailMessage.provider_uid.in_(candidates), valid))
    return set(rows.all())


async def imap_generation_reset(session: AsyncSession, account_id: str, generation: str) -> bool:
    """A prior mailbox generation cannot identify deliveries in a new generation."""
    cursor = await session.scalar(select(MailSyncState.cursor).where(MailSyncState.account_id == account_id))
    return bool(cursor) and cursor.partition(':')[0] != generation


async def _restrict(session: AsyncSession, row: MailMessage, folder: str) -> None:
    """A provider move can also affect a previously indexed, actionable delivery."""
    row.folder = folder
    row.backfilled = True
    row.important_candidate_at = row.important_batch = row.important_waiting_since = None
    await _drop_insight(session, row.id)


async def reconcile_label_folders(session: AsyncSession, account_id: str, inbox: set[str], archived: set[str],
                                  *, verified: bool, restored: set[str], trashed: set[str], spam: set[str] | None = None) -> tuple[set[str], dict[str, str]]:
    """A label provider's UID follows the message. Only a point read can restore a trashed UID."""
    native = spam is not None
    if not inbox and not archived:
        return set(), {}
    rows = (await session.scalars(select(MailMessage).where(
        MailMessage.account_id == account_id, MailMessage.provider_uid.in_(inbox | archived),
        or_(MailMessage.folder.in_(("INBOX", "ARCHIVE", "TRASH")),
            MailMessage.folder.in_(tuple(IMPORTED_FOLDERS)) if native else false(),
            # A loaded sent mail follows its message to the inbox or to the trash.
            and_(MailMessage.folder == "SENT", MailMessage.provider_uid.in_(inbox | trashed | (spam or set()))),
            # A point read can bring a stored spam mail back without fetching its body.
            and_(MailMessage.folder == "SPAM", MailMessage.provider_uid.in_(inbox & restored))),
    ).order_by(MailMessage.id).with_for_update())).all()
    by_uid: dict[str, dict[str, MailMessage]] = {}
    for row in rows:
        by_uid.setdefault(row.provider_uid, {})[row.folder] = row
    moves = []
    blocked = set()
    restored_ids = {}
    for uid, copies in by_uid.items():
        target = "TRASH" if uid in trashed else "ARCHIVE" if uid in archived else "INBOX"
        if native and "TRASH" not in copies:
            imported = [row for key, row in copies.items() if key in IMPORTED_FOLDERS]
            if uid in trashed or uid in (spam or set()):
                destination = "IMPORTED_TRASH" if uid in trashed else "IMPORTED_SPAM"
                keep = copies.get(destination) or next(iter(copies.values()))
                await _delete_rows(session, [row.id for row in copies.values() if row is not keep])
                if keep.folder != destination:
                    await _restrict(session, keep, destination)
                continue
            if imported:
                if uid in inbox and len(copies) == 1:
                    moves.append((imported[0], "INBOX"))
                    restored_ids[uid] = imported[0].id
                    continue
                # A removal alone proves no other destination. The history check
                # resolves it, without exposing this row in the archive.
                if uid not in inbox:
                    continue
                await _delete_rows(session, [row.id for row in imported])
                copies = {key: row for key, row in copies.items() if key not in IMPORTED_FOLDERS}
        active = copies.get("INBOX")
        stored = copies.get("ARCHIVE") or copies.get("SENT")
        if trash := copies.get("TRASH"):
            keep = next((row for row in copies.values() if not row.unverified_connector), trash) if trash.unverified_connector else trash
            if uid in inbox and uid in restored:
                target = "INBOX"
            else:
                target = "TRASH"
                blocked.add(uid)
            for other in copies.values():
                if other is not keep:
                    await _merge_copy(session, keep, other, verified=verified)
        elif active is not None and stored is not None:
            # Retain the active inbox identity. An unverified copy cannot displace a
            # verified archive when the only new evidence is that the UID left the inbox.
            keep_archive = active.unverified_connector and not stored.unverified_connector
            keep, duplicate = (stored, active) if keep_archive else (active, stored)
            await _merge_copy(session, keep, duplicate, verified=verified)
        else:
            keep = active or stored or copies["SPAM"]
        if trash is None and (local_spam := copies.get("SPAM")) is not None and local_spam is not keep:
            await _merge_copy(session, keep, local_spam, verified=verified)
        if uid in restored and target == "INBOX":
            restored_ids[uid] = keep.id
        if keep.folder != target:
            moves.append((keep, target))
    await session.flush()
    for row, target in moves:
        row.folder = target
        row.labels_json = _connector_labels(row.labels_json, folder=target)
    await session.flush()
    return blocked, restored_ids


async def _merge_copy(session, keep: MailMessage, duplicate: MailMessage, *, verified: bool, redirect: bool = True) -> None:
    await session.execute(select(MailMessage.id).where(
        MailMessage.id.in_([keep.id, duplicate.id])).order_by(MailMessage.id).with_for_update())
    if verified and not keep.unverified_connector and not duplicate.unverified_connector:
        await mail_rule_run.merge_verified(session, keep.id, duplicate.id)
        filing = await session.get(MailFiling, duplicate.id)
        if filing is not None:
            stmt = insert(MailFiling).values(message_id=keep.id, folder_id=filing.folder_id)
            await session.execute(stmt.on_conflict_do_nothing())
        labels = (await session.scalars(select(MailLabelAssignment.label_id).where(
            MailLabelAssignment.message_id == duplicate.id))).all()
        for label_id in labels:
            stmt = insert(MailLabelAssignment).values(message_id=keep.id, label_id=label_id)
            await session.execute(stmt.on_conflict_do_nothing())
        if redirect:
            keep.connector_alias_ids = sorted(set(keep.connector_alias_ids + duplicate.connector_alias_ids + [duplicate.id]))
            await session.execute(update(MailAction).where(MailAction.account_id == keep.account_id,
                MailAction.message_id == duplicate.id).values(message_id=keep.id))
    else:
        await mail_reference_snapshot.preserve(session, duplicate)
    await session.execute(delete(MailFiling).where(MailFiling.message_id == duplicate.id))
    await session.execute(delete(MailLabelAssignment).where(MailLabelAssignment.message_id == duplicate.id))
    await session.execute(delete(MailInsight).where(MailInsight.message_id == duplicate.id))
    await mail_classification.delete_for_messages(session, [duplicate.id])
    await mail_unsubscribe_verdict.delete_for_messages(session, [duplicate.id])
    await session.delete(duplicate)


async def _legacy_conflicts(session, account_id: str, stmt):
    """Bound point reads and rotate past ambiguous pairs on later polls."""
    size = 25
    rows = (await session.execute(stmt.limit(size + 1))).all()
    if len(rows) <= size:
        return rows
    total = await session.scalar(select(func.count()).select_from(stmt.order_by(None).subquery()))
    generation = await session.scalar(select(MailSyncState.connector_generation).where(MailSyncState.account_id == account_id))
    page = ((generation or 1) - 1) % max(1, (total + size - 1) // size)
    return (await session.execute(stmt.offset(page * size).limit(size))).all() if page else rows[:size]


async def trash_conflicts(account_id: str, inbox: Collection[str], moved_out: Collection[str], *, check_unlisted: bool = False) -> dict[str, str]:
    """Also repair existing duplicates that no longer occur in search or history."""
    other = aliased(MailMessage)
    candidates_query = select(MailMessage.provider_uid, MailMessage.thread_id).where(
        MailMessage.account_id == account_id, MailMessage.folder == "TRASH").order_by(MailMessage.provider_uid)
    if not check_unlisted:
        candidates_query = candidates_query.where(exists(select(other.id).where(other.account_id == account_id,
            other.folder == "INBOX", other.provider_uid == MailMessage.provider_uid)))
    trash_action = exists(select(MailAction.id).where(MailAction.message_id == MailMessage.id,
        or_(MailAction.kind == "trash", and_(MailAction.kind == "restore",
            cast(MailAction.previous_json, JSONB)["folder"].astext == "TRASH"))))
    async with get_session_maker()() as session:
        candidates = dict(await _legacy_conflicts(session, account_id, candidates_query))
        if not inbox and not moved_out:
            return candidates
        rows = await session.execute(select(MailMessage.provider_uid, MailMessage.thread_id).where(
            MailMessage.account_id == account_id, or_(
                and_(MailMessage.folder == "TRASH", MailMessage.provider_uid.in_(inbox)),
                and_(MailMessage.folder == "INBOX", MailMessage.provider_uid.in_(moved_out), trash_action))))
        candidates.update(rows.all())
        return candidates


async def trash_origins(account_id: str, uids: Collection[str], *, check_existing: bool = False, imap_validity: str | None = None) -> dict[str, str | None]:
    """A legacy IMAP UID can prompt a point read; only a bound generation identifies the old row."""
    if not uids and not check_existing:
        return {}
    previous = cast(MailAction.previous_json, JSONB)
    recorded = func.coalesce(MailAction.inbox_source_uid, previous["trash_inbox_uid"].astext)
    source = func.coalesce(recorded, previous["provider_uid"].astext)
    stmt = select(source, MailMessage.id).join_from(MailAction, MailMessage, MailAction.message_id == MailMessage.id).where(
        MailAction.account_id == account_id, MailMessage.account_id == account_id,
        or_(recorded.is_not(None), and_(MailAction.kind == "trash", previous["folder"].astext == "INBOX")),
        or_(MailMessage.folder != "INBOX", MailMessage.provider_uid != source))
    if imap_validity is not None:
        validity = func.coalesce(MailAction.imap_source_uidvalidity, previous["imap_source_uidvalidity"].astext)
        stmt = stmt.with_only_columns(source, case((validity == imap_validity, MailMessage.id))).where(
            or_(validity.is_(None), validity == imap_validity))
    async with get_session_maker()() as session:
        found = {}
        if check_existing:
            other = aliased(MailMessage)
            existing = stmt.join(other, and_(other.account_id == account_id, other.folder == "INBOX",
                                              other.provider_uid == source, other.id != MailMessage.id))
            found.update(await _legacy_conflicts(session, account_id, existing.distinct().order_by(source)))
        if uids:
            for uid, original in await session.execute(stmt.where(source.in_(uids))):
                if original is not None or uid not in found:
                    found[uid] = original
        return found


def imap_archive_uid(validity: str, uid: str) -> str:
    return f"inbox:{validity}:{uid}"


async def apply_imap_hidden(session: AsyncSession, account_id: str, validity: str, hidden: dict[str, str], retired: dict[str, str]) -> None:
    for uid, local_id in hidden.items():
        await session.execute(update(MailMessage).where(MailMessage.id == local_id, MailMessage.account_id == account_id,
            MailMessage.folder.in_(("INBOX", "ARCHIVE", IMAP_RETIRED)), MailMessage.provider_uid.in_((uid, imap_archive_uid(validity, uid)))
        ).values(folder="IMAP_DELETED", provider_uid=f"{validity}:{uid}", imap_uidvalidity=validity))
    for qualified, local_id in retired.items():
        generation, _, uid = qualified.partition(":")
        # An expunge observed in this generation still identifies the delivery of a pending move.
        key = imap_archive_uid(validity, uid) if generation == validity and uid else f"retired:{local_id}"
        result = await session.execute(update(MailMessage).where(MailMessage.id == local_id, MailMessage.account_id == account_id,
            MailMessage.folder == "IMAP_DELETED", MailMessage.provider_uid == qualified
        ).values(folder=IMAP_RETIRED, provider_uid=key))
        if result.rowcount:
            await absorb_loaded_copies(session, local_id)


async def restore_imap_flagged(session: AsyncSession, account_id: str, uid: str, local_id: str, validity: str) -> bool:
    """Reuse the exact row archived by a reversible IMAP flag in this UIDVALIDITY."""
    result = await session.execute(update(MailMessage).where(MailMessage.id == local_id, MailMessage.account_id == account_id,
        or_(and_(MailMessage.folder == "IMAP_DELETED", MailMessage.provider_uid == f"{validity}:{uid}"),
            and_(MailMessage.folder.in_(("ARCHIVE", IMAP_RETIRED)), MailMessage.provider_uid.in_((uid, imap_archive_uid(validity, uid))))),
        or_(MailMessage.imap_uidvalidity.is_(None), MailMessage.imap_uidvalidity == validity)
    ).values(folder="INBOX", provider_uid=uid, imap_uidvalidity=validity))
    return bool(result.rowcount)


async def imap_inbox_moves_in_generation(session: AsyncSession, account_id: str, validity: str) -> dict[str, str]:
    """A move into this generation can commit before the first poll of its new UIDVALIDITY."""
    rows = await session.execute(select(MailMessage.provider_uid, MailMessage.id).where(MailMessage.account_id == account_id,
        MailMessage.folder == "INBOX", MailMessage.imap_uidvalidity == validity,
        exists(select(MailAction.id).where(MailAction.account_id == account_id, MailAction.message_id == MailMessage.id,
            MailAction.kind.in_(("trash", "restore", "move"))))))
    return dict(rows.all())


async def reconcile_native_trash(session: AsyncSession, account_id: str, uid: str, original: str,
                                 *, in_inbox: bool, graph: bool, imap_validity: str | None) -> bool:
    keep = await session.get(MailMessage, original)
    if keep is None or keep.account_id != account_id:
        return False
    if in_inbox and (not graph or keep.folder == "INBOX"):
        return True
    duplicate = await session.scalar(select(MailMessage).where(MailMessage.account_id == account_id,
        MailMessage.provider_uid == uid, MailMessage.folder == "INBOX", MailMessage.id != keep.id))
    if duplicate:
        if not graph and (duplicate.imap_uidvalidity != imap_validity or not keep.rfc_message_id
                          or duplicate.rfc_message_id != keep.rfc_message_id):
            return False
        # Only Graph proves identity across folders. Preserve an old IMAP reference
        # as read-only: another UIDVALIDITY may have reused its numeric source UID.
        await _merge_copy(session, keep, duplicate, verified=graph)
        await session.flush()
    if in_inbox:
        keep.provider_uid, keep.folder = uid, "INBOX"
        await session.flush()
    return True


async def _imap_restore_state(session: AsyncSession, source: MailMessage, keep: MailMessage, updates: dict) -> dict:
    """Reconcile the confirmed destination against the latest poll under the account lock."""
    uid, generation = updates["provider_uid"], updates["imap_uidvalidity"]
    qualified = f"{generation}:{uid}"
    cursor = await session.scalar(select(MailSyncState.cursor).where(MailSyncState.account_id == source.account_id))
    rows = (await session.scalars(select(MailMessage).where(MailMessage.account_id == source.account_id, or_(
        and_(MailMessage.folder == "INBOX", MailMessage.provider_uid == uid),
        and_(MailMessage.folder == "IMAP_DELETED", MailMessage.provider_uid == qualified),
        and_(MailMessage.folder == IMAP_RETIRED, MailMessage.provider_uid == imap_archive_uid(generation, uid)),
    )).order_by(MailMessage.id).with_for_update())).all()
    # RFC 9051 §2.3.1.1: a reset that invalidates previous UIDs increases UIDVALIDITY.
    generations = [(cursor or "").partition(":")[0], *(row.imap_uidvalidity for row in rows)]
    if any(value and value.isdigit() and int(value) > int(generation) for value in generations):
        if (keep.folder, keep.provider_uid) == (source.folder, source.provider_uid):
            return {"folder": IMAP_RETIRED, "provider_uid": f"retired:{keep.id}", "imap_uidvalidity": generation}
        return {"folder": keep.folder, "provider_uid": keep.provider_uid}

    for row in rows:
        if row.imap_uidvalidity != generation or row.rfc_message_id != source.rfc_message_id:
            if row.id != keep.id:
                row.folder, row.provider_uid = IMAP_RETIRED, f"retired:{row.id}"
            continue
        # The poll can already have seen flags or an expunge for this exact destination.
        # An expunged UID cannot reappear in the same generation.
        if updates["folder"] == "INBOX" or row.folder == IMAP_RETIRED:
            updates.update(folder=row.folder, provider_uid=row.provider_uid, is_read=row.is_read, is_flagged=row.is_flagged)
        if row.id != keep.id:
            await _merge_copy(session, keep, row, verified=True)
    return updates


async def commit_trash_move(
    message: MailMessage, updates: dict, *, action: MailAction | None = None,
    undo_id: str | None = None, sync_session: AsyncSession | None = None,
) -> None:
    """Publish the confirmed move under the action fence or an already fenced sync."""
    async with _writer(sync_session) as session:
        if sync_session is None:
            account = await mail_sync_state.fence_folder_change(session, message.account_id)
        else:
            account = await session.get(MailAccount, message.account_id)
            if account is None:
                raise mail_sync_state.StaleMailSync
        stable_uid = account.auth_type == "mistral_connector" or account.provider == "google"
        updates = updates.copy()
        validity = updates.pop("imap_source_uidvalidity", None)
        left_inbox = message.folder == "INBOX" and updates["folder"] != "INBOX"
        if left_inbox and not stable_uid and account.provider in ("microsoft", "imap"):
            record = await session.get(MailAction, undo_id) if undo_id else action
            if record is None:
                raise LookupError("Folder move has no action record")
            record.inbox_source_uid = message.provider_uid
            record.imap_source_uidvalidity = validity
        keep = await get_message(message.id, session, owner_view=True)
        if keep is None:
            if account.auth_type == "mistral_connector":
                raise LookupError("Connector message identity changed during move")
            # A native full rebuild can remove this row between dispatch and success.
            # Carry its public ID and undo history into the confirmed destination.
            keep = MailMessage(**message.model_dump(exclude={
                "search_tsv", "search_words", "search_parts", "search_terms",
                "search_body_words", "search_body_parts", "search_json_values",
            }))
            # HTML is deferred on the dispatched row; reread it after an inbox restore.
            keep.body_html, keep.html_status, keep.html_version = None, "pending", 0
        if account.provider == "imap" and updates["folder"] == "INBOX" and updates.get("imap_uidvalidity"):
            updates = await _imap_restore_state(session, message, keep, updates)
        else:
            target_uid = updates.get("provider_uid", message.provider_uid)
            if stable_uid:
                match = MailMessage.provider_uid == message.provider_uid
            else:
                destinations = [updates["folder"]]
                if updates["folder"] == "TRASH":
                    destinations.append("IMPORTED_TRASH")
                match = and_(MailMessage.folder.in_(destinations), MailMessage.provider_uid == target_uid)
                if account.provider == "microsoft":
                    match = or_(match, MailMessage.provider_uid == message.provider_uid)
                elif left_inbox and validity:
                    cursor = await session.scalar(select(MailSyncState.cursor).where(MailSyncState.account_id == account.id))
                    same_generation = or_(MailMessage.imap_uidvalidity == validity, and_(MailMessage.imap_uidvalidity.is_(None),
                                          (cursor or "").partition(":")[0] == validity))
                    match = or_(match, and_(MailMessage.folder == "INBOX", MailMessage.provider_uid == message.provider_uid,
                                            MailMessage.rfc_message_id == message.rfc_message_id, same_generation))
            copies = await session.scalars(select(MailMessage).where(MailMessage.account_id == account.id,
                MailMessage.id != keep.id, match).order_by(MailMessage.id).with_for_update())
            for other in copies:
                if account.provider == "imap" and updates["folder"] == "INBOX":
                    # An unbound IMAP destination cannot identify another delivery by UID.
                    other.folder, other.provider_uid = IMAP_RETIRED, f"retired:{other.id}"
                    continue
                if account.provider == "imap" and (not message.rfc_message_id or message.rfc_message_id != other.rfc_message_id):
                    raise ValueError("Conflicting IMAP folder UID")
                await _merge_copy(session, keep, other, verified=True)
        await session.flush()
        for key, value in updates.items():
            setattr(keep, key, value)
        session.add(keep)
        if action is not None:
            action.message_id = keep.id
            session.add(action)


async def archived_connector_members(account_id: str, listed: Collection[str], threads: Collection[str], since: datetime):
    """Find scoped archive candidates when a provider lists message IDs or just thread IDs."""
    if not listed and not threads:
        return []
    async with get_session_maker()() as session:
        stmt = select(MailMessage.provider_uid, MailMessage.thread_id).where(MailMessage.account_id == account_id,
            MailMessage.folder.in_(("ARCHIVE", "TRASH")), or_(MailMessage.provider_uid == any_(bindparam("listed", type_=ARRAY(String))),
            and_(MailMessage.thread_id == any_(bindparam("threads", type_=ARRAY(String))),
                 or_(MailMessage.internal_date >= since, MailMessage.internal_date.is_(None))))).order_by(MailMessage.id)
        return (await session.execute(stmt, {"listed": list(listed), "threads": list(threads)})).all()


async def stale_body_texts(account_id: str, folder: str, version: int, uids: list[str], *, session: AsyncSession | None = None) -> dict[str, str]:
    """Stored text of the given rows whose body comes from an older text extraction, by provider id."""
    if not uids:
        return {}
    stmt = select(MailMessage.provider_uid, MailMessage.body_text).where(
        MailMessage.account_id == account_id, MailMessage.folder == folder, MailMessage.body_version < version, MailMessage.provider_uid.in_(uids))
    async with (nullcontext(session) if session is not None else get_session_maker()()) as session:
        return {uid: text for uid, text in (await session.execute(stmt)).all()}


async def stale_bodies(account_id: str, folder: str, version: int, *, limit: int, exclude: Collection[str] = ()) -> list[MailMessage]:
    """The newest rows whose body comes from an older text extraction, to re-read from the provider;
    `exclude` names rows that wait for a later try."""
    stmt = select(MailMessage).where(MailMessage.account_id == account_id, MailMessage.folder == folder, MailMessage.body_version < version)
    if exclude:
        stmt = stmt.where(MailMessage.id.not_in(list(exclude)))
    stmt = (stmt.order_by(MailMessage.internal_date.desc().nulls_last(), MailMessage.id).limit(limit))
    async with get_session_maker()() as session:
        return list((await session.execute(stmt)).scalars().all())


async def stale_html_bodies(account_id: str, version: int, *, limit: int, exclude: Collection[str] = ()) -> list[MailMessage]:
    """Only INBOX rows are safe to re-read with the current provider adapters."""
    stmt = select(MailMessage).where(MailMessage.account_id == account_id, MailMessage.folder == "INBOX", MailMessage.html_version < version)
    if exclude:
        stmt = stmt.where(MailMessage.id.not_in(list(exclude)))
    stmt = stmt.order_by(MailMessage.internal_date.desc().nulls_last(), MailMessage.id).limit(limit)
    async with get_session_maker()() as session:
        return list((await session.execute(stmt)).scalars().all())


def _missing_gmail_history_body(version: int):
    return and_(
        MailMessage.folder.in_(("SENT", "ARCHIVE", *IMPORTED_FOLDERS)),
        MailMessage.backfilled.is_(True),
        MailMessage.unverified_connector.is_(False),
        MailMessage.imap_uidvalidity.is_(None),
        MailMessage.provider_uid != "",
        ~MailMessage.provider_uid.contains(":"),
        ~MailMessage.provider_uid.startswith(UNBOUND_IN_ARCHIVE, autoescape=True),
        MailMessage.body_version <= version,
        MailMessage.body_text == "",
        MailMessage.body_html.is_(None),
        MailMessage.html_status == "pending",
        MailMessage.html_version == 0,
    )


async def missing_gmail_history_bodies(account_id: str, folder: str, ids: list[str], *, version: int) -> list[MailMessage]:
    """Only consider rows of the existing, bounded check of loaded Gmail mail."""
    if not ids:
        return []
    stmt = select(MailMessage).where(
        MailMessage.account_id == account_id, MailMessage.folder == folder, MailMessage.id.in_(ids),
        _missing_gmail_history_body(version),
    ).order_by(MailMessage.id)
    async with get_session_maker()() as session:
        return list((await session.scalars(stmt)).all())


async def settle_gmail_history_body(
    session: AsyncSession, expected: MailMessage, parsed: Mapping | None, *, body_version: int, html_version: int,
) -> None:
    """Write both bodies or end this row's retry, under the caller's account and history lease fence."""
    row = await session.scalar(select(MailMessage).where(
        MailMessage.id == expected.id, MailMessage.account_id == expected.account_id,
        MailMessage.folder == expected.folder, MailMessage.provider_uid == expected.provider_uid,
        MailMessage.thread_id == expected.thread_id, MailMessage.rfc_message_id == expected.rfc_message_id,
        MailMessage.created_at == expected.created_at, MailMessage.body_version == expected.body_version,
        _missing_gmail_history_body(body_version),
    ).with_for_update())
    if row is None:
        return
    try:
        async with savepoint(session):
            row.html_version = html_version
            row.body_complete = False
            if parsed is None:
                row.html_status = "unavailable"
                return
            row.body_version = body_version
            row.body_text, row.snippet = parsed["body_text"], parsed["snippet"]
            row.body_html, row.html_status = parsed["body_html"], parsed["html_status"]
            if row.body_text:
                await _drop_insight(session, row.id)
    except DBAPIError as error:
        reason = _refused_values(error)
        if reason is None:
            raise
        row.html_version, row.html_status, row.body_complete = html_version, "unavailable", False
        raise UnstorableMessage(reason) from None


async def set_html(message_id: str, *, expected_uid: str, expected_message_id: str, expected_uidvalidity: str | None, version: int, status: str, html: str | None, session: AsyncSession | None = None) -> None:
    """Do not attach a late response to a moved, reidentified or already refreshed mail."""
    if status not in {"available", "absent", "too_large", "unavailable"}:
        raise ValueError("invalid HTML state")
    async with _writer(session) as session:
        row = (await session.execute(select(MailMessage).where(MailMessage.id == message_id).with_for_update())).scalar_one_or_none()
        if row is None or row.folder != "INBOX" or row.provider_uid != expected_uid or row.rfc_message_id != expected_message_id or row.imap_uidvalidity != expected_uidvalidity or row.html_version >= version:
            return
        if status != "absent" or row.html_status != "absent":
            # A separate HTML read does not attest to the stored body as a whole.
            row.body_complete = False
        row.body_html, row.html_status, row.html_version = html, status, version


async def _drop_insight(session, message_id: str) -> bool:
    # The row is written first: its lock makes an insight being stored for the old text either land
    # before this delete or see the new text (mail_insight.store_if_missing, `summarized`).
    await session.flush()
    removed = await session.execute(delete(MailInsight).where(MailInsight.message_id == message_id))
    await mail_classification.delete_for_messages(session, [message_id])
    return bool(removed.rowcount)


async def set_body(message_id: str, *, session: AsyncSession | None = None, body_version: int, body_text: str | None = None, snippet: str | None = None, body_complete: bool = False, drop_insight: bool = False) -> None:
    """Store a re-read body; without text only the version moves on (the provider no longer has the mail).
    Remove the insight and classification when the text changes or `drop_insight` is set.

    `body_complete` belongs to the text passed with it. Without text the row keeps the text of
    the extraction before, which is not the whole text of the version it now carries: the row
    then holds no proof (`_same_mail`)."""
    async with _writer(session) as session:
        await session.flush()
        row = (await session.execute(select(MailMessage).where(matches_ids([message_id]))
                                     .with_for_update().execution_options(populate_existing=True))).scalar_one_or_none()
        if row is None:
            return
        row.body_version = body_version
        row.body_complete = body_complete and body_text is not None and row.html_status != "available"
        if body_text is not None:
            drop_insight = drop_insight or row.body_text != body_text
            row.body_text = body_text
        if snippet is not None:
            row.snippet = snippet
        if drop_insight:
            await _drop_insight(session, row.id)


async def delete_folder(
    account_id: str, folder: str | Collection[str], *, session: AsyncSession | None = None,
    exclude_uids: Collection[str] = (), provider_deleted: bool = False, indexed_before: datetime | None = None,
    imap_aliases: Collection[str] = (), alias_indexed_before: datetime | None = None,
) -> int:
    """Drop the indexed rows, atomically across all keys of a confirmed provider deletion."""
    if isinstance(folder, str):
        folder_match = MailMessage.folder == folder
    else:
        folder_match = MailMessage.folder == any_(bindparam("folders", list(folder), type_=ARRAY(String)))
    if indexed_before is not None:
        folder_match = and_(folder_match, MailMessage.created_at <= indexed_before)
    if imap_aliases and alias_indexed_before is not None:
        folder_match = or_(folder_match, and_(_imap_alias_mail(imap_aliases), MailMessage.created_at <= alias_indexed_before))
    conditions = [MailMessage.account_id == account_id, folder_match]
    if exclude_uids:
        conditions.append(MailMessage.provider_uid.not_in(exclude_uids))
    async with _writer(session) as session:
        if provider_deleted:
            # Block an in-flight sync from publishing a page fetched before the provider delete.
            await mail_sync_state.fence_folder_change(session, account_id)
        ids = select(MailMessage.id).where(*conditions)
        # A rebuild can finish just before account deletion. Sweep assignments after any
        # concurrent filing finishes, while the message still identifies its account.
        await session.execute(ids.order_by(MailMessage.id).with_for_update())
        await session.execute(delete(MailFiling).where(MailFiling.message_id.in_(ids)))
        await session.execute(delete(MailLabelAssignment).where(MailLabelAssignment.message_id.in_(ids)))
        if provider_deleted:
            await session.execute(delete(MailInsight).where(MailInsight.message_id.in_(ids)))
            await session.execute(delete(MailAction).where(MailAction.message_id.in_(ids)))
        removed = (await session.scalars(delete(MailMessage).where(*conditions).returning(MailMessage.id))).all()
        await mail_classification.delete_for_messages(session, removed)
        await mail_unsubscribe_verdict.delete_for_messages(session, removed)
        return len(removed)


async def find_by_rfc_message_id(account_id: str, rfc_message_id: str) -> MailMessage | None:
    async with get_session_maker()() as session:
        return (await session.execute(select(MailMessage).where(MailMessage.account_id == account_id, MailMessage.rfc_message_id == rfc_message_id, MailMessage.folder.not_in(READ_ONLY_FOLDERS)).limit(1))).scalar_one_or_none()


async def delete_message(message: MailMessage) -> bool:
    """Remove only the trash identity the provider confirmed, together with its dependent rows."""
    async with _writer(None) as session:
        # Acquire locks in the same order as the folder writers and fence unpublished sync batches.
        await mail_sync_state.fence_folder_change(session, message.account_id)
        row = (await session.execute(select(MailMessage.id).where(
            MailMessage.id == message.id, MailMessage.account_id == message.account_id,
            MailMessage.folder == "TRASH", MailMessage.provider_uid == message.provider_uid,
        ).with_for_update())).scalar_one_or_none()
        if row is None:
            return False
        await _delete_rows(session, [row])
        return True


@dataclass(frozen=True)
class ImportantReport:
    """What one notification step did for an account's new deliveries."""

    # Mails the entries of this step count.
    reported: int = 0
    # Entries newly stored: one per sync run whose candidates are all decided.
    stored: int = 0
    # Candidates that still wait for their summary; an insight job has to run for them.
    waiting: int = 0


async def mark_important_candidates(
    session: AsyncSession, deliveries: Mapping[str, datetime | None], *, not_before: datetime | None = None,
) -> int:
    """Remember mail a sync just stored for the first time as a new delivery, for the "important mail" notification.

    ``deliveries`` maps the IDs of the rows the sync inserted to the provider's own delivery time.
    A mail becomes a candidate only while the kind is on, when it was delivered at or after both
    the moment the kind was turned on and ``not_before``, and when it arrived unread and verified;
    mail without a delivery time is never one. ``not_before`` is the moment the account was added:
    the delivery time, not the kind of sync, separates the old mail of a first import from what
    arrived since.

    A mail the account already holds is no delivery either. A provider that renumbers a message
    when it moves (IMAP, Graph) hands mail that returns from the archive or the trash to the sync
    as a new row with its old delivery time; the row it left behind carries the same Message-ID,
    so such a mail is not marked. Only rows from before this sync count for that: two new rows
    with one Message-ID are both marked. A mail that was reported once is never marked again.

    Every mail of one call gets the same new batch ID (``important_batch``): the call is one sync
    run, and one notification counts the candidates of one run.

    Runs in the sync's transaction, so a mail is indexed and marked together or not at all.
    """
    if not deliveries:
        return 0
    since = await session.scalar(select(NotificationSettings.important_mail_since).where(NotificationSettings.owner_scope == OWNER_SCOPE))
    if since is None:
        return 0
    cutoff = since if not_before is None else max(since, not_before if not_before.tzinfo else not_before.replace(tzinfo=UTC))
    # The session does not flush on its own, and the rows of this sync have to exist for the update.
    await session.flush()
    earlier = aliased(MailMessage)
    held = exists(select(earlier.id).where(
        earlier.account_id == MailMessage.account_id, earlier.rfc_message_id == MailMessage.rfc_message_id,
        earlier.id.not_in(sorted(deliveries))).correlate(MailMessage))
    marked = 0
    batch = new_id()
    for message_id, delivered_at in deliveries.items():
        if delivered_at is None:
            continue
        if delivered_at.tzinfo is None:
            delivered_at = delivered_at.replace(tzinfo=UTC)
        if delivered_at < cutoff:
            continue
        result = await session.execute(
            update(MailMessage).where(
                MailMessage.id == message_id, MailMessage.is_read.is_(False), MailMessage.unverified_connector.is_(False),
                MailMessage.backfilled.is_(False), MailMessage.folder.not_in(("SENT", *READ_ONLY_FOLDERS)),
                MailMessage.important_notified_at.is_(None), or_(MailMessage.rfc_message_id == "", ~held))
            .values(important_candidate_at=delivered_at, important_batch=batch, important_waiting_since=None)
            .execution_options(synchronize_session=False))
        marked += result.rowcount
    return marked


async def settle_important_candidates(
    account_id: str, *, not_before: datetime, patience: timedelta,
    entry_of: Callable[[list[str]], notification.Entry], now: datetime,
) -> ImportantReport:
    """Decide the account's candidates and store one entry per finished sync run, in one transaction.

    Each candidate gets one verdict:

    - *reported* when it is still unread, verified inbox mail outside every app folder (what the
      entry's target lists), was delivered at or after both the moment the kind was turned on and
      ``not_before``, and is important as the Important filter defines it;
    - *dropped* when it left that list, is older than the cut-off, has a stored insight that does
      not make it important, or has waited for its insight longer than ``patience``;
    - *waiting* otherwise: it has no insight yet. The first step that finds it so stores the moment
      (``important_waiting_since``), and ``patience`` counts from there, so a mail no model run can
      summarize is ruled out for good and holds nothing up for longer.

    The candidates of one sync run share a batch. A batch is reported once none of its candidates
    waits: its important mails become one entry (``entry_of`` gets their IDs), whether one insight
    job summarized them or several, and two runs never share an entry. Until then its important
    mails keep their marker and are judged again by the step that finishes the batch. A dropped
    mail loses its marker at once. ``waiting`` counts the candidates still waiting.

    Markers and entries commit together: a failure leaves every candidate as it was, and a later
    call reports each mail exactly once. With the kind off nothing is read or changed.
    """
    filed = exists(select(MailFiling.message_id).where(MailFiling.message_id == MailMessage.id, MailFiling.folder_id.is_not(None)))
    summarized = exists(select(MailInsight.id).where(MailInsight.message_id == MailMessage.id))
    listed = and_(MailMessage.folder == "INBOX", MailMessage.is_read.is_(False), MailMessage.unverified_connector.is_(False), ~filed)
    candidates = select(
        MailMessage.id, MailMessage.important_candidate_at, MailMessage.important_batch, MailMessage.important_waiting_since,
        listed.label("listed"), _important().label("important"), summarized.label("summarized"),
    ).where(MailMessage.account_id == account_id, MailMessage.important_candidate_at.is_not(None)).order_by(MailMessage.id).with_for_update(of=MailMessage)
    switch = select(NotificationSettings.important_mail_since).where(NotificationSettings.owner_scope == OWNER_SCOPE).with_for_update(read=True)
    cleared = dict(important_candidate_at=None, important_batch=None, important_waiting_since=None)
    async with get_session_maker().begin() as session:
        # The shared lock holds a concurrent change of the switch back until this step is through.
        since = await session.scalar(switch)
        if since is None:
            return ImportantReport()
        cutoff = max(since, not_before)
        important: dict[str, list[str]] = {}
        open_batches: set[str] = set()
        dropped: list[str] = []
        first_wait: list[str] = []
        waiting = 0
        # The row locks make a second step for this account wait and then skip what this one decided.
        for message_id, delivered_at, batch, waiting_since, is_listed, is_important, is_summarized in (await session.execute(candidates)).all():
            # A marker from before batches existed: those of one account are one batch.
            batch = batch or ""
            if not is_listed or delivered_at < cutoff:
                dropped.append(message_id)
            elif is_important:
                important.setdefault(batch, []).append(message_id)
            elif is_summarized or (waiting_since is not None and waiting_since + patience <= now):
                dropped.append(message_id)
            else:
                waiting += 1
                open_batches.add(batch)
                if waiting_since is None:
                    first_wait.append(message_id)
        finished = [sorted(ids) for batch, ids in important.items() if batch not in open_batches]
        reported = [message_id for ids in finished for message_id in ids]
        for values, ids in ((dict(cleared, important_notified_at=now), reported), (cleared, dropped), (dict(important_waiting_since=now), first_wait)):
            for chunk in batched(ids, 1_000):
                await session.execute(update(MailMessage).where(MailMessage.id.in_(chunk)).values(**values)
                                      .execution_options(synchronize_session=False))
        stored = 0
        for ids in finished:
            # Never dated before the kind was turned on: delivery tells by the date which activation
            # an entry belongs to (``notification.unread_of_kind``).
            stored += await notification.create_in_session(session, *entry_of(ids), now=max(now, since)) is not None
        return ImportantReport(reported=len(reported), stored=stored, waiting=waiting)


async def important_candidate_accounts() -> list[str]:
    """Accounts that hold mail the "important mail" notification has not decided yet."""
    stmt = select(MailMessage.account_id).where(MailMessage.important_candidate_at.is_not(None)).distinct()
    async with get_session_maker()() as session:
        return sorted((await session.execute(stmt)).scalars().all())


# UIDVALIDITY:UID, the ID of a mail in an IMAP mailbox other than the inbox.
_PHYSICAL_IMAP_UID = "^[0-9]+:[0-9]+$"


# A history row carries, under this key, its text as each earlier extraction would have stored
# it, by version (see ``api.mail.sync_types.BODY_VERSION``). It is no column of the row.
EARLIER_TEXTS = "earlier_texts"
# An archive row whose own ID in the archive is unknown remembers the copy the history scan saw
# there as this prefix plus that copy's provider ID. The reference only lets the check of loaded
# mail notice that the copy is gone. No provider accepts it as an ID, so it authorizes no action.
SEEN_IN_ARCHIVE = "archive:"
# An IMAP row in the archive folder that forgot the copy it remembered, because the archive
# mailbox has a new UIDVALIDITY, holds this prefix plus its own row ID. Like the inbox UID an
# archive action without COPYUID left there, it names no mail: actions find the mail by its
# Message-ID, and the next scan can recognize its copy again.
UNBOUND_IN_ARCHIVE = "unbound-"


def _may_hide_inline_text(html_version: int, attachments_json: str) -> bool:
    """Old attachment metadata cannot distinguish named inline text from text files."""
    if html_version >= HTML_IDENTITY_VERSION:
        return False
    try:
        files = json.loads(attachments_json)
    except (TypeError, ValueError):
        return True
    return not isinstance(files, list) or any(
        not isinstance(file, dict) or str(file.get("content_type", "")).lower().startswith("text/")
        for file in files)


def _same_mail(stored: MailMessage, other: Mapping, version: int) -> bool:
    """Whether a mail the scan met (``other``) is the mail a stored row stands for: an archive copy
    and an archive row without a provider ID, or a mail and the row an earlier generation of its
    IMAP mailbox left behind.

    Both must agree in Message-ID (also when both have none), sender address and subject, their
    bodies must be proven whole and equal, and they must share a Message-ID or a date. The
    Message-ID and the date never decide alone: a sender sets both.

    Texts are compared within one extraction version, because another extraction can turn the
    same mail into any other text. ``version`` produced ``other``'s text. For a stored text of an
    earlier version, ``other`` carries its text as that version would have stored it
    (``EARLIER_TEXTS``); without one nothing proves the mail is the same, and an empty earlier
    text proves nothing either, since an earlier extraction could drop a whole body.

    Both HTML bodies, when present, must also be exact and from an extraction revision that
    attests to them. An earlier text extraction alone cannot attest to an HTML body.

    Only equal texts agree, and only texts proven whole. Sync cuts a text at
    ``MAIL_SYNC_MAX_BODY_CHARS``, and two mails can differ behind a cut. The proof is
    ``body_complete``, which the sync stores with the text: the stored row must carry it, and so
    must ``other`` for its own text (``EARLIER_TEXTS`` holds whole texts only). The length of a
    text proves nothing, because the limit can change: a text cut at an earlier, smaller limit
    is shorter than the current one and can equal the whole text of another mail. A text the
    parser had to remove a character from to store it has no proof either
    (``sync_types.storable``): without that character it can equal the whole text of another
    mail. The same holds for an IMAP text whose decoding replaced a byte or left a part out
    (``sync_imap._part_text``), and for the text of every mail whose structure is not on the
    list of those known to keep everything (``_lossless`` in ``sync_imap`` and ``sync_graph``):
    an invitation with its calendar part, for example. A row without the proof, such as every row
    from before it was stored, is the same mail as nothing. A text that only starts the other
    one is no agreement either, however long it is. On any doubt both mails keep their row.
    """
    message_id = (other.get("rfc_message_id") or "").strip()
    if (stored.rfc_message_id or "").strip() != message_id:
        return False
    if stored.sender_address != (other.get("sender_address") or "").lower() or stored.subject != (other.get("subject") or ""):
        return False
    if not stored.body_complete or stored.html_status != other.get("html_status"):
        return False
    if stored.html_status == "available":
        if (stored.html_version < HTML_IDENTITY_VERSION or stored.html_version != other.get("html_version")
                or stored.body_version != version or other.get("body_complete") is not True):
            return False
        if other.get("body_html") is None or stored.body_html != other["body_html"]:
            return False
    elif (stored.html_status != "absent"
          or _may_hide_inline_text(stored.html_version, stored.attachments_json)
          or _may_hide_inline_text(other.get("html_version") or 0, other.get("attachments_json", "[]"))):
        return False
    if stored.body_version == version:
        if other.get("body_complete") is not True:
            return False
        text = other.get("body_text") or ""
    else:
        text = (other.get(EARLIER_TEXTS) or {}).get(stored.body_version)
        if not text or not stored.body_text:
            return False
    if (stored.body_text or "") != text:
        return False
    dates = [date if date is None or date.tzinfo else date.replace(tzinfo=UTC)
             for date in (stored.internal_date, other.get("internal_date"))]
    return bool(message_id) or (dates[0] is not None and dates[0] == dates[1])


# What no Postgres text value takes, stored or as a query parameter: U+0000, which the server
# refuses, and a surrogate, which the driver cannot encode.
_NO_TEXT_VALUE = re.compile("[\x00\ud800-\udfff]")


def _bindable(*values: object) -> bool:
    """Whether a query can carry these values of a mail the sync read.

    A lookup binds values of every row of a page at once, before any row is written. One value
    the database refuses would fail it for the whole page, where the mail it belongs to should
    only be left out (`upsert_message`). No stored row holds such a value, so a lookup that
    leaves it out misses nothing.
    """
    return all(isinstance(value, str) and not _NO_TEXT_VALUE.search(value) for value in values)


# The longest copy ID, in bytes, that an archive row remembers. `provider_uid` is part of a
# unique index, whose entries are bounded (see `db.models.mail_message.MAX_FOLDER_KEY_BYTES`).
_MAX_REMEMBERED_BYTES = 2048


def _rememberable(uid: object) -> bool:
    """Whether an archive row can remember the copy under this provider ID (`SEEN_IN_ARCHIVE`).

    The reference is written to a stored row, outside the savepoint of the copy's own write. A
    copy whose ID the row could not hold is therefore never taken as that row's mail: it takes
    the ordinary path, where the database stores or refuses it alone.
    """
    return _bindable(uid) and len(uid.encode()) <= _MAX_REMEMBERED_BYTES


def _mail_keys(rows: Collection[Mapping]):
    """Narrow stored rows to those that can be the same mail as one of ``rows``; `_same_mail` decides.

    A value no query can carry is left out (`_bindable`): its mail is no stored one."""
    ids = {row["rfc_message_id"] for row in rows if (row.get("rfc_message_id") or "").strip()}
    unnamed = [row for row in rows if not (row.get("rfc_message_id") or "").strip()]
    senders = {(row.get("sender_address") or "").lower() for row in unnamed}
    subjects = {row.get("subject") or "" for row in unnamed}
    return or_(
        MailMessage.rfc_message_id.in_(list(filter(_bindable, ids))) if ids else false(),
        and_(func.btrim(MailMessage.rfc_message_id) == "",
             MailMessage.sender_address.in_(list(filter(_bindable, senders))),
             MailMessage.subject.in_(list(filter(_bindable, subjects)))) if unnamed else false(),
    )


async def _delete_rows(session: AsyncSession, ids: Collection[str]) -> None:
    await mail_unsubscribe_verdict.delete_for_messages(session, ids)
    for chunk in batched(sorted(ids), 1_000):
        await mail_classification.delete_for_messages(session, chunk)
        for model, column in ((MailInsight, MailInsight.message_id), (MailAction, MailAction.message_id),
                              (MailFiling, MailFiling.message_id), (MailLabelAssignment, MailLabelAssignment.message_id),
                              (MailMessage, MailMessage.id)):
            await session.execute(delete(model).where(column.in_(chunk)))


def _unbound(account_id: str, archive: Collection[Mapping], *, imap: bool):
    """Archive rows that can lack the mail's own ID in the archive and may be the mail of one of
    the ``archive`` copies (`_same_mail` decides). A row that already remembers a copy stands for
    that copy alone and is no candidate."""
    without_id = or_(MailMessage.folder == IMAP_RETIRED, and_(
        MailMessage.folder == "ARCHIVE", ~MailMessage.provider_uid.regexp_match(_PHYSICAL_IMAP_UID),
    )) if imap else and_(MailMessage.folder == "ARCHIVE", MailMessage.backfilled.is_(False))
    return select(MailMessage).options(undefer(MailMessage.body_html)).where(
        MailMessage.account_id == account_id, without_id, _mail_keys(archive),
        ~MailMessage.provider_uid.startswith(SEEN_IN_ARCHIVE, autoescape=True))


def _outlived(account_id: str, rows: Collection[Mapping]):
    """IMAP: rows under an earlier UIDVALIDITY of the mailbox that
    ``rows`` were read from, which may be the mail of one of them (`_same_mail` decides).

    Their UIDs name no mail any more. Each one stays until the scan stores its mail again: a
    listing with a lower date bound never meets older mail, and that mail keeps its row.
    """
    copies = [row for row in rows if row["folder"] != "INBOX"]
    mailboxes = sorted({(row["folder"], row["provider_uid"].partition(":")[0]) for row in copies})
    return select(MailMessage).options(undefer(MailMessage.body_html)).where(
        MailMessage.account_id == account_id,
        or_(MailMessage.backfilled.is_(True), MailMessage.folder.startswith(PROVIDER_FOLDER)),
        MailMessage.provider_uid.regexp_match(_PHYSICAL_IMAP_UID),
        or_(false(), *(and_(MailMessage.folder == folder,
                            ~MailMessage.provider_uid.startswith(f"{generation}:", autoescape=True))
                       for folder, generation in mailboxes)),
        _mail_keys(copies),
    ).order_by(MailMessage.id).with_for_update()


async def unproven_archive_uids(account_id: str, rows: Collection[Mapping], *, body_version: int) -> list[str]:
    """Graph: archive IDs that may be old inbox IDs of a copy in the archive or a named folder.

    Such a row was archived under an ID of its own, which works only while the provider still
    has a mail under it. The caller asks the provider and passes the IDs it no longer has in the
    archive to `insert_history` as ``dead``.
    """
    archive = [row for row in rows if row["folder"] in ("ARCHIVE", *IMPORTED_FOLDERS) or row["folder"].startswith(PROVIDER_FOLDER)]
    if not archive:
        return []
    listed = {row["provider_uid"] for row in archive}
    async with get_session_maker()() as session:
        stored = (await session.scalars(_unbound(account_id, archive, imap=False))).all()
    return sorted({row.provider_uid for row in stored if row.provider_uid not in listed
                   and any(_same_mail(row, copy, body_version) for copy in archive)})


async def insert_history(session: AsyncSession, account_id: str, rows: list[dict], *, imap: bool, body_version: int,
                         dead: Collection[str] = ()) -> list[str]:
    """Fill holes, reconciling historical copies without refreshing live flags.

    The caller holds the account lock. Graph can renumber on a move. IMAP IDs are
    mailbox-local, with the generation prefixed outside INBOX as for confirmed moves. ``dead``
    holds the Graph IDs of archive rows that Graph no longer has in the archive
    (`unproven_archive_uids`).

    A row the database refuses is left out and the page goes on. Returns the reason of each
    such row (``UnstorableMessage.reason``). That holds for the lookups below too, which bind
    values of every row before the first one is written: a row whose folder or provider ID no
    query can carry takes no part in them (`_bindable`) and is refused by its own write, and
    `_mail_keys` leaves such a Message-ID, sender address or subject out.
    """
    refused: list[str] = []
    if not rows:
        return refused
    sound = [row for row in rows if _bindable(row["folder"], row["provider_uid"])]
    # A live removal or an older archive action leaves an archive row without the mail's ID in
    # the archive mailbox. The copy the scan meets there is that same mail and gets no second
    # row. The comparison never rebinds a stored reference or grants write access, because a
    # sender controls the Message-ID: the row only remembers where the scan saw its copy
    # (`SEEN_IN_ARCHIVE`), and it always does, so the check of loaded mail notices when that
    # copy is gone. Only such rows suppress a copy. A row in the inbox or in another folder is
    # a second copy at the provider: the archive copy is stored beside it, and
    # `absorb_loaded_copies` removes it again once that row moves to the archive.
    archive = [row for row in sound if row["folder"] == "ARCHIVE"]
    named = [row for row in sound if row["folder"].startswith(PROVIDER_FOLDER) or row["folder"] in IMPORTED_FOLDERS] if imap or dead else []
    unbound: list[MailMessage] = []
    if (archive or named) and (imap or (await session.get(MailAccount, account_id)).provider == "microsoft"):
        candidates = _unbound(account_id, archive + named, imap=imap).order_by(MailMessage.id).with_for_update()
        unbound = list(await session.scalars(candidates))
    outlived = list(await session.scalars(_outlived(account_id, sound))) if imap else []

    uids = [row["provider_uid"] for row in sound]
    existing = await session.scalars(select(MailMessage).options(load_only(
        MailMessage.folder, MailMessage.provider_uid, MailMessage.unverified_connector)).where(
        MailMessage.account_id == account_id,
        MailMessage.provider_uid.in_([*uids, *(SEEN_IN_ARCHIVE + row["provider_uid"] for row in archive)])
    ).with_for_update())
    known = {}
    for message in existing:
        folder, uid = message.folder, message.provider_uid
        if uid.startswith(SEEN_IN_ARCHIVE):
            # The archive row that remembers this copy is its row.
            folder, uid = "ARCHIVE", uid.removeprefix(SEEN_IN_ARCHIVE)
        # IMAP UIDs are scoped to a physical mailbox. A local trash action
        # records its destination UID, so it wins over a later history listing.
        physical = IMPORTED_FOLDERS.get(folder, folder)
        known.setdefault((physical if imap else None, uid), []).append(message)
    for candidate in rows:
        row = {key: value for key, value in candidate.items() if key != EARLIER_TEXTS}
        physical = IMPORTED_FOLDERS.get(row["folder"], row["folder"])
        identity = (physical if imap else None, row["provider_uid"])
        if copies := known.get(identity):
            if not imap and len(copies) == 1:
                stored = copies[0]
                if row["folder"] in IMPORTED_FOLDERS:
                    if stored.folder not in ("TRASH", "SPAM", row["folder"]):
                        await _restrict(session, stored, row["folder"])
                    continue
                if stored.folder in IMPORTED_FOLDERS:
                    stored.folder = row["folder"]
                    stored.labels_json = row.get("labels_json", "[]")
                    continue
            # A Graph ID that survived a move still identifies the same message.
            if (not imap and len(copies) == 1 and row["folder"].startswith(PROVIDER_FOLDER)
                    and copies[0].folder.startswith(PROVIDER_FOLDER)):
                copies[0].folder = row["folder"]
            # An earlier scan could classify a Gmail delivery to oneself as sent.
            if (not imap and row["folder"] == "INBOX" and len(copies) == 1
                    and copies[0].folder == "SENT" and not copies[0].unverified_connector):
                copies[0].folder = "INBOX"
                copies[0].labels_json = row["labels_json"]
            continue
        if row["folder"] == "ARCHIVE" and _rememberable(row["provider_uid"]):
            # An IMAP candidate holds no ID of the archive mailbox: an old inbox UID, or none.
            # A Graph archive row may carry an ID that still works, from an owner action. Only
            # one whose ID Graph no longer has in the archive lost its mail to a new ID; a row
            # whose ID still names a mail there is that mail, and this copy is another one.
            stored = next((stored for stored in unbound if not stored.provider_uid.startswith(SEEN_IN_ARCHIVE)
                           and (imap or stored.provider_uid in dead)
                           and _same_mail(stored, candidate, body_version)), None)
            if stored is not None:
                # The ID it replaces named no mail in the archive, so no action loses a target.
                if imap and stored.provider_uid.startswith(("inbox:", "retired:")):
                    # The marker of an observed inbox removal, on a row from before such rows
                    # moved to IMAP_RETIRED. No action could locate it, and none can now.
                    stored.folder = IMAP_RETIRED
                stored.provider_uid = SEEN_IN_ARCHIVE + row["provider_uid"]
                known[identity] = [stored]
                continue
        replaced = next((old for old in outlived if old.folder == row["folder"]
                         and _same_mail(old, candidate, body_version)), None)
        try:
            message = await upsert_message(session=session, account_id=account_id, body_version=body_version, **row)
        except UnstorableMessage as error:
            refused.append(error.reason)
            continue
        message.backfilled = True
        known[identity] = [message]
        if row["folder"].startswith(PROVIDER_FOLDER) or row["folder"] in IMPORTED_FOLDERS:
            # The live poll puts an inbox disappearance in the archive view until
            # history locates it. Preserve its old reference without giving it
            # access to the named folder's physical message or its actions.
            marker = next((old for old in unbound
                           if (old.folder == IMAP_RETIRED if imap else old.provider_uid in dead)
                           and not old.provider_uid.startswith(SEEN_IN_ARCHIVE)
                           and _same_mail(old, candidate, body_version)), None)
            if marker is not None:
                unbound.remove(marker)
                if row["folder"] not in IMPORTED_FOLDERS:
                    await mail_reference_snapshot.preserve(session, marker)
                await _delete_rows(session, [marker.id])
        if replaced:
            # The scan stored this mail again under the mailbox's new UIDVALIDITY. Only now the
            # row it loaded under the earlier one goes, so one row per mail remains.
            outlived.remove(replaced)
            await session.execute(select(MailMessage.id).where(MailMessage.id == replaced.id).with_for_update())
            await _delete_rows(session, [replaced.id])
    return refused


async def absorb_loaded_copies(session: AsyncSession, message_id: str) -> None:
    """A row just moved to the archive without the mail's new provider ID (IMAP, Graph).

    The history scan may already hold the archive copy of that mail as a row of its own, loaded
    while this row was still elsewhere. This row keeps its ID, filing, labels and summary; the
    loaded copy goes, and its ID stays readable as a read-only source. This row remembers the
    copy's provider ID (`SEEN_IN_ARCHIVE`), so the check of loaded mail still notices when the
    provider no longer has that copy. One row stands for one copy: a second identical copy in
    the archive keeps its own row. If only a named folder holds a matching copy,
    its physical row stays and the inbox disappearance becomes a read-only source.
    """
    await session.flush()
    keep = await session.scalar(select(MailMessage).options(undefer(MailMessage.body_html)).where(MailMessage.id == message_id)
                                .execution_options(populate_existing=True).with_for_update())
    if keep is None or keep.folder not in ("ARCHIVE", IMAP_RETIRED) or keep.provider_uid.startswith(SEEN_IN_ARCHIVE):
        return
    fields = {"rfc_message_id": keep.rfc_message_id, "sender_address": keep.sender_address, "subject": keep.subject}
    # A loaded copy carries its own ID in the archive. The history scan also loads IMAP inbox
    # mail, and such a row can reach the archive folder without one, through an archive action.
    own_id = (MailMessage.provider_uid.regexp_match(_PHYSICAL_IMAP_UID) if keep.folder == IMAP_RETIRED
              else ~MailMessage.provider_uid.startswith(SEEN_IN_ARCHIVE, autoescape=True))
    copies = await session.scalars(select(MailMessage).options(undefer(MailMessage.body_html)).where(
        MailMessage.account_id == keep.account_id, MailMessage.backfilled.is_(True),
        or_(MailMessage.folder.in_(("ARCHIVE", *IMPORTED_FOLDERS)), MailMessage.folder.startswith(PROVIDER_FOLDER)),
        MailMessage.id != keep.id, own_id, _mail_keys([fields])).order_by(
            (MailMessage.folder == "ARCHIVE").desc(), MailMessage.id).with_for_update())
    for copy in copies.all():
        loaded = {"rfc_message_id": copy.rfc_message_id, "sender_address": copy.sender_address, "subject": copy.subject,
                  "internal_date": copy.internal_date, "body_text": copy.body_text, "body_complete": copy.body_complete,
                  "body_html": copy.body_html, "html_status": copy.html_status, "html_version": copy.html_version,
                  "attachments_json": copy.attachments_json}
        # Both texts are stored ones: they can be compared only when one extraction produced
        # both, and they agree only when they are equal and both rows prove their text whole.
        if _rememberable(copy.provider_uid) and _same_mail(keep, loaded, copy.body_version):
            if copy.folder in IMPORTED_FOLDERS:
                # Leave no archive reference to a confirmed spam or trash copy.
                await _delete_rows(session, [keep.id])
                return
            if copy.folder.startswith(PROVIDER_FOLDER):
                # The named copy arrived before the live poll saw the inbox removal.
                await mail_reference_snapshot.preserve(session, keep)
                await _delete_rows(session, [keep.id])
                return
            reference = SEEN_IN_ARCHIVE + copy.provider_uid
            await _merge_copy(session, keep, copy, verified=False)
            await session.flush()
            keep.provider_uid = reference
            return


async def retire_imap_generation(session: AsyncSession, account_id: str, folder: str, generation: str) -> int:
    """The archive or sent mailbox has a new UIDVALIDITY: rows of another generation name no mail.

    A row the scan loaded itself stays as it is. The scan lists the mailbox again and replaces
    such a row when it stores the same mail under the new generation (`insert_history`), so no
    mail exists twice. A row whose mail that listing does not meet, because the mail is older
    than its date bound, is kept.

    An archive row from an owner action keeps its ID, filing and history as an archive row
    without provider ID, and the copy the scan meets is recognized as that mail. An archive row
    that remembers a copy of another generation (`SEEN_IN_ARCHIVE`) forgets it the same way and
    remembers the copy the scan meets next. A row that an archive action without COPYUID left in
    the archive folder forgets the copy too but stays there, since actions find its mail by
    Message-ID in any generation. Returns how many rows changed.
    """
    if not generation.isdigit():
        raise ValueError("Invalid IMAP mailbox generation")
    if folder in IMPORTED_FOLDERS:
        # Imported rows have no undo receipts or references to preserve.
        obsolete = (await session.scalars(select(MailMessage.id).where(
            MailMessage.account_id == account_id, MailMessage.folder == folder,
            ~MailMessage.provider_uid.startswith(f"{generation}:", autoescape=True),
        ).with_for_update())).all()
        await _delete_rows(session, obsolete)
        return len(obsolete)
    if folder.startswith(PROVIDER_FOLDER):
        # A previous generation stays in its own folder until replaced by insert_history.
        # It never belongs to the archive view or its automatic classification queue.
        return 0
    stale = (await session.scalars(select(MailMessage.id).where(
        MailMessage.account_id == account_id, MailMessage.folder == folder, MailMessage.backfilled.is_(False),
        MailMessage.provider_uid.regexp_match(_PHYSICAL_IMAP_UID),
        ~MailMessage.provider_uid.startswith(f"{generation}:", autoescape=True),
    ).with_for_update())).all()
    forgotten = []
    if folder == "ARCHIVE":
        forgotten = (await session.execute(select(MailMessage.id, MailMessage.folder).where(
            MailMessage.account_id == account_id, MailMessage.folder.in_(("ARCHIVE", IMAP_RETIRED)),
            MailMessage.provider_uid.startswith(SEEN_IN_ARCHIVE, autoescape=True),
            ~MailMessage.provider_uid.startswith(f"{SEEN_IN_ARCHIVE}{generation}:", autoescape=True),
        ).with_for_update())).all()
    retired = [*stale, *(message_id for message_id, stored in forgotten if stored == IMAP_RETIRED)]
    for chunk in batched(retired, 1_000):
        await session.execute(update(MailMessage).where(MailMessage.id.in_(chunk)).values(
            folder=IMAP_RETIRED, provider_uid=literal("retired:") + MailMessage.id,
        ).execution_options(synchronize_session=False))
    for chunk in batched([message_id for message_id, stored in forgotten if stored == "ARCHIVE"], 1_000):
        # No mailbox ID again, as the archive action left it (`UNBOUND_IN_ARCHIVE`).
        await session.execute(update(MailMessage).where(MailMessage.id.in_(chunk)).values(
            provider_uid=literal(UNBOUND_IN_ARCHIVE) + MailMessage.id,
        ).execution_options(synchronize_session=False))
    return len(stale) + len(forgotten)


def _checked(folder: str):
    """Rows whose mail the provider can be asked about in ``folder``: those the history scan
    loaded, which carry the mail's own ID there, and archive rows that remember the copy the scan
    saw (`SEEN_IN_ARCHIVE`). Any other archive row carries an old inbox ID, which proves nothing.

    Whether the scan loaded the remembering row itself makes no difference: it loads IMAP inbox
    mail too, and such a row remembers its archive copy like any other once it left the inbox.
    """
    if folder.startswith(PROVIDER_FOLDER):
        # Owner moves also record the destination Graph ID or UIDVALIDITY:UID.
        return MailMessage.folder == folder
    loaded = and_(MailMessage.folder == folder, MailMessage.backfilled.is_(True))
    if folder != "ARCHIVE":
        return loaded
    return or_(loaded, and_(MailMessage.folder.in_(("ARCHIVE", IMAP_RETIRED)),
                            MailMessage.provider_uid.startswith(SEEN_IN_ARCHIVE, autoescape=True)))


async def held_uids(account_id: str, uids: Collection[str], *, include_archive_refs: bool = True) -> set[str]:
    """Which of these provider IDs the index holds, in any folder: as a row's own ID or as the
    copy an archive row remembers (`SEEN_IN_ARCHIVE`). For a provider whose IDs are unique
    across its folders."""
    if not uids:
        return set()
    candidates = [*uids, *(SEEN_IN_ARCHIVE + uid for uid in uids)] if include_archive_refs else uids
    stmt = select(MailMessage.provider_uid).where(
        MailMessage.account_id == account_id,
        MailMessage.provider_uid.in_(candidates))
    async with get_session_maker()() as session:
        return {uid.removeprefix(SEEN_IN_ARCHIVE) if include_archive_refs else uid for uid in (await session.scalars(stmt)).all()}


async def apply_gmail_labels(session: AsyncSession, account_id: str, observed: dict[str, list[str]], *, inbox_only: bool) -> None:
    """Refresh labels and flags on existing rows after inbox/trash reconciliation."""
    stmt = select(MailMessage).where(MailMessage.account_id == account_id, MailMessage.provider_uid.in_(observed)).options(
        load_only(MailMessage.provider_uid, MailMessage.folder, MailMessage.labels_json, MailMessage.is_read, MailMessage.is_flagged))
    if inbox_only:
        stmt = stmt.where(MailMessage.folder == "INBOX")
    for row in (await session.scalars(stmt)).all():
        labels = observed[row.provider_uid]
        # A partial page may update Inbox flags, but cannot move the message out. A local trash
        # entry only leaves trash when the normal folder reconciliation settles its return.
        trashed = "TRASH" in labels
        in_inbox = "INBOX" in labels and not trashed and "SPAM" not in labels
        if (row.folder in ("TRASH", "IMPORTED_TRASH")) != trashed or (row.folder == "INBOX") != in_inbox:
            continue
        row.labels_json = json.dumps(labels)
        row.is_read = "UNREAD" not in labels
        row.is_flagged = "STARRED" in labels


async def loaded_rows(account_id: str, folder: str, *, after: str, limit: int) -> list[tuple[str, str, str]]:
    """The next rows of ``folder`` to check against the provider (`_checked`), as (id, the mail's
    provider ID in that folder, thread ID), in ID order."""
    stmt = select(MailMessage.id, MailMessage.provider_uid, MailMessage.thread_id).where(
        MailMessage.account_id == account_id, _checked(folder),
        MailMessage.id > after).order_by(MailMessage.id).limit(limit)
    async with get_session_maker()() as session:
        return [(message_id, uid.removeprefix(SEEN_IN_ARCHIVE), thread_id)
                for message_id, uid, thread_id in (await session.execute(stmt)).all()]


async def drop_gone(session: AsyncSession, account_id: str, folders: Collection[str], uids: Collection[str]) -> int:
    """Remove the rows of ``folders`` whose mail the provider no longer has there, by the mail's ID in that folder.

    Only rows the provider can be asked about (`_checked`): for them the absence of that ID is
    proof. Runs in the caller's transaction, which holds the account lock.
    """
    removed = 0
    checked = or_(*(_checked(folder) for folder in folders)) if folders else false()
    for chunk in batched(sorted(uids), 1_000):
        ids = (await session.scalars(select(MailMessage.id).where(
            MailMessage.account_id == account_id, checked,
            MailMessage.provider_uid.in_([*chunk, *(SEEN_IN_ARCHIVE + uid for uid in chunk)])).order_by(MailMessage.id).with_for_update())).all()
        await _delete_rows(session, ids)
        removed += len(ids)
    return removed
