"""A Studio connector listing can name a thread or a mail by an id no request can carry (#524).

Such an id is U+0000 or half a surrogate pair here. It is never asked for: not by the retry queue,
the archive recovery or the mailbox anchor, and a scan moves past it. Every value is synthetic.
"""

import json
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from db.models.mail_account import MailAccount

from api.mail import connector_mailbox, connectors, sync, sync_connector
from api.mail.sync_types import MAX_HEADER_CHARS, SyncChanges

pytestmark = pytest.mark.anyio
NUL, HALF = "\x00", "\ud83d"
UNSTORABLE = [f"hidden{NUL}id", f"hidden{HALF}id"]


def owner():
    return MailAccount(provider="gmail", auth_type=connectors.CONNECTOR, email_address="owner@example.test")


def refs(*uids):
    return [{"id": uid} for uid in uids]


def stamp(seconds):
    return datetime.fromtimestamp(seconds, UTC).isoformat()


def connector(monkeypatch, listing, *, date=200):
    """A Studio connector whose ``search_threads`` answers through ``listing(args)``. A request is
    sent as UTF-8 JSON, as the real client sends it, so half a surrogate pair cannot even be asked
    for, and the connector refuses U+0000. Returns the thread ids it was asked for."""
    asked = []

    async def call(provider, tool, args):
        json.dumps(args, ensure_ascii=False).encode()
        if tool == "search_threads":
            return listing(args)
        asked.append(args["threadId"])
        if NUL in args["threadId"]:
            raise httpx.HTTPStatusError("refused", request=httpx.Request("POST", "https://connector.example"), response=httpx.Response(400))
        return {"id": args["threadId"], "messages": [{"id": "m-" + args["threadId"], "date": stamp(date), "labelIds": ["INBOX"]}]}

    monkeypatch.setattr(sync_connector.connectors, "call_read_tool_json", call)
    monkeypatch.setattr(sync_connector.message_access, "known_uids", AsyncMock(return_value={}))
    return asked


async def test_the_retry_queue_drops_a_thread_no_request_can_carry(monkeypatch):
    """Such a thread can sit in the queue from an earlier poll: it leaves without being asked for."""
    asked = connector(monkeypatch, lambda args: {"threads": []})
    monkeypatch.setattr(sync.message_access, "trash_conflicts", AsyncMock(return_value={}))

    changes, remaining = await sync._refine_connector_changes(
        owner(), SyncChanges(), ["one", *UNSTORABLE], {"max_body_chars": 100}, initial_deferred=set())

    assert asked == ["one"] and [row["provider_uid"] for row in changes.upserts] == ["m-one"]
    assert (remaining, changes.deferred_threads, changes.unstorable_ids) == ([], [], 2)


async def test_the_archive_recovery_never_queues_a_thread_no_request_can_carry(monkeypatch):
    def listing(args):
        if "newer_than" not in args["query"] or "is:unread" in args["query"]:
            return {"threads": []}
        return {"threads": [
            {"id": UNSTORABLE[0], "messages": [{"id": "hidden-member", "labelIds": ["INBOX"]}]},
            {"id": UNSTORABLE[1]},
            {"id": "fine", "messages": [{"id": "member", "labelIds": ["INBOX"]}]},
        ]}

    asked = connector(monkeypatch, listing)
    looked_up = []

    async def archived(account_id, listed, threads, since):
        looked_up.append((list(listed), list(threads)))
        return [(uid, "stored-thread") for uid in listed] + [("by-thread", thread) for thread in threads]

    monkeypatch.setattr(sync_connector.message_access, "archived_connector_members", archived)

    changes = await sync_connector.fetch_changes(owner(), cursor="100", folders=["INBOX"], limit=10, max_body_chars=100)

    # Only the thread that can be read is looked up and queued; the retry queue reads what is queued here.
    assert looked_up == [(["member"], [])] and asked == []
    assert changes.restored_members == {"fine": {"member": ["INBOX"]}}


@pytest.mark.parametrize(("cursor", "window", "moved_on"), [
    ("100", "after:99", "200"),              # the scan for new mail
    ("300:100:250", "before:251", "300"),    # the scan of a window an earlier poll left open
])
async def test_a_scan_reads_on_past_pages_of_threads_no_request_can_carry(monkeypatch, cursor, window, moved_on):
    """More such pages than one poll reads otherwise. The mail behind them is stored and the
    watermark lies behind them, so the next poll does not start at the same page again."""
    def listing(args):
        if window not in args["query"] or ("before:" in args["query"]) != ("before:" in window):
            return {"threads": []}
        page = int(args.get("pageToken", "0"))
        return {"threads": refs(*UNSTORABLE), "nextPageToken": str(page + 1)} if page < 11 else {"threads": refs("ordinary")}

    asked = connector(monkeypatch, listing)

    changes = await sync_connector.fetch_changes(owner(), cursor=cursor, folders=["INBOX"], limit=10, max_body_chars=100)

    assert asked == ["ordinary"] and [row["provider_uid"] for row in changes.upserts] == ["m-ordinary"]
    assert (changes.cursor, changes.deferred_threads, changes.unstorable_ids) == (moved_on, [], 22)


async def test_a_listing_that_repeats_a_page_of_such_threads_ends_the_poll(monkeypatch):
    connector(monkeypatch, lambda args: {"threads": refs(*UNSTORABLE), "nextPageToken": "again"})

    with pytest.raises(ValueError, match="Repeated connector page token"):
        await sync_connector.fetch_changes(owner(), cursor="100", folders=["INBOX"], limit=10, max_body_chars=100)


def sent(thread_id, message_id):
    return {"id": thread_id, "messages": [{"id": message_id, "labelIds": ["SENT"], "sender": "owner@example.test"}]}


def mailbox(monkeypatch, listing):
    """Returns the tool calls made while binding the mailbox."""
    calls = []

    async def call(provider, tool, args):
        calls.append((tool, args.get("threadId") or args.get("pageToken", "")))
        return sent("next-thread", "next-message") if tool == "get_thread" else listing(args)

    monkeypatch.setattr(connectors, "call_read_tool_json", call)
    monkeypatch.setattr(connector_mailbox, "_credential", AsyncMock(return_value="pinned"))
    return calls


@pytest.mark.parametrize("newest", [*(sent(thread_id, "message") for thread_id in UNSTORABLE),
                                    *(sent("thread", message_id) for message_id in UNSTORABLE)])
async def test_the_mailbox_anchor_is_the_next_sent_thread_when_the_newest_cannot_be_asked_for(monkeypatch, newest):
    calls = mailbox(monkeypatch, lambda args: {"threads": [sent("next-thread", "next-message")]} if args.get("pageToken") == "older"
                    else {"threads": [newest], "nextPageToken": "older"})

    async with connector_mailbox.bound_mailbox(owner(), cursor="", bootstrap=True) as (binding, _):
        assert binding == ("pinned", "next-thread", "next-message")

    assert calls == [("search_threads", ""), ("search_threads", "older"), ("get_thread", "next-thread")]


async def test_a_mailbox_whose_sent_threads_cannot_be_asked_for_has_no_anchor_yet(monkeypatch):
    calls = mailbox(monkeypatch, lambda args: {"threads": [sent(UNSTORABLE[0], "message")], "nextPageToken": "older"})

    with pytest.raises(connector_mailbox.MailboxUnproven):
        async with connector_mailbox.bound_mailbox(owner(), cursor="", bootstrap=True):
            pass

    # A bounded look at the listing, and no thread is asked for.
    assert [tool for tool, _ in calls] == ["search_threads"] * connector_mailbox._ANCHOR_PAGES
    assert connectors.mailbox_credential.get() is None


async def inbox_message_is_proven(monkeypatch, mail, live):
    account = SimpleNamespace(id="a", provider="outlook", auth_type=connectors.CONNECTOR, email_address="owner@example.test")
    monkeypatch.setattr(connectors, "call_read_tool_json", AsyncMock(return_value={"id": "thread", "messages": [live]}))
    monkeypatch.setattr(connector_mailbox, "_credential", AsyncMock(return_value="pinned"))
    try:
        async with connector_mailbox.bound_inbox_message(account, mail):
            return True
    except connector_mailbox.MailboxUnavailable:
        return False


@pytest.mark.parametrize("char", [NUL, HALF])
async def test_a_cleaned_mail_is_recognised_by_the_headers_its_provider_returns_now(monkeypatch, char):
    live = {"id": "uid", "sender": f"Sen{char}der <sender@example.org>", "subject": f"Quar{char}terly report " + "s" * 5_000}
    row = sync_connector.parse_message({**live, "date": stamp(200)}, thread_id="thread", folder="INBOX", max_body_chars=100)
    mail = SimpleNamespace(account_id="a", provider_uid="uid", thread_id="thread", sender=row["sender"], subject=row["subject"])
    assert mail.sender == "Sender <sender@example.org>" and len(mail.subject) == MAX_HEADER_CHARS

    assert await inbox_message_is_proven(monkeypatch, mail, live)
    # Negative cases: another mail under the same id is no proof, and an ordinary mail is compared as before.
    assert not await inbox_message_is_proven(monkeypatch, mail, {**live, "subject": "Another subject"})
    assert not await inbox_message_is_proven(monkeypatch, mail, {**live, "sender": "Other <other@example.org>"})
    plain = SimpleNamespace(account_id="a", provider_uid="uid", thread_id="thread", sender="sender@example.org", subject="Report")
    assert await inbox_message_is_proven(monkeypatch, plain, {"id": "uid", "sender": plain.sender, "subject": plain.subject})
    assert not await inbox_message_is_proven(monkeypatch, plain, {"id": "uid", "sender": plain.sender, "subject": None})


async def test_a_mail_stored_before_headers_were_capped_is_still_recognised(monkeypatch):
    subject = "Report " + "s" * 5_000
    mail = SimpleNamespace(account_id="a", provider_uid="uid", thread_id="thread", sender="sender@example.org", subject=subject)

    assert await inbox_message_is_proven(monkeypatch, mail, {"id": "uid", "sender": mail.sender, "subject": subject})
