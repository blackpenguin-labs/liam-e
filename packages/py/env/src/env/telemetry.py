"""Settings for optional OTLP log export.

Export to Mistral's own endpoint uses the application credential and stays inert when no
credential is present. The key may leave only for Mistral's API origin itself and only over
``https``, scheme, host and port all matching — so neither another origin nor plain ``http``
is ever sent it — while a ``TELEMETRY_ENDPOINT`` of your own receives no credential and export
there works without one. ``TELEMETRY_ENABLED`` unset means on in the ``studio`` deployment profile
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


def _origin(url: str) -> tuple[str, str, int]:
    """``(scheme, host, port)`` of ``url`` with the scheme's default port filled in.

    A port that is not a number cannot be an origin anyone shares, so it stays a value of its own.
    """
    parsed = urlsplit(url)
    scheme = parsed.scheme.lower()
    try:
        port = parsed.port
    except ValueError:
        port = -1
    return scheme, (parsed.hostname or "").lower(), port if port is not None else {"https": 443, "http": 80}.get(scheme, -1)


def is_mistral_endpoint(url: str) -> bool:
    """Whether ``url`` is Mistral's API origin (``MISTRAL_BASE_URL`` or the public one).

    Only such an endpoint may receive the Mistral key as a bearer (#291 follow-up), and only over
    ``https``: scheme, host and port must all match the origin, so neither another origin, another
    port nor plain ``http`` is sent the key. A collector of your own never does, and it needs no
    credential, so export there works without a key.
    """
    return _origin(url) == _origin(mistral_env.mistral_base_url or _PUBLIC_API) and _origin(url)[0] == "https"


def export_enabled() -> bool:
    """Whether to export logs: ``TELEMETRY_ENABLED`` if set, else only in the ``studio`` profile."""
    if env.telemetry_enabled is not None:
        return env.telemetry_enabled
    return deployment_env.deployment_profile != "selfhosted"
