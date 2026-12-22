"""Owner-managed, app-side folders and labels."""

from typing import Literal
from datetime import datetime

from db.accessors import mail_filing, mail_filing_usage
from db.models.mail_folder import DestinationColor, MailFolder
from fastapi import APIRouter, Query
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy.exc import IntegrityError

from api.errors import refuse

router = APIRouter()


class DestinationIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=120)
    kind: Literal["folder", "label"]
    color: DestinationColor = 'none'


class RenameIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=120)
    color: DestinationColor | None = None

    @model_validator(mode='after')
    def validate_color(self):
        if 'color' in self.model_fields_set and self.color is None:
            raise ValueError('Choose a palette color')
        return self


class FilingIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    message_ids: list[str] = Field(min_length=1, max_length=100)
    folder_id: str | None = None
    add_labels: list[str] = Field(default_factory=list, max_length=100)
    remove_labels: list[str] = Field(default_factory=list, max_length=100)


class CreateAndAssignIn(DestinationIn):
    message_id: str = Field(min_length=1, max_length=100)


class DestinationPage(BaseModel):
    items: list[MailFolder]
    next_cursor: str | None


class DisabledRuleOut(BaseModel):
    id: str
    name: str


class DestinationDeleteOut(BaseModel):
    """What deleting a destination did: mail unassigned, rules disabled and reported."""

    destination_id: str
    name: str
    kind: Literal["folder", "label"]
    unassigned: int
    rules: list[DisabledRuleOut]


class QuickActionOut(BaseModel):
    destination: MailFolder
    use_count: int
    last_used_at: datetime
    score: float


@router.get("", operation_id="mail_folders_list")
async def list_destinations() -> list[MailFolder]:
    return await mail_filing.list_destinations()


@router.get('/page', operation_id='mail_folders_page')
async def destination_page(cursor: str | None = Query(default=None, max_length=100), limit: int = Query(default=100, ge=1, le=100)) -> DestinationPage:
    rows, next_cursor = await mail_filing.destination_page(cursor, limit)
    return DestinationPage(items=rows, next_cursor=next_cursor)


@router.get('/quick-actions', operation_id='mail_filing_quick_actions')
async def quick_actions() -> list[QuickActionOut]:
    return [QuickActionOut(destination=row.destination, use_count=row.use_count, last_used_at=row.last_used_at, score=row.score)
            for row in await mail_filing_usage.list_quick_actions()]


@router.post("", operation_id="mail_folder_create")
async def create_destination(body: DestinationIn) -> MailFolder:
    try:
        return await mail_filing.create_destination(body.name, body.kind, body.color)
    except ValueError:
        raise refuse(422, "folder_invalid", "Der Name ist ungültig.") from None
    except IntegrityError:
        raise refuse(409, "folder_exists", "Diesen Namen gibt es schon.") from None


@router.post("/assign", operation_id="mail_filing_assign")
async def assign(body: FilingIn) -> dict[str, bool]:
    kwargs = {"add_labels": body.add_labels, "remove_labels": body.remove_labels}
    if "folder_id" in body.model_fields_set:
        kwargs["folder_id"] = body.folder_id
    try:
        await mail_filing.assign(body.message_ids, **kwargs)
    except LookupError:
        raise refuse(404, "message_not_found", "Die Mail ist nicht mehr da.") from None
    except ValueError:
        raise refuse(422, "filing_invalid", "Diese Zuordnung ist nicht möglich.") from None
    return {"ok": True}


@router.post('/create-and-assign', operation_id='mail_folder_create_and_assign')
async def create_and_assign(body: CreateAndAssignIn) -> MailFolder:
    try:
        return await mail_filing.create_and_assign(body.message_id, body.name, body.kind, body.color)
    except LookupError:
        raise refuse(404, 'message_not_found', 'Die Mail ist nicht mehr da.') from None
    except ValueError:
        raise refuse(422, 'folder_invalid', 'Der Name ist ungültig.') from None
    except IntegrityError:
        raise refuse(409, 'folder_exists', 'Diesen Namen gibt es schon.') from None


@router.patch("/{destination_id}", operation_id="mail_folder_update")
async def rename_destination(destination_id: str, body: RenameIn) -> MailFolder:
    try:
        return await mail_filing.rename_destination(destination_id, body.name, body.color)
    except LookupError:
        raise refuse(404, "folder_not_found", "Der Ordner oder das Label ist nicht mehr da.") from None
    except ValueError:
        raise refuse(422, "folder_invalid", "Der Name ist ungültig.") from None
    except IntegrityError:
        raise refuse(409, "folder_exists", "Diesen Namen gibt es schon.") from None


@router.delete("/{destination_id}", operation_id="mail_folder_delete")
async def delete_destination(destination_id: str, confirm_delete: bool = False) -> DestinationDeleteOut:
    if not confirm_delete:
        raise refuse(422, "folder_confirmation_required", "Bestätige das Löschen.")
    try:
        report = await mail_filing.delete_destination(destination_id)
    except LookupError:
        raise refuse(404, "folder_not_found", "Der Ordner oder das Label ist nicht mehr da.") from None
    return DestinationDeleteOut(destination_id=report.destination_id, name=report.name, kind=report.kind,
                                unassigned=report.unassigned,
                                rules=[DisabledRuleOut(id=rule.id, name=rule.name) for rule in report.rules])
