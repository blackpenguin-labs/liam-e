"""Google Tasks and OAuth requests. Provider bodies and exceptions stay private."""

from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime
from urllib.parse import quote

import httpx
from env.google_tasks import env
from pydantic import BaseModel

TASKS_SCOPE = "https://www.googleapis.com/auth/tasks"
AUTHORIZE = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN = "https://oauth2.googleapis.com/token"
USERINFO = "https://openidconnect.googleapis.com/v1/userinfo"
TASKS = "https://tasks.googleapis.com/tasks/v1"


class ProviderUnavailable(Exception):
    pass


class ReconnectRequired(ProviderUnavailable):
    pass


class WriteRejected(ProviderUnavailable):
    pass


class WriteNotSent(ProviderUnavailable):
    pass


class PreconditionFailed(WriteRejected):
    pass


class TaskGone(Exception):
    pass


class ListOut(BaseModel):
    id: str
    title: str


class RemoteTask(BaseModel):
    id: str
    title: str
    due: date | None
    completed: bool
    notes: str = ""
    etag: str | None = None  # Older snapshots are readable until the next refresh.


@dataclass(frozen=True, repr=False)
class Grant:
    access: str
    refresh: str
    expires: float


def client() -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=10, follow_redirects=False, trust_env=False)


async def _object(response: httpx.Response, *, credential: bool = False, write: bool = False) -> dict:
    try:
        data = response.json()
    except ValueError:
        data = None
    if (
        (not credential and response.status_code == 401)
        or (credential and isinstance(data, dict) and data.get("error") == "invalid_grant")
    ):
        raise ReconnectRequired()
    if write and response.status_code in {400, 403, 404, 429}:
        raise WriteRejected()
    if not response.is_success or not isinstance(data, dict):
        raise ProviderUnavailable()
    return data


async def _request(
    method: str, url: str, *, access: str | None = None, credential: bool = False,
    write: bool = False, task_readback: bool = False, etag: str | None = None, **kwargs,
) -> dict:
    try:
        async with client() as http:
            headers = {"Authorization": f"Bearer {access}"} if access else {}
            if etag:
                headers["If-Match"] = etag
            response = await http.request(method, url, headers=headers, **kwargs)
    except (httpx.ConnectError, httpx.ConnectTimeout):
        if write:
            raise WriteNotSent() from None
        raise ProviderUnavailable() from None
    except httpx.HTTPError:
        raise ProviderUnavailable() from None
    if task_readback and response.status_code == 404:
        raise TaskGone()
    if etag and response.status_code == 412:
        raise PreconditionFailed()
    if method == "DELETE" and response.is_success:
        if response.status_code == 204:
            return {}
        raise ProviderUnavailable()
    if method == "PATCH" and response.is_success and response.status_code != 200:
        raise ProviderUnavailable()
    return await _object(response, credential=credential, write=write)


@dataclass(repr=False)
class ReadAccess:
    """A batch of Google GETs sharing at most one recovery from an access-token refusal."""

    token: str
    refresh: Callable[[], Awaitable[str]]
    renewed: bool = False

    async def get(self, url: str, **kwargs) -> dict:
        try:
            return await _request("GET", url, access=self.token, **kwargs)
        except ReconnectRequired:
            if self.renewed:
                raise ProviderUnavailable() from None
        self.renewed = True
        self.token = await self.refresh()
        try:
            return await _request("GET", url, access=self.token, **kwargs)
        except ReconnectRequired:
            # Refusal of a newly issued token does not prove the refresh grant was rejected.
            raise ProviderUnavailable() from None


async def token(form: dict, *, previous_refresh: str | None = None) -> Grant:
    # The token exchange authenticates with the client and grant, without an access token.
    data = await _request("POST", TOKEN, credential=True, data={
        "client_id": env.google_tasks_oauth_client_id or "",
        "client_secret": env.google_tasks_oauth_client_secret or "",
        **form,
    })
    try:
        access = data["access_token"]
        refresh = data.get("refresh_token") or previous_refresh
        seconds = int(data["expires_in"])
        scope = data.get("scope")
        if not isinstance(access, str) or not access or not isinstance(refresh, str) or not refresh or seconds <= 0:
            raise ValueError
        if scope is not None and (not isinstance(scope, str) or TASKS_SCOPE not in scope.split()):
            raise ReconnectRequired()
        return Grant(access, refresh, datetime.now(UTC).timestamp() + seconds)
    except (KeyError, TypeError, ValueError, OverflowError):
        raise ProviderUnavailable() from None


async def subject(access: str) -> str:
    # The caller checks the subject immediately after Google issues the token.
    # This identity check is part of renewal itself.
    data = await _request("GET", USERINFO, access=access)
    value = data.get("sub")
    if not isinstance(value, str) or not value or len(value) > 255:
        raise ProviderUnavailable()
    return value


async def pages(url: str, access: ReadAccess, params: dict) -> AsyncIterator[dict]:
    seen: set[str] = set()
    while True:
        data = await access.get(url, params=params)
        items = data.get("items", [])
        if not isinstance(items, list) or any(not isinstance(item, dict) for item in items):
            raise ProviderUnavailable()
        for item in items:
            yield item
        next_page = data.get("nextPageToken")
        if not next_page:
            return
        # Bound the page chain and reject repeated tokens.
        if not isinstance(next_page, str) or next_page in seen or len(seen) >= 2000:
            raise ProviderUnavailable()
        seen.add(next_page)
        params = {**params, "pageToken": next_page}


def _text(data: dict, key: str, limit: int) -> str:
    value = data.get(key)
    if not isinstance(value, str) or not value or len(value) > limit:
        raise ProviderUnavailable()
    return value


async def lists(access: ReadAccess) -> list[ListOut]:
    return [ListOut(id=_text(item, "id", 1024), title=_text(item, "title", 1024))
            async for item in pages(f"{TASKS}/users/@me/lists", access, {"maxResults": 1000})]


async def task_list(access: ReadAccess, list_id: str) -> ListOut:
    data = await access.get(f"{TASKS}/users/@me/lists/{quote(list_id, safe='')}")
    if _text(data, "id", 1024) != list_id:
        raise ProviderUnavailable()
    return ListOut(id=list_id, title=_text(data, "title", 1024))


def task_url(list_id: str) -> str:
    return f"{TASKS}/lists/{quote(list_id, safe='')}/tasks"


def task_date(value: object) -> date | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ProviderUnavailable()
    try:
        return datetime.fromisoformat(value).date()
    except ValueError:
        raise ProviderUnavailable() from None


def _task(item: dict) -> RemoteTask:
    status = item.get("status")
    title, notes, etag = item.get("title", ""), item.get("notes", ""), item.get("etag")
    if (status not in ("needsAction", "completed") or not isinstance(title, str) or len(title) > 1024
            or not isinstance(notes, str) or len(notes) > 8192):
        raise ProviderUnavailable()
    if etag is not None and (not isinstance(etag, str) or not 0 < len(etag) <= 1024
                             or not etag.isascii() or not etag.isprintable() or etag.strip() != etag or etag == "*"):
        raise ProviderUnavailable()
    return RemoteTask(id=_text(item, "id", 1024), title=title, notes=notes, etag=etag,
                      due=task_date(item.get("due")), completed=status == "completed")


def ordered(tasks: list[RemoteTask]) -> list[RemoteTask]:
    return sorted(tasks, key=lambda item: (item.due is None, item.due or date.max, item.title, item.id))


async def tasks(access: ReadAccess, list_id: str) -> list[RemoteTask]:
    found: dict[str, RemoteTask] = {}
    async for item in pages(task_url(list_id), access, {
        "maxResults": 100, "showCompleted": "true", "showHidden": "true",
        "showDeleted": "true", "showAssigned": "false",
    }):
        item_id = _text(item, "id", 1024)
        if item.get("deleted") is True or item.get("hidden") is True or item.get("assignmentInfo"):
            found.pop(item_id, None)
            continue
        found[item_id] = _task(item)
    return ordered(list(found.values()))


def _visible_task(data: dict, task_id: str) -> RemoteTask:
    if data.get("id") != task_id or data.get("hidden") or data.get("assignmentInfo"):
        raise ProviderUnavailable()
    if data.get("deleted") is True:
        raise TaskGone()
    task = _task(data)
    if not task.etag:
        raise ProviderUnavailable()
    return task


async def live_task(access: ReadAccess, list_id: str, task_id: str) -> RemoteTask:
    data = await access.get(f"{task_url(list_id)}/{quote(task_id, safe='')}", task_readback=True)
    return _visible_task(data, task_id)


async def change_task(
    access: str, list_id: str, current: RemoteTask, target: RemoteTask | None,
) -> RemoteTask | None:
    url = f"{task_url(list_id)}/{quote(current.id, safe='')}"
    # Conditional requests are best effort only. The caller must compare the live task first.
    if target is None:
        await _request("DELETE", url, access=access, write=True, etag=current.etag)
        return None
    changes = {}
    if current.title != target.title:
        changes["title"] = target.title
    if current.notes != target.notes:
        changes["notes"] = target.notes
    if current.due != target.due:
        changes["due"] = f"{target.due}T00:00:00.000Z" if target.due else None
    if current.completed != target.completed:
        changes["status"] = "completed" if target.completed else "needsAction"
        if not target.completed:
            changes["completed"] = None
    data = await _request("PATCH", url, access=access, write=True, etag=current.etag, json=changes)
    return _visible_task(data, current.id)


@dataclass(frozen=True)
class Receipt:
    id: str | None
    title: str | None
    due: date | None

    def matches(self, title: str, due: str) -> bool:
        return bool(self.id and self.title == title and self.due and self.due.isoformat() == due)


def _receipt(data: dict) -> Receipt:
    raw_id = data.get("id")
    item_id = raw_id if isinstance(raw_id, str) and 0 < len(raw_id) <= 1024 and raw_id not in {".", ".."} else None
    title = data.get("title")
    try:
        due = task_date(data.get("due"))
    except ProviderUnavailable:
        due = None
    return Receipt(item_id, title if isinstance(title, str) else None, due)


async def insert_task(access: str, list_id: str, title: str, due: str) -> Receipt:
    # Only a calendar date reaches Google. No private source or correlation fields are sent.
    return _receipt(await _request("POST", task_url(list_id), access=access, write=True,
                                   json={"title": title, "due": f"{due}T00:00:00.000Z"}))


async def get_task(access: ReadAccess, list_id: str, task_id: str) -> Receipt:
    data = await access.get(f"{task_url(list_id)}/{quote(task_id, safe='')}", task_readback=True)
    if data.get("deleted") is True:
        if data.get("id") == task_id:
            raise TaskGone()
        return _receipt({})
    return _receipt(data)
