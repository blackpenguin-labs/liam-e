"""Contract for the history lease, publication and separation from new deliveries."""

import asyncio
import json
import os
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import select, update

from api.mail import agent_tools, backfill, service
from db import engine
from db.accessors import mail_account, mail_message, mail_rule, mail_sync_state, notification_settings
from db.models.mail_classification import MailClassification
from db.models.mail_job import MailJob
from db.models.mail_message import IMAP_RETIRED, MailMessage
from db.models.notification import Notification

pytestmark = pytest.mark.skipif(not os.getenv("RUN_PG_CONTRACT"), reason="RUN_PG_CONTRACT is not set")


def test_gmail_resumes_beyond_first_hundred_without_delivery_effects(pg_db, monkeypatch):
    now = datetime.now(UTC)
    date = int((now - timedelta(days=3)).timestamp())
    triage_since = now - timedelta(days=4)
    owner = "owner@example.test"
    listings = []

    def respond(request):
        uid = request.url.path.split("/")[-1]
        if uid == "messages":
            query = request.url.params["q"]
            listings.append(query)
            if query.startswith("in:inbox"):
                start = int(request.url.params.get("pageToken", 0))
                end = start + int(request.url.params["maxResults"])
                page = {"messages": [{"id": str(i)} for i in range(start, min(end, 105))]}
                if end < 105:
                    page["nextPageToken"] = str(end)
                return httpx.Response(200, json=page)
            return httpx.Response(200, json={"messages": [{"id": "sent" if query.startswith("in:sent") else "archived"}]})
        labels = ["SENT"] if uid == "sent" else [] if uid == "archived" else ["INBOX"]
        return httpx.Response(200, json={
            "id": uid, "internalDate": date * 1000, "labelIds": [*labels, "UNREAD", "STARRED"],
            "payload": {"headers": [{"name": "Subject", "value": "Receipt " + uid},
                                    {"name": "From", "value": owner if uid == "sent" else "sender@example.test"},
                                    {"name": "List-Unsubscribe", "value": "<https://example.test/unsubscribe>"}]},
        })

    client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(respond), **kw))
    monkeypatch.setattr(service, "load_credentials", AsyncMock(return_value={}))
    monkeypatch.setattr(service, "valid_access_token", AsyncMock(return_value="test-only"))
    monkeypatch.setattr(backfill, "PAGE_DELAY", timedelta())
    monkeypatch.setattr(backfill.mail_env, "mail_sync_page_size", 100)
    monkeypatch.setattr(backfill.env, "mail_backfill_days", 30)

    async def run():
        account = await mail_account.create_account(provider="google", auth_type="oauth2", email_address=owner)
        account.created_at = now - timedelta(days=2)
        await mail_account.touch_account(account)
        await notification_settings.update(1, important_mail=True, now=triage_since)
        await mail_rule.create(name="Read", account_id=account.id, mark_read=True)
        await mail_sync_state.save_state(account_id=account.id, cursor="live")
        async with mail_message.writing() as session:
            for uid in range(100):
                await mail_message.upsert_message(account_id=account.id, folder="INBOX", provider_uid=str(uid),
                                                  subject="Existing", is_read=True, session=session)
        await backfill.run_page(account)
        state = await mail_sync_state.get_state(account.id)
        assert json.loads(state.backfill_cursor)["pages"]["INBOX"] == "25"
        await engine.dispose_engine()
        for _ in range(8):
            await backfill.run_page(account)
        state = await mail_sync_state.get_state(account.id)
        assert state.cursor == "live" and not json.loads(state.backfill_cursor)["pages"]
        assert len(set(q for q in listings if q.startswith("in:inbox"))) == 1
        assert len(await mail_message.known_uids(account.id, "INBOX")) == 105
        assert len(await mail_message.list_page(query="Receipt")) == 5
        assert await mail_message.count_unread() == {account.id: 5}
        assert not await mail_message.count_unread(folder="SENT")
        assert not await mail_message.newsletter_senders(sender_address=owner)
        assert not await mail_message.unread_without_insight(since=triage_since, limit=20)
        assert all(m.backfilled and not m.important_candidate_at for m in await mail_message.list_page(unread_only=True))
        assert len(await mail_message.list_page(folder="ARCHIVE")) == 1
        sent, = await mail_message.list_page(folder="SENT", query="receipt")
        assert not await mail_message.get_scoped_message(sent.id, [account.id], folder="INBOX")
        ctx = agent_tools.TurnContext("chat", None, now.date(), account_ids=[account.id])
        result = await agent_tools.execute_tool("search_messages", {"folder": "SENT", "query": "receipt"}, ctx)
        assert json.loads(result.content)["untrusted_mails"][0]["id"] == sent.id
        assert sent.id in (await agent_tools.execute_tool("get_message", {"message_id": sent.id}, ctx)).content
        ctx.account_ids = []
        denied = await agent_tools.execute_tool("get_message", {"message_id": sent.id}, ctx)
        assert json.loads(denied.content)["error"] == "message_not_found"
        async with engine.get_session_maker()() as session:
            assert not await session.scalar(select(MailJob))
            assert not await session.scalar(select(Notification))
        await engine.dispose_engine()

    asyncio.run(run())


def test_page_lease_rollback_restart_and_live_poll_fence(pg_db):
    async def run():
        account = await mail_account.create_account(provider="imap", auth_type="imap_password", email_address="owner@example.test")
        now = datetime.now(UTC)
        lease = timedelta(minutes=3)
        await mail_sync_state.save_state(account_id=account.id, cursor="7:100")
        first = await mail_sync_state.claim_backfill(account, now, now + lease)
        assert not await mail_sync_state.claim_backfill(account, now, now + lease)
        second = await mail_sync_state.claim_backfill(account, now + lease, now + 2 * lease)
        await mail_sync_state.defer_backfill(first, now, cursor="stale")
        assert (await mail_sync_state.get_state(account.id)).backfill_after == second.backfill_after
        with pytest.raises(mail_sync_state.StaleMailSync):
            async with mail_sync_state.backfill_transaction(account, first):
                pytest.fail("Expired lease published")
        row = dict(folder="INBOX", provider_uid="1", imap_uidvalidity="7")
        with pytest.raises(RuntimeError):
            async with mail_sync_state.backfill_transaction(account, second) as (session, state):
                await mail_message.insert_history(session, account.id, [row], imap=True, body_version=1)
                state.backfill_cursor = "lost"
                await session.flush()
                raise RuntimeError("interrupted")
        assert not await mail_message.list_page()
        assert not (await mail_sync_state.get_state(account.id)).backfill_cursor
        async with mail_sync_state.backfill_transaction(account, second) as (session, state):
            rows = [row, dict(row, folder="SENT", provider_uid="7:1"), dict(row, folder="ARCHIVE", provider_uid="7:1")]
            await mail_message.insert_history(session, account.id, rows * 2, imap=True, body_version=1)
            state.backfill_cursor = "saved"
            state.backfill_after = now
        assert len(await mail_message.list_page(folder="SENT")) == 1
        assert len(await mail_message.list_page(folder="ARCHIVE")) == 1
        third = await mail_sync_state.claim_backfill(account, now, now + lease)
        await mail_sync_state.save_state(account_id=account.id, cursor=None, status="syncing", claim_poll=True)
        with pytest.raises(mail_sync_state.StaleMailSync):
            async with mail_sync_state.backfill_transaction(account, third):
                pytest.fail("Published across a live poll")
        await mail_sync_state.defer_backfill(third, now, cursor="stale")
        assert (await mail_sync_state.get_state(account.id)).backfill_cursor == "saved"
        assert len(await mail_message.list_page()) == 1
        await engine.dispose_engine()

    asyncio.run(run())


def test_graph_quota_survives_restart_then_retries_same_link(pg_db, monkeypatch):
    from api.mail import providers, sync, sync_graph
    from api.mail.sync_types import SyncChanges

    now = datetime.now(UTC)
    date = now - timedelta(hours=2)
    link = providers.GRAPH_API + "/me/mailFolders/sentitems/messages?$skip=2"
    calls = []

    def respond(request):
        if request.url.path.endswith(("/deleteditems/messages", "/junkemail/messages")):
            return httpx.Response(200, json={"value": []})
        calls.append(str(request.url))
        if len(calls) == 1:
            return httpx.Response(200, json={"value": [], "@odata.nextLink": link})
        if len(calls) == 2:
            return httpx.Response(404)  # No archive folder.
        if len(calls) == 3:
            return httpx.Response(429, headers={"Retry-After": "600"})
        return httpx.Response(200, json={"value": [{"id": "sent", "sentDateTime": date.isoformat()}]})

    client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(respond), **kw))
    monkeypatch.setattr(service, "load_credentials", AsyncMock(return_value={}))
    monkeypatch.setattr(service, "valid_access_token", AsyncMock(return_value="test-only"))
    monkeypatch.setattr(backfill, "PAGE_DELAY", timedelta())
    monkeypatch.setattr(sync_graph, "history_folders", AsyncMock(return_value=backfill.FolderPage()))
    # The refused page may run again as soon as the account's pause ends.
    monkeypatch.setattr(backfill, "RETRY_DELAY", timedelta())
    monkeypatch.setattr(backfill.env, "mail_backfill_days", 30)
    monkeypatch.setattr(sync_graph, "fetch_changes", AsyncMock(return_value=SyncChanges(
        full_rebuild=True, cursor="delta", upserts=[{"folder": "INBOX", "provider_uid": "old", "internal_date": date, "html_version": 1}])))

    async def run():
        account = await mail_account.create_account(provider="microsoft", auth_type="oauth2", email_address="owner@example.test")
        assert (await sync.sync_account(account.id)).status == "ok"
        # Graph's existing inbox delta (including the first page) stays a regular poll.
        assert not (await mail_message.list_page())[0].backfilled
        for _ in range(6):
            await backfill.run_page(account)
        await engine.dispose_engine()
        state = await mail_sync_state.get_state(account.id)
        assert not state.sign_in_expired and state.status == "ok" and state.cursor == "delta"
        assert state.backfill_after >= now + timedelta(seconds=600)
        assert json.loads(state.backfill_cursor)["pages"] == {"SENT": link}
        await backfill.run_page(account)
        assert len(calls) == 3
        await mail_sync_state.defer_backfill(state, now)
        await backfill.run_page(account)
        assert calls[2:] == [link, link]
        assert len(await mail_message.list_page(folder="SENT")) == 1
        async with engine.get_session_maker()() as session:
            assert list(await session.scalars(select(MailJob.kind))) == ["insights"]
        await engine.dispose_engine()

    asyncio.run(run())


@pytest.mark.parametrize(("provider", "source", "old_uid"), [
    ("imap", "ARCHIVE", "12"),             # Legacy archive action without COPYUID.
    ("imap", IMAP_RETIRED, "inbox:4:12"),
    ("imap", "ARCHIVE", "inbox:4:12"),     # An observed inbox removal in its older shape.
    ("imap", "INBOX", "12"),               # History sees the move before live removal.
    ("microsoft", "ARCHIVE", "before"),
    ("microsoft", "INBOX", "before"),
])
def test_archive_replay_after_renumbering_keeps_the_original_reference(pg_db, provider, source, old_uid):
    async def run():
        imap = provider == "imap"
        account = await mail_account.create_account(provider=provider, auth_type="imap_password" if imap else "oauth2",
                                                    email_address="owner@example.test")
        # Sync stored the text whole and recorded that, in the row and for each copy the scan reads.
        original = dict(rfc_message_id="<m@example.test>", subject="Receipt", body_text="One", body_complete=True,
                        html_status="absent", html_version=1)
        stored = await mail_message.upsert_message(account_id=account.id, folder=source, provider_uid=old_uid,
                                                   is_flagged=True, body_version=1, **original)
        moved = dict(original, folder="ARCHIVE", provider_uid="7:91" if imap else "after")
        rows = [moved, dict(moved, provider_uid="7:92", body_text="Another delivery"),
                dict(moved, provider_uid="7:93", rfc_message_id=""), dict(moved, folder="SENT", provider_uid="7:94")]
        # Graph no longer has a mail under the ID the stored archive row holds.
        dead = {old_uid} if (provider, source) == ("microsoft", "ARCHIVE") else set()
        for _ in range(2):
            async with mail_message.writing() as session:
                await mail_message.insert_history(session, account.id, rows, imap=imap, body_version=1, dead=dead)
        if source == "INBOX":
            from api.mail import sync
            from api.mail.sync_types import SyncChanges

            changes = SyncChanges(cursor="4:12" if imap else "delta", moved_out=[old_uid])
            async with mail_message.writing() as session:
                await sync._apply_changes(account, changes, session, False, {})
        archived = await mail_message.list_page(folder="ARCHIVE")
        assert len(archived) == 3
        assert {m.id for m in archived if m.is_flagged} == {stored.id}
        kept = await mail_message.get_message(stored.id)
        # Whichever way the row reached the archive, it remembers the copy the scan saw there.
        assert not kept.backfilled and kept.provider_uid == mail_message.SEEN_IN_ARCHIVE + moved["provider_uid"]
        # A row no action could locate before stays that way: it never becomes the archive-folder
        # row that actions find by Message-ID.
        unlocatable = imap and (source == "INBOX" or old_uid.startswith("inbox:"))
        assert kept.folder == (IMAP_RETIRED if unlocatable else source if source != "INBOX" else "ARCHIVE")
        assert len(await mail_message.list_page(folder="SENT")) == 1
        await engine.dispose_engine()

    asyncio.run(run())


@pytest.mark.parametrize("failure", ["error", "timeout", "expired", "repeated"])
def test_failed_folder_yields_to_other_pages_across_restart(pg_db, monkeypatch, failure):
    from api.mail.sync_types import HistoryCursorExpired, HistoryPage

    calls = []

    async def fetch(account, state, progress, request):
        calls.append((request.folder, request.cursor))
        if request.folder == "SENT":
            if failure == "expired":
                raise HistoryCursorExpired
            if failure == "timeout":
                await asyncio.Event().wait()
            if failure == "repeated":
                return HistoryPage(cursor=request.cursor)
            raise ValueError
        return HistoryPage(cursor="more" if request.cursor else "next")

    monkeypatch.setattr(backfill, "_fetch", fetch)
    monkeypatch.setattr(backfill, "PAGE_TIMEOUT", 0.02)
    # Without a wait of its own the failed folder takes its next turn behind the other one.
    monkeypatch.setattr(backfill, "RETRY_DELAY", timedelta())

    async def run():
        account = await mail_account.create_account(provider="microsoft", auth_type="oauth2", email_address="owner@example.test")
        now = datetime.now(UTC)
        await mail_sync_state.save_state(account_id=account.id, cursor="live")
        state = await mail_sync_state.claim_backfill(account, now, now + timedelta(minutes=3))
        async with mail_sync_state.backfill_transaction(account, state) as (_, locked):
            progress = backfill.Progress.resume("", account, now)
            progress.pages = {"SENT": "resume", "ARCHIVE": ""}
            locked.backfill_cursor = progress.encode()
            locked.backfill_after = now
        for _ in range(4):
            await backfill.run_page(account)
            await engine.dispose_engine()
            state = await mail_sync_state.get_state(account.id)
            assert state.status == "ok" and state.cursor == "live"
            await mail_sync_state.defer_backfill(state, now)
        assert calls == [("SENT", "resume"), ("ARCHIVE", ""),
                         ("SENT", "" if failure == "expired" else "resume"), ("ARCHIVE", "next")]
        await engine.dispose_engine()

    asyncio.run(run())


@pytest.mark.parametrize("rebuild,enable", [(True, False), (False, False), (False, True)])
def test_gmail_live_delivery_during_poll_is_left_to_delta_and_rules(pg_db, monkeypatch, rebuild, enable):
    from api.mail import sync, sync_gmail
    from api.mail.sync_types import SyncChanges

    now = datetime.now(UTC)
    arrival = now.replace(microsecond=0) - timedelta(minutes=1)
    start = now - timedelta(minutes=2)
    save = mail_sync_state.save_state

    async def claim(**kwargs):
        return await save(**kwargs, last_sync_at=start)

    def respond(request):
        if request.url.path.endswith("/messages"):
            return httpx.Response(200, json={"messages": [{"id": "self"}]})
        if request.url.path.endswith("/history"):
            return httpx.Response(200, json={"historyId": "later", "history": [
                {"messagesAdded": [{"message": {"id": "self"}}]},
            ]})
        assert request.url.path.endswith("/messages/self")
        return httpx.Response(200, json={"id": "self", "labelIds": ["SENT", "INBOX", "UNREAD"],
                                         "internalDate": int(arrival.timestamp()) * 1000})

    client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(respond), **kw))
    monkeypatch.setattr(service, "load_credentials", AsyncMock(return_value={}))
    monkeypatch.setattr(service, "valid_access_token", AsyncMock(return_value=uuid4().hex))

    async def run():
        account = await mail_account.create_account(provider="google", auth_type="oauth2", email_address="owner@example.test")
        account.created_at = now - timedelta(days=1)
        await mail_account.touch_account(account)
        await notification_settings.update(1, important_mail=True, now=account.created_at)
        await mail_rule.create(name="Read", account_id=account.id, mark_read=True)
        if enable:
            await mail_account.update_backfill(account.id, enabled=False, span=None)
        if rebuild:
            await save(account_id=account.id, cursor="expired")
        with monkeypatch.context() as patch:
            patch.setattr(mail_sync_state, "save_state", claim)
            rows = [{"folder": "INBOX", "provider_uid": "other", "html_version": 1}] if rebuild else []
            patch.setattr(sync_gmail, "fetch_changes", AsyncMock(return_value=SyncChanges(
                full_rebuild=True, cursor="live", upserts=rows)))
            assert (await sync.sync_account(account.id)).status == "ok"
        await engine.dispose_engine()
        if rebuild:
            # The original INBOX listing can finish before the next delta arrives.
            await backfill.run_page(account)
            state = await mail_sync_state.get_state(account.id)
            assert "INBOX" not in json.loads(state.backfill_cursor)["pages"]
            await mail_sync_state.defer_backfill(state, now)
        if rebuild or enable:
            # A change after the poll must not let history claim an arrival during it.
            account = await mail_account.update_backfill(account.id, enabled=True, span="all")
        await backfill.run_page(account)
        state = await mail_sync_state.get_state(account.id)
        assert json.loads(state.backfill_cursor)["until"] == int(start.timestamp())
        assert "self" not in await mail_message.known_uids(account.id, "INBOX")
        assert (await sync.sync_account(account.id)).status == "ok"
        uid = (await mail_message.known_uids(account.id, "INBOX"))["self"]
        row = await mail_message.get_message(uid)
        assert not row.backfilled and row.important_candidate_at == arrival
        async with engine.get_session_maker()() as session:
            jobs = list(await session.scalars(select(MailJob).where(MailJob.kind == "mail_rule_apply")))
            assert {json.loads(job.payload_json)["message_id"] for job in jobs} == {m.id for m in await mail_message.list_page()}
        await engine.dispose_engine()

    asyncio.run(run())


def test_gmail_self_delivery_preserves_existing_references(pg_db):
    async def run():
        account = await mail_account.create_account(provider="google", auth_type="oauth2", email_address="owner@example.test")
        async with mail_message.writing() as session:
            await mail_message.insert_history(session, account.id, [
                dict(folder="SENT", provider_uid=uid, labels_json='["SENT"]') for uid in ("delta", "older", "sent")
            ], imap=False, body_version=1)
        original = await mail_message.known_uids(account.id, "SENT")
        async with mail_message.writing() as session:
            await mail_message.reconcile_label_folders(session, account.id, {"delta"}, {"sent"},
                                                        verified=True, restored=set(), trashed=set())
            await mail_message.insert_history(session, account.id, [
                dict(folder="INBOX", provider_uid="older", labels_json='["SENT", "INBOX"]'),
                dict(folder="SENT", provider_uid="delta", labels_json='["SENT"]'),
            ], imap=False, body_version=1)
        assert await mail_message.known_uids(account.id, "SENT") == {"sent": original.pop("sent")}
        assert await mail_message.known_uids(account.id, "INBOX") == original
        assert not await mail_message.list_page(folder="ARCHIVE")
        await engine.dispose_engine()

    asyncio.run(run())


@pytest.mark.parametrize(("provider", "auth"), [("microsoft", "oauth2"), ("imap", "imap_password")])
def test_restored_delivery_and_provider_purge_after_mailbox_check(pg_db, provider, auth):
    from api.mail import sync
    from api.mail.sync_types import SyncChanges

    async def run():
        account = await mail_account.create_account(provider=provider, auth_type=auth, email_address="owner@example.test")
        imap = provider == "imap"
        spam, trash = ("7:3", "7:3") if imap else ("junk", "deleted")
        rows = [dict(folder="IMPORTED_SPAM", provider_uid=spam, subject="Restored"),
                dict(folder="IMPORTED_TRASH", provider_uid=trash, subject="Purged")]
        async with mail_message.writing() as session:
            await mail_message.insert_history(session, account.id, rows, imap=imap, body_version=1)
        for replay in (False, True):
            async with mail_message.writing() as session:
                returned = dict(folder="INBOX", provider_uid="4" if imap else "returned", subject="Restored")
                changes = SyncChanges(cursor="7:4" if imap else "delta", upserts=[returned])
                await sync._apply_changes(account, changes, session, False, {})
                for row in rows:
                    removed = await mail_message.drop_gone(session, account.id, [row["folder"]], [row["provider_uid"]])
                    assert removed == (0 if replay else 1)
            item, = await mail_message.list_page(folder="INBOX")
            assert item.subject == "Restored"
            for folder in ("SPAM", "TRASH"):
                assert not await mail_message.list_page(folder=folder, owner_view=True)
        await engine.dispose_engine()

    asyncio.run(run())


@pytest.mark.parametrize("label", ["SPAM", "TRASH"])
def test_gmail_external_move_restricts_existing_delivery_until_restored_or_purged(pg_db, label):
    from api.mail import sync
    from api.mail.sync_types import SyncChanges
    from db.accessors import mail_insight

    async def run():
        account = await mail_account.create_account(provider="google", auth_type="oauth2", email_address="owner@example.test")
        now = datetime.now(UTC)
        row = await mail_message.upsert_message(account_id=account.id, folder="INBOX", provider_uid="moving",
                                                is_read=False, body_text="Original")
        async with mail_message.writing() as session:
            await session.execute(update(MailMessage).where(MailMessage.id == row.id).values(important_candidate_at=now))
        assert await mail_insight.store_if_missing(row.id, points=[], deadline=None, needs_reply=False,
                                                  followups=[], model="synthetic", category="newsletter")
        for _ in range(2):
            changes = SyncChanges(cursor="2", label_updates={"moving": [label]})
            changes.moved_from_inbox("moving", [label])
            async with mail_message.writing() as session:
                await sync._apply_changes(account, changes, session, False, {})
            assert not await mail_message.get_message(row.id)
            stored = await mail_message.get_message(row.id, owner_view=True)
            assert stored.folder == "IMPORTED_" + label and stored.important_candidate_at is None
            assert not await mail_insight.get_for_messages([row.id])
            assert not await mail_message.list_page(folder="TRASH", chat_only=True)
        async with mail_message.writing() as session:
            await sync._apply_changes(account, SyncChanges(cursor="3", deleted={"moving"}), session, False, {})
        assert not await mail_message.get_message(row.id, owner_view=True)
        await engine.dispose_engine()

    asyncio.run(run())


@pytest.mark.parametrize("folder", ["SPAM", "IMPORTED_SPAM"])
def test_gmail_label_history_restores_spam_to_inbox(pg_db, monkeypatch, folder):
    from api.mail import sync
    from api.mail.sync_types import BODY_VERSION, HTML_VERSION

    labels = ["INBOX", "UNREAD", "STARRED", "Label_1"]
    requests = []
    incomplete = True

    def respond(request):
        uid = request.url.path.rsplit("/", 1)[1]
        requests.append((uid, request.url.params.get("format")))
        if uid == "history":
            entries = [{"message": {"id": "returning"}}]
            if incomplete:
                entries.append({"message": {"id": 42}})
            return httpx.Response(200, json={"historyId": "2", "history": [{"labelsAdded": entries}]})
        assert uid == "returning" and request.url.params["format"] == "minimal"
        return httpx.Response(200, json={"id": uid, "labelIds": labels})

    client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(respond), **kw))
    monkeypatch.setattr(service, "load_credentials", AsyncMock(return_value={}))
    monkeypatch.setattr(service, "valid_access_token", AsyncMock(return_value="test-only"))

    async def run():
        nonlocal incomplete
        account = await mail_account.create_account(provider="google", auth_type="oauth2", email_address="owner@example.test")
        await mail_sync_state.save_state(account_id=account.id, cursor="1")
        stored = await mail_message.upsert_message(account_id=account.id, folder=folder, provider_uid="returning",
            labels_json='["SPAM"]', body_text="Stored content", body_version=BODY_VERSION, html_version=HTML_VERSION,
            html_status="unavailable", is_read=True)
        result = await sync.sync_account(account.id)
        assert result.status == "ok" and result.cursor == "1"
        assert await mail_message.known_uids(account.id, "INBOX") == {}
        assert (await mail_message.get_message(stored.id, owner_view=True)).labels_json == '["SPAM"]'

        incomplete = False
        for replay in (False, True):
            if replay:
                # Older full reads could add an inbox row while leaving a copy in spam.
                duplicate = await mail_message.upsert_message(account_id=account.id, folder="SPAM",
                    provider_uid="returning", labels_json='["SPAM"]')
            result = await sync.sync_account(account.id)
            assert result.status == "ok" and result.cursor == "2" and not result.new_message_ids
            assert await mail_message.known_uids(account.id, "INBOX") == {"returning": stored.id}
            assert await mail_message.known_uids(account.id, "SPAM") == {}
            assert await mail_message.known_uids(account.id, "IMPORTED_SPAM") == {}
            restored = await mail_message.get_message(stored.id)
            assert restored.body_text == "Stored content"
            assert json.loads(restored.labels_json) == labels and restored.is_flagged and not restored.is_read
            if replay:
                assert duplicate.id in restored.connector_alias_ids
        assert requests == [("history", None), ("returning", "minimal")] * 3
        await engine.dispose_engine()

    asyncio.run(run())


def test_account_choice_fences_old_pages_and_extends_without_duplicates(pg_db, monkeypatch):
    from api.mail.sync_types import HistoryPage

    now = datetime.now(UTC)
    calls = []

    async def fetch(account, state, progress, request):
        calls.append(account.id)
        return HistoryPage(rows=[
            dict(folder=request.folder, provider_uid=str(age))
            for age in (10, 60, 2000) if request.contains(now - timedelta(days=age))
        ])

    monkeypatch.setattr(backfill, "_fetch", fetch)
    monkeypatch.setattr(backfill.env, "mail_backfill_days", 30)

    async def run():
        first, other = [await mail_account.create_account(
            provider="google", auth_type="oauth2", email_address=f"{name}@example.test",
        ) for name in ("first", "other")]
        for row in (first, other):
            await mail_sync_state.save_state(account_id=row.id, cursor="live")
        await backfill.run_page(first)
        initial = await mail_message.known_uids(first.id, "INBOX")
        assert initial.keys() == {"10"}
        state = await mail_sync_state.get_state(first.id)
        await mail_sync_state.defer_backfill(state, now)
        lease = await mail_sync_state.claim_backfill(first, now, now + timedelta(minutes=3))
        for enabled, span in ((False, None), (True, "90d")):
            await mail_account.update_backfill(first.id, enabled=enabled, span=span)
            with pytest.raises(mail_sync_state.StaleMailSync):
                async with mail_sync_state.backfill_transaction(first, lease):
                    pytest.fail("A page fetched before the setting changed cannot publish")
        disabled = await mail_account.update_backfill(first.id, enabled=False, span=None)
        await mail_sync_state.defer_backfill(lease, now)
        await backfill.run_page(first)  # A stale snapshot from list_accounts.
        await backfill.run_page(disabled)
        await backfill.run_page(other)
        assert calls == [first.id, other.id]
        assert await mail_message.known_uids(first.id, "INBOX") == initial

        for span, expected in (("90d", {"10", "60"}), ("all", {"10", "60", "2000"}), ("30d", {"10", "60", "2000"})):
            await mail_account.update_backfill(first.id, enabled=True, span=span)
            await backfill.run_page(first)  # Still enabled in this snapshot, with a stale span.
            await engine.dispose_engine()
            current = await mail_account.get_account(first.id)
            assert current.backfill_span == span
            await backfill.run_page(current)
            indexed = await mail_message.known_uids(first.id, "INBOX")
            assert indexed.keys() == expected and indexed["10"] == initial["10"]
            state = await mail_sync_state.get_state(first.id)
            assert state.cursor == "live"
            await mail_sync_state.defer_backfill(state, now)
        assert calls == [first.id, other.id, first.id, first.id, first.id]
        monkeypatch.setattr(backfill.env, "mail_backfill_days", 0)
        await backfill.run_page(current)
        assert len(calls) == 5
        await engine.dispose_engine()

    asyncio.run(run())


@pytest.mark.parametrize("provider", ["imap", "microsoft"])
@pytest.mark.parametrize("already_loaded", [False, True])
def test_archive_reuses_the_row_with_exact_html(pg_db, provider, already_loaded):
    from api.mail import sync_graph, sync_imap
    from api.mail.sync_types import BODY_VERSION

    async def run():
        imap = provider == "imap"
        account = await mail_account.create_account(provider=provider, auth_type="imap_password" if imap else "oauth2",
                                                    email_address="owner@example.test")
        previous_uid = "unbound-local" if imap else "before"

        def parsed(uid, destination):
            html = f'<a href="https://example.test/{destination}">Receipt</a>'
            if imap:
                raw = ('From: sender@example.test\r\nSubject: Receipt\r\nMessage-ID: <receipt@example.test>\r\n'
                       'Content-Type: text/html; charset=utf-8\r\n\r\n' + html).encode()
                row = sync_imap.parse_rfc822(raw, max_body_chars=1000)
                return dict(row, provider_uid=uid, folder="ARCHIVE")
            return sync_graph.parse_message({"id": uid, "subject": "Receipt", "internetMessageId": "<receipt@example.test>",
                                             "from": {"emailAddress": {"address": "sender@example.test"}},
                                             "body": {"contentType": "html", "content": html}},
                                            folder="ARCHIVE", max_body_chars=1000)

        async def insert(copies, dead=()):
            async with engine.get_session_maker().begin() as session:
                assert await mail_message.insert_history(session, account.id, copies, imap=imap,
                                                         body_version=BODY_VERSION, dead=dead) == []

        same = parsed("7:1" if imap else "after", "original")
        different = parsed("7:2" if imap else "different", "other")
        assert same["body_text"] == different["body_text"]
        if already_loaded:
            await insert([different, same])
        before = await mail_message.upsert_message(account_id=account.id, body_version=BODY_VERSION,
                                                   **parsed(previous_uid, "original"))
        if already_loaded:
            async with engine.get_session_maker().begin() as session:
                await mail_message.absorb_loaded_copies(session, before.id)
        else:
            dead = []
            if not imap:
                assert await mail_message.unproven_archive_uids(account.id, [different], body_version=BODY_VERSION) == []
                dead = await mail_message.unproven_archive_uids(account.id, [different, same], body_version=BODY_VERSION)
                assert dead == [previous_uid]
            await insert([different, same], dead=dead)
        await insert([different, same])
        indexed = await mail_message.known_uids(account.id, "ARCHIVE")
        remembered = mail_message.SEEN_IN_ARCHIVE + same["provider_uid"]
        assert indexed.keys() == {remembered, different["provider_uid"]}
        assert indexed[remembered] == before.id

    asyncio.run(run())


@pytest.mark.parametrize("provider", ["imap", "microsoft"])
def test_one_archive_row_per_mail_and_different_mails_both_stay(pg_db, provider):
    async def run():
        imap = provider == "imap"
        account = await mail_account.create_account(provider=provider, auth_type="imap_password" if imap else "oauth2",
                                                    email_address="owner@example.test")
        date = datetime(2026, 11, 2, 9, tzinfo=UTC)
        # Sync stored each text whole and recorded that, unless a row or a copy says otherwise.
        common = dict(sender_address="sender@example.test", subject="Invoice", internal_date=date, body_complete=True,
                      html_status="absent", html_version=1)
        # What sync kept of a longer text while MAIL_SYNC_MAX_BODY_CHARS was 1,000. The limit is
        # 200,000 now, so the length of this text says nothing.
        cut_text = "x" * 1000
        # A whole text that is longer than the current limit, stored while the limit was larger.
        long_text = "lorem " * 40_000

        async def stored(number, **fields):
            # An archive row without the mail's ID in the archive: a live removal or an old action left it.
            folder, uid = (IMAP_RETIRED, f"inbox:4:{number}") if imap else ("ARCHIVE", f"before-{number}")
            return await mail_message.upsert_message(account_id=account.id, folder=folder, provider_uid=uid,
                                                     **{**common, "body_version": 1, **fields})

        def copy(number, **fields):
            return {**common, "folder": "ARCHIVE", "provider_uid": f"7:{number}" if imap else f"after-{number}", **fields}

        def earlier(text):
            # The copy's whole text as extraction 0 stored it, which the scan reads next to the current one.
            return {mail_message.EARLIER_TEXTS: {0: text}}

        kept = [
            await stored(1, rfc_message_id="<old@example.test>", body_text=" Your invoice", body_version=0),
            await stored(2, subject="Reminder", body_text="No Message-ID"),
            await stored(3, rfc_message_id="<whole@example.test>", subject="Long", body_text=long_text),
            await stored(4, subject="Notice", body_text=" No Message-ID either", body_version=0),
            await stored(5, rfc_message_id="<works@example.test>", subject="Offer", body_text="Our offer"),
        ]
        same = [
            copy(1, rfc_message_id="<old@example.test>", body_text="Your invoice", **earlier(" Your invoice")),
            copy(2, subject="Reminder", body_text="No Message-ID"),
            # Both texts are proven whole and equal, whatever their length.
            copy(3, rfc_message_id="<whole@example.test>", subject="Long", body_text=long_text),
            # No Message-ID and a text of the older extraction: the date and that text decide.
            copy(4, subject="Notice", body_text="No Message-ID either", **earlier(" No Message-ID either")),
        ]
        # Graph still has a mail under the ID of this stored row: the row is that mail, and the
        # identical copy under another ID is a second one. An IMAP row holds no ID of the archive.
        twin = copy(5, rfc_message_id="<works@example.test>", subject="Offer", body_text="Our offer")
        # Stored rows that meet no copy, because nothing proves which mail a copy is.
        unmet = [
            await stored(6, rfc_message_id="<prefix@example.test>", subject="Report", body_text="z" * 1200),
            # Sync cut this text, under the earlier limit: the row holds no proof that it is whole.
            await stored(7, rfc_message_id="<cut@example.test>", subject="Cut", body_text=cut_text, body_complete=False),
            # Stored before rows recorded whether their text is whole. It is, but nothing proves it.
            await stored(8, rfc_message_id="<before@example.test>", subject="Before", body_text="Short and whole", body_complete=False),
            # A whole text. The scan cut the copy it meets.
            await stored(9, rfc_message_id="<scan@example.test>", subject="Scan", body_text=cut_text),
            # The same without a Message-ID, where the date would decide.
            await stored(10, subject="Unnamed", body_text=cut_text, body_complete=False),
            # A row of the older extraction, from before rows recorded whether their text is whole.
            await stored(11, rfc_message_id="<legacy@example.test>", subject="Legacy", body_text="p { margin: 0 } Dear customer",
                         body_version=0, body_complete=False),
        ]
        different = [
            # The same subject, sender and date as a stored mail, but another mail each time.
            copy(20, rfc_message_id="<other@example.test>", body_text="Your invoice", **earlier("p { margin: 0 } Your invoice")),
            copy(21, subject="Reminder", body_text="Another mail without Message-ID"),
            copy(22, rfc_message_id="<old@example.test>", body_text="Reused Message-ID", internal_date=date + timedelta(seconds=1)),
            copy(23, rfc_message_id="<whole@example.test>", subject="Long", body_text="Short and different"),
            # Message-ID, sender, subject and date of a stored mail of the older extraction, another body.
            copy(24, rfc_message_id="<old@example.test>", body_text="Your reminder", **earlier("p { margin: 0 } Your reminder")),
            copy(25, subject="Notice", body_text="Another notice", **earlier("p { margin: 0 } Another notice")),
            # The older extraction cannot be reproduced for this copy: nothing proves it is the stored mail.
            copy(26, rfc_message_id="<old@example.test>", body_text="Your invoice"),
            # Message-ID, sender, subject and date of a stored mail whose whole text only starts
            # this one. A long common beginning proves nothing.
            copy(27, rfc_message_id="<prefix@example.test>", subject="Report", body_text="z" * 1200 + " and a postscript"),
            # Nor does a text that only starts the stored one.
            copy(28, rfc_message_id="<whole@example.test>", subject="Long", body_text=long_text[:1400]),
            # The raised limit. Message-ID, sender, subject and date of the stored mail whose text
            # sync cut, and a whole text that is exactly what was kept of that one. The stored
            # mail went on behind the cut, so this is another mail and both stay.
            copy(29, rfc_message_id="<cut@example.test>", subject="Cut", body_text=cut_text),
            copy(30, subject="Unnamed", body_text=cut_text),
            # Equal texts, and the stored one is whole in fact. Without the proof both stay.
            copy(31, rfc_message_id="<before@example.test>", subject="Before", body_text="Short and whole"),
            copy(32, rfc_message_id="<legacy@example.test>", subject="Legacy", body_text="Dear customer",
                 **earlier("p { margin: 0 } Dear customer")),
            # The scan cut this copy: it can differ from the stored mail behind the cut.
            copy(33, rfc_message_id="<scan@example.test>", subject="Scan", body_text=cut_text, body_complete=False),
            *([] if imap else [twin]),
        ]
        recognized = same + ([twin] if imap else [])
        # What Graph answers for the stored IDs: every mail but the one of the twin moved on.
        dead = {f"before-{number}" for number in (1, 2, 3, 4, 6, 7, 8, 9, 10, 11)}
        for _ in range(2):
            async with mail_message.writing() as session:
                # The other mails come first, while no stored row has met its own copy yet.
                await mail_message.insert_history(session, account.id, different + recognized, imap=imap, body_version=1,
                                                  dead=dead)
        archived = await mail_message.list_page(folder="ARCHIVE")
        assert {m.id for m in archived if not m.backfilled} == {m.id for m in [*kept, *unmet]}
        assert sorted(m.provider_uid for m in archived if m.backfilled) == sorted(row["provider_uid"] for row in different)
        # A row that met its copy remembers where the scan saw it, so the copy's deletion is
        # noticed. A Graph row whose own ID still works keeps it.
        seen = [mail_message.SEEN_IN_ARCHIVE + row["provider_uid"] for row in same] + [
            mail_message.SEEN_IN_ARCHIVE + "7:5" if imap else "before-5"]
        assert [(await mail_message.get_message(m.id)).provider_uid for m in kept] == seen
        # The rows whose text only starts another mail, or is not proven whole, met no copy and keep what they had.
        assert [(await mail_message.get_message(m.id)).provider_uid for m in unmet] == [
            f"inbox:4:{number}" if imap else f"before-{number}" for number in (6, 7, 8, 9, 10, 11)]
        # Every remembered copy is asked for under its own ID, next to the loaded rows.
        checked = {uid for _, uid, _ in await mail_message.loaded_rows(account.id, "ARCHIVE", after="", limit=50)}
        assert checked == {row["provider_uid"] for row in different + recognized}
        if not imap:
            # The question the scan asks Graph first: the stored rows a copy may belong to.
            fresh = await mail_account.create_account(provider=provider, auth_type="oauth2", email_address="other@example.test")
            await mail_message.upsert_message(account_id=fresh.id, folder="ARCHIVE", provider_uid="before", body_version=1,
                                              **{**common, "rfc_message_id": "<m@example.test>", "body_text": "One"})
            await mail_message.upsert_message(account_id=fresh.id, folder="ARCHIVE", provider_uid="listed", body_version=1,
                                              **{**common, "rfc_message_id": "<n@example.test>", "body_text": "Two"})
            page = [dict(common, folder="ARCHIVE", provider_uid="after", rfc_message_id="<m@example.test>", body_text="One"),
                    dict(common, folder="ARCHIVE", provider_uid="listed", rfc_message_id="<n@example.test>", body_text="Two"),
                    dict(common, folder="ARCHIVE", provider_uid="else", rfc_message_id="<n@example.test>", body_text="Three"),
                    dict(common, folder="SENT", provider_uid="sent", rfc_message_id="<m@example.test>", body_text="One")]
            assert await mail_message.unproven_archive_uids(fresh.id, page, body_version=1) == ["before"]
            assert await mail_message.unproven_archive_uids(fresh.id, page[3:], body_version=1) == []
            assert await mail_message.held_uids(account.id, ["after-3", "after-22", "before-5", "unknown"]) == {
                "after-3", "after-22", "before-5"}
        await engine.dispose_engine()

    asyncio.run(run())


# Raw IMAP bytes cannot carry half a surrogate pair.
@pytest.mark.parametrize(("provider", "removed"), [("imap", "\x00"), ("microsoft", "\x00"), ("microsoft", "\ud83d")],
                         ids=["imap-U+0000", "graph-U+0000", "graph-U+D83D"])
def test_mails_that_differ_only_in_what_the_index_cannot_hold_both_stay(pg_db, provider, removed):
    """The parsers remove the characters no text value takes (`sync_types.storable`). A text that
    lost one is stored like the whole text of another mail, so it proves nothing: with Message-ID,
    sender, subject and date equal as well, both mails keep their row."""
    from api.mail import sync_graph, sync_imap

    imap = provider == "imap"
    date = datetime(2026, 11, 2, 9, tzinfo=UTC)

    def parsed(number, body):
        """The mail as the provider's parser returns it to the scan of the archive."""
        message_id = f"<{number}@example.test>"
        if imap:
            raw = (f"From: Sender <sender@example.test>\r\nSubject: Invoice\r\nMessage-ID: {message_id}\r\n"
                   f"Date: Mon, 02 Nov 2026 09:00:00 +0000\r\nContent-Type: text/plain; charset=utf-8\r\n\r\n{body}").encode()
            return dict(sync_imap.parse_rfc822(raw, max_body_chars=1_000), folder="ARCHIVE", provider_uid=f"7:{number}")
        return sync_graph.parse_message({
            "id": f"after-{number}", "subject": "Invoice", "internetMessageId": message_id, "receivedDateTime": date.isoformat(),
            "from": {"emailAddress": {"address": "sender@example.test"}}, "body": {"contentType": "text", "content": body},
        }, folder="ARCHIVE", max_body_chars=1_000)

    async def run():
        account = await mail_account.create_account(provider=provider, auth_type="imap_password" if imap else "oauth2",
                                                    email_address="owner@example.test")

        async def stored(number, body):
            # The row sync stored for the mail. A live removal left it without the mail's ID in the archive.
            folder, uid = (IMAP_RETIRED, f"inbox:4:{number}") if imap else ("ARCHIVE", f"before-{number}")
            return await mail_message.upsert_message(account_id=account.id, body_version=1,
                                                     **{**parsed(number, body), "folder": folder, "provider_uid": uid})

        whole, cleaned = "Pay 100 now", f"Pay 1{removed}00 now"
        # The index holds the mail that lost a character and the scan meets the other one, then
        # the other way round. The third mail is the same on both sides, and whole.
        rows = [await stored(1, cleaned), await stored(2, whole), await stored(3, whole)]
        copies = [parsed(1, whole), parsed(2, cleaned), parsed(3, whole)]
        # Every one of them is stored with the same text.
        assert {row.body_text for row in rows} == {copy["body_text"] for copy in copies} == {whole}
        for _ in range(2):
            async with mail_message.writing() as session:
                # Graph no longer has a mail under any of the stored IDs.
                assert not await mail_message.insert_history(session, account.id, copies, imap=imap, body_version=1,
                                                             dead={row.provider_uid for row in rows})
        kept = [(await mail_message.get_message(row.id)).provider_uid for row in rows]
        # Neither row took the other mail as its own, and each of the two copies has its own row.
        assert kept[:2] == [row.provider_uid for row in rows[:2]]
        archived = await mail_message.list_page(folder="ARCHIVE")
        assert sorted(m.provider_uid for m in archived if m.backfilled) == sorted(copy["provider_uid"] for copy in copies[:2])
        # The mail that is whole on both sides still has one row, which remembers its copy.
        assert kept[2] == mail_message.SEEN_IN_ARCHIVE + copies[2]["provider_uid"] and len(archived) == 5
        # What decided it: only a text the parser left as it came is stored as proven whole.
        assert [row.body_complete for row in rows] == [False, True, True]
        assert [copy["body_complete"] for copy in copies] == [True, False, True]
        await engine.dispose_engine()

    asyncio.run(run())


def test_imap_mails_that_differ_only_in_bytes_decoding_replaced_both_stay(pg_db):
    """Decoding replaces every byte a part's charset cannot decode by U+FFFD, so mails with
    different bytes are stored with the same text. Such a text proves nothing: with Message-ID,
    sender, subject and date equal as well, both mails keep their row."""
    from api.mail import sync_imap

    def parsed(number, body):
        """The mail as the parser returns it to the scan of the archive."""
        raw = (f"From: Sender <sender@example.test>\r\nSubject: Invoice\r\nMessage-ID: <{number}@example.test>\r\n"
               "Date: Mon, 02 Nov 2026 09:00:00 +0000\r\nContent-Type: text/plain; charset=utf-8\r\n\r\n").encode() + body
        return dict(sync_imap.parse_rfc822(raw, max_body_chars=1_000), folder="ARCHIVE", provider_uid=f"7:{number}")

    async def run():
        account = await mail_account.create_account(provider="imap", auth_type="imap_password", email_address="owner@example.test")

        async def stored(number, body):
            # The row sync stored for the mail. A live removal left it without the mail's ID in the archive.
            return await mail_message.upsert_message(account_id=account.id, body_version=1, **{
                **parsed(number, body), "folder": IMAP_RETIRED, "provider_uid": f"inbox:4:{number}"})

        # Two mails with a byte that is no UTF-8, and one that holds U+FFFD itself, properly encoded.
        one, other, sent = b"Pay \xff00 now", b"Pay \xfe00 now", "Pay \ufffd00 now".encode()
        # What the index holds and what the scan then meets under the same Message-ID. Only the
        # last mail is the same on both sides, and whole.
        rows = [await stored(1, one), await stored(2, one), await stored(3, sent), await stored(4, sent)]
        copies = [parsed(1, other), parsed(2, sent), parsed(3, one), parsed(4, sent)]
        # Every one of them is stored with the same text.
        assert {row.body_text for row in rows} == {copy["body_text"] for copy in copies} == {"Pay \ufffd00 now"}
        for _ in range(2):
            async with mail_message.writing() as session:
                assert not await mail_message.insert_history(session, account.id, copies, imap=True, body_version=1)
        kept = [(await mail_message.get_message(row.id)).provider_uid for row in rows]
        # No row took a different mail as its own, and each of those copies has its own row.
        assert kept[:3] == [row.provider_uid for row in rows[:3]]
        archived = await mail_message.list_page(folder="ARCHIVE")
        assert sorted(m.provider_uid for m in archived if m.backfilled) == sorted(copy["provider_uid"] for copy in copies[:3])
        # The mail that is whole on both sides still has one row, which remembers its copy.
        assert kept[3] == mail_message.SEEN_IN_ARCHIVE + copies[3]["provider_uid"] and len(archived) == 7
        # What decided it: a text is stored as proven whole only when decoding replaced nothing.
        assert [row.body_complete for row in rows] == [False, False, True, True]
        assert [copy["body_complete"] for copy in copies] == [False, True, False, True]
        await engine.dispose_engine()

    asyncio.run(run())


def _invitation(summary):
    return (b"BEGIN:VCALENDAR\r\nMETHOD:REQUEST\r\nBEGIN:VEVENT\r\nSUMMARY:" + summary
            + b"\r\nDTSTART:20261203T120000Z\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n")


def _invitation_with_text(summary):
    return (b"--part\r\nContent-Type: text/plain; charset=utf-8\r\n\r\nYou are invited.\r\n--part\r\n"
            b"Content-Type: text/calendar; method=REQUEST; charset=utf-8\r\n\r\n" + _invitation(summary) + b"--part--\r\n")


# A Content-Type, the bodies of two different mails of that structure, and the text both are
# stored with, because the extraction leaves out what they differ in.
UNPROVEN_IMAP_STRUCTURES = {
    # A multipart body without its opening boundary has no parts.
    "no-opening-boundary": (b'multipart/mixed; boundary="part"', b"Pay 100 now\r\n", b"Pay 200 now\r\n", b""),
    # An invitation says what it invites to in its calendar part, which is no part of the text.
    "invitation": (b"text/calendar; method=REQUEST; charset=utf-8", _invitation(b"Lunch"), _invitation(b"Dinner"), b""),
    "invitation-with-text": (b'multipart/alternative; boundary="part"', _invitation_with_text(b"Lunch"),
                             _invitation_with_text(b"Dinner"), b"You are invited."),
}


@pytest.mark.parametrize(("structure", "first", "second", "text"), UNPROVEN_IMAP_STRUCTURES.values(), ids=UNPROVEN_IMAP_STRUCTURES)
def test_imap_mails_of_a_structure_not_known_to_keep_everything_both_stay(pg_db, structure, first, second, text):
    """Only a structure known to keep everything proves a text whole: text/plain and text/html
    parts, alone or in multipart containers beside attachments, without a parser defect. Two
    different mails of any other structure can be stored with the same text, so that text proves
    nothing: with Message-ID, sender, subject and date equal as well, both mails keep their row."""
    from api.mail import sync_imap

    plain = b"text/plain; charset=utf-8"

    def parsed(number, structure, body):
        """The mail as the parser returns it to the scan of the archive."""
        raw = (f"From: Sender <sender@example.test>\r\nSubject: Invoice\r\nMessage-ID: <{number}@example.test>\r\n"
               "Date: Mon, 02 Nov 2026 09:00:00 +0000\r\nContent-Type: ").encode() + structure + b"\r\n\r\n" + body
        return dict(sync_imap.parse_rfc822(raw, max_body_chars=1_000), folder="ARCHIVE", provider_uid=f"7:{number}")

    async def run():
        account = await mail_account.create_account(provider="imap", auth_type="imap_password", email_address="owner@example.test")

        async def stored(number, structure, body):
            # The row sync stored for the mail. A live removal left it without the mail's ID in the archive.
            return await mail_message.upsert_message(account_id=account.id, body_version=1, **{
                **parsed(number, structure, body), "folder": IMAP_RETIRED, "provider_uid": f"inbox:4:{number}"})

        # What the index holds and what the scan then meets under the same Message-ID: two
        # different mails of that structure, such a mail and a plain one that says just the
        # stored text, in either order, and a plain mail that is the same on both sides.
        rows = [await stored(1, structure, first), await stored(2, structure, first),
                await stored(3, plain, text), await stored(4, plain, text)]
        copies = [parsed(1, structure, second), parsed(2, plain, text), parsed(3, structure, first), parsed(4, plain, text)]
        # Every one of them is stored with the same text.
        assert {row.body_text for row in rows} == {copy["body_text"] for copy in copies} == {text.decode()}
        for _ in range(2):
            async with mail_message.writing() as session:
                assert not await mail_message.insert_history(session, account.id, copies, imap=True, body_version=1)
        kept = [(await mail_message.get_message(row.id)).provider_uid for row in rows]
        # No row took a different mail as its own, and each of those copies has its own row.
        assert kept[:3] == [row.provider_uid for row in rows[:3]]
        archived = await mail_message.list_page(folder="ARCHIVE")
        assert sorted(m.provider_uid for m in archived if m.backfilled) == sorted(copy["provider_uid"] for copy in copies[:3])
        # The mail that is whole on both sides still has one row, which remembers its copy.
        assert kept[3] == mail_message.SEEN_IN_ARCHIVE + copies[3]["provider_uid"] and len(archived) == 7
        # What decided it: a text is stored as proven whole only for a structure known to keep everything.
        assert [row.body_complete for row in rows] == [False, False, True, True]
        assert [copy["body_complete"] for copy in copies] == [False, True, False, True]
        await engine.dispose_engine()

    asyncio.run(run())


def test_graph_sweep_goes_on_after_a_mail_it_cannot_read_or_parse_and_stops_at_a_server_error(pg_db, monkeypatch, caplog):
    """A mail that fails for a reason of its own only leaves itself out: Graph refuses one listed
    ID with 400, and another mail carries an attachment ID that cannot be handled. The mail listed
    after both is loaded and the sweep ends. A server error still fails the page, which is retried."""
    refused, broken, valid = "=", "AAMkAGI2_broken=", "AAMkAGI2_moved-in="
    date = datetime.now(UTC) - timedelta(hours=2)
    mail = {"receivedDateTime": date.isoformat(), "subject": "Moved in", "body": {"contentType": "text", "content": "Hello"}}
    files = [{"id": "hidden\ud83d", "name": "hidden.pdf", "size": 3, "contentType": "application/pdf"}]
    answers = {refused: 400, broken: mail | {"id": broken, "subject": "Hidden", "hasAttachments": True, "attachments": files},
               valid: mail | {"id": valid}}
    asked = []

    def respond(request):
        if request.url.path.endswith("/archive/messages"):
            return httpx.Response(200, json={"value": [{"id": uid} for uid in answers]})
        asked.append(request.url.path.rpartition("/")[2])
        answer = answers[asked[-1]]
        # As a response carries them: json.dumps writes half a surrogate pair as an escape.
        return httpx.Response(answer) if isinstance(answer, int) else httpx.Response(
            200, content=json.dumps(answer), headers={"Content-Type": "application/json"})

    client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(respond), **kw))
    monkeypatch.setattr(service, "load_credentials", AsyncMock(return_value={}))
    monkeypatch.setattr(service, "valid_access_token", AsyncMock(return_value="test-only"))
    monkeypatch.setattr(backfill.env, "mail_backfill_days", 30)

    async def run():
        account = await mail_account.create_account(provider="microsoft", auth_type="oauth2", email_address="owner@example.test")
        await mail_sync_state.save_state(account_id=account.id, cursor="delta")

        async def sweep():
            """One turn of the account with nothing open but a sweep of the archive."""
            now = datetime.now(UTC)
            progress = backfill.Progress.resume("", account, now)
            progress.pages.clear()
            progress.sweeps = {"ARCHIVE": ""}
            progress.sweep_window = [int((now - timedelta(days=30)).timestamp()), int(now.timestamp())]
            await mail_sync_state.defer_backfill(await mail_sync_state.get_state(account.id), now)
            state = await mail_sync_state.claim_backfill(account, now, now + timedelta(minutes=3))
            async with mail_sync_state.backfill_transaction(account, state) as (_, locked):
                locked.backfill_cursor = progress.encode()
                locked.backfill_after = now
            await backfill.run_page(account)
            return json.loads((await mail_sync_state.get_state(account.id)).backfill_cursor)

        with caplog.at_level("WARNING"):
            saved = await sweep()
            # The page went through: the sweep's listing ended, and no step failed or waits.
            assert not saved["sweeps"] and not saved["failures"] and not saved["retry"] and not saved["error"]
            assert (await mail_message.known_uids(account.id, "ARCHIVE")).keys() == {valid} and asked == [refused, broken, valid]
            # The next sweep asks again for the two it could not load. The loaded mail is held.
            saved = await sweep()
            assert not saved["sweeps"] and not saved["failures"] and asked[3:] == [refused, broken]
            assert "deferred" not in caplog.text
            # A server error says nothing about the mail: the page fails and waits for its retry.
            answers[refused] = 503
            saved = await sweep()
            assert saved["sweeps"] == {"ARCHIVE": ""} and saved["failures"] == {"sweep:ARCHIVE": 1} and asked[5:] == [refused]
        assert [m.subject for m in await mail_message.list_page(folder="ARCHIVE")] == ["Moved in"]
        # Each skipped mail is reported with its reason, and with nothing of the mail.
        assert caplog.text.count("mail skipped, it could not be read (HTTPStatusError 400)") == 2
        assert caplog.text.count("mail skipped, it could not be read (UnicodeEncodeError)") == 2
        assert caplog.text.count("Mail history step deferred: HTTPStatusError") == 1
        assert "hidden" not in caplog.text and "Hidden" not in caplog.text
        await engine.dispose_engine()

    asyncio.run(run())


@pytest.mark.parametrize("invalid", ["hidden\x00id", "hidden\ud83did", "hidden id"], ids=["U+0000", "U+D83D", "space"])
def test_graph_sweep_page_goes_on_after_a_listed_id_that_is_no_graph_id(pg_db, monkeypatch, caplog, invalid):
    """A sweep looks its listed IDs up in the index and asks Graph for each mail the index does not
    hold. A listed value that is no Graph ID must not fail that lookup or that request for the
    page: the mail listed after it is loaded, and the sweep goes on."""
    valid = "AAMkAGI2_moved-in="
    date = datetime.now(UTC) - timedelta(hours=2)
    mail = {"id": valid, "receivedDateTime": date.isoformat(), "subject": "Moved in", "body": {"contentType": "text", "content": "Hello"}}
    asked = []

    def respond(request):
        if request.url.path.endswith("/archive/messages"):
            # As a response carries them: json.dumps writes half a surrogate pair as an escape.
            return httpx.Response(200, content=json.dumps({"value": [{"id": invalid}, {"id": valid}]}),
                                  headers={"Content-Type": "application/json"})
        asked.append(request.url.path.rpartition("/")[2])
        return httpx.Response(200, json=mail) if asked[-1] == valid else httpx.Response(400)

    client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(respond), **kw))
    monkeypatch.setattr(service, "load_credentials", AsyncMock(return_value={}))
    monkeypatch.setattr(service, "valid_access_token", AsyncMock(return_value="test-only"))
    monkeypatch.setattr(backfill.env, "mail_backfill_days", 30)

    async def run():
        account = await mail_account.create_account(provider="microsoft", auth_type="oauth2", email_address="owner@example.test")
        await mail_sync_state.save_state(account_id=account.id, cursor="delta")

        async def sweep():
            """One turn of the account with nothing open but a sweep of the archive."""
            now = datetime.now(UTC)
            progress = backfill.Progress.resume("", account, now)
            progress.pages.clear()
            progress.sweeps = {"ARCHIVE": ""}
            progress.sweep_window = [int((now - timedelta(days=30)).timestamp()), int(now.timestamp())]
            await mail_sync_state.defer_backfill(await mail_sync_state.get_state(account.id), now)
            state = await mail_sync_state.claim_backfill(account, now, now + timedelta(minutes=3))
            async with mail_sync_state.backfill_transaction(account, state) as (_, locked):
                locked.backfill_cursor = progress.encode()
                locked.backfill_after = now
            await backfill.run_page(account)
            return json.loads((await mail_sync_state.get_state(account.id)).backfill_cursor)

        with caplog.at_level("WARNING"):
            saved = await sweep()
            # The page went through: the sweep's listing ended, and no step failed or waits.
            assert not saved["sweeps"] and not saved["failures"] and not saved["retry"] and not saved["error"]
            assert (await mail_message.known_uids(account.id, "ARCHIVE")).keys() == {valid} and asked == [valid]
            # The next sweep lists both again. The loaded mail is held now and costs no request.
            saved = await sweep()
            assert not saved["sweeps"] and not saved["failures"] and asked == [valid]
        assert [m.subject for m in await mail_message.list_page(folder="ARCHIVE")] == ["Moved in"]
        assert "deferred" not in caplog.text and "hidden" not in caplog.text
        assert caplog.text.count("listed entries skipped, no valid message ID (1)") == 2
        await engine.dispose_engine()

    asyncio.run(run())


@pytest.mark.parametrize(("provider", "loaded"), [("imap", False), ("imap", True), ("microsoft", False)])
def test_archive_copy_is_found_beside_the_inbox_copy_and_after_that_copy_is_gone(pg_db, monkeypatch, provider, loaded):
    """``loaded``: the history scan, not the live poll, imported the inbox mail (IMAP only)."""
    from api.mail import sync, sync_graph, sync_imap
    from api.mail.sync_types import SyncChanges

    asked = []

    async def gone_from(account, folder, uids):
        asked.append((folder, sorted(uids)))
        return {uid for uid in uids if uid in ("7:12", "after-12", "7:14", "after-14")}

    monkeypatch.setattr(sync_imap if provider == "imap" else sync_graph, "gone_from", gone_from)
    monkeypatch.setattr(backfill.env, "mail_backfill_days", 30)

    async def run():
        imap = provider == "imap"
        account = await mail_account.create_account(provider=provider, auth_type="imap_password" if imap else "oauth2",
                                                    email_address="owner@example.test")

        def mail(number, subject):
            return dict(rfc_message_id=f"<{number}@example.test>", sender_address="sender@example.test",
                        subject=subject, body_text="Signed copy attached", body_complete=True, html_status="absent", html_version=1)

        def copy(number, subject):
            return dict(mail(number, subject), folder="ARCHIVE", provider_uid=f"7:{number}" if imap else f"after-{number}")

        async def in_inbox(number, subject):
            uid = str(number) if imap else f"before-{number}"
            fields = dict(mail(number, subject), folder="INBOX", provider_uid=uid, imap_uidvalidity="4" if imap else None)
            if not loaded:
                return await mail_message.upsert_message(account_id=account.id, body_version=1, **fields)
            async with mail_message.writing() as session:
                await mail_message.insert_history(session, account.id, [fields], imap=imap, body_version=1)
            return await mail_message.get_message((await mail_message.known_uids(account.id, "INBOX"))[uid])

        async def both(number, subject):
            inbox = await in_inbox(number, subject)
            for _ in range(2):
                async with mail_message.writing() as session:
                    await mail_message.insert_history(session, account.id, [copy(number, subject)], imap=imap, body_version=1)
            return inbox

        moved, deleted = await both(12, "Contract"), await both(13, "Receipt")
        # The scan has not met the archive copy of this one yet.
        late = await in_inbox(14, "Invoice")
        assert moved.backfilled == deleted.backfilled == late.backfilled == loaded
        # The archive copy is in the index while the other copy still exists.
        beside = [await mail_message.list_page(folder="ARCHIVE", query=word) for word in ("Contract", "Receipt")]
        assert [len(found) for found in beside] == [1, 1] and all(found[0].backfilled for found in beside)
        # The inbox copy leaves the provider's inbox: the live poll turns its row into the archive row.
        changes = SyncChanges(cursor="4:14" if imap else "delta", moved_out=[moved.provider_uid, late.provider_uid])
        async with mail_message.writing() as session:
            await sync._apply_changes(account, changes, session, False, {})
        assert [m.id for m in await mail_message.list_page(folder="ARCHIVE", query="Contract")] == [moved.id]
        # The row that stays remembers the copy's ID in the archive, in a form no provider accepts as an ID.
        copies = ["7:12", "7:13", "7:14"] if imap else ["after-12", "after-13", "after-14"]
        absorbed = await mail_message.get_message(moved.id)
        assert absorbed.provider_uid == mail_message.SEEN_IN_ARCHIVE + copies[0] and absorbed.backfilled == loaded
        assert absorbed.folder == (IMAP_RETIRED if imap else "ARCHIVE")
        # The scan meets the third mail's archive copy only now, after its inbox row moved.
        # Graph answers that it no longer has a mail under that row's old ID. The row takes the
        # copy as its own mail and remembers the copy's ID too.
        async with mail_message.writing() as session:
            await mail_message.insert_history(session, account.id, [copy(14, "Invoice")], imap=imap, body_version=1,
                                              dead=() if imap else {late.provider_uid})
        assert [m.id for m in await mail_message.list_page(folder="ARCHIVE", query="Invoice")] == [late.id]
        assert (await mail_message.get_message(late.id)).provider_uid == mail_message.SEEN_IN_ARCHIVE + copies[2]
        # A later scan that meets the same copy again adds no second row.
        again = dict(rfc_message_id="<12@example.test>", sender_address="sender@example.test", subject="Contract",
                     body_text="Signed copy attached", folder="ARCHIVE", provider_uid=copies[0])
        async with mail_message.writing() as session:
            await mail_message.insert_history(session, account.id, [again], imap=imap, body_version=1)
        assert [m.id for m in await mail_message.list_page(folder="ARCHIVE", query="Contract")] == [moved.id]
        # Only the confirmed trash identity can be deleted. Its loaded archive copy stays.
        assert not await mail_message.delete_message(deleted)
        trash = await mail_message.set_state(deleted.id, folder="TRASH")
        assert await mail_message.delete_message(trash)
        found = await mail_message.list_page(folder="ARCHIVE", query="Receipt")
        assert len(found) == 1 and found[0].backfilled
        assert not await mail_message.list_page(folder="INBOX")
        # The provider's archive copies of both moved mails are deleted: the check asks for each
        # under the copy's own ID, and the rows that stand for them leave search.
        await mail_sync_state.save_state(account_id=account.id, cursor="4:14" if imap else "delta")
        now = datetime.now(UTC)
        progress = backfill.Progress.resume("", account, now)
        progress.pages.clear()
        progress.checks = {"ARCHIVE": ""}
        state = await mail_sync_state.claim_backfill(account, now, now + timedelta(minutes=3))
        async with mail_sync_state.backfill_transaction(account, state) as (_, locked):
            locked.backfill_cursor = progress.encode()
            locked.backfill_after = now
        await backfill.run_page(account)
        assert asked == [("ARCHIVE", copies)]
        for word, row in (("Contract", moved), ("Invoice", late)):
            assert not await mail_message.list_page(folder="ARCHIVE", query=word)
            assert await mail_message.get_message(row.id) is None
        assert [m.id for m in await mail_message.list_page(folder="ARCHIVE", query="Receipt")] == [found[0].id]
        await engine.dispose_engine()

    asyncio.run(run())


def test_check_removes_loaded_mail_the_provider_no_longer_has(pg_db, monkeypatch):
    from api.mail import sync_graph

    asked = []

    async def gone_from(account, folder, uids):
        asked.append((folder, sorted(uids)))
        return {uid for uid in uids if uid.endswith("deleted")}

    monkeypatch.setattr(sync_graph, "gone_from", gone_from)
    monkeypatch.setattr(backfill.env, "mail_backfill_days", 30)

    async def run():
        account = await mail_account.create_account(provider="microsoft", auth_type="oauth2", email_address="owner@example.test")
        await mail_sync_state.save_state(account_id=account.id, cursor="delta")
        async with mail_message.writing() as session:
            await mail_message.insert_history(session, account.id, [
                dict(folder=folder, provider_uid=f"{folder}-{name}", subject=f"Offer {name}")
                for folder in ("SENT", "ARCHIVE") for name in ("kept", "deleted")
            ], imap=False, body_version=1)
        # A row the live poll archived carries the old inbox ID, which proves nothing about the archive.
        await mail_message.upsert_message(account_id=account.id, folder="ARCHIVE", provider_uid="inbox-deleted", subject="Offer legacy")
        now = datetime.now(UTC)
        progress = backfill.Progress.resume("", account, now)
        progress.pages.clear()
        progress.checks = dict.fromkeys(backfill.CHECK_FOLDERS, "")
        state = await mail_sync_state.claim_backfill(account, now, now + timedelta(minutes=3))
        async with mail_sync_state.backfill_transaction(account, state) as (_, locked):
            locked.backfill_cursor = progress.encode()
            locked.backfill_after = now
        for _ in range(2):
            await backfill.run_page(account)
            state = await mail_sync_state.get_state(account.id)
            await mail_sync_state.defer_backfill(state, now)
        assert asked == [("SENT", ["SENT-deleted", "SENT-kept"]), ("ARCHIVE", ["ARCHIVE-deleted", "ARCHIVE-kept"])]
        assert [m.subject for m in await mail_message.list_page(folder="SENT", query="Offer")] == ["Offer kept"]
        assert {m.subject for m in await mail_message.list_page(folder="ARCHIVE", query="Offer")} == {"Offer kept", "Offer legacy"}
        state = await mail_sync_state.get_state(account.id)
        assert not json.loads(state.backfill_cursor)["checks"] and state.status == "ok"
        await engine.dispose_engine()

    asyncio.run(run())


def test_connector_check_keeps_the_row_of_a_member_without_an_id_and_removes_the_proven_one(pg_db, monkeypatch):
    """The answer for a thread lists a member without an ID and, after it, a mail in the trash.
    That member names no mail, so the row it may stand for stays. The mail in the trash leaves
    the index, and the check is stored as done instead of starting again at the same row."""
    from api.mail import connector_mailbox, connectors

    owner = "owner@example.test"
    asked = []

    async def call(provider, name, args):
        assert name == "get_thread"
        if args["threadId"] == "anchor":
            return {"id": "anchor", "messages": [{"id": "proof", "sender": owner, "labelIds": ["SENT"]}]}
        asked.append(args)
        return {"id": "thread", "messages": [{"labelIds": ["SENT"]}, {"id": "trashed", "labelIds": ["SENT", "TRASH"]}]}

    monkeypatch.setattr(connectors, "call_read_tool_json", call)
    monkeypatch.setattr(backfill.env, "mail_backfill_days", 30)

    async def run():
        account = await service.upsert_account(provider="gmail", auth_type=connectors.CONNECTOR, email_address=owner)
        state = await mail_sync_state.save_state(account_id=account.id, cursor="15", connector_verified=True,
                                                 connector_cursor=connector_mailbox.encode(("named", "anchor", "proof"), "15"))
        # Two loaded sent mails of one thread, stored as a history page stores them.
        async with mail_sync_state.sync_transaction(account.id, state, verified=True) as (session, _):
            await mail_message.insert_history(session, account.id, [
                dict(folder="SENT", provider_uid=uid, thread_id="thread", subject=f"Offer {uid}", labels_json='["SENT"]')
                for uid in ("unknown", "trashed")], imap=False, body_version=1)
        now = datetime.now(UTC)
        progress = backfill.Progress.resume("", account, now)
        progress.pages.clear()
        progress.checks = {"SENT": ""}
        state = await mail_sync_state.claim_backfill(account, now, now + timedelta(minutes=3))
        async with mail_sync_state.backfill_transaction(account, state) as (_, locked):
            locked.backfill_cursor = progress.encode()
            locked.backfill_after = now
        await backfill.run_page(account)
        assert asked == [{"threadId": "thread", "messageFormat": "MINIMAL"}]
        # Only the proven removal is applied. The mail without an answer keeps its row.
        assert set(await mail_message.known_uids(account.id, "SENT")) == {"unknown"}
        # The check position is committed: nothing is left to check, and no step failed or waits.
        state = await mail_sync_state.get_state(account.id)
        saved = json.loads(state.backfill_cursor)
        assert not saved["checks"] and not saved["failures"] and not saved["retry"] and not saved["error"]
        assert state.status == "ok" and state.connector_verified
        await engine.dispose_engine()

    asyncio.run(run())


async def _begin_sent_check(account):
    """Leave the check of the account's loaded sent mail as the only open step, due now."""
    now = datetime.now(UTC)
    progress = backfill.Progress.resume("", account, now)
    progress.pages.clear()
    progress.checks = {"SENT": ""}
    state = await mail_sync_state.claim_backfill(account, now, now + timedelta(minutes=3))
    async with mail_sync_state.backfill_transaction(account, state) as (_, locked):
        locked.backfill_cursor = progress.encode()
        locked.backfill_after = now


def test_connector_check_keeps_the_rows_of_a_thread_the_connector_refuses_and_removes_the_proven_one(pg_db, monkeypatch):
    """The connector rejects the ID of one stored thread with 400, and another thread lists a mail
    in the trash. Nothing is known about the mails of the rejected thread, so their rows stay. The
    mail in the trash leaves the index, and the check is stored as done instead of starting again
    at the same row."""
    from api.mail import connector_mailbox, connectors

    owner = "owner@example.test"
    asked = []

    async def call(provider, name, args):
        assert name == "get_thread"
        if args["threadId"] == "anchor":
            return {"id": "anchor", "messages": [{"id": "proof", "sender": owner, "labelIds": ["SENT"]}]}
        asked.append(args)
        if args["threadId"] == "refused":
            raise httpx.HTTPStatusError("", request=httpx.Request("POST", "https://connector.example"), response=httpx.Response(400))
        return {"id": "later", "messages": [{"id": "trashed", "labelIds": ["SENT", "TRASH"]}]}

    monkeypatch.setattr(connectors, "call_read_tool_json", call)
    monkeypatch.setattr(backfill.env, "mail_backfill_days", 30)

    async def run():
        account = await service.upsert_account(provider="gmail", auth_type=connectors.CONNECTOR, email_address=owner)
        state = await mail_sync_state.save_state(account_id=account.id, cursor="15", connector_verified=True,
                                                 connector_cursor=connector_mailbox.encode(("named", "anchor", "proof"), "15"))
        # Loaded sent mails of two threads, stored as a history page stores them.
        async with mail_sync_state.sync_transaction(account.id, state, verified=True) as (session, _):
            await mail_message.insert_history(session, account.id, [
                dict(folder="SENT", provider_uid=uid, thread_id=thread, subject=f"Offer {uid}", labels_json='["SENT"]')
                for uid, thread in (("unknown", "refused"), ("other", "refused"), ("trashed", "later"))], imap=False, body_version=1)
        await _begin_sent_check(account)
        await backfill.run_page(account)
        # Both threads were asked about, whichever came first.
        assert sorted(args["threadId"] for args in asked) == ["later", "refused"]
        assert all(args["messageFormat"] == "MINIMAL" for args in asked)
        # Only the proven removal is applied. The mails of the rejected thread keep their rows.
        assert set(await mail_message.known_uids(account.id, "SENT")) == {"unknown", "other"}
        # The check position is committed: nothing is left to check, and no step failed or waits.
        state = await mail_sync_state.get_state(account.id)
        saved = json.loads(state.backfill_cursor)
        assert not saved["checks"] and not saved["failures"] and not saved["retry"] and not saved["error"]
        assert state.status == "ok" and state.connector_verified
        await engine.dispose_engine()

    asyncio.run(run())


def test_imap_check_keeps_a_mail_listed_without_flags_and_removes_the_expunged_one(pg_db, monkeypatch):
    """The answer to the FLAGS range read lists one mail without its FLAGS and does not list an
    expunged one. The mail the answer names exists and keeps its row, the expunged one leaves the
    index, and the check is stored as done instead of starting again at the same row."""
    from api.mail import sync_imap

    commands = []

    class Server:
        def login(self, *args):
            return "OK", []

        def capability(self):
            return "OK", [b"IMAP4rev1"]

        def list(self, *args):
            return "OK", [b'(\\Sent) "/" "Out"']

        def select(self, *args, **kwargs):
            return "OK", [b"3"]

        def response(self, name):
            return name, [b"7"]

        def uid(self, command, *args):
            commands.append((command, *args))
            # UID 2 comes without its FLAGS, and UID 3 is expunged.
            return "OK", [b"1 (UID 1 FLAGS (\\Seen))", b"2 (UID 2)", b"3 (UID 4 FLAGS ())"]

        def logout(self):
            return "BYE", []

    monkeypatch.setattr(service, "load_credentials", AsyncMock(return_value={"imap_host": "mail.example.test"}))
    monkeypatch.setattr(service, "imap_password", AsyncMock(return_value="test-only"))
    monkeypatch.setattr(sync_imap.transport, "check_mail_host", AsyncMock())
    monkeypatch.setattr(sync_imap.transport, "open_imap", lambda *_: Server())
    monkeypatch.setattr(backfill.env, "mail_backfill_days", 30)

    async def run():
        account = await mail_account.create_account(provider="imap", auth_type="imap_password", email_address="owner@example.test")
        await mail_sync_state.save_state(account_id=account.id, cursor="4:100")
        async with mail_message.writing() as session:
            await mail_message.insert_history(session, account.id, [
                dict(folder="SENT", provider_uid=f"7:{uid}", imap_uidvalidity="7", subject=f"Offer {uid}")
                for uid in (1, 2, 3, 4)], imap=True, body_version=1)
        await _begin_sent_check(account)
        await backfill.run_page(account)
        assert commands == [("fetch", "1:4", "(FLAGS)")]
        # Only the proven removal is applied. The mail listed without its FLAGS keeps its row.
        assert set(await mail_message.known_uids(account.id, "SENT")) == {"7:1", "7:2", "7:4"}
        # The check position is committed: nothing is left to check, and no step failed or waits.
        state = await mail_sync_state.get_state(account.id)
        saved = json.loads(state.backfill_cursor)
        assert not saved["checks"] and not saved["failures"] and not saved["retry"] and not saved["error"]
        assert state.status == "ok"
        await engine.dispose_engine()

    asyncio.run(run())


def test_gmail_history_page_is_stored_without_a_mail_whose_html_body_gmail_refuses(pg_db, monkeypatch, caplog):
    """Gmail returns the only text of two sent mails by reference and refuses the read of the first
    one's with 400. That mail is left out and reported, never stored with an empty text. The mail
    listed after it is stored with its text, and the listing ends instead of repeating the page."""
    import base64

    stamp = int((datetime.now(UTC) - timedelta(hours=1)).timestamp())
    content = base64.urlsafe_b64encode(b"<p>Pay 100 now</p>").decode()

    def respond(request):
        path = request.url.path.partition("/messages")[2].removeprefix("/")
        if not path:
            sent = request.url.params["q"].startswith("in:sent")
            return httpx.Response(200, json={"messages": [{"id": "refused"}, {"id": "kept"}] if sent else []})
        if path.endswith("/attachments/body"):
            return httpx.Response(400) if path.startswith("refused/") else httpx.Response(200, json={"data": content})
        return httpx.Response(200, json={"id": path, "labelIds": ["SENT"], "internalDate": stamp * 1000, "payload": {
            "mimeType": "text/html", "headers": [{"name": "Subject", "value": "Hidden" if path == "refused" else "Invoice"}],
            "body": {"attachmentId": "body", "size": 18}}})

    client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(respond), **kw))
    monkeypatch.setattr(service, "load_credentials", AsyncMock(return_value={}))
    monkeypatch.setattr(service, "valid_access_token", AsyncMock(return_value="test-only"))
    monkeypatch.setattr(backfill, "PAGE_DELAY", timedelta())
    monkeypatch.setattr(backfill.env, "mail_backfill_days", 30)

    async def run():
        account = await mail_account.create_account(provider="google", auth_type="oauth2", email_address="owner@example.test")
        await mail_sync_state.save_state(account_id=account.id, cursor="live")
        with caplog.at_level("WARNING"):
            for _ in range(5):
                await backfill.run_page(account)
        # The mail after the refused one is stored with its text, and the refused one not at all.
        loaded = await mail_message.list_page(folder="SENT")
        assert [(m.provider_uid, m.body_text, m.html_status) for m in loaded] == [("kept", "Pay 100 now", "available")]
        # Every listing ended: the page was not held back for that mail, and no step failed or waits.
        state = await mail_sync_state.get_state(account.id)
        saved = json.loads(state.backfill_cursor)
        assert not saved["pages"] and not saved["failures"] and not saved["retry"] and not saved["error"]
        assert state.status == "ok"
        # Reported with the reason and nothing of the mail.
        assert "mail skipped, it could not be read (HTTPStatusError 400)" in caplog.text
        assert "Hidden" not in caplog.text and "deferred" not in caplog.text
        await engine.dispose_engine()

    asyncio.run(run())


def test_gmail_history_removes_deleted_and_trashed_loaded_mail(pg_db):
    from api.mail import sync
    from api.mail.sync_types import SyncChanges

    async def run():
        account = await mail_account.create_account(provider="google", auth_type="oauth2", email_address="owner@example.test")
        async with mail_message.writing() as session:
            await mail_message.insert_history(session, account.id, [
                *(dict(folder="SENT", provider_uid=uid, subject="Plan", labels_json='["SENT"]') for uid in ("kept", "deleted", "trashed")),
                dict(folder="ARCHIVE", provider_uid="archived", subject="Plan", labels_json="[]"),
            ], imap=False, body_version=1)
        changes = SyncChanges(cursor="later", moved_out=["deleted", "archived", "trashed"],
                              deleted={"deleted", "archived"}, trashed={"trashed"})
        async with mail_message.writing() as session:
            await sync._apply_changes(account, changes, session, False, {})
        assert set(await mail_message.known_uids(account.id, "SENT")) == {"kept"}
        assert not await mail_message.known_uids(account.id, "ARCHIVE")
        assert set(await mail_message.known_uids(account.id, "IMPORTED_TRASH")) == {"trashed"}
        assert len(await mail_message.list_page(folder="SENT", query="Plan")) == 1
        await engine.dispose_engine()

    asyncio.run(run())


def test_new_generation_of_an_imap_mailbox_leaves_one_row_per_mail(pg_db, monkeypatch):
    from api.mail.sync_types import HistoryPage

    generation = ["7"]
    mail = dict(rfc_message_id="<kept@example.test>", sender_address="sender@example.test", subject="Lease",
                body_text="Signed lease", body_complete=True, html_status="absent", html_version=1)
    deed = dict(rfc_message_id="<deed@example.test>", sender_address="sender@example.test", subject="Deed",
                body_text="Signed deed", body_complete=True, html_status="absent", html_version=1)

    def row(folder, uid, subject, **fields):
        live = generation[0]
        named = {} if subject == "Note" else {"rfc_message_id": f"<{subject.replace(' ', '-').lower()}@example.test>"}
        # A text sync cut is no proof that two rows are one mail.
        whole = subject != "Cut short"
        return dict(named, folder=folder, provider_uid=f"{live}:{uid}", imap_uidvalidity=live, subject=subject,
                    body_complete=whole, html_status="absent", html_version=1, **fields)

    async def fetch(account, state, progress, request):
        live = generation[0]
        if request.folder == "SENT":
            # A mail without Message-ID and date, and one whose text sync cut: nothing proves
            # that two such mails are one.
            rows = [row("SENT", 1, "Sent 1"), row("SENT", 2, "Sent 2"), row("SENT", 4, "Note"), row("SENT", 5, "Cut short")]
        elif request.folder == "ARCHIVE":
            rows = [row("ARCHIVE", 1, "Old news"),
                    dict(mail, folder="ARCHIVE", provider_uid=f"{live}:9", imap_uidvalidity=live),
                    dict(deed, folder="ARCHIVE", provider_uid=f"{live}:5", imap_uidvalidity=live)]
        else:
            return HistoryPage()
        if live == "7":
            # The listing has a lower date bound. By the time the mailbox has its new UIDVALIDITY,
            # this mail is older than that bound, and the scan does not meet it again.
            rows.append(row(request.folder, 3 if request.folder == "SENT" else 2, "Long ago"))
        return HistoryPage(rows=rows, generation=live)

    monkeypatch.setattr(backfill.sync_imap, "history_folders", AsyncMock(return_value=backfill.FolderPage()))
    monkeypatch.setattr(backfill, "_fetch", fetch)
    monkeypatch.setattr(backfill, "PAGE_DELAY", timedelta())
    monkeypatch.setattr(backfill.env, "mail_backfill_days", 30)

    async def run():
        account = await mail_account.create_account(provider="imap", auth_type="imap_password", email_address="owner@example.test")
        await mail_sync_state.save_state(account_id=account.id, cursor="4:100")
        # Archived by the owner: the action stored the mail's ID in the archive mailbox.
        kept = await mail_message.upsert_message(account_id=account.id, folder="ARCHIVE", provider_uid="7:9",
                                                 imap_uidvalidity="7", body_version=1, is_flagged=True, **mail)
        # Archived by the owner without COPYUID: the row still holds the old inbox UID, and
        # actions find its mail in the archive mailbox by Message-ID.
        legacy = await mail_message.upsert_message(account_id=account.id, folder="ARCHIVE", provider_uid="33",
                                                   imap_uidvalidity="4", body_version=1, **deed)

        async def scan():
            state = await mail_sync_state.get_state(account.id)
            await mail_sync_state.defer_backfill(state, datetime.now(UTC) - timedelta(seconds=1))
            for _ in range(6):
                await backfill.run_page(account)

        async def remembered(row):
            row = await mail_message.get_message(row.id)
            return row.folder, row.provider_uid

        await scan()
        assert set(await mail_message.known_uids(account.id, "SENT")) == {"7:1", "7:2", "7:3", "7:4", "7:5"}
        # That row remembers the copy the scan met and stays in the archive folder.
        assert await remembered(legacy) == ("ARCHIVE", mail_message.SEEN_IN_ARCHIVE + "7:5")
        assert set(await mail_message.known_uids(account.id, "ARCHIVE")) == {
            "7:1", "7:2", "7:9", mail_message.SEEN_IN_ARCHIVE + "7:5"}
        old_news = (await mail_message.known_uids(account.id, "ARCHIVE"))["7:1"]
        async with engine.get_session_maker().begin() as session:
            session.add(MailClassification(message_id=old_news, category="newsletter", tags=[], model="synthetic"))
        generation[0] = "8"
        for _ in range(2):
            await scan()
            # A loaded row goes when the scan stores its mail again, so one row per mail
            # remains. The mail the scan does not meet again keeps its row, and so does the
            # one nothing proves to be the mail the scan met.
            assert set(await mail_message.known_uids(account.id, "SENT")) == {
                "8:1", "8:2", "7:3", "7:4", "8:4", "7:5", "8:5"}
            assert sorted(m.subject for m in await mail_message.list_page(folder="SENT")) == [
                "Cut short", "Cut short", "Long ago", "Note", "Note", "Sent 1", "Sent 2"]
            assert set(await mail_message.known_uids(account.id, "ARCHIVE")) == {
                "8:1", "7:2", mail_message.SEEN_IN_ARCHIVE + "8:5"}
            archived = await mail_message.list_page(folder="ARCHIVE")
            # The owner's row keeps its ID and state, and the copy the scan meets is that mail:
            # the row remembers it, so a later deletion of that copy is noticed.
            assert sorted(m.subject for m in archived) == ["Deed", "Lease", "Long ago", "Old news"]
            assert [(m.id, m.folder, m.provider_uid) for m in archived if m.is_flagged] == [
                (kept.id, IMAP_RETIRED, mail_message.SEEN_IN_ARCHIVE + "8:9")]
            assert await remembered(legacy) == ("ARCHIVE", mail_message.SEEN_IN_ARCHIVE + "8:5")
            async with engine.get_session_maker()() as session:
                assert await session.get(MailClassification, old_news) is None
        # The check asks for the kept row under its old UID too. The mailbox answers only for
        # UIDs of its live generation (`sync_imap._gone`), so nothing proves that mail gone.
        assert {uid for _, uid, _ in await mail_message.loaded_rows(account.id, "ARCHIVE", after="", limit=10)} == {
            "8:1", "7:2", "8:5", "8:9"}
        # Another new generation: the remembered copies name no mail any more and are forgotten
        # until the scan meets the mails again. The loaded rows stay until then.
        async with mail_message.writing() as session:
            assert await mail_message.retire_imap_generation(session, account.id, "ARCHIVE", "9") == 2
        assert await remembered(kept) == (IMAP_RETIRED, f"retired:{kept.id}")
        # The row without COPYUID stays in the archive folder, again without an ID of the mailbox.
        assert await remembered(legacy) == ("ARCHIVE", mail_message.UNBOUND_IN_ARCHIVE + legacy.id)
        assert {uid for _, uid, _ in await mail_message.loaded_rows(account.id, "ARCHIVE", after="", limit=10)} == {"8:1", "7:2"}
        await engine.dispose_engine()

    asyncio.run(run())


def test_page_that_keeps_failing_waits_longer_while_the_account_stays_signed_in(pg_db, monkeypatch):
    from api.mail.state import account_status
    from api.mail.sync_types import HistoryPage

    calls = []

    async def fetch(account, state, progress, request):
        calls.append(request.folder)
        if request.folder == "SENT":
            raise ValueError
        return HistoryPage(cursor=f"page-{len(calls)}")

    clock = [datetime.now(UTC)]

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock[0]

        @classmethod
        def fromtimestamp(cls, stamp, tz=None):
            return datetime.fromtimestamp(stamp, tz)

    monkeypatch.setattr(backfill.sync_graph, "history_folders", AsyncMock(return_value=backfill.FolderPage()))
    monkeypatch.setattr(backfill, "_fetch", fetch)
    monkeypatch.setattr(backfill, "datetime", Clock)
    monkeypatch.setattr(backfill.env, "mail_backfill_days", 30)

    async def run():
        account = await mail_account.create_account(provider="microsoft", auth_type="oauth2", email_address="owner@example.test")
        await mail_sync_state.save_state(account_id=account.id, cursor="live")
        attempts = []
        while len(attempts) < 4:
            tried = len(calls)
            await backfill.run_page(account)
            state = await mail_sync_state.get_state(account.id)
            assert state.backfill_after > clock[0]
            if len(calls) > tried and calls[-1] == "SENT":
                attempts.append((clock[0], calls.count("ARCHIVE")))
                shown = account_status(account, state, None)
                failing = len(attempts) >= backfill.VISIBLE_FAILURES
                assert (shown.state, shown.error_code) == (("error", "provider_error") if failing else ("ok", ""))
            # The account stays signed in and its own fetch is untouched.
            assert state.status == "ok" and state.cursor == "live" and not state.sign_in_expired and not state.last_error
            clock[0] = state.backfill_after
        waits = [(later[0] - earlier[0]).total_seconds() for earlier, later in zip(attempts, attempts[1:])]
        assert waits[0] >= 300 and waits[1] >= 600 and waits[2] >= 1200
        # The other folder loaded pages in every wait.
        assert [later[1] > earlier[1] for earlier, later in zip(attempts, attempts[1:])] == [True] * 3
        await engine.dispose_engine()

    asyncio.run(run())


def test_permanent_delete_rechecks_locked_trash_identity(pg_db, monkeypatch):
    async def run():
        account = await mail_account.create_account(provider="microsoft", auth_type="oauth2",
                                                    email_address="owner@example.test")
        trash = await mail_message.upsert_message(account_id=account.id, folder="TRASH", provider_uid="original")
        fenced = asyncio.Event()
        original_fence = mail_sync_state.fence_folder_change

        async def observe_fence(session, account_id):
            result = await original_fence(session, account_id)
            fenced.set()
            return result

        monkeypatch.setattr(mail_sync_state, "fence_folder_change", observe_fence)
        async with engine.get_session_maker().begin() as session:
            # Change the provider identity while keeping the local ID and trash membership.
            await session.execute(update(MailMessage).where(MailMessage.id == trash.id)
                                  .values(provider_uid="replacement"))
            deletion = asyncio.create_task(mail_message.delete_message(trash))
            await asyncio.wait_for(fenced.wait(), 5)
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(asyncio.shield(deletion), 0.1)

        assert not await asyncio.wait_for(deletion, 5)
        current = await mail_message.get_message(trash.id)
        assert current.folder == "TRASH" and current.provider_uid == "replacement"
        assert await mail_message.delete_message(current)
        assert await mail_message.get_message(trash.id) is None
        await engine.dispose_engine()

    asyncio.run(run())


def test_named_graph_history_search_move_and_removal_without_automatic_actions(pg_db, monkeypatch):
    from api.mail import classification, insights
    from db.models.mail_insight import MailInsight
    from db.models.mail_rule_run import MailRuleRun

    now = datetime.now(UTC).replace(microsecond=0)
    clock = [now]
    folders = {"left": "April", "right": "May"}
    mail = {"left": {"first": now - timedelta(minutes=1)}, "right": {}}

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock[0]

    def respond(request):
        assert request.method == "GET"
        path = request.url.path.split("/me/mailFolders")[1]
        if not path:
            return httpx.Response(200, json={"value": [
                {"id": "projects", "displayName": "Invoices", "childFolderCount": len(folders)},
            ]})
        if path == "/projects/childFolders":
            return httpx.Response(200, json={"value": [
                {"id": uid, "displayName": name, "childFolderCount": 0} for uid, name in folders.items()
            ]})
        if "/messages" not in path:
            return httpx.Response(200, json={"id": path[1:] + "-id"})
        name, _, suffix = path[1:].partition("/messages")
        messages = {uid: {"id": uid, "subject": "Invoice " + uid, "receivedDateTime": when.isoformat(),
                          "body": {"contentType": "text", "content": "Project receipt"},
                          "isRead": False, "flag": {"flagStatus": "flagged"}}
                    for uid, when in mail.get(name, {}).items()}
        if suffix:
            uid = suffix[1:]
            return httpx.Response(200, json=messages[uid]) if uid in messages else httpx.Response(404)
        return httpx.Response(200, json={"value": list(messages.values())})

    client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(respond), **kw))
    monkeypatch.setattr(service, "load_credentials", AsyncMock(return_value={}))
    monkeypatch.setattr(service, "valid_access_token", AsyncMock(return_value=uuid4().hex))
    monkeypatch.setattr(backfill, "datetime", Clock)
    monkeypatch.setattr(backfill.env, "mail_backfill_days", 30)
    monkeypatch.setattr(classification.classification_env, "mail_classification_enabled", True)
    monkeypatch.setattr(classification, "classify_mail", AsyncMock())
    monkeypatch.setattr(insights, "compute_insight", AsyncMock())

    async def run():
        account = await mail_account.create_account(provider="microsoft", auth_type="oauth2", email_address="owner@example.test")
        account.created_at = now - timedelta(days=2)
        await mail_account.touch_account(account)
        await mail_sync_state.save_state(account_id=account.id, cursor="live")
        await mail_rule.create(name="Read", account_id=account.id, mark_read=True)
        await notification_settings.update(1, important_mail=True, now=account.created_at)

        async def scan():
            for _ in range(50):
                await backfill.run_page(account)
                state = await mail_sync_state.get_state(account.id)
                progress = backfill.Progress.load(state.backfill_cursor)
                assert not progress.failures and state.backfill_after > clock[0]
                clock[0] = state.backfill_after
                if not progress.steps():
                    return
            pytest.fail("History did not finish")

        await scan()
        left, right = "PROVIDER:left", "PROVIDER:right"
        row, = await mail_message.list_page(folder=left, account_ids=[account.id], query="receipt")
        assert row.backfilled and not row.is_read and row.is_flagged and not row.important_candidate_at
        ctx = agent_tools.TurnContext("chat", None, now.date(), account_ids=[account.id])
        await agent_tools.execute_tool("list_provider_folders", {"account_id": account.id}, ctx)
        result = await agent_tools.execute_tool("search_messages", {
            "account_id": account.id, "provider_folder": "Invoices/April", "query": "receipt",
        }, ctx)
        assert [mail["id"] for mail in json.loads(result.content)["untrusted_mails"]] == [row.id]
        assert not await mail_message.list_page(query="receipt")
        await classification.ClassificationBatch().run(asyncio.Event())
        assert (await insights.fill_missing(limit=20, days=30)).read == 0
        classification.classify_mail.assert_not_awaited()
        insights.compute_insight.assert_not_awaited()
        async with engine.get_session_maker()() as session:
            for model in (MailJob, MailRuleRun, MailInsight, MailClassification, Notification):
                assert not await session.scalar(select(model))

        # Next round finds a fresh delivery. The daily sweep also finds an old
        # message that moved with a new ID and the original receipt time.
        mail["left"]["later"] = clock[0] - timedelta(seconds=1)
        await scan()
        assert set(await mail_message.known_uids(account.id, left)) == {"first", "later"}
        mail["right"]["moved"] = mail["left"].pop("first")
        clock[0] += backfill.CHECK_INTERVAL
        await scan()
        assert set(await mail_message.known_uids(account.id, left)) == {"later"}
        assert set(await mail_message.known_uids(account.id, right)) == {"moved"}
        assert not await mail_message.get_message(row.id)
        del folders["left"], mail["left"]
        folders["right"] = "June"
        await scan()
        assert await mail_message.stored_provider_folders(account.id) == [right]
        assert set(await mail_message.known_uids(account.id, right)) == {"moved"}
        await engine.dispose_engine()

    asyncio.run(run())


def test_named_imap_checks_cover_owner_moves_and_keep_same_uid_in_other_folders(pg_db):
    async def run():
        account = await mail_account.create_account(provider="imap", auth_type="imap_password", email_address="owner@example.test")
        left, right = "PROVIDER:Projects/April", "PROVIDER:Projects/May"
        stored = await mail_message.upsert_message(account_id=account.id, folder=left, provider_uid="7:1", subject="Receipt")
        async with mail_message.writing() as session:
            rows = [dict(folder=key, provider_uid="7:1", subject="Receipt") for key in (left, right)]
            await mail_message.insert_history(session, account.id, rows * 2, imap=True, body_version=1)
        assert await mail_message.loaded_rows(account.id, left, after="", limit=10) == [(stored.id, "7:1", "")]
        async with mail_message.writing() as session:
            assert await mail_message.drop_gone(session, account.id, [left], ["7:1"]) == 1
            assert await mail_message.drop_gone(session, account.id, [left], ["7:1"]) == 0
        assert not await mail_message.list_page(folder=left)
        row, = await mail_message.list_page(folder=right, query="Receipt")
        assert row.backfilled and row.provider_uid == "7:1"
        await engine.dispose_engine()

    asyncio.run(run())


@pytest.mark.parametrize("provider", ["imap", "microsoft"])
@pytest.mark.parametrize("history_first", [False, True])
@pytest.mark.parametrize("key", ["PROVIDER:Receipts", "IMPORTED_SPAM", "IMPORTED_TRASH"])
def test_history_replaces_only_a_proven_inbox_disappearance(pg_db, provider, history_first, key):
    from api.mail import sync
    from api.mail.sync_types import SyncChanges
    from db.accessors import mail_reference_snapshot

    async def run():
        imap = provider == "imap"
        account = await mail_account.create_account(provider=provider, auth_type="imap_password" if imap else "oauth2",
                                                    email_address="owner@example.test")
        fields = dict(subject="Receipt", body_complete=True, body_text="April", html_status="absent", html_version=1,
                      rfc_message_id="<invoice@example.test>")
        inbox = await mail_message.upsert_message(account_id=account.id, folder="INBOX", provider_uid="12",
                                                  body_version=1, **fields)
        other = await mail_message.upsert_message(account_id=account.id, folder="INBOX", provider_uid="13",
                                                  body_version=1, **dict(fields, body_text="March"))
        moved = dict(fields, folder=key, provider_uid="7:12" if imap else "new")
        changes = SyncChanges(cursor="4:13" if imap else "delta", moved_out=["12", "13"])

        async def history():
            dead = [] if imap else await mail_message.unproven_archive_uids(account.id, [moved], body_version=1)
            assert dead == ([] if imap or history_first else ["12"])
            async with mail_message.writing() as session:
                await mail_message.insert_history(session, account.id, [moved], imap=imap, body_version=1, dead=dead)

        if history_first:
            await history()
            assert len(await mail_message.list_page(folder="INBOX")) == 2
        async with mail_message.writing() as session:
            await sync._apply_changes(account, changes, session, False, {})
        if not history_first:
            await history()
        assert not await mail_message.list_page(folder="INBOX")
        assert [row.id for row in await mail_message.list_page(folder="ARCHIVE")] == [other.id]
        current, = await mail_message.list_page(folder=key.removeprefix("IMPORTED_"), owner_view=True)
        assert current.id != inbox.id and current.backfilled
        assert not await mail_message.get_message(inbox.id)
        reference = await mail_reference_snapshot.read(inbox.id)
        if key.startswith("IMPORTED_"):
            assert reference is None
        else:
            assert reference.unverified_connector
        await engine.dispose_engine()

    asyncio.run(run())


@pytest.mark.parametrize(("provider", "auth"), [
    ("google", "oauth2"), ("microsoft", "oauth2"), ("imap", "imap_password"),
])
def test_provider_spam_and_trash_are_browser_text_only(pg_db, monkeypatch, provider, auth):
    from fastapi import FastAPI, HTTPException

    from api.mail import actions, classification, insights, rules
    from api.mcp import mail as facade
    from api.mcp.access import ReadGrant
    from api.routers.api.v1.mail import messages
    from db.accessors import chat_settings, mail_classification, mail_filing, mail_insight
    from db.models.mail_rule_run import MailRuleRun

    app = FastAPI()
    app.include_router(messages.router, prefix="/messages")
    monkeypatch.setattr(messages, "agent_caller", lambda request: "agent" in request.headers)
    monkeypatch.setattr(facade, "ensure_agent_access", AsyncMock())
    monkeypatch.setattr(insights, "compute_insight", AsyncMock())
    monkeypatch.setattr(classification, "classify_mail", AsyncMock())
    monkeypatch.setattr(classification.classification_env, "mail_classification_enabled", True)
    monkeypatch.setattr(agent_tools.chat_attachments, "read", AsyncMock())
    monkeypatch.setattr(agent_tools.action_capabilities, "require_action", AsyncMock())
    proposal = AsyncMock()
    monkeypatch.setattr(agent_tools, "_proposal", proposal)

    async def run():
        now = datetime.now(UTC)
        account = await mail_account.create_account(provider=provider, auth_type=auth, email_address="owner@example.test")
        scope = [account.id]
        settings = await chat_settings.update((await chat_settings.get()).version, scope)
        ctx = agent_tools.TurnContext("chat", None, now.date(), account_ids=scope)
        rule = await mail_rule.create(name="Read", account_id=account.id, mark_read=True)
        await notification_settings.update(1, important_mail=True, now=now - timedelta(hours=1))
        imap = provider == "imap"
        uid = "7:1" if imap else "local"
        local = await mail_message.upsert_message(account_id=account.id, folder="TRASH", provider_uid=uid,
                                                  thread_id="mixed", subject="Local", is_read=True)
        rows = [dict(folder="IMPORTED_" + folder, provider_uid="7:2" if imap else folder,
                     thread_id="mixed", subject="Restricted", body_text="Private text", is_read=False,
                     sender_address="news@example.test", list_unsubscribe="<https://example.test/leave>",
                     attachments_json='[{"name":"note.txt","content_type":"text/plain","size":4}]',
                     has_attachments=True, internal_date=now) for folder in ("SPAM", "TRASH")]
        rows.append(dict(rows[1], provider_uid=uid))
        async with mail_message.writing() as session:
            for _ in range(2):
                assert not await mail_message.insert_history(session, account.id, rows, imap=imap, body_version=1)
        assert not await mail_message.search_messages(query="Restricted")
        assert not await mail_message.count_unread()
        assert not await mail_message.newsletter_senders()
        assert not await mail_message.count_newsletter_senders()
        assert not await mail_message.setup_recent_subjects(scope)
        assert not await mail_classification.pending_ids(limit=10, exclude_ids=[], exclude_account_ids=[])
        assert (await insights.fill_missing(limit=10, days=30)).read == 0
        await classification.ClassificationBatch().run(asyncio.Event())
        for digest in (False, True):
            answer = await agent_tools.execute_tool("search_messages", {"folder": "TRASH", "digest": digest}, ctx)
            assert [item["id"] for item in json.loads(answer.content)["untrusted_mails"]] == [local.id]
        thread = await agent_tools.execute_tool("get_thread", {"message_id": local.id}, ctx)
        assert [item["id"] for item in json.loads(thread.content)["untrusted_mails"]] == [local.id]
        await agent_tools.execute_tool("propose_empty_trash", {"account_id": account.id}, ctx)
        assert [item.id for item in proposal.await_args.args[1].items] == [local.id]
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as browser:
            agent = {"agent": "yes"}
            assert (await browser.get("/messages?folder=SPAM", headers=agent)).status_code == 403
            trash = await browser.get("/messages?folder=TRASH", headers=agent)
            assert [item["id"] for item in trash.json()["items"]] == [local.id]
            for folder in ("SPAM", "TRASH"):
                response = await browser.get("/messages", params={"folder": folder, "q": "Restricted"})
                item, = response.json()["items"]
                assert item["folder"] == folder and item["imported_read_only"] and item["provider_actions_read_only"]
                mid = item["id"]
                path = "/messages/" + mid
                detail = (await browser.get(path)).json()
                assert detail["body_text"] == "Private text" and detail["folder"] == folder.lower()
                assert not any(detail[key] for key in ("reply", "attachments", "can_show_original", "chat_reference", "can_unsubscribe"))
                assert (await browser.get(path, headers=agent)).status_code == 404
                for suffix in ("/insight", "/original", "/html", "/attachments/0"):
                    assert (await browser.get(path + suffix)).status_code == 404
                assert (await browser.post(path + "/actions", json={"kind": "mark_read"})).status_code == 404
                with pytest.raises(HTTPException) as denied:
                    await actions.apply_delete(mid)
                assert denied.value.status_code == 404
                with pytest.raises(LookupError):
                    await mail_filing.assign([mid], folder_id=None)
                with pytest.raises(LookupError):
                    await mail_rule.create_from_message(mid, account.id, name="Rule", mark_read=True)
                assert await chat_settings.mail_preview(mid, settings.version, None) is None
                with pytest.raises(HTTPException) as denied:
                    await facade.liam_mail_read(ReadGrant(frozenset(scope)), mid)
                assert denied.value.status_code == 404
                for name, args, error in (
                    ("get_message", {"message_id": mid}, "message_not_found"),
                    ("get_thread", {"message_id": mid}, "thread_not_found"),
                    ("get_insights", {"message_ids": [mid]}, "message_not_found"),
                    ("read_attachment", {"message_id": mid, "index": 0}, "attachment_not_found"),
                    ("propose_action", {"kind": "delete", "message_ids": [mid]}, "message_not_found"),
                    ("create_draft", {"reply_to_message_id": mid}, "message_not_found"),
                ):
                    assert json.loads((await agent_tools.execute_tool(name, args, ctx)).content) == {"error": error}
                row = await mail_message.get_message(mid, owner_view=True)
                assert row.backfilled and not rules.matches(rule, row)
                assert not await mail_message.get_message(mid)
                # The folder check must also hold independently of the backfill marker.
                async with mail_message.writing() as session:
                    await session.execute(update(MailMessage).where(MailMessage.id == mid).values(backfilled=False))
                    assert await mail_message.mark_important_candidates(session, {mid: now}) == 0
                assert not await mail_message.unread_without_insight(since=now - timedelta(days=1), limit=5)
                assert not await mail_insight.store_if_missing(mid, points=[], deadline=None, needs_reply=False,
                                                              followups=[], model="synthetic", category="newsletter")
        insights.compute_insight.assert_not_awaited()
        classification.classify_mail.assert_not_awaited()
        agent_tools.chat_attachments.read.assert_not_awaited()
        async with engine.get_session_maker()() as session:
            for model in (MailJob, MailRuleRun, MailClassification, Notification):
                assert not await session.scalar(select(model))
        await engine.dispose_engine()

    asyncio.run(run())
