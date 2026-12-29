"""Shared fixtures for the generated API tests."""

import pytest
from unittest.mock import AsyncMock
from api.routers.api.internal.health import draining
from env.telemetry import env as telemetry_env
from fastapi import FastAPI
from fastapi.testclient import TestClient
from mistralai_capabilities.fastapi.hooks import FastAPIHooks

telemetry_env.telemetry_enabled = False


def build_app(
    *,
    hooks: FastAPIHooks | None = None,
    routers: str = "api.routers",
    prefix: str = "",
) -> FastAPI:
    # Importing api.main constructs its module-level app, so do it only after telemetry is disabled.
    from api.main import create_app

    app = create_app(hooks=hooks if hooks is not None else FastAPIHooks.empty())
    if routers != "api.routers" or prefix:
        from mistralai_capabilities.fastapi.routing import create_api_router

        app.router.routes.clear()
        app.include_router(create_api_router(routers, prefix=prefix))
    app.dependency_overrides[draining] = lambda: False
    return app


@pytest.fixture
def client() -> TestClient:
    return TestClient(build_app())


@pytest.fixture
def fake_store(monkeypatch):
    from collections import OrderedDict

    from api.mail import action_capabilities
    from support.fake_store import FakeStore

    monkeypatch.setattr(action_capabilities, "_gmail_grant_hints", OrderedDict())
    return FakeStore(monkeypatch)


@pytest.fixture(autouse=True)
def mistral_chat_provider(monkeypatch):
    """Every test starts on the Mistral provider, whose client the tests replace: a local LLM_PROVIDER
    or LLM_BASE_URL must never send test data to a real model server. Provider tests switch it."""
    from env.llm import env as llm_env

    monkeypatch.setattr(llm_env, 'llm_provider', 'mistral')
    monkeypatch.setattr(llm_env, 'llm_base_url', '')
    monkeypatch.setattr('env.llm.api_key', AsyncMock(return_value=None))
    from env.mistral import env as mistral_env

    monkeypatch.setattr(mistral_env, 'mistral_base_url', None)


@pytest.fixture(autouse=True)
def forget_reread_waits():
    """The re-read backoff lives in the process (api.mail.sync); no test inherits another's waits."""
    from api.mail import sync

    sync._reread_backoff.clear()
    yield
    sync._reread_backoff.clear()


@pytest.fixture(autouse=True)
def forget_insight_access_pause():
    """The pause after a model access error lives in the process (api.mail.insights) as well."""
    from api.mail import insights

    insights._clear_access_pause()
    yield
    insights._clear_access_pause()


@pytest.fixture(autouse=True)
def no_extraction_database(monkeypatch):
    """Chat turns schedule a detached suggestion extraction; unit tests never reach a database.

    Tests of the extractor replace the claim themselves.
    """
    from unittest.mock import AsyncMock
    from api.preferences import extraction

    monkeypatch.setattr(extraction.records, "claim", AsyncMock(return_value=None))


@pytest.fixture(autouse=True)
def ui_locale_in_browser_mode(monkeypatch):
    """API unit tests default to browser mode without creating a configuration row."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from db.accessors import ui_settings

    preference = AsyncMock(return_value=SimpleNamespace(locale="browser", browser_locale=None, speech_pace="normal", voice_model="chat"))
    monkeypatch.setattr(ui_settings, "get_or_create", preference)
    monkeypatch.setattr(ui_settings, "remember_browser_locale", AsyncMock())
    return preference


@pytest.fixture(autouse=True)
def default_chat_model_app_default(monkeypatch):
    """API unit tests default to the built-in app model without creating a configuration row."""
    from unittest.mock import AsyncMock

    from db.accessors import chat_model_settings
    from db.models.chat_model_settings import ChatModelSettings

    setting = AsyncMock(return_value=ChatModelSettings())
    monkeypatch.setattr(chat_model_settings, "get", setting)
    return setting


@pytest.fixture(autouse=True)
def default_agent_access_off(monkeypatch):
    """API unit tests default to outside access off without touching a database."""
    from unittest.mock import AsyncMock

    from db.accessors import agent_access

    monkeypatch.setattr(agent_access, "is_enabled", AsyncMock(return_value=False))


@pytest.fixture(autouse=True)
def standing_approvals(monkeypatch):
    """API unit tests start without standing approvals and without touching a database.

    Request the fixture by name and add kinds to the returned list to approve them.
    """
    from db.accessors import chat_approval
    from db.models.chat_approval import ChatApproval

    kinds: list[str] = []

    async def state() -> ChatApproval:
        return ChatApproval(kinds=list(kinds))

    monkeypatch.setattr(chat_approval, "state", state)
    return kinds


@pytest.fixture(autouse=True)
def push_not_configured(monkeypatch):
    """API unit tests start without Web Push, whatever a local ``.env`` holds, so storing a
    notification queues nothing. Push tests set a key pair they generate at runtime."""
    from env.push_vapid_private_key import env as private_key_env
    from env.push_vapid_public_key import env as public_key_env
    from env.push_vapid_subject import env as subject_env

    monkeypatch.setattr(private_key_env, "push_vapid_private_key", None)
    monkeypatch.setattr(public_key_env, "push_vapid_public_key", None)
    monkeypatch.setattr(subject_env, "push_vapid_subject", None)


@pytest.fixture(autouse=True)
def audio_store(monkeypatch):
    """API unit tests start with every audio switch off and no device check, without a database.

    Request the fixture by name to arrange switches and stored results (``support.audio_store``).
    """
    from support.audio_store import AudioStore

    return AudioStore(monkeypatch)


@pytest.fixture(autouse=True)
def no_leftover_caller_credentials():
    """The caller credential slot is process-wide: a provider left behind would make later
    ``/api/v1`` requests look up a caller identity (``api.caller_identity``)."""
    from utils.mistral import install_caller_credentials

    install_caller_credentials(None)
    yield
    install_caller_credentials(None)


@pytest.fixture
def anyio_backend() -> str:
    """Run `@pytest.mark.anyio` tests on asyncio only (the app's event loop)."""
    return "asyncio"
