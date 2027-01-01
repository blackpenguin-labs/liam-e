from datetime import UTC, date, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from db.accessors import agent_access
from db.models.mail_message import IMAP_RETIRED, MAX_FOLDER_KEY_BYTES, MailMessage

from api.routers.api.v1.mail import messages


def message(**kwargs):
    return MailMessage(id="m1", account_id="a1", provider_uid="1", **kwargs)


@pytest.fixture
def access(monkeypatch):
    page = AsyncMock(return_value=[])
    get = AsyncMock(return_value=None)
    insights = AsyncMock(return_value={})
    accounts = AsyncMock(return_value=[])
    monkeypatch.setattr(messages.message_access, "list_page", page)
    monkeypatch.setattr(messages.message_access, "get_message", get)
    monkeypatch.setattr(messages.mail_reference_snapshot, "read", AsyncMock(return_value=None))
    monkeypatch.setattr(messages.insight_access, "get_for_messages", insights)
    monkeypatch.setattr(messages.account_access, "list_accounts", accounts)
    monkeypatch.setattr(messages.filing_access, "for_messages", AsyncMock(return_value={}))
    sender = AsyncMock(return_value=True)
    monkeypatch.setattr(messages.newsletters, "sender_has_usable_route", sender)
    return SimpleNamespace(page=page, get=get, insights=insights, accounts=accounts, sender=sender)


def test_cursor_roundtrip():
    for dt in (datetime(2026, 1, 2, tzinfo=UTC), None):
        row = message(internal_date=dt)
        assert messages.decode_cursor(messages.encode_cursor(row)) == (dt or datetime(1970, 1, 1, tzinfo=UTC), row.id)


@pytest.mark.parametrize("cursor", ["!!!", "bm90LWRhdGV8aWQ", "MjAyNi0wMS0wMXw", "MjAyNi0wMS0wMXxpZA"])
def test_messages_list_rejects_bad_cursor(client, access, cursor):
    response = client.get("/api/v1/mail/messages", params={"cursor": cursor})
    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "cursor_invalid"
    access.page.assert_not_awaited()


def test_messages_list_maps_filters_to_accessor(client, access):
    response = client.get("/api/v1/mail/messages", params=[("account_id", "a1"), ("account_id", "a2"), ("unread", "true"), ("important", "true"), ("attachments", "true"), ("q", "Rechnung"), ("folder", "ARCHIVE")])
    assert response.status_code == 200
    access.page.assert_awaited_once_with(owner_view=True, folder="ARCHIVE", account_ids=["a1", "a2"], unread_only=True, important_only=True, with_attachments=True, query="Rechnung", before=None, limit=50, hide_filed=False, app_folder_id=None, app_label_id=None, provider_label_id=None)


def test_messages_list_accepts_500_search_characters(client, access):
    query = "ä" * 500
    response = client.get("/api/v1/mail/messages", params={"q": query})
    assert response.status_code == 200
    assert access.page.await_args.kwargs["query"] == query


def test_messages_list_rejects_long_search_without_echoing_it(client, access):
    query = "synthetic search ".ljust(501, "x")
    response = client.get("/api/v1/mail/messages", params={"q": query})
    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "mail_message_list_invalid"
    assert "synthetic search" not in response.text
    access.page.assert_not_awaited()


def test_messages_list_accepts_named_provider_folder(client, access):
    response = client.get("/api/v1/mail/messages", params=[("folder", "PROVIDER:child"), ("account_id", "a1")])
    assert response.status_code == 200
    access.page.assert_awaited_once_with(owner_view=True, folder="PROVIDER:child", account_ids=["a1"], unread_only=False, important_only=False, with_attachments=False, query="", before=None, limit=50, hide_filed=False, app_folder_id=None, app_label_id=None, provider_label_id=None)


def test_messages_list_accepts_folder_key_just_below_the_shared_limit(client, access):
    # One shared byte limit (MAX_FOLDER_KEY_BYTES) below the Postgres B-tree row limit applies to
    # moves and discovery: every key just below it stays filterable, however long an IMAP wire
    # name is.
    folder = "PROVIDER:" + "x" * (MAX_FOLDER_KEY_BYTES - len("PROVIDER:"))
    assert len(folder.encode()) == MAX_FOLDER_KEY_BYTES
    response = client.get("/api/v1/mail/messages", params=[("folder", folder), ("account_id", "a1")])
    assert response.status_code == 200
    assert access.page.await_args.kwargs["folder"] == folder


@pytest.mark.parametrize("suffix", ["x" * MAX_FOLDER_KEY_BYTES, "ä" * 1025])
def test_messages_list_filter_returns_mail_indexed_under_a_key_above_the_limit(client, access, suffix):
    # The byte limit applies to new moves and to discovery, not to reading: the filter also
    # accepts a key above MAX_FOLDER_KEY_BYTES (whether in bytes or in characters) and returns
    # the mail already indexed under it.
    folder = "PROVIDER:" + suffix
    assert len(folder.encode()) > MAX_FOLDER_KEY_BYTES
    access.page.return_value = [message(folder=folder)]
    response = client.get("/api/v1/mail/messages", params=[("folder", folder), ("account_id", "a1")])
    assert response.status_code == 200
    assert access.page.await_args.kwargs["folder"] == folder
    assert response.json()["items"][0]["folder"] == folder


@pytest.mark.parametrize("account_ids", [[], ["a1", "a2"]])
def test_messages_list_named_folder_needs_exactly_one_account(client, access, account_ids):
    params = [("folder", "PROVIDER:child"), *(("account_id", account) for account in account_ids)]
    response = client.get("/api/v1/mail/messages", params=params)
    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "folder_account_required"
    access.page.assert_not_awaited()


def test_messages_list_named_folder_stays_browser_only(client, access, monkeypatch):
    # An agent caller can list the inbox but cannot filter by private folder keys.
    monkeypatch.setattr(agent_access, "is_enabled", AsyncMock(return_value=True))
    headers = {"x-api-key": "workspace-key-test-only"}
    response = client.get("/api/v1/mail/messages", params={"folder": "INBOX"}, headers=headers)
    assert response.status_code == 200
    response = client.get("/api/v1/mail/messages", params=[("folder", "PROVIDER:child"), ("account_id", "a1")], headers=headers)
    assert response.status_code == 403
    assert response.json() == {"detail": "agent_operation_refused"}
    assert response.headers["cache-control"] == "no-store"
    access.page.assert_awaited_once()


@pytest.mark.parametrize("folder", ["IMPORTED_SPAM", "IMPORTED_TRASH", "PROVIDER:", "provider:child", "INBOX "])
def test_messages_list_rejects_unknown_folder(client, access, folder):
    response = client.get("/api/v1/mail/messages", params={"folder": folder})
    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "folder_invalid"
    access.page.assert_not_awaited()


def test_messages_list_sets_next_cursor_only_when_page_full(client, access):
    access.page.return_value = [message()]
    response = client.get("/api/v1/mail/messages", params={"limit": 1})
    assert response.status_code == 200
    cursor = response.json()["next_cursor"]
    assert messages.decode_cursor(cursor) == (datetime(1970, 1, 1, tzinfo=UTC), "m1")
    response = client.get("/api/v1/mail/messages", params={"limit": 2, "cursor": cursor})
    assert response.json()["next_cursor"] is None
    assert access.page.await_args.kwargs["before"] == (datetime(1970, 1, 1, tzinfo=UTC), "m1")
    assert access.page.await_args.kwargs["account_ids"] is None


def test_message_list_and_detail_expose_filing(client, access):
    access.page.return_value = [message()]
    access.get.return_value = message()
    messages.filing_access.for_messages.return_value = {"m1": messages.filing_access.Filing("folder", ["label"])}
    for data in (client.get('/api/v1/mail/messages').json()['items'][0], client.get('/api/v1/mail/messages/m1').json()):
        assert data['app_folder_id'] == 'folder'
        assert data['app_label_ids'] == ['label']


def test_message_get_includes_attachments_and_insight_deadline(client, access):
    access.get.return_value = message(sender="Ada <ada@example.test>", sender_address="ada@example.test", recipients_json='["bob@example.test"]', cc_json='["c@example.test"]', attachments_json='[{"name":"test.txt","size":12,"content_type":"text/plain"}]', list_unsubscribe="<https://example.test/unsubscribe>")
    access.insights.return_value = {"m1": SimpleNamespace(deadline=date(2026, 2, 3), needs_reply=True)}
    response = client.get("/api/v1/mail/messages/m1")
    assert response.status_code == 200
    data = response.json()
    assert data["sender_name"] == "Ada"
    assert data["sender_address"] == "ada@example.test"
    assert data["to"] == ["bob@example.test"] and data["cc"] == ["c@example.test"]
    assert data["attachments"] == [{"name": "test.txt", "size": 12, "content_type": "text/plain"}]
    assert data["deadline"] == "2026-02-03" and data["needs_reply"] is True
    assert data["can_unsubscribe"] is True
    assert data["chat_reference"] is True


def test_archived_newsletter_offers_no_unsubscribe(client, access):
    # Chat finds newsletter senders only in the inbox, so an archived mail cannot be unsubscribed there (#341).
    access.get.return_value = message(folder="ARCHIVE", list_unsubscribe="<https://example.test/unsubscribe>")
    access.insights.return_value = {}
    assert client.get("/api/v1/mail/messages/m1").json()["can_unsubscribe"] is False
    access.sender.assert_not_awaited()


def test_unsubscribe_follows_the_sender_the_chat_resolves(client, access):
    # The opened mail has a header, but the chat resolves the sender from its newest inbox mail.
    access.get.return_value = message(folder="INBOX", sender_address="news@example.test", list_unsubscribe="<https://example.test/u>")
    access.sender.return_value = False
    assert client.get("/api/v1/mail/messages/m1").json()["can_unsubscribe"] is False
    access.sender.assert_awaited_once_with("a1", "news@example.test")


def test_unverified_connector_mail_is_no_chat_reference(client, access):
    access.get.return_value = message(unverified_connector=True)
    assert client.get("/api/v1/mail/messages/m1").json()["chat_reference"] is False


@pytest.mark.parametrize("folder,category", [
    ("INBOX", "inbox"), ("ARCHIVE", "archive"), ("SENT", "sent"), ("TRASH", "trash"), ("SPAM", "spam"),
    ("IMAP_DELETED", "inbox"), ("IMAP_RETIRED", "archive"), ("PROVIDER:child", "named"),
])
def test_message_detail_returns_folder_category_not_the_raw_key(client, access, folder, category):
    # The detail never carries a raw PROVIDER: key, which names a private per-account mailbox.
    access.get.return_value = message(folder=folder)
    response = client.get("/api/v1/mail/messages/m1")
    assert response.status_code == 200
    assert response.json()["folder"] == category
    assert "PROVIDER:" not in response.text


def test_message_detail_hides_named_folder_key_from_agent_callers(client, access, monkeypatch):
    # An agent caller (workspace key, outside access on) reads the mail by ID and gets the
    # category only, never the raw key.
    monkeypatch.setattr(agent_access, "is_enabled", AsyncMock(return_value=True))
    access.get.return_value = message(folder="PROVIDER:Projects")
    response = client.get("/api/v1/mail/messages/m1", headers={"x-api-key": "workspace-key-test-only"})
    assert response.status_code == 200
    data = response.json()
    assert data["folder"] == "named"
    assert "PROVIDER:Projects" not in response.text
    assert "Projects" not in response.text


def test_missing_message_and_invalid_limits(client, access):
    assert client.get("/api/v1/mail/messages/missing").status_code == 404
    for limit in (0, 101):
        assert client.get("/api/v1/mail/messages", params={"limit": limit}).status_code == 422


def test_sent_search_is_explicit_and_never_offers_unsubscribe(client, access):
    row = message(folder="SENT", sender_address="owner@example.test", list_unsubscribe="<https://example.test/unsubscribe>")
    access.page.return_value = [row]
    response = client.get("/api/v1/mail/messages", params={"folder": "SENT", "q": "receipt"})
    assert response.status_code == 200 and response.json()["items"][0]["folder"] == "SENT"
    assert response.json()["items"][0]["provider_actions_read_only"] is True
    assert access.page.await_args.kwargs["folder"] == "SENT"
    access.get.return_value = row
    assert client.get("/api/v1/mail/messages/m1").json()["can_unsubscribe"] is False
    access.sender.assert_not_awaited()


def test_retired_imap_archive_row_stays_readable_without_provider_actions(client, access):
    row = message(folder=IMAP_RETIRED)
    access.page.return_value = [row]
    access.get.return_value = row
    response = client.get("/api/v1/mail/messages", params={"folder": "ARCHIVE"})
    assert response.status_code == 200
    assert response.json()["items"][0]["provider_actions_read_only"] is True
    detail = client.get("/api/v1/mail/messages/m1").json()
    assert detail["folder"] == "archive"
    assert detail["provider_actions_read_only"] is True


@pytest.mark.parametrize("suffix", ["?folder=SENT", "/m1", "/m1/original", "/m1/insight"])
def test_sent_mail_is_private_even_with_outside_access_enabled(client, access, monkeypatch, suffix):
    monkeypatch.setattr(agent_access, "is_enabled", AsyncMock(return_value=True))
    access.get.return_value = message(folder="SENT")
    compute = AsyncMock()
    monkeypatch.setattr(messages.insights, "get_or_compute", compute)
    response = client.get("/api/v1/mail/messages" + suffix, headers={"x-api-key": uuid4().hex})
    assert response.status_code == 403
    assert response.json()["detail"] == "agent_operation_refused"
    access.page.assert_not_awaited()
    access.insights.assert_not_awaited()
    compute.assert_not_awaited()
