"""Shared account/credential plumbing for the mail feature.

Loads an account's decrypted credential payload, keeps OAuth tokens fresh (persisting refreshed
tokens back, encrypted), and verifies IMAP logins before an account is stored.
"""

from __future__ import annotations

import asyncio
import imaplib
import logging
import time
from typing import Any
from weakref import WeakValueDictionary

logger = logging.getLogger(__name__)

from db.accessors import mail_account as account_access
from db.accessors import mail_credential as credential_access
from db.models.mail_account import MailAccount

from api.mail import crypto, providers, secrets, transport


class AccountConflictError(ValueError):
    """An address is already registered through another connection type."""


class CredentialError(RuntimeError):
    """Raised when an account has no usable stored credential."""


def credential_kind(account: MailAccount) -> str:
    return "oauth2_tokens" if account.auth_type == "oauth2" else "imap_password"


async def upsert_account(
    *, provider: str, auth_type: str, email_address: str
) -> MailAccount:
    """Create or reconnect an account without changing its connection identity."""
    account = await account_access.get_account_by_email(email_address)
    if account is None:
        return await account_access.create_account(
            provider=provider,
            auth_type=auth_type,
            email_address=email_address,
            display_name=email_address,
        )
    if account.provider != provider or account.auth_type != auth_type:
        raise AccountConflictError("Account already uses another connection type")
    account.is_active = True
    return await account_access.touch_account(account)


async def load_credentials(account: MailAccount) -> dict[str, Any]:
    token = await credential_access.load_credential(
        account.id, credential_kind(account)
    )
    if token is None:
        raise CredentialError(
            f"Account {account.email_address} has no stored credential"
        )
    return crypto.decrypt_payload(token)


async def imap_password(credentials: dict[str, Any]) -> str:
    """The IMAP/SMTP password: stored directly, or resolved from a workspace secret by name.

    Only the secret's *name* is ever stored in ``mail_credential``; the value is resolved here on
    each use, so rotating the secret in Mistral Studio needs no reconnect.
    """
    if credentials.get("password"):
        return str(credentials["password"])
    secret_name = credentials.get("password_secret")
    if secret_name:
        return await secrets.resolve_workspace_secret(str(secret_name))
    raise CredentialError(
        "The stored credential has neither 'password' nor 'password_secret'"
    )


_token_gates: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()


def token_gate(account_id: str) -> asyncio.Lock:
    """The lock held while an account's OAuth tokens are refreshed or replaced (in this process)."""
    lock = _token_gates.get(account_id)
    if lock is None:
        lock = asyncio.Lock()
        _token_gates[account_id] = lock
    return lock


async def save_tokens(account: MailAccount, tokens: dict[str, Any]) -> None:
    await credential_access.store_credential(
        account_id=account.id,
        kind="oauth2_tokens",
        encrypted_payload=crypto.encrypt_payload(tokens),
    )


def _usable(tokens: dict[str, Any]) -> bool:
    return bool(tokens.get("access_token")) and time.time() < int(tokens.get("expires_at", 0)) - 60


async def valid_access_token(account: MailAccount, tokens: dict[str, Any]) -> str:
    """A non-expired access token, refreshing (and persisting) it when necessary.

    Refreshes run one at a time per account and start from the stored tokens, not the caller's
    copy: a caller that waited reuses a token another caller (or a reconnect) has just stored.
    ``tokens`` is updated in place, so a caller that keeps its copy does not refresh again.
    """
    if _usable(tokens):
        return tokens["access_token"]
    async with token_gate(account.id):
        current = await load_credentials(account)
        if not _usable(current):
            if not current.get("refresh_token"):
                raise CredentialError(
                    f"Account {account.email_address} has no refresh token; reconnect it via OAuth"
                )
            refreshed = await providers.refresh_access_token(
                account.provider, refresh_token=current["refresh_token"]
            )
            # An omitted scope on refresh means the previous grant still applies.
            if account.provider == providers.GOOGLE and "scope" in current:
                refreshed.setdefault("scope", current["scope"])
            current = refreshed
            await save_tokens(account, current)
    tokens.clear()
    tokens.update(current)
    return current["access_token"]


def login_for_original(connection: imaplib.IMAP4, address: str, password: str) -> None:
    """Ask for new credentials only when the server identifies an authentication failure."""
    try:
        status, details = connection.login(address, password)
    except imaplib.IMAP4.abort:
        raise
    except imaplib.IMAP4.error as error:
        status, details = "NO", error
    except UnicodeError:
        raise CredentialError("IMAP login rejected") from None
    if status == "OK":
        return
    diagnostic = str(details).upper()
    temporary = ("UNAVAILABLE", "SERVERBUG", "TEMPORAR", "TEMPFAIL", "TRY AGAIN", "TRY LATER", "TRYLATER",
                 "OVERQUOTA", "RATE LIMIT", "THROTTL", "TOO MANY", "[LIMIT]")
    invalid = ("[AUTHENTICATIONFAILED]", "INVALID CREDENTIALS", "INVALID PASSWORD",
               "INCORRECT PASSWORD", "AUTHENTICATION FAILED")
    if not any(reason in diagnostic for reason in temporary) and any(reason in diagnostic for reason in invalid):
        raise CredentialError("IMAP login rejected")
    raise imaplib.IMAP4.error("IMAP login unavailable")


def verify_imap_login(
    *, email_address: str, password: str, host: str, port: int, use_ssl: bool = True
) -> None:
    """Blocking login check; raises (imaplib.IMAP4.error) when the credentials are rejected.

    Runs in a worker thread via ``asyncio.to_thread`` — never call it on the event loop.
    """
    connection = transport.open_imap(host, port)
    try:
        connection.login(email_address, password)
    finally:
        try:
            connection.logout()
        except (imaplib.IMAP4.error, OSError):
            logger.debug("IMAP logout after the login check failed")


async def check_imap_login(**kwargs: Any) -> None:
    await transport.check_mail_host(kwargs["host"])
    await asyncio.to_thread(verify_imap_login, **kwargs)
