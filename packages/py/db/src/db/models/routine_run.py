"""One run of a routine: the durable queue entry and the record of what happened.

``status`` is ``queued``, ``running``, ``done``, ``failed`` or ``skipped``. ``origin`` is
``schedule`` or ``manual``. ``planned_at`` is the scheduled time the run stands for (for a manual
run, the time it was asked for). ``error_code`` is a fixed code, never text. ``conversation_id``
names the conversation the run produced, once it exists and until retention removes it.

Two unique indexes are the database's guards: a routine has at most one open run (``queued`` or
``running``), and at most one scheduled run per planned time. ``attempts`` counts claims, so a
claim that was swept as stale can no longer finish the run; ``locked_at`` is when the current
claim started.
"""

from datetime import datetime

from sqlalchemy import Index, text
from sqlmodel import Field, SQLModel

from db.models._common import new_id, utc_datetime_column, utcnow


class RoutineRun(SQLModel, table=True):
    __tablename__ = "routine_run"
    __table_args__ = (
        Index("uq_routine_run_open", "routine_id", unique=True, postgresql_where=text("status IN ('queued', 'running')")),
        Index("uq_routine_run_planned", "routine_id", "planned_at", unique=True, postgresql_where=text("origin = 'schedule'")),
        Index("ix_routine_run_status_planned", "status", "planned_at"),
        Index("ix_routine_run_routine_created", "routine_id", "created_at"),
    )

    id: str = Field(default_factory=new_id, primary_key=True)
    routine_id: str
    origin: str = "schedule"
    planned_at: datetime = Field(sa_column=utc_datetime_column(nullable=False))
    status: str = "queued"
    error_code: str = ""
    conversation_id: str | None = Field(default=None, index=True)
    attempts: int = 0
    locked_at: datetime | None = Field(default=None, sa_column=utc_datetime_column(nullable=True))
    started_at: datetime | None = Field(default=None, sa_column=utc_datetime_column(nullable=True))
    finished_at: datetime | None = Field(default=None, sa_column=utc_datetime_column(nullable=True))
    created_at: datetime = Field(default_factory=utcnow, sa_column=utc_datetime_column())
