"""Owner edits to selected Google tasks. Only the original claimant may dispatch."""

import hashlib
import re
from collections.abc import Awaitable, Callable
from datetime import date
from typing import Annotated, Literal
from uuid import UUID

from db import get_session_maker
from db.accessors import google_task_write as writes
from db.accessors import google_tasks_connection as bindings
from db.models.google_task_write import GoogleTaskWrite
from db.models.google_tasks_connection import GoogleTasksConnection
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy.ext.asyncio import AsyncSession

from api.tasks import google_connection as connection
from api.tasks import google_provider as google


class EditTask(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["edit"]
    title: str = Field(min_length=1, max_length=1024, pattern=r"\S")
    notes: str = Field(max_length=8192)
    due: date | None

    @field_validator("due", mode="before")
    @classmethod
    def date_only(cls, value):
        if value is not None and (not isinstance(value, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value)):
            raise ValueError("Expected a calendar date.")
        return value


class SetTaskStatus(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["complete", "reopen"]


class DeleteTask(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["delete"]
    confirm_delete: Literal[True]

    @field_validator("confirm_delete", mode="before")
    @classmethod
    def confirmed(cls, value: object) -> Literal[True]:
        if value is not True:
            raise ValueError("Deletion needs confirmation.")
        return value


class TaskWriteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    binding_id: str = Field(min_length=1, max_length=36)
    revision: int = Field(ge=1)
    write_id: UUID
    list_id: str = Field(min_length=1, max_length=1024)
    task_id: str = Field(min_length=1, max_length=1024)
    expected_etag: str = Field(min_length=1, max_length=1024)
    change: Annotated[EditTask | SetTaskStatus | DeleteTask, Field(discriminator="action")]

    def target(self, task: google.RemoteTask) -> google.RemoteTask | None:
        if isinstance(self.change, DeleteTask):
            return None
        if isinstance(self.change, EditTask):
            return task.model_copy(update=self.change.model_dump(exclude={"action"}))
        return task.model_copy(update={"completed": self.change.action == "complete"})


class TaskWriteOut(BaseModel):
    write_id: str
    status: Literal["running", "done", "unknown", "conflict", "failed"]
    current: google.RemoteTask | None


def _out(record: GoogleTaskWrite) -> TaskWriteOut:
    return TaskWriteOut(write_id=record.write_id, status=record.status, current=record.conflict)


def _digest(task: google.RemoteTask) -> str:
    return hashlib.sha256(task.model_dump_json(exclude={"etag"}).encode()).hexdigest()


def _cached(row: GoogleTasksConnection, body: TaskWriteRequest) -> google.RemoteTask:
    if body.list_id not in row.import_list_ids or body.list_id in (".", "..") or body.task_id in (".", ".."):
        raise connection.StaleConnection()
    for task in row.snapshot.get(body.list_id, {}).get("tasks", []):
        if task["id"] == body.task_id:
            return google.RemoteTask.model_validate(task)
    raise connection.StaleConnection()


def _done(row: GoogleTasksConnection, record: GoogleTaskWrite, task: google.RemoteTask | None) -> None:
    record.status = "done"
    if record.list_id in row.snapshot:
        group = connection.SnapshotList.model_validate(row.snapshot[record.list_id])
        tasks = [item for item in group.tasks if item.id != record.task_id]
        if task:
            tasks.append(task)
        group.tasks = google.ordered(tasks)
        row.snapshot = {**row.snapshot, record.list_id: group.model_dump(mode="json")}


def _matches(record: GoogleTaskWrite, task: google.RemoteTask) -> bool:
    return task.etag != record.expected_etag and _digest(task) == record.target_hash


async def execute(
    body: TaskWriteRequest, *, claim_card: Callable[[AsyncSession], Awaitable[None]] | None = None,
) -> TaskWriteOut:
    write_id = str(body.write_id)
    fingerprint = hashlib.sha256(body.model_dump_json().encode()).hexdigest()
    async with get_session_maker()() as session:
        # Commit a chat card and its receipt together, before dispatch. A running
        # card always has a receipt that can be checked after a crash.
        if claim_card is not None:
            await claim_card(session)
        row = await bindings.get(session, lock=True)
        account = connection.account_key(row)
        existing = await writes.get(session, write_id)
        if existing:
            if claim_card is not None or existing.account_key != account or existing.request_hash != fingerprint:
                raise connection.StaleConnection()
            return _out(existing)
        connection.require_current(row, body.binding_id, body.revision)
        cached = _cached(row, body)
        pending = await writes.pending(session, account, [body.list_id])
        if any(item.task_id == body.task_id for item in pending):
            raise connection.StaleConnection()
        target = body.target(cached)
        session.add(GoogleTaskWrite(
            write_id=write_id, account_key=account, list_id=body.list_id, task_id=body.task_id,
            request_hash=fingerprint, expected_etag=body.expected_etag,
            target_hash=_digest(target) if target else None,
        ))
        await session.commit()

    # Release the claim transaction before any provider I/O. A crash leaves a durable
    # running receipt. Never dispatch it from a duplicate request or a check.
    async with get_session_maker()() as session:
        row = await bindings.get(session, lock=True)
        record = await writes.get(session, write_id)
        assert record is not None
        if record.status != "running":
            return _out(record)
        try:
            connection.require_current(row, body.binding_id, body.revision)
            if connection.account_key(row) != account or body.list_id not in row.import_list_ids:
                raise connection.StaleConnection()
            await _dispatch(row, record, cached, target)
        except google.ReconnectRequired:
            row.needs_reconnect = True
            record.status = "failed"
        except (connection.StaleConnection, google.ProviderUnavailable):
            record.status = "failed"
        await session.commit()
        return _out(record)


async def _dispatch(
    row: GoogleTasksConnection, record: GoogleTaskWrite,
    cached: google.RemoteTask, target: google.RemoteTask | None,
) -> None:
    access = await connection.access_for_reads(row)
    try:
        live = await google.live_task(access, record.list_id, record.task_id)
    except google.TaskGone:
        record.status = "conflict"
        return
    if live.etag != record.expected_etag or live != cached:
        record.status = "conflict"
        record.conflict = live.model_dump(mode="json")
        return
    if live == target:
        _done(row, record, live)
        return
    token = await connection.require_live(row)
    try:
        result = await google.change_task(token, record.list_id, live, target)
    except google.PreconditionFailed:
        record.status = "conflict"
        try:
            current = await google.live_task(await connection.access_for_reads(row), record.list_id, record.task_id)
            record.conflict = current.model_dump(mode="json")
        except google.ReconnectRequired:
            row.needs_reconnect = True
        except (google.TaskGone, google.ProviderUnavailable):
            pass
    except (google.WriteNotSent, google.WriteRejected, google.ReconnectRequired):
        record.status = "failed"
    except (google.ProviderUnavailable, google.TaskGone):
        record.status = "unknown"
    else:
        if result is None or _matches(record, result):
            _done(row, record, result)
        else:
            record.status = "unknown"


async def check(binding_id: str, revision: int, write_id: str) -> TaskWriteOut:
    async with get_session_maker()() as session:
        row = await bindings.get(session, lock=True)
        connection.require_current(row, binding_id, revision)
        record = await writes.get(session, write_id)
        if (not record or record.account_key != connection.account_key(row)
                or record.list_id not in row.import_list_ids):
            raise connection.StaleConnection()
        if record.status in ("running", "unknown"):
            # Dispatch holds this same lock. If a check wins the race before dispatch,
            # retiring "running" also prevents that claimant from sending afterwards.
            record.status = "unknown"
            async with connection.read_access(session, row) as access:
                try:
                    current = await google.live_task(access, record.list_id, record.task_id)
                except google.TaskGone:
                    if record.target_hash is None:
                        # A missing or inaccessible list is not proof of task deletion.
                        await google.task_list(access, record.list_id)
                        _done(row, record, None)
                else:
                    if _matches(record, current):
                        _done(row, record, current)
            await session.commit()
        return _out(record)
