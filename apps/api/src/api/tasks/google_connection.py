"""Private Tasks OAuth binding and atomic snapshots of selected Google lists."""

import base64
import hashlib
import json
import secrets
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import asdict
from datetime import UTC, datetime
from urllib.parse import urlencode
from uuid import uuid4

from cryptography.fernet import Fernet, InvalidToken
from db import get_session_maker
from db.accessors import google_task_write as writes
from db.accessors import google_tasks_connection as store
from db.models.google_tasks_connection import GoogleTasksConnection
from env.google_tasks import env
from pydantic import BaseModel
from sqlmodel.ext.asyncio.session import AsyncSession

from api.tasks import google_provider as google

CALLBACK = "/api/v1/google-tasks/callback"
COOKIE = "liam_google_tasks_oauth"
OAUTH_TTL = 600


class StaleConnection(Exception):
    pass


class WrongAccount(Exception):
    pass


class SnapshotList(BaseModel):
    id: str
    title: str
    tasks: list[google.RemoteTask]


class ConnectionOut(BaseModel):
    configured: bool
    binding_id: str | None
    revision: int
    needs_reconnect: bool
    import_list_ids: list[str]
    export_list_id: str | None


class PendingTaskWrite(BaseModel):
    write_id: str
    list_id: str
    task_id: str


class SnapshotOut(BaseModel):
    binding_id: str | None
    revision: int
    refreshed_at: datetime | None
    snapshot: list[SnapshotList]
    pending: list[PendingTaskWrite]


def _cipher() -> Fernet:
    return Fernet((env.google_tasks_token_encryption_key or "").encode())


def configured() -> bool:
    if not env.google_tasks_oauth_client_id or not env.google_tasks_oauth_client_secret:
        return False
    try:
        _cipher()
    except ValueError:
        return False
    return True


def _seal(value: dict) -> str:
    return _cipher().encrypt(json.dumps(value).encode()).decode()


def _unseal(value: str, *, ttl: int | None = None) -> dict:
    return json.loads(_cipher().decrypt(value.encode(), ttl=ttl))


def out(row: GoogleTasksConnection) -> ConnectionOut:
    return ConnectionOut(
        configured=configured(), binding_id=row.binding_id, revision=row.revision,
        needs_reconnect=row.needs_reconnect, import_list_ids=row.import_list_ids,
        export_list_id=row.export_list_id,
    )


def account_key(row: GoogleTasksConnection) -> str:
    if not row.subject:
        raise StaleConnection()
    return hashlib.sha256(row.subject.encode()).hexdigest()


async def snapshot(session: AsyncSession, row: GoogleTasksConnection) -> SnapshotOut:
    pending = await writes.pending(session, account_key(row), row.import_list_ids) if row.import_list_ids else []
    return SnapshotOut(binding_id=row.binding_id, revision=row.revision, refreshed_at=row.refreshed_at,
                       pending=[PendingTaskWrite.model_validate(item, from_attributes=True) for item in pending],
                       snapshot=[SnapshotList.model_validate(item) for item in row.snapshot.values()])


async def get_snapshot() -> SnapshotOut:
    async with get_session_maker()() as session:
        return await snapshot(session, await store.get(session))


async def get() -> ConnectionOut:
    async with get_session_maker()() as session:
        return out(await store.summary(session))


async def start(origin: str, revision: int) -> tuple[str, str]:
    state = secrets.token_urlsafe(32)
    verifier = secrets.token_urlsafe(48)
    digest = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    async with get_session_maker()() as session:
        row = await store.get(session, lock=True)
        if row.revision != revision:
            raise StaleConnection()
        row.revision += 1
        pending = _seal({"state": state, "verifier": verifier, "revision": row.revision})
        await session.commit()
    query = urlencode({
        "client_id": env.google_tasks_oauth_client_id or "", "redirect_uri": origin + CALLBACK,
        "response_type": "code", "scope": f"openid {google.TASKS_SCOPE}",
        "access_type": "offline", "prompt": "consent", "state": state,
        "code_challenge": digest, "code_challenge_method": "S256",
    })
    return f"{google.AUTHORIZE}?{query}", pending


async def finish(origin: str, *, code: str, state: str, pending: str) -> None:
    try:
        intent = _unseal(pending, ttl=OAUTH_TTL)
        if not secrets.compare_digest(intent["state"].encode(), state.encode()):
            raise StaleConnection()
    except (InvalidToken, ValueError, KeyError, TypeError):
        raise StaleConnection() from None

    async with get_session_maker()() as session:
        row = await store.get(session, lock=True)
        if row.revision != intent["revision"]:
            raise StaleConnection()
        grant = await google.token({"grant_type": "authorization_code", "code": code,
                                    "redirect_uri": origin + CALLBACK, "code_verifier": intent["verifier"]})
        subject = await google.subject(grant.access)
        if row.subject and subject != row.subject:
            raise WrongAccount()
        row.subject = subject
        row.binding_id = row.binding_id or str(uuid4())
        row.encrypted_grant = _seal(asdict(grant))
        row.needs_reconnect = False
        row.revision += 1
        await session.commit()


def require_current(row: GoogleTasksConnection, binding_id: str, revision: int) -> None:
    if row.binding_id != binding_id or row.revision != revision:
        raise StaleConnection()


async def require_live(row: GoogleTasksConnection, *, force_refresh: bool = False) -> str:
    if row.needs_reconnect or not row.encrypted_grant:
        raise google.ReconnectRequired()
    try:
        grant = google.Grant(**_unseal(row.encrypted_grant))
        if force_refresh or grant.expires <= datetime.now(UTC).timestamp() + 60:
            grant = await google.token({"grant_type": "refresh_token", "refresh_token": grant.refresh},
                                       previous_refresh=grant.refresh)
            try:
                subject = await google.subject(grant.access)
            except google.ReconnectRequired:
                raise google.ProviderUnavailable() from None
            if subject != row.subject:
                raise google.ReconnectRequired()
            row.encrypted_grant = _seal(asdict(grant))
        return grant.access
    except (InvalidToken, ValueError, TypeError, google.ReconnectRequired):
        # The caller persists the reconnect flag with its other changes under the same lock.
        raise google.ReconnectRequired() from None


async def reconnect(session: AsyncSession, row: GoogleTasksConnection) -> None:
    row.needs_reconnect = True
    await session.commit()


async def access_for_reads(row: GoogleTasksConnection) -> google.ReadAccess:
    return google.ReadAccess(await require_live(row), lambda: require_live(row, force_refresh=True))


@asynccontextmanager
async def read_access(session: AsyncSession, row: GoogleTasksConnection) -> AsyncIterator[google.ReadAccess]:
    """Save verified renewal or a reconnect flag under the caller's connection lock."""
    try:
        yield await access_for_reads(row)
    except google.ReconnectRequired:
        await reconnect(session, row)
        raise
    except google.ProviderUnavailable:
        # The caller publishes its data only after its reads succeed. Retain any rotated grant.
        await session.commit()
        raise


async def available_lists() -> list[google.ListOut]:
    async with get_session_maker()() as session:
        row = await store.get(session, lock=True)
        async with read_access(session, row) as access:
            result = await google.lists(access)
        await session.commit()
        return result


async def select_lists(binding_id: str, revision: int, import_ids: list[str], export_id: str | None) -> ConnectionOut:
    async with get_session_maker()() as session:
        row = await store.get(session, lock=True)
        require_current(row, binding_id, revision)
        async with read_access(session, row) as access:
            choices = {item.id for item in await google.lists(access)}
        if set(import_ids) - choices or (export_id is not None and export_id not in choices):
            await session.commit()
            raise StaleConnection()
        row.import_list_ids = list(dict.fromkeys(import_ids))
        row.export_list_id = export_id
        row.snapshot = {key: value for key, value in row.snapshot.items() if key in import_ids}
        row.revision += 1
        await session.commit()
        return out(row)


async def refresh_snapshot(binding_id: str, revision: int) -> SnapshotOut:
    async with get_session_maker()() as session:
        row = await store.get(session, lock=True)
        require_current(row, binding_id, revision)
        if not row.import_list_ids:
            return await snapshot(session, row)
        async with read_access(session, row) as access:
            choices = {item.id: item.title for item in await google.lists(access)}
            fresh = {}
            for list_id in row.import_list_ids:
                if list_id in choices:
                    tasks = await google.tasks(access, list_id)
                    fresh[list_id] = SnapshotList(id=list_id, title=choices[list_id], tasks=tasks).model_dump(mode="json")
        row.snapshot = fresh
        row.refreshed_at = datetime.now(UTC)
        result = await snapshot(session, row)
        await session.commit()
        return result


async def disconnect(binding_id: str, revision: int) -> ConnectionOut:
    async with get_session_maker()() as session:
        row = await store.get(session, lock=True)
        require_current(row, binding_id, revision)
        row.binding_id = row.subject = row.encrypted_grant = row.export_list_id = None
        row.import_list_ids = []
        row.snapshot = {}
        await writes.clear_conflicts(session)
        row.refreshed_at = None
        row.needs_reconnect = False
        row.revision += 1
        await session.commit()
        return out(row)
