"""Connect and reuse checks with isolated accessors and transports."""

import logging
import re
import traceback
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.mail import connectors, crypto, secrets, service, sync, transport
from api.routers.api.v1.mail import accounts
from utils.mistral import MistralNotConfiguredError


@pytest.fixture
def setup(monkeypatch, fake_store):
    monkeypatch.setattr(transport, "resolve_public", AsyncMock(return_value=["8.8.8.8"]))
    monkeypatch.setattr(crypto.mail_env, "mail_token_encryption_key", crypto.new_key())
    login = AsyncMock()
    resolve = AsyncMock(return_value="test-password-value")
    monkeypatch.setattr(accounts, "check_imap_login", login)
    monkeypatch.setattr(secrets, "resolve_workspace_secret", resolve)
    app = FastAPI()
    app.include_router(accounts.router, prefix="/accounts")
    return TestClient(app), login, resolve


def test_connect_imap_rejects_foreign_secret(setup):
    client, login, resolve = setup
    response = client.post("/accounts/imap", json={"email_address": "me@yahoo.com", "password_secret": "mistral_api_key"})
    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "secret_not_allowed"
    resolve.assert_not_called()
    login.assert_not_called()


@pytest.mark.parametrize("field", ["imap_host", "smtp_host"])
def test_connect_imap_rejects_unknown_host(setup, field):
    client, login, _ = setup
    response = client.post("/accounts/imap", json={"email_address": "me@yahoo.com", "password_secret": "yahoo-app-password", field: "evil.example"})
    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "host_not_allowed"
    login.assert_not_called()


def test_connect_imap_stores_reference_only(setup, fake_store):
    client, _, _ = setup
    response = client.post("/accounts/imap", json={"email_address": "me@yahoo.com", "password_secret": "Yahoo-App-Password", "imap_use_ssl": False})
    assert response.status_code == 201
    payload = crypto.decrypt_payload(next(iter(fake_store.credentials.values())))
    assert payload["password_secret"] == "yahoo-app-password"
    assert "test-password-value" not in str(payload)
    assert "password" not in payload
    assert "imap_use_ssl" not in payload


def test_connect_fastmail_stores_preset_without_server_overrides(setup, fake_store, monkeypatch):
    client, login, resolve = setup
    monkeypatch.setattr(transport.mail_env, "mail_imap_allowed_hosts", "")

    response = client.post("/accounts/imap", json={
        "email_address": "me@fastmail.com", "password_secret": "fastmail-app-password",
    })

    assert response.status_code == 201
    login.assert_awaited_once_with(
        email_address="me@fastmail.com", password="test-password-value", host="imap.fastmail.com", port=993,
    )
    resolve.assert_awaited_once_with("fastmail-app-password")
    payload = crypto.decrypt_payload(next(iter(fake_store.credentials.values())))
    assert payload == {
        "imap_host": "imap.fastmail.com", "imap_port": 993,
        "smtp_host": "smtp.fastmail.com", "smtp_port": 465, "smtp_starttls": False,
        "password_secret": "fastmail-app-password",
    }


@pytest.mark.anyio
async def test_sync_refuses_stored_host_no_longer_allowed(setup, fake_store, monkeypatch):
    account = await fake_store.create_account(provider="imap", auth_type="imap_password", email_address="me@example.org")
    await fake_store.store_credential(account_id=account.id, kind="imap_password", encrypted_payload=crypto.encrypt_payload({"imap_host": "removed.example.org", "password": "test-only"}))
    opener = Mock()
    monkeypatch.setattr(transport, "open_imap", opener)
    result = await sync.sync_account(account.id)
    assert result.status == "error"
    assert result.error_code == "host_not_allowed"
    opener.assert_not_called()


@pytest.mark.parametrize("failure,status,code", [(secrets.WorkspaceSecretNotFoundError("private data"), 404, "secret_not_found"), (OSError("private data"), 502, "login_failed")])
def test_connect_errors_are_safe(setup, failure, status, code):
    client, login, resolve = setup
    if status == 404:
        resolve.side_effect = failure
    else:
        login.side_effect = failure
    response = client.post("/accounts/imap", json={"email_address": "me@yahoo.com", "password_secret": "yahoo-app-password"})
    assert response.status_code == status
    assert response.json()["detail"]["code"] == code
    assert "private data" not in response.text


@pytest.mark.parametrize("failure,status,code", [
    (MistralNotConfiguredError("private data"), 503, "mistral_not_configured"),
    (secrets.WorkspaceSecretAccessDeniedError("private data"), 503, "secret_access_denied"),
    (httpx.ConnectError("private data"), 502, "secret_unavailable"),
])
def test_connect_explains_why_the_secret_is_unreadable(setup, fake_store, failure, status, code):
    client, login, resolve = setup
    resolve.side_effect = failure
    response = client.post("/accounts/imap", json={"email_address": "me@yahoo.com", "password_secret": "yahoo-app-password"})
    assert response.status_code == status
    assert response.json()["detail"]["code"] == code
    assert "private data" not in response.text
    login.assert_not_called()
    assert not fake_store.accounts


def test_connect_without_encryption_key_creates_no_account(setup, fake_store, monkeypatch):
    client, _, _ = setup
    monkeypatch.setattr(crypto.mail_env, "mail_token_encryption_key", None)
    response = client.post("/accounts/imap", json={"email_address": "me@yahoo.com", "password_secret": "yahoo-app-password"})
    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "encryption_not_configured"
    assert not fake_store.accounts
    assert not fake_store.credentials


@pytest.mark.parametrize("body", [
    {"email_address": "me@yahoo.com", "password": "test-only-app-password", "password_secret": "test-only-app-password"},
    {"email_address": "me@yahoo.com"},
    {"email_address": "me@yahoo.com", "password": "test-only-app-password", "imap_port": "test-only-port"},
    {"password": "test-only-app-password"},
], ids=["both", "neither", "field", "missing-address"])
def test_connect_imap_invalid_request_repeats_no_input(setup, caplog, body):
    client, login, resolve = setup
    with caplog.at_level("DEBUG"):
        response = client.post("/accounts/imap", json=body)
    assert response.status_code == 422
    assert response.json() == {"detail": {
        "code": "account_request_invalid",
        "message": "Prüfe die Angaben zum Konto: Adresse, Server und entweder ein App-Passwort oder den Namen des Secrets, nicht beides.",
    }}
    assert "test-only" not in response.text
    assert "test-only" not in caplog.text
    login.assert_not_called()
    resolve.assert_not_called()


def test_connect_imap_host_refusal_does_not_repeat_the_host(setup):
    client, login, _ = setup
    response = client.post("/accounts/imap", json={
        "email_address": "me@yahoo.com", "password_secret": "yahoo-app-password", "imap_host": "test-only.example.test"})
    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "host_not_allowed"
    assert "test-only" not in response.text
    login.assert_not_called()


def test_connect_imap_with_password_stores_it_encrypted(setup, fake_store):
    client, login, resolve = setup
    response = client.post("/accounts/imap", json={"email_address": "me@yahoo.com", "password": "test-only-app-password"})
    assert response.status_code == 201
    login.assert_awaited_once_with(
        email_address="me@yahoo.com", password="test-only-app-password", host="imap.mail.yahoo.com", port=993,
    )
    resolve.assert_not_called()
    payload = crypto.decrypt_payload(fake_store.credentials[(response.json()["id"], "imap_password")])
    assert payload["password"] == "test-only-app-password"
    assert "password_secret" not in payload


def test_reconnect_with_password_replaces_the_credential_without_a_second_account(setup, fake_store):
    client, login, _ = setup
    first = client.post("/accounts/imap", json={"email_address": "me@yahoo.com", "password": "test-only-old"})
    assert first.status_code == 201
    second = client.post("/accounts/imap", json={"email_address": "me@yahoo.com", "password": "test-only-new"})
    assert second.status_code == 201
    assert second.json()["id"] == first.json()["id"]
    assert len(fake_store.accounts) == 1
    assert login.await_count == 2
    payload = crypto.decrypt_payload(fake_store.credentials[(first.json()["id"], "imap_password")])
    assert payload["password"] == "test-only-new"


def test_options_list_the_regional_yahoo_presets(setup, monkeypatch):
    client, _, _ = setup
    monkeypatch.setattr(connectors, "list_connectors", AsyncMock(return_value=[]))
    response = client.get("/accounts/options")
    assert response.status_code == 200
    presets = {item["domain"]: item for item in response.json()["imap_presets"]}
    assert presets["yahoo.de"] == {
        "domain": "yahoo.de", "imap_host": "imap.mail.yahoo.com", "smtp_host": "smtp.mail.yahoo.com",
    }


def _password_fragments(password: str) -> set[str]:
    """The password and every part of it that a leaking answer or log record could contain."""
    fragments = {password}
    for run in re.split(r"[^\x00-\x7f]+", password):
        if len(run) >= 4:
            fragments.add(run)
    for char in password:
        if not char.isascii():
            fragments.add(char)
            fragments.add(char.encode("unicode_escape").decode("ascii"))
    return fragments


def _rendered_log(record: logging.LogRecord) -> str:
    text = record.getMessage()
    if record.exc_info:
        text += "\n" + "".join(traceback.format_exception(*record.exc_info))
    return text


def test_connect_with_non_ascii_password_answers_login_failed_without_leaking(setup, fake_store, caplog, monkeypatch):
    client, _, _ = setup
    password = "test-only-pässwörd-xqzv"
    # The real login check: imaplib encodes the LOGIN command as ASCII, so a non-ASCII
    # password fails inside the client with a UnicodeEncodeError that quotes the character.
    monkeypatch.setattr(accounts, "check_imap_login", service.check_imap_login)

    class AsciiOnlyConnection:
        def login(self, user, secret):
            f"LOGIN {user} {secret}".encode("ascii")

        def logout(self):
            return "BYE", [b"LOGOUT"]

    monkeypatch.setattr(transport, "open_imap", lambda *_: AsciiOnlyConnection())

    with caplog.at_level("DEBUG"):
        response = client.post("/accounts/imap", json={"email_address": "me@yahoo.com", "password": password})

    assert response.status_code == 502
    assert response.json()["detail"]["code"] == "login_failed"
    assert not fake_store.accounts
    for fragment in _password_fragments(password):
        assert fragment not in response.text
        for record in caplog.records:
            assert fragment not in _rendered_log(record)
