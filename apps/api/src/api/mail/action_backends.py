"""Provider mutations; callers retain the pre-action index snapshot for undo."""

import asyncio
import imaplib
import json
import re
from contextlib import contextmanager, suppress
from typing import NamedTuple, Protocol
from urllib.parse import quote

import httpx
from db.accessors import mail_message as message_access
from db.models.mail_account import MailAccount, gmail_studio
from db.models.mail_message import IMAP_RETIRED, PROVIDER_FOLDER, MailMessage

from api.mail import connectors, providers, service, transport
from api.mail.actions import (
    FLAG_ACTIONS, FOLDER_ACTION_DESTINATIONS, FOLDER_ACTION_SOURCES, ActionKind, ActionUncertainError, ActionUnsupportedError, write_connector_labels,
)
from api.mail.seed_ids import is_seed_account
from api.mail.provider_folders import GRAPH_FOLDERS, ProviderFolder, graph_folders, imap_display_name, imap_mailboxes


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


async def _headers(account: MailAccount) -> dict[str, str]:
    credentials = await service.load_credentials(account)
    return {"Authorization": f"Bearer {await service.valid_access_token(account, credentials)}"}


class LabelBackend:
    def __init__(self, account: MailAccount, *, connector: bool = False):
        self.account = account
        self.connector = connector

    async def is_flagged(self, message: MailMessage) -> bool:
        """Read the live mark, as the index only knows the last sync. Gmail Studio reads it while writing."""
        if self.connector:
            return message.is_flagged
        headers = await _headers(self.account)
        async with httpx.AsyncClient(timeout=30, base_url=providers.GMAIL_API, headers=headers) as client:
            response = await client.get(f"/messages/{quote(message.provider_uid, safe='')}", params={"format": "minimal"})
            response.raise_for_status()
            return "STARRED" in response.json().get("labelIds", [])

    async def list_user_labels(self) -> dict[str, str]:
        headers = await _headers(self.account)
        async with httpx.AsyncClient(timeout=30, base_url=providers.GMAIL_API, headers=headers) as client:
            response = await client.get("/labels")
            response.raise_for_status()
            return {label["id"]: label["name"] for label in response.json()["labels"]
                    if label["type"] == "user"}

    async def change_user_labels(
        self, message: MailMessage, *, add: set[str], remove: set[str], move: bool = False,
    ) -> tuple[dict, dict]:
        """Return confirmed index fields and the inverse of this specific change."""
        headers = await _headers(self.account)
        path = f"/messages/{quote(message.provider_uid, safe='')}"
        async with httpx.AsyncClient(timeout=30, base_url=providers.GMAIL_API, headers=headers) as client:
            response = await client.get(path, params={"format": "minimal"})
            response.raise_for_status()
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

    @staticmethod
    async def _modify(client: httpx.AsyncClient, path: str, added: list[str], removed: list[str]) -> httpx.Response:
        response = await client.post(path + "/modify", json={"addLabelIds": added, "removeLabelIds": removed})
        response.raise_for_status()
        return response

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
            headers = await _headers(self.account)
            path = f"/messages/{quote(message.provider_uid, safe='')}"
            async with httpx.AsyncClient(timeout=30, base_url=providers.GMAIL_API, headers=headers) as client:
                if kind == "trash" or ("TRASH" in added):
                    response = await client.post(path + "/trash")
                    response.raise_for_status()
                    return {"labels_json": json.dumps(sorted(desired))}
                elif "TRASH" in removed or (kind == "restore" and message.folder == "TRASH"):
                    response = await client.post(path + "/untrash")
                    response.raise_for_status()
                # TRASH is managed by its dedicated endpoints, not modify.
                added = [label for label in added if label != "TRASH"]
                removed = [label for label in removed if label != "TRASH"]
                if added or removed:
                    await self._modify(client, path, added, removed)
        return {"labels_json": json.dumps(sorted(desired))}


def folder_backend(account: MailAccount) -> "GraphBackend | ImapBackend":
    backend = backend_for(account)
    if not isinstance(backend, (GraphBackend, ImapBackend)):
        raise ActionUnsupportedError()
    return backend


class MovePartialError(RuntimeError):
    """The provider write of an IMAP move started but failed; carries what is known about the copy.

    `rolled_back` tells whether the pre-move state was proven restored at the provider.
    `source_gone` tells that the source could not be proven to exist anymore, so the copy is kept
    and may be the mail's only home; only then may the copy be indexed.
    """

    def __init__(self, copy_uid: str | None, copy_validity: str | None, rolled_back: bool, *, source_gone: bool = False):
        super().__init__("Partial IMAP move")
        self.copy_uid = copy_uid
        self.copy_validity = copy_validity
        self.rolled_back = rolled_back
        self.source_gone = source_gone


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

    async def list_folders(self) -> list[ProviderFolder]:
        return await graph_folders(await _headers(self.account))

    async def move(self, message: MailMessage, folder: str, *, target_id: str | None = None, evidence: dict | None = None) -> dict:
        return await self._change(message, folder=folder, target_id=target_id, evidence=evidence)

    async def _change(self, message: MailMessage, *, folder: str | None = None, is_read: bool | None = None,
                      flag_status: str | None = None, target_id: str | None = None, evidence: dict | None = None) -> dict:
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
                if evidence and evidence.get("moved_to") == folder and evidence.get("moved_uid"):
                    # A recorded earlier attempt already moved it: verify at the provider, do not move again.
                    try:
                        response = await client.get(f"/me/messages/{quote(str(evidence['moved_uid']), safe='')}",
                                                    params={"$select": "id,parentFolderId"})
                    except httpx.TransportError as error:
                        # The recorded copy cannot be verified: the state is not proven.
                        raise ActionUncertainError() from error
                    if response.status_code == 200 and response.json().get("parentFolderId") == destination:
                        return {"provider_uid": str(evidence["moved_uid"])}
                try:
                    response = await client.post(f"/me/messages/{quote(uid, safe='')}/move", json={"destinationId": destination})
                    response.raise_for_status()
                except httpx.HTTPStatusError as error:
                    if 400 <= error.response.status_code < 500 and error.response.status_code != 408:
                        raise
                    # A server error or a 408 after the write may still have applied it.
                    raise ActionUncertainError() from error
                except httpx.TransportError as error:
                    # The reply was lost; the move may have been applied.
                    raise ActionUncertainError() from error
                try:
                    moved = response.json()
                except ValueError as error:
                    # A success answer that cannot be read may still have applied the move.
                    raise ActionUncertainError() from error
                if not isinstance(moved, dict):
                    raise ActionUncertainError()
                if target_id and moved.get("parentFolderId", target_id) != target_id:
                    raise RuntimeError("Unexpected Graph destination")
                uid = moved.get("id")
                if not isinstance(uid, str) or not uid:
                    # A success answer without an ID proves nothing about the new location.
                    raise ActionUncertainError()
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

    async def revert(self, message: MailMessage, previous: dict) -> dict:
        updates = await self._change(message, folder=previous["folder"], is_read=previous["is_read"])
        # An earlier move's snapshot ID is no longer valid, even for read-only undo.
        return {"provider_uid": message.provider_uid} | updates


def _quoted(value: str) -> str:
    if any(character in value for character in ("\r", "\n", "\x00")):
        raise ActionUnsupportedError()
    return '"' + value.replace('\\', '\\\\').replace('"', '\\"') + '"'


def _ok(result):
    status, data = result
    if status != "OK":
        raise RuntimeError("IMAP command failed")
    return data


def _folder(folder: str, listing: list) -> str:
    if folder == "INBOX":
        return "INBOX"
    parsed = imap_mailboxes(listing)
    if folder.startswith(PROVIDER_FOLDER):
        wire = folder.removeprefix(PROVIDER_FOLDER)
        if any(name == wire for _, name in parsed):
            return wire
        raise ActionUnsupportedError()
    special = {"ARCHIVE": "\\archive", "TRASH": "\\trash", "SPAM": "\\junk", "DRAFTS": "\\drafts"}.get(folder)
    if special is None:
        raise ActionUnsupportedError()
    for flags, name in parsed:
        if special in flags:
            return name
    for fallback in {"ARCHIVE": ("Archive", "Archiv"), "TRASH": ("Trash", "Papierkorb", "Deleted Items"), "SPAM": ("Junk", "Spam", "Junk E-Mail", "Junk-E-Mail", "Bulk", "Bulk Mail"),
                     # "Entw&APw-rfe" is "Entwürfe" in IMAP's modified UTF-7 mailbox encoding.
                     "DRAFTS": ("Drafts", "Entw&APw-rfe", "Draft", "INBOX.Drafts")}[folder]:
        if any(name == fallback for _, name in parsed):
            return fallback
    raise ActionUnsupportedError()


class _MessageGone(RuntimeError):
    """The indexed UID no longer names this message in the selected mailbox."""


def _search(connection, message: MailMessage, uid: str | None = None) -> str:
    if not message.rfc_message_id:
        raise ActionUnsupportedError()
    within = ("UID", uid) if uid else ()
    data = _ok(connection.uid("SEARCH", None, *within, "HEADER", "Message-ID", _quoted(message.rfc_message_id)))
    uids = data[0].split() if data and data[0] else []
    if len(uids) != 1 or not uids[0].isdigit() or (uid and uids[0].decode() != uid):
        raise _MessageGone("IMAP message not uniquely found")
    return uids[0].decode()


def _deleted_uids(connection) -> set[str]:
    data = _ok(connection.uid("SEARCH", None, "DELETED"))
    return {uid.decode() for uid in (data[0].split() if data and data[0] else [])}


def _select_checked(connection, mailbox: str, message: MailMessage, uid: str, validity: str | None) -> None:
    """Select a mailbox again and recheck UIDVALIDITY and the Message-ID of the UID about to change."""
    selected = _select(connection, mailbox)
    if validity is not None and selected != validity:
        raise RuntimeError("IMAP UIDVALIDITY changed")
    if _search(connection, message, uid) != uid:
        raise RuntimeError("IMAP message changed under its UID")


def _target_precheck(connection, target: str, message: MailMessage, evidence: dict | None, dest_key: str) -> tuple[str, str, str | None]:
    """Scan the target by Message-ID before copying.

    Returns ("empty" | "reuse" | "remove", target UIDVALIDITY, matched UID). A Message-ID match in the
    target alone never counts as an earlier copy: only a copy this attempt recorded as evidence may be
    reused, and only while it is not flagged \\Deleted. Any other match refuses the move. `dest_key`
    compares like with like: a special-folder destination and its PROVIDER: mailbox are the same.
    """
    validity = _select(connection, target)
    # "ALL" marks this scan as a target lookup, next to the source search by Message-ID alone.
    data = _ok(connection.uid("SEARCH", None, "ALL", "HEADER", "Message-ID", _quoted(message.rfc_message_id)))
    matches = [uid.decode() for uid in (data[0].split() if data and data[0] else [])]
    if not matches:
        return "empty", validity, None
    if len(matches) > 1:
        raise ActionUnsupportedError()
    only = matches[0]
    if (evidence and evidence.get("moved_to") == dest_key and evidence.get("moved_copy_uid") == only
            and (evidence.get("moved_uidvalidity") or validity) == validity):
        return ("reuse" if only not in _deleted_uids(connection) else "remove"), validity, only
    raise ActionUnsupportedError()


def _evidence_copy(connection, target: str, message: MailMessage, evidence: dict | None, dest_key: str) -> tuple[str | None, str | None]:
    """The copy a recorded earlier attempt left in the target, for when the source is already gone."""
    validity = _select(connection, target)
    data = _ok(connection.uid("SEARCH", None, "ALL", "HEADER", "Message-ID", _quoted(message.rfc_message_id)))
    matches = [uid.decode() for uid in (data[0].split() if data and data[0] else [])]
    copy_uid = evidence.get("moved_copy_uid") if evidence and evidence.get("moved_to") == dest_key else None
    if not matches:
        return None, None
    # A Message-ID match in the target alone never counts as an earlier copy.
    if copy_uid is None or len(matches) != 1 or matches[0] != copy_uid:
        raise ActionUnsupportedError()
    if (evidence.get("moved_uidvalidity") or validity) != validity:
        raise ActionUnsupportedError()
    if _search(connection, message, copy_uid) != copy_uid or copy_uid in _deleted_uids(connection):
        # The recorded copy is gone, renamed or flagged \\Deleted: it is not proven to be this mail.
        raise ActionUnsupportedError()
    return copy_uid, validity


def _remove_recorded_copy(connection, target: str, message: MailMessage, copy_uid: str, validity: str, capabilities: set[str]) -> None:
    """Remove a copy proven to be this attempt's (recorded evidence, target UIDVALIDITY and Message-ID)."""
    if _select(connection, target) != validity:
        raise RuntimeError("IMAP UIDVALIDITY changed")
    if _search(connection, message, copy_uid) != copy_uid:
        raise RuntimeError("IMAP message changed under its UID")
    if "UIDPLUS" in capabilities:
        _ok(connection.uid("EXPUNGE", copy_uid))
    elif _deleted_uids(connection) == {copy_uid}:
        # A mailbox-wide EXPUNGE must not remove another client's deletions.
        _ok(connection.expunge())
    else:
        raise RuntimeError("IMAP deleted set changed")


class _Rollback(NamedTuple):
    restored: bool      # the pre-move state was proven restored at the provider
    source_gone: bool   # the source could not be proven to exist; the copy is kept and may be indexed


def _rollback_partial_move(connection, source: str, target: str, message: MailMessage, uid: str,
                           source_validity: str | None, copied_uid: str | None, copy_validity: str | None,
                           capabilities: set[str]) -> _Rollback:
    """Best-effort rollback of a partial COPY move.

    The target copy is deleted only when it is proven to come from this attempt (its COPYUID, or
    without UIDPLUS because the target held no match directly before the COPY and holds exactly one
    afterwards), after rechecking the target's UIDVALIDITY. Before that deletion the source must be
    proven to still exist — same UIDVALIDITY, UID and Message-ID, with \\Deleted cleared and read
    back, because UID STORE answers OK for a missing UID. If the source is gone, the copy is kept.
    """
    try:
        selected = _select(connection, source)
        if source_validity is not None and selected != source_validity:
            return _Rollback(False, False)  # the generation changed: nothing is proven
    except Exception:
        return _Rollback(False, False)
    source_gone = False
    try:
        _search(connection, message, uid)
    except _MessageGone:
        # Expunged by another client, or a different mail under the same UID: only the first is proven.
        source_gone = _uid_absent(connection, uid)
        if not source_gone:
            return _Rollback(False, False)
    except Exception:
        return _Rollback(False, False)
    if source_gone:
        return _Rollback(False, True)  # keep the copy; it may be the mail's only home
    try:
        _ok(connection.uid("STORE", uid, "-FLAGS", "(\\Deleted)"))
        if uid in _deleted_uids(connection):
            return _Rollback(False, False)  # \\Deleted not proven cleared
    except Exception:
        return _Rollback(False, False)
    if copied_uid is None:
        return _Rollback(True, False)
    try:
        selected = _select(connection, target)
        if copy_validity is not None and selected != copy_validity:
            return _Rollback(False, False)  # the target generation changed; do not delete by UID
        if _search(connection, message, copied_uid) != copied_uid:
            return _Rollback(False, False)
        _ok(connection.uid("STORE", copied_uid, "+FLAGS", "(\\Deleted)"))
        if "UIDPLUS" in capabilities:
            _ok(connection.uid("EXPUNGE", copied_uid))
        elif _deleted_uids(connection) == {copied_uid}:
            _ok(connection.expunge())
        else:
            return _Rollback(False, False)
        return _Rollback(True, False)
    except Exception:
        return _Rollback(False, False)


def imap_locatable(message: MailMessage) -> bool:
    # Sync observed an INBOX disappearance. Neither marker is a physical Archive UID.
    return message.folder not in {"IMAP_DELETED", IMAP_RETIRED} and not (
        message.folder == "ARCHIVE" and message.provider_uid.startswith(("inbox:", "retired:")))


def _message_uid(connection, message: MailMessage, *, expected: str | None = None, selected_validity: str | None = None) -> str:
    if not imap_locatable(message):
        raise ActionUnsupportedError()
    # imaplib hands the UIDVALIDITY response out only once, so a caller that already read it right
    # after SELECT passes it on; otherwise it is read here, once, and only where it is needed.
    if message.folder == "INBOX":
        generation = expected or getattr(message, "imap_uidvalidity", None)
        if generation:
            live = selected_validity if selected_validity is not None else _uidvalidity(connection)
            if live != generation:
                raise RuntimeError("Indexed IMAP UIDVALIDITY changed")
        return message.provider_uid
    if ":" in message.provider_uid:
        uid_validity, uid = message.provider_uid.split(":", 1)
        live = selected_validity if selected_validity is not None else _uidvalidity(connection)
        if uid.isdigit() and live == uid_validity:
            return _search(connection, message, uid)
        # A legacy Archive row can carry the Inbox generation in its qualified UID while the Archive
        # mailbox has another value; the unique Message-ID match in the selected mailbox proves it then.
        if (message.folder == "ARCHIVE" and uid.isdigit()
                and uid_validity == (getattr(message, "imap_uidvalidity", None) or "")):
            return _search(connection, message)
        raise RuntimeError("Indexed IMAP folder UIDVALIDITY changed")
    return _search(connection, message)


def _copyuid(connection, source_uid: str) -> tuple[str | None, str | None]:
    """The COPYUID response code names the created copy: (target UIDVALIDITY, copy UID)."""
    _, copy_data = connection.response("COPYUID")
    if copy_data and isinstance(copy_data[0], bytes):
        match = re.fullmatch(rb"(\d+) (\d+) (\d+)", copy_data[0])
        if match and match[2].decode() == source_uid:
            return match[1].decode(), match[3].decode()
    return None, None


def _uid_absent(connection, uid: str) -> bool:
    """Whether the UID no longer exists at all in the selected mailbox (an expunge), as opposed
    to naming a different mail after a generation change — which would prove nothing."""
    try:
        data = _ok(connection.uid("SEARCH", None, "UID", uid, "ALL"))
    except Exception:
        return False
    return not (data and data[0] and uid.encode() in data[0].split())


def _uidvalidity(connection) -> str:
    _, values = connection.response("UIDVALIDITY")
    if not values or not isinstance(values[0], bytes) or not values[0].isdigit():
        raise RuntimeError("Missing IMAP UIDVALIDITY")
    return values[0].decode()


def _select(connection, mailbox: str, *, readonly: bool = False) -> str:
    """SELECT a mailbox and read its UIDVALIDITY once.

    imaplib hands an untagged response out only once and clears it, so the value is read here and
    returned to be passed on; reading it again after the same SELECT would fail on a real server.
    """
    if readonly:
        _ok(connection.select(_quoted(mailbox), readonly=True))
    else:
        _ok(connection.select(_quoted(mailbox)))
    return _uidvalidity(connection)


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
        try:
            _ok(connection.login(self.account.email_address, password))
            yield connection
        finally:
            with suppress(imaplib.IMAP4.error, OSError):
                connection.logout()

    async def is_flagged(self, message: MailMessage) -> bool:
        if not imap_locatable(message):
            raise ActionUnsupportedError()
        expected = message.imap_uidvalidity
        if message.folder == "INBOX" and expected is None:
            expected = await message_access.legacy_imap_uidvalidity(message)
        return await asyncio.to_thread(self._read_flagged, *await self._credentials(), message, expected)

    def _read_flagged(self, host: str, port: int, password: str, message: MailMessage, expected: str | None) -> bool:
        with self._connection(host, port, password) as connection:
            listing = _ok(connection.list('""', '"*"')) if message.folder != "INBOX" else []
            selected = _select(connection, _folder(message.folder, listing), readonly=True)
            if message.folder == "INBOX" and not expected:
                # A mailbox reset reuses UIDs: without the generation this could read another message.
                raise RuntimeError("Missing indexed IMAP UIDVALIDITY")
            uid = _message_uid(connection, message, expected=expected, selected_validity=selected)
            if not uid.isdigit():
                raise ActionUnsupportedError()
            return _flagged(connection, uid)

    async def list_folders(self) -> list[ProviderFolder]:
        return await asyncio.to_thread(self._list_folders, *await self._credentials())

    def _list_folders(self, host: str, port: int, password: str) -> list[ProviderFolder]:
        with self._connection(host, port, password) as connection:
            listing = _ok(connection.list('""', '"*"'))
        special = {}
        for key in ("ARCHIVE", "TRASH", "SPAM"):
            with suppress(ActionUnsupportedError):
                special[_folder(key, listing)] = key
        return [ProviderFolder(id=name, name=imap_display_name(name),
                               special="INBOX" if name.upper() == "INBOX" else special.get(name))
                for _, name in imap_mailboxes(listing)]

    async def move(self, message: MailMessage, folder: str, *, target_id: str | None = None, evidence: dict | None = None) -> dict:
        # Pin the LIST name even if the server reassigns a special-use flag.
        if target_id is not None and folder != "INBOX":
            folder = PROVIDER_FOLDER + target_id
        return await self._run(message, folder, None, named=True, evidence=evidence)

    async def apply(self, message: MailMessage, kind: ActionKind) -> dict:
        folder = {"archive": "ARCHIVE", "trash": "TRASH", "spam": "SPAM", "restore": "INBOX"}.get(kind, message.folder)
        is_read = kind == "mark_read" if kind in ("mark_read", "mark_unread") else None
        is_flagged = kind == "flag" if kind in FLAG_ACTIONS else None
        return await self._run(message, folder, is_read, is_flagged)

    async def revert(self, message: MailMessage, previous: dict) -> dict:
        return await self._run(message, previous["folder"], previous["is_read"])

    async def _run(self, message: MailMessage, folder: str, is_read: bool | None, is_flagged: bool | None = None,
                   *, named: bool = False, evidence: dict | None = None) -> dict:
        if not imap_locatable(message):
            raise ActionUnsupportedError()
        expected = message.imap_uidvalidity
        if message.folder == "INBOX" and (folder == "TRASH" or named or is_flagged is not None) and expected is None:
            expected = await message_access.legacy_imap_uidvalidity(message)
        return await asyncio.to_thread(self._change, *await self._credentials(), message, folder, is_read, expected, is_flagged, named=named, evidence=evidence)

    def _change(self, host: str, port: int, password: str, message: MailMessage, folder: str, is_read: bool | None,
                expected: str | None, is_flagged: bool | None = None, named: bool = False, evidence: dict | None = None) -> dict:
        with self._connection(host, port, password) as connection:
            listing = _ok(connection.list('""', '"*"')) if message.folder != "INBOX" or folder != "INBOX" else []
            source = _folder(message.folder, listing)
            target = _folder(folder, listing)
            # Compare destinations like with like: a special folder and its PROVIDER: mailbox name are
            # the same destination (ARCHIVE and PROVIDER:Archive), so recorded evidence still matches.
            special_wire = {}
            for key in ("ARCHIVE", "TRASH", "SPAM"):
                with suppress(ActionUnsupportedError):
                    special_wire[_folder(key, listing)] = key
            dest_key = special_wire.get(target, folder) if folder.startswith(PROVIDER_FOLDER) else folder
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
            source_validity = expected
            if named and "MOVE" in capabilities and "UIDPLUS" not in capabilities:
                # Without COPYUID the destination lookup must be unambiguous after the atomic move.
                _ok(connection.select(_quoted(target)))
                if _ok(connection.uid("SEARCH", None, "HEADER", "Message-ID", _quoted(message.rfc_message_id))) != [b""]:
                    raise ActionUnsupportedError()
            live_source = _select(connection, source)
            if message.folder != "INBOX":
                # A non-INBOX source lives in its own mailbox generation, not the indexed Inbox one:
                # legacy Archive rows carry the Inbox UIDVALIDITY while the Archive mailbox has another.
                source_validity = live_source
            if is_flagged is not None and message.folder == "INBOX" and not expected:
                # A mailbox reset reuses UIDs: without the generation this could flag another message.
                raise RuntimeError("Missing indexed IMAP UIDVALIDITY")
            if moving and (folder == "TRASH" or named) and message.folder == "INBOX" and not expected:
                raise RuntimeError("Missing indexed IMAP UIDVALIDITY")
            updates = {}
            source_gone = False
            try:
                uid = _message_uid(connection, message, expected=expected, selected_validity=live_source)
                if not uid.isdigit():
                    raise ActionUnsupportedError()
                if moving and (folder == "TRASH" or named) and message.folder == "INBOX":
                    # An IMAP UID command can return OK even if it matched no message.
                    _search(connection, message, uid)
            except ActionUnsupportedError:
                raise
            except _MessageGone:
                if not moving:
                    raise
                # The source is gone: an earlier attempt may have finished the provider move.
                uid, source_gone = None, True
            if moving and (folder == "TRASH" or named) and message.folder == "INBOX":
                updates["imap_source_uidvalidity"] = expected
                updates["imap_uidvalidity"] = None
            if is_read is not None and uid is not None:
                _ok(connection.uid("STORE", uid, "+FLAGS" if is_read else "-FLAGS", "(\\Seen)"))
            if is_flagged is not None and uid is not None:
                _ok(connection.uid("STORE", uid, "+FLAGS" if is_flagged else "-FLAGS", "(\\Flagged)"))
                _confirm_flagged(connection, uid, is_flagged)
            stored_uid = message.provider_uid
            if moving:
                can_move = "MOVE" in capabilities
                copied_uid = None
                validity = None
                if not source_gone:
                    if not can_move:
                        # Any Message-ID match in the target refuses the move unless it is the
                        # recorded copy of this attempt; a match alone never proves an earlier copy.
                        status, target_validity, recorded = _target_precheck(connection, target, message, evidence, dest_key)
                        _select_checked(connection, source, message, uid, source_validity)
                        if plain_expunge and _deleted_uids(connection):
                            # A mailbox-wide EXPUNGE would also remove another client's deletions.
                            raise ActionUnsupportedError()
                        if status == "remove":
                            # The recorded copy is flagged \\Deleted and cannot be reused: remove the
                            # proven copy, then copy again, so exactly one copy remains.
                            _remove_recorded_copy(connection, target, message, recorded, target_validity, capabilities)
                            _select_checked(connection, source, message, uid, source_validity)
                            status = "empty"
                        if status == "reuse":
                            validity, copied_uid = target_validity, recorded
                        else:
                            try:
                                _ok(connection.uid("COPY", uid, _quoted(target)))
                            except (imaplib.IMAP4.abort, OSError, TimeoutError) as error:
                                # The reply was lost; the COPY may have been applied.
                                raise ActionUncertainError(copy_uid=copied_uid, copy_validity=validity) from error
                            validity, copied_uid = _copyuid(connection, uid)
                            if copied_uid is None:
                                if "UIDPLUS" in capabilities:
                                    # UIDPLUS but no COPYUID: the copy cannot be proven, and the
                                    # Message-ID search is only for servers without UIDPLUS.
                                    raise ActionUncertainError()
                                # Without UIDPLUS there is no COPYUID: the target held no match
                                # directly before the COPY and must hold exactly one afterwards.
                                try:
                                    if _select(connection, target) != target_validity:
                                        raise ActionUncertainError(copy_validity=target_validity)
                                    data = _ok(connection.uid("SEARCH", None, "ALL", "HEADER", "Message-ID", _quoted(message.rfc_message_id)))
                                    found = [found_uid.decode() for found_uid in (data[0].split() if data and data[0] else [])]
                                    if len(found) != 1:
                                        raise ActionUncertainError(copy_validity=target_validity)
                                    validity, copied_uid = target_validity, found[0]
                                except ActionUncertainError:
                                    raise
                                except Exception as error:
                                    # A failed target read after a successful COPY: the state is not proven.
                                    raise ActionUncertainError(copy_validity=target_validity) from error
                    else:
                        if named and "UIDPLUS" not in capabilities:
                            _ok(connection.select(_quoted(target)))
                            if _ok(connection.uid("SEARCH", None, "HEADER", "Message-ID", _quoted(message.rfc_message_id))) != [b""]:
                                raise ActionUnsupportedError()
                        _select_checked(connection, source, message, uid, source_validity)
                        try:
                            _ok(connection.uid("MOVE", uid, _quoted(target)))
                        except (imaplib.IMAP4.abort, OSError, TimeoutError) as error:
                            # The reply was lost; the MOVE may have been applied.
                            raise ActionUncertainError() from error
                        validity, copied_uid = _copyuid(connection, uid)
                else:
                    # The source is gone: index the target copy only through recorded evidence of it.
                    copied_uid, validity = _evidence_copy(connection, target, message, evidence, dest_key)
                    if copied_uid is None:
                        raise _MessageGone("IMAP message not uniquely found")
                if folder == "TRASH" or named:
                    if copied_uid is None:
                        if "UIDPLUS" in capabilities:
                            # UIDPLUS but no COPYUID after the native move: uncertain; the
                            # Message-ID search is only for servers without UIDPLUS.
                            raise ActionUncertainError()
                        try:
                            # The native MOVE already succeeded; a failed target SELECT or SEARCH
                            # leaves the new location unproven.
                            validity = _select(connection, target)
                            copied_uid = _search(connection, message)
                        except ActionUncertainError:
                            raise
                        except Exception as error:
                            raise ActionUncertainError() from error
                        if not source_gone and not can_move:
                            _select_checked(connection, source, message, uid, source_validity)
                    stored_uid = f"{validity}:{copied_uid}"
                if not source_gone and not can_move:
                    try:
                        _select_checked(connection, source, message, uid, source_validity)
                        _ok(connection.uid("STORE", uid, "+FLAGS", "(\\Deleted)"))
                        if plain_expunge:
                            if _deleted_uids(connection) != {uid}:
                                raise RuntimeError("IMAP deleted set changed")
                            _ok(connection.expunge())
                        else:
                            _ok(connection.uid("EXPUNGE", uid))
                    except (imaplib.IMAP4.abort, OSError, TimeoutError) as error:
                        # The reply was lost after the COPY: change nothing more at the provider.
                        raise ActionUncertainError(copy_uid=copied_uid, copy_validity=validity) from error
                    except Exception:
                        rollback = _rollback_partial_move(connection, source, target, message, uid, source_validity,
                                                          copied_uid, validity, capabilities)
                        raise MovePartialError(copied_uid, validity, rollback.restored, source_gone=rollback.source_gone) from None
                if folder == "INBOX":
                    if copied_uid is not None:
                        stored_uid = copied_uid
                    else:
                        try:
                            # The native MOVE already succeeded; a failed target SELECT or SEARCH
                            # leaves the new location unproven.
                            validity = _select(connection, target)
                            stored_uid = _search(connection, message)
                        except ActionUncertainError:
                            raise
                        except Exception as error:
                            raise ActionUncertainError() from error
                    updates["imap_uidvalidity"] = validity
                if copied_uid is not None:
                    updates["move_copy_uid"] = copied_uid
                    updates["move_copy_uidvalidity"] = validity
            return {"provider_uid": stored_uid, **updates}
