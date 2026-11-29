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
from db.models.mail_insight import MailInsight
from db.models.mail_message import MailMessage
from mistralai.client.errors import SDKError
from support.fake_mistral import FakeMistral

from api.mail import insights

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
def one_mail(monkeypatch):
    monkeypatch.setattr(insights.mail_insight, "get", AsyncMock(return_value=None))
    monkeypatch.setattr(insights.mail_message, "get_message", AsyncMock(return_value=message()))


@pytest.mark.anyio
@pytest.mark.parametrize("status", ACCESS_STATUSES)
async def test_access_error_stops_the_batch_and_pauses_job_insights(model, unread, caplog, status):
    model.responses.extend([http_error(status), payload(), payload()])
    with caplog.at_level(logging.INFO, logger="api.mail.insights"):
        assert await insights.fill_missing(limit=50, days=14) == 0
        assert len(model.requests) == 1
        assert f"Insight failed: SDKError status={status}" in caplog.text
        assert insights.access_paused()

        # The next job while paused makes no model call and does not even read its batch.
        assert await insights.fill_missing(limit=50, days=14) == 0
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
        assert await insights.fill_missing(limit=50, days=14) == 2
    assert len(model.requests) == 3
    assert f"Insight failed: {logged}" in caplog.text
    assert not insights.access_paused()
    assert PROVIDER_TEXT not in caplog.text


@pytest.mark.anyio
async def test_invalid_answers_keep_the_batch_going_without_a_pause(model, unread, caplog):
    model.responses.extend(["not JSON", "still not JSON", payload(), payload()])
    with caplog.at_level(logging.INFO, logger="api.mail.insights"):
        assert await insights.fill_missing(limit=50, days=14) == 2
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
    assert await insights.fill_missing(limit=50, days=14) == 1
    # The answer for m1 cleared the count, so the refusal for m2 starts over at five minutes.
    left = insights.access_pause_until() - datetime.now(UTC)
    assert timedelta(minutes=4) < left <= timedelta(minutes=5)


@pytest.mark.anyio
async def test_a_paused_verified_job_asks_for_a_retry_without_a_model_call(model, unread):
    insights._note_access_error(datetime.now(UTC))
    with pytest.raises(insights.InsightError):
        await insights.fill_missing(limit=1, days=14, verified_ids=["m1"])
    assert model.requests == []
    assert unread.await_count == 0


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


@pytest.mark.parametrize("status", (429, 500, 503))
def test_on_demand_insight_keeps_the_transient_answer_for_other_model_errors(client, model, one_mail, caplog, status):
    model.responses.append(http_error(status))
    with caplog.at_level(logging.INFO):
        response = client.get("/api/v1/mail/messages/m1/insight")
    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "insight_unavailable"
    assert f"Insight failed: SDKError status={status}" in caplog.text
    assert not insights.access_paused()
