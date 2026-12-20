"""Save a confirmed chat draft in the provider's drafts folder. Nothing here sends.

Gmail stores the MIME message with ``users.drafts.create``. Graph creates the reply or forward
draft with ``createReply``/``createReplyAll``/``createForward`` (a new mail with
``POST /me/messages``, which is a draft until sent). IMAP appends the MIME message to the drafts
folder with ``\\Draft``. Content, threading headers and attachments are built by the same helpers
as a send (``api.mail.send``), so a saved draft reads like the mail the card would have sent.

Proposal confirmation calls here (``proposals.save_draft``); the agent never saves a draft itself.
A failure raises: :class:`DraftsUnsupportedError` before any write, :class:`DraftUnconfirmedError`
when the provider may hold the draft, and anything else when it certainly does not.
"""

from __future__ import annotations

import asyncio
import base64
import imaplib
import time
from email.message import EmailMessage
from typing import Any, Sequence

import httpx
from db.models.mail_account import MailAccount
from db.models.mail_message import MailMessage

from api.mail import attachments as attachments_module, connectors, providers, send, service, transport
from api.mail.attachments import ResolvedAttachment
from api.mail.seed_ids import is_seed_account


class DraftsUnsupportedError(RuntimeError):
    """The account cannot store drafts from here: nothing was written."""


class DraftUnconfirmedError(RuntimeError):
    """The provider may hold the draft: the write got no answer, or a partial draft stayed behind."""


def account_supports_drafts(account: MailAccount) -> bool:
    """Whether the send card offers "save as draft" for this account.

    Studio connector accounts are left out: their draft tool is not verified.
    """
    return account.auth_type != connectors.CONNECTOR and account.provider in {providers.IMAP, providers.GOOGLE, providers.MICROSOFT}


async def _answered(request) -> httpx.Response:
    """Await one provider write. Without an answer the provider may still have stored the draft."""
    try:
        return await request
    except (httpx.ConnectError, httpx.ConnectTimeout):
        raise  # The request never left: certainly nothing was stored.
    except httpx.TransportError:
        raise DraftUnconfirmedError() from None


async def _save_gmail(token: str, message: EmailMessage, reply_to: MailMessage | None) -> dict[str, Any]:
    resource = {"raw": base64.urlsafe_b64encode(message.as_bytes()).decode().rstrip("=")}
    if reply_to and reply_to.thread_id:
        resource["threadId"] = reply_to.thread_id
    async with httpx.AsyncClient(timeout=60, base_url=providers.GMAIL_API) as client:
        response = await _answered(client.post("/drafts", json={"message": resource}, headers={"Authorization": f"Bearer {token}"}))
        response.raise_for_status()
        return {"status": "saved", "via": "gmail", "id": response.json().get("id")}


async def _save_graph(token: str, *, to: list[str], cc: Sequence[str], subject: str, body: str, reply_to: MailMessage | None,
                      forward_of: MailMessage | None, reply_all: bool, attachments: Sequence[ResolvedAttachment]) -> dict[str, Any]:
    payload = send._graph_payload(to=to, cc=cc, subject=subject, body=body)
    headers = {"Authorization": f"Bearer {token}"}
    async with httpx.AsyncClient(timeout=60, base_url=providers.GRAPH_API) as client:
        original = reply_to or forward_of
        if original is None:
            if attachments:
                payload["attachments"] = [attachments_module.graph_attachment(attachment) for attachment in attachments]
            # A created message is a draft in the drafts folder until it is sent.
            response = await _answered(client.post("/me/messages", json=payload, headers=headers))
            response.raise_for_status()
            return {"status": "saved", "via": "graph"}
        try:
            draft_id = await _answered(send._graph_create_draft(client, headers, original, reply=reply_to is not None, reply_all=reply_all))
        except (KeyError, TypeError, ValueError):
            # Accepted, but the answer names no draft: it cannot be completed or removed.
            raise DraftUnconfirmedError() from None
        try:
            await send._graph_fill_draft(client, headers, draft_id, payload, attachments)
        except Exception:
            # The provider draft exists but is not what the card shows (it still has the
            # original's recipients and files). Remove it, so a failed save leaves no draft.
            try:
                response = await client.delete(f"/me/messages/{draft_id}", headers=headers)
                response.raise_for_status()
            except Exception:
                raise DraftUnconfirmedError() from None
            raise
        return {"status": "saved", "via": "graph"}


def _append_imap(account: MailAccount, host: str, port: int, password: str, message: EmailMessage) -> dict[str, Any]:
    """Blocking IMAP APPEND to the drafts folder; runs in a worker thread."""
    from api.mail.action_backends import _folder, _ok, _quoted
    from api.mail.actions import ActionUnsupportedError

    connection = transport.open_imap(host, port)
    try:
        _ok(connection.login(account.email_address, password))
        try:
            target = _quoted(_folder("DRAFTS", _ok(connection.list('""', '"*"'))))
        except ActionUnsupportedError:
            raise DraftsUnsupportedError() from None
        try:
            answer = connection.append(target, "(\\Draft \\Seen)", imaplib.Time2Internaldate(time.time()), message.as_bytes())
        except imaplib.IMAP4.abort:
            raise DraftUnconfirmedError() from None
        except imaplib.IMAP4.error:
            raise  # The server refused the command.
        except OSError:
            raise DraftUnconfirmedError() from None
        _ok(answer)
    finally:
        try:
            connection.logout()
        except (imaplib.IMAP4.error, OSError):
            pass
    return {"status": "saved", "via": "imap"}


async def save_draft(
    account: MailAccount, *, to: list[str], cc: Sequence[str] = (), subject: str,
    body: str, reply_to: MailMessage | None = None, forward_of: MailMessage | None = None,
    reply_all: bool = False, credentials: dict[str, Any] | None = None,
    attachments: Sequence[ResolvedAttachment] = (),
) -> dict[str, Any]:
    """Store one confirmed draft in the account's drafts folder; provider failures are mapped by the caller."""
    if is_seed_account(account.id):
        raise send.SeedAccountError()
    if not account_supports_drafts(account):
        raise DraftsUnsupportedError()
    subject = send.prefixed_subject(subject, reply_to=reply_to, forward_of=forward_of)
    credentials = credentials if credentials is not None else await service.load_credentials(account)
    if account.provider == providers.MICROSOFT:
        token = await service.valid_access_token(account, credentials)
        return await _save_graph(token, to=to, cc=cc, subject=subject, body=body, reply_to=reply_to, forward_of=forward_of, reply_all=reply_all, attachments=attachments)
    message = send._message(account, to=to, cc=cc, subject=subject, body=body, reply_to=reply_to, attachments=attachments)
    if account.provider == providers.GOOGLE:
        token = await service.valid_access_token(account, credentials)
        return await _save_gmail(token, message, reply_to)
    host = credentials["imap_host"]
    await transport.check_mail_host(host)
    password = await service.imap_password(credentials)
    return await asyncio.to_thread(_append_imap, account, host, int(credentials.get("imap_port", 993)), password, message)
