"""Live Postgres contracts for the mail text search: what a query finds, what it never returns and
how a bulk search card previewed with the former matcher is confirmed."""

import asyncio
import json
import os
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


def _run(scenario):
    async def run():
        from db import engine

        try:
            await scenario()
        finally:
            await engine.dispose_engine()

    asyncio.run(run())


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

        async def found(query, matcher=m.SEARCH_MATCHER):
            async with get_session_maker()() as session:
                rows = await session.scalars(select(MailMessage.id).where(await m._text_matches(query, matcher)))
                return {names[row] for row in rows}

        # Whatever the former matcher found is still found.
        former = {
            "Stromrechnung": {"bill", "archived", "other"}, "Rechnungen": {"bake"}, "rechnung strom": {"bake"},
            '"Abrechnung liegt"': {"bill"}, '"liegt Abrechnung"': set(), "Stromrechnung -Januar": {"archived", "other"},
            'Kuchen -"Abrechnung liegt"': {"bake"}, "Januar or Samstag": {"bill", "bake"}, "die Rechnung": {"bake"},
            "max.mueller@firma.example": {"offer", "archived", "other"}, '"AB-12345-XY"': {"bill", "archived", "other"},
            "die": set(), "Unbekanntes": set(),
        }
        for query, expected in former.items():
            assert await found(query, matcher=1) == expected, query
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
        assert await found("-Januar") == await found("-Januar", matcher=1) == {"offer", "bake", "archived", "other"}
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
])
def test_search_never_fails_on_operators_quotes_or_unusual_input(pg_db, query):
    async def scenario():
        from db.accessors import mail_message as m

        ids = await _fixture()
        mine = {ids[name] for name in ("bill", "offer", "bake")}
        for matcher in (1, m.SEARCH_MATCHER):
            filters = m.ProposalSearchFilters(account_ids=[ids["first"]], folder="INBOX", query=query, sender_address=None,
                                              include_retired=False, matcher=matcher)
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
        refused = "-" * 50 + "strom"  # "tsquery is too complex"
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
                for query in ("Strom", "max.mueller", refused):
                    await m.list_page(account_ids=[ids["first"]], query=query)
                    await m.proposal_search_preview(filters(query), limit=10)
                    await m.proposal_search_ids(filters(query))
                assert await m.list_page(query=refused) == []
                assert await m.proposal_search_preview(filters(refused), limit=10) == (0, [])
            assert statements and set(statements) == {"SELECT"}
            # A refusal ended no transaction: the next search on the same pool answers.
            assert len(await m.list_page(account_ids=[ids["first"]], query="Strom")) == 2
            # A caller that holds its own transaction gets the refusal as an error, never a wrong match.
            async with get_session_maker()() as session:
                with pytest.raises(DBAPIError):
                    await m.proposal_search_ids(filters(refused), session=session)
                await session.rollback()
        finally:
            event.remove(engine, "before_cursor_execute", record)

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


def test_a_search_card_previewed_with_the_former_matcher_acts_only_on_what_it_showed(pg_db):
    async def scenario():
        from db.accessors import mail_message as m

        ids = await _fixture()

        def filters(query, **extra):
            return m.ProposalSearchFilters(account_ids=[ids["first"]], folder="INBOX", query=query, sender_address=None,
                                           include_retired=False, **extra)

        # A new card shows and freezes the wider result.
        count, sample = await m.proposal_search_preview(filters("Strom"), limit=10)
        assert (count, {row.id for row in sample}) == (2, {ids["bill"], ids["bake"]})
        assert await m.proposal_search_ids(filters("Strom")) == sorted([ids["bill"], ids["bake"]])
        # The former matcher knew whole words in subject, sender and body only.
        assert await m.proposal_search_ids(filters("Strom", matcher=1)) == [ids["bake"]]
        assert await m.proposal_search_ids(filters("Stromrechnung", matcher=1)) == [ids["bill"]]
        for query in ("Stromrech", "12345", "max.mueller", "firma.example", "anna.schmidt@kunde.example", "Zählerstand_2026.pdf",
                      "Zählerstand", "buchhaltung@kunde.example"):
            assert await m.proposal_search_ids(filters(query, matcher=1)) == [], query
            assert await m.proposal_search_preview(filters(query, matcher=1), limit=10) == (0, []), query
            assert len(await m.proposal_search_ids(filters(query))) == 1, query
        # The batch recheck of a running card keeps the matcher of its preview.
        everything = [ids["bill"], ids["offer"], ids["bake"]]
        assert await m.proposal_search_ids(filters("Strom", matcher=1), ids=everything) == [ids["bake"]]
        assert await m.proposal_search_ids(filters("Strom"), ids=everything) == sorted([ids["bill"], ids["bake"]])
        from db.engine import get_session_maker
        async with get_session_maker().begin() as session:
            assert await m.proposal_search_ids(filters("Strom", matcher=1), ids=everything, session=session) == [ids["bake"]]

    _run(scenario)


def test_the_search_index_follows_every_write_and_is_never_loaded(pg_db):
    async def scenario():
        from db.accessors import mail_message as m
        from db.engine import get_session_maker
        from sqlalchemy import text

        ids = await _fixture()
        assert [row.id for row in await m.list_page(query="Kuchenb")] == [ids["bake"]]
        await m.set_body(ids["bake"], body_version=1, body_text="Der Waffeltag fällt aus", snippet="Waffeltag")
        assert await m.list_page(query="mitbringen") == []
        assert [row.id for row in await m.list_page(query="Waffel")] == [ids["bake"]]
        refreshed = await m.upsert_message(
            account_id=ids["first"], folder="INBOX", provider_uid="1", subject="Angebot", sender="Erika Beispiel <erika@firma.example>",
            sender_address="erika@firma.example", recipients_json=json.dumps(["Jörg Müller <joerg@example.net>"]),
            cc_json="not json", attachments_json=json.dumps([{"name": "Übersicht Q4.xlsx"}, {"id": 7}, "loose", None]),
            body_text="Neuer Text", internal_date=NOW)
        assert refreshed.id == ids["offer"]
        assert await m.list_page(query="max.mueller", account_ids=[ids["first"]]) == []
        for query in ("erika", "Müller", "müll", "joerg@example.net", "Übersicht", "übersicht q4", "xlsx", "Q4.xlsx"):
            assert [row.id for row in await m.list_page(query=query)] == [ids["offer"]], query
        assert await m.list_page(query="loose") == []
        # A value that is not JSON is skipped instead of failing the write; the row stays searchable.
        async with get_session_maker().begin() as session:
            await session.execute(text("UPDATE mail_message SET recipients_json = '{broken', attachments_json = '' WHERE id = :id"),
                                  {"id": ids["offer"]})
        assert [row.id for row in await m.list_page(query="erika")] == [ids["offer"]]
        assert await m.list_page(query="joerg") == []
        # No read loads the generated columns.
        listed = await m.list_page(query="erika")
        loaded = await m.get_message(ids["offer"], include_html=True)
        for row in (*listed, loaded, refreshed):
            assert not {"search_words", "search_parts", "search_terms"} & set(row.__dict__)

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


def test_a_very_long_body_keeps_addresses_and_phrases_searchable(pg_db):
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
