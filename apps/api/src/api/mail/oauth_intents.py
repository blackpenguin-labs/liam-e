"""One-time mail OAuth sign-ins with PKCE.

Each authorization stores a random, single-use intent server-side: the SHA-256 of its ``state``,
the provider, the redirect URI, an optional reconnect account and the encrypted PKCE verifier.
The callback consumes the intent atomically before any token exchange, so a state works once,
only for its provider and only within ``TTL``. The provider receives the S256 challenge and the
exchange sends the verifier.

The intent is not bound to the initiating browser: no cookie has been observed crossing the
Studio gateway (see docs/agents/agent-read-facade.md), so that binding awaits a live check.
"""

import base64
import hashlib
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from db.accessors import mail_oauth_intent as intent_access
from db.models.mail_oauth_intent import MailOAuthIntent

from api.mail import crypto, providers

TTL = timedelta(minutes=10)
# Open sign-ins kept at once; starting another drops the oldest.
MAX_OPEN = 20
_MAX_STATE = 128


class IntentRejected(ValueError):
    """The state names no open sign-in for this provider."""


@dataclass(frozen=True)
class Intent:
    redirect_uri: str
    account_id: str | None
    code_verifier: str


def _digest(state: str) -> str:
    return hashlib.sha256(state.encode()).hexdigest()


def code_challenge(verifier: str) -> str:
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")


async def start(provider: str, *, redirect_uri: str, account_id: str | None) -> tuple[str, str]:
    """Store a new intent and return the provider URL and its state.

    Raises ``crypto.TokenEncryptionNotConfiguredError`` (or ``ValueError`` for a malformed key)
    before anything is stored when the verifier cannot be encrypted.
    """
    state = secrets.token_urlsafe(32)
    verifier = secrets.token_urlsafe(48)
    encrypted = crypto.encrypt_payload({"code_verifier": verifier})
    now = datetime.now(UTC)
    await intent_access.add(MailOAuthIntent(
        state_digest=_digest(state), provider=provider, redirect_uri=redirect_uri,
        account_id=account_id, encrypted_verifier=encrypted, expires_at=now + TTL,
    ), now=now, keep=MAX_OPEN)
    url = providers.authorization_url(provider, redirect_uri=redirect_uri, state=state,
                                      code_challenge=code_challenge(verifier))
    return url, state


async def consume(provider: str, state: str | None) -> Intent:
    """Use up the intent named by ``state``; raises ``IntentRejected`` unless it is open for ``provider``."""
    if not state or len(state) > _MAX_STATE:
        raise IntentRejected()
    row = await intent_access.consume(_digest(state))
    if row is None or row.provider != provider or row.expires_at <= datetime.now(UTC):
        raise IntentRejected()
    try:
        verifier = crypto.decrypt_payload(row.encrypted_verifier)["code_verifier"]
    except (crypto.TokenEncryptionNotConfiguredError, ValueError, KeyError, TypeError):
        raise IntentRejected() from None
    return Intent(redirect_uri=row.redirect_uri, account_id=row.account_id, code_verifier=str(verifier))
