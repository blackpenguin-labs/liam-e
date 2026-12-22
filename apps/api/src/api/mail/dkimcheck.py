"""DKIM verification for RFC 8058 one-click unsubscribe.

RFC 8058 ties the one-click ``List-Unsubscribe-Post`` to a valid DKIM signature
(RFC 6376) whose signed header list (``h=``) covers both ``List-Unsubscribe``
and ``List-Unsubscribe-Post``, signed by a domain whose organizational domain
(Public Suffix List) equals the sender's. The message must carry each of the two
headers exactly once: DKIM signs header instances bottom-up while the mail index
reads the first occurrence, so an ambiguous pair can never authorize a URL.

Verification fails closed: a malformed message, a missing or wrong key, duplicate
headers or a failing signature mean "not verified" (``None``), while an operational
failure while setting up or running the verifier (DNS, the public suffix lookup,
signed-header parsing, crypto or any other backend error) raises
:class:`VerificationError` — the check could not run, which is not a verdict on the
message. Nothing about the message (header values, addresses, content) is ever
logged or put into an exception.
"""

import logging
import re
from dataclasses import dataclass
from email import policy
from email.parser import BytesParser

import dkim
from publicsuffixlist import PublicSuffixList

from api.mail.headers import parse_list_unsubscribe

# Header names a one-click signature must cover; dkimpy lowercases the h= list.
REQUIRED_SIGNED_HEADERS = frozenset((b'list-unsubscribe', b'list-unsubscribe-post'))

# The only List-Unsubscribe-Post value RFC 8058 defines for one-click.
ONE_CLICK_POST_VALUE = 'List-Unsubscribe=One-Click'

# dkimpy logs key material and signing domains on failures; this logger drops everything.
_SILENT_LOGGER = logging.getLogger(__name__ + '.silent')
_SILENT_LOGGER.addHandler(logging.NullHandler())
_SILENT_LOGGER.propagate = False

_PSL = PublicSuffixList()


class VerificationError(Exception):
    """The verification could not run (DNS or crypto backend failure). Not a verdict on the message."""


class _DnsUnavailable(Exception):
    """Internal marker: the DNS lookup itself failed, as opposed to answering "no record"."""


@dataclass(frozen=True)
class OneClickProof:
    """The one-click route of one exact message, taken from its signed headers: only this URL
    may be posted to, with exactly this POST directive as the body."""
    url: str
    post: str


def _dns_txt(name: bytes, timeout: float = 5) -> bytes | None:
    """Resolve one DKIM key record over DNS. The single place tests stub out."""
    return dkim.get_txt(name, timeout=timeout)


def _guarded_lookup(dnsfunc):
    """Wrap a DNS lookup so resolver-level failures raise _DnsUnavailable; a missing record
    (None) stays a definitive answer."""
    def lookup(name, timeout=5):
        try:
            return dnsfunc(name, timeout=timeout)
        except _DnsUnavailable:
            raise
        except Exception as error:
            raise _DnsUnavailable(type(error).__name__) from error
    return lookup


def _normalized_domain(domain: str) -> str:
    try:
        return domain.encode('idna').decode('ascii').lower()
    except (UnicodeError, ValueError):
        return domain.lower()


def organizational_domain(domain: str) -> str | None:
    """The registrable (organizational) domain per the Public Suffix List, or None when the
    name is itself a public suffix (``co.uk``) or has none (a bare TLD). A failing suffix
    lookup is not an answer: it raises :class:`VerificationError`."""
    normalized = _normalized_domain(domain)
    if not normalized:
        return None
    try:
        return _PSL.privatesuffix(normalized)
    except Exception as error:
        raise VerificationError() from error


def aligned(signing_domain: bytes, sender_domain: str) -> bool:
    """Whether the DKIM ``d=`` domain and the sender's domain share one organizational domain,
    so parent, child and sibling subdomains of it all align, while unrelated registrants
    (``other.co.uk`` vs ``shop.co.uk``) and public suffixes themselves do not."""
    signing = signing_domain.decode('ascii', errors='replace') if signing_domain else ''
    signing_org = organizational_domain(signing)
    sender_org = organizational_domain(sender_domain)
    return bool(signing_org and sender_org and signing_org == sender_org)


def _header_block(raw: bytes) -> bytes:
    return re.split(rb'\r?\n\r?\n', raw, maxsplit=1)[0]


def _header_instances(raw: bytes) -> dict[bytes, int]:
    """How often each header name occurs in the raw header block; folded lines are continuations."""
    counts: dict[bytes, int] = {}
    for line in _header_block(raw).split(b'\n'):
        line = line.rstrip(b'\r')
        if not line or line[:1] in (b' ', b'\t'):
            continue
        name, sep, _value = line.partition(b':')
        if sep:
            key = name.strip().lower()
            counts[key] = counts.get(key, 0) + 1
    return counts


def _single_header_value(raw: bytes, name: str) -> str | None:
    """The value of the one instance of header ``name``, unfolded; None if there is not exactly one.
    A parser backend failure is operational and raises :class:`VerificationError`."""
    try:
        parsed = BytesParser(policy=policy.default).parsebytes(_header_block(raw) + b'\r\n\r\n', headersonly=True)
    except Exception as error:
        raise VerificationError() from error
    values = parsed.get_all(name)
    if len(values) != 1:
        return None
    return str(values[0])


def _proof_from_signed_headers(raw: bytes) -> OneClickProof | None:
    """The one-click route carried by the (verified) message: the HTTPS URI of its single
    List-Unsubscribe header plus its single List-Unsubscribe-Post directive."""
    list_unsubscribe = _single_header_value(raw, 'List-Unsubscribe')
    post = _single_header_value(raw, 'List-Unsubscribe-Post')
    if list_unsubscribe is None or post is None:
        return None
    post_value = post.strip()
    if post_value != ONE_CLICK_POST_VALUE:
        return None
    https = next((u for u in parse_list_unsubscribe(list_unsubscribe) if u.lower().startswith('https://')), None)
    if https is None:
        return None
    return OneClickProof(url=https, post=post_value)


def check_one_click(raw: bytes, sender_address: str, *, dnsfunc=None) -> OneClickProof | None:
    """Verify ``raw`` for a one-click unsubscribe route.

    Returns the proof — the signed URL and POST directive — when one valid DKIM signature
    covers both List-Unsubscribe headers (each present exactly once) and its ``d=`` domain
    aligns with ``sender_address``'s organizational domain. Returns None when the message
    definitively has no such signature (malformed input is a negative verdict). Raises
    VerificationError when the check itself could not run (verifier setup, DNS, public-suffix
    lookup, signed-header parsing or crypto backend failure). ``dnsfunc`` overrides the DNS
    lookup (tests pass the generated key). Never logs message content.
    """
    sender_domain = sender_address.rsplit('@', 1)[1] if '@' in sender_address else ''
    if not sender_domain:
        return None
    lookup = _guarded_lookup(dnsfunc or _dns_txt)
    try:
        verifier = dkim.DKIM(raw, logger=_SILENT_LOGGER)
    except dkim.DKIMException:
        return None
    except Exception as error:
        raise VerificationError() from error
    counts = _header_instances(raw)
    if counts.get(b'list-unsubscribe') != 1 or counts.get(b'list-unsubscribe-post') != 1:
        # DKIM selects header instances bottom-up, the mail index reads the first occurrence:
        # a duplicated unsubscribe header can never be bound to one signed URL.
        return None
    signature_count = sum(1 for name, _ in verifier.headers if name.lower() == b'dkim-signature')
    for index in range(signature_count):
        try:
            prep = verifier.verify_headerprep(index)
        except dkim.DKIMException:
            continue
        except Exception as error:
            raise VerificationError() from error
        if not prep:
            continue
        try:
            signature, include_headers, _sigheaders = prep
            if not REQUIRED_SIGNED_HEADERS.issubset(include_headers):
                continue
            if not aligned(signature.get(b'd', b''), sender_domain):
                continue
        except dkim.DKIMException:
            continue
        except VerificationError:
            raise
        except Exception as error:
            raise VerificationError() from error
        try:
            valid = verifier.verify(idx=index, dnsfunc=lookup)
        except (_DnsUnavailable, dkim.NaClNotFoundError) as error:
            raise VerificationError() from error
        except dkim.DKIMException:
            continue
        except Exception as error:
            raise VerificationError() from error
        if not valid:
            continue
        try:
            proof = _proof_from_signed_headers(raw)
        except VerificationError:
            raise
        except Exception as error:
            raise VerificationError() from error
        if proof is not None:
            return proof
    return None
