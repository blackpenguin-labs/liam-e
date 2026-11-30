"""Build Mistral clients for mail and chat content without content-bearing SDK spans or HTTP debug logging."""
import logging
from opentelemetry.trace import NoOpTracerProvider
from mistralai.extra.observability.telemetry import configure_telemetry
from utils.mistral import mistral_client as app_client

# The model API refuses this app's calls (HTTP 401, 402 or 403) until someone restores access or
# credit in the Mistral account, so trying again cannot succeed sooner.
ACCESS_ERROR_STATUSES = frozenset({401, 402, 403})


def status_code(error: BaseException) -> int | None:
    """The HTTP status the SDK reports on an error answer, or None (timeouts, connection errors)."""
    status = getattr(error, "status_code", None)
    return status if isinstance(status, int) and not isinstance(status, bool) else None


def mistral_client():
    client = app_client()
    # A no-op provider records no spans at all; redaction=False only stops the SDK from warning
    # that its redaction does not apply to an application-owned provider.
    configure_telemetry(client, provider=NoOpTracerProvider(), redaction=False)
    logger = logging.Logger('chat-private', level=logging.CRITICAL + 1)
    logger.addHandler(logging.NullHandler())
    logger.propagate = False
    client.sdk_configuration.debug_logger = logger
    return client
