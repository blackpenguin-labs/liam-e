"""A confirmation that commits its claim first ends its own card on every way out.

Covers what the paths share (``proposals._Ending``): an error, a cancellation, a second
cancellation while the result is stored, a final write the database refuses, a cancellation
that arrives while the claim commits, a search whose batch is stopped or fails around its
commit, and the undo IDs of what a search or an unsubscribe had archived before it was stopped.
Calendar and Google Tasks cards sit with their own suites
(``test_calendar_proposals.py``, ``test_chat_google_tasks.py``), the draft save with
``test_mail_drafts.py``.
"""

import asyncio
import logging
from datetime import UTC, date, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from db.accessors import mail_action, mail_message
from db.models.chat_message import ChatMessage
from db.models.mail_action import MailAction
from db.models.mail_message import MailMessage

from api.mail import action_backends, connectors, proposals
from api.mail.agent_tools import TurnContext, execute_tool
from api.mail.chat_schemas import to_message_out
from api.mail.connector_mailbox import encode
from api.mail.provider_folders import ProviderFolder
from test_chat_proposals import draft, mail_proposal, search_index, store  # noqa: F401

pytestmark = pytest.mark.anyio


def held():
    """A provider call that waits until the test lets it go on."""
    reached, release = asyncio.Event(), asyncio.Event()

    async def call(*args, **kwargs):
        reached.set()
        await release.wait()

    return call, reached, release


def refused_writes(monkeypatch, failures):
    """The card store, whose next ``failures`` final writes the database refuses."""
    set_proposal = proposals.message_access.set_proposal
    writes = SimpleNamespace(left=failures, attempts=0)

    async def write(proposal_id, **fields):
        if fields["proposal_status"] != "running":
            writes.attempts += 1
            if writes.left:
                writes.left -= 1
                raise OSError("test-only")
        return await set_proposal(proposal_id, **fields)

    monkeypatch.setattr(proposals.message_access, "set_proposal", write)
    return writes


def destination_card(account, kind):
    return proposals.Proposal(kind="provider_destination", reason="Example", items=[],
        provider_destination=proposals.provider_destinations.ProviderDestination(account_id=account.id, name="Receipts", kind=kind))


@pytest.fixture
def provider_create(monkeypatch):
    """Creating a folder or label at the provider, held open until the test releases it."""
    call, reached, release = held()
    monkeypatch.setattr(proposals.action_capabilities, "require_action", AsyncMock())
    monkeypatch.setattr(proposals.provider_destinations, "existing_names", AsyncMock(return_value=[]))
    monkeypatch.setattr(proposals.provider_destinations, "create_destination", call)
    return SimpleNamespace(reached=reached, release=release)


def archive(monkeypatch):
    async def get(message_id):
        return SimpleNamespace(id=message_id, account_id="account", folder="INBOX", unverified_connector=False)

    action = AsyncMock(side_effect=lambda message_id, kind: SimpleNamespace(id=f"undo-{message_id}"))
    monkeypatch.setattr(proposals.mail_access, "get_message", get)
    monkeypatch.setattr(proposals.actions, "apply_action", action)
    return action


@pytest.mark.parametrize("kind", ["folder", "label"])
async def test_a_folder_or_label_stopped_during_the_provider_call_ends_as_interrupted(store, provider_create, kind):  # noqa: F811
    row = await proposals.create_proposal("chat", destination_card(store, kind))
    running = asyncio.ensure_future(proposals.confirm(row.id, selected_ids=[]))
    await provider_create.reached.wait()
    assert row.proposal_status == "running"
    # Negative case: while the first confirmation is under way, a second one leaves its card alone.
    with pytest.raises(proposals.ProposalStateError):
        await proposals.confirm(row.id, selected_ids=[])
    assert row.proposal_status == "running" and proposals.proposal_view(row).result is None
    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running
    assert row.proposal_status == "failed"
    # The provider may or may not have created it: the card says that the outcome is unknown.
    assert [(problem.id, problem.code) for problem in proposals.proposal_view(row).result.failed] == [(row.id, "interrupted")]
    with pytest.raises(proposals.ProposalStateError):
        await proposals.confirm(row.id, selected_ids=[])


async def test_a_second_stop_while_a_stopped_card_is_stored_still_ends_it(store, provider_create, monkeypatch):  # noqa: F811
    storing, stored_now = asyncio.Event(), asyncio.Event()
    set_proposal = proposals.message_access.set_proposal

    async def slow_store(proposal_id, **changes):
        storing.set()
        await stored_now.wait()
        return await set_proposal(proposal_id, **changes)

    monkeypatch.setattr(proposals.message_access, "set_proposal", slow_store)
    row = await proposals.create_proposal("chat", destination_card(store, "folder"))
    running = asyncio.ensure_future(proposals.confirm(row.id, selected_ids=[]))
    await provider_create.reached.wait()
    running.cancel()
    await storing.wait()
    running.cancel()
    await asyncio.sleep(0)
    assert row.proposal_status == "running"
    stored_now.set()
    with pytest.raises(asyncio.CancelledError):
        await running
    assert row.proposal_status == "failed"
    assert proposals.proposal_view(row).result.failed[0].code == "interrupted"


async def test_a_send_stopped_in_flight_ends_as_unconfirmed(store, monkeypatch):  # noqa: F811
    call, reached, _ = held()
    monkeypatch.setattr(proposals.send, "send_message", call)
    row = await proposals.create_proposal("chat", draft(store))
    running = asyncio.ensure_future(proposals.confirm(row.id, selected_ids=[]))
    await reached.wait()
    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running
    assert row.proposal_status == "failed"
    assert [(problem.id, problem.code) for problem in proposals.proposal_view(row).result.failed] == [("draft", "send_unconfirmed")]


async def test_a_stop_that_arrives_while_the_claim_commits_still_ends_the_card(store, monkeypatch):  # noqa: F811
    claiming, committed = asyncio.Event(), asyncio.Event()
    claim = proposals.message_access.claim_proposal
    sent = []

    async def slow_claim(proposal_id, **targets):
        claiming.set()
        await committed.wait()
        return await claim(proposal_id, **targets)

    async def send_message(*args, **kwargs):
        await asyncio.sleep(0)
        sent.append(args)

    monkeypatch.setattr(proposals.message_access, "claim_proposal", slow_claim)
    monkeypatch.setattr(proposals.send, "send_message", send_message)
    row = await proposals.create_proposal("chat", draft(store))
    running = asyncio.ensure_future(proposals.confirm(row.id, selected_ids=[]))
    await claiming.wait()
    running.cancel()
    await asyncio.sleep(0)
    committed.set()
    with pytest.raises(asyncio.CancelledError):
        await running
    # The claim went through, so the card was running; the stop reached the confirmation after it.
    assert row.proposal_status == "failed" and not sent
    assert proposals.proposal_view(row).result.failed[0].code == "send_unconfirmed"


async def test_a_stop_during_a_refused_claim_touches_nothing(store, monkeypatch):  # noqa: F811
    claiming, answered = asyncio.Event(), asyncio.Event()

    async def refused(proposal_id, **targets):
        claiming.set()
        await answered.wait()
        return None

    monkeypatch.setattr(proposals.message_access, "claim_proposal", refused)
    monkeypatch.setattr(proposals.context_access, "is_live", AsyncMock(return_value=True))
    row = await proposals.create_proposal("chat", draft(store))
    row.context_id = "live"
    running = asyncio.ensure_future(proposals.confirm(row.id, selected_ids=[]))
    await claiming.wait()
    running.cancel()
    await asyncio.sleep(0)
    answered.set()
    # Either the stop or the refusal reaches the caller, depending on where the next wait falls.
    with pytest.raises((asyncio.CancelledError, proposals.ProposalStateError)):
        await running
    assert row.proposal_status == "pending" and proposals.proposal_view(row).result is None


@pytest.mark.parametrize(("build", "kind"), [(draft, "send"), (lambda account: mail_proposal(), "archive")], ids=["send", "serial"])
async def test_a_refused_final_write_is_logged_and_never_tried_again(store, monkeypatch, caplog, build, kind):  # noqa: F811
    monkeypatch.setattr(proposals.send, "send_message", AsyncMock())
    action = archive(monkeypatch)
    # Only the first write is refused: a second one would go through, and must not be made.
    writes = refused_writes(monkeypatch, 1)
    row = await proposals.create_proposal("chat", build(store))
    selected = [item.id for item in proposals.proposal_view(row).items]
    with caplog.at_level(logging.WARNING, logger=proposals.logger.name), pytest.raises(OSError):
        await proposals.confirm(row.id, selected_ids=selected)
    # The card stays running, for the web app's hint after 15 minutes, and nothing ran twice.
    assert writes.attempts == 1 and row.proposal_status == "running"
    assert action.await_count == len(selected)
    # The log names the card, the kind and the error class, and nothing of the error's text.
    assert [(record.levelno, record.getMessage()) for record in caplog.records] == [
        (logging.ERROR, f"proposal_end_failed proposal={row.id} kind={kind} error=OSError")]
    assert "test-only" not in caplog.text


async def test_a_final_write_stored_without_an_answer_is_not_repeated_over_a_new_claim(store, monkeypatch, caplog):  # noqa: F811
    """An unsubscribe card settles with a manual step, and reporting that step claims the card again.

    The confirmation's write is stored, but the database's answer is lost. A second write would
    put the first result over the card while the manual step is running it.
    """
    sender_id = f"{store.id}|weekly@example.org"
    link = "https://newsletter.example.org/leave"
    row = await proposals.create_proposal("chat", proposals.Proposal(kind="unsubscribe", reason="Example", items=[
        proposals.ProposalItem(id=sender_id, kind="sender", title="Weekly", subtitle="", method="link", target=link)]))

    async def manual(item, result, claimed, page):
        result.manual.append(proposals.ManualStep(id=item.id, link=link, attempt_id="attempt"))

    set_proposal = proposals.message_access.set_proposal
    writes = []

    async def stored_without_an_answer(proposal_id, **fields):
        writes.append(fields["proposal_status"])
        stored = await set_proposal(proposal_id, **fields)
        if len(writes) == 1:
            # The owner opens the link and reports the step: that request is running the card now.
            row.proposal_status = "running"
            raise OSError("test-only")
        return stored

    monkeypatch.setattr(proposals, "_unsubscribe", manual)
    monkeypatch.setattr(proposals.message_access, "set_proposal", stored_without_an_answer)
    with caplog.at_level(logging.ERROR, logger=proposals.logger.name), pytest.raises(OSError):
        await proposals.confirm(row.id, selected_ids=[sender_id])
    # One write and no second: the card is still the one the manual step is running.
    assert writes == ["done"] and row.proposal_status == "running"
    assert caplog.text.count("proposal_end_failed") == 1


async def test_a_stopped_confirmation_whose_final_write_fails_passes_the_stop_on(store, provider_create, monkeypatch, caplog):  # noqa: F811
    writes = refused_writes(monkeypatch, 1)
    row = await proposals.create_proposal("chat", destination_card(store, "folder"))
    running = asyncio.ensure_future(proposals.confirm(row.id, selected_ids=[]))
    await provider_create.reached.wait()
    running.cancel()
    with caplog.at_level(logging.ERROR, logger=proposals.logger.name), pytest.raises(asyncio.CancelledError):
        await running
    assert writes.attempts == 1 and row.proposal_status == "running" and "proposal_end_failed" in caplog.text


async def search_card(account, fake_store):
    """A pending card that archives the three mails a search finds."""
    await fake_store.save_state(account_id=account.id, connector_verified=True,
                                connector_cursor=encode(("named", "anchor", "proof"), ""))
    for index in range(3):
        fake_store.messages[f"mail-{index}"] = MailMessage(
            id=f"mail-{index}", provider_uid=f"mail-{index}", account_id=account.id, subject="Monthly statement")
    turn = TurnContext("chat", None, date.today(), account_ids=[account.id], context_id="live")
    outcome = await execute_tool("propose_action", {"kind": "archive", "search": {"query": "statement", "folder": "INBOX"}}, turn)
    row = outcome.proposal_message
    assert row is not None and row.proposal_status == "pending", outcome.content
    return row


async def test_a_search_whose_final_write_is_refused_stays_running_and_is_logged(store, fake_store, search_index, monkeypatch, caplog):  # noqa: F811
    row = await search_card(store, fake_store)
    applied = []

    async def act(message_id, kind):
        applied.append(message_id)
        return SimpleNamespace(id=f"undo-{message_id}")

    monkeypatch.setattr(proposals.actions, "apply_action", act)
    writes = refused_writes(monkeypatch, 1)
    with caplog.at_level(logging.ERROR, logger=proposals.logger.name), pytest.raises(OSError):
        await proposals.confirm(row.id, selected_ids=[], acknowledge="search")
    # Every mail was archived once. The card keeps the progress of its last checkpoint and stays running.
    assert writes.attempts == 1 and sorted(applied) == ["mail-0", "mail-1", "mail-2"]
    assert row.proposal_status == "running" and proposals.proposal_view(row).result.search_progress.processed == 3
    assert f"proposal_end_failed proposal={row.id} kind=archive error=OSError" in caplog.text


async def test_a_search_that_breaks_off_keeps_what_was_done_and_counts_the_rest_once(store, fake_store, search_index, monkeypatch):  # noqa: F811
    row = await search_card(store, fake_store)
    apply = proposals._apply

    async def broken_second(item, *rest, **kwargs):
        if item.id == "mail-1":
            raise AssertionError("test-only")
        await apply(item, *rest, **kwargs)

    async def act(message_id, kind):
        return SimpleNamespace(id=f"undo-{message_id}")

    # An error no batch handles: the card must not read as done, nor stay claimed.
    monkeypatch.setattr(proposals.actions, "apply_action", act)
    monkeypatch.setattr(proposals, "_apply", broken_second)
    with pytest.raises(AssertionError):
        await proposals.confirm(row.id, selected_ids=[], acknowledge="search")
    result = proposals.proposal_view(row).result
    # The first mail is done with its undo ID and is not listed as interrupted as well.
    assert row.proposal_status == "partial" and (result.done, result.undo_action_ids) == (1, ["undo-mail-0"])
    assert [(problem.id, problem.code) for problem in result.failed] == [("mail-1", "interrupted"), ("mail-2", "interrupted")]


async def test_a_search_whose_request_is_stopped_runs_on_and_stores_its_result(store, fake_store, search_index, monkeypatch):  # noqa: F811
    row = await search_card(store, fake_store)
    reached, release = asyncio.Event(), asyncio.Event()

    async def act(message_id, kind):
        if message_id == "mail-1":
            reached.set()
            await release.wait()
        return SimpleNamespace(id=f"undo-{message_id}")

    monkeypatch.setattr(proposals.actions, "apply_action", act)
    running = asyncio.ensure_future(proposals.confirm(row.id, selected_ids=[], acknowledge="search"))
    await reached.wait()
    checkpoint = to_message_out(row).proposal.result
    assert checkpoint.search_progress.processed == 1 and checkpoint.search_progress.current_id == "mail-1"
    assert checkpoint.done == 1 and checkpoint.undo_action_ids == ["undo-mail-0"]
    running.cancel()
    await asyncio.sleep(0)
    assert row.proposal_status == "running"
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await running
    assert row.proposal_status == "done" and proposals.proposal_view(row).result.done == 3


async def test_search_checkpoint_failure_keeps_receipts_and_stops_before_dispatch(store, fake_store, search_index, monkeypatch):  # noqa: F811
    row = await search_card(store, fake_store)
    save = proposals.message_access.set_proposal

    async def fail_second(id, **fields):
        if fields["proposal_status"] == "running" and proposals.Proposal.model_validate_json(
                fields["proposal_json"]).result.search_progress.current_id == "mail-1":
            raise OSError("test-only")
        return await save(id, **fields)

    action = AsyncMock(return_value=SimpleNamespace(id="undo-first"))
    monkeypatch.setattr(proposals.actions, "apply_action", action)
    monkeypatch.setattr(proposals.message_access, "set_proposal", fail_second)
    stored = await proposals.confirm(row.id, selected_ids=[], acknowledge="search")
    action.assert_awaited_once_with("mail-0", "archive")
    result = proposals.proposal_view(stored).result
    assert stored.proposal_status == "partial" and result.undo_action_ids == ["undo-first"]
    assert result.search_progress.processed == 1 and result.search_progress.current_id is None
    assert [(item.id, item.outcome) for item in result.failed] == [("mail-1", None), ("mail-2", None)]


async def test_a_search_stopped_while_it_looks_up_its_matches_ends_as_interrupted(store, fake_store, search_index, monkeypatch):  # noqa: F811
    row = await search_card(store, fake_store)
    reached, searching = asyncio.Event(), []

    async def held_lookup(filters, *, ids=None, session=None):
        searching.append(asyncio.current_task())
        reached.set()
        await asyncio.Event().wait()

    applied = AsyncMock()
    monkeypatch.setattr(proposals.mail_access, "proposal_search_ids", held_lookup)
    monkeypatch.setattr(proposals.actions, "apply_action", applied)
    running = asyncio.ensure_future(proposals.confirm(row.id, selected_ids=[], acknowledge="search"))
    await reached.wait()
    assert row.proposal_status == "running"
    # A stopped request leaves a search running. Here the search itself is stopped, as at shutdown.
    searching[0].cancel()
    with pytest.raises(asyncio.CancelledError):
        await running
    result = proposals.proposal_view(row).result
    # Three mails match, but the search never learned of them: the card must not read as a
    # finished search that found nothing.
    assert row.proposal_status == "failed" and (result.done, result.search_progress.total) == (0, 0)
    assert [(problem.id, problem.code) for problem in result.failed] == [(row.id, "interrupted")]
    applied.assert_not_awaited()


async def test_a_search_stopped_right_after_a_batch_was_stored_keeps_that_batch(store, fake_store, search_index, monkeypatch):  # noqa: F811
    row = await search_card(store, fake_store)
    set_proposal = proposals.message_access.set_proposal

    async def act(message_id, kind):
        return SimpleNamespace(id=f"undo-{message_id}")

    async def stored_then_stopped(proposal_id, **fields):
        stored = await set_proposal(proposal_id, **fields)
        if fields["proposal_status"] == "running" and proposals.proposal_view(stored).result.search_progress.processed == 2:
            # The first batch's progress is stored. The search itself is stopped, as at shutdown.
            asyncio.current_task().cancel()
            await asyncio.sleep(0)
        return stored

    monkeypatch.setattr(proposals.actions, "apply_action", act)
    monkeypatch.setattr(proposals.message_access, "set_proposal", stored_then_stopped)
    monkeypatch.setattr(proposals, "SEARCH_BATCH_SIZE", 2)
    with pytest.raises(asyncio.CancelledError):
        await asyncio.ensure_future(proposals.confirm(row.id, selected_ids=[], acknowledge="search"))
    result = proposals.proposal_view(row).result
    # The two archived mails keep their undo IDs; only the mail of the batch never started is open.
    assert row.proposal_status == "partial" and (result.done, result.undo_action_ids) == (2, ["undo-mail-0", "undo-mail-1"])
    assert result.search_progress.processed == 2
    assert [(problem.id, problem.code) for problem in result.failed] == [("mail-2", "interrupted")]


async def test_a_search_stopped_after_its_first_archive_keeps_the_undo_ids_of_what_was_archived(store, fake_store, search_index, monkeypatch):  # noqa: F811
    row = await search_card(store, fake_store)
    searching, archived, answer = [], asyncio.Event(), asyncio.Event()

    async def lookup(filters, *, ids=None, session=None):
        searching.append(asyncio.current_task())
        return await search_index(filters, ids=ids)

    async def act(message_id, kind):
        if message_id == "mail-1":
            # The provider has archived the mail; its answer with the undo ID is still on its way.
            archived.set()
            await answer.wait()
        return SimpleNamespace(id=f"undo-{message_id}")

    monkeypatch.setattr(proposals.mail_access, "proposal_search_ids", lookup)
    monkeypatch.setattr(proposals.actions, "apply_action", act)
    running = asyncio.ensure_future(proposals.confirm(row.id, selected_ids=[], acknowledge="search"))
    await archived.wait()
    # The first mail is archived and recorded. The search itself is stopped, as at shutdown,
    # while the second is under way: that mail is finished first, the third never started.
    searching[0].cancel()
    await asyncio.sleep(0)
    assert row.proposal_status == "running"
    answer.set()
    with pytest.raises(asyncio.CancelledError):
        await running
    result = proposals.proposal_view(row).result
    assert row.proposal_status == "partial" and (result.done, result.undo_action_ids) == (2, ["undo-mail-0", "undo-mail-1"])
    assert [(problem.id, problem.code) for problem in result.failed] == [("mail-2", "interrupted")]


async def filing_search(account, fake_store, monkeypatch, where, breaks):
    """A pending card that files the five mails a search finds into a new label, two per batch.

    A filing batch commits its mails together with the card's count. The first batch calls
    ``breaks`` at ``where``: before its commit, at it (the transaction is stored, and the break
    takes the place of its answer) or right after it.
    """
    from db.accessors import mail_filing
    from db.models.mail_folder import MailFolder

    ids = [f"receipt-{index}" for index in range(5)]
    for id in ids:
        fake_store.messages[id] = MailMessage(id=id, provider_uid=id, account_id=account.id, subject="Receipt")
    filed = AsyncMock(return_value=MailFolder(name="Receipts", kind="label"))
    filed_later = AsyncMock()
    monkeypatch.setattr(mail_filing, "create_and_assign", filed)
    monkeypatch.setattr(mail_filing, "assign", filed_later)
    monkeypatch.setattr(mail_filing.user_preference, "lock", AsyncMock())
    monkeypatch.setattr(proposals.context_access, "is_live", AsyncMock(return_value=True))
    turn = TurnContext("chat", account.id, date.today(), account_ids=[account.id], context_id="live")
    outcome = await execute_tool("propose_filing", {
        "search": {"query": "receipt"}, "new_destination": {"name": "Receipts", "kind": "label"}, "reason": "File receipts",
    }, turn)
    row = outcome.proposal_message
    assert row is not None and row.proposal_status == "pending", outcome.content

    set_proposal = proposals.message_access.set_proposal
    uncommitted, commits = [], []

    async def write_in_session(session, proposal_id, **fields):
        uncommitted.append((proposal_id, fields))
        return row

    async def commit():
        commits.append(where)
        if len(commits) == 1 and where == "before the commit":
            await breaks()
        for proposal_id, fields in uncommitted:
            await set_proposal(proposal_id, **fields)
        uncommitted.clear()
        if len(commits) == 1 and where == "at the commit":
            await breaks()

    async def close(*error):
        # What was not committed is rolled back.
        uncommitted.clear()
        if len(commits) == 1 and where == "after the commit" and not any(error):
            await breaks()

    manager = MagicMock()
    manager.__aenter__.return_value = MagicMock(commit=commit)
    manager.__aexit__.side_effect = close
    monkeypatch.setattr(proposals, "get_session_maker", lambda: lambda: manager)
    monkeypatch.setattr(proposals.message_access, "set_proposal_in_session", write_in_session)
    monkeypatch.setattr(proposals, "SEARCH_BATCH_SIZE", 2)
    return SimpleNamespace(row=row, ids=ids, filed=filed, filed_later=filed_later)


@pytest.mark.parametrize(("where", "kept", "unreadable"), [
    ("at the commit", 2, False), ("after the commit", 2, False), ("before the commit", 0, False),
    ("at the commit", 2, True),
])
async def test_a_filing_search_stopped_around_a_batch_commit_keeps_exactly_what_was_committed(
        store, fake_store, search_index, monkeypatch, where, kept, unreadable):  # noqa: F811
    """The search itself is stopped, as at shutdown, around the commit of its first batch.

    A batch that was committed stays in the final card, also when the commit's answer never
    arrived. A batch that was not committed does not appear in it.
    """
    async def stop():
        if unreadable:
            during_stop.setattr(proposals.message_access, "get_message", AsyncMock(side_effect=OSError("test-only")))
        asyncio.current_task().cancel()
        await asyncio.sleep(0)

    search = await filing_search(store, fake_store, monkeypatch, where, stop)
    row, ids = search.row, search.ids
    with monkeypatch.context() as during_stop:
        # Restore the lookup for the repeated confirmation below.
        with pytest.raises(asyncio.CancelledError):
            await asyncio.ensure_future(proposals.confirm(row.id, selected_ids=[], acknowledge="search"))
    result = proposals.proposal_view(row).result
    # The search got no further than its first batch, and the card counts that batch exactly
    # when its commit went through.
    search.filed.assert_awaited_once()
    search.filed_later.assert_not_awaited()
    assert search.filed.await_args.args[0] == ids[:2]
    assert row.proposal_status == ("running" if unreadable else "partial" if kept else "failed")
    assert (result.done, result.search_progress.processed, result.search_progress.total) == (kept, kept, 5)
    # The mails the search did not finish are unknown or not done, each listed once.
    assert [(problem.id, problem.code) for problem in result.failed] == (
        [] if unreadable else [(id, "interrupted") for id in ids[kept:]])
    with pytest.raises(proposals.ProposalStateError):
        await proposals.confirm(row.id, selected_ids=[], acknowledge="search")


@pytest.mark.parametrize(("where", "card", "kept"), [
    ("at the commit", "read", 2), ("after the commit", "read", 2), ("before the commit", "read", 0),
    ("at the commit", "unread", 2), ("before the commit", "unread", 0),
])
async def test_a_filing_search_whose_batch_fails_around_its_commit_keeps_exactly_what_was_committed(
        store, fake_store, search_index, monkeypatch, caplog, where, card, kept):  # noqa: F811
    """Continue from confirmed progress. Leave an unreadable checkpoint in place."""
    get_message = proposals.message_access.get_message
    unreadable = []

    async def fail():
        if card == "unread":
            # The database is away for a moment: the read of the card that follows fails as well.
            unreadable.append(True)
        raise OSError("test-only")

    async def read(message_id):
        if unreadable:
            unreadable.clear()
            raise OSError("test-only")
        return await get_message(message_id)

    search = await filing_search(store, fake_store, monkeypatch, where, fail)
    row, ids = search.row, search.ids
    monkeypatch.setattr(proposals.message_access, "get_message", read)
    with caplog.at_level(logging.WARNING, logger=proposals.logger.name):
        await proposals.confirm(row.id, selected_ids=[], acknowledge="search")
    result = proposals.proposal_view(row).result
    filings = search.filed.await_args_list + search.filed_later.await_args_list
    assert result.search_progress.total == 5
    if card == "unread":
        assert [call.args[0] for call in filings] == [ids[:2]]
        assert (row.proposal_status, result.done, result.search_progress.processed) == ("running", kept, kept)
        assert result.failed == []
        with pytest.raises(proposals.ProposalStateError):
            await proposals.confirm(row.id, selected_ids=[], acknowledge="search")
        assert search.filed.await_count == 1
        search.filed_later.assert_not_awaited()
    else:
        assert [call.args[0] for call in filings] == [ids[:2], ids[2:4], ids[4:]]
        assert result.search_progress.processed == 5
        assert (row.proposal_status, result.done) == (("done", 5) if kept else ("partial", 3))
        assert [(problem.id, problem.code) for problem in result.failed] == ([] if kept else [(id, "action_failed") for id in ids[:2]])
    assert "proposal_search_batch_failed OSError" in caplog.text and "test-only" not in caplog.text


@pytest.mark.parametrize(("where", "kept"), [("before the commit", 0), ("at the commit", 2)])
async def test_stopping_during_checkpoint_read_still_settles_a_filing_search(
        store, fake_store, search_index, monkeypatch, where, kept):  # noqa: F811
    active_search = None

    async def fail():
        nonlocal active_search
        active_search = asyncio.current_task()
        raise OSError("test-only")

    search = await filing_search(store, fake_store, monkeypatch, where, fail)
    read, reached, release = held()
    keep_progress = proposals._keep_stored_progress

    async def read_checkpoint(*args):
        await read()
        return await keep_progress(*args)

    monkeypatch.setattr(proposals, "_keep_stored_progress", read_checkpoint)
    running = asyncio.create_task(proposals.confirm(search.row.id, selected_ids=[], acknowledge="search"))
    await reached.wait()
    assert active_search is not None
    active_search.cancel()
    await asyncio.sleep(0)
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await running

    result = proposals.proposal_view(search.row).result
    assert search.row.proposal_status == ("partial" if kept else "failed")
    assert result.done == result.search_progress.processed == kept
    assert [(item.id, item.code) for item in result.failed] == [(id, "interrupted") for id in search.ids[kept:]]
    search.filed_later.assert_not_awaited()


async def test_stored_search_progress_is_taken_over_only_from_a_readable_card_that_still_runs(store, monkeypatch, caplog):  # noqa: F811
    def card(processed):
        progress = proposals.SearchProgress(total=5, processed=processed)
        return proposals.Proposal(kind="archive", reason="Example", items=[], result=proposals.ProposalResult(done=processed, search_progress=progress))

    row = await proposals.create_proposal("chat", card(2))
    held = card(0)
    # The card is not running under this search: what it stores is not this search's progress.
    assert await proposals._keep_stored_progress(row.id, held) is False
    assert held.result.search_progress.processed == 0
    row.proposal_status = "running"
    with monkeypatch.context() as unreadable, caplog.at_level(logging.WARNING, logger=proposals.logger.name):
        unreadable.setattr(proposals.message_access, "get_message", AsyncMock(side_effect=OSError("test-only")))
        # Unread, the answer is neither yes nor no.
        assert await proposals._keep_stored_progress(row.id, held) is None
    # Nothing is taken over, and no error takes the place of the error or stop that led here.
    assert held.result.search_progress.processed == 0
    assert "proposal_search_progress_unread OSError" in caplog.text and "test-only" not in caplog.text
    assert await proposals._keep_stored_progress(row.id, held) is True
    assert (held.result.done, held.result.search_progress.processed) == (2, 2)
    # Progress that is not ahead of what the search holds changes nothing.
    ahead = card(4)
    assert await proposals._keep_stored_progress(row.id, ahead) is False
    assert ahead.result.search_progress.processed == 4


async def test_a_mail_that_breaks_off_unrecorded_counts_as_interrupted_with_the_rest(store, monkeypatch):  # noqa: F811
    archive(monkeypatch)
    apply = proposals._apply

    async def broken_second(item, *rest, **kwargs):
        if item.id == "1":
            raise AssertionError("test-only")
        await apply(item, *rest, **kwargs)

    monkeypatch.setattr(proposals, "_apply", broken_second)
    row = await proposals.create_proposal("chat", mail_proposal())
    with pytest.raises(AssertionError):
        await proposals.confirm(row.id, selected_ids=["0", "1", "2"])
    result = proposals.proposal_view(row).result
    # The first mail keeps its undo ID. The one that broke off and the one never reached are
    # unknown or not done, so the card reads neither done nor failed as a whole.
    assert row.proposal_status == "partial" and (result.done, result.undo_action_ids) == (1, ["undo-0"])
    assert [(problem.id, problem.code, problem.outcome) for problem in result.failed] == [
        ("1", "interrupted", "unconfirmed"), ("2", "interrupted", None)]


@pytest.mark.parametrize("status", ["pending", "running", "done", "partial", "failed", "unknown", "cancelled"])
async def test_a_card_says_when_it_was_last_claimed_whatever_its_status(status):
    """The web app compares claim times to tell an answer it holds from a later claim of the same card."""
    claimed = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)
    row = ChatMessage(conversation_id="chat", role="proposal", proposal_json=mail_proposal().model_dump_json(),
                      proposal_status=status, claimed_at=claimed)
    assert to_message_out(row).claimed_at == claimed
    # A card that was never claimed has no time.
    row.claimed_at = None
    assert to_message_out(row).claimed_at is None


@pytest.mark.parametrize("kind,provider,auth_type", [
    ("archive", "google", "oauth2"),
    ("archive", "gmail", connectors.CONNECTOR),
    ("move", "microsoft", "oauth2"),
    ("label", "google", "oauth2"),
])
@pytest.mark.parametrize("receipt", ["committed", "missing", "unreadable"])
async def test_proposal_reads_back_its_own_undo_id_after_a_write_error(
        store, fake_store, monkeypatch, kind, provider, auth_type, receipt):  # noqa: F811
    store.provider, store.auth_type = provider, auth_type
    mail = MailMessage(id="mail", provider_uid="original", account_id=store.id, folder="INBOX")
    fake_store.messages[mail.id] = mail
    old_action = MailAction(message_id=mail.id, account_id=store.id, kind=kind, previous_json="{}")
    fake_store.actions[old_action.id] = old_action
    monkeypatch.setattr(proposals.action_capabilities, "require_action", AsyncMock())

    item = proposals.ProposalItem(id=mail.id, kind="mail", title="Example", subtitle="", source_folder="INBOX")
    destinations = {}
    if kind == "move":
        folder = ProviderFolder(id="receipts", name="Receipts")
        destinations["provider_folders"] = {store.id: folder}
        dispatch = AsyncMock(return_value={"provider_uid": "moved"})
        backend = SimpleNamespace(list_folders=AsyncMock(return_value=[folder]), move=dispatch)
        monkeypatch.setattr(action_backends, "folder_backend", lambda account: backend)
    elif kind == "label":
        labels = {"receipts": "Receipts"}
        destinations["provider_changes"] = {store.id: proposals.ProviderLabelChange(add=labels)}
        dispatch = AsyncMock(return_value=({"folder": "INBOX"}, {"remove": ["receipts"]}))
        backend = SimpleNamespace(list_user_labels=AsyncMock(return_value=labels), change_user_labels=dispatch)
        monkeypatch.setattr(action_backends, "LabelBackend", lambda account: backend)
    else:
        dispatch = AsyncMock(return_value={"folder": "ARCHIVE"})
        monkeypatch.setattr(action_backends, "backend_for", lambda account: SimpleNamespace(apply=dispatch))

    attempted_ids = []
    accessor, name = (mail_action, "save") if kind == "archive" and auth_type == "oauth2" else (mail_message, "commit_trash_move")
    write = getattr(accessor, name)

    async def lose_receipt(*args, **kwargs):
        attempted_ids.append((kwargs["action"] if "action" in kwargs else args[0]).id)
        if receipt != "missing":
            await write(*args, **kwargs)
        raise OSError("test-only")

    monkeypatch.setattr(accessor, name, lose_receipt)
    if receipt == "unreadable":
        monkeypatch.setattr(mail_action, "get_many", AsyncMock(side_effect=OSError("test-only")))
    row = await proposals.create_proposal("chat", proposals.Proposal(kind=kind, reason="Example", items=[item], **destinations))
    await proposals.confirm(row.id, selected_ids=[mail.id])
    undo_id, = attempted_ids
    assert undo_id != old_action.id
    result = proposals.proposal_view(row).result
    assert (undo_id in fake_store.actions) == (receipt != "missing")
    if receipt == "committed":
        assert (row.proposal_status, result.done, result.undo_action_ids) == ("done", 1, [undo_id])
        assert result.failed == []
    else:
        assert (row.proposal_status, result.done, result.undo_action_ids) == ("failed", 0, [])
        assert [(problem.id, problem.code) for problem in result.failed] == [(mail.id, "interrupted")]
    with pytest.raises(proposals.ProposalStateError):
        await proposals.confirm(row.id, selected_ids=[mail.id])
    dispatch.assert_awaited_once()


async def manual_step_card(account, monkeypatch):
    """An unsubscribe card that settled with one manual step, and a claim that takes that step."""
    sender_id = f"{account.id}|weekly@example.org"
    link = "https://newsletter.example.org/leave"
    card = proposals.Proposal(kind="unsubscribe", reason="Example", items=[
        proposals.ProposalItem(id=sender_id, kind="sender", title="Weekly", subtitle="", method="link", target=link)],
        result=proposals.ProposalResult(manual=[proposals.ManualStep(id=sender_id, link=link, attempt_id="attempt")]))
    row = await proposals.create_proposal("chat", card)
    row.proposal_status = "done"

    async def claim_link(message, attempt_id, account_id, address, completed_json):
        message.proposal_status = "running"
        message.proposal_json = completed_json
        return message

    monkeypatch.setattr(proposals.message_access, "claim_manual_unsubscribe", claim_link)
    return row


def sender_archive(monkeypatch):
    """The archiving of a sender's two mails: the first is archived at once, the second waits to be let go."""
    tasks, reached, release = [], asyncio.Event(), asyncio.Event()

    async def act(message_id, kind):
        tasks.append(asyncio.current_task())
        if message_id == "mail-1":
            reached.set()
            await release.wait()
        return SimpleNamespace(id=f"undo-{message_id}")

    monkeypatch.setattr(proposals.newsletters.mail_message, "message_ids_from_sender", AsyncMock(return_value=["mail-0", "mail-1"]))
    monkeypatch.setattr(proposals.newsletters.actions, "apply_action", act)
    return SimpleNamespace(tasks=tasks, reached=reached, release=release)


async def test_a_manual_unsubscribe_step_whose_final_write_is_refused_stays_running_and_is_logged(store, monkeypatch, caplog):  # noqa: F811
    row = await manual_step_card(store, monkeypatch)
    archived = AsyncMock(return_value=["undo"])
    monkeypatch.setattr(proposals.newsletters, "archive_sender", archived)
    writes = refused_writes(monkeypatch, 1)
    with caplog.at_level(logging.ERROR, logger=proposals.logger.name), pytest.raises(OSError):
        await proposals.confirm(row.id, selected_ids=[], manual_attempt_id="attempt")
    assert writes.attempts == 1 and row.proposal_status == "running"
    archived.assert_awaited_once()
    assert f"proposal_end_failed proposal={row.id} kind=unsubscribe error=OSError" in caplog.text


@pytest.mark.parametrize(("stopped", "kept"), [("step", ["undo-mail-0", "undo-mail-1"]), ("archiving", ["undo-mail-0"])])
async def test_a_manual_unsubscribe_step_stopped_after_its_first_archive_keeps_the_undo_ids(store, monkeypatch, stopped, kept):  # noqa: F811
    """The step, or the archiving itself, is stopped, as at shutdown, while the second mail is archived."""
    row = await manual_step_card(store, monkeypatch)
    archive = sender_archive(monkeypatch)
    stepping, complete = [], proposals._complete_link

    async def step(*args):
        stepping.append(asyncio.current_task())
        return await complete(*args)

    monkeypatch.setattr(proposals, "_complete_link", step)
    running = asyncio.ensure_future(proposals.confirm(row.id, selected_ids=[], manual_attempt_id="attempt"))
    await archive.reached.wait()
    checkpoint = to_message_out(row).proposal.result
    assert row.proposal_status == "running" and checkpoint.undo_action_ids == ["undo-mail-0"]
    assert checkpoint.done == 1 and not checkpoint.manual
    (stepping if stopped == "step" else archive.tasks)[0].cancel()
    await asyncio.sleep(0)
    archive.release.set()
    with pytest.raises(asyncio.CancelledError):
        await running
    result = proposals.proposal_view(row).result
    # The step is done either way. A stop of the step waits for the archiving; a stop of the
    # archiving ends it, and the mail it had archived by then keeps its undo ID.
    assert row.proposal_status == "done" and (result.done, result.manual) == (1, [])
    assert result.undo_action_ids == kept


async def test_an_unsubscribe_whose_archiving_is_stopped_keeps_the_undo_ids_it_made(store, fake_store, monkeypatch):  # noqa: F811
    address, target = "weekly@example.org", "mailto:leave@example.org"
    sender_id = f"{store.id}|{address}"
    sender = proposals.newsletters.NewsletterSender(sender_id, store.id, address, "Weekly", 2, 0, None, "mailto", target)
    monkeypatch.setattr(proposals.newsletters, "sender_by_id", AsyncMock(return_value=sender))
    send = AsyncMock()
    monkeypatch.setattr(proposals.newsletters.send, "send_message", send)
    archive = sender_archive(monkeypatch)
    item = proposals.ProposalItem(id=sender_id, kind="sender", title="Weekly", subtitle="", method="mailto", target=target)
    row = await proposals.create_proposal("chat", proposals.Proposal(kind="unsubscribe", reason="Example", items=[item]))
    running = asyncio.ensure_future(proposals.confirm(row.id, selected_ids=[sender_id]))
    await archive.reached.wait()
    checkpoint = to_message_out(row).proposal.result
    assert row.proposal_status == "running" and checkpoint.undo_action_ids == ["undo-mail-0"]
    assert checkpoint.done == 1 and not checkpoint.manual
    attempt, = fake_store.attempts.values()
    outcome_before_stop = attempt.outcome
    # The request is sent and the first mail archived. The sender's run is stopped, as at
    # shutdown, while the second mail is archived.
    archive.tasks[0].cancel()
    with pytest.raises(asyncio.CancelledError):
        await running
    result = proposals.proposal_view(row).result
    assert outcome_before_stop == attempt.outcome == "done"
    assert row.proposal_status == "done" and (result.done, result.undo_action_ids) == (1, ["undo-mail-0"])
    assert result.failed == []
    with pytest.raises(proposals.ProposalStateError):
        await proposals.confirm(row.id, selected_ids=[sender_id])
    send.assert_awaited_once()


@pytest.mark.parametrize("kind", ["archive", "delete", "empty_trash"])
async def test_click_runs_on_after_disconnect_with_exact_selection_and_checkpoint(store, monkeypatch, kind):  # noqa: F811
    card = mail_proposal()
    card.kind = kind
    deleting = kind != "archive"
    calls = []
    reached, release = asyncio.Event(), asyncio.Event()

    async def get(id):
        return SimpleNamespace(id=id, folder="TRASH" if deleting else "INBOX", unverified_connector=False)

    async def change(id, *args):
        calls.append(id)
        if id == "0":
            reached.set()
            await release.wait()
            raise proposals.actions.ActionUnsupportedError
        return SimpleNamespace(id="undo-" + id)

    monkeypatch.setattr(proposals.mail_access, "get_message", get)
    monkeypatch.setattr(proposals.actions, "apply_delete" if deleting else "apply_action", change)
    row = await proposals.create_proposal("chat", card)
    checkpoints = []
    checkpoint = proposals.message_access.checkpoint_items

    async def save(*args, **kwargs):
        stored = await checkpoint(*args, **kwargs)
        checkpoints.append(to_message_out(row).proposal)
        return stored

    monkeypatch.setattr(proposals.message_access, "checkpoint_items", save)
    run = asyncio.create_task(proposals.confirm(row.id, selected_ids=["2", "0"], acknowledge=kind if deleting else None))
    await reached.wait()
    run.cancel()
    await asyncio.sleep(0)
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await run
    assert calls == ["0", "2"] and row.proposal_status == "partial"
    assert [item.selected for item in checkpoints[0].items] == [True, False, True]
    assert [(card.result.item_progress.processed, card.result.item_progress.total) for card in checkpoints] == [
        (0, 2), (1, 2), (2, 2)]
    assert [(p.id, p.code) for p in checkpoints[1].result.failed] == [("0", "action_unsupported")]
    assert checkpoints[1].result.done == 0 and checkpoints[1].result.item_progress.current_id == "2"
    assert checkpoints[2].result.done == 1 and checkpoints[2].result.undo_action_ids == ([] if deleting else ["undo-2"])


async def test_checkpoint_error_stops_before_another_dispatch_and_settles(store, monkeypatch):  # noqa: F811
    action = archive(monkeypatch)
    row = await proposals.create_proposal("chat", mail_proposal())
    monkeypatch.setattr(proposals.message_access, "checkpoint_items", AsyncMock(side_effect=[True, OSError()]))
    updated = await proposals.confirm(row.id, selected_ids=["0", "1", "2"])
    action.assert_awaited_once_with("0", "archive")
    result = proposals.proposal_view(updated).result
    assert updated.proposal_status == "partial" and result.item_progress.processed == 1
    assert result.undo_action_ids == ["undo-0"] and result.item_progress.current_id is None
    assert [(p.id, p.code) for p in result.failed] == [(row.id, "interrupted")]
