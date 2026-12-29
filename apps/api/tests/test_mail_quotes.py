"""Outbound quote fidelity and refusal paths, with synthetic MIME and Graph drafts."""

import base64
import imaplib
import json
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import httpx
import pytest
from db.models.mail_account import MailAccount
from db.models.mail_message import MailMessage

from api.mail import attachments, connectors, drafts, original, proposals, quotes, replies, send, service, transport

pytestmark = pytest.mark.anyio
PNG = b"\x89PNG\r\n\x1a\nsynthetic"
OWNER = "Me <b> & you\nSecond line"
HTML = """<html><head><style>body{display:none}</style></head><body>
<table cellpadding="4"><tr><td style="color: red;position:fixed;background:url(bad);width:expression(bad)">
<a href="https://example.org/page" onclick="bad()">Link</a><img src="cid:picture" onerror="bad()">
</td></tr></table><a href="java&#x73;cript:bad()">Unsafe</a><script>bad()</script>
<form action="https://example.org"><input value="bad"></form><iframe srcdoc="bad"></iframe>
<svg onload="bad()"></svg><img src="data:text/html,bad"></body></html>"""


def source(picture=PNG):
    mail = EmailMessage()
    mail.set_content("Text")
    mail.add_alternative(HTML, subtype="html")
    html = mail.get_payload()[1]
    if picture:
        html.add_related(picture, maintype="image", subtype="png", cid="<picture>", filename="logo.png", disposition="inline")
    html.add_related(PNG, maintype="image", subtype="png", cid="<other>")
    mail.add_attachment(b"private", maintype="application", subtype="pdf", filename="other.pdf")
    return mail.as_bytes()


def message(status="available"):
    return MailMessage(id="m", account_id="a", provider_uid="original", html_status=status,
                       sender="Alex <alex@example.org>", sender_address="alex@example.org",
                       body_text="Text", body_html=HTML if status == "available" else None)


def args(mode, mail):
    return dict(to=["reader@example.org"], subject="Test", body=OWNER, reply_all=mode == "reply_all",
                reply_to=mail if mode != "forward" else None, forward_of=mail if mode == "forward" else None,
                credentials={"imap_host": "imap.example.org", "smtp_host": "smtp.example.org"})


def http(monkeypatch, handler):
    client = httpx.AsyncClient(base_url="https://mail.example.org", transport=httpx.MockTransport(handler))
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: client)
    monkeypatch.setattr(service, "valid_access_token", AsyncMock(return_value=str(uuid4())))


def mail_servers(monkeypatch):
    smtp, imap = Mock(), Mock()
    smtp.esmtp_features = {}
    imap.capabilities = ()
    imap.login.return_value = imap.append.return_value = ("OK", [])
    imap.list.return_value = ("OK", [b'(\\Drafts) "/" "Drafts"'])
    monkeypatch.setattr(transport, "open_smtp", lambda *a, **kw: smtp)
    monkeypatch.setattr(transport, "open_imap", lambda *a: imap)
    monkeypatch.setattr(transport, "check_mail_host", AsyncMock())
    monkeypatch.setattr(service, "imap_password", AsyncMock(return_value=str(uuid4())))
    return smtp, imap


def delivered_mime(provider, save, requests, smtp, imap):
    if provider == "google":
        request, = requests
        assert request.url.path == ("/drafts" if save else "/messages/send")
        payload = json.loads(request.content)
        encoded = (payload["message"] if save else payload)["raw"]
        raw = base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4))
    elif save:
        smtp.send_message.assert_not_called()
        raw = imap.append.call_args.args[-1]
    else:
        imap.append.assert_not_called()
        raw = smtp.send_message.call_args.args[0].as_bytes()
    return BytesParser(policy=policy.default).parsebytes(raw)


def check_html(html):
    assert html.startswith("<div>Me &lt;b&gt; &amp; you<br>Second line</div>")
    assert '<table cellpadding="4">' in html and 'style="color: red"' in html
    assert 'href="https://example.org/page"' in html and 'src="cid:picture"' in html
    for unsafe in ("bad", "script", "iframe", "onclick", "onerror", "<form", "position:", "data:", "<style", "<svg"):
        assert unsafe not in html.lower()


@pytest.mark.parametrize("provider,save", [("google", False), ("google", True), ("imap", False), ("imap", True)])
@pytest.mark.parametrize("mode", ["reply", "reply_all", "forward"])
async def test_mime_send_and_saved_draft(monkeypatch, provider, save, mode):
    account = MailAccount(id="a", provider=provider, email_address="owner@example.org")
    mail = message("too_large" if mode == "forward" else "available")
    read = AsyncMock(return_value=(source(), False))
    monkeypatch.setattr(original, "fetch_raw", read)
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(200, json={"id": "result"})

    http(monkeypatch, handler)
    smtp, imap = mail_servers(monkeypatch)
    files = [attachments.ResolvedAttachment("note.txt", "text/plain", b"upload")]
    monkeypatch.setattr(attachments, "limits", lambda: (len(PNG), 10, len(PNG) + len(files[0].data)))
    if mode == "forward":
        files.append(attachments.ResolvedAttachment("logo.png", "image/png", PNG, original=True))
    await (drafts.save_draft if save else send.send_message)(account, **args(mode, mail), attachments=files)
    read.assert_awaited_once_with(account, mail, exact=True, max_bytes=attachments.MAX_FETCH_BYTES)
    mime = delivered_mime(provider, save, requests, smtp, imap)
    assert [part.get_content_type() for part in mime.walk()] == [
        "multipart/mixed", "multipart/alternative", "text/plain", "multipart/related", "text/html", "image/png", "text/plain"]
    _, _, plain, _, rich, image, upload = mime.walk()
    assert plain.get_content().replace("\r\n", "\n") == OWNER + "\n\n" + send.quote_original(mail) + "\n"
    check_html(rich.get_content())
    assert "Alex &lt;alex@example.org&gt; schrieb:</div><blockquote>" in rich.get_content()
    assert image["Content-ID"] == "<picture>" and image.get_content_disposition() == "inline"
    assert image.get_content() == PNG and upload.get_filename() == "note.txt"


@pytest.mark.parametrize("save", [True, False])
@pytest.mark.parametrize("mode", ["reply", "reply_all", "forward"])
async def test_graph_keeps_sanitized_provider_body_and_only_referenced_inline_images(monkeypatch, mode, save):
    requests = []
    body = {"contentType": "html", "content": HTML.replace("<body>", "<body>Provider attribution")}

    def handler(request):
        requests.append(request)
        if request.url.path.startswith("/me/messages/original/"):
            return httpx.Response(201, json={"id": "draft", **({} if save else {"body": body})})
        if request.url.path.endswith("/attachments"):
            return httpx.Response(200, json={"value": [
                {"id": "inline", "contentId": "picture", "isInline": True, "contentType": "image/png",
                 "contentBytes": base64.b64encode(PNG).decode()},
                {"id": "unrelated", "contentId": "other", "isInline": True, "contentType": "image/png"},
                {"id": "private", "isInline": False, "contentId": "picture"},
            ]})
        if request.method == "GET":
            assert request.url.params["$select"] == "body"
            return httpx.Response(200, json={"body": body})
        return httpx.Response(204)

    http(monkeypatch, handler)
    account = MailAccount(id="a", provider="microsoft")
    files = [attachments.ResolvedAttachment("logo.png", "image/png", PNG, attachment_id="old", inline_cid="picture")]
    await (drafts.save_draft if save else send.send_message)(
        account, **args(mode, message("pending")), attachments=files if mode == "forward" else [])
    assert not any(r.method == "POST" and r.url.path.endswith("/attachments") for r in requests)
    patch, = [json.loads(r.content) for r in requests if r.method == "PATCH"]
    assert patch["body"]["contentType"] == "HTML"
    html = patch["body"]["content"]
    check_html(html)
    assert "Provider attribution" in html and "schrieb" not in html
    assert patch["bccRecipients"] == []
    assert [r.url.path.split("/")[-1] for r in requests if r.method == "DELETE"] == ["unrelated", "private"]
    assert sum(r.url.path.endswith("/send") for r in requests) == int(not save)


@pytest.mark.parametrize("save", [True, False])
@pytest.mark.parametrize("failure", ["missing", "text"])
async def test_graph_never_dispatches_a_broken_quote(monkeypatch, failure, save):
    requests = []

    def handler(request):
        requests.append(request)
        if request.url.path.endswith("/createReply"):
            body = {"contentType": "text" if failure == "text" else "html", "content": HTML}
            return httpx.Response(201, json={"id": "draft", "body": None if failure == "missing" else body})
        if request.method == "GET":
            return httpx.Response(200, json={})
        return httpx.Response(204)

    http(monkeypatch, handler)
    with pytest.raises(quotes.QuoteUnavailable):
        await (drafts.save_draft if save else send.send_message)(MailAccount(id="a", provider="microsoft"), **args("reply", message()))
    assert not any(r.url.path.endswith("/send") for r in requests)
    assert requests[-1].method == "DELETE" and requests[-1].url.path == "/me/messages/draft"


@pytest.mark.parametrize("case", ["truncated", "other_account", "changed", "html_changed"])
async def test_send_and_save_card_fail_before_dispatch(monkeypatch, case, caplog):
    account = MailAccount(id="a", provider="google")
    mail = message()
    card = proposals.SendDraft(account_id="a", mode="forward", body=OWNER, quote=send.quote_original(mail),
                               quote_format="html", quote_revision=quotes.revision(mail), to=["reader@example.org"], cc=[], subject="Test", reply_to_message_id="m")
    if case == "other_account":
        mail.account_id = "other"
    if case == "html_changed":
        mail.body_html = "<p>Other</p>"
    if case == "changed":
        mail.body_text = "Changed"
    read = AsyncMock(return_value=(source(), case == "truncated"))
    monkeypatch.setattr(original, "fetch_raw", read)
    monkeypatch.setattr(proposals.account_access, "get_account", AsyncMock(return_value=account))
    monkeypatch.setattr(proposals.mail_access, "get_message", AsyncMock(return_value=mail))
    monkeypatch.setattr(service, "load_credentials", AsyncMock(return_value={}))
    dispatch = AsyncMock()
    monkeypatch.setattr(service, "valid_access_token", dispatch)
    result = proposals.ProposalResult()
    await proposals._send(card, result)
    code = "quote_too_large" if case == "truncated" else "quote_unavailable"
    assert [item.code for item in result.failed] == [code]
    with pytest.raises(proposals.DraftSaveError) as error:
        await proposals._store_draft(card)
    assert error.value.code == code
    if case in {"other_account", "changed", "html_changed"}:
        read.assert_not_awaited()
    else:
        assert read.await_count == 2
    dispatch.assert_not_awaited()
    assert "example.org" not in caplog.text and OWNER not in caplog.text


async def test_cached_html_and_connector_plain_quote_need_no_provider_read(monkeypatch):
    read = AsyncMock()
    monkeypatch.setattr(original, "fetch_raw", read)
    mail = message()
    mail.body_html = "<b>Cached</b>"
    account = MailAccount(id="a", provider="google", email_address="owner@example.org")
    preview = replies.preview(mail, account)
    assert preview.quote_format == "html" and "Cached" not in preview.model_dump_json()
    mime = await send._message(account, to=preview.to, cc=[], subject="Test", body=OWNER, reply_to=mail)
    assert "<blockquote><b>Cached</b></blockquote>" in mime.get_body().get_content()
    account.auth_type = connectors.CONNECTOR
    plain = replies.preview(mail, account)
    assert plain.quote_format == "plain" and preview.revision != plain.revision
    call = AsyncMock()
    monkeypatch.setattr(connectors, "call_write_tool", call)
    await send.send_message(account, **args("reply", mail))
    assert call.await_args.args[2]["body"] == OWNER + "\n\n" + plain.quote
    read.assert_not_awaited()


@pytest.mark.parametrize("status", ["pending", "too_large"])
async def test_plain_source_only_suffices_when_html_was_not_promised(monkeypatch, status):
    plain = EmailMessage()
    plain.set_content("Text")
    monkeypatch.setattr(original, "fetch_raw", AsyncMock(return_value=(plain.as_bytes(), False)))
    mail = message(status)
    account = MailAccount(id="a", provider="google", email_address="owner@example.org")
    build = send._message(account, to=["reader@example.org"], cc=[], subject="Test", body=OWNER, reply_to=mail)
    if status == "pending":
        mime = await build
        assert mime.get_content_type() == "text/plain"
        assert mime.get_content() == OWNER + "\n\n" + send.quote_original(mail) + "\n"
    else:
        with pytest.raises(quotes.QuoteUnavailable):
            await build


@pytest.mark.parametrize("limits", [(1, 10, 100), (100, 0, 100), (100, 10, 1)])
async def test_inline_limits_apply_to_mime_and_graph(monkeypatch, limits):
    monkeypatch.setattr(attachments, "limits", lambda: limits)
    monkeypatch.setattr(original, "fetch_raw", AsyncMock(return_value=(source(), False)))
    mail = message()
    account = MailAccount(id="a", provider="google")
    quoted = send.quotation(account, mail)
    result = await quotes.mime_quote(account, mail, quoted)
    clean = quotes.sanitize(HTML)
    images = quotes.graph_images([{"id": "file", "contentId": "picture", "isInline": True,
                                   "contentType": "image/png", "size": len(PNG)}], clean.cids, quoted)
    # Only the byte limits apply to these images. An upload count of zero is immaterial.
    expected = limits[1] == 0
    assert bool(images) == bool(result.images) == expected
    assert result.omitted != expected
    assert ("cid:picture" in result.html) == expected
    assert result.html == clean.resolved_html(images.keys())


async def test_inline_count_caps_distinct_references_but_keeps_repeated_images(monkeypatch):
    monkeypatch.setattr(quotes, "MAX_INLINE_IMAGES", 1)
    clean = quotes.sanitize('<img src="cid:a"><img src="cid:b" alt="B"><img src="cid:a">')
    assert clean.omitted and clean.cids == {"a"}
    assert clean.html.count("cid:a") == 2 and "cid:b" not in clean.html and 'alt="B"' in clean.html


@pytest.mark.parametrize("save", [False, True])
@pytest.mark.parametrize("provider", ["google", "imap", "microsoft"])
async def test_partial_inline_images_keep_formatting_and_file_selection(monkeypatch, provider, save):
    valid = [f"image{i}" for i in range(12)]
    omitted = ["missing", "attached", "unsupported", "spoofed", "deselected", "wrong", "invalid value"]
    html = HTML.replace('<img src="cid:picture"', ''.join(f'<img src="cid:{cid}">' for cid in valid + omitted) + '<img alt="end"')
    mail = message()
    mail.body_html = html
    raw = EmailMessage()
    raw.set_content(html, subtype="html")
    items = []
    for cid in valid + omitted[1:-1]:
        subtype = {"unsupported": "svg+xml", "wrong": "jpg"}.get(cid, "png")
        data = b"<svg></svg>" if cid in {"unsupported", "spoofed"} else PNG
        inline = cid != "attached"
        raw.add_related(data, maintype="image", subtype=subtype, cid=f"<{cid}>", filename=cid,
                        disposition="inline" if inline else "attachment")
        items.append({"id": cid, "name": cid, "contentId": cid, "isInline": inline, "contentType": f"image/{subtype}",
                      "contentBytes": base64.b64encode(data).decode()})
    monkeypatch.setattr(original, "fetch_raw", AsyncMock(return_value=(raw.as_bytes(), False)))
    account = MailAccount(id="a", provider=provider, email_address="owner@example.org")
    card = proposals.SendDraft(account_id="a", mode="forward", body=OWNER, quote=send.quote_original(mail),
                               quote_format="html", quote_revision=quotes.revision(mail), to=["reader@example.org"],
                               cc=[], subject="Test", reply_to_message_id="m", attachments=[
                                   proposals.DraftAttachment(id="file", name="deselected", source="original", selected=False)])
    requests = []

    def handler(request):
        requests.append(request)
        if request.url.path.endswith("/createForward"):
            return httpx.Response(201, json={"id": "draft", "body": {"contentType": "html", "content": html}})
        if request.method == "GET":
            return httpx.Response(200, json={"value": items})
        return httpx.Response(200, json={"id": "result"})

    http(monkeypatch, handler)
    smtp, imap = mail_servers(monkeypatch)
    monkeypatch.setattr(service, "load_credentials", AsyncMock(return_value=args("forward", mail)["credentials"]))
    monkeypatch.setattr(proposals.account_access, "get_account", AsyncMock(return_value=account))
    monkeypatch.setattr(proposals.mail_access, "get_message", AsyncMock(return_value=mail))
    if save:
        await proposals._store_draft(card)
    else:
        result = proposals.ProposalResult()
        await proposals._send(card, result)
        assert result.done == 1 and not result.failed
    if provider == "microsoft":
        rich, = [json.loads(r.content)["body"]["content"] for r in requests if r.method == "PATCH"]
        assert {r.url.path.split("/")[-1] for r in requests if r.method == "DELETE"} == set(omitted[1:-1])
        assert sum(r.url.path.endswith("/send") for r in requests) == int(not save)
    else:
        mime = delivered_mime(provider, save, requests, smtp, imap)
        rich = mime.get_body(preferencelist=("html",)).get_content()
        assert [p["Content-ID"] for p in mime.walk() if p["Content-ID"]] == [f"<{cid}>" for cid in valid]
    assert "<table" in rich and 'href="https://example.org/page"' in rich and "bad()" not in rich
    assert all(f'src="cid:{cid}"' in rich for cid in valid)
    assert all(f"cid:{cid}" not in rich for cid in omitted)


@pytest.mark.parametrize("stage", ["body", "attachments"])
@pytest.mark.parametrize("save,cleanup_failed", [(False, False), (True, False), (True, True)])
async def test_graph_read_failure_before_patch_preserves_cause_unless_save_is_uncertain(monkeypatch, stage, save, cleanup_failed):
    requests = []

    def handler(request):
        requests.append(request)
        if request.url.path.endswith("/createReply"):
            body = {"contentType": "html", "content": HTML} if stage == "attachments" else None
            return httpx.Response(201, json={"id": "draft", "body": body})
        if request.method == "GET":
            if stage == "body":
                raise httpx.ReadTimeout("no response")
            return httpx.Response(429)
        return httpx.Response(503 if cleanup_failed else 204)

    http(monkeypatch, handler)
    with pytest.raises(drafts.DraftUnconfirmedError if cleanup_failed else quotes.QuoteReadError) as failure:
        await (drafts.save_draft if save else send.send_message)(
            MailAccount(id="a", provider="microsoft"), **args("reply", message()))
    if not cleanup_failed:
        assert failure.value.code == ("provider_timeout" if stage == "body" else "provider_rate_limited")
    assert [r.method for r in requests] == ["POST", "GET", "DELETE"]
    assert requests[-1].url.path == "/me/messages/draft"


@pytest.mark.parametrize("save", [False, True])
async def test_graph_refused_sign_in_precedes_draft_and_send(monkeypatch, save):
    requests = []
    http(monkeypatch, requests.append)
    service.valid_access_token.side_effect = httpx.HTTPStatusError(
        "refused", request=httpx.Request("GET", "https://example.org"), response=httpx.Response(401))
    with pytest.raises(quotes.QuoteReadError) as error:
        await (drafts.save_draft if save else send.send_message)(
            MailAccount(id="a", provider="microsoft"), **args("reply", message()))
    assert error.value.code == "credentials_invalid" and not requests


@pytest.mark.parametrize("diagnostic,code", [
    ("[AUTHENTICATIONFAILED] private diagnostic", "credentials_invalid"),
    ("[UNAVAILABLE] private diagnostic", "quote_read_failed"),
    ("[AUTHENTICATIONFAILED] temporarily unavailable", "quote_read_failed"),
    ("private diagnostic", "quote_read_failed"),
])
@pytest.mark.parametrize("read_attachment", [False, True])
async def test_imap_login_failure_reading_original_does_not_dispatch(monkeypatch, caplog, diagnostic, code, read_attachment):
    smtp, imap = mail_servers(monkeypatch)
    imap.login.side_effect = imaplib.IMAP4.error(diagnostic)
    account = MailAccount(id="a", provider="imap")
    mail = message()
    mail.imap_uidvalidity = "1"
    monkeypatch.setattr(service, "load_credentials", AsyncMock(return_value=args("reply", mail)["credentials"]))
    with pytest.raises(quotes.QuoteReadError) as error:
        if read_attachment:
            with quotes.provider_read():
                await attachments.fetch_original(account, mail, index=0, name="document.pdf")
        else:
            await send.send_message(account, **args("reply", mail))
    assert error.value.code == code and "private diagnostic" not in caplog.text
    imap.logout.assert_called_once()
    imap.select.assert_not_called()
    smtp.send_message.assert_not_called()


async def test_graph_deselected_id_stays_excluded_even_if_draft_omits_filename():
    from api.mail.sync_types import attachment_key

    quoted = quotes.Quote("Text", "html", excluded_ids=frozenset({attachment_key("file")}))
    item = {"id": "file", "contentId": "picture", "isInline": True, "contentType": "image/png", "size": len(PNG)}
    assert not quotes.graph_images([item], {"picture"}, quoted)


@pytest.mark.parametrize("provider", ["google", "imap", "microsoft"])
@pytest.mark.parametrize("save", [False, True])
async def test_files_and_inline_images_share_one_budget_before_writing(monkeypatch, provider, save):
    file = attachments.ResolvedAttachment("document.txt", "text/plain", b"sample")
    total = len(PNG) + len(file.data)
    monkeypatch.setattr(attachments, "limits", lambda: (total, 10, total - 1))
    monkeypatch.setattr(original, "fetch_raw", AsyncMock(return_value=(source(), False)))
    smtp, imap = mail_servers(monkeypatch)
    requests = []

    def handler(request):
        requests.append((request.method, request.url.path))
        if request.url.path.endswith("/createForward"):
            return httpx.Response(201, json={"id": "draft", "body": {"contentType": "html", "content": HTML}})
        if request.method == "GET":
            return httpx.Response(200, json={"value": [
                {"id": "inline", "contentId": "picture", "isInline": True,
                 "contentType": "image/png", "size": len(PNG)},
            ]})
        return httpx.Response(204)

    http(monkeypatch, handler)
    with pytest.raises(attachments.MessageSizeError) as error:
        await (drafts.save_draft if save else send.send_message)(
            MailAccount(id="a", provider=provider), **args("forward", message()), attachments=[file])
    assert error.value.code == "attachment_too_large"
    smtp.send_message.assert_not_called()
    imap.append.assert_not_called()
    assert requests == ([
        ("POST", "/me/messages/original/createForward"), ("GET", "/me/messages/draft/attachments"),
        ("DELETE", "/me/messages/draft"),
    ] if provider == "microsoft" else [])


@pytest.mark.parametrize("save", [False, True])
async def test_large_quote_is_refused_before_graph_patch_or_send(monkeypatch, save):
    # The character count fits the limit while the UTF-8 bytes do not.
    html = "<p>" + "ä" * 20 + "</p>"
    monkeypatch.setattr(quotes, "_MAX_HTML", len(html))
    requests = []

    def handler(request):
        requests.append((request.method, request.url.path))
        if request.url.path.endswith("/createReply"):
            return httpx.Response(201, json={"id": "draft", "body": {"contentType": "html", "content": html}})
        return httpx.Response(204)

    http(monkeypatch, handler)
    with pytest.raises(attachments.MessageSizeError) as error:
        await (drafts.save_draft if save else send.send_message)(
            MailAccount(id="a", provider="microsoft"), **args("reply", message()))
    assert error.value.code == "quote_too_large"
    assert requests == [("POST", "/me/messages/original/createReply"), ("DELETE", "/me/messages/draft")]


@pytest.mark.parametrize("provider", ["google", "imap"])
@pytest.mark.parametrize("save", [False, True])
async def test_wire_size_limit_includes_mime_encoding_before_write(monkeypatch, provider, save):
    limit = 900
    monkeypatch.setattr(send, "GMAIL_MAX_MIME_BYTES", limit)
    requests = []
    http(monkeypatch, requests.append)
    smtp, imap = mail_servers(monkeypatch)
    smtp.esmtp_features["size"] = str(limit)
    imap.capabilities = ("APPENDLIMIT=" + str(limit),)
    file = attachments.ResolvedAttachment("document.bin", "application/octet-stream", b"x" * 750)
    with pytest.raises(attachments.MessageSizeError) as error:
        await (drafts.save_draft if save else send.send_message)(
            MailAccount(id="a", provider=provider, email_address="owner@example.org"),
            **args("reply", message("absent")), attachments=[file])
    assert error.value.code == "message_too_large"
    assert not requests
    smtp.send_message.assert_not_called()
    imap.append.assert_not_called()


@pytest.mark.parametrize("save", [False, True])
@pytest.mark.parametrize("copied", [False, True])
async def test_graph_limits_new_attachment_uploads_but_can_keep_existing_file(monkeypatch, save, copied):
    file = attachments.ResolvedAttachment("document.txt", "text/plain", b"sample", attachment_id="file", original=True)
    monkeypatch.setattr(attachments, "GRAPH_SINGLE_UPLOAD_BYTES", len(file.data))
    requests = []

    def handler(request):
        requests.append((request.method, request.url.path))
        if request.url.path.endswith("/createForward"):
            return httpx.Response(201, json={"id": "draft"})
        if request.method == "GET":
            return httpx.Response(200, json={"value": [{"id": "file"}] if copied else []})
        return httpx.Response(204)

    http(monkeypatch, handler)
    call = (drafts.save_draft if save else send.send_message)(
        MailAccount(id="a", provider="microsoft"), **args("forward", message("absent")), attachments=[file])
    if copied:
        await call
    else:
        with pytest.raises(attachments.MessageSizeError) as error:
            await call
        assert error.value.code == "attachment_too_large"
    assert requests[:2] == [("POST", "/me/messages/original/createForward"), ("GET", "/me/messages/draft/attachments")]
    expected = [("PATCH", "/me/messages/draft")] if copied else [("DELETE", "/me/messages/draft")]
    if copied and not save:
        expected.append(("POST", "/me/messages/draft/send"))
    assert requests[2:] == expected


async def test_connector_forward_checks_total_before_write(monkeypatch):
    call = AsyncMock()
    monkeypatch.setattr(connectors, "call_write_tool", call)
    monkeypatch.setattr(attachments, "limits", lambda: (10, 10, 10))
    files = [attachments.ResolvedAttachment("document.txt", "text/plain", b"sample")] * 2
    with pytest.raises(attachments.MessageSizeError) as error:
        await send.send_message(MailAccount(id="a", provider="gmail", auth_type=connectors.CONNECTOR),
                                **args("forward", message()), attachments=files)
    assert error.value.code == "attachment_too_large"
    call.assert_not_awaited()
