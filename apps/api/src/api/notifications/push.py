"""Web Push: send a stored notification to the browsers the owner subscribed (RFC 8030).

**Configuration.** Push needs the VAPID key pair (``PUSH_VAPID_PRIVATE_KEY``,
``PUSH_VAPID_PUBLIC_KEY``), the operator contact ``PUSH_VAPID_SUBJECT`` and
``MAIL_TOKEN_ENCRYPTION_KEY``. :func:`configuration` is ``None`` while one is missing, the public
key does not belong to the private key or the contact has no usable form; the routes then report
the feature as unavailable and nothing is queued or sent. The in-app list does not depend on it.

**What is stored.** A subscription is the browser's endpoint URL, its two keys and the VAPID
public key the browser subscribed with. They are Fernet-encrypted like a mail credential
(:mod:`api.mail.crypto`); the row is found by the SHA-256 of the endpoint.

**Bound to its key.** A push service accepts a message for a subscription only when it is signed
with the key the browser subscribed with (RFC 8292). :func:`subscribe` refuses a browser that used
another key than the configured one and stores that key with the subscription. After the key pair
changes, :func:`bound_to` is false for every earlier row: :func:`enrolled` reports the device as
not subscribed and :func:`send` posts nothing to it, until the device is turned on again.

**Where a message may go.** The endpoint comes from the browser, so it is untrusted:
:func:`check_endpoint` applies :func:`api.mail.netguard.require_public_https` before a
subscription is stored, and every send goes through
:func:`api.mail.netguard.safe_https_post_content`, which checks again, pins the connection to the
checked address and refuses a redirect. Nothing else in this module opens a connection.

**What a message says.** The payload is the entry's kind, how many unread entries of that kind
exist and the in-app target, so the service worker renders a generic sentence. Only a device
whose owner turned on details also gets the current name the entry is about (an account's name),
and only for a single entry. No payload holds mail text, and no log line holds an endpoint, a
key, a name or a payload: logs carry fixed codes, an HTTP status and an exception class.

**Encryption.** ``pywebpush`` encrypts the payload (RFC 8291, ``aes128gcm``) and ``py_vapid``
signs the VAPID token (RFC 8292). Their own HTTP clients are never used.

**Delivery.** A new notification is stored together with one ``mail_job`` of kind ``push``
(:func:`job_kind`, ``db.accessors.notification.create``): both rows are written in one
transaction, so no entry is left without its job. :func:`deliver` runs the job. A subscription the
push service answers with 404 or 410 is removed after that one attempt. A rate limit, a server
error, a connection failure or a message that is not through after :data:`_DEADLINE` seconds is
tried again for that subscription alone, :data:`MAX_TRIES` times in all; every other refusal ends
the attempt and keeps the subscription. All subscriptions of a job are tried at the same time, so
the job itself is bounded by that one deadline. :func:`send` answers every failure of the request
with an outcome and raises none of them: an error that escaped would fail the test route with a
500, or fail the whole job, whose next run would message the devices already reached once more.
The same holds for removing a gone subscription: when the database refuses that, the device still
counts as gone for this message, and its row is removed the next time a message for it is answered
with 404 or 410.
"""

import asyncio
import base64
import binascii
import hashlib
import json
import logging
import time
from dataclasses import dataclass
from datetime import timedelta
from enum import StrEnum
from functools import lru_cache
from typing import Any
from urllib.parse import urlsplit

import httpcore
import httpx
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from db.accessors import notification, push_subscription
from db.models.push_subscription import PushSubscription
from env.mail import env as mail_env
from env.push_vapid_private_key import env as private_key_env
from env.push_vapid_public_key import env as public_key_env
from env.push_vapid_subject import env as subject_env
from py_vapid import Vapid
from pywebpush import WebPusher

from api.mail import crypto, netguard
from api.notifications import count_of, subjects_of, triggers

_LOG = logging.getLogger(__name__)

JOB_KIND = "push"
# One browser profile per device: more than this many would be browsers that never came back.
MAX_SUBSCRIPTIONS = 20
MAX_ENDPOINT = 2048
# A device that is switched off for longer does not need a day-old hint; the in-app list keeps it.
TTL_SECONDS = 24 * 60 * 60
# A VAPID token may live for 24 hours at most (RFC 8292); half of that leaves room for clock skew.
_TOKEN_SECONDS = 12 * 60 * 60
MAX_TRIES = 3
RETRY_AFTER = timedelta(seconds=60)
TEST_KIND = "test"
TEST_TARGET = "/settings/notifications"
_MAX_SUBJECT = 120
_TIMEOUT = 10.0
# The wall-clock limit for one message, name lookup included. The timeout above only bounds each
# single network step, and the lookup has none of its own; a send runs in the serial job worker,
# so without this limit one slow endpoint would hold up mail sync.
_DEADLINE = 15.0
# What a request that did not get through raises. The pinned transport of ``netguard`` talks to
# HTTP Core directly, so its errors arrive as they are, not wrapped in an ``httpx`` error as the
# ``httpx`` transport would wrap them; they share no base class.
_TRANSPORT_ERRORS = (
    httpx.HTTPError, httpx.StreamError, httpx.InvalidURL, OSError,
    httpcore.ConnectionNotAvailable, httpcore.NetworkError, httpcore.ProtocolError, httpcore.ProxyError,
    httpcore.TimeoutException, httpcore.UnsupportedProtocol,
)


class EndpointRefused(ValueError):
    """The push endpoint is not a public HTTPS destination."""


class SubscriptionInvalid(ValueError):
    """The browser's keys are not a P-256 point and a 16-byte secret."""


class KeyChanged(ValueError):
    """The browser subscribed with another key than the configured one."""


class Outcome(StrEnum):
    SENT = "sent"
    GONE = "gone"  # 404 or 410: the subscription was removed
    REFUSED = "refused"  # the endpoint failed the destination checks
    REJECTED = "rejected"  # the push service refused this message
    RETRY = "retry"  # rate limit, server error or no connection


@dataclass(frozen=True)
class PushConfig:
    vapid: Vapid
    public_key: str  # base64url, the browser's application server key
    subject: str


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _b64url_bytes(text: str) -> bytes:
    try:
        return base64.b64decode(text + "=" * (-len(text) % 4), altchars=b"-_", validate=True)
    except (binascii.Error, ValueError) as error:
        raise SubscriptionInvalid("Not base64url") from error


def _public_point(key: ec.EllipticCurvePublicKey) -> str:
    return _b64url(key.public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint))


def new_key_pair() -> tuple[str, str]:
    """A fresh VAPID key pair as ``(PUSH_VAPID_PRIVATE_KEY, PUSH_VAPID_PUBLIC_KEY)``.

    Store the first value as a secret and never in the repository.
    """
    key = ec.generate_private_key(ec.SECP256R1())
    return _b64url(key.private_numbers().private_value.to_bytes(32, "big")), _public_point(key.public_key())


@lru_cache(maxsize=4)
def _load(private_key: str, public_key: str, subject: str) -> PushConfig | None:
    """The checked configuration for these three values; a refusal is logged once per set of values."""
    try:
        try:
            pem = serialization.load_pem_private_key(private_key.encode(), password=None)
        except ValueError:
            # Not PEM: the base64url text of the raw key or of its DER form.
            vapid = Vapid.from_string("".join(private_key.split()))
        else:
            vapid = Vapid(private_key=pem)
        key = vapid.private_key
        if not isinstance(key, ec.EllipticCurvePrivateKey) or not isinstance(key.curve, ec.SECP256R1):
            raise ValueError("Not a P-256 key")
        derived = _public_point(key.public_key())
    except Exception as error:  # noqa: BLE001 — any unreadable key leaves push off; the value is never logged
        _LOG.warning("push=misconfigured reason=private_key cause=%s", type(error).__name__)
        return None
    if derived != public_key.strip().rstrip("="):
        _LOG.warning("push=misconfigured reason=key_mismatch")
        return None
    try:
        vapid.sign({"sub": subject, "aud": "https://push.invalid"})
    except Exception as error:  # noqa: BLE001 — py_vapid refuses a contact that is no mailto: or https: URI
        _LOG.warning("push=misconfigured reason=subject cause=%s", type(error).__name__)
        return None
    return PushConfig(vapid=vapid, public_key=derived, subject=subject)


def configuration() -> PushConfig | None:
    """The VAPID configuration, or ``None`` while push is not set up; see the module docstring."""
    private_key = private_key_env.push_vapid_private_key
    public_key = public_key_env.push_vapid_public_key
    subject = (subject_env.push_vapid_subject or "").strip()
    if not private_key or not public_key or not subject or not mail_env.mail_token_encryption_key:
        return None
    return _load(private_key, public_key, subject)


def endpoint_hash(endpoint: str) -> str:
    return hashlib.sha256(endpoint.encode()).hexdigest()


async def check_endpoint(endpoint: str) -> None:
    """Refuse an endpoint the server must never post to: no ``https``, credentials or a non-public address."""
    if not endpoint or len(endpoint) > MAX_ENDPOINT or "#" in endpoint:
        raise EndpointRefused("Not a push endpoint")
    try:
        await netguard.require_public_https(endpoint)
    except netguard.BlockedAddressError as error:
        raise EndpointRefused("Not a public HTTPS destination") from error


def check_keys(p256dh: str, auth: str) -> None:
    """Refuse browser keys that are not an uncompressed P-256 point and a 16-byte secret (RFC 8291)."""
    point, secret = _b64url_bytes(p256dh), _b64url_bytes(auth)
    if len(point) != 65 or len(secret) != 16:
        raise SubscriptionInvalid("Unexpected key length")
    try:
        ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), point)
    except ValueError as error:
        raise SubscriptionInvalid("Not a P-256 point") from error


def bound_to(config: PushConfig, row: PushSubscription) -> bool:
    """Whether the browser made this subscription with the configured key; see the module docstring."""
    try:
        return crypto.decrypt_payload(row.encrypted_payload).get("key") == config.public_key
    except Exception:  # noqa: BLE001 — a row that cannot be read is bound to no key
        return False


async def enrolled(endpoint: str) -> PushSubscription | None:
    """This browser's stored subscription, while it can be reached with the configured key."""
    config = configuration()
    row = await push_subscription.get(endpoint_hash(endpoint)) if config is not None else None
    return row if config is not None and row is not None and bound_to(config, row) else None


async def subscribe(config: PushConfig, endpoint: str, p256dh: str, auth: str, public_key: str) -> PushSubscription:
    """Check and store one browser's subscription; subscribing again replaces its keys.

    ``public_key`` is the key the browser subscribed with. The subscription is stored only when
    that is the configured key, and with it, so no row claims a key its browser did not use.
    """
    if public_key.strip().rstrip("=") != config.public_key:
        raise KeyChanged("Subscribed with another key")
    check_keys(p256dh, auth)
    await check_endpoint(endpoint)
    sealed = crypto.encrypt_payload({"endpoint": endpoint, "p256dh": p256dh, "auth": auth, "key": config.public_key})
    return await push_subscription.store(endpoint_hash(endpoint), sealed, keep=MAX_SUBSCRIPTIONS)


def _message(kind: str, count: int, target: str, subject: str | None = None, items: int | None = None) -> bytes:
    body: dict[str, Any] = {"v": 1, "kind": kind, "count": count, "target": target, "tag": kind}
    if items is not None:
        # How many mails or tasks the single entry reports: a number, never text.
        body["items"] = items
    if subject:
        body["subject"] = subject[:_MAX_SUBJECT]
    return json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode()


def _topic(kind: str) -> str:
    """A push service keeps one waiting message per topic, so a newer count replaces an older one."""
    return hashlib.sha256(kind.encode()).hexdigest()[:32]


def _request(config: PushConfig, row: PushSubscription, message: bytes, kind: str) -> tuple[str, bytes, dict[str, str]]:
    stored = crypto.decrypt_payload(row.encrypted_payload)
    if stored.get("key") != config.public_key:
        raise KeyChanged("Subscribed with another key")
    endpoint = stored["endpoint"]
    body = WebPusher({"endpoint": endpoint, "keys": {"p256dh": stored["p256dh"], "auth": stored["auth"]}}).encode(message)["body"]
    parts = urlsplit(endpoint)
    token = config.vapid.sign({"sub": config.subject, "aud": f"{parts.scheme}://{parts.netloc}", "exp": int(time.time()) + _TOKEN_SECONDS})
    headers = {
        **token,
        "Content-Encoding": "aes128gcm",
        "Content-Type": "application/octet-stream",
        "TTL": str(TTL_SECONDS),
        "Urgency": "normal",
        "Topic": _topic(kind),
    }
    return endpoint, body, headers


async def send(config: PushConfig, row: PushSubscription, message: bytes, kind: str) -> Outcome:
    """Encrypt ``message`` for one subscription and post it; a gone subscription is removed.

    No failure of the request or of that removal leaves this function as an exception; see the
    module docstring.
    """
    try:
        endpoint, body, headers = _request(config, row, message, kind)
    except KeyChanged:
        # The push service would refuse the signature: the device has to be turned on again.
        _LOG.info("push=skipped reason=other_key")
        return Outcome.REJECTED
    except Exception as error:  # noqa: BLE001 — an unreadable row or key can never be sent; say so without its content
        _LOG.warning("push=unusable cause=%s", type(error).__name__)
        return Outcome.REJECTED
    try:
        async with asyncio.timeout(_DEADLINE):
            status = await netguard.safe_https_post_content(endpoint, content=body, headers=headers, timeout=_TIMEOUT)
    except TimeoutError:
        # The deadline passed, or the operating system gave up on the connection before it did.
        _LOG.info("push=unreachable cause=timeout")
        return Outcome.RETRY
    except netguard.ResolutionFailedError:
        _LOG.info("push=unreachable cause=resolution")
        return Outcome.RETRY
    except netguard.BlockedAddressError:
        _LOG.warning("push=refused")
        return Outcome.REFUSED
    except _TRANSPORT_ERRORS as error:
        _LOG.info("push=unreachable cause=%s", type(error).__name__)
        return Outcome.RETRY
    except Exception as error:  # noqa: BLE001 — nothing may escape (see the docstring); only the class is logged
        _LOG.warning("push=failed cause=%s", type(error).__name__)
        return Outcome.RETRY
    if status in (404, 410):
        try:
            await push_subscription.remove_by_id(row.id)
        except Exception as error:  # noqa: BLE001 — the answer stands; the row goes the next time it is answered so
            _LOG.warning("push=gone status=%d kept cause=%s", status, type(error).__name__)
            return Outcome.GONE
        _LOG.info("push=gone status=%d", status)
        return Outcome.GONE
    if 200 <= status < 300:
        return Outcome.SENT
    if status == 429 or status >= 500:
        _LOG.info("push=unreachable status=%d", status)
        return Outcome.RETRY
    _LOG.warning("push=rejected status=%d", status)
    return Outcome.REJECTED


def job_kind() -> str | None:
    """The job to store with a new notification, or ``None`` while push is not set up."""
    return JOB_KIND if configuration() is not None else None


async def deliver(job: dict[str, Any]) -> dict[str, Any] | None:
    """Run one push job; the payload for its next run when some subscriptions should be tried again.

    An entry that was read or removed in the meantime is not announced any more, and neither is an
    entry of a kind the owner turned off since it was stored: the switch is read at every run, so a
    queued job and a retry both stop there. Turning the kind on again does not bring such an entry
    back: an entry belongs to the activation that stored it, so a job queued before stays silent and
    the count covers only the entries stored since the kind was last turned on.
    """
    config = configuration()
    if config is None:
        return None
    found = await notification.unread_of_kind(job["notification_id"], switches=triggers.SWITCHES)
    if found is None:
        return None
    row, count = found
    rows = await push_subscription.list_all()
    if job.get("remaining") is not None:
        wanted = set(job["remaining"])
        rows = [item for item in rows if item.id in wanted]
    if not rows:
        return None
    # Several unread entries of one kind are one message that leads to the list.
    target = row.target if count == 1 else "/notifications"
    items = count_of(row) if count == 1 else None
    generic = _message(row.kind, count, target, items=items)
    detailed = generic
    if count == 1 and any(item.details for item in rows):
        detailed = _message(row.kind, count, target, (await subjects_of([row]))[row.id], items)
    outcomes = await asyncio.gather(*(send(config, item, detailed if item.details else generic, row.kind) for item in rows))
    again = [item.id for item, outcome in zip(rows, outcomes, strict=True) if outcome is Outcome.RETRY]
    tries = int(job.get("tries", 0)) + 1
    if not again:
        return None
    if tries >= MAX_TRIES:
        _LOG.warning("push=gave_up subscriptions=%d", len(again))
        return None
    return {"notification_id": row.id, "remaining": again, "tries": tries}


async def send_test(endpoint: str) -> Outcome | None:
    """Send the test message to one subscribed browser; ``None`` when it is not subscribed or push is off."""
    config = configuration()
    row = await enrolled(endpoint)
    if config is None or row is None:
        return None
    return await send(config, row, _message(TEST_KIND, 1, TEST_TARGET), TEST_KIND)
