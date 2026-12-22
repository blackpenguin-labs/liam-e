"""Time allowed for a newsletter sender to process an unsubscribe request."""

from pydantic import Field

from env._base import BaseEnv


class Env(BaseEnv):
    mail_unsubscribe_grace_days: int = Field(default=7, ge=0, le=3650)


env = Env()
