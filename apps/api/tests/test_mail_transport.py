"""Transport policy tests; no sockets are opened."""

import socket
import ssl
from unittest.mock import AsyncMock, Mock

import pytest

from api.mail import netguard, secrets, send, service, sync, transport
from db.models.mail_account import MailAccount


@pytest.mark.anyio
async def test_smtp_checks_host_before_password_or_worker(monkeypatch):
    password = AsyncMock()
    worker = Mock()
    monkeypatch.setattr(service, "imap_password", password)
    monkeypatch.setattr(send, "_send_smtp", worker)
    account = MailAccount(provider="imap", auth_type="imap_password", email_address="me@example.org")
    with pytest.raises(transport.MailHostNotAllowedError):
        await send.send_message(account, credentials={"smtp_host": "evil.example"}, to=["to@example.org"], subject="Test", body="Test")
    password.assert_not_called()
    worker.assert_not_called()


@pytest.mark.anyio
async def test_sync_ignores_stored_false(monkeypatch, fake_store):
    account = await fake_store.create_account(provider="imap", auth_type="imap_password", email_address="me@gmail.com")
    monkeypatch.setattr(service, "load_credentials", AsyncMock(return_value={"imap_host": "imap.gmail.com", "imap_use_ssl": False, "password": "test-only"}))
    monkeypatch.setattr(transport, "resolve_public", AsyncMock(return_value=["8.8.8.8"]))
    connection = Mock()
    connection.select.return_value = ("OK", [b"0"])
    connection.response.return_value = ("UIDVALIDITY", [b"7"])
    connection.uid.return_value = ("OK", [b""])
    monkeypatch.setattr(sync.message_access, "known_uids", AsyncMock(return_value={}))
    monkeypatch.setattr(sync.message_access, "delete_folder", AsyncMock(return_value=0))
    opener = Mock(return_value=connection)
    monkeypatch.setattr(transport, "open_imap", opener)
    assert (await sync.sync_account(account.id)).status == "ok"
    opener.assert_called_once_with("imap.gmail.com", 993)

    connection.select.return_value = ("NO", [])
    result = await sync.sync_account(account.id)
    assert result.status == "error"
    assert result.error_code == "provider_error"


@pytest.mark.anyio
async def test_sync_stores_missing_workspace_secret(monkeypatch, fake_store):
    account = await fake_store.create_account(provider="imap", auth_type="imap_password", email_address="me@gmail.com")
    monkeypatch.setattr(service, "load_credentials", AsyncMock(return_value={"imap_host": "imap.gmail.com", "password_secret": "gmail-app-password"}))
    monkeypatch.setattr(transport, "resolve_public", AsyncMock(return_value=["8.8.8.8"]))
    monkeypatch.setattr(service, "imap_password", AsyncMock(side_effect=secrets.WorkspaceSecretNotFoundError("missing")))
    result = await sync.sync_account(account.id)
    assert result.error_code == "secret_not_found"
    state = await sync.sync_state_access.get_state(account.id)
    assert state.last_error == "secret_not_found"


def test_starttls_failure_closes_connection(monkeypatch):
    server = Mock()
    server.starttls.side_effect = ssl.SSLError("test")
    monkeypatch.setattr(transport, "_PinnedSMTP", Mock(return_value=server))
    with pytest.raises(ssl.SSLError):
        transport.open_smtp("smtp.gmail.com", 587, starttls=True)
    server.close.assert_called_once()
    server.login.assert_not_called()


def test_tls_context_verifies():
    context = transport.tls_context()
    assert context.verify_mode == ssl.CERT_REQUIRED
    assert context.check_hostname


def test_open_imap_uses_verified_context(monkeypatch):
    constructor = Mock()
    monkeypatch.setattr(transport, "_PinnedIMAP4_SSL", constructor)
    transport.open_imap("imap.gmail.com", 993)
    assert constructor.call_args.kwargs["ssl_context"].verify_mode == ssl.CERT_REQUIRED
    assert constructor.call_args.kwargs["timeout"] == 30


@pytest.mark.parametrize("starttls", [True, False])
def test_open_smtp_starttls_uses_verified_context(monkeypatch, starttls):
    constructor = Mock()
    monkeypatch.setattr(transport, "_PinnedSMTP" if starttls else "_PinnedSMTP_SSL", constructor)
    transport.open_smtp("smtp.gmail.com", 587 if starttls else 465, starttls=starttls)
    call = constructor.return_value.starttls.call_args if starttls else constructor.call_args
    assert call.kwargs["context"].verify_mode == ssl.CERT_REQUIRED
    assert call.kwargs["context"].check_hostname


@pytest.mark.anyio
async def test_check_mail_host_rejects_unknown_host(monkeypatch):
    resolver = AsyncMock()
    monkeypatch.setattr(transport, "resolve_public", resolver)
    with pytest.raises(transport.MailHostNotAllowedError):
        await transport.check_mail_host("evil.example")
    resolver.assert_not_called()


@pytest.mark.anyio
async def test_check_mail_host_accepts_allowlisted_env_host(monkeypatch):
    monkeypatch.setattr(transport.mail_env, "mail_imap_allowed_hosts", " MAIL.EXAMPLE.ORG, ")
    resolver = AsyncMock(return_value=["8.8.8.8"])
    monkeypatch.setattr(transport, "resolve_public", resolver)
    await transport.check_mail_host("mail.example.org")
    resolver.assert_awaited_once_with("mail.example.org")


@pytest.mark.anyio
async def test_check_mail_host_rejects_allowlisted_host_resolving_private(monkeypatch):
    monkeypatch.setattr(transport, "resolve_public", AsyncMock(side_effect=netguard.BlockedAddressError()))
    with pytest.raises(netguard.BlockedAddressError):
        await transport.check_mail_host("imap.gmail.com")


class _Stop(Exception):
    """Ends a connection attempt once the destination is known; no socket is opened."""


@pytest.fixture
def network(monkeypatch):
    """Fake DNS and sockets: record what would be resolved, dialled and named in TLS."""
    answers = {"imap.gmail.com": ["8.8.8.8", "1.1.1.1"], "smtp.gmail.com": ["8.8.4.4"]}
    seen = {"resolved": [], "dialled": [], "sni": []}

    def getaddrinfo(host, port, *args, **kwargs):
        seen["resolved"].append(host)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, 0)) for address in answers[host]]

    def create_connection(address, timeout=None, source_address=None):
        seen["dialled"].append(address)
        if seen.get("refuse") and address[0] in seen["refuse"]:
            raise ConnectionRefusedError()
        if seen.get("stop_on_dial"):
            raise _Stop()
        return Mock(name="socket")

    class Context:
        def wrap_socket(self, sock, server_hostname=None):
            seen["sni"].append(server_hostname)
            raise _Stop()

    monkeypatch.setattr(netguard.socket, "getaddrinfo", getaddrinfo)
    monkeypatch.setattr(transport.socket, "create_connection", create_connection)
    monkeypatch.setattr(transport, "tls_context", Context)
    return answers, seen


def test_open_imap_dials_a_checked_address_and_names_the_host_for_tls(network):
    _, seen = network
    with pytest.raises(_Stop):
        transport.open_imap("imap.gmail.com", 993)
    assert seen["resolved"] == ["imap.gmail.com"]
    assert seen["dialled"] == [("8.8.8.8", 993)]
    assert seen["sni"] == ["imap.gmail.com"]


def test_open_smtp_ssl_dials_a_checked_address_and_names_the_host_for_tls(network):
    _, seen = network
    with pytest.raises(_Stop):
        transport.open_smtp("smtp.gmail.com", 465, starttls=False)
    assert seen["dialled"] == [("8.8.4.4", 465)]
    assert seen["sni"] == ["smtp.gmail.com"]


def test_open_smtp_starttls_dials_a_checked_address(network):
    _, seen = network
    seen["stop_on_dial"] = True
    with pytest.raises(_Stop):
        transport.open_smtp("smtp.gmail.com", 587, starttls=True)
    assert seen["dialled"] == [("8.8.4.4", 587)]


def test_a_refused_address_falls_back_to_the_next_checked_one(network):
    _, seen = network
    seen["refuse"] = {"8.8.8.8"}
    with pytest.raises(_Stop):
        transport.open_imap("imap.gmail.com", 993)
    assert seen["dialled"] == [("8.8.8.8", 993), ("1.1.1.1", 993)]


@pytest.mark.parametrize("addresses", [["10.0.0.7"], ["8.8.8.8", "127.0.0.1"], ["::1"], ["169.254.0.9"]])
@pytest.mark.parametrize("opener", ["imap", "smtp"])
def test_non_public_answers_are_never_dialled(network, addresses, opener):
    answers, seen = network
    answers["imap.gmail.com"] = answers["smtp.gmail.com"] = addresses
    with pytest.raises(netguard.BlockedAddressError):
        if opener == "imap":
            transport.open_imap("imap.gmail.com", 993)
        else:
            transport.open_smtp("smtp.gmail.com", 465, starttls=False)
    assert seen["dialled"] == [] and seen["sni"] == []


def test_hosts_outside_the_allowlist_are_neither_resolved_nor_dialled(network):
    _, seen = network
    with pytest.raises(transport.MailHostNotAllowedError):
        transport.open_imap("mail.example.test", 993)
    with pytest.raises(transport.MailHostNotAllowedError):
        transport.open_smtp("mail.example.test", 587, starttls=True)
    assert seen["resolved"] == [] and seen["dialled"] == []
