"""Output token budget for mail insight generation."""

from pydantic import Field

from env._base import BaseEnv


class Env(BaseEnv):
    mail_insight_max_tokens: int = Field(default=800, gt=0)


env = Env()
