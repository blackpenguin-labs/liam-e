"""One self-hosted public OAuth client, pending consent and current token family."""

from sqlalchemy import JSON, Column
from sqlmodel import Field, SQLModel


class McpClient(SQLModel, table=True):
    __tablename__ = "mcp_client"

    client_id: str = Field(primary_key=True)
    name: str
    redirect_uris: list[str] = Field(sa_column=Column(JSON, nullable=False))
    registered_at: int
    # Binding includes the owner, audience and outside-access revision.
    binding: str
    pending_hash: str | None = Field(default=None, unique=True)
    pending_until: int = 0
    redirect_uri: str = ""
    challenge: str = ""
    state: str | None = None
    code_hash: str | None = None
    access_hash: str | None = Field(default=None, unique=True)
    access_until: int = 0
    refresh_hash: str | None = None
    refresh_until: int = 0
    spent: list[str] = Field(default_factory=list, sa_column=Column(JSON, nullable=False))
    connected_name: str = ""
    redirect_host: str = ""
