"""A folder that contains a system folder is as protected as the system folder itself (#440 follow-up)."""

from unittest.mock import AsyncMock

import httpx
import pytest

from api.mail import action_backends, proposals, provider_destinations, provider_folders
from api.mail.provider_folders import graph_folders, imap_mailboxes
from test_chat_proposals import store  # noqa: F401
from test_destination_rename_delete import FilingImapServer
from test_provider_destinations import GraphFake, mock_imap, setup

pytestmark = pytest.mark.anyio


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


def test_imap_mixed_namespaces_use_the_delimiter_of_each_system_mailbox():
    listing = [
        b'(\\HasChildren) "/" "Other"',
        b'(\\HasChildren) "." "Mail"',
        b'(\\HasNoChildren \\Sent) "." "Mail.Sent"',
        b'(\\HasNoChildren) "/" "Other/Plain"',
    ]
    # The first LIST answer uses "/", but Mail.Sent lives in a "." namespace.
    assert [wire for _, wire in imap_mailboxes(listing, mutable_only=True)] == ["Other", "Other/Plain"]


def test_imap_list_extension_data_is_not_part_of_the_mailbox_name():
    listing = [
        b'(\\HasChildren) "/" "Mail" ("CHILDINFO" ("SUBSCRIBED"))',
        b'(\\HasNoChildren \\Sent) "/" "Mail/Sent" ("CHILDINFO" ("SUBSCRIBED"))',
        b'(\\HasNoChildren) "/" Plain ("CHILDINFO" ("SUBSCRIBED"))',
    ]
    assert [wire for _, wire in imap_mailboxes(listing, mutable_only=True)] == ["Plain"]
    assert [wire for _, wire in imap_mailboxes(listing)] == ["Mail", "Mail/Sent", "Plain"]
    assert [name for _, _, name, _ in provider_folders.imap_listing_entries(listing)] == [
        "Mail", "Mail/Sent", "Plain"]


async def test_imap_confirm_of_a_parent_of_a_system_mailbox_sends_nothing(store, fake_store, monkeypatch):
    server = FilingImapServer()
    server.boxes.update({"Zebra", "Mail", "Mail.Sent"})
    server.flags["Mail.Sent"] = r"\HasNoChildren \Sent"

    def mixed_list(*args):
        rows = []
        # The "/" namespace comes first, so its delimiter is the first one in the answer.
        for name in sorted(server.boxes, key=lambda box: (box.startswith("Mail"), box)):
            delimiter = "." if name.startswith("Mail") else "/"
            rows.append(f'({server.flags.get(name, "")}) "{delimiter}" "{name}"'.encode())
        return "OK", rows

    server.list = mixed_list
    server._untagged_response = lambda *args: mixed_list()
    mock_imap(monkeypatch, server)
    row, _ = await setup(fake_store, "imap", "imap_password")
    for kind, extra in (("rename", {"new_name": "Neu"}), ("delete", {"deletes_mail": True})):
        card = await proposals.create_proposal("chat", proposals.Proposal(
            kind=f"provider_destination_{kind}", reason="", items=[],
            provider_destination=provider_destinations.ProviderDestination(
                account_id=row.id, name="Mail", kind="folder", id="Mail", action=kind, **extra)))
        confirmed = await proposals.confirm(card.id, selected_ids=[])
        assert confirmed.proposal_status == "failed"
        assert proposals.proposal_view(confirmed).result.failed[0].code == "destination_gone"
    assert not server.renamed and not server.deleted
    assert "Mail" in server.boxes and "Mail.Sent" in server.boxes


async def test_imap_confirm_uses_the_role_aware_listing_when_plain_list_omits_roles(store, fake_store, monkeypatch):
    server = FilingImapServer()
    server.capabilities = (b"IMAP4rev1", b"UIDPLUS", b"SPECIAL-USE")
    server.boxes.update({"Mail", "Mail/Sent"})
    server.role_flags["Mail/Sent"] = r"\Sent"  # only the role-aware LIST reports it
    mock_imap(monkeypatch, server)
    row, _ = await setup(fake_store, "imap", "imap_password")
    for kind, extra in (("rename", {"new_name": "Neu"}), ("delete", {"deletes_mail": True})):
        card = await proposals.create_proposal("chat", proposals.Proposal(
            kind=f"provider_destination_{kind}", reason="", items=[],
            provider_destination=provider_destinations.ProviderDestination(
                account_id=row.id, name="Mail", kind="folder", id="Mail", action=kind, **extra)))
        confirmed = await proposals.confirm(card.id, selected_ids=[])
        assert confirmed.proposal_status == "failed"
    assert not server.renamed and not server.deleted
    assert {"Mail", "Mail/Sent"} <= server.boxes


async def test_imap_final_rename_and_delete_checks_use_the_role_aware_listing(store, fake_store, monkeypatch):
    server = FilingImapServer()
    server.capabilities = (b"IMAP4rev1", b"UIDPLUS", b"SPECIAL-USE")
    server.boxes.update({"Mail", "Mail/Sent"})
    server.role_flags["Mail/Sent"] = r"\Sent"  # only the role-aware LIST reports it
    mock_imap(monkeypatch, server)
    row, _ = await setup(fake_store, "imap", "imap_password")
    backend = action_backends.ImapBackend(row)
    with pytest.raises(LookupError):
        await backend.rename_mailbox("Mail", "Neu")
    with pytest.raises(LookupError):
        await backend.delete_mailbox("Mail", deletes_mail=True)
    assert not server.renamed and not server.deleted


async def test_graph_hidden_well_known_folder_still_protects_its_ancestors(monkeypatch):
    tree = {
        "/me/mailFolders": [{"id": "top", "displayName": "Top", "childFolderCount": 1},
                            {"id": "other", "displayName": "Other", "childFolderCount": 0}],
        "/me/mailFolders/top/childFolders": [{"id": "sent", "displayName": "Sent", "childFolderCount": 0}],
    }
    aliases = {"inbox": "inbox", "sentitems": "sent"}

    def handle(request):
        path = request.url.path.split("/v1.0", 1)[-1]
        if path in tree:
            hidden = request.url.params.get("includeHiddenFolders") == "true"
            # The hidden well-known folder is only listed when hidden folders are asked for.
            return httpx.Response(200, json={"value": [
                item for item in tree[path] if hidden or item["id"] != "sent"]})
        alias = path.rsplit("/", 1)[-1]
        if alias in aliases:
            return httpx.Response(200, json={"id": aliases[alias]})
        return httpx.Response(404)

    client = httpx.AsyncClient
    monkeypatch.setattr(provider_folders.httpx, "AsyncClient",
                        lambda **kw: client(transport=httpx.MockTransport(handle), **kw))
    monkeypatch.setattr(provider_folders.providers, "GRAPH_API", "https://graph.example/v1.0")
    assert [folder.name for folder in await graph_folders({}, mutable_only=True)] == ["Other"]


@pytest.fixture
def graph_nested_http(monkeypatch):
    calls = GraphFake()
    tree = {
        "": [{"id": "top", "displayName": "Top", "childFolderCount": 1, "totalItemCount": 5}],
        "top": [{"id": "sent", "displayName": "Sent", "childFolderCount": 0, "totalItemCount": 0}],
    }
    aliases = {"inbox": "inbox", "sentitems": "sent"}

    def handle(request):
        calls.append((request.method, request.url.path, None))
        path = "/me/" + request.url.path.split("/me/")[-1]
        if request.method == "GET" and path == "/me/mailFolders":
            return httpx.Response(200, json={"value": tree[""]})
        if request.method == "GET" and path.endswith("/childFolders"):
            return httpx.Response(200, json={"value": tree.get(path.split("/")[-2], [])})
        if request.method == "GET" and path.startswith("/me/mailFolders/"):
            key = path.rsplit("/", 1)[-1]
            if "totalItemCount" in request.url.params.get("$select", ""):
                return httpx.Response(200, json={"totalItemCount": 5, "childFolderCount": 1})
            return httpx.Response(200, json={"id": aliases[key]}) if key in aliases else httpx.Response(404)
        return httpx.Response(204)

    client = httpx.AsyncClient
    monkeypatch.setattr(action_backends.httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(handle), **kw))
    monkeypatch.setattr(action_backends, "_headers", AsyncMock(return_value={}))
    return calls


@pytest.mark.parametrize("kind,extra", [("rename", {"new_name": "Neu"}), ("delete", {"deletes_mail": True})])
async def test_graph_confirm_of_an_ancestor_of_a_well_known_folder_sends_nothing(
        store, fake_store, graph_nested_http, kind, extra):
    row, _ = await setup(fake_store, "microsoft", "oauth2")
    card = await proposals.create_proposal("chat", proposals.Proposal(
        kind=f"provider_destination_{kind}", reason="", items=[],
        provider_destination=provider_destinations.ProviderDestination(
            account_id=row.id, name="Top", kind="folder", id="top", action=kind, **extra)))
    confirmed = await proposals.confirm(card.id, selected_ids=[])
    assert confirmed.proposal_status == "failed"
    assert proposals.proposal_view(confirmed).result.failed[0].code == "destination_gone"
    assert all(call[0] == "GET" for call in graph_nested_http)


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
