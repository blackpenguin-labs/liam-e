"""Accessor for ``mail_credential`` rows. Payloads arrive and leave already encrypted."""

from sqlalchemy import select

from db.accessors import mail_sync_state
from db.accessors.mail_account import lock_for_write
from db.engine import get_session_maker
from db.models._common import utcnow
from db.models.mail_credential import MailCredential


async def _store(session, account_id: str, kind: str, encrypted_payload: str) -> MailCredential:
    result = await session.execute(
        select(MailCredential).where(
            MailCredential.account_id == account_id, MailCredential.kind == kind
        )
    )
    credential = result.scalar_one_or_none()
    if credential is None:
        credential = MailCredential(
            account_id=account_id, kind=kind, encrypted_payload=encrypted_payload
        )
    else:
        credential.encrypted_payload = encrypted_payload
        credential.updated_at = utcnow()
    session.add(credential)
    return credential


async def store_credential(
    *, account_id: str, kind: str, encrypted_payload: str
) -> MailCredential:
    """Insert or replace the credential of one (account, kind)."""
    async with get_session_maker()() as session:
        await lock_for_write(session, account_id)
        credential = await _store(session, account_id, kind, encrypted_payload)
        await session.commit()
        return credential


async def store_sign_in(
    *, account_id: str, kind: str, encrypted_payload: str
) -> MailCredential:
    """Store the credential of a new sign-in of the owner and end the sign-in episode, in one commit.

    A token refresh keeps the episode and uses :func:`store_credential`. Here the provider accepted
    a fresh sign-in, so an ``auth_expired`` recorded from now on is a new expiry
    (:func:`db.accessors.mail_sync_state.end_sign_in_episode`).
    """
    async with get_session_maker()() as session:
        await lock_for_write(session, account_id)
        await mail_sync_state.end_sign_in_episode(session, account_id)
        credential = await _store(session, account_id, kind, encrypted_payload)
        await session.commit()
        return credential


async def load_credential(account_id: str, kind: str) -> str | None:
    async with get_session_maker()() as session:
        result = await session.execute(
            select(MailCredential).where(
                MailCredential.account_id == account_id, MailCredential.kind == kind
            )
        )
        credential = result.scalar_one_or_none()
        return credential.encrypted_payload if credential is not None else None


async def delete_for_account(account_id: str) -> None:
    async with get_session_maker()() as session:
        result = await session.execute(
            select(MailCredential).where(MailCredential.account_id == account_id)
        )
        for credential in result.scalars().all():
            await session.delete(credential)
        await session.commit()
