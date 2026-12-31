"""Saving a confirmed chat draft in the provider's drafts folder, with fake providers.

Every backend test also asserts the negative: no send endpoint and no SMTP connection is used.
"""

import asyncio
import base64
import imaplib
import json
import logging
from datetime import datetime, timezone
from email import message_from_bytes
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from db.models.chat_message import ChatMessage
from db.models.mail_account import MailAccount
from db.models.mail_message import MailMessage
from sqlalchemy.exc import IntegrityError

from api.mail import attachments, connectors, drafts, proposals, providers, send, service, transport
from api.mail.seed_ids import seed_id

pytestmark = pytest.mark.anyio

PDF = b"%PDF-1.4 fake invoice bytes"


def original(**fields):
    message = MailMessage(
        account_id="a", provider_uid="provider-id", html_status="absent", subject="Nebenkostenabrechnung 2025",
        sender="Hausverwaltung Kurz <info@hv-kurz.example>", sender_address="info@hv-kurz.example",
        rfc_message_id="original@example.org", references="<older@example.org>", thread_id="thread",
        body_text="Hallo\n\nText", internal_date=datetime(2026, 11, 13, 7, 57, tzinfo=timezone.utc),
        recipients_json=json.dumps(["mira@example.org"]),
    )
    for key, value in fields.items():
        setattr(message, key, value)
    return message


def resolved(name="Abrechnung_2025.pdf", content_type="application/pdf", data=PDF, attachment_id=None):
    return attachments.ResolvedAttachment(name=name, content_type=content_type, data=data, attachment_id=attachment_id)


def http_fake(monkeypatch, handle):
    """Route every provider request of the module through ``handle`` and record it."""
    requests = []

    def record(request):
        requests.append(request)
        return handle(request)

    # One client per save, as in the module: a second save in a test opens its own.
    fake, client = httpx.MockTransport(record), httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: client(transport=fake, base_url="https://provider.example.org"))
    monkeypatch.setattr(service, "valid_access_token", AsyncMock(return_value="token"))
    return requests


def never_sent(requests) -> bool:
    return not any(request.url.path.endswith(("/send", "/sendMail")) for request in requests)


def refusal(status, answer=None):
    """A provider answer that definitely refused the request."""
    return httpx.HTTPStatusError(str(status), request=httpx.Request("POST", "https://provider.example.org"), response=httpx.Response(status, json=answer or {}))


def gmail_message(request):
    raw = json.loads(request.content)["message"]["raw"]
    return message_from_bytes(base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)))


GOOGLE = dict(provider="google", auth_type="oauth2", email_address="mira@example.org")
MICROSOFT = dict(provider="microsoft", auth_type="oauth2", email_address="mira@example.org")
IMAP = dict(provider="imap", auth_type="imap_password", email_address="mira@example.org")


# --- Gmail: users.drafts.create ------------------------------------------------


async def test_gmail_saves_exactly_one_draft_and_never_sends(monkeypatch):
    requests = http_fake(monkeypatch, lambda request: httpx.Response(200, json={"id": "draft-1"}))
    result = await drafts.save_draft(MailAccount(**GOOGLE), to=["toni@example.org"], cc=["cc@example.org"], subject="Hallo", body="Text", credentials={})
    assert [(request.method, request.url.path) for request in requests] == [("POST", "/drafts")]
    assert never_sent(requests)
    message = gmail_message(requests[0])
    assert (message["From"], message["To"], message["Cc"], message["Subject"]) == ("mira@example.org", "toni@example.org", "cc@example.org", "Hallo")
    assert "threadId" not in json.loads(requests[0].content)["message"]
    assert result == {"status": "saved", "via": "gmail", "id": "draft-1"}


async def test_gmail_reply_draft_keeps_thread_and_threading_headers(monkeypatch):
    requests = http_fake(monkeypatch, lambda request: httpx.Response(200, json={"id": "draft-1"}))
    await drafts.save_draft(MailAccount(**GOOGLE), to=["info@hv-kurz.example"], subject="Nebenkostenabrechnung 2025", body="Antwort",
                            reply_to=original(), credentials={})
    message = gmail_message(requests[0])
    assert message["In-Reply-To"] == "<original@example.org>"
    assert message["References"] == "<older@example.org> <original@example.org>"
    assert message["Subject"] == "Re: Nebenkostenabrechnung 2025"
    assert json.loads(requests[0].content)["message"]["threadId"] == "thread"
    assert never_sent(requests)


async def test_gmail_draft_carries_the_attachments(monkeypatch):
    requests = http_fake(monkeypatch, lambda request: httpx.Response(200, json={"id": "draft-1"}))
    await drafts.save_draft(MailAccount(**GOOGLE), to=["toni@example.org"], subject="Hallo", body="Text", forward_of=original(),
                            credentials={}, attachments=[resolved()])
    message = gmail_message(requests[0])
    assert message["Subject"] == "Wg: Hallo" and message["In-Reply-To"] is None
    attached = [part for part in message.walk() if part.get_filename()]
    assert [(part.get_filename(), part.get_content_type(), part.get_payload(decode=True)) for part in attached] == [
        ("Abrechnung_2025.pdf", "application/pdf", PDF)]


async def test_gmail_refusal_is_a_certain_failure(monkeypatch):
    requests = http_fake(monkeypatch, lambda request: httpx.Response(403, json={"error": {"code": 403}}))
    with pytest.raises(httpx.HTTPStatusError):
        await drafts.save_draft(MailAccount(**GOOGLE), to=["toni@example.org"], subject="Hallo", body="Text", credentials={})
    assert len(requests) == 1 and never_sent(requests)


AMBIGUOUS_STATUSES = [408, 500, 502, 503, 504]


@pytest.mark.parametrize("status", AMBIGUOUS_STATUSES)
async def test_gmail_timeout_or_gateway_answer_is_unconfirmed_not_refused(monkeypatch, status):
    # The provider may have created the draft before the gateway gave up.
    requests = http_fake(monkeypatch, lambda request: httpx.Response(status, text="upstream request timeout"))
    with pytest.raises(drafts.DraftUnconfirmedError):
        await drafts.save_draft(MailAccount(**GOOGLE), to=["toni@example.org"], subject="Hallo", body="Text", credentials={})
    assert len(requests) == 1 and never_sent(requests)


@pytest.mark.parametrize("answer", [dict(content=b""), dict(text="<html>ok</html>"), dict(json=["draft-1"])])
async def test_gmail_accepted_write_with_an_unreadable_answer_counts_as_saved(monkeypatch, answer):
    requests = http_fake(monkeypatch, lambda request: httpx.Response(200, **answer))
    result = await drafts.save_draft(MailAccount(**GOOGLE), to=["toni@example.org"], subject="Hallo", body="Text", credentials={})
    assert result == {"status": "saved", "via": "gmail", "id": None}
    assert len(requests) == 1 and never_sent(requests)


async def test_gmail_write_without_an_answer_is_unconfirmed(monkeypatch):
    def timeout(request):
        raise httpx.ReadTimeout("no answer", request=request)
    http_fake(monkeypatch, timeout)
    with pytest.raises(drafts.DraftUnconfirmedError):
        await drafts.save_draft(MailAccount(**GOOGLE), to=["toni@example.org"], subject="Hallo", body="Text", credentials={})


async def test_gmail_request_that_never_left_is_a_certain_failure(monkeypatch):
    def refused(request):
        raise httpx.ConnectError("refused", request=request)
    http_fake(monkeypatch, refused)
    with pytest.raises(httpx.ConnectError):
        await drafts.save_draft(MailAccount(**GOOGLE), to=["toni@example.org"], subject="Hallo", body="Text", credentials={})


# --- Graph: a created message is a draft; createReply for replies ---------------


async def test_graph_new_mail_is_created_as_a_draft_and_never_sent(monkeypatch):
    requests = http_fake(monkeypatch, lambda request: httpx.Response(201, json={"id": "draft-id", "isDraft": True}))
    await drafts.save_draft(MailAccount(**MICROSOFT), to=["toni@example.org"], cc=["cc@example.org"], subject="Hallo", body="Text",
                            credentials={}, attachments=[resolved()])
    assert [(request.method, request.url.path) for request in requests] == [("POST", "/me/messages")]
    assert never_sent(requests)
    payload = json.loads(requests[0].content)
    assert payload["subject"] == "Hallo" and payload["body"] == {"contentType": "Text", "content": "Text"}
    assert payload["toRecipients"] == [{"emailAddress": {"address": "toni@example.org"}}]
    assert payload["ccRecipients"] == [{"emailAddress": {"address": "cc@example.org"}}]
    assert [item["name"] for item in payload["attachments"]] == ["Abrechnung_2025.pdf"]


@pytest.mark.parametrize(("reply_all", "operation"), [(False, "createReply"), (True, "createReplyAll")])
async def test_graph_reply_draft_comes_from_create_reply_and_is_not_sent(monkeypatch, reply_all, operation):
    def handle(request):
        if request.method == "POST" and request.url.path.endswith(f"/{operation}"):
            return httpx.Response(201, json={"id": "draft-id"})
        if request.method == "GET":
            return httpx.Response(200, json={"value": []})
        return httpx.Response(200, json={})
    requests = http_fake(monkeypatch, handle)
    await drafts.save_draft(MailAccount(**MICROSOFT), to=["info@hv-kurz.example"], subject="Nebenkostenabrechnung 2025", body="Antwort",
                            reply_to=original(), reply_all=reply_all, credentials={})
    # The provider's reply draft carries the conversation and its threading headers.
    assert [(request.method, request.url.path) for request in requests] == [
        ("POST", f"/me/messages/provider-id/{operation}"), ("GET", "/me/messages/draft-id/attachments"), ("PATCH", "/me/messages/draft-id")]
    assert never_sent(requests)
    patched = json.loads(requests[2].content)
    assert patched["subject"] == "Re: Nebenkostenabrechnung 2025"
    assert patched["toRecipients"] == [{"emailAddress": {"address": "info@hv-kurz.example"}}] and patched["bccRecipients"] == []


async def test_graph_forward_draft_keeps_selected_and_drops_deselected_files(monkeypatch):
    state = {"existing": [{"id": "at-1", "name": "Abrechnung_2025.pdf"}, {"id": "at-2", "name": "Foto.png"}]}

    def handle(request):
        if request.method == "POST" and request.url.path.endswith("/createForward"):
            return httpx.Response(201, json={"id": "draft-id"})
        if request.method == "GET":
            return httpx.Response(200, json={"value": state["existing"]})
        return httpx.Response(200, json={})
    requests = http_fake(monkeypatch, handle)
    await drafts.save_draft(MailAccount(**MICROSOFT), to=["toni@example.org"], subject="Hallo", body="Text", forward_of=original(),
                            credentials={}, attachments=[resolved(attachment_id="at-1"), resolved(name="Notiz.txt", content_type="text/plain", data=b"hallo")])
    deleted = [request.url.path for request in requests if request.method == "DELETE"]
    added = [json.loads(request.content)["name"] for request in requests if request.method == "POST" and request.url.path == "/me/messages/draft-id/attachments"]
    assert deleted == ["/me/messages/draft-id/attachments/at-2"] and added == ["Notiz.txt"]
    assert never_sent(requests)


@pytest.mark.parametrize("listing", [
    [{"id": "at-1", "name": "Abrechnung_2025.pdf"}, {"name": "Foto.png"}],
    [{"id": "at-1", "name": "Abrechnung_2025.pdf"}, {"id": "", "name": "Foto.png"}],
    [{"id": "at-1", "name": "Abrechnung_2025.pdf"}, "Foto.png"],
])
async def test_graph_forward_draft_with_an_incomplete_attachment_listing_is_removed(monkeypatch, listing):
    def handle(request):
        if request.url.path.endswith("/createForward"):
            return httpx.Response(201, json={"id": "draft-id"})
        if request.method == "GET":
            return httpx.Response(200, json={"value": listing})
        return httpx.Response(204)
    requests = http_fake(monkeypatch, handle)
    # "Foto.png" was deselected, but the listing gives nothing to remove it by.
    with pytest.raises(attachments.AttachmentUnavailableError):
        await drafts.save_draft(MailAccount(**MICROSOFT), to=["toni@example.org"], subject="Hallo", body="Text", forward_of=original(),
                                credentials={}, attachments=[resolved(attachment_id="at-1")])
    # Nothing is reconciled against the partial listing, and the unfinished draft is removed.
    assert [(request.method, request.url.path) for request in requests][-2:] == [
        ("GET", "/me/messages/draft-id/attachments"), ("DELETE", "/me/messages/draft-id")]
    assert never_sent(requests)


async def test_graph_removes_a_half_filled_draft_so_a_failed_save_leaves_none(monkeypatch):
    def handle(request):
        if request.url.path.endswith("/createReply"):
            return httpx.Response(201, json={"id": "draft-id"})
        if request.method == "PATCH":
            return httpx.Response(500, json={})
        if request.method == "GET":
            return httpx.Response(200, json={"value": []})
        return httpx.Response(204)
    requests = http_fake(monkeypatch, handle)
    with pytest.raises(httpx.HTTPStatusError):
        await drafts.save_draft(MailAccount(**MICROSOFT), to=["info@hv-kurz.example"], subject="Hallo", body="Antwort", reply_to=original(), credentials={})
    assert [(request.method, request.url.path) for request in requests][-1] == ("DELETE", "/me/messages/draft-id")
    assert never_sent(requests)


async def test_graph_draft_that_cannot_be_removed_is_unconfirmed(monkeypatch):
    def handle(request):
        if request.url.path.endswith("/createReply"):
            return httpx.Response(201, json={"id": "draft-id"})
        return httpx.Response(500, json={})
    requests = http_fake(monkeypatch, handle)
    with pytest.raises(drafts.DraftUnconfirmedError):
        await drafts.save_draft(MailAccount(**MICROSOFT), to=["info@hv-kurz.example"], subject="Hallo", body="Antwort", reply_to=original(), credentials={})
    assert never_sent(requests)


async def test_graph_create_reply_without_an_answer_is_unconfirmed(monkeypatch):
    def timeout(request):
        raise httpx.ReadTimeout("no answer", request=request)
    http_fake(monkeypatch, timeout)
    with pytest.raises(drafts.DraftUnconfirmedError):
        await drafts.save_draft(MailAccount(**MICROSOFT), to=["info@hv-kurz.example"], subject="Hallo", body="Antwort", reply_to=original(), credentials={})


@pytest.mark.parametrize("replying", [False, True])
@pytest.mark.parametrize("status", AMBIGUOUS_STATUSES)
async def test_graph_timeout_or_gateway_answer_to_the_creation_is_unconfirmed(monkeypatch, status, replying):
    requests = http_fake(monkeypatch, lambda request: httpx.Response(status, text="upstream request timeout"))
    with pytest.raises(drafts.DraftUnconfirmedError):
        await drafts.save_draft(MailAccount(**MICROSOFT), to=["info@hv-kurz.example"], subject="Hallo", body="Antwort",
                                reply_to=original() if replying else None, credentials={})
    # One creation request: no second attempt and nothing to clean up without a draft ID.
    assert [request.method for request in requests] == ["POST"] and never_sent(requests)


@pytest.mark.parametrize("replying", [False, True])
async def test_graph_refused_creation_is_a_certain_failure(monkeypatch, replying):
    requests = http_fake(monkeypatch, lambda request: httpx.Response(403, json={"error": {"code": "ErrorAccessDenied"}}))
    with pytest.raises(httpx.HTTPStatusError):
        await drafts.save_draft(MailAccount(**MICROSOFT), to=["info@hv-kurz.example"], subject="Hallo", body="Antwort",
                                reply_to=original() if replying else None, credentials={})
    assert len(requests) == 1 and never_sent(requests)


async def test_graph_accepted_writes_with_an_unreadable_answer_are_never_refused(monkeypatch):
    requests = http_fake(monkeypatch, lambda request: httpx.Response(201, content=b""))
    # A created message is the complete draft: it counts as saved.
    result = await drafts.save_draft(MailAccount(**MICROSOFT), to=["toni@example.org"], subject="Hallo", body="Text", credentials={})
    assert result == {"status": "saved", "via": "graph"}
    # A reply draft without an ID still has the original's recipients and cannot be completed.
    with pytest.raises(drafts.DraftUnconfirmedError):
        await drafts.save_draft(MailAccount(**MICROSOFT), to=["info@hv-kurz.example"], subject="Hallo", body="Antwort", reply_to=original(), credentials={})
    assert [request.method for request in requests] == ["POST", "POST"] and never_sent(requests)


# --- IMAP: APPEND to the drafts folder with \Draft ------------------------------


class FakeDraftIMAP:
    capabilities = ()

    def __init__(self, listing, *, append=("OK", [b"APPEND completed"]), list_status="OK"):
        self.listing = listing
        self.list_status = list_status
        self.append_answer = append
        self.appended = []
        self.commands = []

    def login(self, *args):
        self.commands.append("login")
        return "OK", []

    def list(self, *args):
        self.commands.append("list")
        return self.list_status, self.listing

    def append(self, mailbox, flags, date_time, message):
        self.commands.append("append")
        if isinstance(self.append_answer, BaseException):
            raise self.append_answer
        self.appended.append((mailbox, flags, date_time, message))
        return self.append_answer

    def logout(self):
        self.commands.append("logout")
        return "BYE", []


# The drafts folder's name matches no fallback name: only its special-use flag identifies it.
LISTING = [b'(\\HasNoChildren) "/" "INBOX"', b'(\\HasNoChildren \\Sent) "/" "Gesendet"', b'(\\HasNoChildren \\Drafts) "/" "Konzepte"']


def imap_patches(monkeypatch, connection):
    monkeypatch.setattr(transport, "open_imap", Mock(return_value=connection))
    smtp = Mock()
    monkeypatch.setattr(transport, "open_smtp", smtp)
    monkeypatch.setattr(transport, "check_mail_host", AsyncMock())
    monkeypatch.setattr(service, "imap_password", AsyncMock(return_value="password"))
    return smtp


IMAP_CREDENTIALS = {"imap_host": "imap.example.org", "imap_port": 993, "smtp_host": "smtp.example.org"}


async def test_imap_appends_one_draft_to_the_special_use_folder(monkeypatch):
    connection = FakeDraftIMAP(LISTING)
    smtp = imap_patches(monkeypatch, connection)
    result = await drafts.save_draft(MailAccount(**IMAP), to=["info@hv-kurz.example"], subject="Nebenkostenabrechnung 2025", body="Antwort",
                                     reply_to=original(), credentials=IMAP_CREDENTIALS, attachments=[resolved()])
    assert result == {"status": "saved", "via": "imap"}
    assert connection.commands == ["login", "list", "append", "logout"]
    [(mailbox, flags, date_time, raw)] = connection.appended
    assert mailbox == '"Konzepte"' and flags == "(\\Draft \\Seen)" and date_time
    message = message_from_bytes(raw)
    assert message["In-Reply-To"] == "<original@example.org>"
    assert message["References"] == "<older@example.org> <original@example.org>"
    assert message["Subject"] == "Re: Nebenkostenabrechnung 2025" and message["To"] == "info@hv-kurz.example"
    assert [part.get_filename() for part in message.walk() if part.get_filename()] == ["Abrechnung_2025.pdf"]
    smtp.assert_not_called()


async def test_imap_falls_back_to_a_folder_named_drafts(monkeypatch):
    connection = FakeDraftIMAP([b'(\\HasNoChildren) "/" "INBOX"', b'(\\HasNoChildren) "/" "Drafts"'])
    imap_patches(monkeypatch, connection)
    await drafts.save_draft(MailAccount(**IMAP), to=["toni@example.org"], subject="Hallo", body="Text", credentials=IMAP_CREDENTIALS)
    assert connection.appended[0][0] == '"Drafts"'


NO_DRAFTS_FOLDER = [b'(\\HasNoChildren) "/" "INBOX"', b'(\\Noselect \\Drafts) "/" "Drafts"']


@pytest.mark.parametrize("mailbox", [dict(listing=NO_DRAFTS_FOLDER), dict(listing=[b"LIST refused"], list_status="NO")])
async def test_imap_without_a_drafts_folder_writes_nothing(monkeypatch, mailbox):
    connection = FakeDraftIMAP(**mailbox)
    smtp = imap_patches(monkeypatch, connection)
    with pytest.raises(drafts.DraftsUnsupportedError):
        await drafts.save_draft(MailAccount(**IMAP), to=["toni@example.org"], subject="Hallo", body="Text", credentials=IMAP_CREDENTIALS)
    assert connection.appended == [] and "logout" in connection.commands
    smtp.assert_not_called()


async def test_imap_refused_append_is_a_certain_failure(monkeypatch):
    connection = FakeDraftIMAP(LISTING, append=("NO", [b"quota exceeded"]))
    imap_patches(monkeypatch, connection)
    with pytest.raises(RuntimeError) as failure:
        await drafts.save_draft(MailAccount(**IMAP), to=["toni@example.org"], subject="Hallo", body="Text", credentials=IMAP_CREDENTIALS)
    assert not isinstance(failure.value, drafts.DraftUnconfirmedError)


@pytest.mark.parametrize("failure", [imaplib.IMAP4.abort("connection lost"), TimeoutError()])
async def test_imap_append_without_an_answer_is_unconfirmed(monkeypatch, failure):
    connection = FakeDraftIMAP(LISTING, append=failure)
    imap_patches(monkeypatch, connection)
    with pytest.raises(drafts.DraftUnconfirmedError):
        await drafts.save_draft(MailAccount(**IMAP), to=["toni@example.org"], subject="Hallo", body="Text", credentials=IMAP_CREDENTIALS)


# --- accounts without a drafts folder path ---------------------------------------


@pytest.mark.parametrize("provider", ["gmail", "google"])
async def test_connector_account_is_unsupported_before_any_call(monkeypatch, provider):
    requests = http_fake(monkeypatch, lambda request: httpx.Response(200, json={}))
    # "google" shows that the connector binding alone rules the account out, not its provider name.
    account = MailAccount(provider=provider, auth_type=connectors.CONNECTOR, email_address="mira@example.org")
    assert not await drafts.account_supports_drafts(account)
    with pytest.raises(drafts.DraftsUnsupportedError):
        await drafts.save_draft(account, to=["toni@example.org"], subject="Hallo", body="Text")
    assert requests == []


async def test_seed_account_never_reaches_a_provider(monkeypatch):
    requests = http_fake(monkeypatch, lambda request: httpx.Response(200, json={}))
    with pytest.raises(send.SeedAccountError):
        await drafts.save_draft(MailAccount(id=seed_id("account", "privat"), **GOOGLE), to=["toni@example.org"], subject="Hallo", body="Text")
    assert requests == []


@pytest.mark.parametrize("account", [GOOGLE, MICROSOFT])
async def test_gmail_and_graph_accounts_offer_saving_drafts(account):
    assert await drafts.account_supports_drafts(MailAccount(**account))


def imap_lookup(monkeypatch, connection):
    imap_patches(monkeypatch, connection)
    monkeypatch.setattr(service, "load_credentials", AsyncMock(return_value=IMAP_CREDENTIALS))


async def test_imap_account_offers_saving_once_its_drafts_folder_is_known(monkeypatch):
    connection = FakeDraftIMAP(LISTING)
    imap_lookup(monkeypatch, connection)
    assert await drafts.account_supports_drafts(MailAccount(**IMAP))
    # The lookup only lists folders: it writes nothing.
    assert connection.commands == ["login", "list", "logout"] and connection.appended == []


@pytest.mark.parametrize("mailbox", [dict(listing=NO_DRAFTS_FOLDER), dict(listing=[b"LIST refused"], list_status="NO")])
async def test_imap_account_without_a_usable_drafts_folder_offers_no_saving(monkeypatch, mailbox):
    connection = FakeDraftIMAP(**mailbox)
    imap_lookup(monkeypatch, connection)
    assert not await drafts.account_supports_drafts(MailAccount(**IMAP))
    assert connection.commands == ["login", "list", "logout"]


@pytest.mark.parametrize(("target", "name", "error"), [
    (service, "load_credentials", service.CredentialError("no stored credential")),
    (transport, "check_mail_host", transport.MailHostNotAllowedError("host")),
    (transport, "open_imap", OSError("unreachable")),
    (transport, "open_imap", imaplib.IMAP4.error("login rejected")),
])
async def test_imap_account_offers_no_saving_when_the_folder_lookup_fails(monkeypatch, target, name, error):
    imap_lookup(monkeypatch, FakeDraftIMAP(LISTING))
    monkeypatch.setattr(target, name, Mock(side_effect=error))
    assert not await drafts.account_supports_drafts(MailAccount(**IMAP))


async def test_imap_account_offers_no_saving_when_the_folder_lookup_takes_too_long(monkeypatch):
    import time
    imap_lookup(monkeypatch, FakeDraftIMAP(LISTING))
    monkeypatch.setattr(drafts, "FOLDER_LOOKUP_SECONDS", 0.01)
    monkeypatch.setattr(drafts, "_has_drafts_folder", lambda *args: time.sleep(0.2) or True)
    assert not await drafts.account_supports_drafts(MailAccount(**IMAP))


async def test_seed_imap_account_offers_no_saving_without_a_lookup(monkeypatch):
    connection = FakeDraftIMAP(LISTING)
    imap_lookup(monkeypatch, connection)
    assert not await drafts.account_supports_drafts(MailAccount(id=seed_id("account", "privat"), **IMAP))
    assert connection.commands == []


# --- proposal flow -----------------------------------------------------------------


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

    async def replace_card(card):
        for row in rows.values():
            if row.conversation_id == card.conversation_id and row.proposal_status == "pending":
                row.proposal_status = "cancelled"
        rows[card.id] = card
        return card

    async def open_card(conversation_id):
        return next((row for row in rows.values() if row.conversation_id == conversation_id and row.proposal_status == "pending"), None)

    async def update(id, *, proposal_json, proposal_status, expected_statuses=None, expected_claimed_at=None):
        row = rows[id]
        if expected_claimed_at is not None and row.claimed_at != expected_claimed_at:
            return None
        if expected_statuses is not None and row.proposal_status not in expected_statuses:
            return None
        # Mirrors the partial unique index: one open card per conversation.
        if proposal_status == "pending" and any(
                other.id != id and other.conversation_id == row.conversation_id and other.proposal_status == "pending" for other in rows.values()):
            raise IntegrityError("uq_chat_message_open_proposal", {}, Exception())
        row.proposal_json, row.proposal_status = proposal_json, proposal_status
        return row

    for name, fn in [("add_message", add), ("get_message", get), ("claim_proposal", claim), ("replace_with_proposal", replace_card),
                     ("open_proposal", open_card), ("set_proposal", update)]:
        monkeypatch.setattr(proposals.message_access, name, fn)
    fake_store.rows = rows
    fake_store.messages["orig"] = original(id="orig")
    return await fake_store.create_account(**GOOGLE)


def send_card(account, **overrides):
    fields = dict(account_id=account.id, mode="reply", to=["info@hv-kurz.example"], cc=[], subject="Nebenkostenabrechnung 2025",
                  body="Antwort", quote="Zitat", reply_to_message_id="orig")
    return proposals.Proposal(kind="send", reason="Antwort", items=[], draft=proposals.SendDraft(**(fields | overrides)))


@pytest.fixture
def provider(monkeypatch):
    """The provider seam of the flow: ``saved`` stores drafts, ``sent`` must stay untouched."""
    saved = AsyncMock(return_value={"status": "saved"})
    sent = AsyncMock(return_value={"status": "sent"})
    monkeypatch.setattr(proposals.drafts, "save_draft", saved)
    monkeypatch.setattr(proposals.send, "send_message", sent)
    return Mock(saved=saved, sent=sent)


async def test_saving_settles_the_card_with_one_draft_and_sends_nothing(store, fake_store, provider):
    card = await proposals.create_proposal("chat", send_card(store))
    result = await proposals.save_draft(card.id, body="Geänderte Antwort")
    view = proposals.proposal_view(result)
    assert result.proposal_status == "done" and view.result.draft_saved and view.result.done == 1 and view.result.failed == []
    provider.saved.assert_awaited_once()
    provider.sent.assert_not_awaited()
    kwargs = provider.saved.call_args.kwargs
    assert kwargs["to"] == ["info@hv-kurz.example"] and kwargs["quoted"].plain(kwargs["body"]) == "Geänderte Antwort\n\nZitat"
    assert kwargs["reply_to"].id == "orig" and kwargs["forward_of"] is None and kwargs["reply_all"] is False
    # The settled card cannot store a second draft, and it can no longer be sent either.
    with pytest.raises(proposals.ProposalStateError):
        await proposals.save_draft(card.id)
    with pytest.raises(proposals.ProposalStateError):
        await proposals.confirm(card.id, selected_ids=[])
    provider.saved.assert_awaited_once()
    provider.sent.assert_not_awaited()


async def test_sending_a_card_does_not_mark_a_saved_draft(store, provider):
    card = await proposals.create_proposal("chat", send_card(store))
    result = await proposals.confirm(card.id, selected_ids=[])
    assert proposals.proposal_view(result).result.draft_saved is False
    provider.saved.assert_not_awaited()


async def test_provider_error_leaves_the_card_open_and_unchanged(store, fake_store, provider):
    from db.accessors import mail_draft_attachment as draft_attachment
    card = await proposals.create_proposal("chat", send_card(store, mode="new", quote="", reply_to_message_id=None, attachments=[]))
    upload = await draft_attachment.add(proposal_id=card.id, name="Notiz.txt", content_type="text/plain", content=b"hallo")
    fake_store.rows[card.id].proposal_json = send_card(store, mode="new", quote="", reply_to_message_id=None, attachments=[proposals.DraftAttachment(
        id=f"upload-{upload.id}", name="Notiz.txt", size=5, content_type="text/plain", source="uploaded", upload_id=upload.id)]).model_dump_json(context={"storage": True})
    stored = fake_store.rows[card.id].proposal_json
    provider.saved.side_effect = refusal(403)
    with pytest.raises(proposals.DraftSaveError) as failure:
        await proposals.save_draft(card.id, body="Anders", attachment_ids=[f"upload-{upload.id}"])
    assert failure.value.code == "draft_save_failed"
    row = fake_store.rows[card.id]
    assert row.proposal_status == "pending" and row.proposal_json == stored
    assert list(fake_store.draft_attachments) == [upload.id]
    provider.sent.assert_not_awaited()
    # The open card can be saved again, and then stores exactly one draft with its upload.
    provider.saved.side_effect = None
    result = await proposals.save_draft(card.id, attachment_ids=[f"upload-{upload.id}"])
    assert result.proposal_status == "done" and proposals.proposal_view(result).result.draft_saved
    assert [(item.name, item.data) for item in provider.saved.call_args.kwargs["attachments"]] == [("Notiz.txt", b"hallo")]
    assert fake_store.draft_attachments == {}


@pytest.mark.parametrize(("error", "code"), [
    (drafts.DraftsUnsupportedError(), "draft_save_unsupported"),
    (service.CredentialError("expired"), "draft_credentials_invalid"),
    (transport.MailHostNotAllowedError("host"), "host_not_allowed"),
    (attachments.AttachmentUnavailableError(), "attachment_unavailable"),
    (send.SeedAccountError(), "draft_save_failed"),
    (RuntimeError("IMAP command failed"), "draft_save_failed"),
    (refusal(401, {"error": {"code": 401}}), "draft_credentials_invalid"),
    (refusal(400, {"error": "invalid_grant"}), "draft_credentials_invalid"),
    (refusal(403, {"error": {"code": 403}}), "draft_save_failed"),
    (refusal(400, {"error": {"code": "invalidRequest"}}), "draft_save_failed"),
])
async def test_certain_failures_keep_the_card_open_with_their_code(store, fake_store, provider, error, code):
    card = await proposals.create_proposal("chat", send_card(store))
    provider.saved.side_effect = error
    with pytest.raises(proposals.DraftSaveError) as failure:
        await proposals.save_draft(card.id)
    assert failure.value.code == code and fake_store.rows[card.id].proposal_status == "pending"
    provider.sent.assert_not_awaited()


@pytest.mark.parametrize("via", ["gmail", "graph"])
async def test_a_token_the_provider_refuses_asks_for_a_new_sign_in(store, fake_store, monkeypatch, via):
    """The whole path with a fake provider answering 401: a retry would fail the same way."""
    monkeypatch.setattr(service, "load_credentials", AsyncMock(return_value={}))
    if via == "graph":
        store.provider = "microsoft"
    requests = http_fake(monkeypatch, lambda request: httpx.Response(401, json={"error": {"code": 401}}))
    card = await proposals.create_proposal("chat", send_card(store))
    with pytest.raises(proposals.DraftSaveError) as failure:
        await proposals.save_draft(card.id)
    assert failure.value.code == "draft_credentials_invalid" and fake_store.rows[card.id].proposal_status == "pending"
    assert len(requests) == 1 and never_sent(requests)


async def test_a_rejected_token_refresh_asks_for_a_new_sign_in(store, fake_store, monkeypatch):
    """The stored token expired and the token endpoint rejects the refresh: no provider is reached."""
    monkeypatch.setattr(service, "load_credentials", AsyncMock(return_value={"access_token": "old", "refresh_token": "revoked", "expires_at": 0}))
    refresh = AsyncMock(side_effect=refusal(400, {"error": "invalid_grant"}))
    monkeypatch.setattr(providers, "refresh_access_token", refresh)
    client = Mock()
    monkeypatch.setattr(httpx, "AsyncClient", client)
    card = await proposals.create_proposal("chat", send_card(store))
    with pytest.raises(proposals.DraftSaveError) as failure:
        await proposals.save_draft(card.id)
    assert failure.value.code == "draft_credentials_invalid" and fake_store.rows[card.id].proposal_status == "pending"
    refresh.assert_awaited_once()
    client.assert_not_called()


async def test_a_save_without_a_drafts_folder_reopens_the_card_without_the_choice(store, fake_store, provider):
    card = await proposals.create_proposal("chat", send_card(store, draft_save_supported=True))
    provider.saved.side_effect = drafts.DraftsUnsupportedError()
    with pytest.raises(proposals.DraftSaveError) as failure:
        await proposals.save_draft(card.id, body="Anders")
    assert failure.value.code == "draft_save_unsupported"
    row = fake_store.rows[card.id]
    draft = proposals.proposal_view(row).draft
    # Open and otherwise unchanged, but it no longer offers a choice that fails again.
    assert row.proposal_status == "pending" and draft.draft_save_supported is False
    assert draft == send_card(store, draft_save_supported=False).draft
    result = await proposals.confirm(card.id, selected_ids=[])
    assert result.proposal_status == "done"
    provider.sent.assert_awaited_once()


async def test_cards_from_before_the_capability_offer_no_saving(store):
    card = await proposals.create_proposal("chat", send_card(store, draft_save_supported=True))
    stored = json.loads(card.proposal_json)
    del stored["draft"]["draft_save_supported"]
    card.proposal_json = json.dumps(stored)
    assert proposals.proposal_view(card).draft.draft_save_supported is False
    oldest = ChatMessage(conversation_id="chat", role="draft", draft_json=json.dumps(
        {"account_id": store.id, "to": ["toni@example.org"], "subject": "Hallo", "body": "Text"}))
    assert proposals.proposal_view(oldest).draft.draft_save_supported is False


async def test_gateway_timeout_settles_the_card_and_an_unreadable_success_saves_it(store, fake_store, monkeypatch):
    """The whole path with a fake Gmail: neither answer reopens the card for a second draft."""
    monkeypatch.setattr(service, "load_credentials", AsyncMock(return_value={}))
    sent = AsyncMock()
    monkeypatch.setattr(proposals.send, "send_message", sent)
    answers = iter([httpx.Response(504, text="upstream request timeout"), httpx.Response(200, content=b"")])
    requests = http_fake(monkeypatch, lambda request: next(answers))
    new_mail = dict(mode="new", quote="", reply_to_message_id=None)
    card = await proposals.create_proposal("chat", send_card(store, **new_mail))
    result = await proposals.save_draft(card.id)
    view = proposals.proposal_view(result)
    assert result.proposal_status == "failed" and not view.result.draft_saved
    assert [(problem.id, problem.code) for problem in view.result.failed] == [("draft", "draft_save_unconfirmed")]
    with pytest.raises(proposals.ProposalStateError):
        await proposals.save_draft(card.id)
    card = await proposals.create_proposal("chat", send_card(store, **new_mail))
    result = await proposals.save_draft(card.id)
    assert result.proposal_status == "done" and proposals.proposal_view(result).result.draft_saved
    assert [(request.method, request.url.path) for request in requests] == [("POST", "/drafts")] * 2
    sent.assert_not_awaited()


async def test_unconfirmed_save_settles_the_card_instead_of_inviting_a_second_draft(store, fake_store, provider):
    card = await proposals.create_proposal("chat", send_card(store))
    provider.saved.side_effect = drafts.DraftUnconfirmedError()
    result = await proposals.save_draft(card.id)
    view = proposals.proposal_view(result)
    assert result.proposal_status == "failed" and not view.result.draft_saved and view.result.done == 0
    assert [(problem.id, problem.code) for problem in view.result.failed] == [("draft", "draft_save_unconfirmed")]
    with pytest.raises(proposals.ProposalStateError):
        await proposals.save_draft(card.id)
    provider.saved.assert_awaited_once()
    provider.sent.assert_not_awaited()


async def test_a_save_stopped_at_the_provider_and_again_while_it_is_stored_ends_as_unconfirmed(store, fake_store, provider, monkeypatch):
    saving, storing, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    set_proposal = proposals.message_access.set_proposal

    async def held_save(*args, **kwargs):
        saving.set()
        await asyncio.Event().wait()

    async def slow_store(proposal_id, **changes):
        storing.set()
        await release.wait()
        return await set_proposal(proposal_id, **changes)

    provider.saved.side_effect = held_save
    monkeypatch.setattr(proposals.message_access, "set_proposal", slow_store)
    card = await proposals.create_proposal("chat", send_card(store))
    running = asyncio.ensure_future(proposals.save_draft(card.id))
    await saving.wait()
    running.cancel()
    await storing.wait()
    # The second stop arrives while the card's result is written: the write still goes through.
    running.cancel()
    await asyncio.sleep(0)
    assert fake_store.rows[card.id].proposal_status == "running"
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await running
    row = fake_store.rows[card.id]
    view = proposals.proposal_view(row)
    # The provider may hold the draft, so the card neither reopens nor reads as saved.
    assert row.proposal_status == "failed" and not view.result.draft_saved
    assert [(problem.id, problem.code) for problem in view.result.failed] == [("draft", "draft_save_unconfirmed")]
    with pytest.raises(proposals.ProposalStateError):
        await proposals.save_draft(card.id)
    provider.saved.assert_awaited_once()
    provider.sent.assert_not_awaited()


async def test_a_reopening_the_database_refuses_is_logged_and_leaves_the_card_running(store, fake_store, provider, monkeypatch, caplog):
    set_proposal = proposals.message_access.set_proposal
    writes = []

    async def refused_once(proposal_id, **changes):
        writes.append(changes["proposal_status"])
        if len(writes) == 1:
            raise OSError("test-only")
        return await set_proposal(proposal_id, **changes)

    monkeypatch.setattr(proposals.message_access, "set_proposal", refused_once)
    provider.saved.side_effect = refusal(403)
    card = await proposals.create_proposal("chat", send_card(store))
    # The caller hears the failed write, not the provider's refusal: the card is not open again.
    with caplog.at_level(logging.ERROR, logger=proposals.logger.name), pytest.raises(OSError):
        await proposals.save_draft(card.id)
    assert writes == ["pending"] and fake_store.rows[card.id].proposal_status == "running"
    assert f"proposal_end_failed proposal={card.id} kind=send error=OSError" in caplog.text and "test-only" not in caplog.text
    provider.saved.assert_awaited_once()


async def test_a_reopening_stored_without_an_answer_is_not_repeated_over_a_send_that_claimed_the_card(store, fake_store, provider, monkeypatch):
    """A refused save reopens the card. That write is stored, but the database's answer is lost.

    The owner sends from the open card meanwhile. A second write of the reopening would open the
    card again while the send is running, and one more click could send the mail twice.
    """
    set_proposal = proposals.message_access.set_proposal
    writes = []

    async def stored_without_an_answer(proposal_id, **changes):
        writes.append(changes["proposal_status"])
        stored = await set_proposal(proposal_id, **changes)
        if len(writes) == 1:
            # The send's own claim of the reopened card.
            assert await proposals.message_access.claim_proposal(proposal_id) is not None
            raise OSError("test-only")
        return stored

    monkeypatch.setattr(proposals.message_access, "set_proposal", stored_without_an_answer)
    provider.saved.side_effect = refusal(403)
    card = await proposals.create_proposal("chat", send_card(store))
    with pytest.raises(OSError):
        await proposals.save_draft(card.id)
    # One write and no second: the card is still the one the send is running.
    assert writes == ["pending"] and fake_store.rows[card.id].proposal_status == "running"
    provider.saved.assert_awaited_once()


async def test_missing_original_or_account_fails_before_the_provider(store, fake_store, provider):
    card = await proposals.create_proposal("chat", send_card(store))
    del fake_store.messages["orig"]
    with pytest.raises(proposals.DraftSaveError) as failure:
        await proposals.save_draft(card.id)
    assert failure.value.code == "item_gone"
    del fake_store.accounts[store.id]
    with pytest.raises(proposals.DraftSaveError) as failure:
        await proposals.save_draft(card.id)
    assert failure.value.code == "draft_account_gone"
    provider.saved.assert_not_awaited()


async def test_unsupported_and_seed_accounts_fail_before_the_provider(store, fake_store, provider):
    connector = await fake_store.create_account(provider="gmail", auth_type=connectors.CONNECTOR, email_address="studio@example.org")
    card = await proposals.create_proposal("chat", send_card(connector, mode="new", quote="", reply_to_message_id=None))
    with pytest.raises(proposals.DraftSaveError) as failure:
        await proposals.save_draft(card.id)
    assert failure.value.code == "draft_save_unsupported"
    seed = await fake_store.create_account(**GOOGLE)
    del fake_store.accounts[seed.id]
    seed.id = seed_id("account", "privat")
    fake_store.accounts[seed.id] = seed
    card = await proposals.create_proposal("chat", send_card(seed, mode="new", quote="", reply_to_message_id=None))
    with pytest.raises(proposals.DraftSaveError) as failure:
        await proposals.save_draft(card.id)
    assert failure.value.code == "draft_save_failed"
    provider.saved.assert_not_awaited()


def recorded_writes(monkeypatch):
    """The statuses of the card's writes, in order; each one still reaches the store."""
    set_proposal = proposals.message_access.set_proposal
    writes = []

    async def write(proposal_id, **changes):
        writes.append(changes["proposal_status"])
        return await set_proposal(proposal_id, **changes)

    monkeypatch.setattr(proposals.message_access, "set_proposal", write)
    return writes


def newer_card(fake_store):
    fake_store.rows["newer"] = ChatMessage(id="newer", conversation_id="chat", role="proposal", proposal_status="pending")


async def test_a_replaced_card_is_cancelled_in_its_one_final_write(store, fake_store, provider, monkeypatch):
    from db.accessors import mail_draft_attachment as draft_attachment
    card = await proposals.create_proposal("chat", send_card(store, mode="new", quote="", reply_to_message_id=None))
    upload = await draft_attachment.add(proposal_id=card.id, name="Notiz.txt", content_type="text/plain", content=b"hallo")

    async def fail_after_a_newer_card(*args, **kwargs):
        newer_card(fake_store)
        raise RuntimeError("provider refused")

    provider.saved.side_effect = fail_after_a_newer_card
    writes = recorded_writes(monkeypatch)
    with pytest.raises(proposals.ProposalStateError):
        await proposals.save_draft(card.id)
    # The newer card holds the open slot. That was seen before the write: no reopening was tried.
    assert writes == ["cancelled"]
    assert fake_store.rows[card.id].proposal_status == "cancelled" and fake_store.rows["newer"].proposal_status == "pending"
    # A cancelled card releases its uploads.
    assert upload.id not in fake_store.draft_attachments


async def test_a_reopening_refused_for_a_card_that_took_the_slot_meanwhile_is_logged_and_not_written_again(store, fake_store, provider, monkeypatch, caplog):
    open_proposal = proposals.message_access.open_proposal

    async def slot_taken_after_the_look(conversation_id):
        found = await open_proposal(conversation_id)
        newer_card(fake_store)
        return found

    monkeypatch.setattr(proposals.message_access, "open_proposal", slot_taken_after_the_look)
    provider.saved.side_effect = refusal(403)
    writes = recorded_writes(monkeypatch)
    card = await proposals.create_proposal("chat", send_card(store))
    with caplog.at_level(logging.ERROR, logger=proposals.logger.name), pytest.raises(IntegrityError):
        await proposals.save_draft(card.id)
    # The database refused the reopening. No second write follows: the card stays running, for
    # the web app's hint after 15 minutes, and the newer card is untouched.
    assert writes == ["pending"]
    assert fake_store.rows[card.id].proposal_status == "running" and fake_store.rows["newer"].proposal_status == "pending"
    assert f"proposal_end_failed proposal={card.id} kind=send error=IntegrityError" in caplog.text
    provider.saved.assert_awaited_once()


async def test_a_slot_lookup_that_fails_is_logged_and_the_card_is_not_written(store, fake_store, provider, monkeypatch, caplog):
    monkeypatch.setattr(proposals.message_access, "open_proposal", AsyncMock(side_effect=OSError("test-only")))
    provider.saved.side_effect = refusal(403)
    writes = recorded_writes(monkeypatch)
    card = await proposals.create_proposal("chat", send_card(store))
    with caplog.at_level(logging.ERROR, logger=proposals.logger.name), pytest.raises(OSError):
        await proposals.save_draft(card.id)
    # Whether the slot is free is unknown, so the card is neither reopened nor cancelled.
    assert writes == [] and fake_store.rows[card.id].proposal_status == "running"
    assert f"proposal_end_failed proposal={card.id} kind=send error=OSError" in caplog.text and "test-only" not in caplog.text


async def test_only_pending_send_cards_with_known_attachments_can_be_saved(store, fake_store, provider):
    card = await proposals.create_proposal("chat", send_card(store))
    with pytest.raises(proposals.ProposalSelectionError):
        await proposals.save_draft(card.id, attachment_ids=["nope"])
    assert fake_store.rows[card.id].proposal_status == "pending"
    archive = await proposals.create_proposal("chat", proposals.Proposal(kind="archive", reason="Aufräumen", items=[
        proposals.ProposalItem(id="orig", kind="mail", title="Mail", subtitle="")]))
    with pytest.raises(proposals.ProposalSelectionError):
        await proposals.save_draft(archive.id)
    with pytest.raises(proposals.ProposalNotFoundError):
        await proposals.save_draft("missing")
    provider.saved.assert_not_awaited()


async def test_revoked_or_ungranted_context_cannot_save(store, fake_store, provider, monkeypatch):
    from db.accessors import chat_settings
    card = await proposals.create_proposal("chat", send_card(store))
    claim = AsyncMock(side_effect=chat_settings.AccountNotGranted)
    monkeypatch.setattr(proposals.message_access, "claim_proposal", claim)
    with pytest.raises(proposals.ProposalContextRevokedError):
        await proposals.save_draft(card.id)
    # The claim is bound to the sender account and the original mail, like a send.
    assert claim.await_args.kwargs == {"required_accounts": {store.id}, "mail_ids": {"orig"}, "operation": "save_draft"}
    provider.saved.assert_not_awaited()


# --- route ---------------------------------------------------------------------------


@pytest.fixture
def client(store):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from api.routers.api.v1.chat.proposals import router
    app = FastAPI()
    app.include_router(router, prefix="/proposals")
    return TestClient(app)


async def test_route_saves_the_draft_and_returns_the_settled_card(client, store, provider):
    card = await proposals.create_proposal("chat", send_card(store))
    response = client.post(f"/proposals/{card.id}/save-draft", json={"body": "Antwort"})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["proposal_status"] == "done" and body["proposal"]["result"]["draft_saved"] is True
    provider.sent.assert_not_awaited()
    assert client.post(f"/proposals/{card.id}/save-draft", json={}).status_code == 409


async def test_route_answers_a_provider_error_with_its_code_and_keeps_the_card(client, store, fake_store, provider):
    card = await proposals.create_proposal("chat", send_card(store))
    provider.saved.side_effect = RuntimeError("provider refused")
    response = client.post(f"/proposals/{card.id}/save-draft", json={})
    assert response.status_code == 502 and response.json()["detail"]["code"] == "draft_save_failed"
    assert fake_store.rows[card.id].proposal_status == "pending"
    provider.saved.side_effect = drafts.DraftsUnsupportedError()
    response = client.post(f"/proposals/{card.id}/save-draft", json={})
    assert response.status_code == 409 and response.json()["detail"]["code"] == "draft_save_unsupported"
    provider.sent.assert_not_awaited()


async def test_route_rejects_unknown_fields_and_missing_cards(client, store, provider):
    card = await proposals.create_proposal("chat", send_card(store))
    assert client.post(f"/proposals/{card.id}/save-draft", json={"selected_ids": []}).status_code == 422
    assert client.post("/proposals/missing/save-draft", json={}).status_code == 404
    provider.saved.assert_not_awaited()


@pytest.mark.parametrize("save", [False, True])
async def test_chat_card_keeps_html_through_edit_and_claim(store, fake_store, monkeypatch, save):
    from datetime import date
    from api.mail.agent_tools import TurnContext, execute_tool

    mail = fake_store.messages["orig"]
    mail.account_id = store.id
    mail.html_status = "available"
    mail.body_html = "<table><tr><td>Original</td></tr></table>"
    monkeypatch.setattr(service, "load_credentials", AsyncMock(return_value={}))
    requests = http_fake(monkeypatch, lambda request: httpx.Response(200, json={"id": "result"}))
    outcome = await execute_tool("create_draft", {
        "mode": "forward", "reply_to_message_id": mail.id, "to": ["reader@example.org"], "body": "Old",
    }, TurnContext("chat", None, date.today(), account_ids=[store.id]))
    card = outcome.proposal_message
    assert proposals.proposal_view(card).draft.quote_format == "html"
    assert "<table>" not in card.proposal_json and not requests
    if save:
        result = await proposals.save_draft(card.id, body="Edited")
    else:
        result = await proposals.confirm(card.id, selected_ids=[], body="Edited")
    assert result.proposal_status == "done"
    request, = requests
    assert request.url.path == ("/drafts" if save else "/messages/send")
    payload = json.loads(request.content)
    encoded = (payload["message"] if save else payload)["raw"]
    mime = message_from_bytes(base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)))
    html, = [part.get_payload(decode=True) for part in mime.walk() if part.get_content_type() == "text/html"]
    assert b"<div>Edited</div>" in html and b"<blockquote><table>" in html and b"Old" not in html


@pytest.mark.parametrize("operation", ["confirm", "save-draft"])
@pytest.mark.parametrize("error,code", [
    (service.CredentialError("private diagnostic"), "credentials_invalid"),
    (refusal(401), "credentials_invalid"),
    (refusal(400, {"error": "invalid_grant"}), "credentials_invalid"),
    (httpx.ReadTimeout("private diagnostic"), "provider_timeout"),
    (refusal(429), "provider_rate_limited"),
    (refusal(503), "quote_read_failed"),
])
async def test_original_read_failure_preserves_card_and_upload_for_retry(
        client, store, fake_store, monkeypatch, operation, error, code, caplog):
    from api.mail import original as source, quotes

    mail = fake_store.messages["orig"]
    mail.account_id, mail.html_status = store.id, "pending"
    card = await proposals.create_proposal("chat", send_card(store, quote=send.quote_original(mail),
                                           quote_format="source", quote_revision=quotes.revision(mail)))
    upload = await proposals.draft_attachment_access.add(proposal_id=card.id, name="Note.txt", content_type="text/plain", content=b"Note")
    view = proposals.proposal_view(card)
    view.draft.attachments.append(proposals.DraftAttachment(
        id="upload", name="Note.txt", source="uploaded", upload_id=upload.id))
    stored = card.proposal_json = view.model_dump_json(context={"storage": True})
    read = AsyncMock(side_effect=[error, (b"Content-Type: text/html\r\n\r\n<p>Original</p>", False)])
    monkeypatch.setattr(source, "fetch_raw", read)
    monkeypatch.setattr(service, "load_credentials", AsyncMock(return_value={}))
    requests = http_fake(monkeypatch, lambda request: httpx.Response(200, json={"id": "result"}))
    fields = {"attachment_ids": ["upload"], "body": "Edited"}
    if operation == "confirm":
        fields["selected_ids"] = []
    elif code == "credentials_invalid":
        code = "draft_credentials_invalid"
    path = f"/proposals/{card.id}/{operation}"
    response = client.post(path, json=fields)
    assert response.is_error and response.json()["detail"]["code"] == code
    assert "private diagnostic" not in response.text + caplog.text
    assert card.proposal_status == "pending" and card.proposal_json == stored
    assert upload.id in fake_store.draft_attachments and not requests
    assert client.post(path, json=fields).json()["proposal_status"] == "done"
    assert client.post(path, json=fields).status_code == 409
    assert read.await_count == 2 and not fake_store.draft_attachments
    assert [r.url.path for r in requests] == ["/messages/send" if operation == "confirm" else "/drafts"]


async def test_image_preview_requires_live_context_and_matching_original(store, fake_store, monkeypatch):
    from fastapi import Response
    from api.mail import original as source, quotes
    from api.routers.api.v1.mail.messages import quote_images

    mail = fake_store.messages["orig"]
    mail.account_id, mail.html_status = store.id, "available"
    mail.body_html = '<img src="cid:missing">'
    revision = quotes.revision(mail)
    card = await proposals.create_proposal("chat", send_card(store, quote=send.quote_original(mail),
                                           quote_format="html", quote_revision=revision), context_id="turn")
    read = AsyncMock(return_value=(b"Subject: original\r\n\r\nbody", False))
    monkeypatch.setattr(source, "fetch_raw", read)
    live = AsyncMock(return_value=False)
    monkeypatch.setattr(proposals.context_access, "is_live", live)
    assert await quote_images(mail.id, revision, Response(), card.id) == "unknown"
    live.return_value = True
    context = Mock(conversation_id="chat", revoked=False, account_scope_json='{"account_ids":[]}')
    monkeypatch.setattr(proposals.context_access, "get_context", AsyncMock(return_value=context))
    assert await quote_images(mail.id, revision, Response(), card.id) == "unknown"
    context.account_scope_json = json.dumps({"account_ids": [store.id]})
    assert await quote_images(mail.id, "stale", Response(), card.id) == "unknown"
    read.assert_not_awaited()
    assert await quote_images(mail.id, revision, Response(), card.id) == "omitted"
    assert card.proposal_status == "pending"
    card.proposal_status = "running"
    assert await quote_images(mail.id, revision, Response(), card.id) == "unknown"
    read.assert_awaited_once()


@pytest.mark.parametrize("operation", ["confirm", "save-draft"])
async def test_forward_after_throttled_file_read_rechecks_grant_and_respects_deselection(
        client, store, fake_store, monkeypatch, operation):
    from email.message import EmailMessage
    from db.accessors import chat_settings
    from api.mail import original as source, quotes

    mail = fake_store.messages["orig"]
    mail.account_id, mail.html_status = store.id, "available"
    mail.body_html = '<b>Original</b><img src="cid:picture">'
    raw = EmailMessage()
    raw.set_content(mail.body_html, subtype="html")
    raw.add_related(b"GIF89aimage", maintype="image", subtype="gif", filename="picture.gif",
                    disposition="inline", cid="<picture>")
    read = AsyncMock(return_value=(raw.as_bytes(), False))
    monkeypatch.setattr(source, "fetch_raw", read)
    fetch = AsyncMock(side_effect=refusal(429))
    monkeypatch.setattr(attachments, "fetch_original", fetch)
    monkeypatch.setattr(service, "load_credentials", AsyncMock(return_value={}))
    requests = http_fake(monkeypatch, lambda request: httpx.Response(200, json={"id": "result"}))
    card = await proposals.create_proposal("chat", send_card(
        store, mode="forward", quote=send.quote_original(mail), quote_format="html", quote_revision=quotes.revision(mail),
        attachments=[proposals.DraftAttachment(id="picture", name="picture.gif", source="original")]))
    path = f"/proposals/{card.id}/{operation}"
    fields = {"selected_ids": []} if operation == "confirm" else {}
    first = client.post(path, json={**fields, "attachment_ids": ["picture"]})
    assert first.status_code == 429 and first.json()["detail"]["code"] == "provider_rate_limited"
    assert card.proposal_status == "pending" and not requests
    with monkeypatch.context() as revoked:
        revoked.setattr(proposals.message_access, "claim_proposal", AsyncMock(side_effect=chat_settings.AccountNotGranted))
        assert client.post(path, json=fields).json()["detail"]["code"] == "proposal_context_revoked"
    read.assert_not_awaited()
    assert client.post(path, json=fields).json()["proposal_status"] == "done"
    fetch.assert_awaited_once()
    request, = requests
    payload = json.loads(request.content)
    encoded = (payload["message"] if operation == "save-draft" else payload)["raw"]
    mime = message_from_bytes(base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)))
    assert [part.get_content_type() for part in mime.walk()] == ["multipart/alternative", "text/plain", "text/html"]
    html = mime.get_payload(1).get_payload(decode=True)
    assert b"<b>Original</b>" in html and b"cid:picture" not in html
