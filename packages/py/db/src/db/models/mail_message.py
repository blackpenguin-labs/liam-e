"""One synced mail message of one account — the searchable index the chat agent works on.

``provider_uid`` is the provider's own id (Gmail message id, IMAP UID per folder, Graph id), unique
per (account, folder). Named folders use PROVIDER: followed by the Graph folder ID or IMAP wire name.
Confirmed IMAP trash and named moves store the destination as UIDVALIDITY:UID. ``body_text`` is capped at ``MAIL_SYNC_MAX_BODY_CHARS`` during sync so one
huge mail cannot dominate the index; ``body_complete`` records that the stored body is complete for comparison. ``recipients_json``/``cc_json``/``reply_to_json``/``labels_json``
are JSON arrays of strings.
``IMAP_DELETED`` holds a reversibly flagged INBOX delivery under UIDVALIDITY:UID until
an IMAP poll observes its flag cleared or the delivery expunged.
``IMAP_RETIRED`` is a local archive reference without a known physical provider folder.
An archive row without the mail's own ID in the archive can hold ``archive:`` plus the provider ID
of the copy the history scan saw there (``db.accessors.mail_message.SEEN_IN_ARCHIVE``). That is a
reference for noticing the copy's deletion, never an ID for a provider action. An IMAP row in the
``ARCHIVE`` folder that forgot such a copy holds ``unbound-`` plus its own ID
(``db.accessors.mail_message.UNBOUND_IN_ARCHIVE``), which names no mail either.

The search indexes use ``search_tsv`` (subject, sender and body in the German configuration: what a query
has always matched as whole words, and what ``-term`` excludes) and three more generated columns.
``search_words`` holds sender address, recipients, Cc and attachment names in the German
configuration. ``search_parts`` holds all seven fields in the ``simple`` configuration with ASCII
punctuation replaced by spaces, so an address or a hyphenated code is indexed part by part.
``search_terms`` holds the distinct words of ``search_parts`` as text, for the ``pg_trgm`` index
that finds a term inside a longer word.
The body-only vectors let queries verify a positional match on the body using stored positions.
``search_json_values`` keeps the sanitized list entries for the same check on each string.

A generated expression that raises fails the write of its row: a sync then leaves that mail out
(``db.accessors.mail_message.upsert_message``), and an upgrade stops.
So these expressions never hand a stored value to a conversion that can refuse it
(``_json_strings``). They must stay immutable. Autogenerate does not compare the expression of an
existing generated column, so a changed expression needs a new column.
"""

from datetime import UTC, datetime

from sqlalchemy import Column, Computed, Index, String, UniqueConstraint, text
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, TSVECTOR
from sqlalchemy.orm import deferred
from sqlmodel import Field, SQLModel

from db.models._common import new_id, utc_datetime_column, utcnow

IMAP_RETIRED = "IMAP_RETIRED"
PROVIDER_FOLDER = "PROVIDER:"
# These are separate index identities. Only the owner's list and reader project them
# onto the public spam/trash views. Local trash keeps its actions and chat scope.
IMPORTED_FOLDERS = {"IMPORTED_SPAM": "SPAM", "IMPORTED_TRASH": "TRASH"}
# A local spam action still has its own receipt for Undo.
READ_ONLY_FOLDERS = ("SPAM", *IMPORTED_FOLDERS)

# One shared byte limit for a named folder key (PROVIDER_FOLDER plus the Graph folder ID or IMAP
# wire name). ``folder`` is indexed (uq_mail_message_account_folder_uid and
# ix_mail_message_folder_date), and Postgres refuses a B-tree index row above roughly 2704 bytes
# (a third of an 8 KiB page), so a key must stay safely below that, with room left for the other
# indexed columns of the same row. 2048 bytes is well above 1024 characters and above any
# realistic mailbox name. The limit applies to new moves and to discovery — a longer key is
# refused before the provider and not offered — but not to reading: the list filter accepts
# every key, so mail already indexed under a longer key stays reachable.
MAX_FOLDER_KEY_BYTES = 2048

# The list accessor uses these exact index expressions. One range covers the merged archive.
LIST_FOLDER_SQL = f"coalesce(nullif(folder::text, '{IMAP_RETIRED}'), 'ARCHIVE')"
LIST_DATE_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
LIST_DATE_SQL = "coalesce(internal_date, to_timestamp(0))"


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
    if len(name) <= MAX_PROVIDER_DESTINATION_NAME_CHARS:
        return name
    return name[:MAX_PROVIDER_DESTINATION_NAME_CHARS - 1] + "…"


# How much of each JSON column is searched. A mail to thousands of recipients keeps its row within
# what a tsvector can hold, and its addresses within the word positions a tsvector counts.
SEARCH_JSON_CHARS = 20_000
# One JSON string, read the way the JSON lexer reads it: a backslash always takes the next character.
_JSON_STRING = r'"(?:[^"\\]|\\.)*"'
# Escapes that are valid JSON but that jsonb refuses to store: \u0000 and a surrogate without its
# partner. The first group is what stays: an escaped backslash, so that what follows it is never
# read as an escape, and a complete surrogate pair. No pattern here may hold a colon followed by a
# letter or digit: SQLAlchemy would read that as a bind parameter of the column expression.
_JSON_UNSTORABLE = (r'(\\\\|\\u[dD][89abAB][0-9a-fA-F]{2}\\u[dD][c-fC-F][0-9a-fA-F]{2})'
                    r'|\\u(?:[dD][89a-fA-F][0-9a-fA-F]{2}|0000)')


def _sql_literal(value: str) -> str:
    """An SQL string constant that means the same whatever ``standard_conforming_strings`` is."""
    return "E'" + value.replace("\\", "\\\\").replace("'", "''") + "'"


def _json_strings(column: str, *, key: str = "", as_array: bool = False) -> str:
    r"""SQL for the strings in a JSON column as text, or for the string values of one key only.

    ``IS JSON`` does not promise that a value converts to jsonb: ``\u0000``, a lone surrogate, a
    number beyond numeric and deep nesting are all valid JSON that the cast refuses. So the stored
    value is never cast. Its first ``SEARCH_JSON_CHARS`` characters are read as text: the
    unstorable escapes become a space, the wanted strings are copied into a new flat array of
    strings and everything else is dropped. Only that array is cast, which decodes the escapes the
    stored JSON uses for non-ASCII letters. It holds no number and no nesting, no escape jsonb
    refuses, and a string cut off by the length limit is not part of it. Text that is no JSON at
    all yields an array that is no JSON either and contributes nothing.

    The cast still needs a UTF-8 database: in another encoding jsonb refuses the escape of a
    character that encoding lacks.
    """
    wanted = rf'"{key}"\s*:\s*({_JSON_STRING})|{_JSON_STRING}' if key else f"({_JSON_STRING})"
    storable = (f"regexp_replace(left(coalesce({column},''), {SEARCH_JSON_CHARS}), "
                f"{_sql_literal(_JSON_UNSTORABLE)}, {_sql_literal(r'\1 ')}, 'g')")
    # Every character is consumed: a wanted string is kept behind a comma, everything else leaves
    # only the comma. The last alternative takes the quote of a string that never closes.
    strings = f"regexp_replace({storable}, {_sql_literal(wanted + '|[^\"]+|\"')}, {_sql_literal(r',\1')}, 'g')"
    array = f"regexp_replace('[\"\"' || {strings} || ',\"\"]', ',+', ',', 'g')"
    if as_array:
        return f"CASE WHEN {array} IS JSON THEN ({array})::jsonb ELSE '[]'::jsonb END"
    return f"CASE WHEN {array} IS JSON THEN ({array})::jsonb::text ELSE '' END"


_SEARCH_JSON_FIELDS = {"recipients": ("recipients_json", ""), "cc": ("cc_json", ""),
                       "attachments": ("attachments_json", "name")}
_SEARCH_JSON_VALUES = " || ".join(f"({_json_strings(column, key=key, as_array=True)})"
                                  for column, key in _SEARCH_JSON_FIELDS.values())
_SEARCH_FIELDS = {
    "subject": "coalesce(subject,'')",
    "sender": "coalesce(sender,'')",
    "sender_address": "coalesce(sender_address,'')",
    **{field: _json_strings(column, key=key) for field, (column, key) in _SEARCH_JSON_FIELDS.items()},
    "body": "coalesce(body_text,'')",
}


def _search_text(*fields: str) -> str:
    return " || ' ' || ".join(_SEARCH_FIELDS[field] for field in fields)


# The fields search_tsv does not hold, in its configuration.
_SEARCH_WORDS = f"to_tsvector('german', {_search_text('sender_address', 'recipients', 'cc', 'attachments')})"
# Every ASCII punctuation character, written as ranges so the pattern needs no quote and no
# backslash. db.accessors.mail_message splits a search term at the same characters.
SEARCH_PUNCTUATION = "[!-/:-@[-`{-~]+"
# The short fields come first: word positions end at 16383, and an address must keep its parts next
# to each other however long the body is.
_SEARCH_PARTS = ("to_tsvector('simple', regexp_replace("
                 f"{_search_text('subject', 'sender', 'sender_address', 'recipients', 'cc', 'attachments', 'body')}, "
                 f"'{SEARCH_PUNCTUATION}', ' ', 'g'))")
# Full IMAP and Graph parses from this revision can attest to the stored HTML.
HTML_IDENTITY_VERSION = 2
_body_html_column = Column("body_html", String(200_000), nullable=True)
_search_words_column = Column("search_words", TSVECTOR, Computed(_SEARCH_WORDS, persisted=True))
_search_parts_column = Column("search_parts", TSVECTOR, Computed(_SEARCH_PARTS, persisted=True))
_search_terms_column = Column("search_terms", String, Computed(f"strip({_SEARCH_PARTS})::text", persisted=True))
_search_body_words_column = Column("search_body_words", TSVECTOR, Computed(
    "to_tsvector('german', coalesce(body_text,''))", persisted=True))
_search_body_parts_column = Column("search_body_parts", TSVECTOR, Computed(
    f"to_tsvector('simple', regexp_replace(coalesce(body_text,''), '{SEARCH_PUNCTUATION}', ' ', 'g'))", persisted=True))
# The ORM must omit the unset field on INSERT so PostgreSQL computes it.
_search_json_values_column = Column("search_json_values", JSONB(none_as_null=True), Computed(_SEARCH_JSON_VALUES, persisted=True))


class MailMessage(SQLModel, table=True):
    __tablename__ = "mail_message"
    # The added search columns are only ever matched in SQL; no read loads them.
    __mapper_args__ = {"properties": {"body_html": deferred(_body_html_column), "search_words": deferred(_search_words_column),
                                      "search_parts": deferred(_search_parts_column), "search_terms": deferred(_search_terms_column),
                                      "search_body_words": deferred(_search_body_words_column),
                                      "search_body_parts": deferred(_search_body_parts_column),
                                      "search_json_values": deferred(_search_json_values_column)}}
    __table_args__ = (
        UniqueConstraint(
            "account_id",
            "folder",
            "provider_uid",
            name="uq_mail_message_account_folder_uid",
        ),
        Index("ix_mail_message_account_date", "account_id", "internal_date"),
        Index("ix_mail_message_folder_date", "folder", "internal_date", "id"),
        Index("ix_mail_message_list_order", text(LIST_FOLDER_SQL), text(f"{LIST_DATE_SQL} DESC"), text("id DESC")),
        Index("ix_mail_message_search_tsv", "search_tsv", postgresql_using="gin"),
        Index("ix_mail_message_search_words", "search_words", postgresql_using="gin"),
        Index("ix_mail_message_search_parts", "search_parts", postgresql_using="gin"),
        Index("ix_mail_message_search_terms", "search_terms", postgresql_using="gin",
              postgresql_ops={"search_terms": "gin_trgm_ops"}),
        Index("ix_mail_message_connector_alias_ids", "connector_alias_ids", postgresql_using="gin",
              postgresql_where=text("cardinality(connector_alias_ids) > 0")),
        Index("ix_mail_message_important_candidate", "account_id",
              postgresql_where=text("important_candidate_at IS NOT NULL")),
        Index("ix_mail_message_inbox_unsubscribe_sender", "account_id", "sender_address",
              postgresql_where=text("folder = 'INBOX' AND sender_address <> '' AND list_unsubscribe <> ''")),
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
    search_tsv: str | None = Field(default=None, sa_column=Column(TSVECTOR, Computed("to_tsvector('german', coalesce(subject,'') || ' ' || coalesce(sender,'') || ' ' || coalesce(body_text,''))", persisted=True)))
    search_words: str | None = Field(default=None, sa_column=_search_words_column)
    search_parts: str | None = Field(default=None, sa_column=_search_parts_column)
    search_terms: str | None = Field(default=None, sa_column=_search_terms_column)
    search_body_words: str | None = Field(default=None, sa_column=_search_body_words_column)
    search_body_parts: str | None = Field(default=None, sa_column=_search_body_parts_column)
    search_json_values: list[str] | None = Field(default=None, sa_column=_search_json_values_column)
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
    # Exact header evidence for incoming-only connector label actions, separate from chat eligibility.
    connector_inbox_header_proof: bytes | None = Field(default=None, exclude=True, repr=False)
    # Previous local UUIDs of verified copies of this same provider message and mailbox.
    connector_alias_ids: list[str] = Field(default_factory=list, sa_column=Column(
        ARRAY(String), nullable=False, server_default=text("'{}'")))
    body_version: int = Field(default=0, sa_column_kwargs={"server_default": "0"})
    # True when the compared body fields from one extraction preserve the mail's body.
    # This requires a known structure, lossless decoding and no loss to storage limits or
    # cleanup. For HTML, _same_mail also requires the extraction revision that attests to
    # body_html. False includes rows for which completeness is unknown.
    body_complete: bool = Field(default=False, sa_column_kwargs={"server_default": "false"})
    # Never select historical imports for automatic summaries, even in later jobs.
    backfilled: bool = Field(default=False, sa_column_kwargs={"server_default": "false"})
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
