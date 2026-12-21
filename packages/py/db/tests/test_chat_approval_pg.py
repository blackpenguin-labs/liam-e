"""Live contracts of the owner's standing approvals: none by default, CAS to approve, free withdrawal,
and a proposal claim that rechecks the approval in its own transaction."""

import asyncio
import json
import os
from datetime import UTC, datetime

import pytest

pytestmark = pytest.mark.skipif(not os.getenv('RUN_PG_CONTRACT'), reason='RUN_PG_CONTRACT is not set')


async def _rows():
    from sqlalchemy import func, select
    from db.engine import get_session_maker
    from db.models.chat_approval import ChatApproval

    async with get_session_maker()() as session:
        return (await session.execute(select(func.count()).select_from(ChatApproval))).scalar_one()


async def _task_card(*, revoked=False):
    """A pending local task card in a live turn context that may use every task."""
    from db.accessors import chat_settings
    from db.engine import get_session_maker
    from db.models.chat_context import ChatContext
    from api.mail.proposals import Proposal, create_proposal
    from api.tasks.proposals import TaskCreateCommand

    settings = await chat_settings.get()
    async with get_session_maker()() as session:
        context = ChatContext(conversation_id='synthetic', app_prompt_version='test-only',
            mail_scope_version=settings.version, account_scope_json=json.dumps({'selection': None, 'account_ids': []}),
            task_scope_json=json.dumps({'source': 'all'}), revoked=revoked)
        session.add(context)
        await session.commit()
    return await create_proposal('synthetic', Proposal(kind='task', reason='Example', items=[],
        task=TaskCreateCommand(action='create', title='Example', start=datetime.now(UTC).date().isoformat(), timezone='UTC')),
        context_id=context.id)


def test_a_missing_row_approves_nothing_and_reading_creates_none(pg_db):
    async def run():
        from db.accessors import chat_approval

        current = await chat_approval.state()
        assert (current.kinds, current.revision, current.changed_at) == ([], 1, None)
        assert await _rows() == 0

    asyncio.run(run())


def test_withdrawing_needs_no_revision_and_always_advances(pg_db):
    async def run():
        from db.accessors import chat_approval

        first = await chat_approval.disable('archive')
        second = await chat_approval.disable('archive')
        assert (first.kinds, first.revision, first.changed_at) == ([], 2, None)
        assert (second.kinds, second.revision, second.changed_at) == ([], 3, None)
        assert await _rows() == 1

    asyncio.run(run())


def test_approving_is_a_compare_and_swap_per_kind_and_withdrawing_always_wins(pg_db):
    async def run():
        from db.accessors import chat_approval

        on = await chat_approval.enable('archive', 1)
        assert (on.kinds, on.revision) == (['archive'], 2) and on.changed_at is not None
        with pytest.raises(chat_approval.StaleRevision):
            await chat_approval.enable('task', 1)
        again = await chat_approval.enable('archive', 2)
        assert (again.kinds, again.revision, again.changed_at) == (['archive'], 2, on.changed_at)
        both = await chat_approval.enable('task', 2)
        assert (both.kinds, both.revision) == (['archive', 'task'], 3)

        off = await chat_approval.disable('archive')
        assert (off.kinds, off.revision) == (['task'], 4) and off.changed_at >= both.changed_at
        repeated = await chat_approval.disable('archive')
        assert (repeated.kinds, repeated.revision, repeated.changed_at) == (['task'], 5, off.changed_at)
        with pytest.raises(chat_approval.StaleRevision):
            await chat_approval.enable('archive', 4)
        assert (await chat_approval.state()).kinds == ['task']
        assert await _rows() == 1

    asyncio.run(run())


def test_a_turn_on_confirmed_before_a_withdrawal_cannot_approve_again(pg_db):
    """A page holding revision n, then a withdrawal elsewhere: the late turn-on must fail."""
    async def run():
        from db.accessors import chat_approval

        page = await chat_approval.state()
        await chat_approval.disable('archive')
        with pytest.raises(chat_approval.StaleRevision):
            await chat_approval.enable('archive', page.revision)
        assert (await chat_approval.state()).kinds == []

    asyncio.run(run())


def test_parallel_turn_ons_of_one_revision_approve_once(pg_db):
    async def run():
        from db.accessors import chat_approval

        results = await asyncio.gather(*[chat_approval.enable(kind, 1) for kind in ('archive', 'task', 'filing', 'calendar')],
                                       return_exceptions=True)
        assert sum(isinstance(result, chat_approval.StaleRevision) for result in results) == 3
        current = await chat_approval.state()
        assert len(current.kinds) == 1 and current.revision == 2

    asyncio.run(run())


def test_a_racing_withdrawal_always_leaves_the_kind_unapproved(pg_db):
    async def run():
        from db.accessors import chat_approval

        for _ in range(6):
            page = await chat_approval.state()
            off, on = await asyncio.gather(chat_approval.disable('archive'), chat_approval.enable('archive', page.revision),
                                           return_exceptions=True)
            assert not isinstance(off, Exception)
            assert isinstance(on, chat_approval.StaleRevision) or not isinstance(on, Exception)
            assert (await chat_approval.state()).kinds == []

    asyncio.run(run())


def test_malformed_arguments_are_refused(pg_db):
    async def run():
        from db.accessors import chat_approval

        for bad in (0, -1, True, '1', 1.0, None):
            with pytest.raises(ValueError):
                await chat_approval.enable('archive', bad)
        for bad in ('', None, 1):
            with pytest.raises(ValueError):
                await chat_approval.enable(bad, 1)
            with pytest.raises(ValueError):
                await chat_approval.disable(bad)
        assert await _rows() == 0

    asyncio.run(run())


def test_the_database_default_approves_nothing(pg_db):
    async def run():
        from sqlalchemy import text
        from db.accessors import chat_approval
        from db.engine import get_session_maker

        async with get_session_maker().begin() as session:
            await session.execute(text("INSERT INTO chat_approval (owner_scope, revision) VALUES ('installation', 1)"))
        assert (await chat_approval.state()).kinds == []

    asyncio.run(run())


def test_a_claim_without_a_click_needs_the_kind_approved_in_its_own_transaction(pg_db):
    async def run():
        from db.accessors import chat_approval, chat_message

        card = await _task_card()
        # Nothing approved, and another kind approved: the card stays pending.
        assert await chat_message.claim_proposal(card.id, standing_kind='task') is None
        await chat_approval.enable('archive', 1)
        assert await chat_message.claim_proposal(card.id, standing_kind='task') is None
        assert (await chat_message.get_message(card.id)).proposal_status == 'pending'
        # Approved and withdrawn again before the claim.
        await chat_approval.enable('task', 2)
        await chat_approval.disable('task')
        assert await chat_message.claim_proposal(card.id, standing_kind='task') is None
        assert (await chat_message.get_message(card.id)).proposal_status == 'pending'
        # Approved: the claim succeeds once. A click never needs an approval.
        await chat_approval.enable('task', 4)
        assert (await chat_message.claim_proposal(card.id, standing_kind='task')).proposal_status == 'running'
        assert await chat_message.claim_proposal(card.id, standing_kind='task') is None
        other = await _task_card()
        await chat_approval.disable('task')
        assert (await chat_message.claim_proposal(other.id)).proposal_status == 'running'

    asyncio.run(run())


def test_only_a_claim_without_a_click_records_the_marker_and_in_its_own_update(pg_db):
    async def run():
        from api.mail import proposals
        from db.accessors import chat_approval, chat_message
        from db.engine import get_session_maker

        await chat_approval.enable('task', 1)
        card = await _task_card()
        before = json.loads(card.proposal_json)
        # A rolled-back claim leaves no marker behind.
        async with get_session_maker()() as session:
            claimed = await chat_message.claim_proposal_in_session(session, card.id, standing_kind='task')
            assert json.loads(claimed.proposal_json)['standing_approval'] is True
            await session.rollback()
        assert json.loads((await chat_message.get_message(card.id)).proposal_json) == before
        # Stored with the claim itself: nothing after it has to run for a recovery to see the marker.
        await chat_message.claim_proposal(card.id, standing_kind='task')
        stored = await chat_message.get_message(card.id)
        assert stored.proposal_status == 'running'
        assert json.loads(stored.proposal_json) == {**before, 'standing_approval': True}
        assert proposals.proposal_view(stored).standing_approval is True

        clicked = await _task_card()
        await chat_message.claim_proposal(clicked.id)
        stored = await chat_message.get_message(clicked.id)
        assert stored.proposal_status == 'running' and stored.proposal_json == clicked.proposal_json
        assert proposals.proposal_view(stored).standing_approval is False

    asyncio.run(run())


def test_an_approval_never_lifts_a_revoked_turn_context(pg_db):
    async def run():
        from api.mail import proposals
        from db.accessors import chat_approval, chat_message

        await chat_approval.enable('task', 1)
        card = await _task_card(revoked=True)
        assert await chat_message.claim_proposal(card.id, standing_kind='task') is None
        left = await proposals.confirm_by_standing_approval(card)
        assert left.proposal_status == 'pending' and proposals.proposal_view(left).result is None
        assert (await proposals.cancel(card.id)).proposal_status == 'cancelled'

    asyncio.run(run())


def test_an_approved_task_card_is_confirmed_in_one_transaction_and_recorded(pg_db):
    async def run():
        from api.mail import proposals
        from db.accessors import chat_approval, task_series
        from db.engine import get_session_maker

        # Without an approval the stored card waits for its click.
        waiting = await _task_card()
        assert (await proposals.confirm_by_standing_approval(waiting)).proposal_status == 'pending'

        await chat_approval.enable('task', 1)
        card = await _task_card()
        done = await proposals.confirm_by_standing_approval(card)
        saved = proposals.proposal_view(done)
        assert done.proposal_status == 'done' and saved.standing_approval is True
        async with get_session_maker()() as session:
            assert (await task_series.get(session, 'app', saved.result.task_series_id)).title == 'Example'
        # A settled card is not run again.
        assert (await proposals.confirm_by_standing_approval(done)).id == done.id
        with pytest.raises(proposals.ProposalStateError):
            await proposals.confirm(card.id, selected_ids=[], standing=True)

        # A click still works after the approval is withdrawn and is not recorded as automatic.
        await chat_approval.disable('task')
        clicked = await _task_card()
        assert (await proposals.confirm_by_standing_approval(clicked)).proposal_status == 'pending'
        confirmed = await proposals.confirm(clicked.id, selected_ids=[])
        assert confirmed.proposal_status == 'done' and proposals.proposal_view(confirmed).standing_approval is False

    asyncio.run(run())


def test_a_stored_approval_for_an_excluded_kind_never_takes_effect(pg_db):
    async def run():
        from api.mail import proposals
        from db.accessors import chat_approval, chat_message

        # The accessor stores what it is given; the API refuses the kind on writing and on execution.
        await chat_approval.enable('send', 1)
        card = await chat_message.add_message(conversation_id='synthetic', role='proposal', proposal_status='pending',
            proposal_json=proposals.Proposal(kind='send', reason='Example', items=[], draft=proposals.SendDraft(
                account_id='synthetic', mode='new', to=['person@example.org'], cc=[], subject='Example', body='Example',
                quote='', reply_to_message_id=None)).model_dump_json())
        assert (await proposals.confirm_by_standing_approval(card)).proposal_status == 'pending'
        with pytest.raises(proposals.StandingApprovalRefused):
            await proposals.confirm(card.id, selected_ids=[], standing=True)
        assert (await chat_message.get_message(card.id)).proposal_status == 'pending'

    asyncio.run(run())
