"""Settings for optional OTLP log export.

Export to Mistral's own endpoint uses the application credential and stays inert when no
credential is present. The key may leave only for Mistral's API origin itself and only over
``https``, scheme, host and port all matching — so neither another origin nor plain ``http``
is ever sent it — while a ``TELEMETRY_ENDPOINT`` of your own receives no credential and export
there works without one. The comparison refuses ambiguous URLs outright and reads the origin
from the request the exporter's HTTP client itself prepares, so no string that two parsers
could take for two different hosts ever qualifies (#291 follow-up).
``TELEMETRY_ENABLED`` unset means on in the ``studio`` deployment profile
and off in ``selfhosted`` (#255), so a self-hosted app never sends logs to Mistral unless asked;
see :func:`export_enabled`.
"""

from urllib.parse import urlsplit

from env._base import BaseEnv
from env.deployment import env as deployment_env
from env.mistral import env as mistral_env

# Public OTLP ingestion endpoint; override for another compatible collector.
_DEFAULT_ENDPOINT = "https://api.mistral.ai/telemetry/v1/logs"
# The public Mistral API, whose host also serves the default OTLP endpoint.
_PUBLIC_API = "https://api.mistral.ai"


class Env(BaseEnv):
    # Public OTLP ingestion endpoint; override for another compatible collector.
    telemetry_endpoint: str = _DEFAULT_ENDPOINT

    # Name shown for this exporting service.
    telemetry_service_name: str = "app-workspace"

    # Set false to disable export for the application; unset follows the deployment profile.
    telemetry_enabled: bool | None = None

    # Bound shutdown time so queued telemetry cannot delay application termination indefinitely.
    telemetry_export_timeout_seconds: float = 5.0


env = Env()


def _unambiguous(url: str) -> bool:
    """Whether ``url`` has one reading only: no backslash (``urlsplit`` counts it as user info,
    the exporter's HTTP client as a path separator), no whitespace or control characters (some
    readers strip them) and no user info. A URL ``urlsplit`` cannot parse at all, such as an
    unmatched IPv6 bracket, has no reading either and is simply not Mistral's."""
    if any(char == "\\" or char.isspace() or ord(char) < 0x20 or ord(char) == 0x7F for char in url):
        return False
    try:
        parsed = urlsplit(url)
    except ValueError:  # urlsplit raises on an unmatched IPv6 bracket and the like
        return False
    return parsed.username is None and parsed.password is None


def _client_origin(url: str) -> tuple[str, str, int] | None:
    """``(scheme, host, port)`` of the request the exporter's HTTP client prepares for ``url``.

    The exporter posts through the ``requests`` library, whose URL preparation can read another
    host from an ambiguous URL than ``urlsplit`` does, so the origin comes from the prepared
    request itself. A URL the client cannot prepare goes nowhere, and without the library no
    URL qualifies: the key is then attached nowhere rather than by a second guess. A port that is
    not a number cannot be an origin anyone shares, so it stays a value of its own.
    """
    try:
        from requests import PreparedRequest
    except ImportError:
        return None
    prepared = PreparedRequest()
    try:
        prepared.prepare(method="POST", url=url, data=b"")
        parsed = urlsplit(prepared.url)
        host, port = parsed.hostname, parsed.port
    except ValueError:  # requests raises InvalidURL, a ValueError subclass, on unusable URLs
        return None
    scheme = parsed.scheme.lower()
    if not scheme or not host:
        return None
    return scheme, host, port if port is not None else {"https": 443, "http": 80}.get(scheme, -1)


def is_mistral_endpoint(url: str) -> bool:
    """Whether ``url`` is one of Mistral's API origins (``MISTRAL_BASE_URL`` or the public one).

    Only such an endpoint may receive the Mistral key as a bearer (#291 follow-up), and only over
    ``https``: scheme, host and port must all match the origin as the exporter's HTTP client
    prepares it, so neither another origin, another port nor plain ``http`` is sent the key — and
    an ambiguous URL, which ``urlsplit`` and the client could read as two different hosts, never
    counts. The public API origin always counts, so with ``MISTRAL_BASE_URL`` set to another origin
    the default endpoint still receives the key as before this pull request. A collector of your
    own never does, and it needs no credential, so export there works without a key.
    """
    if not _unambiguous(url):
        return False
    origin = _client_origin(url)
    if origin is None or origin[0] != "https":
        return False
    for base in (mistral_env.mistral_base_url, _PUBLIC_API):
        if base and _unambiguous(base) and origin == _client_origin(base):
            return True
    return False


def export_enabled() -> bool:
    """Whether to export logs: ``TELEMETRY_ENABLED`` if set, else only in the ``studio`` profile."""
    if env.telemetry_enabled is not None:
        return env.telemetry_enabled
    return deployment_env.deployment_profile != "selfhosted"
