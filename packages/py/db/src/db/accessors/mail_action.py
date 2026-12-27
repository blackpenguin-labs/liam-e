"""Record and atomically consume undoable actions."""

import json
from datetime import datetime

from sqlalchemy import delete, select, update

from db.accessors.mail_account import lock_for_write
from db.engine import get_session_maker
from db.models.mail_action import MailAction


async def record(*, message_id: str, account_id: str, kind: str, previous_json: str) -> MailAction:
    row = MailAction(message_id=message_id, account_id=account_id, kind=kind, previous_json=previous_json)
    await save(row)
    return row


async def save(row: MailAction) -> None:
    async with get_session_maker()() as session:
        await lock_for_write(session, row.account_id)
        session.add(row)
        await session.commit()


async def get_many(ids: list[str]) -> list[MailAction]:
    async with get_session_maker()() as session:
        return list((await session.execute(select(MailAction).where(MailAction.id.in_(ids)))).scalars().all())


async def mark_undone(action_id: str, at: datetime) -> bool:
    async with get_session_maker()() as session:
        result = await session.execute(update(MailAction).where(MailAction.id == action_id, MailAction.undone_at.is_(None)).values(undone_at=at).returning(MailAction.id))
        changed = result.scalar_one_or_none() is not None
        await session.commit()
        return changed


async def release(action_id: str) -> None:
    """Release an undo claim after a provider failure so it can be retried."""
    async with get_session_maker()() as session:
        await session.execute(update(MailAction).where(MailAction.id == action_id).values(undone_at=None))
        await session.commit()


async def latest_open(message_id: str, *, excluding: frozenset[str] = frozenset()) -> MailAction | None:
    async with get_session_maker()() as session:
        statement = select(MailAction).where(MailAction.message_id == message_id, MailAction.undone_at.is_(None))
        if excluding:
            statement = statement.where(MailAction.kind.not_in(excluding))
        statement = statement.order_by(MailAction.created_at.desc(), MailAction.id.desc()).limit(1)
        return (await session.execute(statement)).scalar_one_or_none()


async def delete_for_account(account_id: str) -> None:
    async with get_session_maker()() as session:
        await session.execute(delete(MailAction).where(MailAction.account_id == account_id))
        await session.commit()


async def provider_move_names(account_id: str, keys: set[str]) -> dict[str, str]:
    """Recover the last confirmed name of each requested key from persisted moves."""
    names: dict[str, str] = {}
    async with get_session_maker()() as session:
        rows = await session.stream_scalars(
            select(MailAction.previous_json)
            .where(MailAction.account_id == account_id, MailAction.kind == "move")
            .order_by(MailAction.created_at.desc(), MailAction.id.desc())
        )
        async for raw in rows:
            try:
                previous = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(previous, dict):
                continue
            key, name = previous.get("moved_to"), previous.get("moved_to_name")
            if isinstance(key, str) and key in keys and key not in names and isinstance(name, str) and name:
                names[key] = name
                if len(names) == len(keys):
                    break
    return names
