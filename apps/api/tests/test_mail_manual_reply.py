"""Owner-written replies use the actual MIME builder but never contact a provider."""

import asyncio
import json
import smtplib
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from db.accessors import agent_access, mail_action, mail_insight, mail_reference_snapshot
from db.models.mail_account import MailAccount
from db.models.mail_message import MailMessage
from sqlalchemy.exc import IntegrityError

from api.mail import attachments, original, replies, send, service, transport
from api.mail.seed_ids import SEED_ACCOUNT_IDS

PATH = "/api/v1/mail/messages/original"


@pytest.fixture
def smtp(fake_store, monkeypatch):
    monkeypatch.setattr(mail_insight, "get_for_messages", AsyncMock(return_value={}))
    account = MailAccount(id="account", auth_type="imap_password", provider="imap", email_address="me@example.org")
    fake_store.accounts[account.id] = account
    fake_store.messages["original"] = MailMessage(
        id="original", account_id=account.id, provider_uid="1", subject="Meeting", body_text="Original text", html_status="absent",
        sender="Alex", sender_address="alex@example.org", reply_to_json='["team@example.org"]',
        recipients_json='["ME@example.org", "other@example.org"]', cc_json='["OTHER@example.org", "team@example.org"]',
        rfc_message_id="current@example.org", references="<earlier@example.org>",
    )
    server = Mock()
    server.send_message.return_value = {}
    monkeypatch.setattr(transport, "open_smtp", Mock(return_value=server))
    monkeypatch.setattr(transport, "check_mail_host", AsyncMock())
    monkeypatch.setattr(service, "load_credentials", AsyncMock(return_value={"smtp_host": "smtp.example.org"}))
    monkeypatch.setattr(service, "imap_password", AsyncMock(return_value=str(uuid4())))
    return server


def form(client, **changes):
    draft = client.get(PATH).json()["reply"]
    return {"body": "My answer", "request_id": str(uuid4()), "revision": draft["revision"], "mode": "reply", **changes}


def submit(client, fields, *files, **kwargs):
    parts = [(key, (None, value)) for key, value in fields.items()]
    return client.post(PATH + "/reply", files=parts + [("files", file) for file in files], **kwargs)


@pytest.mark.parametrize("mode", ["reply", "reply_all"])
def test_preview_matches_mime_and_request_replay(client, fake_store, smtp, mode, caplog):
    preview = client.get(PATH).json()["reply"]
    assert preview["to"] == ["team@example.org"]
    assert preview["cc"] == ["alex@example.org", "other@example.org"]
    assert preview["quote"] == "Alex schrieb:\n> Original text"
    fields = form(client, mode=mode)
    file = ("private.txt", b"private bytes", "text/plain")
    for _ in range(2):
        assert submit(client, fields, file).json() == {"status": "sent"}
    assert submit(client, {**fields, "body": "Changed"}, file).status_code == 409
    assert submit(client, fields, ("private.txt", b"changed", "text/plain")).status_code == 409
    smtp.send_message.assert_called_once()
    mime = smtp.send_message.call_args.args[0]
    assert smtp.send_message.call_args.kwargs["to_addrs"] == preview["to"] + (preview["cc"] if mode == "reply_all" else [])
    assert mime["Subject"] == preview["subject"] == "Re: Meeting"
    assert mime["In-Reply-To"] == "<current@example.org>"
    assert mime["References"] == "<earlier@example.org> <current@example.org>"
    assert mime.get_body().get_content() == fields["body"] + "\n\n" + preview["quote"] + "\n"
    assert next(mime.iter_attachments()).get_payload(decode=True) == file[1]
    row, = fake_store.actions.values()
    assert row.undone_at is not None
    for private in ("example.org", "private.txt", "My answer", "private bytes", "Original text"):
        assert private not in caplog.text + row.previous_json


def test_legacy_sender_only_no_reply_all_or_self_reply(client, fake_store, smtp):
    message = fake_store.messages["original"]
    message.reply_to_json = ""
    message.cc_json = "[]"
    message.recipients_json = '["me@example.org"]'
    assert client.get(PATH).json()["reply"]["cc"] == []
    assert submit(client, form(client, mode="reply_all")).status_code == 409
    assert submit(client, form(client)).json() == {"status": "sent"}
    assert smtp.send_message.call_args.kwargs["to_addrs"] == ["alex@example.org"]
    message.sender_address = "ME@example.org"
    assert client.get(PATH).json()["reply"] is None


def test_changed_envelope_extra_fields_and_empty_body_never_send(client, fake_store, smtp):
    fields = form(client)
    for extra in ({"body": " "}, {"to": "other@example.org"}, {"subject": "changed"}, {"mode": "new"}):
        assert submit(client, {**fields, **extra}).status_code == 422
    fake_store.messages["original"].reply_to_json = "[]"
    assert submit(client, fields).status_code == 409
    smtp.send_message.assert_not_called()


def test_agent_cannot_send_or_read_preview(client, smtp, monkeypatch):
    monkeypatch.setattr(agent_access, "is_enabled", AsyncMock(return_value=True))
    headers = {"x-api-key": str(uuid4())}
    assert client.get(PATH, headers=headers).json()["reply"] is None
    response = submit(client, form(client), headers=headers)
    assert response.status_code == 403
    assert response.json()["detail"] == "agent_operation_refused"
    smtp.send_message.assert_not_called()


@pytest.mark.parametrize("case", ["seed", "reference", "unverified"])
def test_unavailable_message_never_dispatches(client, fake_store, smtp, monkeypatch, case):
    fields = form(client)
    message = fake_store.messages["original"]
    if case == "seed":
        account = fake_store.accounts.pop(message.account_id)
        account.id = message.account_id = next(iter(SEED_ACCOUNT_IDS))
        fake_store.accounts[account.id] = account
    elif case == "reference":
        monkeypatch.setattr(mail_reference_snapshot, "read", AsyncMock(return_value=fake_store.messages.pop("original")))
    else:
        message.unverified_connector = True
    assert client.get(PATH).json()["reply"] is None
    assert submit(client, fields).status_code in (404, 409)
    smtp.send_message.assert_not_called()


@pytest.mark.parametrize(("files", "status"), [
    ([b""], 422), ([b"1234"], 413), ([b"123", b"12"], 413), ([b"1"] * 3, 422),
])
def test_file_limits_stop_the_whole_send(client, smtp, monkeypatch, files, status):
    monkeypatch.setattr(attachments, "limits", lambda: (3, 2, 4))
    assert submit(client, form(client), *(("a.txt", data) for data in files)).status_code == status
    smtp.send_message.assert_not_called()


@pytest.mark.parametrize(("failure", "status"), [
    (smtplib.SMTPServerDisconnected(), "unconfirmed"),
    (smtplib.SMTPDataError(550, b"refused"), "failed"),
])
def test_uncertain_and_refused_sends_replay_without_dispatch(client, smtp, failure, status):
    smtp.send_message.side_effect = failure
    fields = form(client)
    for _ in range(2):
        assert submit(client, fields).json() == {"status": status}
    smtp.send_message.assert_called_once()


def test_concurrent_insert_loser_sees_open_receipt(client, fake_store, smtp, monkeypatch):
    async def lost_race(row):
        fake_store.actions[row.id] = row
        assert json.loads(row.previous_json)["status"] == "unconfirmed"
        raise IntegrityError(None, None, Exception())

    monkeypatch.setattr(mail_action, "save", lost_race)
    assert submit(client, form(client)).json() == {"status": "unconfirmed"}
    smtp.send_message.assert_not_called()


def test_partial_smtp_acceptance_never_retries_or_logs_the_refused_address(client, smtp, caplog):
    smtp.send_message.return_value = {"other@example.org": (550, b"private diagnostic")}
    fields = form(client, mode="reply_all")
    for _ in range(2):
        assert submit(client, fields).json() == {"status": "unconfirmed"}
    smtp.send_message.assert_called_once()
    assert "private diagnostic" not in caplog.text
    assert "other@example.org" not in caplog.text


@pytest.mark.anyio
async def test_cancellation_after_acceptance_still_persists_the_result(fake_store, smtp, monkeypatch):
    draft = replies.preview(fake_store.messages["original"], fake_store.accounts["account"])
    request = replies.ReplyRequest(request_id=uuid4(), revision=draft.revision, mode="reply", body="My reply")

    async def accepted(*args, **kwargs):
        asyncio.current_task().cancel()
        return {"status": "sent"}

    async def save(row):
        await asyncio.sleep(0)
        fake_store.actions[row.id] = row.model_copy()

    monkeypatch.setattr(mail_action, "save", save)
    dispatch = AsyncMock(side_effect=accepted)
    monkeypatch.setattr(send, "send_message", dispatch)
    with pytest.raises(asyncio.CancelledError):
        await asyncio.create_task(replies.submit("original", request, []))
    assert (await replies.submit("original", request, [])).status == "sent"
    dispatch.assert_awaited_once()


def test_receipt_write_failure_keeps_acceptance_and_blocks_replay(client, fake_store, smtp, monkeypatch):
    async def save(row):
        if row.id in fake_store.actions:
            raise RuntimeError()
        fake_store.actions[row.id] = row.model_copy()

    monkeypatch.setattr(mail_action, "save", save)
    fields = form(client)
    assert submit(client, fields).json() == {"status": "sent"}
    assert submit(client, fields).json() == {"status": "unconfirmed"}
    smtp.send_message.assert_called_once()


def test_changed_html_requires_a_fresh_preview_and_failed_reads_replay_without_sending(client, fake_store, smtp, monkeypatch):
    message = fake_store.messages["original"]
    message.html_status = "available"
    message.body_html = "<p>First</p>"
    fields = form(client)
    message.body_html = '<img src="cid:missing">'
    assert submit(client, fields).status_code == 409
    read = AsyncMock(side_effect=TimeoutError())
    monkeypatch.setattr(original, "fetch_raw", read)
    fields = form(client)
    for _ in range(2):
        assert submit(client, fields).json() == {"status": "provider_timeout"}
    read.assert_awaited_once()
    smtp.send_message.assert_not_called()


def test_inline_check_is_browser_only_bound_to_preview_and_has_no_send_effect(client, fake_store, smtp, monkeypatch):
    message = fake_store.messages["original"]
    message.html_status = "available"
    message.body_html = '<p>Table</p><img src="cid:gone">'
    get = PATH + "/quote-images"
    revision = form(client)["revision"]
    read = AsyncMock(side_effect=[(b"Subject: original\r\n\r\nbody", False), TimeoutError()])
    monkeypatch.setattr(original, "fetch_raw", read)
    monkeypatch.setattr(agent_access, "is_enabled", AsyncMock(return_value=True))
    params = {"revision": revision}
    assert client.get(get, headers={"x-api-key": str(uuid4())}, params=params).status_code == 403
    read.assert_not_awaited()
    result = client.get(get, params=params)
    assert result.json() == "omitted" and result.headers["cache-control"] == "no-store"
    assert client.get(get, params=params).json() == "provider_timeout"
    message.body_html = '<img src="cid:different">'
    assert client.get(get, params=params).json() == "unknown"
    message.body_html = "<b>Text</b>"
    assert client.get(get, params={"revision": form(client)["revision"]}).json() == "checked"
    assert read.await_count == 2 and not fake_store.actions
    smtp.send_message.assert_not_called()


def test_oversized_quote_returns_the_same_size_refusal_on_replay(client, fake_store, smtp, monkeypatch):
    from api.mail import quotes

    message = fake_store.messages["original"]
    message.html_status = "too_large"
    raw = b"Content-Type: text/html; charset=UTF-8\r\n\r\n<p>Original</p>"
    read = AsyncMock(return_value=(raw, False))
    monkeypatch.setattr(original, "fetch_raw", read)
    monkeypatch.setattr(quotes, "_MAX_HTML", len("<p>Original</p>") - 1)
    fields = form(client)
    for _ in range(2):
        result = submit(client, fields)
        assert result.status_code == 413
        assert result.json()["detail"]["code"] == "quote_too_large"
    read.assert_awaited_once()
    assert len(fake_store.actions) == 1
    smtp.send_message.assert_not_called()


def test_outlook_preview_warns_about_provider_quote_without_fetching_original(client, fake_store, smtp, monkeypatch):
    fake_store.accounts["account"].provider = "microsoft"
    message = fake_store.messages["original"]
    message.html_status = "available"
    message.body_html = '<p>Table</p><img src="cid:image">'
    revision = form(client)["revision"]
    read = AsyncMock()
    monkeypatch.setattr(original, "fetch_raw", read)
    assert client.get(PATH + "/quote-images", params={"revision": "stale"}).json() == "unknown"
    assert client.get(PATH + "/quote-images", params={"revision": revision}).json() == "outlook"
    read.assert_not_awaited()
    smtp.send_message.assert_not_called()
