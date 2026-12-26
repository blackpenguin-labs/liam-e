"""Lookback for the background mail import. Zero disables it."""

from pydantic import Field

from env._base import BaseEnv


class Env(BaseEnv):
    mail_backfill_days: int = Field(default=365, ge=0, le=36500)


env = Env()
