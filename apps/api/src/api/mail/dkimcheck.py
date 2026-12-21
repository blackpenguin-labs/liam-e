"""DKIM verification for RFC 8058 one-click unsubscribe.

RFC 8058 ties the one-click ``List-Unsubscribe-Post`` to a valid DKIM signature
(RFC 6376) whose signed header list (``h=``) covers both ``List-Unsubscribe`` and
``List-Unsubscribe-Post``, signed by a domain that aligns with the sender's domain.
Verification fails closed: any parse, DNS or crypto error means "not verified", and
nothing about the message (header values, addresses, content) is ever logged.
"""

import logging

import dkim

# Header names a one-click signature must cover; dkimpy lowercases the h= list.
REQUIRED_SIGNED_HEADERS = frozenset((b'list-unsubscribe', b'list-unsubscribe-post'))

# dkimpy logs key material and signing domains on failures; this logger drops everything.
_SILENT_LOGGER = logging.getLogger(__name__ + '.silent')
_SILENT_LOGGER.addHandler(logging.NullHandler())
_SILENT_LOGGER.propagate = False


def _dns_txt(name: bytes, timeout: float = 5) -> bytes | None:
    """Resolve one DKIM key record over DNS. The single place tests stub out."""
    return dkim.get_txt(name, timeout=timeout)


def _normalized_domain(domain: str) -> str:
    try:
        return domain.encode('idna').decode('ascii').lower()
    except (UnicodeError, ValueError):
        return domain.lower()


def aligned(signing_domain: bytes, sender_domain: str) -> bool:
    """Whether the DKIM ``d=`` domain and the sender's domain share one organizational
    domain: equal, or one a dot-boundary subdomain of the other. Without the Public
    Suffix List this stays conservative: a public suffix itself (e.g. ``co.uk``) can
    count as a parent, but no attacker can publish a DKIM key for such a name."""
    signing = _normalized_domain(signing_domain.decode('ascii', errors='replace')) if signing_domain else ''
    sender = _normalized_domain(sender_domain)
    if not signing or not sender or '.' not in signing or '.' not in sender:
        return False
    return signing == sender or signing.endswith('.' + sender) or sender.endswith('.' + signing)


def one_click_verified(raw: bytes, sender_address: str, *, dnsfunc=None) -> bool:
    """Whether ``raw`` carries a valid DKIM signature that covers both List-Unsubscribe
    headers and is signed by a domain aligned with ``sender_address``'s domain.

    Never raises; a malformed message, a missing or wrong key, or any other error
    yields False. ``dnsfunc`` overrides the DNS lookup (tests pass the generated key).
    """
    sender_domain = sender_address.rsplit('@', 1)[1] if '@' in sender_address else ''
    if not sender_domain:
        return False
    dnsfunc = dnsfunc or _dns_txt
    try:
        verifier = dkim.DKIM(raw, logger=_SILENT_LOGGER)
        signature_count = sum(1 for name, _ in verifier.headers if name.lower() == b'dkim-signature')
        for index in range(signature_count):
            try:
                prep = verifier.verify_headerprep(index)
                if not prep:
                    continue
                signature, include_headers, _ = prep
                if not REQUIRED_SIGNED_HEADERS.issubset(include_headers):
                    continue
                if not aligned(signature.get(b'd', b''), sender_domain):
                    continue
                if verifier.verify(idx=index, dnsfunc=dnsfunc):
                    return True
            except Exception:
                continue
    except Exception:
        return False
    return False
