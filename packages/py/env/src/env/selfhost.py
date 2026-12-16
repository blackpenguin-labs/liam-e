"""Settings for sign-in in the ``selfhosted`` deployment profile (#253).

Without the Studio gateway the app trusts the signed-in user only from a reverse proxy that
authenticates against an OIDC provider (for example Caddy ``forward_auth`` with oauth2-proxy). The
proxy strips client-supplied identity and secret headers, sets the identity header only after a
successful sign-in, and adds the shared secret to every request it forwards. See
:mod:`api.selfhost_auth` for the checks. The ``studio`` profile reads none of these settings.

``SELFHOST_OWNER`` binds the owner as JSON: ``{"subject": "<OIDC subject>", "origin":
"https://<host>"}``. The subject is compared with the identity header; the origin plays the role of
the browser origin in ``AUDIO_STUDIO_OWNER`` (owner-only writes, Google OAuth callbacks, live voice).
A missing or malformed binding refuses access to ``/api/v1`` routes.

``SELFHOST_PROXY_SECRET`` is the shared secret the proxy sends in ``SELFHOST_PROXY_SECRET_HEADER``
(default ``x-liam-proxy-secret``); at least 32 characters, or every request is refused. It is a
secret: set it in ``.env`` or the environment, never in the repository.

``SELFHOST_USER_HEADER`` names the header that carries the OIDC subject (default
``x-auth-request-user``, which oauth2-proxy sets). ``SELFHOST_PROXY_ADDRESSES`` optionally limits
the peers the app accepts requests from, as comma-separated IP addresses or networks; empty accepts
any peer that has the secret.

``SELFHOST_SECRETS_DIR`` (#254) is the directory where IMAP account password references resolve, for
example ``/run/secrets``: the reference ``yahoo-app-password`` reads the file of that name there,
on every use, so a changed file takes effect without reconnecting. Without the file the reference
falls back to the environment variable ``YAHOO_APP_PASSWORD``. See :mod:`api.mail.secrets`.
"""

from typing import Annotated

from env._base import BaseEnv
from env._mistral_secrets import WorkspaceSecret
from env.deployment import env as deployment_env


class Env(BaseEnv):
    selfhost_owner: str | None = None
    selfhost_proxy_secret: Annotated[str | None, WorkspaceSecret()] = None
    selfhost_proxy_secret_header: str = "x-liam-proxy-secret"
    selfhost_user_header: str = "x-auth-request-user"
    selfhost_proxy_addresses: str = ""
    selfhost_secrets_dir: str = ""


# Keep the default fields available to importers in Studio without running any settings sources.
env = Env() if deployment_env.deployment_profile == "selfhosted" else Env.model_construct()
