"""One-time mail OAuth sign-ins: single use, provider-bound, expiring, bounded, PKCE S256."""

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlsplit

import pytest

from api.mail import crypto, oauth_intents, providers

BASE = '/api/v1/mail/accounts'


@pytest.fixture
def oauth(monkeypatch):
    monkeypatch.setattr(crypto.mail_env, 'mail_token_encryption_key', crypto.new_key())
    for provider in providers.OAUTH_PROVIDERS:
        monkeypatch.setattr(providers.mail_env, f'mail_oauth_{provider}_client_id', 'test-only')
        monkeypatch.setattr(providers.mail_env, f'mail_oauth_{provider}_client_secret', 'test-only')
    exchange = AsyncMock(return_value={'access_token': 'test-only'})
    monkeypatch.setattr(providers, 'exchange_code', exchange)
    monkeypatch.setattr(providers, 'fetch_account_email', AsyncMock(return_value='a@example.test'))
    return exchange


def start(client, provider='google'):
    r = client.get(f'{BASE}/oauth/{provider}/authorize')
    assert r.status_code == 200
    body = r.json()
    query = parse_qs(urlsplit(body['authorization_url']).query)
    assert query['state'] == [body['state']]
    return body['state'], query


def callback(client, state, provider='google', **params):
    return client.get(f'{BASE}/oauth/{provider}/callback', params={'code': 'test-only', 'state': state, **params},
                      follow_redirects=False)


@pytest.mark.parametrize('provider', providers.OAUTH_PROVIDERS)
def test_exchange_sends_the_verifier_behind_the_s256_challenge(client, fake_store, oauth, provider):
    state, query = start(client, provider)
    assert query['code_challenge_method'] == ['S256']
    assert callback(client, state, provider).headers['location'].startswith('/accounts?connected=')
    verifier = oauth.call_args.kwargs['code_verifier']
    assert oauth_intents.code_challenge(verifier) == query['code_challenge'][0]
    assert verifier != query['code_challenge'][0]


def test_gmail_reconnect_enables_delete_only_when_google_grants_full_mail(client, fake_store, oauth):
    state, query = start(client)
    assert providers.GMAIL_FULL_MAIL_SCOPE in query['scope'][0].split()
    assert query['prompt'] == ['consent']
    oauth.return_value = {**oauth.return_value, 'scope': 'https://www.googleapis.com/auth/gmail.modify'}
    assert callback(client, state).headers['location'].startswith('/accounts?connected=')
    (account,) = client.get(BASE).json()
    assert not account['action_capabilities']['delete']
    assert account['action_capabilities']['trash'] and account['action_capabilities']['restore']

    oauth.return_value = {**oauth.return_value, 'scope': f'openid {providers.GMAIL_FULL_MAIL_SCOPE}'}
    reconnect = client.get(f'{BASE}/oauth/google/authorize', params={'account_id': account['id']})
    assert reconnect.status_code == 200
    assert callback(client, reconnect.json()['state']).headers['location'] == f"/accounts?connected={account['id']}"
    (updated,) = client.get(BASE).json()
    assert updated['action_capabilities'] == {**account['action_capabilities'], 'delete': True}


def test_code_challenge_matches_rfc_7636_example():
    # Appendix B of RFC 7636.
    assert oauth_intents.code_challenge('dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk') == 'E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM'


def test_a_state_works_once(client, fake_store, oauth):
    state, _ = start(client)
    assert callback(client, state).headers['location'].startswith('/accounts?connected=')
    assert callback(client, state).headers['location'] == '/accounts?error=oauth_state_invalid'
    assert oauth.await_count == 1
    assert len(fake_store.accounts) == 1


def test_a_state_is_refused_for_another_provider(client, fake_store, oauth):
    state, _ = start(client, 'google')
    assert callback(client, state, 'microsoft').headers['location'] == '/accounts?error=oauth_state_invalid'
    assert callback(client, state, 'google').headers['location'] == '/accounts?error=oauth_state_invalid'
    oauth.assert_not_called()
    assert not fake_store.accounts


@pytest.mark.parametrize('state', ['test-only-unknown', 'x' * 500], ids=['unknown', 'too-long'])
def test_unknown_states_are_refused_without_exchange(client, fake_store, oauth, state):
    start(client)
    assert callback(client, state).headers['location'] == '/accounts?error=oauth_state_invalid'
    oauth.assert_not_called()
    assert len(fake_store.oauth_intents) == 1


def test_an_expired_state_is_refused(client, fake_store, oauth):
    state, _ = start(client)
    (row,) = fake_store.oauth_intents.values()
    row.expires_at = datetime.now(UTC) - timedelta(seconds=1)
    assert callback(client, state).headers['location'] == '/accounts?error=oauth_state_invalid'
    oauth.assert_not_called()
    assert not fake_store.oauth_intents


def test_a_provider_error_uses_up_the_state(client, fake_store, oauth):
    state, _ = start(client)
    r = client.get(f'{BASE}/oauth/google/callback', params={'error': 'access_denied', 'state': state}, follow_redirects=False)
    assert r.headers['location'] == '/accounts?error=oauth_denied'
    assert callback(client, state).headers['location'] == '/accounts?error=oauth_state_invalid'
    oauth.assert_not_called()


def test_a_state_from_before_a_key_change_is_refused(client, fake_store, oauth, monkeypatch):
    state, _ = start(client)
    monkeypatch.setattr(crypto.mail_env, 'mail_token_encryption_key', crypto.new_key())
    assert callback(client, state).headers['location'] == '/accounts?error=oauth_state_invalid'
    oauth.assert_not_called()


def test_neither_state_nor_verifier_is_stored_in_plaintext(client, fake_store, oauth):
    state, query = start(client)
    (row,) = fake_store.oauth_intents.values()
    stored = ' '.join(str(value) for value in row.model_dump().values())
    assert state not in stored
    assert query['code_challenge'][0] not in stored
    callback(client, state)
    verifier = oauth.call_args.kwargs['code_verifier']
    assert verifier not in stored
    assert crypto.decrypt_payload(row.encrypted_verifier) == {'code_verifier': verifier}


async def test_open_sign_ins_stay_bounded(fake_store, oauth, monkeypatch):
    monkeypatch.setattr(providers, 'authorization_url', lambda *args, **kwargs: 'https://provider.example.test')
    states = [(await oauth_intents.start('google', redirect_uri='https://app.example.test/cb', account_id=None))[1]
              for _ in range(oauth_intents.MAX_OPEN + 5)]
    assert len(fake_store.oauth_intents) == oauth_intents.MAX_OPEN
    with pytest.raises(oauth_intents.IntentRejected):
        await oauth_intents.consume('google', states[0])
    assert (await oauth_intents.consume('google', states[-1])).redirect_uri == 'https://app.example.test/cb'
