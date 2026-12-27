"""A provider listing can name a mail by an id that no request or query can carry (#524).

Such a mail is left out before it is asked for: the rest of the listing is read and the cursor
moves on. The id is U+0000 or half a surrogate pair here; every other value is synthetic.
"""

import json
import logging
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import httpx
import pytest
from db.models.mail_account import MailAccount
from db.models.mail_sync_state import MailSyncState

from api.mail import backfill, connectors, service, sync_connector, sync_gmail
from api.mail.sync_types import HistoryRequest, SyncChanges

pytestmark = pytest.mark.anyio
NUL, HALF = "\x00", "\ud83d"
UNSTORABLE = [f"hidden{NUL}id", f"hidden{HALF}id"]
STAMP = datetime(2026, 12, 1, 12, tzinfo=UTC)
PAGE = HistoryRequest("SENT", int(STAMP.timestamp()) - 60, int(STAMP.timestamp()) + 60, 10, 100)


def account(provider, auth_type="oauth2"):
    return MailAccount(provider=provider, auth_type=auth_type, email_address="owner@example.test")


def answer(payload):
    """A provider answer as it arrives: JSON text, which writes both characters as escapes."""
    return httpx.Response(200, content=json.dumps(payload).encode(), headers={"Content-Type": "application/json"})


def gmail(monkeypatch, listing, *, labels, date=STAMP):
    """A Gmail that lists ``listing`` and refuses every id it is asked for but an ordinary one.
    Returns the ids it was asked for."""
    asked = []

    def respond(request):
        name = request.url.path.rsplit("/", 1)[-1]
        if name in listing:
            return answer(listing[name])
        asked.append(name)
        if not name.isalnum():
            return httpx.Response(400)
        return answer({"id": name, "threadId": "t", "labelIds": labels, "internalDate": int(date.timestamp()) * 1000})

    client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(respond), **kw))
    monkeypatch.setattr(service, "load_credentials", AsyncMock(return_value={}))
    monkeypatch.setattr(service, "valid_access_token", AsyncMock(return_value="test-only"))
    return asked


def refs(*uids):
    return [{"id": uid} for uid in uids]


async def test_gmail_poll_reads_the_changes_around_an_id_no_request_can_carry(monkeypatch):
    events = [{"messagesAdded": [{"message": ref} for ref in refs("a", *UNSTORABLE, "b")]},
              {"messagesDeleted": [{"message": ref} for ref in refs("gone", f"hidden{HALF}gone")]}]
    asked = gmail(monkeypatch, {"history": {"historyId": "9", "history": events}}, labels=["INBOX"])

    changes = await sync_gmail.fetch_changes(account("google"), cursor="7", folders=["INBOX"], limit=10, max_body_chars=100)

    assert sorted(asked) == ["a", "b"]
    assert sorted(row["provider_uid"] for row in changes.upserts) == ["a", "b"]
    # The cursor is the one after this page. A deleted mail the index cannot hold was never stored.
    assert (changes.cursor, changes.moved_out, changes.deleted) == ("9", ["gone"], {"gone"})
    assert changes.unstorable_ids == 2


async def test_gmail_first_listing_reads_the_mails_around_an_id_no_request_can_carry(monkeypatch):
    asked = gmail(monkeypatch, {"profile": {"historyId": "9"}, "messages": {"messages": refs("a", *UNSTORABLE, "b")}}, labels=["INBOX"])

    changes = await sync_gmail.fetch_changes(account("google"), cursor="", folders=["INBOX"], limit=10, max_body_chars=100)

    assert sorted(asked) == ["a", "b"]
    assert sorted(row["provider_uid"] for row in changes.upserts) == ["a", "b"]
    assert (changes.full_rebuild, changes.cursor, changes.unstorable_ids) == (True, "9", 2)


async def test_gmail_history_page_reads_the_mails_around_an_id_no_request_can_carry(monkeypatch):
    asked = gmail(monkeypatch, {"messages": {"messages": refs("a", *UNSTORABLE, "b"), "nextPageToken": "next"}}, labels=["SENT"])
    known = AsyncMock(return_value={})
    monkeypatch.setattr(sync_gmail.mail_message, "known_uids", known)

    page = await sync_gmail.fetch_history(account("google"), PAGE)

    assert asked == ["a", "b"] and known.await_args.kwargs["candidates"] == ["a", "b"]
    assert [(row["provider_uid"], row["folder"]) for row in page.rows] == [("a", "SENT"), ("b", "SENT")]
    assert (page.cursor, page.unstorable_ids) == ("next", 2)


async def test_history_import_publishes_the_page_and_its_continuation_without_such_a_mail(monkeypatch, caplog):
    owner = account("google")
    state = MailSyncState(account_id=owner.id, status="ok", cursor="7")
    recent = datetime.now(UTC) - timedelta(hours=1)
    asked = gmail(monkeypatch, {"messages": {"messages": refs("a", *UNSTORABLE, "b"), "nextPageToken": "next"}}, labels=["INBOX"], date=recent)
    stored, defer = AsyncMock(return_value=[]), AsyncMock()

    @asynccontextmanager
    async def transaction(account, claimed):
        yield object(), claimed

    monkeypatch.setattr(backfill.env, "mail_backfill_days", 30)
    monkeypatch.setattr(backfill.mail_sync_state, "claim_backfill", AsyncMock(return_value=state))
    monkeypatch.setattr(backfill.mail_sync_state, "backfill_transaction", transaction)
    monkeypatch.setattr(backfill.mail_sync_state, "defer_backfill", defer)
    monkeypatch.setattr(backfill.mail_message, "known_uids", AsyncMock(return_value={}))
    monkeypatch.setattr(backfill.mail_message, "insert_history", stored)

    with caplog.at_level(logging.WARNING):
        await backfill.run_page(owner)

    defer.assert_not_awaited()
    assert asked == ["a", "b"] and [row["provider_uid"] for row in stored.await_args.args[2]] == ["a", "b"]
    # The inbox comes first. The next run asks for the page after this one, not for this one again.
    assert json.loads(state.backfill_cursor)["pages"]["INBOX"] == "next"
    skipped = [record.getMessage() for record in caplog.records]
    assert skipped == ["Mail history: mail skipped, the index cannot hold it (id)"] * 2
    assert "hidden" not in caplog.text


def connector(monkeypatch, threads, *, labels, token=""):
    """A Studio connector that lists ``threads``. A request is sent as UTF-8 JSON, as the real
    client sends it, so a thread id with half a surrogate pair cannot even be asked for.
    Returns the thread ids it was asked for."""
    asked = []

    async def call(provider, tool, args):
        json.dumps(args, ensure_ascii=False).encode()
        if tool == "search_threads":
            return {"threads": refs(*threads), "nextPageToken": token}
        asked.append(args["threadId"])
        if NUL in args["threadId"]:
            raise httpx.HTTPStatusError("refused", request=httpx.Request("POST", "https://connector.example"), response=httpx.Response(400))
        return {"id": args["threadId"], "messages": [{"id": "m-" + args["threadId"], "date": STAMP.isoformat(), "labelIds": labels}]}

    monkeypatch.setattr(sync_connector.connectors, "call_read_tool_json", call)
    monkeypatch.setattr(sync_connector.message_access, "known_uids", AsyncMock(return_value={}))
    return asked


async def test_connector_poll_reads_the_threads_around_an_id_no_request_can_carry(monkeypatch):
    asked = connector(monkeypatch, ["one", *UNSTORABLE, "two"], labels=["INBOX"])

    changes = await sync_connector.fetch_changes(account("gmail", connectors.CONNECTOR), cursor="", folders=["INBOX"], limit=10, max_body_chars=100)

    assert asked == ["one", "two"] and [row["provider_uid"] for row in changes.upserts] == ["m-one", "m-two"]
    # Such a thread is not kept for a retry either: asking again could never work.
    assert (changes.deferred_threads, changes.unstorable_ids) == ([], 2)
    assert changes.cursor == str(int(STAMP.timestamp()))


async def test_connector_history_page_reads_the_threads_around_an_id_no_request_can_carry(monkeypatch):
    asked = connector(monkeypatch, ["one", *UNSTORABLE, "two"], labels=["SENT"], token="next")

    page = await sync_connector.fetch_history(account("gmail", connectors.CONNECTOR), PAGE)

    assert asked == ["one", "two"] and [(row["provider_uid"], row["folder"]) for row in page.rows] == [("m-one", "SENT"), ("m-two", "SENT")]
    assert (page.cursor, page.unstorable_ids) == ("next", 2)


def test_the_count_of_such_threads_survives_combining_two_reads_of_a_mailbox():
    current, later = SyncChanges(unstorable_ids=1), SyncChanges(unstorable_ids=2)
    sync_connector.merge_observations(current, later)
    assert current.unstorable_ids == 3
