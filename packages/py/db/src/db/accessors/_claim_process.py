"""Process liveness evidence for durable proposal claims."""

import os
from pathlib import Path

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from db.engine import proposal_lock_parts


def _start_time(pid: int) -> str:
    # The command is parenthesized and may itself contain spaces or closing parentheses.
    return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[19]


def _process_domain() -> list[str]:
    if os.readlink("/proc/self") != str(os.getpid()):
        raise ValueError("procfs is mounted for a different PID namespace")
    return [
        Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
        os.readlink("/proc/self/ns/pid"),
        _start_time(1),
    ]


def current() -> dict:
    try:
        pid = os.getpid()
        return {"domain": _process_domain(), "pid": pid, "start": _start_time(pid)}
    except (OSError, ValueError, IndexError):
        # Without a verifiable process identity the claim is still allowed.
        return {}


def _local_process_gone(claim: object) -> bool | None:
    if not isinstance(claim, dict):
        return None
    pid, start = claim.get("pid"), claim.get("start")
    if type(pid) is not int or pid <= 0 or not isinstance(start, str) or not start.isdecimal():
        return None
    try:
        if claim.get("domain") != _process_domain():
            return None
        try:
            return _start_time(pid) != start
        except FileNotFoundError:
            # procfs can also hide a process. Only ESRCH proves that this PID is absent.
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return True
            return False
    except PermissionError:
        return False
    except (OSError, ValueError, IndexError, OverflowError):
        return None


async def is_gone(session: AsyncSession, claim: dict) -> bool | None:
    """Return None when a missing session is the only evidence of exit."""
    local = _local_process_gone(claim)
    if local is not None:
        return local
    key = claim.get("session_lock")
    if type(key) is not int or not 0 <= key < 2**63:
        return False
    # Recovery uses a different connection. A shared transaction lock cannot acquire this key
    # while the original session holds it, and rolls back automatically on any error.
    lock_missing = await session.scalar(text("SELECT pg_try_advisory_xact_lock_shared(:high, :low)"),
                                        proposal_lock_parts(key))
    return None if lock_missing else False
