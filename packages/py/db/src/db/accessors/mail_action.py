"""Record and atomically consume undoable actions."""

import json
from datetime import datetime

from sqlalchemy import delete, select, update

from db.engine import get_session_maker
from db.models.mail_action import MailAction


async def record(*, message_id: str, account_id: str, kind: str, previous_json: str,
                 inbox_source_uid: str | None = None, imap_source_uidvalidity: str | None = None) -> MailAction:
    row = MailAction(message_id=message_id, account_id=account_id, kind=kind, previous_json=previous_json,
                     inbox_source_uid=inbox_source_uid, imap_source_uidvalidity=imap_source_uidvalidity)
    async with get_session_maker()() as session:
        session.add(row)
        await session.commit()
        return row


async def record_pending_move(*, message_id: str, account_id: str, previous_json: str, move_source_uid: str,
                              inbox_source_uid: str | None = None, imap_source_uidvalidity: str | None = None,
                              reuse_id: str | None = None) -> MailAction:
    """Record a move before its provider write, so a sync that observes the removal can reconcile it.

    A retry of the same unsettled move reuses the existing pending record and keeps the copy evidence
    recorded for that destination.
    """
    async with get_session_maker()() as session:
        if reuse_id is not None:
            row = await session.get(MailAction, reuse_id)
            if row is not None and row.pending_move and row.message_id == message_id:
                previous = json.loads(row.previous_json)
                fresh = json.loads(previous_json)
                if previous.get("moved_to") == fresh.get("moved_to"):
                    for key in ("moved_uid", "moved_copy_uid", "moved_uidvalidity"):
                        if previous.get(key) is not None:
                            fresh[key] = previous[key]
                row.previous_json = json.dumps(fresh)
                row.move_source_uid = move_source_uid
                if inbox_source_uid is not None:
                    row.inbox_source_uid = inbox_source_uid
                if imap_source_uidvalidity is not None:
                    row.imap_source_uidvalidity = imap_source_uidvalidity
                await session.commit()
                return row
        row = MailAction(message_id=message_id, account_id=account_id, kind="move", previous_json=previous_json,
                         inbox_source_uid=inbox_source_uid, imap_source_uidvalidity=imap_source_uidvalidity,
                         pending_move=True, move_source_uid=move_source_uid)
        session.add(row)
        await session.commit()
        return row


async def pending_move_for_message(message_id: str) -> dict | None:
    """The unsettled move record of this message, with its previous state as a dict."""
    async with get_session_maker()() as session:
        row = (await session.execute(select(MailAction).where(
            MailAction.message_id == message_id, MailAction.kind == "move", MailAction.pending_move.is_(True)
        ).order_by(MailAction.created_at.desc(), MailAction.id.desc()).limit(1))).scalar_one_or_none()
        if row is None:
            return None
        return {"id": row.id, **json.loads(row.previous_json)}


async def record_move_evidence(action_id: str, **evidence) -> None:
    """Attach what the provider write proved about the created copy to the pending move."""
    async with get_session_maker()() as session:
        row = await session.get(MailAction, action_id)
        if row is None or not row.pending_move:
            return
        previous = json.loads(row.previous_json)
        previous.update({key: value for key, value in evidence.items() if value is not None})
        row.previous_json = json.dumps(previous)
        await session.commit()


async def settle_move(action_id: str) -> None:
    """Settle a pending move without an index commit (nothing was applied at the provider)."""
    async with get_session_maker()() as session:
        await session.execute(update(MailAction).where(
            MailAction.id == action_id, MailAction.pending_move.is_(True)).values(pending_move=False))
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


async def latest_open(message_id: str) -> MailAction | None:
    async with get_session_maker()() as session:
        statement = select(MailAction).where(MailAction.message_id == message_id, MailAction.undone_at.is_(None)).order_by(MailAction.created_at.desc(), MailAction.id.desc()).limit(1)
        return (await session.execute(statement)).scalar_one_or_none()


async def delete_for_account(account_id: str) -> None:
    async with get_session_maker()() as session:
        await session.execute(delete(MailAction).where(MailAction.account_id == account_id))
        await session.commit()
