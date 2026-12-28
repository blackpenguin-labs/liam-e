"""Public registration and credential rotation share the switch row lock."""

import asyncio
import os
import secrets
from time import time

import pytest

from api.mcp.oauth_grants import digest, issue
from db.accessors import agent_access, mcp_client
from db.models.mcp_client import McpClient

pytestmark = pytest.mark.skipif(not os.getenv("RUN_PG_CONTRACT"), reason="RUN_PG_CONTRACT is not set")


def test_parallel_registration_and_refresh_replay(pg_db, monkeypatch):
    monkeypatch.setattr(mcp_client, "MAX_CLIENTS", 1)
    credential = secrets.token_urlsafe(32)

    async def register():
        async with mcp_client.registry() as registry:
            client = McpClient(
                client_id=secrets.token_urlsafe(24), name="CLI", redirect_uris=[], registered_at=int(time()),
                binding="test-only", refresh_hash=digest(credential), refresh_until=int(time()) + 600,
            )
            await registry.add(client)
            return client

    async def rotate(client_id):
        async with mcp_client.registry() as registry:
            client = await registry.get(client_id)
            return issue(client, {"grant_type": "refresh_token", "refresh_token": credential})

    async def run():
        with pytest.raises(mcp_client.Disabled):
            await register()
        await agent_access.enable(1)
        results = await asyncio.gather(register(), register(), return_exceptions=True)
        assert sum(isinstance(result, mcp_client.Full) for result in results) == 1
        client, = await mcp_client.connected("test-only")
        rotations = await asyncio.gather(rotate(client.client_id), rotate(client.client_id))
        assert rotations.count(None) == 1
        issued = next(token for token in rotations if token)
        assert not await mcp_client.active(digest(issued.access_token), "test-only")
        assert await mcp_client.connected("test-only") == []
        await agent_access.disable()
        with pytest.raises(mcp_client.Disabled):
            await rotate(client.client_id)

    asyncio.run(run())
