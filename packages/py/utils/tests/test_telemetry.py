"""The OTLP exporter's own session sends its credential only to the endpoint it was given."""

from __future__ import annotations

import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from opentelemetry.exporter.otlp.proto.http._log_exporter import OTLPLogExporter

# Loopback only, with synthetic values: the test asserts where the bearer goes, nothing real.
KEY = "test-only-key"


class _Recorder:
    """Every request a test server received, with its method and Authorization header."""

    def __init__(self) -> None:
        self.requests: list[tuple[str, str | None]] = []
        self.lock = threading.Lock()

    def record(self, method: str, authorization: str | None) -> None:
        with self.lock:
            self.requests.append((method, authorization))


def _serve(recorder: _Recorder, status: int, location: str | None = None) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        def _record(self) -> None:
            recorder.record(self.command, self.headers.get("Authorization"))
            body = b"{}"
            self.send_response(status)
            if location is not None:
                self.send_header("Location", location)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        do_GET = do_HEAD = do_POST = do_PUT = do_PATCH = do_DELETE = do_OPTIONS = _record

        def log_message(self, *args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


@pytest.mark.parametrize("status", [302, 307])
def test_the_real_exporter_session_carries_the_key_to_no_redirected_origin(status):
    """The exporter's requests session follows no redirect (#291 follow-up): a redirect answer ends
    the export, so the bearer for the configured endpoint never reaches the location it names.

    Tested against the exporter the app installs — its real session, not a mocked transport — so a
    library update that starts following redirects, and would resend the Authorization header,
    fails here rather than leaking the key to another origin. A client may follow a 302 as a GET
    and a 307 as the original POST, so the target records every method, not POSTs alone.
    """
    collector, elsewhere = _Recorder(), _Recorder()
    other = _serve(elsewhere, 200)
    redirect = _serve(collector, status, location=f"http://127.0.0.1:{other.server_address[1]}/v1/logs")
    try:
        exporter = OTLPLogExporter(
            endpoint=f"http://127.0.0.1:{redirect.server_address[1]}/v1/logs",
            headers={"Authorization": f"Bearer {KEY}"},
        )
        exporter.export([])
        assert collector.requests == [("POST", f"Bearer {KEY}")]
        assert elsewhere.requests == []
    finally:
        redirect.shutdown()
        other.shutdown()
        redirect.server_close()
        other.server_close()
