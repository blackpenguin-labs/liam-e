"""Total context window shared by the configured chat models, in tokens."""

from pydantic import PositiveInt

from env._base import BaseEnv


class Env(BaseEnv):
    mail_chat_context_tokens: PositiveInt = 32_768


env = Env()
