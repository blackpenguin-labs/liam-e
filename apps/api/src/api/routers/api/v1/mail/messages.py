"""The synced message index: page through messages and read one in full."""

import asyncio
import base64
import binascii
import json
from urllib.parse import quote, urlsplit
import logging
from datetime import UTC, datetime
from typing import Annotated, Literal

from db.accessors import mail_account as account_access
from db.accessors import mail_insight as insight_access
from db.accessors import mail_filing as filing_access
from db.accessors import mail_message as message_access
from db.accessors import mail_reference_snapshot
from db.models.mail_account import MailAccount
from db.models.mail_insight import MailInsight
from db.models.mail_message import IMAP_RETIRED, IMPORTED_FOLDERS, PROVIDER_FOLDER, READ_ONLY_FOLDERS, MailMessage
from fastapi import APIRouter, HTTPException, Path, Query, Request, Response
from pydantic import ValidationError

from api.errors import quiet_validation_route, refuse
from api.llm import provider_name
from api.locales import Locale
from api.mail import actions, attachments, connector_throttle, connector_write_results as write_result, gmail_requests, insights, navigation, newsletters, original, proposals, providers, quotes, replies
from api.mail.headers import sender_name
from api.mail.state import color_indexes
from api.mail.uploads import read_uploads
from api.mcp.exposure import agent_caller, agent_operation_refused
from api.routers.api.v1.mail.schemas import BulkMessageActionIn, BulkMessageActionOut, BulkMessageActionResult, FolderCategory, InsightOut, MessageActionIn, MessageActionOut, MessageDetailOut, MessageHtmlOut, MessageListItemOut, MessageOriginalOut, MessagePageOut, ProviderRateLimitOut

logger = logging.getLogger(__name__)
router = APIRouter()
EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
BUILTIN_FOLDERS = frozenset({"INBOX", "ARCHIVE", "SENT", "SPAM", "TRASH"})


def valid_folder(folder: str) -> bool:
    if folder in BUILTIN_FOLDERS:
        return True
    # A named provider folder key is PROVIDER: plus the Graph folder ID or IMAP wire name
    # (#361). The shared byte limit (MAX_FOLDER_KEY_BYTES) applies to new moves and to
    # discovery, not to reading: the filter accepts every key, however long, so mail already
    # indexed under a longer key stays reachable.
    return folder.startswith(PROVIDER_FOLDER) and len(folder) > len(PROVIDER_FOLDER)


# The message detail reduces the indexed folder to a category: a raw PROVIDER: key is a private
# per-account name and is never returned to any caller (agent callers included).
FOLDER_CATEGORIES = {"INBOX": "inbox", "IMAP_DELETED": "inbox", "ARCHIVE": "archive", "SENT": "sent", IMAP_RETIRED: "archive", "TRASH": "trash", "SPAM": "spam"}


def folder_category(folder: str) -> FolderCategory:
    if folder.startswith(PROVIDER_FOLDER):
        return "named"
    # Unknown keys do not occur in the index; treating them as named keeps the refused actions hidden.
    return FOLDER_CATEGORIES.get(folder, "named")


def encode_cursor(message: MailMessage) -> str:
    key = f"{(message.internal_date or EPOCH).isoformat()}|{message.id}"
    return base64.urlsafe_b64encode(key.encode()).decode().rstrip("=")


def decode_cursor(cursor: str) -> tuple[datetime, str]:
    try:
        raw = base64.b64decode(cursor + "=" * (-len(cursor) % 4), altchars=b"-_", validate=True).decode()
        date_text, message_id = raw.split("|")
        dt = datetime.fromisoformat(date_text)
        if not message_id or dt.tzinfo is None or dt.utcoffset() is None:
            raise ValueError("Invalid cursor key")
        return dt, message_id
    except (ValueError, UnicodeError, binascii.Error) as error:
        raise refuse(422, "cursor_invalid", "Diese Seite konnte nicht geladen werden. Öffne den Posteingang noch einmal.") from error


async def account_display() -> tuple[dict[str, MailAccount], dict[str, int]]:
    accounts = await account_access.list_accounts()
    return {account.id: account for account in accounts}, color_indexes(accounts)


def list_item(message: MailMessage, colors: dict[str, int], insight: MailInsight | None,
              filing: filing_access.Filing | None, *, account: MailAccount | None) -> MessageListItemOut:
    return MessageListItemOut(
        id=message.id, account_id=message.account_id, folder=IMPORTED_FOLDERS.get(message.folder, message.folder),
        imported_read_only=message.folder in READ_ONLY_FOLDERS,
        provider_actions_read_only=actions.unaddressable(message, account),
        color_index=colors.get(message.account_id, 0), subject=message.subject,
        sender_name=sender_name(message.sender), sender_address=message.sender_address,
        snippet=message.snippet, internal_date=message.internal_date,
        is_read=message.is_read, is_flagged=message.is_flagged,
        has_attachments=message.has_attachments,
        deadline=insight.deadline if insight else None,
        needs_reply=insight.needs_reply if insight else False,
        app_folder_id=filing.folder_id if filing else None,
        app_label_ids=filing.label_ids if filing else [],
    )


async def list_messages(
    request: Request,
    cursor: str = "",
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    account_id: Annotated[list[str], Query()] = [],
    unread: bool = False,
    important: bool = False,
    attachments: bool = False,
    q: Annotated[str, Query(max_length=500)] = "",
    folder: str = "INBOX",
    app_folder_id: str | None = None,
    app_label_id: str | None = None,
    provider_label_id: Annotated[str | None, Query(max_length=128)] = None,
) -> MessagePageOut:
    """List messages with filters and an opaque cursor for the next page.

    ``folder`` is a built-in folder (INBOX, ARCHIVE, SENT, SPAM, TRASH) or the key of a named provider
    folder (PROVIDER: plus the Graph folder ID or IMAP wire name, #361), combined with
    exactly one ``account_id`` because folder keys are only unique per account. Sent, spam and named folder filters are
    browser-only. A Gmail ``provider_label_id`` also requires exactly one account and is
    browser-only. Only the browser trash list includes mail trashed outside the app.
    """
    if not valid_folder(folder):
        raise refuse(422, "folder_invalid", "Dieser Ordner ist ungültig.")
    if (folder in ("SENT", "SPAM") or folder.startswith(PROVIDER_FOLDER)) and agent_caller(request):
        raise agent_operation_refused()
    if folder.startswith(PROVIDER_FOLDER) and len(account_id) != 1:
        raise refuse(422, "folder_account_required", "Für einen Anbieter-Ordner wird genau ein Konto benötigt.")
    if provider_label_id is not None:
        if agent_caller(request):
            raise agent_operation_refused()
        if (not navigation.GMAIL_USER_LABEL.fullmatch(provider_label_id) or len(account_id) != 1
                or folder != "INBOX" or app_folder_id is not None or app_label_id is not None):
            raise refuse(422, "label_filter_invalid", "Wähle ein Gmail-Label mit genau einem Konto.")
        account = await account_access.get_account(account_id[0])
        if account is None or not navigation.supports_labels(account):
            raise refuse(404, "account_not_found", "Das Konto ist nicht verfügbar.")
    before = decode_cursor(cursor) if cursor else None
    messages = await message_access.list_page(
        folder=folder, account_ids=account_id or None, owner_view=not agent_caller(request), unread_only=unread,
        important_only=important, with_attachments=attachments, query=q,
        before=before, limit=limit,
        hide_filed=folder == "INBOX" and app_folder_id is None and app_label_id is None and provider_label_id is None,
        app_folder_id=app_folder_id, app_label_id=app_label_id, provider_label_id=provider_label_id,
    )
    ids = [message.id for message in messages if message.folder not in READ_ONLY_FOLDERS]
    insights = await insight_access.get_for_messages(ids)
    filings = await filing_access.for_messages(ids)
    accounts, colors = await account_display()
    return MessagePageOut(
        items=[list_item(message, colors, insights.get(message.id), filings.get(message.id), account=accounts.get(message.account_id))
               for message in messages],
        next_cursor=encode_cursor(messages[-1]) if len(messages) == limit else None,
    )


router.add_api_route(
    "", list_messages, methods=["GET"], operation_id="mail_messages_list",
    summary="List indexed messages by folder",
    route_class_override=quiet_validation_route("mail_message_list_invalid", "Prüfe die Such- und Filterangaben."),
)


@router.post("/actions", operation_id="mail_messages_bulk_action", summary="Apply an undoable action to messages")
@gmail_requests.bulk()
async def bulk_message_action(body: BulkMessageActionIn) -> BulkMessageActionOut:
    """Apply actions independently, with bounded provider concurrency."""
    semaphore = asyncio.Semaphore(4)
    display: asyncio.Task | None = None

    async def apply(message_id: str) -> BulkMessageActionResult:
        nonlocal display
        async with semaphore:
            try:
                action = await actions.apply_action(message_id, body.kind)
            except actions.ActionPartialError as error:
                return BulkMessageActionResult(message_id=message_id, status="partial", folder=error.folder,
                                               error_code=error.error_code, reconciled=error.reconciled, retryable=error.retryable)
            except connector_throttle.RateLimited as error:
                return BulkMessageActionResult(message_id=message_id, status="failed", error_code=connector_throttle.CODE,
                                               retryable=error.retryable)
            except write_result.PermissionMissing as error:
                return BulkMessageActionResult(message_id=message_id, status="failed", error_code=error.code)
            except actions.ActionUnsupportedError:
                return BulkMessageActionResult(message_id=message_id, status="unsupported")
            except HTTPException as error:
                if error.status_code == 404:
                    return BulkMessageActionResult(message_id=message_id, status="not_found")
                code = error.detail.get("code") if isinstance(error.detail, dict) else None
                return BulkMessageActionResult(message_id=message_id, status="failed",
                                               error_code=code if code == write_result.PERMISSION_MISSING else None)
            except Exception as error:
                logger.warning("Bulk action failed: %s", type(error).__name__)
                return BulkMessageActionResult(message_id=message_id, status="failed")
            result = BulkMessageActionResult(message_id=message_id, status="done", action_id=action.id)
            try:
                message = await message_access.get_message(message_id, local_spam=True)
                if message is not None:
                    insights = await insight_access.get_for_messages([message.id])
                    filing = await filing_access.for_messages([message.id])
                    # One account read per request. A failure only drops the display rows.
                    if display is None:
                        display = asyncio.create_task(account_display())
                    accounts, colors = await display
                    result.message = list_item(message, colors, insights.get(message.id), filing.get(message.id),
                                               account=accounts.get(message.account_id))
            except Exception as error:
                logger.warning("Bulk action display failed: %s", type(error).__name__)
            return result

    await actions.require_bulk_support(body.message_ids, body.kind)
    aliases = await message_access.resolve_aliases(body.message_ids)
    targets = {}
    for message_id in body.message_ids:
        targets.setdefault(aliases.get(message_id, message_id), message_id)
    # Resolve the first submitted reference again at dispatch in case its binding was withdrawn.
    return BulkMessageActionOut(results=await asyncio.gather(*(apply(first_id) for first_id in targets.values())))


@router.post("/{message_id}/actions", operation_id="mail_message_action", summary="Apply an undoable message action",
             responses={429: {"model": ProviderRateLimitOut}})
async def message_action(message_id: str, body: MessageActionIn) -> MessageActionOut:
    """Update one message at its provider and retain its previous state for 24-hour undo."""
    try:
        action = await actions.apply_action(message_id, body.kind)
    except actions.ActionUnsupportedError:
        raise refuse(409, "action_unsupported", "Das geht bei dieser Mail nicht.") from None
    except actions.ActionPartialError as error:
        detail: dict[str, str | bool] = {
            "code": error.error_code or "provider_partial",
            "message": "Der Anbieter hat nur einen Teil der Änderung ausgeführt.",
            "folder": error.folder,
        }
        if error.retryable:
            detail["retryable"] = True
        if error.reconciled:
            detail["reconciled"] = True
            detail["message"] = "Die Liste zeigt den aktuellen Ordner. Die Mail wurde durch diese Aktion nicht verschoben."
        raise HTTPException(status_code=409, detail=detail) from None
    except write_result.PermissionMissing as error:
        raise refuse(403, error.code, "Für diese Aktion fehlt dem Connector die Berechtigung.") from None
    except connector_throttle.RateLimited as error:
        raise HTTPException(status_code=429, detail={
            "code": connector_throttle.CODE,
            "message": "Der Mailanbieter begrenzt gerade die Anfragen.",
            "retryable": error.retryable,
        }) from None
    except actions.ActionFailedError:
        raise refuse(502, "provider_failed", "Der Anbieter hat die Änderung nicht bestätigt. Prüfe die Mail nach dem nächsten Abruf.") from None
    message = await message_access.get_message(message_id, local_spam=True)
    if message is None:
        raise refuse(404, "message_not_found", "Die Mail ist nicht mehr da.")
    insights = await insight_access.get_for_messages([message.id])
    accounts, colors = await account_display()
    filing = await filing_access.for_messages([message.id])
    item = list_item(message, colors, insights.get(message.id), filing.get(message.id),
                     account=accounts.get(message.account_id))
    return MessageActionOut(action_id=action.id, message=item)


async def _read_message(message_id: str, request: Request | None, *, preview: bool = False) -> MailMessage | None:
    if preview and not (request and agent_caller(request)):
        # Bind the browser's reply revision to HTML without returning it in the detail.
        message = await message_access.get_message(message_id, include_html=True, owner_view=True)
    else:
        message = await message_access.get_message(message_id)
    if request is not None and agent_caller(request) and message is not None and message.folder == "SENT":
        raise agent_operation_refused()
    return message


@router.get("/{message_id}/insight", operation_id="mail_message_insight", summary="Get a concise mail insight")
async def message_insight(message_id: str, locale: Locale | None = None, request: Request = None) -> InsightOut:
    """Return the cached insight or generate it for this message."""
    try:
        # Cached insights can be returned without loading the mail, including through an alias.
        if request is not None and agent_caller(request) and await _read_message(message_id, request) is None:
            raise insights.MessageNotFound
        row = await insights.get_or_compute(message_id, locale=locale)
    except insights.MessageNotFound:
        raise refuse(404, "message_not_found", "Die Mail ist nicht mehr da.") from None
    except insights.InsightModelAccess as error:
        logger.warning("Insight failed: %s status=%s", *insights.failure_codes(error))
        if provider_name() != "mistral":
            raise refuse(503, "insight_model_server_access", "Der Modellserver lehnt die Anfrage ab, deshalb fehlt die Zusammenfassung. Die Mail neu zu öffnen hilft erst, wenn LLM_API_KEY oder der Zugang am Server geklärt ist.") from None
        raise refuse(503, "insight_model_access", "Mistral sperrt gerade den Zugang zum Modell, deshalb fehlt die Zusammenfassung. Die Mail neu zu öffnen hilft erst, wenn der Zugang in Mistral Studio wieder frei ist.") from None
    except insights.InsightError as error:
        logger.warning("Insight failed: %s status=%s", *insights.failure_codes(error))
        raise refuse(503, "insight_unavailable", "Das Modell antwortet gerade nicht, deshalb fehlt die Zusammenfassung. Öffne die Mail gleich noch mal.") from None
    return InsightOut(points=json.loads(row.points_json), deadline=row.deadline, needs_reply=row.needs_reply,
                      followups=insights.stored_followups(row.followups_json), model=row.model, created_at=row.created_at)


async def _chat_can_unsubscribe(message, local_reference: bool) -> bool:
    """Whether the chat can propose unsubscribing this mail's sender. It resolves senders from their
    newest inbox mail, so the opened mail's own header is not enough: archived mail, or a sender
    whose newest inbox mail has no usable route, offers no unsubscribe (#341)."""
    if local_reference or not message.list_unsubscribe or message.folder != "INBOX" or not message.sender_address:
        return False
    return await newsletters.sender_has_usable_route(message.account_id, message.sender_address)


@router.get("/{message_id}/original", operation_id="mail_message_original", summary="Read the original headers and source of one message")
async def message_original(message_id: str, request: Request = None) -> MessageOriginalOut:
    """Fetch the original without storing it or changing its read status."""
    message = await _read_message(message_id, request)
    if message is None:
        raise refuse(404, "message_not_found", "Die Mail ist nicht mehr da.")
    account = await account_access.get_account(message.account_id)
    if not original.available(account, message):
        raise refuse(409, "original_unavailable", "Bei dieser Mail lässt sich das Original nicht abrufen.")
    try:
        result = await original.fetch(account, message)
    except actions.ActionUnsupportedError:
        raise refuse(409, "original_unavailable", "Bei dieser Mail lässt sich das Original nicht abrufen.") from None
    except Exception as error:
        logger.warning("Original fetch failed: %s", type(error).__name__)
        raise refuse(502, "provider_failed", "Das Original ließ sich beim Anbieter nicht abrufen. Versuch es gleich noch mal.") from None
    return MessageOriginalOut(**result)


@router.get("/{message_id}/html", operation_id="mail_message_html_get", summary="Read bounded HTML for a browser mail view")
async def get_message_html(message_id: str, response: Response) -> MessageHtmlOut:
    message = await message_access.get_message(message_id, include_html=True)
    if message is None:
        raise refuse(404, "message_not_found", "Die Mail ist nicht mehr da.")
    response.headers["Cache-Control"] = "no-store"
    return MessageHtmlOut(html=message.body_html if message.html_status == "available" else None)


@router.get("/{message_id}/quote-images", operation_id="mail_message_quote_images", summary="Check inline images for an open quote preview")
async def quote_images(message_id: str, revision: str, response: Response,
                       proposal_id: str | None = None) -> Literal["omitted", "checked", "unknown", "outlook", quotes.ReadFailure]:
    """Read only the original. Outlook's actual reply draft exists only after confirmation."""
    response.headers["Cache-Control"] = "no-store"
    message = await message_access.get_message(message_id, include_html=True)
    if message is None or message.unverified_connector:
        return "unknown"
    account = await account_access.get_account(message.account_id)
    if account is None or not account.is_active or not original.available(account, message):
        return "unknown"
    try:
        if proposal_id is not None:
            if revision != quotes.revision(message):
                return "unknown"
            quoted = await proposals.preview_quote(proposal_id, account, message)
            if quoted is None:
                return "unknown"
        else:
            draft = replies.preview(message, account)
            if draft is None or draft.revision != revision or draft.quote_format == "plain":
                return "unknown"
            quoted = quotes.Quote(draft.quote, draft.quote_format)
        if account.provider == providers.MICROSOFT:
            return "outlook"
        result = await quotes.mime_quote(account, message, quoted)
    except quotes.QuoteReadError as error:
        return error.code
    except (quotes.QuoteUnavailable, attachments.MessageSizeError):
        return "unknown"
    if result and result.omitted:
        return "omitted"
    return "checked"


@router.get("/{message_id}/attachments/{index}", operation_id="mail_message_attachment_get", summary="Download one attachment of a message",
            response_class=Response, responses={200: {"content": {"application/octet-stream": {"schema": {"type": "string", "format": "binary"}}}}})
async def get_message_attachment(message_id: str, index: Annotated[int, Path(ge=0)]) -> Response:
    """Fetch one attachment from the provider, without storing it or changing the read status.

    Browser-only. The bytes come from a stranger: the content type follows the leading bytes,
    never the sender's declaration, and the response is never rendered on this origin.
    """
    message = await message_access.get_message(message_id)
    if message is None:
        raise refuse(404, "message_not_found", "Die Mail ist nicht mehr da.")
    entries = json.loads(message.attachments_json or "[]")
    if index >= len(entries):
        raise refuse(404, "attachment_not_found", "Diesen Anhang gibt es nicht.")
    account = await account_access.get_account(message.account_id)
    # Attachments are readable exactly where the original message is.
    if not original.available(account, message):
        raise refuse(409, "attachment_download_unsupported", "Bei dieser Mail lassen sich Anhänge nicht abrufen.")
    name = str(entries[index].get("name") or "")
    try:
        result = await attachments.fetch_original(account, message, index=index, name=name, download=True)
    except attachments.AttachmentsUnsupportedError:
        raise refuse(409, "attachment_download_unsupported", "Bei dieser Mail lassen sich Anhänge nicht abrufen.") from None
    except attachments.AttachmentUnavailableError:
        raise refuse(409, "attachment_unretrievable", "Der Anhang lässt sich nicht abrufen.") from None
    except Exception as error:
        logger.warning("Attachment fetch failed: %s", type(error).__name__)
        raise refuse(502, "provider_failed", "Der Anhang ließ sich beim Anbieter nicht abrufen. Versuch es gleich noch mal.") from None
    return Response(content=result.data, media_type=attachments.viewable_type(result.data), headers={
        "Content-Disposition": f"attachment; filename*=UTF-8''{quote(attachments.sanitize_name(result.name), safe='')}",
        "X-Content-Type-Options": "nosniff", "Content-Security-Policy": "sandbox", "Cache-Control": "no-store",
    })


@router.get("/{message_id}", operation_id="mail_message_get", summary="Read one synced message in full")
async def get_message(message_id: str, request: Request = None) -> MessageDetailOut:
    """Return one indexed message or 404 if it does not exist.

    The detail carries the folder only as its category: a raw ``PROVIDER:`` key names a private
    per-account mailbox and is never returned, to browser and agent callers alike. The reader
    uses the category to hide the actions the backend refuses in a named folder.
    """
    message = await _read_message(message_id, request, preview=True)
    local_reference = message is None
    if local_reference:
        message = await mail_reference_snapshot.read(message_id)
    if message is None:
        raise refuse(404, "message_not_found", "Die Mail ist nicht mehr da.")
    restricted = local_reference or message.folder in READ_ONLY_FOLDERS
    insights = {} if restricted else await insight_access.get_for_messages([message.id])
    filing = {} if restricted else await filing_access.for_messages([message.id])
    accounts, colors = await account_display()
    account = accounts.get(message.account_id)
    item = list_item(message, colors, insights.get(message.id), filing.get(message.id), account=account)
    return MessageDetailOut(
        **{**item.model_dump(), "folder": folder_category(item.folder)},
        to=json.loads(message.recipients_json), cc=json.loads(message.cc_json),
        body_text=message.body_text, attachments=[] if item.imported_read_only else json.loads(message.attachments_json),
        thread_id=message.thread_id, can_unsubscribe=await _chat_can_unsubscribe(message, local_reference),
        can_show_original=not restricted and original.available(account, message), local_reference_only=local_reference,
        reply=None if restricted or (request and agent_caller(request)) else replies.preview(message, account),
        chat_reference=not restricted and not message.unverified_connector,
    )


_REPLY_FORM = replies.ReplyRequest.model_json_schema()
_REPLY_FORM["properties"]["files"] = {"type": "array", "items": {"type": "string", "format": "binary"}}


@router.post("/{message_id}/reply", operation_id="mail_message_reply", summary="Send an owner-written reply",
             openapi_extra={"requestBody": {"required": True, "content": {"multipart/form-data": {"schema": _REPLY_FORM}}}})
async def reply(message_id: str, request: Request) -> replies.ReplyResult:
    """Browser only. A request ID identifies one confirmed send, including all its retries."""
    fields, uploads = await read_uploads(request, field_count=4, field_bytes=400_000)
    try:
        body = replies.ReplyRequest.model_validate(fields)
    except ValidationError:
        raise refuse(422, "reply_invalid", "Prüfe deine Antwort.") from None
    if not body.body.strip():
        raise refuse(422, "reply_invalid", "Schreib zuerst eine Antwort.")
    return await replies.submit(message_id, body, [attachments.ResolvedAttachment(*upload) for upload in uploads])
