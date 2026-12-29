"""Owner-managed mail account grants for the native MCP read transport (D4)."""

from urllib.parse import urlsplit

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.exc import SQLAlchemyError

from api.errors import quiet_validation_route, refuse
from api.mcp import oauth_grants
from api.owner_access import selfhosted
from api.selfhost_auth import SelfhostOwner, selfhost_binding
from db.accessors import agent_access, mcp_client, mcp_settings
from db.accessors.prompt_template import StaleVersion

router = APIRouter(route_class=quiet_validation_route("mcp_settings_invalid", "Check the account selection."))


class McpSettingsOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    account_ids: list[str]
    version: int


class McpSettingsUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_version: int = Field(ge=1)
    account_ids: list[str] = Field(max_length=mcp_settings.MAX_GRANT_ACCOUNTS)


@router.get("", operation_id="mcp_settings_get")
async def get_mcp_settings() -> McpSettingsOut:
    try:
        return McpSettingsOut.model_validate(await mcp_settings.get())
    except SQLAlchemyError:
        raise refuse(503, "settings_unavailable", "Settings are currently unavailable.") from None


@router.patch("", operation_id="mcp_settings_update")
async def update_mcp_settings(body: McpSettingsUpdate) -> McpSettingsOut:
    try:
        row = await mcp_settings.update(body.expected_version, body.account_ids)
        return McpSettingsOut.model_validate(row)
    except StaleVersion:
        raise refuse(409, "version_conflict", "The MCP account grant changed in the meantime. Reload and review it.") from None
    except mcp_settings.AccountNotAvailable:
        raise refuse(422, "mcp_settings_invalid", "At least one selected account is missing or inactive.") from None
    except SQLAlchemyError:
        raise refuse(503, "settings_unavailable", "Settings are currently unavailable.") from None


class McpClientOut(BaseModel):
    client_id: str
    name: str
    redirect_host: str


class RevokeClient(BaseModel):
    model_config = ConfigDict(extra="forbid")
    client_id: str = Field(min_length=1, max_length=2048)


def _owner(response: Response) -> SelfhostOwner:
    response.headers["Cache-Control"] = "no-store"
    owner = selfhost_binding() if selfhosted() else None
    if not owner:
        raise HTTPException(404, "not_found")
    return owner


@router.get("/clients", operation_id="mcp_clients_list")
async def list_clients(response: Response) -> list[McpClientOut]:
    owner = _owner(response)
    switch = await agent_access.state()
    if not switch.enabled:
        return []
    rows = await mcp_client.connected(oauth_grants.binding(owner, switch.revision))
    return [McpClientOut(client_id=row.client_id, name=row.connected_name, redirect_host=row.redirect_host) for row in rows]


@router.post("/revoke", operation_id="mcp_client_revoke")
async def revoke_client(body: RevokeClient, response: Response) -> bool:
    _owner(response)
    await mcp_client.revoke(body.client_id)
    return True


@router.get("/consent", operation_id="mcp_consent_get")
async def consent(request_id: str, request: Request, response: Response) -> McpClientOut:
    owner = _owner(response)
    if request.headers.getlist("origin") not in ([], [owner.origin]):
        raise HTTPException(403, "origin_refused")
    try:
        async with mcp_client.registry() as registry:
            client = await oauth_grants.pending(registry, owner, request_id)
            return McpClientOut(client_id=client.client_id, name=client.name, redirect_host=urlsplit(client.redirect_uri).netloc)
    except (ValueError, mcp_client.Disabled):
        raise HTTPException(404, "not_found") from None
