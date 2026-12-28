"""Postgres contracts for setup aggregation and repeated analysis."""

import asyncio
import os
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from fastapi import FastAPI

from api.routers.api.v1.mail import folders, rules
from api.routers.api.v1.settings import setup
from db.accessors import chat_settings, mail_filing, mail_message, mail_rule, mail_rule_run
from db.engine import get_session_maker
from db.models.mail_account import MailAccount
from db.models.mail_message import PROVIDER_FOLDER, MailMessage

pytestmark = pytest.mark.skipif(not os.getenv("RUN_PG_CONTRACT"), reason="RUN_PG_CONTRACT is not set")


def test_setup_aggregates_only_granted_verified_index_rows_and_deduplicates_after_create(pg_db):
    async def run():
        async with get_session_maker().begin() as session:
            for name in ("granted", "empty", "private"):
                session.add(MailAccount(id=name, provider="imap", auth_type="imap_password",
                                        email_address=f"{name}@example.test"))
            session.add_all([
                MailMessage(id="one", account_id="granted", provider_uid="1", sender_address="News@letters.example",
                            list_unsubscribe="<https://letters.example/stop>",
                            labels_json='["Travel","Travel","INBOX","Label_123",17,"CATEGORY_UPDATES"]'),
                MailMessage(id="two", account_id="granted", provider_uid="2", folder="ARCHIVE",
                            sender_address="news@letters.example", list_unsubscribe=" \t",
                            labels_json=r'["bad\u0000"]'),
                MailMessage(id="three", account_id="granted", provider_uid="3", labels_json='{"Travel":true}'),
                MailMessage(id="four", account_id="granted", provider_uid="4", labels_json="["),
                MailMessage(id="old", account_id="granted", provider_uid="5", sender_address="old@hidden.example",
                            unverified_connector=True, list_unsubscribe="ignored", labels_json='["Hidden"]'),
                MailMessage(id="private", account_id="private", provider_uid="1", sender_address="only@private.example",
                            list_unsubscribe="ignored", labels_json='["Private"]'),
                MailMessage(id="private-two", account_id="private", provider_uid="2",
                            sender_address="only@private.example", labels_json='["Travel"]'),
            ])
        await chat_settings.update(1, ["granted", "empty"])

        app = FastAPI()
        app.include_router(setup.router, prefix="/setup")
        app.include_router(folders.router, prefix="/folders")
        app.include_router(rules.router, prefix="/rules")
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://example.test") as client:
            overview = (await client.get("/setup")).json()
            assert {row["id"]: row["count"] for row in overview["accounts"]} == {"empty": 0, "granted": 4}
            assert overview["destinations"] == overview["rules"] == []
            response = await client.get("/setup", params={"analyse": "true"})
            assert response.status_code == 200
            found = response.json()
            assert found["accounts"] == overview["accounts"]
            assert {(row["name"], row["count"]) for row in found["destinations"]} == {
                ("Newsletter", 1), ("letters.example", 2), ("news@letters.example", 2),
                ("Travel", 1), ("Updates", 1),
            }
            assert await mail_filing.list_destinations() == []
            assert await mail_rule.list_rules() == []
            assert await mail_message.setup_counts(["private"]) == {"private": 2}

            folder = (await client.post("/folders", json={"name": "Edited folder", "kind": "folder"})).json()
            label = (await client.post("/folders", json={"name": "TRAVEL", "kind": "label"})).json()
            rule = (await client.post("/rules", json={"name": "Edited rule", "sender_domain": ["letters.example"],
                                                    "folder_id": folder["id"]})).json()
            next_analysis = (await client.get("/setup", params={"analyse": "true"})).json()
            assert {row["name"] for row in next_analysis["destinations"]} == {
                "Newsletter", "news@letters.example", "Updates",
            }
            assert {row["condition"] for row in next_analysis["rules"]} == {"sender_address", "newsletter"}
            assert {row.id for row in await mail_filing.list_destinations()} == {folder["id"], label["id"]}
            assert [row.id for row in await mail_rule.list_rules()] == [rule["id"]]
            assert await mail_rule_run.list_for_rule(rule["id"]) == []

    asyncio.run(run())


def test_setup_counts_and_suggestions_use_only_received_folders(pg_db):
    async def run():
        async with get_session_maker().begin() as session:
            session.add_all([
                MailMessage(account_id="granted", provider_uid="1", folder=folder,
                            sender_address="news@letters.example", labels_json='["Travel"]',
                            list_unsubscribe="<https://letters.example/stop>")
                for folder in ("INBOX", "ARCHIVE", f"{PROVIDER_FOLDER}Projects")
            ])
            session.add_all([
                MailMessage(account_id="granted", provider_uid=str(uid), folder=folder,
                            sender_address=f"mail@{folder.lower()}.example", labels_json=f'["{folder} mail"]',
                            list_unsubscribe="<https://letters.example/stop>")
                for folder in ("SENT", "SPAM", "TRASH", "DRAFTS", "IMAP_DELETED") for uid in range(2)
            ])

        assert await mail_message.setup_mail_stats(["granted"]) == mail_message.SetupMailStats(
            senders=[("news@letters.example", 3)],
            domains=[("letters.example", 3)],
            provider_labels=[("Travel", 3)],
            newsletters=3,
        )
        assert await mail_message.setup_counts(["granted"]) == {"granted": 3}

    asyncio.run(run())


def test_setup_ranked_queries_cap_results_before_returning_to_the_api(pg_db):
    async def run():
        async with get_session_maker().begin() as session:
            session.add_all([
                MailMessage(account_id="granted", provider_uid=f"{n}-{i}", sender_address=f"mail@group-{n:02}.example",
                            labels_json=f'["Group {n:02}"]')
                for n in range(35) for i in range(2)
            ])
        stats = await mail_message.setup_mail_stats(["granted"])
        assert len(stats.senders) == len(stats.domains) == len(stats.provider_labels) == 30
        assert stats.senders[0] == ("mail@group-00.example", 2)
        assert stats.provider_labels[-1] == ("Group 29", 2)

    asyncio.run(run())


def test_setup_sent_samples_require_own_verified_sent_rows_and_bound_the_read(pg_db):
    async def run():
        now = datetime.now(UTC)
        async with get_session_maker().begin() as session:
            for name in ("work", "private", "empty"):
                session.add(MailAccount(id=name, email_address=f"{name}@example.test", provider="imap", auth_type="imap_password"))
            for n in range(3):
                session.add(MailMessage(
                    id=f"sample-{n}", account_id="work", provider_uid=str(n), folder="SENT",
                    sender_address="Work@EXAMPLE.TEST", body_text="sample body", body_html="<p>sample</p>",
                    internal_date=now - timedelta(days=n),
                ))
            session.add_all([
                MailMessage(id="inbox", account_id="work", provider_uid="in", sender_address="work@example.test"),
                MailMessage(id="other-sender", account_id="work", provider_uid="other", folder="SENT",
                            sender_address="other@example.test", internal_date=now),
                MailMessage(id="unverified", account_id="work", provider_uid="old", folder="SENT",
                            sender_address="work@example.test", unverified_connector=True, internal_date=now),
                MailMessage(id="private", account_id="private", provider_uid="private", folder="SENT",
                            sender_address="private@example.test", internal_date=now),
                MailMessage(id="empty-inbox", account_id="empty", provider_uid="empty",
                            sender_address="empty@example.test", internal_date=now),
            ])
        assert await mail_message.setup_sent_accounts(["work", "empty"]) == {"work"}
        samples = await mail_message.setup_sent_mail("work", limit=2, text_chars=6, html_chars=3)
        assert [(row.id, row.text, row.html) for row in samples] == [
            ("sample-0", "sample", "<p>"), ("sample-1", "sample", "<p>"),
        ]
        assert await mail_message.setup_sent_mail("empty", limit=2, text_chars=6, html_chars=3) == []

    asyncio.run(run())


def test_setup_recent_subjects_bounds_and_scopes_to_received_granted_mail(pg_db):
    async def run():
        now = datetime.now(UTC)
        async with get_session_maker().begin() as session:
            session.add_all([
                MailMessage(id="recent-1", account_id="granted", provider_uid="1", folder="INBOX",
                            subject="  First subject  ", internal_date=now),
                MailMessage(id="recent-dup", account_id="granted", provider_uid="2", folder="ARCHIVE",
                            subject="First subject", internal_date=now - timedelta(hours=1)),
                MailMessage(id="recent-2", account_id="granted", provider_uid="3", folder=f"{PROVIDER_FOLDER}Work",
                            subject="Long subject " + "x" * 40, internal_date=now - timedelta(hours=2)),
                MailMessage(id="recent-3", account_id="granted", provider_uid="4", folder="INBOX",
                            subject="Third subject", internal_date=now - timedelta(hours=3)),
                MailMessage(id="blank", account_id="granted", provider_uid="5", folder="INBOX",
                            subject="   ", internal_date=now),
                MailMessage(id="unverified", account_id="granted", provider_uid="6", folder="INBOX",
                            subject="Hidden unverified", unverified_connector=True, internal_date=now),
                MailMessage(id="sent", account_id="granted", provider_uid="7", folder="SENT",
                            subject="Hidden sent", internal_date=now),
                MailMessage(id="trash", account_id="granted", provider_uid="8", folder="TRASH",
                            subject="Hidden trash", internal_date=now),
                MailMessage(id="private", account_id="private", provider_uid="9", folder="INBOX",
                            subject="Hidden private", internal_date=now),
            ])
        subjects = await mail_message.setup_recent_subjects(["granted"], limit=2, max_chars=20)
        assert subjects == ["First subject", "Long subject xxxxxxx"]
        assert await mail_message.setup_recent_subjects([]) == []

    asyncio.run(run())
