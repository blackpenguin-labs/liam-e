import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from db.models.mail_message import MailMessage

from api.llm.base import ChatCompletionTruncated, ChatProviderHTTPError, LLMConfigurationError
from api.llm.mistral import MistralChatProvider
from api.mail import classification, insights, jobs


@pytest.fixture
def worker(monkeypatch):
    messages = {name: MailMessage(id=name, account_id="account", provider_uid=name, body_text=f"{name} body")
                for name in ("newer", "older", "oldest")}
    stored = {}

    async def pending_ids(*, limit, exclude_account_ids, exclude_ids):
        return [name for name in messages if name not in stored and name not in exclude_ids][:limit]

    async def pending_message(message_id, *, exclude_account_ids):
        return messages[message_id]

    async def store(message, **values):
        stored[message.id] = values

    provider = SimpleNamespace(prepare=AsyncMock(), complete=AsyncMock(return_value='{"category":"invoice","tags":["tax"]}'))
    monkeypatch.setattr(classification, "chat_provider", lambda *_: provider)
    monkeypatch.setattr(classification.classification_env, "mail_classification_enabled", True)
    monkeypatch.setattr(classification.mail_classification, "pending_ids", AsyncMock(side_effect=pending_ids))
    monkeypatch.setattr(classification.mail_classification, "pending_message", pending_message)
    monkeypatch.setattr(classification.mail_classification, "store_background", store)
    monkeypatch.setattr(classification.mail_job, "classification_should_yield", AsyncMock(return_value=False))
    return SimpleNamespace(batch=classification.ClassificationBatch(), provider=provider, stored=stored, stop=asyncio.Event())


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
        stop.set()

    async def complete(**_):
        assert run_summary.await_count == 2
        return '{"category":"other","tags":[]}'

    monkeypatch.setattr(jobs, "_wait_for_stop", stop_after_iteration)
    worker.provider.complete.side_effect = complete
    await jobs.summary_loop(worker.stop)
    assert list(worker.stored) == ["newer", "older", "oldest"]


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


@pytest.mark.parametrize(("stage", "error"), [
    ("complete", httpx.ConnectError("connection failed")),
    ("complete", httpx.ReadTimeout("request timed out")),
    ("complete", ChatProviderHTTPError(503)),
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


async def test_persistent_request_refusal_pauses_after_one_unlimited_retry(worker):
    worker.provider.complete.side_effect = ChatProviderHTTPError(400)
    await worker.batch.run(worker.stop)
    assert [call.kwargs["max_tokens"] for call in worker.provider.complete.await_args_list] == [
        insights.insight_env.mail_insight_max_tokens, None,
    ]
    assert worker.batch.failures == worker.stored == {}


async def test_classification_rechecks_yield_before_resending_mail(worker):
    async def refuse_request(*, resend_allowed, **_):
        classification.mail_job.classification_should_yield.return_value = True
        assert not await resend_allowed()
        raise ChatProviderHTTPError(400)

    worker.provider.complete.side_effect = refuse_request
    await worker.batch.run(worker.stop)
    worker.provider.complete.assert_awaited_once()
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
async def test_bad_reply_exhausts_retries_and_does_not_block_other_mail(worker, monkeypatch, caplog, bad_reply):
    monkeypatch.setattr(classification, "BATCH_LIMIT", 2)

    async def complete(*, messages, json_schema, **_):
        assert set(json_schema["schema"]["properties"]) == {"category", "tags"}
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
