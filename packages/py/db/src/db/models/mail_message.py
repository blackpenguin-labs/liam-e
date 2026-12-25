"""One synced mail message of one account — the searchable index the chat agent works on.

``provider_uid`` is the provider's own id (Gmail message id, IMAP UID per folder, Graph id), unique
per (account, folder). Named folders use PROVIDER: followed by the Graph folder ID or IMAP wire name.
Confirmed IMAP trash and named moves store the destination as UIDVALIDITY:UID. ``body_text`` is capped at ``MAIL_SYNC_MAX_BODY_CHARS`` during sync so one
huge mail cannot dominate the index. ``recipients_json``/``cc_json``/``reply_to_json``/``labels_json``
are JSON arrays of strings.
``IMAP_DELETED`` holds a reversibly flagged INBOX delivery under UIDVALIDITY:UID until
an IMAP poll observes its flag cleared or the delivery expunged.
``IMAP_RETIRED`` is a local archive reference without a known physical provider folder.

Search reads three generated columns over subject, sender, sender address, recipients, Cc,
attachment names and body: ``search_words`` (German configuration, the stems a query is matched
against), ``search_parts`` (``simple`` configuration with ASCII punctuation replaced by spaces, so
an address or a hyphenated code is indexed part by part) and ``search_terms`` (the distinct words
of ``search_parts`` as text, for the ``pg_trgm`` index that finds a term inside a longer word).
Their expressions need PostgreSQL 16 (``IS JSON``) and must stay immutable. Autogenerate does not
compare the expression of an existing generated column, so a changed expression needs a new column.
"""

from datetime import datetime

from sqlalchemy import Column, Computed, Index, String, UniqueConstraint, text
from sqlalchemy.dialects.postgresql import ARRAY, TSVECTOR
from sqlalchemy.orm import deferred
from sqlmodel import Field, SQLModel

from db.models._common import new_id, utc_datetime_column, utcnow

IMAP_RETIRED = "IMAP_RETIRED"
PROVIDER_FOLDER = "PROVIDER:"
# One shared byte limit for a named folder key (PROVIDER_FOLDER plus the Graph folder ID or IMAP
# wire name). ``folder`` is indexed (uq_mail_message_account_folder_uid and
# ix_mail_message_folder_date), and Postgres refuses a B-tree index row above roughly 2704 bytes
# (a third of an 8 KiB page), so a key must stay safely below that, with room left for the other
# indexed columns of the same row. 2048 bytes is well above 1024 characters and above any
# realistic mailbox name. The limit applies to new moves and to discovery — a longer key is
# refused before the provider and not offered — but not to reading: the list filter accepts
# every key, so mail already indexed under a longer key stays reachable.
MAX_FOLDER_KEY_BYTES = 2048


def folder_key_within_limit(key: str) -> bool:
    """Whether the index can store this folder key (one shared byte limit, UTF-8 encoded)."""
    return len(key.encode("utf-8")) <= MAX_FOLDER_KEY_BYTES


# One shared character bound for a provider destination's display name (an Outlook folder path,
# an IMAP mailbox name, a Gmail label name). A rule stores that name next to the key, so the stored
# name is shortened to this bound on save — a longer name never makes a destination unsaveable, and
# discovery never hides a destination because of its name (only because of its key). 2048
# characters match the scale of MAX_FOLDER_KEY_BYTES and sit far above any realistic mailbox path.
MAX_PROVIDER_DESTINATION_NAME_CHARS = 2048


def stored_provider_destination_name(name: str) -> str:
    """The display name a rule stores for a provider destination: shortened to the shared bound."""
    return name[:MAX_PROVIDER_DESTINATION_NAME_CHARS]


def _json_text(column: str, path: str = "") -> str:
    """SQL for the text of a JSON column, or of the values a JSON path selects in it. jsonb prints
    non-ASCII letters as they are, where the stored JSON escapes them. A value that is not JSON
    contributes nothing instead of failing the write of its row."""
    value = f"{column}::jsonb"
    if path:
        value = f"jsonb_path_query_array({value}, '{path}')"
    return f"CASE WHEN {column} IS JSON THEN ({value})::text ELSE '' END"


_SEARCH_FIELDS = {
    "subject": "coalesce(subject,'')",
    "sender": "coalesce(sender,'')",
    "sender_address": "coalesce(sender_address,'')",
    "recipients": _json_text("recipients_json"),
    "cc": _json_text("cc_json"),
    "attachments": _json_text("attachments_json", "lax $[*].name"),
    "body": "coalesce(body_text,'')",
}


def _search_text(*fields: str) -> str:
    return " || ' ' || ".join(_SEARCH_FIELDS[field] for field in fields)


# Subject, sender and body come first and keep the word positions they had in the former
# ``search_tsv``, so a quoted phrase matches the same mail as before even in a very long body.
_SEARCH_WORDS = f"to_tsvector('german', {_search_text('subject', 'sender', 'body', 'sender_address', 'recipients', 'cc', 'attachments')})"
# Every ASCII punctuation character, written as ranges so the pattern needs no quote and no
# backslash. db.accessors.mail_message splits a search term at the same characters.
_SEARCH_PUNCTUATION = "[!-/:-@[-`{-~]+"
# The short fields come first: word positions end at 16383, and an address must keep its parts next
# to each other however long the body is.
_SEARCH_PARTS = ("to_tsvector('simple', regexp_replace("
                 f"{_search_text('subject', 'sender', 'sender_address', 'recipients', 'cc', 'attachments', 'body')}, "
                 f"'{_SEARCH_PUNCTUATION}', ' ', 'g'))")
_body_html_column = Column("body_html", String(200_000), nullable=True)
_search_words_column = Column("search_words", TSVECTOR, Computed(_SEARCH_WORDS, persisted=True))
_search_parts_column = Column("search_parts", TSVECTOR, Computed(_SEARCH_PARTS, persisted=True))
_search_terms_column = Column("search_terms", String, Computed(f"strip({_SEARCH_PARTS})::text", persisted=True))


class MailMessage(SQLModel, table=True):
    __tablename__ = "mail_message"
    # The search columns are only ever matched in SQL; no read loads them.
    __mapper_args__ = {"properties": {"body_html": deferred(_body_html_column), "search_words": deferred(_search_words_column),
                                      "search_parts": deferred(_search_parts_column), "search_terms": deferred(_search_terms_column)}}
    __table_args__ = (
        UniqueConstraint(
            "account_id",
            "folder",
            "provider_uid",
            name="uq_mail_message_account_folder_uid",
        ),
        Index("ix_mail_message_account_date", "account_id", "internal_date"),
        Index("ix_mail_message_folder_date", "folder", "internal_date", "id"),
        Index("ix_mail_message_search_words", "search_words", postgresql_using="gin"),
        Index("ix_mail_message_search_parts", "search_parts", postgresql_using="gin"),
        Index("ix_mail_message_search_terms", "search_terms", postgresql_using="gin",
              postgresql_ops={"search_terms": "gin_trgm_ops"}),
        Index("ix_mail_message_connector_alias_ids", "connector_alias_ids", postgresql_using="gin",
              postgresql_where=text("cardinality(connector_alias_ids) > 0")),
        Index("ix_mail_message_important_candidate", "account_id",
              postgresql_where=text("important_candidate_at IS NOT NULL")),
    )

    id: str = Field(default_factory=new_id, primary_key=True)
    account_id: str = Field(index=True)
    folder: str = "INBOX"
    provider_uid: str
    # IMAP UIDs identify a delivery only within one mailbox generation.
    imap_uidvalidity: str | None = None
    thread_id: str = ""
    subject: str = ""
    sender: str = ""
    sender_address: str = Field(default="", index=True)
    list_unsubscribe: str = ""
    list_unsubscribe_post: str = ""
    rfc_message_id: str = ""
    references: str = ""
    cc_json: str = "[]"
    # Server default keeps inserts from older code working while the column is NOT NULL.
    reply_to_json: str = Field(default="[]", sa_column_kwargs={"server_default": "[]"})
    attachments_json: str = "[]"
    is_flagged: bool = False
    search_words: str | None = Field(default=None, sa_column=_search_words_column)
    search_parts: str | None = Field(default=None, sa_column=_search_parts_column)
    search_terms: str | None = Field(default=None, sa_column=_search_terms_column)
    recipients_json: str = "[]"
    snippet: str = ""
    body_text: str = ""
    body_html: str | None = Field(default=None, sa_column=_body_html_column)
    html_version: int = Field(default=0, sa_column_kwargs={"server_default": "0"})
    html_status: str = Field(default="pending", sa_column_kwargs={"server_default": "pending"})
    # Version of the text extraction that produced body_text (api.mail.sync_types.BODY_VERSION);
    # sync re-reads older bodies from the provider. 0 marks rows from before versioning.
    # Legacy Studio rows keep their ordinary inbox identity until a bound provider read verifies them.
    unverified_connector: bool = Field(default=False, sa_column_kwargs={"server_default": "false"})
    # Previous local UUIDs of verified copies of this same provider message and mailbox.
    connector_alias_ids: list[str] = Field(default_factory=list, sa_column=Column(
        ARRAY(String), nullable=False, server_default=text("'{}'")))
    body_version: int = Field(default=0, sa_column_kwargs={"server_default": "0"})
    internal_date: datetime | None = Field(
        default=None, sa_column=utc_datetime_column(nullable=True)
    )
    has_attachments: bool = False
    # The "important mail" notification. A sync that indexes this mail as a new delivery while the
    # kind is on stores the provider's delivery time here; the notification step decides the mail
    # once and empties it again, so no mail is ever decided twice.
    important_candidate_at: datetime | None = Field(default=None, sa_column=utc_datetime_column(nullable=True))
    # The sync run that marked this candidate. One notification counts the candidates of one run,
    # and only once none of them waits for its summary any more.
    important_batch: str | None = None
    # When a notification step first found this candidate without a summary; it waits a bounded
    # time from then on and is ruled out after that.
    important_waiting_since: datetime | None = Field(default=None, sa_column=utc_datetime_column(nullable=True))
    # When a notification counted this mail; written in the transaction that stores that entry.
    important_notified_at: datetime | None = Field(default=None, sa_column=utc_datetime_column(nullable=True))
    is_read: bool = False
    labels_json: str = "[]"
    created_at: datetime = Field(
        default_factory=utcnow, sa_column=utc_datetime_column()
    )
