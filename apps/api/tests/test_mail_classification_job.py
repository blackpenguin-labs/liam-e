import asyncio
from datetime import UTC, datetime, timedelta
from time import perf_counter
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from db.models.mail_message import MailMessage
from env.mail_classification_concurrency import Env as ConcurrencyEnv
from pydantic import ValidationError

from api.llm.base import ChatCompletionTruncated, ChatProviderHTTPError, LLMConfigurationError
from api.llm.mistral import MistralChatProvider
from api.llm.openai_compatible import OpenAICompatibleProvider
from api.mail import classification, insights, jobs


ANSWER = '{"category":"invoice","tags":["tax"]}'


def synthetic_message(name, body=None):
    return MailMessage(id=name, account_id="account", provider_uid=name, subject=name,
                       body_text=body if body is not None else f"{name} body")


def request_id(messages):
    return messages[1]["content"].splitlines()[1].removeprefix("Betreff: ")


@pytest.fixture
def worker(monkeypatch):
    messages = {name: synthetic_message(name) for name in ("newer", "older", "oldest")}
    stored = {}
    all_stored = asyncio.Event()

    async def pending_ids(*, limit, exclude_account_ids, exclude_ids):
        return [name for name in messages if name not in stored and name not in exclude_ids][:limit]

    async def pending_message(message_id, *, exclude_account_ids):
        return messages[message_id]

    async def store(message, **values):
        assert message.id not in stored
        stored[message.id] = values
        if stored.keys() == messages.keys():
            all_stored.set()

    provider = SimpleNamespace(prepare=AsyncMock(), complete=AsyncMock(return_value=ANSWER))
    monkeypatch.setattr(classification, "chat_provider", lambda *_: provider)
    monkeypatch.setattr(classification.classification_env, "mail_classification_enabled", True)
    monkeypatch.setattr(classification.concurrency_env, "mail_classification_concurrency", "1")
    monkeypatch.setattr(classification.mail_classification, "pending_ids", AsyncMock(side_effect=pending_ids))
    monkeypatch.setattr(classification.mail_classification, "pending_message", pending_message)
    monkeypatch.setattr(classification.mail_classification, "store_background", store)
    monkeypatch.setattr(classification.mail_job, "classification_should_yield", AsyncMock(return_value=False))
    return SimpleNamespace(batch=classification.ClassificationBatch(), provider=provider, messages=messages,
                           stored=stored, all_stored=all_stored, stop=asyncio.Event())


@pytest.mark.parametrize("configured", [None, "", "1", "2", "4", "0", "-1", "3", "5", "2.5", "invalid"])
def test_classification_concurrency_env(monkeypatch, configured):
    if configured is None:
        monkeypatch.delenv("MAIL_CLASSIFICATION_CONCURRENCY", raising=False)
    else:
        monkeypatch.setenv("MAIL_CLASSIFICATION_CONCURRENCY", configured)
    if configured in (None, "", "1", "2", "4"):
        assert ConcurrencyEnv(_env_file=None).mail_classification_concurrency == (configured or "1")
    else:
        with pytest.raises(ValidationError, match="mail_classification_concurrency"):
            ConcurrencyEnv(_env_file=None)


async def test_disabled_summary_loop_makes_no_classification_calls(worker, monkeypatch):
    monkeypatch.setattr(classification.classification_env, "mail_classification_enabled", False)
    monkeypatch.setattr(jobs, "run_once", AsyncMock(return_value=False))

    async def stop_after_iteration(stop, _):
        stop.set()

    monkeypatch.setattr(jobs, "_wait_for_stop", stop_after_iteration)
    await jobs.summary_loop(worker.stop)
    worker.provider.prepare.assert_not_awaited()
    classification.mail_classification.pending_ids.assert_not_awaited()


async def test_summary_loop_runs_classification_after_summaries(worker, monkeypatch):
    run_summary = AsyncMock(side_effect=[True, False])
    monkeypatch.setattr(jobs, "run_once", run_summary)

    async def stop_after_iteration(stop, _):
        await worker.all_stored.wait()
        stop.set()

    async def complete(**_):
        assert run_summary.await_count == 2
        return '{"category":"other","tags":[]}'

    monkeypatch.setattr(jobs, "_wait_for_stop", stop_after_iteration)
    worker.provider.complete.side_effect = complete
    await jobs.summary_loop(worker.stop)
    assert list(worker.stored) == ["newer", "older", "oldest"]


@pytest.mark.parametrize("cap", [1, 2, 4])
async def test_worker_refills_only_free_slots_and_writes_each_id_once(worker, monkeypatch, cap):
    monkeypatch.setattr(classification.concurrency_env, "mail_classification_concurrency", str(cap))
    monkeypatch.setattr(jobs, "run_once", AsyncMock(return_value=False))
    ids = [f"mail-{index}" for index in range(8)]
    worker.messages.clear()
    worker.messages.update((name, synthetic_message(name)) for name in ids)
    release = {name: asyncio.Event() for name in ids}
    started = asyncio.Queue()
    active = set()
    peak = 0

    async def complete(*, messages, **_):
        nonlocal peak
        name = request_id(messages)
        assert name not in active
        active.add(name)
        peak = max(peak, len(active))
        started.put_nowait(name)
        await release[name].wait()
        active.remove(name)
        return ANSWER

    worker.provider.complete.side_effect = complete
    async with asyncio.timeout(3), asyncio.TaskGroup() as tasks:
        tasks.create_task(jobs.summary_loop(worker.stop))
        assert [await started.get() for _ in range(cap)] == ids[:cap]
        assert active == set(ids[:cap])
        # Free only the last slot. With cap > 1, the newest mail is still in flight.
        release[ids[cap - 1]].set()
        assert await started.get() == ids[cap]
        assert list(worker.stored) == [ids[cap - 1]]
        for event in release.values():
            event.set()
        await worker.all_stored.wait()
        worker.stop.set()

    assert peak == cap
    assert not active
    assert set(worker.stored) == set(ids)
    assert worker.provider.complete.await_count == len(ids)


async def test_summary_worker_claims_due_summary_while_classification_is_in_flight(worker, monkeypatch):
    monkeypatch.setattr(classification.concurrency_env, "mail_classification_concurrency", "2")
    started = asyncio.Queue()
    release = {name: asyncio.Event() for name in worker.messages}
    priority_seen = asyncio.Event()
    poll = asyncio.Event()
    summary_started = asyncio.Event()
    release_summary = asyncio.Event()
    summary_finished = asyncio.Event()
    state = "idle"

    async def should_yield(_):
        if state in ("queued", "running"):
            priority_seen.set()
            return True
        return False

    async def claim(*_, summaries, **__):
        nonlocal state
        assert summaries is True
        if state == "queued":
            state = "running"
            return SimpleNamespace(kind="insights", id="summary", payload_json="{}", attempts=1)
        return None

    async def summarize(_):
        summary_started.set()
        await release_summary.wait()

    async def finish(*_):
        nonlocal state
        state = "done"
        summary_finished.set()
        return True

    async def wait(_, __):
        await poll.wait()
        poll.clear()

    async def complete(*, messages, **_):
        name = request_id(messages)
        started.put_nowait(name)
        await release[name].wait()
        return ANSWER

    worker.provider.complete.side_effect = complete
    monkeypatch.setattr(classification.mail_job, "classification_should_yield", should_yield)
    monkeypatch.setattr(jobs.mail_job, "claim_next", claim)
    monkeypatch.setattr(jobs.mail_job, "finish", finish)
    monkeypatch.setitem(jobs._handlers, "insights", summarize)
    monkeypatch.setattr(jobs, "_wait_for_stop", wait)

    async with asyncio.timeout(3), asyncio.TaskGroup() as tasks:
        tasks.create_task(jobs.summary_loop(worker.stop))
        assert {await started.get(), await started.get()} == {"newer", "older"}
        state = "queued"
        release["newer"].set()
        await priority_seen.wait()
        poll.set()
        await summary_started.wait()
        assert list(worker.stored) == ["newer"]
        assert not release["older"].is_set()
        release["older"].set()
        release_summary.set()
        await summary_finished.wait()
        worker.stop.set()
        poll.set()

    assert list(worker.stored) == ["newer", "older"]
    assert worker.provider.complete.await_count == 2


@pytest.mark.parametrize("cancel", [False, True])
async def test_summary_worker_stop_drains_or_cancels_started_requests(worker, monkeypatch, cancel):
    monkeypatch.setattr(classification.concurrency_env, "mail_classification_concurrency", "2")
    monkeypatch.setattr(jobs, "run_once", AsyncMock(return_value=False))
    started = asyncio.Queue()
    release = asyncio.Event()
    settled = set()

    async def complete(*, messages, **_):
        name = request_id(messages)
        started.put_nowait(name)
        try:
            await release.wait()
            return ANSWER
        finally:
            settled.add(name)

    worker.provider.complete.side_effect = complete
    async with asyncio.timeout(3), asyncio.TaskGroup() as tasks:
        task = tasks.create_task(jobs.summary_loop(worker.stop))
        assert {await started.get(), await started.get()} == {"newer", "older"}
        worker.stop.set()
        if cancel:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            release.set()
            await task

    assert settled == {"newer", "older"}
    assert set(worker.stored) == (set() if cancel else settled)
    assert worker.provider.complete.await_count == 2


@pytest.mark.parametrize("cap", [1, 2, 4])
async def test_synthetic_backfill_throughput(worker, monkeypatch, cap):
    monkeypatch.setattr(classification.concurrency_env, "mail_classification_concurrency", str(cap))
    monkeypatch.setattr(jobs, "run_once", AsyncMock(return_value=False))
    delays = (0.01, 0.02, 0.03, 0.04)
    examples = ("A parcel is on its way.", "Please review the invoice.", "Here is the agenda.",
                "The reservation has been confirmed.")
    fixture = {f"mail-{index}": (examples[index % 4] * (index + 1), delays[index % 4]) for index in range(20)}
    worker.messages.clear()
    worker.messages.update((name, synthetic_message(name, body)) for name, (body, _) in fixture.items())
    active = peak = 0

    async def complete(*, messages, **_):
        nonlocal active, peak
        active += 1
        peak = max(active, peak)
        try:
            await asyncio.sleep(fixture[request_id(messages)][1])
            return ANSWER
        finally:
            active -= 1

    async def wait(stop, _):
        await worker.all_stored.wait()
        stop.set()

    monkeypatch.setattr(jobs, "_wait_for_stop", wait)
    worker.provider.complete.side_effect = complete
    start = perf_counter()
    await asyncio.wait_for(jobs.summary_loop(worker.stop), timeout=5)
    elapsed = perf_counter() - start
    errors = len(fixture) - len(worker.stored)

    print(f"cap={cap} elapsed={elapsed:.3f}s throughput={len(worker.stored) / elapsed:.1f} mail/s peak={peak} errors={errors}")
    assert errors == active == 0
    assert peak == cap
    assert worker.provider.complete.await_count == len(fixture)


async def test_classification_yields_between_messages(worker):
    due = classification.mail_job.classification_should_yield
    due.side_effect = [False, False, False, True]
    await worker.batch.run(worker.stop)
    assert list(worker.stored) == ["newer"]
    worker.provider.complete.assert_awaited_once()


@pytest.mark.parametrize("status", sorted(classification.ACCESS_ERROR_STATUSES))
async def test_access_error_pauses_batch_and_preserves_attempts(worker, status):
    worker.provider.complete.side_effect = ChatProviderHTTPError(status)
    await worker.batch.run(worker.stop)
    await worker.batch.run(worker.stop)
    assert insights.access_paused()
    assert worker.batch.failures == worker.stored == {}
    worker.provider.complete.assert_awaited_once()
    classification.mail_classification.pending_ids.assert_awaited_once()

    insights._note_access_error(datetime.now(UTC) - timedelta(hours=2))
    worker.provider.complete.side_effect = None
    await worker.batch.run(worker.stop)
    assert list(worker.stored) == ["newer", "older", "oldest"]
    assert not insights.access_paused()


@pytest.mark.parametrize("probe_status", [None, 403, 503])
async def test_parallel_refusal_probe_distinguishes_mail_from_model_failure(worker, monkeypatch, probe_status):
    monkeypatch.setattr(classification.concurrency_env, "mail_classification_concurrency", "2")
    older_started = asyncio.Event()
    release_older = asyncio.Event()
    probe_finished = asyncio.Event()
    refilled = asyncio.Event()
    seen = []

    async def complete(*, messages, **_):
        body = messages[1]["content"]
        if body == classification._PROBE_MAIL:
            seen.append("probe")
            await older_started.wait()
            probe_finished.set()
            if probe_status is not None:
                raise ChatProviderHTTPError(probe_status)
            return ANSWER
        name = request_id(messages)
        seen.append(name)
        if name == "newer":
            raise ChatProviderHTTPError(422)
        if name == "older":
            older_started.set()
            await release_older.wait()
        else:
            refilled.set()
        return ANSWER

    worker.provider.complete.side_effect = complete
    async with asyncio.timeout(3), asyncio.TaskGroup() as tasks:
        tasks.create_task(worker.batch.run(worker.stop))
        await probe_finished.wait()
        if probe_status is None:
            await refilled.wait()
        release_older.set()

    assert insights.access_paused() == (probe_status == 403)
    if probe_status is None:
        assert worker.batch.failures == {"newer": 1}
        assert list(worker.stored) == ["oldest", "older"]
        assert sorted(seen) == ["newer", "older", "oldest", "probe"]
    else:
        assert worker.batch.failures == {}
        assert list(worker.stored) == ["older"]
        assert sorted(seen) == ["newer", "older", "probe"]


async def test_summary_started_before_classification_access_error_cannot_clear_pause(worker, monkeypatch):
    summary_started = asyncio.Event()
    release_summary = asyncio.Event()
    messages = [synthetic_message(name) for name in ("summary-first", "summary-second")]
    monkeypatch.setattr(insights.mail_message, "unread_without_insight", AsyncMock(return_value=messages))
    store = AsyncMock(return_value=object())
    monkeypatch.setattr(insights.mail_insight, "store_if_missing", store)

    async def summarize(**_):
        summary_started.set()
        await release_summary.wait()
        return '{"points":["Summary"],"deadline":null,"needs_reply":false,"followups":[]}'

    provider = SimpleNamespace(prepare=AsyncMock(), complete=AsyncMock(side_effect=summarize))
    monkeypatch.setattr(insights, "chat_provider", lambda *_: provider)
    worker.provider.complete.side_effect = ChatProviderHTTPError(403)

    async def run_summary():
        with pytest.raises(insights.InsightsPaused):
            await insights.fill_missing(limit=2, days=30)

    async with asyncio.timeout(3), asyncio.TaskGroup() as tasks:
        tasks.create_task(run_summary())
        await summary_started.wait()
        await worker.batch.run(worker.stop)
        assert insights.access_paused()
        release_summary.set()

    provider.complete.assert_awaited_once()
    store.assert_awaited_once()
    assert store.await_args.args == ("summary-first",)
    assert insights.access_paused()


async def test_stop_during_queue_lookup_prevents_dispatch(worker, monkeypatch):
    async def should_yield(_):
        if worker.provider.prepare.await_count:
            worker.stop.set()
        return False

    monkeypatch.setattr(classification.mail_job, "classification_should_yield", should_yield)
    await worker.batch.run(worker.stop)
    worker.provider.prepare.assert_awaited_once()
    worker.provider.complete.assert_not_awaited()


@pytest.mark.parametrize(("stage", "error"), [
    ("complete", httpx.ConnectError("connection failed")),
    ("complete", httpx.ReadTimeout("request timed out")),
    ("complete", ChatProviderHTTPError(429)),
    ("prepare", LLMConfigurationError("model configuration unavailable")),
])
async def test_service_outage_pauses_each_pass_without_spending_attempts(worker, stage, error):
    unavailable = getattr(worker.provider, stage)
    unavailable.side_effect = error
    passes = classification.MAX_ATTEMPTS + 1
    for _ in range(passes):
        await worker.batch.run(worker.stop)

    assert unavailable.await_count == passes
    assert worker.batch.failures == worker.stored == {}

    unavailable.side_effect = None
    await worker.batch.run(worker.stop)
    assert list(worker.stored) == ["newer", "older", "oldest"]


async def test_classification_retries_once_without_summary_token_limit(worker, monkeypatch):
    monkeypatch.setattr(insights.insight_env, "mail_insight_max_tokens", 321)
    answer = worker.provider.complete.return_value
    worker.provider.complete.side_effect = [ChatProviderHTTPError(400), answer, answer, answer]
    await worker.batch.run(worker.stop)
    assert [call.kwargs["max_tokens"] for call in worker.provider.complete.await_args_list] == [321, None, 321, 321]
    assert worker.batch.failures == {}
    assert list(worker.stored) == ["newer", "older", "oldest"]


@pytest.mark.parametrize("status", [400, 413, 422, 500, 503])
async def test_persistent_request_refusal_eventually_skips_only_that_mail(worker, monkeypatch, caplog, status):
    monkeypatch.setattr(classification, "BATCH_LIMIT", 1)
    refused_limits = []
    probe_limits = []

    async def complete(*, messages, max_tokens, **_):
        if "newer body" in messages[1]["content"]:
            refused_limits.append(max_tokens)
            raise ChatProviderHTTPError(status)
        if "Meeting notes" in messages[1]["content"]:
            probe_limits.append(max_tokens)
        return worker.provider.complete.return_value

    worker.provider.complete.side_effect = complete
    for attempt in range(1, classification.MAX_ATTEMPTS + 1):
        await worker.batch.run(worker.stop)
        assert worker.batch.failures == {"newer": attempt}
        assert worker.stored == {}
    for _ in range(3):
        await worker.batch.run(worker.stop)

    limit = insights.insight_env.mail_insight_max_tokens
    assert refused_limits == ([limit, None] if status == 400 else [limit]) * classification.MAX_ATTEMPTS
    assert probe_limits == [None if status == 400 else limit] * classification.MAX_ATTEMPTS
    assert list(worker.stored) == ["older", "oldest"]
    assert f"status={status} attempt=3/3" in caplog.text
    assert "newer body" not in caplog.text


@pytest.mark.parametrize(("status", "requests_per_pass"), [(400, 3), (422, 2), (503, 2)])
async def test_model_wide_http_refusal_spends_no_attempts(worker, status, requests_per_pass):
    worker.provider.complete.side_effect = ChatProviderHTTPError(status)
    passes = classification.MAX_ATTEMPTS + 1
    for _ in range(passes):
        await worker.batch.run(worker.stop)

    assert worker.provider.complete.await_count == passes * requests_per_pass
    assert worker.batch.failures == worker.stored == {}

    worker.provider.complete.side_effect = None
    await worker.batch.run(worker.stop)
    assert list(worker.stored) == ["newer", "older", "oldest"]


@pytest.mark.parametrize("status", [400, 422])
async def test_classification_rechecks_yield_before_retry_or_probe(worker, status):
    async def refuse_request(*, resend_allowed, **_):
        classification.mail_job.classification_should_yield.return_value = True
        assert not await resend_allowed()
        raise ChatProviderHTTPError(status)

    worker.provider.complete.side_effect = refuse_request
    await worker.batch.run(worker.stop)
    worker.provider.complete.assert_awaited_once()
    assert worker.batch.failures == worker.stored == {}


async def test_classification_yields_before_provider_format_fallback(worker, monkeypatch):
    transport = AsyncMock()

    async def reject_format(request):
        classification.mail_job.classification_should_yield.return_value = True
        return httpx.Response(400)

    transport.side_effect = reject_format
    provider = OpenAICompatibleProvider(base_url="https://model.example.org/v1", api_key=None)
    provider.transport = httpx.MockTransport(transport)
    monkeypatch.setattr(classification, "chat_provider", lambda *_: provider)

    await worker.batch.run(worker.stop)

    transport.assert_awaited_once()
    assert worker.batch.failures == worker.stored == {}


@pytest.mark.parametrize("answer", ["invalid JSON", ChatCompletionTruncated("Completion finished unsuccessfully")])
async def test_unusable_probe_does_not_spend_a_mail_attempt(worker, answer):
    worker.provider.complete.side_effect = [ChatProviderHTTPError(500), answer]
    await worker.batch.run(worker.stop)
    assert worker.provider.complete.await_count == 2
    assert worker.batch.failures == worker.stored == {}


async def test_mistral_completion_without_choices_spends_attempt(worker, monkeypatch):
    choice = SimpleNamespace(
        finish_reason="stop", message=SimpleNamespace(content=worker.provider.complete.return_value),
    )
    complete = AsyncMock(side_effect=[
        SimpleNamespace(choices=[]),
        SimpleNamespace(choices=[choice]),
        SimpleNamespace(choices=[choice]),
    ])
    provider = MistralChatProvider(SimpleNamespace(chat=SimpleNamespace(complete_async=complete)))
    monkeypatch.setattr(classification, "chat_provider", lambda *_: provider)

    await worker.batch.run(worker.stop)
    assert worker.batch.failures == {"newer": 1}
    assert list(worker.stored) == ["older", "oldest"]


@pytest.mark.parametrize("bad_reply", [
    '{"category":"invented category","tags":[]}',
    "invalid JSON",
    ChatCompletionTruncated("Completion finished unsuccessfully"),
])
@pytest.mark.parametrize("cap", ["1", "2"])
async def test_bad_reply_exhausts_retries_and_does_not_block_other_mail(worker, monkeypatch, caplog, bad_reply, cap):
    monkeypatch.setattr(classification, "BATCH_LIMIT", 2)
    monkeypatch.setattr(classification.concurrency_env, "mail_classification_concurrency", cap)

    async def complete(*, messages, json_schema, **_):
        assert set(json_schema["schema"]["properties"]) == {"category", "tags"}
        await asyncio.sleep(0)
        if "newer body" in messages[1]["content"]:
            if isinstance(bad_reply, Exception):
                raise bad_reply
            return bad_reply
        return '{"category":"invoice","tags":["tax","tax","invented tag"]}'

    worker.provider.complete.side_effect = complete
    await worker.batch.run(worker.stop)
    assert list(worker.stored) == ["older"]
    for _ in range(classification.MAX_ATTEMPTS + 1):
        await worker.batch.run(worker.stop)
    assert list(worker.stored) == ["older", "oldest"]
    assert all(values["tags"] == ["tax"] for values in worker.stored.values())
    assert worker.provider.complete.await_count == classification.MAX_ATTEMPTS + 2
    assert "attempt=3/3" in caplog.text
    assert "newer body" not in caplog.text and "invented category" not in caplog.text
    assert "invalid JSON" not in caplog.text
