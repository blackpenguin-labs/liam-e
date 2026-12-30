"""Save a confirmed chat draft in the provider's drafts folder. Nothing here sends.

Gmail stores the MIME message with ``users.drafts.create``. Graph creates the reply or forward
draft with ``createReply``/``createReplyAll``/``createForward`` (a new mail with
``POST /me/messages``, which is a draft until sent). IMAP appends the MIME message to the drafts
folder with ``\\Draft``. Content, threading headers and attachments are built by the same helpers
as a send (``api.mail.send``), so a saved draft reads like the mail the card would have sent.

Proposal confirmation calls here (``proposals.save_draft``); the agent never saves a draft itself.
A failure raises: :class:`DraftsUnsupportedError` before any write, :class:`DraftUnconfirmedError`
when the provider may hold the draft, and anything else when it certainly does not. A write counts
as refused only on a definite refusal: no answer, a timeout or server-side status (408, 5xx) and an
accepted write with an unreadable answer never reopen the card, because a retry could store a
second draft.
"""

from __future__ import annotations

import asyncio
import imaplib
import logging
import time
from contextlib import contextmanager, nullcontext
from email import policy
from email.message import EmailMessage
from typing import Any, Iterator, Sequence

import httpx
from db.models.mail_account import MailAccount
from db.models.mail_message import MailMessage

from api.mail import attachments as attachments_module, connectors, providers, quotes, send, service, transport
from api.mail.attachments import ResolvedAttachment
from api.mail.seed_ids import is_seed_account

logger = logging.getLogger(__name__)

# Creating a card waits at most this long for an IMAP account's folder list.
FOLDER_LOOKUP_SECONDS = 10


class DraftsUnsupportedError(RuntimeError):
    """The account cannot store drafts from here: nothing was written."""


class DraftUnconfirmedError(RuntimeError):
    """The provider may hold the draft: the write got no answer, or a partial draft stayed behind."""


def authentication_failed(error: Exception) -> bool:
    """Whether a provider answer confirms that the account's sign-in no longer works.

    HTTP 401 refuses the access token itself; ``invalid_grant`` is the token endpoint rejecting
    the refresh. A retry cannot help with either, signing in again does.
    """
    if not isinstance(error, httpx.HTTPStatusError):
        return False
    if error.response.status_code == 401:
        return True
    try:
        answer = error.response.json()
    except (ValueError, httpx.StreamError):
        return False
    return isinstance(answer, dict) and answer.get("error") == "invalid_grant"


def provider_stores_drafts(account: MailAccount) -> bool:
    """Whether this kind of account has a draft path here at all; says nothing about its folders.

    Studio connector accounts are left out: their draft tool is not verified.
    """
    return account.auth_type != connectors.CONNECTOR and account.provider in {providers.IMAP, providers.GOOGLE, providers.MICROSOFT}


async def account_supports_drafts(account: MailAccount) -> bool:
    """Whether the send card offers "save as draft" for this account.

    Gmail and Graph always have a drafts folder. An IMAP account is asked for its folder list
    (nothing is written): without a known drafts folder, also when that lookup fails or takes too
    long, the card offers no saving.
    """
    if not provider_stores_drafts(account):
        return False
    if account.provider != providers.IMAP:
        return True
    if is_seed_account(account.id):
        return False

    async def lookup() -> bool:
        host, port, password = await _imap_access(await service.load_credentials(account))
        return await asyncio.to_thread(_has_drafts_folder, account, host, port, password)

    try:
        return await asyncio.wait_for(lookup(), FOLDER_LOOKUP_SECONDS)
    except Exception as error:
        logger.info("drafts folder lookup failed: %s", type(error).__name__)
        return False


async def _answered(request) -> httpx.Response:
    """Await one provider write. Without an answer the provider may still have stored the draft."""
    try:
        return await request
    except (httpx.ConnectError, httpx.ConnectTimeout):
        raise  # The request never left: certainly nothing was stored.
    except httpx.RequestError:
        # No answer, or one that could not be read: the write may have been applied.
        raise DraftUnconfirmedError() from None


def _ambiguous(status: int) -> bool:
    """A timeout or server-side answer does not say whether the provider applied the write."""
    return status == 408 or status >= 500


def _accepted(response: httpx.Response) -> httpx.Response:
    """Return the answer of an accepted write; a refusal raises, an ambiguous answer is unconfirmed."""
    if _ambiguous(response.status_code):
        raise DraftUnconfirmedError()
    response.raise_for_status()
    return response


async def _save_gmail(token: str, message: EmailMessage, reply_to: MailMessage | None) -> dict[str, Any]:
    resource = {"raw": send.gmail_raw(message)}
    if reply_to and reply_to.thread_id:
        resource["threadId"] = reply_to.thread_id
    async with httpx.AsyncClient(timeout=60, base_url=providers.GMAIL_API) as client:
        response = _accepted(await _answered(client.post("/drafts", json={"message": resource}, headers={"Authorization": f"Bearer {token}"})))
        try:
            draft_id = response.json().get("id")
        except (ValueError, AttributeError):
            draft_id = None  # A 2xx answer means the draft exists, also when its body names no ID.
        return {"status": "saved", "via": "gmail", "id": draft_id}


async def _save_graph(token: str, *, quoted: quotes.Quote, to: list[str], cc: Sequence[str], subject: str, body: str, reply_to: MailMessage | None,
                      forward_of: MailMessage | None, reply_all: bool, attachments: Sequence[ResolvedAttachment]) -> dict[str, Any]:
    payload = send._graph_payload(to=to, cc=cc, subject=subject, body=body)
    headers = {"Authorization": f"Bearer {token}"}
    async with httpx.AsyncClient(timeout=60, base_url=providers.GRAPH_API) as client:
        original = reply_to or forward_of
        if original is None:
            attachments_module.check_total_bytes(sum(len(file.data) for file in attachments))
            if attachments:
                payload["attachments"] = [attachments_module.graph_attachment(attachment) for attachment in attachments]
            # A created message is a draft in the drafts folder until it is sent.
            _accepted(await _answered(client.post("/me/messages", json=payload, headers=headers)))
            return {"status": "saved", "via": "graph"}
        try:
            draft_id, draft_body = await _answered(send._graph_create_draft(client, headers, original, reply=reply_to is not None, reply_all=reply_all))
        except httpx.HTTPStatusError as error:
            if _ambiguous(error.response.status_code):
                raise DraftUnconfirmedError() from None
            raise
        except (KeyError, TypeError, ValueError):
            # Accepted, but the answer names no draft: it cannot be completed or removed.
            raise DraftUnconfirmedError() from None
        try:
            await send._graph_fill_draft(client, headers, draft_id, draft_body, payload, attachments, quoted)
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


async def _imap_access(credentials: dict[str, Any]) -> tuple[str, int, str]:
    """Host, port and password of an IMAP account, with the host checked."""
    host = credentials["imap_host"]
    await transport.check_mail_host(host)
    return host, int(credentials.get("imap_port", 993)), await service.imap_password(credentials)


@contextmanager
def _drafts_mailbox(account: MailAccount, host: str, port: int, password: str) -> Iterator[tuple[imaplib.IMAP4, str]]:
    """Log in and find the drafts folder; yields the connection and the folder's quoted name.

    Blocking. A refused folder list, or one without a drafts folder, raises
    :class:`DraftsUnsupportedError`.
    """
    from api.mail.action_backends import _folder, _ok, _quoted
    from api.mail.actions import ActionUnsupportedError

    connection = transport.open_imap(host, port)
    try:
        _ok(connection.login(account.email_address, password))
        status, listing = connection.list('""', '"*"')
        try:
            if status != "OK":
                raise ActionUnsupportedError()
            target = _quoted(_folder("DRAFTS", listing))
        except ActionUnsupportedError:
            raise DraftsUnsupportedError() from None
        yield connection, target
    finally:
        try:
            connection.logout()
        except (imaplib.IMAP4.error, OSError):
            pass


def _has_drafts_folder(account: MailAccount, host: str, port: int, password: str) -> bool:
    """Blocking, read-only lookup of the drafts folder; runs in a worker thread."""
    with _drafts_mailbox(account, host, port, password):
        return True


def _append_imap(account: MailAccount, host: str, port: int, password: str, message: EmailMessage) -> dict[str, Any]:
    """Blocking IMAP APPEND to the drafts folder; runs in a worker thread."""
    from api.mail.action_backends import _ok

    with _drafts_mailbox(account, host, port, password) as (connection, target):
        raw = message.as_bytes(policy=policy.SMTP)
        for capability in connection.capabilities:
            name, _, limit = capability.partition("=")
            if name == "APPENDLIMIT" and limit.isascii() and limit.isdecimal() and len(raw) > int(limit):
                raise attachments_module.MessageSizeError("message_too_large")
        try:
            answer = connection.append(target, "(\\Draft \\Seen)", imaplib.Time2Internaldate(time.time()), raw)
        except imaplib.IMAP4.abort:
            raise DraftUnconfirmedError() from None
        except imaplib.IMAP4.error:
            raise  # The server refused the command.
        except OSError:
            raise DraftUnconfirmedError() from None
        _ok(answer)
    return {"status": "saved", "via": "imap"}


async def save_draft(
    account: MailAccount, *, to: list[str], cc: Sequence[str] = (), subject: str,
    body: str, reply_to: MailMessage | None = None, forward_of: MailMessage | None = None,
    reply_all: bool = False, credentials: dict[str, Any] | None = None,
    attachments: Sequence[ResolvedAttachment] = (), quoted: quotes.Quote | None = None,
) -> dict[str, Any]:
    """Store one confirmed draft in the account's drafts folder; provider failures are mapped by the caller."""
    if is_seed_account(account.id):
        raise send.SeedAccountError()
    if not provider_stores_drafts(account):
        raise DraftsUnsupportedError()
    subject = send.prefixed_subject(subject, reply_to=reply_to, forward_of=forward_of)
    quoted = quoted or send.quotation(account, reply_to or forward_of)
    credentials = credentials if credentials is not None else await service.load_credentials(account)
    if account.provider == providers.MICROSOFT:
        with quotes.provider_read() if quoted.format != "plain" else nullcontext():
            token = await service.valid_access_token(account, credentials)
        return await _save_graph(token, quoted=quoted, to=to, cc=cc, subject=subject, body=body, reply_to=reply_to, forward_of=forward_of, reply_all=reply_all, attachments=attachments)
    message = await send._message(account, to=to, cc=cc, subject=subject, body=body, reply_to=reply_to,
                                  forward_of=forward_of, attachments=attachments, quoted=quoted)
    if account.provider == providers.GOOGLE:
        token = await service.valid_access_token(account, credentials)
        return await _save_gmail(token, message, reply_to)
    host, port, password = await _imap_access(credentials)
    return await asyncio.to_thread(_append_imap, account, host, port, password, message)
