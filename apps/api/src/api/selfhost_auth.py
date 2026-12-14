"""Who the signed-in user is in the ``selfhosted`` profile: a trusted OIDC proxy says so (#253).

There is no Studio gateway and no Users API. A reverse proxy (for example Caddy ``forward_auth``
with oauth2-proxy as the OIDC client of a separately run provider) authenticates the browser, strips
every client-supplied identity and secret header, sets the identity header only after a successful
sign-in, and adds a shared secret to every request it forwards. Settings: :mod:`env.selfhost`.

:func:`proxy_verdict` accepts a request only when all of these hold:

- the request comes from an allowed peer, when ``SELFHOST_PROXY_ADDRESSES`` is set;
- it carries the shared secret header exactly once, equal to ``SELFHOST_PROXY_SECRET`` (constant-
  time comparison) and the configured secret is at least :data:`MIN_SECRET_LENGTH` characters;
- it carries the identity header exactly once, non-empty, at most :data:`MAX_SUBJECT_LENGTH`
  characters;
- that subject equals the subject in ``SELFHOST_OWNER``.

A failure of one of the first three is :attr:`ProxyVerdict.UNAUTHENTICATED` (the request did not
come through the proxy, or the proxy is misconfigured); a valid proxied request from another user,
or any request while the binding is missing or malformed, is :attr:`ProxyVerdict.NOT_OWNER`.
Everything fails closed. Nothing here logs or returns a header value, the secret or the subject.
"""

from __future__ import annotations

from enum import StrEnum
import hmac
import ipaddress
import re

from env.selfhost import env
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from starlette.requests import HTTPConnection

MIN_SECRET_LENGTH = 32
MAX_SUBJECT_LENGTH = 255
_MAX_BINDING_BYTES = 1024
# Visible ASCII only: an OIDC subject is a string, but a header value with control characters or
# spaces is a sign of a broken or forged proxy hop.
_SUBJECT_SHAPE = re.compile(r"[\x21-\x7e]{1,%d}" % MAX_SUBJECT_LENGTH)
_HEADER_NAME = re.compile(r"[a-z0-9-]{1,64}")
# https for any host; plain http only for loopback, for a local trial behind a local proxy.
_ORIGIN = r"^(?:https://[a-zA-Z0-9.-]+|http://(?:localhost|127\.0\.0\.1|\[::1\]))(?::[0-9]+)?$"


class ProxyVerdict(StrEnum):
    OWNER = "owner"
    NOT_OWNER = "not_owner"
    UNAUTHENTICATED = "unauthenticated"


class SelfhostOwner(BaseModel):
    model_config = ConfigDict(extra="forbid")

    subject: str = Field(pattern=f"^{_SUBJECT_SHAPE.pattern}$")
    origin: str = Field(pattern=_ORIGIN)


def selfhost_binding() -> SelfhostOwner | None:
    """The configured ``SELFHOST_OWNER``, or ``None`` when it is missing or malformed."""
    configured = env.selfhost_owner
    if not configured or len(configured) > _MAX_BINDING_BYTES:
        return None
    try:
        return SelfhostOwner.model_validate_json(configured)
    except ValidationError:
        return None


def _single(connection: HTTPConnection, name: str) -> str | None:
    """The header's only value, or ``None`` when it is absent, repeated or the name is invalid."""
    name = name.strip().lower()
    if not _HEADER_NAME.fullmatch(name):
        return None
    values = connection.headers.getlist(name)
    return values[0] if len(values) == 1 else None


def _allowed_peer(connection: HTTPConnection) -> bool:
    configured = [part.strip() for part in env.selfhost_proxy_addresses.split(",") if part.strip()]
    if not configured:
        return True
    client = connection.client
    if client is None:
        return False
    try:
        peer = ipaddress.ip_address(client.host)
        return any(peer in ipaddress.ip_network(entry, strict=False) for entry in configured)
    except ValueError:
        return False


def _secret_matches(connection: HTTPConnection) -> bool:
    expected = env.selfhost_proxy_secret or ""
    if len(expected) < MIN_SECRET_LENGTH:
        return False
    presented = _single(connection, env.selfhost_proxy_secret_header)
    if presented is None:
        return False
    return hmac.compare_digest(presented.encode(), expected.encode())


def proxy_verdict(connection: HTTPConnection) -> ProxyVerdict:
    """Whether ``connection`` is the bound owner, signed in through the trusted proxy."""
    if not _allowed_peer(connection) or not _secret_matches(connection):
        return ProxyVerdict.UNAUTHENTICATED
    subject = _single(connection, env.selfhost_user_header)
    if subject is None or not _SUBJECT_SHAPE.fullmatch(subject):
        return ProxyVerdict.UNAUTHENTICATED
    owner = selfhost_binding()
    if owner is None:
        return ProxyVerdict.NOT_OWNER
    return ProxyVerdict.OWNER if hmac.compare_digest(subject.encode(), owner.subject.encode()) else ProxyVerdict.NOT_OWNER
