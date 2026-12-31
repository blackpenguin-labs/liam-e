"""Optimistic index updates and provider-backed, single-use undo."""

import json
import logging
from collections.abc import Awaitable
from contextlib import nullcontext
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Literal

from db.accessors import mail_account as account_access
from db.accessors import mail_action as action_access
from db.accessors import mail_message as message_access
from db.models.mail_action import MailAction
from db.models.mail_account import MailAccount, gmail_studio
from fastapi import HTTPException
from db.models.mail_message import IMAP_RETIRED, PROVIDER_FOLDER, READ_ONLY_FOLDERS, MailMessage, folder_key_within_limit, stored_provider_destination_name
from sqlalchemy.exc import IntegrityError

from api.errors import refuse
from api.mail import action_capabilities, connector_throttle, connector_write_results as write_result, connectors, gmail_requests, providers
from api.mail.provider_folders import ProviderFolder

ActionKind = Literal["archive", "trash", "spam", "mark_read", "mark_unread", "restore", "flag", "unflag"]
FLAG_ACTIONS = frozenset({"flag", "unflag"})
READ_ACTIONS = frozenset({"mark_read", "mark_unread"})
FOLDER_ACTION_SOURCES = {
    "archive": ("INBOX",),
    "trash": ("INBOX", "ARCHIVE"),
    "spam": ("INBOX", "ARCHIVE"),
    "restore": ("ARCHIVE", "TRASH"),
}
FOLDER_ACTION_DESTINATIONS = {"archive": "ARCHIVE", "trash": "TRASH", "spam": "SPAM", "restore": "INBOX"}
logger = logging.getLogger(__name__)


class ActionFailedError(RuntimeError):
    """The provider could not complete an action."""


class ActionUpdateUnconfirmedError(ActionFailedError):
    """The connection was lost after a provider write may have started."""


class ActionDeleteUnconfirmedError(ActionFailedError):
    """A permanent delete may have changed the provider without a confirmed result."""


class ActionUndoUnconfirmedError(RuntimeError):
    """The provider acted, but its undo record could not be confirmed."""


class ActionPartialError(ActionFailedError):
    """The action failed, but the observed folder was reconciled in the index."""

    def __init__(self, folder: str, error_code: str | None = None, *, reconciled: bool = False, retryable: bool = False):
        super().__init__("The provider folder was reconciled after an incomplete action")
        self.folder = folder
        self.error_code = error_code
        self.reconciled = reconciled
        self.retryable = retryable
        self.outcome: Literal["reconciled", "partial"] = "reconciled" if reconciled else "partial"


class ActionUnsupportedError(RuntimeError):
    """The action is not supported for this message or provider."""


class DestinationAmbiguousError(LookupError):
    """Several live destinations of the account carry the supplied name."""


class DestinationNotMovableError(RuntimeError):
    """A built-in folder from the list tool (inbox, spam) that no rule can move mail to."""

    def __init__(self, special: str):
        self.special = special
        super().__init__(special)


class DestinationExistsError(RuntimeError):
    """The provider already has a folder or label with that name; nothing was created."""


class FolderNotEmptyError(RuntimeError):
    """The provider folder still holds mail and the card did not state that this mail is deleted."""


@dataclass
class UndoResult:
    restored: list[str] = field(default_factory=list)
    expired: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)
    error_code: str | None = None
    unsupported: list[str] = field(default_factory=list)
    retryable: list[str] = field(default_factory=list)
    unconfirmed: list[str] = field(default_factory=list)


async def write_connector_labels(account, message: MailMessage, *, added: list[str], removed: list[str]) -> None:
    """Keep connector writes inside the guarded action boundary."""
    from api.mail.connector_mailbox import inbox_only

    if "TRASH" in added or "TRASH" in removed:
        await connectors.move_trash_labels(account, message, added, removed)
        return
    target = {"target": message} if inbox_only(account) else {}
    for tool, labels in (("label_message", added), ("unlabel_message", removed)):
        if labels:
            await connectors.call_write_tool(account, tool, {"messageId": message.provider_uid, "labelIds": labels}, **target)


async def _write_provider_state(message: MailMessage, account: MailAccount, updates: dict, *, folder: str) -> None:
    """Merge a concurrent sync copy once; provider success must never be rolled back."""
    try:
        try:
            await message_access.set_state(message.id, **updates)
        except IntegrityError:
            if "provider_uid" not in updates or not await message_access.delete_duplicate(
                message.account_id, folder, updates["provider_uid"],
                keep_id=message.id, rfc_message_id=message.rfc_message_id,
            ):
                raise
            await message_access.set_state(message.id, **updates)
    except Exception as error:
        logger.warning("mail_action_index_write_failed provider=%s error=%s", provider_kind(account), type(error).__name__)
        raise


async def _reconcile_provider_labels(message: MailMessage, labels: list[str] | None) -> str | None:
    if labels is None:
        return None
    folder_labels = ("TRASH", "SPAM", "INBOX")
    observed = set(labels)
    current = set(json.loads(message.labels_json)) | {message.folder}
    folder = connectors.observed_folder(observed)
    if message.folder == folder and current.intersection(folder_labels) == observed.intersection(folder_labels):
        return None
    await message_access.commit_trash_move(message, {
        "folder": folder, "labels_json": json.dumps(sorted(observed)),
        "is_read": "UNREAD" not in observed, "is_flagged": "STARRED" in observed,
    })
    return folder


async def require_bulk_support(message_ids: list[str], kind: ActionKind) -> None:
    for account in await account_access.list_accounts():
        try:
            await action_capabilities.require_action(account, kind)
        except HTTPException:
            if await message_access.has_messages_from_accounts(message_ids, [account.id]):
                raise


async def apply_delete(message_id: str) -> None:
    """Permanently delete one trash message at the provider, then remove its index row.

    Only mail in the trash can be deleted permanently; anything else is refused. The step is
    irreversible: it records no undo action and runs only through a confirmed proposal, never a
    direct route.
    """
    from api.mail import action_backends

    message = await message_access.get_message(message_id, local_spam=True)
    if message is None:
        raise refuse(404, "message_not_found", "Die Mail ist nicht mehr da.")
    account = await account_access.get_account(message.account_id)
    if account is None:
        raise ActionUnsupportedError()
    await action_capabilities.require_action(account, action_capabilities.DELETE_ACTION)
    if message.folder != "TRASH":
        raise ActionUnsupportedError()
    backend = action_backends.backend_for(account)
    try:
        await backend.delete_permanently(message)
    except LookupError:
        # The provider no longer knows the message id: it is gone there, not deleted by this call.
        raise refuse(404, "message_not_found", "Die Mail ist nicht mehr da.") from None
    except (ActionDeleteUnconfirmedError, ActionUnsupportedError, HTTPException):
        raise
    except Exception as error:
        _log_action_failure(account, action_capabilities.DELETE_ACTION, type(error).__name__)
        raise ActionFailedError() from None
    try:
        await message_access.delete_message(message)
    except Exception as error:
        # A local storage error cannot undo a confirmed provider deletion.
        _log_action_failure(account, action_capabilities.DELETE_ACTION, type(error).__name__)


def provider_kind(account: MailAccount | None) -> str:
    """Return a fixed log value for the account's transport."""
    if getattr(account, "auth_type", None) == connectors.CONNECTOR:
        return "connector"
    provider = getattr(account, "provider", None)
    return provider if provider in (*providers.OAUTH_PROVIDERS, providers.IMAP) else "unknown"


def _log_action_failure(account: MailAccount, kind: ActionKind, code: str) -> None:
    logger.warning("Mail action failed action=%s provider=%s code=%s", kind, provider_kind(account), code)


async def apply_action(message_id: str, kind: ActionKind) -> MailAction:
    message = await message_access.get_message(message_id, local_spam=True)
    if message is None:
        raise refuse(404, "message_not_found", "Die Mail ist nicht mehr da.")
    account = await account_access.get_account(message.account_id)
    if account is None:
        raise ActionUnsupportedError()
    if gmail_studio(account):
        async with connector_throttle.action(account.id):
            latest = await message_access.get_message(message_id)
            if latest is None or latest.account_id != account.id:
                raise refuse(404, "message_not_found", "Die Mail ist nicht mehr da.")
            return await _apply_action(latest, account, kind)
    return await _apply_action(message, account, kind)


def move_source(folder: str) -> bool:
    return folder in {"INBOX", "ARCHIVE", "TRASH"} or folder.startswith(PROVIDER_FOLDER)


def unaddressable(message: MailMessage, account: MailAccount | None) -> bool:
    """Rows no provider action can address. An archive row that only remembers where the history
    scan saw its copy is one of them: that reference was matched by content and is no provider ID.

    One such row stays addressable: an IMAP row in the archive folder, left there by an archive
    action without COPYUID. It never held an ID of the archive mailbox, and every action finds
    its mail by Message-ID as before (`action_backends._message_uid`), never by the reference.
    """
    if message.folder in {"IMAP_DELETED", IMAP_RETIRED, "SENT", *READ_ONLY_FOLDERS}:
        return True
    by_message_id = account is not None and account.provider == providers.IMAP and message.folder == "ARCHIVE"
    return message.provider_uid.startswith(message_access.SEEN_IN_ARCHIVE) and not by_message_id


async def _commit_action(action: MailAction, account: MailAccount, write: Awaitable[None]) -> MailAction:
    """After a write error, recover this operation's undo row by its preassigned ID."""
    action_id = action.id
    kind = action.kind
    try:
        await write
    except Exception as error:
        try:
            stored = await action_access.get_many([action_id])
        except Exception as read_error:
            logger.warning("mail_action_receipt_unread kind=%s provider=%s error=%s",
                           kind, provider_kind(account), type(read_error).__name__)
        else:
            if stored:
                return stored[0]
        logger.warning("mail_action_receipt_unconfirmed kind=%s provider=%s error=%s",
                       kind, provider_kind(account), type(error).__name__)
        raise ActionUndoUnconfirmedError() from None
    return action


async def apply_provider_move(message: MailMessage, account: MailAccount, folder: ProviderFolder) -> MailAction:
    """Keep the original row and bind Undo to the confirmed destination."""
    from api.mail.action_backends import folder_backend

    if not folder_key_within_limit(folder.key):
        # Refused before anything happens at the provider: the database cannot index a longer
        # key, so no move may store it and discovery does not offer it.
        raise refuse(422, "folder_key_too_long", "Dieser Ordnername ist zu lang zum Speichern.")
    await action_capabilities.require_action(account, "move")
    if (message.account_id != account.id or message.unverified_connector or not move_source(message.folder)
            or unaddressable(message, account) or message.folder == folder.key):
        raise ActionUnsupportedError()
    updates = await folder_backend(account).move(message, folder.key, target_id=folder.id)
    previous = {"folder": message.folder, "moved_to": folder.key}
    action = MailAction(message_id=message.id, account_id=message.account_id, kind="move",
                        previous_json=json.dumps(previous))
    return await _commit_action(action, account,
                                message_access.commit_trash_move(message, {**updates, "folder": folder.key}, action=action))


async def apply_provider_labels(
    message: MailMessage, kind: Literal["move", "label"], *, add: set[str], remove: set[str],
) -> MailAction:
    from api.mail.action_backends import LabelBackend

    account = await account_access.get_account(message.account_id)
    if account is None or message.unverified_connector or unaddressable(message, account):
        raise ActionUnsupportedError()
    # A move alone no longer implies that this account can write Gmail labels.
    await action_capabilities.require_action(account, "label")
    updates, inverse = await LabelBackend(account).change_user_labels(
        message, add=add, remove=remove | ({"INBOX"} if kind == "move" else set()), move=kind == "move")
    action = MailAction(message_id=message.id, account_id=message.account_id, kind=kind,
                        previous_json=json.dumps({"label_inverse": inverse}))
    return await _commit_action(action, account, message_access.commit_trash_move(message, updates, action=action))


async def resolve_rule_destination(rule, account) -> ProviderFolder | str:
    """Resolve a rule's stored provider destination against the account's live inventory.

    Returns the named provider folder, or the Gmail label id. Raises
    :class:`ActionUnsupportedError` when the account has no such destination type or the
    destination no longer exists at the provider; nothing has been sent in that case.
    """
    from api.mail import action_backends

    if getattr(rule, "provider_folder", None):
        backend = action_backends.folder_backend(account)
        folder = next((item for item in await backend.list_folders() if item.key == rule.provider_folder), None)
        if folder is None:
            raise ActionUnsupportedError()
        return folder
    label_id = getattr(rule, "provider_label_id", None)
    if label_id:
        live = await action_backends.LabelBackend(account).list_user_labels()
        if label_id not in live:
            raise ActionUnsupportedError()
        return label_id
    raise ActionUnsupportedError()


def destination_fits_account(rule, account) -> bool:
    """A named folder fits Outlook and IMAP accounts, a Gmail label own-OAuth Gmail only."""
    if getattr(rule, "provider_folder", None):
        return account.provider in (providers.MICROSOFT, providers.IMAP)
    if getattr(rule, "provider_label_id", None):
        return (account.provider, account.auth_type) == (providers.GOOGLE, "oauth2")
    return True


async def resolve_rule_destination_names(rule, account) -> dict[str, str]:
    """Resolve the rule's stored provider key against the account's live inventory for saving.

    Returns the canonical name fields (``provider_folder_name`` or ``provider_label_name``) taken
    from that inventory; the stored key decides, a caller-supplied name is never trusted. Raises
    :class:`ActionUnsupportedError` when the destination does not fit the account or its key is
    not in the live inventory.
    """
    from api.mail import action_backends

    if not destination_fits_account(rule, account):
        raise ActionUnsupportedError()
    if getattr(rule, "provider_folder", None):
        folder = next((item for item in await action_backends.folder_backend(account).list_folders()
                       if item.key == rule.provider_folder), None)
        if folder is None:
            raise ActionUnsupportedError()
        return {"provider_folder": folder.key, "provider_folder_name": stored_provider_destination_name(folder.name)}
    label_id = getattr(rule, "provider_label_id", None)
    if label_id:
        live = await action_backends.LabelBackend(account).list_user_labels()
        if label_id not in live:
            raise ActionUnsupportedError()
        return {"provider_label_id": label_id, "provider_label_name": stored_provider_destination_name(live[label_id])}
    raise ActionUnsupportedError()


async def resolve_named_rule_destination(account, *, folder_name: str = "", label_name: str = "") -> dict[str, str | None | bool]:
    """Resolve a chat-supplied destination *name* against the account's live inventory.

    The list tools return names only, so the model names the destination and the server resolves
    it here: the returned fields carry the stored key or id together with the inventory's name
    (shortened to the shared bound a rule stores), and clear the other destination kind. A
    built-in folder from the list tool means its own action — the archive folder means the
    archive action, the trash folder the trash action — while inbox and spam raise
    :class:`DestinationNotMovableError`, because no rule moves mail into them. Raises
    :class:`ActionUnsupportedError` when the destination kind does not fit the account,
    :class:`DestinationAmbiguousError` when several live destinations carry the name and
    :class:`LookupError` when none does.
    """
    from api.mail import action_backends

    if folder_name:
        if account.provider not in (providers.MICROSOFT, providers.IMAP):
            raise ActionUnsupportedError()
        matches = [folder for folder in await action_backends.folder_backend(account).list_folders()
                   if folder.name == folder_name]
        if len(matches) > 1:
            raise DestinationAmbiguousError(folder_name)
        if not matches:
            raise LookupError(folder_name)
        folder = matches[0]
        cleared = {"provider_folder": None, "provider_folder_name": "",
                   "provider_label_id": None, "provider_label_name": ""}
        if folder.special == "ARCHIVE":
            # The archive folder from the list tool means the archive action, not a named move.
            return {**cleared, "archive": True}
        if folder.special == "TRASH":
            return {**cleared, "trash": True}
        if folder.special:
            # Inbox and spam are no destination a rule moves mail to.
            raise DestinationNotMovableError(folder.special)
        return {"provider_folder": folder.key,
                "provider_folder_name": stored_provider_destination_name(folder.name),
                "provider_label_id": None, "provider_label_name": ""}
    if label_name:
        if (account.provider, account.auth_type) != (providers.GOOGLE, "oauth2"):
            raise ActionUnsupportedError()
        live = await action_backends.LabelBackend(account).list_user_labels()
        matches = [(label_id, name) for label_id, name in live.items() if name == label_name]
        if len(matches) > 1:
            raise DestinationAmbiguousError(label_name)
        if not matches:
            raise LookupError(label_name)
        label_id, name = matches[0]
        return {"provider_label_id": label_id, "provider_label_name": stored_provider_destination_name(name),
                "provider_folder": None, "provider_folder_name": ""}
    raise ActionUnsupportedError()


async def apply_rule_destination(message_id: str, destination: ProviderFolder | str, account) -> MailAction:
    """Dispatch one destination action of a rule: move to its provider folder or set its Gmail label."""
    message = await message_access.get_message(message_id)
    if message is None:
        raise refuse(404, "message_not_found", "Die Mail ist nicht mehr da.")
    if isinstance(destination, ProviderFolder):
        return await apply_provider_move(message, account, destination)
    return await apply_provider_labels(message, "label", add={destination}, remove=set())


async def _apply_action(message: MailMessage, account: MailAccount, kind: ActionKind) -> MailAction:
    from api.mail import action_backends

    message_id = message.id
    await action_capabilities.require_action(account, kind)
    if unaddressable(message, account):
        raise ActionUnsupportedError()
    retry_partial_trash = (kind == "trash" and gmail_studio(account) and message.folder == "TRASH"
                           and {"INBOX", "TRASH"} <= set(json.loads(message.labels_json)))
    if kind in FOLDER_ACTION_SOURCES and message.folder not in FOLDER_ACTION_SOURCES[kind] and not retry_partial_trash:
        raise ActionUnsupportedError()
    backend = action_backends.backend_for(account)
    native_gmail = isinstance(backend, action_backends.LabelBackend) and not backend.connector
    previous = {key: getattr(message, key) for key in ("folder", "is_read", "provider_uid", "labels_json")}
    changes = {"folder": FOLDER_ACTION_DESTINATIONS[kind]} if kind in FOLDER_ACTION_SOURCES else {"is_read": kind == "mark_read"}
    if kind in FLAG_ACTIONS:
        changes = {"is_flagged": kind == "flag"}
        # Undo reverses the flag alone; a read state synced in the meantime stays.
        previous["is_flagged"] = message.is_flagged
        del previous["is_read"]
    if gmail_studio(account) or kind == "trash" or (kind == "restore" and message.folder == "TRASH"):
        try:
            updates = await backend.apply(message, kind)
        except (ActionUnsupportedError, ActionUpdateUnconfirmedError, HTTPException):
            raise
        except connector_throttle.RateLimited as error:
            if not native_gmail:
                _log_action_failure(account, kind, connector_throttle.CODE)
            folder = await _reconcile_provider_labels(message, error.labels)
            if folder is not None:
                raise ActionPartialError(folder, connector_throttle.CODE, retryable=error.retryable) from None
            raise
        except write_result.PermissionMissing as error:
            folder = await _reconcile_provider_labels(message, error.labels)
            if folder is not None:
                raise ActionPartialError(folder, error.code, reconciled=error.provider_unchanged) from None
            raise
        except connectors.LabelChangeUnconfirmed as error:
            folder = await _reconcile_provider_labels(message, error.labels)
            if folder is not None:
                raise ActionPartialError(folder, reconciled=error.provider_unchanged) from None
            _log_action_failure(account, kind, type(error).__name__)
            raise ActionFailedError() from None
        except Exception as error:
            _log_action_failure(account, kind, type(error).__name__)
            raise ActionFailedError() from None
        observed = updates.pop("connector_previous", {})
        # Undo restores only what the action changed, as the provider had it just before.
        observed.pop("is_read" if kind in FLAG_ACTIONS else "is_flagged", None)
        previous.update(observed)
        action = MailAction(message_id=message.id, account_id=account.id, kind=kind, previous_json=json.dumps(previous))
        return await _commit_action(action, account, message_access.commit_trash_move(message, changes | updates, action=action))
    if kind in FLAG_ACTIONS:
        # The index may be older than the provider; Undo must restore what the provider had.
        try:
            if isinstance(backend, action_backends.GraphBackend):
                status = await backend.flag_status(message)
                previous.update(is_flagged=status == "flagged", flag_status=status)
            else:
                previous["is_flagged"] = await backend.is_flagged(message)
        except (ActionUnsupportedError, gmail_requests.RateLimited):
            raise
        except Exception as error:
            _log_action_failure(account, kind, type(error).__name__)
            raise ActionFailedError() from None
    optimistic_written = False
    try:
        # Gmail retries can outlive a poll. Publish the change only after Gmail accepts it.
        if not native_gmail:
            await message_access.set_state(message_id, **changes)
            optimistic_written = True
        updates = await backend.apply(message, kind)
    except Exception as error:
        if optimistic_written:
            # A concurrent move may have changed folder and provider ID; a flag change only owns the flag.
            await message_access.set_state(message_id, **(
                {"is_flagged": previous["is_flagged"]} if kind in FLAG_ACTIONS else previous))
        if isinstance(error, (ActionUnsupportedError, ActionUpdateUnconfirmedError, write_result.PermissionMissing, gmail_requests.RateLimited)):
            raise
        _log_action_failure(account, kind, type(error).__name__)
        raise ActionFailedError() from None
    if kind in FLAG_ACTIONS:
        updates.pop("provider_uid", None)
        # A poll may have committed the old flag while the provider was being changed.
        await message_access.publish_flag(message, changes | updates)
    else:
        if native_gmail:
            updates = changes | updates
        await _write_provider_state(message, account, updates, folder=changes.get("folder", message.folder))
    action = MailAction(message_id=message.id, account_id=message.account_id, kind=kind, previous_json=json.dumps(previous))
    return await _commit_action(action, account, action_access.save(action))


def _aware(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value


@gmail_requests.bulk()
async def undo_actions(action_ids: list[str], *, now: datetime) -> UndoResult:
    result = UndoResult()
    rows = await action_access.get_many(action_ids)
    single = len(set(action_ids)) == 1
    known = {row.id for row in rows}
    result.skipped.extend(key for key in dict.fromkeys(action_ids) if key not in known)
    for action in sorted(rows, key=lambda row: (_aware(row.created_at), row.id), reverse=True):
        account = await account_access.get_account(action.account_id)
        serialized = account is not None and gmail_studio(account)
        async with (connector_throttle.action(action.account_id) if serialized else nullcontext()):
            if serialized:
                fresh = await action_access.get_many([action.id])
                if not fresh:
                    result.skipped.append(action.id)
                    continue
                action, = fresh
                account = await account_access.get_account(action.account_id)
            # Keep the single-token unsupported response. Groups resolve capabilities per token.
            if single and account is not None and action.undone_at is None:
                try:
                    await action_capabilities.require_action(account, action.kind)
                except HTTPException as error:
                    if error.status_code != 403:
                        raise
            await _undo_action(action, account, result, now)
    if result.unsupported and not result.restored and len(result.unsupported) == len(result.failed):
        result.error_code = action_capabilities.ERROR_CODE
    return result


async def _undo_action(action: MailAction, account: MailAccount | None, result: UndoResult, now: datetime) -> None:
    from api.mail import action_backends

    message = await message_access.get_message(action.message_id, local_spam=True)
    if action.undone_at is not None or message is None:
        result.skipped.append(action.id)
        return
    if _aware(action.created_at) < _aware(now) - timedelta(hours=24):
        result.expired.append(action.id)
        return
    folder_action = action.kind in FOLDER_ACTION_DESTINATIONS or action.kind == "move"
    latest = await action_access.latest_open(action.message_id, excluding=READ_ACTIONS if folder_action else frozenset())
    if latest is None or latest.id != action.id:
        result.skipped.append(action.id)
        return
    if not await action_access.mark_undone(action.id, now):
        result.skipped.append(action.id)
        return
    try:
        if account is None:
            raise ActionUnsupportedError()
        await action_capabilities.require_action(account, action.kind)
        previous = json.loads(action.previous_json)
        # This provider evidence belongs to the action, not the message being restored.
        previous.pop("trash_inbox_uid", None)
        previous.pop("imap_source_uidvalidity", None)
        previous.pop("moved_to_name", None)
        if action.kind in FLAG_ACTIONS:
            # The inverse is a flag action on the message where it is now; folder and read state stay.
            status = previous.get("flag_status")
            previous = {"is_flagged": previous["is_flagged"]}
            backend = action_backends.backend_for(account)
            if status is not None and isinstance(backend, action_backends.GraphBackend):
                updates = await backend.restore_flag(message, status)
            else:
                updates = await backend.apply(message, "flag" if previous["is_flagged"] else "unflag")
            updates.pop("connector_previous", None)
            updates.pop("provider_uid", None)
        elif action.kind == "move" and "moved_to" in previous:
            if message.account_id != account.id or message.folder != previous.pop("moved_to"):
                raise ActionUnsupportedError()
            updates = await action_backends.folder_backend(account).move(message, previous["folder"])
        elif action.kind in action_capabilities.DESTINATION_ACTIONS:
            await action_capabilities.require_action(account, "label")
            inverse = previous.pop("label_inverse")
            updates, _ = await action_backends.LabelBackend(account).change_user_labels(
                message, add=set(inverse["add"]), remove=set(inverse["remove"]))
        else:
            if folder_action:
                previous.pop("is_read", None)
            backend = action_backends.backend_for(account)
            if gmail_studio(account) and isinstance(backend, action_backends.LabelBackend):
                updates = await backend.revert(message, previous, kind=action.kind)
            elif action.kind in READ_ACTIONS:
                # The folder action may already have been undone, changing the provider ID.
                previous = {"is_read": previous["is_read"]}
                updates = await backend.apply(message, "mark_read" if previous["is_read"] else "mark_unread")
                updates.pop("provider_uid", None)
            else:
                updates = await backend.revert(message, previous)
    except (connectors.LabelChangeUnconfirmed, write_result.PermissionMissing, connector_throttle.RateLimited) as error:
        if isinstance(error, write_result.PermissionMissing):
            result.error_code = error.code
        elif isinstance(error, connector_throttle.RateLimited):
            result.error_code = result.error_code or connector_throttle.CODE
            (result.retryable if error.retryable else result.unconfirmed).append(action.id)
            assert account is not None
            _log_action_failure(account, action.kind, connector_throttle.CODE)
        try:
            await _reconcile_provider_labels(message, error.labels)
        finally:
            await action_access.release(action.id)
        result.failed.append(action.id)
    except Exception as error:
        if isinstance(error, HTTPException) and isinstance(error.detail, dict):
            code = error.detail.get("code")
            if code == write_result.PERMISSION_MISSING:
                result.error_code = code
            elif error.status_code == 409 and code == action_capabilities.ERROR_CODE:
                result.unsupported.append(action.id)
        logger.warning("mail_action_undo_failed provider=%s error=%s", provider_kind(account), type(error).__name__)
        await action_access.release(action.id)
        result.failed.append(action.id)
    else:
        if (action.kind in action_capabilities.DESTINATION_ACTIONS or gmail_studio(account)
                or action.kind == "trash" or (action.kind == "restore" and previous["folder"] == "TRASH")):
            await message_access.commit_trash_move(message, previous | updates, undo_id=action.id)
        elif action.kind in FLAG_ACTIONS:
            await message_access.publish_flag(message, previous | updates)
        else:
            await _write_provider_state(message, account, previous | updates, folder=previous.get("folder", message.folder))
        result.restored.append(action.id)
