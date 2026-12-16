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
``YAHOO_APP_PASSWORD`` — every ``*_APP_PASSWORD`` variable in the API process can serve as an IMAP
password, so pass only variables meant for IMAP accounts). The name allowed by
:func:`validate_secret_name` has no path separator and no dot. The operating system follows the
entry's links; the opened descriptor must belong to a regular file inside the directory (proved
against the resolved entry and directory), so FIFOs, devices and files from outside are refused
while the rotation layouts of Docker and Kubernetes keep working. The environment is used only
when the entry is really absent; every other lookup failure is the same sanitized "secret not
found" error, without path or value. Nothing else changes: only the name is stored.
"""

from __future__ import annotations

import importlib
import os
import pkgutil
import re
import stat

import env
import httpx
from env import BaseEnv, WorkspaceSecret
from env.deployment import env as deployment_env
from env.selfhost import env as selfhost_env
from utils.mistral import mistral_api_url, mistral_app_token

_REFERENCE_PREFIX = "secret:workspace:"

_MAX_BYTES = 64 * 1024
_MAX_SECRET_ATTEMPTS = 3  # one try plus two retries while a rotation may be running
_OPEN_FLAGS = os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC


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


class _UnusableSecretEntryError(OSError):
    """The entry exists but cannot be used as a secret file (outside link, FIFO, directory, …)."""


class _SecretRotationError(OSError):
    """The entry changed while it was being opened; a rotation (Docker, Kubernetes) may be running."""


def _checked_secret_descriptor(entry: str, directory: str) -> int:
    """Open ``entry`` and prove the descriptor belongs to a regular file inside ``directory``.

    The operating system follows the entry's links, so every valid layout that stays inside the
    directory resolves. The entry must already be a regular file before it is opened, so FIFOs and
    devices are never opened in the normal case; the opened descriptor must be a regular file too.
    Afterwards, entry and directory, each resolved with ``realpath`` (strict), must show the
    descriptor's file: the resolved entry below the resolved directory and ``samestat`` with the
    descriptor — a file swapped in from outside fails that comparison.
    """
    if not stat.S_ISREG(os.stat(entry).st_mode):
        raise _UnusableSecretEntryError("entry is not a regular file")
    fd = os.open(entry, _OPEN_FLAGS)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise _UnusableSecretEntryError("entry is not a regular file")
        resolved_directory = os.path.realpath(directory, strict=True)
        resolved_entry = os.path.realpath(entry, strict=True)
        if not resolved_entry.startswith(resolved_directory + os.sep):
            raise _SecretRotationError("resolved entry is not inside the secrets directory")
        if not os.path.samestat(os.fstat(fd), os.stat(resolved_entry, follow_symlinks=False)):
            raise _SecretRotationError("the opened file is no longer the resolved entry")
        return fd
    except BaseException:
        os.close(fd)
        raise


def _read_secret_descriptor(fd: int, key: str) -> str:
    """The secret in the already checked descriptor ``fd``, without trailing line breaks."""
    data = b""
    while len(data) <= _MAX_BYTES:
        chunk = os.read(fd, _MAX_BYTES + 1 - len(data))
        if not chunk:
            break
        data += chunk
    if len(data) > _MAX_BYTES:
        raise _UnusableSecretEntryError(f"Secret {key!r} is larger than {_MAX_BYTES} bytes.")
    try:
        return data.decode("utf-8").rstrip("\r\n")
    except UnicodeDecodeError:
        raise _UnusableSecretEntryError(f"Secret {key!r} is not UTF-8.") from None


def _local_secret_file(key: str) -> str | None:
    """The value of the file ``key`` in ``SELFHOST_SECRETS_DIR``, or ``None`` only when it is absent.

    The configured directory must exist and be usable, but it does not have to be listable. Only a
    ``FileNotFoundError`` from the entry's own ``lstat`` means "absent" and falls back to the
    environment in the caller; every other failure — here or later — is the sanitized "cannot be
    read" error. When the entry changes or a link vanishes while it is being opened (a Docker or
    Kubernetes rotation may be running), the open and its checks are retried at most twice,
    without waiting, and the environment is never used in that case.
    """
    directory = selfhost_env.selfhost_secrets_dir.strip()
    if not directory:
        return None
    entry = os.path.join(directory, key)
    try:
        os.stat(directory)
        try:
            os.lstat(entry)
        except FileNotFoundError:
            return None
        for _ in range(_MAX_SECRET_ATTEMPTS):
            try:
                fd = _checked_secret_descriptor(entry, directory)
            except (FileNotFoundError, _SecretRotationError):
                continue
            try:
                return _read_secret_descriptor(fd, key)
            finally:
                os.close(fd)
        raise _UnusableSecretEntryError("entry keeps changing while it is being opened")
    except OSError:
        raise WorkspaceSecretNotFoundError(f"Secret {key!r} cannot be read.") from None


def resolve_local_secret(key: str) -> str:
    """The value of the validated reference ``key`` in the self-hosted profile, from a file or the environment."""
    value = _local_secret_file(key)
    if value is None:
        value = os.environ.get(key.upper().replace("-", "_"), "")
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
