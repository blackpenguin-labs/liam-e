"""The VAPID public key a browser subscribes to Web Push with (:mod:`api.notifications.push`).

The base64url text of the uncompressed P-256 point (65 bytes) that belongs to
``PUSH_VAPID_PRIVATE_KEY``. It is public: the browser receives it as the application server key.
A key that does not belong to the private key leaves push off.
"""

from env._base import BaseEnv


class Env(BaseEnv):
    push_vapid_public_key: str | None = None


env = Env()
