"""Validate mail rule inputs for creation and previews."""

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError

from api.mail.rule_schemas import RuleIn, RuleSnapshot
from api.routers.api.v1.mail.rules import RulePreviewIn, router


@pytest.mark.parametrize(("field", "value", "normalized"), [
    ("sender_domain", " @*.EXAMPLE.ORG ", "*.example.org"),
    ("except_sender_domain", "*.example.org", "*.example.org"),
    ("sender_address", " *@EXAMPLE.ORG ", "*@example.org"),
    ("except_sender_address", "billing@*", "billing@*"),
    ("subject_contains", "***SPAM***", "***SPAM***"),
    ("recipient", "*@example.org", "*@example.org"),
    ("sender_domain", "news.*.example.org", None),
    ("sender_domain", "*example.org", None),
    ("except_sender_domain", "*.news.*.example.org", None),
    ("except_sender_domain", "*.", None),
    ("sender_address", "*@*", None),
    ("except_sender_address", "**@**", None),
])
def test_sender_pattern_input(field, value, normalized):
    body = {"name": "Example", "account_id": "a", "archive": True, field: [value]}
    if normalized is None:
        with pytest.raises(ValidationError):
            RuleIn.model_validate(body)
        with pytest.raises(ValidationError):
            RulePreviewIn.model_validate(body | {"saved_rule_id": ""})
        with pytest.raises(ValidationError):
            RulePreviewIn.model_validate(body | {"saved_rule_id": "rule", "preview_draft": True})
        # Already stored values remain readable and can be used in a saved-rule preview.
        assert getattr(RuleSnapshot.model_validate(body | {"id": "rule", "version": 1}), field) == [value]
        assert getattr(RulePreviewIn.model_validate(body | {"saved_rule_id": "rule"}), field) == [value]
    else:
        assert getattr(RuleIn.model_validate(body), field) == [normalized]


def test_rule_creation_requires_one_action_on_both_routes():
    app = FastAPI()
    app.include_router(router, prefix="/rules")
    client = TestClient(app)
    body = {"name": "Example", "sender_domain": "example.org"}
    assert client.post("/rules", json=body).status_code == 422
    assert client.post("/rules/from-message", json=body | {
        "source_message_id": "synthetic", "source_account_id": "synthetic",
    }).status_code == 422
    # Two moving actions in one rule are refused.
    assert client.post("/rules", json=body | {"archive": True, "trash": True}).status_code == 422
    # A provider destination without an account is refused.
    assert client.post("/rules", json=body | {"provider_folder": "PROVIDER:abc", "provider_folder_name": "Projects"}).status_code == 422
    # A provider destination from another provider's account is refused by the accessor; the
    # schema-level checks above run before any database access.


def test_browser_route_shortens_a_provider_folder_name_above_the_shared_bound(monkeypatch):
    """The rule editor posts the picked folder's key and name; a name above the shared bound is
    shortened on save, not refused — no listed folder is unsaveable because of its name."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from api.mail import action_backends, action_capabilities
    from api.mail.provider_folders import ProviderFolder
    from api.routers.api.v1.mail import accounts, rules
    from db.models.mail_message import MAX_PROVIDER_DESTINATION_NAME_CHARS
    from db.models.mail_rule import MailRule

    app = FastAPI()
    app.include_router(rules.router, prefix="/rules")
    app.include_router(accounts.router, prefix="/accounts")
    client = TestClient(app)
    saved = {}

    async def fake_create(**values):
        saved.update(values)
        return MailRule(**values)

    long_name = "x" * (MAX_PROVIDER_DESTINATION_NAME_CHARS + 1)
    account = SimpleNamespace(provider="microsoft")
    backend = SimpleNamespace(list_folders=AsyncMock(return_value=[ProviderFolder(id="abc", name=long_name)]))
    monkeypatch.setattr(rules.mail_account, "get_account", AsyncMock(return_value=account))
    monkeypatch.setattr(action_capabilities, "require_action", AsyncMock())
    monkeypatch.setattr(action_backends, "folder_backend", lambda account: backend)
    monkeypatch.setattr(accounts.message_access, "stored_provider_folders", AsyncMock(return_value=[]))
    monkeypatch.setattr(rules.mail_rule, "create", fake_create)

    listing = client.get("/accounts/a/provider-folders")
    assert listing.status_code == 200
    [folder] = listing.json()
    assert folder["name"] == long_name
    response = client.post("/rules", json={
        "name": "Example", "sender_domain": "example.org", "account_id": "a",
        "provider_folder": folder["key"], "provider_folder_name": folder["name"],
    })
    assert response.status_code == 200
    expected = long_name[:MAX_PROVIDER_DESTINATION_NAME_CHARS - 1] + "…"
    assert saved["provider_folder_name"] == response.json()["provider_folder_name"] == expected
