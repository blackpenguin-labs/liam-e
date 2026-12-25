"""Web Push: the browser-only routes, the checks on the untrusted endpoint, what a message holds,
delivery through the job queue and the agent boundary.

The push service is a fake in this file: it stands in for ``netguard.safe_https_post_content``,
the one function the sender posts through, records what it was sent and answers with a status of
the test's choice. The destination checks themselves are tested in ``test_mail_netguard.py``;
here a test only proves that they are applied and that their refusal is honoured, by replacing
them. Every key in this file is generated at runtime.
"""

import asyncio
import base64
import json
import logging
import os
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import http_ece
import httpcore
import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from db.accessors import agent_access, mail_job, notification, push_subscription
from db.models.mail_account import MailAccount
from db.models.notification_settings import NotificationSettings
from env.mail import env as mail_env
from env.push_vapid_private_key import env as private_key_env
from env.push_vapid_public_key import env as public_key_env
from env.push_vapid_subject import env as subject_env
from fastapi.testclient import TestClient
from py_vapid import Vapid

from api import notifications
from api.mail import crypto, jobs, netguard
from api.notifications import push
from conftest import build_app

BASE = "/api/v1/notifications/push"
ENDPOINT = "https://push.example/send/device-one"
OTHER_ENDPOINT = "https://push.example/send/device-two"
SUBJECT = "mailto:admin@example.org"
ACCOUNT_NAME = "Work account"
ACCOUNT_ADDRESS = "me@example.org"
# The real guarded POST, for the tests that put it back in place of the ``service`` fake.
GUARDED_POST = netguard.safe_https_post_content


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def unb64url(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


class Browser:
    """One browser's push subscription: its key pair, its secret and what it can decrypt."""

    # The application server key a browser subscribes with; the ``vapid`` fixture sets the configured one.
    public_key = "not-set-up"

    def __init__(self, endpoint: str):
        self.endpoint = endpoint
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.auth = os.urandom(16)
        self.p256dh = b64url(self.key.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint))

    @property
    def subscription(self) -> dict:
        return {"endpoint": self.endpoint, "keys": {"p256dh": self.p256dh, "auth": b64url(self.auth)}, "public_key": self.public_key}

    def read(self, body: bytes) -> dict:
        return json.loads(http_ece.decrypt(body, private_key=self.key, auth_secret=self.auth, version="aes128gcm"))


class PushService:
    """The fake push endpoint behind the sender's one outbound function."""

    def __init__(self):
        self.requests: list[SimpleNamespace] = []
        self.answers: dict[str, list[int | Exception]] = {}
        self.checked: list[str] = []
        self.refuse_endpoint = False

    def answer(self, endpoint: str, *answers: int | Exception) -> None:
        self.answers[endpoint] = list(answers)

    async def post(self, url, *, content, headers, timeout, **options):
        # The sender never asks for redirects to be followed.
        assert options.get("max_redirects", 0) == 0 and "transport" not in options
        self.requests.append(SimpleNamespace(url=url, content=content, headers=dict(headers)))
        queued = self.answers.get(url) or [201]
        answer = queued.pop(0) if len(queued) > 1 else queued[0]
        if isinstance(answer, Exception):
            raise answer
        return answer

    async def check(self, url):
        self.checked.append(str(url))
        if self.refuse_endpoint:
            raise netguard.BlockedAddressError("Destination is not public")
        return httpx.URL(url), ["checked"]

    def sent_to(self, endpoint: str) -> list[SimpleNamespace]:
        return [request for request in self.requests if request.url == endpoint]


@pytest.fixture
def service(monkeypatch) -> PushService:
    fake = PushService()
    monkeypatch.setattr(netguard, "safe_https_post_content", fake.post)
    monkeypatch.setattr(netguard, "require_public_https", fake.check)
    return fake


@pytest.fixture
def vapid(monkeypatch) -> SimpleNamespace:
    """Push set up with a key pair and a credential key made for this test."""
    private_key, public_key = push.new_key_pair()
    monkeypatch.setattr(private_key_env, "push_vapid_private_key", private_key)
    monkeypatch.setattr(public_key_env, "push_vapid_public_key", public_key)
    monkeypatch.setattr(subject_env, "push_vapid_subject", SUBJECT)
    monkeypatch.setattr(mail_env, "mail_token_encryption_key", crypto.new_key())
    monkeypatch.setattr(Browser, "public_key", public_key)
    push._load.cache_clear()
    yield SimpleNamespace(private_key=private_key, public_key=public_key)
    push._load.cache_clear()


@pytest.fixture
def client() -> TestClient:
    return TestClient(build_app())


def subscribe(client: TestClient, browser: Browser) -> None:
    response = client.post(f"{BASE}/subscribe", json=browser.subscription)
    assert response.status_code == 200, response.text
    assert response.json() == {"subscribed": True, "details": False}


def code(response) -> str:
    return response.json()["detail"]["code"]


async def store_expiry(store, key="account_auth_expired:acct-1:0") -> None:
    store.accounts["acct-1"] = MailAccount(id="acct-1", provider="imap", auth_type="imap_password", email_address=ACCOUNT_ADDRESS, display_name=ACCOUNT_NAME)
    assert await notifications.notify("account_auth_expired", {"account_id": "acct-1"}, "/accounts", key) is True


def push_jobs(store) -> list:
    return [job for job in store.jobs.values() if job.kind == "push"]


# --- configuration ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_without_keys_the_feature_is_reported_as_unavailable_and_nothing_is_queued(client, fake_store, service):
    assert client.get(BASE).json() == {"available": False, "public_key": None}
    browser = Browser(ENDPOINT)
    for path, body in (("subscribe", browser.subscription), ("test", {"endpoint": ENDPOINT})):
        response = client.post(f"{BASE}/{path}", json=body)
        assert (response.status_code, code(response)) == (409, "push_unavailable")

    await store_expiry(fake_store)

    # The in-app list works unchanged; nothing was stored, queued or sent for push.
    assert len(fake_store.notifications) == 1 and client.get("/api/v1/notifications").json()["unread_count"] == 1
    assert fake_store.push_subscriptions == {} and push_jobs(fake_store) == [] and service.requests == []


def test_with_keys_the_browser_gets_the_public_key_and_never_the_private_one(client, vapid):
    response = client.get(BASE)

    assert response.json() == {"available": True, "public_key": vapid.public_key}
    assert response.headers["cache-control"] == "no-store"
    assert vapid.private_key not in response.text


def test_a_pem_private_key_is_accepted(vapid, monkeypatch):
    key = ec.generate_private_key(ec.SECP256R1())
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL, serialization.NoEncryption()).decode()
    public_key = b64url(key.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint))
    monkeypatch.setattr(private_key_env, "push_vapid_private_key", pem)
    monkeypatch.setattr(public_key_env, "push_vapid_public_key", public_key)

    assert push.configuration().public_key == public_key


@pytest.mark.parametrize("broken", ["public_key", "private_key", "subject", "encryption_key"])
def test_an_unusable_configuration_leaves_push_off_and_logs_no_value(client, vapid, monkeypatch, caplog, broken):
    other_private, other_public = push.new_key_pair()
    if broken == "public_key":
        monkeypatch.setattr(public_key_env, "push_vapid_public_key", other_public)
    elif broken == "private_key":
        monkeypatch.setattr(private_key_env, "push_vapid_private_key", "not-a-key")
    elif broken == "subject":
        monkeypatch.setattr(subject_env, "push_vapid_subject", "nobody")
    else:
        monkeypatch.setattr(mail_env, "mail_token_encryption_key", None)

    with caplog.at_level(logging.DEBUG):
        assert client.get(BASE).json() == {"available": False, "public_key": None}

    for value in (vapid.private_key, vapid.public_key, other_private, other_public, "not-a-key", "nobody"):
        assert value not in caplog.text


# --- subscribing and the untrusted endpoint --------------------------------------------------


def test_a_subscription_is_stored_encrypted_and_found_by_its_hash(client, fake_store, service, vapid):
    browser = Browser(ENDPOINT)
    subscribe(client, browser)

    [row] = fake_store.push_subscriptions.values()
    assert row.endpoint_hash == push.endpoint_hash(ENDPOINT) and ENDPOINT not in row.endpoint_hash
    for plain in (ENDPOINT, "push.example", browser.p256dh, b64url(browser.auth)):
        assert plain not in row.encrypted_payload
    assert crypto.decrypt_payload(row.encrypted_payload) == {"endpoint": ENDPOINT, "p256dh": browser.p256dh, "auth": b64url(browser.auth), "key": vapid.public_key}
    # The destination check ran on exactly this endpoint before anything was stored.
    assert service.checked == [ENDPOINT]
    assert client.post(f"{BASE}/check", json={"endpoint": ENDPOINT}).json() == {"subscribed": True, "details": False}
    assert client.post(f"{BASE}/check", json={"endpoint": OTHER_ENDPOINT}).json() == {"subscribed": False, "details": False}


def test_subscribing_again_replaces_the_keys_and_keeps_the_lock_screen_choice(client, fake_store, service, vapid):
    subscribe(client, Browser(ENDPOINT))
    assert client.post(f"{BASE}/details", json={"endpoint": ENDPOINT, "details": True}).json() == {"subscribed": True, "details": True}
    renewed = Browser(ENDPOINT)

    assert client.post(f"{BASE}/subscribe", json=renewed.subscription).json() == {"subscribed": True, "details": True}

    [row] = fake_store.push_subscriptions.values()
    assert crypto.decrypt_payload(row.encrypted_payload)["p256dh"] == renewed.p256dh


def test_an_endpoint_the_destination_check_refuses_is_not_stored(client, fake_store, service, vapid):
    """A private address or a name that resolves to one: the check's refusal is honoured."""
    service.refuse_endpoint = True

    response = client.post(f"{BASE}/subscribe", json=Browser(ENDPOINT).subscription)

    assert (response.status_code, code(response)) == (422, "push_endpoint_refused")
    assert service.checked == [ENDPOINT] and fake_store.push_subscriptions == {}
    assert ENDPOINT not in response.text


def test_an_http_endpoint_is_refused_by_the_real_destination_check(client, fake_store, vapid):
    """No replacement here: ``netguard.require_public_https`` refuses the scheme before any lookup."""
    response = client.post(f"{BASE}/subscribe", json=Browser("http://push.example/send/device-one").subscription)

    assert (response.status_code, code(response)) == (422, "push_endpoint_refused")
    assert fake_store.push_subscriptions == {}


@pytest.mark.parametrize("endpoint", [ENDPOINT + "#fragment", "https://push.example/" + "x" * push.MAX_ENDPOINT])
def test_an_endpoint_that_is_no_plain_url_is_refused_before_any_lookup(client, fake_store, service, vapid, endpoint):
    response = client.post(f"{BASE}/subscribe", json=Browser(endpoint).subscription)

    assert response.status_code == 422 and code(response) in ("push_endpoint_refused", "push_invalid")
    assert service.checked == [] and fake_store.push_subscriptions == {}


@pytest.mark.parametrize("change", [
    {"p256dh": "AAAA"},
    {"p256dh": b64url(b"\x04" + b"\x01" * 64)},  # the right length, but no point on the curve
    {"auth": b64url(b"short")},
    {"auth": "not base64url!"},
])
def test_keys_that_are_no_p256_point_and_16_byte_secret_are_refused_without_an_echo(client, fake_store, service, vapid, change):
    body = Browser(ENDPOINT).subscription
    body["keys"].update(change)

    response = client.post(f"{BASE}/subscribe", json=body)

    assert (response.status_code, code(response)) == (422, "push_invalid")
    assert fake_store.push_subscriptions == {} and service.checked == []
    assert ENDPOINT not in response.text and next(iter(change.values())) not in response.text


def test_a_malformed_body_is_refused_without_repeating_it(client, fake_store, service, vapid):
    response = client.post(f"{BASE}/subscribe", json={"endpoint": ENDPOINT, "keys": {"p256dh": 7}, "extra": "value"})

    assert (response.status_code, code(response)) == (422, "push_invalid")
    assert ENDPOINT not in response.text and "extra" not in response.text


def test_only_the_newest_subscriptions_are_kept(client, fake_store, service, vapid, monkeypatch):
    monkeypatch.setattr(push, "MAX_SUBSCRIPTIONS", 2)
    for name in ("a", "b", "c"):
        subscribe(client, Browser(f"https://push.example/send/{name}"))

    assert set(fake_store.push_subscriptions) == {push.endpoint_hash(f"https://push.example/send/{name}") for name in ("b", "c")}


# --- a subscription belongs to the key it was made with ----------------------------------------


def rotate_keys(monkeypatch) -> str:
    private_key, public_key = push.new_key_pair()
    monkeypatch.setattr(private_key_env, "push_vapid_private_key", private_key)
    monkeypatch.setattr(public_key_env, "push_vapid_public_key", public_key)
    return public_key


def test_a_browser_that_subscribed_with_another_key_is_not_stored(client, fake_store, service, vapid):
    """The page read the key, the key pair changed, then the browser's subscription arrived."""
    _, earlier_key = push.new_key_pair()
    body = {**Browser(ENDPOINT).subscription, "public_key": earlier_key}

    response = client.post(f"{BASE}/subscribe", json=body)

    assert (response.status_code, code(response)) == (409, "push_key_changed")
    assert fake_store.push_subscriptions == {} and service.checked == []
    assert earlier_key not in response.text and ENDPOINT not in response.text


def test_a_subscription_without_the_key_it_was_made_with_is_refused(client, fake_store, service, vapid):
    body = Browser(ENDPOINT).subscription
    del body["public_key"]

    response = client.post(f"{BASE}/subscribe", json=body)

    assert (response.status_code, code(response)) == (422, "push_invalid")
    assert fake_store.push_subscriptions == {}


@pytest.mark.anyio
async def test_after_a_key_change_a_stored_device_is_off_until_it_is_turned_on_again(client, fake_store, service, vapid, monkeypatch, caplog):
    subscribe(client, Browser(ENDPOINT))
    assert client.post(f"{BASE}/details", json={"endpoint": ENDPOINT, "details": True}).status_code == 200

    new_key = rotate_keys(monkeypatch)

    # The row is still there, but it is bound to the earlier key: the device reads as off.
    assert len(fake_store.push_subscriptions) == 1
    assert client.post(f"{BASE}/check", json={"endpoint": ENDPOINT}).json() == {"subscribed": False, "details": False}
    for path, body in (("test", {"endpoint": ENDPOINT}), ("details", {"endpoint": ENDPOINT, "details": False})):
        response = client.post(f"{BASE}/{path}", json=body)
        assert (response.status_code, code(response)) == (404, "push_not_subscribed")
    # Nothing is posted to it: the push service would refuse the new key's signature.
    with caplog.at_level(logging.INFO):
        await store_expiry(fake_store)
        assert await jobs.run_once() is True
    assert service.requests == [] and push_jobs(fake_store)[0].status == "done"
    assert "push=skipped reason=other_key" in caplog.text and new_key not in caplog.text

    # Turning the device on again binds it to the new key.
    renewed = Browser(ENDPOINT)
    assert client.post(f"{BASE}/subscribe", json={**renewed.subscription, "public_key": new_key}).status_code == 200
    assert client.post(f"{BASE}/check", json={"endpoint": ENDPOINT}).json() == {"subscribed": True, "details": True}
    assert client.post(f"{BASE}/test", json={"endpoint": ENDPOINT}).status_code == 204
    assert service.requests[0].headers["Authorization"].endswith(f",k={new_key}")


def test_a_row_stored_without_its_key_counts_as_not_subscribed(client, fake_store, service, vapid):
    """A row from before subscriptions named their key says nothing about the key it works with."""
    browser = Browser(ENDPOINT)
    subscribe(client, browser)
    [row] = fake_store.push_subscriptions.values()
    row.encrypted_payload = crypto.encrypt_payload({"endpoint": ENDPOINT, "p256dh": browser.p256dh, "auth": b64url(browser.auth)})

    assert client.post(f"{BASE}/check", json={"endpoint": ENDPOINT}).json() == {"subscribed": False, "details": False}
    assert client.post(f"{BASE}/test", json={"endpoint": ENDPOINT}).status_code == 404
    assert service.requests == []


def test_turning_a_device_off_removes_it_and_works_twice(client, fake_store, service, vapid):
    subscribe(client, Browser(ENDPOINT))

    assert client.post(f"{BASE}/unsubscribe", json={"endpoint": ENDPOINT}).status_code == 204
    assert fake_store.push_subscriptions == {}
    assert client.post(f"{BASE}/unsubscribe", json={"endpoint": ENDPOINT}).status_code == 204
    response = client.post(f"{BASE}/details", json={"endpoint": ENDPOINT, "details": True})
    assert (response.status_code, code(response)) == (404, "push_not_subscribed")


def test_turning_a_device_off_works_without_keys(client, fake_store, service, vapid, monkeypatch):
    subscribe(client, Browser(ENDPOINT))
    monkeypatch.setattr(private_key_env, "push_vapid_private_key", None)

    assert client.post(f"{BASE}/unsubscribe", json={"endpoint": ENDPOINT}).status_code == 204
    assert fake_store.push_subscriptions == {}


# --- the test message ------------------------------------------------------------------------


def test_the_test_message_reaches_the_subscribed_browser_and_names_its_target(client, fake_store, service, vapid):
    browser = Browser(ENDPOINT)
    subscribe(client, browser)
    subscribe(client, Browser(OTHER_ENDPOINT))

    assert client.post(f"{BASE}/test", json={"endpoint": ENDPOINT}).status_code == 204

    # Only the browser that asked gets it.
    [request] = service.requests
    assert request.url == ENDPOINT
    assert browser.read(request.content) == {"v": 1, "kind": "test", "count": 1, "target": "/settings/notifications", "tag": "test"}
    headers = {name.lower(): value for name, value in request.headers.items()}
    assert headers["content-encoding"] == "aes128gcm" and headers["ttl"] == str(push.TTL_SECONDS)
    assert len(headers["topic"]) == 32 and headers["topic"].isalnum()
    # The request is signed for this push service with the configured key pair and contact.
    authorization = headers["authorization"]
    assert authorization.startswith("vapid t=") and authorization.endswith(f",k={vapid.public_key}")
    assert Vapid.verify(authorization) is True
    claims = json.loads(unb64url(authorization.split("t=", 1)[1].split(",", 1)[0].split(".")[1]))
    assert (claims["aud"], claims["sub"]) == ("https://push.example", SUBJECT)
    assert vapid.private_key not in authorization


def test_a_test_for_a_browser_that_is_not_subscribed_answers_404(client, fake_store, service, vapid):
    response = client.post(f"{BASE}/test", json={"endpoint": ENDPOINT})

    assert (response.status_code, code(response)) == (404, "push_not_subscribed")
    assert service.requests == []


@pytest.mark.parametrize("status", [404, 410])
def test_a_gone_subscription_is_removed_after_one_attempt(client, fake_store, service, vapid, status):
    subscribe(client, Browser(ENDPOINT))
    subscribe(client, Browser(OTHER_ENDPOINT))
    service.answer(ENDPOINT, status)

    response = client.post(f"{BASE}/test", json={"endpoint": ENDPOINT})

    assert (response.status_code, code(response)) == (410, "push_subscription_gone")
    assert len(service.requests) == 1
    assert set(fake_store.push_subscriptions) == {push.endpoint_hash(OTHER_ENDPOINT)}


@pytest.mark.parametrize("answer, status, error", [
    (netguard.BlockedAddressError("Too many redirects"), 502, "push_rejected"),
    (netguard.BlockedAddressError("Destination is not public"), 502, "push_rejected"),
    (403, 502, "push_rejected"),
    (netguard.ResolutionFailedError("Destination resolution failed"), 502, "push_unreachable"),
    (httpx.ConnectError("down"), 502, "push_unreachable"),
    # The pinned transport raises HTTP Core's own errors, which are no httpx errors.
    (httpcore.ConnectError("down"), 502, "push_unreachable"),
    (httpcore.ReadTimeout("slow"), 502, "push_unreachable"),
    (httpcore.RemoteProtocolError("closed"), 502, "push_unreachable"),
    (RuntimeError("unforeseen"), 502, "push_unreachable"),
    (503, 502, "push_unreachable"),
    (429, 502, "push_unreachable"),
])
def test_a_refused_or_unreachable_endpoint_fails_the_test_and_keeps_the_subscription(client, fake_store, service, vapid, answer, status, error):
    """A redirect or an address that turned private is refused by the send check; nothing follows it."""
    subscribe(client, Browser(ENDPOINT))
    service.answer(ENDPOINT, answer)

    response = client.post(f"{BASE}/test", json={"endpoint": ENDPOINT})

    assert (response.status_code, code(response)) == (status, error)
    assert len(service.requests) == 1 and len(fake_store.push_subscriptions) == 1
    assert ENDPOINT not in response.text


# --- delivery after a notification is stored -------------------------------------------------


@pytest.mark.anyio
async def test_a_stored_notification_is_pushed_as_kind_and_count_only(client, fake_store, service, vapid, caplog):
    browser = Browser(ENDPOINT)
    subscribe(client, browser)

    with caplog.at_level(logging.DEBUG):
        await store_expiry(fake_store)
        [job] = push_jobs(fake_store)
        assert await jobs.run_once() is True

    assert job.status == "done"
    [request] = service.requests
    message = browser.read(request.content)
    assert message == {"v": 1, "kind": "account_auth_expired", "count": 1, "target": "/accounts", "tag": "account_auth_expired"}
    # Default settings: no name, address or ID in the payload, and none of it or of the keys in a log line.
    sent = json.dumps(message)
    for private in (ACCOUNT_NAME, ACCOUNT_ADDRESS, "acct-1"):
        assert private not in sent
    for private in (ACCOUNT_NAME, ACCOUNT_ADDRESS, ENDPOINT, "push.example", browser.p256dh, b64url(browser.auth), vapid.private_key, vapid.public_key, sent):
        assert private not in caplog.text


@pytest.mark.anyio
async def test_only_a_device_with_details_turned_on_gets_the_name(client, fake_store, service, vapid):
    plain, detailed = Browser(ENDPOINT), Browser(OTHER_ENDPOINT)
    subscribe(client, plain)
    subscribe(client, detailed)
    assert client.post(f"{BASE}/details", json={"endpoint": OTHER_ENDPOINT, "details": True}).status_code == 200

    await store_expiry(fake_store)
    assert await jobs.run_once() is True

    assert "subject" not in plain.read(service.sent_to(ENDPOINT)[0].content)
    assert detailed.read(service.sent_to(OTHER_ENDPOINT)[0].content)["subject"] == ACCOUNT_NAME


@pytest.mark.anyio
async def test_several_unread_entries_of_a_kind_are_one_count_without_a_name(client, fake_store, service, vapid):
    browser = Browser(ENDPOINT)
    subscribe(client, browser)
    assert client.post(f"{BASE}/details", json={"endpoint": ENDPOINT, "details": True}).status_code == 200

    await store_expiry(fake_store, "account_auth_expired:acct-1:0")
    await store_expiry(fake_store, "account_auth_expired:acct-1:1")
    assert await jobs.run_once() is True

    message = browser.read(service.requests[0].content)
    assert (message["count"], message["target"]) == (2, "/notifications") and "subject" not in message


@pytest.mark.anyio
async def test_a_repeated_event_is_not_pushed_again(client, fake_store, service, vapid):
    subscribe(client, Browser(ENDPOINT))
    await store_expiry(fake_store)

    assert await notifications.notify("account_auth_expired", {"account_id": "acct-1"}, "/accounts", "account_auth_expired:acct-1:0") is False

    assert len(push_jobs(fake_store)) == 1


@pytest.mark.anyio
async def test_an_entry_read_before_its_job_runs_is_not_pushed(client, fake_store, service, vapid):
    subscribe(client, Browser(ENDPOINT))
    await store_expiry(fake_store)
    assert client.post("/api/v1/notifications/read-all").json() == {"marked": 1}

    assert await jobs.run_once() is True

    assert service.requests == [] and push_jobs(fake_store)[0].status == "done"


SWITCHED_KINDS = [
    ("important_mail", {"account_id": "acct-1", "count": 2}, "/mail"),
    ("due_tasks", {"count": 2, "date": "2026-11-20"}, "/tasks"),
]


FIRST_ON = datetime(2026, 11, 19, 9, tzinfo=timezone.utc)


def switch(store, kind: str, on: bool, *, at: datetime = FIRST_ON) -> None:
    """Store the owner's switch of one kind the way the settings route leaves it."""
    store.notification_settings = NotificationSettings(**{f"{kind}_since": at if on else None}, timezone="Europe/Berlin", version=2)


async def store_switched(store, kind: str, params: dict, target: str, name: str, *, at: datetime) -> None:
    """Store an entry of a switched kind and date it, as its producer does with its own clock."""
    assert await notifications.notify(kind, params, target, f"{kind}:{name}") is True
    store.notifications[f"{kind}:{name}"].created_at = at


@pytest.mark.anyio
@pytest.mark.parametrize(("kind", "params", "target"), SWITCHED_KINDS)
async def test_a_push_queued_before_its_kind_was_turned_off_is_not_sent(client, fake_store, service, vapid, kind, params, target):
    subscribe(client, Browser(ENDPOINT))
    switch(fake_store, kind, on=True)
    assert await notifications.notify(kind, params, target, f"{kind}:one") is True
    switch(fake_store, kind, on=False)

    assert await jobs.run_once() is True

    assert service.requests == [] and push_jobs(fake_store)[0].status == "done"


@pytest.mark.anyio
@pytest.mark.parametrize(("kind", "params", "target"), SWITCHED_KINDS)
async def test_a_push_of_a_kind_that_is_still_on_is_sent(client, fake_store, service, vapid, kind, params, target):
    browser = Browser(ENDPOINT)
    subscribe(client, browser)
    switch(fake_store, kind, on=True)
    assert await notifications.notify(kind, params, target, f"{kind}:one") is True

    assert await jobs.run_once() is True

    [request] = service.requests
    assert browser.read(request.content)["kind"] == kind


@pytest.mark.anyio
@pytest.mark.parametrize(("kind", "params", "target"), SWITCHED_KINDS)
async def test_a_push_that_is_tried_again_stops_once_its_kind_is_turned_off(client, fake_store, service, vapid, monkeypatch, kind, params, target):
    monkeypatch.setattr(push, "RETRY_AFTER", push.RETRY_AFTER * 0)
    subscribe(client, Browser(ENDPOINT))
    service.answer(ENDPOINT, 503)
    switch(fake_store, kind, on=True)
    assert await notifications.notify(kind, params, target, f"{kind}:one") is True
    [job] = push_jobs(fake_store)
    assert await jobs.run_once() is True
    assert job.status == "queued" and len(service.requests) == 1

    switch(fake_store, kind, on=False)
    assert await jobs.run_once() is True

    assert job.status == "done" and len(service.requests) == 1


@pytest.mark.anyio
@pytest.mark.parametrize(("kind", "params", "target"), SWITCHED_KINDS)
async def test_turning_a_kind_on_again_does_not_send_what_was_queued_before(client, fake_store, service, vapid, kind, params, target):
    """Third rework, finding 7: a queued job belongs to the activation that stored its entry."""
    subscribe(client, Browser(ENDPOINT))
    switch(fake_store, kind, on=True)
    await store_switched(fake_store, kind, params, target, "one", at=FIRST_ON + timedelta(hours=1))
    switch(fake_store, kind, on=False)
    switch(fake_store, kind, on=True, at=FIRST_ON + timedelta(hours=2))

    assert await jobs.run_once() is True

    assert service.requests == [] and push_jobs(fake_store)[0].status == "done"


@pytest.mark.anyio
@pytest.mark.parametrize(("kind", "params", "target"), SWITCHED_KINDS)
async def test_a_push_that_is_tried_again_stops_once_its_kind_was_turned_off_and_on(client, fake_store, service, vapid, monkeypatch, kind, params, target):
    """Third rework, finding 7: the retry of an older activation is not revived either."""
    monkeypatch.setattr(push, "RETRY_AFTER", push.RETRY_AFTER * 0)
    subscribe(client, Browser(ENDPOINT))
    service.answer(ENDPOINT, 503)
    switch(fake_store, kind, on=True)
    await store_switched(fake_store, kind, params, target, "one", at=FIRST_ON + timedelta(hours=1))
    [job] = push_jobs(fake_store)
    assert await jobs.run_once() is True
    assert job.status == "queued" and len(service.requests) == 1

    switch(fake_store, kind, on=False)
    switch(fake_store, kind, on=True, at=FIRST_ON + timedelta(hours=2))
    assert await jobs.run_once() is True

    assert job.status == "done" and len(service.requests) == 1


@pytest.mark.anyio
@pytest.mark.parametrize(("kind", "params", "target"), SWITCHED_KINDS)
async def test_the_count_leaves_out_the_entries_of_an_earlier_activation(client, fake_store, service, vapid, kind, params, target):
    """Third rework, finding 7: an unread entry from before the kind was turned on again is not counted."""
    browser = Browser(ENDPOINT)
    subscribe(client, browser)
    switch(fake_store, kind, on=True)
    await store_switched(fake_store, kind, params, target, "old", at=FIRST_ON + timedelta(hours=1))
    switch(fake_store, kind, on=False)
    again = FIRST_ON + timedelta(hours=2)
    switch(fake_store, kind, on=True, at=again)
    # Stored at the very moment the kind was turned on again: it belongs to the new activation.
    await store_switched(fake_store, kind, params, target, "new", at=again)

    assert await jobs.run_once() is True
    assert await jobs.run_once() is True

    # One message, for the new entry alone: its own target, not the list of two.
    [request] = service.requests
    message = browser.read(request.content)
    assert (message["count"], message["target"], message["items"]) == (1, target, 2)
    assert [job.status for job in push_jobs(fake_store)] == ["done", "done"]


@pytest.mark.anyio
async def test_a_kind_without_a_switch_is_sent_whatever_the_switches_say(client, fake_store, service, vapid):
    subscribe(client, Browser(ENDPOINT))
    assert fake_store.notification_settings.important_mail_since is None
    assert fake_store.notification_settings.due_tasks_since is None

    await store_expiry(fake_store)
    assert await jobs.run_once() is True

    assert len(service.requests) == 1


@pytest.mark.anyio
@pytest.mark.parametrize("status", [404, 410])
async def test_the_job_removes_a_gone_subscription_and_does_not_try_it_again(client, fake_store, service, vapid, status):
    subscribe(client, Browser(ENDPOINT))
    subscribe(client, Browser(OTHER_ENDPOINT))
    service.answer(ENDPOINT, status)

    await store_expiry(fake_store)
    assert await jobs.run_once() is True

    assert push_jobs(fake_store)[0].status == "done"
    assert len(service.sent_to(ENDPOINT)) == 1 and len(service.sent_to(OTHER_ENDPOINT)) == 1
    assert set(fake_store.push_subscriptions) == {push.endpoint_hash(OTHER_ENDPOINT)}


class DatabaseDown(Exception):
    """Stands for any error of the database while a gone subscription is removed."""


@pytest.fixture
def failing_removal(monkeypatch) -> list[str]:
    """Removing a subscription fails once, then works again; the IDs it was asked to remove."""
    asked: list[str] = []
    remove = push_subscription.remove_by_id

    async def failing(subscription_id: str):
        asked.append(subscription_id)
        if len(asked) == 1:
            raise DatabaseDown("connection lost")
        return await remove(subscription_id)

    monkeypatch.setattr(push_subscription, "remove_by_id", failing)
    return asked


@pytest.mark.anyio
async def test_a_failed_removal_of_a_gone_subscription_does_not_message_the_reached_device_again(client, fake_store, service, vapid, failing_removal, caplog):
    """Escaping the per-device send, the error would fail the job, and its next run would post to every device again."""
    subscribe(client, Browser(ENDPOINT))
    subscribe(client, Browser(OTHER_ENDPOINT))
    gone = fake_store.push_subscriptions[push.endpoint_hash(ENDPOINT)]
    service.answer(ENDPOINT, 410)

    await store_expiry(fake_store)
    with caplog.at_level(logging.INFO):
        assert await jobs.run_once() is True

    # The job is through: nothing is left to run, and each device was posted to exactly once.
    assert push_jobs(fake_store)[0].status == "done"
    assert await jobs.run_once() is False
    assert len(service.sent_to(ENDPOINT)) == 1 and len(service.sent_to(OTHER_ENDPOINT)) == 1
    assert failing_removal == [gone.id] and len(fake_store.push_subscriptions) == 2
    assert "push=gone status=410 kept cause=DatabaseDown" in caplog.text
    assert "push.example" not in caplog.text and "connection lost" not in caplog.text

    # The row that could not be removed goes with the next message that is answered the same way.
    await store_expiry(fake_store, "account_auth_expired:acct-1:1")
    assert await jobs.run_once() is True

    assert failing_removal == [gone.id, gone.id]
    assert set(fake_store.push_subscriptions) == {push.endpoint_hash(OTHER_ENDPOINT)}


def test_a_failed_removal_of_a_gone_subscription_still_answers_the_test_as_gone(client, fake_store, service, vapid, failing_removal):
    subscribe(client, Browser(ENDPOINT))
    service.answer(ENDPOINT, 404)

    response = client.post(f"{BASE}/test", json={"endpoint": ENDPOINT})

    assert (response.status_code, code(response)) == (410, "push_subscription_gone")
    assert len(service.requests) == 1 and len(failing_removal) == 1


@pytest.mark.anyio
async def test_only_the_unreachable_subscription_is_tried_again_and_only_so_often(client, fake_store, service, vapid, monkeypatch):
    monkeypatch.setattr(push, "RETRY_AFTER", push.RETRY_AFTER * 0)
    subscribe(client, Browser(ENDPOINT))
    subscribe(client, Browser(OTHER_ENDPOINT))
    service.answer(ENDPOINT, 503)

    await store_expiry(fake_store)
    [job] = push_jobs(fake_store)
    runs = 0
    while job.status != "done":
        assert await jobs.run_once() is True
        runs += 1
        assert runs <= push.MAX_TRIES

    assert runs == push.MAX_TRIES
    assert len(service.sent_to(ENDPOINT)) == push.MAX_TRIES and len(service.sent_to(OTHER_ENDPOINT)) == 1
    # Unreachable is not gone: the subscription stays for the next notification.
    assert len(fake_store.push_subscriptions) == 2


@pytest.mark.anyio
async def test_a_subscription_reached_on_the_second_try_ends_the_job(client, fake_store, service, vapid, monkeypatch):
    monkeypatch.setattr(push, "RETRY_AFTER", push.RETRY_AFTER * 0)
    browser = Browser(ENDPOINT)
    subscribe(client, browser)
    service.answer(ENDPOINT, httpx.ConnectError("down"), 201)

    await store_expiry(fake_store)
    [job] = push_jobs(fake_store)
    assert await jobs.run_once() is True
    assert job.status == "queued" and json.loads(job.payload_json)["tries"] == 1
    assert await jobs.run_once() is True

    assert job.status == "done" and len(service.requests) == 2


@pytest.mark.anyio
async def test_an_endpoint_refused_at_send_time_is_not_tried_again(client, fake_store, service, vapid):
    subscribe(client, Browser(ENDPOINT))
    service.answer(ENDPOINT, netguard.BlockedAddressError("Too many redirects"))

    await store_expiry(fake_store)
    assert await jobs.run_once() is True

    assert push_jobs(fake_store)[0].status == "done" and len(service.requests) == 1


@pytest.mark.anyio
async def test_an_http_core_error_from_the_pinned_transport_costs_one_device_a_retry_not_the_job(client, fake_store, service, vapid, monkeypatch, caplog):
    """The real guarded POST with a transport that fails like the pinned one: with HTTP Core's own error.

    Escaping, it would fail the job, and the job's next run would message the reached device again.
    """
    monkeypatch.setattr(push, "RETRY_AFTER", push.RETRY_AFTER * 0)
    subscribe(client, Browser(ENDPOINT))
    subscribe(client, Browser(OTHER_ENDPOINT))
    posted: list[str] = []

    class Transport(httpx.AsyncBaseTransport):
        def __init__(self, host, addresses):
            assert (host, addresses) == ("push.example", ["checked"])

        async def handle_async_request(self, request):
            posted.append(str(request.url))
            if str(request.url) == ENDPOINT:
                raise httpcore.ConnectError("All connection attempts failed")
            return httpx.Response(201)

    monkeypatch.setattr(netguard, "_PinnedTransport", Transport)
    monkeypatch.setattr(netguard, "safe_https_post_content", GUARDED_POST)

    await store_expiry(fake_store)
    [job] = push_jobs(fake_store)
    with caplog.at_level(logging.INFO):
        assert await jobs.run_once() is True

    unreached = fake_store.push_subscriptions[push.endpoint_hash(ENDPOINT)]
    assert job.status == "queued" and json.loads(job.payload_json)["remaining"] == [unreached.id]
    assert "push=unreachable cause=ConnectError" in caplog.text and "push.example" not in caplog.text
    assert await jobs.run_once() is True
    # The device that was reached got its message once; only the other one was tried again.
    assert sorted(posted) == [ENDPOINT, ENDPOINT, OTHER_ENDPOINT]


@pytest.mark.anyio
async def test_the_entry_and_its_job_are_stored_in_one_step(fake_store, vapid, monkeypatch):
    """Nothing queues the job after the entry is committed, so an interruption cannot separate them."""
    stored = []
    create = notification.create

    async def recording(*args, **options):
        stored.append(options)
        return await create(*args, **options)

    async def no_later_enqueue(*_, **__):
        pytest.fail("the job is stored with the entry")

    monkeypatch.setattr(notification, "create", recording)
    monkeypatch.setattr(mail_job, "enqueue", no_later_enqueue)

    await store_expiry(fake_store)

    assert stored == [{"job_kind": push.JOB_KIND}]
    [row] = fake_store.notifications.values()
    [job] = push_jobs(fake_store)
    assert (json.loads(job.payload_json), job.dedupe_key) == ({"notification_id": row.id}, f"push:{row.id}")


@pytest.mark.anyio
async def test_an_entry_that_cannot_be_stored_with_its_job_never_fails_the_producer(fake_store, vapid, monkeypatch, caplog):
    key = "account_auth_expired:acct-1:0"

    async def down(*_, **__):
        raise RuntimeError("down")

    with monkeypatch.context() as broken:
        broken.setattr(fake_store, "job_enqueue", down)
        assert await notifications.notify("account_auth_expired", {"account_id": "acct-1"}, "/accounts", key) is False

    # Neither half exists, so the producer's next call with the same key stores both.
    assert fake_store.notifications == {} and push_jobs(fake_store) == []
    assert "notification=failed cause=RuntimeError" in caplog.text
    assert await notifications.notify("account_auth_expired", {"account_id": "acct-1"}, "/accounts", key) is True
    assert len(fake_store.notifications) == 1 and len(push_jobs(fake_store)) == 1


# --- one deadline for a message ---------------------------------------------------------------


async def stored_subscription(browser: Browser):
    """A stored subscription without the route, so the sender's own checks stay in place."""
    sealed = crypto.encrypt_payload({"endpoint": browser.endpoint, "p256dh": browser.p256dh, "auth": b64url(browser.auth), "key": browser.public_key})
    return await push_subscription.store(push.endpoint_hash(browser.endpoint), sealed, keep=push.MAX_SUBSCRIPTIONS)


async def never(*_, **__):
    await asyncio.Event().wait()


@pytest.mark.anyio
async def test_a_name_lookup_that_never_answers_ends_at_the_deadline(fake_store, vapid, monkeypatch, caplog):
    monkeypatch.setattr(push, "_DEADLINE", 0.05)
    monkeypatch.setattr(netguard, "resolve_public", never)
    row = await stored_subscription(Browser(ENDPOINT))

    with caplog.at_level(logging.INFO):
        outcome = await asyncio.wait_for(push.send(push.configuration(), row, b"{}", "test"), timeout=5)

    assert outcome is push.Outcome.RETRY
    assert "push=unreachable cause=timeout" in caplog.text and "push.example" not in caplog.text


@pytest.mark.anyio
async def test_an_endpoint_that_answers_too_slowly_ends_at_the_deadline(fake_store, vapid, monkeypatch):
    """The client's own timeout only bounds each single step, so the deadline is what ends this request."""
    monkeypatch.setattr(push, "_DEADLINE", 0.05)
    step_timeouts = []

    async def slow(url, **options):
        step_timeouts.append(options["timeout"])
        await never()

    monkeypatch.setattr(netguard, "safe_https_post_content", slow)
    row = await stored_subscription(Browser(ENDPOINT))

    outcome = await asyncio.wait_for(push.send(push.configuration(), row, b"{}", "test"), timeout=5)

    assert outcome is push.Outcome.RETRY
    assert step_timeouts == [push._TIMEOUT] and push._TIMEOUT > push._DEADLINE


@pytest.mark.anyio
async def test_a_stalled_endpoint_holds_up_neither_the_job_nor_the_other_devices(client, fake_store, service, vapid, monkeypatch):
    monkeypatch.setattr(push, "_DEADLINE", 0.05)
    monkeypatch.setattr(push, "RETRY_AFTER", push.RETRY_AFTER * 0)
    subscribe(client, Browser(ENDPOINT))
    subscribe(client, Browser(OTHER_ENDPOINT))

    async def stalling(url, **options):
        if url == ENDPOINT:
            await never()
        return await service.post(url, **options)

    monkeypatch.setattr(netguard, "safe_https_post_content", stalling)

    await store_expiry(fake_store)
    [job] = push_jobs(fake_store)
    assert await asyncio.wait_for(jobs.run_once(), timeout=5) is True

    # The reachable device has its message; only the stalled one is left for the next run.
    assert len(service.sent_to(OTHER_ENDPOINT)) == 1 and service.sent_to(ENDPOINT) == []
    stalled = fake_store.push_subscriptions[push.endpoint_hash(ENDPOINT)]
    assert job.status == "queued" and json.loads(job.payload_json)["remaining"] == [stalled.id]


# --- the agent boundary ----------------------------------------------------------------------


@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("method, path", [
    ("GET", ""), ("POST", "/subscribe"), ("POST", "/check"), ("POST", "/details"), ("POST", "/unsubscribe"), ("POST", "/test"),
])
def test_an_agent_caller_cannot_subscribe_send_or_read(client, fake_store, service, vapid, monkeypatch, enabled, method, path):
    async def switch():
        return enabled

    monkeypatch.setattr(agent_access, "is_enabled", switch)
    subscribe(client, Browser(OTHER_ENDPOINT))
    service.checked.clear()
    body = {**Browser(ENDPOINT).subscription, "details": True}
    if path != "/subscribe":
        del body["keys"]
    if path != "/details":
        del body["details"]

    response = client.request(method, BASE + path, headers={"x-api-key": "test-only"}, json=None if method == "GET" else body)

    assert response.status_code == 403
    assert response.json()["detail"] == ("agent_operation_refused" if enabled else "agent_access_disabled")
    assert set(fake_store.push_subscriptions) == {push.endpoint_hash(OTHER_ENDPOINT)}
    assert service.requests == [] and service.checked == []


def test_the_mcp_transport_serves_no_push_tool():
    from api.mcp.registry import OPERATIONS

    assert not [operation for operation in OPERATIONS if "push" in operation.operation_id]


def test_the_sender_posts_only_through_the_guarded_function():
    """The libraries' own HTTP clients would skip the destination checks; the module never calls them."""
    from pathlib import Path

    source = Path(push.__file__).read_text(encoding="utf-8")
    assert source.count("netguard.safe_https_post_content(") == 1
    for forbidden in ("webpush(", ".send(", "requests.", "aiohttp", "httpx.AsyncClient", "httpx.post"):
        assert forbidden not in source
