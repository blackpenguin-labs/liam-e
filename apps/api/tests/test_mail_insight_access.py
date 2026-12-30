"""Insights when the model API refuses access (401, 402, 403) and when it fails for other reasons.

The model client is the recording fake; errors are the SDK's own ``SDKError`` built from synthetic
responses, so the status is read the way the real client reports it.
"""

import json
import logging
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import httpx2
import pytest
from db.accessors import mail_job
from db.models.mail_insight import MailInsight
from db.models.mail_job import MailJob
from db.models.mail_message import MailMessage
from mistralai.client.errors import SDKError
from support.fake_mistral import FakeMistral

from api.mail import insights, jobs

PROVIDER_TEXT = "provider detail that must never reach a log or an answer"
ACCESS_STATUSES = (401, 402, 403)


def message(message_id: str = "m1") -> MailMessage:
    return MailMessage(id=message_id, account_id="a1", provider_uid=message_id, body_text="Bitte bis Dienstag antworten.")


def payload() -> str:
    return json.dumps({"points": ["Wichtig"], "deadline": None, "needs_reply": False, "followups": []})


def http_error(status: int) -> SDKError:
    return SDKError("API error occurred", httpx2.Response(status, text=PROVIDER_TEXT))


@pytest.fixture
def model(monkeypatch):
    fake = FakeMistral()
    monkeypatch.setattr(insights, "mistral_client", lambda: fake)

    async def store(message_id, *, summarized=None, **values):
        return MailInsight(message_id=message_id, points_json=json.dumps(values.pop("points")),
                           followups_json=json.dumps(values.pop("followups")), **values)

    monkeypatch.setattr(insights.mail_insight, "store_if_missing", store)
    return fake


@pytest.fixture
def unread(monkeypatch):
    accessor = AsyncMock(return_value=[message("m1"), message("m2"), message("m3")])
    monkeypatch.setattr(insights.mail_message, "unread_without_insight", accessor)
    return accessor


@pytest.fixture
def one_mail_unread(monkeypatch):
    accessor = AsyncMock(return_value=[message("m1")])
    monkeypatch.setattr(insights.mail_message, "unread_without_insight", accessor)
    return accessor


@pytest.fixture
def one_mail(monkeypatch):
    monkeypatch.setattr(insights.mail_insight, "get", AsyncMock(return_value=None))
    monkeypatch.setattr(insights.mail_message, "get_message", AsyncMock(return_value=message()))


@pytest.mark.anyio
@pytest.mark.parametrize("status", ACCESS_STATUSES)
async def test_access_error_stops_the_batch_and_pauses_job_insights(model, unread, caplog, status):
    model.responses.extend([http_error(status), payload(), payload()])
    with caplog.at_level(logging.INFO, logger="api.mail.insights"):
        with pytest.raises(insights.InsightsPaused) as stopped:
            await insights.fill_missing(limit=50, days=14)
        assert len(model.requests) == 1
        assert f"Insight failed: SDKError status={status}" in caplog.text
        assert insights.access_paused()
        # The job asks to run again once the pause ends, for the mail it did not reach.
        assert stopped.value.until == insights.access_pause_until()

        # The next job while paused makes no model call and does not even read its batch.
        with pytest.raises(insights.InsightsPaused) as skipped:
            await insights.fill_missing(limit=50, days=14)
    assert skipped.value.until == insights.access_pause_until()
    assert len(model.requests) == 1
    assert unread.await_count == 1
    assert PROVIDER_TEXT not in caplog.text


@pytest.mark.anyio
@pytest.mark.parametrize("error, logged", [
    (http_error(429), "SDKError status=429"),
    (http_error(500), "SDKError status=500"),
    (http_error(503), "SDKError status=503"),
    (httpx2.ReadTimeout("timed out"), "ReadTimeout status=none"),
])
async def test_transient_errors_keep_the_batch_going_without_a_pause(model, unread, caplog, error, logged):
    model.responses.extend([error, payload(), payload()])
    with caplog.at_level(logging.INFO, logger="api.mail.insights"):
        assert await insights.fill_missing(limit=50, days=14) == insights.Filled(stored=2, read=3)
    assert len(model.requests) == 3
    assert f"Insight failed: {logged}" in caplog.text
    assert not insights.access_paused()
    assert PROVIDER_TEXT not in caplog.text


@pytest.mark.anyio
async def test_invalid_answers_keep_the_batch_going_without_a_pause(model, unread, caplog):
    model.responses.extend(["not JSON", "still not JSON", payload(), payload()])
    with caplog.at_level(logging.INFO, logger="api.mail.insights"):
        assert await insights.fill_missing(limit=50, days=14) == insights.Filled(stored=2, read=3)
    assert len(model.requests) == 4
    assert "Insight failed: InsightError status=none" in caplog.text
    assert not insights.access_paused()


def test_access_pause_doubles_from_five_minutes_and_caps_at_one_hour():
    now = datetime(2026, 2, 1, 9, 0, tzinfo=UTC)
    waits = [insights._note_access_error(now) for _ in range(7)]
    assert waits == [timedelta(minutes=minutes) for minutes in (5, 10, 20, 40, 60, 60, 60)]
    assert insights.access_paused(now + timedelta(minutes=59))
    assert not insights.access_paused(now + timedelta(hours=1))


@pytest.mark.anyio
async def test_a_model_answer_clears_the_pause_and_its_doubling(model, unread):
    # Three earlier access errors whose pause has run out.
    for _ in range(3):
        insights._note_access_error(datetime.now(UTC) - timedelta(hours=2))
    assert not insights.access_paused()
    unread.return_value = [message("m1"), message("m2")]
    model.responses.extend([payload(), http_error(402)])
    with pytest.raises(insights.InsightsPaused):
        await insights.fill_missing(limit=50, days=14)
    assert len(model.requests) == 2
    # The answer for m1 cleared the count, so the refusal for m2 starts over at five minutes.
    left = insights.access_pause_until() - datetime.now(UTC)
    assert timedelta(minutes=4) < left <= timedelta(minutes=5)


@pytest.mark.anyio
async def test_a_paused_verified_job_waits_for_the_pause_without_a_model_call(model, unread):
    insights._note_access_error(datetime.now(UTC))
    with pytest.raises(insights.InsightsPaused) as paused:
        await insights.fill_missing(limit=1, days=14, verified_ids=["m1"])
    assert paused.value.until == insights.access_pause_until()
    assert model.requests == []
    assert unread.await_count == 0


def insight_job(store, kind):
    from db.accessors import mail_job

    if kind == "insights":
        return store.jobs.setdefault("j1", MailJob(id="j1", kind="insights", payload_json=json.dumps({"account_id": "a1"}), dedupe_key="insights:a1"))
    return store.jobs.setdefault("j1", MailJob(id="j1", kind=mail_job.VERIFIED_INSIGHTS, status="queued",
                                               payload_json=json.dumps({"account_id": "a1", "message_ids": ["m1"]}), dedupe_key="insights-refresh:j1"))


@pytest.mark.anyio
@pytest.mark.parametrize("kind", ["insights", "verified_insights"])
async def test_a_job_that_meets_the_pause_waits_for_its_end_without_spending_a_retry(fake_store, model, unread, kind):
    from db.accessors import mail_job

    now = datetime.now(UTC) + timedelta(seconds=1)
    insights._note_access_error(now)
    until = insights.access_pause_until()
    job = insight_job(fake_store, kind)
    for _ in range(4):
        # More deferrals than the retry budget allows: none of them is a failure.
        job.status, job.run_after = "queued", now
        assert await jobs.run_once(now)
        assert job.status == (mail_job.READY_REFRESH if kind == mail_job.VERIFIED_INSIGHTS else "queued")
        assert job.attempts == 0
        assert job.run_after == until
        assert job.last_error == ""
    assert model.requests == []
    # Nothing to claim before the pause ends.
    job.status = "queued"
    assert not await jobs.run_once(now)
    claimed = await fake_store.job_claim_next(until, stale_after=timedelta(minutes=10))
    assert claimed is job and job.attempts == 1


@pytest.mark.anyio
async def test_a_job_stopped_by_an_access_error_resumes_its_batch_after_the_pause(fake_store, model, unread):
    now = datetime.now(UTC) + timedelta(seconds=1)
    job = insight_job(fake_store, "insights")
    model.responses.extend([payload(), http_error(402)])
    assert await jobs.run_once(now)
    assert len(model.requests) == 2
    assert job.status == "queued" and job.attempts == 0
    assert job.run_after == insights.access_pause_until()


@pytest.mark.anyio
@pytest.mark.parametrize("error", [http_error(429), http_error(500), http_error(503), httpx2.ReadTimeout("timed out")])
async def test_a_transient_model_error_keeps_the_normal_retry_path(fake_store, model, one_mail_unread, error):
    now = datetime.now(UTC) + timedelta(seconds=1)
    verified = insight_job(fake_store, "verified_insights")
    model.responses.append(error)
    assert await jobs.run_once(now)
    # Not a deferral: the verified job spends an attempt and retries after 30 seconds, and nothing pauses.
    assert (verified.status, verified.attempts, verified.last_error) == (mail_job.READY_REFRESH, 1, "InsightError")
    assert verified.run_after == now + timedelta(seconds=30)
    assert not insights.access_paused()

    del fake_store.jobs["j1"]
    plain = insight_job(fake_store, "insights")
    model.responses.append(error)
    assert await jobs.run_once(now)
    # A plain job logs the failed mail and finishes, as before.
    assert (plain.status, plain.attempts) == ("done", 1)
    assert not insights.access_paused()


@pytest.fixture
def backlog(monkeypatch, model):
    """Five unread mails in the window; a stored summary takes a mail out of the next batch."""
    waiting = [message(f"m{i}") for i in range(5)]

    async def unread(*, limit, **_):
        return waiting[:limit]

    async def store(message_id, *, summarized=None, **values):
        waiting[:] = [mail for mail in waiting if mail.id != message_id]
        return MailInsight(message_id=message_id, points_json=json.dumps(values.pop("points")),
                           followups_json=json.dumps(values.pop("followups")), **values)

    monkeypatch.setattr(insights.mail_message, "unread_without_insight", unread)
    monkeypatch.setattr(insights.mail_insight, "store_if_missing", store)
    monkeypatch.setattr(jobs.mail_env, "mail_insight_batch_limit", 2)
    return waiting


async def drain(job, now) -> int:
    """Run the job each time it is due until it is done; returns the number of runs."""
    runs = 0
    while job.status == "queued":
        before = datetime.now(UTC)
        assert await jobs.run_once(max(now, job.run_after))
        runs += 1
        assert runs < 10
        if job.status == "queued":
            # The next run waits; it never follows back to back.
            assert job.run_after >= before + jobs.INSIGHT_FOLLOW_UP
            assert not await jobs.run_once(before + jobs.INSIGHT_FOLLOW_UP - timedelta(seconds=1))
    return runs


@pytest.mark.anyio
async def test_a_resumed_job_drains_the_mail_that_piled_up_during_the_pause(fake_store, model, backlog):
    now = datetime.now(UTC) + timedelta(seconds=1)
    insights._note_access_error(now)
    job = insight_job(fake_store, "insights")
    assert await jobs.run_once(now)
    # Syncs during the pause join the waiting job, so it must not stop after one batch.
    assert json.loads(job.payload_json) == {"account_id": "a1", "drain": True}
    insights._clear_access_pause()
    job.run_after = now
    model.responses.extend(payload() for _ in range(5))
    # Five mails at two per batch: two full batches follow up, the third is not full and ends it.
    assert await drain(job, now) == 3
    assert backlog == []
    assert len(model.requests) == 5
    assert (job.status, job.attempts) == ("done", 1)


@pytest.mark.anyio
async def test_a_job_that_never_paused_still_summarizes_one_batch(fake_store, model, backlog):
    now = datetime.now(UTC) + timedelta(seconds=1)
    job = insight_job(fake_store, "insights")
    model.responses.extend(payload() for _ in range(2))
    assert await drain(job, now) == 1
    assert [mail.id for mail in backlog] == ["m2", "m3", "m4"]
    assert job.status == "done"


@pytest.mark.anyio
@pytest.mark.parametrize("answers, runs, left", [
    # The first full batch stores nothing: no follow-up at all.
    ([http_error(500), http_error(500)], 1, ["m0", "m1", "m2", "m3", "m4"]),
    # One full batch with progress follows up once; the next stores nothing and ends the drain.
    ([payload(), payload(), http_error(500), http_error(500)], 2, ["m2", "m3", "m4"]),
])
async def test_draining_stops_when_a_full_batch_stores_nothing(fake_store, model, backlog, answers, runs, left):
    now = datetime.now(UTC) + timedelta(seconds=1)
    job = insight_job(fake_store, "insights")
    job.payload_json = json.dumps({"account_id": "a1", "drain": True})
    model.responses.extend(answers)
    assert await drain(job, now) == runs
    assert [mail.id for mail in backlog] == left
    assert len(model.requests) == len(answers)
    assert (job.status, job.attempts) == ("done", 1)
    assert not insights.access_paused()


@pytest.mark.anyio
async def test_an_access_error_mid_drain_defers_to_the_pause_end_instead_of_following_up(fake_store, model, backlog):
    now = datetime.now(UTC) + timedelta(seconds=1)
    job = insight_job(fake_store, "insights")
    job.payload_json = json.dumps({"account_id": "a1", "drain": True})
    model.responses.extend([payload(), payload(), payload(), http_error(402)])
    assert await jobs.run_once(now)
    assert job.status == "queued"
    assert await jobs.run_once(job.run_after)
    # The refusal stops the second batch; the job waits for the pause, keeps its drain and its retries.
    assert len(model.requests) == 4
    assert [mail.id for mail in backlog] == ["m3", "m4"]
    assert (job.status, job.attempts, job.last_error) == ("queued", 0, "")
    assert job.run_after == insights.access_pause_until()
    assert json.loads(job.payload_json) == {"account_id": "a1", "drain": True}
    assert not await jobs.run_once(job.run_after - timedelta(seconds=1))
    assert len(model.requests) == 4

    insights._clear_access_pause()
    model.responses.extend(payload() for _ in range(2))
    # After the pause: one full batch, then an empty read ends the drain.
    assert await drain(job, job.run_after) == 2
    assert backlog == []
    assert len(model.requests) == 6
    assert (job.status, job.attempts) == ("done", 1)


@pytest.mark.anyio
async def test_a_deferred_job_keeps_its_full_retry_budget_for_real_failures(fake_store, model, unread):
    now = datetime.now(UTC) + timedelta(seconds=1)
    insights._note_access_error(now)
    job = insight_job(fake_store, "insights")
    for _ in range(3):
        job.run_after = now
        assert await jobs.run_once(now)
    insights._clear_access_pause()
    unread.side_effect = RuntimeError("database down")
    for attempt in range(1, 4):
        job.run_after = now
        assert await jobs.run_once(now)
        assert job.attempts == attempt
        assert job.status == ("queued" if attempt < 3 else "failed")


def test_on_demand_insight_still_calls_the_model_while_jobs_are_paused(client, model, one_mail):
    insights._note_access_error(datetime.now(UTC))
    model.responses.append(payload())
    response = client.get("/api/v1/mail/messages/m1/insight")
    assert response.status_code == 200
    assert len(model.requests) == 1
    assert not insights.access_paused()
    assert insights.access_pause_until() is None


@pytest.mark.parametrize("status", ACCESS_STATUSES)
def test_on_demand_insight_names_a_model_access_error(client, model, one_mail, caplog, status):
    model.responses.append(http_error(status))
    with caplog.at_level(logging.INFO):
        response = client.get("/api/v1/mail/messages/m1/insight")
    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "insight_model_access"
    assert f"Insight failed: SDKError status={status}" in caplog.text
    assert PROVIDER_TEXT not in caplog.text and PROVIDER_TEXT not in response.text
    # The refusal counts for the jobs too: they would only repeat it.
    assert insights.access_paused()


@pytest.mark.parametrize("error, logged", [
    (http_error(429), "SDKError status=429"),
    (http_error(500), "SDKError status=500"),
    (http_error(503), "SDKError status=503"),
    (httpx2.ReadTimeout("timed out"), "ReadTimeout status=none"),
])
def test_on_demand_insight_keeps_the_transient_answer_for_other_model_errors(client, model, one_mail, caplog, error, logged):
    model.responses.append(error)
    with caplog.at_level(logging.INFO):
        response = client.get("/api/v1/mail/messages/m1/insight")
    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "insight_unavailable"
    assert f"Insight failed: {logged}" in caplog.text
    assert PROVIDER_TEXT not in caplog.text and PROVIDER_TEXT not in response.text
    assert not insights.access_paused()
