"""Exercise the setup and backup commands from the self-hosting guide."""

import errno
import os
import select
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _bash_example(section: str) -> str:
    guide = (ROOT / "docs/self-hosting.md").read_text()
    return guide.split(f"## {section}\n", 1)[1].split("```bash\n", 1)[1].split("```", 1)[0]


def test_secret_prompt_does_not_echo_or_write_a_newline(tmp_path):
    (tmp_path / "deploy/selfhost").mkdir(parents=True)
    master, terminal = os.openpty()
    with subprocess.Popen(
        ["bash", "-ec", _bash_example("2. Create the secret files")],
        cwd=tmp_path, stdin=terminal, stdout=terminal, stderr=terminal,
    ) as shell:
        os.close(terminal)
        try:
            assert select.select([master], [], [], 10)[0], "the secret prompt did not appear"
            assert b"OIDC client secret" in os.read(master, 4096)
            os.write(master, b"test-only\\sample\n")
            assert shell.wait(timeout=10) == 0
            try:
                output = os.read(master, 4096)
            except OSError as error:
                if error.errno != errno.EIO:  # Linux closes the PTY with EIO after its shell exits.
                    raise
                output = b""
            assert b"test-only" not in output
        finally:
            if shell.poll() is None:
                shell.kill()
            os.close(master)
    assert (tmp_path / "deploy/selfhost/secrets/oidc_client_secret").read_bytes() == b"test-only\\sample"


def test_same_second_backups_get_distinct_files_and_a_failed_dump_is_not_published(tmp_path):
    example = _bash_example("Backups").replace("/path/outside/the/checkout", '"$PWD/backups"')
    stub = '''
date() { echo 20000101T000000; }
content=$1
status=$2
docker() { printf '%s' "$content"; return "$status"; }
'''
    for content, status in [("first", 0), ("second", 0), ("failed", 1)]:
        result = subprocess.run(
            ["bash", "-c", stub + example, "backup", content, str(status)], cwd=tmp_path, timeout=10,
        )
        assert result.returncode == status

    backups = tmp_path / "backups"
    assert sorted(dump.read_text() for dump in backups.glob("*.dump")) == ["first", "second"]
    assert not list(backups.glob("*.partial"))
    assert "**/*.partial" in (ROOT / ".dockerignore").read_text().splitlines()
