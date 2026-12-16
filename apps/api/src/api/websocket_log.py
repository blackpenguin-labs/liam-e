"""Redact credentials from the WebSocket library's debug handshake logs."""

import logging

from env.selfhost import env as selfhost_env

_PRIVATE_HEADERS = frozenset({
    "authorization", "proxy-authorization", "cookie", "set-cookie", "x-api-key",
    "x-apps-token", "x-liam-caller-pass", "x-liam-proxy-secret", "x-auth-request-user",
})


class RedactHandshakeHeaders(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        # Both WebSocket backends and the client log one line per header in this format.
        if record.msg in ("< %s: %s", "> %s: %s") and isinstance(record.args, tuple) and len(record.args) == 2:
            name, _ = record.args
            private = _PRIVATE_HEADERS | {
                selfhost_env.selfhost_proxy_secret_header.strip().lower(),
                selfhost_env.selfhost_user_header.strip().lower(),
            }
            if isinstance(name, str) and name.lower() in private:
                record.args = (name, "[redacted]")
        return True


def install() -> None:
    # Uvicorn passes its own logger to websockets. Direct uses keep the library's loggers.
    for name in ("uvicorn.error", "websockets.server", "websockets.client"):
        logger = logging.getLogger(name)
        if not any(isinstance(item, RedactHandshakeHeaders) for item in logger.filters):
            logger.addFilter(RedactHandshakeHeaders())
