"""Credentials for the separate Google Tasks OAuth grant."""

from typing import Annotated

from env import BaseEnv, WorkspaceSecret


class Env(BaseEnv):
    google_tasks_oauth_client_id: Annotated[str | None, WorkspaceSecret()] = None
    google_tasks_oauth_client_secret: Annotated[str | None, WorkspaceSecret()] = None
    google_tasks_token_encryption_key: Annotated[str | None, WorkspaceSecret()] = None


env = Env()
