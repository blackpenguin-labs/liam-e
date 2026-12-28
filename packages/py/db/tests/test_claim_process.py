"""Process evidence used to recover interrupted proposal claims."""

import os
import subprocess
import sys

import pytest

from db.accessors import _claim_process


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
