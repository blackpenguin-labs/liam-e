"""Account secrets cannot select application credentials."""

import os

import httpx
import pytest
from unittest.mock import Mock

from api.mail import secrets


def answer_with(monkeypatch, status, body=()):
    """Serve every secrets request with one fixed response, without network or a real credential."""
    monkeypatch.setattr(secrets, "mistral_app_token", lambda: "test-token")
    transport = httpx.MockTransport(lambda request: httpx.Response(status, json=list(body)))
    client = httpx.AsyncClient
    monkeypatch.setattr(secrets.httpx, "AsyncClient", lambda **kwargs: client(transport=transport, **kwargs))


def test_validate_secret_name():
    assert secrets.validate_secret_name("Yahoo-App-Password") == "yahoo-app-password"


@pytest.mark.parametrize("name", ["mail_token_encryption_key", "mistral_api_key", "", "../x-app-password", "foo-app-password-x"])
def test_validate_secret_name_rejects(name):
    with pytest.raises(secrets.SecretNameNotAllowedError):
        secrets.validate_secret_name(name)


def test_app_secret_names():
    assert "mail_token_encryption_key" in secrets.app_secret_names()


def test_reserved_matching_name(monkeypatch):
    monkeypatch.setattr(secrets, "app_secret_names", lambda: frozenset({"reserved-app-password"}))
    with pytest.raises(secrets.SecretNameNotAllowedError):
        secrets.validate_secret_name("reserved-app-password")


@pytest.mark.anyio
async def test_resolution_validates_before_http(monkeypatch):
    client = Mock()
    monkeypatch.setattr(secrets.httpx, "AsyncClient", client)
    with pytest.raises(secrets.SecretNameNotAllowedError):
        await secrets.resolve_workspace_secret("mistral_api_key")
    client.assert_not_called()


@pytest.mark.anyio
async def test_resolution_returns_the_named_value(monkeypatch):
    answer_with(monkeypatch, 200, [{"name": "secret:workspace:yahoo-app-password", "value": "test-value"}])
    assert await secrets.resolve_workspace_secret("yahoo-app-password") == "test-value"


@pytest.mark.anyio
async def test_missing_secret_is_not_found(monkeypatch):
    answer_with(monkeypatch, 404)
    with pytest.raises(secrets.WorkspaceSecretNotFoundError):
        await secrets.resolve_workspace_secret("yahoo-app-password")


@pytest.mark.anyio
@pytest.mark.parametrize("status", [401, 403])
async def test_refused_credential_is_not_a_missing_secret(monkeypatch, status):
    answer_with(monkeypatch, status)
    with pytest.raises(secrets.WorkspaceSecretAccessDeniedError):
        await secrets.resolve_workspace_secret("yahoo-app-password")


@pytest.fixture
def selfhosted(monkeypatch, tmp_path):
    """The selfhosted profile with an empty secrets directory and no Studio credential."""
    monkeypatch.setattr(secrets.deployment_env, "deployment_profile", "selfhosted")
    monkeypatch.setattr(secrets.selfhost_env, "selfhost_secrets_dir", str(tmp_path))
    monkeypatch.delenv("YAHOO_APP_PASSWORD", raising=False)
    monkeypatch.setattr(secrets, "mistral_app_token", Mock(side_effect=AssertionError("no Studio call")))
    monkeypatch.setattr(secrets.httpx, "AsyncClient", Mock(side_effect=AssertionError("no Studio call")))
    return tmp_path


@pytest.mark.anyio
async def test_selfhosted_reads_the_file_on_every_use(selfhosted):
    (selfhosted / "yahoo-app-password").write_text("test-only-1\n")
    assert await secrets.resolve_workspace_secret("Yahoo-App-Password") == "test-only-1"
    (selfhosted / "yahoo-app-password").write_text("test-only-2\n")
    assert await secrets.resolve_workspace_secret("yahoo-app-password") == "test-only-2"


@pytest.mark.anyio
async def test_selfhosted_falls_back_to_the_environment(selfhosted, monkeypatch):
    monkeypatch.setenv("YAHOO_APP_PASSWORD", "test-only-env")
    assert await secrets.resolve_workspace_secret("yahoo-app-password") == "test-only-env"
    (selfhosted / "yahoo-app-password").write_text("test-only-file")
    assert await secrets.resolve_workspace_secret("yahoo-app-password") == "test-only-file"


@pytest.mark.anyio
async def test_selfhosted_without_a_directory_uses_the_environment(selfhosted, monkeypatch):
    monkeypatch.setattr(secrets.selfhost_env, "selfhost_secrets_dir", "")
    monkeypatch.setenv("YAHOO_APP_PASSWORD", "test-only-env")
    assert await secrets.resolve_workspace_secret("yahoo-app-password") == "test-only-env"


@pytest.mark.anyio
@pytest.mark.parametrize("content", [None, "", "\n", "   "])
async def test_selfhosted_missing_or_empty_is_not_found(selfhosted, monkeypatch, content):
    if content is not None:
        (selfhosted / "yahoo-app-password").write_text(content)
        monkeypatch.setenv("YAHOO_APP_PASSWORD", "  ")
    with pytest.raises(secrets.WorkspaceSecretNotFoundError):
        await secrets.resolve_workspace_secret("yahoo-app-password")


@pytest.mark.anyio
@pytest.mark.parametrize("name", ["../yahoo-app-password", "a/yahoo-app-password", "..", "x.y-app-password", "mail_token_encryption_key"])
async def test_selfhosted_refuses_paths_and_app_secrets(selfhosted, name):
    with pytest.raises(secrets.SecretNameNotAllowedError):
        await secrets.resolve_workspace_secret(name)


@pytest.mark.anyio
async def test_selfhosted_refuses_a_link_out_of_the_directory(selfhosted, tmp_path_factory):
    outside = tmp_path_factory.mktemp("outside") / "other"
    outside.write_text("test-only-outside")
    (selfhosted / "yahoo-app-password").symlink_to(outside)
    with pytest.raises(secrets.WorkspaceSecretNotFoundError) as caught:
        await secrets.resolve_workspace_secret("yahoo-app-password")
    assert "test-only-outside" not in str(caught.value)


@pytest.mark.anyio
async def test_selfhosted_follows_a_link_inside_the_directory(selfhosted):
    (selfhosted / "..data").mkdir()
    (selfhosted / "..data" / "yahoo-app-password").write_text("test-only-linked")
    (selfhosted / "yahoo-app-password").symlink_to(selfhosted / "..data" / "yahoo-app-password")
    assert await secrets.resolve_workspace_secret("yahoo-app-password") == "test-only-linked"


@pytest.mark.anyio
async def test_selfhosted_unreadable_file_is_not_found_without_the_value(selfhosted):
    (selfhosted / "yahoo-app-password").mkdir()
    with pytest.raises(secrets.WorkspaceSecretNotFoundError):
        await secrets.resolve_workspace_secret("yahoo-app-password")


@pytest.mark.anyio
async def test_selfhosted_reads_from_the_checked_descriptor_despite_an_entry_swap(selfhosted, tmp_path_factory, monkeypatch):
    """A process that swaps the entry after the check can neither redirect nor block the read.

    The swap happens between the open with its ``fstat`` check and the read — the window the
    two-step lookup left open. Reading from the already checked descriptor makes it harmless.
    """
    entry = selfhosted / "yahoo-app-password"
    entry.write_text("test-only-inside")
    outside = tmp_path_factory.mktemp("outside") / "other"
    outside.write_text("test-only-outside")
    real_read = secrets._read_secret_descriptor

    def swap_then_read(fd, key):
        entry.unlink()
        entry.symlink_to(outside)
        return real_read(fd, key)

    monkeypatch.setattr(secrets, "_read_secret_descriptor", swap_then_read)
    assert await secrets.resolve_workspace_secret("yahoo-app-password") == "test-only-inside"


@pytest.mark.anyio
async def test_selfhosted_refuses_a_fifo_without_the_environment(selfhosted, monkeypatch):
    monkeypatch.setenv("YAHOO_APP_PASSWORD", "test-only-stale")
    os.mkfifo(selfhosted / "yahoo-app-password")
    with pytest.raises(secrets.WorkspaceSecretNotFoundError) as caught:
        await secrets.resolve_workspace_secret("yahoo-app-password")
    assert "test-only-stale" not in str(caught.value)


@pytest.mark.anyio
async def test_selfhosted_follows_kubernetes_rotation_links(selfhosted):
    """The relative link chain a Kubernetes secret mount rotates keeps working."""
    (selfhosted / "..data_20261216000000.00000000").mkdir()
    (selfhosted / "..data_20261216000000.00000000" / "yahoo-app-password").write_text("test-only-rotated")
    (selfhosted / "..data").symlink_to("..data_20261216000000.00000000")
    (selfhosted / "yahoo-app-password").symlink_to("..data/yahoo-app-password")
    assert await secrets.resolve_workspace_secret("yahoo-app-password") == "test-only-rotated"


@pytest.mark.anyio
async def test_selfhosted_unreadable_directory_is_not_found_without_the_environment(selfhosted, monkeypatch):
    monkeypatch.setenv("YAHOO_APP_PASSWORD", "test-only-stale")
    (selfhosted / "yahoo-app-password").write_text("test-only-file")
    selfhosted.chmod(0o000)
    try:
        with pytest.raises(secrets.WorkspaceSecretNotFoundError) as caught:
            await secrets.resolve_workspace_secret("yahoo-app-password")
        assert "test-only-stale" not in str(caught.value)
    finally:
        selfhosted.chmod(0o700)


@pytest.mark.anyio
async def test_selfhosted_unreadable_entry_is_not_found_without_the_environment(selfhosted, monkeypatch):
    monkeypatch.setenv("YAHOO_APP_PASSWORD", "test-only-stale")
    entry = selfhosted / "yahoo-app-password"
    entry.write_text("test-only-file")
    entry.chmod(0o000)
    with pytest.raises(secrets.WorkspaceSecretNotFoundError) as caught:
        await secrets.resolve_workspace_secret("yahoo-app-password")
    assert "test-only-stale" not in str(caught.value)


@pytest.mark.anyio
async def test_selfhosted_empty_or_broken_entry_does_not_fall_back_to_the_environment(selfhosted, monkeypatch):
    monkeypatch.setenv("YAHOO_APP_PASSWORD", "test-only-stale")
    entry = selfhosted / "yahoo-app-password"
    entry.write_text("")
    with pytest.raises(secrets.WorkspaceSecretNotFoundError):
        await secrets.resolve_workspace_secret("yahoo-app-password")
    entry.unlink()
    entry.symlink_to("..data/yahoo-app-password")
    with pytest.raises(secrets.WorkspaceSecretNotFoundError):
        await secrets.resolve_workspace_secret("yahoo-app-password")
