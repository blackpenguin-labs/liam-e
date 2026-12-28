"""Local Linux process identity for durable proposal claims."""

import os
from pathlib import Path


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


def current(operation: str) -> dict:
    try:
        pid = os.getpid()
        return {"domain": _process_domain(), "pid": pid, "start": _start_time(pid), "operation": operation}
    except (OSError, ValueError, IndexError):
        # Without a verifiable process identity the claim is still allowed.
        return {}


def is_gone(claim: object) -> bool:
    if not isinstance(claim, dict):
        return False
    pid, start = claim.get("pid"), claim.get("start")
    if type(pid) is not int or pid <= 0 or not isinstance(start, str) or not start.isdecimal():
        return False
    try:
        if claim.get("domain") != _process_domain():
            return False
        try:
            return _start_time(pid) != start
        except FileNotFoundError:
            # procfs can also hide a process. Only ESRCH proves that this PID is absent.
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return True
            return False
    except (OSError, ValueError, IndexError, OverflowError):
        return False
