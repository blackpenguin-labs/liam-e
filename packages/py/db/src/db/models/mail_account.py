"""One connected mail account, whatever the provider.

``provider`` is ``google``, ``microsoft`` or ``imap``; ``auth_type`` is ``oauth2`` for the first
two and ``imap_password`` for the rest. Credentials never live on this row — they are encrypted in
``mail_credential`` and referenced here by ``id`` only (models carry no cross-table foreign keys).
"""

from datetime import datetime

from sqlmodel import Field, SQLModel

from db.models._common import new_id, utc_datetime_column, utcnow
from db.models.mail_sync_state import MailSyncState


def inbox_only(account) -> bool:
    return not account.email_address or account.email_address.casefold().endswith("@connector.mistral")


class ProviderActionUnsupported(ValueError):
    """The provider connection does not offer message label or folder changes."""


class ProviderActionPermissionMissing(ValueError):
    """The bound credential needs reauthentication before another attempt."""


GMAIL_STUDIO_ACTIONS = frozenset({"archive", "trash", "restore", "mark_read", "mark_unread", "flag", "unflag"})


def gmail_studio(account: "MailAccount") -> bool:
    return account.auth_type == "mistral_connector" and account.provider in {"gmail", "google_mail"}


def provider_action_state(
    account: "MailAccount", state: MailSyncState | None, action: str, *, gmail_full_mail: bool = False,
) -> str:
    if action in {"create_destination", "rename_destination", "delete_destination"}:
        # Creating, renaming or deleting a folder or label at the provider: own-OAuth Gmail
        # (label), Graph and IMAP. The Studio Gmail connector has no such tool, so it stays
        # unsupported.
        if not getattr(account, "is_active", False):
            return "unsupported"
        return "available" if (account.provider, account.auth_type) in {
            ("google", "oauth2"), ("microsoft", "oauth2"), ("imap", "imap_password"),
        } else "unsupported"
    if action in {"move", "label"}:
        if not getattr(account, "is_active", False):
            return "unsupported"
        if account.provider == "google" and account.auth_type == "oauth2":
            return "available"
        if action == "move" and (account.provider, account.auth_type) in {
            ("microsoft", "oauth2"), ("imap", "imap_password"),
        }:
            return "available"
        return "unsupported"
    if action == "delete":
        if not getattr(account, "is_active", False):
            return "unsupported"
        if (account.provider, account.auth_type) == ("google", "oauth2"):
            return "available" if gmail_full_mail else "unsupported"
        return "available" if (account.provider, account.auth_type) in {
            ("microsoft", "oauth2"), ("imap", "imap_password"),
        } else "unsupported"
    if not gmail_studio(account):
        return "available"
    evidence = state.write_evidence() if state else None
    if action not in GMAIL_STUDIO_ACTIONS or not account.is_active or inbox_only(account) or evidence is None:
        return "unsupported"
    if action in {"flag", "unflag"} and state.flags_refused():
        return "unsupported"
    return "blocked" if evidence[2] == "blocked" else "available"


class MailAccount(SQLModel, table=True):
    __tablename__ = "mail_account"

    id: str = Field(default_factory=new_id, primary_key=True)
    provider: str = Field(index=True)
    auth_type: str
    email_address: str = Field(index=True, unique=True)
    display_name: str = ""
    is_active: bool = True
    backfill_enabled: bool = Field(default=True, sa_column_kwargs={"server_default": "true"})
    backfill_span: str | None = None
    created_at: datetime = Field(
        default_factory=utcnow, sa_column=utc_datetime_column()
    )
    updated_at: datetime = Field(
        default_factory=utcnow, sa_column=utc_datetime_column()
    )
