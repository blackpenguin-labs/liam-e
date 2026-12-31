"""Opt in to background classification of indexed mail."""

from env._base import BaseEnv


class Env(BaseEnv):
    mail_classification_enabled: bool = False


env = Env()
