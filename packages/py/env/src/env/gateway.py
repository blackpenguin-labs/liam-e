"""What the Apps gateway in front of this module tells it at runtime.

Only the gateway sets these, so an app with no value here has no gateway in front of it. Each
setting has two names that carry the same value, and the gateway sends whichever the deployment is
on. The leading double underscore marks a variable the platform injects at runtime, so it is owned
by no capability and never appears in the generated `.env`.

- `apps_proxy_url`: where the Mistral API is reachable through the gateway.
- `apps_module_host`: the `Host` header value (`host[:port]`) the gateway sends to this module.
  The gateway proxies every request to the module's upstream address, sets `Host` to that
  upstream host and passes the public host only in `X-Forwarded-Host`, so the public host never
  arrives as `Host`. The Mistral CLI's dev gateway sets it to `localhost:<module port>`.
"""

from pydantic import AliasChoices, Field

from env._base import BaseEnv


class Env(BaseEnv):
    apps_proxy_url: str | None = Field(
        default=None,
        validation_alias=AliasChoices("__APPS_PROXY_URL", "__SPACES_PROXY_URL"),
    )
    apps_module_host: str | None = Field(
        default=None,
        validation_alias=AliasChoices("__APPS_MODULE_HOST", "__SPACES_MODULE_HOST"),
    )


env = Env()
