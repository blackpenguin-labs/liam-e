"""The setup read uses only chat-scoped index aggregates and existing filing metadata."""

from unittest.mock import AsyncMock

import httpx
import pytest

from api.mail import setup
from api.mcp.exposure import BROWSER_ONLY_GET_OPERATIONS, read_only_get_operations
from api.mcp.registry import OPERATIONS
from db.accessors import agent_access, chat_settings, mail_account, mail_filing, mail_message, mail_rule
from db.models.mail_account import MailAccount
from db.models.mail_folder import MailFolder
from db.models.mail_rule import MailRule

PATH = "/api/v1/settings/setup"


@pytest.fixture
def index(monkeypatch):
    general = MailAccount(id="granted", display_name="Granted", email_address="granted@example.test")
    empty = MailAccount(id="empty", email_address="empty@example.test")
    for module, name, value in (
        (chat_settings, "granted_ids", ["empty", "granted"]),
        (mail_account, "list_for_ids", [empty, general]),
        (mail_message, "setup_counts", {"granted": 3}),
        (mail_message, "setup_sent_accounts", {"granted"}),
        (mail_message, "setup_mail_stats", mail_message.SetupMailStats(
            [("sender@example.org", 2)], [("example.org", 2)], [("Travel", 1)], 1)),
        (mail_filing, "list_destinations", []),
        (mail_rule, "list_rules", []),
    ):
        monkeypatch.setattr(module, name, AsyncMock(return_value=value))
    for module, method in ((mail_filing, "create_destination"), (mail_rule, "create"), (mail_message, "upsert_message"),
                           (httpx.AsyncClient, "send")):
        monkeypatch.setattr(module, method, AsyncMock(side_effect=AssertionError("setup read attempted a write or network request")))


def test_overview_reads_counts_with_zeroes_but_waits_for_explicit_analysis(client, index):
    response = client.get(PATH)
    assert response.status_code == 200 and response.headers["Cache-Control"] == "no-store"
    assert response.json() == {"accounts": [
        {"id": "empty", "name": "empty@example.test", "count": 0, "has_sent_mail": False},
        {"id": "granted", "name": "Granted", "count": 3, "has_sent_mail": True},
    ], "destinations": [], "rules": []}
    mail_account.list_for_ids.assert_awaited_once_with(["empty", "granted"])
    mail_message.setup_counts.assert_awaited_once_with(["empty", "granted"])
    mail_message.setup_mail_stats.assert_not_awaited()

    response = client.get(PATH, params={"analyse": "true"})
    assert response.status_code == 200
    result = response.json()
    assert {(row["reason"], row["count"]) for row in result["destinations"]} == {
        ("newsletter", 1), ("sender_domain", 2), ("sender_address", 2), ("provider_label", 1),
    }
    assert {row["condition"] for row in result["rules"]} == {"newsletter", "sender_domain", "sender_address"}
    assert all(row["target"]["existing_id"] is None for row in result["rules"])
    mail_message.setup_mail_stats.assert_awaited_once_with(["empty", "granted"])


def test_deduplication_preserves_existing_targets_and_respects_rule_conditions(client, index):
    mail_filing.list_destinations.return_value = [
        MailFolder(id="existing", kind="label", name="NEWSLETTER"),
        MailFolder(id="renamed", kind="folder", name="Edited name"),
    ]
    mail_rule.list_rules.return_value = [
        MailRule(name="Equivalent", sender_domain=["@EXAMPLE.ORG"], folder_id="renamed", is_active=False),
        MailRule(name="Different condition", sender_address=["sender@example.org"], newsletter=True, label_ids=["existing"]),
    ]
    result = client.get(PATH, params={"analyse": "true"}).json()
    assert {row["name"] for row in result["destinations"]} == {"Travel", "sender@example.org"}
    assert [row["condition"] for row in result["rules"]] == ["newsletter", "sender_address"]
    assert result["rules"][0]["target"] == {"name": "NEWSLETTER", "kind": "label", "existing_id": "existing"}


def test_all_seven_eligible_destinations_get_a_rule_within_destination_caps(client, index):
    values = [(f"sample-{n}", 99 - n) for n in range(30)]
    mail_message.setup_mail_stats.return_value = mail_message.SetupMailStats(
        [(f"sender@{value}.example", count) for value, count in values],
        [(f"{value}.example", count) for value, count in values], values, 1)
    result = client.get(PATH, params={"analyse": "true"}).json()
    for kind, cap in setup.MAX_DESTINATIONS.items():
        assert sum(row["kind"] == kind for row in result["destinations"]) == cap
    eligible = {
        (row["kind"], row["name"], row["reason"], row["count"])
        for row in result["destinations"] if row["reason"] != "provider_label"
    }
    rule_targets = {
        (rule["target"]["kind"], rule["target"]["name"], rule["condition"], rule["count"])
        for rule in result["rules"]
    }
    assert len(result["rules"]) == len(eligible) == 7
    assert rule_targets == eligible


def test_scope_revocation_during_analysis_discards_results(client, index):
    chat_settings.granted_ids.side_effect = [["granted"], []]
    response = client.get(PATH, params={"analyse": "true"})
    assert response.status_code == 409 and response.json() == {"detail": "mail_setup_scope_changed"}


@pytest.mark.parametrize("enabled,detail", [(False, "agent_access_disabled"), (True, "agent_operation_refused")])
def test_setup_stays_out_of_agent_inventories(client, monkeypatch, enabled, detail):
    monkeypatch.setattr(agent_access, "is_enabled", AsyncMock(return_value=enabled))
    monkeypatch.setattr(setup, "overview", AsyncMock(side_effect=AssertionError("agent reached setup")))
    response = client.get(PATH, params={"analyse": "true"}, headers={"x-api-key": "test-only"})
    assert response.status_code == 403 and response.json() == {"detail": detail}
    assert "mail_setup_get" in BROWSER_ONLY_GET_OPERATIONS
    assert "mail_setup_get" not in read_only_get_operations(client.app)
    assert "mail_setup_get" not in {operation.operation_id for operation in OPERATIONS}
