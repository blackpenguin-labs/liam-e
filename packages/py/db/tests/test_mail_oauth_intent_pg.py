"""Mail OAuth sign-in intents on live Postgres: one-time use, bounded, expired rows pruned."""

import asyncio
import os
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from api.mail import crypto, oauth_intents, providers
from db import get_session_maker
from db.accessors import mail_oauth_intent as store
from db.models.mail_oauth_intent import MailOAuthIntent

pytestmark = pytest.mark.skipif(not os.getenv("RUN_PG_CONTRACT"), reason="RUN_PG_CONTRACT is not set")


@pytest.fixture
def signing(monkeypatch):
    monkeypatch.setattr(crypto.mail_env, "mail_token_encryption_key", crypto.new_key())
    monkeypatch.setattr(providers, "authorization_url", lambda *args, **kwargs: "https://provider.example.test")


async def _start():
    return (await oauth_intents.start("google", redirect_uri="https://app.example.test/cb", account_id=None))[1]


async def _rows():
    async with get_session_maker()() as session:
        return (await session.execute(select(MailOAuthIntent))).scalars().all()


def test_competing_callbacks_consume_an_intent_once(pg_db, signing):
    async def scenario():
        state = await _start()
        outcomes = await asyncio.gather(*(oauth_intents.consume("google", state) for _ in range(6)), return_exceptions=True)
        return state, outcomes, await store.count()

    state, outcomes, left = asyncio.run(scenario())
    assert sum(not isinstance(outcome, Exception) for outcome in outcomes) == 1
    assert all(isinstance(outcome, oauth_intents.IntentRejected) for outcome in outcomes if isinstance(outcome, Exception))
    assert left == 0


def test_open_intents_stay_bounded_and_expired_ones_go(pg_db, signing):
    async def scenario():
        stale = MailOAuthIntent(state_digest="test-only-stale", provider="google", redirect_uri="https://app.example.test/cb",
                                encrypted_verifier="test-only", expires_at=datetime.now(UTC) - timedelta(seconds=1))
        await store.add(stale, now=stale.expires_at - timedelta(minutes=1), keep=oauth_intents.MAX_OPEN)
        states = [await _start() for _ in range(oauth_intents.MAX_OPEN + 3)]
        rows = await _rows()
        try:
            await oauth_intents.consume("google", states[0])
            oldest = "kept"
        except oauth_intents.IntentRejected:
            oldest = "dropped"
        newest = await oauth_intents.consume("google", states[-1])
        return states, rows, oldest, newest

    states, rows, oldest, newest = asyncio.run(scenario())
    assert len(rows) == oauth_intents.MAX_OPEN
    assert "test-only-stale" not in {row.state_digest for row in rows}
    assert oldest == "dropped"
    assert newest.redirect_uri == "https://app.example.test/cb"
    stored = " ".join(f"{row.state_digest} {row.encrypted_verifier}" for row in rows)
    assert not any(state in stored for state in states)
