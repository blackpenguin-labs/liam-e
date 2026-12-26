"""A folder that contains a system folder is as protected as the system folder itself (#440 follow-up)."""

import httpx

from api.mail import provider_folders
from api.mail.provider_folders import graph_folders, imap_mailboxes


def test_imap_parent_of_a_special_use_mailbox_is_not_mutable():
    listing = [
        b'(\\HasChildren) "/" "Mail"',
        b'(\\HasNoChildren \\Sent) "/" "Mail/Sent"',
        b'(\\HasNoChildren) "/" "Projects"',
        b'(\\HasNoChildren) "/" "Mail2"',
    ]
    assert [wire for _, wire in imap_mailboxes(listing, mutable_only=True)] == ["Projects", "Mail2"]
    # Reading and the existence checks still see every selectable mailbox.
    assert [wire for _, wire in imap_mailboxes(listing)] == ["Mail", "Mail/Sent", "Projects", "Mail2"]


def test_imap_grandparent_of_a_system_mailbox_is_not_mutable():
    listing = [
        b'(\\HasChildren) "." "A"',
        b'(\\HasChildren) "." "A.B"',
        b'(\\HasNoChildren \\Trash) "." "A.B.Bin"',
    ]
    assert imap_mailboxes(listing, mutable_only=True) == []


async def test_graph_ancestor_of_a_well_known_folder_is_not_mutable(monkeypatch):
    tree = {
        "/me/mailFolders": [{"id": "top", "displayName": "Top", "childFolderCount": 1},
                            {"id": "other", "displayName": "Other", "childFolderCount": 0}],
        "/me/mailFolders/top/childFolders": [{"id": "mid", "displayName": "Mid", "childFolderCount": 1}],
        "/me/mailFolders/mid/childFolders": [{"id": "sent", "displayName": "Sent", "childFolderCount": 0}],
    }
    aliases = {"inbox": "inbox", "sentitems": "sent"}

    def handle(request):
        path = request.url.path.split("/v1.0", 1)[-1]
        if path in tree:
            return httpx.Response(200, json={"value": tree[path]})
        alias = path.rsplit("/", 1)[-1]
        if alias in aliases:
            return httpx.Response(200, json={"id": aliases[alias]})
        return httpx.Response(404)

    client = httpx.AsyncClient
    monkeypatch.setattr(provider_folders.httpx, "AsyncClient",
                        lambda **kw: client(transport=httpx.MockTransport(handle), **kw))
    monkeypatch.setattr(provider_folders.providers, "GRAPH_API", "https://graph.example/v1.0")
    names = [folder.name for folder in await graph_folders({}, mutable_only=True)]
    assert names == ["Other"]
    assert len(await graph_folders({})) == 4
