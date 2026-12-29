"""Sync progress of one mail account: where the last run stopped and how it ended.

``cursor`` is provider-specific (Gmail ``historyId``, IMAP UIDVALIDITY + last UID, Graph
``@odata.deltaLink``). One row per account.
"""

from datetime import datetime
from hashlib import sha256

from sqlalchemy import JSON, Boolean, Column, UniqueConstraint, false, text
from sqlmodel import Field, SQLModel

from db.models._common import new_id, utc_datetime_column, utcnow


CONNECTOR_CURSOR_PREFIX = "mailbox-v1|"
AUTH_EXPIRED = "auth_expired"


class MailSyncState(SQLModel, table=True):
    __tablename__ = "mail_sync_state"
    __table_args__ = (
        UniqueConstraint("account_id", name="uq_mail_sync_state_account"),
    )

    id: str = Field(default_factory=new_id, primary_key=True)
    account_id: str = Field(index=True)
    cursor: str = ""
    # Independent of the live cursor. The due time doubles as a recoverable page lease.
    backfill_cursor: str = Field(default="", sa_column_kwargs={"server_default": ""})
    backfill_after: datetime | None = Field(default=None, sa_column=utc_datetime_column(nullable=True))
    connector_cursor: str = Field(default="", sa_column_kwargs={"server_default": ""})
    # Stable identity of an initial import while a provider has historical pages left.
    rules_initial_import: str = Field(default="", sa_column_kwargs={"server_default": ""})
    # This existing generation also fences native polls against confirmed folder changes.
    connector_generation: int = Field(default=0, sa_column_kwargs={"server_default": "0"})
    connector_proof_revision: int = Field(default=0, sa_column_kwargs={"server_default": "0"})
    connector_deferred_threads: list[str] = Field(default_factory=list, sa_column=Column(JSON, nullable=False, server_default=text("'[]'")))
    connector_write_evidence: str = Field(default="", sa_column_kwargs={"server_default": ""})
    connector_verified: bool = Field(default=False, sa_column=Column(Boolean, nullable=False, server_default=false()))
    status: str = "idle"  # idle | syncing | ok | error
    last_error: str = ""
    # The number of the account's sign-in episode. Only what proves the sign-in works again ends an
    # episode and advances it, in the commit that stores the proof (``start_sign_in_episode``): a
    # published successful sync, or a new sign-in of the owner. An error never changes it, so every
    # ``auth_expired`` recorded in one episode belongs to the same expiry and its notification
    # carries the same dedupe key.
    auth_epoch: int = Field(default=0, sa_column_kwargs={"server_default": "0"})
    # Whether the sign-in expired in the current episode. Set in the commit that records
    # ``auth_expired`` and cleared only in the commit that advances ``auth_epoch``. A later error
    # that replaces ``last_error`` (a timeout stores ``unreachable``) therefore leaves it set: the
    # account has not recovered, and its expiry may still have to be reported.
    sign_in_expired: bool = Field(default=False, sa_column=Column(Boolean, nullable=False, server_default=false()))
    last_sync_at: datetime | None = Field(
        default=None, sa_column=utc_datetime_column(nullable=True)
    )
    updated_at: datetime = Field(
        default_factory=utcnow, sa_column=utc_datetime_column()
    )


    def record_error(self, code: str) -> None:
        """Store how a poll or a mail action failed, in the caller's commit.

        Everything that stores an error goes through here, so this is the one place that decides
        an account's sign-in expired: ``auth_expired`` opens the expiry of the current episode.
        """
        self.status, self.last_error = "error", code
        if code == AUTH_EXPIRED:
            self.sign_in_expired = True
        self.last_sync_at = self.updated_at = utcnow()

    def start_sign_in_episode(self) -> None:
        """The sign-in is proven to work again, in the caller's commit: the one place that ends an expiry."""
        self.auth_epoch += 1
        self.sign_in_expired = False

    def write_evidence(self) -> tuple[str, str, str] | None:
        """Return the pinned binding, retry generation and recorded write outcome."""
        if not self.connector_verified or not self.connector_cursor.startswith(CONNECTOR_CURSOR_PREFIX):
            return None
        encoded, separator, _ = self.connector_cursor.removeprefix(CONNECTOR_CURSOR_PREFIX).partition("|")
        if not separator or not encoded:
            return None
        binding = sha256(encoded.encode()).hexdigest()
        saved, _, tail = self.connector_write_evidence.partition(":")
        generation, _, outcome = tail.partition(":")
        outcome = outcome.partition(":")[0]
        if saved != binding or outcome not in {"ready", "confirmed", "unchanged", "blocked"}:
            return binding, "", "ready"
        return binding, generation, outcome

    def flags_refused(self) -> bool:
        """Whether the connector of the current binding refused to change the flag label."""
        evidence = self.write_evidence()
        return (evidence is not None and self.connector_write_evidence.startswith(f"{evidence[0]}:")
                and self.connector_write_evidence.endswith(":noflag"))
