"""Creating one provider folder or label: capability, proposal card, confirmation, refusals."""

import json
from datetime import date
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from db.models.mail_account import MailAccount
from db.models.mail_message import MAX_FOLDER_KEY_BYTES, PROVIDER_FOLDER

from api.mail import action_backends, action_capabilities, agent, agent_tools, proposals, provider_destinations, providers, service, transport
from api.mail.actions import ActionUnsupportedError, DestinationExistsError
from api.mail.agent_tools import TurnContext, execute_tool
from test_chat_proposals import store  # noqa: F401

pytestmark = pytest.mark.anyio


def account(provider="google", auth_type="oauth2", **kwargs):
    return MailAccount(id=kwargs.pop("id", "a"), provider=provider, auth_type=auth_type,
                       email_address=kwargs.pop("email_address", "work@example.org"), **kwargs)


async def setup(fake_store, provider="google", auth_type="oauth2"):
    row = await fake_store.create_account(provider=provider, auth_type=auth_type, email_address="work@example.org")
    ctx = TurnContext("chat", None, date.today(), account_ids=[row.id])
    return row, ctx


def propose_args(account_id, name="Rechnungen", reason="Neu anlegen"):
    return {"account_id": account_id, "name": name, "reason": reason}


@pytest.mark.parametrize("provider,auth_type,expected", [
    ("google", "oauth2", True),
    ("microsoft", "oauth2", True),
    ("imap", "imap_password", True),
    ("gmail", "mistral_connector", False),
    ("google_mail", "mistral_connector", False),
    ("google", "oauth2", False),  # inactive, parametrized below
])
async def test_capability_flag_per_provider(fake_store, provider, auth_type, expected):
    row = account(provider, auth_type)
    if provider == "google" and expected is False:
        row.is_active = False
    assert (await action_capabilities.for_account(row)).create_destination is expected


async def test_seed_account_never_creates_at_a_provider():
    from api.mail.seed_ids import SEED_ACCOUNT_IDS

    row = account("google", "oauth2", id=next(iter(SEED_ACCOUNT_IDS)))
    assert not (await action_capabilities.for_account(row)).create_destination
    with pytest.raises(Exception):
        await action_capabilities.require_action(row, "create_destination")


@pytest.mark.parametrize("provider", ["google", "microsoft", "imap"])
async def test_tool_offered_only_where_capability_true(store, fake_store, provider):
    row, ctx = await setup(fake_store, provider, "oauth2" if provider != "imap" else "imap_password")
    _, allowed = await agent._turn_scope_note(ctx)
    assert "create_destination" in allowed
    tools = {tool["function"]["name"] for tool in agent_tools.tools_for_context(ctx, allowed)}
    assert "propose_provider_destination" in tools
    without = agent_tools.tools_for_context(ctx, allowed - {"create_destination"})
    assert "propose_provider_destination" not in {tool["function"]["name"] for tool in without}


async def test_tool_hidden_for_connector_and_out_of_scope(store, fake_store):
    row, ctx = await setup(fake_store, "gmail", "mistral_connector")
    _, allowed = await agent._turn_scope_note(ctx)
    assert "create_destination" not in allowed
    tools = {tool["function"]["name"] for tool in agent_tools.tools_for_context(ctx, allowed)}
    assert "propose_provider_destination" not in tools
    outcome = await execute_tool("propose_provider_destination", propose_args(row.id), ctx)
    assert json.loads(outcome.content)["error"] == "provider_action_unsupported"
    other, other_ctx = await setup(fake_store, "google", "oauth2")
    outcome = await execute_tool("propose_provider_destination", propose_args(other.id), ctx)
    assert json.loads(outcome.content)["error"] == "account_out_of_scope"


@pytest.mark.parametrize("name", ["", "  ", "a/b", "x" * 121, "bad\x00name"])
async def test_invalid_names_are_refused_before_a_provider_request(store, fake_store, monkeypatch, name):
    row, ctx = await setup(fake_store)
    backend = Mock()
    monkeypatch.setattr(action_backends, "LabelBackend", backend)
    outcome = await execute_tool("propose_provider_destination", propose_args(row.id, name), ctx)
    assert json.loads(outcome.content)["error"] in ("invalid_arguments", "destination_invalid")
    backend.assert_not_called()


@pytest.fixture
def gmail_http(monkeypatch):
    calls = []

    def handle(request):
        calls.append((request.method, request.url.path, json.loads(request.content) if request.content else None))
        if request.method == "GET" and request.url.path.endswith("/labels"):
            return httpx.Response(200, json={"labels": [{"id": "Label_1", "name": "Bestehend", "type": "user"}]})
        if request.method == "POST" and request.url.path.endswith("/labels"):
            body = json.loads(request.content)
            if body["name"] == "Schon da":
                return httpx.Response(409, json={"error": {"message": "label already exists"}})
            if body["name"] == "Ablehnung":
                return httpx.Response(500, json={"error": {"message": "backend error"}})
            return httpx.Response(200, json={"id": "Label_9", "name": body["name"], "type": "user"})
        return httpx.Response(404)

    client = httpx.AsyncClient
    monkeypatch.setattr(action_backends.httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(handle), **kw))
    monkeypatch.setattr(action_backends, "_headers", AsyncMock(return_value={}))
    return calls


async def test_gmail_propose_and_confirm_creates_exactly_one_label(store, fake_store, gmail_http):
    row, ctx = await setup(fake_store, "google", "oauth2")
    outcome = await execute_tool("propose_provider_destination", propose_args(row.id), ctx)
    card = outcome.proposal_message
    assert card is not None
    proposal = proposals.proposal_view(card)
    assert proposal.kind == "provider_destination" and proposal.items == []
    assert proposal.provider_destination == provider_destinations.ProviderDestination(
        account_id=row.id, name="Rechnungen", kind="label", id=None)
    assert not any(call[0] == "POST" for call in gmail_http)
    confirmed = await proposals.confirm(card.id, selected_ids=[])
    result = proposals.proposal_view(confirmed).result
    assert result.done == 1 and not result.failed
    assert proposals.proposal_view(confirmed).provider_destination.id == "Label_9"
    posts = [call for call in gmail_http if call[0] == "POST"]
    assert len(posts) == 1 and posts[0][2]["name"] == "Rechnungen"
    assert not fake_store.actions


async def test_gmail_existing_label_is_reported_not_duplicated(store, fake_store, gmail_http):
    row, ctx = await setup(fake_store, "google", "oauth2")
    outcome = await execute_tool("propose_provider_destination", propose_args(row.id, "Bestehend"), ctx)
    assert json.loads(outcome.content) == {"error": "provider_destination_exists", "name": "Bestehend"}
    assert outcome.proposal_message is None
    assert not any(call[0] == "POST" for call in gmail_http)


async def test_gmail_system_label_name_is_reported_not_duplicated(store, fake_store, monkeypatch):
    """System labels (INBOX, ...) count as taken, without joining the move/label inventory."""
    row, ctx = await setup(fake_store, "google", "oauth2")
    calls = []
    labels = [{"id": "INBOX", "name": "INBOX", "type": "system"},
              {"id": "Label_1", "name": "Bestehend", "type": "user"}]

    def handle(request):
        calls.append((request.method, request.url.path))
        if request.method == "GET" and request.url.path.endswith("/labels"):
            return httpx.Response(200, json={"labels": labels})
        return httpx.Response(404)

    real_client = httpx.AsyncClient
    monkeypatch.setattr(action_backends.httpx, "AsyncClient", lambda **kw: real_client(transport=httpx.MockTransport(handle), **kw))
    monkeypatch.setattr(action_backends, "_headers", AsyncMock(return_value={}))
    outcome = await execute_tool("propose_provider_destination", propose_args(row.id, "inbox"), ctx)
    assert json.loads(outcome.content) == {"error": "provider_destination_exists", "name": "inbox"}
    assert outcome.proposal_message is None
    assert not any(call[0] == "POST" for call in calls)
    # The duplicate check sees the system name; the label inventory stays user-only.
    assert "INBOX" in await provider_destinations.existing_names(row)
    assert await action_backends.LabelBackend(row).list_user_labels() == {"Label_1": "Bestehend"}


async def test_gmail_confirm_reports_a_name_taken_in_the_meantime(store, fake_store, gmail_http):
    row, ctx = await setup(fake_store, "google", "oauth2")
    # The card was stored while the name was free; at confirm the provider answers 409.
    card = await proposals.create_proposal("chat", proposals.Proposal(
        kind="provider_destination", reason="Neu", items=[],
        provider_destination=provider_destinations.ProviderDestination(account_id=row.id, name="Schon da", kind="label")))
    confirmed = await proposals.confirm(card.id, selected_ids=[])
    result = proposals.proposal_view(confirmed).result
    assert not result.done and result.failed[0].code == "destination_exists"
    assert len([call for call in gmail_http if call[0] == "POST"]) == 1  # refused, nothing duplicated
    assert proposals.proposal_view(confirmed).provider_destination.id is None


async def test_gmail_provider_refusal_is_a_clear_error_and_changes_nothing(store, fake_store, gmail_http):
    row, ctx = await setup(fake_store, "google", "oauth2")
    outcome = await execute_tool("propose_provider_destination", propose_args(row.id, "Ablehnung"), ctx)
    confirmed = await proposals.confirm(outcome.proposal_message.id, selected_ids=[])
    result = proposals.proposal_view(confirmed).result
    assert not result.done and result.failed[0].code == "provider_failed"
    assert proposals.proposal_view(confirmed).provider_destination.id is None
    assert [call for call in gmail_http if call[0] == "POST"] and not fake_store.actions


class GraphFake(list):
    """Recorded calls plus the live folder list the fake Graph serves."""


@pytest.fixture
def graph_http(monkeypatch):
    calls = GraphFake()
    folders = [{"id": "f1", "displayName": "Bestehend", "childFolderCount": 0}]
    calls.folders = folders

    def handle(request):
        calls.append((request.method, request.url.path, json.loads(request.content) if request.content else None))
        path = request.url.path.split("/me/")[-1]
        path = "/me/" + path
        if request.method == "GET" and path == "/me/mailFolders":
            return httpx.Response(200, json={"value": folders})
        if request.method == "GET" and path.startswith("/me/mailFolders/"):
            return httpx.Response(200, json={"id": path.rsplit("/", 1)[-1]})
        if request.method == "POST" and path == "/me/mailFolders":
            body = json.loads(request.content)
            if body["displayName"].casefold() == "schon da":
                folders.append({"id": "f-taken", "displayName": "Schon da", "childFolderCount": 0})
                return httpx.Response(409, json={"error": {"code": "NameInUse", "message": "already exists"}})
            if body["displayName"] == "Ablehnung":
                return httpx.Response(500, json={"error": {"message": "backend error"}})
            folder = {"id": "folder-9", "displayName": body["displayName"], "childFolderCount": 0}
            folders.append(folder)
            return httpx.Response(201, json=folder)
        return httpx.Response(404)

    client = httpx.AsyncClient
    monkeypatch.setattr(action_backends.httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(handle), **kw))
    monkeypatch.setattr(action_backends, "_headers", AsyncMock(return_value={}))
    return calls


async def test_graph_confirm_creates_exactly_one_mail_folder(store, fake_store, graph_http):
    row, ctx = await setup(fake_store, "microsoft", "oauth2")
    outcome = await execute_tool("propose_provider_destination", propose_args(row.id), ctx)
    proposal = proposals.proposal_view(outcome.proposal_message)
    assert proposal.provider_destination.kind == "folder"
    assert not any(call[0] == "POST" for call in graph_http)
    confirmed = await proposals.confirm(outcome.proposal_message.id, selected_ids=[])
    result = proposals.proposal_view(confirmed).result
    assert result.done == 1 and not result.failed
    posts = [call for call in graph_http if call[0] == "POST"]
    assert len(posts) == 1 and posts[0][2] == {"displayName": "Rechnungen"}
    assert proposals.proposal_view(confirmed).provider_destination.id == "folder-9"


async def test_graph_existing_folder_is_reported(store, fake_store, graph_http):
    row, ctx = await setup(fake_store, "microsoft", "oauth2")
    outcome = await execute_tool("propose_provider_destination", propose_args(row.id, "Bestehend"), ctx)
    assert json.loads(outcome.content)["error"] == "provider_destination_exists"
    assert not any(call[0] == "POST" for call in graph_http)


async def test_graph_taken_name_at_confirm_is_reported_not_duplicated(store, fake_store, graph_http):
    row, ctx = await setup(fake_store, "microsoft", "oauth2")
    card = await proposals.create_proposal("chat", proposals.Proposal(
        kind="provider_destination", reason="Neu", items=[],
        provider_destination=provider_destinations.ProviderDestination(account_id=row.id, name="Schon da", kind="folder")))
    confirmed = await proposals.confirm(card.id, selected_ids=[])
    result = proposals.proposal_view(confirmed).result
    assert not result.done and result.failed[0].code == "destination_exists"
    # One refused create call; the folder was not duplicated.
    assert len([call for call in graph_http if call[0] == "POST"]) == 1
    assert sum(folder["displayName"] == "Schon da" for folder in graph_http.folders) == 1


async def test_graph_conflict_after_create_matches_case_insensitively(store, fake_store, graph_http):
    """A 409 for a name that differs only in case is still reported as taken, not duplicated."""
    row, ctx = await setup(fake_store, "microsoft", "oauth2")
    card = await proposals.create_proposal("chat", proposals.Proposal(
        kind="provider_destination", reason="Neu", items=[],
        provider_destination=provider_destinations.ProviderDestination(account_id=row.id, name="SCHON DA", kind="folder")))
    confirmed = await proposals.confirm(card.id, selected_ids=[])
    result = proposals.proposal_view(confirmed).result
    assert not result.done and result.failed[0].code == "destination_exists"
    assert len([call for call in graph_http if call[0] == "POST"]) == 1
    assert sum(folder["displayName"].casefold() == "schon da" for folder in graph_http.folders) == 1


async def test_graph_over_limit_folder_name_is_taken(store, fake_store, graph_http):
    """A folder whose key exceeds the move limit still counts as an existing name (#366).

    The duplicate check reads the complete live inventory; the limit applies only to the
    choices offered for moving and viewing.
    """
    row, ctx = await setup(fake_store, "microsoft", "oauth2")
    over_limit_id = "x" * 2100  # "PROVIDER:" + id is above MAX_FOLDER_KEY_BYTES
    assert len((PROVIDER_FOLDER + over_limit_id).encode("utf-8")) > MAX_FOLDER_KEY_BYTES
    graph_http.folders.append({"id": over_limit_id, "displayName": "Riesig", "childFolderCount": 0})
    assert "Riesig" in await provider_destinations.existing_names(row)
    backend = action_backends.GraphBackend(row)
    assert [folder.name for folder in await backend.list_folders()] == ["Bestehend"]
    assert "Riesig" in [folder.name for folder in await backend.list_folders(all_keys=True)]
    outcome = await execute_tool("propose_provider_destination", propose_args(row.id, "Riesig"), ctx)
    assert json.loads(outcome.content) == {"error": "provider_destination_exists", "name": "Riesig"}
    assert outcome.proposal_message is None
    assert not any(call[0] == "POST" for call in graph_http)


async def test_graph_409_for_over_limit_folder_is_destination_exists(store, fake_store, monkeypatch):
    """A Graph 409 whose name exists only under an over-limit key is still destination_exists."""
    row, _ = await setup(fake_store, "microsoft", "oauth2")
    calls = []
    over_limit_id = "y" * 2100
    folders = [{"id": "f1", "displayName": "Bestehend", "childFolderCount": 0}]

    def handle(request):
        calls.append((request.method, request.url.path, json.loads(request.content) if request.content else None))
        path = "/me/" + request.url.path.split("/me/")[-1]
        if request.method == "GET" and path == "/me/mailFolders":
            return httpx.Response(200, json={"value": folders})
        if request.method == "GET" and path.startswith("/me/mailFolders/"):
            return httpx.Response(200, json={"id": path.rsplit("/", 1)[-1]})
        if request.method == "POST" and path == "/me/mailFolders":
            body = json.loads(request.content)
            if body["displayName"] == "Riesig":
                # The tenant refuses the create; the name now exists under an over-limit key.
                folders.append({"id": over_limit_id, "displayName": "Riesig", "childFolderCount": 0})
                return httpx.Response(409, json={"error": {"code": "NameInUse", "message": "already exists"}})
            folder = {"id": "folder-9", "displayName": body["displayName"], "childFolderCount": 0}
            folders.append(folder)
            return httpx.Response(201, json=folder)
        return httpx.Response(404)

    real_client = httpx.AsyncClient
    monkeypatch.setattr(action_backends.httpx, "AsyncClient", lambda **kw: real_client(transport=httpx.MockTransport(handle), **kw))
    monkeypatch.setattr(action_backends, "_headers", AsyncMock(return_value={}))
    card = await proposals.create_proposal("chat", proposals.Proposal(
        kind="provider_destination", reason="Neu", items=[],
        provider_destination=provider_destinations.ProviderDestination(account_id=row.id, name="Riesig", kind="folder")))
    confirmed = await proposals.confirm(card.id, selected_ids=[])
    result = proposals.proposal_view(confirmed).result
    assert not result.done and result.failed[0].code == "destination_exists"
    assert len([call for call in calls if call[0] == "POST"]) == 1  # refused, nothing duplicated
    assert sum(folder["displayName"] == "Riesig" for folder in folders) == 1


async def test_imap_over_limit_mailbox_is_in_the_complete_inventory(store, fake_store, monkeypatch):
    """The IMAP duplicate check also reads the complete LIST, over-limit mailboxes included."""
    server = ImapServer()
    server.boxes.add("z" * 2100)
    mock_imap(monkeypatch, server)
    row, _ = await setup(fake_store, "imap", "imap_password")
    backend = action_backends.ImapBackend(row)
    assert "z" * 2100 not in [folder.name for folder in await backend.list_folders()]
    assert "z" * 2100 in [folder.name for folder in await backend.list_folders(all_keys=True)]
    assert "z" * 2100 in await provider_destinations.existing_names(row)


async def test_graph_provider_refusal_is_a_clear_error(store, fake_store, graph_http):
    row, ctx = await setup(fake_store, "microsoft", "oauth2")
    outcome = await execute_tool("propose_provider_destination", propose_args(row.id, "Ablehnung"), ctx)
    confirmed = await proposals.confirm(outcome.proposal_message.id, selected_ids=[])
    result = proposals.proposal_view(confirmed).result
    assert not result.done and result.failed[0].code == "provider_failed"
    assert not fake_store.actions


class ImapServer:
    """A minimal fake IMAP server with CREATE support and modified UTF-7 mailbox names."""

    def __init__(self, delimiter="/"):
        self.capabilities = (b"IMAP4rev1", b"UIDPLUS")
        self.boxes = {"INBOX", "Bestehend"}
        self.created = []
        self.refuse = False
        self.delimiter = delimiter

    def login(self, *args):
        return "OK", []

    def logout(self):
        pass

    def list(self, *args):
        return "OK", [f'() "{self.delimiter}" "{name}"'.encode() for name in sorted(self.boxes)]

    def create(self, mailbox):
        name = mailbox.strip('"')
        self.created.append(name)
        if name in self.boxes or self.refuse:
            return "NO", [b"Mailbox already exists" if not self.refuse else b"cannot create"]
        self.boxes.add(name)
        return "OK", []

    def select(self, name):
        return "OK", []


def mock_imap(monkeypatch, server):
    monkeypatch.setattr(transport, "open_imap", Mock(return_value=server))
    monkeypatch.setattr(transport, "check_mail_host", AsyncMock())
    monkeypatch.setattr(service, "load_credentials", AsyncMock(return_value={"imap_host": "imap.example.test"}))
    monkeypatch.setattr(service, "imap_password", AsyncMock(return_value="test-only"))


async def test_imap_confirm_creates_exactly_one_mailbox(store, fake_store, monkeypatch):
    server = ImapServer()
    mock_imap(monkeypatch, server)
    row, ctx = await setup(fake_store, "imap", "imap_password")
    outcome = await execute_tool("propose_provider_destination", propose_args(row.id, "Rechnungen"), ctx)
    proposal = proposals.proposal_view(outcome.proposal_message)
    assert proposal.provider_destination.kind == "folder"
    assert server.created == []
    confirmed = await proposals.confirm(outcome.proposal_message.id, selected_ids=[])
    result = proposals.proposal_view(confirmed).result
    assert result.done == 1 and not result.failed
    assert server.created == ["Rechnungen"]
    assert proposals.proposal_view(confirmed).provider_destination.id == "Rechnungen"


async def test_imap_non_ascii_name_uses_modified_utf7(store, fake_store, monkeypatch):
    server = ImapServer()
    mock_imap(monkeypatch, server)
    row, ctx = await setup(fake_store, "imap", "imap_password")
    outcome = await execute_tool("propose_provider_destination", propose_args(row.id, "München & Co"), ctx)
    confirmed = await proposals.confirm(outcome.proposal_message.id, selected_ids=[])
    assert proposals.proposal_view(confirmed).result.done == 1
    assert server.created == ["M&APw-nchen &- Co"]
    assert proposals.proposal_view(confirmed).provider_destination.name == "München & Co"


async def test_imap_existing_mailbox_is_reported(store, fake_store, monkeypatch):
    server = ImapServer()
    mock_imap(monkeypatch, server)
    row, ctx = await setup(fake_store, "imap", "imap_password")
    outcome = await execute_tool("propose_provider_destination", propose_args(row.id, "Bestehend"), ctx)
    assert json.loads(outcome.content)["error"] == "provider_destination_exists"
    assert server.created == []


async def test_imap_name_with_server_delimiter_is_refused_before_create(store, fake_store, monkeypatch):
    """A "." server must not turn "a.b" into a hierarchy: refuse before CREATE, create nothing."""
    server = ImapServer(delimiter=".")
    mock_imap(monkeypatch, server)
    row, ctx = await setup(fake_store, "imap", "imap_password")
    outcome = await execute_tool("propose_provider_destination", propose_args(row.id, "a.b"), ctx)
    assert outcome.proposal_message is not None
    confirmed = await proposals.confirm(outcome.proposal_message.id, selected_ids=[])
    result = proposals.proposal_view(confirmed).result
    assert not result.done and result.failed[0].code == "action_unsupported"
    assert server.created == [] and "a.b" not in server.boxes
    assert proposals.proposal_view(confirmed).provider_destination.id is None
    assert not fake_store.actions


async def test_imap_provider_refusal_is_a_clear_error_and_changes_nothing(store, fake_store, monkeypatch):
    server = ImapServer()
    server.refuse = True
    mock_imap(monkeypatch, server)
    row, ctx = await setup(fake_store, "imap", "imap_password")
    outcome = await execute_tool("propose_provider_destination", propose_args(row.id), ctx)
    confirmed = await proposals.confirm(outcome.proposal_message.id, selected_ids=[])
    result = proposals.proposal_view(confirmed).result
    assert not result.done and result.failed[0].code == "provider_failed"
    assert len(server.created) == 1 and "Rechnungen" not in server.boxes
    assert not fake_store.actions


async def test_wrong_kind_for_provider_is_refused(store, fake_store, gmail_http):
    row, _ = await setup(fake_store, "google", "oauth2")
    with pytest.raises(ActionUnsupportedError):
        await provider_destinations.create_destination(row, "X", "folder")
    assert not any(call[0] == "POST" for call in gmail_http)


async def test_created_destination_can_be_used_by_a_following_move(store, fake_store, monkeypatch):
    """After the create card is confirmed, the new label name is in the live list for a move."""
    row, ctx = await setup(fake_store, "google", "oauth2")
    labels = [{"id": "Label_1", "name": "Bestehend", "type": "user"}]

    def handle(request):
        if request.method == "GET" and request.url.path.endswith("/labels"):
            return httpx.Response(200, json={"labels": labels})
        if request.method == "POST" and request.url.path.endswith("/labels"):
            body = json.loads(request.content)
            labels.append({"id": "Label_9", "name": body["name"], "type": "user"})
            return httpx.Response(200, json={"id": "Label_9", "name": body["name"], "type": "user"})
        return httpx.Response(404)

    client = httpx.AsyncClient
    monkeypatch.setattr(action_backends.httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(handle), **kw))
    monkeypatch.setattr(action_backends, "_headers", AsyncMock(return_value={}))
    outcome = await execute_tool("propose_provider_destination", propose_args(row.id), ctx)
    confirmed = await proposals.confirm(outcome.proposal_message.id, selected_ids=[])
    assert proposals.proposal_view(confirmed).result.done == 1
    live = await action_backends.LabelBackend(row).list_user_labels()
    assert live == {"Label_1": "Bestehend", "Label_9": "Rechnungen"}


def test_imap_wire_name_roundtrip():
    from api.mail.provider_folders import imap_display_name, imap_wire_name

    for name in ("Rechnungen", "München & Co", "Entwürfe", "a+b", "Привет"):
        assert imap_display_name(imap_wire_name(name)) == name


def test_imap_hierarchy_delimiter_parsing():
    from api.mail.provider_folders import imap_hierarchy_delimiter

    assert imap_hierarchy_delimiter([b'() "/" "INBOX"', b'(\\HasNoChildren) "." "Archive"']) == "/"
    assert imap_hierarchy_delimiter([(b'() "." ', b'"Posteingang"')]) == "."
    assert imap_hierarchy_delimiter([b'() NIL "INBOX"']) is None
    assert imap_hierarchy_delimiter([b"garbage", b'untagged OK done']) is None


def test_no_direct_rest_route_for_provider_destinations(client):
    """Creation happens only through the confirmed proposal card, never via a REST call."""
    response = client.post("/api/v1/mail/accounts/any/provider-destinations", json={"name": "X", "kind": "label"})
    assert response.status_code == 404
