"""The typed routine command a chat card carries (#305).

A card of kind ``routine`` creates, changes, pauses, resumes or deletes one routine once the owner
clicks it. The command holds the complete values the routine will have, so the card shows exactly
what is stored, and for every change the snapshot it was prepared from (``previous``), so a routine
the owner changed meanwhile is refused instead of overwritten. Only the server fills ``previous``.
"""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from api.routines.service import FIELDS, MAX_NAME, MAX_PROMPT

Identifier = Annotated[str, Field(min_length=1, max_length=100)]
TaskSource = Literal["none", "all", "unlinked", "account"]


class RoutineFields(BaseModel):
    name: str = Field(min_length=1, max_length=MAX_NAME)
    prompt: str = Field(min_length=1, max_length=MAX_PROMPT)
    skill_id: Identifier | None = None
    account_ids: list[Identifier] | None = Field(default=None, max_length=100)
    calendar_source_ids: list[Identifier] | None = Field(default=None, max_length=200)
    task_source: TaskSource = "none"
    task_source_account_id: Identifier | None = None
    start_local: str = Field(min_length=16, max_length=16)
    timezone: str = Field(min_length=1, max_length=64)
    rrule: str = Field(min_length=1, max_length=200)
    is_active: bool = True

    def values(self) -> dict:
        """The stored fields, in the shape ``service.checked`` takes."""
        return {name: getattr(self, name) for name in FIELDS}


class RoutineSnapshot(RoutineFields):
    """The routine as it was when the card was prepared."""

    model_config = ConfigDict(from_attributes=True)
    id: str
    version: int = Field(ge=1)


class RoutineCommand(RoutineFields):
    model_config = ConfigDict(from_attributes=True)
    action: Literal["create", "update", "pause", "resume", "delete"] = "create"
    previous: RoutineSnapshot | None = None
    # The name of the chosen skill, for the card only; the server resolves it again on confirmation.
    skill_name: str | None = Field(default=None, max_length=200)

    @model_validator(mode="after")
    def check_command(self):
        if (self.action == "create") != (self.previous is None):
            raise ValueError("A change needs the saved routine")
        if self.previous is None:
            if not self.is_active:
                raise ValueError("A new routine is active")
            return self
        expected = self.previous.values()
        if self.action in ("pause", "resume"):
            if self.is_active != (self.action == "resume"):
                raise ValueError("Pause and resume set the state")
        elif self.is_active != self.previous.is_active:
            raise ValueError("Use pause or resume")
        if self.action != "update" and self.values() != expected:
            raise ValueError("Unexpected routine edits")
        return self
