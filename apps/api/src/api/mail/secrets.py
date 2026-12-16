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
:func:`validate_secret_name` has no path separator and no dot. The secrets directory is resolved
once and pinned as a directory descriptor; the entry is resolved once with ``realpath`` (strict)
and then opened component by component from the pinned descriptors with ``O_NOFOLLOW``, so the
rotation layouts of Docker and Kubernetes keep working while FIFOs, devices and files from outside
are refused and nothing follows a link after the one resolution. The environment is used only
when the entry is really absent; every other lookup failure is the same sanitized "secret not
found" error, without path or value. Nothing else changes: only the name is stored.
"""

from __future__ import annotations

import errno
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
# ``O_PATH`` needs no read permission on the directory itself, so a searchable but unlistable
# directory works; where the platform has no ``O_PATH`` the plain directory open is used.
# Self-hosting requires a Linux server (``docs/self-hosting.md``), so ``O_PATH`` is available
# wherever the profile is supported; on other platforms a directory that can be searched but
# not listed is not supported.
_OPEN_DIRECTORY_FLAGS = os.O_CLOEXEC | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_PATH", 0)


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


def _close_quietly(fd: int) -> None:
    """Close ``fd``, ignoring a failure so that the other descriptors are still closed.

    A failing ``close`` must neither keep the remaining descriptors open nor cost the caller
    its already checked file descriptor: swallowing the error keeps the loop over the held
    descriptors going and keeps a successful return value from being replaced by the error.
    """
    try:
        os.close(fd)
    except OSError:
        pass


def _open_component(name: str, flags: int, dir_fd: int) -> int:
    """Open ``name`` below the held descriptor ``dir_fd``; a link or a vanished component changed.

    ``O_NOFOLLOW`` in ``flags`` turns a link into ``ELOOP``; a component that vanished raises
    ``FileNotFoundError``. Both mean that something changed while the entry was being opened (a
    Docker or Kubernetes rotation may be running), so the caller starts the next attempt. Every
    other failure is the sanitized error in the caller.
    """
    try:
        return os.open(name, flags, dir_fd=dir_fd)
    except OSError as error:
        if error.errno in (errno.ELOOP, errno.ENOENT):
            raise _SecretRotationError("a component changed while it was being opened") from None
        raise


def _pinned_secret_descriptor(key: str, directory: str, absent_possible: bool) -> int | None:
    """One attempt: the entry's descriptor, opened from a pinned root, or ``None`` when absent.

    The configured directory is resolved once with ``realpath`` (strict) and opened as a
    directory descriptor; the entry is then resolved once with ``realpath`` (strict) and opened
    component by component from held descriptors, every component with ``O_NOFOLLOW``, so nothing
    follows a link after that one resolution and a directory swapped at any moment cannot lead
    the read outside. ``FileNotFoundError`` for the entry means "absent" only when the configured
    directory still leads to the same directory as the pinned descriptor (``samestat``) — a root
    link that rotated makes the caller start the next attempt instead of using the environment.
    Every descriptor is closed on every path.
    """
    try:
        resolved_directory = os.path.realpath(directory, strict=True)
    except FileNotFoundError:
        raise _SecretRotationError("the directory vanished while it was being resolved") from None
    try:
        root_fd = os.open(resolved_directory, _OPEN_DIRECTORY_FLAGS)
    except FileNotFoundError:
        raise _SecretRotationError("the directory vanished while it was being opened") from None
    try:
        try:
            os.stat(key, dir_fd=root_fd, follow_symlinks=False)
        except FileNotFoundError:
            if absent_possible:
                try:
                    pinned = os.path.samestat(os.stat(directory), os.fstat(root_fd))
                except OSError:
                    pinned = False
                if pinned:
                    return None
            raise _SecretRotationError("the entry vanished while the directory changed") from None
        try:
            resolved_entry = os.path.realpath(os.path.join(resolved_directory, key), strict=True)
        except FileNotFoundError:
            raise _SecretRotationError("the entry vanished while it was being resolved") from None
        if not resolved_entry.startswith(resolved_directory + os.sep):
            raise _UnusableSecretEntryError("resolved entry is not inside the secrets directory")
        components = resolved_entry[len(resolved_directory) + 1:].split(os.sep)
        walk_fd = root_fd
        opened: list[int] = []
        try:
            for component in components[:-1]:
                walk_fd = _open_component(component, _OPEN_DIRECTORY_FLAGS | os.O_NOFOLLOW, walk_fd)
                opened.append(walk_fd)
            try:
                mode = os.stat(components[-1], dir_fd=walk_fd, follow_symlinks=False).st_mode
            except FileNotFoundError:
                raise _SecretRotationError("the entry vanished before it was opened") from None
            if stat.S_ISLNK(mode):
                raise _SecretRotationError("the entry became a link after it was resolved")
            if not stat.S_ISREG(mode):
                raise _UnusableSecretEntryError("entry is not a regular file")
            fd = _open_component(components[-1], _OPEN_FLAGS | os.O_NOFOLLOW, walk_fd)
            try:
                if not stat.S_ISREG(os.fstat(fd).st_mode):
                    raise _UnusableSecretEntryError("entry is not a regular file")
                return fd
            except BaseException:
                _close_quietly(fd)
                raise
        finally:
            for opened_fd in opened:
                _close_quietly(opened_fd)
    finally:
        _close_quietly(root_fd)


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
    ``FileNotFoundError`` for the entry in the first attempt, while the configured directory still
    leads to the pinned root descriptor, means "absent" and falls back to the environment in the
    caller; when something changes while the entry is being opened (a Docker or Kubernetes rotation
    may be running), the attempt is repeated at most twice, without waiting, and the environment is
    never used in that case. Every other failure is the sanitized "cannot be read" error.

    The path in ``SELFHOST_SECRETS_DIR`` and the directories above it belong to the operator and
    are trusted — a process that can redirect them can replace the whole secrets directory
    anyway — while everything below the resolved directory is what this lookup checks.
    """
    directory = selfhost_env.selfhost_secrets_dir.strip()
    if not directory:
        return None
    try:
        for attempt in range(_MAX_SECRET_ATTEMPTS):
            try:
                fd = _pinned_secret_descriptor(key, directory, absent_possible=attempt == 0)
            except _SecretRotationError:
                continue
            if fd is None:
                return None
            try:
                return _read_secret_descriptor(fd, key)
            finally:
                _close_quietly(fd)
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
