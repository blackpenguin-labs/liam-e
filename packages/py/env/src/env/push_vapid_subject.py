"""The contact a push service may use for this server, sent as the VAPID ``sub`` claim.

A ``mailto:`` address of the operator, or the ``https://`` address of their site without a path
(RFC 8292). Push services refuse a request without one, so push stays off while it is missing or
has another form.
"""

from env._base import BaseEnv


class Env(BaseEnv):
    push_vapid_subject: str | None = None


env = Env()
