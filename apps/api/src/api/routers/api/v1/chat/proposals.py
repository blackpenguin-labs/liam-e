"""Explicit confirmation, read-back and cancellation of chat proposals, plus card file uploads."""

import asyncio
import logging

from db.accessors import chat_message
from db.accessors import mail_draft_attachment as draft_attachment_access
from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict
from starlette.datastructures import UploadFile
from starlette.formparsers import MultiPartException, MultiPartParser
from starlette.requests import ClientDisconnect

from api.errors import quiet_validation_route, refuse
from api.mail import action_capabilities, attachments as attachments_module, proposals
from api.mail.chat_schemas import ChatMessageOut, to_message_out
from api.preferences.candidates import PreferenceDecision
from api.routers.api.v1.google_tasks import require_google_tasks_owner
from api.skills.types import SkillEdit
from api.tasks.proposals import TaskCreateCommand

logger = logging.getLogger(__name__)


async def _guard_google_card(proposal_id: str, request: Request) -> None:
    message = await chat_message.get_message(proposal_id)
    proposal = proposals.proposal_view(message) if message and message.role == "proposal" else None
    if proposal and proposal.kind == "google_task":
        await require_google_tasks_owner(request)


router = APIRouter(dependencies=[Depends(_guard_google_card)], route_class=quiet_validation_route('proposal_invalid', 'Prüfe die Angaben des Vorschlags.'))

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
    manual_attempt_id: str | None = None
    body: str | None = None
    task_edit: TaskCreateCommand | None = None
    skill_edit: SkillEdit | None = None
    attachment_ids: list[str] = []
    # Delete cards acknowledge their kind. Search cards acknowledge "search" and send no IDs.
    acknowledge: str | None = None


class ProposalSaveDraftIn(BaseModel):
    model_config = ConfigDict(extra='forbid')
    body: str | None = None
    attachment_ids: list[str] = []


# Certain failures of "save as draft": the card stays open, so the answer names the next step.
_DRAFT_SAVE_REFUSALS = {
    "draft_save_failed": (502, "Der Entwurf wurde nicht gespeichert. Der Anbieter hat ihn nicht angenommen. Versuch es gleich noch mal."),
    "draft_save_unsupported": (409, "Für dieses Konto lassen sich hier keine Entwürfe speichern."),
    "draft_credentials_invalid": (409, "Der Entwurf wurde nicht gespeichert, weil die Anmeldung für dieses Konto nicht mehr gilt. Melde dich unter Konten erneut an."),
    "draft_account_gone": (409, "Der Entwurf wurde nicht gespeichert, weil das Konto nicht mehr verbunden ist."),
    "item_gone": (409, "Die Mail ist nicht mehr da."),
    "attachment_unavailable": (409, "Ein Anhang ließ sich nicht mehr abrufen. Es wurde nichts gespeichert."),
    "attachment_unsupported": (409, "Anhänge sind für dieses Konto nicht verfügbar."),
    "host_not_allowed": (409, "Der Mailserver dieses Kontos ist nicht freigegeben."),
}


def _refuse(error: Exception):
    if isinstance(error, proposals.ProposalNotFoundError):
        raise refuse(404, "proposal_not_found", "Der Vorschlag ist nicht mehr da. Lade die Unterhaltung neu.")
    if isinstance(error, proposals.ProposalStateError):
        raise refuse(409, "proposal_not_pending", "Dieser Vorschlag ist schon erledigt oder abgebrochen. Lade die Unterhaltung neu, um den Stand zu sehen.")
    if isinstance(error, proposals.ProposalContextRevokedError):
        raise refuse(409, "proposal_context_revoked", "Dieser Vorschlag stammt aus einem widerrufenen Kontext. Starte eine neue Unterhaltung.")
    if isinstance(error, proposals.ProposalSelectionError):
        if error.code == "selection_empty":
            text = "Wähle mindestens einen Eintrag aus."
        elif error.code == "acknowledge_required":
            text = "Dieser Schritt lässt sich nicht rückgängig machen. Bestätige das ausdrücklich, indem du die Aktion erneut anklickst."
        else:
            text = "Die Auswahl passt nicht zum Vorschlag. Lade die Unterhaltung neu."
        raise refuse(422, error.code, text)
    raise error


@router.post("/{proposal_id}/confirm", operation_id="chat_proposal_confirm",
             responses={409: {"description": "Proposal is no longer pending, its context was revoked, or no selected deletion is supported"}},
             description="Führt nach Bestätigung die ausgewählten Einträge oder die aktuellen Treffer der gespeicherten Suche aus.")
async def confirm(proposal_id: str, body: ProposalConfirmIn) -> ChatMessageOut:
    try:
        updated = await proposals.confirm(
            proposal_id, selected_ids=body.selected_ids, body=body.body, task_edit=body.task_edit,
            preference_decision=body.preference_decision, skill_edit=body.skill_edit,
            attachment_ids=body.attachment_ids, manual_attempt_id=body.manual_attempt_id,
            acknowledge=body.acknowledge,
        )
    except (proposals.ProposalNotFoundError, proposals.ProposalStateError, proposals.ProposalSelectionError, proposals.ProposalContextRevokedError) as error:
        _refuse(error)

    result = to_message_out(updated)
    card = result.proposal
    if card and card.kind in proposals.TRASH_DELETE_KINDS and result.proposal_status == "failed" and card.result:
        problems = card.result.failed
        if problems and all(problem.code == "provider_action_unsupported" for problem in problems):
            raise action_capabilities.unsupported()
    return result


@router.post("/{proposal_id}/save-draft", operation_id="chat_proposal_save_draft",
             description="Speichert den Entwurf einer offenen Sendekarte nach Bestätigung im Entwurfsordner des Kontos. Sendet nichts.")
async def save_draft(proposal_id: str, body: ProposalSaveDraftIn) -> ChatMessageOut:
    """Store a pending send card's draft at the provider; a certain failure keeps the card open."""
    try:
        return to_message_out(await proposals.save_draft(proposal_id, body=body.body, attachment_ids=body.attachment_ids))
    except proposals.DraftSaveError as error:
        status, text = _DRAFT_SAVE_REFUSALS.get(error.code, _DRAFT_SAVE_REFUSALS["draft_save_failed"])
        raise refuse(status, error.code, text) from None
    except (proposals.ProposalNotFoundError, proposals.ProposalStateError, proposals.ProposalSelectionError, proposals.ProposalContextRevokedError) as error:
        _refuse(error)


@router.post("/{proposal_id}/attachments", operation_id="chat_proposal_attachment_upload",
             description="Lädt Dateien für eine offene Sendekarte hoch; sie leben bis zur Bestätigung oder dem Abbrechen der Karte.",
             openapi_extra={"requestBody": ATTACHMENT_UPLOAD_REQUEST_BODY})
async def upload_attachments(proposal_id: str, request: Request) -> ChatMessageOut:
    """Store one or more browser files on a pending send card, bounded in size and count.

    The files are read first; the limit checks, the upload inserts and the card update then run in
    one transaction (``proposals.add_uploads``), so a refused or concurrently claimed upload stores
    nothing and keeps the card as it was.
    """
    max_bytes, max_count, max_total = attachments_module.limits()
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
        if len(files) > max_count:
            raise refuse(422, "attachment_limit", "Zu viele Dateien an dieser Karte.")
        # Read and validate every file before the transaction, so a refusal stores nothing.
        pending = []
        for _, upload in files:
            if not upload.size:
                raise refuse(422, "attachment_invalid", "Die Datei ist leer.")
            if upload.size > max_bytes:
                raise refuse(413, "attachment_too_large", "Die Datei ist zu groß.")
            content = await upload.read()
            if len(content) > max_bytes:
                raise refuse(413, "attachment_too_large", "Die Datei ist zu groß.")
            if not content:
                raise refuse(422, "attachment_invalid", "Die Datei ist leer.")
            name = attachments_module.sanitize_name(upload.filename)
            pending.append((name, attachments_module.guess_content_type(name, upload.content_type), content))
    finally:
        await form.close()
    try:
        updated = await proposals.add_uploads(proposal_id, pending)
    except proposals.UploadRefused as error:
        raise refuse(error.status, error.code, error.message) from None
    except (proposals.ProposalNotFoundError, proposals.ProposalStateError) as error:
        _refuse(error)
    await draft_attachment_access.sweep_expired()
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
        return to_message_out(await proposals.recheck_card(proposal_id))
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
