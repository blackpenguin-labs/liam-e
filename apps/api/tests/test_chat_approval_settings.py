"""HTTP contracts of the owner's standing approvals for chat proposals.

Withdrawing an approval needs nothing beyond the gateway and no identity lookup. Reading passes the
``/api/v1`` caller gate like every browser read. Approving a kind needs the bound owner's own
browser session, the current revision and an approvable kind. Storage is an in-memory stand-in for
the accessor, whose live contracts are in ``packages/py/db/tests/test_chat_approval_pg.py``. The
caller gate and the owner check are the real code; only the Studio Users API (``users_api``) is a
stand-in.
"""

from collections.abc import Iterator
from datetime import datetime, timezone
from typing import get_args
from unittest.mock import AsyncMock

from env.audio import env
from fastapi.testclient import TestClient
import httpx
from mistralai_capabilities.apps import credentials as gateway_credentials
import pytest
import respx
from sqlalchemy.exc import OperationalError
from utils.mistral import install_caller_credentials

from api.mail import proposals
from db.accessors import agent_access, chat_approval
from db.models.chat_approval import ChatApproval
from test_agent_access_switch import BINDING, HEADERS, IDENTITY, ORGANIZATION, ORIGIN, OTHER, OWNER, OWNER_POST, PROXY, WORKSPACE

PATH = "/api/v1/settings/chat/approvals"
CHANGED = datetime(2026, 12, 21, 9, 0, tzinfo=timezone.utc)
NEVER_APPROVABLE = ["send", "unsubscribe", "rule", "routine", "preference", "skill", "provider_destination", "provider_destination_rename",
                    "provider_destination_delete", "destination_rename", "destination_delete", "delete", "empty_trash"]
# All a turn-off answers, whatever is stored.
WITHDRAWN_ARCHIVE = {"kind": "archive", "approved": False}


class Store:
    """The accessor's observable behaviour without a database: no row means nothing approved."""

    def __init__(self):
        self.row: ChatApproval | None = None
        self.failure: Exception | None = None

    def _check(self):
        if self.failure is not None:
            raise self.failure

    async def state(self) -> ChatApproval:
        self._check()
        return self.row.model_copy() if self.row else ChatApproval()

    def withdraw(self, kind: str) -> None:
        """Every turn-off advances the revision; a missing row becomes revision 2."""
        current = self.row or ChatApproval()
        approved = kind in current.kinds
        self.row = ChatApproval(kinds=[item for item in current.kinds if item != kind], revision=current.revision + 1,
                                changed_at=CHANGED if approved else current.changed_at)

    async def disable(self, kind: str) -> ChatApproval:
        self._check()
        self.withdraw(kind)
        return await self.state()

    async def enable(self, kind: str, expected_revision: int) -> ChatApproval:
        self._check()
        current = self.row or ChatApproval()
        if current.revision != expected_revision:
            raise chat_approval.StaleRevision(expected_revision)
        if kind not in current.kinds:
            current = ChatApproval(kinds=sorted({*current.kinds, kind}), revision=current.revision + 1, changed_at=CHANGED)
        self.row = current
        return current.model_copy()


@pytest.fixture
def store(monkeypatch) -> Store:
    fake = Store()
    for name in ("state", "disable", "enable"):
        monkeypatch.setattr(chat_approval, name, getattr(fake, name))
    return fake


@pytest.fixture
def users_api() -> Iterator[respx.MockRouter]:
    """The Studio Users API; it answers as the bound owner unless a test says otherwise."""
    with respx.mock(assert_all_called=False) as router:
        router.get(PROXY + "/v1/users/me", name="who").mock(return_value=httpx.Response(200, json=IDENTITY))
        yield router


@pytest.fixture
def who(users_api) -> respx.Route:
    return users_api.routes["who"]


@pytest.fixture
def client(monkeypatch, store, users_api) -> Iterator[TestClient]:
    from api.main import create_app

    monkeypatch.setattr(env, "audio_studio_owner", BINDING)
    monkeypatch.setattr(gateway_credentials.env, "apps_proxy_url", PROXY)
    app = create_app()
    try:
        yield TestClient(app)
    finally:
        install_caller_credentials(None)


def _code(response) -> str:
    return response.json()["detail"]["code"]


def _enable(client, kind: str, revision: int = 1, headers=OWNER_POST):
    return client.post(PATH + "/enable", headers=headers, json={"kind": kind, "expected_revision": revision})


def test_the_approvable_kinds_are_the_undoable_mail_actions_filing_tasks_and_calendar():
    assert set(get_args(proposals.ApprovableKind)) == proposals.APPROVABLE_KINDS
    assert proposals.APPROVABLE_KINDS == set(proposals.MAIL_ACTION_FOLDERS) | {"filing", "task", "google_task", "calendar"}
    assert not proposals.APPROVABLE_KINDS & set(NEVER_APPROVABLE)
    assert set(get_args(proposals.ProposalKind)) == proposals.APPROVABLE_KINDS | set(NEVER_APPROVABLE)


def test_nothing_is_approved_by_default_and_reading_creates_no_row(client, store, monkeypatch):
    monkeypatch.setattr(env, "audio_studio_owner", None)
    response = client.get(PATH, headers=HEADERS)
    assert response.status_code == 200
    assert response.json() == {"kinds": [], "revision": 1, "changed_at": None, "owner_bound": False}
    assert response.headers["cache-control"] == "no-store"
    assert store.row is None


def test_get_reports_the_approved_kinds_but_no_binding_value(client, store):
    store.row = ChatApproval(kinds=["task", "archive"], revision=3, changed_at=CHANGED)
    response = client.get(PATH, headers=HEADERS)
    body = response.json()
    assert (body["kinds"], body["revision"], body["owner_bound"]) == (["archive", "task"], 3, True)
    assert datetime.fromisoformat(body["changed_at"]) == CHANGED
    for value in (OWNER, ORGANIZATION, WORKSPACE, ORIGIN):
        assert value not in response.text


def test_a_stored_kind_that_may_never_be_approved_is_not_reported(client, store):
    store.row = ChatApproval(kinds=["send", "archive", "unsubscribe", "made_up"], revision=2)
    assert client.get(PATH, headers=HEADERS).json()["kinds"] == ["archive"]


@pytest.mark.parametrize("kind", sorted(proposals.APPROVABLE_KINDS))
def test_the_verified_owner_approves_a_kind_with_the_current_revision(client, store, who, kind):
    response = _enable(client, kind)
    assert response.status_code == 200
    assert (response.json()["kinds"], response.json()["revision"]) == ([kind], 2)
    assert response.headers["cache-control"] == "no-store"
    assert store.row.kinds == [kind]
    # One lookup serves the caller gate and the owner check.
    assert who.call_count == 1


@pytest.mark.parametrize("kind", [*NEVER_APPROVABLE, "delete", "made_up", "", None, 1])
def test_an_excluded_kind_cannot_be_approved_and_is_not_echoed(client, store, kind):
    from api.routers.api.v1.settings.chat.approvals import get_chat_approval_owner_verifier

    async def refuse_lookup(request):
        raise AssertionError("an invalid kind must not reach the owner check")

    client.app.dependency_overrides[get_chat_approval_owner_verifier] = lambda: refuse_lookup
    response = _enable(client, kind)
    assert response.status_code == 422
    assert _code(response) == "chat_approval_invalid"
    assert response.headers["cache-control"] == "no-store"
    if isinstance(kind, str) and kind:
        assert kind not in response.json()["detail"]["message"]
    assert store.row is None


@pytest.mark.parametrize("body", [
    {},
    {"kind": "archive"},
    {"kind": "archive", "expected_revision": 0},
    {"kind": "archive", "expected_revision": "1"},
    {"kind": "archive", "expected_revision": True},
    {"kind": "archive", "expected_revision": 1, "owner_scope": "other-scope-test-only"},
])
def test_an_invalid_body_is_refused(client, store, body):
    response = client.post(PATH + "/enable", headers=OWNER_POST, json=body)
    assert response.status_code == 422
    assert _code(response) == "chat_approval_invalid"
    assert "other-scope-test-only" not in response.text
    assert store.row is None


@pytest.mark.parametrize("change", [{"id": OTHER}, {"organization": {"id": OTHER}}, {"workspace": {"id": OTHER}}])
def test_another_identity_cannot_approve(client, store, who, change):
    who.mock(return_value=httpx.Response(200, json={**IDENTITY, **change}))
    response = _enable(client, "archive")
    assert response.status_code == 403
    assert _code(response) == "chat_approval_owner_required"
    assert store.row is None


@pytest.mark.parametrize("headers", [HEADERS, {**HEADERS, "origin": "https://other.example.test"}])
def test_the_owner_identity_without_the_bound_origin_cannot_approve(client, store, headers):
    response = _enable(client, "archive", headers=headers)
    assert response.status_code == 403
    assert _code(response) == "chat_approval_owner_required"
    assert store.row is None


def test_without_an_owner_binding_nothing_can_be_approved(client, store, monkeypatch):
    monkeypatch.setattr(env, "audio_studio_owner", None)
    response = _enable(client, "archive")
    assert response.status_code == 409
    assert _code(response) == "chat_approval_owner_unbound"
    assert store.row is None


def test_an_unverifiable_identity_fails_closed(client, store, who):
    who.mock(return_value=httpx.Response(500))
    response = _enable(client, "archive")
    assert response.status_code == 503
    assert response.json() == {"detail": "caller_identity_unavailable"}
    assert store.row is None


def test_a_stale_revision_is_a_conflict(client, store):
    store.row = ChatApproval(kinds=[], revision=3)
    response = _enable(client, "archive", revision=2)
    assert response.status_code == 409
    assert _code(response) == "chat_approval_conflict"
    assert store.row.kinds == [] and store.row.revision == 3


def test_a_turn_off_during_the_identity_lookup_wins_over_the_pending_turn_on(client, store, who):
    from api.owner_access import OwnerVerdict
    from api.routers.api.v1.settings.chat.approvals import get_chat_approval_owner_verifier

    page = client.get(PATH, headers=HEADERS).json()

    async def slow_owner(request):
        # Another tab withdraws the approval while this turn-on still waits for its identity.
        store.withdraw("archive")
        return OwnerVerdict.OWNER

    client.app.dependency_overrides[get_chat_approval_owner_verifier] = lambda: slow_owner
    response = _enable(client, "archive", revision=page["revision"])
    assert response.status_code == 409
    assert _code(response) == "chat_approval_conflict"
    assert store.row.kinds == [] and store.row.revision == page["revision"] + 1


@pytest.mark.parametrize("bound", [True, False])
def test_withdrawing_needs_no_identity_revision_or_binding_and_always_advances(client, store, users_api, monkeypatch, bound):
    from api.routers.api.v1.settings.chat.approvals import get_chat_approval_owner_verifier

    def refuse_lookup():
        raise AssertionError("withdrawing an approval must not look up an identity")

    if not bound:
        monkeypatch.setattr(env, "audio_studio_owner", None)
    client.app.dependency_overrides[get_chat_approval_owner_verifier] = refuse_lookup
    store.row = ChatApproval(kinds=["archive", "task"], revision=4)
    first = client.post(PATH + "/disable", headers=HEADERS, json={"kind": "archive"})
    second = client.post(PATH + "/disable", headers=HEADERS, json={"kind": "archive"})
    assert not users_api.calls
    assert first.status_code == second.status_code == 200
    assert first.json() == second.json() == WITHDRAWN_ARCHIVE
    assert (store.row.kinds, store.row.revision) == (["task"], 6)
    assert first.headers["cache-control"] == "no-store"


def test_withdrawing_without_a_row_advances_past_the_default(client, store):
    response = client.post(PATH + "/disable", headers=HEADERS, json={"kind": "calendar"})
    assert (response.status_code, response.json()) == (200, {"kind": "calendar", "approved": False})
    assert (store.row.kinds, store.row.revision) == ([], 2)


@pytest.mark.parametrize("agent_access_on", [False, True])
@pytest.mark.parametrize("stored", [["archive", "calendar", "task"], ["calendar", "task"], None])
def test_withdrawing_tells_the_caller_nothing_about_the_stored_approvals(client, store, users_api, monkeypatch, agent_access_on, stored):
    """Every caller may withdraw, so the answer never shows what stays approved (regression: it returned the full state)."""
    monkeypatch.setattr(agent_access, "is_enabled", AsyncMock(return_value=agent_access_on))
    if stored is not None:
        store.row = ChatApproval(kinds=stored, revision=7, changed_at=CHANGED)
    for headers in (HEADERS, {**OWNER_POST, "x-api-key": "workspace-key-test-only"}):
        response = client.post(PATH + "/disable", headers=headers, json={"kind": "archive"})
        # The same bytes whatever is stored: no other kind, no revision, no time of the last change.
        assert (response.status_code, response.json()) == (200, WITHDRAWN_ARCHIVE)
        assert "calendar" not in response.text and "task" not in response.text
    assert not users_api.calls
    assert store.row.kinds == [kind for kind in stored or [] if kind != "archive"]


@pytest.mark.parametrize("agent_access_on", [False, True])
def test_an_agent_caller_can_withdraw_but_neither_read_nor_approve(client, store, users_api, monkeypatch, agent_access_on):
    """The outside access switch changes nothing: an agent never reads or sets an approval."""
    monkeypatch.setattr(agent_access, "is_enabled", AsyncMock(return_value=agent_access_on))
    refusal = {"detail": "agent_operation_refused" if agent_access_on else "agent_access_disabled"}
    key = {**OWNER_POST, "x-api-key": "workspace-key-test-only"}
    store.row = ChatApproval(kinds=["archive"], revision=2)

    read = client.get(PATH, headers=key)
    assert (read.status_code, read.json()) == (403, refusal)
    approve = _enable(client, "task", revision=2, headers=key)
    assert (approve.status_code, approve.json()) == (403, refusal)
    assert store.row.kinds == ["archive"] and store.row.revision == 2

    withdraw = client.post(PATH + "/disable", headers=key, json={"kind": "archive"})
    assert (withdraw.status_code, withdraw.json()) == (200, WITHDRAWN_ARCHIVE)
    assert store.row.kinds == []
    assert not users_api.calls


@pytest.mark.parametrize("answer", [{**IDENTITY, "api_key": {"id": OWNER}}, None])
def test_a_key_or_refused_token_cannot_approve(client, store, who, answer):
    who.mock(return_value=httpx.Response(200, json=answer) if answer else httpx.Response(401))
    response = _enable(client, "archive")
    assert (response.status_code, response.json()) == (403, {"detail": "agent_access_disabled"})
    assert store.row is None


@pytest.mark.parametrize(("method", "path", "body"), [
    ("get", PATH, None),
    ("post", PATH + "/disable", {"kind": "archive"}),
    ("post", PATH + "/enable", {"kind": "archive", "expected_revision": 1}),
])
def test_a_storage_failure_fails_closed(client, store, method, path, body):
    store.failure = OperationalError("select", {}, Exception("down"))
    response = client.request(method, path, headers=OWNER_POST, json=body)
    assert response.status_code == 503
    assert _code(response) == "chat_approval_unavailable"
    assert response.headers["cache-control"] == "no-store"
