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


def test_selfhost_compose_and_env_example_expose_google_tasks_settings():
    import yaml

    compose = yaml.safe_load((ROOT / "compose.selfhost.yaml").read_text())
    api_env = compose["x-api"]["environment"]
    env_example = (ROOT / "deploy/selfhost/env.example").read_text().splitlines()
    for name in (
        "GOOGLE_TASKS_OAUTH_CLIENT_ID",
        "GOOGLE_TASKS_OAUTH_CLIENT_SECRET_FILE",
        "GOOGLE_TASKS_TOKEN_ENCRYPTION_KEY_FILE",
    ):
        assert api_env[name] == f"${{{name}:-}}"
        assert f"{name}=" in env_example


def test_selfhost_compose_and_env_example_expose_mail_insight_max_tokens():
    import yaml

    compose = yaml.safe_load((ROOT / "compose.selfhost.yaml").read_text())
    api_env = compose["x-api"]["environment"]
    assert api_env["MAIL_INSIGHT_MAX_TOKENS"] == "${MAIL_INSIGHT_MAX_TOKENS:-800}"
    env_example = (ROOT / "deploy/selfhost/env.example").read_text().splitlines()
    assert "MAIL_INSIGHT_MAX_TOKENS=" in env_example


def test_api_shutdown_leaves_time_after_open_requests_for_chat_cleanup():
    import json
    import re
    import yaml

    compose = yaml.safe_load((ROOT / "compose.selfhost.yaml").read_text())
    grace = int(compose["services"]["api"]["stop_grace_period"].removesuffix("s"))
    manifest = json.loads((ROOT / "mistral.json").read_text())
    api = next(module for module in manifest["modules"] if module["name"] == "api")
    for command in ((ROOT / "deploy/docker/Dockerfile.api").read_text(), api["deploy"]["startCommand"]):
        # Uvicorn waits for the SSE request *before* running application shutdown hooks.
        drain = int(re.search(r"--timeout-graceful-shutdown (\d+)", command)[1])
        assert 0 < drain <= 3
        assert grace - drain >= 120 + 30  # Provider timeout and three worker waits.
