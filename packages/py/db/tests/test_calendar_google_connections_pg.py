"""Connection creation is atomic, idempotent and isolated by connector identity."""

import asyncio
import json
import os
from datetime import UTC, datetime

import pytest
from sqlalchemy import select

pytestmark = pytest.mark.skipif(not os.getenv("RUN_PG_CONTRACT"), reason="RUN_PG_CONTRACT is not set")


def test_idempotent_concurrent_connect_and_other_identity(pg_db):
    async def run():
        from db.accessors import calendar_source
        from db.engine import get_session_maker
        from db.models.calendar_source import CalendarSource
        from db.models.calendar_sync_state import CalendarSyncState
        from db.models.mail_job import MailJob

        selections = [{"id": name, "name": "Example", "timezone": "UTC"} for name in ("work@example.org", "garden@example.org")]
        args = {"now": datetime.now(UTC), "interval": 5}
        first, repeat = await asyncio.gather(
            calendar_source.connect_google("google_calendar#first", selections, **args),
            calendar_source.connect_google("google_calendar#first", list(reversed(selections)), **args),
        )
        assert [row.id for row in first] == list(reversed([row.id for row in repeat]))
        paused = await calendar_source.set_active(first[0].id, False)
        again = await calendar_source.connect_google("google_calendar#first", [{**selections[0], "name": "Changed", "timezone": "Europe/Berlin"}], **args)
        assert again[0].id == first[0].id and again[0].name == "Example" and again[0].timezone == "UTC"
        assert again[0].revision == paused.revision and not again[0].is_active
        other = await calendar_source.connect_google("google_calendar#second", selections, **args)
        assert {row.id for row in first}.isdisjoint(row.id for row in other)
        assert {row.id for row in await calendar_source.list_connection("google", "google_calendar#first")} == {row.id for row in first}
        async with get_session_maker()() as session:
            jobs = list((await session.execute(select(MailJob))).scalars())
            assert len(jobs) == 4
            assert {json.loads(job.payload_json)["source_id"] for job in jobs} == {row.id for row in first + other}
            assert all(job.kind == "calendar_sync" for job in jobs)
            states = list((await session.execute(select(CalendarSyncState))).scalars())
            assert len(states) == 4 and all(row.last_error is None for row in states)
        await calendar_source.remove(first[0].id)
        async with get_session_maker()() as session:
            assert len(list((await session.execute(select(CalendarSource))).scalars())) == 3
            assert len(list((await session.execute(select(MailJob))).scalars())) == 3
    asyncio.run(run())


@pytest.mark.parametrize("first", ["removal", "selection"])
def test_a_selection_racing_a_sign_in_removal_ends_stopped_or_refused(pg_db, monkeypatch, first):
    """#311: two sessions; whichever holds the grant lock first, no new source stays readable."""
    async def run():
        from api.calendar import google, google_oauth
        from db.accessors import calendar_feed_sync, calendar_source
        from db.accessors import google_calendar_connection as store
        from db.engine import get_session_maker
        from env.deployment import env as deployment_env
        from sqlalchemy import text

        monkeypatch.setattr(deployment_env, "deployment_profile", "selfhosted")
        async with get_session_maker()() as session:
            row = await store.get(session, lock=True)
            row.subject, row.encrypted_grant = "subject-1", "test-only-sealed-grant"
            await session.commit()
            revision = row.revision
        ref = google_oauth._ref("subject-1")
        selections = [{"id": "garden@example.org", "name": "Example", "timezone": "UTC"}]
        paused, release = asyncio.Event(), asyncio.Event()

        def holding(original):
            # Pause the first transaction after its work and before its commit, with the grant row locked.
            async def hold(*args, **kwargs):
                result = await original(*args, **kwargs)
                paused.set()
                await release.wait()
                return result
            return hold

        if first == "removal":
            monkeypatch.setattr(calendar_feed_sync, "stop_sources", holding(calendar_feed_sync.stop_sources))
            leader = asyncio.create_task(google_oauth.disconnect(revision))
            follower = google_oauth.connect_sources(ref, selections, now=datetime.now(UTC), interval=5)
        else:
            monkeypatch.setattr(calendar_source, "add_google", holding(calendar_source.add_google))
            leader = asyncio.create_task(google_oauth.connect_sources(ref, selections, now=datetime.now(UTC), interval=5))
            follower = google_oauth.disconnect(revision)
        await asyncio.wait_for(paused.wait(), 10)
        follower = asyncio.create_task(follower)

        async def blocked():
            async with get_session_maker()() as session:
                return (await session.execute(text("SELECT count(*) FROM pg_locks WHERE NOT granted"))).scalar_one()

        for _ in range(200):
            if await blocked():
                break
            await asyncio.sleep(0.05)
        assert await blocked() and not follower.done()
        release.set()
        await leader
        if first == "removal":
            with pytest.raises(google.GoogleError, match="^reconnect_required$"):
                await follower
            assert await calendar_source.list_connection("google", ref) == []
        else:
            await follower
            (source,) = await calendar_source.list_connection("google", ref)
            catalog = {item.id: (item, state) for item, state in await calendar_source.catalog()}
            assert calendar_source.chat_access(*catalog[source.id]) == "disconnected"
            assert await calendar_source.readable_ids(None) == []
    asyncio.run(run())


def test_stopping_a_connection_fences_its_sources_and_leaves_others(pg_db):
    async def run():
        from db.accessors import calendar_feed_sync, calendar_source
        from db.engine import get_session_maker
        from db.models.calendar_sync_state import CalendarSyncState

        selections = [{"id": "work@example.org", "name": "Example", "timezone": "UTC"}]
        args = {"now": datetime.now(UTC), "interval": 5}
        first = await calendar_source.connect_google("google_calendar#first", selections, **args)
        other = await calendar_source.connect_google("google_calendar#second", selections, **args)
        stopped = await calendar_feed_sync.stop_connection("google", "google_calendar#first",
                                                          now=datetime.now(UTC), code="reconnect_required")
        assert stopped == [first[0].id]
        catalog = {source.id: (source, state) for source, state in await calendar_source.catalog()}
        source, state = catalog[first[0].id]
        assert source.revision == first[0].revision + 1
        assert calendar_source.chat_access(source, state) == "disconnected"
        assert state.next_attempt_at is None and state.failure_count == 3
        assert await calendar_source.readable_ids(None) == [other[0].id]
        assert not await calendar_feed_sync.enqueue(first[0].id, now=datetime.now(UTC), interval=5, manual=False)
        async with get_session_maker()() as session:
            assert (await session.get(CalendarSyncState, other[0].id)).last_error is None
    asyncio.run(run())


def test_stopping_every_source_and_scoping_the_view_to_the_signed_in_connection(pg_db):
    """#305: without a ref every Google source stops; the view shows Google only for the given connection."""
    async def run():
        from db.accessors import calendar_feed_sync, calendar_occurrence, calendar_source
        from db.engine import get_session_maker
        from db.models.calendar_event import CalendarEvent
        from db.models.calendar_occurrence import CalendarOccurrence
        from db.models.calendar_source import CalendarSource

        selections = [{"id": "work@example.org", "name": "Example", "timezone": "UTC"}]
        args = {"now": datetime.now(UTC), "interval": 5}
        first = (await calendar_source.connect_google("google_calendar#first", selections, **args))[0]
        legacy = (await calendar_source.connect_google("google_calendar#legacy", selections, **args))[0]
        local = CalendarSource(provider="ics", connection_ref="ics#example", external_id="feed", name="Example", timezone="UTC")
        instant = datetime(2026, 1, 1, 12, tzinfo=UTC)
        async with get_session_maker()() as session:
            session.add(local)
            for source in (first, legacy, local):
                event = CalendarEvent(source_id=source.id, external_id=f"event-{source.id}")
                session.add_all([event, CalendarOccurrence(source_id=source.id, event_id=event.id, external_id=f"at-{source.id}",
                                                           start_at=instant, end_at=instant, timezone="UTC")])
            await session.commit()
        window = dict(start=datetime(2026, 1, 1, tzinfo=UTC), end=datetime(2026, 1, 2, tzinfo=UTC),
                      start_date=instant.date(), end_date=datetime(2026, 1, 2).date(), source_ids=None, after=None, limit=10)

        def shown(rows):
            return {row.source_id for row in rows}

        assert shown(await calendar_occurrence.page_visible(**window)) == {first.id, legacy.id, local.id}
        assert shown(await calendar_occurrence.page_visible(**window, google_ref="google_calendar#first")) == {first.id, local.id}
        assert shown(await calendar_occurrence.page_visible(**window, google_ref=None)) == {local.id}
        assert shown(await calendar_occurrence.page_visible(**window, google_ref=None, always=[legacy.id])) == {legacy.id, local.id}
        hidden = await calendar_occurrence.page_visible(**window, google_ref="google_calendar#legacy")
        assert first.id not in shown(hidden)
        one = next(row for row in await calendar_occurrence.page_visible(**window) if row.source_id == first.id)
        assert await calendar_occurrence.get_visible(one.id, google_ref=None) is None
        assert (await calendar_occurrence.get_visible(one.id, google_ref="google_calendar#first")).id == one.id

        async with get_session_maker()() as session:
            others = await calendar_feed_sync.stop_sources(session, "google", None, now=datetime.now(UTC),
                                                           code="reconnect_required", other_than="google_calendar#first")
            await session.commit()
        assert others == [legacy.id]
        catalog = {source.id: (source, state) for source, state in await calendar_source.catalog()}
        assert calendar_source.chat_access(*catalog[first.id]) != "disconnected"
        stopped = await calendar_feed_sync.stop_connection("google", None, now=datetime.now(UTC), code="reconnect_required")
        assert sorted(stopped) == sorted([first.id, legacy.id])
        catalog = {source.id: (source, state) for source, state in await calendar_source.catalog()}
        assert calendar_source.chat_access(*catalog[legacy.id]) == "disconnected"
        assert calendar_source.chat_access(*catalog[first.id]) == "disconnected"
    asyncio.run(run())
