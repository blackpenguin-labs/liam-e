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
:func:`validate_secret_name` has no path separator and no dot. The directory is opened once and each
entry is opened relative to that descriptor, non-blocking, checked with ``fstat`` (a regular file
only) and read from that same descriptor, so the entry cannot be swapped between check and read;
links that stay inside the directory keep working (Docker and Kubernetes rotate secrets that way) —
relative links may walk up with ``..`` against the opened descriptors, absolute links must name a
path under the directory or its resolved form and start again at its root — links and entries that
lead outside or are not regular files are refused. The environment is used
only when the entry is really absent; every other lookup failure is the same sanitized "secret not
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
_MAX_LINK_HOPS = 40
_OPEN_FLAGS = os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC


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


def _link_parts(target: str, roots: tuple[str, ...]) -> tuple[list[str], bool]:
    """The components of a link ``target`` and whether they resolve again from the root.

    An absolute target must name a path under one of ``roots`` — the secrets directory and its
    resolved form, which differ when the directory itself is a symlink; its parts start again
    from the root descriptor. A relative target keeps its ``..`` components: the caller resolves
    them against the descriptors it already holds, so a link that stays inside keeps working.
    Anything else leaves the secrets directory and is refused.
    """
    if os.path.isabs(target):
        target = os.path.normpath(target)
        for root in roots:
            if target == root or target.startswith(root + os.sep):
                parts = [part for part in target[len(root):].split("/") if part not in ("", ".")]
                if not parts:
                    raise _UnusableSecretEntryError("link points at the secrets directory itself")
                return parts, True
        raise _UnusableSecretEntryError("link leads outside the secrets directory")
    parts = [part for part in target.split("/") if part not in ("", ".")]
    if not parts:
        raise _UnusableSecretEntryError("link points at the secrets directory itself")
    return parts, False


def _open_secret_entry(dir_fd: int, key: str, roots: tuple[str, ...]) -> int:
    """Open the regular file ``key`` under ``dir_fd``, following only links that stay inside it.

    Every component is opened relative to a directory descriptor without following it, so a
    process that can change the directory cannot swap an entry for a link outside or a
    non-regular file between the check and the read. Relative links (the Docker and Kubernetes
    rotation pattern) resolve against the descriptors already opened — ``..`` walks back up that
    chain, so a link that stays inside keeps working and only one that would leave ``dir_fd`` is
    refused. Absolute links that name a path under ``roots`` start again from ``dir_fd``. A link
    that disappears after its failed open is an error, not an absent entry: only the named entry
    itself missing at the first open means "absent"; the caller decides what that means.
    """
    pending = key.split("/")
    opened: list[int] = []
    current = dir_fd
    try:
        for hop in range(1, _MAX_LINK_HOPS + 1):
            if not pending:
                raise _UnusableSecretEntryError("link target is not a regular file")
            part = pending.pop(0)
            if part == "..":
                if not opened:
                    raise _UnusableSecretEntryError("link leads outside the secrets directory")
                os.close(opened.pop())
                current = opened[-1] if opened else dir_fd
                continue
            try:
                fd = os.open(part, _OPEN_FLAGS, dir_fd=current)
            except OSError as error:
                if error.errno == errno.ELOOP:
                    try:
                        target = os.readlink(part, dir_fd=current)
                    except OSError as read_error:
                        raise _UnusableSecretEntryError("entry cannot be opened") from read_error
                    parts, from_root = _link_parts(target, roots)
                    if from_root:
                        while opened:
                            os.close(opened.pop())
                        current = dir_fd
                    pending = parts + pending
                    continue
                if error.errno == errno.ENOENT and hop == 1:
                    raise  # the entry itself is absent; the caller decides what that means
                raise _UnusableSecretEntryError("entry cannot be opened") from error
            try:
                mode = os.fstat(fd).st_mode
            except OSError as error:
                os.close(fd)
                raise _UnusableSecretEntryError("entry cannot be checked") from error
            if pending:
                if not stat.S_ISDIR(mode):
                    os.close(fd)
                    raise _UnusableSecretEntryError("link target is not a directory")
                opened.append(fd)
                current = fd
                continue
            if not stat.S_ISREG(mode):
                os.close(fd)
                raise _UnusableSecretEntryError("entry is not a regular file")
            while opened:
                os.close(opened.pop())
            return fd
        raise _UnusableSecretEntryError("link chain too long")
    finally:
        for handle in opened:
            os.close(handle)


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

    An absent entry (and only an absent entry — an unreadable directory or entry never pretends to
    be one) falls back to the environment in the caller; every other failure is the sanitized
    "cannot be read" error, without path or value.
    """
    directory = selfhost_env.selfhost_secrets_dir.strip()
    if not directory:
        return None
    try:
        dir_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    except OSError:
        raise WorkspaceSecretNotFoundError(f"Secret {key!r} cannot be read.") from None
    try:
        roots = (os.path.abspath(directory), os.path.realpath(directory))
        try:
            fd = _open_secret_entry(dir_fd, key, roots)
        except FileNotFoundError:
            return None
        try:
            return _read_secret_descriptor(fd, key)
        finally:
            os.close(fd)
    except OSError:
        raise WorkspaceSecretNotFoundError(f"Secret {key!r} cannot be read.") from None
    finally:
        os.close(dir_fd)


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
