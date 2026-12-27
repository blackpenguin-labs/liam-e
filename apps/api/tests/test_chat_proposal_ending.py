"""A confirmation that commits its claim first ends its own card on every way out.

Covers what the paths share (``proposals._Ending``): an error, a cancellation, a second
cancellation while the result is stored, a final write the database refuses, and a cancellation
that arrives while the claim commits. Calendar and Google Tasks cards sit with their own suites
(``test_calendar_proposals.py``, ``test_chat_google_tasks.py``), the draft save with
``test_mail_drafts.py``.
"""

import asyncio
import logging
from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from db.models.mail_message import MailMessage

from api.mail import proposals
from api.mail.agent_tools import TurnContext, execute_tool
from api.mail.connector_mailbox import encode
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

    async def manual(item, result):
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

    async def broken_second(item, *rest):
        if item.id == "mail-1":
            raise AssertionError("test-only")
        await apply(item, *rest)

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
    running.cancel()
    await asyncio.sleep(0)
    assert row.proposal_status == "running"
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await running
    assert row.proposal_status == "done" and proposals.proposal_view(row).result.done == 3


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


async def test_a_mail_that_breaks_off_unrecorded_counts_as_interrupted_with_the_rest(store, monkeypatch):  # noqa: F811
    archive(monkeypatch)
    apply = proposals._apply

    async def broken_second(item, *rest):
        if item.id == "1":
            raise AssertionError("test-only")
        await apply(item, *rest)

    monkeypatch.setattr(proposals, "_apply", broken_second)
    row = await proposals.create_proposal("chat", mail_proposal())
    with pytest.raises(AssertionError):
        await proposals.confirm(row.id, selected_ids=["0", "1", "2"])
    result = proposals.proposal_view(row).result
    # The first mail keeps its undo ID. The one that broke off and the one never reached are
    # unknown or not done, so the card reads neither done nor failed as a whole.
    assert row.proposal_status == "partial" and (result.done, result.undo_action_ids) == (1, ["undo-0"])
    assert [(problem.id, problem.code) for problem in result.failed] == [("1", "interrupted"), ("2", "interrupted")]


async def test_a_manual_unsubscribe_step_whose_final_write_is_refused_stays_running_and_is_logged(store, monkeypatch, caplog):  # noqa: F811
    sender_id = f"{store.id}|weekly@example.org"
    link = "https://newsletter.example.org/leave"
    card = proposals.Proposal(kind="unsubscribe", reason="Example", items=[
        proposals.ProposalItem(id=sender_id, kind="sender", title="Weekly", subtitle="", method="link", target=link)],
        result=proposals.ProposalResult(manual=[proposals.ManualStep(id=sender_id, link=link, attempt_id="attempt")]))
    row = await proposals.create_proposal("chat", card)
    row.proposal_status = "done"

    async def claim_link(message, attempt_id, account_id, address):
        message.proposal_status = "running"
        return True

    archived = AsyncMock(return_value=["undo"])
    monkeypatch.setattr(proposals.message_access, "claim_manual_unsubscribe", claim_link)
    monkeypatch.setattr(proposals.newsletters, "archive_sender", archived)
    writes = refused_writes(monkeypatch, 1)
    with caplog.at_level(logging.ERROR, logger=proposals.logger.name), pytest.raises(OSError):
        await proposals.confirm(row.id, selected_ids=[], manual_attempt_id="attempt")
    assert writes.attempts == 1 and row.proposal_status == "running"
    archived.assert_awaited_once()
    assert f"proposal_end_failed proposal={row.id} kind=unsubscribe error=OSError" in caplog.text
