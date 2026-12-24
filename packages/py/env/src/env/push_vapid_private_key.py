"""The VAPID private key that signs Web Push requests (:mod:`api.notifications.push`).

A P-256 private key, either as PEM (the file ``openssl ecparam -name prime256v1 -genkey -noout``
writes) or as the base64url text of the raw 32-byte key or of its DER form. It is a secret: a
workspace secret of the same name in Studio, the file named by ``PUSH_VAPID_PRIVATE_KEY_FILE`` in
the self-hosted stack, or the local ``.env``. Without it, or without ``PUSH_VAPID_PUBLIC_KEY`` and
``PUSH_VAPID_SUBJECT``, push stays off and the in-app notification list works unchanged.
"""

from typing import Annotated

from env._base import BaseEnv
from env._mistral_secrets import WorkspaceSecret


class Env(BaseEnv):
    push_vapid_private_key: Annotated[str | None, WorkspaceSecret()] = None


env = Env()
