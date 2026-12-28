"""Opening and downloading one attachment of an indexed mail."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from db.accessors import agent_access
from db.models.mail_message import MailMessage

from api.mail import attachments, connectors, providers
from api.routers.api.v1.mail import messages

URL = "/api/v1/mail/messages/m1/attachments/{}"
PDF = b"%PDF-1.7 synthetic"


@pytest.fixture
def mail(monkeypatch):
    entries = [{"id": None, "name": "Angebot März.pdf", "size": len(PDF), "content_type": "application/pdf"}]
    row = MailMessage(id="m1", account_id="a1", provider_uid="1", attachments_json=json.dumps(entries))
    account = SimpleNamespace(id="a1", provider=providers.GOOGLE, auth_type="oauth")
    get = AsyncMock(return_value=row)
    accounts = AsyncMock(return_value=account)
    fetch = AsyncMock(return_value=attachments.ResolvedAttachment(name="Angebot März.pdf", content_type="application/pdf", data=PDF))
    monkeypatch.setattr(messages.message_access, "get_message", get)
    monkeypatch.setattr(messages.account_access, "get_account", accounts)
    monkeypatch.setattr(messages.attachments, "fetch_original", fetch)
    return SimpleNamespace(row=row, account=account, get=get, fetch=fetch)


def answer(mail, data, content_type="application/pdf"):
    mail.fetch.return_value = attachments.ResolvedAttachment(name="Angebot März.pdf", content_type=content_type, data=data)


@pytest.mark.parametrize(("data", "served"), [
    (PDF, "application/pdf"),
    (b"\x89PNG\r\n\x1a\nrest", "image/png"),
    (b"\xff\xd8\xff\xe0rest", "image/jpeg"),
    (b"GIF89arest", "image/gif"),
    (b"RIFF\x00\x00\x00\x00WEBPrest", "image/webp"),
    (b"<html><script>alert(1)</script></html>", "application/octet-stream"),
    (b"<svg xmlns='http://www.w3.org/2000/svg'/>", "application/octet-stream"),
    (b"plain", "application/octet-stream"),
])
def test_type_follows_the_content_not_the_declaration(client, mail, data, served):
    # The declared type claims a PDF for every payload.
    answer(mail, data)
    response = client.get(URL.format(0))
    assert response.status_code == 200
    assert response.content == data
    assert response.headers["content-type"] == served
    assert response.headers["content-disposition"].startswith("attachment;")
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["content-security-policy"] == "sandbox"


def test_file_name_is_encoded_for_the_header(client, mail):
    response = client.get(URL.format(0))
    assert response.headers["content-disposition"] == "attachment; filename*=UTF-8''Angebot%20M%C3%A4rz.pdf"
    mail.fetch.assert_awaited_once_with(mail.account, mail.row, index=0, name="Angebot März.pdf", download=True)


@pytest.mark.parametrize("index", [1, 99])
def test_unknown_index_is_404(client, mail, index):
    response = client.get(URL.format(index))
    assert response.status_code == 404
    assert response.json()["detail"]["code"] == "attachment_not_found"
    mail.fetch.assert_not_awaited()


def test_negative_index_is_refused(client, mail):
    assert client.get(URL.format(-1)).status_code == 422
    mail.fetch.assert_not_awaited()


def test_unknown_message_is_404(client, mail):
    mail.get.return_value = None
    response = client.get(URL.format(0))
    assert response.status_code == 404
    assert response.json()["detail"]["code"] == "message_not_found"


def test_connector_account_is_409(client, mail):
    mail.account.auth_type = connectors.CONNECTOR
    response = client.get(URL.format(0))
    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "attachment_download_unsupported"
    mail.fetch.assert_not_awaited()


@pytest.mark.parametrize(("error", "status", "code"), [
    (attachments.AttachmentUnavailableError(), 409, "attachment_unretrievable"),
    (RuntimeError("secret-name.pdf"), 502, "provider_failed"),
])
def test_fetch_failures_are_answered_without_leaking(client, mail, caplog, error, status, code):
    mail.fetch.side_effect = error
    response = client.get(URL.format(0))
    assert response.status_code == status
    assert response.json()["detail"]["code"] == code
    assert "secret-name" not in response.text + caplog.text
    assert "Angebot" not in caplog.text


def test_agent_caller_is_refused(client, mail, monkeypatch):
    monkeypatch.setattr(agent_access, "is_enabled", AsyncMock(return_value=True))
    response = client.get(URL.format(0), headers={"x-api-key": "test-only"})
    assert response.status_code == 403
    mail.fetch.assert_not_awaited()
