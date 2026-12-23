"""OAuth access tokens: one refresh per account at a time, and the newest stored tokens win."""

import asyncio
import time
from unittest.mock import AsyncMock

import pytest

from api.mail import crypto, oauth_intents, providers, service
from api.routers.api.v1.mail import accounts

EXPIRED = {"access_token": "test-only-old", "refresh_token": "test-only-r1", "expires_at": 0}


@pytest.fixture
def key(monkeypatch):
    monkeypatch.setattr(crypto.mail_env, "mail_token_encryption_key", crypto.new_key())


async def oauth_account(store, tokens=EXPIRED):
    account = await store.create_account(provider="google", auth_type="oauth2", email_address="me@example.test")
    store.credentials[(account.id, "oauth2_tokens")] = crypto.encrypt_payload(tokens)
    return account


def stored(store, account):
    return crypto.decrypt_payload(store.credentials[(account.id, "oauth2_tokens")])


def fresh(access, refresh):
    return {"access_token": access, "refresh_token": refresh, "expires_at": int(time.time()) + 3600}


class SlowRefresh:
    """A token endpoint that answers only when released; counts the refreshes it received."""

    def __init__(self):
        self.release = asyncio.Event()
        self.seen = []

    async def __call__(self, provider, *, refresh_token):
        self.seen.append(refresh_token)
        await self.release.wait()
        return fresh(f"test-only-new-{len(self.seen)}", "test-only-r2")


@pytest.mark.anyio
async def test_concurrent_callers_share_one_refresh(fake_store, key, monkeypatch):
    account = await oauth_account(fake_store)
    refresh = SlowRefresh()
    monkeypatch.setattr(providers, "refresh_access_token", refresh)
    callers = [asyncio.create_task(service.valid_access_token(account, dict(EXPIRED))) for _ in range(4)]
    await asyncio.sleep(0.01)
    refresh.release.set()
    assert set(await asyncio.gather(*callers)) == {"test-only-new-1"}
    assert refresh.seen == ["test-only-r1"]
    assert stored(fake_store, account)["access_token"] == "test-only-new-1"


@pytest.mark.anyio
async def test_a_stale_copy_uses_the_stored_tokens(fake_store, key, monkeypatch):
    account = await oauth_account(fake_store, fresh("test-only-current", "test-only-r2"))
    refresh = AsyncMock()
    monkeypatch.setattr(providers, "refresh_access_token", refresh)
    tokens = dict(EXPIRED)
    assert await service.valid_access_token(account, tokens) == "test-only-current"
    refresh.assert_not_called()
    assert tokens["access_token"] == "test-only-current"


@pytest.mark.anyio
async def test_refresh_uses_the_stored_refresh_token(fake_store, key, monkeypatch):
    account = await oauth_account(fake_store, {**EXPIRED, "refresh_token": "test-only-r2"})
    refresh = AsyncMock(return_value=fresh("test-only-new", "test-only-r3"))
    monkeypatch.setattr(providers, "refresh_access_token", refresh)
    tokens = dict(EXPIRED)
    assert await service.valid_access_token(account, tokens) == "test-only-new"
    refresh.assert_awaited_once_with("google", refresh_token="test-only-r2")
    assert stored(fake_store, account)["refresh_token"] == tokens["refresh_token"] == "test-only-r3"


@pytest.mark.anyio
@pytest.mark.parametrize("response_scope", [{}, {"scope": "openid"}])
async def test_gmail_refresh_keeps_the_grant_unless_a_new_scope_is_reported(fake_store, key, monkeypatch, response_scope):
    tokens = {**EXPIRED, "scope": providers.GMAIL_FULL_MAIL_SCOPE}
    account = await oauth_account(fake_store, tokens)
    refreshed = {**fresh("test-only-new", "test-only-r2"), **response_scope}
    monkeypatch.setattr(providers, "refresh_access_token", AsyncMock(return_value=refreshed))

    await service.valid_access_token(account, tokens)

    expected_scope = response_scope.get("scope", providers.GMAIL_FULL_MAIL_SCOPE)
    assert stored(fake_store, account)["scope"] == tokens["scope"] == expected_scope


@pytest.mark.anyio
async def test_a_reconnect_during_a_refresh_keeps_the_new_sign_in(fake_store, key, monkeypatch):
    account = await oauth_account(fake_store)
    refresh = SlowRefresh()
    monkeypatch.setattr(providers, "refresh_access_token", refresh)
    monkeypatch.setattr(providers, "authorization_url", lambda *args, **kwargs: "https://provider.example.test")
    monkeypatch.setattr(providers, "exchange_code", AsyncMock(return_value=fresh("test-only-reconnected", "test-only-r9")))
    monkeypatch.setattr(providers, "fetch_account_email", AsyncMock(return_value=account.email_address))
    pending = asyncio.create_task(service.valid_access_token(account, dict(EXPIRED)))
    await asyncio.sleep(0.01)
    _, state = await oauth_intents.start("google", redirect_uri="https://app.example.test/cb", account_id=account.id)
    callback = asyncio.create_task(accounts.oauth_callback("google", code="test-only", state=state))
    await asyncio.sleep(0.01)
    refresh.release.set()
    await asyncio.gather(pending, callback)
    assert stored(fake_store, account)["access_token"] == "test-only-reconnected"
    assert await service.valid_access_token(account, dict(EXPIRED)) == "test-only-reconnected"


@pytest.mark.anyio
async def test_missing_refresh_token_still_asks_for_a_reconnect(fake_store, key, monkeypatch):
    account = await oauth_account(fake_store, {"access_token": "test-only-old", "expires_at": 0})
    monkeypatch.setattr(providers, "refresh_access_token", AsyncMock())
    with pytest.raises(service.CredentialError):
        await service.valid_access_token(account, {"access_token": "test-only-old", "expires_at": 0})
