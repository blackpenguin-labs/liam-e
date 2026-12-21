"""Existing provider mailboxes. Keep display paths separate from wire identifiers."""

import asyncio
import base64
import re
from collections import deque
from typing import Literal
from urllib.parse import quote

import httpx
from db.models.mail_message import MAX_FOLDER_KEY, PROVIDER_FOLDER
from pydantic import BaseModel

from api.mail import providers

GRAPH_FOLDERS = {"INBOX": "inbox", "ARCHIVE": "archive", "TRASH": "deleteditems", "SPAM": "junkemail"}


class ProviderFolder(BaseModel):
    id: str
    name: str
    special: Literal["INBOX", "ARCHIVE", "TRASH", "SPAM"] | None = None

    @property
    def key(self) -> str:
        return self.special or PROVIDER_FOLDER + self.id


def within_key_limit(folder: ProviderFolder) -> bool:
    """Whether discovery may offer this folder: its key fits the one shared bound.

    Discovery, confirmed moves and the message list filter share :data:`MAX_FOLDER_KEY`, so a
    key the filter would refuse can never be offered or stored in the first place.
    """
    return len(folder.key) <= MAX_FOLDER_KEY


def resolve(folders: list[ProviderFolder], name: str) -> ProviderFolder | None:
    matches = [folder for folder in folders if folder.name == name]
    return matches[0] if len(matches) == 1 else None


async def graph_folders(headers: dict[str, str]) -> list[ProviderFolder]:
    """Traverse child folders and pages. Well-known names can be localized or renamed.

    Folders whose key exceeds the shared bound are left out: the message list filter would
    refuse them, so offering them would only lead to a move the index cannot list.
    """
    from api.mail.sync_graph import _safe_delta_url

    async with httpx.AsyncClient(timeout=30, base_url=providers.GRAPH_API, headers=headers) as client:
        async def special_id(alias: str) -> str | None:
            response = await client.get(f"/me/mailFolders/{alias}", params={"$select": "id"})
            if response.status_code == 404 and alias != "inbox":
                return None
            response.raise_for_status()
            return response.json()["id"]

        ids = await asyncio.gather(*(special_id(alias) for alias in GRAPH_FOLDERS.values()))
        special = dict(zip(ids, GRAPH_FOLDERS))
        pending = deque([("/me/mailFolders", "")])
        folders = {}
        pages = set()
        while pending:
            url, prefix = pending.popleft()
            params = {"$top": "100", "$select": "id,displayName,childFolderCount"}
            while url:
                if url in pages or len(pages) >= 500:
                    raise ValueError("Invalid Graph folder traversal")
                pages.add(url)
                response = await client.get(url, params=params)
                response.raise_for_status()
                page = response.json()
                for item in page["value"]:
                    uid = item["id"]
                    if not uid or uid in folders or uid in (".", "..") or not item["displayName"]:
                        raise ValueError("Invalid Graph folder")
                    path = prefix + item["displayName"]
                    folders[uid] = ProviderFolder(id=uid, name=path, special=special.get(uid))
                    if item.get("childFolderCount"):
                        pending.append((f"/me/mailFolders/{quote(uid, safe='')}/childFolders", path + "/"))
                url = page.get("@odata.nextLink")
                if url and not _safe_delta_url(url):
                    raise ValueError("Invalid Graph folder page")
                params = None
        return [folder for folder in folders.values() if within_key_limit(folder)]


def imap_mailboxes(listing: list) -> list[tuple[list[str], str]]:
    """Read selectable LIST entries, including quoted names and IMAP literals."""
    parsed = []
    for line in listing:
        literal = None
        if isinstance(line, tuple):
            line, literal = line
        if not isinstance(line, bytes):
            continue
        match = re.fullmatch(rb'\(([^)]*)\)\s+(?:"(?:[^"\\]|\\.)*"|NIL)\s+(.+)', line)
        if not match:
            continue
        flags = match[1].decode("ascii").lower().split()
        raw = literal if literal is not None else match[2]
        if literal is None and raw.startswith(b'"') and raw.endswith(b'"'):
            raw = re.sub(rb'\\(.)', rb'\1', raw[1:-1])
        if not raw or any(c < 32 or c >= 127 for c in raw) or {"\\noselect", "\\nonexistent"}.intersection(flags):
            continue
        parsed.append((flags, raw.decode("ascii")))
    return parsed


def imap_display_name(wire: str) -> str:
    """IMAP4rev1 modified UTF-7 uses &- for & and unpadded UTF-16BE base64."""
    def decode(match: re.Match[str]) -> str:
        encoded = match[1]
        if not encoded:
            return "&"
        return base64.b64decode(encoded + "=" * (-len(encoded) % 4), altchars=b"+,", validate=True).decode("utf-16-be")

    return re.sub(r"&([A-Za-z0-9+,]*)-", decode, wire)
