"""OAuth protocol endpoints mounted only for self-hosted MCP, outside the Studio tool inventory.

Use SDK discovery handlers and wire models. Handle the two exchanges here to preserve raw URI
equality, enforce the resource on both grants and consume credentials under a single DB lock.
"""

import json
import re
import secrets
from time import time
from urllib.parse import parse_qsl, urlencode

from fastapi import FastAPI, HTTPException, Request
from mcp.server.auth.handlers.metadata import MetadataHandler, ProtectedResourceMetadataHandler
from mcp.server.auth.json_response import PydanticJSONResponse
from mcp.shared.auth import OAuthMetadata, ProtectedResourceMetadata
from starlette.responses import JSONResponse, RedirectResponse, Response
from starlette.routing import Route

from api.mcp import oauth_clients as clients
from api.mcp import oauth_grants as grants
from api.mcp.access import ensure_agent_access
from api.mcp.exposure import selfhost_caller_policy
from api.mcp.transport import PrincipalRateLimiter
from api.owner_access import selfhosted
from api.selfhost_auth import SelfhostOwner, selfhost_binding
from db.accessors import mcp_client

SERVER = "/.well-known/oauth-authorization-server"
AUTHORIZE = "/api/oauth/authorize"
REGISTER = "/api/oauth/register"
TOKEN = "/api/oauth/token"
PRIVATE = {"Cache-Control": "no-store", "Pragma": "no-cache", "Referrer-Policy": "no-referrer"}


def parameters(raw: bytes) -> dict[str, str]:
    if len(raw) > clients.MAX_BYTES:
        raise ValueError
    entries = parse_qsl(raw.decode(), keep_blank_values=True, max_num_fields=32, errors="strict")
    result = dict(entries)
    if len(entries) != len(result) or "client_secret" in result or any("\0" in x for x in result.values()):
        raise ValueError
    return result


async def body(request: Request, media: str = "application/x-www-form-urlencoded") -> bytes:
    if request.headers.get("content-type", "").split(";")[0].lower() != media:
        raise ValueError
    data = bytearray()
    async for chunk in request.stream():
        if len(data) + len(chunk) > clients.MAX_BYTES:
            raise ValueError
        data.extend(chunk)
    return bytes(data)


async def register(request: Request, owner: SelfhostOwner) -> Response:
    client = clients.registration(secrets.token_urlsafe(24), json.loads(await body(request, "application/json")))
    async with mcp_client.registry() as registry:
        client.binding = grants.binding(owner, registry.revision)
        await registry.add(client)
    return JSONResponse({
        "client_id": client.client_id, "client_id_issued_at": client.registered_at,
        "client_name": client.name, "redirect_uris": client.redirect_uris,
        "token_endpoint_auth_method": "none", "response_types": ["code"],
        "grant_types": ["authorization_code", "refresh_token"], "scope": clients.SCOPE,
    }, status_code=201)


def valid_target(owner: SelfhostOwner, params: dict) -> bool:
    return params.get("resource") == owner.origin + grants.RESOURCE and params.get("scope", clients.SCOPE) == clients.SCOPE


async def authorize(request: Request, owner: SelfhostOwner) -> Response:
    selfhost_caller_policy(request)
    if request.method == "POST":
        if request.headers.getlist("origin") != [owner.origin]:
            raise HTTPException(403, "origin_refused")
        params = parameters(await body(request))
        async with mcp_client.registry() as registry:
            client = await grants.pending(registry, owner, params["request_id"])
            response = {"iss": owner.origin}
            if client.state is not None:
                response["state"] = client.state
            client.state = client.pending_hash = None
            if params["decision"] == "allow":
                response["code"] = secrets.token_urlsafe(32)
                client.code_hash = grants.digest(response["code"])
                client.pending_until = int(time()) + 60
            elif params["decision"] == "deny":
                response["error"] = "access_denied"
                client.pending_until = 0
            else:
                raise ValueError
            separator = "&" if "?" in client.redirect_uri else "?"
            return RedirectResponse(client.redirect_uri + separator + urlencode(response), 303)

    params = parameters(request.scope["query_string"])
    if (not valid_target(owner, params) or params["response_type"] != "code"
            or params["code_challenge_method"] != "S256"
            or not re.fullmatch(r"[a-zA-Z0-9_-]{43}", params["code_challenge"])):
        raise ValueError
    client_id = params["client_id"]
    document = await clients.metadata_document(client_id) if client_id.startswith("https://") else None
    nonce = await grants.begin(owner, params, document)
    return RedirectResponse("/mcp-consent#" + nonce, 303)


async def token(request: Request, owner: SelfhostOwner) -> Response:
    params = parameters(await body(request))
    if not valid_target(owner, params):
        return JSONResponse({"error": "invalid_target"}, 400)
    if params["grant_type"] not in ("authorization_code", "refresh_token"):
        return JSONResponse({"error": "unsupported_grant_type"}, 400)
    async with mcp_client.registry() as registry:
        client = await registry.get(params["client_id"])
        if client and client.binding == grants.binding(owner, registry.revision):
            result = grants.issue(client, params)
            if result:
                return PydanticJSONResponse(result)
    return JSONResponse({"error": "invalid_grant"}, 400)


def mount_oauth(app: FastAPI) -> None:
    owner = selfhost_binding() if selfhosted() else None
    if not owner:
        return
    origin = owner.origin
    protected = ProtectedResourceMetadataHandler(ProtectedResourceMetadata.model_validate({
        "resource": origin + grants.RESOURCE, "authorization_servers": [origin], "scopes_supported": [clients.SCOPE],
    }))
    server = MetadataHandler(OAuthMetadata.model_validate({
        "issuer": origin, "authorization_endpoint": origin + AUTHORIZE, "token_endpoint": origin + TOKEN,
        "registration_endpoint": origin + REGISTER, "scopes_supported": [clients.SCOPE],
        "grant_types_supported": ["authorization_code", "refresh_token"], "code_challenge_methods_supported": ["S256"],
        "token_endpoint_auth_methods_supported": ["none"], "authorization_response_iss_parameter_supported": True,
        "client_id_metadata_document_supported": True,
    }))
    app.router.routes.extend([
        Route(grants.PROTECTED, protected.handle, methods=["GET"]),
        Route(SERVER, server.handle, methods=["GET"]),
    ])

    def endpoint(path, handler, limit, methods):
        # A fixed bucket per endpoint, independent of spoofable forwarded IP or client IDs.
        limiter = PrincipalRateLimiter(limit, 60)

        async def guarded(request: Request) -> Response:
            allowed, retry = limiter.check(path)
            if not allowed:
                return JSONResponse({"error": "slow_down"}, 429, headers={**PRIVATE, "Retry-After": str(retry)})
            try:
                if not selfhosted() or selfhost_binding() != owner:
                    raise HTTPException(403, "owner_required")
                if "authorization" in request.headers or request.headers.getlist("origin") not in ([], [origin]):
                    raise HTTPException(403, "origin_refused")
                await ensure_agent_access(path_group="mcp")
                response = await handler(request, owner)
            except HTTPException as error:
                response = JSONResponse({"detail": error.detail}, error.status_code)
            except mcp_client.Disabled:
                response = JSONResponse({"detail": "agent_access_disabled"}, 403)
            except mcp_client.Full:
                response = JSONResponse({"error": "temporarily_unavailable"}, 429)
            except (ValueError, KeyError, TypeError, RecursionError):
                response = JSONResponse({"error": "invalid_client_metadata" if path == REGISTER else "invalid_request"}, 400)
            except Exception:
                # Transport and storage exceptions may contain a URL, a body or query parameters.
                response = JSONResponse({"error": "temporarily_unavailable"}, 503)
            response.headers.update(PRIVATE)
            return response

        app.router.routes.append(Route(path, guarded, methods=methods, name=handler.__name__))

    endpoint(AUTHORIZE, authorize, 60, ["GET", "POST"])
    endpoint(REGISTER, register, 20, ["POST"])
    endpoint(TOKEN, token, 120, ["POST"])
