"""Owner-written replies. The browser confirms a preview, never supplies the envelope."""

import asyncio
import hashlib
import json
import logging
import smtplib
from typing import Literal
from uuid import UUID

import httpx
from db.accessors import mail_account, mail_action, mail_message
from db.models._common import utcnow
from db.models.mail_account import MailAccount, inbox_only
from db.models.mail_action import MailAction
from db.models.mail_message import MailMessage
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.exc import IntegrityError

from api.errors import refuse
from api.mail import attachments, connector_mailbox, connector_write_results, netguard, quotes, send, service, transport
from api.mail.headers import plain_address
from api.mail.seed_ids import is_seed_account

logger = logging.getLogger(__name__)


class ReplyPreview(BaseModel):
    sender: str
    to: list[str]
    cc: list[str] = Field(description="Additional recipients for Reply all only.")
    subject: str
    quote: str
    quote_format: quotes.QuoteFormat = "plain"
    revision: str


class ReplyRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    request_id: UUID
    revision: str = Field(pattern=r"^[a-f0-9]{64}$")
    mode: Literal["reply", "reply_all"]
    body: str = Field(min_length=1, max_length=100_000)


ReplyStatus = Literal["sent", "unconfirmed", "failed", "quote_unavailable", "attachment_unsupported", quotes.ReadFailure]


class ReplyResult(BaseModel):
    status: ReplyStatus


def _digest(*values: object) -> str:
    return hashlib.sha256(json.dumps(values, separators=(",", ":")).encode()).hexdigest()


def preview(message: MailMessage, account: MailAccount | None) -> ReplyPreview | None:
    if (account is None or not account.is_active or inbox_only(account) or is_seed_account(account.id)
            or message.unverified_connector or message.folder == "SENT"):
        return None
    try:
        to, cc = send.reply_recipients(message, account, reply_all=True)
    except (ValueError, TypeError, AttributeError):
        # A malformed legacy address list must not break reading the message.
        return None
    own = account.email_address.casefold()
    if not to or any(not plain_address(address) or address.casefold() == own for address in to):
        return None
    cc = [address for address in cc if plain_address(address)]
    subject = send.prefixed_subject(message.subject, reply_to=message, forward_of=None)
    quote = send.quote_original(message)
    quote_format = quotes.preview_format(account, message)
    revision = _digest(account.id, account.email_address, message.id, message.provider_uid, message.thread_id,
                       message.rfc_message_id, message.references, to, cc, subject, quote, quote_format, quotes.revision(message))
    return ReplyPreview(sender=account.email_address, to=to, cc=cc, subject=subject, quote=quote, quote_format=quote_format, revision=revision)


async def _dispatch(account: MailAccount, message: MailMessage, draft: ReplyPreview, request: ReplyRequest,
                    files: list[attachments.ResolvedAttachment]) -> ReplyStatus | attachments.SizeFailure:
    all_recipients = request.mode == "reply_all"
    try:
        await send.send_message(
            account, to=draft.to, cc=draft.cc if all_recipients else [], subject=draft.subject,
            body=request.body, reply_to=message, reply_all=all_recipients, attachments=files,
        )
    except (quotes.QuoteReadError, attachments.MessageSizeError) as error:
        return error.code
    except quotes.QuoteUnavailable:
        return "quote_unavailable"
    except attachments.AttachmentsUnsupportedError:
        return "attachment_unsupported"
    except (service.CredentialError, smtplib.SMTPAuthenticationError, connector_mailbox.MailboxUnavailable):
        return "credentials_invalid"
    except (transport.MailHostNotAllowedError, netguard.BlockedAddressError):
        return "host_not_allowed"
    except (send.SendUnconfirmed, connector_write_results.WriteUnconfirmed):
        return "unconfirmed"
    except httpx.HTTPStatusError as error:
        if error.response.status_code == 408 or error.response.is_server_error:
            return "unconfirmed"
        return "failed"
    except (send.SeedAccountError, send.GraphDraftFailed, attachments.AttachmentUnavailableError, connector_write_results.WriteRefused,
            smtplib.SMTPResponseException, smtplib.SMTPRecipientsRefused, httpx.ConnectError, httpx.ConnectTimeout):
        return "failed"
    except Exception:
        # A lost response or unexpected transport error is no proof of refusal.
        return "unconfirmed"
    return "sent"


def _result(status: str) -> ReplyResult:
    if status in attachments.SIZE_FAILURE_MESSAGES:
        raise refuse(413, status, attachments.SIZE_FAILURE_MESSAGES[status])
    return ReplyResult(status=status)


async def _settle(row: MailAction) -> None:
    # The same detached row updates the receipt. A write failure leaves the initial
    # unconfirmed receipt in place without changing the provider's answer to this caller.
    try:
        await mail_action.save(row)
    except Exception:
        logger.warning("reply_receipt_update_failed")


async def submit(message_id: str, request: ReplyRequest, files: list[attachments.ResolvedAttachment]) -> ReplyResult:
    action_id = f"reply:{request.request_id}"
    fingerprint = _digest(message_id, request.model_dump(mode="json"),
                          [(file.name, file.content_type, hashlib.sha256(file.data).hexdigest()) for file in files])

    def replay(row: MailAction) -> ReplyResult:
        receipt = json.loads(row.previous_json)
        if row.kind != "reply" or receipt.get("fingerprint") != fingerprint:
            raise refuse(409, "reply_conflict", "Diese Anfrage gehört zu einer anderen Antwort.")
        return _result(receipt["status"])

    existing = await mail_action.get_many([action_id])
    if existing:
        return replay(existing[0])
    message = await mail_message.get_message(message_id, include_html=True)
    if message is None:
        raise refuse(404, "message_not_found", "Die Mail ist nicht mehr da.")
    account = await mail_account.get_account(message.account_id)
    draft = preview(message, account)
    if (account is None or draft is None or draft.revision != request.revision
            or (request.mode == "reply_all" and not draft.cc)):
        raise refuse(409, "reply_changed", "Öffne die Mail erneut und prüfe die Empfänger.")
    # A new row is an INSERT. Commit before dispatch, with the undo slot already consumed.
    # A crash, cancellation or concurrent request therefore sees an unconfirmed send.
    receipt = {"fingerprint": fingerprint, "status": "unconfirmed"}
    row = MailAction(id=action_id, kind="reply", message_id=message.id, account_id=account.id,
                     previous_json=json.dumps(receipt), undone_at=utcnow())
    try:
        await mail_action.save(row)
    except IntegrityError:
        existing = await mail_action.get_many([action_id])
        if not existing:
            raise
        return replay(existing[0])
    except mail_account.AccountGone:
        raise refuse(409, "reply_changed", "Das Konto ist nicht mehr verbunden.") from None

    status = await _dispatch(account, message, draft, request, files)
    if status != "unconfirmed":
        row.previous_json = json.dumps({**receipt, "status": status})
        # send_message hands back cancellation after acceptance at the next await.
        update = asyncio.create_task(_settle(row))
        try:
            await asyncio.shield(update)
        except asyncio.CancelledError:
            await update
            raise
    return _result(status)
