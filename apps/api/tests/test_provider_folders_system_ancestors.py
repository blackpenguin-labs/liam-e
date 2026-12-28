"""A folder that contains a system folder is as protected as the system folder itself (#440 follow-up)."""

import json
from unittest.mock import AsyncMock

import httpx
import pytest

from api.mail import action_backends, proposals, provider_destinations, providers
from api.mail.agent_tools import execute_tool
from api.mail.provider_folders import FolderProtectedError, graph_folders, imap_mailboxes, imap_wire_name
from test_chat_proposals import store  # noqa: F401
from test_destination_rename_delete import FilingImapServer
from test_mail_delete import fake_imap  # noqa: F401
from test_provider_destinations import GraphFake, mock_imap, setup

pytestmark = pytest.mark.anyio

BOTH_ACTIONS = pytest.mark.parametrize("kind,extra", [("rename", {"new_name": "Neu"}), ("delete", {"deletes_mail": True})])


def mutable(listing):
    return [wire for _, wire in imap_mailboxes(listing, mutable_only=True)]


async def confirm_card(row, kind, extra, name, folder_id):
    """Confirm an existing rename or delete card for one provider folder."""
    card = await proposals.create_proposal("chat", proposals.Proposal(
        kind=f"provider_destination_{kind}", reason="", items=[],
        provider_destination=provider_destinations.ProviderDestination(
            account_id=row.id, name=name, kind="folder", id=folder_id, action=kind, **extra)))
    return await proposals.confirm(card.id, selected_ids=[])


def refused(confirmed, code="destination_gone"):
    return confirmed.proposal_status == "failed" and proposals.proposal_view(confirmed).result.failed[0].code == code


# ---------------------------------------------------------------- IMAP

def test_imap_localized_fallback_uses_each_list_delimiter():
    rows = [
        ('"/"', "Archives"),
        ('"/"', "Deleted"),
        ('"/"', "Spamverdacht"),
        ('"/"', "Unerwünscht"),
        ('"."', "INBOX.Entwürfe"),
        ('":"', "INBOX:Corbeille"),
        ('":"', "[Gmail]:Papelera"),
        ('":"', "[Gmail]"),
        ('"/"', "Posta inviata"),
        ('"/"', "INBOX"),
        ('"/"', "Projects/Sent"),
        ('":"', "INBOX/Archives"),
        ('NIL', "INBOX.Deleted"),
    ]
    listing = [f'() {delimiter} "{imap_wire_name(name)}"'.encode() for delimiter, name in rows]
    assert mutable(listing) == ["Projects/Sent", "INBOX/Archives", "INBOX.Deleted"]


def test_imap_special_use_on_nonselectable_row_disables_name_fallback():
    listing = [
        rb'(\Noselect \All) "/" "Virtual"',
        b'() "/" "Archive"',
        b'() "/" "Inbox"',
    ]
    assert mutable(listing) == ["Archive"]


def test_imap_parent_of_a_special_use_mailbox_is_not_mutable():
    listing = [
        b'(\\HasChildren) "/" "Mail"',
        b'(\\HasNoChildren \\Sent) "/" "Mail/Sent"',
        b'(\\HasNoChildren) "/" "Projects"',
        b'(\\HasNoChildren) "/" "Mail2"',
    ]
    assert mutable(listing) == ["Projects", "Mail2"]
    # Reading and the existence checks still see every selectable mailbox.
    assert [wire for _, wire in imap_mailboxes(listing)] == ["Mail", "Mail/Sent", "Projects", "Mail2"]


def test_imap_grandparent_of_a_system_mailbox_is_not_mutable():
    listing = [
        b'(\\HasChildren) "." "A"',
        b'(\\HasChildren) "." "A.B"',
        b'(\\HasNoChildren \\Trash) "." "A.B.Bin"',
    ]
    assert mutable(listing) == []


def test_imap_mixed_namespaces_use_the_delimiter_of_each_system_mailbox():
    listing = [
        b'(\\HasChildren) "/" "Other"',
        b'(\\HasChildren) "." "Mail"',
        b'(\\HasNoChildren \\Sent) "." "Mail.Sent"',
        b'(\\HasNoChildren) "/" "Other/Plain"',
    ]
    # The first LIST answer uses "/", but Mail.Sent lives in a "." namespace.
    assert mutable(listing) == ["Other", "Other/Plain"]
    # A backslash is written escaped inside quotes, as a delimiter and in a name.
    escaped = [rb'(\HasChildren) "\\" "Mail"', rb'(\HasNoChildren \Sent) "\\" "Mail\\Sent"', rb'(\HasNoChildren) "\\" "Plain"']
    assert mutable(escaped) == ["Plain"]


def test_imap_list_extension_data_is_not_part_of_the_mailbox_name():
    listing = [
        b'(\\HasChildren) "/" "Mail" ("CHILDINFO" ("SUBSCRIBED"))',
        b'(\\HasNoChildren \\Sent) "/" "Mail/Sent" ("CHILDINFO" ("SUBSCRIBED"))',
        b'(\\HasNoChildren) "/" Plain ("CHILDINFO" ("SUBSCRIBED"))',
    ]
    # The sent mailbox is recorded under its own name, so its parent stays protected.
    assert mutable(listing) == ["Plain"]
    assert [wire for _, wire in imap_mailboxes(listing)] == ["Mail", "Mail/Sent", "Plain"]


def test_imap_literal_names_are_read_and_protect_their_parent():
    # imaplib answers a line that ends in a literal marker as (line, literal), then the rest of the answer.
    listing = [
        (b'(\\HasNoChildren) "/" {5}', b"Plain"), b"",
        b'(\\HasChildren) "/" "Mail"',
        (b'(\\HasNoChildren \\Sent) "/" {9}', b"Mail/Sent"), b' ("CHILDINFO" ("SUBSCRIBED"))',
        b'(\\HasNoChildren) "/" "Other"',
    ]
    assert mutable(listing) == ["Plain", "Other"]


@pytest.mark.parametrize("nil", [b"NIL", b"nil", b"Nil"])
def test_imap_nil_delimiter_in_any_case_is_a_flat_namespace(nil):
    listing = [
        b"(\\HasNoChildren) " + nil + b' "Flat"',
        # In a flat namespace no mailbox lies above another, whatever its name looks like.
        b"(\\HasNoChildren \\Sent) " + nil + b' "Flat/Sent"',
        b'(\\HasChildren) "/" "Mail"',
        b'(\\HasNoChildren \\Trash) "/" "Mail/Trash"',
        b'(\\HasNoChildren) "/" "Plain"',
    ]
    assert mutable(listing) == ["Flat", "Plain"]
    # The duplicate check and the checks after a rename or delete list these mailboxes too.
    assert [wire for _, wire in imap_mailboxes(listing)] == ["Flat", "Flat/Sent", "Mail", "Mail/Trash", "Plain"]


@pytest.mark.parametrize("system_row_first", [True, False])
def test_imap_mailbox_listed_in_several_rows_is_answered_once_and_never_with_a_role(system_row_first):
    # A server may list one mailbox in several rows. A role on any of them counts for the mailbox.
    rows = [b'(\\HasNoChildren \\Archive) "/" "Ablage"', b'(\\HasNoChildren) "/" "Ablage"']
    listing = [
        *(rows if system_row_first else reversed(rows)),
        b'(\\HasChildren) "/" "Mail"',
        b'(\\HasNoChildren) "/" "Mail/Post"',
        b'(\\HasNoChildren \\Sent) "/" "Mail/Post"',
        b'(\\HasNoChildren) "/" "Plain"',
        b'(\\HasNoChildren) "/" "Plain"',
    ]
    assert mutable(listing) == ["Plain"]


@BOTH_ACTIONS
@pytest.mark.parametrize("bad_row", [
    rb'(\Sent) "/" Mail/Sent*',
    rb'(\Sent) "/" Mail/Sent (broken',
    rb'(\Sent) "/" "Mail\/Sent"',
    rb'(\Sent) "//" "Mail/Sent"',
    rb'(\Sent) "" "Mail/Sent"',
    rb'(\Sent) "\/" "Mail/Sent"',
    (rb'(\Sent) {1}', b"/"),
    (rb'(\Sent) "/" "Other" ("DATA" {9}', b"Mail/Sent"),
    (rb'(\Sent) "/" {8}', b"Mail/Sent"),
])
async def test_imap_confirm_with_an_uncertain_listing_sends_nothing(store, fake_store, monkeypatch, kind, extra, bad_row):
    server = FilingImapServer()
    server.boxes.add("Mail")
    server.list = server._untagged_response = lambda *args: ("OK", [b'() "/" "Mail"', bad_row])
    mock_imap(monkeypatch, server)
    row, _ = await setup(fake_store, "imap", "imap_password")
    assert refused(await confirm_card(row, kind, extra, "Mail", "Mail"), "provider_failed")
    assert not server.renamed and not server.deleted


@BOTH_ACTIONS
async def test_imap_confirm_of_a_parent_of_a_system_mailbox_sends_nothing(store, fake_store, monkeypatch, kind, extra):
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

    server.list = server._untagged_response = mixed_list
    mock_imap(monkeypatch, server)
    row, _ = await setup(fake_store, "imap", "imap_password")
    assert refused(await confirm_card(row, kind, extra, "Mail", "Mail"), "folder_protected")
    assert not server.renamed and not server.deleted
    assert {"Mail", "Mail.Sent"} <= server.boxes


async def test_imap_rename_and_delete_use_the_role_aware_listing_when_plain_list_omits_roles(store, fake_store, monkeypatch):
    server = FilingImapServer()
    server.capabilities = (b"IMAP4rev1", b"UIDPLUS", b"SPECIAL-USE")
    server.boxes.update({"Mail", "Mail/Sent"})
    server.role_flags["Mail/Sent"] = r"\Sent"  # only the role-aware LIST reports it
    mock_imap(monkeypatch, server)
    row, _ = await setup(fake_store, "imap", "imap_password")
    for kind, extra in (("rename", {"new_name": "Neu"}), ("delete", {"deletes_mail": True})):
        assert refused(await confirm_card(row, kind, extra, "Mail", "Mail"), "folder_protected")
    # The last check before the command reads the listing the same way.
    backend = action_backends.ImapBackend(row)
    with pytest.raises(FolderProtectedError):
        await backend.rename_mailbox("Mail", "Neu")
    with pytest.raises(FolderProtectedError):
        await backend.delete_mailbox("Mail", deletes_mail=True)
    assert not server.renamed and not server.deleted
    assert {"Mail", "Mail/Sent"} <= server.boxes


@pytest.mark.parametrize("system_row_first", [True, False])
async def test_imap_confirm_of_a_mailbox_any_row_marks_as_a_system_mailbox_sends_nothing(
        store, fake_store, monkeypatch, system_row_first):
    server = FilingImapServer()
    server.boxes.add("Ablage")

    def listed_twice(*args):
        rows = [f'() "/" "{name}"'.encode() for name in sorted(server.boxes)]
        role = b'(\\HasNoChildren \\Archive) "/" "Ablage"'
        return "OK", [role, *rows] if system_row_first else [*rows, role]

    server.list = server._untagged_response = listed_twice
    mock_imap(monkeypatch, server)
    row, _ = await setup(fake_store, "imap", "imap_password")
    for kind, extra in (("rename", {"new_name": "Neu"}), ("delete", {"deletes_mail": True})):
        assert refused(await confirm_card(row, kind, extra, "Ablage", "Ablage"), "folder_protected")
    assert not server.renamed and not server.deleted and "Ablage" in server.boxes


def flat_rows(boxes):
    return [f'() NIL "{name}"'.encode() for name in sorted(boxes)]


def lowercase_flat_rows(boxes):
    # NIL is valid in any case. The checks after the command read these rows too.
    return [f'() nil "{name}"'.encode() for name in sorted(boxes)]


def literal_rows_with_extension_data(boxes):
    # Every name as a literal with extension data after it, in the shape imaplib hands over.
    rows = []
    for name in sorted(boxes):
        rows += [(f'(\\HasNoChildren) "/" {{{len(name)}}}'.encode(), name.encode()), b' ("CHILDINFO" ("SUBSCRIBED"))']
    return rows


def repeated_rows(boxes):
    return 2 * [f'() "/" "{name}"'.encode() for name in sorted(boxes)]


@pytest.mark.parametrize("rows", [flat_rows, lowercase_flat_rows, literal_rows_with_extension_data, repeated_rows])
async def test_imap_rename_and_delete_against_a_valid_unusual_listing_still_reach_the_provider(
        store, fake_store, monkeypatch, rows):
    server = FilingImapServer()
    server.boxes.update({"Alt", "Weg"})
    server.list = server._untagged_response = lambda *args: ("OK", rows(server.boxes))
    mock_imap(monkeypatch, server)
    row, ctx = await setup(fake_store, "imap", "imap_password")
    # New proposals resolve the mailbox by name, so a mailbox listed twice must still be one match.
    for action, name, args in (("rename", "Alt", {"new_name": "Neu"}), ("delete", "Weg", {"deletes_mail": True})):
        outcome = await execute_tool(f"propose_provider_destination_{action}", {"account_id": row.id, "name": name, **args}, ctx)
        assert outcome.proposal_message is not None, outcome.content
        confirmed = await proposals.confirm(outcome.proposal_message.id, selected_ids=[])
        assert proposals.proposal_view(confirmed).result.done == 1
    assert server.renamed == [("Alt", "Neu")] and server.deleted == ["Weg"]


async def test_imap_valid_unusual_answers_from_a_real_connection_keep_other_mailboxes_changeable(fake_store, fake_imap):
    # A real imaplib connection reads these lines, so the listing has the shape imaplib hands over:
    # literal names with extension data after them, NIL in lower case, and one mailbox in two rows.
    fake_imap(list_lines=[
        '(\\HasNoChildren) "/" {5}\r\nPlain ("CHILDINFO" ("SUBSCRIBED"))',
        r'(\HasChildren) "/" "Mail"',
        '(\\HasNoChildren \\Sent) "/" {9}\r\nMail/Sent ("CHILDINFO" ("SUBSCRIBED"))',
        r'(\HasNoChildren) nil "Flat"',
        r'(\HasNoChildren) "/" "Ablage"',
        r'(\HasNoChildren \Archive) "/" "Ablage"',
        r'(\HasNoChildren) "/" "Twice"',
        r'(\HasNoChildren) "/" "Twice"',
    ])
    row, _ = await setup(fake_store, "imap", "imap_password")
    folders = await action_backends.ImapBackend(row).list_folders(mutable_only=True)
    assert [folder.name for folder in folders] == ["Plain", "Flat", "Twice"]


# ---------------------------------------------------------------- Outlook (Graph)

def graph_folder(folder_id, name, children=0, hidden=False):
    return {"id": folder_id, "displayName": name, "childFolderCount": children, "isHidden": hidden}


# Top/Mid holds the well-known sent folder.
NESTED_TREE = {
    "/me/mailFolders": [graph_folder("top", "Top", 1), graph_folder("other", "Other"), graph_folder("inbox", "Inbox")],
    "/me/mailFolders/top/childFolders": [graph_folder("mid", "Mid", 1)],
    "/me/mailFolders/mid/childFolders": [graph_folder("sent", "Sent")],
}
# Top holds the hidden well-known sent folder and, next to it, a hidden ordinary folder.
HIDDEN_TREE = {
    "/me/mailFolders": [graph_folder("top", "Top", 2), graph_folder("other", "Other"),
                        graph_folder("cache", "Cache", 1, hidden=True), graph_folder("inbox", "Inbox")],
    "/me/mailFolders/top/childFolders": [
        graph_folder("sent", "Sent", hidden=True), graph_folder("intern", "Intern", hidden=True)],
    # Not hidden itself, but reached only through a hidden folder.
    "/me/mailFolders/cache/childFolders": [graph_folder("below", "Below")],
}
WELL_KNOWN = {"inbox": "inbox", "sentitems": "sent", "msgfolderroot": "root"}


def serve_graph(monkeypatch, tree, *, alias_parents=None, page_overrides=None, root_count=None):
    """A fake Graph: a folder tree by listing path and the well-known names in ``WELL_KNOWN``.

    It lists hidden folders only when asked for them, answers only the selected properties and
    accepts every change, so a test sees each one that gets through.
    """
    calls = GraphFake()
    parents = {item["id"]: path.split("/")[-2] if path.endswith("/childFolders") else "root"
               for path, items in tree.items() for item in items}
    parents.update(alias_parents or {})

    def handle(request):
        body = json.loads(request.content) if request.content else None
        calls.append((request.method, request.url.path, body))
        path = "/me/" + request.url.path.split("/me/")[-1]
        if request.method == "PATCH":
            return httpx.Response(200, json={"id": path.rsplit("/", 1)[-1]} | body)
        if request.method != "GET":
            return httpx.Response(204)
        page_key = path + request.url.params.get("$skiptoken", "")
        if page_overrides and page_key in page_overrides:
            return httpx.Response(200, json=page_overrides[page_key])
        if path == "/me/mailFolders" or path.endswith("/childFolders"):
            select = request.url.params["$select"].split(",")
            with_hidden = request.url.params.get("includeHiddenFolders") == "true"
            return httpx.Response(200, json={"value": [
                {key: value for key, value in item.items() if key in select}
                for item in tree.get(path, []) if with_hidden or not item["isHidden"]]})
        alias = path.rsplit("/", 1)[-1]
        uid = WELL_KNOWN.get(alias, alias)
        if alias not in WELL_KNOWN and uid not in parents:
            return httpx.Response(404)
        return httpx.Response(200, json={"id": uid, "parentFolderId": parents.get(uid),
                                        "childFolderCount": len(tree["/me/mailFolders"]) if root_count is None else root_count})

    client = httpx.AsyncClient
    monkeypatch.setattr(action_backends.httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(handle), **kw))
    monkeypatch.setattr(action_backends, "_headers", AsyncMock(return_value={}))
    return calls


def changes(calls):
    return [(method, path.rsplit("/", 1)[-1]) for method, path, _ in calls if method != "GET"]


async def test_graph_ancestors_of_a_well_known_folder_are_not_mutable(monkeypatch):
    serve_graph(monkeypatch, NESTED_TREE)
    assert [item.name for item in await graph_folders({}, mutable_only=True)] == ["Other"]
    # Reading and moving still list every folder.
    assert [item.name for item in await graph_folders({})] == ["Top", "Other", "Inbox", "Top/Mid", "Top/Mid/Sent"]


@pytest.mark.parametrize("suffix", ["", "/"])
async def test_graph_complete_paginated_listing_keeps_safe_folders_mutable(monkeypatch, suffix):
    root_path = "/me/mailFolders"
    folders = NESTED_TREE[root_path]
    serve_graph(monkeypatch, NESTED_TREE, page_overrides={
        root_path: {"value": folders[:1], "@odata.nextLink": f"{providers.GRAPH_API}{root_path}{suffix}?$skiptoken=next"},
        root_path + suffix + "next": {"value": folders[1:]},
    })
    assert [item.name for item in await graph_folders({}, mutable_only=True)] == ["Other"]


@BOTH_ACTIONS
@pytest.mark.parametrize("continuation,allowed", [
    ("/me/mailFolders('top%3D')/childFolders", True),
    ("/me/mailFolders/top=/childFolders", True),
    ("/me/mailFolders('other')/childFolders", False),
    ("/me/mailFolders('Top%3D')/childFolders", False),
    ("/me/mailFolders/top=/messages", False),
    ("/users/example/mailFolders('top%3D')/childFolders", False),
    ("/me/mailFolders", False),
])
async def test_graph_confirm_checks_the_collection_of_a_continuation(
        store, fake_store, monkeypatch, kind, extra, continuation, allowed):
    root_path = "/me/mailFolders"
    child_path = "/me/mailFolders/top=/childFolders"
    tree = {
        root_path: [graph_folder("top=", "Top", 2), graph_folder("inbox", "Inbox")],
        child_path: [graph_folder("sent", "Sent"), graph_folder("other", "Other")],
    }
    calls = serve_graph(monkeypatch, tree, page_overrides={
        child_path: {"value": tree[child_path][:1],
                     "@odata.nextLink": f"{providers.GRAPH_API}{continuation}?$skiptoken=next"},
        httpx.URL(continuation).path + "next": {"value": tree[child_path][1:]},
    })
    row, _ = await setup(fake_store, "microsoft", "oauth2")
    confirmed = await confirm_card(row, kind, extra, "Top/Other", "other")
    if allowed:
        assert proposals.proposal_view(confirmed).result.done == 1
        assert changes(calls) == [("PATCH" if kind == "rename" else "DELETE", "other")]
    else:
        assert confirmed.proposal_status == "failed"
        assert not changes(calls)


@pytest.mark.parametrize("alias_parents", [
    {"sent": "outside", "outside": None},
    {"sent": "outside", "outside": "mailbox-root", "root": "mailbox-root"},
])
async def test_graph_system_folder_outside_the_message_root_keeps_safe_folders_mutable(monkeypatch, alias_parents):
    tree = {"/me/mailFolders": [graph_folder("other", "Other"), graph_folder("inbox", "Inbox")]}
    calls = serve_graph(monkeypatch, tree, alias_parents=alias_parents)
    assert [item.name for item in await graph_folders({}, mutable_only=True)] == ["Other"]
    assert all(not path.endswith("/mailbox-root") for _, path, _ in calls)


@BOTH_ACTIONS
@pytest.mark.parametrize("problem", ["missing_count", "null_count", "string_count", "bool_count", "negative_count",
                                     "short_child_page", "short_root_page", "missing_value", "bad_next_link",
                                     "foreign_next_link", "repeated_next_link",
                                     "alias_parent", "missing_system_child", "missing_system_grandchild",
                                     "unreadable_system_ancestor", "cyclic_system_ancestors", "missing_root_branch",
                                     "listed_root_parent"])
async def test_graph_confirm_with_an_uncertain_listing_sends_nothing(store, fake_store, monkeypatch, kind, extra, problem):
    root_path = "/me/mailFolders"
    tree = {**NESTED_TREE, root_path: [item.copy() for item in NESTED_TREE[root_path]]}
    target = tree[root_path][1]
    pages = {}
    alias_parents = {}
    if problem == "missing_count":
        del target["childFolderCount"]
    elif problem in {"null_count", "string_count", "bool_count", "negative_count"}:
        target["childFolderCount"] = {
            "null_count": None, "string_count": "0", "bool_count": False, "negative_count": -1,
        }[problem]
    elif problem == "short_child_page":
        target["childFolderCount"] = 1
    elif problem == "short_root_page":
        tree[root_path].append(graph_folder("missing", "Missing"))
        pages[root_path] = {"value": tree[root_path][:-1]}
    elif problem == "missing_value":
        target["childFolderCount"] = 1
        pages["/me/mailFolders/other/childFolders"] = {}
    elif problem == "bad_next_link":
        pages[root_path] = {"value": tree[root_path], "@odata.nextLink": ""}
    elif problem == "foreign_next_link":
        pages[root_path] = {"value": tree[root_path][:1],
                            "@odata.nextLink": f"https://example.org/v1.0{root_path}?$skiptoken=next"}
        pages[root_path + "next"] = {"value": tree[root_path][1:]}
    elif problem == "repeated_next_link":
        continuation = f"{providers.GRAPH_API}{root_path}?$skiptoken=next"
        pages[root_path] = {"value": tree[root_path], "@odata.nextLink": continuation}
        pages[root_path + "next"] = {"value": [], "@odata.nextLink": continuation}
    elif problem in {"missing_system_child", "missing_system_grandchild", "unreadable_system_ancestor",
                     "cyclic_system_ancestors", "missing_root_branch", "listed_root_parent"}:
        tree[root_path][0]["childFolderCount"] = 0
        del tree["/me/mailFolders/top/childFolders"]
        del tree["/me/mailFolders/mid/childFolders"]
        alias_parents["sent"] = "other"
        if problem != "missing_system_child":
            alias_parents["sent"] = "unlisted"
            alias_parents.update({
                "missing_system_grandchild": {"unlisted": "other"},
                "unreadable_system_ancestor": {},
                "cyclic_system_ancestors": {"unlisted": "sent"},
                "missing_root_branch": {"unlisted": "root"},
                "listed_root_parent": {"unlisted": "other", "root": "other"},
            }[problem])
    else:
        alias_parents["sent"] = "other"

    calls = serve_graph(monkeypatch, tree, alias_parents=alias_parents, page_overrides=pages)
    row, _ = await setup(fake_store, "microsoft", "oauth2")
    confirmed = await confirm_card(row, kind, extra, "Other", "other")
    assert confirmed.proposal_status == "failed"
    assert calls and changes(calls) == []


@pytest.mark.parametrize("target,name", [("top", "Top"), ("mid", "Top/Mid")])
@BOTH_ACTIONS
async def test_graph_confirm_of_an_ancestor_of_a_well_known_folder_sends_nothing(
        store, fake_store, monkeypatch, target, name, kind, extra):
    calls = serve_graph(monkeypatch, NESTED_TREE)
    row, _ = await setup(fake_store, "microsoft", "oauth2")
    assert refused(await confirm_card(row, kind, extra, name, target), "folder_protected")
    assert calls and changes(calls) == []


async def test_graph_hidden_folders_protect_their_ancestors_and_are_never_offered(monkeypatch):
    serve_graph(monkeypatch, HIDDEN_TREE)
    # Top contains the hidden sent folder. Intern, Cache and Cache/Below are hidden ordinary
    # folders: they are listed to find such ancestors, never to be renamed or deleted.
    assert [item.name for item in await graph_folders({}, mutable_only=True)] == ["Other"]
    # Reading and moving never ask for hidden folders.
    assert [item.name for item in await graph_folders({})] == ["Top", "Other", "Inbox"]


@pytest.mark.parametrize("target,name,code", [
    ("top", "Top", "folder_protected"),
    ("intern", "Top/Intern", "destination_gone"),
    ("cache", "Cache", "destination_gone"),
    ("below", "Cache/Below", "destination_gone"),
])
@BOTH_ACTIONS
async def test_graph_confirm_of_a_hidden_folder_or_the_parent_of_a_hidden_system_folder_sends_nothing(
        store, fake_store, monkeypatch, target, name, code, kind, extra):
    calls = serve_graph(monkeypatch, HIDDEN_TREE)
    row, _ = await setup(fake_store, "microsoft", "oauth2")
    assert refused(await confirm_card(row, kind, extra, name, target), code)
    assert calls and changes(calls) == []


@pytest.mark.parametrize("tree,root_count", [
    (NESTED_TREE, 3),
    (HIDDEN_TREE, 4),
    ({**HIDDEN_TREE, "/me/mailFolders": [HIDDEN_TREE["/me/mailFolders"][0] | {"childFolderCount": 1},
                                        *HIDDEN_TREE["/me/mailFolders"][1:]]}, 3),
], ids=["nested", "hidden", "higher_listing_with_hidden"])
@pytest.mark.parametrize("kind,extra,method", [("rename", {"new_name": "Neu"}, "PATCH"), ("delete", {"deletes_mail": True}, "DELETE")])
async def test_graph_confirm_of_a_folder_without_a_system_folder_still_reaches_the_provider(
        store, fake_store, monkeypatch, tree, root_count, kind, extra, method):
    calls = serve_graph(monkeypatch, tree, root_count=root_count)
    row, _ = await setup(fake_store, "microsoft", "oauth2")
    confirmed = await confirm_card(row, kind, extra, "Other", "other")
    assert proposals.proposal_view(confirmed).result.done == 1
    assert changes(calls) == [(method, "other")]
