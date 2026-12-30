"""Renaming and deleting destinations: app folders/labels via confirmed chat cards, provider folders/labels via confirmed cards only."""

import imaplib
import json
import ssl
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from db.accessors import mail_job, mail_message
from db.models.mail_account import MailAccount
from db.models.mail_folder import MailFolder
from db.models.mail_message import MAX_FOLDER_KEY_BYTES, MailMessage
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.mail import action_backends, action_capabilities, agent, agent_tools, jobs, proposals, provider_destinations
from api.mail.agent_tools import TurnContext, execute_tool
from api.mail.provider_folders import imap_wire_name
from api.routers.api.v1.chat.proposals import router
from api.routers.api.v1.mail.accounts import list_provider_folders
from test_chat_proposals import store  # noqa: F401
from test_provider_destinations import GraphFake, ImapServer, mock_imap, setup

pytestmark = pytest.mark.anyio


# ---------------------------------------------------------------- provider: Gmail labels

@pytest.fixture
def gmail_rw_http(monkeypatch):
    calls = GraphFake()
    labels = [
        {"id": "INBOX", "name": "INBOX", "type": "system"},
        {"id": "Label_1", "name": "Bestehend", "type": "user"},
        {"id": "Label_2", "name": "Zweit", "type": "user"},
    ]
    calls.labels = labels

    def handle(request):
        calls.append((request.method, request.url.path, json.loads(request.content) if request.content else None))
        if request.method == "GET" and request.url.path.endswith("/labels"):
            return httpx.Response(200, json={"labels": labels})
        if request.method == "PATCH" and "/labels/" in request.url.path:
            label_id = request.url.path.rsplit("/", 1)[-1]
            body = json.loads(request.content)
            label = next((entry for entry in labels if entry["id"] == label_id), None)
            if label is None:
                return httpx.Response(404, json={"error": {"message": "not found"}})
            if any(entry["id"] != label_id and entry["name"].casefold() == body["name"].casefold() for entry in labels):
                return httpx.Response(409, json={"error": {"message": "label already exists"}})
            label["name"] = body["name"]
            return httpx.Response(200, json=label)
        if request.method == "DELETE" and "/labels/" in request.url.path:
            label_id = request.url.path.rsplit("/", 1)[-1]
            label = next((entry for entry in labels if entry["id"] == label_id), None)
            if label is None:
                return httpx.Response(404, json={"error": {"message": "not found"}})
            labels.remove(label)
            return httpx.Response(200, json={})
        return httpx.Response(404)

    client = httpx.AsyncClient
    monkeypatch.setattr(action_backends.httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(handle), **kw))
    monkeypatch.setattr(action_backends, "_headers", AsyncMock(return_value={}))
    return calls


async def test_gmail_label_rename_via_confirmed_card_only(store, fake_store, gmail_rw_http):
    row, ctx = await setup(fake_store, "google", "oauth2")
    outcome = await execute_tool("propose_provider_destination_rename",
                                 {"account_id": row.id, "name": "bestehend", "new_name": "Neu", "reason": "Umbenennen"}, ctx)
    card = outcome.proposal_message
    assert card is not None
    proposal = proposals.proposal_view(card)
    assert proposal.kind == "provider_destination_rename"
    # The name resolves case-insensitively; the card carries the live name and the provider id.
    assert proposal.provider_destination == provider_destinations.ProviderDestination(
        account_id=row.id, name="Bestehend", kind="label", id="Label_1", action="rename", new_name="Neu")
    assert not any(call[0] == "PATCH" for call in gmail_rw_http)
    confirmed = await proposals.confirm(card.id, selected_ids=[])
    result = proposals.proposal_view(confirmed).result
    assert result.done == 1 and not result.failed
    patches = [call for call in gmail_rw_http if call[0] == "PATCH"]
    assert len(patches) == 1 and patches[0][1].endswith("/labels/Label_1") and patches[0][2] == {"name": "Neu"}
    # The card keeps the original name; the new name rides in new_name.
    destination = proposals.proposal_view(confirmed).provider_destination
    assert (destination.name, destination.new_name, destination.id) == ("Bestehend", "Neu", "Label_1")
    assert {entry["name"] for entry in gmail_rw_http.labels} == {"INBOX", "Neu", "Zweit"}


async def test_gmail_rename_to_taken_system_or_same_name_is_refused_before_a_card(store, fake_store, gmail_rw_http):
    row, ctx = await setup(fake_store, "google", "oauth2")
    outcome = await execute_tool("propose_provider_destination_rename",
                                 {"account_id": row.id, "name": "Bestehend", "new_name": "zweit"}, ctx)
    assert json.loads(outcome.content) == {"error": "provider_destination_exists", "name": "zweit"}
    outcome = await execute_tool("propose_provider_destination_rename",
                                 {"account_id": row.id, "name": "Bestehend", "new_name": "inbox"}, ctx)
    assert json.loads(outcome.content)["error"] == "provider_destination_exists"
    outcome = await execute_tool("propose_provider_destination_rename",
                                 {"account_id": row.id, "name": "Bestehend", "new_name": "BESTEHEND"}, ctx)
    assert json.loads(outcome.content)["error"] == "destination_invalid"
    assert outcome.proposal_message is None
    assert not any(call[0] == "PATCH" for call in gmail_rw_http)


async def test_gmail_label_delete_keeps_the_mail(store, fake_store, gmail_rw_http):
    row, ctx = await setup(fake_store, "google", "oauth2")
    outcome = await execute_tool("propose_provider_destination_delete",
                                 {"account_id": row.id, "name": "Bestehend", "reason": "Weg damit"}, ctx)
    card = outcome.proposal_message
    proposal = proposals.proposal_view(card)
    # A label delete keeps the mail, so the card is not irreversible.
    assert not proposal.irreversible
    assert proposal.provider_destination.action == "delete" and not proposal.provider_destination.deletes_mail
    assert proposal.provider_destination.id == "Label_1"
    confirmed = await proposals.confirm(card.id, selected_ids=[])
    result = proposals.proposal_view(confirmed).result
    assert result.done == 1 and not result.failed
    deletes = [call for call in gmail_rw_http if call[0] == "DELETE"]
    assert len(deletes) == 1 and deletes[0][1].endswith("/labels/Label_1")
    # Deleting a label never touches messages: Gmail keeps the mail.
    assert not any("/messages/" in call[1] for call in gmail_rw_http)
    assert proposals.proposal_view(confirmed).provider_destination.id is None
    assert {entry["name"] for entry in gmail_rw_http.labels} == {"INBOX", "Zweit"}


async def test_gmail_label_delete_cannot_claim_to_delete_mail(store, fake_store, gmail_rw_http):
    row, ctx = await setup(fake_store, "google", "oauth2")
    outcome = await execute_tool("propose_provider_destination_delete",
                                 {"account_id": row.id, "name": "Bestehend", "deletes_mail": True}, ctx)
    assert json.loads(outcome.content)["error"] == "destination_invalid"
    assert outcome.proposal_message is None
    assert not any(call[0] == "DELETE" for call in gmail_rw_http)


async def test_gmail_destination_gone_at_confirm_is_reported(store, fake_store, gmail_rw_http):
    row, _ = await setup(fake_store, "google", "oauth2")
    rename_card = await proposals.create_proposal("chat", proposals.Proposal(
        kind="provider_destination_rename", reason="Umbenennen", items=[],
        provider_destination=provider_destinations.ProviderDestination(
            account_id=row.id, name="Verschollen", kind="label", id="Label_gone", action="rename", new_name="Neu")))
    confirmed = await proposals.confirm(rename_card.id, selected_ids=[])
    assert proposals.proposal_view(confirmed).result.failed[0].code == "destination_gone"
    delete_card = await proposals.create_proposal("chat", proposals.Proposal(
        kind="provider_destination_delete", reason="Weg", items=[],
        provider_destination=provider_destinations.ProviderDestination(
            account_id=row.id, name="Verschollen", kind="label", id="Label_gone", action="delete")))
    confirmed = await proposals.confirm(delete_card.id, selected_ids=[])
    assert proposals.proposal_view(confirmed).result.failed[0].code == "destination_gone"
    assert {entry["name"] for entry in gmail_rw_http.labels} == {"INBOX", "Bestehend", "Zweit"}


# ---------------------------------------------------------------- provider: Graph folders

@pytest.fixture
def graph_rw_http(monkeypatch):
    calls = GraphFake()
    calls.aliases = {"inbox": "inbox", "msgfolderroot": "root"}
    folders = [
        {"id": "inbox", "displayName": "Posteingang", "childFolderCount": 0, "totalItemCount": 7},
        {"id": "f1", "displayName": "Bestehend", "childFolderCount": 0, "totalItemCount": 0},
        {"id": "f2", "displayName": "Voll", "childFolderCount": 0, "totalItemCount": 5},
    ]
    calls.folders = folders

    def children(parent_id):
        return [entry for entry in folders if entry.get("parentFolderId", "root") == parent_id]

    def handle(request):
        calls.append((request.method, request.url.path, json.loads(request.content) if request.content else None))
        path = "/me/" + request.url.path.split("/me/")[-1]
        if request.method == "GET" and path == "/me/mailFolders":
            return httpx.Response(200, json={"value": children("root")})
        if request.method == "GET" and path.endswith("/childFolders"):
            return httpx.Response(200, json={"value": children(path.split("/")[-2])})
        if request.method == "GET" and path.startswith("/me/mailFolders/"):
            folder_id = path.rsplit("/", 1)[-1]
            folder = next((entry for entry in folders if entry["id"] == folder_id), None)
            if "totalItemCount" in request.url.params.get("$select", ""):
                if folder is not None and getattr(calls, "gone_during_count", False):
                    folders.remove(folder)
                    return httpx.Response(404)
                if folder is None:
                    return httpx.Response(404)
                if getattr(calls, "incomplete_counts", False):
                    # An incomplete answer states no count; it must not read as zero.
                    return httpx.Response(200, json={})
                return httpx.Response(200, json={"totalItemCount": folder.get("totalItemCount", 0),
                                                  "childFolderCount": folder.get("childFolderCount", 0)})
            if folder_id not in calls.aliases:
                if request.url.params.get("$select") == "id" and getattr(calls, "lookups_unavailable", False):
                    return httpx.Response(503)
                return httpx.Response(200, json=folder) if folder is not None else httpx.Response(404)
            return httpx.Response(200, json={"id": calls.aliases[folder_id], "parentFolderId": calls.aliases["msgfolderroot"],
                                            "childFolderCount": len(children("root"))})
        if request.method == "PATCH" and path.startswith("/me/mailFolders/"):
            folder_id = path.rsplit("/", 1)[-1]
            body = json.loads(request.content)
            folder = next((entry for entry in folders if entry["id"] == folder_id), None)
            if folder is None:
                return httpx.Response(404, json={"error": {"message": "not found"}})
            if collision := getattr(calls, "patch_collision", None):
                folders.append(collision)
            siblings = children(folder.get("parentFolderId", "root"))
            if any(entry["id"] != folder_id and entry["displayName"].casefold() == body["displayName"].casefold()
                   for entry in siblings):
                return httpx.Response(getattr(calls, "conflict_status", 409), json={"error": {"code": "NameInUse"}})
            folder["displayName"] = body["displayName"]
            return httpx.Response(200, json=folder)
        if request.method == "DELETE" and path.startswith("/me/mailFolders/"):
            folder_id = path.rsplit("/", 1)[-1]
            folder = next((entry for entry in folders if entry["id"] == folder_id), None)
            if folder is None:
                return httpx.Response(404, json={"error": {"message": "not found"}})
            if getattr(calls, "delete_refused", False):
                raise httpx.ReadTimeout("Delete unconfirmed", request=request)
            if status := getattr(calls, "delete_status", None):
                return httpx.Response(status)
            if moved := getattr(calls, "move_before_delete", None):
                moved["parentFolderId"] = "root"
            pending = [folder]
            while pending:
                removed = pending.pop()
                pending.extend(children(removed["id"]))
                folders.remove(removed)
            if getattr(calls, "already_gone", False):
                return httpx.Response(404)
            if getattr(calls, "reply_lost", False):
                raise httpx.ReadTimeout("Delete unconfirmed", request=request)
            return httpx.Response(204)
        return httpx.Response(404)

    client = httpx.AsyncClient
    monkeypatch.setattr(action_backends.httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(handle), **kw))
    monkeypatch.setattr(action_backends, "_headers", AsyncMock(return_value={}))
    return calls


async def test_graph_system_folders_are_excluded_by_live_id_only(store, fake_store, graph_rw_http):
    row, ctx = await setup(fake_store, "microsoft", "oauth2")
    for index, alias in enumerate((
        "archive", "clutter", "conflicts", "conversationhistory", "deleteditems", "drafts", "junkemail",
        "localfailures", "msgfolderroot", "outbox", "recoverableitemsdeletions", "scheduled", "searchfolders",
        "sentitems", "serverfailures", "syncissues",
    )):
        graph_rw_http.aliases[alias] = f"id-{index}"
        if alias != "msgfolderroot":
            graph_rw_http.folders.append({"id": f"id-{index}", "displayName": f"Folder {index}", "childFolderCount": 0})
    graph_rw_http.folders.append({"id": "custom", "displayName": "Sent Items", "childFolderCount": 0})
    assert {folder.id for folder in await provider_destinations.live_destinations(row)} == {"f1", "f2", "custom"}
    for action, args in (("rename", {"new_name": "Neu"}), ("delete", {"deletes_mail": True})):
        outcome = await execute_tool(f"propose_provider_destination_{action}",
                                     {"account_id": row.id, "name": "Folder 9", **args}, ctx)
        assert outcome.proposal_message is None
        assert json.loads(outcome.content)["error"] == "folder_protected"
    assert all(method == "GET" for method, *_ in graph_rw_http)


@pytest.mark.parametrize("action,args", [("rename", {"new_name": "Neu"}), ("delete", {"deletes_mail": True})])
async def test_graph_confirm_rechecks_system_id_before_writing(store, fake_store, graph_rw_http, action, args):
    row, ctx = await setup(fake_store, "microsoft", "oauth2")
    outcome = await execute_tool(f"propose_provider_destination_{action}",
                                 {"account_id": row.id, "name": "Bestehend", **args}, ctx)
    graph_rw_http.aliases["sentitems"] = "f1"
    confirmed = await proposals.confirm(outcome.proposal_message.id, selected_ids=[])
    assert confirmed.proposal_status == "failed"
    assert proposals.proposal_view(confirmed).result.failed[0].code == "folder_protected"
    assert all(method == "GET" for method, *_ in graph_rw_http)


async def test_graph_invalid_system_id_stops_confirmation(store, fake_store, graph_rw_http):
    row, ctx = await setup(fake_store, "microsoft", "oauth2")
    outcome = await execute_tool("propose_provider_destination_delete", {"account_id": row.id, "name": "Bestehend"}, ctx)
    graph_rw_http.aliases["drafts"] = None
    confirmed = await proposals.confirm(outcome.proposal_message.id, selected_ids=[])
    assert proposals.proposal_view(confirmed).result.failed[0].code == "provider_failed"
    assert all(method == "GET" for method, *_ in graph_rw_http)


async def test_graph_folder_rename_via_confirmed_card(store, fake_store, graph_rw_http):
    row, ctx = await setup(fake_store, "microsoft", "oauth2")
    outcome = await execute_tool("propose_provider_destination_rename",
                                 {"account_id": row.id, "name": "Bestehend", "new_name": "Neu", "reason": "Umbenennen"}, ctx)
    card = outcome.proposal_message
    proposal = proposals.proposal_view(card)
    # Special folders (the inbox) are never offered; only plain folders resolve.
    assert proposal.provider_destination == provider_destinations.ProviderDestination(
        account_id=row.id, name="Bestehend", kind="folder", id="f1", action="rename", new_name="Neu")
    assert not any(call[0] == "PATCH" for call in graph_rw_http)
    confirmed = await proposals.confirm(card.id, selected_ids=[])
    assert proposals.proposal_view(confirmed).result.done == 1
    patches = [call for call in graph_rw_http if call[0] == "PATCH"]
    assert len(patches) == 1 and patches[0][1].endswith("/me/mailFolders/f1") and patches[0][2] == {"displayName": "Neu"}
    destination = proposals.proposal_view(confirmed).provider_destination
    assert (destination.name, destination.new_name, destination.id) == ("Bestehend", "Neu", "f1")


async def test_graph_rename_to_taken_name_is_refused_before_a_card(store, fake_store, graph_rw_http):
    row, ctx = await setup(fake_store, "microsoft", "oauth2")
    outcome = await execute_tool("propose_provider_destination_rename",
                                 {"account_id": row.id, "name": "Bestehend", "new_name": "VOLL"}, ctx)
    assert json.loads(outcome.content) == {"error": "provider_destination_exists", "name": "VOLL"}
    assert outcome.proposal_message is None
    assert not any(call[0] == "PATCH" for call in graph_rw_http)


@pytest.mark.parametrize("new_name", ["TAKEN", "CURRENT", "Voll"])
async def test_graph_nested_rename_checks_only_siblings(store, fake_store, graph_rw_http, new_name):
    row, ctx = await setup(fake_store, "microsoft", "oauth2")
    graph_rw_http.folders[1]["childFolderCount"] = 2
    graph_rw_http.folders.extend([
        {"id": "child", "displayName": "Current", "parentFolderId": "f1", "childFolderCount": 0},
        {"id": "x" * MAX_FOLDER_KEY_BYTES, "displayName": "Taken", "parentFolderId": "f1", "childFolderCount": 0},
    ])
    outcome = await execute_tool("propose_provider_destination_rename", {
        "account_id": row.id, "name": "Bestehend/Current", "new_name": new_name, "reason": "Rename",
    }, ctx)
    if new_name == "Voll":
        confirmed = await proposals.confirm(outcome.proposal_message.id, selected_ids=[])
        assert proposals.proposal_view(confirmed).result.done == 1
    else:
        assert json.loads(outcome.content)["error"] == "provider_destination_exists"
        assert outcome.proposal_message is None
        assert not any(method == "PATCH" for method, *_ in graph_rw_http)


@pytest.mark.parametrize("status", [400, 409])
async def test_graph_rename_conflict_uses_complete_inventory_after_patch(store, fake_store, graph_rw_http, status):
    row, ctx = await setup(fake_store, "microsoft", "oauth2")
    graph_rw_http.folders[1]["childFolderCount"] = 1
    graph_rw_http.folders.append(
        {"id": "child", "displayName": "Current", "parentFolderId": "f1", "childFolderCount": 0})
    graph_rw_http.patch_collision = {
        "id": "x" * MAX_FOLDER_KEY_BYTES, "displayName": "Taken", "parentFolderId": "f1", "childFolderCount": 0,
    }
    graph_rw_http.conflict_status = status
    outcome = await execute_tool("propose_provider_destination_rename", {
        "account_id": row.id, "name": "Bestehend/Current", "new_name": "TAKEN", "reason": "Rename",
    }, ctx)
    confirmed = await proposals.confirm(outcome.proposal_message.id, selected_ids=[])
    assert proposals.proposal_view(confirmed).result.failed[0].code == "destination_exists"
    assert sum(method == "PATCH" for method, *_ in graph_rw_http) == 1


async def test_graph_empty_folder_delete_via_confirmed_card(store, fake_store, graph_rw_http):
    row, ctx = await setup(fake_store, "microsoft", "oauth2")
    fake_store.messages["stale"] = MailMessage(id="stale", account_id=row.id, folder="PROVIDER:f1", provider_uid="1")
    outcome = await execute_tool("propose_provider_destination_delete",
                                 {"account_id": row.id, "name": "Bestehend", "reason": "Weg"}, ctx)
    card = outcome.proposal_message
    proposal = proposals.proposal_view(card)
    # An empty folder holds no mail, so deleting it is not irreversible.
    assert not proposal.irreversible and proposal.provider_destination.action == "delete"
    assert not any(call[0] == "DELETE" for call in graph_rw_http)
    confirmed = await proposals.confirm(card.id, selected_ids=[])
    assert proposals.proposal_view(confirmed).result.done == 1
    deletes = [call for call in graph_rw_http if call[0] == "DELETE"]
    assert len(deletes) == 1 and deletes[0][1].endswith("/me/mailFolders/f1")
    # Resolve system IDs once at proposal and once again at confirmation.
    assert sum(path.endswith("/mailFolders/drafts") for _, path, _ in graph_rw_http) == 2
    assert proposals.proposal_view(confirmed).provider_destination.id is None
    assert {folder["displayName"] for folder in graph_rw_http.folders} == {"Posteingang", "Voll"}
    assert "stale" not in fake_store.messages
    assert {folder.key for folder in await list_provider_folders(row.id)} == {"PROVIDER:f2"}


@pytest.mark.parametrize("failure", [None, "already_gone", "lost_reply", "lookup_unavailable", "local_cleanup"])
async def test_graph_parent_delete_retires_only_its_subtree(store, fake_store, graph_rw_http, monkeypatch, failure):
    row, ctx = await setup(fake_store, "microsoft", "oauth2")
    graph_rw_http.folders[1]["childFolderCount"] = 1
    long_id = "x" * MAX_FOLDER_KEY_BYTES
    graph_rw_http.folders.extend([
        {"id": "child", "displayName": "April", "parentFolderId": "f1", "childFolderCount": 1, "isHidden": True},
        {"id": long_id, "displayName": "Week", "parentFolderId": "child", "childFolderCount": 0},
        {"id": "other", "displayName": "Bestehend/April", "childFolderCount": 0},
    ])
    for folder_id in ("f1", "child", long_id, "other"):
        fake_store.messages[folder_id] = MailMessage(
            id=folder_id, account_id=row.id, folder=f"PROVIDER:{folder_id}", provider_uid="1")
    fake_store.messages["other-account"] = MailMessage(
        id="other-account", account_id="second-account", folder="PROVIDER:child", provider_uid="1")
    fake_store.messages["no-proof"] = MailMessage(
        id="no-proof", account_id=row.id, folder="PROVIDER:missing", provider_uid="1")

    outcome = await execute_tool("propose_provider_destination_delete", {
        "account_id": row.id, "name": "Bestehend", "deletes_mail": True,
    }, ctx)
    graph_rw_http.already_gone = failure == "already_gone"
    graph_rw_http.reply_lost = failure in ("lost_reply", "lookup_unavailable")
    graph_rw_http.lookups_unavailable = failure == "lookup_unavailable"
    with monkeypatch.context() as patch:
        if failure == "local_cleanup":
            patch.setattr(mail_message, "delete_folder", AsyncMock(side_effect=RuntimeError("index unavailable")))
        confirmed = await proposals.confirm(outcome.proposal_message.id, selected_ids=[])
    result = proposals.proposal_view(confirmed).result
    if failure in ("lookup_unavailable", "local_cleanup"):
        assert (result.done, result.failed[0].code) == (
            (0, "interrupted") if failure == "lookup_unavailable" else (1, "folder_cleanup_pending"))
        assert {"f1", "child", long_id} <= fake_store.messages.keys()
        job, = fake_store.jobs.values()
        # A failed recovery read neither deletes rows nor dispatches the provider action.
        graph_rw_http.lookups_unavailable = True
        assert await jobs.run_once(job.run_after)
        assert job.status == "queued" and job.attempts == 1
        assert job.last_error == "folder_delete_cleanup_failed"
        assert {"f1", "child", long_id} <= fake_store.messages.keys()
        graph_rw_http.lookups_unavailable = False
        assert await jobs.run_once(job.run_after)
        assert job.status == "done"
        assert await mail_message.delete_folder(
            row.id, ["PROVIDER:f1", "PROVIDER:child", f"PROVIDER:{long_id}"], provider_deleted=True) == 0
    else:
        assert result.done == 1
    assert sum(method == "DELETE" for method, *_ in graph_rw_http) == 1
    assert set(fake_store.messages) == {"other", "other-account", "no-proof"}
    assert {folder.key for folder in await list_provider_folders(row.id)} == {
        "PROVIDER:f2", "PROVIDER:other", "PROVIDER:missing",
    }


async def test_graph_delete_keeps_a_child_moved_out_of_the_subtree(store, fake_store, graph_rw_http):
    row, ctx = await setup(fake_store, "microsoft", "oauth2")
    graph_rw_http.folders[1]["childFolderCount"] = 1
    child = {"id": "child", "displayName": "April", "parentFolderId": "f1", "childFolderCount": 0}
    graph_rw_http.folders.append(child)
    graph_rw_http.move_before_delete = child
    fake_store.messages["kept"] = MailMessage(id="kept", account_id=row.id, folder="PROVIDER:child", provider_uid="1")
    outcome = await execute_tool("propose_provider_destination_delete", {
        "account_id": row.id, "name": "Bestehend", "deletes_mail": True,
    }, ctx)
    confirmed = await proposals.confirm(outcome.proposal_message.id, selected_ids=[])
    assert proposals.proposal_view(confirmed).result.done == 1
    assert "kept" in fake_store.messages
    assert {folder.key for folder in await list_provider_folders(row.id)} == {"PROVIDER:f2", "PROVIDER:child"}


@pytest.mark.parametrize("later_absent", [True, False])
async def test_graph_lost_reply_retries_when_the_folder_still_exists(store, fake_store, graph_rw_http, later_absent):
    row, ctx = await setup(fake_store, "microsoft", "oauth2")
    fake_store.messages["stale"] = MailMessage(id="stale", account_id=row.id, folder="PROVIDER:f1", provider_uid="1")
    outcome = await execute_tool("propose_provider_destination_delete", {"account_id": row.id, "name": "Bestehend"}, ctx)
    graph_rw_http.delete_refused = True

    confirmed = await proposals.confirm(outcome.proposal_message.id, selected_ids=[])
    assert proposals.proposal_view(confirmed).result.failed[0].code == "interrupted"
    # A same-ID rename would hide it from name-based verification, but it is still live.
    graph_rw_http.folders[1]["displayName"] = "April"
    job, = fake_store.jobs.values()
    assert await jobs.run_once(job.run_after)
    assert job.status == "queued" and job.last_error == "folder_delete_unconfirmed"
    assert "stale" in fake_store.messages
    if later_absent:
        del graph_rw_http.folders[1]
        assert await jobs.run_once(job.run_after)
        assert job.status == "done" and "stale" not in fake_store.messages
    else:
        assert await jobs.run_once(job.run_after)
        assert job.status == "queued" and "stale" in fake_store.messages
        assert await jobs.run_once(job.run_after)
        assert job.status == "failed" and job.last_error == "folder_delete_unconfirmed"
        assert "stale" in fake_store.messages
        assert not await jobs.run_once(job.run_after + timedelta(days=1))
    assert sum(method == "DELETE" for method, *_ in graph_rw_http) == 1


@pytest.mark.parametrize("status,job_status,code", [
    (403, "cancelled", "provider_failed"),
    (408, "queued", "interrupted"),
])
async def test_graph_delete_response_controls_cleanup(store, fake_store, graph_rw_http, status, job_status, code):
    row, ctx = await setup(fake_store, "microsoft", "oauth2")
    fake_store.messages["kept"] = MailMessage(id="kept", account_id=row.id, folder="PROVIDER:f1", provider_uid="1")
    outcome = await execute_tool("propose_provider_destination_delete", {"account_id": row.id, "name": "Bestehend"}, ctx)
    graph_rw_http.delete_status = status

    confirmed = await proposals.confirm(outcome.proposal_message.id, selected_ids=[])
    assert proposals.proposal_view(confirmed).result.failed[0].code == code
    job, = fake_store.jobs.values()
    assert job.status == job_status
    if job_status == "cancelled":
        assert not await jobs.run_once(job.run_after)
    assert "kept" in fake_store.messages
    assert sum(method == "DELETE" for method, *_ in graph_rw_http) == 1


async def test_graph_folder_gone_during_emptiness_check_completes_cleanup(store, fake_store, graph_rw_http):
    row, ctx = await setup(fake_store, "microsoft", "oauth2")
    fake_store.messages["stale"] = MailMessage(id="stale", account_id=row.id, folder="PROVIDER:f1", provider_uid="1")
    outcome = await execute_tool("propose_provider_destination_delete", {"account_id": row.id, "name": "Bestehend"}, ctx)
    graph_rw_http.gone_during_count = True

    confirmed = await proposals.confirm(outcome.proposal_message.id, selected_ids=[])
    assert proposals.proposal_view(confirmed).result.done == 1
    assert "stale" not in fake_store.messages
    assert all(method != "DELETE" for method, *_ in graph_rw_http)


async def test_graph_does_not_dispatch_without_a_cleanup_record(store, fake_store, graph_rw_http, monkeypatch):
    row, ctx = await setup(fake_store, "microsoft", "oauth2")
    outcome = await execute_tool("propose_provider_destination_delete", {"account_id": row.id, "name": "Bestehend"}, ctx)
    monkeypatch.setattr(mail_job, "enqueue", AsyncMock(side_effect=RuntimeError("index unavailable")))
    confirmed = await proposals.confirm(outcome.proposal_message.id, selected_ids=[])
    assert confirmed.proposal_status == "failed"
    assert all(method != "DELETE" for method, *_ in graph_rw_http)


async def test_graph_non_empty_folder_delete_is_refused_unless_the_card_states_mail_deletion(store, fake_store, graph_rw_http):
    row, ctx = await setup(fake_store, "microsoft", "oauth2")
    # At propose time the tool already refuses: the folder still holds mail.
    outcome = await execute_tool("propose_provider_destination_delete",
                                 {"account_id": row.id, "name": "Voll", "reason": "Weg"}, ctx)
    assert json.loads(outcome.content)["error"] == "folder_not_empty"
    assert outcome.proposal_message is None
    # A stored card that does not state the mail deletion is refused at confirm, without a DELETE.
    card = await proposals.create_proposal("chat", proposals.Proposal(
        kind="provider_destination_delete", reason="Weg", items=[],
        provider_destination=provider_destinations.ProviderDestination(
            account_id=row.id, name="Voll", kind="folder", id="f2", action="delete")))
    confirmed = await proposals.confirm(card.id, selected_ids=[])
    result = proposals.proposal_view(confirmed).result
    assert not result.done and result.failed[0].code == "folder_not_empty"
    assert not any(call[0] == "DELETE" for call in graph_rw_http)
    # The card that states the mail is deleted may proceed and is irreversible.
    outcome = await execute_tool("propose_provider_destination_delete",
                                 {"account_id": row.id, "name": "Voll", "deletes_mail": True, "reason": "Weg"}, ctx)
    card = outcome.proposal_message
    proposal = proposals.proposal_view(card)
    assert proposal.irreversible and proposal.provider_destination.deletes_mail
    confirmed = await proposals.confirm(card.id, selected_ids=[])
    assert proposals.proposal_view(confirmed).result.done == 1
    assert len([call for call in graph_rw_http if call[0] == "DELETE"]) == 1


async def test_graph_rename_of_a_folder_gone_at_confirm_is_reported(store, fake_store, graph_rw_http):
    row, _ = await setup(fake_store, "microsoft", "oauth2")
    card = await proposals.create_proposal("chat", proposals.Proposal(
        kind="provider_destination_rename", reason="Umbenennen", items=[],
        provider_destination=provider_destinations.ProviderDestination(
            account_id=row.id, name="Verschollen", kind="folder", id="f-gone", action="rename", new_name="Neu")))
    confirmed = await proposals.confirm(card.id, selected_ids=[])
    assert proposals.proposal_view(confirmed).result.failed[0].code == "destination_gone"
    assert not any(call[0] == "PATCH" for call in graph_rw_http)


async def test_graph_confirmed_id_gone_never_falls_back_to_a_same_named_folder(store, fake_store, graph_rw_http):
    """The original id and name must both match; another folder with the stored name is not the card's folder."""
    row, _ = await setup(fake_store, "microsoft", "oauth2")
    # f2 is gone at the provider, but a different folder now carries its name.
    graph_rw_http.folders[:] = [folder for folder in graph_rw_http.folders if folder["id"] != "f2"] + [
        {"id": "f9", "displayName": "Voll", "childFolderCount": 0, "totalItemCount": 0}]
    delete_card = await proposals.create_proposal("chat", proposals.Proposal(
        kind="provider_destination_delete", reason="Weg", items=[],
        provider_destination=provider_destinations.ProviderDestination(
            account_id=row.id, name="Voll", kind="folder", id="f2", action="delete")))
    confirmed = await proposals.confirm(delete_card.id, selected_ids=[])
    assert proposals.proposal_view(confirmed).result.failed[0].code == "destination_gone"
    assert not any(call[0] == "DELETE" for call in graph_rw_http)
    assert any(folder["id"] == "f9" for folder in graph_rw_http.folders)
    rename_card = await proposals.create_proposal("chat", proposals.Proposal(
        kind="provider_destination_rename", reason="Umbenennen", items=[],
        provider_destination=provider_destinations.ProviderDestination(
            account_id=row.id, name="Voll", kind="folder", id="f2", action="rename", new_name="Neu")))
    confirmed = await proposals.confirm(rename_card.id, selected_ids=[])
    assert proposals.proposal_view(confirmed).result.failed[0].code == "destination_gone"
    assert not any(call[0] == "PATCH" for call in graph_rw_http)
    assert next(folder for folder in graph_rw_http.folders if folder["id"] == "f9")["displayName"] == "Voll"


async def test_graph_delete_refused_when_the_count_answer_is_incomplete(store, fake_store, graph_rw_http):
    """An answer without counts does not establish emptiness: no card, no DELETE."""
    row, ctx = await setup(fake_store, "microsoft", "oauth2")
    graph_rw_http.incomplete_counts = True
    outcome = await execute_tool("propose_provider_destination_delete",
                                 {"account_id": row.id, "name": "Bestehend", "reason": "Weg"}, ctx)
    assert json.loads(outcome.content)["error"] == "folder_not_empty"
    assert outcome.proposal_message is None
    card = await proposals.create_proposal("chat", proposals.Proposal(
        kind="provider_destination_delete", reason="Weg", items=[],
        provider_destination=provider_destinations.ProviderDestination(
            account_id=row.id, name="Bestehend", kind="folder", id="f1", action="delete")))
    confirmed = await proposals.confirm(card.id, selected_ids=[])
    assert proposals.proposal_view(confirmed).result.failed[0].code == "folder_not_empty"
    assert not any(call[0] == "DELETE" for call in graph_rw_http)
    assert any(folder["id"] == "f1" for folder in graph_rw_http.folders)


# ---------------------------------------------------------------- provider: IMAP mailboxes

class FilingImapServer(ImapServer):
    """Adds RENAME, DELETE and a readonly SELECT EXISTS count to the fake server."""

    def __init__(self, delimiter="/"):
        super().__init__(delimiter)
        self.counts = {}
        self.renamed = []
        self.deleted = []
        self.flags = {}
        self.role_flags = {}

    def capability(self):
        return "OK", [b" ".join(self.capabilities)]

    def _simple_command(self, command, *arguments):
        return "OK", []

    def _untagged_response(self, status, data, command):
        # Role-aware LIST: only here the server reports the flags in ``role_flags``.
        rows = []
        for name in sorted(self.boxes):
            flags = f'{self.flags.get(name, "")} {self.role_flags.get(name, "")}'.strip()
            rows.append(f'({flags}) "{self.delimiter}" "{name}"'.encode())
        return "OK", rows

    def list(self, *args):
        return "OK", [f'({self.flags.get(name, "")}) "{self.delimiter}" "{name}"'.encode() for name in sorted(self.boxes)]

    def select(self, name, readonly=False):
        wire = name.strip('"')
        return "OK", [str(self.counts.get(wire, 0)).encode()]

    def rename(self, old, new):
        old_wire, new_wire = old.strip('"'), new.strip('"')
        self.renamed.append((old_wire, new_wire))
        if new_wire in self.boxes:
            return "NO", [b"Mailbox already exists"]
        if old_wire not in self.boxes:
            return "NO", [b"Mailbox does not exist"]
        self.boxes.discard(old_wire)
        self.boxes.add(new_wire)
        return "OK", []

    def delete(self, name):
        wire = name.strip('"')
        self.deleted.append(wire)
        if wire not in self.boxes:
            return "NO", [b"Mailbox does not exist"]
        self.boxes.discard(wire)
        return "OK", []


@pytest.mark.parametrize("reply,listing_fails", [("NO", False), ("BAD", True), ("NOPERM", True), ("NO", True)])
async def test_imap_delete_refusal_uses_listing_for_no(store, fake_store, monkeypatch, reply, listing_fails):
    class RefusingServer(FilingImapServer):
        def list(self, *args):
            if self.deleted and listing_fails:
                raise TimeoutError("Listing unavailable")
            return super().list(*args)

        def delete(self, name):
            self.deleted.append(name.strip('"'))
            if reply == "BAD":
                raise imaplib.IMAP4.error("DELETE command error: BAD")
            if reply == "NOPERM":
                return "NO", [b"[NOPERM] Access refused"]
            return reply, []

    server = RefusingServer()
    mock_imap(monkeypatch, server)
    row, ctx = await setup(fake_store, "imap", "imap_password")
    fake_store.messages["kept"] = MailMessage(id="kept", account_id=row.id, folder="PROVIDER:Bestehend", provider_uid="1")
    outcome = await execute_tool("propose_provider_destination_delete", {"account_id": row.id, "name": "Bestehend"}, ctx)

    confirmed = await proposals.confirm(outcome.proposal_message.id, selected_ids=[])
    job, = fake_store.jobs.values()
    code = proposals.proposal_view(confirmed).result.failed[0].code
    if reply == "NO" and listing_fails:
        assert code == "interrupted" and job.status == "queued"
        assert await jobs.run_once(job.run_after)
        assert job.status == "queued" and job.last_error == "folder_delete_cleanup_failed"
    else:
        assert code == "provider_failed" and job.status == "cancelled"
        assert not await jobs.run_once(job.run_after)
    assert "kept" in fake_store.messages and server.deleted == ["Bestehend"]


@pytest.mark.parametrize("vanishes_at", ["listing", "count", "delete"])
async def test_imap_vanished_mailbox_completes_cleanup(store, fake_store, monkeypatch, vanishes_at):
    class VanishingServer(FilingImapServer):
        def select(self, name, readonly=False):
            if vanishes_at == "count" and dispatch_started:
                self.boxes.remove(name.strip('"'))
                return "NO", [b"Mailbox does not exist"]
            return super().select(name, readonly=readonly)

        def delete(self, name):
            self.boxes.remove(name.strip('"'))
            return super().delete(name)

    enqueue = mail_job.enqueue

    async def enqueue_cleanup(*args, **kwargs):
        nonlocal dispatch_started
        job = await enqueue(*args, **kwargs)
        dispatch_started = True
        if vanishes_at == "listing":
            server.boxes.remove("Bestehend")
        return job

    dispatch_started = False
    server = VanishingServer()
    mock_imap(monkeypatch, server)
    row, ctx = await setup(fake_store, "imap", "imap_password")
    fake_store.messages["stale"] = MailMessage(id="stale", account_id=row.id, folder="PROVIDER:Bestehend", provider_uid="1")
    outcome = await execute_tool("propose_provider_destination_delete", {"account_id": row.id, "name": "Bestehend"}, ctx)
    monkeypatch.setattr(mail_job, "enqueue", enqueue_cleanup)

    confirmed = await proposals.confirm(outcome.proposal_message.id, selected_ids=[])
    assert proposals.proposal_view(confirmed).result.done == 1
    assert "stale" not in fake_store.messages
    assert server.deleted == (["Bestehend"] if vanishes_at == "delete" else [])


@pytest.mark.parametrize("failure", ["list_unavailable", "list_inuse", "login_unavailable", "tls_eof", "bad_login", "bad_cert"])
async def test_imap_cleanup_retries_temporary_provider_failures(store, fake_store, monkeypatch, failure):
    class ReadBackServer(FilingImapServer):
        failing = True

        def list(self, *args):
            if self.failing and failure.startswith("list_"):
                reply = b"[UNAVAILABLE]" if failure == "list_unavailable" else b"[INUSE]"
                return "NO", [reply]
            return super().list(*args)

        def login(self, *args):
            if self.failing and failure == "login_unavailable":
                raise imaplib.IMAP4.error("[UNAVAILABLE] Login temporarily unavailable")
            if self.failing and failure == "bad_login":
                raise imaplib.IMAP4.error("[AUTHENTICATIONFAILED] Login refused")
            return super().login(*args)

    server = ReadBackServer()
    server.boxes.remove("Bestehend")
    mock_imap(monkeypatch, server)
    if failure in {"tls_eof", "bad_cert"}:
        def open_imap(*_):
            if server.failing and failure == "tls_eof":
                raise ssl.SSLEOFError("Connection closed during handshake")
            if server.failing:
                raise ssl.SSLCertVerificationError("Certificate failed verification")
            return server

        monkeypatch.setattr(action_backends.transport, "open_imap", open_imap)
    row, _ = await setup(fake_store, "imap", "imap_password")
    fake_store.messages["stale"] = MailMessage(id="stale", account_id=row.id, folder="PROVIDER:Bestehend", provider_uid="1")
    kind = provider_destinations.FOLDER_DELETE_CLEANUP
    job = await fake_store.enqueue(kind, {"account_id": row.id, "folder_ids": ["Bestehend"]}, dedupe_key=kind)

    assert await jobs.run_once(job.run_after)
    assert job.last_error == "folder_delete_cleanup_failed" and "stale" in fake_store.messages
    server.failing = False
    if failure in {"bad_login", "bad_cert"}:
        assert job.status == "failed"
        assert not await jobs.run_once(job.run_after + timedelta(days=1))
        assert "stale" in fake_store.messages
    else:
        assert job.status == "queued"
        assert await jobs.run_once(job.run_after)
        assert job.status == "done" and "stale" not in fake_store.messages
    assert not server.deleted


@pytest.mark.parametrize("reply_lost", [False, True])
@pytest.mark.parametrize("readback,retryable", [
    pytest.param(None, False, id="complete"),
    pytest.param([b"incomplete LIST row"], False, id="malformed"),
    pytest.param([None], True, id="empty"),
    pytest.param([b'() "/" "Bestehend/April"'], True, id="no-inbox"),
])
async def test_imap_delete_recovers_only_with_a_reliable_listing(
    store, fake_store, monkeypatch, reply_lost, readback, retryable,
):
    class ReadBackServer(FilingImapServer):
        incomplete = False

        def list(self, *args):
            if self.incomplete:
                return "OK", readback
            return super().list(*args)

        def delete(self, name):
            result = super().delete(name)
            self.incomplete = readback is not None
            if reply_lost:
                raise TimeoutError("Delete reply lost")
            return result

    server = ReadBackServer()
    server.boxes.add("Bestehend/April")
    server.boxes.remove("INBOX")
    server.boxes.add("Inbox")
    mock_imap(monkeypatch, server)
    row, ctx = await setup(fake_store, "imap", "imap_password")
    for wire in ("Bestehend", "Bestehend/April"):
        fake_store.messages[wire] = MailMessage(id=wire, account_id=row.id, folder=f"PROVIDER:{wire}", provider_uid="1")
    outcome = await execute_tool("propose_provider_destination_delete", {
        "account_id": row.id, "name": "Bestehend", "deletes_mail": True,
    }, ctx)

    confirmed = await proposals.confirm(outcome.proposal_message.id, selected_ids=[])
    result = proposals.proposal_view(confirmed).result
    if readback is not None:
        assert not result.done
        assert result.failed[0].code == "interrupted"
        assert "Bestehend" in fake_store.messages
        job, = fake_store.jobs.values()
        if retryable:
            assert await jobs.run_once(job.run_after)
            assert job.status == "queued" and job.last_error == "folder_delete_unconfirmed"
            assert "Bestehend" in fake_store.messages
        server.incomplete = False
        assert await jobs.run_once(job.run_after)
        assert job.status == "done"
    else:
        assert result.done == 1
    assert server.deleted == ["Bestehend"]
    assert "Bestehend/April" in server.boxes
    assert set(fake_store.messages) == {"Bestehend/April"}


async def test_imap_special_use_protects_marked_folders_and_allows_owner_names(store, fake_store, monkeypatch):
    server = FilingImapServer()
    for flag in ("Sent", "Drafts", "Junk", "Trash", "Archive", "All", "Flagged", "Important", "sEnT"):
        server.flags[f"Other/{flag}"] = rf"\HasNoChildren \{flag}"
    server.boxes.update(server.flags)
    owner_names = {"Important", "Wichtig", "All", "Bulk", "Markiert", "Archive", "INBOX/Important"}
    server.boxes.update(owner_names)
    mock_imap(monkeypatch, server)
    row, ctx = await setup(fake_store, "imap", "imap_password")
    assert {folder.name for folder in await provider_destinations.live_destinations(row)} == {"Bestehend"} | owner_names
    for action, args in (("rename", {"new_name": "Neu"}), ("delete", {"deletes_mail": True})):
        outcome = await execute_tool(f"propose_provider_destination_{action}", {
            "account_id": row.id, "name": "Other/Sent", **args,
        }, ctx)
        assert outcome.proposal_message is None
        assert json.loads(outcome.content)["error"] == "folder_protected"
    assert not server.renamed and not server.deleted

    for action, name, args in (("rename", "Important", {"new_name": "Neu"}),
                               ("delete", "INBOX/Important", {"deletes_mail": True})):
        outcome = await execute_tool(f"propose_provider_destination_{action}", {
            "account_id": row.id, "name": name, **args,
        }, ctx)
        assert outcome.proposal_message is not None, outcome.content
        confirmed = await proposals.confirm(outcome.proposal_message.id, selected_ids=[])
        assert proposals.proposal_view(confirmed).result.done == 1
    assert server.renamed == [("Important", "Neu")]
    assert server.deleted == ["INBOX/Important"]


@pytest.mark.parametrize("action,args", [("rename", {"new_name": "Neu"}), ("delete", {"deletes_mail": True})])
async def test_imap_confirm_rechecks_special_use_before_writing(store, fake_store, monkeypatch, action, args):
    server = FilingImapServer()
    mock_imap(monkeypatch, server)
    row, ctx = await setup(fake_store, "imap", "imap_password")
    outcome = await execute_tool(f"propose_provider_destination_{action}",
                                 {"account_id": row.id, "name": "Bestehend", **args}, ctx)
    server.flags["Bestehend"] = r"\Drafts"
    confirmed = await proposals.confirm(outcome.proposal_message.id, selected_ids=[])
    assert confirmed.proposal_status == "failed"
    assert proposals.proposal_view(confirmed).result.failed[0].code == "folder_protected"
    assert not server.renamed and not server.deleted


async def test_imap_mailbox_rename_uses_modified_utf7_wire_names(store, fake_store, monkeypatch):
    server = FilingImapServer()
    mock_imap(monkeypatch, server)
    row, ctx = await setup(fake_store, "imap", "imap_password")
    outcome = await execute_tool("propose_provider_destination_rename",
                                 {"account_id": row.id, "name": "Bestehend", "new_name": "München & Co", "reason": "Umbenennen"}, ctx)
    card = outcome.proposal_message
    assert proposals.proposal_view(card).provider_destination.id == "Bestehend"
    assert server.renamed == []
    confirmed = await proposals.confirm(card.id, selected_ids=[])
    assert proposals.proposal_view(confirmed).result.done == 1
    assert server.renamed == [("Bestehend", "M&APw-nchen &- Co")]
    assert server.boxes == {"INBOX", "M&APw-nchen &- Co"}
    destination = proposals.proposal_view(confirmed).provider_destination
    assert (destination.name, destination.new_name) == ("Bestehend", "München & Co")


async def test_imap_non_empty_mailbox_delete_is_refused_unless_the_card_states_mail_deletion(store, fake_store, monkeypatch):
    server = FilingImapServer()
    server.boxes.add("Voll")
    server.counts["Voll"] = 3
    mock_imap(monkeypatch, server)
    row, ctx = await setup(fake_store, "imap", "imap_password")
    fake_store.messages["old"] = MailMessage(id="old", account_id=row.id, folder="PROVIDER:Voll", provider_uid="1")
    fake_store.messages["kept"] = MailMessage(id="kept", account_id=row.id, folder="INBOX", provider_uid="1")
    for message_id in ("old", "kept"):
        await fake_store.action_record(message_id=message_id, account_id=row.id, kind="move", previous_json="{}")
        fake_store.insights[message_id] = object()
    outcome = await execute_tool("propose_provider_destination_delete",
                                 {"account_id": row.id, "name": "Voll", "reason": "Weg"}, ctx)
    assert json.loads(outcome.content)["error"] == "folder_not_empty"
    assert server.deleted == []
    # A stored card without the statement is refused at confirm, before any DELETE.
    card = await proposals.create_proposal("chat", proposals.Proposal(
        kind="provider_destination_delete", reason="Weg", items=[],
        provider_destination=provider_destinations.ProviderDestination(
            account_id=row.id, name="Voll", kind="folder", id="Voll", action="delete")))
    confirmed = await proposals.confirm(card.id, selected_ids=[])
    assert proposals.proposal_view(confirmed).result.failed[0].code == "folder_not_empty"
    assert server.deleted == []
    assert "old" in fake_store.messages
    assert {action.message_id for action in fake_store.actions.values()} == {"old", "kept"}
    assert set(fake_store.insights) == {"old", "kept"}
    # The card that states the mail is deleted may proceed.
    outcome = await execute_tool("propose_provider_destination_delete",
                                 {"account_id": row.id, "name": "Voll", "deletes_mail": True, "reason": "Weg"}, ctx)
    confirmed = await proposals.confirm(outcome.proposal_message.id, selected_ids=[])
    assert proposals.proposal_view(confirmed).result.done == 1
    assert server.deleted == ["Voll"] and "Voll" not in server.boxes
    assert set(fake_store.messages) == {"kept"}
    assert {action.message_id for action in fake_store.actions.values()} == {"kept"}
    assert set(fake_store.insights) == {"kept"}
    assert {folder.key for folder in await list_provider_folders(row.id)} == {"PROVIDER:Bestehend"}
    # An empty mailbox deletes without any statement.
    outcome = await execute_tool("propose_provider_destination_delete",
                                 {"account_id": row.id, "name": "Bestehend", "reason": "Weg"}, ctx)
    confirmed = await proposals.confirm(outcome.proposal_message.id, selected_ids=[])
    assert proposals.proposal_view(confirmed).result.done == 1
    assert server.deleted == ["Voll", "Bestehend"]


async def test_imap_rename_to_taken_name_is_refused_before_a_card(store, fake_store, monkeypatch):
    server = FilingImapServer()
    mock_imap(monkeypatch, server)
    row, ctx = await setup(fake_store, "imap", "imap_password")
    outcome = await execute_tool("propose_provider_destination_rename",
                                 {"account_id": row.id, "name": "Bestehend", "new_name": "INBOX"}, ctx)
    assert json.loads(outcome.content)["error"] == "provider_destination_exists"
    assert server.renamed == []


async def test_imap_delete_refused_when_the_server_reports_no_count(store, fake_store, monkeypatch):
    """``OK [None]`` is an unknown count, not zero: no card, no DELETE."""
    server = FilingImapServer()
    server.boxes.add("Voll")
    server.counts["Voll"] = None  # SELECT answers OK [None]
    mock_imap(monkeypatch, server)
    row, ctx = await setup(fake_store, "imap", "imap_password")
    outcome = await execute_tool("propose_provider_destination_delete",
                                 {"account_id": row.id, "name": "Voll", "reason": "Weg"}, ctx)
    assert json.loads(outcome.content)["error"] == "folder_not_empty"
    assert outcome.proposal_message is None
    card = await proposals.create_proposal("chat", proposals.Proposal(
        kind="provider_destination_delete", reason="Weg", items=[],
        provider_destination=provider_destinations.ProviderDestination(
            account_id=row.id, name="Voll", kind="folder", id="Voll", action="delete")))
    confirmed = await proposals.confirm(card.id, selected_ids=[])
    assert proposals.proposal_view(confirmed).result.failed[0].code == "folder_not_empty"
    assert server.deleted == [] and "Voll" in server.boxes


async def test_imap_rename_updates_the_indexed_provider_folder_keys(store, fake_store, monkeypatch):
    server = FilingImapServer()
    mock_imap(monkeypatch, server)
    row, ctx = await setup(fake_store, "imap", "imap_password")
    fake_store.messages["m1"] = MailMessage(id="m1", account_id=row.id, folder="PROVIDER:Bestehend", provider_uid="1")
    fake_store.messages["m2"] = MailMessage(id="m2", account_id=row.id, folder="INBOX", provider_uid="2")
    outcome = await execute_tool("propose_provider_destination_rename",
                                 {"account_id": row.id, "name": "Bestehend", "new_name": "Neu", "reason": "Umbenennen"}, ctx)
    confirmed = await proposals.confirm(outcome.proposal_message.id, selected_ids=[])
    assert proposals.proposal_view(confirmed).result.done == 1
    assert server.renamed == [("Bestehend", "Neu")]
    assert fake_store.messages["m1"].folder == "PROVIDER:Neu"
    assert fake_store.messages["m2"].folder == "INBOX"


@pytest.mark.parametrize("action,deferred", [("rename", False), ("delete", False), ("delete", True)])
@pytest.mark.parametrize("alias,wire,role", [
    ("ARCHIVE", "Archive", r"\Archive"), ("TRASH", "Trash", r"\Trash"),
    ("SENT", "Sent", r"\Sent"), ("SPAM", "Junk", r"\Junk"),
])
@pytest.mark.parametrize("maps_alias", [True, False])
async def test_imap_owner_folder_updates_both_index_keys(store, fake_store, monkeypatch, action, deferred,
                                                      alias, wire, role, maps_alias):
    server = FilingImapServer()
    server.capabilities += (b"SPECIAL-USE",)
    server.boxes.update({wire, "Other"})
    if maps_alias:
        server.role_flags["Other"] = r"\Drafts"
    else:
        server.flags["Other"] = role
    if deferred:
        original_delete_folder = mail_message.delete_folder
        monkeypatch.setattr(mail_message, "delete_folder", AsyncMock(side_effect=RuntimeError("Index unavailable")))

    mock_imap(monkeypatch, server)
    row, ctx = await setup(fake_store, "imap", "imap_password")
    for mid, folder, uid, account_id in (
        ("named", f"PROVIDER:{wire}", "12:1", row.id),
        ("alias", alias, "12:2", row.id),
        ("local", "ARCHIVE", "inbox:13:3", row.id),
        ("unrelated", alias, "12:4", "other-account"),
    ):
        fake_store.messages[mid] = MailMessage(id=mid, account_id=account_id, folder=folder, provider_uid=uid)
    args = {"new_name": "Neu"} if action == "rename" else {"deletes_mail": True}
    outcome = await execute_tool(f"propose_provider_destination_{action}", {
        "account_id": row.id, "name": wire, **args,
    }, ctx)
    assert outcome.proposal_message is not None, outcome.content
    confirmed = await proposals.confirm(outcome.proposal_message.id, selected_ids=[])
    result = proposals.proposal_view(confirmed).result
    assert result.done == 1
    assert wire not in server.boxes

    if deferred:
        assert result.failed[0].code == "folder_cleanup_pending"
        job, = fake_store.jobs.values()
        monkeypatch.setattr(mail_message, "delete_folder", original_delete_folder)
        payload = json.loads(job.payload_json)
        if maps_alias:
            assert payload["imap_aliases"] == [alias]
            # Recovery must also find rows when only the alias has stale mail.
            del fake_store.messages["named"]
        else:
            assert "imap_aliases" not in payload
        fake_store.messages["new"] = MailMessage(id="new", account_id=row.id, folder=alias, provider_uid="14:1")
        assert await jobs.run_once(job.run_after)
        assert job.status == "done"
        assert fake_store.messages["new"].folder == alias
        if maps_alias:
            server.boxes.add(wire)
            assert await provider_destinations.reconcile_folder_delete(
                row.id, [wire], imap_aliases=[alias],
                alias_indexed_before=datetime.fromisoformat(payload["alias_indexed_before"]),
            )

    if action == "rename":
        assert server.renamed == [(wire, "Neu")]
        assert fake_store.messages["named"].folder == "PROVIDER:Neu"
        assert fake_store.messages["alias"].folder == ("PROVIDER:Neu" if maps_alias else alias)
    else:
        assert server.deleted == [wire]
        assert "named" not in fake_store.messages
        assert ("alias" not in fake_store.messages) == maps_alias
    assert fake_store.messages["local"].folder == "ARCHIVE"
    assert fake_store.messages["unrelated"].folder == alias


@pytest.mark.parametrize("aliases,remaining", [
    (None, {"newer", "sent"}),
    ([], {"archive", "newer", "sent"}),
    (["SENT"], {"archive", "newer"}),
])
async def test_imap_cleanup_uses_legacy_archive_only_without_explicit_aliases(
    store, fake_store, monkeypatch, aliases, remaining,
):
    server = FilingImapServer()
    mock_imap(monkeypatch, server)
    row, _ = await setup(fake_store, "imap", "imap_password")
    archive = MailMessage(id="archive", account_id=row.id, folder="ARCHIVE", provider_uid="12:1")
    sent = MailMessage(id="sent", account_id=row.id, folder="SENT", provider_uid="12:2", created_at=archive.created_at)
    newer = MailMessage(id="newer", account_id=row.id, folder="SENT", provider_uid="12:3",
                        created_at=sent.created_at + timedelta(seconds=1))
    fake_store.messages.update({message.id: message for message in (archive, sent, newer)})
    kind = provider_destinations.FOLDER_DELETE_CLEANUP
    payload = {"account_id": row.id, "folder_ids": ["Archive"], "archive_indexed_before": newer.created_at.isoformat()}
    if aliases is not None:
        payload.update(imap_aliases=aliases, alias_indexed_before=sent.created_at.isoformat())
    job = await fake_store.enqueue(kind, payload, dedupe_key=kind)

    assert await jobs.run_once(job.run_after)
    assert job.status == "done"
    assert set(fake_store.messages) == remaining
    assert not server.deleted


async def test_imap_nested_existing_name_renames_but_new_names_stay_one_level(store, fake_store, monkeypatch):
    """An existing "Projects/2026" is matched as it is; a new name may not carry the separator."""
    server = FilingImapServer()
    server.boxes.add("Projects/2026")
    mock_imap(monkeypatch, server)
    row, ctx = await setup(fake_store, "imap", "imap_password")
    outcome = await execute_tool("propose_provider_destination_rename",
                                 {"account_id": row.id, "name": "Projects/2026", "new_name": "Projects-2026", "reason": "Umbenennen"}, ctx)
    card = outcome.proposal_message
    assert card is not None
    assert proposals.proposal_view(card).provider_destination.id == "Projects/2026"
    confirmed = await proposals.confirm(card.id, selected_ids=[])
    assert proposals.proposal_view(confirmed).result.done == 1
    assert server.renamed == [("Projects/2026", "Projects-2026")]
    outcome = await execute_tool("propose_provider_destination", {"account_id": row.id, "name": "a/b", "reason": "Neu"}, ctx)
    assert json.loads(outcome.content)["error"] == "destination_invalid"
    assert server.created == []
    outcome = await execute_tool("propose_provider_destination_rename",
                                 {"account_id": row.id, "name": "Bestehend", "new_name": "x/y", "reason": ""}, ctx)
    assert json.loads(outcome.content)["error"] == "destination_invalid"
    assert server.renamed == [("Projects/2026", "Projects-2026")]


def test_provider_destination_kind_must_match_the_action():
    """A destructive card never reuses the create kind an older client would render as a creation."""
    from pydantic import ValidationError
    with pytest.raises(ValidationError):
        proposals.Proposal(kind="provider_destination", reason="", items=[],
                           provider_destination=provider_destinations.ProviderDestination(
                               account_id="a", name="X", kind="folder", id="f", action="rename", new_name="Y"))
    with pytest.raises(ValidationError):
        proposals.Proposal(kind="provider_destination_delete", reason="", items=[],
                           provider_destination=provider_destinations.ProviderDestination(
                               account_id="a", name="X", kind="folder", id="f", action="create"))
    with pytest.raises(ValidationError):
        proposals.Proposal(kind="provider_destination_rename", reason="", items=[],
                           provider_destination=provider_destinations.ProviderDestination(
                               account_id="a", name="X", kind="folder", id="f", action="delete"))


# ---------------------------------------------------------------- capability and route gating

@pytest.mark.parametrize("provider,auth_type,expected", [
    ("google", "oauth2", True),
    ("microsoft", "oauth2", True),
    ("imap", "imap_password", True),
    ("gmail", "mistral_connector", False),
    ("google_mail", "mistral_connector", False),
])
async def test_rename_delete_capability_flag_per_provider(fake_store, provider, auth_type, expected):
    row = MailAccount(id="a", provider=provider, auth_type=auth_type, email_address="work@example.org")
    caps = await action_capabilities.for_account(row)
    assert caps.rename_destination is expected and caps.delete_destination is expected


async def test_rename_delete_capability_off_for_inactive_and_seed_accounts():
    from api.mail.seed_ids import SEED_ACCOUNT_IDS

    inactive = MailAccount(id="a", provider="google", auth_type="oauth2", email_address="work@example.org", is_active=False)
    caps = await action_capabilities.for_account(inactive)
    assert not caps.rename_destination and not caps.delete_destination
    seed = MailAccount(id=next(iter(SEED_ACCOUNT_IDS)), provider="google", auth_type="oauth2", email_address="seed@example.org")
    caps = await action_capabilities.for_account(seed)
    assert not caps.rename_destination and not caps.delete_destination


@pytest.mark.parametrize("provider", ["google", "microsoft", "imap"])
async def test_rename_delete_tools_offered_only_where_capability_true(store, fake_store, provider):
    row, ctx = await setup(fake_store, provider, "oauth2" if provider != "imap" else "imap_password")
    _, allowed = await agent._turn_scope_note(ctx)
    assert {"rename_destination", "delete_destination"} <= allowed
    tools = {tool["function"]["name"] for tool in agent_tools.tools_for_context(ctx, allowed)}
    assert {"propose_provider_destination_rename", "propose_provider_destination_delete"} <= tools
    without = agent_tools.tools_for_context(ctx, allowed - {"rename_destination", "delete_destination"})
    names = {tool["function"]["name"] for tool in without}
    assert "propose_provider_destination_rename" not in names
    assert "propose_provider_destination_delete" not in names


async def test_rename_delete_tools_hidden_and_refused_for_connector_account(store, fake_store):
    row, ctx = await setup(fake_store, "gmail", "mistral_connector")
    _, allowed = await agent._turn_scope_note(ctx)
    assert "rename_destination" not in allowed and "delete_destination" not in allowed
    tools = {tool["function"]["name"] for tool in agent_tools.tools_for_context(ctx, allowed)}
    assert "propose_provider_destination_rename" not in tools
    assert "propose_provider_destination_delete" not in tools
    for name, args in (("propose_provider_destination_rename", {"account_id": row.id, "name": "X", "new_name": "Y"}),
                       ("propose_provider_destination_delete", {"account_id": row.id, "name": "X"})):
        outcome = await execute_tool(name, args, ctx)
        assert json.loads(outcome.content)["error"] == "provider_action_unsupported"
        assert outcome.proposal_message is None


def test_no_direct_rest_route_for_provider_rename_or_delete(client):
    """Provider rename/delete happen only through the confirmed proposal card, never via REST."""
    base = "/api/v1/mail/accounts/any/provider-destinations"
    assert client.post(base, json={"name": "X", "kind": "label"}).status_code == 404
    assert client.patch(f"{base}/x", json={"new_name": "Y"}).status_code == 404
    assert client.delete(f"{base}/x").status_code == 404


# ---------------------------------------------------------------- app destinations (chat)

def app_destinations():
    return [
        MailFolder(id="f1", name="Projects", kind="folder", color="none"),
        MailFolder(id="f2", name="Archive", kind="folder", color="plum"),
        MailFolder(id="l1", name="Wichtig", kind="label", color="none"),
    ]


def claim_machinery(monkeypatch, card):
    """The session/claim fakes the destination confirm handlers run against."""
    session = MagicMock()
    session.commit = AsyncMock()
    session_manager = MagicMock()
    session_manager.__aenter__.return_value = session
    # get_session_maker() returns the session maker, so the handler calls it twice: ()().
    monkeypatch.setattr(proposals, "get_session_maker", lambda: lambda: session_manager)
    context = SimpleNamespace(account_scope_json=json.dumps({"account_ids": []}), revoked=False, conversation_id="chat")
    monkeypatch.setattr(proposals.context_access, "get_context_in_session", AsyncMock(return_value=context))
    claim = AsyncMock(side_effect=lambda _, proposal_id, **kw: card if proposal_id == card.id and card.proposal_status == "pending" else None)
    monkeypatch.setattr(proposals.message_access, "claim_proposal_in_session", claim)

    async def finish(current_session, proposal_id, *, proposal_json):
        card.proposal_json = proposal_json
        card.proposal_status = "done"
        return card

    monkeypatch.setattr(proposals.message_access, "finish_proposal_in_session", finish)
    return session


async def test_app_destination_rename_proposal_and_confirm(store, fake_store, monkeypatch):
    from db.accessors import mail_filing
    monkeypatch.setattr(mail_filing, "list_destinations", AsyncMock(return_value=app_destinations()))
    monkeypatch.setattr(proposals.context_access, "is_live", AsyncMock(return_value=True))
    row = await fake_store.create_account(provider="google", auth_type="oauth2", email_address="work@example.org")
    turn = TurnContext("chat", None, date.today(), account_ids=[row.id], context_id="live")
    outcome = await execute_tool("propose_destination_rename",
                                 {"destination_id": "f1", "name": "Projekte", "color": "plum", "reason": "Neu"}, turn)
    card = outcome.proposal_message
    assert card is not None
    proposal = proposals.proposal_view(card)
    assert proposal.kind == "destination_rename"
    assert proposal.destination_rename == proposals.DestinationRename(
        destination_id="f1", kind="folder", current_name="Projects", name="Projekte", color="plum")
    # A taken name of the same kind (case-insensitive) is refused before a card exists.
    outcome = await execute_tool("propose_destination_rename", {"destination_id": "f1", "name": "ARCHIVE", "reason": ""}, turn)
    assert json.loads(outcome.content) == {"error": "destination_exists_app", "name": "ARCHIVE"}
    assert outcome.proposal_message is None
    outcome = await execute_tool("propose_destination_rename", {"destination_id": "nope", "name": "X", "reason": ""}, turn)
    assert json.loads(outcome.content) == {"error": "destination_not_found"}
    # Confirm renames in the claim's transaction; assignments and rules keep their ID references.
    rename = AsyncMock(return_value=app_destinations()[0])
    monkeypatch.setattr(mail_filing, "rename_destination", rename)
    session = claim_machinery(monkeypatch, card)
    confirmed = await proposals.confirm(card.id, selected_ids=[])
    assert confirmed.proposal_status == "done"
    rename.assert_awaited_once_with("f1", "Projekte", "plum", session=session)
    assert proposals.proposal_view(confirmed).result.done == 1
    session.commit.assert_awaited_once()


async def test_app_destination_delete_reports_unassigned_mail_and_disabled_rules(store, fake_store, monkeypatch):
    from db.accessors import mail_filing
    monkeypatch.setattr(mail_filing, "list_destinations", AsyncMock(return_value=app_destinations()))
    monkeypatch.setattr(proposals.context_access, "is_live", AsyncMock(return_value=True))
    row = await fake_store.create_account(provider="google", auth_type="oauth2", email_address="work@example.org")
    turn = TurnContext("chat", None, date.today(), account_ids=[row.id], context_id="live")
    outcome = await execute_tool("propose_destination_delete", {"destination_id": "f1", "reason": "Weg"}, turn)
    card = outcome.proposal_message
    proposal = proposals.proposal_view(card)
    assert proposal.kind == "destination_delete" and proposal.irreversible
    assert proposal.destination_delete == proposals.DestinationDelete(destination_id="f1", kind="folder", name="Projects")
    report = mail_filing.DeleteReport(destination_id="f1", name="Projects", kind="folder", unassigned=3,
                                      rules=[mail_filing.DisabledRule(id="r1", name="Auto filing")])
    delete = AsyncMock(return_value=report)
    monkeypatch.setattr(mail_filing, "delete_destination", delete)
    session = claim_machinery(monkeypatch, card)
    confirmed = await proposals.confirm(card.id, selected_ids=[])
    result = proposals.proposal_view(confirmed).result
    assert result.done == 1 and result.unassigned == 3 and result.disabled_rules == ["Auto filing"]
    delete.assert_awaited_once_with("f1", session=session)


async def test_app_destination_confirm_of_a_gone_destination_is_404_and_the_card_stays_pending(store, fake_store, monkeypatch):
    from db.accessors import mail_filing
    monkeypatch.setattr(mail_filing, "list_destinations", AsyncMock(return_value=app_destinations()))
    monkeypatch.setattr(proposals.context_access, "is_live", AsyncMock(return_value=True))
    row = await fake_store.create_account(provider="google", auth_type="oauth2", email_address="work@example.org")
    turn = TurnContext("chat", None, date.today(), account_ids=[row.id], context_id="live")
    outcome = await execute_tool("propose_destination_delete", {"destination_id": "l1", "reason": "Weg"}, turn)
    card = outcome.proposal_message
    delete = AsyncMock(side_effect=LookupError("Destination not found"))
    monkeypatch.setattr(mail_filing, "delete_destination", delete)
    claim_machinery(monkeypatch, card)
    app = FastAPI()
    app.include_router(router, prefix="/proposals")
    client = TestClient(app)
    response = client.post(f"/proposals/{card.id}/confirm", json={"selected_ids": []})
    assert response.status_code == 404
    assert response.json()["detail"]["code"] == "folder_not_found"
    assert card.proposal_status == "pending"
    delete.assert_awaited_once()


async def test_app_destination_cards_reject_a_mail_selection(store, fake_store, monkeypatch):
    from db.accessors import mail_filing
    monkeypatch.setattr(mail_filing, "list_destinations", AsyncMock(return_value=app_destinations()))
    monkeypatch.setattr(proposals.context_access, "is_live", AsyncMock(return_value=True))
    row = await fake_store.create_account(provider="google", auth_type="oauth2", email_address="work@example.org")
    turn = TurnContext("chat", None, date.today(), account_ids=[row.id], context_id="live")
    outcome = await execute_tool("propose_destination_rename", {"destination_id": "f1", "name": "Projekte", "reason": ""}, turn)
    with pytest.raises(proposals.ProposalSelectionError):
        await proposals.confirm(outcome.proposal_message.id, selected_ids=["some-mail"])


async def test_app_destination_rename_conflict_is_409_and_the_card_stays_pending(store, fake_store, monkeypatch):
    """A concurrent duplicate rename surfaces as IntegrityError inside the guard and maps to 409."""
    from sqlalchemy.exc import IntegrityError
    from db.accessors import mail_filing
    monkeypatch.setattr(mail_filing, "list_destinations", AsyncMock(return_value=app_destinations()))
    monkeypatch.setattr(proposals.context_access, "is_live", AsyncMock(return_value=True))
    row = await fake_store.create_account(provider="google", auth_type="oauth2", email_address="work@example.org")
    turn = TurnContext("chat", None, date.today(), account_ids=[row.id], context_id="live")
    outcome = await execute_tool("propose_destination_rename", {"destination_id": "f1", "name": "Projekte", "reason": ""}, turn)
    card = outcome.proposal_message
    rename = AsyncMock(side_effect=IntegrityError("uq_mail_folder_kind_name", {}, Exception()))
    monkeypatch.setattr(mail_filing, "rename_destination", rename)
    claim_machinery(monkeypatch, card)
    app = FastAPI()
    app.include_router(router, prefix="/proposals")
    client = TestClient(app)
    response = client.post(f"/proposals/{card.id}/confirm", json={"selected_ids": []})
    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "folder_exists"
    assert card.proposal_status == "pending"
    rename.assert_awaited_once()


@pytest.mark.parametrize(("tool", "text"), [
    ("propose_destination_delete", "Delete the label Projects"),
    ("propose_provider_destination_delete", "Ordner Projekte löschen"),
    ("propose_destination_delete", "Delete the folder Calendar Tasks"),
    ("propose_provider_destination_delete", "Ordner Aufgaben und Termine löschen"),
])
async def test_delete_destination_followup_kept_only_when_tool_is_offered(fake_store, tool, text):
    _, ctx = await setup(fake_store, "imap", "imap_password")
    steps = [{"text": text, "tool": tool}]
    ctx.step_tools = frozenset({tool})
    reply = await execute_tool("suggest_followups", {"steps": steps}, ctx)
    assert reply.suggestions == [text]
    ctx.step_tools = frozenset()
    reply = await execute_tool("suggest_followups", {"steps": steps}, ctx)
    assert reply.suggestions == []
