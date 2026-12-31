"""Runtime exposure inventory and the agent caller policy for ``/api/v1``.

``BROWSER_ONLY_GET_OPERATIONS`` is the single source of truth shared with
``apps/api/tests/test_mcp_exposure.py``: every schema-published GET operation outside this set is
part of the read-only inventory documented in AGENTS.md.

:func:`agent_caller_policy` decides per request whether the caller counts as an agent (#197 D1 = B,
#200). Behind the Studio gateway the app never sees ``x-api-key``, so the caller kind comes from
:func:`api.caller_identity.caller_identity`.

- A user session passes, and so does every request without a gateway in front (local runs).
- An ``x-api-key`` header, an API-key identity, a request without a caller token and a token the
  Users API rejects count as agents. While the switch is off they get 403
  ``agent_access_disabled``. While it is on they may use only the read-only GETs, and everything
  else gets 403 ``agent_operation_refused``.
- Turning access off (``agent_access_disable``) passes for every caller without any lookup, so the
  emergency stop never depends on the Users API. The other operations in
  :data:`ALWAYS_ALLOWED_OPERATIONS` pass the same way: they only switch an audio feature off or
  withdraw a standing approval.
- An admitted agent caller is recorded on ``request.state`` (:data:`AGENT_CALLER_ATTR`), so an
  endpoint that keeps part of its parameter space browser-only (the named provider folder
  filter of ``mail_messages_list``) can read the verdict here instead of repeating the lookup.
- The gateway sends a new token on (almost) every request, so the gate also accepts the web app's
  per-tab caller pass (:data:`api.caller_identity.CALLER_PASS_HEADER`, #229): it stands for the
  user verdict that a lookup gave for a request bearing it, is checked again once a minute, and is
  revoked by any non-user answer for a request bearing it. A pass never lifts a token whose own
  answer is a key or a refusal, and an unknown pass changes nothing.
- When the lookup fails or all lookups are paused after a 429 or 5xx, the token's last definite
  answer stands in within its grace period (:data:`api.caller_identity.STALE_SECONDS`): a user
  keeps working for 15 minutes, and a known key or refusal stays refused for an hour. After that,
  a pass's user verdict stands in within the user grace. A stand-in never changes kind.
- Without such an answer the request fails closed: 503 ``caller_identity_unavailable`` with
  ``Retry-After`` set to the rest of the pause (5 s without one), logged with a fixed code. A new
  token without a known pass during an outage therefore gets nothing, and a key holder who could
  make the lookup fail gains nothing.

The owner binding plays no part here: a missing binding only stops turning access on and the
audio owner routes.

**Self-hosted profile (#253).** With ``DEPLOYMENT_PROFILE=selfhosted`` there is no gateway, no
Users API and no agent access to /api/v1. :func:`selfhost_caller_policy` runs first and admits only the
bound owner signed in through the trusted OIDC proxy (:func:`api.selfhost_auth.proxy_verdict`), on
every ``/api/v1`` route including GETs and the turn-off operations. The ASGI middleware checks HTTP
before FastAPI can read the body. CORS preflights and unsupported HEAD requests are handled by
the CORS middleware and routing, respectively.

- no valid proxy secret, or a missing, empty or repeated identity header: 401 ``unauthenticated``;
- an ``x-api-key`` or ``Authorization`` header: 403 ``agent_access_unavailable``;
- another subject, or a missing or malformed ``SELFHOST_OWNER``: 403 ``owner_required``;
- a write or a websocket without the bound browser origin: 403 ``origin_refused``.

Refusals log a fixed code only, never a header value.
"""

from __future__ import annotations

from dataclasses import dataclass
import logging
import re

from fastapi import FastAPI, HTTPException
from fastapi.routing import APIRoute, iter_route_contexts
from starlette._utils import get_route_path
from starlette.requests import HTTPConnection
from starlette.responses import JSONResponse
from starlette.routing import compile_path
from starlette.types import ASGIApp, Receive, Scope, Send

from api.caller_identity import CallerKind, caller_identity, retry_after_seconds
from api.mcp.access import ensure_agent_access
from api.owner_access import owner_binding, selfhosted
from api.selfhost_auth import ProxyVerdict, proxy_verdict

_LOG = logging.getLogger(__name__)
_POLICY_INDEX_ATTR = "v1_agent_policy_index"
# Turning access off only ever reduces access, so anyone may do it, with no lookup at all.
ALWAYS_ALLOWED_OPERATIONS: frozenset[str] = frozenset({"agent_access_disable", "audio_settings_disable", "chat_approval_disable"})
_AGENT_KINDS: dict[CallerKind, str] = {
    CallerKind.API_KEY: "v1-api-key",
    CallerKind.NO_TOKEN: "v1-no-token",
    CallerKind.REJECTED: "v1-rejected",
}
_NO_STORE = {"Cache-Control": "no-store"}
# On request.state: set by :func:`agent_caller_policy` when the caller counted as an agent and
# passed the gate. Endpoints that keep part of their parameter space browser-only read it here.
AGENT_CALLER_ATTR = "agent_caller"


def agent_caller(request: HTTPConnection) -> bool:
    """Whether the gate counted this request's caller as an agent; see the module docstring."""
    return bool(getattr(request.state, AGENT_CALLER_ATTR, False))


def agent_operation_refused() -> HTTPException:
    """The gate's refusal, reused by endpoints that keep parameter values browser-only."""
    return HTTPException(status_code=403, detail="agent_operation_refused", headers=_NO_STORE)

# Private preference/settings reads also stay browser-only: read-only does not mean safe
# to expose personal values to an agent. GETs that change state: OAuth belongs to the browser; its callback
# stores credentials and enqueues a sync. They are part of the OpenAPI, so they are named here
# rather than left out of the read-only list silently.
BROWSER_ONLY_GET_OPERATIONS: frozenset[str] = frozenset(
    {
        "google_tasks_get",
        "google_tasks_snapshot",
        "google_tasks_callback",
        "google_tasks_lists",
        "calendar_google_account_get",  # Self-hosted Google sign-in state (#259).
        "calendar_google_account_callback",
        "agent_access_get",  # Owner switch state is browser-only.
        "notifications_list",  # The owner's notifications name accounts; browser-only.
        "notification_settings_get",  # Which notifications the owner turned on; browser-only.
        "routines_list",  # The owner's routines hold prompts and scopes; browser-only (#304).
        "routine_runs_list",
        "push_get",  # Web Push setup of the owner's own browsers; browser-only.
        "audio_voices_list",
        "mail_message_html_get",  # Browser-only untrusted markup.
        "mail_message_quote_images",  # Live check for the owner's reply editor or send card.
        "mail_message_attachment_get",  # Files from strangers, fetched live; browser-only.
        "mail_folders_list",  # Private owner-managed folder and label names.
        "mail_folders_page",  # The paginated inventory is also private.
        "mail_account_provider_folders_list",  # Provider folder names are private too.
        "mail_navigation_account",  # Browser-only provider inventory and counts.
        "mail_navigation_unread",  # Browser-only local view counts.
        "mail_account_provider_labels_list",  # Provider label names are private as well.
        "mail_filing_quick_actions",  # Installation usage history is browser-only.
        "mail_rules_list",
        "mail_setup_get",  # Aggregate suggestions from the owner's chat-granted mail.
        "mail_rule_runs_list",
        "audio_capabilities_get",  # Owner-only application capability.
        "audio_settings_get",  # Owner audio switches and device-check results are browser-only.
        "audio_device_test_get",
        "audio_device_test_sample",
        # Provider calls expose private calendar names; never an agent discovery tool.
        "calendar_google_calendars_list",
        "calendar_occurrence_live",
        "calendar_write_get",
        "preferences_list",
        "preference_candidates_list",  # Private candidate values and own source messages.
        "preference_context_get",
        "settings_get",
        "chat_settings_get",
        "chat_approvals_get",  # The owner's standing approvals are browser-only.
        "chat_model_settings_get",
        "chat_task_settings_get",
        "calendar_settings_get",
        "mcp_settings_get",
        "mcp_clients_list",
        "mcp_consent_get",
        "chat_mail_reference_get",
        "mail_account_oauth_authorize",
        "mail_account_oauth_callback",
        "skill_tools_list",
        "skills_list",
        "skill_get",
    }
)


@dataclass(frozen=True)
class _V1PolicyIndex:
    read_only_get_operations: frozenset[str]
    http_routes: tuple[tuple[re.Pattern[str], frozenset[str], APIRoute], ...]


def _build_policy_index(app: FastAPI) -> _V1PolicyIndex:
    read_only: set[str] = set()
    http_routes: list[tuple[re.Pattern[str], frozenset[str], APIRoute]] = []
    for ctx in iter_route_contexts(app.routes):
        route = ctx.original_route
        if isinstance(route, APIRoute):
            methods = frozenset(route.methods or ())
            if ctx.path is not None:
                path_regex, _, _ = compile_path(ctx.path)
                http_routes.append((path_regex, methods, route))
            if route.include_in_schema and "GET" in methods:
                op_id = route.operation_id or route.unique_id
                if op_id not in BROWSER_ONLY_GET_OPERATIONS:
                    read_only.add(op_id)
    return _V1PolicyIndex(
        read_only_get_operations=frozenset(read_only),
        http_routes=tuple(http_routes),
    )


def _policy_index(app: FastAPI) -> _V1PolicyIndex:
    cached = getattr(app.state, _POLICY_INDEX_ATTR, None)
    if not isinstance(cached, _V1PolicyIndex):
        cached = _build_policy_index(app)
        setattr(app.state, _POLICY_INDEX_ATTR, cached)
    return cached


def read_only_get_operations(app: FastAPI) -> frozenset[str]:
    """The app's served read-only GET operation IDs, computed once per app instance."""
    return _policy_index(app).read_only_get_operations


def _resolve_route(request: HTTPConnection, index: _V1PolicyIndex) -> object | None:
    route = request.scope.get("route")
    if route is not None:
        return route
    if request.scope.get("type") != "http":
        return None
    path = request.scope.get("path", "")
    method = request.scope.get("method", "")
    for path_regex, methods, candidate in index.http_routes:
        if (method in methods or (method == "HEAD" and "GET" in methods)) and path_regex.match(path):
            return candidate
    return None


def _operation_id(route: object | None) -> str | None:
    return (route.operation_id or route.unique_id) if isinstance(route, APIRoute) else None


def _is_read(request: HTTPConnection) -> bool:
    return request.scope.get("type") == "http" and request.scope.get("method") in {"GET", "HEAD"}


async def _apply_agent_policy(request: HTTPConnection, route: object | None, index: _V1PolicyIndex, path_group: str) -> None:
    await ensure_agent_access(path_group=path_group)
    if _is_read(request) and _operation_id(route) in index.read_only_get_operations:
        return
    _LOG.info("agent_access=refused path_group=%s", path_group)
    raise agent_operation_refused()


def selfhost_caller_policy(request: HTTPConnection) -> None:
    """Admit only the bound owner through the trusted proxy; see the module docstring."""
    verdict = proxy_verdict(request)
    if verdict is ProxyVerdict.UNAUTHENTICATED:
        _LOG.warning("selfhost_caller=unauthenticated")
        raise HTTPException(status_code=401, detail="unauthenticated", headers=_NO_STORE)
    if "x-api-key" in request.headers or "authorization" in request.headers:
        _LOG.info("selfhost_caller=agent_refused")
        raise HTTPException(status_code=403, detail="agent_access_unavailable", headers=_NO_STORE)
    owner = owner_binding()
    if verdict is not ProxyVerdict.OWNER or owner is None:
        _LOG.warning("selfhost_caller=not_owner")
        raise HTTPException(status_code=403, detail="owner_required", headers=_NO_STORE)
    if (request.scope.get("type") == "websocket" or not _is_read(request)) and request.headers.get("origin") != owner.origin:
        _LOG.info("selfhost_caller=origin_refused")
        raise HTTPException(status_code=403, detail="origin_refused", headers=_NO_STORE)


class SelfhostAuthenticationMiddleware:
    """Apply the self-hosted HTTP policy before the application reads from receive."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and selfhosted():
            path = get_route_path(scope)
            if path == "/api/v1" or path.startswith("/api/v1/"):
                request = HTTPConnection(scope)
                # Let routing return its usual response for unsupported HEAD requests.
                if scope["method"] != "HEAD" or any(
                    "HEAD" in methods and regex.match(path)
                    for regex, methods, _ in _policy_index(request.app).http_routes
                ):
                    try:
                        selfhost_caller_policy(request)
                    except HTTPException as error:
                        response = JSONResponse({"detail": error.detail}, error.status_code, headers=error.headers)
                        await response(scope, receive, send)
                        return
        await self.app(scope, receive, send)


async def agent_caller_policy(request: HTTPConnection) -> None:
    """Treat agent callers on ``/api/v1`` as the owner's switch allows; see the module docstring."""
    if selfhosted():
        selfhost_caller_policy(request)
        return
    index = _policy_index(request.app)
    route = _resolve_route(request, index)
    if _operation_id(route) in ALWAYS_ALLOWED_OPERATIONS:
        return
    if "x-api-key" in request.headers:
        await _apply_agent_policy(request, route, index, "v1-key")
        setattr(request.state, AGENT_CALLER_ATTR, True)
        return

    kind = (await caller_identity(request, allow_stale=True, allow_pass=True)).kind
    if kind in (CallerKind.USER, CallerKind.NO_GATEWAY):
        return
    if kind is CallerKind.UNAVAILABLE:
        _LOG.warning("agent_caller=unverified outcome=refused")
        raise HTTPException(
            status_code=503,
            detail="caller_identity_unavailable",
            headers={**_NO_STORE, "Retry-After": str(retry_after_seconds(request))},
        )
    await _apply_agent_policy(request, route, index, _AGENT_KINDS[kind])
    setattr(request.state, AGENT_CALLER_ATTR, True)
