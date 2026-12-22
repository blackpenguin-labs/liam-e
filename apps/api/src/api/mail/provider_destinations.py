"""One new folder or label at the mail provider, created only after an explicit confirmation.

This is separate from the move/label paths in ``action_backends.py``: a destination is created
once, by name, and never carries mail. Gmail (own OAuth2) creates a label via
``users.labels.create``, Microsoft Graph a mail folder via ``POST /me/mailFolders`` and IMAP a
mailbox via ``CREATE``. The Studio Gmail connector has no such tool, so its accounts never offer
this action.
"""

from typing import Annotated, Literal

from db.models.mail_account import MailAccount
from pydantic import BaseModel, StringConstraints

from api.mail import action_backends, providers
from api.mail.actions import ActionUnsupportedError, DestinationExistsError
from api.mail.provider_folders import ProviderFolder

NAME_MAX = 120
# One name, no hierarchy separator: creating "a/b" would create more than one folder or label.
_NAME_PATTERN = r"^[^/\x00-\x1f\x7f]+$"


class ProviderDestination(BaseModel):
    """A folder or label to create at one account's provider."""

    account_id: str
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=NAME_MAX, pattern=_NAME_PATTERN)]
    kind: Literal["folder", "label"]
    # The provider's own id, filled in when the card is confirmed.
    id: str | None = None


def kind_for(account: MailAccount) -> Literal["folder", "label"]:
    """Gmail has labels, Graph and IMAP have folders."""
    return "label" if account.provider == providers.GOOGLE else "folder"


def _backend(account: MailAccount) -> action_backends.LabelBackend | action_backends.GraphBackend | action_backends.ImapBackend:
    if account.provider == providers.GOOGLE and account.auth_type == "oauth2":
        return action_backends.LabelBackend(account)
    return action_backends.folder_backend(account)


async def existing_names(account: MailAccount) -> list[str]:
    """The live destination names at the provider, for the duplicate check.

    Gmail answers with all label names, system labels (INBOX, TRASH, ...) included, so a system
    name is reported as taken; the move and label inventory keeps its user-only list. Folder
    backends are read with ``all_keys=True``: the check runs against the complete live
    inventory, including folders whose key is above the shared byte limit — the limit applies
    only to the choices offered for moving and viewing, not to whether a name is taken.
    """
    backend = _backend(account)
    if isinstance(backend, action_backends.LabelBackend):
        return await backend.list_label_names()
    return [folder.name for folder in await backend.list_folders(all_keys=True)]


def name_taken(existing: list[str], name: str) -> bool:
    """Providers treat destination names as unique case-insensitively."""
    return any(entry.casefold() == name.casefold() for entry in existing)


async def create_destination(account: MailAccount, name: str, kind: Literal["folder", "label"]) -> ProviderDestination:
    """Create exactly one folder or label at the provider.

    Raises :class:`DestinationExistsError` for a name that is taken already and
    :class:`ActionUnsupportedError` where the account cannot create destinations.
    """
    if kind != kind_for(account):
        raise ActionUnsupportedError()
    backend = _backend(account)
    if isinstance(backend, action_backends.LabelBackend):
        created = await backend.create_user_label(name)
        return ProviderDestination(account_id=account.id, name=created["name"], kind="label", id=created["id"])
    folder: ProviderFolder = await backend.create_folder(name)
    return ProviderDestination(account_id=account.id, name=folder.name, kind="folder", id=folder.id)


__all__ = [
    "NAME_MAX",
    "ProviderDestination",
    "create_destination",
    "existing_names",
    "kind_for",
    "name_taken",
    "ActionUnsupportedError",
    "DestinationExistsError",
]
