"""Settings for the mail feature: OAuth clients, credential encryption, sync, and the chat agent.

The OAuth client secrets and the credential-encryption key are marked ``WorkspaceSecret``, so on
Mistral Apps they are read from the workspace secrets of the same name; locally they come from the
repo-root ``.env`` (gitignored). Names only are declared in the root ``.env.example`` — defaults
live here, never in two places.
"""

from typing import Annotated

from env._base import BaseEnv
from env._mistral_secrets import WorkspaceSecret


class Env(BaseEnv):
    # OAuth2 app credentials, registered at Google Cloud Console / Azure Entra ID.
    mail_oauth_google_client_id: Annotated[str | None, WorkspaceSecret()] = None
    mail_oauth_google_client_secret: Annotated[str | None, WorkspaceSecret()] = None
    mail_oauth_microsoft_client_id: Annotated[str | None, WorkspaceSecret()] = None
    mail_oauth_microsoft_client_secret: Annotated[str | None, WorkspaceSecret()] = None

    # Public base URL of the deployed app, used to build OAuth redirect URIs. Empty derives it
    # from each request; on Mistral Apps set it to the app's public URL.
    mail_oauth_redirect_base_url: str = ""

    # Fernet key that encrypts mail credentials at rest (api/mail/crypto.py). Generate one with:
    #   bash tools/uv.sh run --no-sync python -c "from api.mail.crypto import new_key; print(new_key())"
    mail_token_encryption_key: Annotated[str | None, WorkspaceSecret()] = None

    # Additional allowed IMAP/SMTP hosts, comma-separated.
    mail_imap_allowed_hosts: str = ""

    # Sync behavior: which folders to index, how many messages per run, and the body cap so one
    # huge mail cannot blow up the index.
    mail_worker_enabled: bool = True
    mail_worker_poll_seconds: float = 2.0
    mail_sync_stale_minutes: int = 10
    mail_sync_interval_minutes: int = 5
    mail_sync_folders: str = "INBOX"
    mail_sync_page_size: int = 100
    mail_sync_max_body_chars: int = 200_000

    # Concise mail insights.
    mail_insight_model: str = "mistral-small-latest"
    mail_insight_batch_limit: int = 50
    mail_insight_days: int = 14

    # Chat agent (tool loop over the synced mail index).
    mail_chat_model: str = "mistral-medium-latest"
    mail_chat_max_tool_rounds: int = 8

    # Attachments on a confirmed send card: one browser upload per file is bounded by these
    # limits and lives only until the card is confirmed or cancelled. The per-file cap stays
    # below Gmail's raw-message limit so a confirmed card can still be dispatched there.
    mail_attachment_max_bytes: int = 10 * 1024 * 1024
    mail_attachment_max_count: int = 10
    mail_attachment_max_total_bytes: int = 20 * 1024 * 1024


env = Env()
