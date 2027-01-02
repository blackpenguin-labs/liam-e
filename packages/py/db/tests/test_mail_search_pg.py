"""Live Postgres contracts for the mail text search: what a query finds, what it never returns,
that everything found before the wider matching is still found, and that neither a query nor a
stored value can make the server fail."""

import asyncio
import json
import os
import random
from datetime import UTC, datetime, timedelta

import pytest

pytestmark = pytest.mark.skipif(not os.getenv("RUN_PG_CONTRACT"), reason="RUN_PG_CONTRACT is not set")

NOW = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)


async def _fixture() -> dict[str, str]:
    """Synthetic mail in two accounts and two folders; returns the local IDs by name."""
    from db.accessors import mail_account, mail_message

    first = await mail_account.create_account(provider="imap", auth_type="imap_password", email_address="owner@example.org")
    second = await mail_account.create_account(provider="imap", auth_type="imap_password", email_address="second@example.org")
    mails = {
        "bill": dict(
            account_id=first.id, subject="Stromrechnung Januar", sender="Stadtwerke Beispiel <service@stadtwerke.example>",
            sender_address="service@stadtwerke.example", recipients_json=json.dumps(["anna.schmidt@kunde.example"]),
            cc_json=json.dumps(["buchhaltung@kunde.example"]),
            attachments_json=json.dumps([{"name": "Zählerstand_2026.pdf", "size": 2048, "content_type": "application/pdf"}]),
            body_text="Guten Tag, Ihre Kundennummer lautet AB-12345-XY. Die Abrechnung liegt bei."),
        "offer": dict(
            account_id=first.id, subject="Angebot", sender="Max Mueller <max.mueller@firma.example>",
            sender_address="max.mueller@firma.example", recipients_json=json.dumps(["owner@example.org"]),
            body_text="We keep running the tests before the offer goes out. Viele Grüße"),
        "bake": dict(
            account_id=first.id, subject="Kuchenbasar am Samstag", sender="Schule <info@schule.example>",
            sender_address="info@schule.example", recipients_json=json.dumps(["owner@example.org"]),
            body_text="Bitte Kuchen mitbringen. Die Rechnung für den Strom zahlt der Verein."),
        "archived": dict(
            account_id=first.id, folder="ARCHIVE", subject="Stromrechnung Dezember", sender="Stadtwerke Beispiel <service@stadtwerke.example>",
            sender_address="service@stadtwerke.example", recipients_json=json.dumps(["anna.schmidt@kunde.example"]),
            body_text="Kundennummer AB-12345-XY, max.mueller@firma.example in Kopie."),
        "other": dict(
            account_id=second.id, subject="Stromrechnung Februar", sender="Stadtwerke Beispiel <service@stadtwerke.example>",
            sender_address="service@stadtwerke.example", recipients_json=json.dumps(["anna.schmidt@kunde.example"]),
            attachments_json=json.dumps([{"name": "Zählerstand_2026.pdf", "size": 2048, "content_type": "application/pdf"}]),
            body_text="Kundennummer AB-12345-XY, max.mueller@firma.example in Kopie."),
    }
    ids = {}
    for index, (name, fields) in enumerate(mails.items()):
        row = await mail_message.upsert_message(**{"folder": "INBOX", "provider_uid": str(index),
                                                   "internal_date": NOW - timedelta(hours=index), **fields})
        ids[name] = row.id
    return {**ids, "first": first.id, "second": second.id}


# The search before the wider matching, computed from the columns: what every query must still find.
FORMER = """SELECT id FROM mail_message WHERE to_tsvector('german', coalesce(subject,'') || ' ' || coalesce(sender,'')
            || ' ' || coalesce(body_text,'')) @@ websearch_to_tsquery('german', :query)"""


async def _former(query: str) -> set[str]:
    from db.engine import get_session_maker
    from sqlalchemy import text

    async with get_session_maker()() as session:
        return set(await session.scalars(text(FORMER), {"query": query}))


def _run(scenario):
    async def run():
        from db import engine

        try:
            await scenario()
        finally:
            await engine.dispose_engine()

    asyncio.run(run())


def test_chat_search_pages_all_matches_after_sender_date_and_grant_filters(pg_db):
    async def scenario():
        from api.mail.agent_tools import TurnContext, execute_tool
        from db.accessors import mail_account, mail_message
        from db.engine import get_session_maker

        primary = await mail_account.create_account(provider="imap", auth_type="imap_password", email_address="owner@example.org")
        excluded = await mail_account.create_account(provider="imap", auth_type="imap_password", email_address="excluded@example.org")
        now = datetime.now(UTC)
        end = (now - timedelta(days=1)).replace(hour=23, minute=59, second=59, microsecond=999999)
        matching = []
        async with get_session_maker().begin() as session:
            async def add(uid, **fields):
                settings = dict(account_id=primary.id, folder="INBOX", sender_address="billing@example.org",
                                subject="Monthly invoice", internal_date=end, session=session)
                return await mail_message.upsert_message(provider_uid=uid, **{**settings, **fields})

            for index in range(55):
                row = await add(str(index), internal_date=end - timedelta(hours=index // 30))
                matching.append((row.internal_date, row.id))
            undated = [(await add(f"undated-{index}", internal_date=None, subject="Undated invoice")).id
                       for index in range(3)]
            for index in range(55):
                await add(f"new-{index}", internal_date=end + timedelta(microseconds=1))
            await add("old", internal_date=now - timedelta(days=40))
            await add("other-sender", sender_address="other-billing@example.org")
            await add("other-subject", subject="Monthly report")
            await add("other-grant", account_id=excluded.id)
            await add("unverified", unverified_connector=True)
            await add("archived", folder="ARCHIVE")

        ctx = TurnContext("chat", None, now.date(), account_ids=[primary.id])
        filters = {"query": "invoice", "sender_address": "BILLING@example.org", "since_days": 30,
                   "until_date": end.date().isoformat(), "limit": 50}

        async def page(arguments):
            return json.loads((await execute_tool("search_messages", arguments, ctx)).content)

        first = await page(filters)
        assert first["has_more"] and len(first["untrusted_mails"]) == 50
        follow = {**filters, "cursor": first["next_cursor"]}
        second = await page(follow)
        assert await page(follow) == second
        assert not second["has_more"] and second["next_cursor"] is None
        assert [mail["id"] for mail in first["untrusted_mails"] + second["untrusted_mails"]] == [
            row_id for _, row_id in sorted(matching, reverse=True)
        ]

        # A null date still has a stable keyset position when no date filters are used.
        undated_filter = {"query": "undated", "limit": 1}
        current = await page(undated_filter)
        seen = []
        for _ in range(3):
            seen.extend(mail["id"] for mail in current["untrusted_mails"])
            if not current["has_more"]:
                break
            current = await page({**undated_filter, "cursor": current["next_cursor"]})
        assert seen == sorted(undated, reverse=True)
        assert current["next_cursor"] is None

    _run(scenario)


def test_chat_classification_search_filters_before_paging_and_preserves_scope(pg_db):
    async def scenario():
        from api.mail.agent_tools import TurnContext, execute_tool
        from db.accessors import mail_account
        from db.engine import get_session_maker
        from db.models.mail_classification import MailClassification
        from db.models.mail_message import MailMessage

        primary, excluded = [await mail_account.create_account(
            provider="imap", auth_type="imap_password", email_address=f"{account}@example.org",
        ) for account in ("owner", "excluded")]
        records = (
            ("outside", "invoice", ["tax"], {"account_id": excluded.id}),
            ("unverified", "invoice", ["tax"], {"unverified_connector": True}),
            ("legacy", None, [], {}),
            ("first", "invoice", ["receipt", "tax"], {}),
            ("order", "order", ["tax"], {}),
            ("second", "invoice", ["tax"], {}),
            ("untagged", "invoice", [], {}),
            ("sent", "invoice", ["tax"], {"folder": "SENT"}),
            ("read", "invoice", ["tax"], {"is_read": True}),
        )
        ids = {}
        async with get_session_maker().begin() as session:
            for index, (name, category, tags, overrides) in enumerate(records):
                fields = dict(account_id=primary.id, folder="INBOX", provider_uid=name, subject="December",
                              sender_address="billing@example.org", internal_date=NOW - timedelta(days=index))
                row = MailMessage(**{**fields, **overrides})
                session.add(row)
                ids[name] = row.id
                if category:
                    session.add(MailClassification(message_id=row.id, category=category, tags=tags, model="test-only"))

        ctx = TurnContext("chat", None, NOW.date(), account_ids=[primary.id])

        async def page(**filters):
            return json.loads((await execute_tool("search_messages", filters, ctx)).content)

        def mail_ids(result):
            return [mail["id"] for mail in result["untrusted_mails"]]

        unfiltered = await page()
        assert mail_ids(unfiltered) == [ids[name] for name in ("legacy", "first", "order", "second", "untagged", "read")]
        assert "classified_only" not in unfiltered
        legacy = unfiltered["untrusted_mails"][0]
        assert legacy["category"] is None and legacy["tags"] == []

        invoices = await page(category="invoice")
        assert invoices["classified_only"] is True
        assert mail_ids(invoices) == [ids[name] for name in ("first", "second", "untagged", "read")]
        assert mail_ids(await page(tag="tax")) == [ids[name] for name in ("first", "order", "second", "read")]
        empty = await page(category="travel", tag="tax")
        assert empty["classified_only"] and not mail_ids(empty)

        filters = dict(query="December", sender_address="BILLING@example.org", unread_only=True, tag="tax", limit=1)
        first = await page(**filters)
        assert first["has_more"] and mail_ids(first) == [ids["first"]]
        assert first["untrusted_mails"][0]["tags"] == ["receipt", "tax"]
        second = await page(**filters, cursor=first["next_cursor"])
        third = await page(**filters, cursor=second["next_cursor"])
        assert second["classified_only"] and third["classified_only"]
        assert mail_ids(second) == [ids["order"]] and mail_ids(third) == [ids["second"]]
        assert not third["has_more"] and third["next_cursor"] is None
        assert await page(**filters, cursor=second["next_cursor"]) == third
        for changed in ({}, {"tag": "receipt"}, {"tag": "tax", "category": "invoice"}):
            assert await page(cursor=first["next_cursor"], **changed) == {"error": "invalid_arguments"}
        combined = await page(**filters, category="invoice")
        assert mail_ids(combined) == [ids["first"]]
        assert mail_ids(await page(**filters, category="invoice", cursor=combined["next_cursor"])) == [ids["second"]]
        assert await page(**filters, account_id=excluded.id) == {"error": "account_out_of_scope"}

    _run(scenario)


def test_chat_thread_reads_only_verified_members_of_the_anchors_account(pg_db):
    async def scenario():
        from api.mail import connector_mailbox
        from api.mail.agent_tools import CHAT_THREAD_LIMIT, TurnContext, execute_tool
        from db.accessors import mail_account, mail_message, mail_sync_state

        primary = await mail_account.create_account(provider="gmail", auth_type="mistral_connector", email_address="owner@example.org")
        other = await mail_account.create_account(provider="imap", auth_type="imap_password", email_address="other@example.org")

        async def add(uid, **fields):
            defaults = dict(account_id=primary.id, folder="INBOX", thread_id="one-thread", body_text="x" * 2500)
            return await mail_message.upsert_message(provider_uid=uid, **{**defaults, **fields})

        cursor = connector_mailbox.encode(("named", "anchor", "proof"), "15")
        proof = await mail_sync_state.save_state(account_id=primary.id, cursor="15", connector_cursor=cursor, connector_verified=True)
        async with mail_sync_state.sync_transaction(primary.id, proof, verified=True) as (session, _):
            visible = [await add(str(index), internal_date=NOW + timedelta(hours=index), session=session,
                                 folder="SENT" if index == 1 else "INBOX") for index in range(CHAT_THREAD_LIMIT + 1)]
            threadless = await add("no-thread", thread_id="", session=session)
        hidden = await add("unverified", internal_date=NOW - timedelta(days=1))
        outside = await add("other-account", account_id=other.id, internal_date=NOW - timedelta(days=1))
        ctx = TurnContext("chat", None, NOW.date(), account_ids=[primary.id])

        async def call(tool, row, **args):
            return json.loads((await execute_tool(tool, {"message_id": row.id, **args}, ctx)).content)

        page = await call("get_thread", visible[-1])
        assert page.get("has_more") is True, page
        assert [mail["id"] for mail in page["untrusted_mails"]] == [row.id for row in visible[:CHAT_THREAD_LIMIT]]
        assert all(mail["body_truncated"] and len(mail["body_text"]) == 2000 for mail in page["untrusted_mails"])
        for row in (hidden, outside, threadless):
            assert await call("get_thread", row) == {"error": "thread_not_found"}
        for row in (hidden, outside):
            assert await call("get_message", row) == {"error": "message_not_found"}
            assert await call("read_attachment", row, index=0) == {"error": "attachment_not_found"}
        ctx.account_ids.append(other.id)
        assert [mail["id"] for mail in (await call("get_thread", outside))["untrusted_mails"]] == [outside.id]

    _run(scenario)


def test_search_finds_address_parts_word_beginnings_parts_of_words_recipients_and_attachments(pg_db):
    async def scenario():
        from db.accessors import mail_message as m

        ids = await _fixture()

        async def found(query):
            return [row.id for row in await m.list_page(account_ids=[ids["first"]], query=query)]

        expected = {
            # Parts of an address, in the sender and in the body.
            "max.mueller": ["offer"], "firma.example": ["offer"], "mueller": ["offer"], "Max.Mueller@Firma.Example": ["offer"],
            # The beginning of a word, also in English text.
            "Strom": ["bill", "bake"], "Stromrech": ["bill"], "run": ["offer"], "Kund": ["bill"],
            # A part inside a compound word, from three characters.
            "Rechn": ["bill", "bake"], "rechnung": ["bill", "bake"], "basar": ["bake"],
            # A part of a hyphenated code.
            "12345": ["bill"], "AB-12345": ["bill"], "ab-12345-xy": ["bill"], "123": ["bill"],
            # Recipient and Cc, whole or in parts.
            "anna.schmidt@kunde.example": ["bill"], "anna.schmidt": ["bill"], "buchhaltung@kunde.example": ["bill"], "buchhalt": ["bill"],
            # An attachment name, whole or in parts, with its umlaut.
            "Zählerstand_2026.pdf": ["bill"], "zählerstand": ["bill"], "Zähler": ["bill"], "stand_2026": [],
            # The sender address is searchable by its domain.
            "stadtwerke.example": ["bill"], "schule.example": ["bake"],
            # Several terms must all match, each in its own way.
            "Strom Zähler": ["bill"], "Rechn max.mueller": [], "run offer": ["offer"],
        }
        for query, names in expected.items():
            assert await found(query) == [ids[name] for name in names], query

    _run(scenario)


def test_search_keeps_whole_word_matches_phrases_and_exclusions(pg_db):
    async def scenario():
        from db.accessors import mail_message as m
        from db.engine import get_session_maker
        from sqlalchemy import select
        from db.models.mail_message import MailMessage

        ids = await _fixture()
        names = {value: key for key, value in ids.items()}

        async def found(query):
            async with get_session_maker()() as session:
                rows = await session.scalars(select(MailMessage.id).where(await m._text_matches(query)))
                return {names[row] for row in rows}

        async def former(query):
            return {names[row] for row in await _former(query)}

        # Whatever the former matcher found is still found.
        before = {
            "Stromrechnung": {"bill", "archived", "other"}, "Rechnungen": {"bake"}, "rechnung strom": {"bake"},
            '"Abrechnung liegt"': {"bill"}, '"liegt Abrechnung"': set(), "Stromrechnung -Januar": {"archived", "other"},
            'Kuchen -"Abrechnung liegt"': {"bake"}, "Januar or Samstag": {"bill", "bake"}, "die Rechnung": {"bake"},
            "max.mueller@firma.example": {"offer", "archived", "other"}, '"AB-12345-XY"': {"bill", "archived", "other"},
            "die": set(), "Unbekanntes": set(),
        }
        for query, expected in before.items():
            assert await former(query) == expected, query
            assert await found(query) >= expected, query
        # A quoted phrase stays exact and an excluded term stays excluded, also for the wider matching.
        assert await found('"Abrechnung liegt"') == {"bill"}
        assert await found('"liegt Abrechnung"') == set()
        assert await found('"max.mueller"') == {"offer", "archived", "other"}
        assert await found('"firma mueller"') == set()
        assert await found("Strom") == {"bill", "bake", "archived", "other"}
        assert await found("Strom -Januar") == {"bake", "archived", "other"}
        assert await found("Rechn -Kuchen") == {"bill", "archived", "other"}
        assert await found('Strom -"Abrechnung liegt"') == {"bake", "archived", "other"}
        assert await found("Strom - Januar") == {"bake", "archived", "other"}
        assert await found("Zähler or Kuchenb") == {"bill", "other", "bake"}
        # A query of exclusions only keeps its former meaning: everything without the term.
        assert await found("-Januar") == await former("-Januar") == {"offer", "bake", "archived", "other"}
        # A stop word beside other terms is ignored, as before; alone it matches by its letters.
        assert await found("die Stromrech") == {"bill", "archived", "other"}
        assert await found("der Kuchenb") == {"bake"}
        assert await found("vie") == {"offer"}

    _run(scenario)


@pytest.mark.parametrize("query", [
    "&", "|", ":*", "!", "<->", "()", "(", "a:*", "strom:*", "strom & rechnung", "strom | !rechnung", "'", "''", "\\", "\\'",
    '"', '"unbalanced', 'strom "unbalanced', '""', '" "', "-", "--", "- -", "-\"", "or", "or or", "strom or", "- or -",
    "%", "_", "%%%", "100%", "a_b", "';--", "strom'); DROP TABLE mail_message;--", "<b>", "$1", ":x", "{}", "[]", "\x00", "strom\x00rechnung",
    "²", "①②", "ｆｕｌｌ", "🙂", "\u200b", "\t\n", "Ä", "ß", "x" * 5000, "strom " * 200, " ".join(f"t{i}" for i in range(40)),
    '"' * 31, "-" * 50 + "strom", "a" * 3000 + "@example.org", ".".join(["ab"] * 400), "-".join(f"p{i}" for i in range(300)),
    '"' + " ".join(f"w{i}" for i in range(300)) + '"',
    # More exclusion signs than the server's parser holds, wherever it reads them as such.
    "-" * 33 + "strom", "- " * 40 + "strom", "-!" * 40 + "strom", "-(" * 40 + "strom", "strom " + "-" * 40, "strom" + "-" * 60 + "x",
    "a or b " + "-" * 31 + "strom", '"a b"' + "-" * 40 + "strom", "-" * 40 + '"a b"', "x!" + "-!" * 40 + "y", "-\u2003" * 40 + "strom",
    "-\u00a0" * 40 + "strom", "-\t-\n" * 30 + "strom", ("-" * 40 + "strom ") * 8, "-" * 40, "- " * 40, '"' + "-" * 40 + 'strom"',
])
def test_search_never_fails_on_operators_quotes_or_unusual_input(pg_db, query):
    async def scenario():
        from db.accessors import mail_message as m

        ids = await _fixture()
        mine = {ids[name] for name in ("bill", "offer", "bake")}
        filters = m.ProposalSearchFilters(account_ids=[ids["first"]], folder="INBOX", query=query, sender_address=None,
                                          include_retired=False)
        count, sample = await m.proposal_search_preview(filters, limit=10)
        assert count == len(sample) and {row.id for row in sample} <= mine
        assert set(await m.proposal_search_ids(filters)) <= mine
        assert {row.id for row in await m.list_page(account_ids=[ids["first"]], query=query)} <= mine

    _run(scenario)


def test_search_returns_nothing_for_a_term_no_field_holds_and_treats_wildcards_as_text(pg_db):
    async def scenario():
        from db.accessors import mail_message as m

        await _fixture()
        for query in ("Gartenzwerg", "zwerg", "xyz", "99999", "nobody@nowhere.example", "firma.mueller", "example.firma",
                      "%", "_", "S%m", "S_rom", "Str_m", "&", "|", ":*", '"', "application", "pdf2", "content_type", "size"):
            assert await m.list_page(query=query) == [], query
        # Punctuation is no wildcard and no operator; the words around it are searched as text.
        strom = [row.id for row in await m.list_page(query="Strom")]
        assert len(strom) == 3
        for query in ("Strom%", "Strom:*", "%Strom%", "Strom &", "Strom |", "(Strom)", "Strom!"):
            assert [row.id for row in await m.list_page(query=query)] == strom, query
        assert await m.list_page(query="100% Strom") == []

    _run(scenario)


def test_search_only_reads_also_when_the_server_refuses_the_query(pg_db, monkeypatch):
    async def scenario():
        from db.accessors import mail_message as m
        from db.engine import get_engine, get_session_maker
        from sqlalchemy import event
        from sqlalchemy.exc import DBAPIError
        from sqlalchemy.orm import Session

        ids = await _fixture()
        # Never sent: more exclusion signs than are passed on, between spaces only the server knows.
        beyond = "-\u2003" * 40 + "strom"
        # Sent as typed below: "tsquery stack too small" or "tsquery is too complex", by release.
        refused = "-" * 50 + "strom"
        assert m._server_query(beyond) is None and m._server_query(refused) == "--strom"
        statements = []

        def record(conn, cursor, statement, parameters, context, executemany):
            statements.append(statement.lstrip().split(None, 1)[0].upper())

        def filters(query):
            return m.ProposalSearchFilters(account_ids=[ids["first"]], folder="INBOX", query=query, sender_address=None,
                                           include_retired=False)

        engine = get_engine().sync_engine
        event.listen(engine, "before_cursor_execute", record)
        try:
            with monkeypatch.context() as patch:
                patch.setattr(Session, "flush", lambda *args, **kwargs: pytest.fail("a search flushed"))
                for query in ("Strom", "max.mueller", refused, beyond):
                    await m.list_page(account_ids=[ids["first"]], query=query)
                    await m.proposal_search_preview(filters(query), limit=10)
                    await m.proposal_search_ids(filters(query))
                assert await m.list_page(query=beyond) == []
                assert await m.proposal_search_preview(filters(beyond), limit=10) == (0, [])
                async with get_session_maker()() as session:
                    assert await m.proposal_search_ids(filters(beyond), session=session) == []
                # The server's own refusal is a second line of defence: without the shortening
                # above the query reaches the server, which refuses it, and the search finds nothing.
                patch.setattr(m, "_server_query", lambda query: query)
                assert await m.list_page(query=refused) == []
                assert await m.proposal_search_preview(filters(refused), limit=10) == (0, [])
                assert await m.proposal_search_ids(filters(refused)) == []
                # A refusal ended no transaction: the next search on the same pool answers.
                assert len(await m.list_page(account_ids=[ids["first"]], query="Strom")) == 2
                # A caller that holds its own transaction gets the refusal as an error, never a wrong match.
                async with get_session_maker()() as session:
                    with pytest.raises(DBAPIError):
                        await m.proposal_search_ids(filters(refused), session=session)
                    await session.rollback()
            assert statements and set(statements) <= {"SELECT", "ROLLBACK"}
            assert [row.id for row in await m.list_page(account_ids=[ids["first"]], query=refused)] == [ids["bake"]]
        finally:
            event.remove(engine, "before_cursor_execute", record)

    _run(scenario)


def test_an_oversized_exclusion_run_only_discards_its_own_alternative(pg_db):
    async def scenario():
        from db.accessors import mail_message as m
        from db.engine import get_session_maker

        ids = await _fixture()
        account = ids["first"]

        async def found(query):
            hits = {row.id for row in await m.list_page(account_ids=[account], query=query)}
            filters = m.ProposalSearchFilters(account_ids=[account], folder="INBOX", query=query,
                                              sender_address=None, include_retired=False)
            async with get_session_maker().begin() as session:
                assert set(await m.proposal_search_ids(filters, session=session)) == hits
            return hits

        for size in (17, 40):
            long_term = f"ABC:{'-' * size}XYZ"
            assert await found(f"Stromrechnung or {long_term}") == {ids["bill"]}
            assert await found(f"{long_term} or Kuchenb") == {ids["bake"]}
            assert await found(f"Stromrechnung -Januar or {long_term} or Angebot") == {ids["offer"]}
            assert await found(f'"Stromrechnung or Kuchen" {long_term}') == set()
            assert await found(f"Stromrechnung - or {long_term}") == set()
            assert await found(f"{long_term} or or Stromrechnung") == set()

        # PostgreSQL keeps waiting for an operator through punctuation after an operand.
        # With a pending exclusion it instead reads "or" as the operand of the exclusion.
        unsafe = f"ABC:{'-' * 41}XYZ"
        for punctuation in ("!", "&", "|", "(", ")", "<"):
            disjunction = f"Stromrechnung {punctuation} or -Januar"
            conjunction = f"Stromrechnung - {punctuation} or -Januar"
            assert ids["bill"] in await _former(disjunction)
            assert ids["bill"] not in await _former(conjunction)
            assert await found(f"{disjunction} {unsafe}") == {ids["bill"]}
            assert await found(f"{conjunction} {unsafe}") == set()

        uncertain = "-\u2003" * 41 + "Januar"
        assert await found(uncertain) == set()
        assert await found(f"{uncertain} or Kuchenb") == {ids["bake"]}
        assert not await found("-" * 51)
        assert ids["bill"] not in await found("Stromrechnung " + "-" * 51 + "Januar")

    _run(scenario)


def test_multipart_terms_stay_within_one_search_value(pg_db):
    async def scenario():
        from db.accessors import mail_message as m

        fields = {
            "attachment_body": dict(attachments_json=json.dumps([{"name": "Entwurf AB"}]), body_text="12345 beginnt hier"),
            "subject_sender": dict(subject="AB", sender="12345"),
            "sender_body": dict(sender="AB", body_text="12345"),
            "address_recipient": dict(sender_address="AB", recipients_json=json.dumps(["12345"])),
            "recipient_entries": dict(recipients_json=json.dumps(["AB", "", "12345"])),
            "recipient_cc": dict(recipients_json=json.dumps(["AB"]), cc_json=json.dumps(["12345"])),
            "cc_entries": dict(cc_json=json.dumps(["AB", "12345"])),
            "attachment_names": dict(attachments_json=json.dumps([{"name": "Entwurf AB"}, {"name": "12345.pdf"}])),
            "body": dict(body_text="Die Kennung ist AB-12345."),
            "subject": dict(subject="AB-12345"),
            "recipient": dict(recipients_json=json.dumps(["Entwurf AB-12345"])),
            "cc": dict(cc_json=json.dumps(["Entwurf AB-12345"])),
            "attachment": dict(attachments_json=json.dumps([{"name": "AB-12345.pdf"}])),
        }
        ids = {name: (await m.upsert_message(account_id="boundaries", folder="INBOX", provider_uid=name,
                                           **values)).id for name, values in fields.items()}
        expected = {ids[name] for name in ("body", "subject", "recipient", "cc", "attachment")}
        for query in ("AB-12345", '"AB 12345"', '"AB-12345"', '"AB 12345" or Unbekannt'):
            assert {row.id for row in await m.list_page(query=query)} == expected, query
        # Separate terms can still match different fields, even in a query with a phrase.
        assert {row.id for row in await m.list_page(query="AB 12345")} == set(ids.values())
        assert {row.id for row in await m.list_page(query='"AB 12345" Entwurf')} == {ids["cc"], ids["recipient"]}
        excluded = {row.id for row in await m.list_page(query='-"AB 12345"')}
        assert {ids["subject_sender"], ids["sender_body"]} <= excluded
        assert {row.id for row in await m.list_page(query='-"AB-12345"')} == set(ids.values()) - {ids["body"], ids["subject"]}

        # The German fallback also enforces boundaries when widening is disabled by the term cap.
        stemmed = (await m.upsert_message(account_id="boundaries", folder="INBOX", provider_uid="stemmed",
                                          body_text="Rechnungen und Belege")).id
        await m.upsert_message(account_id="boundaries", folder="INBOX", provider_uid="stemmed-split",
                               sender="Rechnungen und", body_text="Belege")
        alternatives = " or ".join([f"unbekannt{i}" for i in range(m.MAX_SEARCH_ITEMS)] + ['"Rechnung und Beleg"'])
        assert [row.id for row in await m.list_page(query=alternatives)] == [stemmed]

    _run(scenario)


def test_colon_codes_stay_within_one_search_value(pg_db):
    async def scenario():
        from db.accessors import mail_message as m

        await m.upsert_message(account_id="codes", folder="INBOX", provider_uid="split",
                               subject="Kunde AB", sender="12345", body_text="Entwurf")
        await m.upsert_message(account_id="codes", folder="INBOX", provider_uid="apart",
                               subject="Kunde AB andere 12345", body_text="Entwurf")
        hit = await m.upsert_message(account_id="codes", folder="INBOX", provider_uid="match",
                                     subject="Kunde:AB_123456", body_text="Entwurf")
        exact = await m.upsert_message(account_id="codes", folder="INBOX", provider_uid="exact",
                                       subject="Kunde AB 12345", body_text="Entwurf")
        for query in ("Kunde:AB_12345", "Entwurf Kunde:AB_12345", "Unbekannt or Kunde:AB_12345"):
            assert {row.id for row in await m.list_page(query=query)} == {hit.id, exact.id}, query
        assert len(await m.list_page(query="Kunde AB 12345")) == 4
        alternatives = " or ".join([f"unbekannt{i}" for i in range(m.MAX_SEARCH_ITEMS)] + ["Kunde:AB_12345"])
        assert [row.id for row in await m.list_page(query=alternatives)] == [exact.id]

    _run(scenario)


def test_colon_codes_with_punctuation_stay_within_one_search_value(pg_db):
    async def scenario():
        from db.accessors import mail_message as m

        await m.upsert_message(account_id="codes-punct", folder="INBOX", provider_uid="split",
                               subject="Kunde AB", sender="12345", body_text="Entwurf")
        hit = await m.upsert_message(account_id="codes-punct", folder="INBOX", provider_uid="match",
                                     subject="Kunde:AB/123456", body_text="Entwurf")
        exact = await m.upsert_message(account_id="codes-punct", folder="INBOX", provider_uid="exact",
                                       subject="Kunde AB 12345", body_text="Entwurf")
        for query in ("Kunde:AB/12345", "Entwurf Kunde:AB/12345", "Unbekannt or Kunde:AB/12345"):
            found = {row.id for row in await m.list_page(query=query)}
            assert found == {hit.id, exact.id}, query

    _run(scenario)


def test_postgres_can_split_a_term_python_treats_as_one_word(pg_db):
    async def scenario():
        from db.accessors import mail_message as m

        assert "ax²by".isalnum()
        fields = {
            "split-fields": dict(subject="ax", sender="by"),
            "split-recipients": dict(recipients_json=json.dumps(["ax", "by"])),
            "one-subject": dict(subject="ax²by"),
            "one-recipient": dict(recipients_json=json.dumps(["ax²by"])),
        }
        ids = {name: (await m.upsert_message(account_id="unicode", folder="INBOX", provider_uid=name,
                                           **values)).id for name, values in fields.items()}
        for query in ("ax²by", '"ax²by"'):
            assert {row.id for row in await m.list_page(query=query)} == {ids["one-subject"], ids["one-recipient"]}

    _run(scenario)


def test_search_never_leaves_the_requested_accounts_and_folder(pg_db):
    async def scenario():
        from db.accessors import mail_account, mail_message as m
        from db.engine import get_session_maker
        from db.models.mail_account import MailAccount

        ids = await _fixture()
        queries = ("Strom", "Rechn", "12345", "max.mueller", "firma.example", "anna.schmidt@kunde.example", "Zählerstand_2026.pdf",
                   "Stromrechnung", '"Kundennummer AB-12345-XY"', "Strom -Januar", "Strom or Kuchen")

        def filters(query, accounts, folder="INBOX", **extra):
            return m.ProposalSearchFilters(account_ids=accounts, folder=folder, query=query, sender_address=None,
                                           include_retired=False, **extra)

        inbox = {ids[name] for name in ("bill", "offer", "bake")}
        for query in queries:
            assert {row.id for row in await m.list_page(account_ids=[ids["first"]], query=query)} <= inbox, query
            assert {row.id for row in await m.list_page(account_ids=[ids["first"]], folder="ARCHIVE", query=query)} <= {ids["archived"]}, query
            assert {row.id for row in await m.list_page(account_ids=[ids["second"]], query=query)} <= {ids["other"]}, query
            assert await m.list_page(account_ids=[], query=query) == [], query
            assert await m.list_page(folder="TRASH", query=query) == [], query
            assert set(await m.proposal_search_ids(filters(query, [ids["first"]]))) <= inbox, query
            assert set(await m.proposal_search_ids(filters(query, [ids["second"]]))) <= {ids["other"]}, query
            assert set(await m.proposal_search_ids(filters(query, [ids["first"]], folder="ARCHIVE"))) <= {ids["archived"]}, query
            assert await m.proposal_search_ids(filters(query, [])) == [], query
            assert await m.proposal_search_ids(filters(query, ["unknown"])) == [], query
        # The wider matching does not loosen the other filters of a search card.
        assert await m.proposal_search_ids(filters("Strom", [ids["first"], ids["second"]])) == sorted(
            ids[name] for name in ("bill", "bake", "other"))
        assert await m.proposal_search_ids(filters("Strom", [ids["first"]], is_read=True)) == []
        only = m.ProposalSearchFilters(account_ids=[ids["first"]], folder="INBOX", query="Strom",
                                       sender_address="INFO@schule.example", include_retired=False)
        assert await m.proposal_search_ids(only) == [ids["bake"]]
        # Mail of an inactive account and unverified connector mail stay out.
        async with get_session_maker().begin() as session:
            (await session.get(MailAccount, ids["second"])).is_active = False
        assert await m.proposal_search_ids(filters("Strom", [ids["first"], ids["second"]])) == sorted(
            ids[name] for name in ("bill", "bake"))
        await m.upsert_message(account_id=ids["first"], folder="INBOX", provider_uid="unverified", subject="Stromrechnung März",
                               unverified_connector=True)
        assert set(await m.proposal_search_ids(filters("Strom", [ids["first"]]))) == {ids["bill"], ids["bake"]}
        assert len(await m.list_page(account_ids=[ids["first"]], query="Strom", chat_only=True)) == 2
        assert (await mail_account.get_account(ids["first"])).is_active

    _run(scenario)


def test_a_search_card_previews_counts_and_rechecks_the_same_matches(pg_db):
    """A card of today's matcher finds more than one stored before it could show, which is why
    such an older card asks for a new preview (apps/api/tests/test_chat_proposals.py)."""
    async def scenario():
        from db.accessors import mail_message as m
        from db.engine import get_session_maker

        ids = await _fixture()
        inbox = {ids[name] for name in ("bill", "offer", "bake")}

        def filters(query):
            return m.ProposalSearchFilters(account_ids=[ids["first"]], folder="INBOX", query=query, sender_address=None,
                                           include_retired=False)

        count, sample = await m.proposal_search_preview(filters("Strom"), limit=10)
        assert (count, {row.id for row in sample}) == (2, {ids["bill"], ids["bake"]})
        assert await m.proposal_search_ids(filters("Strom")) == sorted([ids["bill"], ids["bake"]])
        assert await _former("Strom") & inbox == {ids["bake"]}
        for query in ("Stromrech", "12345", "max.mueller", "firma.example", "anna.schmidt@kunde.example", "Zählerstand_2026.pdf",
                      "Zählerstand", "buchhaltung@kunde.example"):
            assert not await _former(query) & inbox, query
            found = await m.proposal_search_ids(filters(query))
            count, sample = await m.proposal_search_preview(filters(query), limit=10)
            assert len(found) == count == 1 and [row.id for row in sample] == found, query
        # The batch recheck of a running card applies the same matching to exactly the given mail.
        everything = sorted(inbox)
        assert await m.proposal_search_ids(filters("Strom"), ids=everything) == sorted([ids["bill"], ids["bake"]])
        assert await m.proposal_search_ids(filters("Strom"), ids=[ids["offer"], ids["bake"]]) == [ids["bake"]]
        async with get_session_maker().begin() as session:
            assert await m.proposal_search_ids(filters("Strom"), ids=everything, session=session) == sorted([ids["bill"], ids["bake"]])

    _run(scenario)


def test_an_excluded_term_only_excludes_what_it_excluded_before(pg_db):
    """``-term`` looks at subject, sender and body, as it always did. A name that stands only in
    Cc, in the recipients or in an attachment name does not hide mail a query found before."""
    async def scenario():
        from db.accessors import mail_message as m

        account = "exclusion-account"
        rows = {
            "cc": dict(subject="Stromrechnung März", cc_json=json.dumps(["Jörg Beispiel <joerg@kunde.example>"])),
            "to": dict(subject="Stromrechnung April", recipients_json=json.dumps(["Jörg Beispiel <joerg@kunde.example>"])),
            "file": dict(subject="Stromrechnung Mai", attachments_json=json.dumps([{"name": "Jörg Notizen.pdf", "size": 1}])),
            "body": dict(subject="Stromrechnung Juni", body_text="Viele Grüße, Jörg"),
            "sender": dict(subject="Stromrechnung Juli", sender="Jörg Beispiel <joerg@kunde.example>", sender_address="joerg@kunde.example"),
            "plain": dict(subject="Stromrechnung August"),
        }
        ids = {}
        for index, (name, fields) in enumerate(rows.items()):
            ids[name] = (await m.upsert_message(account_id=account, folder="INBOX", provider_uid=str(index),
                                                internal_date=NOW - timedelta(hours=index), **fields)).id
        names = {value: key for key, value in ids.items()}

        async def found(query):
            return {names[row.id] for row in await m.list_page(account_ids=[account], query=query)}

        kept = {"cc", "to", "file", "plain"}
        for query in ("Stromrechnung -Jörg", "Stromrechnung -jörg", 'Stromrechnung -"Jörg"', "-Jörg Stromrechnung", "-Jörg"):
            assert {names[row] for row in await _former(query)} == kept, query
            assert await found(query) == kept, query
        # The wider matching excludes the same way, so a part of a word and a whole word agree.
        for query in ("Stromrech -Jörg", "rechnung -Jörg", "Strom -Jörg -Juni"):
            assert await found(query) == kept, query
        assert await found("Stromrechnung -Beispiel") == {"cc", "to", "file", "body", "plain"}
        # The fields themselves are searched: the name finds every mail that holds it anywhere.
        assert await found("Jörg") == {"cc", "to", "file", "body", "sender"}
        assert await found("Stromrechnung Jörg") == {"cc", "to", "file", "body", "sender"}

    _run(scenario)


def test_exclusion_signs_in_a_row_keep_their_meaning_at_any_length(pg_db):
    """The server's parser holds 32 waiting operators. A run of exclusion signs is cut down to what
    it means before the query is sent, so a long run finds what a short one of the same kind finds."""
    async def scenario():
        from db.accessors import mail_message as m

        ids = await _fixture()
        names = {value: key for key, value in ids.items()}

        async def found(query):
            return {names[row.id] for row in await m.list_page(account_ids=[ids["first"]], query=query)}

        excluded, wanted = await found("Stromrechnung -Januar"), await found("Stromrechnung Januar")
        assert (excluded, wanted) == (set(), {"bill"})
        assert await found("Kuchen -Januar") == {"bake"} and await found("-Januar") == {"offer", "bake"}
        for count in (1, 2, 3, 4, 15, 16, 29, 30, 31, 32, 33, 34, 51, 64, 200, 201):
            odd = count % 2 == 1
            for run in ("-" * count, "- " * count, "-!" * count, " -\t(" * count):
                assert await found(f"Stromrechnung {run}Januar") == (excluded if odd else wanted), (count, run)
                assert await found(f"Kuchen {run}Januar") == ({"bake"} if odd else set()), (count, run)
                assert await found(f"{run}Januar") == ({"offer", "bake"} if odd else {"bill"}), (count, run)
                assert await found(f'Kuchen {run}"Abrechnung liegt"') == ({"bake"} if odd else set()), (count, run)
            # Up to the parser's limit the server itself says the same about the query as typed.
            if count <= 29:
                for query in (f"Stromrechnung {'-' * count}Januar", f"{'- ' * count}Januar", f"Kuchen or Angebot {'-' * count}Januar"):
                    assert await found(query) >= {names[row] for row in await _former(query) if names[row] in ("bill", "offer", "bake")}, query
                    assert m._server_query(query).count("-") <= 2
        # Signs inside quotes and inside a word are text, never operators, and stay as typed.
        for query in ('"AB-12345-XY"', "AB-12345-XY", "AB--12345", '"Kundennummer - lautet"', "max.mueller@firma.example", "e-mail -- x"):
            assert m._server_query(query) == query
        assert m._server_query("a " + "-" * 7 + "b - c --d") == "a -b - c --d"
        assert m._server_query('"a ---- b" ----c "' + "-" * 40) == '"a ---- b" --c "' + "-" * 40
        assert m._server_query("x" + "-" * 60 + "y") == "x" + "-" * 60 + "y"
        assert m._server_query("-\u2003" * 16 + "x") == "-\u2003" * 16 + "x" and m._server_query("-\u2003" * 17 + "x") is None

    _run(scenario)


def test_the_search_index_follows_every_write_and_is_never_loaded(pg_db):
    async def scenario():
        from db.accessors import mail_message as m
        from db.engine import get_session_maker
        from sqlalchemy import text

        ids = await _fixture()
        assert [row.id for row in await m.list_page(query="Kuchenb")] == [ids["bake"]]
        assert [row.id for row in await m.list_page(query='"Kuchen mitbringen"')] == [ids["bake"]]
        await m.set_body(ids["bake"], body_version=1, body_text="Der Waffeltag fällt aus", snippet="Waffeltag")
        assert await m.list_page(query="mitbringen") == []
        assert await m.list_page(query='"Kuchen mitbringen"') == []
        assert [row.id for row in await m.list_page(query='"Waffeltag fällt aus"')] == [ids["bake"]]
        assert [row.id for row in await m.list_page(query="Waffel")] == [ids["bake"]]
        refreshed = await m.upsert_message(
            account_id=ids["first"], folder="INBOX", provider_uid="1", subject="Angebot", sender="Erika Beispiel <erika@firma.example>",
            sender_address="erika@firma.example", recipients_json=json.dumps(["Jörg Müller <joerg@example.net>"]),
            cc_json="not json", attachments_json=json.dumps([{"name": "Übersicht Q4.xlsx"}, {"id": 7}, "loose", None]),
            body_text="Neuer Text", internal_date=NOW)
        assert refreshed.id == ids["offer"]
        assert await m.list_page(query="max.mueller", account_ids=[ids["first"]]) == []
        for query in ("erika", "Müller", "müll", "joerg@example.net", "joerg.examp", "Übersicht", "übersicht q4", "xlsx", "Q4.xlsx"):
            assert [row.id for row in await m.list_page(query=query)] == [ids["offer"]], query
        assert await m.list_page(query="loose") == []
        # A value that is not JSON is skipped instead of failing the write; the row stays searchable.
        async with get_session_maker().begin() as session:
            await session.execute(text("UPDATE mail_message SET recipients_json = '{broken', attachments_json = '' WHERE id = :id"),
                                  {"id": ids["offer"]})
        assert [row.id for row in await m.list_page(query="erika")] == [ids["offer"]]
        assert await m.list_page(query="joerg") == []
        assert await m.list_page(query="joerg.examp") == []
        # No read loads the generated columns.
        listed = await m.list_page(query="erika")
        loaded = await m.get_message(ids["offer"], include_html=True)
        deferred_columns = {"search_words", "search_parts", "search_terms", "search_body_words", "search_body_parts", "search_json_values"}
        for row in (*listed, loaded, refreshed):
            assert deferred_columns.isdisjoint(row.__dict__)

    _run(scenario)


def test_stored_json_that_jsonb_refuses_never_fails_a_write(pg_db):
    """``IS JSON`` holds for values that do not convert to jsonb: ``\\u0000``, a lone surrogate, a
    number beyond numeric, deep nesting. A generated column that raised on one of them would fail
    the write of its row, and with it a sync. Each such row is written and found by the rest."""
    async def scenario():
        from db.accessors import mail_message as m
        from db.engine import get_session_maker
        from db.models.mail_message import SEARCH_JSON_CHARS, MailMessage
        from sqlalchemy import func, select, text

        account = "json-account"

        async def write(uid, **fields):
            return (await m.upsert_message(account_id=account, folder="INBOX", provider_uid=uid, internal_date=NOW, **fields)).id

        async def found(query):
            return {row.id for row in await m.list_page(account_ids=[account], query=query, limit=200)}

        # What a sync stores for an attachment name with a NUL byte and for an undecodable header.
        nul_name = json.dumps([{"name": "Entwurf\x00Fassung.pdf", "size": 3, "content_type": "application/pdf"}])
        lone_low, lone_high = json.dumps(["Erika \udc80 Beispiel <erika@kunde.example>"]), json.dumps(["\ud83d Jörg <joerg@kunde.example>"])
        assert "\\u0000" in nul_name and "\\udc80" in lone_low and "\\ud83d" in lone_high
        nul = await write("nul", subject="Bericht", attachments_json=nul_name)
        lone = await write("lone", subject="Einladung", recipients_json=lone_low, cc_json=lone_high)
        pair = await write("pair", subject="Gruß", recipients_json=json.dumps(["Anna \U0001F600 Muster <anna@kunde.example>"]))
        number = await write("number", subject="Vertrag", attachments_json='[{"name": "Anlage.pdf", "size": 1e999999}]',
                             cc_json='[1e999999, "kopie@kunde.example"]')
        nested = await write("nested", subject="Schachtel", cc_json='[[["tief@kunde.example"]]]',
                             recipients_json="[" * 30_000 + '"innen@kunde.example"' + "]" * 30_000)
        # A literal backslash in a name, followed by text that only looks like an escape.
        escaped = await write("escaped", subject="Pfad", attachments_json=json.dumps([{"name": 'C:\\u0000\\Ordner "neu".txt'}]))
        many = [f"person{index}@kunde.example" for index in range(5_000)]
        assert len(json.dumps(many)) > 5 * SEARCH_JSON_CHARS
        crowd = await write("crowd", subject="Verteiler", recipients_json=json.dumps(many))

        expected = {
            "Entwurf": {nul}, "Fassung": {nul}, "Bericht": {nul}, "erika@kunde.example": {lone}, "joerg@kunde.example": {lone},
            "Jörg": {lone}, "Erika Beispiel": {lone}, "anna@kunde.example": {pair}, "Muster": {pair}, "Anlage": {number},
            "kopie@kunde.example": {number}, "Vertrag": {number}, "tief@kunde.example": {nested}, "Schachtel": {nested},
            "Ordner": {escaped}, "neu.txt": {escaped}, "person0@kunde.example": {crowd}, "person500@kunde.example": {crowd},
            "Verteiler": {crowd},
            # Beyond the first SEARCH_JSON_CHARS characters of a column nothing is indexed.
            "innen@kunde.example": set(), "person4999@kunde.example": set(),
            # Keys and other values of an attachment are not names.
            "application": set(), "content_type": set(), "size": set(),
        }
        for query, ids in expected.items():
            assert await found(query) == ids, query
        # The same values in an update of a stored row.
        async with get_session_maker().begin() as session:
            await session.execute(text("UPDATE mail_message SET recipients_json = :lone, cc_json = :nested, attachments_json = :nul WHERE id = :id"),
                                  {"lone": lone_low, "nested": "[" * 30_000, "nul": nul_name, "id": pair})
        assert await found("Fassung") == {nul, pair} and await found("erika@kunde.example") == {lone, pair}

        # Arbitrary text in the three columns: fragments of JSON, escapes cut short, quotes that never close.
        rng = random.Random(360)
        pieces = ['"', "\\", "u", "0", "00", "d8", "DC", "e", "{", "}", "[", "]", ",", ":", " ", "a", "name", '"name"', "1e999999",
                  "\\u0000", "\\ud83d", "\\ude00", "\\\\", '\\"', "\n", "ä", "\U0001F600", "-", ".", "@", "null", "\\n", "\\x", "\\u00e4",
                  "\x7f", "\t", "%", "'"]
        values = ["".join(rng.choice(pieces) for _ in range(rng.randrange(60))) for _ in range(1_500)]
        letters = ["a", "ä", "\x00", "\ud83d", "\ude00", "\U0001F600", '"', "\\", "name", " ", ".", "\n", "u0000", "\\u0000", ":", ","]
        for _ in range(500):
            names = ["".join(rng.choice(letters) for _ in range(rng.randrange(12))) for _ in range(rng.randrange(5))]
            values.append(json.dumps(names))
            values.append(json.dumps([{"name": name, "size": 10 ** rng.randrange(400)} for name in names]))
        async with get_session_maker().begin() as session:
            session.add_all(MailMessage(account_id="fuzz", provider_uid=str(index), recipients_json=value, cc_json=values[-1 - index],
                                        attachments_json=values[index * 7 % len(values)]) for index, value in enumerate(values))
        async with get_session_maker()() as session:
            indexed = await session.scalar(select(func.count()).where(
                MailMessage.account_id == "fuzz", MailMessage.search_words.is_not(None), MailMessage.search_parts.is_not(None),
                MailMessage.search_terms.is_not(None)))
        assert indexed == len(values) == 2_500

    _run(scenario)


def test_search_orders_by_date_and_pages_like_the_unfiltered_list(pg_db):
    async def scenario():
        from db.accessors import mail_message as m

        ids = await _fixture()
        rows = await m.list_page(query="Strom")
        assert [row.id for row in rows] == [ids[name] for name in ("bill", "bake", "other")]
        first = await m.list_page(query="Strom", limit=2)
        assert [row.id for row in first] == [ids["bill"], ids["bake"]]
        rest = await m.list_page(query="Strom", limit=2, before=(first[-1].internal_date, first[-1].id))
        assert [row.id for row in rest] == [ids["other"]]
        _, sample = await m.proposal_search_preview(m.ProposalSearchFilters(
            account_ids=[ids["first"], ids["second"]], folder="INBOX", query="Strom", sender_address=None, include_retired=False), limit=2)
        assert [row.id for row in sample] == [ids["bill"], ids["bake"]]

    _run(scenario)


def test_codes_and_phrases_match_throughout_stored_bodies(pg_db):
    async def scenario():
        from db.accessors import mail_account, mail_message as m

        account = await mail_account.create_account(provider="imap", auth_type="imap_password", email_address="search@example.org")
        filler = "wort " * 20_000
        terms = "AB-98765-XY Schlussformel hinten Rechnungen und Belege"
        bodies = {
            "early": terms + " " + filler,
            "late": filler + terms,
            "split": filler + "AB andere 98765 andere XY Rechnungen andere und Belege",
            # The stored vector clamps every position from 16383 onward to 16383.
            "at-limit": "wort " * 16_381 + "Schlussformel " + filler + "hinten",
            "code-at-limit": "wort " * 16_380 + "AB 98765 " + filler + "Xylophon",
        }
        ids = {name: (await m.upsert_message(account_id=account.id, folder="INBOX", provider_uid=name,
                                            body_text=body, internal_date=NOW)).id for name, body in bodies.items()}
        await m.upsert_message(account_id=account.id, folder="TRASH", provider_uid="trash", body_text=bodies["late"])

        async def found(query):
            return {row.id for row in await m.list_page(account_ids=[account.id], query=query)}

        expected = {ids["early"], ids["late"]}
        for query in ("AB-98765-XY", "AB-98765-X", '"Schlussformel hinten"', '"Rechnung und Beleg"'):
            assert await found(query) == expected, query
        assert await found('wort -"Rechnung und Beleg"') == {ids["split"], ids["at-limit"], ids["code-at-limit"]}
        filters = m.ProposalSearchFilters(account_ids=[account.id], folder="INBOX", query='"Rechnung und Beleg"',
                                          sender_address=None, include_retired=False)
        assert set(await m.proposal_search_ids(filters)) == expected
        # A body reread can move the match across the position limit.
        await m.set_body(ids["late"], body_version=1, body_text=bodies["split"])
        assert await found('"Schlussformel hinten"') == {ids["early"]}
        await m.set_body(ids["late"], body_version=2, body_text="wort " * 16_381 + terms)
        assert await found("AB-98765-XY") == expected

    _run(scenario)


def test_codes_and_phrases_find_occurrences_after_the_per_lexeme_position_cap(pg_db):
    async def scenario():
        from db.accessors import mail_message as m

        filler = "Rechnungen " * 255 + "Xylophon " * 255
        bodies = {
            "adjacent": filler + " Rechnungen und Belege AB 98765 Xylophon",
            "split": filler + " Rechnungen und andere Belege AB 98765 andere Xylophon",
            "capped-in-header": "Rechnungen und Belege AB 98765 Xylophon",
        }
        ids = {name: (await m.upsert_message(account_id="repeated", folder="INBOX", provider_uid=name,
                                            subject=filler if name == "capped-in-header" else "",
                                            body_text=body, internal_date=NOW)).id for name, body in bodies.items()}
        for query in ('"Rechnungen und Belege"', '"Rechnung und Beleg"', "AB-98765-XY"):
            assert {row.id for row in await m.list_page(query=query)} == {ids["adjacent"], ids["capped-in-header"]}, query
        assert [row.id for row in await m.list_page(query='Xylophon -"Rechnung und Beleg"')] == [ids["split"]]

    _run(scenario)


def test_long_bodies_with_uncapped_search_terms_use_the_stored_positions(pg_db, monkeypatch):
    async def scenario():
        from db.accessors import mail_message as m
        from sqlalchemy import func

        # A long body with few positions and no cap on a term used in either query.
        filler = " ".join(f"wort{index:05}" for index in range(2_000))
        assert len(filler.encode()) > 16_384
        bodies = {
            "adjacent": filler + " Schlussformel hinten AB 98765 Xylophon",
            "split": filler + " wiederholt" * 260 + " Schlussformel ganz hinten AB 98765 andere Xylophon",
        }
        ids = {name: (await m.upsert_message(account_id="uncapped", folder="INBOX", provider_uid=name,
                                            body_text=body, internal_date=NOW)).id for name, body in bodies.items()}

        def unexpected_parse(words, distances, value, *, config):
            # A row-dependent error proves the fallback was skipped at execution time.
            size = func.octet_length(value)
            return 1 / (size - size) == 1

        monkeypatch.setattr(m, "_body_phrase_from_tokens", unexpected_parse)
        for query in ('"Schlussformel hinten"', "AB-98765-XY"):
            assert [row.id for row in await m.list_page(query=query)] == [ids["adjacent"]], query

    _run(scenario)


def test_a_very_long_body_keeps_addresses_and_single_words_searchable(pg_db):
    async def scenario():
        from db.accessors import mail_message as m

        # More words than a tsvector has positions (16383), each distinct, up to the sync limit.
        body = " ".join(f"wort{index}" for index in range(20_000)) + " Schlussformel ganz hinten"
        assert len(body) <= 200_000
        row = await m.upsert_message(account_id="a", folder="INBOX", provider_uid="long", subject="Vertrag zur Verlängerung",
                                     sender="Max Mueller <max.mueller@firma.example>", sender_address="max.mueller@firma.example",
                                     recipients_json=json.dumps(["anna.schmidt@kunde.example"]), body_text=body, internal_date=NOW)
        for query in ("max.mueller", "firma.example", "anna.schmidt", '"Vertrag zur Verlängerung"', "wort19999", "wort1999",
                      "Schlussform", "formel", "ort1234"):
            assert [found.id for found in await m.list_page(query=query)] == [row.id], query
        dense = await m.upsert_message(account_id="a", folder="INBOX", provider_uid="dense", body_text=" ".join(
            f"{index:x}" for index in range(40_000))[:200_000], internal_date=NOW)
        assert [found.id for found in await m.list_page(query="9c3f")] == [dense.id]

    _run(scenario)


def test_unread_cleanup_pages_verified_groups_and_rechecks_entire_senders(pg_db):
    async def scenario():
        from api.mail.agent_tools import TurnContext, execute_tool
        from db.accessors import mail_account, mail_message as m
        from db.engine import get_session_maker
        from db.models.mail_insight import MailInsight
        from db.models.mail_message import MailMessage

        account, other = [await mail_account.create_account(
            provider="imap", auth_type="imap_password", email_address=f"{name}@example.org"
        ) for name in ("owner", "other")]
        addresses = [f"sender{i:02}@example.org" for i in range(60)]
        rows = [MailMessage(account_id=account.id, provider_uid=str(i), subject=f"Subject {i}",
                            sender_address=addresses[i % 60], internal_date=NOW - timedelta(minutes=i),
                            list_unsubscribe="<https://news.example.org/leave>" if i == 0 else "",
                            is_flagged=i == 2) for i in range(500)]
        read = MailMessage(account_id=account.id, sender_address=addresses[0], provider_uid="read", is_read=True)
        async with get_session_maker().begin() as session:
            session.add_all(rows + [read,
                MailInsight(message_id=rows[1].id, deadline=NOW.date(), model="test-only"),
                MailInsight(message_id=rows[3].id, needs_reply=True, model="test-only"),
                MailMessage(account_id=account.id, sender_address=addresses[0], provider_uid="hidden",
                            unverified_connector=True, is_flagged=True),
                MailMessage(account_id=other.id, sender_address=addresses[0], provider_uid="outside"),
                MailMessage(account_id=account.id, sender_address=addresses[0], provider_uid="archive", folder="ARCHIVE"),
            ])

        ctx = TurnContext("chat", account.id, NOW.date(), account_ids=[account.id, other.id],
                          allowed_tools=("inbox_overview",))
        arguments = {"limit": 17}
        groups = []
        while True:
            result = json.loads((await execute_tool("inbox_overview", arguments, ctx)).content)
            assert result["sender_count"] == 60 and result["missing_insights"] == 498
            groups.extend(result["untrusted_senders"])
            if not result["next_cursor"]:
                break
            arguments["cursor"] = result["next_cursor"]
        assert [row["address"] for row in groups] == addresses
        assert {row["account_id"] for row in groups} == {account.id}
        assert [row["unread"] for row in groups] == [9] * 20 + [8] * 40
        assert groups[0]["total"] == 10 and groups[0]["usable_unsubscribe"] is True
        assert groups[0]["subjects"] == ["Subject 0", "Subject 60", "Subject 120"]
        assert groups[0]["attention"] == 0 and groups[1]["deadlines"] == 1
        assert groups[2]["flagged"] == 1 and groups[3]["needs_reply"] == 1
        assert groups[1]["attention_ids"] == [rows[1].id]
        filters = m.ProposalSearchFilters([account.id], "INBOX", "", None, False, is_read=False,
                                          sender_addresses=tuple(addresses[:5]))
        counts, sample = await m.proposal_sender_preview(filters, limit=5)
        assert counts == {addresses[0]: 9, addresses[4]: 9}
        assert [mail.id for mail in sample] == [rows[i].id for i in (0, 4, 60, 64, 120)]
        ids = await m.proposal_search_ids(filters)
        assert set(ids) == {row.id for row in rows if row.sender_address in counts}
        async with get_session_maker().begin() as session:
            session.add(MailInsight(message_id=rows[4].id, needs_reply=True, model="test-only"))
            session.add(MailMessage(account_id=account.id, sender_address=addresses[0], provider_uid="late"))
        assert set(await m.proposal_search_ids(filters, ids=ids)) == {row.id for row in rows[::60]}

    _run(scenario)
