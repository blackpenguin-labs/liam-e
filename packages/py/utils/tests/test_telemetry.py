"""The OTLP exporter's own session sends its credential only to the endpoint it was given."""

from __future__ import annotations

import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from opentelemetry.exporter.otlp.proto.http._log_exporter import OTLPLogExporter

# Loopback only, with synthetic values: the test asserts where the bearer goes, nothing real.
KEY = "test-only-key"


class _Recorder:
    """Every POST a test server received, with the Authorization header it carried."""

    def __init__(self) -> None:
        self.requests: list[str | None] = []
        self.lock = threading.Lock()

    def record(self, authorization: str | None) -> None:
        with self.lock:
            self.requests.append(authorization)


def _serve(recorder: _Recorder, status: int, location: str | None = None) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            recorder.record(self.headers.get("Authorization"))
            body = b"{}"
            self.send_response(status)
            if location is not None:
                self.send_header("Location", location)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def test_the_real_exporter_session_carries_the_key_to_no_redirected_origin():
    """The exporter's requests session follows no redirect (#291 follow-up): a redirect answer ends
    the export, so the bearer for the configured endpoint never reaches the location it names.

    Tested against the exporter the app installs — its real session, not a mocked transport — so a
    library update that starts following redirects, and would resend the Authorization header,
    fails here rather than leaking the key to another origin.
    """
    collector, elsewhere = _Recorder(), _Recorder()
    other = _serve(elsewhere, 200)
    redirect = _serve(collector, 302, location=f"http://127.0.0.1:{other.server_address[1]}/v1/logs")
    try:
        exporter = OTLPLogExporter(
            endpoint=f"http://127.0.0.1:{redirect.server_address[1]}/v1/logs",
            headers={"Authorization": f"Bearer {KEY}"},
        )
        exporter.export([])
        assert collector.requests == [f"Bearer {KEY}"]
        assert elsewhere.requests == []
    finally:
        redirect.shutdown()
        other.shutdown()
        redirect.server_close()
        other.server_close()
