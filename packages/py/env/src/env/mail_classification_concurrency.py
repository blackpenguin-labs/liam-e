"""Cap concurrent background classification requests in the summary worker."""

from typing import Literal

from env._base import BaseEnv


class Env(BaseEnv):
    mail_classification_concurrency: Literal["1", "2", "4"] = "1"


env = Env()
