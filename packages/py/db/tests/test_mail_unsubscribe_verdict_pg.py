"""Live Postgres contracts for the newsletter display verdicts."""

import os
from datetime import UTC, datetime, timedelta
from hashlib import sha256

import pytest

from db.accessors import mail_account, mail_message, mail_unsubscribe_verdict as verdicts
from db.engine import dispose_engine, get_session_maker
from db.models.mail_unsubscribe_verdict import MailUnsubscribeVerdict

pytestmark = pytest.mark.skipif(not os.getenv("RUN_PG_CONTRACT"), reason="RUN_PG_CONTRACT is not set")


async def test_precheck_candidates_are_the_newest_visible_inbox_mail_per_sender(pg_db):
    account = await mail_account.create_account(provider="imap", auth_type="imap_password", email_address="owner@example.test")
    other = await mail_account.create_account(provider="google", auth_type="oauth2", email_address="other@example.test")
    stamp = datetime(2026, 12, 1, tzinfo=UTC)
    header = "<https://example.test/unsubscribe>"
    post = "List-Unsubscribe=One-Click"

    async def insert(uid, sender, day, *, account_id=account.id, folder="INBOX", has_headers=True, unverified=False):
        return await mail_message.upsert_message(
            account_id=account_id, folder=folder, provider_uid=uid, sender_address=f"{sender}@example.test",
            rfc_message_id=f"<{uid}@example.test>", internal_date=stamp + timedelta(days=day),
            list_unsubscribe=header if has_headers else "", list_unsubscribe_post=post if has_headers else "",
            unverified_connector=unverified,
        )

    first = await insert("1", "alpha", 1)
    await insert("2", "alpha", 2, folder="ARCHIVE")
    await insert("3", "alpha", 2, unverified=True)
    await insert("4", "bravo", 1)
    await insert("5", "bravo", 2, has_headers=False)
    await insert("6", "charlie", 1, account_id=other.id)
    second = await insert("7", "delta", 1)

    page = await mail_message.newest_unsubscribe_mails(account.id, after_sender="", limit=1)
    assert [message.id for message in page] == [first.id]
    assert page[0].rfc_message_id == first.rfc_message_id
    page = await mail_message.newest_unsubscribe_mails(account.id, after_sender=first.sender_address, limit=2)
    assert [message.id for message in page] == [second.id]


async def test_verdicts_persist_with_scoped_keys_and_expiry(pg_db, monkeypatch):
    checked_at = datetime(2026, 12, 1, tzinfo=UTC)
    account = await mail_account.create_account(provider="google", auth_type="oauth2", email_address="owner@example.test")
    passed = await mail_message.upsert_message(account_id=account.id, folder="INBOX", provider_uid="1")
    failed = await mail_message.upsert_message(account_id=account.id, folder="INBOX", provider_uid="2")
    fingerprint = sha256(b"indexed headers and URL").hexdigest()
    positive = (account.id, passed.id, fingerprint, 1)
    negative = (account.id, failed.id, fingerprint, 1)
    await verdicts.put(*positive, passed=True, checked_at=checked_at)
    await verdicts.put(*negative, passed=False, checked_at=checked_at)
    # A slow check that started before the stored one cannot replace it.
    await verdicts.put(*positive, passed=False, checked_at=checked_at - timedelta(seconds=1))
    await dispose_engine()

    monkeypatch.setattr(verdicts, "utcnow", lambda: checked_at + timedelta(hours=23))
    assert await verdicts.get(*positive) is True
    assert await verdicts.get(*negative) is False
    assert await verdicts.get("other-account", passed.id, fingerprint, 1) is None
    assert await verdicts.get(account.id, passed.id, sha256(b"changed headers").hexdigest(), 1) is None
    assert await verdicts.get(account.id, passed.id, fingerprint, 2) is None

    monkeypatch.setattr(verdicts, "utcnow", lambda: checked_at + timedelta(hours=24))
    assert await verdicts.get(*negative) is None
    monkeypatch.setattr(verdicts, "utcnow", lambda: checked_at + timedelta(days=7, seconds=-1))
    assert await verdicts.get(*positive) is True
    monkeypatch.setattr(verdicts, "utcnow", lambda: checked_at + timedelta(days=7))
    assert await verdicts.get(*positive) is None
    await verdicts.put(account.id, passed.id, fingerprint, 2, passed=True, checked_at=checked_at + timedelta(days=7))
    assert await verdicts.get(account.id, passed.id, fingerprint, 2) is True


@pytest.mark.parametrize("remove", ["message", "folder", "rebuild", "duplicate", "account"])
async def test_removal_deletes_verdict_and_prevents_late_write(pg_db, remove):
    account = await mail_account.create_account(provider="google", auth_type="oauth2", email_address="owner@example.test")
    message = await mail_message.upsert_message(account_id=account.id, folder="INBOX", provider_uid="1",
                                               rfc_message_id="<issue@example.test>")
    keep = await mail_message.upsert_message(account_id=account.id, folder="ARCHIVE", provider_uid="2",
                                            rfc_message_id=message.rfc_message_id)
    key = (account.id, message.id, sha256(b"indexed headers and URL").hexdigest(), 1)
    checked_at = datetime.now(UTC)
    await verdicts.put(*key, passed=True, checked_at=checked_at)
    assert await verdicts.get(*key) is True

    if remove == "message":
        trashed = await mail_message.set_state(message.id, folder="TRASH")
        assert await mail_message.delete_message(trashed)
    elif remove == "folder":
        assert await mail_message.delete_folder(account.id, "INBOX") == 1
    elif remove == "rebuild":
        await mail_message.delete_for_account(account.id)
    elif remove == "duplicate":
        assert await mail_message.delete_duplicate(
            account.id, "INBOX", "1", keep_id=keep.id, rfc_message_id=message.rfc_message_id,
        )
    else:
        assert await mail_account.delete_account(account.id)

    await verdicts.put(*key, passed=True, checked_at=checked_at)
    async with get_session_maker()() as session:
        assert await session.get(MailUnsubscribeVerdict, message.id) is None
