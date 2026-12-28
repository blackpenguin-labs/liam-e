"""Serialize OAuth changes with the outside-access switch, including the registration cap."""

from contextlib import asynccontextmanager
from time import time

from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from db.engine import get_session_maker
from db.models.agent_access import AgentAccess
from db.models.mcp_client import McpClient
from db.models.prompt_template import OWNER_SCOPE

MAX_CLIENTS = 100


class Disabled(Exception):
    pass


class Full(Exception):
    pass


class Registry:
    def __init__(self, session: AsyncSession, revision: int):
        self.session = session
        self.revision = revision

    async def get(self, client_id: str) -> McpClient | None:
        return await self.session.get(McpClient, client_id)

    async def pending(self, digest: str) -> McpClient | None:
        return await self.session.scalar(select(McpClient).where(McpClient.pending_hash == digest))

    async def add(self, client: McpClient) -> None:
        count = await self.session.scalar(select(func.count()).select_from(McpClient))
        if count >= MAX_CLIENTS:
            now = int(time())
            oldest = await self.session.scalar(
                select(McpClient)
                .where(or_(
                    McpClient.binding != client.binding,
                    and_(McpClient.pending_until <= now, McpClient.refresh_until <= now),
                ))
                .order_by(McpClient.registered_at)
                .limit(1)
            )
            if oldest is None:
                raise Full
            await self.session.delete(oldest)
        self.session.add(client)


@asynccontextmanager
async def registry():
    """All writers lock this existing row first. No token can be minted across a disable."""
    async with get_session_maker().begin() as session:
        switch = await session.get(AgentAccess, OWNER_SCOPE, with_for_update=True)
        if not switch or not switch.enabled:
            raise Disabled
        yield Registry(session, switch.revision)


async def active(digest: str, binding: str) -> bool:
    async with get_session_maker()() as session:
        return await session.scalar(select(McpClient.client_id).where(
            McpClient.access_hash == digest, McpClient.binding == binding, McpClient.access_until > int(time()),
        )) is not None


async def connected(binding: str) -> list[McpClient]:
    async with get_session_maker()() as session:
        return list(await session.scalars(select(McpClient).where(
            McpClient.binding == binding, McpClient.refresh_until > int(time()),
        ).order_by(McpClient.connected_name, McpClient.client_id)))


async def revoke(client_id: str) -> None:
    async with get_session_maker().begin() as session:
        await session.get(AgentAccess, OWNER_SCOPE, with_for_update=True)
        client = await session.get(McpClient, client_id)
        if client:
            await session.delete(client)
