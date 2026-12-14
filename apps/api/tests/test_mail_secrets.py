"""Account secrets cannot select application credentials."""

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
