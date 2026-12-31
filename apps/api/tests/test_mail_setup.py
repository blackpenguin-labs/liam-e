"""The setup read uses only chat-scoped index aggregates and existing filing metadata."""

import json
import logging
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from api.mail import setup, setup_topics
from api.mcp.exposure import BROWSER_ONLY_GET_OPERATIONS, read_only_get_operations
from api.mcp.registry import OPERATIONS
from db.accessors import agent_access, chat_settings, mail_account, mail_filing, mail_message, mail_rule
from db.models.mail_account import MailAccount
from db.models.mail_folder import MailFolder
from db.models.mail_rule import MailRule

PATH = "/api/v1/settings/setup"
TOPICS_PATH = PATH + "/topics"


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


def test_counted_suggestions_use_addresses_for_public_mail_providers(client, index):
    mail_message.setup_mail_stats.return_value = mail_message.SetupMailStats(
        [("x@gmail.com", 5), ("x@gmx.de", 4), ("x@web.de", 3)],
        [("gmail.com", 5), ("gmx.de", 4), ("web.de", 3), ("example.org", 2)], [], 0,
    )
    rules = client.get(PATH, params={"analyse": "true"}).json()["rules"]
    assert [r["value"] for r in rules if r["condition"] == "sender_domain"] == ["example.org"]
    assert [r["value"] for r in rules if r["condition"] == "sender_address"] == ["x@gmail.com", "x@gmx.de", "x@web.de"]


def test_counted_folder_suggestions_skip_domains_with_a_saved_address_folder(client, index):
    mail_rule.list_rules.return_value = [
        MailRule(name="Trips", sender_address=["rail@example.org", "x@example.net"], folder_id="trip"),
    ]
    rules = client.get(PATH, params={"analyse": "true"}).json()["rules"]
    assert not any(rule["target"]["kind"] == "folder" for rule in rules)


@pytest.mark.parametrize(("fields", "expected"), [
    ({"sender_domain": ["*.example.org"], "folder_id": "folder"},
     {"sender@news.example.org", "billing@example.org", "example.org"}),
    ({"sender_address": ["*@news.example.org"], "label_ids": ["label"]},
     {"billing@example.org", "news.example.org", "example.org"}),
    ({"sender_address": ["billing@*"], "folder_id": "folder"},
     {"sender@news.example.org", "billing@example.org", "news.example.org"}),
    ({"sender_address": ["*@*"], "folder_id": "folder"},
     {"sender@news.example.org", "billing@example.org", "news.example.org", "example.org"}),
])
def test_counted_suggestions_respect_stored_sender_patterns(client, index, fields, expected):
    mail_rule.list_rules.return_value = [MailRule(name="Existing", **fields)]
    mail_message.setup_mail_stats.return_value = mail_message.SetupMailStats(
        [("sender@news.example.org", 3), ("billing@example.org", 2)],
        [("news.example.org", 3), ("example.org", 2)], [], 0,
    )
    rules = client.get(PATH, params={"analyse": "true"}).json()["rules"]
    assert {rule["value"] for rule in rules} == expected


@pytest.fixture
def topic_provider(index, monkeypatch):
    monkeypatch.setattr(chat_settings, "granted_scope", AsyncMock(return_value=(4, ["granted"])))
    mail_account.list_for_ids.side_effect = lambda ids: [row for row in mail_account.list_for_ids.return_value if row.id in ids]
    monkeypatch.setattr(mail_message, "setup_topic_senders", AsyncMock(return_value=[
        mail_message.SetupTopicSender("x@gmail.com", 5, True, "Travel Club <x@gmail.com>", ["Spring trip"], "INBOX"),
        mail_message.SetupTopicSender("rail@example.org", 4, False, "Rail <rail@example.org>", ["Train tickets"], "INBOX"),
        mail_message.SetupTopicSender("shop@example.org", 3, False, "", ["Receipt"], "ARCHIVE"),
        mail_message.SetupTopicSender("bus@example.net", 2, False, "", [], "INBOX"),
    ]))
    monkeypatch.setattr(mail_message, "setup_provider_names", AsyncMock(return_value=(
        [("granted", "INBOX"), ("granted", "ARCHIVE")], ["Bookings"],
    )))
    monkeypatch.setattr(setup_topics, "_live_names", AsyncMock(return_value=({"PROVIDER:trips": "Journeys"}, ["Trips"])))
    monkeypatch.setattr(setup_topics, "model_recipient", Mock(return_value="mistral"))
    provider = Mock(prepare=AsyncMock(), complete=AsyncMock(return_value='{"topics":[]}'))
    monkeypatch.setattr(setup_topics, "chat_provider", Mock(return_value=provider))
    return provider


@pytest.mark.parametrize("covered_address", ["SHOP@EXAMPLE.ORG", "SHOP@*"])
def test_topics_resolve_sender_numbers_and_current_filing_state(client, topic_provider, covered_address):
    mail_filing.list_destinations.side_effect = [
        [MailFolder(id="old", kind="label", name="Receipts")],
        [MailFolder(id="trip", kind="folder", name="TRAVEL")],
    ]
    mail_rule.list_rules.return_value = [
        MailRule(name="Already covered", sender_address=[covered_address, "other@example.net"], folder_id="old"),
    ]
    topic_provider.complete.return_value = json.dumps({"topics": [
        {"name": "Travel", "kind": "folder", "reason": "Trip bookings", "senders": [1, 2, 1, 3, 900]},
        {"name": "Transport", "kind": "folder", "reason": "Public transport", "senders": [2, 4]},
        {"name": "Receipts", "kind": "label", "reason": "Receipts", "senders": [900]},
    ]})
    response = client.post(TOPICS_PATH, json={"recipient": "mistral", "locale": "en"})
    assert response.status_code == 200 and response.headers["Cache-Control"] == "no-store"
    assert response.json() == {"topics": [
        {"name": "TRAVEL", "target": {"kind": "folder", "name": "TRAVEL", "existing_id": "trip"},
         "reason": "Trip bookings", "senders": ["x@gmail.com", "rail@example.org"], "count": 9},
        {"name": "Transport", "target": {"kind": "folder", "name": "Transport", "existing_id": None},
         "reason": "Public transport", "senders": ["bus@example.net"], "count": 2},
    ]}
    mail_message.setup_topic_senders.assert_awaited_once_with(["granted"])
    mail_message.setup_provider_names.assert_awaited_once_with(["granted"])
    mail_account.list_for_ids.assert_awaited_once_with(["granted"])
    setup_topics._live_names.assert_awaited_once()
    assert setup_topics._live_names.call_args.args[0].id == "granted"
    payload = json.loads(topic_provider.complete.call_args.kwargs["messages"][1]["content"])
    assert payload["senders"][0] == {
        "number": 1, "name": "Travel Club", "address": "x@gmail.com", "count": 5,
        "subjects": ["Spring trip"], "newsletter": True, "main_provider_folder": "Inbox",
    }
    assert {key: value for key, value in payload.items() if key != "senders"} == {
        "app_folders": [], "app_labels": ["Receipts"], "provider_folders": ["Archive", "Inbox", "Journeys"],
        "provider_labels": ["Bookings", "Trips"],
    }
    mail_filing.create_destination.assert_not_awaited()
    mail_rule.create.assert_not_awaited()


@pytest.mark.parametrize("failure,kind", [
    (RuntimeError("Private subject"), "RuntimeError"),
    ('{"topics":[{"name":"Private subject","kind":"mailbox"}]}', "ValidationError"),
    ('{"topics":[{"name":"Private subject","kind":"label","reason":"Proof","senders":[true]}]}', "ValidationError"),
])
def test_failed_topic_analysis_logs_one_kind_and_preserves_counted_suggestions(client, topic_provider, caplog, failure, kind):
    if isinstance(failure, Exception):
        topic_provider.complete.side_effect = failure
    else:
        topic_provider.complete.return_value = failure
    before = client.get(PATH, params={"analyse": "true"}).json()
    response = client.post(TOPICS_PATH, json={"recipient": "mistral"})
    assert response.status_code == 503
    assert response.json() == {"detail": "mail_setup_topics_unavailable"}
    assert client.get(PATH, params={"analyse": "true"}).json() == before
    warnings = [record.getMessage() for record in caplog.records
                if record.levelno == logging.WARNING and record.name.endswith(".settings.setup")]
    assert warnings == [f"Setup topic analysis failed: {kind}"]
    assert "Private subject" not in caplog.text


@pytest.mark.parametrize("change", ["grant", "recipient"])
def test_topics_recheck_grant_and_recipient_after_model_and_validation_reads(client, topic_provider, change):
    async def read_rules():
        if change == "grant":
            # A revoke followed by a re-grant still changes the revision.
            chat_settings.granted_scope.return_value = (6, ["granted"])
        else:
            setup_topics.model_recipient.return_value = "openai_compatible:https://model.example.test"
        return []

    mail_rule.list_rules.side_effect = read_rules
    response = client.post(TOPICS_PATH, json={"recipient": "mistral"})
    assert response.status_code == 409
    assert response.json()["detail"] == ("mail_setup_scope_changed" if change == "grant" else "preference_recipient_changed")
    topic_provider.complete.assert_awaited_once()


def test_topics_require_confirmed_recipient_and_grant_before_sending(client, topic_provider):
    response = client.post(TOPICS_PATH, json={"recipient": "openai_compatible:https://model.example.test"})
    assert response.status_code == 409 and response.json()["detail"] == "preference_recipient_changed"
    mail_message.setup_topic_senders.assert_not_awaited()
    chat_settings.granted_scope.side_effect = [(4, ["granted"]), (5, [])]
    response = client.post(TOPICS_PATH, json={"recipient": "mistral"})
    assert response.status_code == 409 and response.json()["detail"] == "mail_setup_scope_changed"
    topic_provider.complete.assert_not_awaited()


@pytest.mark.parametrize("enabled,detail", [(False, "agent_access_disabled"), (True, "agent_operation_refused")])
def test_topics_are_browser_only(client, topic_provider, monkeypatch, enabled, detail):
    monkeypatch.setattr(agent_access, "is_enabled", AsyncMock(return_value=enabled))
    response = client.post(TOPICS_PATH, json={"recipient": "mistral"}, headers={"x-api-key": "test-only"})
    assert response.status_code == 403 and response.json() == {"detail": detail}
    topic_provider.complete.assert_not_awaited()
    assert "mail_setup_topics" not in read_only_get_operations(client.app)
    assert "mail_setup_topics" not in {operation.operation_id for operation in OPERATIONS}
