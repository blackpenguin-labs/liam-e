"""A routine: a stored prompt the worker runs as a read-only chat turn on a schedule.

The scopes are a ceiling, not a grant. ``account_ids`` and ``calendar_source_ids`` name what a
run may read at most (``None`` follows the chat grant, or every readable calendar, as it stands at
run time); each run intersects them with what is granted then. ``task_source`` and
``task_source_account_id`` are the local task scope of a chat turn; Google Tasks is never part of
a routine. ``skill_id`` names a skill definition, whose active revision is resolved per run.

The schedule is ``start_local`` (a naive local wall time, ``YYYY-MM-DDTHH:MM``), ``timezone`` (an
IANA name) and ``rrule``, the shape ``task_schedule_revision`` uses. ``next_run_at`` is the next
planned time in UTC and the only thing the scheduler reads; it is empty while the routine is
paused. ``version`` guards updates, resuming and deletion.
"""

from datetime import datetime

from sqlalchemy import JSON, Column, Index, Text
from sqlmodel import Field, SQLModel

from db.models._common import new_id, utc_datetime_column, utcnow


def _optional_list():
    return Field(default=None, sa_column=Column(JSON(none_as_null=True), nullable=True))


class Routine(SQLModel, table=True):
    __tablename__ = "routine"
    __table_args__ = (Index("ix_routine_due", "is_active", "next_run_at"),)

    id: str = Field(default_factory=new_id, primary_key=True)
    name: str
    prompt: str = Field(sa_column=Column(Text, nullable=False))
    skill_id: str | None = None
    account_ids: list[str] | None = _optional_list()
    calendar_source_ids: list[str] | None = _optional_list()
    task_source: str = "none"
    task_source_account_id: str | None = None
    start_local: str
    timezone: str
    rrule: str
    is_active: bool = True
    version: int = 1
    next_run_at: datetime | None = Field(default=None, sa_column=utc_datetime_column(nullable=True))
    created_at: datetime = Field(default_factory=utcnow, sa_column=utc_datetime_column())
    updated_at: datetime = Field(default_factory=utcnow, sa_column=utc_datetime_column())
