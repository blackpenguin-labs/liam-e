"""A standing approval confirms a freshly stored card through the confirm path, and nothing else does.

Mail actions and filing are covered here; calendar and Google Tasks cards sit with their own
suites (``test_calendar_proposals.py``, ``test_chat_google_tasks.py``), local tasks and the claim
itself with the live contracts (``packages/py/db/tests/test_chat_approval_pg.py``).
"""

import asyncio
import json
from datetime import date
from types import SimpleNamespace
from typing import get_args
from unittest.mock import AsyncMock, MagicMock

import pytest
from db.models.mail_account import ProviderActionUnsupported
from db.models.mail_message import MailMessage

from api.calendar import proposals as calendar_commands
from api.mail import proposals
from api.mail.agent_tools import TurnContext, execute_tool
from test_chat_proposals import draft, mail_proposal, store  # noqa: F401

pytestmark = pytest.mark.anyio


@pytest.fixture
def claims(store, standing_approvals, monkeypatch):  # noqa: F811
    """Every claim with its options. Like the real claim, one made without a click succeeds only
    while its kind is approved; ``claims.withdrawn`` stands for a turn-off that overtook it."""
    stored_claim = proposals.message_access.claim_proposal
    calls = SimpleNamespace(options=[], withdrawn=False)

    async def claim(proposal_id, **options):
        calls.options.append(options)
        kind = options.get("standing_kind")
        if kind is not None and (calls.withdrawn or kind not in standing_approvals):
            return None
        return await stored_claim(proposal_id, **options)

    monkeypatch.setattr(proposals.message_access, "claim_proposal", claim)
    monkeypatch.setattr(proposals.context_access, "is_live", AsyncMock(return_value=True))
    return calls


@pytest.fixture
def archive(monkeypatch):
    """Three indexed inbox mails and the archive action, which answers with an undo ID per mail."""
    async def get(message_id):
        return SimpleNamespace(id=message_id, account_id="account", folder="INBOX", unverified_connector=False)

    action = AsyncMock(side_effect=lambda message_id, kind: SimpleNamespace(id=f"undo-{message_id}"))
    monkeypatch.setattr(proposals.mail_access, "get_message", get)
    monkeypatch.setattr(proposals.actions, "apply_action", action)
    return action


async def test_without_an_approval_the_card_stays_pending(claims, archive):
    row = await proposals.create_proposal("chat", mail_proposal())
    same = await proposals.confirm_by_standing_approval(row)
    assert same.proposal_status == "pending"
    assert not claims.options
    archive.assert_not_awaited()


async def test_an_approved_archive_runs_everything_on_the_card_like_a_click(claims, archive, standing_approvals):
    standing_approvals.append("archive")
    row = await proposals.create_proposal("chat", mail_proposal(), context_id="live")
    done = await proposals.confirm_by_standing_approval(row)
    card = proposals.proposal_view(done)
    assert done.proposal_status == "done"
    assert (card.result.done, card.result.undo_action_ids) == (3, ["undo-0", "undo-1", "undo-2"])
    assert card.standing_approval is True and all(item.selected for item in card.items)
    # The one claim is the click's claim plus the approval check.
    assert claims.options == [{"required_accounts": set(), "mail_ids": {"0", "1", "2"}, "label_write": "archive", "standing_kind": "archive"}]


async def test_a_click_makes_no_standing_claim_and_is_not_recorded_as_one(claims, archive, standing_approvals):
    standing_approvals.append("archive")
    row = await proposals.create_proposal("chat", mail_proposal())
    done = await proposals.confirm(row.id, selected_ids=["1"])
    assert "standing_kind" not in claims.options[0]
    assert proposals.proposal_view(done).standing_approval is False


async def test_an_approval_covers_only_its_own_kind(claims, archive, standing_approvals):
    standing_approvals.append("trash")
    row = await proposals.create_proposal("chat", mail_proposal())
    assert (await proposals.confirm_by_standing_approval(row)).proposal_status == "pending"
    archive.assert_not_awaited()


async def test_a_settled_card_is_never_run(claims, archive, standing_approvals):
    standing_approvals.append("archive")
    row = await proposals.create_proposal("chat", mail_proposal())
    await proposals.cancel(row.id)
    assert (await proposals.confirm_by_standing_approval(row)).proposal_status == "cancelled"
    archive.assert_not_awaited()


async def test_a_revoked_turn_context_blocks_the_automatic_run(store, archive, standing_approvals, monkeypatch):  # noqa: F811
    standing_approvals.append("archive")
    row = await proposals.create_proposal("chat", mail_proposal(), context_id="revoked")
    # The claim refuses a revoked context, with or without a click.
    monkeypatch.setattr(proposals.message_access, "claim_proposal", AsyncMock(return_value=None))
    monkeypatch.setattr(proposals.context_access, "is_live", AsyncMock(return_value=False))
    left = await proposals.confirm_by_standing_approval(row)
    assert left.proposal_status == "pending" and proposals.proposal_view(left).result is None
    archive.assert_not_awaited()
    with pytest.raises(proposals.ProposalContextRevokedError):
        await proposals.confirm(row.id, selected_ids=["0"])
    assert (await proposals.cancel(row.id)).proposal_status == "cancelled"


async def test_an_approval_withdrawn_before_the_claim_leaves_the_card_for_a_click(claims, archive, standing_approvals):
    standing_approvals.append("archive")
    row = await proposals.create_proposal("chat", mail_proposal())
    claims.withdrawn = True
    left = await proposals.confirm_by_standing_approval(row)
    assert left.proposal_status == "pending"
    archive.assert_not_awaited()
    assert (await proposals.confirm(row.id, selected_ids=["0"])).proposal_status == "done"


async def test_unreadable_approvals_count_as_no_approval(claims, archive, monkeypatch):
    monkeypatch.setattr(proposals.approval_access, "state", AsyncMock(side_effect=OSError("test-only")))
    row = await proposals.create_proposal("chat", mail_proposal())
    left = await proposals.confirm_by_standing_approval(row)
    assert left.proposal_status == "pending"
    assert not claims.options
    archive.assert_not_awaited()


async def test_a_refused_capability_leaves_the_card_pending(store, archive, standing_approvals, monkeypatch):  # noqa: F811
    standing_approvals.append("archive")
    row = await proposals.create_proposal("chat", mail_proposal())
    monkeypatch.setattr(proposals.message_access, "claim_proposal", AsyncMock(side_effect=ProviderActionUnsupported))
    assert (await proposals.confirm_by_standing_approval(row)).proposal_status == "pending"
    archive.assert_not_awaited()


async def test_a_partial_run_is_stored_like_a_confirmed_one_and_not_retried(claims, standing_approvals, monkeypatch):
    standing_approvals.append("archive")

    async def get(message_id):
        return None if message_id == "1" else SimpleNamespace(id=message_id, account_id="account", folder="INBOX", unverified_connector=False)

    action = AsyncMock(side_effect=lambda message_id, kind: SimpleNamespace(id=f"undo-{message_id}"))
    monkeypatch.setattr(proposals.mail_access, "get_message", get)
    monkeypatch.setattr(proposals.actions, "apply_action", action)
    row = await proposals.create_proposal("chat", mail_proposal())
    partial = await proposals.confirm_by_standing_approval(row)
    card = proposals.proposal_view(partial)
    assert partial.proposal_status == "partial" and card.standing_approval is True
    assert (card.result.done, [problem.code for problem in card.result.failed]) == (2, ["item_gone"])
    assert (await proposals.confirm_by_standing_approval(partial)).proposal_status == "partial"
    assert action.await_count == 2 and len(claims.options) == 1


def _archive_held_at(monkeypatch, held_id):
    """The archive action, which waits at one mail until the test lets it go on."""
    reached, release = asyncio.Event(), asyncio.Event()

    async def get(message_id):
        return SimpleNamespace(id=message_id, account_id="account", folder="INBOX", unverified_connector=False)

    async def act(message_id, kind):
        if message_id == held_id:
            reached.set()
            await release.wait()
        return SimpleNamespace(id=f"undo-{message_id}")

    action = AsyncMock(side_effect=act)
    monkeypatch.setattr(proposals.mail_access, "get_message", get)
    monkeypatch.setattr(proposals.actions, "apply_action", action)
    return action, reached, release


async def test_a_stop_between_two_mails_keeps_what_ran_with_its_undo_ids(claims, standing_approvals, monkeypatch):
    standing_approvals.append("archive")
    action, reached, release = _archive_held_at(monkeypatch, "1")
    row = await proposals.create_proposal("chat", mail_proposal(), context_id="live")
    turn = asyncio.ensure_future(proposals.confirm_by_standing_approval(row))
    await reached.wait()
    # The owner stops the answer after the first mail is archived, while the second is under way.
    turn.cancel()
    await asyncio.sleep(0)
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await turn
    stored = await proposals.message_access.get_message(row.id)
    card = proposals.proposal_view(stored)
    assert stored.proposal_status == "partial" and card.standing_approval is True
    # The mail under way is finished and recorded, never left changed without an undo ID.
    assert (card.result.done, card.result.undo_action_ids) == (2, ["undo-0", "undo-1"])
    assert [(problem.id, problem.code) for problem in card.result.failed] == [("2", "interrupted")]
    assert card.result.item_progress.processed == 2
    assert action.await_count == 2
    # Nothing runs again, with or without a click.
    assert (await proposals.confirm_by_standing_approval(stored)).proposal_status == "partial"
    with pytest.raises(proposals.ProposalStateError):
        await proposals.confirm(row.id, selected_ids=["2"])
    assert action.await_count == 2


async def test_a_stop_during_the_last_mail_stores_the_finished_run(claims, standing_approvals, monkeypatch):
    standing_approvals.append("archive")
    _, reached, release = _archive_held_at(monkeypatch, "2")
    row = await proposals.create_proposal("chat", mail_proposal())
    turn = asyncio.ensure_future(proposals.confirm_by_standing_approval(row))
    await reached.wait()
    turn.cancel()
    await asyncio.sleep(0)
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await turn
    stored = await proposals.message_access.get_message(row.id)
    assert stored.proposal_status == "done"
    assert proposals.proposal_view(stored).result.undo_action_ids == ["undo-0", "undo-1", "undo-2"]


async def test_a_second_stop_while_the_result_is_stored_does_not_lose_it(claims, standing_approvals, monkeypatch):
    standing_approvals.append("archive")
    _, reached, release = _archive_held_at(monkeypatch, "1")
    storing, stored_now = asyncio.Event(), asyncio.Event()
    set_proposal = proposals.message_access.set_proposal

    async def slow_store(proposal_id, **changes):
        storing.set()
        await stored_now.wait()
        return await set_proposal(proposal_id, **changes)

    monkeypatch.setattr(proposals.message_access, "set_proposal", slow_store)
    row = await proposals.create_proposal("chat", mail_proposal())
    turn = asyncio.ensure_future(proposals.confirm_by_standing_approval(row))
    await reached.wait()
    turn.cancel()
    await asyncio.sleep(0)
    release.set()
    await storing.wait()
    turn.cancel()
    await asyncio.sleep(0)
    stored_now.set()
    with pytest.raises(asyncio.CancelledError):
        await turn
    stored = await proposals.message_access.get_message(row.id)
    assert stored.proposal_status == "partial"
    assert proposals.proposal_view(stored).result.undo_action_ids == ["undo-0", "undo-1"]


def _unsubscribe():
    return proposals.Proposal(kind="unsubscribe", reason="Newsletter", items=[proposals.ProposalItem(
        id="sender|news@example.org", kind="sender", title="News", subtitle="", method="none")])


def _calendar_delete():
    before = calendar_commands.LiveEvent(occurrence_id="synthetic-occurrence", source_id="synthetic-source", title="Before",
        start_date=date(2026, 12, 5), end_date=date(2026, 12, 6), revision="old", editable=True)
    return proposals.Proposal(kind="calendar", reason="Example", items=[], calendar=calendar_commands.CalendarCommand(
        action="delete", source_id="synthetic-source", connection_ref="synthetic-private-ref", timezone="Europe/Berlin",
        occurrence_id="synthetic-occurrence", expected_revision="old", before=before))


def _empty_trash():
    return proposals.Proposal(kind="empty_trash", reason="Papierkorb leeren", items=[proposals.ProposalItem(
        id="trash-mail", kind="mail", title="Mail", subtitle="")])


def _trash_delete():
    return proposals.Proposal(kind="delete", reason="Endgültig löschen", items=[proposals.ProposalItem(
        id="trash-mail", kind="mail", title="Mail", subtitle="")])


@pytest.mark.parametrize("build", [draft, lambda account: _unsubscribe(), lambda account: _calendar_delete(),
                                   lambda account: _trash_delete(), lambda account: _empty_trash()],
                         ids=["send", "unsubscribe", "calendar_delete", "delete", "empty_trash"])
async def test_an_excluded_card_never_runs_even_with_a_stored_approval(store, claims, standing_approvals, monkeypatch, build):  # noqa: F811
    """Negative case: a stored approval for an excluded kind, or for the kind of a permanent deletion, has no effect."""
    standing_approvals.extend(get_args(proposals.ProposalKind))
    send = AsyncMock()
    unsubscribe = AsyncMock()
    monkeypatch.setattr(proposals.send, "send_message", send)
    monkeypatch.setattr(proposals.newsletters, "unsubscribe", unsubscribe)
    proposal = build(store)
    assert proposal.irreversible and not proposals.standing_approval_allowed(proposal)
    row = await proposals.message_access.add_message(conversation_id="chat", role="proposal", content=proposal.reason,
        proposal_json=proposal.model_dump_json(context={"storage": True}), proposal_status="pending")
    assert (await proposals.confirm_by_standing_approval(row)).proposal_status == "pending"
    with pytest.raises(proposals.StandingApprovalRefused):
        await proposals.confirm(row.id, selected_ids=[], standing=True)
    assert row.proposal_status == "pending" and not claims.options
    send.assert_not_awaited()
    unsubscribe.assert_not_awaited()


@pytest.mark.parametrize("kind", ["send", "unsubscribe", "rule", "routine", "preference", "skill", "delete", "empty_trash"])
def test_the_kinds_that_change_what_the_agent_does_or_cannot_be_undone_are_never_allowed(kind):
    assert not proposals.standing_approval_allowed(proposals.Proposal.model_construct(kind=kind, irreversible=False))


@pytest.mark.parametrize("approved", [False, True])
async def test_the_tool_tells_the_model_whether_the_action_already_ran(store, fake_store, claims, standing_approvals, monkeypatch, approved):  # noqa: F811
    store.provider = "outlook"
    for message_id in ("first", "second"):
        fake_store.messages[message_id] = MailMessage(id=message_id, account_id=store.id, provider_uid=message_id)
    action = AsyncMock(side_effect=lambda message_id, kind: SimpleNamespace(id=f"undo-{message_id}"))
    monkeypatch.setattr(proposals.actions, "apply_action", action)
    if approved:
        standing_approvals.append("archive")
    turn = TurnContext("chat", None, date.today(), account_ids=[store.id], context_id="live")
    outcome = await execute_tool("propose_action", {"kind": "archive", "message_ids": ["first", "second"]}, turn)
    answer = json.loads(outcome.content)
    assert outcome.proposal_message.id == answer["proposal_id"]
    if approved:
        assert answer["status"] == outcome.proposal_message.proposal_status == "done"
        assert "ran without a confirmation" in answer["note"]
        assert action.await_count == 2
    else:
        assert answer["status"] == outcome.proposal_message.proposal_status == "pending"
        assert "bestätigen" in answer["note"]
        action.assert_not_awaited()


@pytest.mark.parametrize("approved", [False, True])
async def test_an_approved_filing_assigns_every_mail_in_the_turns_scope(store, fake_store, standing_approvals, monkeypatch, approved):  # noqa: F811
    from db.accessors import mail_filing

    for message_id in ("receipt", "invoice"):
        fake_store.messages[message_id] = MailMessage(id=message_id, account_id=store.id, provider_uid=message_id, subject=message_id.title())
    context = SimpleNamespace(account_scope_json=json.dumps({"account_ids": [store.id]}), revoked=False, conversation_id="chat")
    monkeypatch.setattr(proposals.context_access, "is_live", AsyncMock(return_value=True))
    monkeypatch.setattr(proposals.context_access, "get_context_in_session", AsyncMock(return_value=context))
    assign = AsyncMock()
    monkeypatch.setattr(mail_filing, "create_and_assign", assign)
    monkeypatch.setattr(mail_filing, "resolve_selection", AsyncMock())
    monkeypatch.setattr(mail_filing.user_preference, "lock", AsyncMock())
    async def save(session, proposal_id, **fields):
        return await proposals.message_access.set_proposal(proposal_id, **fields)
    monkeypatch.setattr(proposals.message_access, "set_proposal_in_session", save)
    session = MagicMock()
    session.commit = AsyncMock()
    session_manager = MagicMock()
    session_manager.__aenter__.return_value = session
    monkeypatch.setattr(proposals, "get_session_maker", lambda: MagicMock(return_value=session_manager))
    options = []

    async def claim(current_session, proposal_id, **claim_options):
        options.append(claim_options)
        row = await proposals.message_access.get_message(proposal_id)
        row.proposal_status = "running"
        return row

    async def finish(current_session, proposal_id, *, proposal_json):
        row = await proposals.message_access.get_message(proposal_id)
        row.proposal_json, row.proposal_status = proposal_json, "done"
        return row

    monkeypatch.setattr(proposals.message_access, "claim_proposal_in_session", claim)
    monkeypatch.setattr(proposals.message_access, "finish_proposal_in_session", finish)
    if approved:
        standing_approvals.append("filing")
    turn = TurnContext("chat", None, date.today(), account_ids=[store.id], context_id="live")
    outcome = await execute_tool("propose_filing", {"message_ids": ["receipt", "invoice"],
        "new_destination": {"name": "Taxes", "kind": "folder"}, "reason": "File receipts"}, turn)
    row = outcome.proposal_message
    if not approved:
        assert row.proposal_status == "pending" and not options
        assign.assert_not_awaited()
        return
    card = proposals.proposal_view(row)
    assert row.proposal_status == "done" and card.standing_approval is True and card.result.done == 2
    assert options == [{"standing_kind": "filing", "operation": "confirm"}]
    assert sorted(assign.await_args.args[0]) == ["invoice", "receipt"]
    assert assign.await_args.kwargs["account_ids"] == [store.id]
    assert json.loads(outcome.content)["status"] == "done"


@pytest.mark.parametrize("action", ["create", "update", "pause", "resume", "delete"])
async def test_each_rule_action_needs_its_own_click(store, standing_approvals, action):  # noqa: F811
    from api.mail.rule_schemas import RuleCommand, RuleSnapshot

    standing_approvals.extend(["rule", "filing"])
    saved = RuleSnapshot(id="target", version=2, account_id=store.id, name="Projects",
                         folder_id="folder", is_active=action != "resume")
    values = saved.values()
    if action == "update":
        values["name"] = "New"
    if action in ("pause", "resume"):
        values["is_active"] = action == "resume"
    command = RuleCommand(**values, action=action, previous=None if action == "create" else saved)
    row = await proposals.create_proposal("chat", proposals.Proposal(kind="rule", reason="Test", items=[], rule=command))
    assert (await proposals.confirm_by_standing_approval(row)).proposal_status == "pending"
    with pytest.raises(proposals.StandingApprovalRefused):
        await proposals.confirm(row.id, selected_ids=[], standing=True)
    assert proposals.proposal_view(row).irreversible == (action == "delete")
