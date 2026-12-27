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
# How many parents of a well-known folder are read directly before its place counts as unknown.
_GRAPH_PARENT_CHAIN_LIMIT = 20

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

    ``mutable_only`` answers the folders that may be renamed or deleted: no well-known folder,
    no folder that contains one, and no hidden folder or folder below one. Hidden folders are
    walked for this, because a well-known folder can be hidden, but they are never answered.
    That needs the place of every well-known folder in the hierarchy. When the walk does not
    establish it, no folder is answered and nothing is guessed: a folder without a readable
    ``childFolderCount`` may have folders below it that were not walked, and a well-known
    folder the walk did not reach may lie below any folder, unless its parent chain, read
    directly, shows that it lies outside the walked tree. A well-known folder the walk did
    reach must lie where the answer for its well-known name says: when that answer states
    another parent than the walk, or none, the place is not established either.
    """
    from api.mail.sync_graph import _safe_delta_url

    async with httpx.AsyncClient(timeout=30, base_url=providers.GRAPH_API, headers=headers,
                                 limits=httpx.Limits(max_connections=4)) as client:
        # Every parent Graph states for a well-known folder, one per name that resolves to it;
        # read for rename and delete only.
        stated_parents: dict[str, list[object]] = {}

        def stated_parent(uid: str | None) -> str | None:
            """The one parent the well-known names state for a folder, or ``None`` without one.

            Several names can resolve to the same folder. Their answers must then state the same
            parent: answers that differ, or state none, establish nothing.
            """
            stated = stated_parents.get(uid) or [None]
            parent = stated[0]
            if not isinstance(parent, str) or not parent or any(other != parent for other in stated[1:]):
                return None
            return parent

        async def special_id(alias: str) -> str | None:
            response = await client.get(f"/me/mailFolders/{alias}",
                                        params={"$select": "id,parentFolderId" if mutable_only else "id"})
            if response.status_code == 404 and alias != "inbox":
                return None
            response.raise_for_status()
            folder = response.json()
            uid = folder.get("id")
            if not isinstance(uid, str) or not uid:
                raise ValueError("Invalid Graph system folder")
            stated_parents.setdefault(uid, []).append(folder.get("parentFolderId"))
            return uid

        async def lies_outside_the_walk(uid: str) -> bool:
            """Whether a well-known folder the walk did not reach lies outside the walked tree.

            The walk lists what lies below ``msgfolderroot``. Search folders and recoverable
            items lie next to it: their parent chain ends at the parent of ``msgfolderroot``
            without passing ``msgfolderroot`` or a walked folder. A chain that reaches one of
            those belongs to a folder the walk should have listed, and a chain that cannot be
            read to its end establishes nothing.
            """
            root = by_alias["msgfolderroot"]
            above_root = stated_parent(root)
            if above_root is None:
                return False
            parent: object = stated_parent(uid)
            for _ in range(_GRAPH_PARENT_CHAIN_LIMIT):
                if not isinstance(parent, str) or not parent or parent == root or parent in parents:
                    return False
                if parent == above_root:
                    return True
                response = await client.get(f"/me/mailFolders/{quote(parent, safe='')}", params={"$select": "parentFolderId"})
                if response.status_code == 404:
                    return False
                response.raise_for_status()
                parent = response.json().get("parentFolderId")
            return False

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
                # hidden: without it the walk never reaches the system folder's ancestors.
                # isHidden tells the folders listed only for that from the ones a user sees.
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
                    count = item.get("childFolderCount")
                    if mutable_only and (type(count) is not int or count < 0):
                        # A missing or unreadable count is not zero: folders may lie below this
                        # one, and one of them may be a hidden well-known folder.
                        return []
                    path = prefix + item["displayName"]
                    parents[uid] = parent
                    # Only an explicit false establishes a folder the default listing shows. What
                    # lies below a hidden folder is reached through it alone and counts as hidden.
                    is_hidden = mutable_only and (below_hidden or item.get("isHidden") is not False)
                    if is_hidden:
                        hidden.add(uid)
                    folder = ProviderFolder(id=uid, name=path, special=special.get(uid))
                    if all_keys or folder_key_within_limit(folder.key):
                        # The index cannot store a key above the shared byte limit; moves refuse
                        # such a key and discovery hides the folder — but its children may still
                        # fit. The display path has no limit here: a rule shortens a longer name
                        # when it stores it.
                        folders[uid] = folder
                    if count:
                        pending.append((f"/me/mailFolders/{quote(uid, safe='')}/childFolders", path + "/", uid, is_hidden))
                url = page.get("@odata.nextLink")
                if url and not _safe_delta_url(url):
                    raise ValueError("Invalid Graph folder page")
                params = None
        if mutable_only:
            # Deleting a folder removes the folders below it, so an ancestor of a system folder is
            # as protected as the system folder itself.
            protected = {uid for uid in ids if uid}
            root = by_alias["msgfolderroot"]
            if root is None or root in parents:
                # The walk lists what lies below msgfolderroot. Without its id, or when the walk
                # lists it as one of the folders below itself, no place can be compared.
                return []
            for uid in protected:
                if uid in parents:
                    # The walk reached this system folder, and Graph states its parent with its
                    # well-known name too. Both must name the same folder, which is msgfolderroot
                    # above a top-level folder. When they differ, or no parent is stated, either
                    # one may be the folder that contains the system folder.
                    above = parents[uid] if parents[uid] is not None else root
                    if stated_parent(uid) != above:
                        return []
                # A system folder the walk did not reach has no known parent, which must not
                # read as "has none".
                elif not await lies_outside_the_walk(uid):
                    return []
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


# A LIST attribute must be one flag atom: an optional backslash followed by atom characters
# (RFC 3501 atom-specials, controls and non-ASCII excluded). Two flags merged into a single
# token, as in ``\Trash\HasNoChildren``, fail this and mark the entry as malformed.
_FLAG_ATOM = re.compile(rb"\\?[^\x00-\x20(){}%\"*\\\]\x7f-\xff]+")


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
        well_formed = raw_flags is not None and all(
            _FLAG_ATOM.fullmatch(token) for token in raw_flags.split())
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


def imap_mailboxes(listing: list) -> list[tuple[list[str], str]]:
    """Read selectable LIST entries, including quoted names and IMAP literals.

    Which mailbox may be renamed or deleted is not decided here: see :func:`imap_mutable_mailboxes`.
    The duplicate check and the checks after a rename or delete read with this function, so NIL
    is read in any case here too.
    """
    parsed = []
    for line in listing:
        literal = None
        if isinstance(line, tuple):
            line, literal = line
        if not isinstance(line, bytes):
            continue
        match = re.fullmatch(rb'\(([^)]*)\)\s+(?:"(?:[^"\\]|\\.)*"|(?i:NIL))\s+(.+)', line)
        if not match:
            continue
        flags = match[1].decode("ascii").lower().split()
        raw = literal if literal is not None else match[2]
        if literal is None and raw.startswith(b'"') and raw.endswith(b'"'):
            raw = re.sub(rb'\\(.)', rb'\1', raw[1:-1])
        if not raw or any(c < 32 or c >= 127 for c in raw) or {"\\noselect", "\\nonexistent"}.intersection(flags):
            continue
        wire = raw.decode("ascii")
        parsed.append((flags, wire))
    return parsed


# Renaming or deleting a mailbox also changes every mailbox below it. That decision therefore
# reads a LIST answer with its own, stricter grammar. The readers above serve reading, moving,
# duplicate checks and the trash lookup; they do not use it.
#
# One LIST answer (RFC 3501 mailbox-list): the attributes, the hierarchy delimiter, the name and
# what may follow it.
_MUTABLE_LIST_ANSWER = re.compile(
    rb'\((?P<flags>[^)]*)\)\s+'
    # NIL in any case, or one QUOTED-CHAR: a single ASCII character, where only ``"`` and ``\``
    # are written with a backslash.
    rb'(?:(?i:NIL)|"(?P<delimiter>[^"\\\x00\r\n\x80-\xff]|\\["\\])")\s+'
    # A quoted string with those two escapes only, a literal marker, or an atom.
    rb'(?:"(?P<quoted>(?:[^"\\]|\\["\\])*)"|(?P<marker>\{(?P<size>\d+)\+?\})|(?P<atom>[^\s"]+))'
    # Parenthesized extension data (RFC 5258, e.g. ``("CHILDINFO" ("SUBSCRIBED"))``). It is not
    # interpreted.
    rb'(?:\s+\(.*\))?\s*'
)


def _mutable_list_entry(line: object, literal: object, rest: object) -> tuple[list[str], str | None, str] | None:
    """Read one LIST answer for a rename or delete: ``(flags, delimiter, name)``, or ``None``.

    imaplib hands over an answer without a literal as one ``line``. It splits an answer at a
    literal: ``line`` then ends in the literal's marker, and the ``rest`` of the answer is the
    next item of the listing. The literal is the name only when that marker stands in the name
    position; extension data may follow it as it may follow a quoted name or an atom.

    ``None`` means the answer does not establish which mailbox it names or where that mailbox
    lies in the hierarchy:

    - the attribute list carries a token that is not a single flag atom, as in
      ``(\\Sent\\HasNoChildren)``, which would hide the role;
    - the delimiter is neither NIL nor exactly one ASCII character, as in ``""`` or ``"//"``,
      so it does not say which mailbox lies below which;
    - a quoted name carries a backslash before anything other than ``"`` or ``\\``, as in
      ``"Mail\\Sent"`` on a server whose delimiter is the backslash: dropping it would record
      the mailbox as ``MailSent``, outside its parent;
    - the name is empty or not printable ASCII;
    - a literal stands anywhere but in the name position, which is inside extension data: the
      line does not end at a marker in the name position, or a second literal follows. The
      same holds for a literal that does not have the announced length;
    - anything other than parenthesized extension data follows the name.

    ``delimiter`` is ``None`` for NIL: that mailbox lies in a flat namespace and has no parent.
    """
    if not isinstance(line, bytes) or not isinstance(rest, bytes):
        return None
    match = _MUTABLE_LIST_ANSWER.fullmatch(line + rest)
    if not match or not all(_FLAG_ATOM.fullmatch(token) for token in match["flags"].split()):
        return None
    if match["marker"] is not None:
        if not isinstance(literal, bytes) or match.end("marker") != len(line) or len(literal) != int(match["size"]):
            return None
        raw = literal
    elif literal is not None:
        return None
    elif match["quoted"] is not None:
        raw = re.sub(rb'\\(.)', rb'\1', match["quoted"])
    else:
        raw = match["atom"]
    if not raw or any(c < 32 or c >= 127 for c in raw):
        return None
    delimiter = match["delimiter"]
    return (match["flags"].decode("ascii").lower().split(),
            delimiter[-1:].decode("ascii") if delimiter else None, raw.decode("ascii"))


def imap_mutable_mailboxes(listing: list) -> list[tuple[list[str], str]]:
    """The selectable mailboxes a LIST answer establishes as safe to rename or delete.

    That is no system mailbox and no mailbox that contains one. Every answer counts for it: one
    that :func:`_mutable_list_entry` does not read with certainty may be a system mailbox below
    any parent. The listing then establishes nothing, so no mailbox is answered and nothing is
    guessed.
    """
    entries = []
    items = iter(listing)
    for item in items:
        if not item:
            # None (no untagged answer) or an empty line: not a LIST answer.
            continue
        line, literal, rest = item, None, b""
        if isinstance(item, tuple):
            # After (line, literal), imaplib hands over the rest of that answer as the next item.
            (line, literal), rest = item, next(items, b"")
        entry = _mutable_list_entry(line, literal, rest)
        if entry is None:
            return []
        entries.append(entry)
    system: list[tuple[str, str | None]] = []
    for flags, delimiter, wire in entries:
        # Match decoded names only at the root or in common provider namespaces.
        # A user folder like Projects/Sent is still mutable unless LIST assigns it a role.
        name = re.sub(r"^(?:inbox|\[gmail\]|\[google mail\])[./]", "", imap_display_name(wire).casefold())
        if _IMAP_SPECIAL_USE.intersection(flags) or name in _IMAP_SYSTEM_NAMES:
            system.append((wire, delimiter))
    # A system mailbox is protected by its name: a server may list one mailbox in several rows,
    # and a role on any of them counts. Renaming or deleting a mailbox also renames or deletes
    # the mailboxes below it, so one that contains a system mailbox is as protected as the system
    # mailbox itself. Each system mailbox is judged by the delimiter of its own namespace.
    return [(flags, wire) for flags, _, wire in entries
            if not {"\\noselect", "\\nonexistent"}.intersection(flags) and not any(
                other == wire or delimiter is not None and other.startswith(wire + delimiter)
                for other, delimiter in system)]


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
