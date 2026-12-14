"""Resolve Mistral workspace secrets by name at runtime — one per IMAP mail account.

The env package's ``WorkspaceSecret`` source fills *settings* at startup; this module resolves
validated account secret names on demand (e.g. ``yahoo-app-password`` for one Yahoo account, another for
iCloud), via ``GET /v1/secrets/values?names=secret:workspace:<name>``. Only the secret's name is
stored in ``mail_credential`` (encrypted) — never its value — so rotating the secret in Mistral
Studio takes effect on the next sync without reconnecting the account.

Secret names in Mistral Studio are lowercase; the lookup lowercases the requested name.

In the ``selfhosted`` deployment profile (#254) there is no Studio, so the same validated name
resolves locally instead: first the file of that name in ``SELFHOST_SECRETS_DIR`` (Docker or Podman
secrets, read on every use, so a changed file takes effect without reconnecting), then the
environment variable of that name in upper case with underscores (``yahoo-app-password`` reads
``YAHOO_APP_PASSWORD``). The name allowed by :func:`validate_secret_name` has no path separator and
no dot, and the file must still lie inside the directory after following links. Nothing else
changes: only the name is stored, and a missing value is the same "secret not found" error.
"""

from __future__ import annotations

import importlib
import os
import pkgutil
import re
from pathlib import Path

import env
import httpx
from env import BaseEnv, WorkspaceSecret
from env._secret_files import SecretFileError, read_secret_file
from env.deployment import env as deployment_env
from env.selfhost import env as selfhost_env
from utils.mistral import mistral_api_url, mistral_app_token

_REFERENCE_PREFIX = "secret:workspace:"


class WorkspaceSecretNotFoundError(RuntimeError):
    """Raised when the named workspace secret does not exist (or is not in the answer)."""


class WorkspaceSecretAccessDeniedError(RuntimeError):
    """Raised when Mistral refuses the app's credential for reading secret values (401/403)."""


class SecretNameNotAllowedError(ValueError):
    """The name does not identify a permitted account password secret."""


def app_secret_names() -> frozenset[str]:
    names: set[str] = set()
    for module in pkgutil.iter_modules(env.__path__):
        if module.name.startswith("_"):
            continue
        settings = getattr(importlib.import_module(f"env.{module.name}"), "Env", None)
        if isinstance(settings, type) and issubclass(settings, BaseEnv):
            names.update(
                name.lower() for name, field in settings.model_fields.items()
                if any(isinstance(marker, WorkspaceSecret) for marker in field.metadata)
            )
    return frozenset(names)


def validate_secret_name(name: str) -> str:
    key = name.lower()
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]*-app-password", key) or key in app_secret_names():
        raise SecretNameNotAllowedError("Secret name is not allowed")
    return key


def _local_secret_file(key: str) -> str | None:
    """The value of the file ``key`` in ``SELFHOST_SECRETS_DIR``, or ``None`` when there is none."""
    directory = selfhost_env.selfhost_secrets_dir.strip()
    if not directory:
        return None
    root = Path(directory).resolve()
    candidate = root / key
    if not candidate.exists():
        return None
    if not candidate.resolve().is_relative_to(root):
        raise WorkspaceSecretNotFoundError(f"Secret {key!r} is outside the secrets directory.")
    try:
        return read_secret_file(key, str(candidate))
    except SecretFileError:
        raise WorkspaceSecretNotFoundError(f"Secret {key!r} cannot be read.") from None


def resolve_local_secret(key: str) -> str:
    """The value of the validated reference ``key`` in the self-hosted profile, from a file or the environment."""
    value = _local_secret_file(key) or os.environ.get(key.upper().replace("-", "_"), "")
    if not value.strip():
        raise WorkspaceSecretNotFoundError(f"Secret {key!r} not found in the secrets directory or the environment.")
    return value


async def resolve_workspace_secret(name: str) -> str:
    """The value of the workspace secret ``name`` (lowercase, e.g. ``yahoo-app-password``)."""
    key = validate_secret_name(name)
    if deployment_env.deployment_profile == "selfhosted":
        return resolve_local_secret(key)
    # The request carries the app's key: no proxy from the environment, no redirects.
    async with httpx.AsyncClient(timeout=30, trust_env=False, follow_redirects=False) as client:
        response = await client.get(
            f"{mistral_api_url()}/v1/secrets/values",
            headers={"Authorization": f"Bearer {mistral_app_token()}"},
            params={"names": _REFERENCE_PREFIX + key},
        )
    if response.status_code == 404:
        raise WorkspaceSecretNotFoundError(
            f"Workspace-Secret {key!r} nicht gefunden — in Mistral Studio anlegen (lowercase)."
        )
    if response.status_code in (401, 403):
        # The app's key is invalid or may not read secret values; the secret itself may exist.
        raise WorkspaceSecretAccessDeniedError(
            f"Mistral refused reading workspace secrets (HTTP {response.status_code})."
        )
    response.raise_for_status()
    for item in response.json():
        if str(item.get("name", "")).lower() == _REFERENCE_PREFIX + key:
            return str(item["value"])
    raise WorkspaceSecretNotFoundError(f"Workspace-Secret {key!r} nicht gefunden.")
