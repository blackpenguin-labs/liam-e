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
    # In a quoted name a backslash stands only before a quote or a backslash. Dropped before "S",
    # it would record the sent mailbox as "MailSent" where the delimiter is the backslash.
    [rb'(\HasNoChildren \Sent) "\\" "Mail\Sent"'],
    # Whether the backslash belongs to the name is a guess here too.
    [rb'(\HasNoChildren \Sent) "/" "Mail\/Sent"'],
    # The invalid escape may also stand on another line than the system mailbox.
    [b'(\\HasNoChildren \\Sent) "/" "Mail/Sent"', rb'(\HasNoChildren) "/" "Oth\er"'],
], ids=["literal-in-extension-data", "extension-data-after-literal-name", "unparseable", "merged-flags",
        "non-ascii-name", "text-after-name", "empty-delimiter", "multi-character-delimiter",
        "non-ascii-delimiter", "empty-delimiter-on-another-line", "invalid-escape-in-name",
        "escaped-delimiter-in-name", "invalid-escape-on-another-line"])
def test_imap_listing_that_does_not_establish_safety_offers_nothing(uncertain):
    listing = [b'(\\HasChildren) "/" "Mail"', *uncertain, b'(\\HasNoChildren) "/" "Plain"']
    # The uncertain line may be a system mailbox below any parent, so nothing is safe to change.
    assert imap_mailboxes(listing, mutable_only=True) == []
    # Reading and the existence checks still see the mailboxes that parse.
    assert {"Mail", "Plain"} <= {wire for _, wire in imap_mailboxes(listing)}


def test_imap_delimiter_is_one_character_or_nil_for_rename_and_delete_only():
    for valid in (b'"/"', b'"."', b'"\\\\"', b"NIL"):
        listing = [b"(\\HasNoChildren) " + valid + b' "Plain"']
        assert [wire for _, wire in imap_mailboxes(listing, mutable_only=True)] == ["Plain"]
    for invalid in (b'""', b'"//"', b'"\\/"', b'"\xe9"'):
        listing = [b"(\\HasNoChildren) " + invalid + b' "Plain"']
        assert imap_mailboxes(listing, mutable_only=True) == []
        # Reading, moving and the trash lookup do not judge the hierarchy: the line stays well formed.
        assert [wire for _, wire in imap_mailboxes(listing)] == ["Plain"]
        assert [(name, well_formed) for _, _, name, well_formed in provider_folders.imap_listing_entries(listing)] == [
            ("Plain", True)]


def test_imap_quoted_name_escapes_only_a_quote_or_a_backslash_for_rename_and_delete_only():
    listing = [
        rb'(\HasChildren) "\\" "Mail"',
        rb'(\HasNoChildren \Sent) "\\" "Mail\\Sent"',
        rb'(\HasNoChildren) "\\" "Say \"hi\""',
    ]
    # Valid escapes are read: the sent mailbox lies below "Mail", and the other name keeps its quotes.
    assert [wire for _, wire in imap_mailboxes(listing, mutable_only=True)] == ['Say "hi"']
    for invalid in (rb'"Pla\in"', rb'"\Plain"'):
        listing = [rb'(\HasNoChildren) "/" ' + invalid]
        assert imap_mailboxes(listing, mutable_only=True) == []
        # Reading, moving and the trash lookup read such a name as before: the line stays well formed.
        assert [wire for _, wire in imap_mailboxes(listing)] == ["Plain"]
        assert [(name, well_formed) for _, _, name, well_formed in provider_folders.imap_listing_entries(listing)] == [
            ("Plain", True)]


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
    # The delimiter is the backslash, and the sent mailbox carries it unescaped. Only a quote or a
    # backslash is written with a backslash: dropped before "S", it would record the sent mailbox
    # as "MailSent", outside "Mail", and leave "Mail" changeable.
    "invalid-escape-in-name": [r'(\HasChildren) "\\" "Mail"', r'(\HasNoChildren \Sent) "\\" "Mail\Sent"'],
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


# Top holds the hidden well-known sent folder and, next to it, a hidden ordinary folder.
HIDDEN_TREE = {
    "/me/mailFolders": [
        {"id": "top", "displayName": "Top", "childFolderCount": 2, "isHidden": False},
        {"id": "other", "displayName": "Other", "childFolderCount": 0, "isHidden": False},
        {"id": "cache", "displayName": "Cache", "childFolderCount": 1, "isHidden": True},
        # No isHidden in the answer: that does not establish a folder the user sees.
        {"id": "unstated", "displayName": "Unstated", "childFolderCount": 0},
    ],
    "/me/mailFolders/top/childFolders": [
        {"id": "sent", "displayName": "Sent", "childFolderCount": 0, "isHidden": True},
        {"id": "intern", "displayName": "Intern", "childFolderCount": 0, "isHidden": True},
    ],
    # Not hidden itself, but reached only through a hidden folder.
    "/me/mailFolders/cache/childFolders": [
        {"id": "below", "displayName": "Below", "childFolderCount": 0, "isHidden": False},
    ],
}


@pytest.fixture
def graph_hidden_http(monkeypatch):
    """A fake Graph that lists hidden folders only when asked for them and answers only selected properties."""
    calls = GraphFake()
    aliases = {"inbox": "inbox", "sentitems": "sent"}

    def handle(request):
        calls.append((request.method, request.url.path, None))
        path = "/me/" + request.url.path.split("/me/")[-1]
        if request.method != "GET":
            return httpx.Response(204)
        if path in HIDDEN_TREE:
            with_hidden = request.url.params.get("includeHiddenFolders") == "true"
            select = request.url.params["$select"].split(",")
            return httpx.Response(200, json={"value": [
                {key: value for key, value in item.items() if key in select}
                for item in HIDDEN_TREE[path] if with_hidden or not item.get("isHidden")]})
        alias = path.rsplit("/", 1)[-1]
        return httpx.Response(200, json={"id": aliases[alias]}) if alias in aliases else httpx.Response(404)

    client = httpx.AsyncClient
    monkeypatch.setattr(action_backends.httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(handle), **kw))
    monkeypatch.setattr(action_backends, "_headers", AsyncMock(return_value={}))
    return calls


async def test_graph_hidden_folders_protect_their_ancestors_and_are_never_offered(graph_hidden_http):
    # Top contains the hidden sent folder. Intern, Cache and Cache/Below are hidden ordinary
    # folders: they are listed to find such ancestors, never to be renamed or deleted.
    assert [folder.name for folder in await graph_folders({}, mutable_only=True)] == ["Other"]
    # Reading and moving never ask for hidden folders.
    assert [folder.name for folder in await graph_folders({})] == ["Top", "Other", "Unstated"]


@pytest.mark.parametrize("target,name", [
    ("intern", "Top/Intern"), ("cache", "Cache"), ("below", "Cache/Below"), ("unstated", "Unstated"), ("top", "Top")])
@pytest.mark.parametrize("kind,extra", [("rename", {"new_name": "Neu"}), ("delete", {"deletes_mail": True})])
async def test_graph_confirm_of_a_hidden_folder_or_the_parent_of_a_hidden_system_folder_sends_nothing(
        store, fake_store, graph_hidden_http, target, name, kind, extra):
    row, _ = await setup(fake_store, "microsoft", "oauth2")
    card = await proposals.create_proposal("chat", proposals.Proposal(
        kind=f"provider_destination_{kind}", reason="", items=[],
        provider_destination=provider_destinations.ProviderDestination(
            account_id=row.id, name=name, kind="folder", id=target, action=kind, **extra)))
    confirmed = await proposals.confirm(card.id, selected_ids=[])
    assert confirmed.proposal_status == "failed"
    assert proposals.proposal_view(confirmed).result.failed[0].code == "destination_gone"
    assert graph_hidden_http and all(call[0] == "GET" for call in graph_hidden_http)


async def test_graph_confirm_of_a_visible_folder_next_to_hidden_ones_still_reaches_the_provider(
        store, fake_store, graph_hidden_http):
    row, _ = await setup(fake_store, "microsoft", "oauth2")
    card = await proposals.create_proposal("chat", proposals.Proposal(
        kind="provider_destination_delete", reason="", items=[],
        provider_destination=provider_destinations.ProviderDestination(
            account_id=row.id, name="Other", kind="folder", id="other", action="delete", deletes_mail=True)))
    confirmed = await proposals.confirm(card.id, selected_ids=[])
    assert proposals.proposal_view(confirmed).result.done == 1
    changes = [call for call in graph_hidden_http if call[0] != "GET"]
    assert len(changes) == 1 and changes[0][0] == "DELETE" and changes[0][1].endswith("/me/mailFolders/other")


@pytest.fixture
def graph_nested_http(monkeypatch):
    calls = GraphFake()
    tree = {
        "": [{"id": "top", "displayName": "Top", "childFolderCount": 1, "totalItemCount": 5, "isHidden": False}],
        "top": [{"id": "sent", "displayName": "Sent", "childFolderCount": 0, "totalItemCount": 0, "isHidden": False}],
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
        "/me/mailFolders": [{"id": "top", "displayName": "Top", "childFolderCount": 1, "isHidden": False},
                            {"id": "other", "displayName": "Other", "childFolderCount": 0, "isHidden": False}],
        "/me/mailFolders/top/childFolders": [
            {"id": "mid", "displayName": "Mid", "childFolderCount": 1, "isHidden": False}],
        "/me/mailFolders/mid/childFolders": [
            {"id": "sent", "displayName": "Sent", "childFolderCount": 0, "isHidden": False}],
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
