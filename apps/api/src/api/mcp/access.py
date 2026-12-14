"""Fail-closed integration boundary for verified external mail read grants.

When ``MCP_STUDIO_OWNER`` is valid, :func:`get_read_access_verifier` returns
:class:`~api.mcp.verifier.StudioMcpReadVerifier`; otherwise it falls back to
:class:`DenyReadAccess` and rejects every request with 401.

In the ``selfhosted`` deployment profile (#255) there is no Studio gateway to sign MCP clients in,
so every agent path (``/api/mcp`` and ``/api/agent-read``) answers 401 before the switch is read,
and the verifier is always ``DenyReadAccess``, whatever ``MCP_STUDIO_OWNER`` says.
"""

from dataclasses import dataclass
import logging
import re
from typing import Literal, Protocol

from db.accessors import agent_access
from env.deployment import env as deployment_env
from fastapi import Depends, HTTPException, Request

_LOG = logging.getLogger(__name__)
PathGroup = Literal["agent-read", "mcp", "v1-key"]


async def ensure_agent_access(*, path_group: PathGroup = "agent-read") -> None:
    """Fail closed unless the owner's outside-access switch is enabled.

    Reads the single-row switch on every call with no process-local cache so a change applies to
    the next request across all instances. In the selfhosted profile every caller gets 401 first.
    """
    if deployment_env.deployment_profile == "selfhosted":
        _LOG.info("agent_access=refused path_group=%s profile=selfhosted", path_group)
        raise HTTPException(status_code=401, detail="unauthorized", headers={"Cache-Control": "no-store"})
    try:
        enabled = await agent_access.is_enabled()
    except Exception as error:
        _LOG.warning("agent_access=unavailable path_group=%s error=%s", path_group, type(error).__name__)
        raise HTTPException(
            status_code=503,
            detail="agent_access_unavailable",
            headers={"Cache-Control": "no-store"},
        ) from None
    if enabled is not True:
        _LOG.info("agent_access=refused path_group=%s", path_group)
        raise HTTPException(
            status_code=403,
            detail="agent_access_disabled",
            headers={"Cache-Control": "no-store"},
        )


@dataclass(frozen=True)
class ReadGrant:
    account_ids: frozenset[str]
    principal: str = "owner"


class ReadAccessVerifier(Protocol):
    async def verify(self, request: Request) -> ReadGrant: ...


class DenyReadAccess:
    async def verify(self, request: Request) -> ReadGrant:
        raise HTTPException(status_code=401, detail="unauthorized")


def get_read_access_verifier() -> ReadAccessVerifier:
    """Return ``StudioMcpReadVerifier`` when ``MCP_STUDIO_OWNER`` is valid, else fail closed."""
    from api.mcp.verifier import StudioMcpReadVerifier, mcp_owner_binding

    if deployment_env.deployment_profile == "selfhosted" or mcp_owner_binding() is None:
        return DenyReadAccess()
    return StudioMcpReadVerifier()


async def require_read_access(
    request: Request, verifier: ReadAccessVerifier = Depends(get_read_access_verifier)
) -> ReadGrant:
    await ensure_agent_access()
    return validate_grant(await verifier.verify(request))


def validate_grant(grant: ReadGrant) -> ReadGrant:
    """Reject malformed or oversized grants rather than returning an unbounded envelope."""
    if (not isinstance(grant, ReadGrant) or not isinstance(grant.account_ids, frozenset)
            or len(grant.account_ids) > 100
            or any(not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", value)
                   for value in grant.account_ids)):
        raise HTTPException(status_code=401, detail="unauthorized")
    return grant


def restrict_accounts(grant: ReadGrant, requested: list[str] | None) -> frozenset[str]:
    """Resolve an optional selection without ever widening the verified grant."""
    validate_grant(grant)
    if requested is None:
        return grant.account_ids
    selected = frozenset(requested)
    if not selected <= grant.account_ids:
        raise HTTPException(status_code=403, detail="insufficient_scope")
    return selected
