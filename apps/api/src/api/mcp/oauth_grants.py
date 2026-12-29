"""Self-hosted MCP grants. Only digests of random credentials cross the storage boundary."""

import base64
import hashlib
import re
import secrets
from time import time
from urllib.parse import urlsplit

from fastapi import HTTPException, Request
from mcp.shared.auth import OAuthToken
from sqlalchemy.exc import SQLAlchemyError

from api.mcp.access import ReadGrant
from api.mcp.oauth_clients import SCOPE, matches
from api.selfhost_auth import SelfhostOwner, selfhost_binding
from db.accessors import agent_access, mcp_client, mcp_settings
from db.models.mcp_client import McpClient

RESOURCE = "/api/mcp"
PROTECTED = "/.well-known/oauth-protected-resource" + RESOURCE
ACCESS_SECONDS = 600
FAMILY_SECONDS = 30 * 86400


def digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def binding(owner: SelfhostOwner, revision: int) -> str:
    return digest(f"{owner.subject} {owner.origin}{RESOURCE} {revision}")


class SelfhostMcpVerifier:
    async def verify(self, request: Request) -> ReadGrant:
        owner = selfhost_binding()
        if not owner or request.url.path != RESOURCE:
            raise HTTPException(401, "unauthorized")
        values = request.headers.getlist("authorization")
        match = re.fullmatch(r"(?i:Bearer) ([\w-]{43})", values[0], re.ASCII) if len(values) == 1 else None
        try:
            if match and "x-api-key" not in request.headers:
                switch = await agent_access.state()
                if switch.enabled and await mcp_client.active(digest(match[1]), binding(owner, switch.revision)):
                    return ReadGrant(await mcp_settings.effective_account_ids())
        except (SQLAlchemyError, OSError):
            raise HTTPException(503, "mcp_grant_unavailable") from None
        challenge = f'Bearer resource_metadata="{owner.origin}{PROTECTED}", scope="{SCOPE}"'
        raise HTTPException(401, "unauthorized", headers={"WWW-Authenticate": challenge})


async def begin(owner: SelfhostOwner, params: dict, document: McpClient | None) -> str:
    async with mcp_client.registry() as registry:
        current = binding(owner, registry.revision)
        client = await registry.get(params["client_id"])
        if document:
            if client is None:
                client = document
                client.binding = current
                await registry.add(client)
            else:
                client.name = document.name
                client.redirect_uris = document.redirect_uris
        if client is None or not matches(params["redirect_uri"], client.redirect_uris):
            raise ValueError
        if client.binding != current:
            # Never rebind credentials after a change of owner, audience or switch revision.
            clear_family(client)
            client.binding = current
        nonce = secrets.token_urlsafe(32)
        client.pending_hash = digest(nonce)
        client.pending_until = int(time()) + 300
        client.redirect_uri = params["redirect_uri"]
        client.challenge = params["code_challenge"]
        client.state = params.get("state")
        client.code_hash = None
        return nonce


async def pending(registry: mcp_client.Registry, owner: SelfhostOwner, nonce: str) -> McpClient:
    client = await registry.pending(digest(nonce))
    if not client or client.binding != binding(owner, registry.revision) or client.pending_until <= time():
        raise ValueError
    return client


def clear_family(client: McpClient) -> None:
    client.access_hash = client.refresh_hash = None
    client.access_until = client.refresh_until = 0
    client.spent = []


def issue(client: McpClient, params: dict) -> OAuthToken | None:
    """Called under the registry lock. Return a refusal so replay revocation commits."""
    now = int(time())
    if params["grant_type"] == "authorization_code":
        verifier = params["code_verifier"]
        if not re.fullmatch(r"[A-Za-z0-9._~-]{43,128}", verifier):
            return None
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
        if (client.code_hash != digest(params["code"]) or client.pending_until <= now
                or params["redirect_uri"] != client.redirect_uri or not secrets.compare_digest(client.challenge, challenge)):
            return None
        client.code_hash = None
        client.pending_until = 0
        client.connected_name = client.name
        client.redirect_host = urlsplit(client.redirect_uri).netloc
        client.refresh_until = now + FAMILY_SECONDS
        client.spent = []
    else:
        presented = digest(params["refresh_token"])
        if presented in client.spent:
            clear_family(client)
            return None
        if presented != client.refresh_hash or client.refresh_until <= now:
            return None
        if len(client.spent) >= 10000:
            clear_family(client)
            return None
        client.spent = [*client.spent, presented]
    access = secrets.token_urlsafe(32)
    refresh = secrets.token_urlsafe(32)
    client.access_hash = digest(access)
    client.refresh_hash = digest(refresh)
    client.access_until = min(now + ACCESS_SECONDS, client.refresh_until)
    return OAuthToken(access_token=access, refresh_token=refresh, expires_in=client.access_until - now, scope=SCOPE)
