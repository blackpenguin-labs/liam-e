"""Mail rules can move, label, flag and trash at the provider (#212).

A rule with a named provider folder or a Gmail label is bound to exactly one account, at most one
moving action runs per rule and per mail, a missing destination is a proven skip, and an uncertain
provider result is never sent again.
"""

import asyncio
import json
import os

import pytest

pytestmark = pytest.mark.skipif(not os.getenv("RUN_PG_CONTRACT"), reason="RUN_PG_CONTRACT is not set")

NOTHING = {"matched": 0, "app_changed": 0, "provider_skipped": 0, "provider_queued": 0, "conflicts": 0}


async def _account(provider: str, auth_type: str, account_id: str = "synthetic"):
    from db.engine import get_session_maker
    from db.models.mail_account import MailAccount

    async with get_session_maker().begin() as session:
        session.add(MailAccount(id=account_id, provider=provider, auth_type=auth_type, email_address=f"{account_id}@example.org"))


async def _message(account_id: str = "synthetic", uid: str = "one", **extra):
    from db.accessors import mail_message

    return await mail_message.upsert_message(account_id=account_id, folder="INBOX", provider_uid=uid,
                                              sender_address="person@example.org", **extra)


async def _claims(rule_id):
    from sqlalchemy import select
    from db.engine import get_session_maker
    from db.models.mail_rule_action import MailRuleAction
    async with get_session_maker()() as session:
        rows = (await session.scalars(select(MailRuleAction).where(MailRuleAction.rule_id == rule_id))).all()
    return {(row.message_id, row.kind): (row.status, row.dispatched) for row in rows}


async def _apply(rule):
    from api.routers.api.v1.mail.rules import ApplyIn, apply_rule
    return await apply_rule(rule.id, ApplyIn(expected_version=rule.version, confirm_apply=True))


async def _preview(rule, **draft):
    from api.routers.api.v1.mail.rules import RulePreviewIn, preview
    fields = {key: getattr(rule, key) for key in ("name", "account_id", "sender_domain", "folder_id", "label_ids",
                                                  "mark_read", "mark_unread", "archive", "trash", "flag",
                                                  "provider_folder", "provider_folder_name", "provider_label_id",
                                                  "provider_label_name", "position")}
    body = RulePreviewIn(**fields | draft, saved_rule_id=rule.id, expected_version=rule.version, preview_draft=bool(draft))
    return (await preview(body))["matched"]


async def _drain() -> int:
    from api.mail import jobs
    count = 0
    while await jobs.run_once():
        count += 1
        assert count < 20
    return count


def _grant(monkeypatch):
    """Every capability is available; provider writes go to the stubbed writer or fake transport."""
    from unittest.mock import AsyncMock
    from api.mail import action_capabilities
    monkeypatch.setattr(action_capabilities, "require_action", AsyncMock())


def _fake_imap(monkeypatch, mailboxes):
    """An IMAP connection whose LIST answer carries ``mailboxes`` (wire names)."""
    from unittest.mock import AsyncMock, Mock
    from api.mail import service, transport

    connection = Mock()
    connection.capabilities = (b"IMAP4rev1", b"MOVE", b"UIDPLUS")
    connection.login.return_value = ("OK", [])
    connection.select.return_value = ("OK", [])
    connection.list.return_value = ("OK", [b'(\\HasNoChildren) "/" "' + name.encode() + b'"' for name in mailboxes])
    connection.uid.side_effect = lambda command, *args: ("OK", [b"12"] if command.upper() == "SEARCH" else [])
    connection.response.side_effect = lambda name: (name, [b"7 12 91"] if name == "COPYUID" else [b"7"])
    monkeypatch.setattr(transport, "open_imap", Mock(return_value=connection))
    monkeypatch.setattr(transport, "check_mail_host", AsyncMock())
    monkeypatch.setattr(service, "load_credentials", AsyncMock(return_value={"imap_host": "imap.example.test"}))
    monkeypatch.setattr(service, "imap_password", AsyncMock(return_value=""))
    return connection


def _fake_graph(monkeypatch, folders, moves):
    """A Graph transport that lists ``folders`` (id, displayName) and answers moves into ``moves``."""
    import httpx
    from unittest.mock import AsyncMock
    from api.mail import action_backends as backends, service

    def handle(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "GET" and "/me/mailFolders/" in path:
            alias = path.rstrip("/").rsplit("/", 1)[1]
            return httpx.Response(200, json={"id": f"{alias}-id"})
        if request.method == "GET" and path.endswith("/me/mailFolders"):
            return httpx.Response(200, json={"value": [
                {"id": folder_id, "displayName": name, "childFolderCount": 0} for folder_id, name in folders]})
        if request.method == "POST" and path.endswith("/move"):
            destination = json.loads(request.content)["destinationId"]
            moves.append(destination)
            return httpx.Response(200, json={"id": "new-graph-id", "parentFolderId": destination})
        return httpx.Response(404)

    client = httpx.AsyncClient
    monkeypatch.setattr(backends.httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(handle), **kw))
    monkeypatch.setattr(service, "load_credentials", AsyncMock(return_value={}))
    monkeypatch.setattr(service, "valid_access_token", AsyncMock(return_value="test-only"))


def _fake_gmail(monkeypatch, labels, modifies):
    """A Gmail transport with user ``labels`` (id, name) that records modify calls."""
    import httpx
    from unittest.mock import AsyncMock
    from api.mail import action_backends as backends, service

    def handle(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "GET" and path.endswith("/labels"):
            return httpx.Response(200, json={"labels": [{"id": label_id, "name": name, "type": "user"} for label_id, name in labels]})
        if request.method == "GET" and "/messages/" in path:
            return httpx.Response(200, json={"labelIds": ["INBOX"]})
        if request.method == "POST" and path.endswith("/modify"):
            body = json.loads(request.content)
            modifies.append(body)
            return httpx.Response(200, json={"labelIds": ["INBOX", *body.get("addLabelIds", [])]})
        return httpx.Response(404)

    client = httpx.AsyncClient
    monkeypatch.setattr(backends.httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(handle), **kw))
    monkeypatch.setattr(service, "load_credentials", AsyncMock(return_value={}))
    monkeypatch.setattr(service, "valid_access_token", AsyncMock(return_value="test-only"))


def test_imap_rule_moves_new_mail_to_a_named_provider_folder(pg_db, monkeypatch):
    async def run():
        from db.accessors import mail_message, mail_rule
        from db.models.mail_message import PROVIDER_FOLDER
        await _account("imap", "password", "im")
        connection = _fake_imap(monkeypatch, ["INBOX", "Projects"])
        _grant(monkeypatch)
        message = await _message("im", uid="12", imap_uidvalidity="7", rfc_message_id="<invented@example.test>")
        rule = await mail_rule.create(name="Projects", account_id="im", sender_domain="example.org",
                                      provider_folder=PROVIDER_FOLDER + "Projects", provider_folder_name="Projects")
        assert await _preview(rule) == 1
        assert await _apply(rule) == NOTHING | {"matched": 1, "provider_queued": 1}
        assert await _drain() == 1
        assert await _claims(rule.id) == {(message.id, "move"): ("done", True)}
        assert (await mail_message.get_message(message.id)).folder == PROVIDER_FOLDER + "Projects"
        moves = [call.args[0] for call in connection.uid.call_args_list]
        assert moves.count("MOVE") == 1
        # The handled mail left the inbox and no later run sends the move again.
        assert await _apply(rule) == NOTHING
        assert await _drain() == 0
        assert [call.args[0] for call in connection.uid.call_args_list].count("MOVE") == 1
    asyncio.run(run())


def test_graph_rule_moves_to_a_named_folder(pg_db, monkeypatch):
    async def run():
        from db.accessors import mail_message, mail_rule
        from db.models.mail_message import PROVIDER_FOLDER
        await _account("microsoft", "oauth2", "ms")
        moves = []
        _fake_graph(monkeypatch, [("proj-1", "Projects"), ("other-9", "Other")], moves)
        _grant(monkeypatch)
        message = await _message("ms", uid="msg-1")
        rule = await mail_rule.create(name="Projects", account_id="ms", sender_domain="example.org",
                                      provider_folder=PROVIDER_FOLDER + "proj-1", provider_folder_name="Projects")
        assert await _preview(rule) == 1
        assert await _apply(rule) == NOTHING | {"matched": 1, "provider_queued": 1}
        assert await _drain() == 1
        assert await _claims(rule.id) == {(message.id, "move"): ("done", True)}
        assert moves == ["proj-1"]
        assert (await mail_message.get_message(message.id)).folder == PROVIDER_FOLDER + "proj-1"
        # A changed destination does not re-handle mail this rule already moved.
        changed = await mail_rule.update(rule.id, rule.version, provider_folder=PROVIDER_FOLDER + "other-9",
                                         provider_folder_name="Other")
        assert await _preview(changed) == 0
        assert await _apply(changed) == NOTHING
        assert await _drain() == 0
        assert moves == ["proj-1"]
    asyncio.run(run())


def test_gmail_rule_sets_one_label_and_a_changed_destination_does_not_rehandle(pg_db, monkeypatch):
    async def run():
        from db.accessors import mail_message, mail_rule
        await _account("google", "oauth2", "gm")
        labels = [("Label_1", "Work"), ("Label_2", "Play")]
        modifies = []
        _fake_gmail(monkeypatch, labels, modifies)
        _grant(monkeypatch)
        message = await _message("gm", uid="gm-1")
        rule = await mail_rule.create(name="Work", account_id="gm", sender_domain="example.org",
                                      provider_label_id="Label_1", provider_label_name="Work")
        assert await _preview(rule) == 1
        assert await _apply(rule) == NOTHING | {"matched": 1, "provider_queued": 1}
        assert await _drain() == 1
        assert modifies == [{"addLabelIds": ["Label_1"], "removeLabelIds": []}]
        assert await _claims(rule.id) == {(message.id, "label"): ("done", True)}
        assert "Label_1" in json.loads((await mail_message.get_message(message.id)).labels_json)
        # The claim identity is the action kind, not the destination: a relabeled rule does not
        # touch mail it already handled.
        changed = await mail_rule.update(rule.id, rule.version, provider_label_id="Label_2", provider_label_name="Play")
        assert await _preview(changed) == 0
        assert await _apply(changed) == NOTHING | {"provider_skipped": 1}
        assert await _drain() == 0
        assert modifies == [{"addLabelIds": ["Label_1"], "removeLabelIds": []}]
    asyncio.run(run())


def test_missing_destination_is_a_proven_skip_and_app_filing_still_succeeds(pg_db, monkeypatch):
    async def run():
        from api.mail import rules
        from db.accessors import mail_filing, mail_rule
        await _account("google", "oauth2", "gm")
        labels = [("Label_1", "Work")]
        modifies = []
        _fake_gmail(monkeypatch, labels, modifies)
        _grant(monkeypatch)
        label = await mail_filing.create_destination("Work", "label")
        message = await _message("gm", uid="gm-1")
        rule = await mail_rule.create(name="Work", account_id="gm", sender_domain="example.org", label_ids=[label.id],
                                      provider_label_id="Label_9", provider_label_name="Gone")
        assert await _apply(rule) == NOTHING | {"matched": 1, "app_changed": 1, "provider_queued": 1}
        assert await _drain() == 1
        # Nothing was sent; the missing label is a proven skip, not an uncertain result.
        assert modifies == []
        assert await _claims(rule.id) == {(message.id, "label"): ("skipped_unsupported", False)}
        assert (await mail_filing.for_message(message.id)).label_ids == [label.id]
        # Automatic replays never claim the skip again.
        await rules.execute_rule_run(rule.id, rule.version, message.id)
        assert modifies == []
        # An explicit apply resolves the destination again; while it is missing nothing is sent.
        assert await _apply(rule) == NOTHING | {"matched": 1, "provider_queued": 1}
        assert await _drain() == 1
        assert modifies == []
        assert await _claims(rule.id) == {(message.id, "label"): ("skipped_unsupported", False)}
        # Once the label exists at the provider, the same explicit apply sets it exactly once.
        labels.append(("Label_9", "Gone"))
        assert await _apply(rule) == NOTHING | {"matched": 1, "provider_queued": 1}
        assert await _drain() == 1
        assert modifies == [{"addLabelIds": ["Label_9"], "removeLabelIds": []}]
        assert await _claims(rule.id) == {(message.id, "label"): ("done", True)}
    asyncio.run(run())


def test_unsupported_action_is_skipped_with_its_reason(pg_db, monkeypatch):
    async def run():
        from unittest.mock import AsyncMock
        from api.mail import action_capabilities
        from db.accessors import mail_rule
        await _account("google", "oauth2", "gm")
        gate = AsyncMock(side_effect=action_capabilities.unsupported())
        monkeypatch.setattr(action_capabilities, "require_action", gate)
        message = await _message("gm", uid="gm-1")
        rule = await mail_rule.create(name="Flag", account_id="gm", sender_domain="example.org", flag=True)
        assert await _apply(rule) == NOTHING | {"matched": 1, "provider_queued": 1}
        assert await _drain() == 1
        assert gate.await_count == 1
        assert await _claims(rule.id) == {(message.id, "flag"): ("skipped_unsupported", False)}
    asyncio.run(run())


def test_archive_only_rule_can_be_saved_and_runs(pg_db, monkeypatch):
    async def run():
        from unittest.mock import AsyncMock
        from api.mail import actions
        from db.accessors import mail_rule
        await _account("google", "oauth2", "gm")
        _grant(monkeypatch)
        writer = AsyncMock()
        monkeypatch.setattr(actions, "apply_action", writer)
        message = await _message("gm", uid="gm-1")
        rule = await mail_rule.create(name="Archive", account_id="gm", sender_domain="example.org", archive=True)
        assert await _preview(rule) == 1
        assert await _apply(rule) == NOTHING | {"matched": 1, "provider_queued": 1}
        assert await _drain() == 1
        writer.assert_awaited_once_with(message.id, "archive")
        assert await _claims(rule.id) == {(message.id, "archive"): ("done", True)}
    asyncio.run(run())


def test_trash_flag_and_mark_read_dispatch_through_the_single_action_path(pg_db, monkeypatch):
    async def run():
        from unittest.mock import AsyncMock, call
        from api.mail import actions
        from db.accessors import mail_rule
        await _account("microsoft", "oauth2", "ms")
        _grant(monkeypatch)
        writer = AsyncMock()
        monkeypatch.setattr(actions, "apply_action", writer)
        message = await _message("ms", uid="msg-1")
        rule = await mail_rule.create(name="All", account_id="ms", sender_domain="example.org",
                                      mark_read=True, trash=True, flag=True)
        assert await _apply(rule) == NOTHING | {"matched": 1, "provider_queued": 3}
        assert await _drain() == 1
        assert writer.await_args_list == [call(message.id, "mark_read"), call(message.id, "trash"), call(message.id, "flag")]
        assert await _claims(rule.id) == {(message.id, kind): ("done", True) for kind in ("mark_read", "trash", "flag")}
    asyncio.run(run())


def test_provider_destination_binding_is_refused_without_or_from_another_account(pg_db):
    async def run():
        from db.accessors import mail_rule
        from db.models.mail_message import PROVIDER_FOLDER
        await _account("microsoft", "oauth2", "ms")
        await _account("google", "oauth2", "gm")
        await _account("imap", "password", "im")
        base = {"name": "Rule", "sender_domain": "example.org"}
        with pytest.raises(ValueError):
            await mail_rule.create(**base, provider_folder=PROVIDER_FOLDER + "A")  # a destination needs its one account
        with pytest.raises(ValueError):
            await mail_rule.create(**base, account_id="gm", provider_folder=PROVIDER_FOLDER + "A")  # folders are Outlook/IMAP only
        with pytest.raises(ValueError):
            await mail_rule.create(**base, account_id="im", provider_label_id="L1")  # labels are own-OAuth Gmail only
        with pytest.raises(ValueError):
            await mail_rule.create(**base, account_id="ms", provider_folder=PROVIDER_FOLDER + "A", provider_label_id="L1")
        with pytest.raises(ValueError):
            await mail_rule.create(**base, account_id="ms", archive=True, provider_folder=PROVIDER_FOLDER + "A")
        with pytest.raises(ValueError):
            await mail_rule.create(**base, account_id="ms", archive=True, trash=True)
        with pytest.raises(ValueError):
            await mail_rule.create(**base, account_id="ms", provider_folder="ARCHIVE")  # special folders are actions, not destinations
        rule = await mail_rule.create(**base, account_id="ms", provider_folder=PROVIDER_FOLDER + "A", provider_folder_name="A")
        with pytest.raises(ValueError):
            # Re-scoping to another account while keeping the destination is refused.
            await mail_rule.update(rule.id, rule.version, account_id="im")
        moved = await mail_rule.update(rule.id, rule.version, account_id="im",
                                       provider_folder=PROVIDER_FOLDER + "B", provider_folder_name="B")
        assert moved.account_id == "im" and moved.provider_folder == PROVIDER_FOLDER + "B"
        labeled = await mail_rule.create(**base, account_id="gm", provider_label_id="L1", provider_label_name="Work")
        assert labeled.provider_label_id == "L1"
    asyncio.run(run())


def test_first_matching_rule_decides_where_the_mail_moves(pg_db, monkeypatch):
    async def run():
        from unittest.mock import AsyncMock
        from api.mail import actions
        from db.accessors import mail_rule, mail_rule_run
        from db.models.mail_message import PROVIDER_FOLDER
        await _account("microsoft", "oauth2", "ms")
        _fake_graph(monkeypatch, [("a-1", "Alpha"), ("b-2", "Beta")], [])
        _grant(monkeypatch)
        writer = AsyncMock()
        monkeypatch.setattr(actions, "apply_rule_destination", writer)
        message = await _message("ms", uid="msg-1")
        first = await mail_rule.create(name="Alpha", account_id="ms", sender_domain="example.org", position=10,
                                       provider_folder=PROVIDER_FOLDER + "a-1", provider_folder_name="Alpha")
        second = await mail_rule.create(name="Beta", account_id="ms", sender_domain="example.org", position=20,
                                        provider_folder=PROVIDER_FOLDER + "b-2", provider_folder_name="Beta")
        assert await _apply(first) == NOTHING | {"matched": 1, "provider_queued": 1}
        # The lower-priority rule's move is recorded as overridden and never claimed.
        assert await _apply(second) == NOTHING | {"matched": 1, "provider_skipped": 1}
        runs = await mail_rule_run.list_for_rule(second.id)
        assert len(runs) == 1 and json.loads(runs[0].provider_results_json) == {"move": "overridden"}
        assert await _apply(second) == NOTHING | {"matched": 1, "provider_skipped": 1}
        repeated = (await mail_rule_run.list_for_rule(second.id))[0]
        assert repeated.status == "done"
        assert json.loads(repeated.provider_results_json) == {"move": "overridden"}
        assert await _claims(second.id) == {}
        assert await _drain() == 1
        assert writer.await_count == 1
        assert writer.await_args.args[0] == message.id and writer.await_args.args[1].key == PROVIDER_FOLDER + "a-1"
        assert await _claims(first.id) == {(message.id, "move"): ("done", True)}
        # Without the higher-priority rule the second rule moves the mail itself, once.
        await mail_rule.delete_rule(first.id, first.version)
        assert await _apply(second) == NOTHING | {"matched": 1, "provider_queued": 1}
        # A newly higher-priority rule does not cancel the move queued by the earlier snapshot.
        await mail_rule.create(name="Higher priority", account_id="ms", sender_domain="example.org",
                               archive=True, position=10)
        assert await _apply(second) == NOTHING | {"matched": 1, "provider_queued": 1}
        assert await _drain() == 1
        assert writer.await_count == 2
        assert await _claims(second.id) == {(message.id, "move"): ("done", True)}
    asyncio.run(run())


def test_uncertain_provider_result_is_never_resent(pg_db, monkeypatch):
    async def run():
        from unittest.mock import AsyncMock
        from api.mail import actions, rules
        from db.accessors import mail_rule, mail_rule_run
        from db.models.mail_message import PROVIDER_FOLDER
        await _account("microsoft", "oauth2", "ms")
        _fake_graph(monkeypatch, [("a-1", "Alpha")], [])
        _grant(monkeypatch)
        writer = AsyncMock(side_effect=RuntimeError("synthetic uncertain result"))
        monkeypatch.setattr(actions, "apply_rule_destination", writer)
        message = await _message("ms", uid="msg-1")
        rule = await mail_rule.create(name="Alpha", account_id="ms", sender_domain="example.org",
                                      provider_folder=PROVIDER_FOLDER + "a-1", provider_folder_name="Alpha", position=20)
        assert await _apply(rule) == NOTHING | {"matched": 1, "provider_queued": 1}
        assert await _drain() == 1
        assert await _claims(rule.id) == {(message.id, "move"): ("unknown", True)}
        writer.side_effect = None
        # Neither an apply nor an automatic replay resends the uncertain move.
        assert await _apply(rule) == NOTHING | {"provider_skipped": 1}
        await mail_rule.create(name="Higher priority", account_id="ms", sender_domain="example.org",
                               archive=True, position=10)
        assert await _apply(rule) == NOTHING | {"matched": 1, "provider_skipped": 1}
        repeated = (await mail_rule_run.list_for_rule(rule.id))[0]
        assert repeated.status == "unknown"
        assert json.loads(repeated.provider_results_json) == {"move": "unknown"}
        await rules.execute_rule_run(rule.id, rule.version, message.id)
        await rules.execute_rule_run(rule.id, rule.version, message.id, recover=True)
        assert await _drain() == 0
        assert writer.await_count == 1
        assert await _claims(rule.id) == {(message.id, "move"): ("unknown", True)}
    asyncio.run(run())


@pytest.mark.parametrize("failed_lookups", [1, 3])
def test_worker_retries_a_transient_destination_lookup_before_dispatch(pg_db, monkeypatch, failed_lookups):
    async def run():
        from datetime import datetime, timedelta, timezone
        from unittest.mock import AsyncMock
        from api.mail import action_backends, actions, jobs
        from db.accessors import mail_job, mail_rule, mail_rule_run
        from db.engine import get_session_maker
        from db.models.mail_message import PROVIDER_FOLDER

        await _account("microsoft", "oauth2", "ms")
        moves = []
        _fake_graph(monkeypatch, [("proj-1", "Projects")], moves)
        _grant(monkeypatch)
        list_folders = action_backends.GraphBackend.list_folders
        lookups = 0

        async def list_with_failures(backend):
            nonlocal lookups
            lookups += 1
            if lookups <= failed_lookups:
                raise TimeoutError()
            return await list_folders(backend)

        monkeypatch.setattr(action_backends.GraphBackend, "list_folders", list_with_failures)
        message = await _message("ms", uid="msg-1")
        rule = await mail_rule.create(name="Projects", account_id="ms", sender_domain="example.org",
                                      provider_folder=PROVIDER_FOLDER + "proj-1")
        flag = await mail_rule.create(name="Flag", account_id="ms", sender_domain="example.org", flag=True)
        flag_writer = AsyncMock()
        monkeypatch.setattr(actions, "apply_action", flag_writer)
        async with get_session_maker().begin() as session:
            await mail_job.queue_mail_rules(session, "ms", [message.id])

        now = datetime.now(timezone.utc)
        for attempt in range(failed_lookups):
            at = now + timedelta(minutes=2 * attempt)
            assert await jobs.run_once(at)
            flag_writer.assert_awaited_once_with(message.id, "flag")
            assert await _claims(flag.id) == {(message.id, "flag"): ("done", True)}
            assert moves == []
            assert not await jobs.run_once(at)
            if attempt < 2:
                run = (await mail_rule_run.list_for_rule(rule.id))[0]
                assert run.status == "local_done"
                assert await _claims(rule.id) == {(message.id, "move"): ("pending", False)}

        if failed_lookups == 3:
            run = (await mail_rule_run.list_for_rule(rule.id))[0]
            assert run.status == "done"
            assert await _claims(rule.id) == {(message.id, "move"): ("skipped_inventory", False)}
            assert not await jobs.run_once(now + timedelta(minutes=6))
            assert await _apply(rule) == NOTHING | {"matched": 1, "provider_queued": 1}

        assert await jobs.run_once(now + timedelta(minutes=6))
        assert not await jobs.run_once(now + timedelta(minutes=6))
        flag_writer.assert_awaited_once()
        assert lookups == failed_lookups + 1 and moves == ["proj-1"]
        assert await _claims(rule.id) == {(message.id, "move"): ("done", True)}
    asyncio.run(run())


def test_rule_proposal_offers_the_provider_actions_and_confirm_creates_them(pg_db, monkeypatch):
    async def run():
        import json
        from datetime import date
        from fastapi import HTTPException
        from api.mail import proposals
        from api.mail.agent_tools import TurnContext, execute_tool
        from db.accessors import chat_context, chat_message, chat_settings, mail_rule
        from db.engine import get_session_maker
        from db.models.mail_account import MailAccount
        from db.models.mail_message import MAX_PROVIDER_DESTINATION_NAME_CHARS, PROVIDER_FOLDER

        account = MailAccount(id="ms-proposal", provider="microsoft", auth_type="oauth2", email_address="ms-proposal@example.test")
        async with get_session_maker().begin() as session:
            session.add(account)
        folders = [("proj-1", "Projects")]
        _fake_graph(monkeypatch, folders, [])
        await chat_settings.update(1, [account.id])
        conversation, context, _ = await chat_context.resolve(conversation_id=None, title="Test", model=None, revision_id=None,
            account_id=account.id, app_prompt_version="test-only")
        source = await chat_message.add_message(conversation_id=conversation.id, role="user",
                                                content="Create a rule for these messages", context_id=context.id)
        ctx = TurnContext(conversation.id, account.id, date.today(), account_ids=[account.id], context_id=context.id,
                          source_message_id=source.id)
        # The way the model goes: list_provider_folders returns names only, and propose_rule takes
        # exactly the listed name; the card stores the resolved key with the inventory's name.
        listed = await execute_tool("list_provider_folders", {"account_id": account.id}, ctx)
        assert json.loads(listed.content)["untrusted_folders"] == ["Projects"]
        args = {"name": "Projects", "account_id": account.id, "sender_domain": "example.test",
                "provider_folder_name": "Projects", "flag": True, "reason": "Example"}
        allowed = await execute_tool("propose_rule", args, ctx)
        assert allowed.proposal_message is not None and allowed.proposal_message.proposal_status == "pending"
        stored = json.loads(allowed.proposal_message.proposal_json)["rule"]
        assert stored["provider_folder"] == PROVIDER_FOLDER + "proj-1" and stored["flag"] is True
        assert stored["provider_folder_name"] == "Projects"
        done = await proposals.confirm(allowed.proposal_message.id, selected_ids=[])
        assert done.proposal_status == "done"
        created = await mail_rule.list_rules()
        assert len(created) == 1
        assert created[0].account_id == account.id and created[0].provider_folder == PROVIDER_FOLDER + "proj-1"
        assert created[0].provider_folder_name == "Projects" and created[0].flag is True
        # A Gmail label on a non-Gmail account is refused at the proposal boundary.
        bad = await execute_tool("propose_rule", {**args, "provider_folder_name": None, "provider_label_name": "Work"}, ctx)
        assert json.loads(bad.content)["error"] == "rule_invalid"
        # A name that is not in the account's live inventory is refused at the proposal boundary.
        unknown = await execute_tool("propose_rule", {**args, "provider_folder_name": "Whatever"}, ctx)
        assert unknown.proposal_message is None
        assert json.loads(unknown.content)["error"] == "provider_destination_not_found"
        # So is an ambiguous name.
        folders.append(("proj-2", "Projects"))
        ambiguous = await execute_tool("propose_rule", {**args, "provider_folder_name": "Projects"}, ctx)
        assert ambiguous.proposal_message is None
        assert json.loads(ambiguous.content)["error"] == "provider_destination_ambiguous"
        folders.pop()
        long_name = "x" * (MAX_PROVIDER_DESTINATION_NAME_CHARS + 1)
        folders.extend([("archive-id", "Read Later"), ("inbox-id", "Incoming"), ("long-id", long_name)])
        names = json.loads((await execute_tool("list_provider_folders", {"account_id": account.id}, ctx)).content)
        assert {"Read Later", "Incoming", long_name} <= set(names["untrusted_folders"])
        archive = await execute_tool("propose_rule", {**args, "provider_folder_name": "Read Later"}, ctx)
        assert archive.proposal_message is not None
        card = proposals.proposal_view(archive.proposal_message).rule
        assert card.archive is True and card.provider_folder is None
        inbox = await execute_tool("propose_rule", {**args, "provider_folder_name": "Incoming"}, ctx)
        assert inbox.proposal_message is None
        assert json.loads(inbox.content)["error"] == "provider_destination_not_movable"
        shortened = await execute_tool("propose_rule", {**args, "provider_folder_name": long_name}, ctx)
        assert shortened.proposal_message is not None
        card = proposals.proposal_view(shortened.proposal_message).rule
        assert card.provider_folder == PROVIDER_FOLDER + "long-id"
        assert card.provider_folder_name == long_name[:MAX_PROVIDER_DESTINATION_NAME_CHARS - 1] + "…"

        # And again when the rule is saved: a folder that disappeared since the card was prepared.
        pending = await execute_tool("propose_rule", args, ctx)
        assert pending.proposal_message.proposal_status == "queued"
        assert shortened.proposal_message.proposal_status == "queued"
        await proposals.cancel(archive.proposal_message.id)
        assert (await chat_message.open_proposal(conversation.id)).id == shortened.proposal_message.id
        await proposals.cancel(shortened.proposal_message.id)
        assert (await chat_message.open_proposal(conversation.id)).id == pending.proposal_message.id
        folders.clear()
        with pytest.raises(HTTPException) as error:
            await proposals.confirm(pending.proposal_message.id, selected_ids=[])
        assert error.value.status_code == 422 and error.value.detail["code"] == "provider_destination_not_found"
        assert await mail_rule.list_rules() == [created[0]]
    asyncio.run(run())


def test_rule_proposal_names_a_gmail_label_from_the_label_listing(pg_db, monkeypatch):
    async def run():
        import json
        from datetime import date
        from api.mail import proposals
        from api.mail.agent_tools import TurnContext, execute_tool
        from db.accessors import chat_context, chat_message, chat_settings, mail_rule
        from db.engine import get_session_maker
        from db.models.mail_account import MailAccount

        account = MailAccount(id="gm-proposal", provider="google", auth_type="oauth2", email_address="gm-proposal@example.test")
        async with get_session_maker().begin() as session:
            session.add(account)
        _fake_gmail(monkeypatch, [("Label_1", "Work"), ("Label_2", "Play")], [])
        await chat_settings.update(1, [account.id])
        conversation, context, _ = await chat_context.resolve(conversation_id=None, title="Test", model=None, revision_id=None,
            account_id=account.id, app_prompt_version="test-only")
        source = await chat_message.add_message(conversation_id=conversation.id, role="user",
                                                content="Create a rule for these messages", context_id=context.id)
        ctx = TurnContext(conversation.id, account.id, date.today(), account_ids=[account.id], context_id=context.id,
                          source_message_id=source.id)
        # The model lists the Gmail labels and names one; the server stores its id with the name.
        listed = await execute_tool("list_provider_labels", {"account_id": account.id}, ctx)
        assert json.loads(listed.content)["untrusted_labels"] == ["Work", "Play"]
        outcome = await execute_tool("propose_rule", {"name": "Work", "account_id": account.id,
            "sender_domain": "example.test", "provider_label_name": "Work", "reason": "Example"}, ctx)
        assert outcome.proposal_message is not None
        stored = json.loads(outcome.proposal_message.proposal_json)["rule"]
        assert stored["provider_label_id"] == "Label_1" and stored["provider_label_name"] == "Work"
        done = await proposals.confirm(outcome.proposal_message.id, selected_ids=[])
        assert done.proposal_status == "done"
        created = await mail_rule.list_rules()
        assert len(created) == 1 and created[0].provider_label_id == "Label_1"
        assert created[0].provider_label_name == "Work"
        unknown = await execute_tool("propose_rule", {"name": "Work", "account_id": account.id,
            "sender_domain": "example.test", "provider_label_name": "Invented", "reason": "Example"}, ctx)
        assert unknown.proposal_message is None
        assert json.loads(unknown.content)["error"] == "provider_destination_not_found"
    asyncio.run(run())


def test_browser_save_resolves_the_destination_name_against_the_live_inventory(pg_db, monkeypatch):
    async def run():
        from fastapi import HTTPException
        from api.routers.api.v1.mail.accounts import list_provider_folders
        from api.routers.api.v1.mail.rules import RuleIn, RuleUpdate, create_rule, update_rule
        from db.accessors import mail_rule
        from db.models.mail_message import MAX_PROVIDER_DESTINATION_NAME_CHARS, PROVIDER_FOLDER
        await _account("microsoft", "oauth2", "ms")
        await _account("imap", "password", "im")
        long_name = "x" * (MAX_PROVIDER_DESTINATION_NAME_CHARS + 1)
        _fake_graph(monkeypatch, [("proj-1", "Projects"), ("long-id", long_name)], [])
        _grant(monkeypatch)
        base = {"name": "Move", "account_id": "ms", "sender_domain": "example.org"}
        # The stored name comes from the inventory, not from the request.
        rule = await create_rule(RuleIn(**base, provider_folder=PROVIDER_FOLDER + "proj-1", provider_folder_name="Forged"))
        assert rule.provider_folder == PROVIDER_FOLDER + "proj-1" and rule.provider_folder_name == "Projects"
        listed = next(folder for folder in await list_provider_folders("ms") if folder.name == long_name)
        saved = await update_rule(rule.id, RuleUpdate(**base, expected_version=rule.version,
                                                      provider_folder=listed.key, provider_folder_name=listed.name))
        assert saved.provider_folder == listed.key
        assert saved.provider_folder_name == long_name[:MAX_PROVIDER_DESTINATION_NAME_CHARS - 1] + "…"
        rule = saved
        # A key that is not in the live inventory is refused on create and on update.
        with pytest.raises(HTTPException) as error:
            await create_rule(RuleIn(**base, provider_folder=PROVIDER_FOLDER + "missing", provider_folder_name="X"))
        assert error.value.status_code == 422 and error.value.detail["code"] == "provider_destination_not_found"
        with pytest.raises(HTTPException) as error:
            await update_rule(rule.id, RuleUpdate(**base, expected_version=rule.version,
                                                  provider_folder=PROVIDER_FOLDER + "missing", provider_folder_name="X"))
        assert error.value.status_code == 422 and error.value.detail["code"] == "provider_destination_not_found"
        # Re-scoping to another account while keeping the stored key is refused, also when only a
        # name field is supplied; the accessor compares with the saved rule.
        with pytest.raises(ValueError):
            await mail_rule.update(rule.id, rule.version, account_id="im", provider_folder_name="Projects")
        with pytest.raises(HTTPException) as error:
            await update_rule(rule.id, RuleUpdate(**{**base, "account_id": "im"}, expected_version=rule.version,
                                                  provider_folder=listed.key,
                                                  provider_folder_name=listed.name))
        assert error.value.status_code == 422 and error.value.detail["code"] == "rule_invalid"
    asyncio.run(run())


def test_deleting_a_label_disables_a_rule_that_referenced_it(pg_db):
    async def run():
        from db.accessors import mail_filing, mail_rule
        label = await mail_filing.create_destination("Work", "label")
        rule = await mail_rule.create(name="Archive", sender_domain="example.org", label_ids=[label.id], archive=True)
        await mail_filing.delete_destination(label.id)
        changed = await mail_rule.get(rule.id)
        # Deleting a referenced destination disables the rule, even when another action remains.
        assert changed.label_ids == [] and changed.archive and not changed.is_active
    asyncio.run(run())
