"""Trash actions and inbox observations through the ordinary mail routes, with a local provider."""

import asyncio
import json
import os
from datetime import UTC, datetime, timedelta
from urllib.parse import urlsplit

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import text

from api.mail import connector_mailbox, connectors, service, sync
from api.routers.api.v1.mail import accounts, actions, messages
from api.routers.api.v1.mail import rules as rule_routes
from db.accessors import mail_action, mail_message, mail_sync_state
from db.engine import get_session_maker
from db.models.mail_message import MailMessage


pytestmark = pytest.mark.skipif(not os.getenv("RUN_PG_CONTRACT"), reason="RUN_PG_CONTRACT is not set")
MAIL = "/api/v1/mail"


def client():
    app = FastAPI()
    app.include_router(messages.router, prefix=MAIL + "/messages")
    app.include_router(actions.router, prefix=MAIL + "/actions")
    app.include_router(accounts.router, prefix=MAIL + "/accounts")
    app.include_router(rule_routes.router, prefix=MAIL + "/rules")
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


async def listed(browser, folder, *, query=""):
    response = await browser.get(MAIL + "/messages", params={"folder": folder, "q": query})
    assert response.status_code == 200
    return {item["id"] for item in response.json()["items"]}


class StudioMailbox:
    """Simulate a connector with working label writes and a lagging search replica."""

    def __init__(self):
        self.date = datetime.now(UTC).isoformat()
        self.labels = {"target": {"INBOX"}, "sibling": {"INBOX"}}
        self.replay = False
        self.replayed_target_labels = ["INBOX"]
        self.reject = None
        self.reject_tool = None
        self.writes = []

    async def connect(self, monkeypatch, *, verified=True, provider="outlook"):
        email = "owner@example.test" if verified else "outlook@connector.mistral"
        self.account = await service.upsert_account(provider=provider, auth_type=connectors.CONNECTOR, email_address=email)
        progress = connector_mailbox.encode(("named", "anchor", "proof"), "") if verified else ""
        await mail_sync_state.save_state(account_id=self.account.id, connector_verified=verified, connector_cursor=progress)
        async def credentials(*args):
            return {"credentials": [{"name": "named", "authentication_type": "oauth2"}]}
        monkeypatch.setattr(connectors, "_get", credentials)
        monkeypatch.setattr(connectors, "_post", self.dispatch)
        assert (await sync.sync_account(self.account.id)).status == "ok"
        return await mail_message.known_uids(self.account.id, "INBOX")

    async def dispatch(self, path, payload):
        args = payload["arguments"]
        tool = urlsplit(path).path.split("/")[-2]
        if tool in {"label_message", "unlabel_message"}:
            self.writes.append((tool, args["messageId"], tuple(args["labelIds"])))
            if self.reject is not None and self.reject_tool in (None, tool):
                return self.reject
            labels = self.labels[args["messageId"]]
            if tool == "label_message":
                labels.update(args["labelIds"])
            else:
                labels.difference_update(args["labelIds"])
            data = {"id": args["messageId"], "labelIds": sorted(labels)}
        elif args.get("threadId") == "anchor":
            data = {"id": "anchor", "messages": [{"id": "proof", "sender": self.account.email_address, "labelIds": ["SENT"]}]}
        else:
            use_replica = self.replay and args.get("messageFormat") != "MINIMAL"
            rows = [{"id": uid, "labelIds": self.replayed_target_labels if use_replica and uid == "target" else sorted(labels),
                     "date": self.date, "subject": uid, "sender": "sender@example.test"}
                    for uid, labels in self.labels.items()]
            thread = {"id": "mixed", "messages": rows}
            if tool == "get_thread":
                assert args["threadId"] == thread["id"]
                data = thread
            else:
                assert tool == "search_threads"
                data = {"threads": [thread]}
        return {"content": [{"type": "text", "text": json.dumps(data)}]}


@pytest.mark.parametrize("verified", [True, False], ids=["bound", "inbox-only"])
def test_trash_survives_replayed_inbox_and_restores_same_message(pg_db, monkeypatch, verified):
    async def run():
        provider = StudioMailbox()
        ids = await provider.connect(monkeypatch, verified=verified)
        target, sibling = ids["target"], ids["sibling"]
        async with client() as browser:
            result = await browser.post(f"{MAIL}/messages/{target}/actions", json={"kind": "trash"})
            assert result.status_code == 200
            assert provider.labels == {"target": {"TRASH"}, "sibling": {"INBOX"}}
            assert await listed(browser, "INBOX") == {sibling}
            assert await listed(browser, "TRASH") == {target}
            provider.replay = True
            for _ in range(2):
                assert (await sync.sync_account(provider.account.id)).status == "ok"
                assert await listed(browser, "INBOX") == {sibling}
                assert await listed(browser, "TRASH") == {target}
            provider.replay = False
            provider.labels["target"] = {"INBOX"}  # The owner moves it back at the provider.
            assert (await sync.sync_account(provider.account.id)).status == "ok"
            assert await listed(browser, "INBOX") == {target, sibling}
            assert await listed(browser, "TRASH") == set()
            assert len(provider.writes) == 2
    asyncio.run(run())


@pytest.mark.parametrize("verified", [True, False], ids=["bound", "inbox-only"])
@pytest.mark.parametrize("omit_labels", [False, True], ids=["stale-labels", "missing-labels"])
def test_move_and_undo_recovers_from_stale_or_missing_minimal_labels(pg_db, monkeypatch, verified, omit_labels):
    async def run():
        provider = StudioMailbox()
        ids = await provider.connect(monkeypatch, verified=verified)
        stale = None
        delays = []

        async def wait_for_replication(seconds):
            delays.append(seconds)

        monkeypatch.setattr(connectors, "sleep", wait_for_replication, raising=False)

        async def lagged_readback(path, payload):
            nonlocal stale
            tool = urlsplit(path).path.split("/")[-2]
            args = payload["arguments"]
            if tool in {"label_message", "unlabel_message"}:
                uid = args["messageId"]
                stale = (uid, sorted(provider.labels[uid]), len(delays))
            result = await provider.dispatch(path, payload)
            if tool == "get_thread" and args == {"threadId": "mixed", "messageFormat": "MINIMAL"} and stale:
                uid, labels, prior_delays = stale
                thread = json.loads(result["content"][0]["text"])
                member = next(row for row in thread["messages"] if row["id"] == uid)
                if omit_labels:
                    member.pop("labelIds")
                    stale = None
                elif delays[prior_delays:] != [0.5, 1.0]:
                    member["labelIds"] = labels
                else:
                    stale = None
                result["content"][0]["text"] = json.dumps(thread)
            return result

        monkeypatch.setattr(connectors, "_post", lagged_readback)
        target, sibling = ids["target"], ids["sibling"]
        async with client() as browser:
            moved = await browser.post(f"{MAIL}/messages/{target}/actions", json={"kind": "trash"})
            assert moved.status_code == 200
            assert await listed(browser, "INBOX") == {sibling}
            assert await listed(browser, "TRASH") == {target}
            provider.replay = True
            assert (await sync.sync_account(provider.account.id)).status == "ok"
            assert await listed(browser, "INBOX") == {sibling}
            assert await listed(browser, "TRASH") == {target}

            provider.replay = False
            action = moved.json()["action_id"]
            undone = await browser.post(MAIL + "/actions/undo", json={"action_ids": [action]})
            assert undone.json()["restored"] == [action]
            provider.replay = True
            provider.replayed_target_labels = ["TRASH"]
            assert (await sync.sync_account(provider.account.id)).status == "ok"
            assert await listed(browser, "INBOX") == {target, sibling}
            assert await listed(browser, "TRASH") == set()
            assert provider.writes == [
                ("label_message", "target", ("TRASH",)),
                ("unlabel_message", "target", ("INBOX",)),
                ("label_message", "target", ("INBOX",)),
                ("unlabel_message", "target", ("TRASH",)),
            ]
            assert delays == ([] if omit_labels else [0.5, 1.0] * 4)

    asyncio.run(run())


def test_trash_during_inflight_inbox_snapshot_then_undo(pg_db, monkeypatch):
    async def run():
        provider = StudioMailbox()
        ids = await provider.connect(monkeypatch)
        target, sibling = ids["target"], ids["sibling"]
        # Resume an initial history page. It can contain a UID already in the local index.
        state = await mail_sync_state.get_state(provider.account.id)
        progress = "initial:" + json.dumps([str(int(datetime.fromisoformat(provider.date).timestamp())), "page2"])
        await mail_sync_state.save_state(account_id=provider.account.id, connector_cursor=connector_mailbox.encode(
            connector_mailbox.decode(state.connector_cursor)[0], progress))
        fetched, publish = asyncio.Event(), asyncio.Event()
        fetch = sync._connector_changes
        async def delayed(*args, **kwargs):
            batch = await fetch(*args, **kwargs)
            assert any(row["provider_uid"] == "target" for row in batch[0].upserts)
            fetched.set()
            await publish.wait()
            return batch
        monkeypatch.setattr(sync, "_connector_changes", delayed)
        async with client() as browser:
            pending = asyncio.create_task(sync.sync_account(provider.account.id))
            await asyncio.wait_for(fetched.wait(), 5)
            try:
                result = await browser.post(f"{MAIL}/messages/{target}/actions", json={"kind": "trash"})
                assert result.status_code == 200
                assert await listed(browser, "INBOX") == {sibling}
            finally:
                publish.set()
                await pending
            assert await listed(browser, "INBOX") == {sibling}
            assert await listed(browser, "TRASH") == {target}
            undone = await browser.post(MAIL + "/actions/undo", json={"action_ids": [result.json()["action_id"]]})
            assert undone.json()["restored"] == [result.json()["action_id"]]
            assert provider.labels["target"] == {"INBOX"}
            assert await listed(browser, "INBOX") == {target, sibling}
    asyncio.run(run())


@pytest.mark.parametrize("rejection", [
    {"isError": True, "content": [{"text": "private diagnostic"}]},
    {"content": [{"text": "Provider rejected this label"}]},
    {"content": [{"text": "{}"}]},
], ids=["tool-error", "text-error", "unconfirmed-noop"])
def test_refused_trash_never_hides_mail_or_records_success(pg_db, monkeypatch, rejection):
    async def run():
        provider = StudioMailbox()
        ids = await provider.connect(monkeypatch)
        provider.reject = rejection
        async with client() as browser:
            result = await browser.post(f"{MAIL}/messages/{ids['target']}/actions", json={"kind": "trash"})
            assert result.status_code == 502
            assert result.json()["detail"]["code"] == "provider_failed"
            assert len(provider.writes) == 1  # A failed add of TRASH must not remove INBOX.
            assert await mail_action.latest_open(ids["target"]) is None
            assert await listed(browser, "TRASH") == set()
            assert await listed(browser, "INBOX") == set(ids.values())
    asyncio.run(run())


@pytest.mark.parametrize("verified", [True, False], ids=["bound", "inbox-only"])
@pytest.mark.parametrize("undo", [False, True], ids=["trash", "undo"])
@pytest.mark.parametrize("omit_on_retry", [False, True], ids=["contradiction", "missing-labels-on-retry"])
def test_stale_full_read_cannot_confirm_a_noop_studio_move(pg_db, monkeypatch, caplog, verified, undo, omit_on_retry):
    async def run():
        provider = StudioMailbox()
        ids = await provider.connect(monkeypatch, verified=verified)
        target, sibling = ids["target"], ids["sibling"]
        endpoint = f"{MAIL}/messages/{target}/actions"
        async with client() as browser:
            action = None
            if undo:
                moved = await browser.post(endpoint, json={"kind": "trash"})
                assert moved.status_code == 200
                action = moved.json()["action_id"]

            writes_before = len(provider.writes)
            readbacks = []
            delays = []

            async def wait_for_replication(seconds):
                delays.append(seconds)

            monkeypatch.setattr(connectors, "sleep", wait_for_replication, raising=False)
            provider.reject = {"content": [{"text": "{}"}]}
            provider.replay = True
            provider.replayed_target_labels = ["INBOX"] if undo else ["TRASH"]

            async def observe_readback(path, payload):
                result = await provider.dispatch(path, payload)
                args = payload["arguments"]
                if args.get("threadId") == "mixed" and len(provider.writes) > writes_before:
                    readbacks.append(args["messageFormat"])
                    if omit_on_retry and readbacks == ["MINIMAL", "MINIMAL"]:
                        thread = json.loads(result["content"][0]["text"])
                        member = next(row for row in thread["messages"] if row["id"] == "target")
                        member.pop("labelIds")
                        result["content"][0]["text"] = json.dumps(thread)
                return result

            monkeypatch.setattr(connectors, "_post", observe_readback)
            if undo:
                response = await browser.post(MAIL + "/actions/undo", json={"action_ids": [action]})
                assert response.status_code == 200
                assert response.json()["restored"] == []
                assert response.json()["failed"] == [action]
                assert (await mail_action.latest_open(target)).id == action
            else:
                response = await browser.post(endpoint, json={"kind": "trash"})
                assert response.status_code == 502
                assert response.json()["detail"]["code"] == "provider_failed"
                assert await mail_action.latest_open(target) is None

            diagnostics = [record.getMessage() for record in caplog.records if record.name == connectors.__name__]
            assert diagnostics == [
                "connector_label_change_unconfirmed provider=connector format=MINIMAL attempt=1 "
                "labels_present=True required_met=False forbidden_absent=True",
                "connector_label_change_unconfirmed provider=connector format=MINIMAL attempt=2 "
                f"labels_present={not omit_on_retry} required_met=False forbidden_absent={not omit_on_retry}",
                "connector_label_change_unconfirmed provider=connector format=MINIMAL attempt=3 "
                "labels_present=True required_met=False forbidden_absent=True",
            ]
            assert readbacks == ["MINIMAL"] * 3
            assert delays == [0.5, 1.0]
            assert provider.writes[writes_before:] == [
                ("label_message", "target", ("INBOX" if undo else "TRASH",)),
            ]
            assert provider.labels == {"target": {"TRASH" if undo else "INBOX"}, "sibling": {"INBOX"}}
            assert await listed(browser, "INBOX") == ({sibling} if undo else {target, sibling})
            assert await listed(browser, "TRASH") == ({target} if undo else set())

    asyncio.run(run())


@pytest.mark.parametrize("verified", [True, False], ids=["bound", "inbox-only"])
def test_bulk_trash_needs_target_thread_before_any_connector_write(pg_db, monkeypatch, verified):
    async def run():
        provider = StudioMailbox()
        ids = await provider.connect(monkeypatch, verified=verified)
        target, sibling = ids["target"], ids["sibling"]
        async with get_session_maker().begin() as session:
            row = await session.get(MailMessage, target)
            row.thread_id = ""
        async with client() as browser:
            response = await browser.post(MAIL + "/messages/actions", json={"message_ids": [target, sibling], "kind": "trash"})
            assert response.status_code == 200
            failed, done = response.json()["results"]
            assert (failed["message_id"], failed["status"], failed["action_id"]) == (target, "failed", None)
            assert (done["message_id"], done["status"]) == (sibling, "done")
            assert [uid for _, uid, _ in provider.writes] == ["sibling", "sibling"]
            assert provider.labels == {"target": {"INBOX"}, "sibling": {"TRASH"}}
            assert await mail_action.latest_open(target) is None
            assert await listed(browser, "INBOX") == {target}
            assert await listed(browser, "TRASH") == {sibling}
    asyncio.run(run())


def test_trash_coalesces_existing_folder_copies_without_losing_links(pg_db, monkeypatch):
    async def run():
        provider = StudioMailbox()
        ids = await provider.connect(monkeypatch)
        async with get_session_maker().begin() as session:
            await session.execute(text("SELECT set_config('liam.verified_connector', :id, true)"), {"id": provider.account.id})
            copies = [MailMessage(account_id=provider.account.id, provider_uid="target", thread_id="mixed",
                                  folder=folder) for folder in ("ARCHIVE", "TRASH")]
            session.add_all(copies)
        async with client() as browser:
            res = await browser.post(f"{MAIL}/messages/{ids['target']}/actions", json={"kind": "trash"})
            assert res.status_code == 200
            assert provider.labels["target"] == {"TRASH"}
            assert await listed(browser, "INBOX") == {ids["sibling"]}
            assert await listed(browser, "ARCHIVE") == set()
            assert await listed(browser, "TRASH") == {ids["target"]}
            for copy in copies:
                assert (await mail_message.get_message(copy.id)).id == ids["target"]
    asyncio.run(run())


@pytest.mark.parametrize("provider_name", ["google", "microsoft", "imap"])
def test_older_native_poll_cannot_publish_after_move(pg_db, monkeypatch, provider_name):
    from unittest.mock import AsyncMock, MagicMock
    from api.mail import sync_gmail, sync_graph, sync_imap, transport
    from api.mail.sync_types import BODY_VERSION, SyncChanges

    async def run():
        account = await service.upsert_account(provider=provider_name, auth_type="imap_password" if provider_name == "imap" else "oauth2",
                                               email_address="native@example.test")
        row = await mail_message.upsert_message(account_id=account.id, folder="INBOX", provider_uid="12",
            rfc_message_id="<duplicate@example.test>", body_version=BODY_VERSION)
        sibling = await mail_message.upsert_message(account_id=account.id, folder="INBOX", provider_uid="13",
            rfc_message_id=row.rfc_message_id, body_version=BODY_VERSION)
        await mail_sync_state.save_state(account_id=account.id, cursor="7:13")
        provider = {"google": sync_gmail, "microsoft": sync_graph, "imap": sync_imap}[provider_name]
        fetched, publish = asyncio.Event(), asyncio.Event()
        async def old_page(*args, **kwargs):
            fetched.set()
            await publish.wait()
            return SyncChanges(upserts=[{"folder": "INBOX", "provider_uid": "12", "body_text": "",
                                         "rfc_message_id": row.rfc_message_id}], cursor="later")
        monkeypatch.setattr(provider, "fetch_changes", old_page)
        monkeypatch.setattr(service, "load_credentials", AsyncMock(return_value={"imap_host": "imap.example.test"}))
        monkeypatch.setattr(service, "valid_access_token", AsyncMock(return_value="test"))
        monkeypatch.setattr(service, "imap_password", AsyncMock(return_value="test"))
        monkeypatch.setattr(transport, "check_mail_host", AsyncMock())
        imap = MagicMock(capabilities=(b"MOVE",))
        imap.login.return_value = imap.select.return_value = ("OK", [])
        imap.list.return_value = ("OK", [b'(\\Trash) "/" "Deleted"'])
        imap.uid.side_effect = lambda command, *args: ("OK", [b"12"] if command == "SEARCH" else [])
        imap.response.side_effect = lambda name: (name, [b"7 12 91"] if name == "COPYUID" else [b"7"])
        monkeypatch.setattr(transport, "open_imap", lambda *_: imap)
        browser = client()
        real_client = httpx.AsyncClient
        def http_provider(req):
            if req.url.host == "graph.microsoft.com":
                assert req.url.path.endswith("/me/messages/12/move") and json.loads(req.content) == {"destinationId": "deleteditems"}
                return httpx.Response(201, json={"id": "moved"})
            if req.method == "GET":
                return httpx.Response(200, json={"id": "12", "labelIds": ["TRASH"]})
            assert req.url.path.endswith("/messages/12/trash")
            return httpx.Response(200, json={"id": "12", "labelIds": ["TRASH"]})
        monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real_client(transport=httpx.MockTransport(http_provider), **kw))
        async with browser:
            pending = asyncio.create_task(sync.sync_account(account.id))
            await asyncio.wait_for(fetched.wait(), 5)
            try:
                result = await browser.post(f"{MAIL}/messages/{row.id}/actions", json={"kind": "trash"})
                assert result.status_code == 200
                assert await listed(browser, "INBOX") == {sibling.id}
                if provider_name == "imap":
                    imap.uid.assert_any_call("MOVE", "12", '"Deleted"')
            finally:
                publish.set()
                await pending
            assert await listed(browser, "INBOX") == {sibling.id}
            assert await listed(browser, "TRASH") == {row.id}
            assert (await mail_sync_state.get_state(account.id)).cursor == "7:13"
    asyncio.run(run())


def test_graph_delta_replay_after_id_changing_trash_and_undo(pg_db, monkeypatch):
    from unittest.mock import AsyncMock
    from api.mail.sync_types import BODY_VERSION

    async def run():
        account = await service.upsert_account(provider="microsoft", auth_type="oauth2", email_address="outlook@example.test")
        target = await mail_message.upsert_message(account_id=account.id, folder="INBOX", provider_uid="old", body_version=BODY_VERSION)
        delta = "https://graph.microsoft.com/v1.0/delta"
        await mail_sync_state.save_state(account_id=account.id, cursor=delta)
        browser = client()
        real_client = httpx.AsyncClient
        current = "old"
        def respond(req):
            nonlocal current
            path = req.url.path
            if path.endswith("/move"):
                destination = json.loads(req.content)["destinationId"]
                assert path.endswith(f"/messages/{current}/move")
                current = {"deleteditems": "in-trash", "inbox": "back"}[destination]
                return httpx.Response(201, json={"id": current})
            if req.method == "PATCH":  # restore the old read flag
                assert path.endswith("/messages/in-trash")
                return httpx.Response(200, json={})
            if path.endswith("/delta"):
                return httpx.Response(200, json={"@odata.deltaLink": delta, "value": [{"id": "old"}, {"id": "other"}]})
            assert req.method == "GET" and path.endswith("/mailFolders/inbox/messages/old")
            return httpx.Response(404)
        monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real_client(transport=httpx.MockTransport(respond), **kw))
        monkeypatch.setattr(service, "load_credentials", AsyncMock(return_value={}))
        monkeypatch.setattr(service, "valid_access_token", AsyncMock(return_value="test"))
        async with browser:
            result = await browser.post(f"{MAIL}/messages/{target.id}/actions", json={"kind": "trash"})
            assert result.status_code == 200 and current == "in-trash"
            assert await listed(browser, "INBOX") == set()
            assert (await sync.sync_account(account.id)).status == "ok"
            assert set(await mail_message.known_uids(account.id, "INBOX")) == {"other"}
            undone = await browser.post(MAIL + "/actions/undo", json={"action_ids": [result.json()["action_id"]]})
            assert undone.json()["restored"] == [result.json()["action_id"]]
            assert (await mail_message.known_uids(account.id, "INBOX"))["back"] == target.id and current == "back"
            assert (await sync.sync_account(account.id)).status == "ok"
            assert set(await mail_message.known_uids(account.id, "INBOX")) == {"other", "back"}
    asyncio.run(run())


@pytest.mark.parametrize("kind", ["trash", "undo"])
def test_native_provider_move_overlapping_rebuild_keeps_action_id(pg_db, monkeypatch, kind):
    """The other ordering: the provider moved the mail, then sync commits before the action ack."""
    from unittest.mock import AsyncMock
    from api.mail import sync_graph
    from api.mail.sync_types import BODY_VERSION, SyncChanges

    async def run():
        account = await service.upsert_account(provider="microsoft", auth_type="oauth2", email_address="overlap@example.test")
        target = await mail_message.upsert_message(account_id=account.id, folder="INBOX", provider_uid="first",
            rfc_message_id="<item@example.test>", body_text="Kieselstein", body_version=BODY_VERSION)
        browser = client()
        real_client = httpx.AsyncClient
        async def dispatch(req):
            if req.method == "PATCH":
                return httpx.Response(200, json={})
            destination = json.loads(req.content)["destinationId"]
            is_undo = destination == "inbox"
            uid = "back" if is_undo else "in-trash"
            if (kind == "undo") == is_undo:
                page = SyncChanges(cursor="next", full_rebuild=True)
                if is_undo:
                    page.upserts.append({"folder": "INBOX", "provider_uid": uid,
                                         "rfc_message_id": target.rfc_message_id, "body_text": ""})
                monkeypatch.setattr(sync_graph, "fetch_changes", AsyncMock(return_value=page))
                assert (await sync.sync_account(account.id)).status == "ok"
            return httpx.Response(201, json={"id": uid})
        monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real_client(transport=httpx.MockTransport(dispatch), **kw))
        monkeypatch.setattr(service, "load_credentials", AsyncMock(return_value={}))
        monkeypatch.setattr(service, "valid_access_token", AsyncMock(return_value="test"))
        async with browser:
            result = await browser.post(f"{MAIL}/messages/{target.id}/actions", json={"kind": "trash"})
            assert result.status_code == 200 and await listed(browser, "TRASH") == {target.id}
            assert await listed(browser, "TRASH", query="Kieselstein") == {target.id}
            action_id = result.json()["action_id"]
            undone = await browser.post(MAIL + "/actions/undo", json={"action_ids": [action_id]})
            assert undone.json()["restored"] == [action_id]
            assert (await mail_message.known_uids(account.id, "INBOX")) == {"back": target.id}
            assert await listed(browser, "INBOX", query="Kieselstein") == {target.id}
            assert await listed(browser, "TRASH") == set()
    asyncio.run(run())


def test_rebuilt_native_move_requeues_unloaded_html(pg_db):
    from sqlalchemy import delete, inspect

    async def run():
        account = await service.upsert_account(provider="google", auth_type="oauth2", email_address="synthetic@example.test")
        created = await mail_message.upsert_message(account_id=account.id, folder="INBOX", provider_uid="synthetic",
            body_html="<p>Synthetic</p>", html_status="available", html_version=1)
        source = await mail_message.get_message(created.id)
        assert "body_html" in inspect(source).unloaded and source.html_status == "available"
        async with get_session_maker().begin() as session:
            await session.execute(delete(MailMessage).where(MailMessage.id == source.id))
        await mail_message.commit_trash_move(source, {"folder": "TRASH"})
        rebuilt = await mail_message.get_message(source.id, include_html=True)
        assert (rebuilt.body_html, rebuilt.html_status, rebuilt.html_version) == (None, "pending", 0)
        await mail_message.commit_trash_move(rebuilt, {"folder": "INBOX"})
        assert source.id in {row.id for row in await mail_message.stale_html_bodies(account.id, 1, limit=10)}
    asyncio.run(run())


def test_incremental_flags_heal_a_legacy_inbox_copy_of_a_trashed_mail(pg_db, monkeypatch):
    async def run():
        provider = StudioMailbox()
        ids = await provider.connect(monkeypatch)
        async with client() as browser:
            res = await browser.post(f"{MAIL}/messages/{ids['target']}/actions", json={"kind": "trash"})
            assert res.status_code == 200
            # A legacy worker inserted an ordinary, unverified INBOX copy after the trash action.
            old = await mail_message.upsert_message(account_id=provider.account.id, provider_uid="target",
                thread_id="mixed", folder="INBOX", subject="Legacy source", internal_date=datetime.now(UTC))
            provider.replay = True
            assert (await sync.sync_account(provider.account.id)).status == "ok"
            assert await listed(browser, "INBOX") == {ids["sibling"]}
            assert await listed(browser, "TRASH") == {ids["target"]}
            assert await mail_message.get_message(old.id) is None
            legacy = await browser.get(f"{MAIL}/messages/{old.id}")
            assert legacy.json()["local_reference_only"] and legacy.json()["subject"] == "Legacy source"
    asyncio.run(run())


def test_gmail_history_replay_and_real_external_restore(pg_db, monkeypatch):
    from unittest.mock import AsyncMock
    from api.mail.sync_types import BODY_VERSION

    async def run():
        account = await service.upsert_account(provider="google", auth_type="oauth2", email_address="gmail@example.test")
        original = await mail_message.upsert_message(account_id=account.id, folder="INBOX", provider_uid="target",
                                                    labels_json='["INBOX"]', body_version=BODY_VERSION)
        await mail_sync_state.save_state(account_id=account.id, cursor="19")
        browser = client()
        real_client = httpx.AsyncClient
        labels = ["INBOX"]
        replay = ["INBOX"]
        def respond(req):
            if req.url.path.endswith("/trash"):
                labels[:] = ["TRASH"]
                return httpx.Response(200, json={"id": "target", "labelIds": labels})
            if req.url.path.endswith("/history"):
                return httpx.Response(200, json={"historyId": "20", "history": [
                    {"labelsAdded": [{"message": {"id": "target"}}]}]})
            assert req.url.path.endswith("/messages/target")
            return httpx.Response(200, json={"id": "target", "labelIds": replay if req.url.params["format"] == "full" else labels})
        monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real_client(transport=httpx.MockTransport(respond), **kw))
        monkeypatch.setattr(service, "load_credentials", AsyncMock(return_value={}))
        monkeypatch.setattr(service, "valid_access_token", AsyncMock(return_value="test"))
        async with browser:
            result = await browser.post(f"{MAIL}/messages/{original.id}/actions", json={"kind": "trash"})
            assert result.status_code == 200
            for observed in (["INBOX", "TRASH"], ["INBOX"]):
                replay[:] = observed
                assert (await sync.sync_account(account.id)).status == "ok"
                assert await listed(browser, "INBOX") == set()
                assert await listed(browser, "TRASH") == {original.id}
            labels[:] = ["INBOX"]
            assert (await sync.sync_account(account.id)).status == "ok"
            assert await listed(browser, "INBOX") == {original.id} and await listed(browser, "TRASH") == set()
            replay[:] = ["TRASH"]
            assert (await sync.sync_account(account.id)).status == "ok"
            assert await listed(browser, "INBOX") == {original.id}
            labels[:] = ["TRASH"]
            assert (await sync.sync_account(account.id)).status == "ok"
            assert await listed(browser, "TRASH") == {original.id}
    asyncio.run(run())


def test_imap_late_source_uid_replay_and_uidvalidity_reuse(pg_db, monkeypatch):
    from unittest.mock import AsyncMock, MagicMock
    from api.mail import sync_imap, transport
    from api.mail.sync_types import BODY_VERSION, SyncChanges
    from db.accessors import mail_insight

    async def run():
        account = await service.upsert_account(provider="imap", auth_type="imap_password", email_address="imap@example.test")
        target = await mail_message.upsert_message(account_id=account.id, folder="INBOX", provider_uid="12",
                                                  rfc_message_id="<first@example.test>", body_version=BODY_VERSION)
        existing = await mail_message.upsert_message(account_id=account.id, folder="TRASH", provider_uid="12",
                                                    rfc_message_id="<independent@example.test>", body_version=BODY_VERSION)
        await mail_sync_state.save_state(account_id=account.id, cursor="7:12")
        validity = "7"
        removed = False
        imap = MagicMock(capabilities=(b"MOVE",))
        imap.select.return_value = imap.login.return_value = ("OK", [])
        imap.list.return_value = ("OK", [b'(\\Trash) "/" "Deleted"'])
        imap.response.side_effect = lambda name: (name, [b"7 12 91"] if name == "COPYUID" else [validity.encode()])
        def command(name, *args):
            if name.upper() == "SEARCH":
                return "OK", [b"12"]
            if name.upper() == "FETCH" and validity == "8" and not removed:
                return "OK", [b"1 (UID 12 FLAGS ())"]
            return "OK", []
        imap.uid.side_effect = command
        monkeypatch.setattr(transport, "open_imap", lambda *_: imap)
        monkeypatch.setattr(transport, "check_mail_host", AsyncMock())
        monkeypatch.setattr(service, "load_credentials", AsyncMock(return_value={"imap_host": "imap.example.test"}))
        monkeypatch.setattr(service, "imap_password", AsyncMock(return_value="test"))
        async def page(*args, **kwargs):
            if removed:
                return SyncChanges(cursor="8:12", moved_out=["12"])
            return SyncChanges(cursor=f"{validity}:12", full_rebuild=validity == "8",
                upserts=[{"folder": "INBOX", "provider_uid": "12", "body_text": "", "rfc_message_id":
                         target.rfc_message_id if validity == "7" else "<new@example.test>"}])
        monkeypatch.setattr(sync_imap, "fetch_changes", page)
        async with client() as browser:
            result = await browser.post(f"{MAIL}/messages/{target.id}/actions", json={"kind": "trash"})
            assert result.status_code == 200
            assert (await sync.sync_account(account.id)).status == "ok"
            assert await listed(browser, "INBOX") == set()
            assert await listed(browser, "TRASH") == {existing.id, target.id}
            validity = "8"
            assert (await sync.sync_account(account.id)).status == "ok"
            returned = await mail_message.list_page(folder="INBOX")
            assert [row.rfc_message_id for row in returned] == ["<new@example.test>"]
            assert returned[0].id not in {existing.id, target.id}
            assert await listed(browser, "TRASH") == {existing.id, target.id}
            replacement = returned[0].id
            await mail_insight.store_if_missing(replacement, points=["Synthetic"], deadline=None,
                                                needs_reply=False, followups=[], model="test")
            removed = True
            assert (await sync.sync_account(account.id)).status == "ok"
            assert await listed(browser, "ARCHIVE") == {replacement}
            assert await mail_insight.get(replacement) is not None
            assert await listed(browser, "TRASH") == {existing.id, target.id}
    asyncio.run(run())


def test_imap_old_inbox_rebuild_commits_before_trash_ack(pg_db, monkeypatch):
    from unittest.mock import AsyncMock
    from bulk_mailboxes import Mailboxes
    from api.mail import sync_imap

    async def run():
        provider = Mailboxes(["Yahoo"], False, "move")
        await provider.connect(monkeypatch)
        account = provider.accounts["Yahoo"]
        ids = await mail_message.known_uids(account.id, "INBOX")
        before_move = await sync_imap.fetch_changes(account, cursor="", folders=["INBOX"], limit=20, max_body_chars=100)
        assert before_move.full_rebuild
        commit = mail_message.commit_trash_move
        async def rebuild_first(*args, **kwargs):
            with monkeypatch.context() as patch:
                patch.setattr(sync_imap, "fetch_changes", AsyncMock(return_value=before_move))
                assert (await sync.sync_account(account.id)).status == "ok"
            # The matching UIDVALIDITY now preserves the local identity and its app filing.
            assert (await mail_message.known_uids(account.id, "INBOX"))["11"] == ids["11"]
            await commit(*args, **kwargs)
        monkeypatch.setattr(mail_message, "commit_trash_move", rebuild_first)
        async with client() as browser:
            result = await browser.post(MAIL + "/messages/actions", json={"message_ids": [ids["11"]], "kind": "trash"})
            assert result.json()["results"][0]["status"] == "done"
            assert provider.labels["Yahoo"]["11"] == {"TRASH"}
            rows = (await browser.get(MAIL + "/messages")).json()["items"]
            assert {row["subject"] for row in rows} == {"Yahoo 12", "Yahoo 13", "Yahoo 14"}
            assert await listed(browser, "TRASH") == {ids["11"]}
    asyncio.run(run())


def test_imap_refuses_a_reused_uid_even_with_the_same_message_id(pg_db, monkeypatch):
    from bulk_mailboxes import Mailboxes, YahooConnection

    async def run():
        provider = Mailboxes(["Yahoo"], False, "move")
        await provider.connect(monkeypatch)
        ids = await mail_message.known_uids(provider.accounts["Yahoo"].id, "INBOX")
        before = YahooConnection.response
        def changed_generation(connection, name):
            if name == "UIDVALIDITY" and connection.folder == "INBOX":
                return name, [b"9"]
            return before(connection, name)
        monkeypatch.setattr(YahooConnection, "response", changed_generation)
        # The fresh delivery has the same numeric UID and RFC Message-ID as the selected row.
        writes = []
        submit = YahooConnection.uid
        def record(connection, cmd, *args):
            if cmd.upper() in {"MOVE", "COPY", "STORE", "EXPUNGE"}:
                writes.append(cmd)
            return submit(connection, cmd, *args)
        monkeypatch.setattr(YahooConnection, "uid", record)
        async with client() as browser:
            for cursor in ("7:14", "9:14"):
                # Even a newer account cursor cannot rebind the selected generation-7 row.
                await mail_sync_state.save_state(account_id=provider.accounts["Yahoo"].id, cursor=cursor)
                response = await browser.post(MAIL + "/messages/actions", json={"message_ids": [ids["11"]], "kind": "trash"})
                result, = response.json()["results"]
                assert result["status"] == "failed" and result["action_id"] is None
            assert writes == [] and all(labels == {"INBOX"} for labels in provider.labels["Yahoo"].values())
            assert await listed(browser, "INBOX") == set(ids.values())
            assert await listed(browser, "TRASH") == set()
    asyncio.run(run())


@pytest.mark.parametrize("fault", ["text", "unauthorized"])
def test_unreadable_studio_trash_thread_and_new_inbox_arrival(pg_db, monkeypatch, fault):
    async def run():
        provider = StudioMailbox()
        provider.date = (datetime.now(UTC) - timedelta(days=60)).isoformat()
        provider.labels = {"target": {"INBOX"}}
        ids = await provider.connect(monkeypatch)
        async with client() as browser:
            assert (await browser.post(f"{MAIL}/messages/{ids['target']}/actions", json={"kind": "trash"})).is_success
            before = (await mail_sync_state.get_state(provider.account.id)).cursor
            now = datetime.now(UTC)
            thread = {"id": "new-thread", "messages": [{"id": "arrival", "labelIds": ["INBOX"], "date": now.isoformat(),
                                                       "subject": "New arrival", "sender": "new@example.test"}]}
            async def observe(path, payload):
                args = payload["arguments"]
                if urlsplit(path).path.endswith("/search_threads/call"):
                    body = {"threads": [thread]}
                elif args.get("threadId") == "new-thread":
                    body = thread
                elif args.get("threadId") == "mixed":
                    if fault == "unauthorized":
                        req = httpx.Request("POST", "https://example.test")
                        raise httpx.HTTPStatusError("test", request=req, response=httpx.Response(401, request=req))
                    return {"isError": True, "content": [{"type": "text", "text": "Thread unavailable"}]}
                else:
                    return await provider.dispatch(path, payload)
                return {"content": [{"type": "text", "text": json.dumps(body)}]}
            monkeypatch.setattr(connectors, "_post", observe)
            result = await sync.sync_account(provider.account.id)
            current = (await mail_sync_state.get_state(provider.account.id)).cursor
            if fault == "unauthorized":
                assert (result.status, result.error_code) == ("error", "auth_expired")
                assert current == before and await listed(browser, "INBOX") == set()
            else:
                assert result.status == "ok" and current != before
                assert (await sync.sync_account(provider.account.id)).status == "ok"
                rows = (await browser.get(MAIL + "/messages")).json()["items"]
                assert [row["subject"] for row in rows] == ["New arrival"]
            assert await listed(browser, "TRASH") == {ids["target"]}
    asyncio.run(run())


@pytest.mark.parametrize("initially_indexed", [True, False])
def test_imap_deleted_flag_cleared_below_cursor(pg_db, monkeypatch, initially_indexed):
    from bulk_mailboxes import Mailboxes, YahooConnection

    async def run():
        provider = Mailboxes(["Yahoo"], False, "move")
        deleted = not initially_indexed
        submit = YahooConnection.uid
        def observe(self, cmd, *args):
            status, data = submit(self, cmd, *args)
            if not deleted or cmd.upper() != "FETCH":
                return status, data
            def flag(header):
                return header.replace(b"FLAGS ()", b"FLAGS (\\Deleted)") if b"UID 11 " in header else header
            return status, [(flag(item[0]), item[1]) if isinstance(item, tuple) else flag(item) for item in data]
        monkeypatch.setattr(YahooConnection, "uid", observe)
        await provider.connect(monkeypatch)
        account = provider.accounts["Yahoo"]
        ids = await mail_message.known_uids(account.id, "INBOX")
        assert ("11" in ids) == initially_indexed
        older = await mail_message.upsert_message(account_id=account.id, folder="ARCHIVE", provider_uid="11",
            rfc_message_id="<older-generation@example.test>", subject="Older archive")
        if initially_indexed:
            await mail_sync_state.save_state(account_id=account.id, cursor="7:14")
        provider.yahoo_folders["INBOX"]["15"] = "15"
        provider.labels["Yahoo"]["15"] = {"INBOX"}
        deleted = True
        async with client() as browser:
            assert (await sync.sync_account(account.id)).status == "ok"
            assert len(await listed(browser, "INBOX")) == 4
            assert "15" in await mail_message.known_uids(account.id, "INBOX")
            deleted = False
            assert (await sync.sync_account(account.id)).status == "ok"
            restored = await mail_message.known_uids(account.id, "INBOX")
            assert set(restored) == {"11", "12", "13", "14", "15"}
            if initially_indexed:
                assert restored["11"] == ids["11"]
            assert await listed(browser, "ARCHIVE") == {older.id}
    asyncio.run(run())


def test_studio_owner_restores_quiet_old_trash_without_duplicate(pg_db, monkeypatch):
    async def run():
        provider = StudioMailbox()
        provider.date = (datetime.now(UTC) - timedelta(days=60)).isoformat()
        ids = await provider.connect(monkeypatch)
        async with client() as browser:
            move = await browser.post(f"{MAIL}/messages/{ids['target']}/actions", json={"kind": "trash"})
            assert move.status_code == 200 and await listed(browser, "TRASH") == {ids["target"]}
            async def quiet(path, payload):
                if urlsplit(path).path.endswith("/search_threads/call"):
                    return {"content": [{"type": "text", "text": '{"threads":[]}'}]}
                return await provider.dispatch(path, payload)
            monkeypatch.setattr(connectors, "_post", quiet)
            assert (await sync.sync_account(provider.account.id)).status == "ok"
            assert await listed(browser, "TRASH") == {ids["target"]}
            provider.labels["target"] = {"INBOX", "UNREAD", "STARRED"}
            assert (await sync.sync_account(provider.account.id)).status == "ok"
            assert ids["target"] in await listed(browser, "INBOX")
            filters = await browser.get(MAIL + "/messages", params={"unread": True, "important": True})
            assert [row["id"] for row in filters.json()["items"]] == [ids["target"]]
            assert await listed(browser, "TRASH") == set()
            assert len(provider.writes) == 2
    asyncio.run(run())


def test_graph_undo_restore_rejects_intermediate_inbox_id(pg_db, monkeypatch):
    from unittest.mock import AsyncMock
    from api.mail.sync_types import BODY_VERSION

    async def run():
        account = await service.upsert_account(provider="microsoft", auth_type="oauth2", email_address="graph@example.test")
        row = await mail_message.upsert_message(account_id=account.id, folder="INBOX", provider_uid="initial", body_version=BODY_VERSION)
        delta = "https://graph.microsoft.com/v1.0/delta"
        await mail_sync_state.save_state(account_id=account.id, cursor=delta)
        browser = client()
        real_client = httpx.AsyncClient
        moves = iter([("initial", "deleteditems", "trash-one"), ("trash-one", "inbox", "returned"),
                      ("returned", "deleteditems", "trash-two")])
        def dispatch(request):
            path = request.url.path
            if path.endswith("/move"):
                previous, destination, next_id = next(moves)
                assert path.endswith(f"/messages/{previous}/move") and json.loads(request.content)["destinationId"] == destination
                return httpx.Response(201, json={"id": next_id})
            if request.method == "PATCH":
                return httpx.Response(200, json={})
            if path.endswith("/delta"):
                return httpx.Response(200, json={"value": [{"id": "returned"}, {"id": "control"}], "@odata.deltaLink": delta})
            assert path.endswith("/mailFolders/inbox/messages/returned")
            return httpx.Response(404)
        monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real_client(transport=httpx.MockTransport(dispatch), **kw))
        monkeypatch.setattr(service, "load_credentials", AsyncMock(return_value={}))
        monkeypatch.setattr(service, "valid_access_token", AsyncMock(return_value="test"))
        async with browser:
            endpoint = f"{MAIL}/messages/{row.id}/actions"
            assert (await browser.post(endpoint, json={"kind": "trash"})).status_code == 200
            restored = await browser.post(endpoint, json={"kind": "restore"})
            assert restored.status_code == 200 and await listed(browser, "INBOX") == {row.id}
            token = restored.json()["action_id"]
            undo = await browser.post(MAIL + "/actions/undo", json={"action_ids": [token]})
            assert undo.json()["restored"] == [token] and await listed(browser, "INBOX") == set()
            assert (await sync.sync_account(account.id)).status == "ok"
            assert set(await mail_message.known_uids(account.id, "INBOX")) == {"control"}
            assert await listed(browser, "TRASH") == {row.id}
    asyncio.run(run())


@pytest.mark.parametrize("verified", [True, False], ids=["bound", "inbox-only"])
@pytest.mark.parametrize("reject", [
    {"isError": True, "content": [{"text": "Refused"}]},
    {"content": [{"text": "{}"}]},
], ids=["refused", "unconfirmed-noop"])
def test_partial_label_failure_publishes_observed_trash(pg_db, monkeypatch, verified, reject):
    async def run():
        provider = StudioMailbox()
        ids = await provider.connect(monkeypatch, verified=verified)

        async def retry_without_delay(_):
            pass

        monkeypatch.setattr(connectors, "sleep", retry_without_delay)
        provider.reject = reject
        provider.reject_tool = "unlabel_message"
        async with client() as browser:
            result = await browser.post(f"{MAIL}/messages/{ids['target']}/actions", json={"kind": "trash"})
            assert provider.labels["target"] == {"INBOX", "TRASH"}
            assert await mail_action.latest_open(ids["target"]) is None
            assert result.status_code == 409
            assert result.json()["detail"] == {
                "code": "provider_partial",
                "message": "Der Anbieter hat nur einen Teil der Änderung ausgeführt.",
                "folder": "TRASH",
            }
            assert await listed(browser, "INBOX") == {ids["sibling"]}
            assert await listed(browser, "TRASH") == {ids["target"]}
            provider.replay = True
            assert (await sync.sync_account(provider.account.id)).status == "ok"
            assert await listed(browser, "TRASH") == {ids["target"]}
            assert await listed(browser, "INBOX") == {ids["sibling"]}
    asyncio.run(run())


def test_bulk_trash_reports_partial_and_preserves_successful_undo(pg_db, monkeypatch):
    async def run():
        provider = StudioMailbox()
        ids = await provider.connect(monkeypatch)
        async def refuse_target_inbox_removal(path, payload):
            args = payload["arguments"]
            if "/unlabel_message/" in path and args["messageId"] == "target":
                return {"isError": True, "content": [{"text": "Refused"}]}
            return await provider.dispatch(path, payload)
        monkeypatch.setattr(connectors, "_post", refuse_target_inbox_removal)
        target, sibling = ids["target"], ids["sibling"]
        async with client() as browser:
            response = await browser.post(MAIL + "/messages/actions", json={"kind": "trash", "message_ids": [target, sibling]})
            assert response.status_code == 200
            partial, done = response.json()["results"]
            assert (partial["message_id"], partial["status"], partial.get("folder"), partial["action_id"]) == (target, "partial", "TRASH", None)
            assert done["message_id"] == sibling and done["status"] == "done"
            assert await listed(browser, "TRASH") == {target, sibling}
            undone = await browser.post(MAIL + "/actions/undo", json={"action_ids": [done["action_id"]]})
            assert undone.json()["restored"] == [done["action_id"]]
            assert await listed(browser, "INBOX") == {sibling}
            assert await listed(browser, "TRASH") == {target}

    asyncio.run(run())


def test_partial_connector_undo_keeps_real_labels_and_releases_the_token(pg_db, monkeypatch):
    async def run():
        provider = StudioMailbox()
        ids = await provider.connect(monkeypatch)
        target, sibling = ids["target"], ids["sibling"]
        async with client() as browser:
            moved = await browser.post(f"{MAIL}/messages/{target}/actions", json={"kind": "trash"})
            assert moved.status_code == 200
            action = moved.json()["action_id"]
            provider.reject = {"isError": True, "content": [{"text": "Refused"}]}
            provider.reject_tool = "unlabel_message"
            refused = await browser.post(MAIL + "/actions/undo", json={"action_ids": [action]})
            assert refused.status_code == 200 and refused.json()["failed"] == [action]
            assert refused.json()["restored"] == []
            assert (await mail_action.latest_open(target)).id == action
            assert await listed(browser, "INBOX") == {sibling}
            assert await listed(browser, "TRASH") == {target}
            actual = await mail_message.get_message(target)
            assert set(json.loads(actual.labels_json)) == {"TRASH", "INBOX"}
            provider.reject = None
            retried = await browser.post(MAIL + "/actions/undo", json={"action_ids": [action]})
            assert retried.json()["restored"] == [action]
            assert await listed(browser, "INBOX") == {target, sibling}
            assert await listed(browser, "TRASH") == set()

    asyncio.run(run())


def test_undo_survives_a_delayed_trash_observation(pg_db, monkeypatch):
    async def run():
        provider = StudioMailbox()
        ids = await provider.connect(monkeypatch)
        async with client() as browser:
            moved = await browser.post(f"{MAIL}/messages/{ids['target']}/actions", json={"kind": "trash"})
            action = moved.json()["action_id"]
            undone = await browser.post(MAIL + "/actions/undo", json={"action_ids": [action]})
            assert undone.json()["restored"] == [action]
            provider.replay = True
            provider.replayed_target_labels = ["TRASH"]
            assert (await sync.sync_account(provider.account.id)).status == "ok"
            assert await listed(browser, "INBOX") == set(ids.values())
            assert await listed(browser, "TRASH") == set()
            provider.labels["target"] = {"TRASH"}  # The owner actually trashes it again.
            assert (await sync.sync_account(provider.account.id)).status == "ok"
            assert await listed(browser, "INBOX") == {ids["sibling"]}
            assert await listed(browser, "TRASH") == {ids["target"]}
    asyncio.run(run())


@pytest.mark.parametrize(("provider", "live_folder"), [
    ("studio", "TRASH"), ("studio", "INBOX"), ("studio", None), ("google", "TRASH"),
    ("microsoft", "TRASH"), ("imap", "TRASH")])
def test_quiet_legacy_duplicate_heals_on_normal_sync(pg_db, monkeypatch, provider, live_folder):
    from unittest.mock import AsyncMock, MagicMock
    from api.mail import transport
    from api.mail.sync_types import BODY_VERSION

    async def run():
        account = await service.upsert_account(provider="gmail" if provider == "studio" else provider,
            auth_type={"studio": connectors.CONNECTOR, "imap": "imap_password"}.get(provider, "oauth2"),
            email_address="owner@example.test")
        old = datetime.now(UTC) - timedelta(days=60)
        progress = {"studio": str(int(old.timestamp()) + 10), "google": "23", "imap": "7:13",
                    "microsoft": "https://graph.microsoft.com/v1.0/delta"}[provider]
        await mail_sync_state.save_state(account_id=account.id, cursor=progress, connector_verified=provider == "studio",
            connector_cursor=connector_mailbox.encode(("named", "anchor", "proof"), progress) if provider == "studio" else "")
        def row(folder, uid):
            return MailMessage(account_id=account.id, folder=folder, provider_uid=uid, thread_id="mixed",
                internal_date=old, body_version=BODY_VERSION, rfc_message_id="<same@example.test>")
        original = row("TRASH", "moved" if provider == "microsoft" else "12")
        ghost, sibling = row("INBOX", "12"), row("INBOX", "13")
        archive = row("ARCHIVE", "12")
        archive.rfc_message_id = "<independent@example.test>"
        pending = {folder: [] for folder in ("INBOX", "TRASH")}
        async with get_session_maker().begin() as session:
            await session.execute(text("SELECT set_config('liam.verified_connector', :id, true)"), {"id": account.id})
            session.add_all([original, ghost, sibling])
            if live_folder is None:
                # A page of inconclusive older pairs must not starve the next pair.
                for folder in pending:
                    pending[folder] = [row(folder, f"00-{i:02d}") for i in range(25)]
                    session.add_all(pending[folder])
            if provider == "imap":
                # An independent archived mail can have the same numeric UID.
                session.add(archive)
        await mail_action.record(message_id=original.id, account_id=account.id, kind="trash",
            previous_json=json.dumps({"provider_uid": "12", "folder": "INBOX", "is_read": False, "labels_json": '["INBOX"]'}))
        browser = client()
        evidence = live_folder
        if provider == "studio":
            async def studio_read(name, tool, args):
                if tool == "search_threads":
                    return {"threads": []}
                assert tool == "get_thread"
                if args["threadId"] == "anchor":
                    return {"id": "anchor", "messages": [{"id": "proof", "sender": account.email_address, "labelIds": ["SENT"]}]}
                assert args["threadId"] == "mixed"
                labels = {"labelIds": [evidence]} if evidence else {}
                return {"id": "mixed", "messages": [{"id": "12", **labels}]}
            monkeypatch.setattr(connectors, "call_read_tool_json", studio_read)
        elif provider == "imap":
            imap = MagicMock()
            imap.login.return_value = imap.select.return_value = ("OK", [])
            imap.response.return_value = ("UIDVALIDITY", [b"7"])
            def command(name, uids, *args):
                if name.lower() == "search":
                    return "OK", [b""]
                assert name.lower() == "fetch"
                return "OK", [b"1 (UID 13 FLAGS ())"] if uids in ("12:13", "13:13") else []
            imap.uid.side_effect = command
            monkeypatch.setattr(transport, "open_imap", lambda *_: imap)
            monkeypatch.setattr(transport, "check_mail_host", AsyncMock())
            monkeypatch.setattr(service, "imap_password", AsyncMock(return_value="test"))
            monkeypatch.setattr(service, "load_credentials", AsyncMock(return_value={"imap_host": "imap.example.test"}))
        else:
            real_client = httpx.AsyncClient
            def read(req):
                assert req.method == "GET"
                if req.url.path.endswith("/delta"):
                    return httpx.Response(200, json={"value": [], "@odata.deltaLink": progress})
                if req.url.path.endswith("/history"):
                    return httpx.Response(200, json={"history": [], "historyId": progress})
                assert req.url.path.endswith("/messages/12")
                return httpx.Response(404) if provider == "microsoft" else httpx.Response(200, json={"id": "12", "labelIds": ["TRASH"]})
            monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real_client(transport=httpx.MockTransport(read), **kw))
            monkeypatch.setattr(service, "load_credentials", AsyncMock(return_value={}))
            monkeypatch.setattr(service, "valid_access_token", AsyncMock(return_value="test"))
        async with browser:
            async def visible(folder):
                return await listed(browser, folder) - {item.id for item in pending.get(folder, [])}
            assert await visible("INBOX") == {ghost.id, sibling.id}
            if evidence is None:
                for _ in range(2):
                    assert (await sync.sync_account(account.id)).status == "ok"
                    assert await visible("INBOX") == {ghost.id, sibling.id}
                    assert await visible("TRASH") == {original.id}
                evidence = "TRASH"
                assert (await sync.sync_account(account.id)).status == "ok"
                assert ghost.id in await visible("INBOX")  # First repair page, still inconclusive.
            for _ in range(2):
                assert (await sync.sync_account(account.id)).status == "ok"
                assert await visible("INBOX") == ({sibling.id, original.id} if evidence == "INBOX" else {sibling.id})
                assert await visible("TRASH") == (set() if evidence == "INBOX" else {original.id})
                if provider == "imap":
                    # The old action has no UIDVALIDITY. Preserve the unlinked row and its identity.
                    assert await listed(browser, "ARCHIVE") == {archive.id, ghost.id}
    asyncio.run(run())


@pytest.mark.parametrize("provider", ["Yahoo", "Graph"])
def test_open_trash_token_keeps_previous_api_snapshot(pg_db, monkeypatch, provider):
    from unittest.mock import AsyncMock
    from bulk_mailboxes import Mailboxes

    async def run():
        browser = client()
        if provider == "Yahoo":
            mailbox = Mailboxes(["Yahoo"], False, "move")
            await mailbox.connect(monkeypatch)
            account = mailbox.accounts["Yahoo"]
            target = (await mail_message.known_uids(account.id, "INBOX"))["11"]
        else:
            account = await service.upsert_account(provider="microsoft", auth_type="oauth2", email_address="graph@example.test")
            target = (await mail_message.upsert_message(account_id=account.id, folder="INBOX", provider_uid="11")).id
            real_client = httpx.AsyncClient
            def graph(request):
                if request.method == "PATCH" and request.url.path.endswith("/messages/trashed"):
                    return httpx.Response(200, json={})
                destination = json.loads(request.content)["destinationId"]
                uid, moved_uid = {"deleteditems": ("11", "trashed"), "inbox": ("trashed", "returned")}[destination]
                assert request.url.path.endswith(f"/messages/{uid}/move")
                return httpx.Response(201, json={"id": moved_uid})
            monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real_client(transport=httpx.MockTransport(graph), **kw))
            monkeypatch.setattr(service, "load_credentials", AsyncMock(return_value={}))
            monkeypatch.setattr(service, "valid_access_token", AsyncMock(return_value="test"))
        async with browser:
            result = await browser.post(MAIL + "/messages/actions", json={"kind": "trash", "message_ids": [target]})
            token = result.json()["results"][0]["action_id"]
            record, = await mail_action.get_many([token])
            assert await listed(browser, "TRASH") == {target}
            undo = await browser.post(MAIL + "/actions/undo", json={"action_ids": [token]})
            assert undo.status_code == 200 and undo.json()["restored"] == [token]
            assert target in await listed(browser, "INBOX") and await listed(browser, "TRASH") == set()
            assert (await browser.post(MAIL + "/actions/undo", json={"action_ids": [token]})).json()["skipped"] == [token]
            # The previous API passes the entire snapshot as keyword arguments to set_state.
            assert set(json.loads(record.previous_json)) == {"folder", "is_read", "provider_uid", "labels_json"}
    asyncio.run(run())


@pytest.mark.parametrize('path', ['single', 'bulk', 'partial', 'undo'])
def test_studio_permission_denial_never_confirms_a_write(pg_db, monkeypatch, path):
    async def run():
        provider = StudioMailbox()
        ids = await provider.connect(monkeypatch)
        target = ids['target']
        endpoint = f'{MAIL}/messages/{target}/actions'
        refusal = {'content': [{'type': 'text', 'text': 'Insufficient authentication scopes. Private synthetic diagnostic.'}]}
        async with client() as browser:
            if path == 'undo':
                moved = await browser.post(endpoint, json={'kind': 'trash'})
                assert moved.status_code == 200
                token = moved.json()['action_id']
                provider.reject = refusal
                refused = await browser.post(MAIL + '/actions/undo', json={'action_ids': [token]})
                assert refused.status_code == 200
                assert refused.json()['failed'] == [token]
                assert refused.json()['restored'] == []
                assert refused.json()['error_code'] == 'provider_permission_missing'
                assert (await mail_action.latest_open(target)).id == token
            else:
                provider.reject = refusal
                if path == 'partial':
                    provider.reject_tool = 'unlabel_message'
                if path == 'bulk':
                    refused = await browser.post(MAIL + '/messages/actions', json={'kind': 'trash', 'message_ids': [target]})
                    assert refused.status_code == 200
                    result, = refused.json()['results']
                    assert (result['status'], result['error_code'], result['action_id']) == ('failed', 'provider_permission_missing', None)
                else:
                    refused = await browser.post(endpoint, json={'kind': 'trash'})
                    assert refused.status_code == (409 if path == 'partial' else 403)
                    assert refused.json()['detail']['code'] == 'provider_permission_missing'
                    if path == 'partial':
                        assert refused.json()['detail']['folder'] == 'TRASH'
                assert await mail_action.latest_open(target) is None
            assert 'Private synthetic diagnostic' not in refused.text
            assert await listed(browser, 'TRASH') == ({target} if path in ('partial', 'undo') else set())
            assert await listed(browser, 'INBOX') == ({ids['sibling']} if path in ('partial', 'undo') else set(ids.values()))
    asyncio.run(run())


@pytest.mark.parametrize("denial", ["scope diagnostic", "unchanged point read"])
def test_pinned_gmail_confirms_action_pauses_and_allows_explicit_retry(pg_db, monkeypatch, denial):
    async def run():
        provider = StudioMailbox()
        provider.labels["target"].add("UNREAD")
        ids = await provider.connect(monkeypatch, provider="gmail")
        target = ids["target"]
        path = f"{MAIL}/messages/{target}/actions"
        account_path = f"{MAIL}/accounts/{provider.account.id}"
        dispatch = provider.dispatch

        async def empty_receipt(path, payload):
            response = await dispatch(path, payload)
            if urlsplit(path).path.split("/")[-2] in {"label_message", "unlabel_message"} and provider.reject is None:
                return {"content": [{"type": "text", "text": "{}"}]}
            return response

        monkeypatch.setattr(connectors, "_post", empty_receipt)
        async with client() as browser:
            accounts_response = await browser.get(f"{MAIL}/accounts")
            row, = accounts_response.json()
            assert row["action_capabilities"]["mark_read"]
            assert row["action_capabilities"]["archive"]
            assert row["action_capabilities"]["trash"]
            assert not any(row["action_capabilities"][action] for action in ("spam", "move", "label"))

            result = await browser.post(path, json={"kind": "mark_read"})
            assert result.status_code == 200
            assert result.json()["message"]["is_read"]
            assert provider.labels["target"] == {"INBOX"}
            token = result.json()["action_id"]
            undone = await browser.post(f"{MAIL}/actions/undo", json={"action_ids": [token]})
            assert undone.json()["restored"] == [token]
            assert provider.labels["target"] == {"INBOX", "UNREAD"}

            provider.reject = {"content": [{"type": "text", "text":
                "Insufficient authentication scopes." if denial == "scope diagnostic" else "{}"}]}
            # A stale full response that appears to confirm the change must not override MINIMAL.
            provider.replay = denial == "unchanged point read"
            provider.replayed_target_labels = ["UNREAD"]
            refused = await browser.post(path, json={"kind": "archive"})
            if denial == "unchanged point read":
                assert refused.status_code == 502
                assert refused.json()["detail"]["code"] == "provider_failed"
                row, = (await browser.get(f"{MAIL}/accounts")).json()
                assert row["action_capabilities"]["archive"] and not row["provider_actions_blocked"]
                refused = await browser.post(path, json={"kind": "archive"})
            assert refused.status_code == 403
            assert refused.json()["detail"]["code"] == "provider_permission_missing"
            assert await mail_action.latest_open(target) is None
            assert target in await listed(browser, "INBOX")
            row, = (await browser.get(f"{MAIL}/accounts")).json()
            assert row["provider_actions_blocked"]
            assert not any(row["action_capabilities"].values())
            writes = len(provider.writes)
            assert (await browser.post(path, json={"kind": "mark_read"})).status_code == 403
            assert len(provider.writes) == writes

            blocked = await mail_sync_state.get_state(provider.account.id)
            proof = blocked.write_evidence()
            assert proof[2] == "blocked"
            provider.reject = None
            provider.replay = False
            retry = await browser.post(f"{account_path}/retry-provider-actions")
            assert retry.status_code == 200
            assert not retry.json()["provider_actions_blocked"]
            assert len(provider.writes) == writes
            await mail_sync_state.record_connector_write(provider.account.id, proof[:2], outcome="blocked")
            archived = await browser.post(path, json={"kind": "archive"})
            assert archived.status_code == 200
            assert provider.labels["target"] == {"UNREAD"}
            archive_token = archived.json()["action_id"]
            assert (await browser.post(f"{MAIL}/actions/undo", json={"action_ids": [archive_token]})).json()["restored"] == [archive_token]
            assert provider.labels["target"] == {"INBOX", "UNREAD"}

            trashed = await browser.post(path, json={"kind": "trash"})
            assert trashed.status_code == 200
            assert provider.labels["target"] == {"TRASH", "UNREAD"}
            assert target in await listed(browser, "TRASH")
            restored = await browser.post(path, json={"kind": "restore"})
            assert restored.status_code == 200
            assert provider.labels["target"] == {"INBOX", "UNREAD"}
            assert target in await listed(browser, "INBOX")
            assert provider.labels["sibling"] == {"INBOX"}
    asyncio.run(run())

@pytest.mark.parametrize("consumer", ["bulk", "chat", "rule", "rule with folder reconciliation"])
def test_gmail_action_that_pauses_reports_permission_to_its_caller(pg_db, monkeypatch, consumer):
    from api.mail import proposals, rules
    from db.accessors import chat_context, chat_settings, mail_rule

    async def run():
        provider = StudioMailbox()
        provider.labels["target"].add("UNREAD")
        ids = await provider.connect(monkeypatch, provider="gmail")
        target = ids["target"]
        provider.reject = {"content": [{"type": "text", "text": "{}"}]}

        async def no_delay(_seconds):
            pass

        monkeypatch.setattr(connectors, "sleep", no_delay)
        async with client() as browser:
            first = await browser.post(f"{MAIL}/messages/{target}/actions", json={"kind": "mark_read"})
            assert first.status_code == 502
            if consumer == "bulk":
                result = await browser.post(f"{MAIL}/messages/actions", json={"kind": "mark_read", "message_ids": [target]})
                assert result.status_code == 200
                row, = result.json()["results"]
                assert (row["status"], row["error_code"], row["action_id"]) == ("failed", "provider_permission_missing", None)
            elif consumer == "chat":
                await chat_settings.update(1, [provider.account.id])
                conversation, context, _ = await chat_context.resolve(
                    conversation_id=None, title="Synthetic", model=None, revision_id=None,
                    account_id=provider.account.id, app_prompt_version="test")
                card = await proposals.create_proposal(conversation.id, proposals.Proposal(
                    kind="mark_read", reason="Synthetic", items=[
                        proposals.ProposalItem(id=target, kind="mail", title="Synthetic", subtitle=""),
                    ]), context_id=context.id)
                result = proposals.proposal_view(await proposals.confirm(card.id, selected_ids=[target])).result
                assert result.done == 0
                assert [item.code for item in result.failed] == ["provider_permission_missing"]
                assert result.undo_action_ids == []
            else:
                if consumer == "rule with folder reconciliation":
                    provider.labels["target"].remove("INBOX")
                rule = await mail_rule.create(name="Read", mark_read=True)
                run = await rules.execute_rule_run(rule.id, rule.version, target)
                expected = "reconciled_permission" if consumer == "rule with folder reconciliation" else "skipped_permission"
                assert json.loads(run.provider_results_json) == {"mark_read": expected}
                if consumer == "rule with folder reconciliation":
                    assert (await mail_message.get_message(target)).folder == "ARCHIVE"
            state = await mail_sync_state.get_state(provider.account.id)
            assert state.write_evidence()[2] == "blocked"
            assert await mail_action.latest_open(target) is None
            assert provider.writes == [("unlabel_message", "target", ("UNREAD",))] * 2

    asyncio.run(run())


def test_confirmed_gmail_write_resets_unchanged_readback_streak(pg_db, monkeypatch):
    async def run():
        provider = StudioMailbox()
        ids = await provider.connect(monkeypatch, provider="gmail")
        target = f"{MAIL}/messages/{ids['target']}/actions"
        sibling = f"{MAIL}/messages/{ids['sibling']}/actions"
        async with client() as browser:
            provider.reject = {"content": [{"type": "text", "text": "{}"}]}
            unchanged = await browser.post(target, json={"kind": "archive"})
            assert unchanged.status_code == 502
            assert unchanged.json()["detail"]["code"] == "provider_failed"
            assert await mail_action.latest_open(ids["target"]) is None

            provider.reject = None
            assert (await browser.post(sibling, json={"kind": "mark_unread"})).status_code == 200
            provider.reject = {"content": [{"type": "text", "text": "{}"}]}
            unchanged = await browser.post(target, json={"kind": "archive"})
            assert unchanged.status_code == 502
            account, = (await browser.get(f"{MAIL}/accounts")).json()
            assert account["action_capabilities"]["archive"] and not account["provider_actions_blocked"]
            assert await listed(browser, "INBOX") == set(ids.values())

    asyncio.run(run())


@pytest.mark.parametrize("intervening", ["already read", "partial restore retry", "positive receipt"])
def test_gmail_unchanged_streak_needs_receipt_or_requested_label_transition(pg_db, monkeypatch, intervening):
    async def run():
        provider = StudioMailbox()
        provider.labels["target"].add("UNREAD")
        ids = await provider.connect(monkeypatch, provider="gmail")

        async def no_delay(_seconds):
            pass

        monkeypatch.setattr(connectors, "sleep", no_delay)
        empty_receipt = {"content": [{"type": "text", "text": "{}"}]}
        target = f"{MAIL}/messages/{ids['target']}/actions"
        sibling = f"{MAIL}/messages/{ids['sibling']}/actions"
        provider.reject = empty_receipt
        async with client() as browser:
            unchanged = await browser.post(target, json={"kind": "mark_read"})
            assert unchanged.status_code == 502
            assert unchanged.json()["detail"]["code"] == "provider_failed"
            state = await mail_sync_state.get_state(provider.account.id)
            assert state.write_evidence()[2] == "unchanged"

            if intervening == "partial restore retry":
                provider.labels["sibling"].add("TRASH")
                await mail_message.set_state(ids["sibling"], folder="TRASH", labels_json='["INBOX", "TRASH"]')
                move = await browser.post(sibling, json={"kind": "restore"})
                assert move.status_code == 403
                assert move.json()["detail"]["code"] == "provider_permission_missing"
                assert provider.writes[-1] == ("unlabel_message", "sibling", ("TRASH",))
                assert len(provider.writes) == 2
            else:
                if intervening == "positive receipt":
                    provider.reject = None
                satisfied = await browser.post(sibling, json={"kind": "mark_read"})
                assert satisfied.status_code == 200
                assert provider.labels["sibling"] == {"INBOX"}
                provider.reject = empty_receipt
                unchanged = await browser.post(target, json={"kind": "mark_read"})
                assert unchanged.status_code == (502 if intervening == "positive receipt" else 403)

            state = await mail_sync_state.get_state(provider.account.id)
            assert state.write_evidence()[2] == ("unchanged" if intervening == "positive receipt" else "blocked")
            assert provider.labels["target"] == {"INBOX", "UNREAD"}
            assert await mail_action.latest_open(ids["target"]) is None

    asyncio.run(run())


def test_gmail_commits_confirmed_action_after_pin_is_replaced(pg_db, monkeypatch):
    async def run():
        provider = StudioMailbox()
        provider.labels["target"].add("UNREAD")
        ids = await provider.connect(monkeypatch, provider="gmail")
        initial = await mail_sync_state.get_state(provider.account.id)
        replacement_cursor = connector_mailbox.encode(("replacement-pin", "anchor", "proof"), "")
        original = provider.dispatch

        async def dispatch(path, payload):
            result = await original(path, payload)
            if payload["arguments"].get("threadId") == "mixed" and "UNREAD" not in provider.labels["target"]:
                await mail_sync_state.save_state(account_id=provider.account.id, connector_cursor=replacement_cursor)
            return result

        monkeypatch.setattr(connectors, "_post", dispatch)
        async with client() as browser:
            result = await browser.post(f"{MAIL}/messages/{ids['target']}/actions", json={"kind": "mark_read"})
            assert result.status_code == 200
            assert result.json()["message"]["is_read"]
            assert result.json()["action_id"]
            assert (await mail_message.get_message(ids["target"])).is_read
            assert provider.writes == [("unlabel_message", "target", ("UNREAD",))]
            latest = await mail_sync_state.get_state(provider.account.id)
            assert latest.connector_cursor == replacement_cursor
            assert latest.connector_write_evidence == initial.connector_write_evidence
            assert latest.write_evidence()[2] == "ready"

    asyncio.run(run())


def test_gmail_point_readback_can_confirm_after_three_seconds(pg_db, monkeypatch):
    async def run():
        provider = StudioMailbox()
        provider.labels["target"].add("UNREAD")
        ids = await provider.connect(monkeypatch, provider="gmail")
        sleeps = []

        async def delay(seconds):
            sleeps.append(seconds)

        original = provider.dispatch

        async def dispatch(path, payload):
            if payload["arguments"].get("threadId") == "mixed" and sum(sleeps) >= 3.0:
                provider.labels["target"].discard("UNREAD")
            return await original(path, payload)

        provider.reject = {"content": [{"type": "text", "text": "{}"}]}
        monkeypatch.setattr(connectors, "_post", dispatch)
        monkeypatch.setattr(connectors, "sleep", delay)
        async with client() as browser:
            result = await browser.post(f"{MAIL}/messages/{ids['target']}/actions", json={"kind": "mark_read"})
            assert result.status_code == 200
            assert result.json()["message"]["is_read"]
            assert sleeps == [1.0, 2.0]
            assert len(provider.writes) == 1
            state = await mail_sync_state.get_state(provider.account.id)
            assert state.write_evidence()[2] == "confirmed"

    asyncio.run(run())


@pytest.mark.parametrize(("kind", "reads", "writes"), [("mark_read", 3, 1), ("archive", 3, 1), ("trash", 5, 2)])
def test_gmail_normal_action_checks_anchor_once_per_write(pg_db, monkeypatch, kind, reads, writes):
    async def run():
        provider = StudioMailbox()
        provider.labels["target"].add("UNREAD")
        ids = await provider.connect(monkeypatch, provider="gmail")
        calls = []
        original = provider.dispatch

        async def dispatch(path, payload):
            calls.append((urlsplit(path).path.split("/")[-2], payload["arguments"].get("threadId")))
            return await original(path, payload)

        monkeypatch.setattr(connectors, "_post", dispatch)
        async with client() as browser:
            result = await browser.post(f"{MAIL}/messages/{ids['target']}/actions", json={"kind": kind})
            assert result.status_code == 200
            assert sum(tool == "get_thread" for tool, _ in calls) == reads
            assert calls.count(("get_thread", "anchor")) == writes
            assert len(calls) == reads + writes
            assert len(provider.writes) == writes

    asyncio.run(run())


def test_gmail_denial_in_mixed_bulk_keeps_other_accounts_and_blocks_only_its_binding(pg_db, monkeypatch):
    from api.mail.seed_ids import seed_id
    from db.models.mail_account import MailAccount

    async def run():
        provider = StudioMailbox()
        ids = await provider.connect(monkeypatch, provider="gmail")
        other = seed_id("account", "privat")
        async with get_session_maker().begin() as session:
            session.add(MailAccount(id=other, provider="google", auth_type="oauth2", email_address="other@example.test"))
        control = await mail_message.upsert_message(account_id=other, folder="INBOX", provider_uid="control")
        provider.reject = {"content": [{"type": "text", "text": "Permission denied."}]}
        async with client() as browser:
            result = await browser.post(f"{MAIL}/messages/actions", json={"kind": "trash",
                                         "message_ids": [ids["target"], control.id]})
            assert result.status_code == 200
            denied, done = result.json()["results"]
            assert (denied["status"], denied["error_code"], denied["action_id"]) == ("failed", "provider_permission_missing", None)
            assert done["status"] == "done" and done["action_id"]
            assert provider.labels["target"] == {"INBOX"}
            inbox = await listed(browser, "INBOX")
            assert ids["target"] in inbox and control.id not in inbox
            assert (await browser.post(f"{MAIL}/actions/undo", json={"action_ids": [done["action_id"]]})).json()["restored"] == [done["action_id"]]
            assert control.id in await listed(browser, "INBOX")
            assert (await browser.post(f"{MAIL}/messages/{ids['target']}/actions", json={"kind": "trash"})).status_code == 403
            assert len(provider.writes) == 1

            # Another pin never inherits a denial or a late result from this one.
            before = await mail_sync_state.get_state(provider.account.id)
            await mail_sync_state.save_state(account_id=provider.account.id, connector_verified=True,
                connector_cursor=connector_mailbox.encode(("another-synthetic-pin", "anchor", "proof"), ""))
            await mail_sync_state.record_connector_write(provider.account.id, before.write_evidence()[:2], outcome="blocked")
            status = await browser.get(f"{MAIL}/accounts")
            gmail = next(row for row in status.json() if row["provider"] == "gmail")
            assert gmail["action_capabilities"]["archive"] and not gmail["provider_actions_blocked"]

    asyncio.run(run())


@pytest.mark.parametrize("blocked_reason", ["paused", "unverified"])
def test_mixed_bulk_undo_restores_other_account_when_gmail_binding_is_unavailable(pg_db, monkeypatch, blocked_reason):
    from api.mail.seed_ids import seed_id
    from db.accessors import chat_settings
    from db.models.mail_account import MailAccount

    async def run():
        provider = StudioMailbox()
        ids = await provider.connect(monkeypatch, provider="gmail")
        target = ids["target"]
        other = seed_id("account", "privat")
        async with get_session_maker().begin() as session:
            session.add(MailAccount(id=other, provider="google", auth_type="oauth2", email_address="other@example.test"))
        control = await mail_message.upsert_message(account_id=other, folder="INBOX", provider_uid="control")

        async with client() as browser:
            bulk = await browser.post(f"{MAIL}/messages/actions", json={"kind": "trash", "message_ids": [target, control.id]})
            assert bulk.status_code == 200
            gmail, other_result = bulk.json()["results"]
            assert gmail["status"] == other_result["status"] == "done"
            gmail_token, other_token = gmail["action_id"], other_result["action_id"]
            assert gmail_token and other_token
            assert await listed(browser, "TRASH") == {target, control.id}

            if blocked_reason == "paused":
                provider.reject = {"content": [{"type": "text", "text": "Insufficient authentication scopes."}]}
                denied = await browser.post(f"{MAIL}/messages/{ids['sibling']}/actions", json={"kind": "trash"})
                assert denied.status_code == 403
                assert denied.json()["detail"]["code"] == "provider_permission_missing"
            else:
                await chat_settings.invalidate_connector(provider.account.id)
                assert not (await mail_sync_state.get_state(provider.account.id)).connector_verified
            writes = list(provider.writes)

            undo = await browser.post(f"{MAIL}/actions/undo", json={"action_ids": [gmail_token, other_token]})
            assert undo.status_code == 200
            assert undo.json()["restored"] == [other_token]
            assert undo.json()["failed"] == [gmail_token]
            assert undo.json().get("error_code") == ("provider_permission_missing" if blocked_reason == "paused" else None)
            assert provider.writes == writes
            assert provider.labels["target"] == {"TRASH"}
            assert (await mail_message.get_message(control.id)).folder == "INBOX"
            assert (await mail_message.get_message(target)).folder == "TRASH"
            assert (await mail_action.latest_open(target)).id == gmail_token
            if blocked_reason == "unverified":
                return

            provider.reject = None
            retry = await browser.post(f"{MAIL}/accounts/{provider.account.id}/retry-provider-actions")
            assert retry.status_code == 200
            undo = await browser.post(f"{MAIL}/actions/undo", json={"action_ids": [gmail_token, other_token]})
            assert undo.status_code == 200
            assert undo.json()["restored"] == [gmail_token]
            assert undo.json()["skipped"] == [other_token]
            assert provider.labels["target"] == {"INBOX"}
            assert await listed(browser, "TRASH") == set()

    asyncio.run(run())


@pytest.mark.parametrize("extra_tokens", ["none", "unknown", "already undone"])
def test_gmail_group_undo_reports_unsupported_for_actionable_tokens(pg_db, monkeypatch, extra_tokens):
    from db.accessors import chat_settings

    async def run():
        provider = StudioMailbox()
        ids = await provider.connect(monkeypatch, provider="gmail")
        async with client() as browser:
            bulk = await browser.post(f"{MAIL}/messages/actions", json={"kind": "archive", "message_ids": list(ids.values())})
            assert bulk.status_code == 200
            assert all(row["status"] == "done" for row in bulk.json()["results"])
            tokens = [row["action_id"] for row in bulk.json()["results"]]
            assert len(tokens) == 2 and all(tokens)
            skipped = []
            if extra_tokens == "unknown":
                skipped = ["unknown-synthetic-token"]
            elif extra_tokens == "already undone":
                skipped = [tokens.pop()]
                first = await browser.post(f"{MAIL}/actions/undo", json={"action_ids": skipped})
                assert first.json()["restored"] == skipped
            await chat_settings.invalidate_connector(provider.account.id)
            writes = list(provider.writes)

            undo = await browser.post(f"{MAIL}/actions/undo", json={"action_ids": tokens + skipped})
            assert undo.status_code == 200
            assert set(undo.json()["failed"]) == set(tokens)
            assert undo.json()["restored"] == []
            assert undo.json()["skipped"] == skipped
            assert set(undo.json()["unsupported"]) == set(tokens)
            assert undo.json()["error_code"] == "provider_action_unsupported"
            assert provider.writes == writes
            for token in tokens:
                row, = await mail_action.get_many([token])
                assert row.undone_at is None

    asyncio.run(run())


@pytest.mark.parametrize("entry_point", ["single", "bulk"])
@pytest.mark.parametrize("external_star", [False, True], ids=["stable", "concurrent-star"])
@pytest.mark.parametrize("provider_changed", [False, True], ids=["local-correction", "partial-write"])
def test_gmail_first_unchanged_result_reports_whether_the_provider_changed(pg_db, monkeypatch, entry_point, provider_changed, external_star):
    async def run():
        provider = StudioMailbox()
        provider.labels["target"].add("UNREAD")
        ids = await provider.connect(monkeypatch, provider="gmail")
        target = ids["target"]
        provider.reject = {"content": [{"type": "text", "text": "{}"}]}
        if provider_changed:
            kind, folder = "trash", "TRASH"
            provider.reject_tool = "unlabel_message"
            expected_labels = {"INBOX", "TRASH", "UNREAD"}
            expected_writes = [("label_message", "target", ("TRASH",)), ("unlabel_message", "target", ("INBOX",))]
        else:
            kind, folder = "mark_read", "ARCHIVE"
            expected_labels = {"UNREAD"}
            provider.labels["target"] = set(expected_labels)
            expected_writes = [("unlabel_message", "target", ("UNREAD",))]

        if external_star:
            expected_labels.add("STARRED")
            original = provider.dispatch

            async def dispatch(path, payload):
                answer = await original(path, payload)
                if urlsplit(path).path.split("/")[-2] == "unlabel_message":
                    provider.labels["target"].add("STARRED")
                return answer

            monkeypatch.setattr(connectors, "_post", dispatch)

        async def no_delay(_seconds):
            pass

        monkeypatch.setattr(connectors, "sleep", no_delay)
        async with client() as browser:
            if entry_point == "bulk":
                response = await browser.post(f"{MAIL}/messages/actions", json={"kind": kind, "message_ids": [target]})
                assert response.status_code == 200
                detail, = response.json()["results"]
                assert detail["status"] == "partial" and detail["action_id"] is None
            else:
                response = await browser.post(f"{MAIL}/messages/{target}/actions", json={"kind": kind})
                assert response.status_code == 409
                detail = response.json()["detail"]
                assert detail["code"] == "provider_partial"
                assert ("nicht verschoben" in detail["message"]) == (not provider_changed)
            assert detail["folder"] == folder
            assert detail.get("reconciled", False) == (not provider_changed)
            assert provider.labels["target"] == expected_labels
            assert provider.writes == expected_writes
            assert await listed(browser, folder) == {target}
            assert await mail_action.latest_open(target) is None
            state = await mail_sync_state.get_state(provider.account.id)
            evidence = ("confirmed" if provider_changed else "ready") if external_star else "unchanged"
            assert state.write_evidence()[2] == evidence

    asyncio.run(run())


@pytest.mark.parametrize("denial", ["explicit", "unchanged"])
def test_gmail_pause_reconciles_folder_without_reporting_a_provider_change(pg_db, monkeypatch, denial):
    async def run():
        provider = StudioMailbox()
        provider.labels["target"].add("UNREAD")
        ids = await provider.connect(monkeypatch, provider="gmail")
        target = ids["target"]

        async def no_delay(_seconds):
            pass

        monkeypatch.setattr(connectors, "sleep", no_delay)
        provider.reject = {"content": [{"type": "text", "text": "Insufficient authentication scopes." if denial == "explicit" else "{}"}]}
        async with client() as browser:
            path = f"{MAIL}/messages/{target}/actions"
            if denial == "unchanged":
                first = await browser.post(path, json={"kind": "mark_read"})
                assert first.status_code == 502
            provider.labels["target"] = {"UNREAD", "STARRED"}
            paused = await browser.post(path, json={"kind": "mark_read"})
            assert paused.status_code == 409
            detail = paused.json()["detail"]
            assert detail["code"] == "provider_permission_missing"
            assert detail["folder"] == "ARCHIVE" and detail["reconciled"] is True
            assert "nicht verschoben" in detail["message"]
            assert provider.labels["target"] == {"UNREAD", "STARRED"}
            assert await listed(browser, "ARCHIVE") == {target}
            assert await mail_action.latest_open(target) is None

    asyncio.run(run())


def test_gmail_undo_retry_finishes_partial_trash_before_consuming_token(pg_db, monkeypatch):
    async def run():
        provider = StudioMailbox()
        provider.labels["target"].update({"UNREAD", "STARRED"})
        ids = await provider.connect(monkeypatch, provider="gmail")
        target = ids["target"]
        action_path = f"{MAIL}/messages/{target}/actions"
        undo_path = f"{MAIL}/actions/undo"
        async with client() as browser:
            trashed = await browser.post(action_path, json={"kind": "trash"})
            assert trashed.status_code == 200
            restored = await browser.post(action_path, json={"kind": "restore"})
            assert restored.status_code == 200
            token = restored.json()["action_id"]

            provider.reject_tool = "unlabel_message"
            provider.reject = {"isError": True, "content": [{"type": "text", "text": "Synthetic refusal."}]}
            writes = len(provider.writes)
            incomplete = await browser.post(undo_path, json={"action_ids": [token]})
            assert incomplete.status_code == 200
            assert incomplete.json()["failed"] == [token]
            assert incomplete.json()["restored"] == []
            assert provider.writes[writes:] == [
                ("label_message", "target", ("TRASH",)), ("unlabel_message", "target", ("INBOX",))]
            assert provider.labels["target"] == {"TRASH", "INBOX", "UNREAD", "STARRED"}
            assert (await mail_action.latest_open(target)).id == token

            provider.reject = None
            writes = len(provider.writes)
            retry = await browser.post(undo_path, json={"action_ids": [token]})
            assert retry.status_code == 200
            assert retry.json()["restored"] == [token]
            assert provider.writes[writes:] == [("unlabel_message", "target", ("INBOX",))]
            assert provider.labels["target"] == {"TRASH", "UNREAD", "STARRED"}
            indexed = await mail_message.get_message(target)
            assert indexed.folder == "TRASH"
            assert set(json.loads(indexed.labels_json)) == provider.labels["target"]
            assert await listed(browser, "INBOX") == {ids["sibling"]}
            record, = await mail_action.get_many([token])
            assert record.undone_at is not None

    asyncio.run(run())


def test_gmail_undo_restore_reconciles_live_spam_without_dispatch(pg_db, monkeypatch):
    async def run():
        provider = StudioMailbox()
        provider.labels["target"].add("UNREAD")
        ids = await provider.connect(monkeypatch, provider="gmail")
        target = ids["target"]
        path = f"{MAIL}/messages/{target}/actions"
        async with client() as browser:
            assert (await browser.post(path, json={"kind": "trash"})).status_code == 200
            restored = await browser.post(path, json={"kind": "restore"})
            assert restored.status_code == 200
            token = restored.json()["action_id"]

            provider.labels["target"] = {"SPAM", "UNREAD", "STARRED"}
            writes = list(provider.writes)
            undo = await browser.post(f"{MAIL}/actions/undo", json={"action_ids": [token]})
            assert undo.status_code == 200
            assert undo.json()["restored"] == []
            assert undo.json()["failed"] == [token]
            assert provider.writes == writes
            assert provider.labels["target"] == {"SPAM", "UNREAD", "STARRED"}
            assert await mail_message.get_message(target) is None
            actual = await mail_message.get_message(target, owner_view=True)
            assert actual.folder == "SPAM" and actual.is_flagged and not actual.is_read
            assert await listed(browser, "INBOX") == {ids["sibling"]}
            assert (await mail_action.latest_open(target)).id == token

            provider.labels["target"] = {"INBOX", "UNREAD", "STARRED"}
            retry = await browser.post(f"{MAIL}/actions/undo", json={"action_ids": [token]})
            assert retry.json()["restored"] == [token]
            assert provider.labels["target"] == {"TRASH", "UNREAD", "STARRED"}

    asyncio.run(run())


@pytest.mark.parametrize("kind", ["mark_read", "mark_unread"])
def test_gmail_mixed_read_undo_leaves_later_changes_on_original_noops(pg_db, monkeypatch, kind):
    async def run():
        provider = StudioMailbox()
        if kind == "mark_read":
            provider.labels["target"].add("UNREAD")
        else:
            provider.labels["sibling"].add("UNREAD")
        ids = await provider.connect(monkeypatch, provider="gmail")
        target, sibling = ids["target"], ids["sibling"]
        expected = {"INBOX", "UNREAD"} if kind == "mark_read" else {"INBOX"}

        async with client() as browser:
            bulk = await browser.post(f"{MAIL}/messages/actions", json={"kind": kind, "message_ids": [target, sibling]})
            assert bulk.status_code == 200
            changed, already_satisfied = bulk.json()["results"]
            assert changed["status"] == already_satisfied["status"] == "done"
            tokens = [changed["action_id"], already_satisfied["action_id"]]
            assert all(tokens)
            provider.labels["sibling"] = expected | {"STARRED"}
            writes = len(provider.writes)

            undo = await browser.post(f"{MAIL}/actions/undo", json={"action_ids": tokens})
            assert undo.status_code == 200
            assert set(undo.json()["restored"]) == set(tokens)
            assert undo.json()["failed"] == []
            tool = "label_message" if kind == "mark_read" else "unlabel_message"
            assert provider.writes[writes:] == [(tool, "target", ("UNREAD",))]
            assert provider.labels["target"] == expected
            assert provider.labels["sibling"] == expected | {"STARRED"}
            actual = await mail_message.get_message(sibling)
            assert actual.is_read == ("UNREAD" not in expected) and actual.is_flagged
            assert await mail_action.latest_open(sibling) is None

    asyncio.run(run())


@pytest.mark.parametrize("saved_is_read", [False, True], ids=["restore-unread", "restore-read"])
def test_gmail_undo_uses_live_read_flag_and_releases_an_unconfirmed_token(pg_db, monkeypatch, saved_is_read):
    async def run():
        provider = StudioMailbox()
        if not saved_is_read:
            provider.labels["target"].add("UNREAD")
        ids = await provider.connect(monkeypatch, provider="gmail")
        target = ids["target"]

        async def no_delay(_seconds):
            pass

        monkeypatch.setattr(connectors, "sleep", no_delay)
        async with client() as browser:
            action = "mark_unread" if saved_is_read else "mark_read"
            changed = await browser.post(f"{MAIL}/messages/{target}/actions", json={"kind": action})
            assert changed.status_code == 200
            token = changed.json()["action_id"]
            changed_labels = set(provider.labels["target"])
            stale_labels = ["INBOX"] if saved_is_read else ["INBOX", "UNREAD"]
            await mail_message.set_state(target, is_read=saved_is_read, labels_json=json.dumps(stale_labels))

            provider.reject = {"content": [{"type": "text", "text": "{}"}]}
            undo = await browser.post(f"{MAIL}/actions/undo", json={"action_ids": [token]})
            assert undo.status_code == 200
            assert undo.json()["restored"] == []
            assert undo.json()["failed"] == [token]
            assert (await mail_action.latest_open(target)).id == token
            assert provider.labels["target"] == changed_labels

            provider.reject = None
            undo = await browser.post(f"{MAIL}/actions/undo", json={"action_ids": [token]})
            assert undo.json()["restored"] == [token]
            tool = "unlabel_message" if saved_is_read else "label_message"
            assert provider.writes[-2:] == [(tool, "target", ("UNREAD",))] * 2
            assert provider.labels["target"] == set(stale_labels)
            assert (await mail_message.get_message(target)).is_read == saved_is_read

    asyncio.run(run())


@pytest.mark.parametrize("entry_point", ["single", "bulk"])
@pytest.mark.parametrize("live_folder", ["SPAM", "TRASH"])
def test_gmail_trash_reconciles_a_disallowed_live_source_without_writing(pg_db, monkeypatch, live_folder, entry_point):
    async def run():
        provider = StudioMailbox()
        ids = await provider.connect(monkeypatch, provider="gmail")
        target = ids["target"]
        labels = {live_folder, "UNREAD"}
        provider.labels["target"] = set(labels)
        async with client() as browser:
            if entry_point == "bulk":
                result = await browser.post(f"{MAIL}/messages/actions", json={"kind": "trash", "message_ids": [target]})
                assert result.status_code == 200
                detail, = result.json()["results"]
                assert detail["status"] == "partial" and detail["action_id"] is None
            else:
                result = await browser.post(f"{MAIL}/messages/{target}/actions", json={"kind": "trash"})
                assert result.status_code == 409
                detail = result.json()["detail"]
                assert detail["code"] == "provider_partial"
                assert "nicht verschoben" in detail["message"]
            assert detail["folder"] == live_folder and detail["reconciled"] is True
            assert not provider.writes
            assert provider.labels["target"] == labels
            actual = await mail_message.get_message(target, owner_view=True)
            assert actual.folder == live_folder
            assert set(json.loads(actual.labels_json)) == labels
            assert await listed(browser, "INBOX") == {ids["sibling"]}
            assert await mail_action.latest_open(target) is None

    asyncio.run(run())


def test_gmail_archive_reconciles_a_conflicting_trash_destination_without_undo(pg_db, monkeypatch):
    async def run():
        provider = StudioMailbox()
        ids = await provider.connect(monkeypatch, provider="gmail")
        provider.labels["target"] = {"TRASH", "UNREAD"}
        provider.reject = {"content": [{"type": "text", "text": "{}"}]}
        async with client() as browser:
            target = ids["target"]
            result = await browser.post(f"{MAIL}/messages/{target}/actions", json={"kind": "archive"})
            assert result.status_code == 409
            assert result.json()["detail"]["code"] == "provider_partial"
            assert result.json()["detail"]["folder"] == "TRASH"
            assert await listed(browser, "TRASH") == {target}
            assert await mail_action.latest_open(target) is None
            state = await mail_sync_state.get_state(provider.account.id)
            assert state.write_evidence()[2] == "ready"
    asyncio.run(run())


@pytest.mark.parametrize("failure", ["timeout", "http-500"])
@pytest.mark.parametrize("first_step_changed", [True, False], ids=["trash-applied", "restore-inbox-already-set"])
def test_gmail_reads_current_state_after_the_second_write_fails(pg_db, monkeypatch, failure, first_step_changed):
    async def run():
        provider = StudioMailbox()
        ids = await provider.connect(monkeypatch, provider="gmail")
        target = ids["target"]
        kind, added, removed = ("trash", "TRASH", "INBOX") if first_step_changed else ("restore", "INBOX", "TRASH")
        if not first_step_changed:
            provider.labels["target"] = {"INBOX", "TRASH"}
            await mail_message.set_state(target, folder="ARCHIVE", labels_json="[]")
        original = provider.dispatch

        async def dispatch(path, payload):
            tool = urlsplit(path).path.split("/")[-2]
            if tool == "unlabel_message":
                provider.writes.append((tool, "target", tuple(payload["arguments"]["labelIds"])))
                provider.labels["target"].add("STARRED")
                request = httpx.Request("POST", "https://connector.example.test")
                if failure == "timeout":
                    raise httpx.ReadTimeout("synthetic timeout", request=request)
                raise httpx.HTTPStatusError("synthetic error", request=request,
                    response=httpx.Response(500, request=request))
            return await original(path, payload)

        monkeypatch.setattr(connectors, "_post", dispatch)
        async with client() as browser:
            result = await browser.post(f"{MAIL}/messages/{target}/actions", json={"kind": kind})
            assert result.status_code == 409
            assert result.json()["detail"]["folder"] == "TRASH"
            assert result.json()["detail"]["code"] == "provider_partial"
            assert result.json()["detail"].get("reconciled", False) == (not first_step_changed)
            assert await listed(browser, "TRASH") == {target}
            assert (await mail_message.get_message(target)).is_flagged
            assert await mail_action.latest_open(target) is None
            assert [(tool, labels) for tool, _, labels in provider.writes] == [
                ("label_message", (added,)), ("unlabel_message", (removed,))]
    asyncio.run(run())


def test_gmail_rechecks_the_live_binding_before_the_second_trash_write(pg_db, monkeypatch):
    async def run():
        provider = StudioMailbox()
        ids = await provider.connect(monkeypatch, provider="gmail")
        original = provider.dispatch
        replacement = False

        async def dispatch(path, payload):
            nonlocal replacement
            tool = urlsplit(path).path.split("/")[-2]
            if tool == "get_thread" and payload["arguments"].get("threadId") == "anchor" and replacement:
                return {"content": [{"type": "text", "text": json.dumps({"id": "anchor", "messages": []})}]}
            result = await original(path, payload)
            if tool == "get_thread" and payload["arguments"].get("threadId") == "mixed" and "TRASH" in provider.labels["target"]:
                replacement = True
            return result

        monkeypatch.setattr(connectors, "_post", dispatch)
        async with client() as browser:
            target = ids["target"]
            result = await browser.post(f"{MAIL}/messages/{target}/actions", json={"kind": "trash"})
            assert replacement
            assert provider.writes == [("label_message", "target", ("TRASH",))]
            assert result.status_code == 502
            assert not (await mail_sync_state.get_state(provider.account.id)).connector_verified
            assert await mail_action.latest_open(target) is None
    asyncio.run(run())


@pytest.mark.parametrize(("indexed_folder", "live_folder"), [("ARCHIVE", "TRASH"), ("TRASH", "ARCHIVE")])
def test_gmail_restore_plans_from_the_live_source_and_undo_restores_it(pg_db, monkeypatch, indexed_folder, live_folder):
    async def run():
        provider = StudioMailbox()
        ids = await provider.connect(monkeypatch, provider="gmail")
        target = ids["target"]
        indexed_labels = ["TRASH"] if indexed_folder == "TRASH" else []
        await mail_message.set_state(target, folder=indexed_folder, is_read=False, labels_json=json.dumps(indexed_labels))

        original_labels = {"STARRED", "Label_synthetic"}
        if live_folder == "TRASH":
            original_labels.update({"TRASH", "UNREAD"})
        provider.labels["target"] = set(original_labels)
        async with client() as browser:
            restored = await browser.post(f"{MAIL}/messages/{target}/actions", json={"kind": "restore"})
            assert restored.status_code == 200
            writes = [("label_message", "target", ("INBOX",))]
            if live_folder == "TRASH":
                writes.append(("unlabel_message", "target", ("TRASH",)))
            assert provider.writes == writes
            assert provider.labels["target"] == (original_labels - {"TRASH"}) | {"INBOX"}
            assert restored.json()["message"]["is_read"] == ("UNREAD" not in original_labels)
            assert await listed(browser, "INBOX") == {target, ids["sibling"]}

            token = restored.json()["action_id"]
            record = await mail_action.latest_open(target)
            assert record.id == token
            previous = json.loads(record.previous_json)
            assert previous["folder"] == live_folder
            assert set(json.loads(previous["labels_json"])) == original_labels
            undo = await browser.post(f"{MAIL}/actions/undo", json={"action_ids": [token]})
            assert undo.json()["restored"] == [token]
            assert provider.labels["target"] == original_labels
            assert await listed(browser, live_folder) == {target}

    asyncio.run(run())


@pytest.mark.parametrize("already_restored", [False, True], ids=["stale-inbox", "already-in-inbox"])
def test_gmail_archive_undo_plans_from_the_saved_action_and_live_folder(pg_db, monkeypatch, already_restored):
    async def run():
        provider = StudioMailbox()
        provider.labels["target"].add("UNREAD")
        ids = await provider.connect(monkeypatch, provider="gmail")
        target = ids["target"]

        async with client() as browser:
            archive = await browser.post(f"{MAIL}/messages/{target}/actions", json={"kind": "archive"})
            assert archive.status_code == 200
            token = archive.json()["action_id"]
            assert provider.labels["target"] == {"UNREAD"}

            # Another client changed read state and stars. The folder delivery can lag either way.
            provider.labels["target"] = {"STARRED", "Label_synthetic"}
            if already_restored:
                provider.labels["target"].add("INBOX")
            else:
                await mail_message.set_state(target, folder="INBOX", labels_json='["INBOX", "UNREAD"]')
            writes = len(provider.writes)

            undo = await browser.post(f"{MAIL}/actions/undo", json={"action_ids": [token]})
            assert undo.status_code == 200
            assert undo.json()["restored"] == [token]
            assert undo.json()["failed"] == []
            expected_writes = [] if already_restored else [("label_message", "target", ("INBOX",))]
            assert provider.writes[writes:] == expected_writes
            assert provider.labels["target"] == {"INBOX", "STARRED", "Label_synthetic"}
            actual = await mail_message.get_message(target)
            assert actual.folder == "INBOX" and actual.is_read and actual.is_flagged
            assert set(json.loads(actual.labels_json)) == provider.labels["target"]
            assert await listed(browser, "INBOX") == set(ids.values())
            assert await mail_action.latest_open(target) is None

    asyncio.run(run())


@pytest.mark.parametrize("stale_index", [False, True])
def test_gmail_trash_undo_restores_the_observed_archive_source(pg_db, monkeypatch, stale_index):
    async def run():
        provider = StudioMailbox()
        provider.labels["target"].add("UNREAD")
        ids = await provider.connect(monkeypatch, provider="gmail")
        provider.labels["target"].discard("INBOX")
        async with client() as browser:
            target = ids["target"]
            result = await browser.post(f"{MAIL}/messages/{target}/actions", json={"kind": "trash"})
            assert result.status_code == 200
            token = result.json()["action_id"]
            record, = await mail_action.get_many([token])
            prior = json.loads(record.previous_json)
            assert prior["folder"] == "ARCHIVE"
            assert json.loads(prior["labels_json"]) == ["UNREAD"]
            assert not prior["is_read"]
            if stale_index:
                await mail_message.set_state(target, folder="ARCHIVE", labels_json='["UNREAD"]')
            writes = len(provider.writes)
            undo = await browser.post(f"{MAIL}/actions/undo", json={"action_ids": [token]})
            assert undo.json()["restored"] == [token]
            assert provider.writes[writes:] == [("unlabel_message", "target", ("TRASH",))]
            assert provider.labels["target"] == {"UNREAD"}
            assert await listed(browser, "ARCHIVE") == {target}
            assert await listed(browser, "INBOX") == {ids["sibling"]}
    asyncio.run(run())


@pytest.mark.parametrize("entry_point", ["single", "bulk"])
def test_gmail_forward_trash_retries_only_the_missing_inbox_removal(pg_db, monkeypatch, entry_point):
    async def run():
        provider = StudioMailbox()
        provider.labels["target"].update({"UNREAD", "STARRED", "Label_synthetic"})
        ids = await provider.connect(monkeypatch, provider="gmail")
        target = ids["target"]
        async with client() as browser:
            async def trash():
                if entry_point == "bulk":
                    answer = await browser.post(f"{MAIL}/messages/actions", json={"kind": "trash", "message_ids": [target]})
                    return answer, answer.json()["results"][0]
                answer = await browser.post(f"{MAIL}/messages/{target}/actions", json={"kind": "trash"})
                return answer, answer.json()

            provider.reject_tool = "unlabel_message"
            provider.reject = {"isError": True, "content": [{"type": "text", "text": "Synthetic refusal."}]}
            response, result = await trash()
            assert response.status_code == (409 if entry_point == "single" else 200)
            assert not result.get("action_id")
            assert (await mail_message.get_message(target)).folder == "TRASH"
            assert provider.labels["target"] == {"TRASH", "INBOX", "UNREAD", "STARRED", "Label_synthetic"}

            writes = len(provider.writes)
            _, unconfirmed = await trash()
            assert provider.writes[writes:] == [("unlabel_message", "target", ("INBOX",))]
            assert not unconfirmed.get("action_id")
            assert await mail_action.latest_open(target) is None

            provider.reject = None
            writes = len(provider.writes)
            response, result = await trash()
            assert response.status_code == 200
            assert provider.writes[writes:] == [("unlabel_message", "target", ("INBOX",))]
            assert provider.labels["target"] == {"TRASH", "UNREAD", "STARRED", "Label_synthetic"}
            assert await listed(browser, "INBOX") == {ids["sibling"]}
            undo = await browser.post(f"{MAIL}/actions/undo", json={"action_ids": [result["action_id"]]})
            assert undo.json()["restored"] == [result["action_id"]]
            assert provider.labels["target"] == {"INBOX", "UNREAD", "STARRED", "Label_synthetic"}
            assert await listed(browser, "INBOX") == set(ids.values())

    asyncio.run(run())


@pytest.mark.parametrize(("kind", "initial", "external"), [
    ("archive", {"INBOX"}, {"TRASH"}),
    ("trash", {"INBOX"}, set()),
    ("restore", {"TRASH"}, set()),
    ("trash", {"INBOX"}, {"TRASH", "SPAM"}),
    pytest.param("trash", set(), {"TRASH", "INBOX"}, id="archive-undo-with-external-restore"),
])
def test_gmail_undo_leaves_a_third_party_folder_move_alone(pg_db, monkeypatch, kind, initial, external):
    async def run():
        provider = StudioMailbox()
        ids = await provider.connect(monkeypatch, provider="gmail")
        target = ids["target"]
        provider.labels["target"] = set(initial)
        source = connectors.observed_folder(initial)
        if source != "INBOX":
            await mail_message.set_state(target, folder=source, labels_json=json.dumps(sorted(initial)))
        async with client() as browser:
            changed = await browser.post(f"{MAIL}/messages/{target}/actions", json={"kind": kind})
            assert changed.status_code == 200
            token = changed.json()["action_id"]
            recorded, = await mail_action.get_many([token])
            assert json.loads(recorded.previous_json)["folder"] == source
            observed = external | {"STARRED", "UNREAD", "Label_synthetic"}
            provider.labels["target"] = set(observed)
            writes = list(provider.writes)

            undo = await browser.post(f"{MAIL}/actions/undo", json={"action_ids": [token]})
            assert undo.status_code == 200
            assert undo.json()["failed"] == [token] and undo.json()["restored"] == []
            assert provider.labels["target"] == observed and provider.writes == writes
            indexed = await mail_message.get_message(target)
            assert indexed.folder == connectors.observed_folder(observed)
            assert set(json.loads(indexed.labels_json)) == observed
            assert (await mail_action.latest_open(target)).id == token

    asyncio.run(run())


@pytest.mark.parametrize("outcome", ["reconciled", "partial"])
@pytest.mark.parametrize("permission_missing", [False, True])
def test_gmail_action_outcome_is_kept_in_chat_and_rule_history(pg_db, monkeypatch, outcome, permission_missing):
    from api.mail import actions, proposals, rules
    from db.accessors import chat_context, chat_settings, mail_rule

    async def run():
        provider = StudioMailbox()
        ids = await provider.connect(monkeypatch, provider="gmail")
        target = ids["target"]
        code = "provider_permission_missing" if permission_missing else None

        async def incomplete(message_id, kind):
            assert (message_id, kind) == (target, "archive")
            raise actions.ActionPartialError("ARCHIVE", code, reconciled=outcome == "reconciled")

        monkeypatch.setattr(actions, "apply_action", incomplete)
        await chat_settings.update(1, [provider.account.id])
        conversation, context, _ = await chat_context.resolve(
            conversation_id=None, title="Synthetic", model=None, revision_id=None,
            account_id=provider.account.id, app_prompt_version="test")
        card = await proposals.create_proposal(conversation.id, proposals.Proposal(
            kind="archive", reason="Synthetic", items=[
                proposals.ProposalItem(id=target, kind="mail", title="Synthetic", subtitle=""),
            ]), context_id=context.id)
        confirmed = await proposals.confirm(card.id, selected_ids=[target])
        assert confirmed.proposal_status == "failed"
        chat = proposals.proposal_view(confirmed).result
        assert chat.done == 0 and chat.undo_action_ids == []
        assert [problem.model_dump() for problem in chat.failed] == [
            {"id": target, "code": code or "action_failed", "outcome": outcome},
        ]

        rule = await mail_rule.create(name="Archive", archive=True)
        run = await rules.execute_rule_run(rule.id, rule.version, target)
        async with client() as browser:
            history = await browser.get(f"{MAIL}/rules/{rule.id}/runs")
            assert history.status_code == 200
            row, = history.json()
            assert row["status"] == run.status == "done"
            assert json.loads(row["provider_results_json"]) == {
                "archive": outcome + ("_permission" if permission_missing else ""),
            }
        assert not provider.writes

    asyncio.run(run())


@pytest.mark.parametrize("kind,stage", [
    ("trash", "proof"), ("trash", "second_write"), ("restore", "second_write"),
    ("trash", "readback"), ("trash", "write_503"),
])
def test_gmail_throttling_preserves_confirmed_state_and_only_offers_safe_retry(pg_db, monkeypatch, caplog, kind, stage):
    from api.mail import connector_throttle

    async def run():
        provider = StudioMailbox()
        ids = await provider.connect(monkeypatch, provider="gmail")
        target = ids["target"]
        if kind == "restore":
            provider.labels["target"] = {"TRASH"}
            await mail_message.set_state(target, folder="TRASH", labels_json='["TRASH"]')
        initial_folder = "TRASH" if kind == "restore" else "INBOX"
        throttle = True
        monotonic = connector_throttle.monotonic

        async def dispatch(path, payload):
            tool = urlsplit(path).path.split("/")[-2]
            limited = ((stage == "proof" and tool == "get_thread")
                       or (stage == "second_write" and tool == "unlabel_message")
                       or (stage == "readback" and tool == "get_thread" and provider.writes))
            if throttle and limited:
                httpx.Response(429, headers={"Retry-After": "60"},
                               request=httpx.Request("POST", "https://example.test")).raise_for_status()
            result = await provider.dispatch(path, payload)
            if stage == "write_503" and tool == "label_message":
                httpx.Response(503, request=httpx.Request("POST", "https://example.test")).raise_for_status()
            return result

        monkeypatch.setattr(connectors, "_post", dispatch)
        async with client() as browser:
            response = await browser.post(f"{MAIL}/messages/{target}/actions", json={"kind": kind})
            assert response.json()["detail"]["code"] == "provider_rate_limited"
            assert await mail_action.latest_open(target) is None
            row = await mail_message.get_message(target)
            assert row is not None
            if stage == "second_write":
                assert response.status_code == 409
                assert response.json()["detail"]["retryable"] is True
                assert row.folder == "TRASH"
                assert set(json.loads(row.labels_json)) == provider.labels["target"] == {"INBOX", "TRASH"}
            else:
                assert response.status_code == 429
                assert response.json()["detail"]["retryable"] is (stage == "proof")
                assert row.folder == initial_folder
            assert len(provider.writes) == (0 if stage == "proof" else 1)
            assert f"Mail action failed action={kind} provider=connector code=provider_rate_limited" in caplog.text

            if stage == "second_write":
                throttle = False
                monkeypatch.setattr(connector_throttle, "monotonic", lambda: monotonic() + 61)
                retry = await browser.post(f"{MAIL}/messages/{target}/actions", json={"kind": kind})
                assert retry.status_code == 200
                assert len(provider.writes) == 2
                tool, _, changes = provider.writes[-1]
                assert tool == "unlabel_message" and changes == (initial_folder,)
                action = await mail_action.latest_open(target)
                assert action is not None and json.loads(action.previous_json)["folder"] == initial_folder
                destination = "TRASH" if kind == "trash" else "INBOX"
                row = await mail_message.get_message(target)
                assert row is not None and row.folder == destination
                assert provider.labels["target"] == {destination}

            if stage == "proof":
                bulk = await browser.post(f"{MAIL}/messages/actions",
                    json={"kind": "trash", "message_ids": [target, ids["sibling"]]})
                assert bulk.status_code == 200
                assert all(item["status"] == "failed" and item["retryable"]
                           and item["error_code"] == "provider_rate_limited" for item in bulk.json()["results"])

    asyncio.run(run())


def test_gmail_uses_live_labels_to_skip_a_redundant_write_and_point_read(pg_db, monkeypatch):
    async def run():
        provider = StudioMailbox()
        ids = await provider.connect(monkeypatch, provider="gmail")
        calls = []

        async def dispatch(path, payload):
            tool = urlsplit(path).path.split("/")[-2]
            calls.append(tool)
            response = await provider.dispatch(path, payload)
            if tool == "label_message":
                provider.labels["target"].discard("INBOX")
            return response

        monkeypatch.setattr(connectors, "_post", dispatch)
        async with client() as browser:
            response = await browser.post(f"{MAIL}/messages/{ids['target']}/actions", json={"kind": "trash"})
        assert response.status_code == 200
        assert calls == ["get_thread", "get_thread", "label_message", "get_thread"]
        assert provider.labels["target"] == {"TRASH"}

    asyncio.run(run())


@pytest.mark.parametrize("gone", [False, True], ids=["archived", "verified-404"])
def test_sync_rechecks_old_gmail_inbox_message_after_ambiguous_archive(pg_db, monkeypatch, gone):
    from api.mail import connector_throttle

    async def run():
        provider = StudioMailbox()
        provider.date = (datetime.now(UTC) - timedelta(days=21)).isoformat()
        ids = await provider.connect(monkeypatch, provider="gmail")
        target = ids["target"]
        monotonic = connector_throttle.monotonic
        omit_target = True
        point_reads = []

        async def dispatch(path, payload):
            tool = urlsplit(path).path.split("/")[-2]
            args = payload["arguments"]
            if tool == "search_threads":
                return {"content": [{"type": "text", "text": '{"threads": []}'}]}
            response = await provider.dispatch(path, payload)
            if tool == "unlabel_message":
                provider.labels["target"].add("STARRED")
                httpx.Response(503, request=httpx.Request("POST", "https://example.test")).raise_for_status()
            if tool == "get_thread" and args.get("threadId") == "mixed" and provider.writes:
                point_reads.append(args.get("messageFormat"))
                if gone and not omit_target:
                    httpx.Response(404, request=httpx.Request("POST", "https://example.test")).raise_for_status()
                if omit_target:
                    content = json.loads(response["content"][0]["text"])
                    content["messages"] = [row for row in content["messages"] if row["id"] != "target"]
                    response["content"][0]["text"] = json.dumps(content)
            return response

        monkeypatch.setattr(connectors, "_post", dispatch)
        async with client() as browser:
            result = await browser.post(f"{MAIL}/messages/{target}/actions", json={"kind": "archive"})
            assert result.status_code == 429
            assert result.json()["detail"]["retryable"] is False
            assert await listed(browser, "INBOX") == {target, ids["sibling"]}
            assert await mail_action.latest_open(target) is None

            monkeypatch.setattr(connector_throttle, "monotonic", lambda: monotonic() + 2)
            assert (await sync.sync_account(provider.account.id)).status == "ok"
            assert point_reads == ["MINIMAL"]
            assert await listed(browser, "INBOX") == {target, ids["sibling"]}

            omit_target = False
            assert (await sync.sync_account(provider.account.id)).status == "ok"
            assert point_reads == ["MINIMAL", "MINIMAL"]
            assert await listed(browser, "INBOX") == {ids["sibling"]}
            assert await listed(browser, "ARCHIVE") == {target}
            row = await mail_message.get_message(target)
            assert row is not None and row.is_flagged is not gone
            assert json.loads(row.labels_json) == ([] if gone else ["STARRED"])
            assert await mail_action.latest_open(target) is None

            assert (await sync.sync_account(provider.account.id)).status == "ok"
            assert point_reads == ["MINIMAL", "MINIMAL"]
            assert provider.writes == [("unlabel_message", "target", ("INBOX",))]

    asyncio.run(run())


@pytest.mark.parametrize("failure", ["read_403", "read_timeout"])
def test_retry_verification_failure_does_not_pause_or_queue_gmail_write(pg_db, monkeypatch, failure):
    from db.accessors import mail_job
    from api.mail import connector_throttle

    async def run():
        provider = StudioMailbox()
        ids = await provider.connect(monkeypatch, provider="gmail")
        target = ids["target"]
        limited = False
        mutation_attempts = 0

        async def dispatch(path, payload):
            nonlocal limited, mutation_attempts
            tool = urlsplit(path).path.split("/")[-2]
            if tool == "unlabel_message":
                mutation_attempts += 1
                limited = True
                httpx.Response(429, request=httpx.Request("POST", "https://example.test")).raise_for_status()
            if limited and tool == "get_thread":
                request = httpx.Request("POST", "https://example.test")
                if failure == "read_timeout":
                    raise httpx.ReadTimeout("synthetic verification timeout", request=request)
                httpx.Response(403, request=request).raise_for_status()
            return await provider.dispatch(path, payload)

        async def no_delay(_seconds):
            pass

        monkeypatch.setattr(connector_throttle, "sleep", no_delay)
        monkeypatch.setattr(connectors, "_post", dispatch)
        async with client() as browser:
            denied = await browser.post(f"{MAIL}/messages/{target}/actions", json={"kind": "archive"})
            assert denied.status_code == 502
            assert denied.json()["detail"]["code"] == "provider_failed"
            assert await listed(browser, "INBOX") == {target, ids["sibling"]}
            assert await mail_action.latest_open(target) is None
            assert mutation_attempts == 1 and not provider.writes
            assert await mail_job.connector_label_checks(provider.account.id) == []
            state = await mail_sync_state.get_state(provider.account.id)
            assert state.write_evidence()[2] == "ready"
            monkeypatch.setattr(connectors, "_post", provider.dispatch)
            confirmed = await browser.post(f"{MAIL}/messages/{target}/actions", json={"kind": "archive"})
            assert confirmed.status_code == 200

    asyncio.run(run())


def test_gmail_undo_waits_for_forward_commit_before_claiming_token(pg_db, monkeypatch):
    from contextlib import asynccontextmanager
    from api.mail import connector_throttle

    async def run():
        provider = StudioMailbox()
        ids = await provider.connect(monkeypatch, provider="gmail")
        target = ids["target"]
        commit_waiting, finish_commit, undo_started = asyncio.Event(), asyncio.Event(), asyncio.Event()
        undo_claimed = False
        original_commit = mail_message.commit_trash_move
        original_claim = mail_action.mark_undone
        original_gate = connector_throttle.action

        async def commit(message, updates, **kwargs):
            if updates["folder"] == "TRASH":
                commit_waiting.set()
                await finish_commit.wait()
            await original_commit(message, updates, **kwargs)

        async def claim(*args):
            nonlocal undo_claimed
            undo_claimed = True
            undo_started.set()
            return await original_claim(*args)

        @asynccontextmanager
        async def gate(account_id):
            if asyncio.current_task().get_name() == "undo":
                undo_started.set()
            async with original_gate(account_id):
                yield

        async with client() as browser:
            url = f"{MAIL}/messages/{target}/actions"
            archived = await browser.post(url, json={"kind": "archive"})
            token = archived.json()["action_id"]
            monkeypatch.setattr(mail_message, "commit_trash_move", commit)
            monkeypatch.setattr(mail_action, "mark_undone", claim)
            monkeypatch.setattr(connector_throttle, "action", gate)
            async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
                moving = tasks.create_task(browser.post(url, json={"kind": "trash"}))
                await commit_waiting.wait()
                undo = tasks.create_task(browser.post(f"{MAIL}/actions/undo", json={"action_ids": [token]}), name="undo")
                await undo_started.wait()
                try:
                    assert not undo_claimed
                    assert not undo.done()
                finally:
                    finish_commit.set()
            assert moving.result().status_code == 200
            assert undo.result().status_code == 200
            assert undo.result().json()["skipped"] == [token]
            assert not undo_claimed
            assert await listed(browser, "TRASH") == {target}
            assert provider.labels["target"] == {"TRASH"}
            assert provider.writes == [
                ("unlabel_message", "target", ("INBOX",)),
                ("label_message", "target", ("TRASH",)),
            ]

    asyncio.run(run())


def test_gmail_undo_reconciles_second_write_503_and_keeps_token_open(pg_db, monkeypatch):
    from api.mail import connector_throttle

    async def run():
        provider = StudioMailbox()
        ids = await provider.connect(monkeypatch, provider="gmail")
        target = ids["target"]
        monotonic = connector_throttle.monotonic
        attempts = []

        async def dispatch(path, payload):
            tool = urlsplit(path).path.split("/")[-2]
            attempts.append(tool)
            if tool == "unlabel_message":
                httpx.Response(503, headers={"Retry-After": "60"},
                               request=httpx.Request("POST", "https://example.test")).raise_for_status()
            return await provider.dispatch(path, payload)

        async with client() as browser:
            trashed = await browser.post(f"{MAIL}/messages/{target}/actions", json={"kind": "trash"})
            token = trashed.json()["action_id"]
            undo_url = f"{MAIL}/actions/undo"
            body = {"action_ids": [token]}
            monkeypatch.setattr(connectors, "_post", dispatch)
            refused = await browser.post(undo_url, json=body)
            assert refused.status_code == 200
            assert refused.json()["failed"] == [token]
            assert refused.json()["error_code"] == "provider_rate_limited"
            assert refused.json()["unconfirmed"] == [token]
            assert "retryable" not in refused.json()
            row = await mail_message.get_message(target)
            assert row is not None and row.folder == "TRASH"
            assert set(json.loads(row.labels_json)) == provider.labels["target"] == {"INBOX", "TRASH"}
            assert (await mail_action.latest_open(target)).id == token
            calls = list(attempts)

            cooled = await browser.post(undo_url, json=body)
            assert cooled.json()["failed"] == [token]
            assert cooled.json()["error_code"] == "provider_rate_limited"
            assert cooled.json()["retryable"] == [token]
            assert "unconfirmed" not in cooled.json()
            assert attempts == calls
            assert (await mail_action.latest_open(target)).id == token

            monkeypatch.setattr(connector_throttle, "monotonic", lambda: monotonic() + 61)
            monkeypatch.setattr(connectors, "_post", provider.dispatch)
            restored = await browser.post(undo_url, json=body)
            assert restored.json()["restored"] == [token]
            assert await listed(browser, "INBOX") == {target, ids["sibling"]}
            assert provider.labels["target"] == {"INBOX"}
            assert provider.writes[-2:] == [
                ("label_message", "target", ("INBOX",)),
                ("unlabel_message", "target", ("TRASH",)),
            ]
            assert await mail_action.latest_open(target) is None

    asyncio.run(run())


@pytest.mark.parametrize("failure", ["read_timeout", "write_timeout", "write_502", "write_504", "write_close", "missing_labels", "invalid_json"])
def test_sync_repairs_old_archive_when_successful_replay_loses_confirmation(pg_db, monkeypatch, failure):
    from api.mail import connector_throttle

    async def run():
        provider = StudioMailbox()
        provider.date = (datetime.now(UTC) - timedelta(days=21)).isoformat()
        ids = await provider.connect(monkeypatch, provider="gmail")
        target = ids["target"]
        mutation_attempts = 0
        first_write_status = {"write_502": 502, "write_504": 504}.get(failure)
        expected_attempts = 1 if first_write_status or failure == "write_close" else 2
        reading_during_sync = False
        sync_reads = []

        async def no_delay(_seconds):
            pass

        async def dispatch(path, payload):
            nonlocal mutation_attempts
            tool = urlsplit(path).path.split("/")[-2]
            arguments = payload["arguments"]
            request = httpx.Request("POST", "https://example.test")
            if tool == "search_threads":
                return {"content": [{"type": "text", "text": '{"threads": []}'}]}
            if tool == "unlabel_message":
                mutation_attempts += 1
                if first_write_status:
                    await provider.dispatch(path, payload)
                    httpx.Response(first_write_status, request=request).raise_for_status()
                if failure == "write_close":
                    await provider.dispatch(path, payload)
                    raise httpx.CloseError("synthetic transport close", request=request)
                if mutation_attempts == 1:
                    httpx.Response(429, request=request).raise_for_status()
                if failure == "write_timeout":
                    await provider.dispatch(path, payload)
                    raise httpx.ReadTimeout("synthetic write response timeout", request=request)
            if tool == "get_thread" and arguments.get("threadId") == "mixed" and provider.writes:
                if reading_during_sync:
                    sync_reads.append(arguments["messageFormat"])
                elif failure == "read_timeout":
                    raise httpx.ReadTimeout("synthetic timeout", request=request)
                elif failure == "missing_labels":
                    return {"content": [{"type": "text", "text": '{"id":"mixed","messages":[{"id":"target"}]}'}]}
                else:
                    return {"content": [{"type": "text", "text": "synthetic diagnostic"}]}
            return await provider.dispatch(path, payload)

        monkeypatch.setattr(connector_throttle, "sleep", no_delay)
        monkeypatch.setattr(connectors, "sleep", no_delay)
        monkeypatch.setattr(connectors, "_post", dispatch)
        async with client() as browser:
            response = await browser.post(f"{MAIL}/messages/{target}/actions", json={"kind": "archive"})
            assert response.status_code == 502
            assert response.json()["detail"]["code"] == "provider_failed"
            assert await listed(browser, "INBOX") == {target, ids["sibling"]}
            assert await mail_action.latest_open(target) is None
            assert mutation_attempts == expected_attempts
            assert provider.writes == [("unlabel_message", "target", ("INBOX",))]

            reading_during_sync = True
            assert (await sync.sync_account(provider.account.id)).status == "ok"
            assert sync_reads == ["MINIMAL"]
            assert await listed(browser, "ARCHIVE") == {target}
            assert await listed(browser, "INBOX") == {ids["sibling"]}
            assert await mail_action.latest_open(target) is None
            assert (await sync.sync_account(provider.account.id)).status == "ok"
            assert sync_reads == ["MINIMAL"]
            assert mutation_attempts == expected_attempts

    asyncio.run(run())


@pytest.mark.parametrize("failure", ["history", "close_429", "close_503", "identity_mismatch", "delivery_429", "none"])
def test_gmail_history_preserves_new_mail_and_reuses_unaffected_checks(pg_db, monkeypatch, failure):
    from db.accessors import mail_job
    from api.mail import connector_throttle

    async def run():
        provider = StudioMailbox()
        first_date = datetime.now(UTC) - timedelta(days=2)
        provider.date = first_date.isoformat()
        ids = await provider.connect(monkeypatch, provider="gmail")
        state = await mail_sync_state.get_state(provider.account.id)
        binding, _ = connector_mailbox.decode(state.connector_cursor)
        await mail_sync_state.save_state(account_id=provider.account.id, connector_cursor=connector_mailbox.encode(
            binding, "initial:" + json.dumps([str(int(first_date.timestamp())), "older"])))
        now = connector_throttle.monotonic()
        monkeypatch.setattr(connector_throttle, "monotonic", lambda: now)
        network = []
        history_started = False
        if failure in ("none", "delivery_429"):
            await mail_job.queue_connector_label_check(provider.account.id, state.write_evidence()[0], ids["target"], "mixed", "target")
            provider.labels["target"] = {"STARRED"}

        async def dispatch(path, payload):
            nonlocal history_started
            tool = urlsplit(path).path.split("/")[-2]
            arguments = payload["arguments"]
            request = httpx.Request("POST", "https://example.test")
            if tool == "search_threads" and arguments.get("pageToken") == "older":
                network.append("history")
                history_started = True
                if failure == "history":
                    httpx.Response(429, headers={"Retry-After": "60"}, request=request).raise_for_status()
                return {"content": [{"type": "text", "text": '{"threads": []}'}]}
            if tool == "get_thread" and arguments.get("threadId") == "anchor":
                network.append("anchor")
                if history_started and failure.startswith("close_"):
                    httpx.Response(int(failure.removeprefix("close_")), headers={"Retry-After": "60"}, request=request).raise_for_status()
                if history_started and failure == "identity_mismatch":
                    httpx.Response(404, request=request).raise_for_status()
            if tool == "get_thread" and arguments.get("threadId") == "mixed" and arguments["messageFormat"] == "MINIMAL":
                network.append("delivery check")
                if failure == "delivery_429" and network.count("delivery check") == 1:
                    httpx.Response(429, headers={"Retry-After": "60"}, request=request).raise_for_status()
            return await provider.dispatch(path, payload)

        monkeypatch.setattr(connectors, "_post", dispatch)
        async with client() as browser:
            for index in range(1, 2 if failure in ("none", "identity_mismatch") else 3):
                history_started = False
                delivery = f"new-{index}"
                date = first_date + timedelta(hours=index)
                provider.date = date.isoformat()
                provider.labels[delivery] = {"INBOX"}
                result = await sync.sync_account(provider.account.id)
                if failure == "identity_mismatch":
                    assert result.status == "error"
                    assert await listed(browser, "INBOX") == set(ids.values())
                    assert not (await mail_sync_state.get_state(provider.account.id)).connector_verified
                    return
                assert result.status == "ok"
                state = await mail_sync_state.get_state(provider.account.id)
                _, progress = connector_mailbox.decode(state.connector_cursor)
                if failure == "none" or (failure == "delivery_429" and index == 2):
                    assert progress == str(int(date.timestamp()))
                    assert await listed(browser, "ARCHIVE") == {ids["target"]}
                    assert network.count("delivery check") == index
                    assert await mail_job.connector_label_checks(provider.account.id) == []
                else:
                    assert json.loads(progress.removeprefix("initial:")) == [str(int(date.timestamp())), "older"]
                    if failure == "delivery_429":
                        assert ids["target"] in await listed(browser, "INBOX")
                        assert len(await mail_job.connector_label_checks(provider.account.id)) == 1
                        assert network == ["anchor", "anchor", "history", "delivery check"]
                assert state.cursor == str(int(date.timestamp()))
                rows = await mail_message.known_uids(provider.account.id, "INBOX")
                assert rows[delivery] in await listed(browser, "INBOX")
                if failure == "history":
                    assert network[-3:] == ["anchor", "anchor", "history"]
                elif failure.startswith("close_"):
                    assert network[-4:] == ["anchor", "anchor", "history", "anchor"]
                now += 61
            assert network.count("history") == (1 if failure == "none" else 2)

    asyncio.run(run())


@pytest.mark.parametrize(
    "before,after,expected",
    [
        ({"INBOX", "UNREAD"}, {"INBOX"}, ("INBOX", True, False)),
        ({"INBOX"}, {"INBOX", "STARRED"}, ("INBOX", True, True)),
        ({"INBOX"}, set(), ("ARCHIVE", True, False)),
    ],
    ids=["read", "star", "archive"],
)
def test_gmail_history_throttle_preserves_existing_mail_updates(pg_db, monkeypatch, before, after, expected):
    async def run():
        provider = StudioMailbox()
        date = datetime.now(UTC) - timedelta(days=2)
        provider.date = date.isoformat()
        provider.labels = {"target": before}
        ids = await provider.connect(monkeypatch, provider="gmail")
        account_id = provider.account.id
        state = await mail_sync_state.get_state(account_id)
        binding, watermark = connector_mailbox.decode(state.connector_cursor)
        assert watermark == str(int(date.timestamp()))
        progress = "initial:" + json.dumps([watermark, "older"])
        await mail_sync_state.save_state(account_id=account_id, cursor=watermark,
            connector_cursor=connector_mailbox.encode(binding, progress))
        target = await mail_message.get_message(ids["target"])
        assert (target.folder, target.is_read, target.is_flagged) == ("INBOX", "UNREAD" not in before, "STARRED" in before)
        provider.labels["target"] = after
        history_requests = 0

        async def dispatch(path, payload):
            nonlocal history_requests
            if payload["arguments"].get("pageToken") == "older":
                history_requests += 1
                request = httpx.Request("POST", "https://example.test")
                httpx.Response(429, headers={"Retry-After": "60"}, request=request).raise_for_status()
            return await provider.dispatch(path, payload)

        monkeypatch.setattr(connectors, "_post", dispatch)
        result = await sync.sync_account(account_id)
        assert history_requests == 1
        assert result.status == "ok"
        assert result.new_message_ids == []
        target = await mail_message.get_message(ids["target"])
        assert (target.folder, target.is_read, target.is_flagged) == expected
        state = await mail_sync_state.get_state(account_id)
        assert state.cursor == watermark
        assert connector_mailbox.decode(state.connector_cursor) == (binding, progress)
        assert provider.writes == []

    asyncio.run(run())


@pytest.mark.parametrize("probe", ["label_check", "deferred_thread"])
def test_steady_state_probe_throttle_preserves_verified_new_mail(pg_db, monkeypatch, probe):
    from db.accessors import mail_job
    from api.mail import connector_throttle

    async def run():
        provider = StudioMailbox()
        first_date = datetime.now(UTC) - timedelta(days=21)
        provider.date = first_date.isoformat()
        ids = await provider.connect(monkeypatch, provider="gmail")
        state = await mail_sync_state.get_state(provider.account.id)
        assert connector_mailbox.decode(state.connector_cursor)[1].isdecimal()
        if probe == "label_check":
            await mail_job.queue_connector_label_check(provider.account.id, state.write_evidence()[0], ids["target"], "mixed", "target")
            provider.labels["target"] = {"STARRED"}
        else:
            async with mail_sync_state.sync_transaction(provider.account.id, state, verified=True) as (_, current):
                current.connector_deferred_threads = ["deferred"]
        date = first_date + timedelta(hours=1)
        provider.date = date.isoformat()
        provider.labels["new"] = {"INBOX"}
        requests = []
        optional_reads = 0
        now = connector_throttle.monotonic()
        monkeypatch.setattr(connector_throttle, "monotonic", lambda: now)

        async def dispatch(path, payload):
            nonlocal optional_reads
            tool = urlsplit(path).path.split("/")[-2]
            arguments = payload["arguments"]
            requests.append(tool)
            thread, fmt = arguments.get("threadId"), arguments.get("messageFormat")
            if tool == "get_thread" and ((probe == "label_check" and thread == "mixed" and fmt == "MINIMAL")
                                         or (probe == "deferred_thread" and thread == "deferred")):
                optional_reads += 1
                if optional_reads == 1:
                    httpx.Response(429, headers={"Retry-After": "60"},
                                   request=httpx.Request("POST", "https://example.test")).raise_for_status()
                if probe == "deferred_thread":
                    return {"content": [{"type": "text", "text": '{"id":"deferred","messages":[]}'}]}
            return await provider.dispatch(path, payload)

        monkeypatch.setattr(connectors, "_post", dispatch)
        async with client() as browser:
            first = await sync.sync_account(provider.account.id)
            assert first.status == "ok"
            assert len(first.new_message_ids) == 1
            assert await listed(browser, "INBOX") == set(ids.values()) | set(first.new_message_ids)
            state = await mail_sync_state.get_state(provider.account.id)
            assert state.cursor == str(int(date.timestamp()))
            if probe == "label_check":
                assert len(await mail_job.connector_label_checks(provider.account.id)) == 1
            else:
                assert state.connector_deferred_threads == ["deferred"]
            request_count = len(requests)
            assert (await sync.sync_account(provider.account.id)).status == "error"
            assert len(requests) == request_count  # Retry-After still governs the next poll.
            now += 61
            assert (await sync.sync_account(provider.account.id)).status == "ok"
            assert optional_reads == 2
            if probe == "label_check":
                assert await mail_job.connector_label_checks(provider.account.id) == []
                assert await listed(browser, "ARCHIVE") == {ids["target"]}
            else:
                assert not (await mail_sync_state.get_state(provider.account.id)).connector_deferred_threads

    asyncio.run(run())


def test_pending_restore_from_trash_uses_one_point_read_per_poll(pg_db, monkeypatch):
    from db.accessors import mail_job

    async def run():
        provider = StudioMailbox()
        provider.date = (datetime.now(UTC) - timedelta(days=21)).isoformat()
        ids = await provider.connect(monkeypatch, provider="gmail")
        target = ids["target"]
        reading_during_sync = False
        point_reads = 0

        async def dispatch(path, payload):
            nonlocal point_reads
            tool = urlsplit(path).path.split("/")[-2]
            arguments = payload["arguments"]
            request = httpx.Request("POST", "https://example.test")
            if reading_during_sync and tool == "search_threads":
                return {"content": [{"type": "text", "text": '{"threads": []}'}]}
            if reading_during_sync and tool == "get_thread" and arguments.get("threadId") == "mixed":
                assert arguments["messageFormat"] == "MINIMAL"
                point_reads += 1
                if point_reads > 1:
                    httpx.Response(429, headers={"Retry-After": "60"}, request=request).raise_for_status()
            response = await provider.dispatch(path, payload)
            if tool == "label_message" and arguments["labelIds"] == ["INBOX"]:
                provider.labels["target"].discard("TRASH")
                raise httpx.ReadTimeout("synthetic Restore response timeout", request=request)
            return response

        async with client() as browser:
            action_url = f"{MAIL}/messages/{target}/actions"
            trashed = await browser.post(action_url, json={"kind": "trash"})
            assert trashed.status_code == 200
            monkeypatch.setattr(connectors, "_post", dispatch)
            restored = await browser.post(action_url, json={"kind": "restore"})
            assert restored.status_code == 502
            assert provider.labels["target"] == {"INBOX"}
            assert await listed(browser, "TRASH") == {target}
            assert len(await mail_job.connector_label_checks(provider.account.id)) == 1
            write_count = len(provider.writes)

            reading_during_sync = True
            assert (await sync.sync_account(provider.account.id)).status == "ok"
            assert point_reads == 1
            assert await listed(browser, "INBOX") == set(ids.values())
            assert await listed(browser, "TRASH") == set()
            assert await mail_job.connector_label_checks(provider.account.id) == []
            assert len(provider.writes) == write_count
            assert (await mail_action.latest_open(target)).id == trashed.json()["action_id"]

    asyncio.run(run())


@pytest.mark.parametrize("fallback_status", [None, 200, 404], ids=["complete", "incomplete", "full-not-found"])
def test_gmail_pending_and_trash_checks_share_one_thread_read(pg_db, monkeypatch, fallback_status):
    from db.accessors import mail_job

    async def run():
        provider = StudioMailbox()
        provider.date = (datetime.now(UTC) - timedelta(days=21)).isoformat()
        provider.labels["ordinary"] = {"INBOX"}
        ids = await provider.connect(monkeypatch, provider="gmail")
        target, sibling, ordinary = (ids[key] for key in ("target", "sibling", "ordinary"))
        reading_during_sync = False
        formats = []
        missing_labels = fallback_status is not None

        async def dispatch(path, payload):
            tool = urlsplit(path).path.split("/")[-2]
            arguments = payload["arguments"]
            request = httpx.Request("POST", "https://example.test")
            if reading_during_sync and tool == "search_threads":
                return {"content": [{"type": "text", "text": '{"threads": []}'}]}
            if reading_during_sync and tool == "get_thread" and arguments.get("threadId") == "mixed":
                formats.append(arguments["messageFormat"])
                if arguments["messageFormat"] == "FULL_CONTENT" and fallback_status == 404:
                    httpx.Response(404, request=request).raise_for_status()
                if formats.count("MINIMAL") > 1:
                    httpx.Response(429, headers={"Retry-After": "60"}, request=request).raise_for_status()
            response = await provider.dispatch(path, payload)
            if tool == "unlabel_message" and arguments["messageId"] in ("target", "sibling"):
                raise httpx.ReadTimeout("synthetic Archive response timeout", request=request)
            if missing_labels and reading_during_sync and tool == "get_thread" and arguments == {
                "threadId": "mixed", "messageFormat": "MINIMAL",
            }:
                thread = json.loads(response["content"][0]["text"])
                for member in thread["messages"]:
                    if member["id"] in ("sibling", "ordinary"):
                        member.pop("labelIds")
                response["content"][0]["text"] = json.dumps(thread)
            return response

        async with client() as browser:
            trashed = await browser.post(f"{MAIL}/messages/{ordinary}/actions", json={"kind": "trash"})
            assert trashed.status_code == 200
            monkeypatch.setattr(connectors, "_post", dispatch)
            bulk = await browser.post(f"{MAIL}/messages/actions", json={"kind": "archive", "message_ids": [target, sibling]})
            assert bulk.status_code == 200
            assert [item["status"] for item in bulk.json()["results"]] == ["failed", "failed"]
            assert provider.labels["target"] == provider.labels["sibling"] == set()
            assert await listed(browser, "INBOX") == {target, sibling}
            assert await listed(browser, "TRASH") == {ordinary}
            assert len(await mail_job.connector_label_checks(provider.account.id)) == 2
            write_count = len(provider.writes)

            provider.labels["ordinary"] = {"INBOX"}
            reading_during_sync = True
            assert (await sync.sync_account(provider.account.id)).status == "ok"
            assert await listed(browser, "ARCHIVE") == ({target} if missing_labels else {target, sibling})
            remaining_inbox = {sibling} if missing_labels else set()
            if fallback_status != 404:
                remaining_inbox.add(ordinary)
            assert await listed(browser, "INBOX") == remaining_inbox
            assert await listed(browser, "TRASH") == ({ordinary} if fallback_status == 404 else set())
            jobs = await mail_job.connector_label_checks(provider.account.id)
            assert [json.loads(job.payload_json)["provider_uid"] for job in jobs] == (["sibling"] if missing_labels else [])
            assert formats == (["MINIMAL", "FULL_CONTENT"] if missing_labels else ["MINIMAL"])
            assert len(provider.writes) == write_count

    asyncio.run(run())


@pytest.mark.parametrize("removal_applied", [False, True], ids=["removal-not-applied", "removal-applied"])
def test_gmail_trash_preserves_confirmed_labels_when_recovery_is_throttled(pg_db, monkeypatch, removal_applied):
    from api.mail import connector_throttle
    from db.accessors import mail_job

    async def run():
        provider = StudioMailbox()
        provider.date = (datetime.now(UTC) - timedelta(days=21)).isoformat()
        ids = await provider.connect(monkeypatch, provider="gmail")
        account_id, target = provider.account.id, ids["target"]
        removal_attempts = 0
        recovering = True
        now = connector_throttle.monotonic()
        monkeypatch.setattr(connector_throttle, "monotonic", lambda: now)

        async def dispatch(path, payload):
            nonlocal removal_attempts
            tool = urlsplit(path).path.split("/")[-2]
            args = payload["arguments"]
            request = httpx.Request("POST", "https://example.test")
            if tool == "unlabel_message":
                removal_attempts += 1
                if removal_applied:
                    await provider.dispatch(path, payload)
                raise httpx.ReadTimeout("synthetic write response timeout", request=request)
            if recovering and removal_attempts and tool == "get_thread" and args.get("threadId") == "mixed":
                httpx.Response(429, headers={"Retry-After": "60"}, request=request).raise_for_status()
            if tool == "search_threads":
                return {"content": [{"type": "text", "text": '{"threads": []}'}]}
            return await provider.dispatch(path, payload)

        monkeypatch.setattr(connectors, "_post", dispatch)
        async with client() as browser:
            response = await browser.post(f"{MAIL}/messages/{target}/actions", json={"kind": "trash"})
            assert response.status_code == 409
            detail = response.json()["detail"]
            assert detail["code"] == "provider_rate_limited"
            assert detail["folder"] == "TRASH"
            assert not detail.get("retryable")
            assert await listed(browser, "INBOX") == {ids["sibling"]}
            assert await listed(browser, "TRASH") == {target}
            assert set(json.loads((await mail_message.get_message(target)).labels_json)) == {"INBOX", "TRASH"}
            assert await mail_action.latest_open(target) is None
            assert len(await mail_job.connector_label_checks(account_id)) == 1

            recovering = False
            now += 61
            assert (await sync.sync_account(account_id)).status == "ok"
            assert await mail_job.connector_label_checks(account_id) == []
            assert set(json.loads((await mail_message.get_message(target)).labels_json)) == provider.labels["target"]
            assert await listed(browser, "TRASH") == {target}
            assert await mail_action.latest_open(target) is None
            assert removal_attempts == 1
            assert provider.writes == [("label_message", "target", ("TRASH",))] + (
                [("unlabel_message", "target", ("INBOX",))] if removal_applied else [])

    asyncio.run(run())


@pytest.mark.parametrize("throttle_first_read", [False, True], ids=["one-probe", "first-probe-throttled"])
def test_gmail_checkpoint_leaves_legacy_point_probe_to_normal_pass(pg_db, monkeypatch, throttle_first_read):
    from api.mail import connector_throttle
    from api.mail.sync_types import BODY_VERSION, HTML_VERSION
    from db.accessors import mail_job

    async def run():
        provider = StudioMailbox()
        date = datetime.now(UTC) - timedelta(days=2)
        provider.date = date.isoformat()
        ids = await provider.connect(monkeypatch, provider="gmail")
        account_id = provider.account.id
        state = await mail_sync_state.get_state(account_id)
        assert connector_mailbox.decode(state.connector_cursor)[1].isdecimal()
        fields = dict(account_id=account_id, provider_uid="legacy", thread_id="legacy-thread", internal_date=date,
                      body_version=BODY_VERSION, html_version=HTML_VERSION, is_read=True, is_flagged=False)
        inbox, trash = MailMessage(folder="INBOX", **fields), MailMessage(folder="TRASH", **fields)
        async with get_session_maker().begin() as session:
            await session.execute(text("SELECT set_config('liam.verified_connector', :id, true)"), {"id": account_id})
            session.add_all([inbox, trash])
        await mail_job.queue_connector_label_check(account_id, state.write_evidence()[0], ids["target"], "mixed", "target")
        provider.labels["target"] = set()
        provider.labels["new"] = {"INBOX"}
        provider.date = (date + timedelta(hours=1)).isoformat()
        legacy_reads = 0
        pending_reads = 0
        throttle = True
        now = connector_throttle.monotonic()
        monkeypatch.setattr(connector_throttle, "monotonic", lambda: now)

        async def dispatch(path, payload):
            nonlocal legacy_reads, pending_reads
            tool = urlsplit(path).path.split("/")[-2]
            args = payload["arguments"]
            thread, fmt = args.get("threadId"), args.get("messageFormat")
            stale = {"id": "legacy-thread", "messages": [{"id": "legacy", "date": date.isoformat(),
                     "labelIds": ["INBOX", "UNREAD", "STARRED"]}]}
            if tool == "get_thread" and thread == "legacy-thread":
                if fmt == "MINIMAL":
                    legacy_reads += 1
                    if throttle and (throttle_first_read or legacy_reads > 1):
                        request = httpx.Request("POST", "https://example.test")
                        httpx.Response(429, headers={"Retry-After": "60"}, request=request).raise_for_status()
                    return {"content": [{"type": "text", "text": '{"id":"legacy-thread","messages":[{"id":"legacy","labelIds":["TRASH"]}]}'}]}
                return {"content": [{"type": "text", "text": json.dumps(stale)}]}
            if tool == "get_thread" and thread == "mixed" and fmt == "MINIMAL":
                pending_reads += 1
            result = await provider.dispatch(path, payload)
            if tool == "search_threads":
                page = json.loads(result["content"][0]["text"])
                page["threads"].append(stale)
                result["content"][0]["text"] = json.dumps(page)
            return result

        monkeypatch.setattr(connectors, "_post", dispatch)
        async with client() as browser:
            first = await sync.sync_account(account_id)
            assert first.status == "ok"
            new_id, = first.new_message_ids
            assert new_id in await listed(browser, "INBOX")
            assert legacy_reads == 1
            if throttle_first_read:
                ghost = await mail_message.get_message(inbox.id)
                assert ghost.folder == "INBOX" and ghost.is_read and not ghost.is_flagged
                assert await listed(browser, "TRASH") == {trash.id}
                assert len(await mail_job.connector_label_checks(account_id)) == 1
                assert pending_reads == 0
                now += 61
                throttle = False
                assert (await sync.sync_account(account_id)).status == "ok"
                assert legacy_reads == 2

            assert await listed(browser, "INBOX") == {ids["sibling"], new_id}
            assert await listed(browser, "TRASH") == {trash.id}
            assert await listed(browser, "ARCHIVE") == {ids["target"]}
            assert pending_reads == 1
            assert await mail_job.connector_label_checks(account_id) == []
            assert provider.writes == []

    asyncio.run(run())


@pytest.mark.parametrize("mode", ["normal-poll", "history-throttled", "full-fallback", "uncertain-write"])
def test_gmail_checkpoint_keeps_sole_inbox_conflict_after_recent_window(pg_db, monkeypatch, mode):
    from api.mail import connector_throttle, sync_connector
    from db.accessors import mail_job

    async def run():
        throttle_history = mode != "normal-poll"
        omit_minimal_labels = mode in ("full-fallback", "uncertain-write")
        now = datetime.now(UTC)
        before_cutoff = now - timedelta(days=14) + timedelta(minutes=1)
        monotonic = connector_throttle.monotonic()

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return now.astimezone(tz)

        monkeypatch.setattr(sync_connector, "datetime", Clock)
        monkeypatch.setattr(connector_throttle, "monotonic", lambda: monotonic)
        provider = StudioMailbox()
        provider.date = before_cutoff.isoformat()
        ids = await provider.connect(monkeypatch, provider="gmail")
        target = ids["target"]
        account_id = provider.account.id
        async with client() as browser:
            url = f"{MAIL}/messages/{target}/actions"
            for kind in ("trash", "restore"):
                response = await browser.post(url, json={"kind": kind})
                assert response.status_code == 200
            assert await listed(browser, "INBOX") == set(ids.values())
            assert await listed(browser, "TRASH") == set()
            writes = provider.writes[:]

            state = await mail_sync_state.get_state(account_id)
            binding, watermark = connector_mailbox.decode(state.connector_cursor)
            await mail_sync_state.save_state(account_id=account_id, cursor=watermark,
                connector_cursor=connector_mailbox.encode(binding, "initial:" + json.dumps([watermark, "older"])))
            outside_window = False
            formats = []
            observing = True
            lose_write_response = False
            provider.labels["target"] = {"TRASH", "UNREAD", "STARRED"}

            async def dispatch(path, payload):
                tool = urlsplit(path).path.split("/")[-2]
                args = payload["arguments"]
                if tool == "search_threads":
                    if args.get("pageToken") == "older" and throttle_history and not outside_window:
                        request = httpx.Request("POST", "https://example.test")
                        httpx.Response(429, headers={"Retry-After": "60"}, request=request).raise_for_status()
                    if outside_window or args.get("pageToken") == "older":
                        return {"content": [{"type": "text", "text": '{"threads": []}'}]}
                response = await provider.dispatch(path, payload)
                if lose_write_response and tool == "unlabel_message":
                    request = httpx.Request("POST", "https://example.test")
                    raise httpx.ReadTimeout("synthetic write response timeout", request=request)
                if observing and tool == "get_thread" and args.get("threadId") == "mixed":
                    fmt = args["messageFormat"]
                    if fmt == "MINIMAL" or outside_window:
                        formats.append(fmt)
                    if outside_window and omit_minimal_labels and fmt == "MINIMAL":
                        thread = json.loads(response["content"][0]["text"])
                        next(member for member in thread["messages"] if member["id"] == "target").pop("labelIds")
                        response["content"][0]["text"] = json.dumps(thread)
                return response

            monkeypatch.setattr(connectors, "_post", dispatch)
            assert (await sync.sync_account(account_id)).status == "ok"
            jobs = await mail_job.connector_label_checks(account_id)
            if throttle_history:
                assert formats == []
                assert await listed(browser, "INBOX") == set(ids.values())
                assert await listed(browser, "TRASH") == set()
                outside_window = True
                now += timedelta(minutes=2)
                monotonic += 120
                if mode == "uncertain-write":
                    observing = False
                    lose_write_response = True
                    response = await browser.post(url, json={"kind": "mark_read"})
                    assert response.status_code == 502
                    observing = True
                    lose_write_response = False
                    assert len(await mail_job.connector_label_checks(account_id)) == 1
                assert (await sync.sync_account(account_id)).status == "ok"

            if mode == "uncertain-write":
                assert await listed(browser, "INBOX") == set(ids.values())
                assert await listed(browser, "TRASH") == set()
                assert formats == ["MINIMAL"]
                assert len(await mail_job.connector_label_checks(account_id)) == 1
                assert provider.writes == writes + [("unlabel_message", "target", ("UNREAD",))]
            else:
                assert await listed(browser, "INBOX") == {ids["sibling"]}
                assert await listed(browser, "TRASH") == {target}
                assert formats == (["MINIMAL", "FULL_CONTENT"] if omit_minimal_labels else ["MINIMAL"])
                assert await mail_job.connector_label_checks(account_id) == []
                assert provider.writes == writes
            if throttle_history:
                job, = jobs
                payload = json.loads(job.payload_json)
                assert (payload["binding"], payload["message_id"], payload["thread_id"], payload["provider_uid"]) == (
                    state.write_evidence()[0], target, "mixed", "target")
            else:
                assert jobs == []

    asyncio.run(run())


@pytest.mark.parametrize("commit_checkpoint", [True, False], ids=["commit", "rollback"])
def test_large_deferred_label_batch_follows_checkpoint_transaction(pg_db, commit_checkpoint):
    from contextlib import nullcontext

    from sqlalchemy import func, select

    from db.accessors import mail_job
    from db.models.mail_job import MailJob

    async def run():
        account = await service.upsert_account(
            provider="gmail", auth_type=connectors.CONNECTOR, email_address="owner@example.test",
        )
        before = await mail_sync_state.save_state(account_id=account.id, cursor="1", connector_verified=True,
            connector_cursor=connector_mailbox.encode(("named", "anchor", "proof"), "1"))
        deliveries = [(f"mail-{i}", f"thread-{i}", f"uid-{i}") for i in range(4_000)]
        binding = before.write_evidence()[0]

        outcome = nullcontext() if commit_checkpoint else pytest.raises(RuntimeError, match="synthetic rollback")
        with outcome:
            async with mail_sync_state.sync_transaction(account.id, before, verified=True) as (session, state):
                state.cursor = "2"
                await mail_job.queue_connector_label_checks(
                    session, account.id, binding, deliveries, allow_full_fallback=True,
                )
                if not commit_checkpoint:
                    raise RuntimeError("synthetic rollback")

        assert (await mail_sync_state.get_state(account.id)).cursor == ("2" if commit_checkpoint else "1")
        async with get_session_maker()() as session:
            count = await session.scalar(select(func.count()).select_from(MailJob).where(
                MailJob.status == mail_job.PENDING_LABEL_CHECK))
        assert count == (len(deliveries) if commit_checkpoint else 0)

    asyncio.run(run())



def test_unscheduled_uncertain_trash_ignores_stale_full_content(pg_db, monkeypatch):
    from api.mail import connector_throttle
    from db.accessors import mail_job

    async def run():
        provider = StudioMailbox()
        provider.date = (datetime.now(UTC) - timedelta(days=21)).isoformat()
        ids = await provider.connect(monkeypatch, provider="gmail")
        account_id, target = provider.account.id, ids["target"]
        state = await mail_sync_state.get_state(account_id)
        binding = state.write_evidence()[0]
        older_deliveries = [(f"older-mail-{i}", f"older-thread-{i}", f"older-uid-{i}") for i in range(6)]
        async with get_session_maker().begin() as session:
            await mail_job.queue_connector_label_checks(session, account_id, binding, older_deliveries, allow_full_fallback=True)

        polling = False
        omit_point_labels = True
        now = connector_throttle.monotonic()
        monkeypatch.setattr(connector_throttle, "monotonic", lambda: now)
        older_reads = []
        target_formats = []

        async def dispatch(path, payload):
            tool = urlsplit(path).path.split("/")[-2]
            args = payload["arguments"]
            thread, fmt = args.get("threadId"), args.get("messageFormat")
            request = httpx.Request("POST", "https://example.test")
            if tool == "unlabel_message":
                await provider.dispatch(path, payload)
                raise httpx.ReadTimeout("synthetic write response timeout", request=request)
            if not polling and tool == "get_thread" and thread == "mixed" and len(provider.writes) == 2:
                httpx.Response(429, headers={"Retry-After": "60"}, request=request).raise_for_status()
            if polling and tool == "search_threads":
                return {"content": [{"type": "text", "text": '{"threads": []}'}]}
            if polling and tool == "get_thread" and thread.startswith("older-thread-"):
                assert fmt == "MINIMAL"
                older_reads.append(thread)
                uid = thread.replace("older-thread-", "older-uid-")
                data = {"id": thread, "messages": [{"id": uid, "labelIds": ["INBOX"]}]}
                return {"content": [{"type": "text", "text": json.dumps(data)}]}
            response = await provider.dispatch(path, payload)
            if polling and tool == "get_thread" and thread == "mixed":
                target_formats.append(fmt)
                if omit_point_labels and fmt == "MINIMAL":
                    data = json.loads(response["content"][0]["text"])
                    next(member for member in data["messages"] if member["id"] == "target").pop("labelIds")
                    response["content"][0]["text"] = json.dumps(data)
            return response

        monkeypatch.setattr(connectors, "_post", dispatch)
        async with client() as browser:
            trash = await browser.post(f"{MAIL}/messages/{target}/actions", json={"kind": "trash"})
            assert trash.status_code == 409 and trash.json()["detail"]["code"] == "provider_rate_limited"
            assert not trash.json()["detail"].get("retryable")
            assert await listed(browser, "TRASH") == {target}
            jobs = await mail_job.connector_label_checks(account_id)
            assert len(jobs) == 5 and all(json.loads(job.payload_json)["message_id"] != target for job in jobs)

            polling = True
            now += 61
            provider.replay = True
            assert (await sync.sync_account(account_id)).status == "ok"
            assert await listed(browser, "INBOX") == {ids["sibling"]}
            assert await listed(browser, "TRASH") == {target}
            assert len(older_reads) == 5 and target_formats == []
            jobs = await mail_job.connector_label_checks(account_id)
            assert len(jobs) == 2 and any(json.loads(job.payload_json)["message_id"] == target for job in jobs)

            omit_point_labels = False
            assert (await sync.sync_account(account_id)).status == "ok"
            assert await listed(browser, "TRASH") == {target}
            assert len(older_reads) == 6 and target_formats == ["MINIMAL"]
            assert await mail_job.connector_label_checks(account_id) == []
            assert provider.writes == [
                ("label_message", "target", ("TRASH",)), ("unlabel_message", "target", ("INBOX",)),
            ]

    asyncio.run(run())
