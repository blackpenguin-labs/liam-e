"""Provider policy for label-based and folder-based mail actions."""

from typing import Literal

from db.accessors import mail_sync_state
from db.models import mail_account
from db.models.mail_sync_state import MailSyncState
from fastapi import HTTPException
from pydantic import BaseModel

from api.errors import refuse
from api.mail import crypto, providers, service
from api.mail.connector_write_results import PERMISSION_MISSING
from api.mail.seed_ids import is_seed_account

WriteAction = Literal["archive", "trash", "restore", "spam", "mark_read", "mark_unread", "flag", "unflag", "move", "label", "create_destination", "rename_destination", "delete_destination", "delete"]
DESTINATION_ACTIONS = frozenset({"move", "label"})
# Actions that only a real provider connection can carry out; sample accounts never reach one.
PROVIDER_ONLY_ACTIONS = DESTINATION_ACTIONS | {"create_destination", "rename_destination", "delete_destination"}
# Permanent deletion of trash mail: irreversible, so only a confirmed proposal may run it.
DELETE_ACTION = "delete"
ERROR_CODE = "provider_action_unsupported"
AGENT_NOTE = "This action is unavailable for this Gmail account in Mistral Studio. App-side filing is still available."
REAUTH_NOTE = "Reconnect Gmail in Mistral Studio under Context > Connectors > Gmail, then allow another attempt in liam-e."


class MailActionCapabilities(BaseModel):
    archive: bool
    trash: bool
    restore: bool
    spam: bool
    mark_read: bool
    mark_unread: bool
    flag: bool
    unflag: bool
    move: bool
    label: bool
    create_destination: bool
    rename_destination: bool
    delete_destination: bool
    delete: bool


async def _gmail_full_mail(account: mail_account.MailAccount) -> bool:
    if (account.provider, account.auth_type) != (providers.GOOGLE, "oauth2") or not account.is_active or is_seed_account(account.id):
        return False
    try:
        tokens = await service.load_credentials(account)
    except (service.CredentialError, crypto.TokenEncryptionNotConfiguredError, ValueError):
        return False
    return providers.gmail_full_mail_granted(tokens)


async def for_account(account: mail_account.MailAccount, state: MailSyncState | None = None) -> MailActionCapabilities:
    gmail_full_mail = await _gmail_full_mail(account)
    return MailActionCapabilities(**{
        action: (action not in PROVIDER_ONLY_ACTIONS or not is_seed_account(account.id))
        and mail_account.provider_action_state(account, state, action, gmail_full_mail=gmail_full_mail) == "available"
        for action in MailActionCapabilities.model_fields
    })


def blocked(account: mail_account.MailAccount, state: MailSyncState | None) -> bool:
    return mail_account.provider_action_state(account, state, "mark_read") == "blocked"


def unsupported() -> HTTPException:
    return refuse(409, ERROR_CODE, "Für dieses Konto ist diese Mail-Aktion nicht verfügbar.")


def permission_missing() -> HTTPException:
    return refuse(403, PERMISSION_MISSING,
                  "Melde Gmail in Mistral Studio unter Kontext → Connectors → Gmail erneut an und erlaube in liam-e einen neuen Versuch.")


async def require_action(account, action: str) -> MailSyncState | None:
    if action in PROVIDER_ONLY_ACTIONS and is_seed_account(account.id):
        raise unsupported()
    state = await mail_sync_state.get_state(account.id) if mail_account.gmail_studio(account) else None
    gmail_full_mail = action == DELETE_ACTION and await _gmail_full_mail(account)
    outcome = mail_account.provider_action_state(account, state, action, gmail_full_mail=gmail_full_mail)
    if outcome == "blocked":
        raise permission_missing()
    if outcome == "unsupported":
        raise unsupported()
    return state
