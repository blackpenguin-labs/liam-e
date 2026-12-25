"""Shared request and response models for the routine routers. Private module: not a route."""

from datetime import datetime
from typing import Annotated, Literal

from db.models.routine import Routine
from db.models.routine_run import RoutineRun
from pydantic import BaseModel, ConfigDict, Field

from api.errors import quiet_validation_route
from api.routines.service import MAX_NAME, MAX_PROMPT

QuietRoute = quiet_validation_route("routine_invalid", "Prüfe die Angaben zur Routine: Name, Auftrag, Auswahl und Zeitplan.")

Identifier = Annotated[str, Field(min_length=1, max_length=100)]
TaskSource = Literal["none", "all", "unlinked", "account"]


class RoutineFields(BaseModel):
    """What the owner stores. The three scopes are a ceiling for each run, never a grant."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=MAX_NAME)
    prompt: str = Field(min_length=1, max_length=MAX_PROMPT)
    skill_id: Identifier | None = None
    # ``null``: every account the chat grant holds when a run starts.
    account_ids: list[Identifier] | None = Field(default=None, max_length=100)
    # ``null``: every calendar the chat can read when a run starts.
    calendar_source_ids: list[Identifier] | None = Field(default=None, max_length=200)
    task_source: TaskSource = "none"
    task_source_account_id: Identifier | None = None
    # Local wall time ``YYYY-MM-DDTHH:MM`` in ``timezone``, the first planned time.
    start_local: str = Field(min_length=16, max_length=16)
    timezone: str = Field(min_length=1, max_length=64)
    # FREQ=DAILY, WEEKLY or MONTHLY as for tasks (no COUNT or UNTIL), or FREQ=HOURLY with INTERVAL.
    rrule: str = Field(min_length=1, max_length=200)


class RoutineCreateIn(RoutineFields):
    pass


class RoutineUpdateIn(BaseModel):
    """Only the fields sent are changed."""

    model_config = ConfigDict(extra="forbid")

    expected_version: int = Field(ge=1)
    name: str | None = Field(default=None, min_length=1, max_length=MAX_NAME)
    prompt: str | None = Field(default=None, min_length=1, max_length=MAX_PROMPT)
    skill_id: Identifier | None = None
    account_ids: list[Identifier] | None = Field(default=None, max_length=100)
    calendar_source_ids: list[Identifier] | None = Field(default=None, max_length=200)
    task_source: TaskSource | None = None
    task_source_account_id: Identifier | None = None
    start_local: str | None = Field(default=None, min_length=16, max_length=16)
    timezone: str | None = Field(default=None, min_length=1, max_length=64)
    rrule: str | None = Field(default=None, min_length=1, max_length=200)


class RoutineVersionIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_version: int = Field(ge=1)


class RoutineRunOut(BaseModel):
    id: str
    routine_id: str
    origin: Literal["schedule", "manual"]
    planned_at: datetime
    status: Literal["queued", "running", "done", "failed", "skipped"]
    # A fixed code, empty for a run that is open or done.
    error_code: str
    conversation_id: str | None
    started_at: datetime | None
    finished_at: datetime | None
    created_at: datetime

    @classmethod
    def from_model(cls, row: RoutineRun) -> "RoutineRunOut":
        return cls.model_validate(row, from_attributes=True)


class RoutineOut(BaseModel):
    id: str
    name: str
    prompt: str
    skill_id: str | None
    account_ids: list[str] | None
    calendar_source_ids: list[str] | None
    task_source: TaskSource
    task_source_account_id: str | None
    start_local: str
    timezone: str
    rrule: str
    is_active: bool
    version: int
    # The next planned time; ``null`` while the routine is paused.
    next_run_at: datetime | None
    created_at: datetime
    updated_at: datetime
    last_run: RoutineRunOut | None

    @classmethod
    def from_model(cls, row: Routine, last_run: RoutineRun | None = None) -> "RoutineOut":
        return cls(**{name: getattr(row, name) for name in cls.model_fields if name != "last_run"},
                   last_run=RoutineRunOut.from_model(last_run) if last_run else None)
