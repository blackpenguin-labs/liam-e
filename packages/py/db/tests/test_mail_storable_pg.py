"""Contract: one mail the index cannot hold never costs the page it came with (#524)."""

import asyncio
import base64
import json
import logging
import os
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import select

from api.mail import backfill, sync, sync_connector, sync_gmail, sync_graph, sync_imap
from api.mail.sync_types import BODY_VERSION, HTML_VERSION, MAX_HEADER_CHARS, HistoryPage, SyncChanges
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
    ]


def stored_values(message):
    return {key: getattr(message, key) for key in ORDINARY}


def test_incoming_connector_sync_stores_proof_only_for_new_unambiguous_members(pg_db, monkeypatch, caplog):
    from api.mail import actions, connector_mailbox, connectors
    from api.routers.api.v1.mail.messages import list_item

    date = datetime.now(UTC)
    original = 'x' * MAX_HEADER_CHARS + 'A'
    sender = 'Synthetic <a@example.test>'
    fresh = {'id': 'fresh', 'subject': original, 'sender': sender, 'date': date.isoformat(), 'labelIds': ['UNREAD', 'INBOX']}
    legacy = dict(fresh, id='legacy')
    ambiguous = dict(fresh, id='duplicate')
    members = [fresh, legacy, ambiguous, dict(ambiguous, subject=original[:-1] + 'B')]

    async def read(provider, tool, args):
        assert provider == 'gmail'
        if tool == 'search_threads':
            return {'threads': [{'id': 'thread', 'messages': members}]}
        assert tool == 'get_thread' and args['threadId'] == 'thread'
        if args['messageFormat'] == 'MINIMAL':
            assert connectors.mailbox_credential.get() == 'named'
        return {'id': 'thread', 'messages': members}

    write = AsyncMock(return_value='{}')
    monkeypatch.setattr(connector_mailbox, '_credential', AsyncMock(return_value='named'))
    monkeypatch.setattr(connectors, 'call_read_tool_json', read)
    monkeypatch.setattr(connectors, '_call_tool', write)

    async def run():
        account = await mail_account.create_account(provider='gmail', auth_type=connectors.CONNECTOR, email_address='')
        old = await mail_message.upsert_message(account_id=account.id, folder='INBOX', provider_uid='legacy',
            thread_id='thread', subject=original[:-1], sender=sender, internal_date=date, unverified_connector=True)
        await mail_sync_state.save_state(account_id=account.id, cursor=str(int(date.timestamp()) - 1))

        result = await sync.sync_account(account.id)
        assert (result.status, result.synced) == ('ok', 2)
        indexed = await mail_message.known_uids(account.id, 'INBOX')
        assert indexed.keys() == {'fresh', 'legacy', 'duplicate'} and indexed['legacy'] == old.id
        stored = await mail_message.get_message(indexed['fresh'])
        reread = await mail_message.get_message(old.id)
        duplicate = await mail_message.get_message(indexed['duplicate'])
        assert reread.body_version == BODY_VERSION and reread.connector_inbox_header_proof is None
        assert duplicate.connector_inbox_header_proof is None
        assert stored.unverified_connector and stored.subject == original[:-1]
        assert stored.connector_inbox_header_proof is not None
        field = 'connector_inbox_header_proof'
        assert field not in stored.model_dump() and field not in repr(stored)
        assert field not in list_item(stored, {}, None, None, account=account).model_dump()

        await actions.write_connector_labels(account, stored, added=[], removed=['UNREAD'])
        # A later provider view of the duplicate is now unique, but sync could not prove the row.
        members.pop()
        for unproven in (reread, duplicate):
            with pytest.raises(connector_mailbox.MailboxUnavailable):
                await actions.write_connector_labels(account, unproven, added=['UNREAD'], removed=[])
        # A later poll can exercise its label-only update path without changing the saved evidence.
        again = await sync.sync_account(account.id)
        assert (again.status, again.synced) == ('ok', 0)
        after = await mail_message.get_message(stored.id)
        assert after.connector_inbox_header_proof == stored.connector_inbox_header_proof
        # Any replacement write that refreshes the indexed headers without evidence clears it.
        await mail_message.upsert_message(account_id=account.id, folder='INBOX', provider_uid='fresh',
            thread_id='thread', subject=stored.subject, sender=sender, internal_date=date, unverified_connector=True)
        replaced = await mail_message.get_message(stored.id)
        with pytest.raises(connector_mailbox.MailboxUnavailable):
            await actions.write_connector_labels(account, replaced, added=['UNREAD'], removed=[])
        assert field not in caplog.text and stored.connector_inbox_header_proof.hex() not in caplog.text

    asyncio.run(run())
    write.assert_awaited_once_with('gmail', 'unlabel_message', {'messageId': 'fresh', 'labelIds': ['UNREAD']})


def test_live_page_is_stored_without_the_mails_the_database_refuses(pg_db, monkeypatch, caplog):
    refused = refused_rows()
    pages = [SyncChanges(full_rebuild=True, cursor="first", upserts=[row("before"), *(mail for _, mail in refused), row("after")]),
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
            ("before", {}), ("refused", {"subject": f"hidden{NUL}subject"}),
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
                                         for reason in ("22021", "22000"))
        assert "deferred" not in caplog.text and "hidden" not in caplog.text
        await engine.dispose_engine()

    asyncio.run(run())


@pytest.mark.parametrize("provider", ["imap", "microsoft", "google"])
def test_history_lookups_leave_out_the_mail_the_database_refuses(pg_db, monkeypatch, caplog, provider):
    """The import looks stored rows up by values of a whole page (provider ID, Message-ID, sender
    address and subject) before it writes the first row. A value no query can carry must not fail
    that lookup for the page: its mail is left out like any other the database refuses."""
    imap = provider == "imap"
    unnamed = {"rfc_message_id": ""}
    # Match the parser output for a whole plain-text mail, including confirmed absence of HTML.
    whole = dict(body_complete=True, html_status="absent", html_version=HTML_VERSION)
    refused = [
        ("22021", {**unnamed, "subject": f"hidden{NUL}subject"}),
        ("22000", {**unnamed, "subject": f"hidden{HALF}subject"}),
        ("22021", {**unnamed, "sender_address": f"hidden{NUL}@example.org"}),
        ("22000", {**unnamed, "sender_address": f"hidden{HALF}@example.org"}),
        ("22021", {"rfc_message_id": f"<hidden{NUL}@example.org>"}),
        ("22000", {"rfc_message_id": f"<hidden{HALF}@example.org>"}),
        ("22021", {"provider_uid": f"7:hidden{NUL}"}),
        ("22000", {"provider_uid": f"7:hidden{HALF}"}),
        # An ID the index cannot hold, on a mail that agrees with a stored archive row in all else.
        ("54000", {"provider_uid": "7:" + long_value(), **whole}),
    ]
    # The mails of every page, in this order: the refused ones lie between ordinary ones.
    mails = [{}, *(fields for _, fields in refused), unnamed, whole]
    before, without_id, after = 0, len(mails) - 2, len(mails) - 1
    empty_folders = ("INBOX", "IMPORTED_SPAM", "IMPORTED_TRASH")
    expected_pages = ["SENT", "ARCHIVE", "IMPORTED_SPAM", "IMPORTED_TRASH"]
    if provider != "microsoft":
        expected_pages.insert(0, "INBOX")
    discovers_folders = provider != "google"
    if discovers_folders:
        expected_pages.append("PROVIDER:Projects")
    fetched = []

    def uid(folder, number):
        """An IMAP UID counts per mailbox; the other providers name a mail by one ID everywhere."""
        return f"7:{number + 1}" if imap else f"{folder.lower()}-{number}"

    async def fetch(account, state, progress, request):
        fetched.append(request.folder)
        if request.folder in empty_folders:
            return HistoryPage()
        return HistoryPage(rows=[row(uid(request.folder, number), folder=request.folder, **fields)
                                 for number, fields in enumerate(mails)], generation="7" if imap else "")

    async def gone_from(account, folder, uids):
        # Graph no longer has a mail under the ID of the stored archive row.
        return set(uids)

    monkeypatch.setattr(backfill, "_fetch", fetch)
    monkeypatch.setattr(backfill, "PAGE_DELAY", timedelta())
    if discovers_folders:
        inventory = backfill.FolderPage(keys=["PROVIDER:Projects"])
        monkeypatch.setattr(sync_imap if imap else sync_graph, "history_folders", AsyncMock(return_value=inventory))
    monkeypatch.setattr(backfill.env, "mail_backfill_days", 30)
    monkeypatch.setattr(sync_graph, "gone_from", gone_from)

    async def run():
        account = await mail_account.create_account(provider=provider, auth_type="imap_password" if imap else "oauth2",
                                                    email_address="owner@example.test")
        await mail_sync_state.save_state(account_id=account.id, cursor="live")
        # An archive row without the mail's ID in the archive, which the lookups have to find.
        left = await mail_message.upsert_message(
            account_id=account.id, folder="IMAP_RETIRED" if imap else "ARCHIVE", provider_uid="inbox:4:1" if imap else "moved",
            internal_date=DATE, body_version=BODY_VERSION, **ORDINARY, **whole)
        with caplog.at_level(logging.WARNING):
            # Each page takes a worker turn, and folder discovery takes another.
            for _ in range(len(expected_pages) + int(discovers_folders)):
                await backfill.run_page(account)
        state = await mail_sync_state.get_state(account.id)
        # Every folder's page is published: no step failed, and none waits for a retry.
        saved = json.loads(state.backfill_cursor)
        assert fetched == expected_pages
        assert (state.status, state.cursor) == ("ok", "live")
        assert not saved["pages"] and not saved["failures"] and not saved["retry"]
        assert "deferred" not in caplog.text and "hidden" not in caplog.text
        assert (await mail_message.known_uids(account.id, "SENT")).keys() == {
            uid("SENT", number) for number in (before, without_id, after)}
        folders = ["SENT", "ARCHIVE"]
        if provider != "google":
            folders.append("PROVIDER:Projects")
            assert (await mail_message.known_uids(account.id, "PROVIDER:Projects")).keys() == {
                uid("PROVIDER:Projects", number) for number in (before, without_id, after)}
        skipped = [record.getMessage() for record in caplog.records if "mail skipped" in record.getMessage()]
        assert sorted(skipped) == sorted(f"Mail history: mail skipped, the index cannot hold it ({reason})"
                                         for reason, _ in refused for _ in folders)
        archived = {message.provider_uid for message in await mail_message.list_page(folder="ARCHIVE")}
        kept = await mail_message.get_message(left.id)
        if provider == "google":
            # Gmail never renumbers a mail, so no stored row is compared: every mail has its row.
            assert archived == {"moved", *(uid("ARCHIVE", number) for number in (before, without_id, after))}
        else:
            # The lookups still found the stored row, and it took the one copy that proves to be
            # its mail. It remembers that copy, never one whose ID it could not hold.
            assert kept.provider_uid == mail_message.SEEN_IN_ARCHIVE + uid("ARCHIVE", after)
            assert archived == {kept.provider_uid, uid("ARCHIVE", before), uid("ARCHIVE", without_id)}
        await engine.dispose_engine()

    asyncio.run(run())
