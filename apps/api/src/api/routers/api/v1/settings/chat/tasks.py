"""Owner-managed default task access for new chat conversations.

The default is only what the browser sends with the first turn of a new conversation. Every turn
still names its scope, and the chat routes check it as before, so a saved default grants nothing by
itself and never changes a conversation that already has history.
"""
from typing import Literal, Self

from fastapi import APIRouter, Request
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy.exc import SQLAlchemyError

from api.errors import quiet_validation_route, refuse
from api.routers.api.v1.google_tasks import require_google_tasks_owner
from db.accessors import chat_task_settings
from db.accessors.prompt_template import StaleVersion

router = APIRouter(route_class=quiet_validation_route("chat_task_settings_invalid", "Prüfe die Aufgabenauswahl."))

# `account_and_unlinked` is no default: it exists only in a conversation focused on one mail account.
TaskSource = Literal["none", "all", "unlinked", "account"]


class ChatTaskSettingsOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    version: int
    task_source: TaskSource
    task_source_account_id: str | None
    google_tasks_enabled: bool


class ChatTaskSettingsUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_version: int = Field(ge=1)
    task_source: TaskSource
    task_source_account_id: str | None = Field(default=None, min_length=1, max_length=200)
    google_tasks_enabled: bool = Field(strict=True)

    @model_validator(mode="after")
    def _account_only_with_account_source(self) -> Self:
        if (self.task_source == "account") != (self.task_source_account_id is not None):
            raise ValueError("task_source_account_id belongs to task_source=account")
        return self


def _unavailable():
    return refuse(503, "settings_unavailable", "Die Einstellungen sind gerade nicht erreichbar.")


@router.get("", operation_id="chat_task_settings_get")
async def get_chat_task_settings() -> ChatTaskSettingsOut:
    try:
        return ChatTaskSettingsOut.model_validate(await chat_task_settings.get())
    except SQLAlchemyError:
        raise _unavailable() from None


@router.patch("", operation_id="chat_task_settings_update")
async def update_chat_task_settings(body: ChatTaskSettingsUpdate, request: Request) -> ChatTaskSettingsOut:
    if body.google_tasks_enabled:
        # A turn with Google Tasks needs the bound owner; so does making it the default.
        await require_google_tasks_owner(request)
    try:
        row = await chat_task_settings.update(
            body.expected_version, body.task_source, body.task_source_account_id, body.google_tasks_enabled
        )
        return ChatTaskSettingsOut.model_validate(row)
    except StaleVersion:
        raise refuse(409, "version_conflict", "Die Aufgabenauswahl wurde inzwischen geändert. Lade die Einstellungen erneut.") from None
    except chat_task_settings.AccountNotAvailable:
        raise refuse(422, "chat_task_settings_invalid", "Wähle ein Mailkonto, das der Chat verwenden darf.") from None
    except SQLAlchemyError:
        raise _unavailable() from None
