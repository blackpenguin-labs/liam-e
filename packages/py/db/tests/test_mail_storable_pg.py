"""Contract: one mail the index cannot hold never costs the page it came with (#524)."""

import asyncio
import base64
import json
import logging
import os
from datetime import UTC, datetime
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import select

from api.mail import backfill, sync, sync_connector, sync_gmail, sync_graph, sync_imap
from api.mail.sync_types import MAX_HEADER_CHARS, HistoryPage, SyncChanges
from db import engine
from db.accessors import mail_account, mail_message, mail_sync_state
from db.models.mail_job import MailJob

pytestmark = pytest.mark.skipif(not os.getenv("RUN_PG_CONTRACT"), reason="RUN_PG_CONTRACT is not set")

NUL, HALF = "\x00", "\ud83d"
DATE = datetime(2026, 3, 1, 12, tzinfo=UTC)
ORDINARY = dict(subject="Größe der Lieferung 東京 🙂", sender="Erika Beispiel <erika@example.org>",
                sender_address="erika@example.org", body_text="Zeile eins\nZeile zwei 🙂", snippet="Zeile eins",
                rfc_message_id="<m1@example.org>", recipients_json='["owner@example.test"]', thread_id="AAQkAGI2-thread_1=")


def row(uid, **fields):
    return {"folder": "INBOX", "provider_uid": uid, "internal_date": DATE, "html_version": 1, **ORDINARY, **fields}


def long_value():
    """Random, so the index entry does not shrink under compression."""
    return "hidden" + "".join(uuid4().hex for _ in range(150))


def long_address():
    return long_value() + "@example.org"


def refused_rows():
    """One row per limit of the database, with the reason each is refused for. Every value is
    marked ``hidden``: none of it may reach a log line."""
    return [
        ("22021", row("character", subject=f"hidden{NUL}subject")),                # no text value holds U+0000
        ("22000", row("encoding", body_text=f"hidden {HALF} body")),              # half a surrogate pair has no UTF-8 form: the driver refuses it
        ("54000", row("index-entry", sender_address=long_address())),             # a B-tree entry has a maximum size
        ("54000", row("search-vector", subject=" ".join(f"hidden{i:07d}" for i in range(140_000)))),  # and so has a tsvector
        # The provider's own ids are stored as they came or not at all. A thread id is refused with its row.
        ("22021", row("thread-character", thread_id=f"hidden{NUL}thread")),
        ("22000", row("thread-encoding", thread_id=f"hidden{HALF}thread")),
        ("54000", row(long_value())),                                              # the id is part of a unique index
        # An id no query can take is left out before the queries that bind the ids of the whole page.
        ("id", row(f"hidden{NUL}id")),
        ("id", row(f"hidden{HALF}id")),
    ]


def stored_values(message):
    return {key: getattr(message, key) for key in ORDINARY}


def test_live_page_is_stored_without_the_mails_the_database_refuses(pg_db, monkeypatch, caplog):
    refused = refused_rows()
    # A provider also names mail it only reports on: gone, read or starred. Such an id matches no stored row.
    pages = [SyncChanges(full_rebuild=True, cursor="first", upserts=[row("before"), *(mail for _, mail in refused), row("after")],
                         moved_out=[f"hidden{NUL}gone"], read_updates={f"hidden{HALF}read": True}, flag_updates={f"hidden{NUL}star": True}),
             SyncChanges(cursor="second", upserts=[row("later")])]
    monkeypatch.setattr(sync_graph, "fetch_changes", AsyncMock(side_effect=pages))

    async def run():
        account = await mail_account.create_account(provider="microsoft", auth_type="oauth2", email_address="owner@example.test")
        with caplog.at_level(logging.WARNING):
            first = await sync.sync_account(account.id)
        assert (first.status, first.synced, first.error_code) == ("ok", 2, "")
        state = await mail_sync_state.get_state(account.id)
        assert (state.status, state.cursor, state.last_error) == ("ok", "first", "")
        known = await mail_message.known_uids(account.id, "INBOX")
        assert known.keys() == {"before", "after"} and sorted(first.new_message_ids) == sorted(known.values())
        # Negative case: the ordinary mails around them are stored exactly as they came.
        for local_id in known.values():
            stored = await mail_message.get_message(local_id)
            assert stored_values(stored) == ORDINARY and stored.internal_date == DATE
        assert len(await mail_message.list_page(query="Lieferung")) == 2
        skipped = [record.getMessage() for record in caplog.records if "Mail skipped" in record.getMessage()]
        assert sorted(skipped) == sorted(f"Mail skipped: the index cannot hold it ({reason})" for reason, _ in refused)
        assert "hidden" not in caplog.text
        async with engine.get_session_maker()() as session:
            assert list(await session.scalars(select(MailJob.kind))) == ["insights"]
        # The cursor moved on, so the next poll reads what comes after and not the same page again.
        second = await sync.sync_account(account.id)
        assert (second.status, second.synced) == ("ok", 1)
        assert (await mail_sync_state.get_state(account.id)).cursor == "second"
        assert (await mail_message.known_uids(account.id, "INBOX")).keys() == {"before", "after", "later"}
        await engine.dispose_engine()

    asyncio.run(run())


def test_a_stored_mail_keeps_its_values_when_its_refresh_is_refused(pg_db, monkeypatch):
    pages = [SyncChanges(full_rebuild=True, cursor="first", upserts=[row("kept"), row("other")]),
             # Read and star state also arrive beside the rows (IMAP flags, a connector's labels).
             SyncChanges(cursor="second", upserts=[row("kept", subject=f"hidden{NUL}subject", is_read=True),
                                                    row("other", subject="Changed", is_read=True)],
                         read_updates={"kept": True, "other": True}, flag_updates={"kept": True, "other": True})]
    monkeypatch.setattr(sync_graph, "fetch_changes", AsyncMock(side_effect=pages))

    async def run():
        account = await mail_account.create_account(provider="microsoft", auth_type="oauth2", email_address="owner@example.test")
        assert (await sync.sync_account(account.id)).status == "ok"
        before = await mail_message.known_uids(account.id, "INBOX")
        result = await sync.sync_account(account.id)
        assert (result.status, result.synced, result.new_message_ids) == ("ok", 1, [])
        assert (await mail_sync_state.get_state(account.id)).cursor == "second"
        assert await mail_message.known_uids(account.id, "INBOX") == before
        kept, other = [await mail_message.get_message(before[uid]) for uid in ("kept", "other")]
        # Nothing of the refused refresh is stored, not even the fields the database would take.
        assert stored_values(kept) == ORDINARY and (kept.is_read, kept.is_flagged) == (False, False)
        assert other.subject == "Changed" and (other.is_read, other.is_flagged) == (True, True)
        await engine.dispose_engine()

    asyncio.run(run())


def test_a_stored_mail_stays_in_its_folder_when_its_refresh_is_refused(pg_db, monkeypatch):
    """A label provider's mail back in the inbox moves its stored row there, and changes that
    row's labels, before the mail itself is written."""
    labelled = dict(labels_json='["INBOX", "STARRED"]', is_read=True, is_flagged=True)
    pages = [SyncChanges(full_rebuild=True, cursor="1", upserts=[row("kept"), row("other")]),
             SyncChanges(cursor="2", moved_out=["kept", "other"]),
             SyncChanges(cursor="3", upserts=[row("kept", subject=f"hidden{NUL}subject", **labelled),
                                               row("other", subject="Changed", **labelled)])]
    monkeypatch.setattr(sync_gmail, "fetch_changes", AsyncMock(side_effect=pages))

    async def run():
        account = await mail_account.create_account(provider="google", auth_type="oauth2", email_address="owner@example.test")
        for _ in range(2):
            assert (await sync.sync_account(account.id)).status == "ok"
        archived = await mail_message.known_uids(account.id, "ARCHIVE")
        assert archived.keys() == {"kept", "other"}
        before = await mail_message.get_message(archived["kept"])
        result = await sync.sync_account(account.id)
        assert (result.status, result.synced) == ("ok", 1)
        assert (await mail_sync_state.get_state(account.id)).cursor == "3"
        # The ordinary mail is back in the inbox under its row. The refused one is where and as it was.
        assert await mail_message.known_uids(account.id, "INBOX") == {"other": archived["other"]}
        assert await mail_message.known_uids(account.id, "ARCHIVE") == {"kept": archived["kept"]}
        kept, other = [await mail_message.get_message(archived[uid]) for uid in ("kept", "other")]
        assert stored_values(kept) == ORDINARY
        assert (kept.labels_json, kept.is_read, kept.is_flagged) == (before.labels_json, False, False)
        assert (other.subject, other.is_read, other.is_flagged) == ("Changed", True, True)
        await engine.dispose_engine()

    asyncio.run(run())


def parsed_rows():
    """The same unstorable mail through each provider parser. Raw IMAP bytes cannot carry half a
    surrogate pair, so that mail holds U+0000 in its place."""
    def mail(char):
        return f"Quar{char}terly report " + "s" * 5_000, f"Sen{char}der <{long_address()}>"

    body = f"First{NUL} line"
    subject, sender = mail(HALF)
    raw_subject, raw_sender = mail(NUL)
    data = base64.urlsafe_b64encode(body.encode()).decode()
    return [
        dict(sync_imap.parse_rfc822(f"From: {raw_sender}\r\nSubject: {raw_subject}\r\n\r\n{body}".encode(), max_body_chars=1_000),
             folder="INBOX", provider_uid="imap"),
        sync_gmail.parse_message({"id": "gmail", "snippet": body, "payload": {
            "mimeType": "text/plain", "headers": [{"name": "From", "value": sender}, {"name": "Subject", "value": subject}],
            "body": {"data": data}}}, max_body_chars=1_000),
        sync_graph.parse_message({"id": "graph", "subject": subject, "from": {"emailAddress": {"address": sender}},
                                  "body": {"contentType": "html", "content": f"<p>{body}</p>"}}, folder="INBOX", max_body_chars=1_000),
        sync_connector.parse_message({"id": "connector", "subject": subject, "sender": sender, "date": DATE.isoformat(),
                                      "plaintextBody": body, "htmlBody": f"<p>{body}</p>"}, thread_id="t", folder="INBOX", max_body_chars=1_000),
    ]


def test_what_each_parser_returns_for_an_unstorable_mail_is_stored(pg_db, monkeypatch, caplog):
    rows = parsed_rows()
    monkeypatch.setattr(sync_graph, "fetch_changes", AsyncMock(return_value=SyncChanges(full_rebuild=True, cursor="first", upserts=rows)))

    async def run():
        account = await mail_account.create_account(provider="microsoft", auth_type="oauth2", email_address="owner@example.test")
        with caplog.at_level(logging.WARNING):
            result = await sync.sync_account(account.id)
        assert (result.status, result.synced) == ("ok", 4) and "Mail skipped" not in caplog.text
        known = await mail_message.known_uids(account.id, "INBOX")
        assert known.keys() == {"imap", "gmail", "graph", "connector"}
        for local_id in known.values():
            stored = await mail_message.get_message(local_id)
            assert stored.subject.startswith("Quarterly report sss") and len(stored.subject) == MAX_HEADER_CHARS
            assert stored.sender.startswith("Sender <hidden") and len(stored.sender) == MAX_HEADER_CHARS
            assert (stored.sender_address, stored.body_text, stored.snippet) == ("", "First line", "First line")
        assert len(await mail_message.list_page(query="Quarterly")) == 4
        await engine.dispose_engine()

    asyncio.run(run())


def test_history_page_is_stored_without_the_mail_the_database_refuses(pg_db, monkeypatch, caplog):
    async def fetch(account, state, progress, request):
        return HistoryPage(rows=[row(uid, folder=request.folder, **fields) for uid, fields in (
            ("before", {}), ("refused", {"subject": f"hidden{NUL}subject"}), (f"hidden{NUL}id", {}), (f"hidden{HALF}id", {}),
            ("thread", {"thread_id": f"hidden{HALF}thread"}), ("after", {}))])

    monkeypatch.setattr(backfill, "_fetch", fetch)
    monkeypatch.setattr(backfill.env, "mail_backfill_days", 30)

    async def run():
        account = await mail_account.create_account(provider="google", auth_type="oauth2", email_address="owner@example.test")
        await mail_sync_state.save_state(account_id=account.id, cursor="live")
        with caplog.at_level(logging.WARNING):
            await backfill.run_page(account)
        state = await mail_sync_state.get_state(account.id)
        # The folder's page is published and the scan has moved on to the next folder.
        assert (state.status, state.cursor) == ("ok", "live") and "INBOX" not in json.loads(state.backfill_cursor)["pages"]
        known = await mail_message.known_uids(account.id, "INBOX")
        assert known.keys() == {"before", "after"}
        for local_id in known.values():
            stored = await mail_message.get_message(local_id)
            assert stored_values(stored) == ORDINARY and stored.backfilled
        skipped = [record.getMessage() for record in caplog.records if "mail skipped" in record.getMessage()]
        assert sorted(skipped) == sorted(f"Mail history: mail skipped, the index cannot hold it ({reason})"
                                         for reason in ("22021", "id", "id", "22000"))
        assert "deferred" not in caplog.text and "hidden" not in caplog.text
        await engine.dispose_engine()

    asyncio.run(run())


def test_a_lookup_by_listed_ids_ignores_the_ids_the_database_cannot_take(pg_db):
    """A provider's listing is looked up before any of its mails is parsed."""
    unstorable = [f"hidden{NUL}id", f"hidden{HALF}id"]

    async def run():
        account = await mail_account.create_account(provider="google", auth_type="oauth2", email_address="owner@example.test")
        inbox = await mail_message.upsert_message(account_id=account.id, **row("inbox"))
        await mail_message.upsert_message(account_id=account.id, **row("archived", folder="ARCHIVE"))
        assert await mail_message.known_uids(account.id, "INBOX", candidates=["inbox", "absent", *unstorable]) == {"inbox": inbox.id}
        assert await mail_message.known_uids(account.id, "INBOX", candidates=unstorable) == {}
        found = await mail_message.archived_connector_members(account.id, ["archived", *unstorable], unstorable, DATE)
        assert [tuple(member) for member in found] == [("archived", ORDINARY["thread_id"])]
        assert await mail_message.archived_connector_members(account.id, unstorable, unstorable, DATE) == []
        await engine.dispose_engine()

    asyncio.run(run())
