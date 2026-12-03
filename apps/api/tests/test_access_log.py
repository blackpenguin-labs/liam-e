"""The access log keeps method, path and status but never a query string."""

import logging

import pytest

from api.mcp.access_log import RedactQueryStrings

UVICORN_FORMAT = '%s - "%s %s HTTP/%s" %s'


def _line(path: str, method: str = "GET", status: int = 303) -> logging.LogRecord:
    return logging.LogRecord("uvicorn.access", logging.INFO, "", 1, UVICORN_FORMAT,
                             ("client", method, path, "1.1", status), None)


@pytest.mark.parametrize("path", [
    "/api/v1/mail/accounts/oauth/google/callback?code=test-only-code&state=test-only-state",
    "/api/v1/mail/accounts/oauth/microsoft/callback?code=test-only-code&state=test-only-state",
    "/api/v1/mail/accounts/oauth/google/callback?error=access_denied&state=test-only-state",
    "/api/v1/mail/messages?folder=INBOX&q=someone%40example.org",
    "/api/v1/mail/accounts/oauth/google/authorize?account_id=test-only-account",
])
def test_mail_routes_lose_their_query(path):
    record = _line(path)
    assert RedactQueryStrings().filter(record)
    rendered = record.getMessage()
    route = path.partition("?")[0]
    assert rendered == f'client - "GET {route} HTTP/1.1" 303'
    for fragment in ("test-only", "example.org", "access_denied", "INBOX"):
        assert fragment not in rendered
    assert len(record.args) == 5


def test_unknown_routes_lose_their_query_too():
    record = _line("/api/v1/some/future/route?secret=test-only-value", method="POST", status=201)
    assert RedactQueryStrings().filter(record)
    assert record.getMessage() == 'client - "POST /api/v1/some/future/route HTTP/1.1" 201'


def test_lines_without_a_query_are_unchanged():
    record = _line("/api/v1/mail/accounts", status=200)
    assert RedactQueryStrings().filter(record)
    assert record.args == ("client", "GET", "/api/v1/mail/accounts", "1.1", 200)


def test_create_app_installs_the_filter():
    from api.main import create_app

    logger = logging.getLogger("uvicorn.access")
    saved = list(logger.filters)
    for item in saved:
        logger.removeFilter(item)
    try:
        create_app()
        assert sum(isinstance(item, RedactQueryStrings) for item in logger.filters) == 1
        create_app()
        assert sum(isinstance(item, RedactQueryStrings) for item in logger.filters) == 1
    finally:
        for item in list(logger.filters):
            logger.removeFilter(item)
        for item in saved:
            logger.addFilter(item)
