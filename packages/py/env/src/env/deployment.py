"""Settings for the deployment profile.

``studio`` (the default) is the Mistral Studio deployment and keeps every Studio behaviour.
``selfhosted`` runs liam-e without a Mistral account; for now it only changes the default chat
provider (see :mod:`env.llm`), later self-hosting parts read it as well.
"""

from typing import Literal

from env._base import BaseEnv


class Env(BaseEnv):
    deployment_profile: Literal["studio", "selfhosted"] = "studio"


env = Env()
