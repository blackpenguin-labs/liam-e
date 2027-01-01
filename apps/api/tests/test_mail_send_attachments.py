"""Attachments on confirmed sends: MIME assembly per transport and forward fetch with fake providers."""

import asyncio
import base64
import json
from datetime import datetime, timezone
from email import message_from_bytes
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from db.models.chat_message import ChatMessage
from db.models.mail_account import MailAccount
from db.models.mail_message import MailMessage

from api.mail import attachments, connectors, proposals, send, service, sync_gmail, sync_graph, transport
from api.mail.seed_ids import seed_id

pytestmark = pytest.mark.anyio

PDF = b"%PDF-1.4 fake invoice bytes"
PNG = b"\x89PNG\r\n\x1a\n fake image bytes"


def original(**fields):
    message = MailMessage(
        account_id="a", provider_uid="provider-id", html_status="absent", subject="Nebenkostenabrechnung 2025",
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


async def test_smtp_message_carries_attachments_with_name_type_and_content():
    message = await send._message(MailAccount(email_address="mira@example.org"), to=["toni@example.org"], cc=[], subject="Hallo", body="Text", reply_to=None,
                            attachments=[resolved(), resolved(name="Foto.png", content_type="image/png", data=PNG)])
    assert message.get_content_type() == "multipart/mixed"
    attached = [part for part in message.walk() if part.get_filename()]
    assert [part.get_filename() for part in attached] == ["Abrechnung_2025.pdf", "Foto.png"]
    assert attached[0].get_content_type() == "application/pdf"
    assert attached[1].get_content_type() == "image/png"
    assert attached[0].get_payload(decode=True) == PDF
    assert attached[1].get_payload(decode=True) == PNG
    assert message.get_body(preferencelist=("plain",)).get_content() == "Text\n"


async def test_smtp_message_without_attachments_stays_plain_text():
    message = await send._message(MailAccount(email_address="mira@example.org"), to=["toni@example.org"], cc=[], subject="Hallo", body="Text", reply_to=None)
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
        return httpx.Response(200 if provider == "google" else 202, stream=body, headers=headers)
    client = httpx.AsyncClient(transport=httpx.MockTransport(handle), base_url="https://mail.example.org")
    monkeypatch.setattr(send.httpx, "AsyncClient", lambda **kwargs: client)
    monkeypatch.setattr(service, "valid_access_token", AsyncMock(return_value="token"))
    result = await send.send_message(MailAccount(provider=provider, email_address="mira@example.org"), to=["toni@example.org"],
                                     subject="Hallo", body="Text", credentials={})
    assert result == ({"status": "sent", "via": "gmail", "id": None} if provider == "google" else {"status": "sent", "via": "graph"})
    assert body.served <= send.MAX_SEND_ANSWER_BYTES + 2048


class FailingShutdown(httpx.MockTransport):
    """A transport that answers and then raises when the client shuts down."""

    closes = 0

    async def aclose(self):
        self.closes += 1
        raise RuntimeError("shutdown failed")


@pytest.mark.parametrize("provider,route", [("google", "direct"), ("microsoft", "direct"), ("microsoft", "draft")])
async def test_accepted_send_stays_sent_when_the_client_raises_while_it_shuts_down(monkeypatch, provider, route):
    """The provider answered 2xx; a client that fails to close afterwards changes nothing about that."""
    paths = []

    def handle(request):
        paths.append(request.url.path)
        if request.url.path.endswith("/createReply"):
            return httpx.Response(201, json={"id": "draft-1"})
        if request.url.path.endswith("/attachments"):
            return httpx.Response(200, json={"value": []})
        return httpx.Response(202 if provider == "microsoft" else 200, json={"id": "sent-id"})

    transport = FailingShutdown(handle)
    client = httpx.AsyncClient(transport=transport, base_url="https://mail.example.org")
    monkeypatch.setattr(send.httpx, "AsyncClient", lambda **kwargs: client)
    monkeypatch.setattr(service, "valid_access_token", AsyncMock(return_value="test-only"))
    reply_to = original(id="orig") if route == "draft" else None
    result = await send.send_message(MailAccount(provider=provider, email_address="mira@example.org"), to=["toni@example.org"],
                                     subject="Hallo", body="Text", credentials={}, reply_to=reply_to)
    assert result == ({"status": "sent", "via": "gmail", "id": "sent-id"} if provider == "google" else {"status": "sent", "via": "graph"})
    assert transport.closes == 1
    assert paths[-1].endswith("/send" if provider == "google" or route == "draft" else "/sendMail")


@pytest.mark.parametrize("provider,route", [("google", "direct"), ("microsoft", "direct"), ("microsoft", "draft")])
@pytest.mark.parametrize("failure", [httpx.ReadTimeout("no status line"), httpx.RemoteProtocolError("peer closed"), 503])
async def test_lost_submit_answer_stays_unconfirmed_when_the_client_fails_to_shut_down(monkeypatch, provider, route, failure):
    """The shutdown error must not replace the unknown outcome with a definite failure."""
    def handle(request):
        if request.url.path.endswith("/createReply"):
            return httpx.Response(201, json={"id": "draft-1"})
        if request.url.path.endswith("/attachments"):
            return httpx.Response(200, json={"value": []})
        if request.method == "PATCH":
            return httpx.Response(200, json={})
        if isinstance(failure, int):
            return httpx.Response(failure)
        raise failure

    transport = FailingShutdown(handle)
    client = httpx.AsyncClient(transport=transport, base_url="https://mail.example.org")
    monkeypatch.setattr(send.httpx, "AsyncClient", lambda **kwargs: client)
    monkeypatch.setattr(service, "valid_access_token", AsyncMock(return_value="test-only"))
    reply_to = original(id="orig") if route == "draft" else None
    with pytest.raises(send.SendUnconfirmed):
        await send.send_message(MailAccount(provider=provider, email_address="mira@example.org"), to=["toni@example.org"],
                                subject="Hallo", body="Text", credentials={}, reply_to=reply_to)
    assert transport.closes == 1


@pytest.mark.parametrize("provider", ["google", "microsoft"])
async def test_refused_send_keeps_its_refusal_when_the_client_fails_to_shut_down(monkeypatch, provider):
    """The refusal is the send's outcome; the shutdown error neither replaces it nor reads as sent."""
    transport = FailingShutdown(lambda request: httpx.Response(400))
    client = httpx.AsyncClient(transport=transport, base_url="https://mail.example.org")
    monkeypatch.setattr(send.httpx, "AsyncClient", lambda **kwargs: client)
    monkeypatch.setattr(service, "valid_access_token", AsyncMock(return_value="test-only"))
    with pytest.raises(httpx.HTTPStatusError):
        await send.send_message(MailAccount(provider=provider, email_address="mira@example.org"), to=["toni@example.org"],
                                subject="Hallo", body="Text", credentials={})
    assert transport.closes == 1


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
@pytest.mark.parametrize("failure", [httpx.ReadTimeout("no status line"), httpx.RemoteProtocolError("peer closed"), 503])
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
        return "OK", [(f"42 (UID 42 BODY[] {{{len(payload)}}}".encode(), payload), b")"]

    def logout(self):
        return "BYE", []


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
    # The committed sync cursor of an inbox row that has no mailbox generation of its own.
    monkeypatch.setattr(attachments.message_access, "legacy_imap_uidvalidity", AsyncMock(return_value="7"))


@pytest.mark.anyio
async def test_fetch_original_from_imap(monkeypatch):
    _imap_patches(monkeypatch, FakeAttachmentIMAP(_imap_raw()))
    message = original(folder="INBOX", provider_uid="42", imap_uidvalidity=None)
    found = await attachments.fetch_original(MailAccount(provider="imap", auth_type="imap_password", email_address="mira@example.org"), message, index=1, name="Foto.png")
    assert (found.name, found.content_type, found.data) == ("Foto.png", "image/png", PNG)


@pytest.mark.anyio
async def test_bounded_imap_download_peeks_and_limits_the_decoded_part(monkeypatch):
    connection = FakeAttachmentIMAP(_imap_raw())
    connection.select = Mock(wraps=connection.select)
    connection.uid = Mock(wraps=connection.uid)
    _imap_patches(monkeypatch, connection)
    message = original(folder="INBOX", provider_uid="42", imap_uidvalidity="7")
    with pytest.raises(attachments.AttachmentTooLarge):
        await attachments.fetch_original(IMAP_ACCOUNT, message, index=0, name="Abrechnung_2025.pdf", download=True, max_bytes=8)
    connection.select.assert_called_once_with('"INBOX"', readonly=True)
    assert connection.uid.call_args_list[-1].args == ("FETCH", "42", "(BODY.PEEK[])")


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
async def test_fetch_original_from_imap_refuses_an_oversized_message(monkeypatch):
    raw = _imap_raw()
    connection = FakeAttachmentIMAP(raw, declared_size=attachments.MAX_FETCH_BYTES + 1)
    _imap_patches(monkeypatch, connection)
    message = original(folder="INBOX", provider_uid="42", imap_uidvalidity=None)
    account = MailAccount(provider="imap", auth_type="imap_password", email_address="mira@example.org")
    with pytest.raises(attachments.MessageSizeError) as error:
        await attachments.fetch_original(account, message, index=0, name="Abrechnung_2025.pdf")
    assert error.value.code == "attachment_too_large"
    with pytest.raises(attachments.AttachmentUnavailableError):
        await attachments.fetch_original(account, message, index=0, name="Abrechnung_2025.pdf", download=True)
    assert connection.commands == ["fetch", "fetch"]


@pytest.mark.anyio
async def test_fetch_original_from_connector_is_unsupported():
    with pytest.raises(attachments.AttachmentsUnsupportedError):
        await attachments.fetch_original(MailAccount(provider="gmail", auth_type=connectors.CONNECTOR), original(), index=0, name="Abrechnung_2025.pdf")


IMAP_ACCOUNT = MailAccount(provider="imap", auth_type="imap_password", email_address="mira@example.org")


def _fake_provider(monkeypatch, handle):
    real = httpx.AsyncClient
    monkeypatch.setattr(attachments.httpx, "AsyncClient",
                        lambda **kwargs: real(transport=httpx.MockTransport(handle), base_url="https://provider.example.org"))
    monkeypatch.setattr(service, "load_credentials", AsyncMock(return_value={}))
    monkeypatch.setattr(service, "valid_access_token", AsyncMock(return_value="token"))


@pytest.mark.anyio
@pytest.mark.parametrize("large", [False, True])
async def test_bounded_gmail_download_checks_actual_bytes(monkeypatch, large):
    data = b"abcde" if large else b"abcd"

    def handle(request):
        assert request.method == "GET"
        if request.url.path.endswith("/attachments/file"):
            return httpx.Response(200, json={"data": base64.urlsafe_b64encode(data).decode()})
        return httpx.Response(200, json={"payload": {"parts": [
            {"filename": "a.txt", "mimeType": "text/plain", "body": {"size": 4, "attachmentId": "file"}},
        ]}})

    _fake_provider(monkeypatch, handle)
    message = original(attachments_json=json.dumps([{"name": "a.txt", "size": 4}]))
    account = MailAccount(provider="google", auth_type="oauth2")
    fetch = attachments.fetch_original(account, message, index=0, name="a.txt", download=True, max_bytes=4)
    if large:
        with pytest.raises(attachments.AttachmentTooLarge):
            await fetch
    else:
        assert (await fetch).data == data


@pytest.mark.anyio
async def test_bounded_graph_download_stops_the_stream_at_the_limit(monkeypatch):
    class OversizedFile(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b"a" * 8192
            yield b"b" * 8192
            pytest.fail("The remainder of the oversized response was read")

    def handle(request):
        assert request.method == "GET"
        assert request.headers["accept-encoding"] == "identity"
        if request.url.path.endswith("/attachments"):
            assert request.url.params["$select"] == "id,name,size,contentType"
            return httpx.Response(200, json={"value": [{"id": "one", "name": "a.txt", "contentType": "text/plain"}]})
        assert request.url.path.endswith("/attachments/one/$value")
        return httpx.Response(200, stream=OversizedFile())

    _fake_provider(monkeypatch, handle)
    message = original(attachments_json=json.dumps([{"name": "a.txt", "size": 4}]))
    account = MailAccount(provider="microsoft", auth_type="oauth2")
    with pytest.raises(attachments.AttachmentTooLarge):
        await attachments.fetch_original(account, message, index=0, name="a.txt", download=True, max_bytes=8192)


@pytest.mark.anyio
@pytest.mark.parametrize("generation", [None, "6"])
async def test_fetch_original_from_imap_refuses_an_unknown_or_changed_generation(monkeypatch, generation):
    connection = FakeAttachmentIMAP(_imap_raw())
    _imap_patches(monkeypatch, connection)
    monkeypatch.setattr(attachments.message_access, "legacy_imap_uidvalidity", AsyncMock(return_value=generation))
    message = original(folder="INBOX", provider_uid="42", imap_uidvalidity=None)
    with pytest.raises(attachments.AttachmentUnavailableError):
        await attachments.fetch_original(IMAP_ACCOUNT, message, index=0, name="Abrechnung_2025.pdf")
    assert "fetch" not in connection.commands


def _imap_special() -> bytes:
    from email.message import EmailMessage
    attached = EmailMessage()
    attached["Subject"] = "Weitergeleitet"
    attached.set_content("innen")
    message = EmailMessage()
    message.set_content("Hallo")
    message.add_attachment(b"", maintype="text", subtype="plain", filename="leer.txt")
    message.add_attachment(attached, filename="mail.eml")
    return message.as_bytes()


@pytest.mark.anyio
async def test_download_from_imap_serves_empty_files_and_attached_mails(monkeypatch):
    _imap_patches(monkeypatch, FakeAttachmentIMAP(_imap_special()))
    message = original(folder="INBOX", provider_uid="42", imap_uidvalidity="7")
    empty = await attachments.fetch_original(IMAP_ACCOUNT, message, index=0, name="leer.txt", download=True)
    assert empty.data == b""
    _imap_patches(monkeypatch, FakeAttachmentIMAP(_imap_special()))
    mail = await attachments.fetch_original(IMAP_ACCOUNT, message, index=1, name="mail.eml", download=True)
    assert b"Subject: Weitergeleitet" in mail.data and mail.name == "mail.eml"
    _imap_patches(monkeypatch, FakeAttachmentIMAP(_imap_special()))
    with pytest.raises(attachments.AttachmentUnavailableError):
        await attachments.fetch_original(IMAP_ACCOUNT, message, index=0, name="leer.txt")


@pytest.mark.anyio
@pytest.mark.parametrize("body", [{"size": 0}, {"size": 0, "attachmentId": "att"}])
async def test_download_from_gmail_serves_an_empty_file(monkeypatch, body):
    def handle(request):
        if request.url.path.endswith("/attachments/att"):
            return httpx.Response(200, json={"size": 0})
        return httpx.Response(200, json={"payload": {"parts": [{"partId": "1", "filename": "leer.txt", "body": body}]}})
    _fake_provider(monkeypatch, handle)
    message = original(attachments_json=json.dumps([{"name": "leer.txt", "size": 0}]))
    account = MailAccount(provider="google", auth_type="oauth2")
    found = await attachments.fetch_original(account, message, index=0, name="leer.txt", download=True)
    assert found.data == b""
    with pytest.raises(attachments.AttachmentUnavailableError):
        await attachments.fetch_original(account, message, index=0, name="leer.txt")


@pytest.mark.anyio
@pytest.mark.parametrize(("item", "value", "name"), [
    # Graph counts overhead into ``size``, so it exceeds the content.
    ({"size": 400}, b"abc", "a.txt"),
    ({"size": 120}, b"", "a.txt"),
    ({"size": 900, "@odata.type": "#microsoft.graph.itemAttachment"}, b"Subject: innen\r\n\r\nx", "a.txt.eml"),
    ({"size": 900, "@odata.type": "#microsoft.graph.itemAttachment"}, b"BEGIN:VCALENDAR\r\n", "a.txt.ics"),
])
async def test_download_from_graph_reads_the_raw_content(monkeypatch, item, value, name):
    found = await _graph_download(monkeypatch, item, lambda request: httpx.Response(200, content=value))
    assert (found.name, found.data) == (name, value)


async def _graph_download(monkeypatch, item, raw):
    def handle(request):
        if request.url.path.endswith("/attachments"):
            return httpx.Response(200, json={"value": [{"id": "at-1", "name": "a.txt", **item}]})
        assert request.url.path.endswith("/attachments/at-1/$value")
        return raw(request)
    _fake_provider(monkeypatch, handle)
    message = original(attachments_json=json.dumps([{"name": "a.txt", "size": 3}]))
    return await attachments.fetch_original(MailAccount(provider="microsoft", auth_type="oauth2"), message, index=0, name="a.txt", download=True)


@pytest.mark.anyio
async def test_download_from_graph_fails_on_a_body_cut_short(monkeypatch):
    def cut_short(request):
        raise httpx.RemoteProtocolError("peer closed connection without sending complete message body", request=request)
    with pytest.raises(httpx.RemoteProtocolError):
        await _graph_download(monkeypatch, {"size": 400}, cut_short)


@pytest.mark.anyio
async def test_download_from_graph_refuses_a_cloud_link(monkeypatch):
    with pytest.raises(attachments.AttachmentUnavailableError):
        await _graph_download(monkeypatch, {"size": 400, "@odata.type": "#microsoft.graph.referenceAttachment"}, lambda request: httpx.Response(405))


@pytest.mark.anyio
async def test_download_from_graph_refuses_partial_content(monkeypatch):
    with pytest.raises(attachments.AttachmentUnavailableError):
        await _graph_download(monkeypatch, {"size": 400}, lambda request: httpx.Response(206, content=b"ab"))


@pytest.mark.anyio
@pytest.mark.parametrize("body", [
    b"Subject=3A innen\r\n\r\nHallo",
    b"From: a@example.org\r\nSubject=3A innen\r\n\r\nHallo",
    b"Subject: innen\r\n\r\nHal=\r\nlo",
])
async def test_download_from_imap_decodes_a_quoted_printable_message(monkeypatch, body):
    _imap_patches(monkeypatch, FakeAttachmentIMAP(_imap_single("message/global", "quoted-printable", body)))
    message = original(folder="INBOX", provider_uid="42", imap_uidvalidity="7")
    found = await attachments.fetch_original(IMAP_ACCOUNT, message, index=0, name="a.bin", download=True)
    headers, _, text = found.data.replace(b"\r\n", b"\n").partition(b"\n\n")
    assert b"Subject: innen" in headers.split(b"\n") and text.strip() == b"Hallo"


def _imap_single(content_type: str, encoding: str, body: bytes) -> bytes:
    return (b"Content-Type: multipart/mixed; boundary=b\r\n\r\n--b\r\nContent-Type: " + content_type.encode()
            + b"\r\nContent-Disposition: attachment; filename=a.bin\r\nContent-Transfer-Encoding: " + encoding.encode()
            + b"\r\n\r\n" + body + b"\r\n--b--\r\n")


INNER = b"Subject: innen\r\nContent-Type: text/plain\r\n\r\nHallo\r\n"


@pytest.mark.anyio
@pytest.mark.parametrize("content_type", ["message/rfc822", "message/global"])
@pytest.mark.parametrize("encoding", ["8bit", "base64"])
async def test_download_from_imap_returns_an_attached_message_however_encoded(monkeypatch, content_type, encoding):
    body = base64.encodebytes(INNER) if encoding == "base64" else INNER
    _imap_patches(monkeypatch, FakeAttachmentIMAP(_imap_single(content_type, encoding, body)))
    message = original(folder="INBOX", provider_uid="42", imap_uidvalidity="7")
    found = await attachments.fetch_original(IMAP_ACCOUNT, message, index=0, name="a.bin", download=True)
    assert found.data.lstrip().startswith(b"Subject: innen") and b"Hallo" in found.data


@pytest.mark.anyio
@pytest.mark.parametrize("body", [b"!!!!", b"YWJj!!!!", b"Y", b"YWJjZA"])
async def test_download_from_imap_refuses_broken_base64(monkeypatch, body):
    _imap_patches(monkeypatch, FakeAttachmentIMAP(_imap_single("application/octet-stream", "base64", body)))
    message = original(folder="INBOX", provider_uid="42", imap_uidvalidity="7")
    with pytest.raises(attachments.AttachmentUnavailableError):
        await attachments.fetch_original(IMAP_ACCOUNT, message, index=0, name="a.bin", download=True)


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

    async def replace_card(card):
        for row in rows.values():
            if row.conversation_id == card.conversation_id and row.proposal_status == "pending":
                row.proposal_status = "cancelled"
                # Mirrors the accessor: a cancelled card releases its uploads in the same transaction.
                for key in [key for key, upload in fake_store.draft_attachments.items() if upload.proposal_id == row.id]:
                    del fake_store.draft_attachments[key]
        rows[card.id] = card
        return card

    async def update(id, *, expected_statuses=None, expected_claimed_at=None, **kwargs):
        if expected_claimed_at is not None and rows[id].claimed_at != expected_claimed_at:
            return None
        if expected_statuses is not None and rows[id].proposal_status not in expected_statuses:
            return None
        for key, value in kwargs.items():
            setattr(rows[id], key, value)
        return rows[id]

    for name, fn in [("add_message", add), ("get_message", get), ("claim_proposal", claim), ("cancel_proposal", cancel), ("replace_with_proposal", replace_card), ("set_proposal", update)]:
        monkeypatch.setattr(proposals.message_access, name, fn)
    monkeypatch.setattr(proposals.message_access, "open_proposal", AsyncMock(return_value=None))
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
    fetch = AsyncMock(side_effect=lambda account, message, *, index, name, draft_id: resolved(name=name, data=PDF if index == 0 else PNG,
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
    original_message.account_id = store.id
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
    assert result.proposal_status == "pending"
    assert proposals.proposal_view(result).result.failed[0].code == "attachment_reread_required"
    load.assert_not_awaited()
    sent.assert_not_awaited()


@pytest.mark.parametrize("provider", ["google", "microsoft"])
async def test_forward_api_rereads_legacy_duplicate_attachments_before_a_new_confirmation(
    store, original_message, monkeypatch, provider,
):
    store.provider = provider
    original_message.account_id = store.id
    metadata = {"name": "same.txt", "size": 3, "content_type": "text/plain"}
    original_message.attachments_json = json.dumps([metadata, metadata])
    entries = [proposals.DraftAttachment(source="original", **entry)
               for entry in attachments.draft_attachments_of_original(original_message)]
    row = await proposals.create_proposal("chat", forward_draft(store, attachments=entries))
    payloads = {"first": b"one", "second": b"two"}
    live_keys = ["first", "second"]
    calls = []

    def handle(request):
        assert request.method == "GET"
        path = request.url.path
        calls.append(path)
        if path.endswith("/provider-id"):
            return httpx.Response(200, json={"id": "provider-id", "payload": {"parts": [
                {"partId": key, "filename": "same.txt", "mimeType": "text/plain",
                 "body": {"size": 3, "attachmentId": key}} for key in live_keys
            ]}})
        if path.endswith("/attachments"):
            return httpx.Response(200, json={"value": [
                {"id": key, "name": "same.txt", "size": 3, "contentType": "text/plain"} for key in live_keys
            ]})
        key = path.rsplit("/", 1)[-1]
        encoded = base64.b64encode(payloads[key]).decode()
        return httpx.Response(200, json={"id": key, "contentBytes": encoded, "data": encoded})

    from fastapi import FastAPI
    from api.routers.api.v1.chat.proposals import router

    app = FastAPI()
    app.include_router(router, prefix="/proposals")
    client_type = httpx.AsyncClient
    monkeypatch.setattr(attachments.httpx, "AsyncClient", lambda **kwargs: client_type(
        transport=httpx.MockTransport(handle), **kwargs))
    monkeypatch.setattr(service, "load_credentials", AsyncMock(return_value={}))
    monkeypatch.setattr(service, "valid_access_token", AsyncMock(return_value="test-only"))
    sent = AsyncMock()
    monkeypatch.setattr(send, "send_message", sent)

    async with client_type(transport=httpx.ASGITransport(app=app), base_url="http://test") as api:
        path = f"/proposals/{row.id}"
        legacy = {"selected_ids": [], "attachment_ids": [file.id for file in entries]}
        refused = (await api.post(f"{path}/confirm", json=legacy)).raise_for_status().json()
        assert refused["proposal_status"] == "pending"
        assert refused["proposal"]["result"]["failed"][0]["code"] == "attachment_reread_required"
        assert calls == []
        sent.assert_not_awaited()

        with monkeypatch.context() as revoked:
            claim = AsyncMock(side_effect=proposals.chat_settings.AccountNotGranted)
            revoked.setattr(proposals.message_access, "claim_proposal", claim)
            denied = await api.post(f"{path}/check")
            assert denied.status_code == 409 and denied.json()["detail"]["code"] == "proposal_context_revoked"
            claim.assert_awaited_once_with(row.id, required_accounts={store.id}, mail_ids={original_message.id},
                                           operation="attachment_reread")
            assert calls == []

        live_keys.pop()
        incomplete = await api.post(f"{path}/check")
        assert incomplete.status_code == 409 and incomplete.json()["detail"]["code"] == "attachment_reread_changed"
        assert row.proposal_status == "pending"
        sent.assert_not_awaited()

        live_keys.append("second")
        reread = (await api.post(f"{path}/check")).raise_for_status().json()
        assert reread["proposal_status"] == "pending"
        files = reread["proposal"]["draft"]["attachments"]
        assert all(not file["selected"] for file in files)
        assert not {file["id"] for file in files}.intersection(legacy["attachment_ids"])
        assert (await api.post(f"{path}/check")).status_code == 409
        assert (await api.post(f"{path}/confirm", json=legacy)).status_code == 422
        assert len(calls) == 2  # Only the two metadata reads.
        sent.assert_not_awaited()

        live_keys.reverse()
        confirmed = await api.post(f"{path}/confirm", json={"selected_ids": [], "attachment_ids": [file["id"] for file in files]})
        assert confirmed.raise_for_status().json()["proposal_status"] == "done"
        assert (await api.post(f"{path}/confirm", json=legacy)).status_code == 422
        sent.assert_awaited_once()
        assert [file.data for file in sent.await_args.kwargs["attachments"]] == [b"one", b"two"]


@pytest.mark.anyio
async def test_forward_fetch_failure_fails_before_dispatch(store, fake_store, original_message, monkeypatch):
    async def gone(account, message, *, index, name, draft_id):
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
