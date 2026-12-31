"""Send via SMTP, Gmail, Graph or connectors after explicit confirmation.

Proposal confirmation, owner-written replies and newsletter unsubscribe call here.
"""

from __future__ import annotations

import asyncio
import base64
import json
import smtplib
from contextlib import asynccontextmanager, nullcontext, suppress
from datetime import timezone
from email import policy
from email.message import EmailMessage
from email.utils import formatdate
from typing import Any, AsyncIterator, Callable, Coroutine, Sequence
from urllib.parse import quote
from zoneinfo import ZoneInfo

import httpx
from db.models.mail_account import MailAccount
from db.models.mail_message import MailMessage

from api.mail import attachments as attachments_module, connectors, providers, quotes, service, transport
from api.mail.attachments import ResolvedAttachment
from api.mail.headers import plain_address
from api.mail.seed_ids import is_seed_account


class SeedAccountError(RuntimeError):
    """Sample accounts cannot send mail."""


class GraphDraftFailed(RuntimeError):
    """Graph failed while preparing a draft, before the final send request."""


class SendUnconfirmed(RuntimeError):
    """The provider may have accepted the send."""


# Bound the assembled MIME used in Gmail's raw field, before its outer base64 encoding.
GMAIL_MAX_MIME_BYTES = 25 * 1024 * 1024


def gmail_raw(message: EmailMessage) -> str:
    raw = message.as_bytes()
    if len(raw) > GMAIL_MAX_MIME_BYTES:
        raise attachments_module.MessageSizeError("message_too_large")
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def reply_recipients(original: MailMessage, account: MailAccount, *, reply_all: bool) -> tuple[list[str], list[str]]:
    """Return (to, cc) for a reply; the confirmation card shows exactly these addresses.

    ``to`` is the Reply-To address list without the account's own address when that leaves a valid
    address, else the sender. A reply to all moves the sender (when not in Reply-To) and the
    original To/Cc into ``cc``, without the account's own address and without anyone already in
    ``to``.
    """
    own = account.email_address.casefold()
    to: list[str] = []
    for address in json.loads(original.reply_to_json or "[]"):
        valid = plain_address(address) if isinstance(address, str) else ""
        if valid and valid != own and valid not in to:
            to.append(valid)
    if not to and original.sender_address:
        to.append(original.sender_address)
    cc: list[str] = []
    seen = {own, *(address.casefold() for address in to)}
    if reply_all:
        for address in [original.sender_address, *json.loads(original.recipients_json or "[]"), *json.loads(original.cc_json or "[]")]:
            if address and address.casefold() not in seen:
                cc.append(address)
                seen.add(address.casefold())
    return to, cc


def quote_original(message: MailMessage, *, tz: str = "Europe/Berlin") -> str:
    if message.internal_date is None:
        first = f"{message.sender} schrieb:"
    else:
        date = message.internal_date
        if date.tzinfo is None:
            date = date.replace(tzinfo=timezone.utc)
        d = date.astimezone(ZoneInfo(tz))
        first = f"Am {d.day}.{d.month}. um {d:%H:%M} schrieb {message.sender}:"
    return "\n".join([first, *("> " + line if line else ">" for line in message.body_text.splitlines())])


def quotation(account: MailAccount, message: MailMessage | None) -> quotes.Quote:
    if message is None:
        return quotes.Quote("", "plain")
    return quotes.Quote(quote_original(message), quotes.preview_format(account, message))


async def _message(account: MailAccount, *, to: list[str], cc: Sequence[str], subject: str, body: str,
                   reply_to: MailMessage | None, forward_of: MailMessage | None = None,
                   quoted: quotes.Quote | None = None, attachments: Sequence[ResolvedAttachment] = ()) -> EmailMessage:
    original = reply_to or forward_of
    quoted = quoted or quotation(account, original)
    message = EmailMessage()
    message["From"] = account.email_address
    message["To"] = ", ".join(to)
    if cc:
        message["Cc"] = ", ".join(cc)
    message["Subject"] = subject
    message["Date"] = formatdate(localtime=True)
    if reply_to and reply_to.rfc_message_id:
        reference = reply_to.rfc_message_id.strip()
        if not reference.startswith("<"):
            reference = f"<{reference}>"
        message["In-Reply-To"] = reference
        message["References"] = f"{reply_to.references} {reference}".strip()
    message.set_content(quoted.plain(body))
    inline: list[ResolvedAttachment] = []
    if original and quoted.format != "plain":
        inline = await quotes.add_alternative(message, account, original, quoted, body)
        # A named inline image may also be in the forward's file list. Do not duplicate it
        # as a download, or suppress a browser upload with the same name.
        if inline:
            attachments = [file for file in attachments if not (file.original and any(
                file.name == image.name and file.data == image.data for image in inline))]
    attachments_module.check_total_bytes(sum(len(file.data) for file in (*attachments, *inline)))
    if attachments:
        attachments_module.attach_to_message(message, list(attachments))
    return message


def _send_smtp(account: MailAccount, credentials: dict[str, Any], message: EmailMessage, *, to: list[str], cc: Sequence[str]) -> dict[str, Any]:
    """Blocking SMTP send; runs in a worker thread."""
    server = transport.open_smtp(credentials["smtp_host"], int(credentials.get("smtp_port", 465)), starttls=bool(credentials.get("smtp_starttls")))
    try:
        try:
            server.login(account.email_address, credentials["password"])
        except UnicodeError:
            # smtplib encodes commands as ASCII; the codec error quotes the offending
            # character of the password, so answer like a rejected login without chaining it.
            raise service.CredentialError("SMTP login rejected") from None
        limit = server.esmtp_features.get("size")
        if isinstance(limit, str) and limit.isascii() and limit.isdecimal() and int(limit) > 0:
            utf8 = not all(address.isascii() for address in (account.email_address, *to, *cc))
            if len(message.as_bytes(policy=policy.SMTP.clone(utf8=utf8))) > int(limit):
                raise attachments_module.MessageSizeError("message_too_large")
        try:
            refused = server.send_message(message, to_addrs=[*to, *cc])
            # SMTP can accept some recipients and refuse others. Repeating the whole
            # send would duplicate the accepted deliveries. Never log the refusal map.
            if isinstance(refused, dict) and refused:
                raise SendUnconfirmed()
        except (smtplib.SMTPServerDisconnected, TimeoutError, ConnectionError):
            raise SendUnconfirmed() from None
    finally:
        # QUIT cannot change the send outcome. Close the socket if QUIT did not.
        try:
            server.quit()
        except Exception:
            with suppress(Exception):
                server.close()
    return {"status": "sent", "via": "smtp"}


# Bound on the optional answer body of an accepted send.
MAX_SEND_ANSWER_BYTES = 64 * 1024
# Bound on the time spent on that body. A stop that arrives after the acceptance waits for the
# send to return (see :func:`_keeping_acceptance`), so the optional body must not hold it long.
MAX_SEND_ANSWER_SECONDS = 10.0


async def _keeping_acceptance(start: Callable[[asyncio.Event], Coroutine[Any, Any, dict[str, Any]]]) -> dict[str, Any]:
    """Run a send so that a cancellation after the provider's acceptance cannot lose the outcome.

    ``start`` gets an event that :func:`_post_send` sets as soon as it has read a 2xx status.
    A cancellation before that stops the send as usual. One that arrives afterwards (while the
    optional body is read, the answer is closed or the client shuts down) lets the send return
    its result first and is then handed back to the caller unchanged: it is delivered at the
    caller's next await. A caller that records the result before it awaits anything else
    therefore stores the send as sent, not as an unknown outcome.
    """
    accepted = asyncio.Event()
    task = asyncio.ensure_future(start(accepted))
    caller = asyncio.current_task()
    assert caller is not None
    stops = 0
    try:
        while True:
            try:
                return await asyncio.shield(task)
            except asyncio.CancelledError:
                if task.cancelled():
                    raise
                if not accepted.is_set():
                    # No status yet: stop the send and let it clean up before the stop goes on.
                    task.cancel()
                    await asyncio.wait({task})
                    if task.cancelled() or task.exception() is not None or not accepted.is_set():
                        raise
                stops += 1
    finally:
        for _ in range(stops):
            # Hand each request back unchanged, so a time limit around the caller still counts its own.
            caller.uncancel()
            caller.cancel()


async def _read_answer(response: httpx.Response) -> bytes:
    """Read the optional answer body of an accepted send, giving up beyond the bound."""
    chunks: list[bytes] = []
    total = 0
    async for chunk in response.aiter_bytes():
        total += len(chunk)
        if total > MAX_SEND_ANSWER_BYTES:
            raise ValueError("send answer too large")
        chunks.append(chunk)
    return b"".join(chunks)


async def _post_send(client: httpx.AsyncClient, path: str, *, headers: dict[str, str],
                     accepted: asyncio.Event | None = None, **kwargs: Any) -> bytes | None:
    """Submit the message and classify the outcome by the status line alone.

    The answer is streamed, so the status is known before any of the body is read. A 2xx status
    is an accepted send whatever happens afterwards: the body is optional, and one that times
    out, breaks off, is too large or cannot be decoded only makes this return ``None``. Without
    a status (timeout or broken connection while submitting) or with a 5xx one, the outcome is
    unknown. Any other status is a refusal and raises ``httpx.HTTPStatusError``. ``accepted`` is
    set the moment a 2xx status is known, before anything else is awaited.
    """
    request = client.build_request("POST", path, headers=headers, **kwargs)
    try:
        response = await client.send(request, stream=True)
    except (httpx.ReadTimeout, httpx.WriteTimeout, httpx.ReadError, httpx.WriteError, httpx.RemoteProtocolError, httpx.DecodingError):
        raise SendUnconfirmed() from None
    try:
        if response.is_success:
            if accepted is not None:
                accepted.set()
            try:
                async with asyncio.timeout(MAX_SEND_ANSWER_SECONDS):
                    return await _read_answer(response)
            except Exception:
                return None
        if response.is_server_error:
            raise SendUnconfirmed()
        # The refusal is settled by the status; its body only serves the caller's error mapping.
        with suppress(Exception):
            await response.aread()
        response.raise_for_status()
        # Not reachable for a status outside 2xx; falling through would read as accepted.
        raise httpx.HTTPStatusError("unexpected status", request=request, response=response)
    finally:
        with suppress(Exception):
            await response.aclose()


@asynccontextmanager
async def _send_client(base_url: str) -> AsyncIterator[httpx.AsyncClient]:
    """The client of one send. An error while it shuts down never replaces the send's outcome.

    The outcome is settled inside the block. If the block returned, the provider accepted the
    message and the send returns its result. If it raised (a refusal, or ``SendUnconfirmed``
    for a lost answer), that error goes on unchanged: a shutdown error in its place would turn
    an unknown outcome into a definite failure. The shutdown error itself is dropped either way.
    """
    client = httpx.AsyncClient(timeout=60, base_url=base_url)
    await client.__aenter__()
    try:
        yield client
    finally:
        with suppress(Exception):
            await client.__aexit__(None, None, None)


async def _send_gmail(token: str, message: EmailMessage, reply_to: MailMessage | None, accepted: asyncio.Event) -> dict[str, Any]:
    payload = {"raw": gmail_raw(message)}
    if reply_to and reply_to.thread_id:
        payload["threadId"] = reply_to.thread_id
    async with _send_client(providers.GMAIL_API) as client:
        answer = await _post_send(client, "/messages/send", json=payload, headers={"Authorization": f"Bearer {token}"}, accepted=accepted)
        # The message is already accepted here, and the ID is optional: nothing that goes wrong
        # while reading the answer (no body, invalid JSON, another shape, a RecursionError from
        # deep nesting) may turn the accepted send into a failure or an unknown outcome.
        try:
            sent_id = json.loads(answer or b"").get("id")
        except Exception:
            sent_id = None
        return {"status": "sent", "via": "gmail", "id": sent_id}


def _graph_payload(*, to: list[str], cc: Sequence[str], subject: str, body: str) -> dict[str, Any]:
    return {
        "subject": subject, "body": {"contentType": "Text", "content": body},
        "toRecipients": [{"emailAddress": {"address": address}} for address in to],
        "ccRecipients": [{"emailAddress": {"address": address}} for address in cc],
        # Graph reply drafts copy the original's recipients; only the confirmed ones may remain.
        "bccRecipients": [],
    }


async def _graph_create_draft(client: httpx.AsyncClient, headers: dict[str, str], original: MailMessage, *,
                              reply: bool, reply_all: bool) -> tuple[str, Any]:
    """Keep the draft ID even if its body must be read separately or the draft removed."""
    operation = ("createReplyAll" if reply_all else "createReply") if reply else "createForward"
    response = await client.post(f"/me/messages/{quote(original.provider_uid, safe='')}/{operation}", json={}, headers=headers)
    response.raise_for_status()
    draft = response.json()
    if not isinstance(draft["id"], str) or not draft["id"]:
        raise ValueError("Missing draft ID")
    return quote(draft["id"], safe=""), draft.get("body")


async def _graph_body(client: httpx.AsyncClient, headers: dict[str, str], draft_id: str, draft_body: Any,
                      quoted: quotes.Quote) -> quotes.Sanitized | None:
    if quoted.format != "plain":
        try:
            if not draft_body or not draft_body.get("content"):
                with quotes.provider_read():
                    response = await client.get(f"/me/messages/{draft_id}", params={"$select": "body"}, headers=headers)
                    response.raise_for_status()
                draft_body = response.json()["body"]
            if not isinstance(draft_body["content"], str) or not draft_body["content"].strip():
                raise quotes.QuoteUnavailable()
            kind = draft_body["contentType"].lower()
            if kind == "html":
                return quotes.sanitize(draft_body["content"])
            if kind != "text" or quoted.format == "html":
                raise quotes.QuoteUnavailable()
        except (quotes.QuoteReadError, attachments_module.MessageSizeError):
            raise
        except Exception:
            raise quotes.QuoteUnavailable() from None
    return None


async def _graph_fill_draft(client: httpx.AsyncClient, headers: dict[str, str], draft_id: str, draft_body: Any,
                            payload: dict[str, Any], attachments: Sequence[ResolvedAttachment], quoted: quotes.Quote) -> None:
    """Write the confirmed content and exactly the confirmed attachments onto a provider draft."""
    owner = payload["body"]["content"]
    rich = await _graph_body(client, headers, draft_id, draft_body, quoted)

    # A forward draft already carries the original's files, even when every one of them was
    # deselected: reconcile every page of the draft's attachments against the confirmed set,
    # matched by the provider's stable attachment ID (names can repeat), so exactly the
    # selected files remain on the draft.
    async def list_files() -> list[dict[str, Any]]:
        with quotes.provider_read():
            items = await attachments_module.graph_list_attachments(client, f"/me/messages/{draft_id}/attachments", headers)
        # A file without an ID can be neither matched nor removed.
        if not all(item.get("id") for item in items):
            raise attachments_module.AttachmentUnavailableError()
        return items

    existing = await list_files()
    inline = {}
    if rich is not None:
        # The PATCH must already omit any CID the provider draft cannot keep.
        inline = quotes.graph_images(existing, rich.cids, quoted)
        payload["body"] = {"contentType": "HTML", "content": quotes.owner_html(owner) + rich.resolved_html(inline.keys())}
    else:
        payload["body"]["content"] = quoted.plain(owner)
    inline_ids = {item_id for item_id, _ in inline.values()}
    files = [file for file in attachments if file.attachment_id not in inline_ids and file.inline_cid not in inline]
    wanted_ids = inline_ids | {file.attachment_id for file in files if file.attachment_id}
    existing_ids = {str(item["id"]) for item in existing}
    attachments_module.check_total_bytes(
        sum(size for _, size in inline.values()) + sum(len(file.data) for file in files))
    uploads = [attachments_module.graph_attachment(file) for file in files if file.attachment_id not in existing_ids]
    response = await client.patch(f"/me/messages/{draft_id}", json=payload, headers=headers)
    response.raise_for_status()
    for item in existing:
        item_id = item["id"]
        if str(item_id) not in wanted_ids:
            response = await client.delete(f"/me/messages/{draft_id}/attachments/{quote(str(item_id), safe='')}", headers=headers)
            response.raise_for_status()
    for upload in uploads:
        response = await client.post(f"/me/messages/{draft_id}/attachments", json=upload, headers=headers)
        response.raise_for_status()


async def _send_graph(token: str, *, quoted: quotes.Quote, to: list[str], cc: Sequence[str], subject: str, body: str, reply_to: MailMessage | None, forward_of: MailMessage | None, reply_all: bool, attachments: Sequence[ResolvedAttachment] = (), accepted: asyncio.Event | None = None) -> dict[str, Any]:
    payload = _graph_payload(to=to, cc=cc, subject=subject, body=body)
    headers = {"Authorization": f"Bearer {token}"}
    async with _send_client(providers.GRAPH_API) as client:
        original = reply_to or forward_of
        if original:
            draft_id = None
            try:
                draft_id, draft_body = await _graph_create_draft(
                    client, headers, original, reply=reply_to is not None, reply_all=reply_all)
                await _graph_fill_draft(client, headers, draft_id, draft_body, payload, attachments, quoted)
            except Exception as error:
                # The send endpoint has not been called. Never clean up after attempting it.
                if draft_id:
                    with suppress(Exception):
                        await client.delete(f"/me/messages/{draft_id}", headers=headers)
                if isinstance(error, (quotes.QuoteReadError, quotes.QuoteUnavailable,
                                      attachments_module.AttachmentUnavailableError, attachments_module.MessageSizeError)):
                    raise
                raise GraphDraftFailed() from None
            await _post_send(client, f"/me/messages/{draft_id}/send", headers=headers, accepted=accepted)
        else:
            attachments_module.check_total_bytes(sum(len(file.data) for file in attachments))
            if attachments:
                payload["attachments"] = [attachments_module.graph_attachment(attachment) for attachment in attachments]
            await _post_send(client, "/me/sendMail", json={"message": payload}, headers=headers, accepted=accepted)
        return {"status": "sent", "via": "graph"}


def prefixed_subject(subject: str, *, reply_to: MailMessage | None, forward_of: MailMessage | None) -> str:
    """The subject with its reply or forward prefix, unless it already carries one."""
    if reply_to and not subject.lower().startswith("re:"):
        return "Re: " + subject
    if forward_of and not subject.lower().startswith(("wg:", "fw:", "fwd:")):
        return "Wg: " + subject
    return subject


async def send_message(
    account: MailAccount, *, to: list[str], cc: Sequence[str] = (), subject: str,
    body: str, reply_to: MailMessage | None = None, forward_of: MailMessage | None = None,
    reply_all: bool = False, credentials: dict[str, Any] | None = None,
    attachments: Sequence[ResolvedAttachment] = (), quoted: quotes.Quote | None = None,
) -> dict[str, Any]:
    """Send one confirmed message; provider failures are mapped by the caller.

    A Gmail or Graph send that the provider accepted returns its result even if the caller was
    cancelled meanwhile; the cancellation then arrives at the caller's next await. Record the
    result before awaiting anything else.
    """
    if is_seed_account(account.id):
        raise SeedAccountError()
    subject = prefixed_subject(subject, reply_to=reply_to, forward_of=forward_of)
    quoted = quoted or quotation(account, reply_to or forward_of)
    if account.auth_type == connectors.CONNECTOR:
        attachments_module.check_total_bytes(sum(len(file.data) for file in attachments))
        payload = {"to": to, "subject": subject, "body": quoted.plain(body)}
        if cc:
            payload["cc"] = list(cc)
        if reply_to:
            payload["replyToMessageId"] = reply_to.provider_uid
        if attachments:
            if not await attachments_module.connector_offers_attachments(account.provider):
                raise attachments_module.AttachmentsUnsupportedError()
            payload["attachments"] = [attachments_module.connector_attachment(attachment) for attachment in attachments]
        await connectors.call_write_tool(account, "send_email", payload)
        return {"status": "sent", "via": f"connector:{account.provider}"}
    with quotes.provider_read() if quoted.format != "plain" else nullcontext():
        credentials = credentials if credentials is not None else await service.load_credentials(account)
    if account.provider in {providers.IMAP, providers.GOOGLE}:
        message = await _message(account, to=to, cc=cc, subject=subject, body=body, reply_to=reply_to,
                                 forward_of=forward_of, attachments=attachments, quoted=quoted)
    if account.provider == providers.IMAP:
        await transport.check_mail_host(credentials["smtp_host"])
        password = await service.imap_password(credentials)
        return await asyncio.to_thread(_send_smtp, account, {**credentials, "password": password}, message, to=to, cc=cc)
    if account.provider == providers.GOOGLE:
        token = await service.valid_access_token(account, credentials)
        return await _keeping_acceptance(lambda accepted: _send_gmail(token, message, reply_to, accepted))
    if account.provider == providers.MICROSOFT:
        with quotes.provider_read() if quoted.format != "plain" else nullcontext():
            token = await service.valid_access_token(account, credentials)
        return await _keeping_acceptance(lambda accepted: _send_graph(
            token, quoted=quoted, to=to, cc=cc, subject=subject, body=body, reply_to=reply_to, forward_of=forward_of, reply_all=reply_all,
            attachments=attachments, accepted=accepted))
    raise ValueError("unknown provider")
