"""Existing provider mailboxes. Keep display paths separate from wire identifiers."""

import asyncio
import base64
import re
from collections import deque
from typing import Literal
from urllib.parse import quote

import httpx
from db.models.mail_message import PROVIDER_FOLDER, folder_key_within_limit
from pydantic import BaseModel

from api.mail import providers

GRAPH_FOLDERS = {"INBOX": "inbox", "ARCHIVE": "archive", "TRASH": "deleteditems", "SPAM": "junkemail"}
# These well-known folders have ordinary PROVIDER: keys for reading and moving mail.
_GRAPH_OTHER_SYSTEM_FOLDERS = (
    "clutter", "conflicts", "conversationhistory", "drafts", "localfailures", "msgfolderroot",
    "outbox", "recoverableitemsdeletions", "scheduled", "searchfolders", "sentitems", "serverfailures", "syncissues",
)

_IMAP_SPECIAL_USE = {
    r"\all", r"\archive", r"\drafts", r"\flagged", r"\important", r"\junk", r"\sent", r"\trash",
    # Older servers may use XLIST attributes.
    r"\inbox", r"\allmail", r"\spam", r"\starred",
}
_IMAP_SYSTEM_NAMES = {
    "inbox", "posteingang", "archive", "archiv", "outbox", "postausgang",
    "sent", "sent items", "sent mail", "sent messages", "gesendet", "gesendete elemente",
    "gesendete nachrichten", "gesendete e-mails", "gesendete mails", "gesendete objekte",
    "draft", "drafts", "entwurf", "entwürfe", "entwuerfe",
    "trash", "deleted items", "deleted messages", "papierkorb", "gelöscht", "gelöschte elemente",
    "gelöschte nachrichten", "gelöschte e-mails", "gelöschte objekte",
    "junk", "junk mail", "junk email", "junk e-mail", "junk-e-mail", "junk-e-mails", "spam", "bulk", "bulk mail",
    "all", "all mail", "all messages", "alle nachrichten", "alle e-mails", "alle mails",
    "flagged", "starred", "markiert", "mit stern markiert", "gekennzeichnet", "important", "wichtig",
}


class ProviderFolder(BaseModel):
    id: str
    name: str
    special: Literal["INBOX", "ARCHIVE", "TRASH", "SPAM"] | None = None

    @property
    def key(self) -> str:
        return self.special or PROVIDER_FOLDER + self.id


def resolve(folders: list[ProviderFolder], name: str) -> ProviderFolder | None:
    matches = [folder for folder in folders if folder.name == name]
    return matches[0] if len(matches) == 1 else None


async def graph_folders(headers: dict[str, str], *, all_keys: bool = False, mutable_only: bool = False) -> list[ProviderFolder]:
    """Traverse child folders and pages. Well-known names can be localized or renamed.

    Only destinations a rule can use are returned: a folder whose own key is above the shared
    byte limit (MAX_FOLDER_KEY_BYTES) cannot be indexed, so it is not offered — but the child
    folders of such a folder are still traversed and listed when their own keys fit. A display
    path of any length stays listed; the name a rule stores is shortened to the shared name
    bound on save, so no folder is hidden because of its name. ``all_keys`` lifts the key
    limit for callers that need the complete live inventory (e.g. the duplicate check when
    creating a destination), not for the choices offered for moving or viewing.

    ``mutable_only`` answers the folders that may be renamed or deleted: no well-known folder
    and no folder that contains one, because deleting a folder removes the folders below it.
    A well-known folder can be hidden, so this walk asks for hidden folders too. They only
    protect the folders above them: a hidden folder, or a folder below one, is never answered.
    """
    from api.mail.sync_graph import _safe_delta_url

    async with httpx.AsyncClient(timeout=30, base_url=providers.GRAPH_API, headers=headers,
                                 limits=httpx.Limits(max_connections=4)) as client:
        async def special_id(alias: str) -> str | None:
            response = await client.get(f"/me/mailFolders/{alias}", params={"$select": "id"})
            if response.status_code == 404 and alias != "inbox":
                return None
            response.raise_for_status()
            uid = response.json().get("id")
            if not isinstance(uid, str) or not uid:
                raise ValueError("Invalid Graph system folder")
            return uid

        # Only rename/delete need the extra lookups. A system folder can have user-created children.
        aliases = list(GRAPH_FOLDERS.values())
        if mutable_only:
            aliases.extend(_GRAPH_OTHER_SYSTEM_FOLDERS)
        ids = await asyncio.gather(*(special_id(alias) for alias in aliases))
        by_alias = dict(zip(aliases, ids, strict=True))
        special = {by_alias[alias]: key for key, alias in GRAPH_FOLDERS.items()}
        pending = deque([("/me/mailFolders", "", None, False)])
        folders = {}
        parents: dict[str, str | None] = {}
        hidden = set()
        pages = set()
        seen_ids = set()
        while pending:
            url, prefix, parent, below_hidden = pending.popleft()
            params = {"$top": "100", "$select": "id,displayName,childFolderCount"}
            if mutable_only:
                # Graph leaves hidden folders out by default, yet a well-known folder can be
                # hidden: without them the walk never reaches the folders above it. isHidden
                # tells the folders listed only for that from the ones a user sees.
                params |= {"includeHiddenFolders": "true", "$select": params["$select"] + ",isHidden"}
            while url:
                if url in pages or len(pages) >= 500:
                    raise ValueError("Invalid Graph folder traversal")
                pages.add(url)
                response = await client.get(url, params=params)
                response.raise_for_status()
                page = response.json()
                for item in page["value"]:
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
                    folder = ProviderFolder(id=uid, name=path, special=special.get(uid))
                    if all_keys or folder_key_within_limit(folder.key):
                        # The index cannot store a key above the shared byte limit; moves refuse
                        # such a key and discovery hides the folder — but its children may still
                        # fit. The display path has no limit here: a rule shortens a longer name
                        # when it stores it.
                        folders[uid] = folder
                    if item.get("childFolderCount"):
                        pending.append((f"/me/mailFolders/{quote(uid, safe='')}/childFolders", path + "/", uid, is_hidden))
                url = page.get("@odata.nextLink")
                if url and not _safe_delta_url(url):
                    raise ValueError("Invalid Graph folder page")
                params = None
        if mutable_only:
            # Deleting a folder removes the folders below it, so an ancestor of a system folder is
            # as protected as the system folder itself.
            protected = {uid for uid in ids if uid}
            for uid in list(protected):
                parent = parents.get(uid)
                while parent is not None and parent not in protected:
                    protected.add(parent)
                    parent = parents.get(parent)
            # Hidden folders were walked only to find those ancestors. They are never offered:
            # the default listing does not show them either.
            return [folder for uid, folder in folders.items() if uid not in protected and uid not in hidden]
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


def imap_mailboxes(listing: list, *, mutable_only: bool = False) -> list[tuple[list[str], str]]:
    """Read selectable LIST entries, including quoted names and IMAP literals.

    ``mutable_only`` answers the mailboxes that may be renamed or deleted, each once: no system
    mailbox and no mailbox that contains one, because RENAME and DELETE also change the
    mailboxes below. A role on any row of a mailbox counts, and what lies above a system
    mailbox follows the hierarchy delimiter of its own row.
    """
    parsed = []
    protected = set()
    for line in listing:
        literal = None
        if isinstance(line, tuple):
            line, literal = line
        if not isinstance(line, bytes):
            continue
        match = re.fullmatch(rb'\(([^)]*)\)\s+(?:"((?:[^"\\]|\\.)*)"|(?i:NIL))\s+(.+)', line)
        if not match:
            continue
        flags = match[1].decode("ascii").lower().split()
        raw = literal if literal is not None else match[3]
        if literal is None and (extended := re.fullmatch(rb'("(?:[^"\\]|\\.)*"|[^\s"]+)\s+\(.*\)', raw)):
            # Parenthesized extension data (RFC 5258) may follow the name and is not part of it.
            raw = extended[1]
        if literal is None and raw.startswith(b'"') and raw.endswith(b'"'):
            raw = re.sub(rb'\\(.)', rb'\1', raw[1:-1])
        if not raw or any(c < 32 or c >= 127 for c in raw):
            continue
        wire = raw.decode("ascii")
        if mutable_only:
            # Match decoded names only at the root or in common provider namespaces.
            # A user folder like Projects/Sent is still mutable unless LIST assigns it a role.
            name = re.sub(r"^(?:inbox|\[gmail\]|\[google mail\])[./]", "", imap_display_name(wire).casefold())
            if _IMAP_SPECIAL_USE.intersection(flags) or name in _IMAP_SYSTEM_NAMES:
                # The system mailbox and every mailbox above it. NIL is a flat namespace: nothing lies above.
                delimiter = re.sub(rb'\\(.)', rb'\1', match[2] or b"").decode("ascii", "replace")
                parts = wire.split(delimiter) if delimiter else [wire]
                protected.update(delimiter.join(parts[:end]) for end in range(1, len(parts) + 1))
        if not {"\\noselect", "\\nonexistent"}.intersection(flags):
            parsed.append((flags, wire))
    if mutable_only:
        # A server may list one mailbox in several rows. Every row was read above, so a role on
        # any of them counts, and the mailbox is answered once.
        return list({wire: (flags, wire) for flags, wire in parsed if wire not in protected}.values())
    return parsed


def imap_display_name(wire: str) -> str:
    """IMAP4rev1 modified UTF-7 uses &- for & and unpadded UTF-16BE base64."""
    def decode(match: re.Match[str]) -> str:
        encoded = match[1]
        if not encoded:
            return "&"
        return base64.b64decode(encoded + "=" * (-len(encoded) % 4), altchars=b"+,", validate=True).decode("utf-16-be")

    return re.sub(r"&([A-Za-z0-9+,]*)-", decode, wire)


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
