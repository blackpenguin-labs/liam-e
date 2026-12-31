"""Contract for the indexed label view and the unread counts shown beside it."""
import os

import pytest

from api.mail.navigation import gmail_nodes, unread_totals
from db.accessors import mail_filing, mail_message
from db.engine import get_session_maker
from db.models.mail_filing import MailFiling
from db.models.mail_message import MailMessage

pytestmark = pytest.mark.skipif(not os.getenv("RUN_PG_CONTRACT"), reason="RUN_PG_CONTRACT is not set")


async def test_navigation_counts_and_label_view_agree_after_read_change(pg_db):
    def mail(key, folder="INBOX", labels='["Label_1"]', account="one", **fields):
        return MailMessage(id=key, account_id=account, folder=folder, provider_uid=key, labels_json=labels, **fields)

    rows = [
        mail("overlap", "ARCHIVE", '["Label_1", "Label_2", "Label_2"]'),
        mail("direct"),
        mail("read", is_read=True),
        mail("sent", "SENT", '["Label_2", "SENT"]'),
        mail("unverified", unverified_connector=True),
        mail("trash", "IMPORTED_TRASH"),
        mail("spam", "SPAM"),
        mail("hidden", "ARCHIVE", '["Label_1", "TRASH"]'),
        mail("malformed", labels="{"),
        mail("other-account", account="two"),
        mail("named-one", "PROVIDER:a"),
        mail("named-two", "PROVIDER:a", account="two"),
    ]
    async with get_session_maker().begin() as session:
        session.add_all(rows)
    destination = await mail_filing.create_destination("Projects", "folder")
    async with get_session_maker().begin() as session:
        session.add(MailFiling(message_id="direct", folder_id=destination.id))

    nodes, _ = gmail_nodes({"labels": [
        {"id": "Label_1", "name": "Projects", "type": "user"},
        {"id": "Label_2", "name": "Projects/Spring", "type": "user"},
        {"id": "Label_3", "name": "Empty", "type": "user"},
    ]})

    async def read_tree():
        memberships = await mail_message.navigation_unread("one", ["Label_1", "Label_2", "Label_3"], labels=True)
        return unread_totals(nodes, memberships), {node.id: node.unread for node in nodes}

    assert await read_tree() == (3, {"Label_1": 3, "Label_2": 2, "Label_3": 0})
    direct = await mail_message.list_page(owner_view=True, account_ids=["one"], provider_label_id="Label_1", unread_only=True)
    assert {row.id for row in direct} == {"overlap", "direct"}
    assert await mail_message.navigation_unread("two", ["Label_1"], labels=True) == [(["Label_1"], 1)]
    assert await mail_message.navigation_unread("one", ["PROVIDER:a"], labels=False) == [(["PROVIDER:a"], 1)]
    assert await mail_message.navigation_local_unread(["one", "two"]) == (
        {"one": {"ARCHIVE": 2, "SENT": 1, "SPAM": 1, "TRASH": 1}, "two": {}},
        {destination.id: 1},
    )
    await mail_message.set_state("overlap", is_read=True)
    assert await read_tree() == (2, {"Label_1": 2, "Label_2": 1, "Label_3": 0})
    remaining = await mail_message.list_page(owner_view=True, account_ids=["one"], provider_label_id="Label_1", unread_only=True)
    assert [row.id for row in remaining] == ["direct"]
    await mail_message.set_state("overlap", is_read=False)
    assert await read_tree() == (3, {"Label_1": 3, "Label_2": 2, "Label_3": 0})
