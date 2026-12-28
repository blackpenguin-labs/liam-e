"""Mail host policy and verified TLS transports.

Check hosts on the event loop before dispatching blocking IMAP/SMTP work. The blocking transports
check again where they connect: they resolve the allow-listed host once, accept only public
answers and dial those numeric addresses, never the name. TLS SNI and certificate verification
still use the host name.
"""

import imaplib
import smtplib
import socket
import ssl

from env.mail import env as mail_env

from api.mail import providers
from api.mail.netguard import resolve_public, resolve_public_blocking


class MailHostNotAllowedError(ValueError):
    """The mail server is not in the configured allowlist."""


def allowed_hosts() -> frozenset[str]:
    hosts = {host.lower() for preset in providers.IMAP_PRESETS.values() for host in (preset[0], preset[2])}
    hosts.update(host.strip().lower() for host in mail_env.mail_imap_allowed_hosts.split(",") if host.strip())
    return frozenset(hosts)


async def check_mail_host(host: str) -> None:
    if host.lower() not in allowed_hosts():
        raise MailHostNotAllowedError("Mail host is not allowed")
    await resolve_public(host)


def tls_context() -> ssl.SSLContext:
    return ssl.create_default_context()


def _dial(host: str, port: int, timeout: float | None, source_address=None) -> socket.socket:
    """Connect to a checked numeric address of an allow-listed host, trying each in turn."""
    if host.lower() not in allowed_hosts():
        raise MailHostNotAllowedError("Mail host is not allowed")
    *earlier, last = resolve_public_blocking(host)  # never empty
    for address in earlier:
        try:
            return socket.create_connection((address, port), timeout, source_address)
        except OSError:
            continue
    return socket.create_connection((last, port), timeout, source_address)


class _PinnedIMAP4_SSL(imaplib.IMAP4_SSL):
    def _create_socket(self, timeout):
        return self.ssl_context.wrap_socket(_dial(self.host, self.port, timeout), server_hostname=self.host)


class LiteralTooLargeError(RuntimeError):
    """The server announced an IMAP literal beyond the connection's literal budget."""


class LiteralBudget:
    """Mixin for an ``imaplib`` class: refuse a server-declared literal beyond the budget unread.

    imaplib reads a literal of whatever size the server announces. ``read`` is its hook for
    literals only, and the budget is set before the base class connects, so it also covers the
    greeting and the CAPABILITY answer. Every literal counts against ``literal_budget``; the
    caller may set a new budget before a command. A refused literal is still on the wire: close
    the connection with ``shutdown``, never with ``logout``.
    """

    def __init__(self, *args, literal_budget: int, **kwargs) -> None:
        self.literal_budget = literal_budget
        super().__init__(*args, **kwargs)

    def read(self, size: int) -> bytes:
        if size > self.literal_budget:
            raise LiteralTooLargeError()
        self.literal_budget -= size
        return super().read(size)


class _BudgetedIMAP4_SSL(LiteralBudget, _PinnedIMAP4_SSL):
    pass


class _PinnedSMTP(smtplib.SMTP):
    def _get_socket(self, host, port, timeout):
        # STARTTLS later wraps this socket with the host name (``self._host``).
        return _dial(host, port, timeout, self.source_address)


class _PinnedSMTP_SSL(smtplib.SMTP_SSL):
    def _get_socket(self, host, port, timeout):
        return self.context.wrap_socket(_dial(host, port, timeout, self.source_address), server_hostname=self._host)


def open_imap(host: str, port: int, *, literal_budget: int | None = None) -> imaplib.IMAP4_SSL:
    """Open a verified IMAP connection; with ``literal_budget`` it is bounded from the greeting on."""
    if literal_budget is not None:
        return _BudgetedIMAP4_SSL(host, port, ssl_context=tls_context(), timeout=30, literal_budget=literal_budget)
    return _PinnedIMAP4_SSL(host, port, ssl_context=tls_context(), timeout=30)


def open_smtp(host: str, port: int, *, starttls: bool) -> smtplib.SMTP:
    context = tls_context()
    if not starttls:
        return _PinnedSMTP_SSL(host, port, context=context, timeout=30)
    server = _PinnedSMTP(host, port, timeout=30)
    try:
        server.starttls(context=context)
    except BaseException:
        server.close()
        raise
    return server
