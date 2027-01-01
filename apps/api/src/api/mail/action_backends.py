"""Provider mutations; callers retain the pre-action index snapshot for undo."""

import asyncio
import imaplib
import json
import re
from collections.abc import Callable
from contextlib import AbstractContextManager, contextmanager, suppress
from contextvars import ContextVar
from functools import partial
from typing import Protocol
from urllib.parse import quote

import httpx
from db.accessors import mail_message as message_access
from db.models.mail_account import MailAccount, gmail_studio
from db.models.mail_message import IMAP_RETIRED, PROVIDER_FOLDER, MailMessage, folder_key_within_limit

from api.mail import action_capabilities, connectors, gmail_requests, netguard, providers, service, transport
from api.mail.actions import (
    FLAG_ACTIONS, FOLDER_ACTION_DESTINATIONS, FOLDER_ACTION_SOURCES, ActionDeleteUnconfirmedError, ActionKind, ActionUnsupportedError, ActionUpdateUnconfirmedError, DestinationExistsError, FolderNotEmptyError, write_connector_labels,
)
from api.mail.seed_ids import is_seed_account
from api.mail.provider_folders import (
    GRAPH_FOLDERS, FolderProtectedError, ProviderFolder, graph_folders, imap_display_name,
    imap_hierarchy_delimiter, imap_listing_entries, imap_mailboxes, imap_sent_or_drafts_role, imap_wire_name,
)


_GMAIL_FOLDER_UNDO_ACTIONS: dict[tuple[ActionKind, str], ActionKind] = {
    ("archive", "INBOX"): "restore",
    ("trash", "INBOX"): "restore",
    ("trash", "ARCHIVE"): "restore",
    ("restore", "ARCHIVE"): "archive",
    ("restore", "TRASH"): "trash",
}


class ProviderBackend(Protocol):
    async def is_flagged(self, message: MailMessage) -> bool: ...
    async def apply(self, message: MailMessage, kind: ActionKind) -> dict: ...
    async def revert(self, message: MailMessage, previous: dict) -> dict: ...
    async def delete_permanently(self, message: MailMessage) -> None: ...


def backend_for(account: MailAccount) -> ProviderBackend:
    if is_seed_account(account.id):
        return IndexBackend()
    if account.auth_type == connectors.CONNECTOR:
        return LabelBackend(account, connector=True)
    if account.provider == providers.IMAP:
        return ImapBackend(account)
    if account.provider == providers.GOOGLE:
        return LabelBackend(account)
    if account.provider == providers.MICROSOFT:
        return GraphBackend(account)
    raise ActionUnsupportedError()


class IndexBackend:
    async def is_flagged(self, message: MailMessage) -> bool:
        return message.is_flagged

    async def apply(self, message: MailMessage, kind: ActionKind) -> dict:
        return {}

    async def revert(self, message: MailMessage, previous: dict) -> dict:
        return {}

    async def delete_permanently(self, message: MailMessage) -> None:
        # Sample accounts never reach a provider: the caller removes the index row alone.
        return None


async def _headers(account: MailAccount) -> dict[str, str]:
    credentials = await service.load_credentials(account)
    return {"Authorization": f"Bearer {await service.valid_access_token(account, credentials)}"}


class LabelBackend:
    def __init__(self, account: MailAccount, *, connector: bool = False):
        self.account = account
        self.connector = connector

    async def _action_headers(self) -> dict[str, str]:
        gmail_requests.check(self.account.id)
        return await _headers(self.account)

    async def is_flagged(self, message: MailMessage) -> bool:
        """Read the live mark, as the index only knows the last sync. Gmail Studio reads it while writing."""
        if self.connector:
            return message.is_flagged
        headers = await self._action_headers()
        async with httpx.AsyncClient(timeout=30, base_url=providers.GMAIL_API, headers=headers) as client:
            response = await self._request(client, 20, "GET", f"/messages/{quote(message.provider_uid, safe='')}", params={"format": "minimal"})
            return "STARRED" in response.json().get("labelIds", [])

    async def list_user_labels(self, *, paced: bool = False) -> dict[str, str]:
        return {label["id"]: label["name"] for label in (await self.label_inventory(paced=paced))["labels"]
                if label["type"] == "user"}

    async def label_inventory(self, *, paced: bool = False) -> dict:
        headers = await self._action_headers() if paced else await _headers(self.account)
        async with httpx.AsyncClient(timeout=30, base_url=providers.GMAIL_API, headers=headers) as client:
            if paced:
                response = await self._request(client, 1, "GET", "/labels")
            else:
                response = await client.get("/labels")
                response.raise_for_status()
            return response.json()

    async def list_label_names(self) -> list[str]:
        """All label names including system labels (INBOX, TRASH, ...); duplicate checks only.

        The move and label inventory keeps using :meth:`list_user_labels`, which stays user-only.
        """
        headers = await _headers(self.account)
        async with httpx.AsyncClient(timeout=30, base_url=providers.GMAIL_API, headers=headers) as client:
            response = await client.get("/labels")
            response.raise_for_status()
            return [label["name"] for label in response.json()["labels"]]

    async def create_user_label(self, name: str) -> dict:
        """``users.labels.create`` for own-OAuth Gmail; the Studio connector offers no such tool."""
        if self.connector:
            raise ActionUnsupportedError()
        headers = await _headers(self.account)
        async with httpx.AsyncClient(timeout=30, base_url=providers.GMAIL_API, headers=headers) as client:
            response = await client.post("/labels", json={
                "name": name, "labelListVisibility": "labelShow", "messageListVisibility": "show"})
            if response.status_code == 409:
                raise DestinationExistsError(name)
            response.raise_for_status()
            label = response.json()
            label_id = label.get("id")
            if not isinstance(label_id, str) or not label_id:
                raise RuntimeError("Gmail label creation unconfirmed")
            return {"id": label_id, "name": label.get("name") or name}

    async def rename_user_label(self, label_id: str, name: str) -> dict:
        """``users.labels.patch`` for own-OAuth Gmail; the Studio connector offers no such tool.

        Renaming keeps every message that carries the label.
        """
        if self.connector:
            raise ActionUnsupportedError()
        headers = await _headers(self.account)
        async with httpx.AsyncClient(timeout=30, base_url=providers.GMAIL_API, headers=headers) as client:
            response = await client.patch(f"/labels/{quote(label_id, safe='')}", json={"name": name})
            if response.status_code == 409:
                raise DestinationExistsError(name)
            if response.status_code == 404:
                raise LookupError("Gmail label not found")
            response.raise_for_status()
            label = response.json()
            label_name = label.get("name")
            if not isinstance(label_name, str) or not label_name:
                raise RuntimeError("Gmail label rename unconfirmed")
            return {"id": label.get("id") or label_id, "name": label_name}

    async def delete_user_label(self, label_id: str) -> None:
        """``users.labels.delete``; Gmail keeps the messages, only the label is removed."""
        if self.connector:
            raise ActionUnsupportedError()
        headers = await _headers(self.account)
        async with httpx.AsyncClient(timeout=30, base_url=providers.GMAIL_API, headers=headers) as client:
            response = await client.delete(f"/labels/{quote(label_id, safe='')}")
            if response.status_code == 404:
                raise LookupError("Gmail label not found")
            response.raise_for_status()

    async def delete_permanently(self, message: MailMessage) -> None:
        """``users.messages.delete`` (``DELETE /messages/{id}``): permanent, no undo; only trash mail.

        The Studio connector offers no delete tool, so its accounts stay unsupported. The TRASH
        label is read at the provider right before deleting: a local index that still says trash
        does not make a message deletable.
        """
        if self.connector:
            raise ActionUnsupportedError()
        credentials = await service.load_credentials(self.account)
        token = await service.valid_access_token(self.account, credentials)
        if not providers.gmail_full_mail_granted(credentials):
            raise action_capabilities.unsupported()
        path = f"/messages/{quote(message.provider_uid, safe='')}"
        async with httpx.AsyncClient(timeout=30, base_url=providers.GMAIL_API,
                                     headers={"Authorization": f"Bearer {token}"}, trust_env=False) as client:
            response = await client.get(path, params={"format": "minimal"})
            if response.status_code == 404:
                raise LookupError("Gmail message not found")
            response.raise_for_status()
            labels = response.json().get("labelIds")
            if not isinstance(labels, list) or "TRASH" not in labels:
                raise ActionUnsupportedError()
            try:
                response = await client.delete(path)
            except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout):
                raise  # The DELETE could not be dispatched.
            except httpx.RequestError:
                raise ActionDeleteUnconfirmedError() from None
            if response.status_code == 408 or response.is_server_error:
                raise ActionDeleteUnconfirmedError()
            if response.status_code == 404:
                raise LookupError("Gmail message not found")
            response.raise_for_status()
            if response.status_code not in (200, 204):
                raise ActionDeleteUnconfirmedError()

    async def change_user_labels(
        self, message: MailMessage, *, add: set[str], remove: set[str], move: bool = False,
    ) -> tuple[dict, dict]:
        """Return confirmed index fields and the inverse of this specific change."""
        headers = await self._action_headers()
        path = f"/messages/{quote(message.provider_uid, safe='')}"
        async with httpx.AsyncClient(timeout=30, base_url=providers.GMAIL_API, headers=headers) as client:
            response = await self._request(client, 20, "GET", path, params={"format": "minimal"})
            current = set(response.json().get("labelIds", []))
            if move and connectors.observed_folder(current) != "INBOX":
                raise ActionUnsupportedError()
            added, removed = add - current, remove & current
            labels = current
            if added or removed:
                labels = set((await self._modify(client, path, sorted(added), sorted(removed))).json().get("labelIds", []))
                if not added <= labels or removed & labels:
                    raise RuntimeError("Gmail label change unconfirmed")
        updates = {"folder": connectors.observed_folder(labels), "is_read": "UNREAD" not in labels,
                   "is_flagged": "STARRED" in labels, "labels_json": json.dumps(sorted(labels))}
        return updates, {"add": sorted(removed), "remove": sorted(added)}

    async def _request(self, client: httpx.AsyncClient, units: int, method: str, path: str, **kwargs) -> httpx.Response:
        return await gmail_requests.request(client, self.account.id, units, method, path, **kwargs)

    async def _modify(self, client: httpx.AsyncClient, path: str, added: list[str], removed: list[str]) -> httpx.Response:
        return await self._request(client, 5, "POST", path + "/modify", json={"addLabelIds": added, "removeLabelIds": removed})

    async def apply(self, message: MailMessage, kind: ActionKind) -> dict:
        # Folder state remains authoritative even if a connector omitted labels.
        current = set(json.loads(message.labels_json))
        if message.folder in ("INBOX", "TRASH", "SPAM"):
            current.add(message.folder)
        if kind == "archive":
            desired = sorted(current - {"INBOX"})
        elif kind == "trash":
            desired = sorted((current - {"INBOX"}) | {"TRASH"})
        elif kind == "spam":
            desired = sorted((current - {"INBOX"}) | {"SPAM"})
        elif kind == "restore":
            desired = sorted((current - {"TRASH"}) | {"INBOX"} | (set() if message.is_read else {"UNREAD"}))
        elif kind == "flag":
            current.discard("STARRED")
            desired = sorted(current | {"STARRED"})
        elif kind == "unflag":
            current.add("STARRED")
            desired = sorted(current - {"STARRED"})
        elif kind == "mark_read":
            current.add("UNREAD")
            desired = sorted(current - {"UNREAD"})
        else:
            current.discard("UNREAD")
            desired = sorted(current | {"UNREAD"})
        return await self._change(message, current, set(desired), kind=kind)

    async def revert(self, message: MailMessage, previous: dict, *, kind: ActionKind | None = None) -> dict:
        if gmail_studio(self.account):
            if kind in {"mark_read", "mark_unread"}:
                saved_read = previous["is_read"]
                # A flag the original action left alone only needs a refresh.
                read_status = saved_read if saved_read != (kind == "mark_read") else None
                return await self._change(message, set(), set(), undo_action=kind, read_status=read_status)
            destination = previous["folder"]
            undo_action = _GMAIL_FOLDER_UNDO_ACTIONS.get((kind, destination)) if kind is not None else None
            if undo_action is None:
                raise ActionUnsupportedError()
            return await self._change(
                message, set(), set(), undo_action=undo_action, destination=destination,
                undo_source=FOLDER_ACTION_DESTINATIONS[kind])

        current = set(json.loads(message.labels_json))
        desired = set(json.loads(previous["labels_json"]))
        if message.folder in ("INBOX", "TRASH", "SPAM"):
            current.add(message.folder)
        desired.difference_update({"INBOX", "TRASH", "SPAM", "UNREAD"})
        if previous["folder"] in ("INBOX", "TRASH", "SPAM"):
            desired.add(previous["folder"])
        if "is_read" not in previous:
            # Keep UNREAD out of the provider label changes for a folder inverse.
            desired.update(current & {"UNREAD"})
            await self._change(message, current, desired)
            desired.discard("UNREAD")
            if not message.is_read:
                desired.add("UNREAD")
            return {"labels_json": json.dumps(sorted(desired))}
        if not previous["is_read"]:
            desired.add("UNREAD")
        await self._change(message, current, desired)
        return {"labels_json": previous["labels_json"]}

    async def _change(
        self, message: MailMessage, current: set[str], desired: set[str], *,
        kind: ActionKind | None = None, undo_action: ActionKind | None = None,
        destination: str | None = None, read_status: bool | None = None, undo_source: str | None = None,
    ) -> dict:
        trash_transition = ("TRASH" in desired) != (message.folder == "TRASH")
        if kind == "trash" or (undo_action is None and kind in (None, "restore") and trash_transition):
            # Reassert both folder labels. Legacy copies can contain contradictory labels.
            folder_labels = {"TRASH", "INBOX"}
            current = (current - folder_labels) | (folder_labels - desired)
        added, removed = sorted(desired - current), sorted(current - desired)
        if gmail_studio(self.account):
            action = kind or undo_action
            if action is None:
                raise ActionUnsupportedError()
            if read_status is not None:
                action = "mark_read" if read_status else "mark_unread"
            if kind in FOLDER_ACTION_DESTINATIONS:
                destination = FOLDER_ACTION_DESTINATIONS[kind]
            before, labels = await connectors.change_gmail_labels(
                self.account, message, added, removed, action=action, destination=destination,
                source_folders=(undo_source,) if undo_source is not None else FOLDER_ACTION_SOURCES.get(action),
                read_status=read_status, folder_undo=undo_source is not None)
            updates = {"folder": connectors.observed_folder(labels), "is_read": "UNREAD" not in labels,
                       "is_flagged": "STARRED" in labels, "labels_json": json.dumps(sorted(labels))}
            if kind is not None:
                updates["connector_previous"] = {
                    "folder": connectors.observed_folder(before), "is_read": "UNREAD" not in before,
                    "labels_json": json.dumps(sorted(before)), "is_flagged": "STARRED" in before,
                }
            return updates
        if self.connector:
            await write_connector_labels(self.account, message, added=added, removed=removed)
        else:
            headers = await self._action_headers()
            path = f"/messages/{quote(message.provider_uid, safe='')}"
            async with httpx.AsyncClient(timeout=30, base_url=providers.GMAIL_API, headers=headers) as client:
                untrashed = None
                if kind == "trash" or ("TRASH" in added):
                    await self._request(client, 20, "POST", path + "/trash")
                    return {"labels_json": json.dumps(sorted(desired))}
                if "TRASH" in removed or (kind == "restore" and message.folder == "TRASH"):
                    untrashed = await self._request(client, 5, "POST", path + "/untrash")
                # TRASH is managed by its dedicated endpoints, not modify.
                added = [label for label in added if label != "TRASH"]
                removed = [label for label in removed if label != "TRASH"]
                if added or removed:
                    try:
                        await self._modify(client, path, added, removed)
                    except gmail_requests.RateLimited:
                        if untrashed is None:
                            raise
                        labels = None
                        with suppress(ValueError):
                            data = untrashed.json()
                            if isinstance(data, dict) and data.get("id") == message.provider_uid:
                                observed = data.get("labelIds", [])
                                if isinstance(observed, list) and all(isinstance(label, str) for label in observed):
                                    labels = observed
                        raise gmail_requests.RateLimited(retryable=False, labels=labels) from None
        return {"labels_json": json.dumps(sorted(desired))}


def folder_backend(account: MailAccount) -> "GraphBackend | ImapBackend":
    backend = backend_for(account)
    if not isinstance(backend, (GraphBackend, ImapBackend)):
        raise ActionUnsupportedError()
    return backend


async def _graph_sibling_names(headers: dict[str, str], folder_id: str) -> list[str]:
    return [folder.name for folder in await graph_folders(headers, all_keys=True, siblings_of=folder_id)]


class _FolderAlreadyAbsent(LookupError):
    """The provider reports that this exact folder no longer exists."""


class GraphBackend:
    def __init__(self, account: MailAccount):
        self.account = account

    async def is_flagged(self, message: MailMessage) -> bool:
        return await self.flag_status(message) == "flagged"

    async def flag_status(self, message: MailMessage) -> str:
        """The exact Graph status; `complete` is a third state that Undo has to restore."""
        headers = await _headers(self.account)
        async with httpx.AsyncClient(timeout=30, base_url=providers.GRAPH_API, headers=headers) as client:
            response = await client.get(f"/me/messages/{quote(message.provider_uid, safe='')}", params={"$select": "flag"})
            response.raise_for_status()
            status = response.json()["flag"]["flagStatus"].lower()
            return {"flagged": "flagged", "notflagged": "notFlagged", "complete": "complete"}[status]

    async def list_folders(
        self, *, all_keys: bool = False, mutable_only: bool = False, protected_folders: list[ProviderFolder] | None = None,
        browsing: bool = False,
    ) -> list[ProviderFolder]:
        return await graph_folders(
            await _headers(self.account), all_keys=all_keys, mutable_only=mutable_only, protected_folders=protected_folders,
            browsing=browsing,
        )

    async def folder_delete_subtree(self, folder_id: str, name: str) -> list[ProviderFolder]:
        return await graph_folders(await _headers(self.account), delete_target=(folder_id, name))

    async def missing_folder_ids(self, folder_ids: list[str]) -> set[str]:
        """Check exact IDs, including folders that were moved, hidden or renamed."""
        missing = set()
        headers = await _headers(self.account)
        async with httpx.AsyncClient(timeout=30, base_url=providers.GRAPH_API, headers=headers) as client:
            for folder_id in folder_ids:
                response = await client.get(f"/me/mailFolders/{quote(folder_id, safe='')}", params={"$select": "id"})
                if response.status_code == 404:
                    missing.add(folder_id)
                else:
                    response.raise_for_status()
                    if response.status_code != 200 or response.json().get("id") != folder_id:
                        raise ValueError("Invalid Graph folder lookup")
        return missing

    async def create_folder(self, name: str) -> ProviderFolder:
        """``POST /me/mailFolders``; a taken display name is reported, never duplicated."""
        headers = await _headers(self.account)
        async with httpx.AsyncClient(timeout=30, base_url=providers.GRAPH_API, headers=headers) as client:
            response = await client.post("/me/mailFolders", json={"displayName": name})
            if response.status_code in (400, 409):
                # Tenants answer a taken display name with 409 or 400; the live list decides,
                # case-insensitively, because Graph treats display names that way. The check
                # reads the complete inventory: a folder whose key is above the byte limit is
                # not offered for moves, but its name is still taken.
                if any(folder.name.casefold() == name.casefold() for folder in await graph_folders(headers, all_keys=True)):
                    raise DestinationExistsError(name)
            response.raise_for_status()
            folder = response.json()
            folder_id = folder.get("id")
            display = folder.get("displayName")
            if not isinstance(folder_id, str) or not folder_id or not isinstance(display, str) or not display:
                raise RuntimeError("Graph folder creation unconfirmed")
            return ProviderFolder(id=folder_id, name=display)

    async def sibling_names(self, folder_id: str) -> list[str]:
        return await _graph_sibling_names(await _headers(self.account), folder_id)

    async def rename_folder(self, folder_id: str, name: str) -> ProviderFolder:
        """``PATCH /me/mailFolders/{id}``; a taken display name is reported, never duplicated.

        Renaming keeps every message in the folder.
        """
        headers = await _headers(self.account)
        async with httpx.AsyncClient(timeout=30, base_url=providers.GRAPH_API, headers=headers) as client:
            response = await client.patch(f"/me/mailFolders/{quote(folder_id, safe='')}", json={"displayName": name})
            if response.status_code in (400, 409):
                # As with creation, the live list decides case-insensitively whether the name is taken.
                if any(sibling.casefold() == name.casefold() for sibling in await _graph_sibling_names(headers, folder_id)):
                    raise DestinationExistsError(name)
            if response.status_code == 404:
                raise LookupError("Graph folder not found")
            response.raise_for_status()
            folder = response.json()
            display = folder.get("displayName")
            if not isinstance(display, str) or not display:
                raise RuntimeError("Graph folder rename unconfirmed")
            return ProviderFolder(id=folder.get("id") or folder_id, name=display)

    async def folder_item_count(self, folder_id: str) -> tuple[int | None, int | None]:
        """``(messages, child folders)`` of one folder, for the delete emptiness check.

        ``None`` when the answer does not state a count: an incomplete answer must not read as zero.
        """
        headers = await _headers(self.account)
        async with httpx.AsyncClient(timeout=30, base_url=providers.GRAPH_API, headers=headers) as client:
            response = await client.get(f"/me/mailFolders/{quote(folder_id, safe='')}",
                                        params={"$select": "totalItemCount,childFolderCount"})
            if response.status_code == 404:
                raise _FolderAlreadyAbsent()
            response.raise_for_status()
            data = response.json()
            try:
                return int(data["totalItemCount"]), int(data["childFolderCount"])
            except (KeyError, TypeError, ValueError):
                return None, None

    async def delete_folder(self, folder_id: str, *, deletes_mail: bool = False) -> None:
        """``DELETE /me/mailFolders/{id}``; a non-empty folder is refused unless mail may go.

        Without ``deletes_mail`` the folder is checked first: Graph would otherwise delete the
        contained mail with the folder, which the card must state explicitly. An unknown count
        refuses too: emptiness must be positively established, not assumed.
        """
        headers = await _headers(self.account)
        async with httpx.AsyncClient(timeout=30, base_url=providers.GRAPH_API, headers=headers) as client:
            if not deletes_mail:
                try:
                    messages, children = await self.folder_item_count(folder_id)
                except _FolderAlreadyAbsent:
                    return
                if messages is None or children is None or messages or children:
                    raise FolderNotEmptyError(folder_id)
            try:
                response = await client.delete(f"/me/mailFolders/{quote(folder_id, safe='')}")
            except httpx.TransportError as error:
                raise ActionDeleteUnconfirmedError() from error
            if response.status_code == 404:
                return
            if response.status_code in (400, 409) and not deletes_mail:
                raise FolderNotEmptyError(folder_id)
            if response.status_code == 408 or response.status_code >= 500:
                raise ActionDeleteUnconfirmedError()
            response.raise_for_status()
            if response.status_code != 204:
                raise ActionDeleteUnconfirmedError()

    async def move(self, message: MailMessage, folder: str, *, target_id: str | None = None) -> dict:
        return await self._change(message, folder=folder, target_id=target_id)

    async def _change(self, message: MailMessage, *, folder: str | None = None, is_read: bool | None = None,
                      flag_status: str | None = None, target_id: str | None = None) -> dict:
        headers = await _headers(self.account)
        uid = message.provider_uid
        updates = {}
        async with httpx.AsyncClient(timeout=30, base_url=providers.GRAPH_API, headers=headers) as client:
            if flag_status is not None:
                response = await client.patch(f"/me/messages/{quote(uid, safe='')}",
                                              json={"flag": {"flagStatus": flag_status}})
                response.raise_for_status()
            if is_read is not None:
                response = await client.patch(f"/me/messages/{quote(uid, safe='')}", json={"isRead": is_read})
                response.raise_for_status()
            if folder is not None and folder != message.folder:
                destination = target_id or GRAPH_FOLDERS.get(folder)
                if folder.startswith(PROVIDER_FOLDER):
                    destination = folder.removeprefix(PROVIDER_FOLDER)
                if not destination:
                    raise ActionUnsupportedError()
                response = await client.post(f"/me/messages/{quote(uid, safe='')}/move", json={"destinationId": destination})
                response.raise_for_status()
                moved = response.json()
                if target_id and moved.get("parentFolderId", target_id) != target_id:
                    raise RuntimeError("Unexpected Graph destination")
                uid = moved["id"]
                if not isinstance(uid, str) or not uid:
                    raise RuntimeError("Missing Graph message id")
                updates["provider_uid"] = uid
        return updates

    async def apply(self, message: MailMessage, kind: ActionKind) -> dict:
        if kind in ("mark_read", "mark_unread"):
            return await self._change(message, is_read=kind == "mark_read")
        if kind in FLAG_ACTIONS:
            return await self._change(message, flag_status="flagged" if kind == "flag" else "notFlagged")
        return await self._change(message, folder={"archive": "ARCHIVE", "trash": "TRASH", "spam": "SPAM", "restore": "INBOX"}[kind])

    async def restore_flag(self, message: MailMessage, status: str) -> dict:
        return await self._change(message, flag_status=status)

    async def delete_permanently(self, message: MailMessage) -> None:
        """``POST /me/messages/{id}/permanentDelete``: irreversible at the provider; only trash mail.

        Deleted Items membership is read at the provider right before deleting: a local index that
        still says trash does not make a message deletable.
        """
        headers = await _headers(self.account)
        uid = quote(message.provider_uid, safe='')
        async with httpx.AsyncClient(timeout=30, base_url=providers.GRAPH_API, headers=headers) as client:
            response = await client.get(f"/me/messages/{uid}", params={"$select": "parentFolderId"})
            if response.status_code == 404:
                raise LookupError("Graph message not found")
            response.raise_for_status()
            parent = response.json().get("parentFolderId")
            trash_alias = GRAPH_FOLDERS["TRASH"]
            if not (isinstance(parent, str) and parent and parent.casefold() == trash_alias):
                # The well-known alias is the common answer; tenants may instead return the
                # folder's real id, which this resolves once before comparing.
                response = await client.get(f"/me/mailFolders/{trash_alias}", params={"$select": "id"})
                response.raise_for_status()
                trash_id = response.json().get("id")
                if not isinstance(parent, str) or not parent or not isinstance(trash_id, str) or parent != trash_id:
                    raise ActionUnsupportedError()
            try:
                response = await client.post(f"/me/messages/{uid}/permanentDelete")
            except httpx.TransportError:
                raise ActionDeleteUnconfirmedError() from None
            if response.status_code >= 500:
                raise ActionDeleteUnconfirmedError()
            if response.status_code == 404:
                raise LookupError("Graph message not found")
            response.raise_for_status()

    async def revert(self, message: MailMessage, previous: dict) -> dict:
        updates = await self._change(message, folder=previous["folder"], is_read=previous.get("is_read"))
        # An earlier move's snapshot ID is no longer valid, even for read-only undo.
        return {"provider_uid": message.provider_uid} | updates


def _quoted(value: str) -> str:
    if any(character in value for character in ("\r", "\n", "\x00")):
        raise ActionUnsupportedError()
    return '"' + value.replace('\\', '\\\\').replace('"', '\\"') + '"'


class _ImapMailboxNotListed(LookupError):
    """The mailbox did not appear in the IMAP listing of mutable folders."""


class _ImapMailboxNotSelectable(RuntimeError):
    """IMAP refused to select the mailbox."""


class ImapTemporarilyUnavailable(RuntimeError):
    """The IMAP server returned a temporary availability response code."""


_IMAP_TEMPORARY_REPLIES = (b"[UNAVAILABLE]", b"[INUSE]")
_IMAP_ACCESS_REFUSED = (b"[NOPERM]", b"[AUTHORIZATIONFAILED]", b"[AUTHENTICATIONFAILED]", b"[PRIVACYREQUIRED]")


def _imap_has_reply_code(data, codes: tuple[bytes, ...]) -> bool:
    return any(isinstance(line, bytes) and line.upper().startswith(codes) for line in data or ())


def _ok(result):
    status, data = result
    if status != "OK":
        if status == "NO" and _imap_has_reply_code(data, _IMAP_TEMPORARY_REPLIES):
            raise ImapTemporarilyUnavailable()
        raise RuntimeError("IMAP command failed")
    return data


# Well-known mailbox names used as a fallback when the server assigns no special-use flag.
# "Entw&APw-rfe" is "Entwürfe" in IMAP's modified UTF-7 mailbox encoding.
_FOLDER_NAME_FALLBACKS = {
    "ARCHIVE": ("Archive", "Archiv"),
    "SENT": ("Sent", "Sent Items", "Sent Messages", "Sent Mail", "Gesendet", "Gesendete Elemente", "INBOX.Sent"),
    "TRASH": ("Trash", "Papierkorb", "Deleted Items"),
    "SPAM": ("Junk", "Spam", "Junk E-Mail", "Junk-E-Mail", "Bulk", "Bulk Mail"),
    "DRAFTS": ("Drafts", "Entw&APw-rfe", "Draft", "INBOX.Drafts"),
}


def _folder(folder: str, listing: list, *, strict: bool = False) -> str:
    if folder == "INBOX":
        return "INBOX"
    parsed = imap_mailboxes(listing, strict=strict)
    if folder.startswith(PROVIDER_FOLDER):
        wire = folder.removeprefix(PROVIDER_FOLDER)
        if any(name == wire for _, name in parsed):
            return wire
        raise ActionUnsupportedError()
    special = {"SENT": "\\sent", "ARCHIVE": "\\archive", "TRASH": "\\trash", "SPAM": "\\junk", "DRAFTS": "\\drafts"}.get(folder)
    if special is None:
        raise ActionUnsupportedError()
    if folder in ("ARCHIVE", "SENT"):
        # A mailbox name cannot override a protected role, even on a repeated LIST entry.
        protected = {name for flags, name in parsed if {r"\junk", r"\spam", r"\trash", r"\drafts"}.intersection(flags)}
        parsed = [(flags, name) for flags, name in parsed if name not in protected]
    for flags, name in parsed:
        if special in flags:
            return name
    for fallback in _FOLDER_NAME_FALLBACKS[folder]:
        if any(name == fallback for _, name in parsed):
            return fallback
    raise ActionUnsupportedError()


# Non-role attributes a LIST answer may carry on a mailbox. The trash-name fallback for a
# destructive command is allowed only when the mailbox carries nothing else: any other flag
# refuses, even one no list in the code knows.
_TRASH_NAME_PLAIN_FLAGS = frozenset({
    "\\haschildren", "\\hasnochildren", "\\marked", "\\unmarked", "\\noinferiors", "\\subscribed",
})


def _trash_mailbox(listing: list, capabilities: set[str]) -> str:
    """Resolve the trash mailbox for a destructive command as a positive rule.

    Permanent delete and empty trash run only in the mailbox the server marks ``\\Trash``.
    The listing is parsed without dropping entries, so a ``\\Trash`` entry that is not
    selectable, has a NIL delimiter or cannot be parsed leads to a refusal, never to the
    name fallback; a line whose attribute list is malformed (two flags merged into one
    atom, for example) refuses the whole listing, because a missed ``\\Trash`` designation
    must never send the deletion to another mailbox. When the server marks none, the known
    trash name is used only on a plain LIST server — when the server offers SPECIAL-USE or
    XLIST and marks no ``\\Trash``, the designation may have been removed, and the deletion
    is refused — and only if that mailbox carries nothing but non-role attributes. The move
    paths keep their own, weaker name fallback.
    """
    entries = imap_listing_entries(listing)
    if any(not well_formed for _, _, _, well_formed in entries):
        raise ActionUnsupportedError()
    designated = [entry for entry in entries if "\\trash" in entry[0]]
    for flags, delimiter, name, _well_formed in designated:
        if delimiter is None or not name or {"\\noselect", "\\nonexistent"}.intersection(flags):
            raise ActionUnsupportedError()
    if designated:
        return designated[0][2]
    if {"SPECIAL-USE", "XLIST"}.intersection(capabilities):
        # Role discovery answered but marks no \\Trash: the designation may have been removed
        # since the proposal. The name fallback exists only for plain LIST servers.
        raise ActionUnsupportedError()
    for fallback in _FOLDER_NAME_FALLBACKS["TRASH"]:
        for flags, _delimiter, name, _well_formed in entries:
            if name == fallback:
                if not set(flags).issubset(_TRASH_NAME_PLAIN_FLAGS):
                    raise ActionUnsupportedError()
                return name
    raise ActionUnsupportedError()


def _capabilities_after_login(connection) -> set[str]:
    """CAPABILITY asked again explicitly after authentication; refuses when the refresh fails.

    Older imaplib versions keep the pre-login capability set in ``connection.capabilities``,
    and every imaplib caches the login response's bracketed CAPABILITY in
    ``untagged_responses`` — ``capability()`` would pop that stale entry and answer from
    it. The cache is dropped first, so only the fresh answer counts: a refresh without
    UIDPLUS, or with only a tagged OK and no untagged line, refuses. Both login kinds
    (password and OAuth) authenticate in ``_connection`` before this runs, so the refresh
    sees the post-authentication set for either.
    """
    cached = getattr(connection, "untagged_responses", None)
    if isinstance(cached, dict):
        # The login response's CAPABILITY is cached here and would be popped by
        # capability() as if it were the answer to the explicit request.
        cached.pop("CAPABILITY", None)
    try:
        status, data = connection.capability()
    except Exception as error:
        raise ActionUnsupportedError() from error
    if status != "OK" or not isinstance(data, list):
        raise ActionUnsupportedError()
    words = [part for item in data if isinstance(item, bytes) for part in item.split()]
    capabilities = {word.decode("ascii", "replace").upper() for word in words if word}
    if not capabilities:
        raise ActionUnsupportedError()
    return capabilities


def _send_command(connection, name: str, *args) -> tuple[str, list]:
    """Send one command line directly and return its tagged ``(status, data)`` response.

    ``imaplib`` only sends commands listed in its ``Commands`` table, which omits ``XLIST``,
    so a legacy server's ``XLIST`` is sent through this raw interface and its response read
    with ``_command_complete``.
    """
    tag = connection._new_tag()
    line = tag + b" " + name.encode("ascii")
    for arg in args:
        if arg is None:
            continue
        line += b" " + (arg.encode("ascii") if isinstance(arg, str) else arg)
    connection.send(line + b"\r\n")
    return connection._command_complete(name, tag)


def _role_aware_list(connection, capabilities: set[str]) -> list:
    """LIST with the special-use roles asked for explicitly where the server offers it.

    A plain LIST may omit roles, so before a destructive command the roles are requested with
    ``LIST ... RETURN (SPECIAL-USE)`` (SPECIAL-USE capability) or ``XLIST`` on legacy servers,
    which ``imaplib`` cannot send through ``_simple_command``. A role discovery that fails or
    is rejected refuses the deletion.
    """
    if "SPECIAL-USE" in capabilities:
        command, arguments = "LIST", ('""', '"*"', "RETURN", "(SPECIAL-USE)")
    elif "XLIST" in capabilities:
        command, arguments = "XLIST", ('""', '"*"')
    else:
        return _ok(connection.list('""', '"*"'))
    try:
        if command == "XLIST":
            status, data = _send_command(connection, command, *arguments)
        else:
            status, data = connection._simple_command(command, *arguments)
        # _untagged_response answers (status, data); the tuple's second half holds the
        # untagged lines of this command.
        typ, listing = connection._untagged_response(status, data, command)
        if status != "OK" or typ != "OK" or not isinstance(listing, list):
            raise ActionUnsupportedError()
        return listing
    except ActionUnsupportedError:
        raise
    except Exception as error:
        raise ActionUnsupportedError() from error


def _listing_with_roles(connection) -> list:
    """The role-aware LIST for lookups that decide whether a mailbox may be changed."""
    return _role_aware_list(connection, _capabilities_after_login(connection))


def _search(connection, message: MailMessage, uid: str | None = None) -> str:
    if not message.rfc_message_id:
        raise ActionUnsupportedError()
    within = ("UID", uid) if uid else ()
    data = _ok(connection.uid("SEARCH", None, *within, "HEADER", "Message-ID", _quoted(message.rfc_message_id)))
    uids = data[0].split() if data and data[0] else []
    if len(uids) != 1 or not uids[0].isdigit() or (uid and uids[0].decode() != uid):
        raise RuntimeError("IMAP message not uniquely found")
    return uids[0].decode()


def imap_locatable(message: MailMessage) -> bool:
    # Sync observed an INBOX disappearance. Neither marker is a physical Archive UID.
    return message.folder not in {"IMAP_DELETED", IMAP_RETIRED} and not (
        message.folder == "ARCHIVE" and message.provider_uid.startswith(("inbox:", "retired:")))


def _message_uid(connection, message: MailMessage, *, expected: str | None = None) -> str:
    if not imap_locatable(message):
        raise ActionUnsupportedError()
    if message.folder == "INBOX":
        generation = expected or getattr(message, "imap_uidvalidity", None)
        if generation and _uidvalidity(connection) != generation:
            raise RuntimeError("Indexed IMAP UIDVALIDITY changed")
        return message.provider_uid
    if message.provider_uid.startswith(message_access.SEEN_IN_ARCHIVE):
        # An archive action without COPYUID left this row without an ID of the archive mailbox.
        # The copy it remembers was matched by content and never locates the mail.
        return _search(connection, message)
    if ":" in message.provider_uid:
        validity, uid = message.provider_uid.split(":", 1)
        if not uid.isdigit() or _uidvalidity(connection) != validity:
            raise RuntimeError("Indexed IMAP folder UIDVALIDITY changed")
        return _search(connection, message, uid)
    return _search(connection, message)


def _uidvalidity(connection) -> str:
    _, values = connection.response("UIDVALIDITY")
    if not values or not isinstance(values[0], bytes) or not values[0].isdigit():
        raise RuntimeError("Missing IMAP UIDVALIDITY")
    return values[0].decode()


class _ImapDeleteFailed(RuntimeError):
    """The delete did not complete and no flag change from this attempt remains."""


class _ImapDeleteNeedsCheck(RuntimeError):
    """The delete needs a fresh session to check the result or undo its deletion flag."""

    def __init__(self, recover: Callable[[imaplib.IMAP4], None]):
        self.recover = recover


def _imap_uid_present(connection, uid: str, *criteria: str) -> bool:
    data = _ok(connection.uid("SEARCH", None, "UID", uid, *criteria))
    if data == [uid.encode()]:
        return True
    if data == [b""]:
        return False
    raise RuntimeError("IMAP UID search unconfirmed")


def _confirm_flagged(connection, uid: str, flagged: bool) -> None:
    # STORE answers OK for a UID that no longer exists, so read the flags back.
    if _flagged(connection, uid) != flagged:
        raise RuntimeError("IMAP flag change unconfirmed")


def _flagged(connection, uid: str) -> bool:
    for line in _ok(connection.uid("FETCH", uid, "(FLAGS)")):
        if isinstance(line, bytes) and re.search(rb"\bUID " + uid.encode() + rb"\b", line, re.IGNORECASE):
            # imaplib.ParseFlags only knows an uppercase FLAGS and reads any other answer as unflagged.
            if flags := re.search(rb"\bFLAGS \(([^)]*)\)", line, re.IGNORECASE):
                return b"\\flagged" in flags[1].lower().split()
    raise RuntimeError("IMAP flag state unconfirmed")


_IMAP_CONNECTION_ERRORS = (imaplib.IMAP4.abort, OSError)
_imap_action_connections: ContextVar["ImapActionConnections | None"] = ContextVar("imap_action_connections", default=None)


class _ImapPreflightDisconnected(Exception):
    """The action connection dropped before a write and can be reopened once."""


def _imap_connection_lost(error: Exception) -> bool:
    # Role discovery and write handling can wrap a connection error in a domain error.
    return isinstance(error, _IMAP_CONNECTION_ERRORS) or isinstance(error.__cause__, _IMAP_CONNECTION_ERRORS)


class ImapActionConnections:
    """Hold one live session per account during a sequential confirmation run."""

    def __init__(self) -> None:
        self.sessions: dict[str, tuple[AbstractContextManager[imaplib.IMAP4], imaplib.IMAP4]] = {}
        self.preflight_retry_available = False

    def begin_mail(self) -> None:
        self.preflight_retry_available = True

    @contextmanager
    def activate(self):
        token = _imap_action_connections.set(self)
        try:
            yield
        finally:
            _imap_action_connections.reset(token)

    def close_account(self, account_id: str, error: Exception | None = None) -> None:
        if session := self.sessions.pop(account_id, None):
            manager, _ = session
            manager.__exit__(type(error) if error else None, error, error.__traceback__ if error else None)

    async def close(self) -> None:
        if self.sessions:
            await asyncio.to_thread(self._close)

    def _close(self) -> None:
        for account_id in tuple(self.sessions):
            self.close_account(account_id)


class ImapBackend:
    def __init__(self, account: MailAccount):
        self.account = account

    async def _credentials(self) -> tuple[str, int, str]:
        credentials = await service.load_credentials(self.account)
        host = credentials["imap_host"]
        await transport.check_mail_host(host)
        return host, int(credentials.get("imap_port", 993)), await service.imap_password(credentials)

    @contextmanager
    def _connection(self, host: str, port: int, password: str):
        connection = transport.open_imap(host, port)
        dropped = False
        try:
            try:
                _ok(connection.login(self.account.email_address, password))
            except imaplib.IMAP4.error as error:
                if _imap_has_reply_code([str(error).encode("utf-8", "replace")], _IMAP_TEMPORARY_REPLIES):
                    raise ImapTemporarilyUnavailable() from error
                raise
            del password
            yield connection
        except Exception as error:
            dropped = _imap_connection_lost(error)
            raise
        finally:
            if not dropped:
                try:
                    connection.logout()
                except Exception:
                    dropped = True
            if dropped:
                # Cleanup must preserve the outcome of the command that lost its connection.
                with suppress(Exception):
                    connection.shutdown()

    async def _with_action_connection[T](
        self, work: Callable[[imaplib.IMAP4], T], *, fresh: bool = False, retry_preflight: bool = False,
    ) -> T:
        connections = _imap_action_connections.get()
        account_id = self.account.id
        if fresh and connections is not None and account_id in connections.sessions:
            await asyncio.to_thread(connections.close_account, account_id)
        session = connections.sessions.get(account_id) if connections is not None else None
        manager = self._connection(*await self._credentials()) if session is None else None

        def run() -> T:
            if connections is None:
                assert manager is not None
                with manager as connection:
                    return work(connection)
            if manager is not None:
                connections.sessions[account_id] = manager, manager.__enter__()
            _, connection = connections.sessions[account_id]
            try:
                return work(connection)
            except Exception as error:
                if _imap_connection_lost(error):
                    connections.close_account(account_id, error)
                    # The write paths wrap transport failures in their own outcome or
                    # recovery errors. Role discovery can wrap a preflight drop as unsupported.
                    if (retry_preflight and connections.preflight_retry_available
                            and isinstance(error, (*_IMAP_CONNECTION_ERRORS, ActionUnsupportedError))):
                        connections.preflight_retry_available = False
                        raise _ImapPreflightDisconnected() from error
                raise

        try:
            return await asyncio.to_thread(run)
        except _ImapPreflightDisconnected:
            return await self._with_action_connection(work)

    async def is_flagged(self, message: MailMessage) -> bool:
        if not imap_locatable(message):
            raise ActionUnsupportedError()
        expected = message.imap_uidvalidity
        if message.folder == "INBOX" and expected is None:
            expected = await message_access.legacy_imap_uidvalidity(message)
        return await self._with_action_connection(
            partial(self._read_flagged, message=message, expected=expected), retry_preflight=True,
        )

    def _read_flagged(self, connection, message: MailMessage, expected: str | None) -> bool:
        listing = _ok(connection.list('""', '"*"')) if message.folder != "INBOX" else []
        _ok(connection.select(_quoted(_folder(message.folder, listing)), readonly=True))
        if message.folder == "INBOX" and not expected:
            # A mailbox reset reuses UIDs: without the generation this could read another message.
            raise RuntimeError("Missing indexed IMAP UIDVALIDITY")
        uid = _message_uid(connection, message, expected=expected)
        if not uid.isdigit():
            raise ActionUnsupportedError()
        return _flagged(connection, uid)

    async def list_folders(
        self, *, all_keys: bool = False, mutable_only: bool = False, protected_ids: set[str] | None = None,
        browsing: bool = False,
    ) -> list[ProviderFolder]:
        return await self._with_action_connection(partial(
            self._list_folders, all_keys=all_keys, mutable_only=mutable_only, protected_ids=protected_ids,
            browsing=browsing,
        ), retry_preflight=True)

    async def indexed_folder_aliases(self, wire: str) -> list[str]:
        """All app keys that resolve to this mailbox on the ordinary LIST used to index mail."""
        return await asyncio.to_thread(self._indexed_folder_aliases, *await self._credentials(), wire)

    def _indexed_folder_aliases(self, host: str, port: int, password: str, wire: str) -> list[str]:
        with self._connection(host, port, password) as connection:
            listing = _ok(connection.list('""', '"*"'))
        aliases = []
        for key in message_access.IMAP_FOLDER_ALIASES:
            with suppress(ActionUnsupportedError):
                if _folder(key, listing, strict=True) == wire:
                    aliases.append(key)
        return aliases

    def _list_folders(
        self, connection, all_keys: bool, mutable_only: bool, protected_ids: set[str] | None,
        browsing: bool = False,
    ) -> list[ProviderFolder]:
        if mutable_only:
            listing = _listing_with_roles(connection)
        elif browsing:
            try:
                listing = _listing_with_roles(connection)
            except ActionUnsupportedError as error:
                if _imap_connection_lost(error):
                    raise
                listing = _ok(connection.list('""', '"*"'))
        else:
            listing = _ok(connection.list('""', '"*"'))
        special = {}
        if not mutable_only:
            for key in ("ARCHIVE", "TRASH", "SPAM"):
                with suppress(ActionUnsupportedError):
                    special[_folder(key, listing)] = key
        hierarchy: list[tuple[str, str, list[str]]] = []
        mailboxes = imap_mailboxes(listing, mutable_only=mutable_only, protected_ids=protected_ids,
                                  inventory=hierarchy if browsing else None)
        sent_or_drafts = set()
        if browsing:
            for flag in (r"\sent", r"\drafts"):
                assigned = {name for flags, name in mailboxes if flag in flags}
                sent_or_drafts.update(assigned or {
                    name for _, name in mailboxes if imap_sent_or_drafts_role(name) == flag
                })
        delimiters = {wire: delimiter for wire, delimiter, _ in hierarchy}
        folders = []
        for name in dict.fromkeys(name for _, name in mailboxes):
            delimiter = delimiters.get(name)
            parent, _, leaf = name.rpartition(delimiter) if delimiter else ("", "", name)
            folders.append(ProviderFolder(
                id=name, name=imap_display_name(name), parent_id=parent or None,
                leaf_name=imap_display_name(leaf) if browsing else None,
                special="INBOX" if name.upper() == "INBOX" else special.get(name), sent_or_drafts=name in sent_or_drafts,
            ))
        # Only mailboxes whose key the index can store stay listed: a longer key cannot be
        # indexed, so moves refuse it and discovery does not offer it. The display name has no
        # limit here — a rule shortens a longer name when it stores it. ``all_keys`` lifts the
        # key limit for callers that need the complete live inventory, including browse mode.
        if all_keys:
            return folders
        return [folder for folder in folders if folder_key_within_limit(folder.key)]

    async def create_folder(self, name: str) -> ProviderFolder:
        """One IMAP ``CREATE``; an existing mailbox is reported, never duplicated."""
        return await asyncio.to_thread(self._create_folder, *await self._credentials(), name)

    def _create_folder(self, host: str, port: int, password: str, name: str) -> ProviderFolder:
        wire = imap_wire_name(name)
        with self._connection(host, port, password) as connection:
            listing = _ok(connection.list('""', '"*"'))
            delimiter = imap_hierarchy_delimiter(listing)
            if delimiter and (delimiter in name or delimiter in wire):
                # The server's delimiter would split the name into a hierarchy, creating more
                # than one mailbox; refuse before CREATE so nothing is created at all.
                raise ActionUnsupportedError()
            if self._mailbox_taken(listing, name, wire):
                raise DestinationExistsError(name)
            status, _ = connection.create(_quoted(wire))
            if status != "OK":
                # CREATE answers NO both for a taken name and for a refusal; the list decides.
                if self._mailbox_taken(_ok(connection.list('""', '"*"')), name, wire):
                    raise DestinationExistsError(name)
                raise RuntimeError("IMAP CREATE failed")
            if not self._mailbox_taken(_ok(connection.list('""', '"*"')), name, wire):
                raise RuntimeError("IMAP folder creation unconfirmed")
        return ProviderFolder(id=wire, name=imap_display_name(wire))

    @staticmethod
    def _mailbox_taken(listing, name: str, wire: str) -> bool:
        names = {imap_display_name(entry) for _, entry in imap_mailboxes(listing)}
        wires = {entry for _, entry in imap_mailboxes(listing)}
        return name in names or wire in wires or name.casefold() in {entry.casefold() for entry in names}

    def _mailbox_message_count(self, connection, wire: str) -> int | None:
        """EXISTS of a readonly SELECT: reading the count must not set \\Seen.

        ``None`` when the OK carries no count (``OK [None]``): unknown is not empty.
        """
        status, data = connection.select(_quoted(wire), readonly=True)
        if status == "NO" and not _imap_has_reply_code(data, _IMAP_ACCESS_REFUSED):
            raise _ImapMailboxNotSelectable("IMAP mailbox not selectable")
        if status != "OK":
            raise RuntimeError("IMAP mailbox not selectable")
        if data and isinstance(data[0], bytes) and data[0].isdigit():
            return int(data[0])
        return None

    async def mailbox_message_count(self, wire: str) -> int | None:
        return await asyncio.to_thread(self._mailbox_message_count_in, *await self._credentials(), wire)

    def _mailbox_message_count_in(self, host: str, port: int, password: str, wire: str) -> int | None:
        with self._connection(host, port, password) as connection:
            return self._mailbox_message_count(connection, wire)

    async def rename_mailbox(self, wire: str, name: str) -> ProviderFolder:
        """One IMAP ``RENAME``; renaming keeps every message in the mailbox."""
        return await asyncio.to_thread(self._rename_mailbox, *await self._credentials(), wire, name)

    def _rename_mailbox(self, host: str, port: int, password: str, wire: str, name: str) -> ProviderFolder:
        new_wire = imap_wire_name(name)
        with self._connection(host, port, password) as connection:
            listing = _listing_with_roles(connection)
            delimiter = imap_hierarchy_delimiter(listing)
            if delimiter and (delimiter in name or delimiter in new_wire):
                # As with CREATE, the server's delimiter must not split the new name into a hierarchy.
                raise ActionUnsupportedError()
            if self._mailbox_taken(listing, name, new_wire):
                raise DestinationExistsError(name)
            self._require_mutable_mailbox(listing, wire)
            status, _ = connection.rename(_quoted(wire), _quoted(new_wire))
            if status != "OK":
                if self._mailbox_taken(_ok(connection.list('""', '"*"')), name, new_wire):
                    raise DestinationExistsError(name)
                raise RuntimeError("IMAP RENAME failed")
            if not self._mailbox_taken(_ok(connection.list('""', '"*"')), name, new_wire) or \
                    any(entry == wire for _, entry in imap_mailboxes(_ok(connection.list('""', '"*"')))):
                raise RuntimeError("IMAP mailbox rename unconfirmed")
        return ProviderFolder(id=new_wire, name=imap_display_name(new_wire))

    async def delete_mailbox(self, wire: str, *, deletes_mail: bool = False) -> None:
        """One IMAP ``DELETE``; a non-empty mailbox is refused unless the card states the mail goes.

        Without ``deletes_mail`` the message count is checked first: DELETE would remove the
        mailbox and everything in it, which the card must state explicitly.
        """
        await asyncio.to_thread(self._delete_mailbox, *await self._credentials(), wire, deletes_mail)

    async def missing_folder_ids(self, folder_ids: list[str]) -> set[str]:
        return await asyncio.to_thread(self._missing_folder_ids, *await self._credentials(), folder_ids)

    def _missing_folder_ids(self, host: str, port: int, password: str, folder_ids: list[str]) -> set[str]:
        with self._connection(host, port, password) as connection:
            listed = self._listed_mailboxes(connection)
        return set(folder_ids) - listed if listed is not None else set()

    @staticmethod
    def _listed_mailboxes(connection) -> set[str] | None:
        listed = {wire for _, wire in imap_mailboxes(_ok(connection.list('""', '"*"')), strict=True)}
        # A full LIST must include INBOX. Without it, no mailbox can be confirmed absent.
        return listed if any(wire.upper() == "INBOX" for wire in listed) else None

    def _mailbox_still_listed(self, connection, wire: str) -> bool:
        try:
            listed = self._listed_mailboxes(connection)
        except (imaplib.IMAP4.error, OSError, RuntimeError, ValueError) as error:
            raise ActionDeleteUnconfirmedError() from error
        if listed is None:
            raise ActionDeleteUnconfirmedError()
        return wire in listed

    @staticmethod
    def _require_mutable_mailbox(listing: list, wire: str) -> None:
        protected_ids: set[str] = set()
        mailboxes = imap_mailboxes(listing, mutable_only=True, protected_ids=protected_ids)
        if wire in protected_ids:
            raise FolderProtectedError()
        if not any(entry == wire for _, entry in mailboxes):
            raise _ImapMailboxNotListed("IMAP mailbox not found")

    def _delete_mailbox(self, host: str, port: int, password: str, wire: str, deletes_mail: bool) -> None:
        with self._connection(host, port, password) as connection:
            listing = _listing_with_roles(connection)
            try:
                self._require_mutable_mailbox(listing, wire)
                if not deletes_mail:
                    # An unknown count refuses too: emptiness must be positively established, not assumed.
                    count = self._mailbox_message_count(connection, wire)
                    if count is None or count:
                        raise FolderNotEmptyError(wire)
            except (_ImapMailboxNotListed, _ImapMailboxNotSelectable):
                if self._mailbox_still_listed(connection, wire):
                    raise
                return
            try:
                status, data = connection.delete(_quoted(wire))
            except (imaplib.IMAP4.abort, OSError, RuntimeError, ValueError) as error:
                raise ActionDeleteUnconfirmedError() from error
            except imaplib.IMAP4.error:
                # imaplib raises its base error for tagged BAD and abort for a lost reply.
                raise RuntimeError("IMAP DELETE failed") from None
            if status == "BAD" or (status == "NO" and _imap_has_reply_code(data, _IMAP_ACCESS_REFUSED)):
                raise RuntimeError("IMAP DELETE failed")
            still_listed = self._mailbox_still_listed(connection, wire)
            if status == "NO" and still_listed:
                raise RuntimeError("IMAP DELETE failed")
            if status not in ("OK", "NO") or still_listed:
                raise ActionDeleteUnconfirmedError()

    async def move(self, message: MailMessage, folder: str, *, target_id: str | None = None) -> dict:
        # Pin the LIST name even if the server reassigns a special-use flag.
        if target_id is not None and folder != "INBOX":
            folder = PROVIDER_FOLDER + target_id
        return await self._run(message, folder, None, named=True)

    async def apply(self, message: MailMessage, kind: ActionKind) -> dict:
        folder = {"archive": "ARCHIVE", "trash": "TRASH", "spam": "SPAM", "restore": "INBOX"}.get(kind, message.folder)
        is_read = kind == "mark_read" if kind in ("mark_read", "mark_unread") else None
        is_flagged = kind == "flag" if kind in FLAG_ACTIONS else None
        return await self._run(message, folder, is_read, is_flagged)

    async def revert(self, message: MailMessage, previous: dict) -> dict:
        return await self._run(message, previous["folder"], previous.get("is_read"))

    async def delete_permanently(self, message: MailMessage) -> None:
        """``\\Deleted`` plus ``UID EXPUNGE`` in the trash mailbox; UIDPLUS is required."""
        if not imap_locatable(message):
            raise ActionUnsupportedError()
        try:
            await self._with_action_connection(
                partial(self._delete_permanently, message=message), retry_preflight=True,
            )
        except _ImapDeleteNeedsCheck as check:
            try:
                await self._with_action_connection(check.recover, fresh=True)
            except (_ImapDeleteFailed, ActionDeleteUnconfirmedError):
                raise
            except Exception:
                # The recovery could not confirm what happened, including when a new login is unavailable.
                raise ActionDeleteUnconfirmedError() from None

    def _delete_permanently(self, connection, message: MailMessage) -> None:
        # The capabilities are refreshed explicitly after the login above, because older
        # imaplib versions keep the pre-login set; a failed refresh refuses the deletion.
        capabilities = _capabilities_after_login(connection)
        # The listing is read fresh here with the roles asked for explicitly, so a
        # special-use role that changed after the proposal is caught before any
        # destructive command; a rejected role discovery refuses the deletion.
        listing = _role_aware_list(connection, capabilities)
        trash = _trash_mailbox(listing, capabilities)
        if "UIDPLUS" not in capabilities:
            # Without UIDPLUS there is no UID EXPUNGE, and a mailbox-wide EXPUNGE could also
            # remove another client's deletions, so permanent deletion is refused.
            raise ActionUnsupportedError()
        _ok(connection.select(_quoted(trash)))
        generation, _, uid = message.provider_uid.partition(":")
        if not uid.isascii() or not uid.isdigit() or not message.rfc_message_id:
            raise ActionUnsupportedError()
        if _uidvalidity(connection) != generation:
            raise RuntimeError("Indexed IMAP folder UIDVALIDITY changed")
        identity = ("HEADER", "Message-ID", _quoted(message.rfc_message_id))
        if not _imap_uid_present(connection, uid, *identity):
            # Only a separate, exact UID read can distinguish an absent mail from a
            # present UID whose Message-ID search did not match.
            if not _imap_uid_present(connection, uid):
                raise LookupError("IMAP message not found")
            raise RuntimeError("IMAP message not uniquely found")
        already_deleted = _imap_uid_present(connection, uid, "DELETED")
        original_flag = "DELETED" if already_deleted else "UNDELETED"
        expunge_attempted = False
        expunge_refused = False
        failure: Exception | None = None
        try:
            if not already_deleted:
                try:
                    status, _ = connection.uid("STORE", uid, "+FLAGS", "(\\Deleted)")
                except imaplib.IMAP4.abort:
                    raise
                except imaplib.IMAP4.error:
                    # imaplib raises for tagged BAD instead of returning the status.
                    status = "BAD"
                if status != "OK":
                    raise _ImapDeleteFailed()
            expunge_attempted = True
            try:
                status, _ = connection.uid("EXPUNGE", uid)
            except imaplib.IMAP4.abort:
                raise
            except imaplib.IMAP4.error:
                # imaplib raises for tagged BAD instead of returning the status.
                status = "BAD"
            if status != "OK":
                expunge_refused = True
                # Remove only the flag this call added. Never close with EXPUNGE.
                if not already_deleted:
                    _ok(connection.uid("STORE", uid, "-FLAGS", "(\\Deleted)"))
                if _imap_uid_present(connection, uid, original_flag):
                    raise _ImapDeleteFailed()
            elif not _imap_uid_present(connection, uid):
                return
        except _ImapDeleteFailed:
            raise
        except (imaplib.IMAP4.error, OSError, RuntimeError) as error:
            # A dropped reply does not establish whether the provider ran the command.
            failure = error

        def recover(connection) -> None:
            # Only restore a flag we may have added when EXPUNGE did not run.
            restore_flag = not already_deleted and (not expunge_attempted or expunge_refused)
            if restore_flag:
                capabilities = _capabilities_after_login(connection)
                if _trash_mailbox(_role_aware_list(connection, capabilities), capabilities) != trash:
                    raise ActionUnsupportedError()
            _ok(connection.select(_quoted(trash), readonly=not restore_flag))
            if _uidvalidity(connection) == generation:
                if restore_flag:
                    if _imap_uid_present(connection, uid, *identity, "DELETED"):
                        _ok(connection.uid("STORE", uid, "-FLAGS", "(\\Deleted)"))
                    if _imap_uid_present(connection, uid, *identity, "UNDELETED"):
                        raise _ImapDeleteFailed()
                elif expunge_refused:
                    if _imap_uid_present(connection, uid, original_flag):
                        raise _ImapDeleteFailed()
                elif not _imap_uid_present(connection, uid):
                    return
            raise ActionDeleteUnconfirmedError()

        raise _ImapDeleteNeedsCheck(recover) from failure

    async def _run(self, message: MailMessage, folder: str, is_read: bool | None, is_flagged: bool | None = None,
                   *, named: bool = False) -> dict:
        if not imap_locatable(message):
            raise ActionUnsupportedError()
        expected = message.imap_uidvalidity
        if message.folder == "INBOX" and (folder == "TRASH" or named or is_flagged is not None) and expected is None:
            expected = await message_access.legacy_imap_uidvalidity(message)
        return await self._with_action_connection(partial(
            self._change, message=message, folder=folder, is_read=is_read, expected=expected,
            is_flagged=is_flagged, named=named,
        ), retry_preflight=True)

    def _change(self, connection, message: MailMessage, folder: str, is_read: bool | None,
                expected: str | None, is_flagged: bool | None = None, named: bool = False) -> dict:
        listing = _ok(connection.list('""', '"*"')) if message.folder != "INBOX" or folder != "INBOX" else []
        source = _folder(message.folder, listing)
        target = _folder(folder, listing)
        capabilities = {value.decode().upper() if isinstance(value, bytes) else value.upper() for value in connection.capabilities}
        moving = source != target
        if named and not moving:
            raise ActionUnsupportedError()
        plain_expunge = moving and not capabilities.intersection({"MOVE", "UIDPLUS"})
        if plain_expunge and not named:
            raise ActionUnsupportedError()
        if moving and not message.rfc_message_id:
            # Undo must be able to locate the message after its folder UID changes.
            raise ActionUnsupportedError()
        if named and "UIDPLUS" not in capabilities:
            # Without COPYUID the destination lookup must be unambiguous after the move.
            _ok(connection.select(_quoted(target)))
            if _ok(connection.uid("SEARCH", None, "HEADER", "Message-ID", _quoted(message.rfc_message_id))) != [b""]:
                raise ActionUnsupportedError()
        _ok(connection.select(_quoted(source)))
        if is_flagged is not None and message.folder == "INBOX" and not expected:
            # A mailbox reset reuses UIDs: without the generation this could flag another message.
            raise RuntimeError("Missing indexed IMAP UIDVALIDITY")
        uid = _message_uid(connection, message, expected=expected)
        if not uid.isdigit():
            raise ActionUnsupportedError()
        updates = {}
        if moving and (folder == "TRASH" or named) and message.folder == "INBOX":
            # An IMAP UID command can return OK even if it matched no message.
            if not expected:
                raise RuntimeError("Missing indexed IMAP UIDVALIDITY")
            _search(connection, message, uid)
            updates["imap_source_uidvalidity"] = expected
            updates["imap_uidvalidity"] = None
        if plain_expunge and _ok(connection.uid("SEARCH", None, "DELETED")) != [b""]:
            # A mailbox-wide EXPUNGE would also remove another client's deletions.
            raise ActionUnsupportedError()
        try:
            if is_read is not None:
                _ok(connection.uid("STORE", uid, "+FLAGS" if is_read else "-FLAGS", "(\\Seen)"))
            if is_flagged is not None:
                _ok(connection.uid("STORE", uid, "+FLAGS" if is_flagged else "-FLAGS", "(\\Flagged)"))
                _confirm_flagged(connection, uid, is_flagged)
            stored_uid = message.provider_uid
            if moving:
                _ok(connection.uid("MOVE" if "MOVE" in capabilities else "COPY", uid, _quoted(target)))
                _, copy_data = connection.response("COPYUID")
                copied_uid = None
                if copy_data and isinstance(copy_data[0], bytes):
                    match = re.fullmatch(rb"(\d+) (\d+) (\d+)", copy_data[0])
                    if match and match[2].decode() == uid:
                        validity, copied_uid = match[1].decode(), match[3].decode()
                # Archive history uses the destination UIDVALIDITY and UID as well.
                # Without COPYUID keep the existing Message-ID lookup for archive.
                if folder == "TRASH" or named or (folder in ("ARCHIVE", "SPAM") and copied_uid is not None):
                    if copied_uid is None:
                        _ok(connection.select(_quoted(target)))
                        copied_uid = _search(connection, message)
                        validity = _uidvalidity(connection)
                        if "MOVE" not in capabilities:
                            _ok(connection.select(_quoted(source)))
                            if _message_uid(connection, message, expected=expected) != uid:
                                raise RuntimeError("Indexed IMAP UID changed")
                            if message.folder == "INBOX":
                                _search(connection, message, uid)
                    stored_uid = f"{validity}:{copied_uid}"
                    if folder == "ARCHIVE" and not named:
                        updates["imap_uidvalidity"] = validity
                if "MOVE" not in capabilities:
                    _ok(connection.uid("STORE", uid, "+FLAGS", "(\\Deleted)"))
                    if plain_expunge:
                        if _ok(connection.uid("SEARCH", None, "DELETED")) != [uid.encode()]:
                            raise RuntimeError("IMAP deleted set changed")
                        _ok(connection.expunge())
                    else:
                        _ok(connection.uid("EXPUNGE", uid))
                if folder == "INBOX":
                    if copied_uid is not None:
                        stored_uid = copied_uid
                    else:
                        _ok(connection.select(_quoted(target)))
                        stored_uid = _search(connection, message)
                        validity = _uidvalidity(connection)
                    updates["imap_uidvalidity"] = validity
            return {"provider_uid": stored_uid, **updates}
        except _IMAP_CONNECTION_ERRORS as error:
            # The write or its readback may have lost its reply. Never resubmit the current mail.
            raise ActionUpdateUnconfirmedError() from error
