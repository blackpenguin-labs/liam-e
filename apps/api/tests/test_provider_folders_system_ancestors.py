"""A folder that contains a system folder is as protected as the system folder itself (#440 follow-up)."""

from unittest.mock import AsyncMock

import httpx
import pytest

from api.mail import action_backends, proposals, provider_destinations, provider_folders
from api.mail.provider_folders import graph_folders, imap_mailboxes
from test_chat_proposals import store  # noqa: F401
from test_destination_rename_delete import FilingImapServer
from test_mail_delete import fake_imap  # noqa: F401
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


def test_imap_literal_is_the_mailbox_name_only_in_the_name_position():
    # imaplib answers a line that ends in a literal marker as (line, literal), then the rest of the answer.
    listing = [
        (b'(\\HasNoChildren) "/" {5}', b"Plain"), b"",
        (b'(\\HasNoChildren \\Sent) "/" "Mail/Sent" ("OLDNAME" ({9}', b"Other/Old"), b"))",
    ]
    assert [wire for _, wire in imap_mailboxes(listing)] == ["Plain", "Mail/Sent"]
    # The second literal is extension data, so that line and its remainder are not parsed with certainty.
    assert [(name, well_formed) for _, _, name, well_formed in provider_folders.imap_listing_entries(listing)] == [
        ("Plain", True), ("Mail/Sent", False), (None, False)]


@pytest.mark.parametrize("uncertain", [
    # A literal inside extension data: read as the name, it would record the sent mailbox as "Other/Old".
    [(b'(\\HasNoChildren \\Sent) "/" "Mail/Sent" ("OLDNAME" ({9}', b"Other/Old"), b"))"],
    # Extension data after a literal name is not interpreted either.
    [(b'(\\HasNoChildren \\Sent) "/" {9}', b"Mail/Sent"), b' ("CHILDINFO" ("SUBSCRIBED"))'],
    # No closing quote: the line does not parse at all.
    [b'(\\HasNoChildren \\Sent) "/" "Mail/Sent'],
    # Two flags merged into one atom hide the role.
    [b'(\\Sent\\HasNoChildren) "/" "Mail/Sent"'],
    # A name that is not ASCII cannot be compared with the wire names.
    [b'(\\HasNoChildren \\Sent) "/" "Mail/Envoy\xc3\xa9s"'],
    # An unquoted name with a space: where the name ends is a guess.
    [b'(\\HasNoChildren \\Sent) "/" Mail/Sent Items'],
    # A delimiter is one character: an empty or longer one does not say what lies below "Mail".
    [b'(\\HasNoChildren \\Sent) "" "Mail/Sent"'],
    [b'(\\HasNoChildren \\Sent) "//" "Mail/Sent"'],
    [b'(\\HasNoChildren \\Sent) "\xc3\xa9" "Mail/Sent"'],
    # The invalid delimiter may also stand on another line than the system mailbox.
    [b'(\\HasNoChildren \\Sent) "/" "Mail/Sent"', b'(\\HasNoChildren) "" "Other"'],
], ids=["literal-in-extension-data", "extension-data-after-literal-name", "unparseable", "merged-flags",
        "non-ascii-name", "text-after-name", "empty-delimiter", "multi-character-delimiter",
        "non-ascii-delimiter", "empty-delimiter-on-another-line"])
def test_imap_listing_that_does_not_establish_safety_offers_nothing(uncertain):
    listing = [b'(\\HasChildren) "/" "Mail"', *uncertain, b'(\\HasNoChildren) "/" "Plain"']
    # The uncertain line may be a system mailbox below any parent, so nothing is safe to change.
    assert imap_mailboxes(listing, mutable_only=True) == []
    # Reading and the existence checks still see the mailboxes that parse.
    assert {"Mail", "Plain"} <= {wire for _, wire in imap_mailboxes(listing)}


def test_imap_delimiter_is_one_character_or_nil():
    listing = [
        b'(\\HasNoChildren) "/" "Slash"', b'(\\HasNoChildren) "." "Dot"', b'(\\HasNoChildren) "\\\\" "Backslash"',
        b'(\\HasNoChildren) NIL "Flat"',
        b'(\\HasNoChildren) "" "Empty"', b'(\\HasNoChildren) "//" "Double"', b'(\\HasNoChildren) "\\/" "Escaped"',
        b'(\\HasNoChildren) "\xe9" "Latin"',
    ]
    assert [(delimiter, name, well_formed)
            for _, delimiter, name, well_formed in provider_folders.imap_listing_entries(listing)] == [
        ("/", "Slash", True), (".", "Dot", True), ("\\", "Backslash", True), (None, "Flat", True),
        (None, "Empty", False), (None, "Double", False), (None, "Escaped", False), (None, "Latin", False)]


def test_imap_nil_delimiter_stays_valid_for_a_flat_namespace():
    listing = [
        b'(\\HasNoChildren) NIL "Flat"',
        b'(\\HasNoChildren \\Sent) NIL "Sent"',
        b'(\\HasChildren) "/" "Mail"',
        b'(\\HasNoChildren \\Trash) "/" "Mail/Trash"',
        b'(\\HasNoChildren) "/" "Plain"',
    ]
    # NIL is a valid answer, so the listing still establishes which mailboxes are safe to change.
    assert [wire for _, wire in imap_mailboxes(listing, mutable_only=True)] == ["Flat", "Plain"]


async def test_imap_rename_and_delete_of_a_flat_mailbox_still_reach_the_provider(store, fake_store, monkeypatch):
    server = FilingImapServer()
    server.boxes.update({"Alt", "Weg"})

    def flat_list(*args):
        return "OK", [f'() NIL "{name}"'.encode() for name in sorted(server.boxes)]

    server.list = flat_list
    server._untagged_response = flat_list
    mock_imap(monkeypatch, server)
    row, _ = await setup(fake_store, "imap", "imap_password")
    for name, kind, extra in (("Alt", "rename", {"new_name": "Neu"}), ("Weg", "delete", {"deletes_mail": True})):
        card = await proposals.create_proposal("chat", proposals.Proposal(
            kind=f"provider_destination_{kind}", reason="", items=[],
            provider_destination=provider_destinations.ProviderDestination(
                account_id=row.id, name=name, kind="folder", id=name, action=kind, **extra)))
        confirmed = await proposals.confirm(card.id, selected_ids=[])
        assert proposals.proposal_view(confirmed).result.done == 1
    assert server.renamed == [("Alt", "Neu")] and server.deleted == ["Weg"]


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


# What a server sends after "* LIST " for the mailbox "Mail" with the sent mailbox below it. A real
# imaplib connection reads these lines, so the listing has the shape imaplib really hands over.
UNSAFE_LIST_LINES = {
    # The literal is extension data, not the name: read as the name it would record the sent
    # mailbox as "Other/Old" and leave "Mail" changeable.
    "literal-in-extension-data": [
        r'(\HasChildren) "/" "Mail"',
        '(\\HasNoChildren \\Sent) "/" "Mail/Sent" ("OLDNAME" ({9}\r\nOther/Old))',
    ],
    # A line that does not parse may be any mailbox, also a system mailbox below "Mail".
    "unparseable": [r'(\HasChildren) "/" "Mail"', r'(\HasNoChildren \Sent) "/" "Mail/Sent'],
    # A delimiter is one character. An empty one names no hierarchy at all, and "//" read
    # literally does not put "Mail/Sent" below "Mail": either way "Mail" would stay changeable.
    "empty-delimiter": [r'(\HasChildren) "/" "Mail"', r'(\HasNoChildren \Sent) "" "Mail/Sent"'],
    "multi-character-delimiter": [r'(\HasChildren) "/" "Mail"', r'(\HasNoChildren \Sent) "//" "Mail/Sent"'],
}
unsafe_list_lines = pytest.mark.parametrize("lines", list(UNSAFE_LIST_LINES.values()), ids=list(UNSAFE_LIST_LINES))


def provider_changes(server):
    return [rest for rest in server.rests() if rest.upper().startswith(("RENAME", "DELETE"))]


@unsafe_list_lines
@pytest.mark.parametrize("kind,extra", [("rename", {"new_name": "Neu"}), ("delete", {"deletes_mail": True})])
async def test_imap_confirm_against_a_listing_that_establishes_nothing_sends_no_change(
        store, fake_store, fake_imap, lines, kind, extra):
    # Confirmation opens one connection per step; enough are served to let a change through.
    server = fake_imap(list_lines=lines, connections=4)
    row, _ = await setup(fake_store, "imap", "imap_password")
    card = await proposals.create_proposal("chat", proposals.Proposal(
        kind=f"provider_destination_{kind}", reason="", items=[],
        provider_destination=provider_destinations.ProviderDestination(
            account_id=row.id, name="Mail", kind="folder", id="Mail", action=kind, **extra)))
    confirmed = await proposals.confirm(card.id, selected_ids=[])
    assert confirmed.proposal_status == "failed"
    assert proposals.proposal_view(confirmed).result.failed[0].code == "destination_gone"
    assert 'LIST "" "*"' in server.rests()
    assert provider_changes(server) == []


@unsafe_list_lines
async def test_imap_final_rename_and_delete_checks_refuse_a_listing_that_establishes_nothing(
        fake_store, fake_imap, lines):
    row, _ = await setup(fake_store, "imap", "imap_password")
    backend = action_backends.ImapBackend(row)
    server = fake_imap(list_lines=lines)
    with pytest.raises(LookupError):
        await backend.rename_mailbox("Mail", "Neu")
    assert 'LIST "" "*"' in server.rests() and provider_changes(server) == []
    server = fake_imap(list_lines=lines)
    with pytest.raises(LookupError):
        await backend.delete_mailbox("Mail", deletes_mail=True)
    assert 'LIST "" "*"' in server.rests() and provider_changes(server) == []


async def test_imap_literal_names_from_a_real_connection_are_read_and_protect_their_parent(fake_store, fake_imap):
    fake_imap(list_lines=[
        '(\\HasNoChildren) "/" {5}\r\nPlain',
        r'(\HasChildren) "/" "Mail"',
        '(\\HasNoChildren \\Sent) "/" {9}\r\nMail/Sent',
    ])
    row, _ = await setup(fake_store, "imap", "imap_password")
    folders = await action_backends.ImapBackend(row).list_folders(mutable_only=True)
    assert [folder.name for folder in folders] == ["Plain"]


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
