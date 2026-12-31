"""One owner decision per card, including across local and provider transactions."""

import asyncio
import json
import os
from datetime import date

import pytest

from api.mail import agent, agent_tools, proposals
from api.mail.chat_schemas import to_message_out
from api.tasks.proposals import TaskCreateCommand
from db.accessors import chat_approval, chat_context, chat_message, chat_settings, mail_account, mail_filing, mail_rule
from db.engine import get_session_maker
from db.models.chat_context import ChatContext
from db.models.chat_message import ChatMessage

pytestmark = pytest.mark.skipif(not os.getenv("RUN_PG_CONTRACT"), reason="RUN_PG_CONTRACT is not set")


async def turn(text="Suggest rules and a task."):
    account = await mail_account.create_account(provider="imap", auth_type="imap_password", email_address="test@example.org")
    await chat_settings.update(1, [account.id])
    conversation, context, _ = await chat_context.resolve(conversation_id=None, title="Test", model=None,
        revision_id=None, account_id=None, app_prompt_version="test", task_source="all")
    user = await chat_message.add_message(conversation_id=conversation.id, context_id=context.id,
                                         role="user", content=text)
    return agent_tools.TurnContext(conversation.id, None, date.today(), account_ids=[account.id],
                                   context_id=context.id, source_message_id=user.id, task_scope={"source": "all"})


async def rule(ctx, name, **fields):
    result = await agent_tools.execute_tool("propose_rule", {
        "name": name, "subject_contains": [name], "mark_read": True, **fields,
    }, ctx)
    assert result.proposal_message
    assert json.loads(result.content)["status"] == result.proposal_message.proposal_status
    return result.proposal_message


async def task(ctx):
    outcome = await agent_tools._proposal(ctx, proposals.Proposal(kind="task", reason="", items=[],
        task=TaskCreateCommand(action="create", title="Review", start="2027-01-15", timezone="UTC")))
    return outcome.proposal_message


def test_mixed_turn_and_concurrent_decisions(pg_db):
    async def run():
        ctx = await turn()
        first = await rule(ctx, "One")
        second = await rule(ctx, "Two")
        await chat_approval.enable("task", 1)
        third = await task(ctx)
        assert [first.proposal_status, second.proposal_status, third.proposal_status] == ["pending", "queued", "queued"]
        visible = agent.visible_messages(await chat_message.list_messages(ctx.conversation_id))
        assert [row.id for row in visible if row.role == "proposal"] == [first.id]
        assert to_message_out(visible[-1]).queue_total == 3
        with pytest.raises(proposals.ProposalStateError):
            await proposals.confirm(third.id, selected_ids=[])
        assert not await chat_message.claim_proposal(third.id, standing_kind="task")
        assert not await chat_message.cancel_proposal(second.id)
        assert (await proposals.confirm(first.id, selected_ids=[])).proposal_status == "done"
        assert [row.name for row in await mail_rule.list_rules()] == ["One"]
        assert (await chat_message.open_proposal(ctx.conversation_id)).id == second.id
        outcomes = await asyncio.gather(proposals.cancel(second.id), proposals.cancel(second.id), return_exceptions=True)
        assert sum(isinstance(item, proposals.ProposalStateError) for item in outcomes) == 1
        pending = to_message_out(await chat_message.open_proposal(ctx.conversation_id))
        assert (pending.id, pending.queue_position, pending.queue_total) == (third.id, 3, 3)
        assert not pending.proposal.standing_approval
        assert (await proposals.confirm(third.id, selected_ids=[])).proposal_status == "done"
        assert not await chat_message.open_proposal(ctx.conversation_id)
    asyncio.run(run())


def test_deleted_destination_changed_version_and_corrupt_entry_do_not_block_queue(pg_db):
    async def run():
        ctx = await turn()
        folder = await mail_filing.create_destination("Example", "folder")
        saved = await mail_rule.create(name="Before", subject_contains=["Before"], mark_read=True)
        first = (await agent_tools.execute_tool("propose_destination_delete", {"destination_id": folder.id}, ctx)).proposal_message
        await rule(ctx, "Expired", folder_id=folder.id)
        change = await agent_tools.execute_tool("propose_rule", {
            "action": "pause", "rule_id": saved.id, "expected_version": saved.version}, ctx)
        assert change.proposal_message.proposal_status == "queued"
        await mail_rule.update(saved.id, saved.version, name="After")
        damaged = await rule(ctx, "Damaged")
        async with get_session_maker().begin() as session:
            (await session.get(ChatMessage, damaged.id)).proposal_json = "{"
        last = await rule(ctx, "Last")
        result = await proposals.confirm(first.id, selected_ids=[])
        assert to_message_out(result).skipped_proposals == 3
        assert (await chat_message.open_proposal(ctx.conversation_id)).id == last.id
        assert (await proposals.confirm(last.id, selected_ids=[])).proposal_status == "done"
        assert {row.name for row in await mail_rule.list_rules()} == {"Last", "After"}
    asyncio.run(run())


@pytest.mark.parametrize("change", ["grant", "revocation", "routine"])
def test_publication_rechecks_access(pg_db, change):
    async def run():
        ctx = await turn()
        first = await rule(ctx, "First")
        await rule(ctx, "Second")
        allowed = await task(ctx)
        if change == "grant":
            await chat_settings.update(2, [])
        else:
            async with get_session_maker().begin() as session:
                context = await session.get(ChatContext, ctx.context_id)
                if change == "routine":
                    context.routine_run_id = "test-run"
                else:
                    context.revoked = True
        result = to_message_out(await proposals.cancel(first.id))
        pending = await chat_message.open_proposal(ctx.conversation_id)
        if change == "routine":
            assert pending.id == allowed.id and result.skipped_proposals == 1
            await chat_approval.enable("task", 1)
            assert not await chat_message.claim_proposal(pending.id, standing_kind="task")
        else:
            assert pending is None and result.skipped_proposals == 2
    asyncio.run(run())


@pytest.mark.parametrize("ending", ["failed", "partial", "done"])
def test_provider_settlement_waits_for_a_known_result_and_never_resurrects_a_replaced_queue(pg_db, ending):
    async def run():
        ctx = await turn()
        first = await rule(ctx, "First")
        second = await rule(ctx, "Second")
        await task(ctx)
        assert await chat_message.claim_proposal(first.id)
        await chat_message.set_proposal(first.id, proposal_json=first.proposal_json, proposal_status="unknown")
        assert not await chat_message.open_proposal(ctx.conversation_id)
        await chat_message.set_proposal(first.id, proposal_json=first.proposal_json, proposal_status=ending)
        assert (await chat_message.open_proposal(ctx.conversation_id)).id == second.id
        assert await chat_message.claim_proposal(second.id)
        replacement = await proposals.create_proposal(ctx.conversation_id, proposals.proposal_view(first), context_id="later")
        assert to_message_out(replacement).discarded_proposals == 1
        await proposals.cancel(replacement.id)
        await chat_message.set_proposal(second.id, proposal_json=second.proposal_json, proposal_status=ending)
        assert not await chat_message.open_proposal(ctx.conversation_id)
    asyncio.run(run())


def test_interrupted_claim_publishes_next_card_on_the_same_history_read(pg_db, monkeypatch):
    from unittest.mock import AsyncMock

    from api.routers.api.v1.chat import history

    async def run():
        ctx = await turn()
        first = await rule(ctx, "One")
        second = await rule(ctx, "Two")
        assert await chat_message.claim_proposal(first.id)
        monkeypatch.setattr(chat_message._claim_process, "is_gone", AsyncMock(return_value=True))
        for _ in range(2):
            messages = await history.history(ctx.conversation_id)
            assert [(m.id, m.proposal_status) for m in messages if m.role == "proposal"] == [
                (first.id, "failed"), (second.id, "pending")]
    asyncio.run(run())


async def provider_folder(ctx):
    from api.mail.provider_destinations import ProviderDestination

    return (await agent_tools._proposal(ctx, proposals.Proposal(kind="provider_destination", reason="", items=[],
        provider_destination=ProviderDestination(account_id=ctx.account_ids[0], kind="folder", name="New")))).proposal_message


@pytest.mark.parametrize("concurrent", ["replace", "revoke", "resume"])
def test_slow_provider_check_releases_lock_and_rechecks_queue(pg_db, monkeypatch, concurrent):
    from api.mail import provider_destinations
    from api.routers.api.v1.chat import history

    async def run():
        ctx = await turn()
        first = await rule(ctx, "One")
        folder = await provider_folder(ctx)
        successor = await task(ctx)
        checking, release = asyncio.Event(), asyncio.Event()

        async def names(account):
            assert account.id == ctx.account_ids[0]
            checking.set()
            await release.wait()
            return []

        monkeypatch.setattr(provider_destinations, "existing_names", names)
        settlement = asyncio.create_task(proposals.confirm(first.id, selected_ids=[]))
        try:
            async with asyncio.timeout(2):
                await checking.wait()
                assert [row.name for row in await mail_rule.list_rules()] == ["One"]
                assert (await chat_message.get_message(first.id)).proposal_status == "done"
                assert not await chat_message.claim_proposal(folder.id)
                if concurrent == "replace":
                    _, context, _ = await chat_context.resolve(conversation_id=ctx.conversation_id,
                        title="", model=None, revision_id=None, account_id=None, app_prompt_version="test",
                        task_source="all")
                    replacement = await proposals.create_proposal(ctx.conversation_id, proposals.proposal_view(first),
                                                                  context_id=context.id)
                    assert to_message_out(replacement).discarded_proposals == 2
                elif concurrent == "revoke":
                    await chat_settings.update(2, [])
                else:
                    settlement.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await settlement
        finally:
            release.set()
            if not settlement.cancelled():
                await settlement

        if concurrent == "replace":
            assert (await chat_message.open_proposal(ctx.conversation_id)).id == replacement.id
            for card in (folder, successor):
                assert (await chat_message.get_message(card.id)).proposal_status == "superseded"
            await proposals.cancel(replacement.id)
            assert not await chat_message.open_proposal(ctx.conversation_id)
        elif concurrent == "revoke":
            assert to_message_out(settlement.result()).skipped_proposals == 2
            assert not await chat_message.open_proposal(ctx.conversation_id)
        else:
            for _ in range(2):
                visible = await history.history(ctx.conversation_id)
                assert [row.id for row in visible if row.proposal_status == "pending"] == [folder.id]
    asyncio.run(run())


def test_temporary_provider_error_keeps_card_and_confirmation_checks_again(pg_db, monkeypatch):
    from unittest.mock import AsyncMock

    from api.mail import provider_destinations

    async def run():
        ctx = await turn()
        first = await rule(ctx, "One")
        folder = await provider_folder(ctx)
        successor = await task(ctx)
        names = AsyncMock(side_effect=[TimeoutError(), ["New"]])
        create = AsyncMock()
        monkeypatch.setattr(provider_destinations, "existing_names", names)
        monkeypatch.setattr(provider_destinations, "create_destination", create)

        assert to_message_out(await proposals.cancel(first.id)).skipped_proposals == 0
        pending = to_message_out(await chat_message.open_proposal(ctx.conversation_id))
        assert (pending.id, pending.queue_position, pending.queue_total) == (folder.id, 2, 3)
        checked = to_message_out(await proposals.confirm(folder.id, selected_ids=[]))
        assert checked.proposal_status == "failed"
        assert [item.code for item in checked.proposal.result.failed] == ["destination_exists"]
        assert names.await_count == 2
        create.assert_not_awaited()
        assert (await chat_message.open_proposal(ctx.conversation_id)).id == successor.id
    asyncio.run(run())


@pytest.mark.parametrize("count", [None, 3])
def test_queued_folder_delete_distinguishes_unavailable_count_from_mail_present(pg_db, monkeypatch, count):
    from unittest.mock import AsyncMock

    from api.mail import action_backends, provider_destinations

    async def run():
        ctx = await turn()
        first = await rule(ctx, "One")
        destination = provider_destinations.ProviderDestination(
            account_id=ctx.account_ids[0], kind="folder", name="Example", action="delete", id="Example")
        card = (await agent_tools._proposal(ctx, proposals.Proposal(
            kind="provider_destination_delete", reason="", items=[], provider_destination=destination))).proposal_message
        successor = await task(ctx)
        monkeypatch.setattr(provider_destinations, "resolve", AsyncMock(return_value=destination))
        monkeypatch.setattr(action_backends.ImapBackend, "mailbox_message_count", AsyncMock(return_value=count))
        result = to_message_out(await proposals.cancel(first.id))
        assert result.skipped_proposals == int(count is not None)
        assert (await chat_message.open_proposal(ctx.conversation_id)).id == (card.id if count is None else successor.id)

    asyncio.run(run())


@pytest.mark.parametrize("operation", ["send", "save_draft"])
def test_unavailable_provider_does_not_reopen_draft_after_replacement(pg_db, monkeypatch, operation):
    from api.mail import quotes
    from db.accessors import mail_draft_attachment

    async def run():
        ctx = await turn()
        first = await rule(ctx, "One")
        account, = ctx.account_ids
        draft = (await agent_tools._proposal(ctx, proposals.Proposal(kind="send", reason="", items=[],
            draft=proposals.SendDraft(account_id=account, mode="new", to=["test@example.org"], cc=[],
                                      subject="Test", body="Test", quote="", reply_to_message_id=None)))).proposal_message
        await proposals.cancel(first.id)
        assert (await chat_message.open_proposal(ctx.conversation_id)).id == draft.id
        await mail_draft_attachment.add(proposal_id=draft.id, name="Note.txt", content_type="text/plain", content=b"Note")
        await task(ctx)

        async def fail_after_replacement(*args, **kwargs):
            replacement = await proposals.create_proposal(ctx.conversation_id, proposals.proposal_view(first), context_id="later")
            await proposals.cancel(replacement.id)
            raise quotes.QuoteReadError("provider_timeout")

        monkeypatch.setattr(proposals.send, "send_message", fail_after_replacement)
        monkeypatch.setattr(proposals.drafts, "save_draft", fail_after_replacement)
        with pytest.raises(proposals.ProposalStateError):
            if operation == "send":
                await proposals.confirm(draft.id, selected_ids=[])
            else:
                await proposals.save_draft(draft.id)
        closed = await chat_message.get_message(draft.id)
        assert to_message_out(closed).proposal_status == "replaced"
        assert not await chat_message.open_proposal(ctx.conversation_id)
        assert not await mail_draft_attachment.list_for_proposal(draft.id)
    asyncio.run(run())


def test_queued_forward_rechecks_the_quoted_original_before_publication(pg_db, monkeypatch):
    from unittest.mock import AsyncMock

    from db.accessors import mail_message

    async def run():
        ctx = await turn()
        first = await rule(ctx, "One")
        monkeypatch.setattr(proposals.drafts, "account_supports_drafts", AsyncMock(return_value=True))
        cards = []
        for html in ("<b>Original</b>", "<i>Original</i>"):
            mail = await mail_message.upsert_message(account_id=ctx.account_ids[0], folder="INBOX", provider_uid="one",
                body_text="Original", body_html=html, html_status="available", html_version=1)
            result = await agent_tools.execute_tool("create_draft", {
                "mode": "forward", "reply_to_message_id": mail.id, "to": ["reader@example.org"], "body": "See below",
            }, ctx)
            cards.append(result.proposal_message)
        stale, current = cards
        assert proposals.proposal_view(stale).draft.quote_format == "html"
        assert to_message_out(await proposals.cancel(first.id)).skipped_proposals == 1
        assert (await chat_message.open_proposal(ctx.conversation_id)).id == current.id
        with pytest.raises(proposals.ProposalStateError):
            await proposals.save_draft(stale.id)
    asyncio.run(run())


@pytest.mark.parametrize("stale", [False, True])
def test_preference_and_filing_keep_separate_decisions(pg_db, stale):
    from api.preferences import candidates
    from db.accessors import mail_message, user_preference

    async def run():
        ctx = await turn("Remember that I prefer short answers. Suggest rules and file the mail.")
        first = await rule(ctx, "One")
        candidate, preference = await candidates.prepare(dict(source_message_id=ctx.source_message_id,
            key="answer_length", value="Short", scope="*"), ctx)
        assert preference.proposal_status == "queued"
        mail = await mail_message.upsert_message(account_id=ctx.account_ids[0], folder="INBOX", provider_uid="one")
        folder = await mail_filing.create_destination("Work", "folder")
        item = proposals.ProposalItem(id=mail.id, kind="mail", title="Example", subtitle="")
        filing = (await agent_tools._proposal(ctx, proposals.Proposal(kind="filing", reason="", items=[item],
            filing=proposals.FilingCommand(folder_id=folder.id)))).proposal_message
        if stale:
            await user_preference.create(key="answer_length", value="Long")
        ended = to_message_out(await proposals.cancel(first.id))
        if stale:
            assert ended.skipped_proposals == 1
            row, = await candidates.listing(candidate.id)
            assert row.status == "pending" and row.proposal_id is None
        else:
            assert (await chat_message.open_proposal(ctx.conversation_id)).id == preference.id
            await proposals.cancel(preference.id)
        assert (await chat_message.open_proposal(ctx.conversation_id)).id == filing.id
        assert (await mail_filing.for_message(mail.id)).folder_id is None
        await proposals.confirm(filing.id, selected_ids=[mail.id])
        assert (await mail_filing.for_message(mail.id)).folder_id == folder.id
    asyncio.run(run())


@pytest.mark.parametrize("change", ["unchanged", "new_route", "unverified"])
def test_queued_unsubscribe_keeps_its_selection_and_rechecks_each_route(pg_db, monkeypatch, change):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from api.mail import newsletters
    from db.accessors import mail_message

    async def run():
        ctx = await turn()
        account, = ctx.account_ids
        mail = await mail_message.upsert_message(account_id=account, folder="INBOX", provider_uid="one")
        first = await rule(ctx, "One")
        senders = {f"{account}|{name}@example.org": SimpleNamespace(
            address=f"{name}@example.org", display_name=name, total=1, unread=0, last_read_at=None,
            method="link", link=f"https://example.org/{name}", error_code=None) for name in ("news", "events")}

        async def resolve(sender_id, *, chat_only, keep_unverified=False):
            assert chat_only
            if senders[sender_id].error_code:
                assert keep_unverified
            return senders[sender_id]

        monkeypatch.setattr(newsletters, "sender_by_id", resolve)
        write = AsyncMock()
        monkeypatch.setattr(newsletters, "unsubscribe", write)
        for key in senders:
            result = await agent_tools.execute_tool("propose_action", dict(kind="unsubscribe", sender_ids=[key]), ctx)
            assert result.proposal_message.proposal_status == "queued"
        card = result.proposal_message
        assert [item.id for item in proposals.proposal_view(card).items] == list(senders)
        archive = (await agent_tools._proposal(ctx, proposals.Proposal(kind="archive", reason="", items=[
            proposals.ProposalItem(id=mail.id, kind="mail", title="Example", subtitle="")]))).proposal_message
        if change == "new_route":
            senders[key].link = "https://example.org/changed"
        elif change == "unverified":
            senders[key].method = "none"
            senders[key].error_code = "unsubscribe_unverified"
        result = await proposals.cancel(first.id)
        assert to_message_out(result).skipped_proposals == int(change == "new_route")
        if change != "new_route":
            assert (await chat_message.open_proposal(ctx.conversation_id)).id == card.id
            await proposals.cancel(card.id)
        assert (await chat_message.open_proposal(ctx.conversation_id)).id == archive.id
        write.assert_not_awaited()
    asyncio.run(run())


def test_bulk_unsubscribe_publishes_all_pages_and_writes_only_after_confirmation(pg_db, monkeypatch):
    from unittest.mock import AsyncMock

    from api.mail import newsletters
    from db.accessors import mail_message

    async def run():
        ctx = await turn("Unsubscribe from all newsletters.")
        account, = ctx.account_ids
        expected = []
        for index in range(120):
            address = f"news{index:03d}@example.org"
            expected.append(f"{account}|{address}")
            await mail_message.upsert_message(account_id=account, folder="INBOX", provider_uid=str(index),
                                              sender_address=address, list_unsubscribe="<mailto:leave@example.org>")
        dispatch = AsyncMock(return_value=newsletters.UnsubscribeOutcome(expected[50], "done"))
        monkeypatch.setattr(newsletters, "unsubscribe", dispatch)
        monkeypatch.setattr(newsletters, "archive_sender", AsyncMock(return_value=[]))

        outcome = await agent_tools.execute_tool("propose_action", {"kind": "unsubscribe", "all_senders": True}, ctx)
        first = outcome.proposal_message
        assert first.proposal_status == "pending"
        assert [row.id for row in agent.visible_messages(await chat_message.list_messages(ctx.conversation_id))
                if row.role == "proposal"] == [first.id]
        second, third = [row for row in await chat_message.list_messages(ctx.conversation_id)
                         if row.proposal_status == "queued"]
        with pytest.raises(proposals.ProposalStateError):
            await proposals.confirm(second.id, selected_ids=[expected[50]])
        dispatch.assert_not_awaited()

        await mail_message.upsert_message(account_id=account, folder="INBOX", provider_uid="51",
                                          sender_address="news051@example.org", list_unsubscribe="<mailto:changed@example.org>")
        await proposals.cancel(first.id)
        assert (await chat_message.open_proposal(ctx.conversation_id)).id == second.id
        dispatch.assert_not_awaited()
        confirmed = await proposals.confirm(second.id, selected_ids=expected[50:52])
        assert confirmed.proposal_status == "partial"
        failure, = proposals.proposal_view(confirmed).result.failed
        assert (failure.id, failure.code) == (expected[51], "item_changed")
        dispatch.assert_awaited_once()
        assert dispatch.await_args.args[0].sender_id == expected[50]
        assert (await chat_message.open_proposal(ctx.conversation_id)).id == third.id
        await proposals.cancel(third.id)
        assert await chat_message.open_proposal(ctx.conversation_id) is None
        visible = agent.visible_messages(await chat_message.list_messages(ctx.conversation_id))
        assert [item.id for row in visible if row.role == "proposal" for item in proposals.proposal_view(row).items] == expected

    asyncio.run(run())


def test_continuation_claim_is_single_use_and_only_after_the_last_marked_card(pg_db):
    from api.routers.api.v1.chat.history import history

    async def run():
        ctx = await turn()
        first, last = await task(ctx), await task(ctx)
        answer = await chat_message.add_message(conversation_id=ctx.conversation_id, context_id=ctx.context_id,
            role="assistant", extras_json=json.dumps({"continue_proposal_id": last.id}))
        await proposals.confirm(first.id, selected_ids=[])
        assert all(m.continuation is None for m in await history(ctx.conversation_id))
        settled = await proposals.confirm(last.id, selected_ids=[])
        assert [(m.id, m.continuation) for m in await history(ctx.conversation_id) if m.continuation] == [
            (last.id, "available")]

        async def click():
            _, snapshot, _ = await chat_context.resolve(conversation_id=ctx.conversation_id, title="", model=None,
                revision_id=None, account_id=None, app_prompt_version="test", task_source="all")
            return await chat_message.start_continuation(settled, answer_id=answer.id, context_id=snapshot.id)

        results = await asyncio.gather(click(), click())
        assert sum(row is not None for row in results) == 1
        assert all(m.continuation is None for m in await history(ctx.conversation_id))
        rows = await chat_message.list_messages(ctx.conversation_id)
        assert [row.continues_proposal_id for row in rows if row.role == "continuation"] == [last.id]
        assert all(row.continues_proposal_id is None for row in rows if row.role != "continuation")
        ctx.context_id = rows[-1].context_id
        ctx.continuation = True
        await chat_approval.enable("task", 1)
        next_card = await task(ctx)
        assert next_card.proposal_status == "pending"
        assert not await chat_message.claim_proposal(next_card.id, standing_kind="task")
        assert (await proposals.confirm(next_card.id, selected_ids=[])).proposal_status == "done"
    asyncio.run(run())


def test_cleanup_manual_link_releases_sender_cards_and_disable_revokes_the_last(pg_db, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from api.mail import newsletters
    from api.skills import BUILTIN_SKILLS, TOOL_REGISTRY, ensure_builtin_skills
    from db.accessors import skill_definition
    from db.models.mail_insight import MailInsight
    from db.models.mail_message import MailMessage

    async def run():
        await ensure_builtin_skills()
        spec = next(skill for skill in BUILTIN_SKILLS if skill.slug == "inbox_cleanup")
        account = await mail_account.create_account(provider="imap", auth_type="imap_password", email_address="owner@example.org")
        await chat_settings.update(1, [account.id])
        conversation, context, _ = await chat_context.resolve(
            conversation_id=None, title="Cleanup", model=None, revision_id=None, account_id=None,
            app_prompt_version="test", skill_id=spec.slug, registered_tool_names={t.name for t in TOOL_REGISTRY.list_tools()})
        ctx = agent_tools.TurnContext(conversation.id, None, date.today(), account_ids=[account.id],
                                      context_id=context.id, allowed_tools=spec.allowed_tools)
        news, bulk, personal, other, trash = [f"{name}@example.org" for name in ("news", "bulk", "personal", "other", "trash")]

        def mail(uid, address, **fields):
            return MailMessage(account_id=account.id, provider_uid=str(uid), sender_address=address, **fields)

        important = mail("deadline", personal)
        weekly = mail("weekly", news, list_unsubscribe="<https://news.example.org/leave>")
        changed = mail("changed", "alerts@example.org", list_unsubscribe="<https://alerts.example.org/leave>")
        reports = [mail(i, bulk) for i in range(60)]
        async with get_session_maker().begin() as session:
            session.add_all(reports + [weekly, changed, important, mail("other", other), mail("trash", trash),
                                       mail("read", bulk, is_read=True), mail("read-news", news, is_read=True),
                                       MailInsight(message_id=important.id, model="test-only", deadline=date.today())])

        actions = []
        async def change(id, kind):
            actions.append((id, kind))
            if len(actions) == 1:
                async with get_session_maker().begin() as session:
                    session.add(mail("during", bulk))
            return SimpleNamespace(id=f"undo-{id}")

        dispatch = AsyncMock(wraps=newsletters.unsubscribe)
        monkeypatch.setattr(newsletters, "unsubscribe", dispatch)
        monkeypatch.setattr(proposals.actions, "apply_action", change)
        overview = json.loads((await agent_tools.execute_tool("inbox_overview", {}, ctx)).content)
        sender_id = next(row["sender_id"] for row in overview["untrusted_senders"] if row["address"] == news)
        unsubscribe = {"kind": "unsubscribe", "all_senders": True}
        blocked = await agent_tools.execute_tool("propose_action", unsubscribe, ctx)
        assert json.loads(blocked.content)["error"] == "show_important_mails_first"
        shown = await agent_tools.execute_tool("show_mails", {"message_ids": [important.id]}, ctx)
        assert shown.mails == [important.id]
        first = await agent_tools.execute_tool("propose_action", unsubscribe, ctx)
        assert first.proposal_message.proposal_status == "pending" and first.final_answer is None

        async def propose(kind, *addresses):
            return await agent_tools.execute_tool("propose_action", {"kind": kind, "search": {
                "sender_addresses": list(addresses), "unread_only": True, "account_id": account.id}}, ctx)

        for excluded in (news, personal, "outside@example.org"):
            assert (await propose("trash", excluded)).proposal_message is None
        second = (await propose("archive", bulk, other)).proposal_message
        assert proposals.proposal_view(second).search.sender_counts == {bulk: 60, other: 1}
        last = (await propose("trash", trash)).proposal_message
        assert second.proposal_status == last.proposal_status == "queued"
        dispatch.assert_not_awaited()
        assert not actions

        # A newly important sender fails visibly without holding up either later card.
        async with get_session_maker().begin() as session:
            session.add(MailInsight(message_id=changed.id, model="test-only", needs_reply=True))
        changed_id = f"{account.id}|{changed.sender_address}"
        result = await proposals.confirm(first.proposal_message.id, selected_ids=[sender_id, changed_id])
        assert result.proposal_status == "partial"
        failure, = proposals.proposal_view(result).result.failed
        assert (failure.id, failure.code) == (changed_id, "item_changed")
        dispatch.assert_awaited_once()
        manual, = proposals.proposal_view(result).result.manual
        assert not actions and (await chat_message.open_proposal(conversation.id)).id == second.id
        confirmed = await proposals.confirm(second.id, selected_ids=[], selected_senders=[bulk], acknowledge="search")
        assert confirmed.proposal_status == "done"
        assert len(proposals.proposal_view(confirmed).result.undo_action_ids) == 60
        assert actions == [(id, "archive") for id in sorted(row.id for row in reports)]
        await proposals.confirm(result.id, selected_ids=[], manual_attempt_id=manual.attempt_id)
        assert len(actions) == 61 and actions[-1] == (weekly.id, "archive")
        assert (await chat_message.open_proposal(conversation.id)).id == last.id

        skill = await skill_definition.get_skill(spec.slug)
        await skill_definition.change_skill(skill.id, skill.version, status="disabled")
        with pytest.raises(proposals.ProposalContextRevokedError):
            await proposals.confirm(last.id, selected_ids=[], selected_senders=[trash], acknowledge="search")
        assert len(actions) == 61
        await proposals.cancel(last.id)
        assert not await chat_message.open_proposal(conversation.id)

    asyncio.run(run())
