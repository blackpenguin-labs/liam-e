"""Provider folders and labels, managed only after an explicit confirmation.

This is separate from the move/label paths in ``action_backends.py``: a destination is created,
renamed or deleted once, by name, and never carries mail itself. Gmail (own OAuth2) manages a
label via ``users.labels.*``, Microsoft Graph a mail folder via ``/me/mailFolders`` and IMAP a
mailbox via ``RENAME``/``DELETE``. The Studio Gmail connector has no such tool, so its accounts
never offer these actions.

Semantics of the mail inside a deleted destination: a Gmail label is removed from its messages
and the mail is kept; a Graph or IMAP folder is deleted only when empty, unless the confirmed
card states that the contained mail is deleted (``deletes_mail``). Renaming never touches mail.
"""

import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Annotated, Literal

from db.accessors import mail_account, mail_job, mail_message
from db.models.mail_account import MailAccount
from db.models.mail_message import PROVIDER_FOLDER
from pydantic import BaseModel, StringConstraints, model_validator

from api.mail import action_backends, providers
from api.mail.actions import ActionDeleteUnconfirmedError, ActionUnsupportedError, DestinationExistsError, FolderNotEmptyError
from api.mail.provider_folders import FolderProtectedError, ProviderFolder, imap_display_name

NAME_MAX = 120
FOLDER_DELETE_CLEANUP = "provider_folder_delete_cleanup"
_logger = logging.getLogger(__name__)
# A new name is one level: creating "a/b" would create more than one folder or label.
_NAME_PATTERN = r"^[^/\x00-\x1f\x7f]+$"
# An existing destination may be nested ("Projects/2026"): its current name is matched as it is.
_EXISTING_NAME_PATTERN = r"^[^\x00-\x1f\x7f]+$"


class FolderCleanupPending(RuntimeError):
    """The folder is absent at the provider, and index cleanup still needs to run."""


class ProviderDestination(BaseModel):
    """A folder or label at one account's provider, with the action proposed for it."""

    account_id: str
    # The current name; for create, the name to create.
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=NAME_MAX, pattern=_EXISTING_NAME_PATTERN)]
    kind: Literal["folder", "label"]
    # The provider's own id, filled in when the card is proposed or confirmed.
    id: str | None = None
    action: Literal["create", "rename", "delete"] = "create"
    # Rename only: the new name.
    new_name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=NAME_MAX, pattern=_NAME_PATTERN)] | None = None
    # Delete only: the card states that mail inside a folder is deleted with it.
    deletes_mail: bool = False

    @model_validator(mode="after")
    def validate_action(self):
        if self.action == "create":
            if self.new_name is not None or self.deletes_mail:
                raise ValueError("create takes neither a new name nor a mail deletion")
            if re.fullmatch(_NAME_PATTERN, self.name) is None:
                # Only a new name is held to one level; an existing nested name stays matchable.
                raise ValueError("a new destination name has one level, without a hierarchy separator")
        elif self.action == "rename":
            if self.new_name is None or self.deletes_mail:
                raise ValueError("rename takes exactly one new name")
            if self.new_name.casefold() == self.name.casefold():
                raise ValueError("the new name must differ from the current one")
        elif self.new_name is not None:
            raise ValueError("delete takes no new name")
        if self.action == "delete" and self.kind == "label" and self.deletes_mail:
            # Gmail keeps the mail when a label is deleted; the card never claims otherwise.
            raise ValueError("deleting a label never deletes mail")
        return self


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


async def rename_names(account: MailAccount, destination: ProviderDestination) -> list[str]:
    """Graph renames a display name within its parent; IMAP and Gmail use full names."""
    if account.provider == providers.MICROSOFT and destination.id:
        return await action_backends.GraphBackend(account).sibling_names(destination.id)
    return await existing_names(account)


def name_taken(existing: list[str], name: str) -> bool:
    """Providers treat destination names as unique case-insensitively."""
    return any(entry.casefold() == name.casefold() for entry in existing)


async def live_destinations(
    account: MailAccount, *, protected_folders: list[ProviderFolder] | None = None,
) -> list[ProviderFolder] | dict[str, str]:
    """List mutable destinations, optionally collecting protected folders for name resolution."""
    backend = _backend(account)
    if isinstance(backend, action_backends.LabelBackend):
        return await backend.list_user_labels()
    return await _mutable_folders(backend, protected_folders)


async def _mutable_folders(
    backend: action_backends.GraphBackend | action_backends.ImapBackend,
    protected_folders: list[ProviderFolder] | None = None,
) -> list[ProviderFolder]:
    if isinstance(backend, action_backends.GraphBackend):
        return await backend.list_folders(mutable_only=True, protected_folders=protected_folders)
    protected_ids: set[str] | None = set() if protected_folders is not None else None
    folders = await backend.list_folders(mutable_only=True, protected_ids=protected_ids)
    if protected_folders is not None and protected_ids:
        protected_folders.extend(ProviderFolder(id=wire, name=imap_display_name(wire)) for wire in protected_ids)
    return folders


def resolve_destination(live, name: str) -> ProviderDestination | None:
    """Find one live destination by name: exact match first, then case-insensitive.

    The result is a carrier for the found id and name (built without validation, so an existing
    nested name passes); the caller re-validates it with the action it proposes.
    """
    if isinstance(live, dict):
        if name in live.values():
            label_id = next(key for key, value in live.items() if value == name)
            return ProviderDestination.model_construct(account_id="", name=live[label_id], kind="label", id=label_id)
        folded = name.casefold()
        for label_id, label_name in live.items():
            if label_name.casefold() == folded:
                return ProviderDestination.model_construct(account_id="", name=label_name, kind="label", id=label_id)
        return None
    exact = [folder for folder in live if folder.name == name]
    if len(exact) == 1:
        return ProviderDestination.model_construct(account_id="", name=exact[0].name, kind="folder", id=exact[0].id)
    folded = name.casefold()
    matches = [folder for folder in live if folder.name.casefold() == folded]
    if len(matches) == 1:
        return ProviderDestination.model_construct(account_id="", name=matches[0].name, kind="folder", id=matches[0].id)
    return None


async def resolve(account: MailAccount, name: str) -> ProviderDestination | None:
    """Resolve one live destination, distinguishing protected folders from missing ones."""
    protected: list[ProviderFolder] = []
    live = await live_destinations(account, protected_folders=protected)
    if isinstance(live, list):
        live.extend(protected)
    found = resolve_destination(live, name)
    if found is not None:
        if any(folder.id == found.id for folder in protected):
            raise FolderProtectedError()
        found.account_id = account.id
    return found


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


async def rename_destination(account: MailAccount, destination: ProviderDestination) -> ProviderDestination:
    """Rename exactly one folder or label at the provider; mail inside is untouched.

    Raises :class:`DestinationExistsError` for a taken new name, :class:`LookupError` when the
    destination is gone and :class:`ActionUnsupportedError` where the account cannot rename.
    """
    if destination.kind != kind_for(account) or destination.new_name is None:
        raise ActionUnsupportedError()
    backend = _backend(account)
    if isinstance(backend, action_backends.LabelBackend):
        if not destination.id:
            raise LookupError("Provider label not found")
        renamed = await backend.rename_user_label(destination.id, destination.new_name)
        # name stays the original; the new name rides in new_name.
        return ProviderDestination(account_id=account.id, name=destination.name, kind="label", id=renamed["id"],
                                   action="rename", new_name=destination.new_name)
    folder = await _resolve_folder(backend, destination)
    if isinstance(backend, action_backends.GraphBackend):
        renamed = await backend.rename_folder(folder.id, destination.new_name)
    else:
        aliases = await backend.indexed_folder_aliases(folder.id)
        renamed = await backend.rename_mailbox(folder.id, destination.new_name)
        await mail_message.rename_provider_folder_key(
            account.id, PROVIDER_FOLDER + folder.id, PROVIDER_FOLDER + renamed.id, imap_aliases=aliases,
        )
    return ProviderDestination(account_id=account.id, name=destination.name, kind="folder", id=renamed.id,
                               action="rename", new_name=destination.new_name)


async def delete_destination(account: MailAccount, destination: ProviderDestination, *, proposal_id: str) -> None:
    """Delete the destination named in the confirmed card.

    A Gmail label is removed from its messages and the mail is kept. A Graph or IMAP folder is
    deleted only when empty, unless ``deletes_mail`` states that the contained mail is deleted
    with it. Raises :class:`FolderNotEmptyError` for a non-empty folder without that statement,
    :class:`LookupError` when the destination is gone and :class:`ActionUnsupportedError`
    where the account cannot delete.
    """
    if destination.kind != kind_for(account):
        raise ActionUnsupportedError()
    backend = _backend(account)
    if isinstance(backend, action_backends.LabelBackend):
        if not destination.id:
            raise LookupError("Provider label not found")
        await backend.delete_user_label(destination.id)
        return
    if not destination.id:
        raise LookupError("Provider folder not found")
    aliases = []
    if isinstance(backend, action_backends.GraphBackend):
        subtree = await backend.folder_delete_subtree(destination.id, destination.name)
        if not subtree:
            raise LookupError("Provider folder not found")
        folder_ids = [folder.id for folder in subtree]
    else:
        folder = await _resolve_folder(backend, destination)
        folder_ids = [folder.id]
        aliases = await backend.indexed_folder_aliases(folder.id)

    # Commit the validated IDs before dispatch. Recovery can run even if the request dies or
    # the local transaction fails. The job can check absence and clean the index, but never DELETE.
    now = datetime.now(timezone.utc)
    payload = {"account_id": account.id, "folder_ids": folder_ids}
    alias_cutoff = now if aliases else None
    if aliases:
        payload.update(imap_aliases=aliases, alias_indexed_before=now.isoformat())
    job = await mail_job.enqueue(FOLDER_DELETE_CLEANUP, payload, dedupe_key=f"{FOLDER_DELETE_CLEANUP}:{proposal_id}",
                                 run_after=now + timedelta(seconds=30))
    if job is None:
        raise RuntimeError("Provider folder cleanup could not be queued")
    try:
        if isinstance(backend, action_backends.GraphBackend):
            await backend.delete_folder(destination.id, deletes_mail=destination.deletes_mail)
        else:
            await backend.delete_mailbox(destination.id, deletes_mail=destination.deletes_mail)
    except ActionDeleteUnconfirmedError as unconfirmed:
        try:
            cleaned = await _clean_deleted_folders(account, backend, folder_ids, acknowledged=False,
                                                   imap_aliases=aliases, alias_indexed_before=alias_cutoff)
        except Exception as error:
            raise unconfirmed from error
        if not cleaned:
            raise
    except Exception:
        # Backends report uncertain dispatch results separately. Preserve the refusal even
        # if the database is unavailable when closing the cleanup receipt.
        try:
            await mail_job.cancel(job.id)
        except Exception as error:
            _logger.warning("Could not cancel folder delete cleanup (%s)", type(error).__name__)
        raise
    else:
        try:
            await _clean_deleted_folders(account, backend, folder_ids, acknowledged=True, started_at=now,
                                         imap_aliases=aliases, alias_indexed_before=alias_cutoff)
        except Exception as error:
            raise FolderCleanupPending() from error


async def _clean_deleted_folders(
    account: MailAccount, backend: action_backends.GraphBackend | action_backends.ImapBackend,
    folder_ids: list[str], *, acknowledged: bool, started_at: datetime | None = None,
    imap_aliases: list[str], alias_indexed_before: datetime | None,
) -> bool:
    """Remove only the selected account's folder keys whose deletion is established."""
    root_id, *children = folder_ids
    # An IMAP name can be reused. Leave rows indexed after the delete began or after the
    # current read-back began for a subsequent observation.
    indexed_before = started_at or datetime.now(timezone.utc)
    to_check = []
    if children:
        stored = set(await mail_message.stored_provider_folders(account.id))
        to_check = [child for child in children if PROVIDER_FOLDER + child in stored]
    if not acknowledged:
        # A filtered listing can omit an existing folder. Check the original ID, regardless
        # of its current name, role or position, before interpreting a lost response.
        if root_id not in await backend.missing_folder_ids([root_id]):
            return False
    # A child may have moved out of the subtree between the walk and the write.
    missing = await backend.missing_folder_ids(to_check) if to_check else set()
    keys = [PROVIDER_FOLDER + folder_id for folder_id in (root_id, *sorted(missing))]
    await mail_message.delete_folder(
        account.id, keys, provider_deleted=True,
        indexed_before=indexed_before if isinstance(backend, action_backends.ImapBackend) else None,
        imap_aliases=imap_aliases, alias_indexed_before=alias_indexed_before,
    )
    return True


async def reconcile_folder_delete(
    account_id: str, folder_ids: list[str], *, imap_aliases: list[str], alias_indexed_before: datetime | None,
) -> bool:
    """Retry index cleanup for a confirmed card, using only reads at the provider."""
    account = await mail_account.get_account(account_id)
    if account is None:
        return True
    backend = action_backends.folder_backend(account)
    if not isinstance(backend, action_backends.ImapBackend):
        imap_aliases = []
        alias_indexed_before = None
    stored = set(await mail_message.stored_provider_folders(
        account_id, imap_aliases=imap_aliases, alias_indexed_before=alias_indexed_before,
    ))
    if stored.isdisjoint(imap_aliases) and not any(PROVIDER_FOLDER + folder_id in stored for folder_id in folder_ids):
        return True
    return await _clean_deleted_folders(
        account, backend, folder_ids, acknowledged=False, imap_aliases=imap_aliases, alias_indexed_before=alias_indexed_before,
    )


class FolderCountUnavailable(FolderNotEmptyError):
    """The provider did not establish the folder's contents."""


async def check_delete_allowed(account: MailAccount, destination: ProviderDestination) -> None:
    """Check emptiness for the folder just resolved by the proposal tool.

    Confirmation resolves the live folder again and the backend checks the count before DELETE.
    """
    if destination.kind == "label" or destination.deletes_mail:
        return
    if not destination.id:
        raise LookupError("Provider folder not found")
    backend = action_backends.folder_backend(account)
    if isinstance(backend, action_backends.GraphBackend):
        messages, children = await backend.folder_item_count(destination.id)
        if messages or children:
            raise FolderNotEmptyError(destination.name)
        if messages is None or children is None:
            raise FolderCountUnavailable(destination.name)
    else:
        count = await backend.mailbox_message_count(destination.id)
        if count is None:
            raise FolderCountUnavailable(destination.name)
        if count:
            raise FolderNotEmptyError(destination.name)


async def _resolve_folder(backend: action_backends.GraphBackend | action_backends.ImapBackend, destination: ProviderDestination) -> ProviderFolder:
    """The live folder for a card: the original provider id and name must both match.

    A confirmed id that no longer carries the stored name is gone (renamed meanwhile); falling
    back to another folder that happens to carry the name would act on the wrong one.
    """
    protected: list[ProviderFolder] = []
    folders = await _mutable_folders(backend, protected)
    if any(folder.id == destination.id and folder.name == destination.name for folder in protected):
        raise FolderProtectedError()
    for folder in folders:
        if folder.id == destination.id and folder.name == destination.name:
            return folder
    raise LookupError("Provider folder not found")


__all__ = [
    "NAME_MAX",
    "ProviderDestination",
    "create_destination",
    "delete_destination",
    "rename_destination",
    "check_delete_allowed",
    "existing_names",
    "kind_for",
    "live_destinations",
    "name_taken",
    "resolve",
    "ActionUnsupportedError",
    "DestinationExistsError",
    "FolderNotEmptyError",
]
