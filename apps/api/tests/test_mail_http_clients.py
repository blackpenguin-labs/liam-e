"""OAuth and workspace-secret requests ignore proxy settings from the environment."""

import httpx
import pytest

from api.mail import providers, secrets

pytestmark = pytest.mark.anyio


@pytest.fixture
def recorded(monkeypatch):
    """Route every client through a mock transport and record how it was built."""
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example.test:3128")
    monkeypatch.setenv("ALL_PROXY", "http://proxy.example.test:3128")
    built: list[dict] = []
    requests: list[httpx.Request] = []
    real = httpx.AsyncClient

    def reply(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path.endswith("/v1/secrets/values"):
            return httpx.Response(200, json=[{"name": "secret:workspace:yahoo-app-password", "value": "test-only"}])
        if request.method == "POST":
            return httpx.Response(200, json={"access_token": "test-only", "refresh_token": "test-only", "expires_in": 3600})
        return httpx.Response(200, json={"email": "me@example.org", "mail": "me@example.org"})

    def build(**kwargs):
        built.append(kwargs)
        return real(transport=httpx.MockTransport(reply), **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", build)
    for provider in providers.OAUTH_PROVIDERS:
        monkeypatch.setattr(providers.mail_env, f"mail_oauth_{provider}_client_id", "test-only")
        monkeypatch.setattr(providers.mail_env, f"mail_oauth_{provider}_client_secret", "test-only")
    monkeypatch.setattr(secrets, "mistral_api_url", lambda: "https://api.example.test")
    monkeypatch.setattr(secrets, "mistral_app_token", lambda: "test-only")
    return built, requests


@pytest.mark.parametrize("provider", providers.OAUTH_PROVIDERS)
async def test_oauth_clients_ignore_environment_proxies(recorded, provider):
    built, requests = recorded
    await providers.exchange_code(provider, code="test-only", redirect_uri="https://app.example.test/callback", code_verifier="test-only")
    await providers.refresh_access_token(provider, refresh_token="test-only")
    assert await providers.fetch_account_email(provider, access_token="test-only") == "me@example.org"
    assert len(built) == len(requests) == 3
    assert all(kwargs.get("trust_env") is False and kwargs.get("follow_redirects") is False for kwargs in built)


async def test_secret_client_ignores_environment_proxies(recorded):
    built, requests = recorded
    assert await secrets.resolve_workspace_secret("yahoo-app-password") == "test-only"
    assert len(built) == len(requests) == 1
    assert built[0].get("trust_env") is False and built[0].get("follow_redirects") is False
