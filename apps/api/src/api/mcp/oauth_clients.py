"""Public client registration. Keep the original redirect strings for exact comparison."""

import asyncio
import json
import re
from time import time
from urllib.parse import parse_qsl, urlsplit

import httpx
from mcp.shared.auth import OAuthClientMetadata

from api.mail import netguard
from db.models.mcp_client import McpClient

SCOPE = "mail:read"
MAX_BYTES = 16 * 1024
DOCUMENT_TIMEOUT = 5
_CALLBACK = re.compile(r"http://localhost:[0-9]{1,5}/callback")


def validate_url(value: str) -> None:
    if not re.fullmatch(r"[!-~]{1,2048}", value) or any(c in value for c in "#\\"):
        raise ValueError
    parsed = urlsplit(value)
    # The consent page displays the literal authority. Reject wildcard, encoded or
    # credential-bearing hosts instead of letting the browser reinterpret them.
    if not re.fullmatch(r"(?:[a-zA-Z0-9.-]+|\[[0-9a-fA-F:]+\])(?::[0-9]{1,5})?", parsed.netloc) or parsed.port == 0:
        raise ValueError
    if parsed.scheme != "https" and not (
        parsed.scheme == "http" and parsed.hostname in {"localhost", "127.0.0.1", "::1"}
    ):
        raise ValueError


def matches(redirect: str, registered: list[str]) -> bool:
    validate_url(redirect)
    if redirect in registered:
        return True
    parsed = urlsplit(redirect)
    if parsed.scheme == "http" and parsed.port is not None:
        # HTTP is loopback-only. Remove just the port, preserving the literal host, path and query.
        host = parsed.netloc.rsplit(":", 1)[0]
        if redirect.replace(parsed.netloc, host, 1) in registered:
            return True
    return bool(_CALLBACK.fullmatch(redirect) and any(_CALLBACK.fullmatch(uri) for uri in registered))


def registration(client_id: str, data: dict) -> McpClient:
    meta = OAuthClientMetadata.model_validate(data)
    if (meta.token_endpoint_auth_method not in (None, "none") or "client_secret" in data
            or meta.response_types != ["code"] or "authorization_code" not in meta.grant_types
            or not set(meta.grant_types) <= {"authorization_code", "refresh_token"}
            or meta.scope not in (None, "", SCOPE)):
        raise ValueError
    name = (meta.client_name or "").strip()
    if not name or len(name) > 128 or not name.isprintable():
        raise ValueError
    redirects = data["redirect_uris"]
    if not redirects or len(redirects) > 10:
        raise ValueError
    for uri in redirects:
        validate_url(uri)
        if any(k in {"code", "iss", "state", "error"} for k, _ in parse_qsl(urlsplit(uri).query, keep_blank_values=True)):
            raise ValueError
    return McpClient(client_id=client_id, name=name, redirect_uris=redirects, registered_at=int(time()), binding="")


async def metadata_document(client_id: str) -> McpClient:
    validate_url(client_id)
    parts = urlsplit(client_id)
    if parts.scheme != "https" or not parts.path.strip("/") or "?" in client_id:
        raise ValueError
    async with asyncio.timeout(DOCUMENT_TIMEOUT):
        url, addresses = await netguard.require_public_https(client_id)
        async with netguard.PinnedStreamingTransport(url.raw_host.decode("ascii"), addresses) as transport:
            request = httpx.Request("GET", url, headers={"Accept": "application/json", "Accept-Encoding": "identity"})
            response = await transport.handle_async_request(request)
            try:
                if (response.status_code != 200 or response.headers.get("content-encoding", "identity") != "identity"
                        or response.headers.get("content-type", "").split(";")[0].lower() != "application/json"):
                    raise ValueError
                body = bytearray()
                async for chunk in response.aiter_raw():
                    if len(body) + len(chunk) > MAX_BYTES:
                        raise ValueError
                    body.extend(chunk)
            finally:
                await response.aclose()
    data = json.loads(body)
    if not isinstance(data, dict) or data.get("client_id") != client_id:
        raise ValueError
    return registration(client_id, data)
