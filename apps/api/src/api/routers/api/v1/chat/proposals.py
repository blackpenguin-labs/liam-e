"""Explicit confirmation and cancellation of proposed mail actions, plus card file uploads."""

import asyncio
import logging

from db.accessors import mail_draft_attachment as draft_attachment_access
from fastapi import APIRouter, Request
from pydantic import BaseModel, ConfigDict
from starlette.datastructures import UploadFile
from starlette.formparsers import MultiPartException, MultiPartParser
from starlette.requests import ClientDisconnect

from api.errors import refuse
from api.mail import attachments as attachments_module, proposals
from api.mail.chat_schemas import ChatMessageOut, to_message_out
from api.preferences.candidates import PreferenceDecision
from api.errors import quiet_validation_route
from api.tasks.proposals import TaskCreateCommand
from api.skills.types import SkillEdit

logger = logging.getLogger(__name__)
router = APIRouter(route_class=quiet_validation_route('proposal_invalid', 'Prüfe die Angaben des Vorschlags.'))

_UPLOAD_OVERHEAD = 64 * 1024
_UPLOAD_TIMEOUT = 30

ATTACHMENT_UPLOAD_REQUEST_BODY = {
    "required": True,
    "content": {"multipart/form-data": {"schema": {
        "type": "object",
        "required": ["files"],
        "properties": {
            "files": {"type": "array", "items": {"type": "string", "format": "binary"}, "maxItems": 10},
        },
    }}},
}


class ProposalConfirmIn(BaseModel):
    model_config = ConfigDict(extra='forbid')
    preference_decision: PreferenceDecision | None = None
    selected_ids: list[str]
    body: str | None = None
    task_edit: TaskCreateCommand | None = None
    skill_edit: SkillEdit | None = None
    attachment_ids: list[str] = []


def _refuse(error: Exception):
    if isinstance(error, proposals.ProposalNotFoundError):
        raise refuse(404, "proposal_not_found", "Der Vorschlag ist nicht mehr da. Lade die Unterhaltung neu.")
    if isinstance(error, proposals.ProposalStateError):
        raise refuse(409, "proposal_not_pending", "Dieser Vorschlag ist schon erledigt oder abgebrochen. Lade die Unterhaltung neu, um den Stand zu sehen.")
    if isinstance(error, proposals.ProposalContextRevokedError):
        raise refuse(409, "proposal_context_revoked", "Dieser Vorschlag stammt aus einem widerrufenen Kontext. Starte eine neue Unterhaltung.")
    if isinstance(error, proposals.ProposalSelectionError):
        text = "Wähle mindestens einen Eintrag aus." if error.code == "selection_empty" else "Die Auswahl passt nicht zum Vorschlag. Lade die Unterhaltung neu."
        raise refuse(422, error.code, text)
    raise error


@router.post("/{proposal_id}/confirm", operation_id="chat_proposal_confirm", description="Führt die ausgewählten Einträge eines offenen Vorschlags nach Bestätigung aus.")
async def confirm(proposal_id: str, body: ProposalConfirmIn) -> ChatMessageOut:
    try:
        return to_message_out(await proposals.confirm(proposal_id, selected_ids=body.selected_ids, body=body.body, task_edit=body.task_edit,
                                                      preference_decision=body.preference_decision, skill_edit=body.skill_edit,
                                                      attachment_ids=body.attachment_ids))
    except (proposals.ProposalNotFoundError, proposals.ProposalStateError, proposals.ProposalSelectionError, proposals.ProposalContextRevokedError) as error:
        _refuse(error)


@router.post("/{proposal_id}/attachments", operation_id="chat_proposal_attachment_upload",
             description="Lädt Dateien für eine offene Sendekarte hoch; sie leben bis zur Bestätigung oder dem Abbrechen der Karte.",
             openapi_extra={"requestBody": ATTACHMENT_UPLOAD_REQUEST_BODY})
async def upload_attachments(proposal_id: str, request: Request) -> ChatMessageOut:
    """Store one or more browser files on a pending send card, bounded in size and count."""
    try:
        message = await proposals.get_pending_send_card(proposal_id)
    except (proposals.ProposalNotFoundError, proposals.ProposalStateError) as error:
        _refuse(error)
    proposal = proposals.proposal_view(message)
    assert proposal is not None and proposal.draft is not None
    draft = proposal.draft
    if not draft.attachments_supported:
        raise refuse(409, "attachment_unsupported", "Für dieses Konto sind keine Anhänge verfügbar.")
    max_bytes, max_count, max_total = attachments_module.limits()
    uploads = []
    if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "multipart/form-data":
        raise refuse(422, "attachment_invalid", "Erwarte eine Datei.")
    try:
        async with asyncio.timeout(_UPLOAD_TIMEOUT):
            form = await MultiPartParser(
                request.headers, _bounded_body(request, max_total + _UPLOAD_OVERHEAD),
                max_files=32, max_fields=0, max_part_size=256,
            ).parse()
    except TimeoutError:
        raise refuse(413, "attachment_too_large", "Die Datei ist zu groß.") from None
    except (MultiPartException, ClientDisconnect, ValueError):
        raise refuse(422, "attachment_invalid", "Die Datei ließ sich nicht lesen.") from None
    try:
        files = [item for item in form.multi_items() if item[0] == "files"]
        if not files or any(not isinstance(item[1], UploadFile) for item in files):
            raise refuse(422, "attachment_invalid", "Erwarte eine Datei.")
        existing = [attachment for attachment in draft.attachments if attachment.source == "uploaded"]
        if len(existing) + len(files) > max_count:
            raise refuse(422, "attachment_limit", "Zu viele Dateien an dieser Karte.")
        stored_bytes = await draft_attachment_access.total_bytes_for_proposal(proposal_id)
        # Read and validate every file before storing any of them, so a refusal leaves no row.
        pending = []
        for _, upload in files:
            if not upload.size:
                raise refuse(422, "attachment_invalid", "Die Datei ist leer.")
            if upload.size > max_bytes:
                raise refuse(413, "attachment_too_large", "Die Datei ist zu groß.")
            if stored_bytes + upload.size > max_total:
                raise refuse(413, "attachment_too_large", "Die Anhänge dieser Karte sind zusammen zu groß.")
            stored_bytes += upload.size
            content = await upload.read()
            if len(content) > max_bytes:
                raise refuse(413, "attachment_too_large", "Die Datei ist zu groß.")
            if not content:
                raise refuse(422, "attachment_invalid", "Die Datei ist leer.")
            name = attachments_module.sanitize_name(upload.filename)
            pending.append((name, attachments_module.guess_content_type(name, upload.content_type), content))
        for name, content_type, content in pending:
            row = await draft_attachment_access.add(proposal_id=proposal_id, name=name, content_type=content_type, content=content)
            draft.attachments.append(proposals.DraftAttachment(
                id=f"upload-{row.id}", name=name, size=row.size, content_type=content_type,
                source="uploaded", selected=True, upload_id=row.id))
            uploads.append(row)
    finally:
        await form.close()
    if not uploads:
        raise refuse(422, "attachment_invalid", "Erwarte eine Datei.")
    await draft_attachment_access.sweep_expired()
    try:
        updated = await proposals.update_send_card(message, proposal)
    except (proposals.ProposalNotFoundError, proposals.ProposalStateError) as error:
        _refuse(error)
    return to_message_out(updated)


async def _bounded_body(request: Request, limit: int):
    received = 0
    async for chunk in request.stream():
        received += len(chunk)
        if received > limit:
            raise refuse(413, "attachment_too_large", "Die Datei ist zu groß.")
        yield chunk


@router.post("/{proposal_id}/check", operation_id="chat_proposal_check")
async def check(proposal_id: str) -> ChatMessageOut:
    from api.calendar.writes import WriteError
    try:
        return to_message_out(await proposals.recheck_calendar_card(proposal_id))
    except WriteError as error:
        raise refuse(error.status, error.code, "Der Stand konnte nicht geprüft werden. Versuch es später erneut.") from None
    except (proposals.ProposalNotFoundError, proposals.ProposalStateError) as error:
        _refuse(error)


@router.post("/{proposal_id}/cancel", operation_id="chat_proposal_cancel", description="Verwirft einen offenen Vorschlag, ohne seine Aktionen auszuführen.")
async def cancel(proposal_id: str) -> ChatMessageOut:
    try:
        return to_message_out(await proposals.cancel(proposal_id))
    except (proposals.ProposalNotFoundError, proposals.ProposalStateError) as error:
        _refuse(error)
