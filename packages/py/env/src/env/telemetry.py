"""Settings for optional OTLP log export.

Export uses the configured application credential and remains inert when no credential is present.
``TELEMETRY_ENABLED`` unset means on in the ``studio`` deployment profile and off in ``selfhosted``
(#255), so a self-hosted app never sends logs to Mistral unless asked; see :func:`export_enabled`.
"""

from env._base import BaseEnv
from env.deployment import env as deployment_env


class Env(BaseEnv):
    # Public OTLP ingestion endpoint; override for another compatible collector.
    telemetry_endpoint: str = "https://api.mistral.ai/telemetry/v1/logs"

    # Name shown for this exporting service.
    telemetry_service_name: str = "app-workspace"

    # Set false to disable export for the application; unset follows the deployment profile.
    telemetry_enabled: bool | None = None

    # Bound shutdown time so queued telemetry cannot delay application termination indefinitely.
    telemetry_export_timeout_seconds: float = 5.0


env = Env()


def export_enabled() -> bool:
    """Whether to export logs: ``TELEMETRY_ENABLED`` if set, else only in the ``studio`` profile."""
    if env.telemetry_enabled is not None:
        return env.telemetry_enabled
    return deployment_env.deployment_profile != "selfhosted"
