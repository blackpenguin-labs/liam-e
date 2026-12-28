"""Process evidence used to recover interrupted proposal claims."""

import asyncio
import os
import subprocess
import sys
from unittest.mock import AsyncMock, Mock

import pytest

from db.accessors import _claim_process
from db import engine


@pytest.mark.parametrize("error", [asyncio.CancelledError, RuntimeError])
def test_failed_cached_lock_check_discards_the_session(monkeypatch, error):
    async def run():
        old = AsyncMock()
        new = AsyncMock()
        new.scalar.return_value = True
        connect = AsyncMock(side_effect=[old, new])
        monkeypatch.setattr(engine, "_claim_session", None)
        monkeypatch.setattr(engine, "_claim_registration", asyncio.Lock())
        monkeypatch.setattr(engine, "_get_readiness_engine", lambda: Mock(connect=connect))
        monkeypatch.setattr(engine, "randbits", Mock(side_effect=[1, 2]))
        old_key = await engine.proposal_claim_lock()
        if error is asyncio.CancelledError:
            checking = asyncio.Event()

            async def block_check(*args):
                checking.set()
                await asyncio.Future()

            old.execute.side_effect = block_check
            claim = asyncio.create_task(engine.proposal_claim_lock())
            await asyncio.wait_for(checking.wait(), timeout=1)
            claim.cancel()
            with pytest.raises(asyncio.CancelledError):
                await claim
        else:
            old.execute.side_effect = error
            with pytest.raises(error):
                await engine.proposal_claim_lock()
        old.close.assert_awaited_once()
        assert await engine.proposal_claim_lock() != old_key
        assert connect.await_count == 2
        old.execute.assert_awaited_once()

    asyncio.run(run())


@pytest.mark.skipif(sys.platform != "linux", reason="Linux procfs process identities")
def test_only_the_exit_of_the_claiming_process_is_evidence():
    with subprocess.Popen(
        [sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE
    ) as process:
        claim = {**_claim_process.current(), "pid": process.pid,
                 "start": _claim_process._start_time(process.pid)}
        assert not _claim_process._local_process_gone(claim)
        assert not _claim_process._local_process_gone({**claim, "domain": ["different"]})
        process.communicate(timeout=10)
    assert _claim_process._local_process_gone(claim)
    assert not _claim_process._local_process_gone({**claim, "domain": ["different"]})
    assert not _claim_process._local_process_gone(None)
    assert not _claim_process._local_process_gone(_claim_process.current())
    assert _claim_process._local_process_gone({**claim, "pid": os.getpid(), "start": "0"})
