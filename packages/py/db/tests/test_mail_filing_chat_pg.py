"""Confirmed chat filing stays within its saved mail grant."""

import asyncio
import os

import pytest

pytestmark = pytest.mark.skipif(not os.getenv("RUN_PG_CONTRACT"), reason="RUN_PG_CONTRACT is not set")


def test_filing_card_is_atomic_and_checks_saved_account_scope(pg_db):
    async def run():
        from api.mail import proposals
        from db.accessors import chat_context, chat_settings, mail_filing, mail_message
        from db.engine import get_session_maker
        from db.models.mail_account import MailAccount

        a = MailAccount(provider="google", auth_type="oauth2", email_address="a@example.test")
        b = MailAccount(provider="google", auth_type="oauth2", email_address="b@example.test")
        async with get_session_maker().begin() as session:
            session.add(a); session.add(b)
        await chat_settings.update(1, [a.id])
        conversation, context, _ = await chat_context.resolve(conversation_id=None, title="Test", model=None, revision_id=None,
            account_id=a.id, app_prompt_version="test-only")
        first = await mail_message.upsert_message(account_id=a.id, folder="INBOX", provider_uid="one")
        foreign = await mail_message.upsert_message(account_id=b.id, folder="INBOX", provider_uid="two")
        folder = await mail_filing.create_destination("Projects", "folder")
        items = [proposals.ProposalItem(id=first.id, kind="mail", title="First", subtitle=""),
                 proposals.ProposalItem(id=foreign.id, kind="mail", title="Foreign", subtitle="")]
        card = await proposals.create_proposal(conversation.id, proposals.Proposal(kind="filing", reason="File", items=items,
            filing=proposals.FilingCommand(folder_id=folder.id)), context_id=context.id)
        with pytest.raises(proposals.ProposalContextRevokedError):
            await proposals.confirm(card.id, selected_ids=[first.id, foreign.id])
        assert (await mail_filing.for_message(first.id)).folder_id is None
        assert (await mail_filing.for_message(foreign.id)).folder_id is None
        done = await proposals.confirm(card.id, selected_ids=[first.id])
        assert done.proposal_status == "done"
        assert (await mail_filing.for_message(first.id)).folder_id == folder.id
        with pytest.raises(proposals.ProposalStateError):
            await proposals.confirm(card.id, selected_ids=[first.id])

    asyncio.run(run())


def test_rule_card_requires_confirmation_and_cannot_exceed_scope(pg_db):
    async def run():
        from api.mail import proposals
        from api.mail.rule_schemas import RuleIn
        from db.accessors import chat_context, chat_settings, mail_filing, mail_rule
        from db.engine import get_session_maker
        from db.models.mail_account import MailAccount

        a = MailAccount(provider="google", auth_type="oauth2", email_address="a@example.test")
        b = MailAccount(provider="google", auth_type="oauth2", email_address="b@example.test")
        async with get_session_maker().begin() as session:
            session.add(a); session.add(b)
        await chat_settings.update(1, [a.id])
        conversation, context, _ = await chat_context.resolve(conversation_id=None, title="Test", model=None, revision_id=None,
            account_id=a.id, app_prompt_version="test-only")
        folder = await mail_filing.create_destination("Projects", "folder")
        first = await mail_filing.create_destination("Important", "label")
        second = await mail_filing.create_destination("Work", "label")
        command = RuleIn(name="File", account_id=a.id, sender_domain="example.test", folder_id=folder.id, label_ids=[first.id, second.id])
        card = await proposals.create_proposal(conversation.id, proposals.Proposal(kind="rule", reason="Rule", items=[], rule=command), context_id=context.id)
        assert await mail_rule.list_rules() == []
        assert (await proposals.confirm(card.id, selected_ids=[])).proposal_status == "done"
        assert len(await mail_rule.list_rules()) == 1
        assert (await mail_rule.list_rules())[0].label_ids == [first.id, second.id]
        global_rule = command.model_copy(update={"account_id": None})
        card = await proposals.create_proposal(conversation.id, proposals.Proposal(kind="rule", reason="Rule", items=[], rule=global_rule), context_id=context.id)
        with pytest.raises(proposals.ProposalContextRevokedError):
            await proposals.confirm(card.id, selected_ids=[])
        assert len(await mail_rule.list_rules()) == 1

    asyncio.run(run())


def test_rule_tool_requires_explicit_current_user_request(pg_db):
    async def run():
        import json
        from datetime import date
        from api.mail.agent_tools import TurnContext, execute_tool
        from db.accessors import chat_context, chat_message, chat_settings, mail_filing
        from db.engine import get_session_maker
        from db.models.mail_account import MailAccount

        account = MailAccount(provider="google", auth_type="oauth2", email_address="a@example.test")
        async with get_session_maker().begin() as session:
            session.add(account)
        await chat_settings.update(1, [account.id])
        conversation, context, _ = await chat_context.resolve(conversation_id=None, title="Test", model=None, revision_id=None,
            account_id=account.id, app_prompt_version="test-only")
        folder = await mail_filing.create_destination("Projects", "folder")
        source = await chat_message.add_message(conversation_id=conversation.id, role="user", content="Summarize my email", context_id=context.id)
        ctx = TurnContext(conversation.id, account.id, date.today(), account_ids=[account.id], context_id=context.id, source_message_id=source.id)
        first = await mail_filing.create_destination("Important", "label")
        second = await mail_filing.create_destination("Work", "label")
        args = {"name": "Projects", "account_id": account.id, "sender_domain": "example.test", "folder_id": folder.id,
                "label_ids": [first.id, second.id], "reason": "Example"}
        denied = await execute_tool("propose_rule", args, ctx)
        assert denied.proposal_message is None
        assert json.loads(denied.content)["error"] == "explicit_rule_request_required"
        # The same words from an assistant answer, a tool result or another conversation stay out.
        for role, conversation_id, context_id in (
            ("assistant", conversation.id, context.id),
            ("tool", conversation.id, context.id),
        ):
            echoed = await chat_message.add_message(conversation_id=conversation_id, role=role,
                                                     content="Create a rule for these messages", context_id=context_id)
            ctx.source_message_id = echoed.id
            denied = await execute_tool("propose_rule", args, ctx)
            assert denied.proposal_message is None
            assert json.loads(denied.content)["error"] == "explicit_rule_request_required"
        other_conversation, other_context, _ = await chat_context.resolve(
            conversation_id=None, title="Other", model=None, revision_id=None,
            account_id=account.id, app_prompt_version="test-only")
        foreign = await chat_message.add_message(conversation_id=other_conversation.id, role="user",
                                                 content="Create a rule for these messages", context_id=other_context.id)
        ctx.source_message_id = foreign.id
        denied = await execute_tool("propose_rule", args, ctx)
        assert denied.proposal_message is None
        assert json.loads(denied.content)["error"] == "explicit_rule_request_required"
        # The same conversation under a different context stays out too: the gate reads only the
        # current stored user message of the same conversation and context.
        _, different_context, _ = await chat_context.resolve(
            conversation_id=conversation.id, title="Test", model=None, revision_id=None,
            account_id=account.id, app_prompt_version="test-only")
        stale = await chat_message.add_message(conversation_id=conversation.id, role="user",
                                               content="Create a rule for these messages", context_id=different_context.id)
        ctx.source_message_id = stale.id
        denied = await execute_tool("propose_rule", args, ctx)
        assert denied.proposal_message is None
        assert json.loads(denied.content)["error"] == "explicit_rule_request_required"
        request = await chat_message.add_message(conversation_id=conversation.id, role="user", content="Create a rule for these messages", context_id=context.id)
        ctx.source_message_id = request.id
        allowed = await execute_tool("propose_rule", args, ctx)
        assert allowed.proposal_message is not None
        assert allowed.proposal_message.proposal_status == "pending"
        assert json.loads(allowed.proposal_message.proposal_json)["rule"]["label_ids"] == [first.id, second.id]

    asyncio.run(run())


def test_filing_tool_opens_card_without_provider_write(pg_db):
    async def run():
        import json
        from datetime import date
        from api.mail.agent_tools import TurnContext, execute_tool
        from db.accessors import chat_context, chat_settings, mail_filing, mail_message
        from db.engine import get_session_maker
        from db.models.mail_account import MailAccount
        from db.models.mail_sync_state import MailSyncState
        from api.mail.connector_mailbox import encode

        account = MailAccount(provider="gmail", auth_type="mistral_connector", email_address="a@example.test")
        async with get_session_maker().begin() as session:
            session.add(account)
            session.add(MailSyncState(account_id=account.id, connector_verified=True,
                                      connector_cursor=encode(("named", "anchor", "proof"), "")))
        await chat_settings.update(1, [account.id])
        conversation, context, _ = await chat_context.resolve(conversation_id=None, title="Test", model=None, revision_id=None,
            account_id=account.id, app_prompt_version="test-only")
        from sqlalchemy import text
        async with get_session_maker().begin() as session:
            await session.execute(text("SELECT set_config('liam.verified_connector', :account, true)"), {"account": account.id})
            message = await mail_message.upsert_message(account_id=account.id, folder="INBOX", provider_uid="one", session=session)
        folder = await mail_filing.create_destination("Projects", "folder")
        ctx = TurnContext(conversation.id, account.id, date.today(), account_ids=[account.id], context_id=context.id)
        loaded = await mail_message.get_message(message.id)
        assert loaded is not None and loaded.account_id == account.id and not loaded.unverified_connector
        outcome = await execute_tool("propose_filing", {"message_ids": [message.id], "folder_id": folder.id, "reason": "File"}, ctx)
        assert json.loads(outcome.content).get("status") == "pending", outcome.content
        assert (await mail_filing.for_message(message.id)).folder_id is None
        from api.mail import proposals
        await proposals.confirm(outcome.proposal_message.id, selected_ids=[message.id])
        assert (await mail_filing.for_message(message.id)).folder_id == folder.id

    asyncio.run(run())


async def _rule_turn():
    from datetime import date

    from api.mail.agent_tools import TurnContext
    from db.accessors import chat_context, chat_message, chat_settings
    from db.engine import get_session_maker
    from db.models.mail_account import MailAccount

    owner = MailAccount(provider="google", auth_type="oauth2", email_address="a@example.test")
    other = MailAccount(provider="google", auth_type="oauth2", email_address="b@example.test")
    async with get_session_maker().begin() as session:
        session.add_all([owner, other])
    await chat_settings.update(1, [owner.id, other.id])
    conversation, context, _ = await chat_context.resolve(
        conversation_id=None, title="Test", model=None, revision_id=None,
        account_id=owner.id, app_prompt_version="test-only")
    source = await chat_message.add_message(conversation_id=conversation.id, role="user",
        content="Change the rule", context_id=context.id)
    return TurnContext(conversation.id, owner.id, date.today(), account_ids=[owner.id],
                       context_id=context.id, source_message_id=source.id), other.id


def test_rule_cards_target_the_listed_version_and_only_the_focused_account(pg_db):
    async def run():
        import json

        from fastapi import HTTPException

        from api.mail import proposals
        from api.mail.agent_tools import execute_tool
        from db.accessors import chat_message, mail_filing, mail_rule

        ctx, other = await _rule_turn()
        folder = await mail_filing.create_destination("Projects", "folder")
        values = dict(name="Projects", folder_id=folder.id, sender_domain="example.test", archive=True, position=5)
        rule = await mail_rule.create(account_id=ctx.account_id, **values)
        sibling = await mail_rule.create(account_id=ctx.account_id, **values)
        outside = await mail_rule.create(account_id=other, **values)
        global_rule = await mail_rule.create(**values)
        listed = json.loads((await execute_tool("list_rules", {}, ctx)).content)["untrusted_rules"]
        assert [row["id"] for row in listed] == [rule.id, sibling.id]
        for target in (outside, global_rule):
            response = await execute_tool("propose_rule", dict(action="delete", rule_id=target.id, expected_version=1), ctx)
            assert json.loads(response.content) == {"error": "rule_not_found"}

        async def propose(action, version, **edits):
            outcome = await execute_tool("propose_rule", dict(
                rule_id=rule.id, expected_version=version, action=action, reason="Test", **edits), ctx)
            card = outcome.proposal_message
            assert card.proposal_status == "pending"
            assert proposals.proposal_view(card).rule.previous.version == version
            assert (await mail_rule.get(rule.id)).version == version
            return card

        edits = {"position": 9, "name": "New", "newsletter": True, "except_subject_contains": ["Invoice", "Receipt"],
                 "sender_address": ["one@example.test", "two@example.test"]}
        for version, action in enumerate(("update", "pause", "resume", "delete"), 1):
            card = await propose(action, version, **(edits if action == "update" else {}))
            done = await proposals.confirm(card.id, selected_ids=[])
            assert done.proposal_status == "done" and proposals.proposal_view(done).result.rule_id == rule.id
            current = await mail_rule.get(rule.id)
            if action == "delete":
                assert current is None
            else:
                assert current.version == version + 1 and current.is_active == (action != "pause")
                assert current.name == "New" and current.position == 9 and current.archive
                assert current.newsletter and current.sender_address == edits["sender_address"]
                assert current.except_subject_contains == edits["except_subject_contains"]
            assert (await mail_rule.get(sibling.id)).version == 1
            with pytest.raises(proposals.ProposalStateError):
                await proposals.confirm(card.id, selected_ids=[])

        rule = sibling
        for version, action in enumerate(("update", "pause", "delete"), 1):
            card = await propose(action, version, **({"name": "Changed"} if action == "update" else {}))
            await mail_rule.update(rule.id, version, name="Concurrent")
            with pytest.raises(HTTPException) as conflict:
                await proposals.confirm(card.id, selected_ids=[])
            assert conflict.value.status_code == 409 and conflict.value.detail["code"] == "rule_version_conflict"
            current = await mail_rule.get(rule.id)
            assert current.version == version + 1 and current.name == "Concurrent" and current.is_active
            assert (await chat_message.get_message(card.id)).proposal_status == "pending"
            await proposals.cancel(card.id)

    asyncio.run(run())


def test_confirmation_rechecks_the_stored_rule_account_even_for_a_move_into_scope(pg_db):
    async def run():
        from api.mail import proposals
        from api.mail.rule_schemas import RuleCommand, RuleSnapshot
        from db.accessors import mail_filing, mail_rule

        ctx, other = await _rule_turn()
        folder = await mail_filing.create_destination("Projects", "folder")
        target = await mail_rule.create(name="Projects", account_id=other, folder_id=folder.id)
        previous = RuleSnapshot.model_validate(target, from_attributes=True)
        command = RuleCommand(action="update", previous=previous, name="Moved",
                              folder_id=folder.id, account_id=ctx.account_id)
        card = await proposals.create_proposal(ctx.conversation_id, proposals.Proposal(
            kind="rule", reason="Test", items=[], rule=command), context_id=ctx.context_id)
        with pytest.raises(proposals.ProposalContextRevokedError):
            await proposals.confirm(card.id, selected_ids=[])
        assert (await mail_rule.get(target.id)).account_id == other

    asyncio.run(run())


@pytest.mark.parametrize("kind", ["folder", "label"])
def test_rule_and_named_destination_commit_or_roll_back_together(pg_db, kind):
    async def run():
        from fastapi import HTTPException

        from api.mail import proposals
        from api.mail.agent_tools import execute_tool
        from db.accessors import chat_message, mail_filing, mail_rule

        ctx, _ = await _rule_turn()
        await mail_filing.create_destination("Projects", "folder" if kind == "label" else "label")
        args = dict(name="File", account_id=ctx.account_id, reason="Test",
                    new_destination={"name": "Projects", "kind": kind})
        # Lose another required target between draft and click. The insert of the named
        # destination must roll back when the rule's target check fails.
        existing = await mail_filing.create_destination("Work", "label")
        card = (await execute_tool("propose_rule", dict(args, label_ids=[existing.id]), ctx)).proposal_message
        await mail_filing.delete_destination(existing.id)
        with pytest.raises(HTTPException) as invalid:
            await proposals.confirm(card.id, selected_ids=[])
        assert invalid.value.detail["code"] == "rule_invalid"
        assert not await mail_rule.list_rules()
        assert len(await mail_filing.list_destinations()) == 1
        assert (await chat_message.get_message(card.id)).proposal_status == "pending"
        await proposals.cancel(card.id)

        for name in ("Projects", "PROJECTS"):
            args["new_destination"]["name"] = name
            card = (await execute_tool("propose_rule", args, ctx)).proposal_message
            assert card.proposal_status == "pending"
            done = await proposals.confirm(card.id, selected_ids=[])
            target, = [row for row in await mail_filing.list_destinations() if row.kind == kind]
            assert target.name == "Projects"
            rule = await mail_rule.get(proposals.proposal_view(done).result.rule_id)
            assert (rule.folder_id, rule.label_ids) == ((target.id, []) if kind == "folder" else (None, [target.id]))
        assert len(await mail_rule.list_rules()) == 2

    asyncio.run(run())


def test_list_filing_commits_progress_with_each_batch_and_rolls_back_a_lost_claim(pg_db, monkeypatch):
    async def run():
        from api.mail import proposals
        from db.accessors import chat_context, chat_message, chat_settings, mail_filing
        from db.engine import get_session_maker
        from db.models.mail_account import MailAccount
        from db.models.mail_message import MailMessage

        account = MailAccount(provider="google", auth_type="oauth2", email_address="test@example.org")
        ids = ["first", "second", "third"]
        async with get_session_maker().begin() as session:
            session.add(account)
            session.add_all([MailMessage(id=id, provider_uid=id, account_id=account.id) for id in ids])
        await chat_settings.update(1, [account.id])
        conversation, context, _ = await chat_context.resolve(conversation_id=None, title="Test", model=None,
            revision_id=None, account_id=account.id, app_prompt_version="test")
        folder = await mail_filing.create_destination("Filed", "folder")
        card = await proposals.create_proposal(conversation.id, proposals.Proposal(kind="filing", reason="Test",
            filing=proposals.FilingCommand(folder_id=folder.id),
            items=[proposals.ProposalItem(id=id, kind="mail", title="", subtitle="") for id in ids]),
            context_id=context.id)
        monkeypatch.setattr(proposals, "FILING_BATCH_SIZE", 1)
        batch = proposals._file_batch

        async def change_owner(claimed, *args):
            if args[-1] == ("second",):
                row = await chat_message.get_message(card.id)
                result = proposals.proposal_view(row).result
                assert (result.done, result.item_progress.processed, result.item_progress.total) == (1, 1, 3)
                assert (await mail_filing.for_message("first")).folder_id == folder.id
                await chat_message.set_proposal(row.id, proposal_status="partial", proposal_json=row.proposal_json)
            return await batch(claimed, *args)

        monkeypatch.setattr(proposals, "_file_batch", change_owner)
        with pytest.raises(proposals.ProposalStateError):
            await proposals.confirm(card.id, selected_ids=ids)
        stored = await chat_message.get_message(card.id)
        assert stored.proposal_status == "partial" and proposals.proposal_view(stored).result.done == 1
        assert (await mail_filing.for_message("second")).folder_id is None
        assert (await mail_filing.for_message("third")).folder_id is None

    asyncio.run(run())
