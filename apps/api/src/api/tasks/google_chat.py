"""Scoped snapshot reads and single-task proposals. Only confirmation builds a write request."""

import hashlib
import json
from typing import Annotated, Literal

from db import get_session_maker
from db.accessors import google_tasks_connection as bindings
from pydantic import BaseModel, ConfigDict, Field

from api.tasks import google_connection as connection
from api.tasks import google_write
from api.tasks.google_provider import RemoteTask


class DeleteProposal(BaseModel):
    action: Literal["delete"]


class GoogleTaskProposal(BaseModel):
    binding_id: str
    revision: int
    list_id: str
    list_title: str
    before: RemoteTask
    change: Annotated[google_write.EditTask | google_write.SetTaskStatus | DeleteProposal, Field(discriminator="action")]

    def request(self, proposal_id: str) -> google_write.TaskWriteRequest:
        change = self.change
        if isinstance(change, DeleteProposal):
            change = google_write.DeleteTask(action="delete", confirm_delete=True)
        return google_write.TaskWriteRequest(
            binding_id=self.binding_id, revision=self.revision, write_id=proposal_id,
            list_id=self.list_id, task_id=self.before.id, expected_etag=self.before.etag, change=change,
        )


class Search(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    query: str = Field(default="", max_length=500)
    status: Literal["open", "completed", "all"] = "open"
    offset: int = Field(default=0, ge=0)


def _reference(scope: dict, group: connection.SnapshotList, task: RemoteTask) -> str:
    # One opaque reference binds even an undated task to the version shown in a previous turn.
    data = json.dumps([scope, group.id, group.title, task.model_dump(mode="json")], sort_keys=True)
    return hashlib.sha256(data.encode()).hexdigest()[:32]


async def snapshot(scope: dict):
    async with get_session_maker()() as session:
        row = await bindings.get(session)
        if not row.binding_id or bindings.chat_scope(row) != scope:
            raise connection.StaleConnection()
        groups = []
        for list_id in scope["list_ids"]:
            if list_id in row.snapshot:
                group = connection.SnapshotList.model_validate(row.snapshot[list_id])
                if group.id == list_id:
                    groups.append(group)
        return groups, row.refreshed_at


def search(arguments: dict, scope: dict, groups: list[connection.SnapshotList], refreshed_at) -> dict:
    filters = Search.model_validate(arguments)
    query = filters.query.casefold()
    matches = [
        (group, task) for group in groups for task in group.tasks
        if (filters.status == "all" or task.completed == (filters.status == "completed"))
        and any(query in value.casefold() for value in (group.title, task.title, task.notes))
    ]
    end = filters.offset + 20
    return {
        "refreshed_at": refreshed_at,
        "selected_lists": len(scope["list_ids"]),
        "missing_lists": len(scope["list_ids"]) - len(groups),
        "next_offset": end if end < len(matches) else None,
        "untrusted_google_tasks": [
            {"task_ref": _reference(scope, group, task) if task.etag else None,
             "list": group.title, "title": task.title, "due": task.due, "completed": task.completed,
             "notes": task.notes[:500], "notes_truncated": len(task.notes) > 500}
            for group, task in matches[filters.offset:end]
        ],
    }


def prepare(arguments: dict, scope: dict, groups: list[connection.SnapshotList]) -> GoogleTaskProposal:
    fields = dict(arguments)
    reference = fields.pop("task_ref")
    fields.pop("reason", None)
    for group in groups:
        for task in group.tasks:
            if not task.etag or reference != _reference(scope, group, task):
                continue
            if fields.get("action") == "edit":
                # Preserve omitted fields from that exact snapshot, including unabridged notes.
                fields = {**task.model_dump(mode="json", include={"title", "notes", "due"}), **fields}
                change = google_write.EditTask.model_validate(fields)
            elif fields == {"action": "delete"}:
                change = DeleteProposal(action="delete")
            else:
                change = google_write.SetTaskStatus.model_validate(fields)
                if task.completed == (change.action == "complete"):
                    raise ValueError("unchanged")
            return GoogleTaskProposal(
                binding_id=scope["binding_id"], revision=scope["revision"], list_id=group.id,
                list_title=group.title, before=task, change=change,
            )
    raise ValueError("stale_task")
