"""Debug handshake logs must keep credentials out of both deployment profiles."""

import logging

import pytest
from env.deployment import env as deployment_env
from env.selfhost import env as selfhost_env
from websockets.client import ClientProtocol
from websockets.server import ServerProtocol
from websockets.uri import parse_uri


@pytest.mark.parametrize("profile", ["selfhosted", "studio"])
@pytest.mark.parametrize("server_logger", ["uvicorn.error", "websockets.server"])
def test_websocket_handshake_logs_redact_header_values(monkeypatch, capfd, profile, server_logger):
    from api.main import create_app

    monkeypatch.setattr(deployment_env, "deployment_profile", profile)
    if profile == "selfhosted":
        monkeypatch.setattr(selfhost_env, "selfhost_proxy_secret_header", "X-Custom-Proxy-Secret")
        monkeypatch.setattr(selfhost_env, "selfhost_user_header", "X-Custom-Proxy-User")
    create_app()
    for name in (server_logger, "websockets.client"):
        monkeypatch.setattr(logging.getLogger(name), "level", logging.DEBUG)
    path = "/api/v1/audio/live/transcription"
    client = ClientProtocol(parse_uri(f"wss://example.test{path}"))
    server = ServerProtocol(logger=logging.getLogger(server_logger))
    headers = {
        "X-Liam-Proxy-Secret": "test-only-proxy-secret",
        "X-Auth-Request-User": "test-only-subject",
        "X-Apps-Token": "test-only-gateway-token",
        "Authorization": "Bearer test-only-bearer",
    }
    if profile == "selfhosted":
        headers.update({"X-Custom-Proxy-Secret": "test-only-custom-secret", "X-Custom-Proxy-User": "test-only-custom-user"})

    request = client.connect()
    for name, value in headers.items():
        request.headers[name] = value
    client.send_request(request)
    server.receive_data(b"".join(client.data_to_send()))
    (received,) = server.events_received()
    logs = capfd.readouterr().err

    for name, value in headers.items():
        assert received.headers[name] == value
        assert value not in logs
        assert f"< {name}: [redacted]" in logs
        assert f"> {name}: [redacted]" in logs
    assert f"< GET {path} HTTP/1.1" in logs
    assert f"> GET {path} HTTP/1.1" in logs
    assert "< Upgrade: websocket" in logs
    assert "> Upgrade: websocket" in logs
