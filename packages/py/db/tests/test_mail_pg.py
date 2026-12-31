"""Live Postgres contracts for the mail index and job queue."""

import asyncio
import json
import os
from datetime import UTC, date, datetime, timedelta

import pytest

pytestmark = pytest.mark.skipif(not os.getenv("RUN_PG_CONTRACT"), reason="RUN_PG_CONTRACT is not set")


def test_reclaimed_job_fences_old_completion(pg_db):
    async def run():
        from db.accessors import mail_job

        now = datetime.now(UTC) + timedelta(seconds=1)
        job = await mail_job.enqueue("fence-test", {}, dedupe_key="fence-test")
        first = await mail_job.claim_next(now, stale_after=timedelta(minutes=1))
        assert first.id == job.id
        second = await mail_job.claim_next(now + timedelta(minutes=2), stale_after=timedelta(minutes=1))
        assert second.id == job.id and second.attempts == first.attempts + 1
        assert not await mail_job.finish(job.id, first.attempts)
        assert not await mail_job.fail(job.id, first.attempts, "Error", retry_at=None)
        assert await mail_job.finish(job.id, second.attempts)
        assert not await mail_job.fail(job.id, second.attempts, "Error", retry_at=None)

    asyncio.run(run())


def test_cancel_closes_open_jobs_and_fences_old_claims(pg_db):
    async def run():
        from db.accessors import mail_job
        from db.engine import get_session_maker
        from db.models.mail_job import MailJob

        now = datetime.now(UTC) + timedelta(seconds=1)
        stale = timedelta(minutes=5)
        queued = await mail_job.enqueue("cleanup", {}, dedupe_key="cleanup:queued", run_after=now + stale)
        running = await mail_job.enqueue("cleanup", {}, dedupe_key="cleanup:running")
        assert not await mail_job.enqueue("cleanup", {}, dedupe_key=queued.dedupe_key)
        claim = await mail_job.claim_next(now, stale_after=stale)
        assert claim.id == running.id and claim.locked_at == now
        async with get_session_maker().begin() as session:
            mail_job.queue_verified_insights(session, "a", ["m1", "m2"], 1)
        refresh_claim = await mail_job.claim_next(now, stale_after=stale)
        assert refresh_claim.status == mail_job.RUNNING_REFRESH
        ready_refresh = await mail_job.claim_next(now, stale_after=stale)
        assert await mail_job.defer(ready_refresh.id, ready_refresh.attempts, run_after=now + stale)

        cancelled_ids = [queued.id, claim.id, refresh_claim.id, ready_refresh.id]
        for job_id in cancelled_ids:
            await mail_job.cancel(job_id)
            await mail_job.cancel(job_id)
        for old_claim in (claim, refresh_claim):
            assert not await mail_job.finish(old_claim.id, old_claim.attempts)
            assert not await mail_job.fail(old_claim.id, old_claim.attempts, "Error", retry_at=now)
            assert not await mail_job.renew(old_claim.id, old_claim.attempts)
            assert not await mail_job.defer(old_claim.id, old_claim.attempts, run_after=now)
        assert await mail_job.claim_next(now + 2 * stale, stale_after=stale) is None

        replacement = await mail_job.enqueue("cleanup", {}, dedupe_key=queued.dedupe_key)
        assert replacement.id != queued.id
        replacement_claim = await mail_job.claim_next(now + 2 * stale, stale_after=stale)
        assert replacement_claim.id == replacement.id
        assert await mail_job.finish(replacement.id, replacement_claim.attempts)
        await mail_job.cancel(replacement.id)
        async with get_session_maker()() as session:
            for job_id in cancelled_ids:
                row = await session.get(MailJob, job_id)
                assert (row.status, row.locked_at) == ("cancelled", None)
            assert (await session.get(MailJob, replacement.id)).status == "done"

    asyncio.run(run())


def test_deferred_job_waits_keeps_its_attempts_and_fences_old_claims(pg_db):
    async def run():
        from db.accessors import mail_account, mail_job

        account = await mail_account.create_account(provider="imap", auth_type="imap_password", email_address="a@example.org")

        stale = timedelta(minutes=10)
        now = datetime.now(UTC) + timedelta(seconds=1)
        job = await mail_job.enqueue("insights", {"account_id": account.id}, dedupe_key=f"insights:{account.id}")
        old = await mail_job.claim_next(now, stale_after=stale)
        reclaimed = now + timedelta(minutes=11)
        current = await mail_job.claim_next(reclaimed, stale_after=stale)
        assert (old.attempts, current.attempts) == (1, 2)
        later = reclaimed + timedelta(minutes=5)
        drain = {"account_id": account.id, "drain": True}
        assert not await mail_job.defer(job.id, old.attempts, run_after=later, payload=drain)
        assert await mail_job.defer(job.id, current.attempts, run_after=later, payload=drain)
        # The deferred job stays open, so a new request for the account joins it.
        assert await mail_job.enqueue("insights", {"account_id": account.id}, dedupe_key=f"insights:{account.id}") is None
        assert await mail_job.claim_next(later - timedelta(seconds=1), stale_after=stale) is None
        resumed = await mail_job.claim_next(later, stale_after=stale)
        # The deferral gave its attempt back; the superseded claim still matches nothing.
        assert resumed.id == job.id and resumed.attempts == current.attempts
        assert json.loads(resumed.payload_json) == drain
        assert not await mail_job.finish(job.id, old.attempts)
        assert not await mail_job.renew(job.id, old.attempts)
        assert await mail_job.finish(job.id, resumed.attempts)

    asyncio.run(run())


def test_deferred_verified_refresh_keeps_its_own_queue_state(pg_db):
    async def run():
        from db.accessors import mail_job
        from db.engine import get_session_maker
        from db.models.mail_job import MailJob

        async with get_session_maker()() as session:
            mail_job.queue_verified_insights(session, "a1", ["m1"], 1)
            await session.commit()
        now = datetime.now(UTC) + timedelta(seconds=1)
        claim = await mail_job.claim_next(now, stale_after=timedelta(minutes=10))
        assert claim.kind == mail_job.VERIFIED_INSIGHTS and claim.status == mail_job.RUNNING_REFRESH
        later = now + timedelta(minutes=5)
        assert await mail_job.defer(claim.id, claim.attempts, run_after=later)
        async with get_session_maker()() as session:
            row = await session.get(MailJob, claim.id)
        assert (row.status, row.attempts, row.run_after, row.locked_at) == (mail_job.READY_REFRESH, 0, later, None)
        assert (await mail_job.claim_next(later, stale_after=timedelta(minutes=10))).id == claim.id

    asyncio.run(run())


def test_account_lookup_ignores_case_and_selects_first_deterministically(pg_db):
    async def run():
        from db.accessors import mail_account as a

        first = await a.create_account(provider="imap", auth_type="imap_password", email_address="Max@example.org")
        assert (await a.get_account_by_email("max@example.org")).id == first.id
        assert (await a.get_account(first.id)).email_address == "Max@example.org"
        second = await a.create_account(provider="imap", auth_type="imap_password", email_address="max@example.org")
        second.created_at = first.created_at
        await a.touch_account(second)
        assert (await a.get_account_by_email("MAX@EXAMPLE.ORG")).id == min(first.id, second.id)
        assert await a.get_account_by_email("missing@example.org") is None

    asyncio.run(run())


def test_reply_to_json_round_trips_and_old_inserts_get_the_server_default(pg_db):
    async def run():
        from db.accessors import mail_message as m
        from db.engine import get_session_maker
        from sqlalchemy import text

        row = await m.upsert_message(account_id="a", folder="INBOX", provider_uid="1", reply_to_json='["help@example.org"]')
        assert (await m.get_message(row.id)).reply_to_json == '["help@example.org"]'
        row = await m.upsert_message(account_id="a", folder="INBOX", provider_uid="1")
        assert (await m.get_message(row.id)).reply_to_json == "[]"
        async with get_session_maker()() as session:
            await session.execute(text("INSERT INTO mail_message (id, account_id, folder, provider_uid, thread_id, subject, sender, sender_address, list_unsubscribe, list_unsubscribe_post, rfc_message_id, \"references\", cc_json, attachments_json, is_flagged, recipients_json, snippet, body_text, has_attachments, is_read, labels_json, created_at) VALUES ('legacy', 'a', 'INBOX', '2', '', '', '', '', '', '', '', '', '[]', '[]', false, '[]', '', '', false, false, '[]', now())"))
            await session.commit()
        assert (await m.get_message("legacy")).reply_to_json == "[]"
    asyncio.run(run())


def test_stale_bodies_are_found_rewritten_and_searchable(pg_db):
    async def run():
        from db.accessors import mail_insight as i
        from db.accessors import mail_message as m
        from db.engine import get_session_maker
        from sqlalchemy import text

        now = datetime.now(UTC)
        old = await m.upsert_message(account_id="a", folder="INBOX", provider_uid="1", body_text="96 p{ margin:10px }", internal_date=now - timedelta(days=2))
        new = await m.upsert_message(account_id="a", folder="INBOX", provider_uid="2", body_text="Waffeltag", internal_date=now, body_version=1)
        await m.upsert_message(account_id="a", folder="Sent", provider_uid="3")
        await m.upsert_message(account_id="b", folder="INBOX", provider_uid="4")
        undated = await m.upsert_message(account_id="a", folder="INBOX", provider_uid="5")
        async with get_session_maker()() as session:
            # A row written before the column existed gets version 0 from the server default.
            await session.execute(text("INSERT INTO mail_message (id, account_id, folder, provider_uid, thread_id, subject, sender, sender_address, list_unsubscribe, list_unsubscribe_post, rfc_message_id, \"references\", cc_json, reply_to_json, attachments_json, is_flagged, recipients_json, snippet, body_text, has_attachments, is_read, labels_json, created_at) VALUES ('legacy', 'a', 'INBOX', '6', '', '', '', '', '', '', '', '', '[]', '[]', '[]', false, '[]', '', '', false, false, '[]', now())"))
            await session.commit()

        uids = ["1", "2", "3", "4", "5", "6", "unknown"]
        assert await m.stale_body_texts("a", "INBOX", 1, uids) == {"1": "96 p{ margin:10px }", "5": "", "6": ""}
        assert await m.stale_body_texts("a", "INBOX", 1, ["2", "5"]) == {"5": ""}
        assert await m.stale_body_texts("a", "INBOX", 0, uids) == {}
        assert await m.stale_body_texts("a", "INBOX", 1, []) == {}
        # Newest first, undated rows last; only the requested account and folder.
        assert [row.provider_uid for row in await m.stale_bodies("a", "INBOX", 1, limit=10)][0] == "1"
        assert {row.id for row in await m.stale_bodies("a", "INBOX", 1, limit=10)} == {old.id, undated.id, "legacy"}
        assert len(await m.stale_bodies("a", "INBOX", 1, limit=2)) == 2
        # Rows that wait for a later try are left out.
        assert {row.id for row in await m.stale_bodies("a", "INBOX", 1, limit=10, exclude=[old.id, "unknown"])} == {undated.id, "legacy"}

        for message_id in (old.id, new.id):
            await i.store_if_missing(message_id, points=["x"], deadline=None, needs_reply=False, followups=[], model="m")
        await m.set_body(old.id, body_version=1, body_text="Kuchenbasar am Freitag", snippet="Kuchenbasar", drop_insight=True)
        await m.set_body(undated.id, body_version=1)
        await m.set_body("missing", body_version=1)
        rewritten, untouched = await m.get_message(old.id), await m.get_message(undated.id)
        assert (rewritten.body_text, rewritten.snippet, rewritten.body_version) == ("Kuchenbasar am Freitag", "Kuchenbasar", 1)
        assert (untouched.body_text, untouched.body_version) == ("", 1)
        assert await m.stale_body_texts("a", "INBOX", 1, uids) == {"6": ""}
        # The generated fulltext column follows the rewritten text.
        assert [row.id for row in await m.list_page(query="Kuchenbasar", limit=10)] == [old.id]
        # The new text took the old insight with it, in the same write; other insights stay.
        assert await i.get(old.id) is None
        assert await i.get(new.id) is not None
        await m.upsert_message(account_id="a", folder="INBOX", provider_uid="2", body_text="Waffeltag fällt aus", internal_date=now, body_version=1, drop_insight=True)
        assert await i.get(new.id) is None

        # A summary is stored only while the mail still has the text the model read.
        assert await i.store_if_missing(old.id, points=["alt"], deadline=None, needs_reply=False, followups=[], model="m", summarized="96 p{ margin:10px }") is None
        assert await i.get(old.id) is None
        assert await i.store_if_missing("missing", points=["x"], deadline=None, needs_reply=False, followups=[], model="m", summarized="") is None
        stored = await i.store_if_missing(old.id, points=["neu"], deadline=None, needs_reply=False, followups=[], model="m", summarized="Kuchenbasar am Freitag")
        assert stored is not None and (await i.get(old.id)).points_json == '["neu"]'
    asyncio.run(run())


def test_unread_without_insight_can_exclude_accounts(pg_db):
    async def run():
        from db.accessors import mail_message as m

        now = datetime.now(UTC)
        for account in ("keep", "skip"):
            await m.upsert_message(account_id=account, folder="INBOX", provider_uid="1", internal_date=now)
        since = now - timedelta(days=1)
        assert {row.account_id for row in await m.unread_without_insight(since=since, limit=10)} == {"keep", "skip"}
        assert [row.account_id for row in await m.unread_without_insight(since=since, limit=10, exclude_account_ids=frozenset({"skip"}))] == ["keep"]
    asyncio.run(run())


def test_spam_excluded_from_search_and_insight_backlog(pg_db):
    async def run():
        from db.accessors import mail_message as m

        now = datetime.now(UTC)
        for folder in ("INBOX", "ARCHIVE", "TRASH", "SPAM", "IMPORTED_SPAM", "IMPORTED_TRASH"):
            await m.upsert_message(account_id="a", folder=folder, provider_uid=folder, subject="needle", internal_date=now)
        expected = {"INBOX", "ARCHIVE", "TRASH"}
        assert {row.folder for row in await m.search_messages(query="needle")} == expected
        assert {row.folder for row in await m.unread_without_insight(since=now - timedelta(days=1), limit=10)} == expected
        assert {row.folder for row in await m.list_page()} == {"INBOX"}
        assert await m.count_unread() == {"a": 1}
    asyncio.run(run())


def test_delete_duplicate_only_merges_same_identified_mail(pg_db):
    async def run():
        from db.accessors import mail_message as m
        from sqlalchemy.exc import IntegrityError

        keep = await m.upsert_message(account_id="a", folder="INBOX", provider_uid="old", rfc_message_id="<same>")
        copy = await m.upsert_message(account_id="a", folder="INBOX", provider_uid="new", rfc_message_id="<same>")
        with pytest.raises(IntegrityError):
            await m.set_state(keep.id, provider_uid="new")
        for account, folder, uid, keep_id, rfc in [
            ("a", "INBOX", "new", keep.id, ""),
            ("a", "INBOX", "new", keep.id, "<other>"),
            ("b", "INBOX", "new", keep.id, "<same>"),
            ("a", "ARCHIVE", "new", keep.id, "<same>"),
            ("a", "INBOX", "new", copy.id, "<same>"),
        ]:
            assert not await m.delete_duplicate(account, folder, uid, keep_id=keep_id, rfc_message_id=rfc)
            assert await m.get_message(copy.id) is not None
        assert await m.delete_duplicate("a", "INBOX", "new", keep_id=keep.id, rfc_message_id="<same>")
        assert await m.get_message(copy.id) is None
        assert (await m.set_state(keep.id, provider_uid="new")).provider_uid == "new"
    asyncio.run(run())


def test_inbox_page_uses_list_order_index_with_generic_plan(pg_db):
    async def run():
        from db.accessors import mail_message
        from db.engine import get_engine
        from db.models.mail_message import MailMessage
        from sqlalchemy import event, func, insert, literal, literal_column, select

        engine = get_engine()
        series = func.generate_series(1, 6000).table_valued("n").render_derived()
        rows = select(literal_column("n::text"), literal("a"), literal("INBOX"), literal_column("n::text"),
                      literal_column("TIMESTAMPTZ '2026-01-01 00:00:00+00' + n * INTERVAL '1 minute'"))
        async with engine.begin() as conn:
            await conn.execute(insert(MailMessage.__table__).from_select(
                ["id", "account_id", "folder", "provider_uid", "internal_date"], rows.select_from(series)))
            await conn.exec_driver_sql("ANALYZE mail_message")

        statements = []

        def capture(conn, cursor, statement, params, context, executemany):
            statements.append(statement)

        event.listen(engine.sync_engine, "before_cursor_execute", capture)
        try:
            assert len(await mail_message.list_page(hide_filed=True)) == 50
        finally:
            event.remove(engine.sync_engine, "before_cursor_execute", capture)
        sql, = statements
        async with engine.begin() as conn:
            await conn.exec_driver_sql("SET LOCAL plan_cache_mode = force_generic_plan")
            await conn.exec_driver_sql("PREPARE inbox_page AS " + sql)
            plan = (await conn.exec_driver_sql(
                "EXPLAIN (ANALYZE, FORMAT JSON) EXECUTE inbox_page ('INBOX', 50)")).scalar_one()[0]["Plan"]
            await conn.exec_driver_sql("DEALLOCATE inbox_page")

        def nodes(node):
            yield node
            for child in node.get("Plans", []):
                yield from nodes(child)

        assert any(node.get("Index Name") == "ix_mail_message_list_order" and node["Actual Rows"] == 50
                   for node in nodes(plan)), plan
        assert not any(node["Node Type"] in {"Sort", "Incremental Sort"} for node in nodes(plan)), plan
    asyncio.run(run())


def test_list_page_pages_with_cursor_without_gaps(pg_db):
    async def run():
        from db.accessors import mail_message as m
        now = datetime.now(UTC)
        rows = [await m.upsert_message(account_id="a", folder="INBOX", provider_uid=str(i), internal_date=now - timedelta(days=i // 2)) for i in range(5)]
        pages = []
        before = None
        for _ in range(3):
            page = await m.list_page(before=before, limit=2)
            pages.extend(page)
            before = (page[-1].internal_date, page[-1].id)
        assert [x.id for x in pages] == [x.id for x in sorted(rows, key=lambda x: (x.internal_date, x.id), reverse=True)]
    asyncio.run(run())


def test_list_page_pages_through_null_dates(pg_db):
    async def run():
        from db.accessors import mail_message as m
        epoch = datetime(1970, 1, 1, tzinfo=UTC)
        dates = [epoch + timedelta(days=1), None, epoch, None, epoch - timedelta(days=1)]
        rows = [await m.upsert_message(account_id="a", folder="INBOX", provider_uid=str(i), internal_date=when)
                for i, when in enumerate(dates)]
        pages = []
        before = None
        while page := await m.list_page(before=before, limit=2):
            pages.extend(page)
            before = (page[-1].internal_date, page[-1].id)
        expected = sorted(rows, key=lambda x: (x.internal_date or epoch, x.id), reverse=True)
        assert [x.id for x in pages] == [x.id for x in expected]
    asyncio.run(run())


def test_list_page_folder_filters_keep_archive_and_retired_in_one_order(pg_db):
    async def run():
        from db.accessors import mail_message as m
        from db.models.mail_message import IMAP_RETIRED, PROVIDER_FOLDER

        provider_folder = PROVIDER_FOLDER + "Example"
        folders = ["ARCHIVE", IMAP_RETIRED, "ARCHIVE", "SENT", "TRASH", provider_folder, provider_folder]
        start = datetime(2026, 1, 1, tzinfo=UTC)
        rows = [await m.upsert_message(account_id="b" if i == 6 else "a", folder=folder,
                                       provider_uid=str(i), internal_date=start + timedelta(days=i))
                for i, folder in enumerate(folders)]
        first = (await m.list_page(folder="ARCHIVE", limit=1))[0]
        assert first.id == rows[2].id
        rest = await m.list_page(folder="ARCHIVE", before=(first.internal_date, first.id))
        assert [row.id for row in rest] == [rows[1].id, rows[0].id]
        for folder, index in [(IMAP_RETIRED, 1), ("SENT", 3), ("TRASH", 4), (provider_folder, 5)]:
            assert [row.id for row in await m.list_page(folder=folder, account_ids=["a"])] == [rows[index].id]
    asyncio.run(run())


def test_list_page_filters(pg_db):
    async def run():
        from db.accessors import mail_message as m, mail_insight as ins
        rows = [await m.upsert_message(account_id="b" if i == 4 else "a", folder="INBOX", provider_uid=str(i), is_read=i == 4, has_attachments=i == 3, is_flagged=i == 0) for i in range(5)]
        for i in (1, 2):
            await ins.store_if_missing(rows[i].id, points=[], deadline=date.today() if i == 1 else None, needs_reply=i == 2, followups=[], model="m")
        assert {x.id for x in await m.list_page(important_only=True)} == {x.id for x in rows[:3]}
        assert {x.id for x in await m.list_page(unread_only=True)} == {x.id for x in rows[:4]}
        assert [x.id for x in await m.list_page(with_attachments=True)] == [rows[3].id]
        assert [x.id for x in await m.list_page(account_ids=["b"])] == [rows[4].id]
    asyncio.run(run())


def test_fulltext_matches_german_stems(pg_db):
    async def run():
        from db.accessors import mail_message as m
        row = await m.upsert_message(account_id="a", folder="INBOX", provider_uid="1", body_text="Die Rechnungen kommen morgen")
        assert [x.id for x in await m.list_page(query="Rechnung")] == [row.id]
    asyncio.run(run())


def test_enqueue_dedupes_open_jobs(pg_db):
    async def run():
        from db.accessors import mail_job as j
        job = await j.enqueue("sync", {}, dedupe_key="a")
        assert await j.enqueue("sync", {}, dedupe_key="a") is None
        claim = await j.claim_next(datetime.now(UTC) + timedelta(seconds=1), stale_after=timedelta(minutes=5))
        assert await j.finish(job.id, claim.attempts)
        assert await j.enqueue("sync", {}, dedupe_key="a") is not None
    asyncio.run(run())


def test_claim_next_skips_locked_rows(pg_db):
    async def run():
        from db.accessors import mail_job as j
        await j.enqueue("sync", {}, dedupe_key="a")
        now = datetime.now(UTC)
        result = await asyncio.gather(*(j.claim_next(now, stale_after=timedelta(minutes=5)) for _ in range(2)))
        assert sum(x is not None for x in result) == 1
    asyncio.run(run())


def test_job_lanes_claim_disjoint_queued_and_stale_jobs(pg_db):
    async def run():
        from db.accessors import mail_job
        from db.engine import get_session_maker

        stale = timedelta(minutes=5)
        now = datetime.now(UTC) + timedelta(seconds=1)
        mail = [await mail_job.enqueue(kind, {}, dedupe_key=kind) for kind in ("sync", "push")]
        assert await mail_job.claim_next(now, stale_after=stale, summaries=True) is None

        await mail_job.enqueue("insights", {}, dedupe_key="insights")
        async with get_session_maker().begin() as session:
            mail_job.queue_verified_insights(session, "account", ["message"], 1)

        async def claim(at, summaries):
            return await mail_job.claim_next(at, stale_after=stale, summaries=summaries)

        async def claim_both(at, attempt):
            claimed = await asyncio.gather(claim(at, False), claim(at, True), claim(at, True))
            assert claimed[0].id in {job.id for job in mail}
            assert {job.kind for job in claimed[1:]} == set(mail_job.INSIGHT_KINDS)
            assert (await claim(at, False)).id == next(job.id for job in mail if job.id != claimed[0].id)
            assert {job.attempts for job in claimed} == {attempt}
            assert await claim(at, True) is None
            assert await claim(at, False) is None
            return {job.id for job in claimed[1:]}

        first = await claim_both(now, 1)
        assert await claim_both(now + stale * 2, 2) == first

        for job in mail:
            assert await mail_job.finish(job.id, 2)
        assert await claim(now + stale * 4, False) is None

    asyncio.run(run())


@pytest.mark.parametrize("settlement", ["done", "failed", "retry", "defer"])
def test_sync_during_summary_gets_a_follow_up_batch(pg_db, settlement):
    async def run():
        from db.accessors import mail_account, mail_job
        from db.engine import get_session_maker

        account = await mail_account.create_account(
            provider="imap", auth_type="imap_password", email_address="summary@example.org",
        )

        async def publish():
            async with get_session_maker().begin() as session:
                await mail_job.queue_insights(session, account.id)

        stale = timedelta(minutes=10)
        await publish()
        now = datetime.now(UTC) + timedelta(seconds=1)
        first = await mail_job.claim_next(now, stale_after=stale, summaries=True)
        await publish()
        await publish()
        assert await mail_job.claim_next(now, stale_after=stale, summaries=True) is None

        later = now + timedelta(minutes=1)
        if settlement == "done":
            assert await mail_job.finish(first.id, first.attempts)
        elif settlement == "defer":
            assert await mail_job.defer(first.id, first.attempts, run_after=later)
        else:
            retry_at = later if settlement == "retry" else None
            assert await mail_job.fail(first.id, first.attempts, "Error", retry_at=retry_at)
        if settlement in ("defer", "retry"):
            assert await mail_job.claim_next(now, stale_after=stale, summaries=True) is None

        follow_up = await mail_job.claim_next(later, stale_after=stale, summaries=True)
        assert json.loads(follow_up.payload_json) == {"account_id": account.id}
        assert (follow_up.id == first.id) == (settlement in ("defer", "retry"))
        assert await mail_job.finish(follow_up.id, follow_up.attempts)
        assert await mail_job.claim_next(later, stale_after=stale, summaries=True) is None

    asyncio.run(run())


def test_claim_next_reclaims_stale_running_job(pg_db):
    async def run():
        from db.accessors import mail_job as j
        await j.enqueue("sync", {}, dedupe_key="a")
        now = datetime.now(UTC)
        first = await j.claim_next(now, stale_after=timedelta(minutes=5))
        second = await j.claim_next(now + timedelta(minutes=6), stale_after=timedelta(minutes=5))
        assert second.id == first.id and second.attempts == 2
    asyncio.run(run())


def test_stored_provider_folders_are_distinct_and_account_scoped(pg_db):
    async def run():
        from db.accessors import mail_message as m
        from db.models.mail_message import MAX_FOLDER_KEY_BYTES

        old_key = "PROVIDER:" + "z" * MAX_FOLDER_KEY_BYTES
        for uid, folder in enumerate(("INBOX", "PROVIDER:one", "PROVIDER:one", old_key)):
            await m.upsert_message(account_id="a", folder=folder, provider_uid=str(uid))
        await m.upsert_message(account_id="b", folder="PROVIDER:two", provider_uid="1")
        assert await m.stored_provider_folders("a") == ["PROVIDER:one", old_key]
        assert await m.stored_provider_folders("b") == ["PROVIDER:two"]
        assert await m.stored_provider_folders("missing") == []

    asyncio.run(run())


def test_imap_alias_index_queries_keep_local_and_unrelated_mail(pg_db):
    async def run():
        from db.accessors import mail_account, mail_message as m, mail_reference_snapshot
        from db.engine import get_session_maker
        from db.models.mail_action import MailAction
        from db.models.mail_filing import MailFiling
        from db.models.mail_insight import MailInsight
        from db.models.mail_label_assignment import MailLabelAssignment
        from db.models.mail_message import MailMessage
        from db.models.mail_unsubscribe_verdict import MailUnsubscribeVerdict

        account = await mail_account.create_account(provider="imap", auth_type="imap_password", email_address="a@example.org")
        other = await mail_account.create_account(provider="imap", auth_type="imap_password", email_address="b@example.org")
        now = datetime.now(UTC)
        past = now - timedelta(seconds=1)
        aliases = m.IMAP_FOLDER_ALIASES
        named = MailMessage(account_id=account.id, folder="PROVIDER:old", provider_uid="12:1", created_at=past)
        collision = MailMessage(account_id=account.id, folder="SENT", provider_uid=named.provider_uid,
                                subject="Stored copy", created_at=past)
        indexed = [MailMessage(account_id=account.id, folder=alias, provider_uid=f"12:{index}", created_at=past)
                   for index, alias in enumerate(aliases, start=2)]
        retained = [MailMessage(account_id=account.id, folder="ARCHIVE", provider_uid=uid, created_at=past)
                    for uid in ("inbox:13:1", "retired:13:2")]
        retained.append(MailMessage(account_id=other.id, folder="ARCHIVE", provider_uid="12:2", created_at=past))
        later = MailMessage(account_id=account.id, folder="TRASH", provider_uid="14:1", created_at=now + timedelta(seconds=1))

        def dependents(message):
            return (
                MailFiling(message_id=message.id, folder_id="filed"),
                MailLabelAssignment(message_id=message.id, label_id="marked"),
                MailInsight(message_id=message.id, model="synthetic"),
                MailAction(message_id=message.id, account_id=message.account_id, kind="read", previous_json="{}"),
                MailUnsubscribeVerdict(message_id=message.id, account_id=message.account_id, fingerprint="synthetic",
                                       rule_version=1, passed=False, checked_at=now, expires_at=now + timedelta(days=1)),
            )

        removed_dependents = dependents(indexed[1])
        kept_dependents = dependents(later)
        async with get_session_maker().begin() as session:
            session.add_all([named, collision, *indexed, *retained, later, *removed_dependents, *kept_dependents])

        assert await m.stored_provider_folders(account.id) == ["PROVIDER:old"]
        assert await m.stored_provider_folders(account.id, imap_aliases=aliases, alias_indexed_before=now) == sorted([
            "PROVIDER:old", *aliases,
        ])
        assert await m.stored_provider_folders(account.id, imap_aliases=["SENT"], alias_indexed_before=now) == ["PROVIDER:old", "SENT"]

        assert await m.rename_provider_folder_key(account.id, "PROVIDER:old", "PROVIDER:new", imap_aliases=["ARCHIVE", "SENT"]) == 3
        for row in (named, indexed[0], indexed[2]):
            assert (await m.get_message(row.id)).folder == "PROVIDER:new"
        assert await m.get_message(collision.id) is None
        assert (await mail_reference_snapshot.read(collision.id)).subject == collision.subject
        assert await m.delete_folder(account.id, ["PROVIDER:new"], provider_deleted=True, indexed_before=now,
                                     imap_aliases=["TRASH"], alias_indexed_before=now) == 4
        assert await m.delete_folder(account.id, ["PROVIDER:new"], provider_deleted=True, indexed_before=now,
                                     imap_aliases=["TRASH"], alias_indexed_before=now) == 0
        assert await m.stored_provider_folders(account.id, imap_aliases=aliases, alias_indexed_before=now) == ["SPAM"]
        for row in (named, *indexed[:3]):
            assert await m.get_message(row.id) is None
        for row in (*retained, later, indexed[3]):
            assert (await m.get_message(row.id, owner_view=True)).folder == row.folder
        async with get_session_maker()() as session:
            for filing, label, insight, action, verdict in (removed_dependents, kept_dependents):
                found = (
                    await session.get(MailFiling, filing.message_id),
                    await session.get(MailLabelAssignment, (label.message_id, label.label_id)),
                    await session.get(MailInsight, insight.id),
                    await session.get(MailAction, action.id),
                    await session.get(MailUnsubscribeVerdict, verdict.message_id),
                )
                if filing.message_id == later.id:
                    assert all(row is not None for row in found)
                else:
                    assert all(row is None for row in found)

    asyncio.run(run())


def test_mark_undone_is_single_use(pg_db):
    async def run():
        from db.accessors import mail_account
        from db.accessors import mail_action as a
        account = await mail_account.create_account(provider="imap", auth_type="imap_password", email_address="a@example.org")
        action = await a.record(message_id="m", account_id=account.id, kind="read", previous_json="{}")
        assert await a.mark_undone(action.id, datetime.now(UTC)) is True
        assert await a.mark_undone(action.id, datetime.now(UTC)) is False
    asyncio.run(run())


def test_action_release_and_latest_open(pg_db):
    async def run():
        from db.accessors import mail_account
        from db.accessors import mail_action as a
        from db.engine import get_session_maker
        from db.models.mail_action import MailAction
        from sqlalchemy import update

        account = await mail_account.create_account(provider="imap", auth_type="imap_password", email_address="a@example.org")
        first = await a.record(message_id="m", account_id=account.id, kind="archive", previous_json="{}")
        second = await a.record(message_id="m", account_id=account.id, kind="restore", previous_json="{}")
        await a.record(message_id="other", account_id=account.id, kind="archive", previous_json="{}")
        assert (await a.latest_open("m")).id == second.id
        assert await a.latest_open("missing") is None
        assert await a.mark_undone(second.id, datetime.now(UTC))
        assert (await a.latest_open("m")).id == first.id
        await a.release(second.id)
        assert (await a.latest_open("m")).id == second.id
        assert (await a.get_many([second.id]))[0].undone_at is None
        # Equal timestamps use descending IDs, independently of insertion order.
        async with get_session_maker()() as session:
            await session.execute(update(MailAction).where(MailAction.message_id == "m").values(created_at=first.created_at))
            await session.commit()
        assert (await a.latest_open("m")).id == max(first.id, second.id)
        assert await a.mark_undone(second.id, datetime.now(UTC))
        assert await a.mark_undone(first.id, datetime.now(UTC))
        assert await a.latest_open("m") is None
        read = await a.record(message_id="m", account_id=account.id, kind="mark_read", previous_json="{}")
        assert (await a.latest_open("m")).id == read.id
        assert await a.latest_open("m", excluding=frozenset({"mark_read"})) is None
        await a.release(second.id)
        assert (await a.latest_open("m", excluding=frozenset({"mark_read"}))).id == second.id
        await a.release("missing")
    asyncio.run(run())


def test_count_newsletter_senders_uses_inbox_headers_and_latest_connector_promotions(pg_db):
    async def run():
        from db.accessors import mail_account, mail_message, mail_sync_state

        regular = await mail_account.create_account(provider="imap", auth_type="imap_password", email_address="regular@example.test")
        connector = await mail_account.create_account(provider="gmail", auth_type="mistral_connector", email_address="connector@example.test")
        promotions = '["CATEGORY_PROMOTIONS"]'
        older = datetime(2025, 1, 1, tzinfo=UTC)
        newer = older + timedelta(days=1)
        rows = [
            ("1", regular, "news", dict(list_unsubscribe="unusable older header", internal_date=older)),
            ("2", regular, "news", dict(internal_date=newer)),
            ("3", regular, "news", dict(list_unsubscribe="another header", internal_date=older)),
            ("4", connector, "news", dict(list_unsubscribe="header", labels_json=promotions)),
            ("5", regular, "orders", dict(labels_json=promotions)),
            ("6", regular, "archived", dict(folder="ARCHIVE", list_unsubscribe="header")),
            ("7", connector, "shop", dict(labels_json=promotions, internal_date=older)),
            ("8", connector, "shop", dict(internal_date=newer, unverified_connector=True)),
            ("9", connector, "old-promo", dict(labels_json=promotions, internal_date=older)),
            ("10", connector, "old-promo", dict(labels_json='["CATEGORY_UPDATES"]', internal_date=newer)),
            ("11", connector, "legacy", dict(labels_json="invalid JSON")),
            ("12", connector, "object", dict(labels_json='{"CATEGORY_PROMOTIONS": 1}')),
            ("13", connector, "unverified", dict(list_unsubscribe="header", unverified_connector=True)),
            ("14", regular, "", dict(list_unsubscribe="header")),
            ("15", connector, "promo", dict(labels_json=promotions)),
        ]
        state = await mail_sync_state.save_state(account_id=connector.id, connector_verified=True)
        async with mail_sync_state.sync_transaction(connector.id, state, verified=True) as (session, _):
            for uid, account, address, fields in rows:
                folder = fields.pop("folder", "INBOX")
                await mail_message.upsert_message(session=session, account_id=account.id, folder=folder,
                                                  provider_uid=uid, sender_address=f"{address}@example.test" if address else "",
                                                  **fields)

        count = mail_message.count_newsletter_senders
        assert await count() == 4  # regular/news, connector/news, connector/unverified, connector/promo
        assert await count(account_ids=[regular.id], chat_only=True) == 1
        assert await count(account_ids=[connector.id], chat_only=True) == 3  # news, shop, promo
        assert await count(account_ids=[], chat_only=True) == 0

    asyncio.run(run())


def test_newsletter_senders_takes_headers_from_newest_mail(pg_db):
    async def run():
        from db.accessors import mail_message as m
        from db.engine import get_session_maker
        from sqlalchemy import event

        await m.upsert_message(account_id="a", folder="INBOX", provider_uid="old", sender_address="news@example.com", sender="Old", list_unsubscribe="old")
        await m.upsert_message(account_id="a", folder="INBOX", provider_uid="new", sender_address="news@example.com", sender="New", internal_date=datetime.now(UTC), list_unsubscribe="new", list_unsubscribe_post="post", labels_json='["new"]')
        statements = []
        engine = get_session_maker().kw["bind"].sync_engine
        def capture(conn, cursor, statement, parameters, context, executemany):
            statements.append(statement)
        event.listen(engine, "before_cursor_execute", capture)
        try:
            rows = await m.newsletter_senders()
        finally:
            event.remove(engine, "before_cursor_execute", capture)
        assert len(rows) == 1
        assert (rows[0].sender_display, rows[0].list_unsubscribe, rows[0].list_unsubscribe_post, rows[0].labels_json) == ("New", "new", "post", '["new"]')
        assert len(statements) == 1
        assert "body_text" not in statements[0].lower()
        assert "count(" in statements[0].lower()
        assert rows[0].older_headers == (("old", ""),)
    asyncio.run(run())


def test_newsletter_senders_lists_older_headers_newest_first(pg_db):
    async def run():
        from db.accessors import mail_message as m

        for uid, day, header in (("m1", 1, "h1"), ("m2", 2, ""), ("m3", 3, "h3"), ("m4", 4, "")):
            await m.upsert_message(account_id="a", folder="INBOX", provider_uid=uid, sender_address="news@example.com", sender="S", internal_date=datetime(2025, 1, day, tzinfo=UTC), list_unsubscribe=header)
        rows = await m.newsletter_senders()
        assert len(rows) == 1 and rows[0].total == 4 and rows[0].list_unsubscribe == ""
        assert rows[0].older_headers == (("h3", ""), ("h1", ""))
    asyncio.run(run())


def test_newsletter_senders_fallback_cap_counts_only_mail_with_header(pg_db):
    async def run():
        from db.accessors import mail_message as m

        start = datetime(2025, 1, 1, tzinfo=UTC)
        cap = m.NEWSLETTER_FALLBACK_MAILS
        await m.upsert_message(account_id="a", folder="INBOX", provider_uid="old", sender_address="news@example.com", sender="S", internal_date=start, list_unsubscribe="h")
        for i in range(1, cap + 1):
            await m.upsert_message(account_id="a", folder="INBOX", provider_uid=str(i), sender_address="news@example.com", sender="S", internal_date=start + timedelta(days=i))
        rows = await m.newsletter_senders()
        assert rows[0].older_headers == (("h", ""),)
    asyncio.run(run())


def test_newsletter_senders_aggregates_counts(pg_db):
    async def run():
        from db.accessors import mail_message as m
        now = datetime.now(UTC)
        for i in range(3):
            await m.upsert_message(account_id="a", folder="INBOX", provider_uid=str(i), sender_address="news@example.com", sender="News", internal_date=now - timedelta(days=i), is_read=i != 0, list_unsubscribe="latest" if i == 0 else "old")
        rows = await m.newsletter_senders()
        assert len(rows) == 1
        assert (rows[0].total, rows[0].unread, rows[0].last_read_at, rows[0].list_unsubscribe) == (3, 1, now - timedelta(days=1), "latest")
    asyncio.run(run())


def test_newsletter_senders_can_be_narrowed_to_one_sender(pg_db):
    async def run():
        from db.accessors import mail_message as m
        await m.upsert_message(account_id="a", folder="INBOX", provider_uid="1", sender_address="news@example.com", sender="News", list_unsubscribe="x")
        await m.upsert_message(account_id="a", folder="INBOX", provider_uid="2", sender_address="other@example.com", sender="Other", list_unsubscribe="y")
        rows = await m.newsletter_senders(account_ids=["a"], sender_address="news@example.com")
        assert [row.sender_address for row in rows] == ["news@example.com"]
    asyncio.run(run())


def test_existing_insight_wins_across_concurrent_insight_requests(pg_db):
    async def run():
        from db.accessors import mail_insight, mail_message

        message = await mail_message.upsert_message(account_id="account", folder="INBOX", provider_uid="message", body_text="Synthetic test email")
        languages = ["Existing summary", "Andere Zusammenfassung"]
        results = await asyncio.gather(*(
            mail_insight.store_if_missing(
                message.id, points=[point], deadline=None, needs_reply=False, followups=[],
                model="test-model", summarized=message.body_text,
            )
            for point in languages
        ))
        assert results[0] is not None and results[1] is not None
        assert results[0].id == results[1].id
        assert results[0].points_json == results[1].points_json == (await mail_insight.get(message.id)).points_json

    asyncio.run(run())


def test_insight_language_change_replaces_only_matching_body(pg_db):
    async def run():
        from db.accessors import mail_insight, mail_message
        message = await mail_message.upsert_message(account_id='account', folder='INBOX', provider_uid='language', body_text='Synthetic')
        async def store(locale, text, body='Synthetic'):
            return await mail_insight.store_if_missing(message.id, points=[text], deadline=None, needs_reply=False, followups=[], model='test', summarized=body, locale=locale)
        de = await store('de', 'Deutsch')
        en = await store('en', 'English')
        assert de.locale == 'de' and en.locale == 'en'
        assert (await mail_insight.get(message.id)).points_json == '["English"]'
        assert await store('de', 'stale', body='wrong body') is None
        assert (await mail_insight.get(message.id)).locale == 'en'
    asyncio.run(run())


def test_html_backfill_is_independent_bounded_and_does_not_touch_text(pg_db):
    async def run():
        from db.accessors import mail_message as m
        initial = await m.upsert_message(account_id='a', folder='INBOX', provider_uid='html', body_text='plain', body_version=1)
        archive = await m.upsert_message(account_id='a', folder='ARCHIVE', provider_uid='archive', body_text='old', body_version=1)
        assert {row.id for row in await m.stale_html_bodies('a', 1, limit=10)} == {initial.id}
        await m.set_html(initial.id, expected_uid='wrong', expected_message_id='', expected_uidvalidity=None, version=1, status='available', html='<p>wrong</p>')
        assert (await m.get_message(initial.id)).html_version == 0
        await m.set_html(initial.id, expected_uid='html', expected_message_id='', expected_uidvalidity=None, version=1, status='available', html='<p>ok</p>')
        from sqlalchemy import inspect
        unloaded = await m.get_message(initial.id)
        assert 'body_html' in inspect(unloaded).unloaded
        current = await m.get_message(initial.id, include_html=True)
        assert 'body_html' not in inspect(current).unloaded
        assert (current.body_html, current.html_status, current.body_text, current.body_version) == ('<p>ok</p>', 'available', 'plain', 1)
        assert (await m.get_message(archive.id)).html_status == 'pending'
        # The column bounds the stored HTML: the database refuses the row, and the caller can go on without it.
        with pytest.raises(m.UnstorableMessage) as refused:
            await m.upsert_message(account_id='a', folder='INBOX', provider_uid='too-long', body_html='x' * 200001, html_version=1, html_status='available')
        assert refused.value.reason == '22001' and 'too-long' not in await m.known_uids('a', 'INBOX')
    asyncio.run(run())
