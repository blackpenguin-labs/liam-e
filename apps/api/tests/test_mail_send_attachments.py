"""Attachments on confirmed sends: MIME assembly per transport and forward fetch with fake providers."""

import asyncio
import base64
import imaplib
import json
import re
import socket
import threading
from contextlib import suppress
from datetime import datetime, timezone
from email import message_from_bytes
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from db.models.chat_message import ChatMessage
from db.models.mail_account import MailAccount
from db.models.mail_message import MailMessage

from api.mail import attachments, connectors, proposals, send, service, sync_gmail, sync_graph, sync_types, transport
from api.mail.seed_ids import seed_id

pytestmark = pytest.mark.anyio

PDF = b"%PDF-1.4 fake invoice bytes"
PNG = b"\x89PNG\r\n\x1a\n fake image bytes"


def original(**fields):
    message = MailMessage(
        account_id="a", provider_uid="provider-id", subject="Nebenkostenabrechnung 2025",
        sender="Hausverwaltung Kurz <info@hv-kurz.example>", sender_address="info@hv-kurz.example",
        rfc_message_id="original@example.org", references="<older@example.org>", thread_id="thread",
        body_text="Hallo\n\nText", internal_date=datetime(2026, 11, 13, 7, 57, tzinfo=timezone.utc),
        recipients_json=json.dumps(["mira@example.org"]),
        attachments_json=json.dumps([
            {"name": "Abrechnung_2025.pdf", "size": len(PDF), "content_type": "application/pdf"},
            {"name": "Foto.png", "size": len(PNG), "content_type": "image/png"},
        ]),
        has_attachments=True,
    )
    for key, value in fields.items():
        setattr(message, key, value)
    return message


def resolved(name="Abrechnung_2025.pdf", content_type="application/pdf", data=PDF, attachment_id=None):
    return attachments.ResolvedAttachment(name=name, content_type=content_type, data=data, attachment_id=attachment_id)


def parts_of(raw: bytes):
    return list(message_from_bytes(raw).walk())


# --- MIME assembly for the SMTP and Gmail transports -----------------------


def test_smtp_message_carries_attachments_with_name_type_and_content():
    message = send._message(MailAccount(email_address="mira@example.org"), to=["toni@example.org"], cc=[], subject="Hallo", body="Text", reply_to=None,
                            attachments=[resolved(), resolved(name="Foto.png", content_type="image/png", data=PNG)])
    assert message.get_content_type() == "multipart/mixed"
    attached = [part for part in message.walk() if part.get_filename()]
    assert [part.get_filename() for part in attached] == ["Abrechnung_2025.pdf", "Foto.png"]
    assert attached[0].get_content_type() == "application/pdf"
    assert attached[1].get_content_type() == "image/png"
    assert attached[0].get_payload(decode=True) == PDF
    assert attached[1].get_payload(decode=True) == PNG
    assert message.get_body(preferencelist=("plain",)).get_content() == "Text\n"


def test_smtp_message_without_attachments_stays_plain_text():
    message = send._message(MailAccount(email_address="mira@example.org"), to=["toni@example.org"], cc=[], subject="Hallo", body="Text", reply_to=None)
    assert message.get_content_type() == "text/plain"


@pytest.mark.anyio
async def test_smtp_send_dispatches_the_multipart_message(monkeypatch):
    server = Mock()
    monkeypatch.setattr(transport, "open_smtp", Mock(return_value=server))
    monkeypatch.setattr(transport, "check_mail_host", AsyncMock())
    monkeypatch.setattr(service, "imap_password", AsyncMock(return_value="password"))
    await send.send_message(MailAccount(provider="imap", email_address="mira@example.org"), to=["toni@example.org"], subject="Hallo", body="Text",
                            credentials={"smtp_host": "smtp.example.org"}, attachments=[resolved()])
    message = server.send_message.call_args.args[0]
    assert message.get_content_type() == "multipart/mixed"
    assert [part.get_filename() for part in message.walk() if part.get_filename()] == ["Abrechnung_2025.pdf"]


@pytest.mark.anyio
async def test_gmail_raw_carries_the_attachments(monkeypatch):
    requests = []
    def handle(request):
        requests.append(request)
        return httpx.Response(200, json={"id": "sent-id"})
    client = httpx.AsyncClient(transport=httpx.MockTransport(handle), base_url="https://gmail.example.org")
    monkeypatch.setattr(send.httpx, "AsyncClient", lambda **kwargs: client)
    monkeypatch.setattr(service, "valid_access_token", AsyncMock(return_value="token"))
    await send.send_message(MailAccount(provider="google", email_address="mira@example.org"), to=["toni@example.org"], subject="Hallo", body="Text",
                            credentials={}, attachments=[resolved(), resolved(name="Foto.png", content_type="image/png", data=PNG)])
    payload = json.loads(requests[0].content)
    message = message_from_bytes(base64.urlsafe_b64decode(payload["raw"] + "=" * (-len(payload["raw"]) % 4)))
    attached = [part for part in message.walk() if part.get_filename()]
    assert [(part.get_filename(), part.get_content_type(), part.get_payload(decode=True)) for part in attached] == [
        ("Abrechnung_2025.pdf", "application/pdf", PDF), ("Foto.png", "image/png", PNG)]


@pytest.mark.anyio
@pytest.mark.parametrize("body,failure", [
    (b'{"id": [[[[]]]]}', RecursionError("maximum recursion depth exceeded")),
    (b'{"id": "sent-id"}', MemoryError()),
    (b"no JSON", None), (b'["not", "an", "object"]', None), (b"", None),
])
async def test_gmail_accepted_send_stays_sent_when_the_answer_cannot_be_decoded(monkeypatch, body, failure):
    """Gmail answered 2xx, so the mail is out; the optional ID must not decide the outcome."""
    # Every body is below the answer bound, so it reaches the decoder instead of being dropped
    # by the bounded read. The decoder failure is injected: how deep a body must nest before
    # the real decoder raises RecursionError depends on the interpreter.
    assert len(body) < send.MAX_SEND_ANSWER_BYTES
    decoded = []
    real_loads = json.loads

    def loads(data, *args, **kwargs):
        decoded.append(bytes(data))
        if failure is not None:
            raise failure
        return real_loads(data, *args, **kwargs)

    def handle(request):
        return httpx.Response(200, content=body)
    client = httpx.AsyncClient(transport=httpx.MockTransport(handle), base_url="https://gmail.example.org")
    monkeypatch.setattr(send.httpx, "AsyncClient", lambda **kwargs: client)
    monkeypatch.setattr(service, "valid_access_token", AsyncMock(return_value="token"))
    # Only the decoder that send.py calls is replaced; httpx keeps the real module.
    monkeypatch.setattr(send, "json", Mock(loads=loads))
    result = await send.send_message(MailAccount(provider="google", email_address="mira@example.org"), to=["toni@example.org"],
                                     subject="Hallo", body="Text", credentials={})
    assert result == {"status": "sent", "via": "gmail", "id": None}
    assert decoded == [body]


class BrokenBody(httpx.AsyncByteStream):
    """An answer body that starts and then fails, or never ends."""

    def __init__(self, failure):
        self.failure = failure
        self.served = 0

    async def __aiter__(self):
        yield b'{"id": "'
        while self.failure is None:
            self.served += 1024
            yield b"A" * 1024
        raise self.failure


@pytest.mark.anyio
@pytest.mark.parametrize("provider", ["google", "microsoft"])
@pytest.mark.parametrize("failure,headers", [
    (httpx.ReadTimeout("body timed out"), {}),
    (httpx.ReadError("connection lost"), {}),
    (httpx.RemoteProtocolError("peer closed"), {}),
    (None, {}),  # a body without end stops at the bound
    (httpx.ReadTimeout("body timed out"), {"Content-Encoding": "gzip"}),  # not valid gzip either
    (httpx.ReadTimeout("body timed out"), {"Content-Encoding": "br"}),
])
async def test_accepted_send_stays_sent_when_the_answer_body_fails(monkeypatch, provider, failure, headers):
    """The 2xx status line settles the outcome: a body that times out or breaks is not "unconfirmed"."""
    body = BrokenBody(failure)
    def handle(request):
        assert request.headers["accept-encoding"] == "identity"
        return httpx.Response(200 if provider == "google" else 202, stream=body, headers=headers)
    client = httpx.AsyncClient(transport=httpx.MockTransport(handle), base_url="https://mail.example.org")
    monkeypatch.setattr(send.httpx, "AsyncClient", lambda **kwargs: client)
    monkeypatch.setattr(service, "valid_access_token", AsyncMock(return_value="token"))
    result = await send.send_message(MailAccount(provider=provider, email_address="mira@example.org"), to=["toni@example.org"],
                                     subject="Hallo", body="Text", credentials={})
    assert result == ({"status": "sent", "via": "gmail", "id": None} if provider == "google" else {"status": "sent", "via": "graph"})
    assert body.served <= send.MAX_SEND_ANSWER_BYTES + 2048


class StalledBody(httpx.AsyncByteStream):
    """An answer body that starts and then never goes on."""

    def __init__(self):
        self.started = asyncio.Event()

    async def __aiter__(self):
        yield b'{"id": "'
        self.started.set()
        await asyncio.Event().wait()


def _stalled_answer(monkeypatch, provider):
    body = StalledBody()
    def handle(request):
        return httpx.Response(200 if provider == "google" else 202, stream=body)
    client = httpx.AsyncClient(transport=httpx.MockTransport(handle), base_url="https://mail.example.org")
    monkeypatch.setattr(send.httpx, "AsyncClient", lambda **kwargs: client)
    monkeypatch.setattr(service, "valid_access_token", AsyncMock(return_value="test-only"))
    # The stop waits for the send to return, so the optional body gets only a moment here.
    monkeypatch.setattr(send, "MAX_SEND_ANSWER_SECONDS", 0.05)
    return body


@pytest.mark.anyio
@pytest.mark.parametrize("provider", ["google", "microsoft"])
async def test_accepted_send_stays_sent_when_the_caller_is_cancelled_while_the_body_is_read(monkeypatch, provider):
    """The 2xx status is known, so a stop during the optional body must not lose the acceptance."""
    body = _stalled_answer(monkeypatch, provider)
    recorded = []

    async def confirm():
        # Like the confirmation paths: the result is recorded before anything else is awaited.
        recorded.append(await send.send_message(MailAccount(provider=provider, email_address="mira@example.org"), to=["toni@example.org"],
                                                subject="Hallo", body="Text", credentials={}))

    task = asyncio.ensure_future(confirm())
    await body.started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert recorded == [{"status": "sent", "via": "gmail", "id": None} if provider == "google" else {"status": "sent", "via": "graph"}]


@pytest.mark.anyio
@pytest.mark.parametrize("provider", ["google", "microsoft"])
async def test_send_cancelled_before_any_status_returns_no_result(monkeypatch, provider):
    """Without a status the stop ends the send as before; the caller records the unknown outcome."""
    submitted = asyncio.Event()
    left = []

    async def handle(request):
        submitted.set()
        try:
            await asyncio.Event().wait()
        finally:
            left.append(request.url.path)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handle), base_url="https://mail.example.org")
    monkeypatch.setattr(send.httpx, "AsyncClient", lambda **kwargs: client)
    monkeypatch.setattr(service, "valid_access_token", AsyncMock(return_value="test-only"))
    recorded = []

    async def confirm():
        recorded.append(await send.send_message(MailAccount(provider=provider, email_address="mira@example.org"), to=["toni@example.org"],
                                                subject="Hallo", body="Text", credentials={}))

    task = asyncio.ensure_future(confirm())
    await submitted.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    # The request was stopped, not left running in the background.
    assert recorded == [] and len(left) == 1


@pytest.mark.anyio
@pytest.mark.parametrize("provider", ["google", "microsoft"])
@pytest.mark.parametrize("failure", [httpx.ReadTimeout("no status line"), httpx.RemoteProtocolError("peer closed"), 503, 408])
async def test_send_without_an_accepting_status_stays_unconfirmed(monkeypatch, provider, failure):
    def handle(request):
        if isinstance(failure, int):
            return httpx.Response(failure, stream=BrokenBody(httpx.ReadError("connection lost")))
        raise failure
    client = httpx.AsyncClient(transport=httpx.MockTransport(handle), base_url="https://mail.example.org")
    monkeypatch.setattr(send.httpx, "AsyncClient", lambda **kwargs: client)
    monkeypatch.setattr(service, "valid_access_token", AsyncMock(return_value="token"))
    with pytest.raises(send.SendUnconfirmed):
        await send.send_message(MailAccount(provider=provider, email_address="mira@example.org"), to=["toni@example.org"],
                                subject="Hallo", body="Text", credentials={})


@pytest.mark.anyio
@pytest.mark.parametrize("provider", ["google", "microsoft"])
async def test_refused_send_fails_even_when_its_error_body_breaks(monkeypatch, provider):
    def handle(request):
        return httpx.Response(400, stream=BrokenBody(httpx.ReadTimeout("body timed out")))
    client = httpx.AsyncClient(transport=httpx.MockTransport(handle), base_url="https://mail.example.org")
    monkeypatch.setattr(send.httpx, "AsyncClient", lambda **kwargs: client)
    monkeypatch.setattr(service, "valid_access_token", AsyncMock(return_value="token"))
    with pytest.raises(httpx.HTTPStatusError):
        await send.send_message(MailAccount(provider=provider, email_address="mira@example.org"), to=["toni@example.org"],
                                subject="Hallo", body="Text", credentials={})


# --- Graph payload -----------------------------------------------------------


@pytest.mark.anyio
async def test_graph_new_mail_sends_attachments_in_the_payload(monkeypatch):
    requests = []
    def handle(request):
        requests.append(request)
        return httpx.Response(200, json={})
    client = httpx.AsyncClient(transport=httpx.MockTransport(handle), base_url="https://graph.example.org")
    monkeypatch.setattr(send.httpx, "AsyncClient", lambda **kwargs: client)
    monkeypatch.setattr(service, "valid_access_token", AsyncMock(return_value="token"))
    await send.send_message(MailAccount(provider="microsoft"), to=["toni@example.org"], subject="Hallo", body="Text",
                            credentials={}, attachments=[resolved()])
    assert requests[0].url.path == "/me/sendMail"
    payload = json.loads(requests[0].content)["message"]
    assert payload["attachments"] == [{"@odata.type": "#microsoft.graph.fileAttachment", "name": "Abrechnung_2025.pdf",
                                       "contentType": "application/pdf", "contentBytes": base64.b64encode(PDF).decode()}]


@pytest.mark.anyio
async def test_graph_forward_keeps_selected_and_drops_deselected(monkeypatch):
    requests = []
    state = {"existing": [{"id": "at-1", "name": "Abrechnung_2025.pdf"}, {"id": "at-2", "name": "Foto.png"}]}
    def handle(request):
        requests.append(request)
        if request.method == "POST" and request.url.path.endswith("/createForward"):
            return httpx.Response(200, json={"id": "draft-id"})
        if request.method == "GET" and request.url.path == "/me/messages/draft-id/attachments":
            return httpx.Response(200, json={"value": state["existing"]})
        if request.method == "DELETE":
            state["existing"] = [item for item in state["existing"] if not request.url.path.endswith(item["id"])]
            return httpx.Response(200, json={})
        if request.method == "POST" and request.url.path == "/me/messages/draft-id/attachments":
            return httpx.Response(200, json={"id": "at-new"})
        return httpx.Response(200, json={})
    client = httpx.AsyncClient(transport=httpx.MockTransport(handle), base_url="https://graph.example.org")
    monkeypatch.setattr(send.httpx, "AsyncClient", lambda **kwargs: client)
    monkeypatch.setattr(service, "valid_access_token", AsyncMock(return_value="token"))
    # Only the PDF stays selected (matched by its stable attachment id, not its name); the PNG is
    # deselected, an upload is added.
    await send.send_message(MailAccount(provider="microsoft"), to=["toni@example.org"], subject="Hallo", body="Text",
                            forward_of=original(), credentials={},
                            attachments=[resolved(attachment_id="at-1"), resolved(name="Notiz.txt", content_type="text/plain", data=b"hallo")])
    paths = [(r.method, r.url.path) for r in requests]
    assert ("POST", "/me/messages/provider-id/createForward") in paths
    assert ("DELETE", "/me/messages/draft-id/attachments/at-2") in paths
    assert ("DELETE", "/me/messages/draft-id/attachments/at-1") not in paths
    posts = [json.loads(r.content) for r in requests if r.method == "POST" and r.url.path == "/me/messages/draft-id/attachments"]
    assert [item["name"] for item in posts] == ["Notiz.txt"]
    assert posts[0]["contentBytes"] == base64.b64encode(b"hallo").decode()
    assert paths[-1] == ("POST", "/me/messages/draft-id/send")


@pytest.mark.anyio
async def test_graph_forward_lists_the_draft_attachments_bounded_and_without_content(monkeypatch):
    """The reconciliation asks for IDs only and stops reading a listing page beyond the bound."""
    requests = []
    served = []

    class Endless(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'{"value": [{"id": "at-1", "contentBytes": "'
            while True:
                served.append(1024)
                yield b"A" * 1024

    def handle(request):
        requests.append(request)
        if request.method == "POST" and request.url.path.endswith("/createForward"):
            return httpx.Response(200, json={"id": "draft-id"})
        if request.method == "GET" and request.url.path == "/me/messages/draft-id/attachments":
            return httpx.Response(200, stream=Endless())
        return httpx.Response(200, json={})
    client = httpx.AsyncClient(transport=httpx.MockTransport(handle), base_url="https://graph.example.org")
    monkeypatch.setattr(send.httpx, "AsyncClient", lambda **kwargs: client)
    monkeypatch.setattr(attachments, "MAX_LISTING_BYTES", 8 * 1024)
    monkeypatch.setattr(service, "valid_access_token", AsyncMock(return_value="token"))
    with pytest.raises(attachments.AttachmentUnavailableError):
        await send.send_message(MailAccount(provider="microsoft"), to=["toni@example.org"], subject="Hallo", body="Text",
                                forward_of=original(), credentials={}, attachments=[resolved(attachment_id="at-1")])
    listing = next(r for r in requests if r.method == "GET")
    assert listing.url.params["$select"] == "id"
    assert sum(served) <= 16 * 1024
    assert not any(r.url.path.endswith("/send") for r in requests)


@pytest.mark.anyio
@pytest.mark.parametrize("page", [
    {}, {"value": None}, {"value": {}}, {"value": ""}, {"value": 0}, {"@odata.context": "listing"},
    # A continuation field that holds no link may stand for further pages.
    {"value": [], "@odata.nextLink": False}, {"value": [], "@odata.nextLink": None}, {"value": [], "@odata.nextLink": ""},
    {"value": [], "@odata.nextLink": 0}, {"value": [], "@odata.nextLink": ["https://graph.microsoft.com/v1.0/me"]},
    {"value": [], "@odata.nextLink": "no link"},
])
async def test_graph_forward_with_a_malformed_draft_listing_stops_before_dispatch(monkeypatch, page):
    """A 2xx listing without its ``value`` list, or with an invalid continuation, is not "no attachments":
    the deselected file may still be on the draft."""
    requests = []
    def handle(request):
        requests.append(request)
        if request.method == "POST" and request.url.path.endswith("/createForward"):
            return httpx.Response(200, json={"id": "draft-id"})
        if request.method == "GET" and request.url.path == "/me/messages/draft-id/attachments":
            return httpx.Response(200, json=page)
        return httpx.Response(200, json={})
    client = httpx.AsyncClient(transport=httpx.MockTransport(handle), base_url="https://graph.example.org")
    monkeypatch.setattr(send.httpx, "AsyncClient", lambda **kwargs: client)
    monkeypatch.setattr(service, "valid_access_token", AsyncMock(return_value="token"))
    # Every original was deselected; the forward draft Graph created still carries them.
    with pytest.raises(attachments.AttachmentUnavailableError):
        await send.send_message(MailAccount(provider="microsoft"), to=["toni@example.org"], subject="Hallo", body="Text",
                                forward_of=original(), credentials={}, attachments=[])
    assert [(r.method, r.url.path) for r in requests][-1] == ("GET", "/me/messages/draft-id/attachments")
    assert not any(r.url.path.endswith("/send") for r in requests)


@pytest.mark.anyio
async def test_graph_listing_page_without_a_value_list_is_refused_on_a_later_page_too():
    def handle(request):
        if request.url.params.get("page") == "2":
            return httpx.Response(200, json={"value": None})
        return httpx.Response(200, json={"value": [{"id": "at-1"}], "@odata.nextLink": "https://graph.microsoft.com/v1.0/me/messages/m/attachments?page=2"})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle), base_url="https://graph.microsoft.com/v1.0") as client:
        with pytest.raises(attachments.AttachmentUnavailableError):
            await attachments.graph_list_attachments(client, "/me/messages/m/attachments?$select=id", {}, limit=1024)


@pytest.mark.anyio
async def test_graph_forward_with_everything_deselected_still_cleans_the_draft(monkeypatch):
    """Deselecting every attachment must not skip the Graph draft cleanup."""
    requests = []
    state = {"existing": [{"id": "at-1", "name": "Abrechnung_2025.pdf"}, {"id": "at-2", "name": "Foto.png"}]}
    def handle(request):
        requests.append(request)
        if request.method == "POST" and request.url.path.endswith("/createForward"):
            return httpx.Response(200, json={"id": "draft-id"})
        if request.method == "GET" and request.url.path == "/me/messages/draft-id/attachments":
            return httpx.Response(200, json={"value": state["existing"]})
        if request.method == "DELETE":
            state["existing"] = [item for item in state["existing"] if not request.url.path.endswith(item["id"])]
            return httpx.Response(200, json={})
        return httpx.Response(200, json={})
    client = httpx.AsyncClient(transport=httpx.MockTransport(handle), base_url="https://graph.example.org")
    monkeypatch.setattr(send.httpx, "AsyncClient", lambda **kwargs: client)
    monkeypatch.setattr(service, "valid_access_token", AsyncMock(return_value="token"))
    await send.send_message(MailAccount(provider="microsoft"), to=["toni@example.org"], subject="Hallo", body="Text",
                            forward_of=original(), credentials={}, attachments=[])
    paths = [(r.method, r.url.path) for r in requests]
    assert ("DELETE", "/me/messages/draft-id/attachments/at-1") in paths
    assert ("DELETE", "/me/messages/draft-id/attachments/at-2") in paths
    assert not [r for r in requests if r.method == "POST" and r.url.path == "/me/messages/draft-id/attachments"]
    assert paths[-1] == ("POST", "/me/messages/draft-id/send")


@pytest.mark.anyio
async def test_graph_forward_reads_every_attachment_page_before_sending(monkeypatch):
    """A deselected attachment on a later page must still be deleted."""
    requests = []
    def handle(request):
        requests.append(request)
        path = request.url.path
        if request.method == "POST" and path.endswith("/createForward"):
            return httpx.Response(200, json={"id": "draft-id"})
        if request.method == "GET" and path.endswith("/me/messages/draft-id/attachments") and not request.url.params.get("$skiptoken"):
            return httpx.Response(200, json={"value": [{"id": "at-1", "name": "Abrechnung_2025.pdf"}],
                                            "@odata.nextLink": "https://graph.microsoft.com/v1.0/me/messages/draft-id/attachments?$skiptoken=2"})
        if request.method == "GET" and path.endswith("/me/messages/draft-id/attachments"):
            return httpx.Response(200, json={"value": [{"id": "at-9", "name": "Foto.png"}]})
        if request.method == "DELETE":
            return httpx.Response(200, json={})
        return httpx.Response(200, json={})
    client = httpx.AsyncClient(transport=httpx.MockTransport(handle), base_url="https://graph.example.org")
    monkeypatch.setattr(send.httpx, "AsyncClient", lambda **kwargs: client)
    monkeypatch.setattr(service, "valid_access_token", AsyncMock(return_value="token"))
    await send.send_message(MailAccount(provider="microsoft"), to=["toni@example.org"], subject="Hallo", body="Text",
                            forward_of=original(), credentials={}, attachments=[resolved(attachment_id="at-1")])
    deletes = [r.url.path for r in requests if r.method == "DELETE"]
    assert deletes == ["/me/messages/draft-id/attachments/at-9"]
    assert requests[-1].method == "POST" and requests[-1].url.path == "/me/messages/draft-id/send"


@pytest.mark.anyio
async def test_graph_forward_matches_duplicate_names_by_id(monkeypatch):
    requests = []
    state = {"existing": [{"id": "at-1", "name": "Abrechnung_2025.pdf"}, {"id": "at-1-copy", "name": "Abrechnung_2025.pdf"}]}
    def handle(request):
        requests.append(request)
        if request.method == "POST" and request.url.path.endswith("/createForward"):
            return httpx.Response(200, json={"id": "draft-id"})
        if request.method == "GET" and request.url.path == "/me/messages/draft-id/attachments":
            return httpx.Response(200, json={"value": state["existing"]})
        if request.method == "DELETE":
            state["existing"] = [item for item in state["existing"] if not request.url.path.endswith(item["id"])]
            return httpx.Response(200, json={})
        return httpx.Response(200, json={})
    client = httpx.AsyncClient(transport=httpx.MockTransport(handle), base_url="https://graph.example.org")
    monkeypatch.setattr(send.httpx, "AsyncClient", lambda **kwargs: client)
    monkeypatch.setattr(service, "valid_access_token", AsyncMock(return_value="token"))
    await send.send_message(MailAccount(provider="microsoft"), to=["toni@example.org"], subject="Hallo", body="Text",
                            forward_of=original(), credentials={}, attachments=[resolved(attachment_id="at-1")])
    deletes = [r.url.path for r in requests if r.method == "DELETE"]
    assert deletes == ["/me/messages/draft-id/attachments/at-1-copy"]
    assert not [r for r in requests if r.method == "POST" and r.url.path == "/me/messages/draft-id/attachments"]


@pytest.mark.anyio
async def test_graph_forward_refuses_an_unsafe_next_link_before_sending(monkeypatch):
    requests = []
    def handle(request):
        requests.append(request)
        if request.method == "POST" and request.url.path.endswith("/createForward"):
            return httpx.Response(200, json={"id": "draft-id"})
        if request.method == "GET" and request.url.path == "/me/messages/draft-id/attachments":
            return httpx.Response(200, json={"value": [{"id": "at-1", "name": "Abrechnung_2025.pdf"}],
                                            "@odata.nextLink": "https://evil.example.org/attachments"})
        return httpx.Response(200, json={})
    client = httpx.AsyncClient(transport=httpx.MockTransport(handle), base_url="https://graph.example.org")
    monkeypatch.setattr(send.httpx, "AsyncClient", lambda **kwargs: client)
    monkeypatch.setattr(service, "valid_access_token", AsyncMock(return_value="token"))
    with pytest.raises(attachments.AttachmentUnavailableError):
        await send.send_message(MailAccount(provider="microsoft"), to=["toni@example.org"], subject="Hallo", body="Text",
                                forward_of=original(), credentials={}, attachments=[resolved(attachment_id="at-1")])
    assert not [r for r in requests if r.method == "POST" and r.url.path.endswith("/send")]


# --- connector payload -------------------------------------------------------


@pytest.mark.anyio
async def test_connector_send_passes_attachments_when_offered(monkeypatch):
    call = AsyncMock(return_value="sent")
    monkeypatch.setattr(connectors, "call_write_tool", call)
    monkeypatch.setattr(attachments, "connector_offers_attachments", AsyncMock(return_value=True))
    await send.send_message(MailAccount(provider="gmail", auth_type=connectors.CONNECTOR), to=["toni@example.org"], subject="Hallo", body="Text",
                            attachments=[resolved()])
    assert call.call_args.args[2]["attachments"] == [{"name": "Abrechnung_2025.pdf", "contentType": "application/pdf",
                                                      "contentBase64": base64.b64encode(PDF).decode()}]


@pytest.mark.anyio
async def test_connector_send_without_offer_refuses_before_dispatch(monkeypatch):
    call = AsyncMock(return_value="sent")
    monkeypatch.setattr(connectors, "call_write_tool", call)
    monkeypatch.setattr(attachments, "connector_offers_attachments", AsyncMock(return_value=False))
    with pytest.raises(attachments.AttachmentsUnsupportedError):
        await send.send_message(MailAccount(provider="gmail", auth_type=connectors.CONNECTOR), to=["toni@example.org"], subject="Hallo", body="Text",
                                attachments=[resolved()])
    call.assert_not_awaited()


@pytest.mark.anyio
async def test_connector_capability_reads_the_send_email_schema(monkeypatch):
    async def list_tools(provider):
        return [{"name": "send_email", "input_schema": {"properties": {"to": {}, "attachments": {
            "type": "array", "items": {"type": "object", "properties": {"name": {}, "contentType": {}, "contentBase64": {}}}}}}}]
    monkeypatch.setattr(connectors, "list_tools", list_tools)
    attachments._tool_cache.clear()
    assert await attachments.connector_offers_attachments("gmail") is True
    async def no_attachments(provider):
        return [{"name": "send_email", "input_schema": {"properties": {"to": {}}}}]
    monkeypatch.setattr(connectors, "list_tools", no_attachments)
    attachments._tool_cache.clear()
    assert await attachments.connector_offers_attachments("gmail") is False


@pytest.mark.anyio
@pytest.mark.parametrize("schema, expected", [
    # a bare array without item fields is not a documented shape we can fill
    ({"properties": {"attachments": {"type": "array"}}}, False),
    # not an array at all
    ({"properties": {"attachments": {"type": "object"}}}, False),
    # items without the fields the send payload carries
    ({"properties": {"attachments": {"type": "array", "items": {"properties": {"name": {}}}}}}, False),
    # a matching array of file objects is accepted
    ({"properties": {"attachments": {"type": "array", "items": {"properties": {"name": {}, "contentType": {}, "contentBase64": {}}}}}}, True),
])
async def test_connector_capability_only_counts_a_matching_documented_shape(monkeypatch, schema, expected):
    async def list_tools(provider):
        return [{"name": "send_email", "input_schema": schema}]
    monkeypatch.setattr(connectors, "list_tools", list_tools)
    attachments._tool_cache.clear()
    assert await attachments.connector_offers_attachments("gmail") is expected


@pytest.mark.parametrize("restrictions", [
    {"additionalProperties": False},
    {"required": ["name", "contentBase64", "size"]},
    {"type": "string"},
    {"properties": {"name": {}, "contentBase64": {}, "contentType": {"type": "integer"}}},
    {"properties": {"name": {}, "contentBase64": False, "contentType": {}}},
    {"properties": {"name": {}, "contentBase64": {}, "contentType": {"enum": ["text/plain"]}}},
])
def test_connector_rejects_schemas_incompatible_with_emitted_files(restrictions):
    items = {"properties": {"name": {}, "contentBase64": {}}, **restrictions}
    schema = {"properties": {"attachments": {"type": "array", "items": items}}}
    assert not attachments._send_email_schema_offers_attachments({"inputSchema": schema})


def test_connector_checks_required_fields_on_the_tool_and_on_closed_file_objects():
    fields = {key: {"type": "string"} for key in ("name", "contentType", "contentBase64")}
    items = {"type": "object", "properties": fields, "required": list(fields), "additionalProperties": False}
    schema = {"properties": {"attachments": {"type": "array", "items": items}}}
    assert attachments._send_email_schema_offers_attachments({"inputSchema": schema})
    assert not attachments._send_email_schema_offers_attachments({"inputSchema": {**schema, "required": ["senderId"]}})


@pytest.mark.anyio
async def test_connector_capability_without_send_email_or_on_listing_failure(monkeypatch):
    async def other_tools(provider):
        return [{"name": "read_mail", "input_schema": {"properties": {"attachments": {"type": "array", "items": {"properties": {"name": {}, "contentBase64": {}}}}}}}]
    monkeypatch.setattr(connectors, "list_tools", other_tools)
    attachments._tool_cache.clear()
    assert await attachments.connector_offers_attachments("gmail") is False
    async def failing(provider):
        raise RuntimeError("no connector")
    monkeypatch.setattr(connectors, "list_tools", failing)
    attachments._tool_cache.clear()
    assert await attachments.connector_offers_attachments("gmail") is False


# --- forward attachment fetch with fake providers ----------------------------

GMAIL_FULL = {
    "id": "provider-id",
    "payload": {"mimeType": "multipart/mixed", "headers": [], "parts": [
        {"mimeType": "text/plain", "body": {"size": 4, "data": "aGk="}},
        {"mimeType": "application/pdf", "filename": "Abrechnung_2025.pdf", "body": {"size": len(PDF), "attachmentId": "att-1"}},
        {"mimeType": "image/png", "filename": "Foto.png", "body": {"size": len(PNG), "attachmentId": "att-2"}},
    ]},
}


@pytest.mark.anyio
async def test_fetch_original_from_gmail(monkeypatch):
    def handle(request):
        if request.url.path == "/messages/provider-id/attachments/att-2":
            return httpx.Response(200, json={"size": len(PNG), "data": base64.urlsafe_b64encode(PNG).decode().rstrip("=")})
        return httpx.Response(200, json=GMAIL_FULL)
    client = httpx.AsyncClient(transport=httpx.MockTransport(handle), base_url="https://gmail.example.org")
    monkeypatch.setattr(attachments.httpx, "AsyncClient", lambda **kwargs: client)
    monkeypatch.setattr(service, "load_credentials", AsyncMock(return_value={}))
    monkeypatch.setattr(service, "valid_access_token", AsyncMock(return_value="token"))
    found = await attachments.fetch_original(MailAccount(provider="google", auth_type="oauth2"), original(), index=1, name="Foto.png")
    assert (found.name, found.content_type, found.data) == ("Foto.png", "image/png", PNG)


def _gmail_parts(ids):
    return [{"partId": str(index + 1), "mimeType": "text/plain", "filename": "same.txt", "body": {"size": len(data), "attachmentId": ids[index]}}
            for index, data in enumerate((b"one", b"two"))]


async def _fetch_second_after_rotation(monkeypatch, *, live_parts):
    stored = sync_gmail.parse_message({"id": "provider-id", "payload": {"parts": _gmail_parts(["old-1", "old-2"])}}, max_body_chars=100)
    message = original(attachments_json=stored["attachments_json"])
    entries = attachments.draft_attachments_of_original(message)
    assert "old-2" not in entries[1]["id"] and entries[0]["id"] != entries[1]["id"]
    contents = {"new-1": b"one", "new-2": b"two"}

    def handle(request):
        key = request.url.path.split("/")[-1]
        if key in contents:
            return httpx.Response(200, json={"data": base64.urlsafe_b64encode(contents[key]).decode().rstrip("=")})
        return httpx.Response(200, json={"payload": {"parts": live_parts}})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handle), base_url="https://gmail.example.org")
    monkeypatch.setattr(attachments.httpx, "AsyncClient", lambda **kwargs: client)
    monkeypatch.setattr(service, "load_credentials", AsyncMock(return_value={}))
    monkeypatch.setattr(service, "valid_access_token", AsyncMock(return_value="test-only"))
    return await attachments.fetch_original(MailAccount(provider="google", auth_type="oauth2"), message, index=1, name="same.txt", draft_id=entries[1]["id"])


async def test_gmail_forward_survives_a_rotated_attachment_id(monkeypatch):
    found = await _fetch_second_after_rotation(monkeypatch, live_parts=_gmail_parts(["new-1", "new-2"]))
    assert found.data == b"two"


async def test_gmail_forward_fails_when_the_part_is_gone(monkeypatch):
    with pytest.raises(attachments.AttachmentUnavailableError):
        await _fetch_second_after_rotation(monkeypatch, live_parts=_gmail_parts(["new-1", "new-2"])[:1])


async def _fetch_report_by_key(monkeypatch, key, *, live_part_id):
    """One stored file under ``key``; the live mail has one file of the same name, size and type.

    Returns the fetched file, or ``None`` if the fetch was refused, and whether the bytes were requested.
    """
    stored = [{"id": key, "name": "report.txt", "size": 3, "content_type": "text/plain"}]
    message = original(attachments_json=json.dumps(stored))
    entry, = attachments.draft_attachments_of_original(message)
    assert entry["id"] == key
    live = [{"partId": live_part_id, "mimeType": "text/plain", "filename": "report.txt", "body": {"size": 3, "attachmentId": "new"}}]
    requested = []

    def handle(request):
        requested.append(request.url.path)
        if request.url.path.endswith("/attachments/new"):
            return httpx.Response(200, json={"data": base64.urlsafe_b64encode(b"two").decode().rstrip("=")})
        return httpx.Response(200, json={"payload": {"parts": live}})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handle), base_url="https://gmail.example.org")
    monkeypatch.setattr(attachments.httpx, "AsyncClient", lambda **kwargs: client)
    monkeypatch.setattr(service, "load_credentials", AsyncMock(return_value={}))
    monkeypatch.setattr(service, "valid_access_token", AsyncMock(return_value="test-only"))
    try:
        found = await attachments.fetch_original(MailAccount(provider="google", auth_type="oauth2"), message, index=0, name="report.txt",
                                                 draft_id=key, size=3, content_type="text/plain")
    except attachments.AttachmentUnavailableError:
        found = None
    return found, any(path.endswith("/attachments/new") for path in requested)


# "9.9.9.9.9.42", "1500" and the nine-level position lie outside every enumerated position: only
# the form of the key says that they are part keys.
@pytest.mark.parametrize("stored_part_id", ["2", "0.1", "1.0.3", "9.9.9.9.9.42", "1500", "0.0.0.0.0.0.0.0.1"])
async def test_gmail_forward_never_replaces_a_missing_stable_part_by_name(monkeypatch, stored_part_id):
    """A ``partId`` key that no live part carries means the selected part is gone.

    The name is unique in the index and in the live mail, and the live part has the same size and
    type. No key falls back to the name, at any depth.
    """
    part = {"partId": stored_part_id, "mimeType": "text/plain", "filename": "report.txt", "body": {"size": 3, "attachmentId": "old"}}
    stored = sync_gmail.parse_message({"id": "provider-id", "payload": {"parts": [part]}}, max_body_chars=100)
    key = json.loads(stored["attachments_json"])[0]["id"]
    assert key == sync_types.gmail_part_key(stored_part_id) and key.startswith(sync_types.GMAIL_PART_KEY_PREFIX)
    assert await _fetch_report_by_key(monkeypatch, key, live_part_id="7") == (None, False)


@pytest.mark.parametrize("stored_part_id", ["2", "0.1", "1.0.3", "9.9.9.9.9.42", "1500", "0.0.0.0.0.0.0.0.1"])
async def test_gmail_forward_never_replaces_a_missing_unmarked_part_by_name(monkeypatch, stored_part_id):
    """Rows stored before part keys had a form of their own: refused at any position and depth."""
    key = sync_types.gmail_unmarked_part_key(stored_part_id)
    assert await _fetch_report_by_key(monkeypatch, key, live_part_id="7") == (None, False)


@pytest.mark.parametrize("part_id", ["2", "9.9.9.9.9.42"])
@pytest.mark.parametrize("key_of", [sync_types.gmail_part_key, sync_types.gmail_unmarked_part_key])
async def test_gmail_forward_finds_a_live_part_by_either_part_key_form(monkeypatch, part_id, key_of):
    found, _ = await _fetch_report_by_key(monkeypatch, key_of(part_id), live_part_id=part_id)
    assert found is not None and found.data == b"two"


async def _fetch_with_a_legacy_key(monkeypatch, *, names, live_ids, index=1):
    """Index rows stored before part keys carry the attachmentId key; Gmail has since rotated the IDs."""
    contents = [b"one", b"two"]
    stored = [{"id": sync_gmail.gmail_attachment_key({"body": {"attachmentId": f"old-{position}"}}), "name": name, "size": 3, "content_type": "text/plain"}
              for position, name in enumerate(names)]
    message = original(attachments_json=json.dumps(stored))
    entries = attachments.draft_attachments_of_original(message)
    live = [{"partId": str(position + 1), "mimeType": "text/plain", "filename": name, "body": {"size": 3, "attachmentId": live_ids[position]}}
            for position, name in enumerate(names)]

    def handle(request):
        key = request.url.path.split("/")[-1]
        if key in live_ids:
            return httpx.Response(200, json={"data": base64.urlsafe_b64encode(contents[live_ids.index(key)]).decode().rstrip("=")})
        return httpx.Response(200, json={"payload": {"parts": live}})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handle), base_url="https://gmail.example.org")
    monkeypatch.setattr(attachments.httpx, "AsyncClient", lambda **kwargs: client)
    monkeypatch.setattr(service, "load_credentials", AsyncMock(return_value={}))
    monkeypatch.setattr(service, "valid_access_token", AsyncMock(return_value="test-only"))
    return await attachments.fetch_original(MailAccount(provider="google", auth_type="oauth2"), message, index=index, name=names[index],
                                            draft_id=entries[index]["id"], size=3, content_type="text/plain")


async def test_gmail_forward_with_a_legacy_key_matches_while_the_id_is_kept(monkeypatch):
    found = await _fetch_with_a_legacy_key(monkeypatch, names=["same.txt", "same.txt"], live_ids=["old-0", "old-1"])
    assert found.data == b"two"


async def test_gmail_forward_with_a_rotated_legacy_key_is_refused(monkeypatch):
    """Neither key matches after the rotation, and the key has the form of an unmarked part key.

    Nothing tells the rotated ``attachmentId`` key from the key of a part that is gone, so the
    name does not stand in for it, even where it identifies one file in index and mail.
    """
    with pytest.raises(attachments.AttachmentUnavailableError):
        await _fetch_with_a_legacy_key(monkeypatch, names=["first.txt", "second.txt"], live_ids=["new-0", "new-1"])


async def test_gmail_forward_with_a_rotated_legacy_key_refuses_an_ambiguous_name(monkeypatch):
    with pytest.raises(attachments.AttachmentUnavailableError):
        await _fetch_with_a_legacy_key(monkeypatch, names=["same.txt", "same.txt"], live_ids=["new-0", "new-1"])


@pytest.mark.parametrize("save_draft", [False, True])
async def test_rotated_legacy_key_never_sends_the_sibling_of_a_duplicate_the_card_recorded(store, original_message, monkeypatch, save_draft):
    """The card holds two files of one name; index and mail now show one, with a rotated ID.

    The name is unique in the current index and in the live mail, so only the card still says
    that the key once told two files apart. The surviving file may be the sibling of the
    selected one (same size and type), so neither send nor save-draft may take it by name.
    """
    stored = [{"id": sync_gmail.gmail_attachment_key({"body": {"attachmentId": f"old-{position}"}}), "name": "same.txt", "size": 3, "content_type": "text/plain"}
              for position in range(2)]
    original_message.attachments_json = json.dumps(stored)
    entries = [proposals.DraftAttachment(source="original", **entry)
               for entry in attachments.draft_attachments_of_original(original_message)]
    row = await proposals.create_proposal("chat", forward_draft(store, attachments=entries))
    original_message.attachments_json = json.dumps(stored[1:])
    live = [{"partId": "1", "mimeType": "text/plain", "filename": "same.txt", "body": {"size": 3, "attachmentId": "new-1"}}]
    requested = []

    def handle(request):
        requested.append(request.url.path)
        if request.url.path.endswith("/attachments/new-1"):
            return httpx.Response(200, json={"data": base64.urlsafe_b64encode(b"two").decode().rstrip("=")})
        return httpx.Response(200, json={"payload": {"parts": live}})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handle), base_url="https://gmail.example.org")
    monkeypatch.setattr(attachments.httpx, "AsyncClient", lambda **kwargs: client)
    monkeypatch.setattr(service, "load_credentials", AsyncMock(return_value={}))
    monkeypatch.setattr(service, "valid_access_token", AsyncMock(return_value="test-only"))
    sent = AsyncMock()
    stored_draft = AsyncMock()
    monkeypatch.setattr(send, "send_message", sent)
    monkeypatch.setattr(proposals.drafts, "save_draft", stored_draft)
    if save_draft:
        card = proposals.proposal_view(row).draft
        for entry in card.attachments:
            entry.selected = entry.id == entries[0].id
        with pytest.raises(proposals.DraftSaveError) as refused:
            await proposals._store_draft(card)
        assert refused.value.code == "attachment_unavailable"
    else:
        result = await proposals.confirm(row.id, selected_ids=[], attachment_ids=[entries[0].id])
        assert proposals.proposal_view(result).result.failed[0].code == "attachment_unavailable"
    sent.assert_not_awaited()
    stored_draft.assert_not_awaited()
    assert not any(path.endswith("/attachments/new-1") for path in requested)


@pytest.mark.parametrize("data", [base64.urlsafe_b64encode(PNG).decode().rstrip("="), None, "", "!!!!", "YQ"])
async def test_inline_gmail_file_uses_the_same_content_checks(monkeypatch, data):
    part = {"filename": "Foto.png", "partId": "2", "mimeType": "image/png", "body": {"size": len(PNG), "data": data}}
    def handle(request):
        assert request.url.path == "/messages/provider-id"
        return httpx.Response(200, json={"payload": {"parts": [part]}})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handle), base_url="https://gmail.example.org")
    monkeypatch.setattr(attachments.httpx, "AsyncClient", lambda **kwargs: client)
    monkeypatch.setattr(service, "load_credentials", AsyncMock(return_value={}))
    monkeypatch.setattr(service, "valid_access_token", AsyncMock(return_value="test-only"))
    fetch = attachments.fetch_original(MailAccount(provider="google", auth_type="oauth2"), original(), index=1, name="Foto.png")
    if data == base64.urlsafe_b64encode(PNG).decode().rstrip("="):
        assert (await fetch).data == PNG
    else:
        with pytest.raises(attachments.AttachmentUnavailableError):
            await fetch


@pytest.mark.anyio
async def test_fetch_original_from_gmail_missing_part_fails(monkeypatch):
    def handle(request):
        return httpx.Response(200, json=GMAIL_FULL)
    client = httpx.AsyncClient(transport=httpx.MockTransport(handle), base_url="https://gmail.example.org")
    monkeypatch.setattr(attachments.httpx, "AsyncClient", lambda **kwargs: client)
    monkeypatch.setattr(service, "load_credentials", AsyncMock(return_value={}))
    monkeypatch.setattr(service, "valid_access_token", AsyncMock(return_value="token"))
    with pytest.raises(attachments.AttachmentUnavailableError):
        await attachments.fetch_original(MailAccount(provider="google", auth_type="oauth2"), original(), index=5, name="Foto.png")


@pytest.mark.anyio
async def test_fetch_original_from_gmail_without_data_fails_instead_of_an_empty_file(monkeypatch):
    def handle(request):
        if request.url.path == "/messages/provider-id/attachments/att-1":
            return httpx.Response(200, json={"size": len(PDF)})
        return httpx.Response(200, json=GMAIL_FULL)
    client = httpx.AsyncClient(transport=httpx.MockTransport(handle), base_url="https://gmail.example.org")
    monkeypatch.setattr(attachments.httpx, "AsyncClient", lambda **kwargs: client)
    monkeypatch.setattr(service, "load_credentials", AsyncMock(return_value={}))
    monkeypatch.setattr(service, "valid_access_token", AsyncMock(return_value="token"))
    with pytest.raises(attachments.AttachmentUnavailableError):
        await attachments.fetch_original(MailAccount(provider="google", auth_type="oauth2"), original(), index=0, name="Abrechnung_2025.pdf")


@pytest.mark.anyio
async def test_fetch_original_from_gmail_with_short_data_fails(monkeypatch):
    def handle(request):
        if request.url.path == "/messages/provider-id/attachments/att-1":
            return httpx.Response(200, json={"size": len(PDF), "data": base64.urlsafe_b64encode(PDF[:5]).decode().rstrip("=")})
        return httpx.Response(200, json=GMAIL_FULL)
    client = httpx.AsyncClient(transport=httpx.MockTransport(handle), base_url="https://gmail.example.org")
    monkeypatch.setattr(attachments.httpx, "AsyncClient", lambda **kwargs: client)
    monkeypatch.setattr(service, "load_credentials", AsyncMock(return_value={}))
    monkeypatch.setattr(service, "valid_access_token", AsyncMock(return_value="token"))
    with pytest.raises(attachments.AttachmentUnavailableError):
        await attachments.fetch_original(MailAccount(provider="google", auth_type="oauth2"), original(), index=0, name="Abrechnung_2025.pdf")


GRAPH_LIST = {"value": [{"id": "at-1", "name": "Abrechnung_2025.pdf", "contentType": "application/pdf", "size": len(PDF)},
                        {"id": "at-2", "name": "Foto.png", "contentType": "image/png", "size": len(PNG)}]}


@pytest.mark.anyio
async def test_fetch_original_from_graph(monkeypatch):
    def handle(request):
        if request.url.path == "/me/messages/provider-id/attachments":
            return httpx.Response(200, json=GRAPH_LIST)
        if request.url.path == "/me/messages/provider-id/attachments/at-1":
            return httpx.Response(200, json={"id": "at-1", "name": "Abrechnung_2025.pdf", "contentType": "application/pdf",
                                             "contentBytes": base64.b64encode(PDF).decode()})
        return httpx.Response(404)
    client = httpx.AsyncClient(transport=httpx.MockTransport(handle), base_url="https://graph.example.org")
    monkeypatch.setattr(attachments.httpx, "AsyncClient", lambda **kwargs: client)
    monkeypatch.setattr(service, "load_credentials", AsyncMock(return_value={}))
    monkeypatch.setattr(service, "valid_access_token", AsyncMock(return_value="token"))
    found = await attachments.fetch_original(MailAccount(provider="microsoft", auth_type="oauth2"), original(), index=0, name="Abrechnung_2025.pdf")
    assert (found.name, found.content_type, found.data, found.attachment_id) == ("Abrechnung_2025.pdf", "application/pdf", PDF, "at-1")


@pytest.mark.anyio
async def test_fetch_original_from_graph_counts_unnamed_attachments(monkeypatch):
    """The index lists unnamed attachments too; the fetch must not skip them and shift indices."""
    listing = {"value": [{"id": "at-0", "name": "", "contentType": "application/octet-stream", "size": 3},
                         {"id": "at-2", "name": "Foto.png", "contentType": "image/png", "size": len(PNG)}]}
    def handle(request):
        if request.url.path == "/me/messages/provider-id/attachments":
            return httpx.Response(200, json=listing)
        if request.url.path == "/me/messages/provider-id/attachments/at-2":
            return httpx.Response(200, json={"id": "at-2", "name": "Foto.png", "contentType": "image/png",
                                             "contentBytes": base64.b64encode(PNG).decode()})
        return httpx.Response(404)
    client = httpx.AsyncClient(transport=httpx.MockTransport(handle), base_url="https://graph.example.org")
    monkeypatch.setattr(attachments.httpx, "AsyncClient", lambda **kwargs: client)
    monkeypatch.setattr(service, "load_credentials", AsyncMock(return_value={}))
    monkeypatch.setattr(service, "valid_access_token", AsyncMock(return_value="token"))
    message = original(attachments_json=json.dumps([
        {"name": "", "size": 3, "content_type": "application/octet-stream"},
        {"name": "Foto.png", "size": len(PNG), "content_type": "image/png"},
    ]))
    found = await attachments.fetch_original(MailAccount(provider="microsoft", auth_type="oauth2"), message, index=1, name="Foto.png")
    assert (found.name, found.data) == ("Foto.png", PNG)


@pytest.mark.anyio
async def test_fetch_original_from_graph_reads_all_pages(monkeypatch):
    def handle(request):
        if request.url.path.endswith("/me/messages/provider-id/attachments") and not request.url.params.get("$skiptoken"):
            return httpx.Response(200, json={"value": [{"id": "at-1", "name": "Abrechnung_2025.pdf", "contentType": "application/pdf", "size": len(PDF)}],
                                            "@odata.nextLink": "https://graph.microsoft.com/v1.0/me/messages/provider-id/attachments?$skiptoken=2"})
        if request.url.path.endswith("/me/messages/provider-id/attachments"):
            return httpx.Response(200, json={"value": [{"id": "at-2", "name": "Foto.png", "contentType": "image/png", "size": len(PNG)}]})
        if request.url.path == "/me/messages/provider-id/attachments/at-2":
            return httpx.Response(200, json={"id": "at-2", "name": "Foto.png", "contentType": "image/png",
                                             "contentBytes": base64.b64encode(PNG).decode()})
        return httpx.Response(404)
    client = httpx.AsyncClient(transport=httpx.MockTransport(handle), base_url="https://graph.example.org")
    monkeypatch.setattr(attachments.httpx, "AsyncClient", lambda **kwargs: client)
    monkeypatch.setattr(service, "load_credentials", AsyncMock(return_value={}))
    monkeypatch.setattr(service, "valid_access_token", AsyncMock(return_value="token"))
    found = await attachments.fetch_original(MailAccount(provider="microsoft", auth_type="oauth2"), original(), index=1, name="Foto.png")
    assert (found.name, found.data, found.attachment_id) == ("Foto.png", PNG, "at-2")


@pytest.mark.anyio
async def test_fetch_original_from_graph_without_content_bytes_fails(monkeypatch):
    def handle(request):
        if request.url.path == "/me/messages/provider-id/attachments":
            return httpx.Response(200, json=GRAPH_LIST)
        if request.url.path == "/me/messages/provider-id/attachments/at-1":
            return httpx.Response(200, json={"id": "at-1", "name": "Abrechnung_2025.pdf", "contentType": "application/pdf"})
        return httpx.Response(404)
    client = httpx.AsyncClient(transport=httpx.MockTransport(handle), base_url="https://graph.example.org")
    monkeypatch.setattr(attachments.httpx, "AsyncClient", lambda **kwargs: client)
    monkeypatch.setattr(service, "load_credentials", AsyncMock(return_value={}))
    monkeypatch.setattr(service, "valid_access_token", AsyncMock(return_value="token"))
    with pytest.raises(attachments.AttachmentUnavailableError):
        await attachments.fetch_original(MailAccount(provider="microsoft", auth_type="oauth2"), original(), index=0, name="Abrechnung_2025.pdf")


@pytest.mark.anyio
async def test_fetch_original_from_graph_with_corrupt_content_fails(monkeypatch):
    def handle(request):
        if request.url.path == "/me/messages/provider-id/attachments":
            return httpx.Response(200, json=GRAPH_LIST)
        if request.url.path == "/me/messages/provider-id/attachments/at-1":
            return httpx.Response(200, json={"id": "at-1", "name": "Abrechnung_2025.pdf", "contentType": "application/pdf",
                                             "contentBytes": "!!!not-base64!!!"})
        return httpx.Response(404)
    client = httpx.AsyncClient(transport=httpx.MockTransport(handle), base_url="https://graph.example.org")
    monkeypatch.setattr(attachments.httpx, "AsyncClient", lambda **kwargs: client)
    monkeypatch.setattr(service, "load_credentials", AsyncMock(return_value={}))
    monkeypatch.setattr(service, "valid_access_token", AsyncMock(return_value="token"))
    with pytest.raises(attachments.AttachmentUnavailableError):
        await attachments.fetch_original(MailAccount(provider="microsoft", auth_type="oauth2"), original(), index=0, name="Abrechnung_2025.pdf")


@pytest.mark.anyio
async def test_fetch_original_from_graph_with_short_content_fails(monkeypatch):
    def handle(request):
        if request.url.path == "/me/messages/provider-id/attachments":
            return httpx.Response(200, json=GRAPH_LIST)
        if request.url.path == "/me/messages/provider-id/attachments/at-1":
            return httpx.Response(200, json={"id": "at-1", "name": "Abrechnung_2025.pdf", "contentType": "application/pdf",
                                             "contentBytes": base64.b64encode(PDF[:4]).decode()})
        return httpx.Response(404)
    client = httpx.AsyncClient(transport=httpx.MockTransport(handle), base_url="https://graph.example.org")
    monkeypatch.setattr(attachments.httpx, "AsyncClient", lambda **kwargs: client)
    monkeypatch.setattr(service, "load_credentials", AsyncMock(return_value={}))
    monkeypatch.setattr(service, "valid_access_token", AsyncMock(return_value="token"))
    with pytest.raises(attachments.AttachmentUnavailableError):
        await attachments.fetch_original(MailAccount(provider="microsoft", auth_type="oauth2"), original(), index=0, name="Abrechnung_2025.pdf")


@pytest.mark.anyio
async def test_fetch_original_from_graph_with_conflicting_detail_type_fails(monkeypatch):
    """The listing says PDF and the card agrees, but the detail that holds the bytes says PNG."""
    def handle(request):
        if request.url.path == "/me/messages/provider-id/attachments":
            return httpx.Response(200, json=GRAPH_LIST)
        if request.url.path == "/me/messages/provider-id/attachments/at-1":
            return httpx.Response(200, json={"id": "at-1", "name": "Abrechnung_2025.pdf", "contentType": "image/png",
                                             "contentBytes": base64.b64encode(PDF).decode()})
        return httpx.Response(404)
    client = httpx.AsyncClient(transport=httpx.MockTransport(handle), base_url="https://graph.example.org")
    monkeypatch.setattr(attachments.httpx, "AsyncClient", lambda **kwargs: client)
    monkeypatch.setattr(service, "load_credentials", AsyncMock(return_value={}))
    monkeypatch.setattr(service, "valid_access_token", AsyncMock(return_value="token"))
    with pytest.raises(attachments.AttachmentUnavailableError):
        await attachments.fetch_original(MailAccount(provider="microsoft", auth_type="oauth2"), original(), index=0,
                                         name="Abrechnung_2025.pdf", size=len(PDF), content_type="application/pdf")


@pytest.mark.anyio
@pytest.mark.parametrize("detail_type", [{}, {"contentType": ""}, {"contentType": None}, {"contentType": "pdf"}])
async def test_fetch_original_from_graph_needs_the_detail_type_for_a_typed_card(monkeypatch, detail_type):
    """The listing says PDF, but the detail that holds the bytes names no usable type."""
    def handle(request):
        if request.url.path == "/me/messages/provider-id/attachments":
            return httpx.Response(200, json=GRAPH_LIST)
        if request.url.path == "/me/messages/provider-id/attachments/at-1":
            return httpx.Response(200, json={"id": "at-1", "name": "Abrechnung_2025.pdf", **detail_type,
                                             "contentBytes": base64.b64encode(PDF).decode()})
        return httpx.Response(404)
    client = httpx.AsyncClient
    monkeypatch.setattr(attachments.httpx, "AsyncClient", lambda **kwargs: client(transport=httpx.MockTransport(handle), base_url="https://graph.example.org"))
    monkeypatch.setattr(service, "load_credentials", AsyncMock(return_value={}))
    monkeypatch.setattr(service, "valid_access_token", AsyncMock(return_value="token"))
    account = MailAccount(provider="microsoft", auth_type="oauth2")
    with pytest.raises(attachments.AttachmentUnavailableError):
        await attachments.fetch_original(account, original(), index=0, name="Abrechnung_2025.pdf", size=len(PDF), content_type="application/pdf")
    # A card without a stored type has nothing to compare; the listing type still never stands in.
    untyped = await attachments.fetch_original(account, original(), index=0, name="Abrechnung_2025.pdf", size=len(PDF))
    assert (untyped.content_type, untyped.data) == (attachments.DEFAULT_CONTENT_TYPE, PDF)


@pytest.mark.anyio
async def test_fetch_original_from_gmail_needs_the_part_type_for_a_typed_card(monkeypatch):
    """A part without a MIME type must not pass as the default type a card happens to store."""
    full = {"payload": {"parts": [{"partId": "1", "filename": "Abrechnung_2025.pdf", "body": {"attachmentId": "att-1", "size": len(PDF)}}]}}
    def handle(request):
        if request.url.path == "/messages/provider-id/attachments/att-1":
            return httpx.Response(200, json={"size": len(PDF), "data": base64.urlsafe_b64encode(PDF).decode().rstrip("=")})
        return httpx.Response(200, json=full)
    client = httpx.AsyncClient
    monkeypatch.setattr(attachments.httpx, "AsyncClient", lambda **kwargs: client(transport=httpx.MockTransport(handle), base_url="https://gmail.example.org"))
    monkeypatch.setattr(service, "load_credentials", AsyncMock(return_value={}))
    monkeypatch.setattr(service, "valid_access_token", AsyncMock(return_value="token"))
    account = MailAccount(provider="google", auth_type="oauth2")
    message = original(attachments_json=json.dumps([{"name": "Abrechnung_2025.pdf", "size": len(PDF), "content_type": ""}]))
    with pytest.raises(attachments.AttachmentUnavailableError):
        await attachments.fetch_original(account, message, index=0, name="Abrechnung_2025.pdf", size=len(PDF),
                                         content_type=attachments.DEFAULT_CONTENT_TYPE)
    untyped = await attachments.fetch_original(account, message, index=0, name="Abrechnung_2025.pdf", size=len(PDF))
    assert (untyped.content_type, untyped.data) == (attachments.DEFAULT_CONTENT_TYPE, PDF)


@pytest.mark.anyio
@pytest.mark.parametrize("provider,base", [("google", "https://gmail.example.org"), ("microsoft", "https://graph.example.org")])
async def test_fetch_original_stops_reading_an_oversized_provider_answer(monkeypatch, provider, base):
    """The bound holds while the answer is read, not after the whole body is in memory."""
    served = []

    class Endless(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'{"contentBytes": "' if provider == "microsoft" else b'{"data": "'
            while True:
                served.append(1024)
                yield b"A" * 1024

    def handle(request):
        if request.url.path.endswith(("/attachments/at-1", "/attachments/att-1")):
            return httpx.Response(200, stream=Endless())
        return httpx.Response(200, json=GRAPH_LIST if provider == "microsoft" else GMAIL_FULL)
    client = httpx.AsyncClient(transport=httpx.MockTransport(handle), base_url=base)
    monkeypatch.setattr(attachments.httpx, "AsyncClient", lambda **kwargs: client)
    monkeypatch.setattr(attachments, "MAX_ENCODED_FETCH_BYTES", 8 * 1024)
    monkeypatch.setattr(service, "load_credentials", AsyncMock(return_value={}))
    monkeypatch.setattr(service, "valid_access_token", AsyncMock(return_value="token"))
    with pytest.raises(attachments.AttachmentUnavailableError):
        await attachments.fetch_original(MailAccount(provider=provider, auth_type="oauth2"), original(), index=0, name="Abrechnung_2025.pdf")
    assert sum(served) <= 16 * 1024


class FakeAttachmentIMAP:
    def __init__(self, raw: bytes, *, declared_size: int | None = None, truncate_to: int | None = None):
        self.raw = raw
        self.declared_size = declared_size if declared_size is not None else len(raw)
        self.truncate_to = truncate_to
        self.commands = []

    def login(self, *args):
        return "OK", []

    def select(self, *args, **kwargs):
        return "OK", [b"1"]

    def response(self, name):
        return name, [b"7"]

    def list(self, *args):
        return "OK", []

    def uid(self, command, *args):
        self.commands.append(command.lower())
        if any("RFC822.SIZE" in str(arg) for arg in args):
            return "OK", [f"42 (UID 42 RFC822.SIZE {self.declared_size})".encode()]
        payload = self.raw if self.truncate_to is None else self.raw[: self.truncate_to]
        window = re.search(r"<0\.(\d+)>", " ".join(str(arg) for arg in args))
        if window:
            payload = payload[: int(window.group(1))]
        return "OK", [(f"42 (UID 42 BODY[] {{{len(payload)}}}".encode(), payload), b")"]

    def read(self, size):
        raise AssertionError("this fake answers without imaplib's literal read")

    def logout(self):
        return "BYE", []


class LiteralImapServer:
    """A scripted IMAP server on a loopback socket, read by the real ``imaplib.IMAP4``.

    It reports ``declared_size`` as RFC822.SIZE and answers the body fetch with a literal that
    announces ``announced`` bytes, whatever window the client asked for. Only ``raw`` is really
    sent, so a client that trusts the announcement waits for bytes that never come.
    """

    def __init__(self, raw: bytes, *, declared_size: int, announced: int | None = None,
                 greeting: bytes = b"* OK fake IMAP4rev1 ready\r\n", capability: bytes = b"* CAPABILITY IMAP4rev1\r\n"):
        self.raw = raw
        self.declared_size = declared_size
        self.announced = announced
        self.greeting = greeting
        self.capability = capability
        self.commands = []
        self._socket = socket.socket()
        self._socket.bind(("127.0.0.1", 0))
        self._socket.listen(1)
        self.port = self._socket.getsockname()[1]
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        connection, _ = self._socket.accept()
        try:
            connection.sendall(self.greeting)
            for line in connection.makefile("rb"):
                tag, _, rest = line.rstrip(b"\r\n").partition(b" ")
                self.commands.append(rest.decode("ascii", "replace"))
                name = rest.split(b" ", 1)[0].upper()
                if name == b"CAPABILITY":
                    connection.sendall(self.capability)
                elif name == b"EXAMINE":
                    connection.sendall(b"* 1 EXISTS\r\n* OK [UIDVALIDITY 7] uidvalidity\r\n")
                elif name == b"LOGOUT":
                    connection.sendall(b"* BYE\r\n")
                elif b"RFC822.SIZE" in rest:
                    connection.sendall(b"* 1 FETCH (UID 42 RFC822.SIZE %d)\r\n" % self.declared_size)
                elif b"BODY.PEEK[]" in rest:
                    window = int(re.search(rb"<0\.(\d+)>", rest).group(1))
                    body = self.raw if self.announced is not None else self.raw[:window]
                    announced = self.announced if self.announced is not None else len(body)
                    connection.sendall(b"* 1 FETCH (UID 42 BODY[] {%d}\r\n" % announced + body + b")\r\n")
                connection.sendall(tag + b" OK done\r\n")
        except OSError:
            pass
        finally:
            with suppress(OSError):
                connection.close()

    def close(self):
        with suppress(OSError):
            self._socket.close()


class BudgetedPlainIMAP(transport.LiteralBudget, imaplib.IMAP4):
    """The literal budget of ``transport.open_imap`` on a plain loopback connection."""


@pytest.fixture
def literal_imap(monkeypatch):
    """Hand the fetch a real ``imaplib.IMAP4`` connected to a scripted server; record literal reads."""
    servers = []
    literal_reads = []
    real_read = imaplib.IMAP4.read

    def read(self, size):
        literal_reads.append(size)
        return real_read(self, size)

    def start(raw, **kwargs):
        server = LiteralImapServer(raw, **kwargs)
        servers.append(server)
        monkeypatch.setattr(imaplib.IMAP4, "read", read)
        _imap_patches(monkeypatch, None)
        monkeypatch.setattr(transport, "open_imap", lambda host, port, *, literal_budget: BudgetedPlainIMAP(
            "127.0.0.1", server.port, timeout=5, literal_budget=literal_budget))
        return server, literal_reads

    yield start
    for server in servers:
        server.close()


def _imap_raw(*, unnamed_first: bool = False) -> bytes:
    from email.message import EmailMessage
    message = EmailMessage()
    message["Subject"] = "Original"
    message["From"] = "info@hv-kurz.example"
    message["To"] = "mira@example.org"
    message.set_content("Hallo")
    if unnamed_first:
        # An attachment part without a file name: the sync counts it, so it holds index 0.
        message.make_mixed()
        part = EmailMessage()
        part.set_content(b"raw-bytes", maintype="application", subtype="octet-stream", disposition="attachment")
        message.attach(part)
    message.add_attachment(PDF, maintype="application", subtype="pdf", filename="Abrechnung_2025.pdf")
    message.add_attachment(PNG, maintype="image", subtype="png", filename="Foto.png")
    return message.as_bytes()


def _imap_patches(monkeypatch, connection):
    monkeypatch.setattr(transport, "open_imap", Mock(return_value=connection))
    monkeypatch.setattr(transport, "check_mail_host", AsyncMock())
    monkeypatch.setattr(service, "load_credentials", AsyncMock(return_value={"imap_host": "imap.example.org", "imap_port": 993}))
    monkeypatch.setattr(service, "imap_password", AsyncMock(return_value="password"))


@pytest.mark.anyio
async def test_fetch_original_from_imap(monkeypatch):
    _imap_patches(monkeypatch, FakeAttachmentIMAP(_imap_raw()))
    message = original(folder="INBOX", provider_uid="42", imap_uidvalidity=None)
    found = await attachments.fetch_original(MailAccount(provider="imap", auth_type="imap_password", email_address="mira@example.org"), message, index=1, name="Foto.png")
    assert (found.name, found.content_type, found.data) == ("Foto.png", "image/png", PNG)


@pytest.mark.anyio
async def test_fetch_original_from_imap_counts_unnamed_parts(monkeypatch):
    """A part with disposition attachment but no file name occupies an index, like in the sync."""
    _imap_patches(monkeypatch, FakeAttachmentIMAP(_imap_raw(unnamed_first=True)))
    message = original(folder="INBOX", provider_uid="42", imap_uidvalidity=None, attachments_json=json.dumps([
        {"name": "", "size": 9, "content_type": "application/octet-stream"},
        {"name": "Abrechnung_2025.pdf", "size": len(PDF), "content_type": "application/pdf"},
        {"name": "Foto.png", "size": len(PNG), "content_type": "image/png"},
    ]))
    found = await attachments.fetch_original(MailAccount(provider="imap", auth_type="imap_password", email_address="mira@example.org"), message, index=2, name="Foto.png")
    assert (found.name, found.data) == ("Foto.png", PNG)
    unnamed = await attachments.fetch_original(MailAccount(provider="imap", auth_type="imap_password", email_address="mira@example.org"), message, index=0, name="attachment")
    assert (unnamed.name, unnamed.data) == ("attachment", b"raw-bytes")


@pytest.mark.anyio
async def test_fetch_original_from_imap_never_returns_a_partial_file(monkeypatch):
    """A raw body shorter than the declared size fails instead of decoding a truncated part."""
    raw = _imap_raw()
    _imap_patches(monkeypatch, FakeAttachmentIMAP(raw, truncate_to=len(raw) - 10))
    message = original(folder="INBOX", provider_uid="42", imap_uidvalidity=None)
    with pytest.raises(attachments.AttachmentUnavailableError):
        await attachments.fetch_original(MailAccount(provider="imap", auth_type="imap_password", email_address="mira@example.org"), message, index=0, name="Abrechnung_2025.pdf")


@pytest.mark.anyio
async def test_fetch_original_from_imap_refuses_an_understated_size(monkeypatch):
    """RFC822.SIZE below the real length must not let a cut message pass the equality check."""
    raw = _imap_raw()
    _imap_patches(monkeypatch, FakeAttachmentIMAP(raw, declared_size=len(raw) - 10))
    message = original(folder="INBOX", provider_uid="42", imap_uidvalidity=None)
    with pytest.raises(attachments.AttachmentUnavailableError):
        await attachments.fetch_original(MailAccount(provider="imap", auth_type="imap_password", email_address="mira@example.org"), message, index=0, name="Abrechnung_2025.pdf")


@pytest.mark.anyio
async def test_fetch_original_from_imap_checks_the_card_size_and_type(monkeypatch):
    _imap_patches(monkeypatch, FakeAttachmentIMAP(_imap_raw()))
    message = original(folder="INBOX", provider_uid="42", imap_uidvalidity=None)
    account = MailAccount(provider="imap", auth_type="imap_password", email_address="mira@example.org")
    ok = await attachments.fetch_original(account, message, index=1, name="Foto.png", size=len(PNG), content_type="image/png")
    assert ok.data == PNG
    with pytest.raises(attachments.AttachmentUnavailableError):
        await attachments.fetch_original(account, message, index=1, name="Foto.png", size=len(PNG) + 1, content_type="image/png")
    with pytest.raises(attachments.AttachmentUnavailableError):
        await attachments.fetch_original(account, message, index=1, name="Foto.png", size=len(PNG), content_type="application/pdf")


@pytest.mark.anyio
async def test_fetch_original_from_imap_refuses_an_oversized_message(monkeypatch):
    raw = _imap_raw()
    _imap_patches(monkeypatch, FakeAttachmentIMAP(raw, declared_size=attachments.MAX_FETCH_BYTES + 1))
    message = original(folder="INBOX", provider_uid="42", imap_uidvalidity=None)
    with pytest.raises(attachments.AttachmentUnavailableError):
        await attachments.fetch_original(MailAccount(provider="imap", auth_type="imap_password", email_address="mira@example.org"), message, index=0, name="Abrechnung_2025.pdf")


@pytest.mark.anyio
async def test_fetch_original_from_imap_through_the_real_imaplib(literal_imap):
    """The literal budget leaves an honest server's answer alone."""
    raw = _imap_raw()
    server, literal_reads = literal_imap(raw, declared_size=len(raw))
    message = original(folder="INBOX", provider_uid="42", imap_uidvalidity=None)
    found = await attachments.fetch_original(MailAccount(provider="imap", auth_type="imap_password", email_address="mira@example.org"),
                                             message, index=1, name="Foto.png", size=len(PNG), content_type="image/png")
    assert (found.content_type, found.data) == ("image/png", PNG)
    assert literal_reads == [len(raw)]
    assert server.commands[-1] == "LOGOUT"


@pytest.mark.anyio
@pytest.mark.parametrize("understated,announced", [
    (True, None),  # RFC822.SIZE says 10 bytes, the literal announces the whole message
    (False, attachments.MAX_FETCH_BYTES * 4),  # an honest size, then a literal far beyond the fetch bound
])
async def test_fetch_original_from_imap_refuses_an_oversized_literal_before_reading_it(literal_imap, understated, announced):
    """A server that ignores the requested window must not get its literal read first and checked after."""
    raw = _imap_raw()
    server, literal_reads = literal_imap(raw, declared_size=10 if understated else len(raw),
                                         announced=len(raw) if announced is None else announced)
    message = original(folder="INBOX", provider_uid="42", imap_uidvalidity=None)
    with pytest.raises(attachments.AttachmentUnavailableError):
        await attachments.fetch_original(MailAccount(provider="imap", auth_type="imap_password", email_address="mira@example.org"),
                                         message, index=0, name="Abrechnung_2025.pdf")
    assert literal_reads == []
    # The connection is dropped: a LOGOUT would have to read through the refused literal.
    assert "LOGOUT" not in server.commands


@pytest.mark.anyio
@pytest.mark.parametrize("script", [
    {"greeting": b"* OK {%d}\r\n" % (attachments.MAX_FETCH_BYTES * 4)},
    {"capability": b"* CAPABILITY {%d}\r\n" % (attachments.MAX_FETCH_BYTES * 4)},
])
async def test_fetch_original_from_imap_bounds_literals_before_login(literal_imap, script):
    """The budget is in place while the connection opens: greeting and CAPABILITY literals count."""
    raw = _imap_raw()
    server, literal_reads = literal_imap(raw, declared_size=len(raw), **script)
    message = original(folder="INBOX", provider_uid="42", imap_uidvalidity=None)
    with pytest.raises(attachments.AttachmentUnavailableError):
        await attachments.fetch_original(MailAccount(provider="imap", auth_type="imap_password", email_address="mira@example.org"),
                                         message, index=0, name="Abrechnung_2025.pdf")
    assert literal_reads == []
    assert not any(command.startswith("LOGIN") for command in server.commands)


def test_open_imap_installs_the_literal_budget_before_connecting(monkeypatch):
    seen = []
    monkeypatch.setattr(imaplib.IMAP4_SSL, "__init__", lambda self, *args, **kwargs: seen.append(self.literal_budget))
    connection = transport.open_imap("imap.example.org", 993, literal_budget=7)
    assert seen == [7] and isinstance(connection, transport.LiteralBudget)


@pytest.mark.anyio
@pytest.mark.parametrize("provider,base", [("google", "https://gmail.example.org"), ("microsoft", "https://graph.example.org")])
async def test_fetch_original_never_inflates_a_compressed_answer_beyond_the_bound(monkeypatch, provider, base):
    """A small compressed body that inflates far beyond the bound is refused, not expanded first."""
    import gzip
    import zlib
    bomb = gzip.compress(b'{"data": "' + b"A" * (4 * 1024 * 1024) + b'"}')
    assert len(bomb) < 8 * 1024
    inflated = []
    real = zlib.decompressobj

    class Inflater:
        def __init__(self, **kwargs):
            self._inner = real(**kwargs)

        def decompress(self, data, max_length=0):
            out = self._inner.decompress(data, max_length)
            inflated.append(len(out))
            return out

    monkeypatch.setattr(attachments.zlib, "decompressobj", Inflater)

    def handle(request):
        assert request.headers["accept-encoding"] == "identity"
        if request.url.path.endswith(("/attachments/at-1", "/attachments/att-1")):
            return httpx.Response(200, stream=httpx.ByteStream(bomb), headers={"Content-Encoding": "gzip"})
        return httpx.Response(200, json=GRAPH_LIST if provider == "microsoft" else GMAIL_FULL)
    client = httpx.AsyncClient(transport=httpx.MockTransport(handle), base_url=base)
    monkeypatch.setattr(attachments.httpx, "AsyncClient", lambda **kwargs: client)
    monkeypatch.setattr(attachments, "MAX_ENCODED_FETCH_BYTES", 8 * 1024)
    monkeypatch.setattr(service, "load_credentials", AsyncMock(return_value={}))
    monkeypatch.setattr(service, "valid_access_token", AsyncMock(return_value="token"))
    with pytest.raises(attachments.AttachmentUnavailableError):
        await attachments.fetch_original(MailAccount(provider=provider, auth_type="oauth2"), original(), index=0, name="Abrechnung_2025.pdf")
    assert inflated and sum(inflated) <= 8 * 1024 + 1


@pytest.mark.anyio
async def test_fetch_original_reads_a_compressed_answer_within_the_bound(monkeypatch):
    """A server that compresses although asked not to still serves the file."""
    import gzip

    def handle(request):
        if request.url.path == "/messages/provider-id/attachments/att-1":
            body = json.dumps({"size": len(PDF), "data": base64.urlsafe_b64encode(PDF).decode().rstrip("=")}).encode()
            return httpx.Response(200, stream=httpx.ByteStream(gzip.compress(body)), headers={"Content-Encoding": "gzip"})
        if request.url.path == "/messages/provider-id":
            return httpx.Response(200, stream=httpx.ByteStream(b"{}"), headers={"Content-Encoding": "br"})
        return httpx.Response(404)
    client = httpx.AsyncClient
    monkeypatch.setattr(attachments.httpx, "AsyncClient", lambda **kwargs: client(transport=httpx.MockTransport(handle), base_url="https://gmail.example.org"))
    async with client(transport=httpx.MockTransport(handle), base_url="https://gmail.example.org") as direct:
        detail = await attachments._get_json(direct, "/messages/provider-id/attachments/att-1", headers={}, limit=1024)
        assert attachments._decode(detail["data"]) == PDF
        # An encoding that cannot be inflated under the bound is refused.
        with pytest.raises(attachments.AttachmentUnavailableError):
            await attachments._get_json(direct, "/messages/provider-id", headers={}, limit=1024)


def _gzip_without_trailer(body):
    import gzip
    return gzip.compress(body)[:-8]


def _gzip_with_a_second_member(body):
    import gzip
    return gzip.compress(body) + gzip.compress(b" ")


def _gzip_with_trailing_bytes(body):
    import gzip
    return gzip.compress(body) + b"\x00"


def _zlib_without_trailer(body):
    import zlib
    return zlib.compress(body)[:-4]


@pytest.mark.anyio
@pytest.mark.parametrize("damage", [_gzip_without_trailer, _gzip_with_a_second_member, _gzip_with_trailing_bytes, _zlib_without_trailer])
@pytest.mark.parametrize("chunked", [False, True])
async def test_compressed_answer_must_be_exactly_one_complete_stream(damage, chunked):
    """A body that ends before its trailer, or goes on after it, is refused instead of cut short."""
    import gzip
    body = json.dumps({"data": base64.urlsafe_b64encode(PDF).decode().rstrip("=")}).encode()
    wire = damage(body)
    # The damaged stream still inflates to the whole JSON, so only the stream check can refuse it.
    import zlib
    assert zlib.decompressobj(wbits=47).decompress(wire) == body

    class Chunks(httpx.AsyncByteStream):
        def __init__(self, data):
            self.data = data

        async def __aiter__(self):
            step = 5 if chunked else len(self.data)
            for start in range(0, len(self.data), step):
                yield self.data[start:start + step]

    def handle(request):
        encoding = "deflate" if damage is _zlib_without_trailer else "gzip"
        return httpx.Response(200, stream=Chunks(gzip.compress(body) if request.url.path == "/whole" else wire), headers={"Content-Encoding": encoding})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle), base_url="https://gmail.example.org") as client:
        if damage is not _zlib_without_trailer:
            assert await attachments._get_json(client, "/whole", headers={}, limit=1024) == json.loads(body)
        with pytest.raises(attachments.AttachmentUnavailableError):
            await attachments._get_json(client, "/damaged", headers={}, limit=1024)


@pytest.mark.anyio
async def test_fetch_original_from_connector_is_unsupported():
    with pytest.raises(attachments.AttachmentsUnsupportedError):
        await attachments.fetch_original(MailAccount(provider="gmail", auth_type=connectors.CONNECTOR), original(), index=0, name="Abrechnung_2025.pdf")


def test_draft_attachments_of_original_lists_name_size_type_in_order():
    entries = attachments.draft_attachments_of_original(original())
    assert entries == [
        {"id": "original-0", "index": 0, "name": "Abrechnung_2025.pdf", "size": len(PDF), "content_type": "application/pdf"},
        {"id": "original-1", "index": 1, "name": "Foto.png", "size": len(PNG), "content_type": "image/png"},
    ]


def test_sanitize_name_strips_paths_and_controls():
    assert attachments.sanitize_name("../../etc/passwd") == "passwd"
    assert attachments.sanitize_name("a\r\nb.txt") == "ab.txt"
    assert attachments.sanitize_name("") == "attachment"
    assert attachments.sanitize_name(None) == "attachment"


# --- proposal confirm flow ----------------------------------------------------


@pytest.fixture
async def store(fake_store, monkeypatch):
    rows = {}

    async def add(**kwargs):
        row = ChatMessage(**kwargs)
        rows[row.id] = row
        return row

    async def get(id):
        return rows.get(id)

    async def claim(id, **targets):
        row = rows.get(id)
        if row and row.proposal_status == "pending":
            row.proposal_status = "running"
            return row
        return None

    async def cancel(id):
        row = rows.get(id)
        if row and row.proposal_status == "pending":
            row.proposal_status = "cancelled"
            return row
        return None

    async def cancel_open(conversation_id):
        for row in rows.values():
            if row.conversation_id == conversation_id and row.proposal_status == "pending":
                row.proposal_status = "cancelled"
                # Mirrors the accessor: a cancelled card releases its uploads in the same transaction.
                for key in [key for key, upload in fake_store.draft_attachments.items() if upload.proposal_id == row.id]:
                    del fake_store.draft_attachments[key]

    async def update(id, **kwargs):
        for key, value in kwargs.items():
            setattr(rows[id], key, value)
        return rows[id]

    for name, fn in [("add_message", add), ("get_message", get), ("claim_proposal", claim), ("cancel_proposal", cancel), ("cancel_open_proposals", cancel_open), ("set_proposal", update)]:
        monkeypatch.setattr(proposals.message_access, name, fn)
    fake_store.rows = rows
    account = await fake_store.create_account(provider="google", auth_type="oauth2", email_address="mira@example.org")
    return account


def forward_draft(account, **overrides):
    attachments_list = overrides.pop("attachments", None)
    if attachments_list is None:
        attachments_list = [proposals.DraftAttachment(id=entry["id"], name=entry["name"], size=entry["size"],
                                                       content_type=entry["content_type"], source="original", selected=True, index=entry["index"])
                            for entry in attachments.draft_attachments_of_original(original())]
    return proposals.Proposal(kind="send", reason="Weiterleitung", items=[], irreversible=True, draft=proposals.SendDraft(
        account_id=account.id, mode="forward", to=["toni@example.org"], cc=[], subject="Nebenkostenabrechnung 2025",
        body=" siehe unten", quote="Zitat", reply_to_message_id="orig", attachments=attachments_list, **overrides))


@pytest.fixture
def original_message(fake_store):
    message = original(id="orig")
    fake_store.messages["orig"] = message
    return message


@pytest.mark.anyio
async def test_confirmed_forward_sends_only_selected_originals(store, fake_store, original_message, monkeypatch):
    fetch = AsyncMock(side_effect=lambda account, message, *, index, name, draft_id, **_: resolved(name=name, data=PDF if index == 0 else PNG,
                                                                                    content_type="application/pdf" if index == 0 else "image/png"))
    monkeypatch.setattr(proposals.attachments_module, "fetch_original", fetch)
    sent = AsyncMock(return_value={"status": "sent"})
    monkeypatch.setattr(proposals.send, "send_message", sent)
    row = await proposals.create_proposal("chat", forward_draft(store))
    result = await proposals.confirm(row.id, selected_ids=[], attachment_ids=["original-0"])
    assert proposals.proposal_view(result).result.done == 1
    assert fetch.await_count == 1 and fetch.await_args.kwargs["index"] == 0
    sent.assert_awaited_once()
    assert [a.name for a in sent.call_args.kwargs["attachments"]] == ["Abrechnung_2025.pdf"]
    assert sent.call_args.kwargs["forward_of"].id == "orig"


@pytest.mark.anyio
async def test_card_ends_as_sent_when_the_stop_arrives_while_the_answer_body_is_read(store, fake_store, original_message, monkeypatch):
    """Gmail accepted the mail, then the request was stopped: the card records the send, not an unknown outcome."""
    body = _stalled_answer(monkeypatch, "google")
    monkeypatch.setattr(service, "load_credentials", AsyncMock(return_value={}))
    row = await proposals.create_proposal("chat", forward_draft(store))
    task = asyncio.ensure_future(proposals.confirm(row.id, selected_ids=[], attachment_ids=[]))
    await body.started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    ended = fake_store.rows[row.id]
    result = proposals.proposal_view(ended).result
    assert (ended.proposal_status, result.done, result.failed) == ("done", 1, [])


@pytest.mark.parametrize("provider", ["microsoft", "google", "inline"])
@pytest.mark.parametrize("missing", [False, True])
async def test_confirm_binds_duplicate_names_to_the_original_provider_id(store, original_message, monkeypatch, provider, missing):
    store.provider = "google" if provider == "inline" else provider
    files = {"first": b"one", "second": b"two"}
    if provider == "microsoft":
        items = [{"id": key, "name": "same.txt", "size": 3} for key in files]
        parsed = sync_graph.parse_message({"id": "provider-id", "attachments": items}, folder="INBOX", max_body_chars=100)
    else:
        items = [{"filename": "same.txt", "body": {"size": 3, "attachmentId": key}} for key in files]
        if provider == "inline":
            items = [{"partId": key, "filename": "same.txt", "body": {"size": 3, "data": base64.urlsafe_b64encode(value).decode()}}
                     for key, value in files.items()]
        parsed = sync_gmail.parse_message({"id": "provider-id", "payload": {"parts": items}}, max_body_chars=100)
    original_message.attachments_json = parsed["attachments_json"]
    entries = [proposals.DraftAttachment(source="original", **entry)
               for entry in attachments.draft_attachments_of_original(original_message)]
    row = await proposals.create_proposal("chat", forward_draft(store, attachments=entries))
    live = items[1:] if missing else items[::-1]
    # Even a refreshed index must not change what the pending card identified.
    original_message.attachments_json = json.dumps(json.loads(original_message.attachments_json)[::-1])

    def handle(request):
        if request.url.path.endswith("/attachments"):
            return httpx.Response(200, json={"value": live})
        if request.url.path.endswith("/provider-id"):
            return httpx.Response(200, json={"payload": {"parts": live}})
        key = request.url.path.split("/")[-1]
        encoded = base64.b64encode(files[key]).decode()
        return httpx.Response(200, json={"id": key, "contentBytes": encoded, "data": encoded})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handle), base_url="https://mail.example.org")
    monkeypatch.setattr(attachments.httpx, "AsyncClient", lambda **kwargs: client)
    monkeypatch.setattr(service, "load_credentials", AsyncMock(return_value={}))
    monkeypatch.setattr(service, "valid_access_token", AsyncMock(return_value="test-only"))
    sent = AsyncMock()
    monkeypatch.setattr(send, "send_message", sent)
    result = await proposals.confirm(row.id, selected_ids=[], attachment_ids=[entries[0].id])
    if missing:
        sent.assert_not_awaited()
        assert proposals.proposal_view(result).result.failed[0].code == "attachment_unavailable"
    else:
        assert proposals.proposal_view(result).result.done == 1
        assert [file.data for file in sent.await_args.kwargs["attachments"]] == [b"one"]


async def test_legacy_card_never_substitutes_a_surviving_duplicate(store, original_message, monkeypatch):
    metadata = {"name": "same.txt", "size": 3}
    original_message.attachments_json = json.dumps([metadata, metadata])
    entries = [proposals.DraftAttachment(source="original", **entry)
               for entry in attachments.draft_attachments_of_original(original_message)]
    row = await proposals.create_proposal("chat", forward_draft(store, attachments=entries))
    original_message.attachments_json = json.dumps([metadata])
    load = AsyncMock(side_effect=AssertionError("ambiguous legacy card must fail before retrieval"))
    monkeypatch.setattr(service, "load_credentials", load)
    sent = AsyncMock()
    monkeypatch.setattr(send, "send_message", sent)
    result = await proposals.confirm(row.id, selected_ids=[], attachment_ids=[entries[0].id])
    assert proposals.proposal_view(result).result.failed[0].code == "attachment_unavailable"
    load.assert_not_awaited()
    sent.assert_not_awaited()


@pytest.mark.anyio
async def test_forward_fetch_failure_fails_before_dispatch(store, fake_store, original_message, monkeypatch):
    async def gone(account, message, *, index, name, draft_id, **_):
        raise attachments.AttachmentUnavailableError()
    monkeypatch.setattr(proposals.attachments_module, "fetch_original", gone)
    sent = AsyncMock(return_value={"status": "sent"})
    monkeypatch.setattr(proposals.send, "send_message", sent)
    row = await proposals.create_proposal("chat", forward_draft(store))
    result = await proposals.confirm(row.id, selected_ids=[], attachment_ids=["original-0", "original-1"])
    assert proposals.proposal_view(result).result.done == 0
    assert [f.code for f in proposals.proposal_view(result).result.failed] == ["attachment_unavailable"]
    sent.assert_not_awaited()


@pytest.mark.anyio
async def test_seed_account_never_fetches_or_sends(store, fake_store, original_message, monkeypatch):
    seed = await fake_store.create_account(provider="google", auth_type="oauth2", email_address="seed@example.org")
    old_id = seed.id
    seed.id = seed_id("account", "privat")
    fake_store.accounts[seed.id] = fake_store.accounts.pop(old_id)
    fetch = AsyncMock()
    monkeypatch.setattr(proposals.attachments_module, "fetch_original", fetch)
    sent = AsyncMock()
    monkeypatch.setattr(proposals.send, "send_message", sent)
    row = await proposals.create_proposal("chat", forward_draft(seed))
    result = await proposals.confirm(row.id, selected_ids=[], attachment_ids=["original-0"])
    assert [f.code for f in proposals.proposal_view(result).result.failed] == ["send_failed"]
    fetch.assert_not_awaited()
    sent.assert_not_awaited()


@pytest.mark.anyio
async def test_uploaded_file_is_sent_and_released_on_confirm(store, fake_store, original_message, monkeypatch):
    from db.accessors import mail_draft_attachment as draft_attachment
    sent = AsyncMock(return_value={"status": "sent"})
    monkeypatch.setattr(proposals.send, "send_message", sent)
    card = await proposals.create_proposal("chat", forward_draft(store, attachments=[]))
    row = await draft_attachment.add(proposal_id=card.id, name="Notiz.txt", content_type="text/plain", content=b"hallo")
    fake_store.rows[card.id].proposal_json = forward_draft(store, attachments=[proposals.DraftAttachment(
        id=f"upload-{row.id}", name="Notiz.txt", size=5, content_type="text/plain", source="uploaded", selected=True, upload_id=row.id)]).model_dump_json(context={"storage": True})
    result = await proposals.confirm(card.id, selected_ids=[], attachment_ids=[f"upload-{row.id}"])
    assert proposals.proposal_view(result).result.done == 1
    assert [(a.name, a.data) for a in sent.call_args.kwargs["attachments"]] == [("Notiz.txt", b"hallo")]
    assert fake_store.draft_attachments == {}


@pytest.mark.anyio
async def test_cancel_releases_uploaded_files(store, fake_store):
    from db.accessors import mail_draft_attachment as draft_attachment
    card = await proposals.create_proposal("chat", forward_draft(store, attachments=[]))
    row = await draft_attachment.add(proposal_id=card.id, name="Notiz.txt", content_type="text/plain", content=b"hallo")
    fake_store.rows[card.id].proposal_json = forward_draft(store, attachments=[proposals.DraftAttachment(
        id=f"upload-{row.id}", name="Notiz.txt", size=5, content_type="text/plain", source="uploaded", selected=True, upload_id=row.id)]).model_dump_json(context={"storage": True})
    await proposals.cancel(card.id)
    assert fake_store.draft_attachments == {}


@pytest.mark.anyio
async def test_confirm_rejects_unknown_attachment_ids(store, original_message, monkeypatch):
    monkeypatch.setattr(proposals.send, "send_message", AsyncMock())
    row = await proposals.create_proposal("chat", forward_draft(store))
    with pytest.raises(proposals.ProposalSelectionError):
        await proposals.confirm(row.id, selected_ids=[], attachment_ids=["nope"])


# --- upload route -------------------------------------------------------------


@pytest.fixture
def client(store, fake_store, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from api.routers.api.v1.chat.proposals import router
    app = FastAPI()
    app.include_router(router, prefix="/proposals")
    return TestClient(app)


class _FakeTransaction:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass


class _FakeSession:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass

    def begin(self):
        return _FakeTransaction()


def pending_card(store, fake_store, monkeypatch, supported=True, claimable=True):
    """A pending send card whose upload route runs through ``proposals.add_uploads``' transaction."""
    card = ChatMessage(conversation_id="chat", role="proposal", content="", proposal_status="pending",
                       proposal_json=forward_draft(store, attachments_supported=supported).model_dump_json(context={"storage": True}))
    async def pending_in_session(session, proposal_id):
        return card if card.proposal_status == "pending" else None
    async def set_proposal_in_session(session, id, *, proposal_json, proposal_status, expected_statuses=None):
        if not claimable or (expected_statuses is not None and card.proposal_status not in expected_statuses):
            return None
        card.proposal_json = proposal_json
        card.proposal_status = proposal_status
        return card
    monkeypatch.setattr(proposals, "get_session_maker", lambda: lambda: _FakeSession())
    monkeypatch.setattr(proposals.message_access, "pending_send_card_in_session", pending_in_session)
    monkeypatch.setattr(proposals.message_access, "set_proposal_in_session", set_proposal_in_session)
    return card


def test_upload_stores_the_file_on_the_pending_card(client, store, fake_store, monkeypatch):
    card = pending_card(store, fake_store, monkeypatch)
    response = client.post(f"/proposals/{card.id}/attachments", files=[("files", ("Notiz.txt", b"hallo", "text/plain"))])
    assert response.status_code == 200, response.text
    draft = response.json()["proposal"]["draft"]
    uploaded = [a for a in draft["attachments"] if a["source"] == "uploaded"]
    assert [(a["name"], a["size"], a["content_type"], a["selected"]) for a in uploaded] == [("Notiz.txt", 5, "text/plain", True)]
    assert fake_store.draft_attachments


def test_upload_over_the_size_limit_is_refused(client, store, fake_store, monkeypatch):
    monkeypatch.setattr(attachments.mail_env, "mail_attachment_max_bytes", 4)
    card = pending_card(store, fake_store, monkeypatch)
    response = client.post(f"/proposals/{card.id}/attachments", files=[("files", ("gross.bin", b"12345", "application/octet-stream"))])
    assert response.status_code == 413 and response.json()["detail"]["code"] == "attachment_too_large"
    assert not fake_store.draft_attachments


def test_upload_over_the_count_limit_is_refused(client, store, fake_store, monkeypatch):
    monkeypatch.setattr(attachments.mail_env, "mail_attachment_max_count", 1)
    card = pending_card(store, fake_store, monkeypatch)
    response = client.post(f"/proposals/{card.id}/attachments", files=[("files", ("a.txt", b"1", "text/plain")), ("files", ("b.txt", b"2", "text/plain"))])
    assert response.status_code == 422 and response.json()["detail"]["code"] == "attachment_limit"
    assert not fake_store.draft_attachments


def test_upload_on_an_account_without_attachment_support_is_refused(client, store, fake_store, monkeypatch):
    card = pending_card(store, fake_store, monkeypatch, supported=False)
    response = client.post(f"/proposals/{card.id}/attachments", files=[("files", ("a.txt", b"1", "text/plain"))])
    assert response.status_code == 409 and response.json()["detail"]["code"] == "attachment_unsupported"


@pytest.mark.anyio
async def test_upload_on_a_cancelled_card_is_refused(client, store, fake_store, monkeypatch):
    card = pending_card(store, fake_store, monkeypatch)
    card.proposal_status = "cancelled"
    response = client.post(f"/proposals/{card.id}/attachments", files=[("files", ("a.txt", b"1", "text/plain"))])
    assert response.status_code == 409 and response.json()["detail"]["code"] == "proposal_not_pending"
    assert not fake_store.draft_attachments


def test_upload_on_a_non_send_card_is_refused(client, store, fake_store, monkeypatch):
    card = ChatMessage(conversation_id="chat", role="proposal", content="", proposal_status="pending",
                       proposal_json=proposals.Proposal(kind="archive", reason="", items=[proposals.ProposalItem(id="1", kind="mail", title="M", subtitle="")]).model_dump_json())
    async def pending_in_session(session, proposal_id):
        return card
    async def set_proposal_in_session(session, id, *, proposal_json, proposal_status, expected_statuses=None):
        return card
    monkeypatch.setattr(proposals, "get_session_maker", lambda: lambda: _FakeSession())
    monkeypatch.setattr(proposals.message_access, "pending_send_card_in_session", pending_in_session)
    monkeypatch.setattr(proposals.message_access, "set_proposal_in_session", set_proposal_in_session)
    response = client.post(f"/proposals/{card.id}/attachments", files=[("files", ("a.txt", b"1", "text/plain"))])
    assert response.status_code == 409 and response.json()["detail"]["code"] == "proposal_not_pending"
    assert not fake_store.draft_attachments


@pytest.mark.anyio
async def test_upload_over_the_cumulative_limit_is_refused_and_stores_nothing(client, store, fake_store, monkeypatch):
    from db.accessors import mail_draft_attachment as draft_attachment
    monkeypatch.setattr(attachments.mail_env, "mail_attachment_max_total_bytes", 8)
    card = pending_card(store, fake_store, monkeypatch)
    await draft_attachment.add(proposal_id=card.id, name="Alt.txt", content_type="text/plain", content=b"1234567")
    before = dict(fake_store.draft_attachments)
    response = client.post(f"/proposals/{card.id}/attachments", files=[("files", ("neu.txt", b"12", "text/plain"))])
    assert response.status_code == 413 and response.json()["detail"]["code"] == "attachment_too_large"
    assert fake_store.draft_attachments == before


@pytest.mark.anyio
async def test_upload_count_limit_counts_the_cards_existing_uploads(client, store, fake_store, monkeypatch):
    monkeypatch.setattr(attachments.mail_env, "mail_attachment_max_count", 1)
    uploaded = proposals.DraftAttachment(id="upload-old", name="Alt.txt", size=3, content_type="text/plain", source="uploaded", selected=True, upload_id="old")
    card = pending_card(store, fake_store, monkeypatch)
    card.proposal_json = forward_draft(store, attachments=[uploaded]).model_dump_json(context={"storage": True})
    response = client.post(f"/proposals/{card.id}/attachments", files=[("files", ("neu.txt", b"1", "text/plain"))])
    assert response.status_code == 422 and response.json()["detail"]["code"] == "attachment_limit"
    assert not fake_store.draft_attachments


@pytest.mark.anyio
async def test_upload_reports_a_conflict_if_the_card_update_loses_its_claim(client, store, fake_store, monkeypatch):
    card = pending_card(store, fake_store, monkeypatch, claimable=False)
    response = client.post(f"/proposals/{card.id}/attachments", files=[("files", ("neu.txt", b"1", "text/plain"))])
    assert response.status_code == 409 and response.json()["detail"]["code"] == "proposal_not_pending"


@pytest.mark.anyio
async def test_replacement_proposal_releases_the_old_cards_uploads(store, fake_store, original_message, monkeypatch):
    from db.accessors import mail_draft_attachment as draft_attachment
    card = await proposals.create_proposal("chat", forward_draft(store, attachments=[]))
    await draft_attachment.add(proposal_id=card.id, name="Notiz.txt", content_type="text/plain", content=b"hallo")
    assert fake_store.draft_attachments
    await proposals.create_proposal("chat", forward_draft(store, attachments=[]))
    assert fake_store.draft_attachments == {}
