"""A settings source reading secrets from files named by ``<NAME>_FILE`` (Docker or Podman secrets).

A setting marked :class:`~env._mistral_secrets.WorkspaceSecret` that neither the environment nor the
``.env`` sets is read from the file that the variable ``<NAME>_FILE`` points to, for example
``MAIL_TOKEN_ENCRYPTION_KEY_FILE=/run/secrets/mail_token_encryption_key``. Unmarked settings never
read a file. The variable name follows the same alias and prefix rules as the setting's own
environment name and is compared case-insensitively.

The file is read once when the settings class is built. Trailing line breaks are dropped, so a
file written with ``echo`` works; an empty file leaves the setting unset. A path that cannot be
read, is not a regular file or is larger than 64 KiB fails the settings class with an error that
names the variable, never the value, so a misconfigured secret does not fall back silently.
"""

import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from pydantic_settings import EnvSettingsSource

from env._mistral_secrets import WorkspaceSecret, _field_env_names

_MAX_BYTES = 64 * 1024
_SUFFIX = "_FILE"


class SecretFileError(ValueError):
    """A ``<NAME>_FILE`` variable names a file that cannot be used as a secret."""


def _file_variable(name: str, environ: Mapping[str, str]) -> str | None:
    """The value of ``<name>_FILE`` in ``environ``, compared case-insensitively, or ``None``."""
    wanted = (name + _SUFFIX).lower()
    for key, value in environ.items():
        if key.lower() == wanted and value.strip():
            return value.strip()
    return None


def read_secret_file(variable: str, path: str) -> str | None:
    """The secret in ``path`` without trailing line breaks, or ``None`` when the file is empty."""
    try:
        file = Path(path)
        if not file.is_file():
            raise SecretFileError(f"{variable} does not name a regular file")
        with file.open("rb") as handle:
            data = handle.read(_MAX_BYTES + 1)
    except OSError as error:
        raise SecretFileError(f"{variable} names a file that cannot be read ({type(error).__name__})") from None
    if len(data) > _MAX_BYTES:
        raise SecretFileError(f"{variable} names a file larger than {_MAX_BYTES} bytes")
    try:
        value = data.decode("utf-8").rstrip("\r\n")
    except UnicodeDecodeError:
        raise SecretFileError(f"{variable} names a file that is not UTF-8") from None
    return value or None


class SecretFilesSettingsSource(EnvSettingsSource):
    """``<NAME>_FILE`` files as if their content were the variable ``<NAME>``, for marked fields left unset."""

    def _load_env_vars(self) -> Mapping[str, str | None]:
        return {}

    def __call__(self) -> dict[str, Any]:
        already_set = {key.lower() for key in self.current_state}
        prefix_target = getattr(self, "env_prefix_target", "variable")
        values: dict[str, str] = {}
        for field_name, field in self.settings_cls.model_fields.items():
            if not any(isinstance(marker, WorkspaceSecret) for marker in field.metadata):
                continue
            names = _field_env_names(field_name, field, self.config, self.env_prefix, prefix_target)
            if {key.lower() for key in names} & already_set:
                continue
            for name in names.values():
                path = _file_variable(name, os.environ)
                if path is None:
                    continue
                value = read_secret_file(name.upper() + _SUFFIX, path)
                if value is not None:
                    values[name if self.case_sensitive else name.lower()] = value
                break
        if not values:
            return {}
        self.env_vars = values
        return super().__call__()
