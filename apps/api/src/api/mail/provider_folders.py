"""Existing provider mailboxes. Keep display paths separate from wire identifiers."""

import asyncio
import base64
import re
from collections import deque
from typing import Literal
from urllib.parse import quote, unquote

import httpx
from db.models.mail_message import PROVIDER_FOLDER, folder_key_within_limit
from pydantic import BaseModel, Field

from api.mail import providers

GRAPH_FOLDERS = {"INBOX": "inbox", "ARCHIVE": "archive", "TRASH": "deleteditems", "SPAM": "junkemail"}
_GRAPH_NON_BROWSABLE = ("sentitems", "drafts")
# These well-known folders have ordinary PROVIDER: keys for reading and moving mail.
_GRAPH_OTHER_SYSTEM_FOLDERS = (
    "clutter", "conflicts", "conversationhistory", "localfailures", "msgfolderroot",
    "outbox", "recoverableitemsdeletions", "scheduled", "searchfolders", "serverfailures", "syncissues",
)

_IMAP_SPECIAL_USE = {
    r"\all", r"\archive", r"\drafts", r"\flagged", r"\important", r"\junk", r"\sent", r"\trash",
    # Older servers may use XLIST attributes.
    r"\inbox", r"\allmail", r"\spam", r"\starred",
}
_IMAP_SENT_NAMES = {
    "sent", "sent items", "sent mail", "sent messages", "gesendet", "gesendete elemente",
    "gesendete nachrichten", "gesendete e-mails", "gesendete mails", "gesendete objekte",
    "envoyés", "enviados", "posta inviata",
}
_IMAP_DRAFTS_NAMES = {
    "draft", "drafts", "entwurf", "entwürfe", "entwuerfe", "brouillons", "borradores", "bozze",
}
_IMAP_TRASH_NAMES = {
    "trash", "deleted", "deleted items", "deleted messages", "papierkorb", "gelöscht", "gelöschte elemente",
    "gelöschte nachrichten", "gelöschte e-mails", "gelöschte objekte",
    "corbeille", "papelera", "cestino",
}
_IMAP_SPAM_NAMES = {
    "junk", "junk mail", "junk email", "junk e-mail", "junk-e-mail", "junk-e-mails", "spam", "bulk", "bulk mail",
    "spamverdacht", "unerwünscht",
    "indésirables", "correo no deseado", "posta indesiderata",
}
_IMAP_EXCLUDED_TREES = {
    *_IMAP_DRAFTS_NAMES, *_IMAP_TRASH_NAMES, *_IMAP_SPAM_NAMES,
}
_IMAP_SYSTEM_NAMES = {
    *_IMAP_EXCLUDED_TREES,
    "posteingang", "archive", "archives", "archiv", "outbox", "postausgang",
    *_IMAP_SENT_NAMES,
    "all", "all mail", "all messages", "alle nachrichten", "alle e-mails", "alle mails",
    "flagged", "starred", "markiert", "mit stern markiert", "gekennzeichnet", "important", "wichtig",
    # Common French, Spanish and Italian mailbox names.
    "boîte de réception",
    "bandeja de entrada", "archivo",
    "posta in arrivo", "archivio",
}


class ProviderFolder(BaseModel):
    id: str
    name: str
    special: Literal["INBOX", "ARCHIVE", "TRASH", "SPAM"] | None = None

    # Browse metadata is absent from move inventories, which compare the folder in the confirmed card.
    parent_id: str | None = Field(default=None, exclude=True)
    leaf_name: str | None = Field(default=None, exclude=True)
    sent_or_drafts: bool = Field(default=False, exclude=True)

    @property
    def key(self) -> str:
        return self.special or PROVIDER_FOLDER + self.id


def resolve(folders: list[ProviderFolder], name: str) -> ProviderFolder | None:
    matches = [folder for folder in folders if folder.name == name]
    return matches[0] if len(matches) == 1 else None


def graph_folder_page_matches(url: str, parent: str | None, *, messages: bool = False) -> bool:
    """Match the original collection while keeping the continuation URL opaque on the wire."""
    collection = httpx.URL(providers.GRAPH_API).path + "/me/mailFolders"
    path = httpx.URL(url).raw_path.partition(b"?")[0].decode("ascii").removesuffix("/")
    if parent is None:
        return path == collection
    suffix = "/messages" if messages else "/childFolders"
    if not path.startswith(collection) or not path.endswith(suffix):
        return False
    key = path[len(collection):-len(suffix)]
    # Split the path before decoding so encoded separators stay inside the folder ID.
    if key.startswith("/") and "/" not in key[1:]:
        return unquote(key[1:], errors="strict") == parent
    if "/" in key:
        return False
    quoted = re.fullmatch(r"\('((?:[^']|'')+)'\)", unquote(key, errors="strict"))
    return quoted is not None and quoted[1].replace("''", "'") == parent


async def graph_system_folders(
    client: httpx.AsyncClient, aliases: list[str], *, hierarchy: bool = False,
) -> tuple[dict[str, tuple[str | None, str | None]], int | None]:
    """Resolve well-known IDs independently of localized display names."""
    root_count = None

    async def special_folder(alias: str) -> tuple[str | None, str | None]:
        nonlocal root_count
        select = "id,parentFolderId" if hierarchy else "id"
        if alias == "msgfolderroot":
            select += ",childFolderCount"
        response = await client.get(f"/me/mailFolders/{alias}", params={"$select": select})
        if response.status_code == 404 and alias not in ("inbox", "msgfolderroot"):
            return None, None
        response.raise_for_status()
        data = response.json()
        uid = data.get("id")
        if not isinstance(uid, str) or not uid:
            raise ValueError("Invalid Graph system folder")
        parent = data.get("parentFolderId")
        if hierarchy and alias != "msgfolderroot" and (not isinstance(parent, str) or not parent):
            raise ValueError("Invalid Graph system folder parent")
        if alias == "msgfolderroot":
            root_count = data.get("childFolderCount")
            if type(root_count) is not int or root_count < 0:
                raise ValueError("Invalid Graph root folder count")
        return uid, parent

    systems = dict(zip(aliases, await asyncio.gather(*(special_folder(alias) for alias in aliases)), strict=True))
    return systems, root_count


async def graph_folders(
    headers: dict[str, str], *, all_keys: bool = False, mutable_only: bool = False,
    siblings_of: str | None = None, delete_target: tuple[str, str] | None = None,
    protected_folders: list[ProviderFolder] | None = None, browsing: bool = False,
) -> list[ProviderFolder]:
    """Traverse child folders and pages. Well-known names can be localized or renamed.

    Only destinations a rule can use are returned: a folder whose own key is above the shared
    byte limit (MAX_FOLDER_KEY_BYTES) cannot be indexed, so it is not offered — but the child
    folders of such a folder are still traversed and listed when their own keys fit. A display
    path of any length stays listed; the name a rule stores is shortened to the shared name
    bound on save, so no folder is hidden because of its name. ``all_keys`` lifts the key
    limit for callers that need the complete live inventory. This includes the duplicate
    check when creating a destination and the browser's ``list_provider_folders`` browse
    mode, which uses live roles and names when merging with indexed folder keys.

    ``siblings_of`` selects that folder and its siblings and returns their display names.

    ``mutable_only`` answers the folders that may be renamed or deleted: no well-known folder
    and no folder that contains one, because deleting a folder removes the folders below it.
    A well-known folder can be hidden, so this walk asks for hidden folders too. They only
    protect the folders above them: a hidden folder, or a folder below one, is never answered.
    For a ``delete_target`` (id, name), return the eligible target and all its descendants,
    including hidden folders and keys that only older index rows can have.
    """
    from api.mail.sync_graph import _safe_delta_url

    if delete_target is not None:
        mutable_only = all_keys = True
    async with httpx.AsyncClient(timeout=30, base_url=providers.GRAPH_API, headers=headers,
                                 limits=httpx.Limits(max_connections=4)) as client:
        # A system folder can have user-created children, so identify roles by ID.
        aliases = list(GRAPH_FOLDERS.values())
        if browsing or mutable_only:
            aliases.extend(_GRAPH_NON_BROWSABLE)
        if mutable_only:
            aliases.extend(_GRAPH_OTHER_SYSTEM_FOLDERS)
        systems, root_count = await graph_system_folders(client, aliases, hierarchy=mutable_only)
        by_alias = {alias: uid for alias, (uid, _) in systems.items()}
        special = {by_alias[alias]: key for key, alias in GRAPH_FOLDERS.items()}
        non_browsable = {by_alias.get(alias) for alias in _GRAPH_NON_BROWSABLE}
        pending = deque([("/me/mailFolders", "", None, False, root_count)])
        folders = {}
        parents: dict[str, str | None] = {}
        hidden = set()
        pages = set()
        seen_ids = set()
        while pending:
            url, prefix, parent, below_hidden, expected_count = pending.popleft()
            count = 0
            params = {"$top": "100", "$select": "id,displayName,childFolderCount"}
            if mutable_only or siblings_of is not None:
                # Hidden folders can reserve sibling names or protect their ancestors from writes.
                params |= {"includeHiddenFolders": "true", "$select": params["$select"] + ",isHidden"}
            while url:
                if url in pages or len(pages) >= 500:
                    raise ValueError("Invalid Graph folder traversal")
                pages.add(url)
                response = await client.get(url, params=params)
                response.raise_for_status()
                page = response.json()
                items = page["value"]
                if (browsing or mutable_only) and (response.status_code != 200 or not isinstance(items, list)):
                    raise ValueError("Incomplete Graph folder page")
                for item in items:
                    uid = item["id"]
                    if not uid or uid in seen_ids or uid in (".", "..") or not item["displayName"]:
                        raise ValueError("Invalid Graph folder")
                    seen_ids.add(uid)
                    path = prefix + item["displayName"]
                    parents[uid] = parent
                    # What lies below a hidden folder is reached through it alone and counts as hidden.
                    is_hidden = below_hidden or bool(item.get("isHidden"))
                    if is_hidden:
                        hidden.add(uid)
                    folder = ProviderFolder(
                        id=uid, name=path if siblings_of is None else item["displayName"],
                        special=special.get(uid), sent_or_drafts=uid in non_browsable,
                        parent_id=parent if browsing else None,
                        leaf_name=item["displayName"] if browsing else None,
                    )
                    if all_keys or folder_key_within_limit(folder.key):
                        # The index cannot store a key above the shared byte limit; moves refuse
                        # such a key and discovery hides the folder — but its children may still
                        # fit. The display path has no limit here: a rule shortens a longer name
                        # when it stores it.
                        folders[uid] = folder
                    children = item.get("childFolderCount")
                    if mutable_only and (type(children) is not int or children < 0):
                        raise ValueError("Invalid Graph child folder count")
                    if children:
                        pending.append((f"/me/mailFolders/{quote(uid, safe='')}/childFolders", path + "/", uid,
                                        is_hidden, children if mutable_only else None))
                    count += 1
                url = page.get("@odata.nextLink")
                if mutable_only and "@odata.nextLink" in page and (
                    not isinstance(url, str) or not url or not graph_folder_page_matches(url, parent)
                ):
                    raise ValueError("Invalid Graph folder continuation")
                if url and not _safe_delta_url(url):
                    raise ValueError("Invalid Graph folder page")
                params = None
            # The listing explicitly includes hidden folders. Extra rows are safe to
            # inspect; fewer rows than advertised leave the traversal incomplete.
            if expected_count is not None and count < expected_count:
                raise ValueError("Incomplete Graph child folder listing")
        if mutable_only:
            # Deleting a folder removes the folders below it, so an ancestor of a system folder is
            # as protected as the system folder itself.
            root, root_parent = systems["msgfolderroot"]
            outside_parents: dict[str, str | None] = {}
            for alias, (uid, parent) in systems.items():
                if uid is None or alias == "msgfolderroot":
                    continue
                if uid in parents:
                    if (parents[uid] or root) != parent:
                        raise ValueError("Inconsistent Graph system folder parent")
                    continue
                # An unlisted system folder may live outside the message root. Follow its
                # ancestry to the parent of the message root or a confirmed end of the chain.
                seen = {uid}
                while parent is not None:
                    if parent == root or parent in parents or parent in seen or parent in (".", ".."):
                        raise ValueError("Inconsistent Graph system folder parent")
                    if parent == root_parent:
                        break
                    seen.add(parent)
                    if parent not in outside_parents:
                        if len(outside_parents) >= 500:
                            raise ValueError("Invalid Graph system folder ancestry")
                        response = await client.get(
                            f"/me/mailFolders/{quote(parent, safe='')}", params={"$select": "id,parentFolderId"},
                        )
                        response.raise_for_status()
                        data = response.json()
                        if response.status_code != 200 or not isinstance(data, dict) or data.get("id") != parent:
                            raise ValueError("Invalid Graph system folder ancestor")
                        ancestor = data["parentFolderId"]
                        if ancestor is not None and (not isinstance(ancestor, str) or not ancestor):
                            raise ValueError("Invalid Graph system folder ancestry")
                        outside_parents[parent] = ancestor
                    parent = outside_parents[parent]
            protected = {uid for uid in by_alias.values() if uid}
            for uid in list(protected):
                parent = parents.get(uid)
                while parent is not None and parent not in protected:
                    protected.add(parent)
                    parent = parents.get(parent)
            if protected_folders is not None:
                protected_folders.extend(folder for uid, folder in folders.items() if uid in protected and uid not in hidden)
            if delete_target is not None:
                target_id, name = delete_target
                target = folders.get(target_id)
                if target is not None and target.name == name and target_id in protected and target_id not in hidden:
                    raise FolderProtectedError()
                if (target is None or target.name != name or target_id in hidden
                        or not folder_key_within_limit(target.key)):
                    return []
                subtree = {target_id: target}
                # The traversal records each parent before its children, regardless of display names.
                for uid, parent in parents.items():
                    if parent in subtree:
                        subtree[uid] = folders[uid]
                return list(subtree.values())
            # Hidden folders were walked only to find those ancestors. They are never offered:
            # the default listing does not show them either.
            return [folder for uid, folder in folders.items() if uid not in protected and uid not in hidden]
        if siblings_of is not None:
            if siblings_of not in parents:
                return []
            parent = parents[siblings_of]
            return [folder for folder in folders.values() if parents[folder.id] == parent]
        return list(folders.values())


def imap_hierarchy_delimiter(listing: list) -> str | None:
    """The hierarchy delimiter from a LIST answer, e.g. ``"/"`` or ``"."``; NIL means none."""
    for line in listing:
        if isinstance(line, tuple):
            line = line[0]
        if not isinstance(line, bytes):
            continue
        match = re.match(rb'\(([^)]*)\)\s+("(?:[^"\\]|\\.)*"|NIL)\s+', line)
        if not match:
            continue
        raw = match[2]
        if raw == b"NIL":
            return None
        if raw.startswith(b'"') and raw.endswith(b'"'):
            raw = re.sub(rb'\\(.)', rb'\1', raw[1:-1])
        try:
            return raw.decode("ascii")
        except UnicodeDecodeError:
            continue
    return None


# A LIST attribute must be one flag atom: a backslash followed by atom characters
# (RFC 3501 atom-specials, controls and non-ASCII excluded). Two flags merged into a single
# token, as in ``\Trash\HasNoChildren``, fail this and mark the entry as malformed.
_FLAG_ATOM = re.compile(rb"\\[^\x00-\x20(){}%\"*\\\]\x7f-\xff]+")


def imap_listing_entries(listing: list) -> list[tuple[list[str], str | None, str | None, bool]]:
    """Parse every LIST answer line without dropping entries: ``(flags, delimiter, name, well_formed)``.

    Unlike :func:`imap_mailboxes` this also keeps non-selectable mailboxes, NIL delimiters
    and lines that do not parse as a LIST answer; ``delimiter`` is ``None`` for NIL and
    ``name`` is ``None`` when the name is empty or not ASCII. A caller that must not miss a
    special-use designation (a destructive command) needs the complete picture: a dropped
    ``\\Trash`` entry would hide which mailbox the server actually marks as trash.

    ``well_formed`` is false when the line does not parse as a LIST answer at all or its
    attribute list carries a token that is not a single flag atom — for example
    ``(\\Trash\\HasNoChildren)``, where two flags are merged into one invalid atom and the
    ``\\Trash`` designation would be missed. A destructive caller refuses such a listing
    instead of falling back to another mailbox. Blank fragments that imaplib appends after
    a literal, and ``None`` when no untagged answer arrived, are not entries and are skipped.
    """
    entries = []
    for line in listing:
        literal = None
        if isinstance(line, tuple):
            line, literal = line
        if not isinstance(line, bytes) or not line:
            # None (no untagged answer) or the blank trailer imaplib appends after a
            # literal: not a LIST entry.
            continue
        head = re.match(rb'\(([^)]*)\)\s+("(?:[^"\\]|\\.)*"|NIL)\s+(.+)', line)
        flags_match = re.match(rb"\(([^)]*)\)", line)
        raw_flags = flags_match[1] if flags_match else None
        flags = raw_flags.decode("ascii", "replace").lower().split() if raw_flags is not None else []
        well_formed = raw_flags is not None and (not raw_flags or all(
            _FLAG_ATOM.fullmatch(token) for token in raw_flags.split(b" ")))
        if not head:
            entries.append((flags, None, None, False))
            continue
        raw_delimiter = head[2]
        if raw_delimiter == b"NIL":
            delimiter = None
        elif raw_delimiter.startswith(b'"') and raw_delimiter.endswith(b'"'):
            delimiter = re.sub(rb"\\(.)", rb"\1", raw_delimiter[1:-1]).decode("ascii", "replace")
        else:
            delimiter = None
        raw = literal if literal is not None else head[3]
        if literal is None and raw.startswith(b'"') and raw.endswith(b'"'):
            raw = re.sub(rb"\\(.)", rb"\1", raw[1:-1])
        try:
            name = raw.decode("ascii") if raw and not any(c < 32 or c >= 127 for c in raw) else None
        except UnicodeDecodeError:
            name = None
        entries.append((flags, delimiter, name, well_formed))
    return entries


_LIST_QUOTED = rb'"(?:[\x20-\x21\x23-\x5b\x5d-\x7e]|\\["\\])*"'
_LIST_NAME = re.compile(_LIST_QUOTED + rb'|[^\x00-\x20(){%"*\\\x7f-\xff]+')
_LIST_EXTENSION_TOKEN = re.compile(_LIST_QUOTED + rb'|[()]| +|[^\x00-\x20(){"\x7f-\xff]+')


def _list_extension(raw: bytes) -> bool:
    """Validate extension framing without interpreting the extension's values."""
    if not raw.startswith(b" ("):
        return False
    depth = 0
    offset = 1
    while token := _LIST_EXTENSION_TOKEN.match(raw, offset):
        offset = token.end()
        if token[0] == b"(":
            depth += 1
        elif token[0] == b")":
            depth -= 1
            if depth == 0:
                return offset == len(raw)
    return False


class FolderProtectedError(LookupError):
    """The provider folder or a descendant is a system mailbox."""


def imap_mailboxes(
    listing: list, *, mutable_only: bool = False, strict: bool = False, protected_ids: set[str] | None = None,
    inventory: list[tuple[str, str, list[str]]] | None = None,
) -> list[tuple[list[str], str]]:
    """Read selectable LIST entries, including quoted names and IMAP literals.

    ``mutable_only`` answers the mailboxes that may be renamed or deleted, each once: no system
    mailbox and no mailbox that contains one, because RENAME and DELETE also change the
    mailboxes below. A role on any row of a mailbox counts, and what lies above a system
    mailbox follows the hierarchy delimiter of its own row. When supplied, ``protected_ids``
    receives the selectable mailboxes excluded by this check.
    ``strict`` raises for an ambiguous answer when a caller needs to prove a mailbox is absent.
    """
    try:
        return _parse_imap_mailboxes(
            listing, mutable_only=mutable_only, strict=strict or mutable_only, protected_ids=protected_ids, inventory=inventory,
        )
    except ValueError:
        if strict or not mutable_only or protected_ids is not None:
            raise
        return []


def _parse_imap_mailboxes(
    listing: list, *, mutable_only: bool, strict: bool, protected_ids: set[str] | None,
    inventory: list[tuple[str, str, list[str]]] | None = None,
) -> list[tuple[list[str], str]]:
    parsed = []
    role_rows = []
    literal_trailer = False
    for line in listing:
        if strict:
            if literal_trailer and isinstance(line, bytes) and (not line or line.startswith(b" ")):
                if line and not _list_extension(line):
                    raise ValueError("Invalid IMAP LIST extension")
                literal_trailer = False
                continue
            literal_trailer = isinstance(line, tuple)
        literal = None
        if isinstance(line, tuple):
            if strict and (len(line) != 2 or not isinstance(line[1], bytes)):
                raise ValueError("Invalid IMAP LIST literal")
            line, literal = line
        if not isinstance(line, bytes):
            if strict and listing != [None]:
                raise ValueError("Invalid IMAP LIST row")
            continue
        spacing = rb" " if strict else rb"\s+"
        match = re.fullmatch(rb'\(([^)]*)\)' + spacing + rb'(?:"((?:[^"\\]|\\.)*)"|(?i:NIL))' + spacing + rb'(.+)', line)
        if not match:
            if strict:
                raise ValueError("Invalid IMAP LIST row")
            continue
        raw = literal if literal is not None else match[3]
        if strict:
            if match[1] and not all(_FLAG_ATOM.fullmatch(token) for token in match[1].split(b" ")):
                raise ValueError("Invalid IMAP LIST flags")
            if match[2] is not None and (
                not re.fullmatch(_LIST_QUOTED, b'"' + match[2] + b'"')
                or len(re.sub(rb'\\(.)', rb'\1', match[2])) != 1
            ):
                raise ValueError("Invalid IMAP LIST delimiter")
            if literal is not None:
                marker = re.fullmatch(rb"\{([0-9]+)\}", match[3])
                if not marker or (marker[1].lstrip(b"0") or b"0") != str(len(literal)).encode():
                    raise ValueError("Invalid IMAP LIST literal")
            else:
                name_token = _LIST_NAME.match(match[3])
                if not name_token:
                    raise ValueError("Invalid IMAP LIST name")
                extension = match[3][name_token.end():]
                if extension and not _list_extension(extension):
                    raise ValueError("Invalid IMAP LIST extension")
                raw = name_token[0]
        flags = match[1].decode("ascii").lower().split()
        if not strict and literal is None and (extended := re.fullmatch(rb'("(?:[^"\\]|\\.)*"|[^\s"]+)\s+\(.*\)', raw)):
            # Parenthesized extension data (RFC 5258) may follow the name and is not part of it.
            raw = extended[1]
        if literal is None and raw.startswith(b'"') and raw.endswith(b'"'):
            raw = re.sub(rb'\\(.)', rb'\1', raw[1:-1])
        if not raw or any(c < 32 or c >= 127 for c in raw):
            if strict:
                raise ValueError("Invalid IMAP LIST name")
            continue
        wire = raw.decode("ascii")
        if mutable_only or inventory is not None:
            delimiter = re.sub(rb'\\(.)', rb'\1', match[2] or b"").decode("ascii")
            role_rows.append((wire, delimiter, bool(_IMAP_SPECIAL_USE.intersection(flags))))
            if inventory is not None:
                inventory.append((wire, delimiter, flags))
        if not {"\\noselect", "\\nonexistent"}.intersection(flags):
            parsed.append((flags, wire))
    if mutable_only:
        use_fallback = not any(has_role for _, _, has_role in role_rows)
        protected = set()
        for wire, delimiter, has_role in role_rows:
            parts = wire.split(delimiter) if delimiter else [wire]
            is_system = has_role or wire.upper() == "INBOX"
            if use_fallback and not is_system:
                # Match names only at the root or directly under a known namespace.
                if len(parts) == 1 or (len(parts) == 2 and parts[0].casefold() in {"inbox", "[gmail]", "[google mail]"}):
                    is_system = imap_display_name(parts[-1]).casefold() in _IMAP_SYSTEM_NAMES
            if is_system:
                protected.update(delimiter.join(parts[:end]) for end in range(1, len(parts) + 1))
        if protected_ids is not None:
            protected_ids.update(wire for _, wire in parsed if wire in protected)
        # Duplicate rows can supply a role even when the other row does not carry it.
        return list({wire: (flags, wire) for flags, wire in parsed if wire not in protected}.values())
    return parsed


def imap_import_mailbox(listing: list, role: str) -> str | None:
    """Prefer a unique selectable special-use mailbox over a conventional root name."""
    inventory = []
    selectable = _parse_imap_mailboxes(listing, mutable_only=False, strict=True, protected_ids=None, inventory=inventory)
    roles = {r"\junk", r"\spam"} if role == "SPAM" else {r"\trash"}
    names = _IMAP_SPAM_NAMES if role == "SPAM" else _IMAP_TRASH_NAMES
    marked, fallback, excluded = set(), set(), set()
    for wire, delimiter, flags in inventory:
        if roles.intersection(flags):
            marked.add(wire)
        if (_IMAP_SPECIAL_USE - roles).intersection(flags) or wire.upper() == "INBOX":
            excluded.add(wire)
        parts = wire.split(delimiter) if delimiter else [wire]
        if len(parts) == 1 or (len(parts) == 2 and parts[0].casefold() in {"inbox", "[gmail]", "[google mail]"}):
            try:
                if imap_display_name(parts[-1]).casefold() in names:
                    fallback.add(wire)
            except ValueError:
                continue
    candidates = ((marked or fallback) & {wire for _, wire in selectable}) - excluded
    return next(iter(candidates)) if len(candidates) == 1 else None


def imap_history_folders(listing: list) -> tuple[set[str], list[str]]:
    """All listed names and the selectable, ordinary mailboxes among them.

    A non-selectable or newly special mailbox is no proof of deletion. INBOX must
    be present before the absence of another name can be trusted.
    """
    inventory = []
    selectable = _parse_imap_mailboxes(listing, mutable_only=False, strict=True, protected_ids=None, inventory=inventory)
    if not any(wire.upper() == "INBOX" for _, wire in selectable):
        raise ValueError("Incomplete IMAP inventory")
    excluded, subtrees = set(), set()
    for wire, delimiter, flags in inventory:
        parts = wire.split(delimiter) if delimiter else [wire]
        root = len(parts) == 1 or (len(parts) == 2 and parts[0].casefold() in {"inbox", "[gmail]", "[google mail]"})
        try:
            name = imap_display_name(parts[-1]).casefold() if root else ""
        except ValueError:
            # An undecodable name cannot identify a fallback role or a display path.
            excluded.add(wire)
            continue
        if wire.upper() == "INBOX" or _IMAP_SPECIAL_USE.intersection(flags) or name in _IMAP_SYSTEM_NAMES:
            excluded.add(wire)
            if delimiter and ({r"\trash", r"\junk", r"\spam", r"\drafts"}.intersection(flags)
                              or name in _IMAP_EXCLUDED_TREES):
                subtrees.add(wire + delimiter)
    names = {wire for wire, _, _ in inventory}
    prefixes = tuple(subtrees)
    keys = [PROVIDER_FOLDER + wire for _, wire in selectable
            if wire not in excluded and not wire.startswith(prefixes) and folder_key_within_limit(PROVIDER_FOLDER + wire)]
    return names, list(dict.fromkeys(keys))


def imap_display_name(wire: str) -> str:
    """IMAP4rev1 modified UTF-7 uses &- for & and unpadded UTF-16BE base64."""
    def decode(match: re.Match[str]) -> str:
        encoded = match[1]
        if not encoded:
            return "&"
        return base64.b64decode(encoded + "=" * (-len(encoded) % 4), altchars=b"+,", validate=True).decode("utf-16-be")

    return re.sub(r"&([A-Za-z0-9+,]*)-", decode, wire)


def imap_sent_or_drafts_role(wire: str) -> str | None:
    """Recognize conventional names for browsing when no role is available."""
    try:
        name = imap_display_name(wire).casefold()
    except ValueError:
        return None
    # Stored keys carry no hierarchy delimiter. Recognize common system namespace paths
    # and keep matching exact so a custom subtree can contain a folder called Sent.
    name = re.sub(r"^(?:inbox|\[gmail\]|\[google mail\])[./]", "", name, count=1)
    if name in _IMAP_SENT_NAMES:
        return r"\sent"
    if name in _IMAP_DRAFTS_NAMES:
        return r"\drafts"
    return None


def imap_wire_name(display: str) -> str:
    """Encode a display name as IMAP4rev1 modified UTF-7, the inverse of :func:`imap_display_name`."""
    parts: list[str] = []
    buffer = ""

    def flush() -> None:
        nonlocal buffer
        if buffer:
            parts.append("&" + base64.b64encode(buffer.encode("utf-16-be"), altchars=b"+,").decode("ascii").rstrip("=") + "-")
            buffer = ""

    for character in display:
        code = ord(character)
        if character == "&":
            flush()
            parts.append("&-")
        elif 32 <= code < 127:
            flush()
            parts.append(character)
        else:
            buffer += character
    flush()
    return "".join(parts)
