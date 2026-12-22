"""Both rule-creation routes reject a rule without any action."""

from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.routers.api.v1.mail.rules import router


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


def test_browser_route_accepts_the_shared_name_bound_on_provider_folder_names():
    from db.models.mail_message import MAX_PROVIDER_DESTINATION_NAME_CHARS

    app = FastAPI()
    app.include_router(router, prefix="/rules")
    client = TestClient(app)
    body = {"name": "Example", "sender_domain": "example.org", "account_id": "a", "provider_folder": "PROVIDER:abc"}
    # A path above the shared bound is rejected by the schema before any database access.
    too_long = "x" * (MAX_PROVIDER_DESTINATION_NAME_CHARS + 1)
    response = client.post("/rules", json=body | {"provider_folder_name": too_long})
    assert response.status_code == 422
    assert any(error["loc"][-1] == "provider_folder_name" for error in response.json()["detail"])
