"""Accessor for ``mail_sync_state`` rows: one sync-progress row per account."""

from contextlib import asynccontextmanager
from datetime import datetime
from typing import Literal
from uuid import uuid4

from sqlalchemy import case, or_, select, text, update
from db.accessors import user_preference

from db.engine import get_session_maker
from db.models._common import utcnow
from db.models.mail_account import MailAccount
from db.models.mail_sync_state import AUTH_EXPIRED, MailSyncState


async def get_state(account_id: str) -> MailSyncState | None:
    async with get_session_maker()() as session:
        result = await session.execute(
            select(MailSyncState).where(MailSyncState.account_id == account_id)
        )
        return result.scalar_one_or_none()


async def list_for_accounts(account_ids: list[str]) -> list[MailSyncState]:
    """Read stored sync progress for the authorized accounts only."""
    async with get_session_maker()() as session:
        result = await session.execute(select(MailSyncState).where(MailSyncState.account_id.in_(account_ids)))
        return list(result.scalars().all())


async def save_state(
    *,
    account_id: str,
    cursor: str | None = "",
    status: str = "ok",
    last_error: str = "",
    last_sync_at: datetime | None = None,
    connector_verified: bool | None = None,
    connector_cursor: str | None = None,
    claim_poll: bool = False,
) -> MailSyncState:
    async with get_session_maker()() as session:
        stmt = select(MailSyncState).where(MailSyncState.account_id == account_id)
        if claim_poll:
            if await session.get(MailAccount, account_id, with_for_update=True) is None:
                raise LookupError("Mail account no longer exists")
            stmt = stmt.with_for_update()
        result = await session.execute(stmt)
        state = result.scalar_one_or_none()
        if state is None:
            state = MailSyncState(account_id=account_id)
        if claim_poll:
            # Also distinguish overlapping polls when neither advances the provider cursor.
            state.connector_generation += 1
        if connector_verified is not None:
            state.connector_verified = connector_verified
        if connector_cursor is not None:
            state.connector_cursor = connector_cursor
        if cursor is not None:
            if not cursor and state.cursor:
                state.rules_initial_import = ""
                state.backfill_cursor = ""
            state.cursor = cursor
        state.status = status
        state.last_error = last_error
        state.last_sync_at = last_sync_at if last_sync_at is not None else utcnow()
        state.updated_at = utcnow()
        session.add(state)
        await session.commit()
        return state


async def delete_for_account(account_id: str) -> None:
    async with get_session_maker()() as session:
        result = await session.execute(
            select(MailSyncState).where(MailSyncState.account_id == account_id)
        )
        for state in result.scalars().all():
            await session.delete(state)
        await session.commit()


class StaleMailSync(Exception):
    """A newer poll, a folder action or an identity change has superseded this read."""


async def fence_folder_change(session, account_id: str) -> MailAccount:
    """Invalidate a fetched but unpublished page in the same commit as the local move."""
    account = await session.get(MailAccount, account_id, with_for_update=True)
    if account is None:
        raise LookupError("Mail account no longer exists")
    await session.execute(update(MailSyncState).where(MailSyncState.account_id == account_id).values(
        connector_generation=MailSyncState.connector_generation + 1,
        status=case((MailSyncState.status == "syncing", "idle"), else_=MailSyncState.status),
    ))
    return account


def same_connector_attempt(state: MailSyncState, previous: MailSyncState) -> bool:
    return (state.connector_generation == previous.connector_generation
            and state.connector_cursor == previous.connector_cursor)


def same_sign_in_state(state: MailSyncState, observed: MailSyncState) -> bool:
    """Whether ``state`` still matches the sync state a connector sign-in proof was based on."""
    return (
        state.id == observed.id
        and state.account_id == observed.account_id
        and state.auth_epoch == observed.auth_epoch
        and state.sign_in_expired == observed.sign_in_expired
        and state.status == observed.status
        and state.last_error == observed.last_error
        and state.connector_generation == observed.connector_generation
        and state.connector_proof_revision == observed.connector_proof_revision
        and state.connector_verified == observed.connector_verified
        and state.connector_cursor == observed.connector_cursor
        and state.last_sync_at == observed.last_sync_at
        and state.updated_at == observed.updated_at
    )


@asynccontextmanager
async def sync_transaction(account_id: str, previous: MailSyncState | None, *, verified: bool):
    """Publish a still-current poll atomically. Only a proven connector can mark rows verified."""
    async with get_session_maker().begin() as session:
        # A poll can record runs for global rules while another transaction is changing
        # their scope or removing a scoped rule with historical runs on this account.
        await user_preference.lock(session)
        account = await session.get(MailAccount, account_id, with_for_update=True)
        state = (await session.execute(select(MailSyncState).where(
            MailSyncState.account_id == account_id).with_for_update())).scalar_one_or_none()
        if (state is None or previous is None or not same_connector_attempt(state, previous)
                or account is None):
            raise StaleMailSync
        if verified:
            await session.execute(text("SELECT set_config('liam.verified_connector', :account, true)"), {'account': account_id})
        yield session, state


async def fail_poll(account_id: str, previous: MailSyncState, code: str) -> None:
    """Only the still-current sync attempt may publish its error."""
    try:
        async with sync_transaction(account_id, previous, verified=False) as (_, state):
            state.record_error(code)
    except StaleMailSync:
        return


async def end_sign_in_episode(
    session, account_id: str, *, observed: MailSyncState | None = None
) -> bool:
    """The owner signed in again: end the account's sign-in episode in the caller's commit.

    The stored ``auth_expired`` described the replaced credential, so it is cleared, and a poll
    that still runs on that credential is fenced like a folder change, so its late error cannot
    count as an expiry of the new sign-in. An account without sync state has nothing to end.
    When ``observed`` is given, the row is rechecked under its lock and left untouched if the sync
    state changed since the sign-in proof was read.
    """
    state = await session.scalar(select(MailSyncState).where(MailSyncState.account_id == account_id).with_for_update())
    if state is None:
        return False
    if observed is not None and not same_sign_in_state(state, observed):
        return False
    state.start_sign_in_episode()
    state.connector_generation += 1
    if state.status == "syncing" or state.last_error == AUTH_EXPIRED:
        state.status, state.last_error = "idle", ""
    state.updated_at = utcnow()
    return True


async def renew_sign_in(account_id: str, observed: MailSyncState) -> bool:
    """End the sign-in episode of an account whose sign-in was proven outside a credential write.

    A Studio connector keeps its credentials in Mistral, so its renewed sign-in stores nothing
    here that :func:`db.accessors.mail_credential.store_sign_in` could commit with. Rechecks
    ``observed`` under the row lock so a newer expiry recorded between the proof and this commit
    stays open.
    """
    async with get_session_maker().begin() as session:
        return await end_sign_in_episode(session, account_id, observed=observed)


async def sign_in_epochs(*, expired_only: bool = False, account_id: str | None = None) -> dict[str, int]:
    """``auth_epoch`` by account, for accounts that still exist, read in one statement.

    ``expired_only`` keeps the accounts whose sign-in expired in their current episode: the marker
    ``sign_in_expired`` says so whatever error a later poll stored. A stored ``auth_expired``
    counts too; it covers the sample data, whose rows are written without the marker. The
    migration that added the marker set it on every row that was expired then.
    """
    query = select(MailSyncState.account_id, MailSyncState.auth_epoch).join(MailAccount, MailAccount.id == MailSyncState.account_id)
    if expired_only:
        query = query.where(or_(MailSyncState.sign_in_expired, MailSyncState.last_error == AUTH_EXPIRED))
    if account_id is not None:
        query = query.where(MailSyncState.account_id == account_id)
    async with get_session_maker()() as session:
        return {row.account_id: row.auth_epoch for row in (await session.execute(query)).all()}



async def record_connector_write(
    account_id: str, proof: tuple[str, str], *, outcome: Literal["confirmed", "unchanged", "blocked"],
) -> bool:
    """Update the dispatching binding and retry generation, and report whether it is paused."""
    async with get_session_maker().begin() as session:
        state = await session.scalar(select(MailSyncState).where(MailSyncState.account_id == account_id).with_for_update())
        evidence = state.write_evidence() if state else None
        if evidence is None or evidence[:2] != proof:
            return False
        if evidence[2] == "blocked":
            return True
        assert state is not None
        if outcome == evidence[2] == "unchanged":
            outcome = "blocked"
        suffix = ":noflag" if state.flags_refused() else ""
        state.connector_write_evidence = f"{proof[0]}:{proof[1]}:{outcome}{suffix}"
        return outcome == "blocked"


async def record_flag_refusal(account_id: str, binding: str) -> None:
    """Remember that this binding's connector refuses the flag label."""
    async with get_session_maker().begin() as session:
        state = await session.scalar(select(MailSyncState).where(MailSyncState.account_id == account_id).with_for_update())
        evidence = state.write_evidence() if state else None
        if evidence is None or evidence[0] != binding:
            return
        assert state is not None
        state.connector_write_evidence = f"{':'.join(evidence)}:noflag"


async def retry_connector_writes(account_id: str) -> bool:
    """Reopen the current binding without dispatching or repeating a provider write."""
    async with get_session_maker().begin() as session:
        state = await session.scalar(select(MailSyncState).where(MailSyncState.account_id == account_id).with_for_update())
        evidence = state.write_evidence() if state else None
        if evidence is None:
            return False
        assert state is not None
        if evidence[2] == "blocked":
            suffix = ":noflag" if state.flags_refused() else ""
            state.connector_write_evidence = f"{evidence[0]}:{uuid4().hex}:ready{suffix}"
        return True


async def claim_backfill(account: MailAccount, now: datetime, lease_until: datetime) -> MailSyncState | None:
    """Lease one page after a successful inbox poll, without holding locks over provider I/O."""
    async with get_session_maker().begin() as session:
        state = await session.scalar(select(MailSyncState).join(MailAccount, MailAccount.id == MailSyncState.account_id).where(
            MailSyncState.account_id == account.id, MailSyncState.status == "ok",
            MailAccount.backfill_enabled.is_(True), MailAccount.backfill_span == account.backfill_span,
            MailAccount.is_active.is_(True), MailSyncState.cursor != "", MailSyncState.sign_in_expired.is_(False),
            MailSyncState.last_error != AUTH_EXPIRED,
            or_(MailAccount.auth_type != "mistral_connector", MailSyncState.connector_verified.is_(True)),
            or_(MailSyncState.backfill_after.is_(None), MailSyncState.backfill_after <= now),
        ).with_for_update(of=MailSyncState, skip_locked=True))
        if state is None:
            return None
        state.backfill_after = lease_until
        return state


async def defer_backfill(previous: MailSyncState, until: datetime, *, cursor: str | None = None) -> None:
    """Respect cooldowns across live polls, but never undo a cursor reset or a new lease."""
    async with get_session_maker().begin() as session:
        state = await session.scalar(select(MailSyncState).where(
            MailSyncState.id == previous.id, MailSyncState.backfill_after == previous.backfill_after,
        ).with_for_update())
        if state is not None:
            state.backfill_after = until
            if (cursor is not None and same_connector_attempt(state, previous)
                    and state.backfill_cursor == previous.backfill_cursor):
                state.backfill_cursor = cursor


@asynccontextmanager
async def backfill_transaction(account: MailAccount, previous: MailSyncState):
    """Fence the lease as well as a concurrent poll, sign-in, folder action or account removal."""
    connector = account.auth_type == "mistral_connector"
    async with sync_transaction(account.id, previous, verified=connector) as (session, state):
        current = await session.get(MailAccount, account.id)
        if (state.id != previous.id or state.backfill_after != previous.backfill_after
                or state.status != "ok" or (connector and not state.connector_verified)
                or current is None or not current.backfill_enabled or current.backfill_span != account.backfill_span
                or not current.is_active or current.provider != account.provider
                or current.auth_type != account.auth_type or current.email_address != account.email_address):
            raise StaleMailSync
        yield session, state
