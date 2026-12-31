"""Live Postgres contract: deleting an account removes all its rows in one transaction."""

import asyncio
import json
import os
from contextlib import asynccontextmanager
from datetime import timedelta

import pytest
from fastapi import HTTPException
from sqlalchemy import func, select, text
from sqlalchemy.exc import DBAPIError

from db.accessors import mail_account, mail_filing, mail_insight, mail_message, mail_reference_snapshot
from db.engine import get_session_maker
from db.models._common import utcnow
from db.models.mail_account import MailAccount
from db.models.mail_action import MailAction
from db.models.mail_credential import MailCredential
from db.models.mail_filing import MailFiling
from db.models.mail_classification import MailClassification
from db.models.mail_insight import MailInsight
from db.models.mail_job import MailJob
from db.models.mail_label_assignment import MailLabelAssignment
from db.models.mail_message import MailMessage
from db.models.mail_oauth_intent import MailOAuthIntent
from db.models.mail_reference_snapshot import MailReferenceSnapshot
from db.models.mail_rule import MailRule
from db.models.mail_rule_action import MailRuleAction
from db.models.mail_rule_run import MailRuleRun
from db.models.mail_sync_state import MailSyncState
from db.models.mail_unsubscribe_attempt import MailUnsubscribeAttempt

pytestmark = pytest.mark.skipif(not os.getenv("RUN_PG_CONTRACT"), reason="RUN_PG_CONTRACT is not set")


async def _count(model, *conditions) -> int:
    async with get_session_maker()() as session:
        result = await session.execute(select(func.count()).select_from(model).where(*conditions))
        return result.scalar_one()


def _snapshot_id(account_id: str) -> str:
    """The ID of the account's mail that left the index and is kept only as a reference snapshot."""
    return f"snapshot-{account_id}"


def _of_account(account_id: str, message_id: str) -> dict:
    """Every table that holds rows of one account, with the condition that selects them."""
    # Filing and labels name only the mail: the indexed one and the one kept only as a snapshot.
    mail_ids = [message_id, _snapshot_id(account_id)]
    return {
        MailRuleAction: MailRuleAction.message_id == message_id,
        MailRuleRun: MailRuleRun.account_id == account_id,
        MailRule: MailRule.account_id == account_id,
        MailUnsubscribeAttempt: MailUnsubscribeAttempt.account_id == account_id,
        MailInsight: MailInsight.message_id == message_id,
        MailClassification: MailClassification.message_id == message_id,
        MailFiling: MailFiling.message_id.in_(mail_ids),
        MailLabelAssignment: MailLabelAssignment.message_id.in_(mail_ids),
        MailMessage: MailMessage.account_id == account_id,
        MailAction: MailAction.account_id == account_id,
        MailJob: MailJob.payload_json.contains(account_id),
        MailCredential: MailCredential.account_id == account_id,
        MailSyncState: MailSyncState.account_id == account_id,
        MailOAuthIntent: MailOAuthIntent.account_id == account_id,
        MailReferenceSnapshot: MailReferenceSnapshot.account_id == account_id,
        MailAccount: MailAccount.id == account_id,
    }


def _populated() -> dict[str, int]:
    """The rows ``_populate`` stores per table: one, and two where both mails of the account have one."""
    return {model.__tablename__: 2 if model in (MailFiling, MailLabelAssignment) else 1 for model in _of_account("", "")}


async def _populate(account_id: str) -> str:
    """Store the rows of ``_populated`` and return the indexed mail's ID."""
    async with get_session_maker().begin() as session:
        message = MailMessage(account_id=account_id, provider_uid="1")
        rule = MailRule(account_id=account_id, name="rule")
        run = MailRuleRun(rule_id=rule.id, rule_version=rule.version, message_id=message.id, account_id=account_id)
        session.add_all([
            message,
            rule,
            run,
            MailRuleAction(rule_id=rule.id, message_id=message.id, kind="archive", run_id=run.id),
            MailUnsubscribeAttempt(account_id=account_id, sender_address="news@example.org", method="mailto"),
            MailInsight(message_id=message.id, model="test-only"),
            MailClassification(message_id=message.id, category="other", tags=[], model="synthetic"),
            MailFiling(message_id=message.id, folder_id=None),
            MailLabelAssignment(message_id=message.id, label_id="label"),
            MailAction(message_id=message.id, account_id=account_id, kind="archive", previous_json="{}"),
            MailJob(kind="sync", payload_json=json.dumps({"account_id": account_id}), dedupe_key=f"sync:{account_id}"),
            MailCredential(account_id=account_id, kind="imap_password", encrypted_payload="test-only"),
            MailSyncState(account_id=account_id),
            MailOAuthIntent(state_digest=f"digest-{account_id}", provider="google", redirect_uri="https://app.example/callback",
                            account_id=account_id, encrypted_verifier="test-only", expires_at=utcnow() + timedelta(minutes=10)),
            MailReferenceSnapshot(id=_snapshot_id(account_id), account_id=account_id, content_json="{}"),
            # The snapshot-only mail has no row in the index and is still filed and labelled.
            MailFiling(message_id=_snapshot_id(account_id), folder_id=None),
            MailLabelAssignment(message_id=_snapshot_id(account_id), label_id="label"),
        ])
        return message.id


async def _rows(account_id: str, message_id: str) -> dict[str, int]:
    return {model.__tablename__: await _count(model, condition) for model, condition in _of_account(account_id, message_id).items()}


@asynccontextmanager
async def _failing_delete(table: str):
    """Let the database refuse every DELETE on ``table`` for as long as the block runs."""
    async with get_session_maker().begin() as session:
        await session.execute(text(
            "CREATE OR REPLACE FUNCTION injected_failure() RETURNS trigger LANGUAGE plpgsql AS "
            "$$ BEGIN RAISE EXCEPTION 'injected failure'; END $$"
        ))
        await session.execute(text(
            f'CREATE TRIGGER injected_failure BEFORE DELETE ON "{table}" FOR EACH STATEMENT EXECUTE FUNCTION injected_failure()'
        ))
    try:
        yield
    finally:
        async with get_session_maker().begin() as session:
            await session.execute(text(f'DROP TRIGGER injected_failure ON "{table}"'))


def test_failed_delete_changes_nothing_and_a_retry_removes_every_row(pg_db):
    async def run():
        from api.routers.api.v1.mail import accounts as routes

        # One account per step: the delete fails once on each table that holds rows of the account.
        for index, table in enumerate(model.__tablename__ for model in _of_account("", "")):
            account = await mail_account.create_account(
                provider="imap", auth_type="imap_password", email_address=f"delete-{index}@example.org"
            )
            message_id = await _populate(account.id)
            before = await _rows(account.id, message_id)
            assert before == _populated(), table

            async with _failing_delete(table):
                with pytest.raises(DBAPIError, match="injected failure"):
                    await routes.delete_account(account.id)
            assert await _rows(account.id, message_id) == before, table

            # The account is still there, so the same call can be repeated and removes every row.
            await routes.delete_account(account.id)
            assert set((await _rows(account.id, message_id)).values()) == {0}, table

    asyncio.run(run())


def test_unknown_account_answers_404_and_changes_nothing(pg_db):
    async def run():
        from api.routers.api.v1.mail import accounts as routes

        account = await mail_account.create_account(
            provider="imap", auth_type="imap_password", email_address="keep-me@example.org"
        )
        message_id = await _populate(account.id)
        before = await _rows(account.id, message_id)
        assert before == _populated()

        with pytest.raises(HTTPException) as refused:
            await routes.delete_account("unknown-account")
        assert refused.value.status_code == 404
        assert await _rows(account.id, message_id) == before

        # A delete that already succeeded answers the same way when it is repeated.
        await routes.delete_account(account.id)
        with pytest.raises(HTTPException) as repeated:
            await routes.delete_account(account.id)
        assert repeated.value.status_code == 404

    asyncio.run(run())


def test_shared_rule_stays_and_keeps_the_other_accounts_actions(pg_db):
    async def run():
        first = await mail_account.create_account(provider="imap", auth_type="imap_password", email_address="a@example.org")
        second = await mail_account.create_account(provider="imap", auth_type="imap_password", email_address="b@example.org")
        async with get_session_maker().begin() as session:
            rule = MailRule(account_id=None, name="shared")
            first_message = MailMessage(account_id=first.id, provider_uid="1")
            second_message = MailMessage(account_id=second.id, provider_uid="1")
            session.add_all([rule, first_message, second_message])
            session.add(MailRuleAction(rule_id=rule.id, message_id=first_message.id, kind="archive", run_id="run"))
            session.add(MailRuleAction(rule_id=rule.id, message_id=second_message.id, kind="archive", run_id="run"))
            # A second mail of the first account was deleted earlier; its run and action remain.
            gone_message_id = "deleted-message"
            run = MailRuleRun(rule_id=rule.id, rule_version=1, message_id=gone_message_id, account_id=first.id)
            session.add(run)
            session.add(MailRuleAction(rule_id=rule.id, message_id=gone_message_id, kind="archive", run_id=run.id))
            ids = (rule.id, first_message.id, second_message.id)

        assert await mail_account.delete_account(first.id) is True
        assert await _count(MailRuleAction, MailRuleAction.message_id == gone_message_id) == 0
        assert await _count(MailRuleRun, MailRuleRun.account_id == first.id) == 0
        assert await _count(MailRule, MailRule.id == ids[0]) == 1
        assert await _count(MailRuleAction, MailRuleAction.message_id == ids[1]) == 0
        assert await _count(MailRuleAction, MailRuleAction.message_id == ids[2]) == 1

    asyncio.run(run())


def test_insight_of_mail_an_inbox_rebuild_removed_goes_with_the_account(pg_db):
    async def run():
        from api.routers.api.v1.mail import accounts as routes

        account = await mail_account.create_account(provider="imap", auth_type="imap_password", email_address="a@example.org")
        other = await mail_account.create_account(provider="imap", auth_type="imap_password", email_address="b@example.org")
        removed = await mail_message.upsert_message(account_id=account.id, folder="INBOX", provider_uid="1")
        indexed = await mail_message.upsert_message(account_id=account.id, folder="ARCHIVE", provider_uid="2")
        kept = await mail_message.upsert_message(account_id=other.id, folder="INBOX", provider_uid="1")
        for message in (removed, indexed, kept):
            async with get_session_maker().begin() as session:
                session.add(MailInsight(message_id=message.id, model="synthetic"))
                session.add(MailClassification(message_id=message.id, category="other", tags=[], model="synthetic"))

        # An inbox rebuild removes the mail and leaves its insight, which then names no account.
        assert await mail_message.delete_folder(account.id, "INBOX") == 1
        assert await _count(MailMessage, MailMessage.id == removed.id) == 0
        assert await _count(MailInsight, MailInsight.message_id == removed.id) == 1
        assert await _count(MailClassification, MailClassification.message_id == removed.id) == 0

        # A stale orphan has no account reference. The account sweep removes it too.
        async with get_session_maker().begin() as session:
            session.add(MailClassification(message_id="orphan", category="other", tags=[], model="synthetic"))

        await routes.delete_account(account.id)
        assert await _count(MailInsight, MailInsight.message_id.in_([removed.id, indexed.id])) == 0
        assert await _count(MailClassification) == 1
        assert await _count(MailClassification, MailClassification.message_id == kept.id) == 1
        # The other account's mail is still in the index and keeps its insight.
        assert await _count(MailInsight, MailInsight.message_id == kept.id) == 1

    asyncio.run(run())


def test_provider_folder_delete_removes_index_and_dependents_under_one_sync_fence(pg_db):
    async def run():
        account = await mail_account.create_account(provider="microsoft", auth_type="oauth2", email_address="a@example.org")
        other = await mail_account.create_account(provider="microsoft", auth_type="oauth2", email_address="b@example.org")
        keys = ["PROVIDER:parent", "PROVIDER:child"]
        async with get_session_maker().begin() as session:
            removed = [MailMessage(account_id=account.id, folder=key, provider_uid="1") for key in keys]
            kept = [MailMessage(account_id=owner, folder=key, provider_uid="1") for owner, key in (
                (other.id, keys[1]), (account.id, "PROVIDER:sibling"), (account.id, "INBOX"),
            )]
            session.add(MailSyncState(account_id=account.id, connector_generation=7, status="syncing"))
            for mail in removed + kept:
                session.add_all([
                    mail,
                    MailFiling(message_id=mail.id, folder_id="folder"),
                    MailLabelAssignment(message_id=mail.id, label_id="label"),
                    MailInsight(message_id=mail.id, model="test-only"),
                    MailClassification(message_id=mail.id, category="other", tags=[], model="synthetic"),
                    MailAction(message_id=mail.id, account_id=mail.account_id, kind="move", previous_json="{}"),
                ])

        async def verify(removed_count, generation, status):
            removed_ids = [mail.id for mail in removed]
            kept_ids = [mail.id for mail in kept]
            for model in (MailMessage, MailFiling, MailLabelAssignment, MailInsight, MailClassification, MailAction):
                message_id = model.id if model is MailMessage else model.message_id
                assert await _count(model, message_id.in_(removed_ids)) == removed_count
                assert await _count(model, message_id.in_(kept_ids)) == len(kept_ids)
            async with get_session_maker()() as session:
                state = (await session.execute(select(MailSyncState).where(
                    MailSyncState.account_id == account.id))).scalar_one()
                assert (state.connector_generation, state.status) == (generation, status)

        async with _failing_delete("mail_message"):
            with pytest.raises(DBAPIError):
                await mail_message.delete_folder(account.id, keys, provider_deleted=True)
            await verify(2, 7, "syncing")

        assert await mail_message.delete_folder(account.id, keys, provider_deleted=True) == 2
        await verify(0, 8, "idle")
        assert await mail_message.delete_folder(account.id, keys, provider_deleted=True) == 0

    asyncio.run(run())


def test_assignments_of_snapshot_only_mail_go_with_the_account(pg_db):
    async def run():
        from api.routers.api.v1.mail import accounts as routes

        account = await mail_account.create_account(provider="imap", auth_type="imap_password", email_address="a@example.org")
        other = await mail_account.create_account(provider="imap", auth_type="imap_password", email_address="b@example.org")
        folder = await mail_filing.create_destination("Folder", "folder")
        label = await mail_filing.create_destination("Label", "label")
        mails = {}
        for owner in (account, other):
            message = await mail_message.upsert_message(account_id=owner.id, folder="ARCHIVE", provider_uid="1")
            await mail_filing.assign([message.id], folder_id=folder.id, add_labels=[label.id])
            # What the IMAP move-identity migration leaves behind: the mail is out of the index and
            # kept only as a reference snapshot, and its filing and label still name it.
            async with get_session_maker().begin() as session:
                row = await session.get(MailMessage, message.id)
                await mail_reference_snapshot.preserve(session, row)
                await session.delete(row)
            mails[owner.id] = message.id
        assert await _count(MailMessage, MailMessage.id.in_(mails.values())) == 0
        for model in (MailReferenceSnapshot, MailFiling, MailLabelAssignment):
            assert await _count(model) == 2

        await routes.delete_account(account.id)
        assert await _count(MailReferenceSnapshot, MailReferenceSnapshot.id == mails[account.id]) == 0
        assert await _count(MailFiling, MailFiling.message_id == mails[account.id]) == 0
        assert await _count(MailLabelAssignment, MailLabelAssignment.message_id == mails[account.id]) == 0
        # The other account's snapshot-only mail keeps its snapshot, its folder and its label.
        assert await _count(MailReferenceSnapshot, MailReferenceSnapshot.id == mails[other.id]) == 1
        assert await _count(MailFiling, MailFiling.message_id == mails[other.id], MailFiling.folder_id == folder.id) == 1
        assert await _count(MailLabelAssignment, MailLabelAssignment.message_id == mails[other.id],
                            MailLabelAssignment.label_id == label.id) == 1

    asyncio.run(run())


async def _wait_until_blocked(blocker_pid: int, waiting: asyncio.Task) -> None:
    async with asyncio.timeout(5):
        while True:
            assert not waiting.done(), "The overlapping transaction finished without waiting"
            async with get_session_maker()() as session:
                blocked = await session.scalar(text(
                    "SELECT EXISTS (SELECT 1 FROM pg_stat_activity "
                    "WHERE datname = current_database() AND :blocker = ANY(pg_blocking_pids(pid)))"
                ), {"blocker": blocker_pid})
            if blocked:
                return
            await asyncio.sleep(0.01)


@pytest.mark.parametrize("writer", ["filing", "insight", "action", "credential", "sign_in", "intent", "job", "rule_run"])
def test_writers_wait_for_delete_and_cannot_recreate_rows(pg_db, monkeypatch, writer):
    from db.accessors import mail_action, mail_credential, mail_job, mail_oauth_intent, mail_rule, mail_rule_run

    async def run():
        account = await mail_account.create_account(provider="imap", auth_type="imap_password", email_address="a@example.org")
        message = await mail_message.upsert_message(account_id=account.id, folder="INBOX", provider_uid="1", body_text="Original")
        folder = await mail_filing.create_destination("Folder", "folder")
        label = await mail_filing.create_destination("Label", "label")
        rule = await mail_rule.create(name="Shared")
        intent = MailOAuthIntent(
            state_digest="test-only", provider="google", redirect_uri="https://app.example/callback",
            account_id=account.id, encrypted_verifier="test-only", expires_at=utcnow() + timedelta(minutes=10),
        )
        writes = {
            "filing": lambda: mail_filing.assign([message.id], folder_id=folder.id, add_labels=[label.id]),
            "insight": lambda: mail_insight.store_if_missing(
                message.id, points=["Original"], deadline=None, needs_reply=False, followups=[], model="synthetic",
                category="work", tags=[], summarized=message.body_text,
            ),
            "action": lambda: mail_action.record(message_id=message.id, account_id=account.id,
                                                kind="archive", previous_json="{}"),
            "credential": lambda: mail_credential.store_credential(
                account_id=account.id, kind="imap_password", encrypted_payload="test-only",
            ),
            "sign_in": lambda: mail_credential.store_sign_in(
                account_id=account.id, kind="imap_password", encrypted_payload="test-only",
            ),
            "intent": lambda: mail_oauth_intent.add(intent, now=utcnow(), keep=20),
            "job": lambda: mail_job.enqueue_insights(account.id),
            "rule_run": lambda: mail_rule_run.create_once(rule.id, rule.version, message.id, account.id),
        }

        at_commit = asyncio.get_running_loop().create_future()
        resume = asyncio.Event()

        @asynccontextmanager
        async def pause_delete():
            async with get_session_maker()() as session:
                commit = session.commit

                async def paused_commit():
                    # Flush the ORM account DELETE as well as the already executed sweeps.
                    await session.flush()
                    at_commit.set_result(await session.scalar(text("SELECT pg_backend_pid()")))
                    await resume.wait()
                    await commit()

                monkeypatch.setattr(session, "commit", paused_commit)
                yield session

        monkeypatch.setattr(mail_account, "get_session_maker", lambda: pause_delete)
        async with asyncio.timeout(10), asyncio.TaskGroup() as tasks:
            deleting = tasks.create_task(mail_account.delete_account(account.id))
            pid = await at_commit

            async def write():
                if writer == "job":
                    assert await writes[writer]() is False
                elif writer == "insight":
                    assert await writes[writer]() is None
                else:
                    with pytest.raises(LookupError):
                        await writes[writer]()

            writing = tasks.create_task(write())
            await _wait_until_blocked(pid, writing)
            resume.set()
            assert await deleting
            await writing

        assert set((await _rows(account.id, message.id)).values()) == {0}
        assert await mail_rule.get(rule.id) is not None

    asyncio.run(run())


@pytest.mark.parametrize("rebuild", [False, True])
def test_delete_removes_filing_committed_while_mail_is_being_removed(pg_db, rebuild):
    from db.accessors import mail_sync_state
    async def run():
        account = await mail_account.create_account(provider="imap", auth_type="imap_password", email_address="a@example.org")
        message = await mail_message.upsert_message(account_id=account.id, folder="INBOX", provider_uid="1")
        folder = await mail_filing.create_destination("Folder", "folder")
        label = await mail_filing.create_destination("Label", "label")

        state = await mail_sync_state.save_state(account_id=account.id, cursor="live")

        async def remove_mail():
            if rebuild:
                async with mail_sync_state.sync_transaction(account.id, state, verified=False) as session_state:
                    assert await mail_message.delete_folder(account.id, "INBOX", session=session_state[0]) == 1
            return await mail_account.delete_account(account.id)

        async with asyncio.timeout(10), asyncio.TaskGroup() as tasks:
            async with get_session_maker().begin() as session:
                await mail_filing.assign([message.id], folder_id=folder.id, add_labels=[label.id], session=session)
                pid = await session.scalar(text("SELECT pg_backend_pid()"))
                deleting = tasks.create_task(remove_mail())
                await _wait_until_blocked(pid, deleting)
            assert await deleting

        assert set((await _rows(account.id, message.id)).values()) == {0}

    asyncio.run(run())


def test_body_refresh_finishing_after_delete_does_not_queue_an_insight_job(pg_db):
    from api.mail import sync

    async def run():
        account = await mail_account.create_account(provider="imap", auth_type="imap_password", email_address="a@example.org")
        message = await mail_message.upsert_message(account_id=account.id, folder="INBOX", provider_uid="1", body_text="Old text")
        fetching, resume = asyncio.Event(), asyncio.Event()

        class Provider:
            async def fetch_bodies(self, account, messages, *, max_body_chars):
                assert [row.id for row in messages] == [message.id]
                fetching.set()
                await resume.wait()
                return {"1": {"body_text": "Updated text " * 100, "snippet": "Updated text"}}

        async with asyncio.timeout(10), asyncio.TaskGroup() as tasks:
            refresh = tasks.create_task(sync.refresh_bodies(account, Provider()))
            await fetching.wait()
            assert await mail_account.delete_account(account.id)
            resume.set()
            assert await refresh == []

        assert set((await _rows(account.id, message.id)).values()) == {0}

    asyncio.run(run())


@pytest.mark.parametrize("stage", ["prepare", "dispatch"])
def test_rule_job_continues_when_account_delete_removes_a_run(pg_db, monkeypatch, stage):
    from api.mail import action_capabilities, actions, jobs, rules
    from db.accessors import mail_rule, mail_rule_run

    async def run():
        removed = await mail_account.create_account(provider="imap", auth_type="imap_password", email_address="a@example.org")
        kept = await mail_account.create_account(provider="imap", auth_type="imap_password", email_address="b@example.org")
        message = await mail_message.upsert_message(account_id=kept.id, folder="INBOX", provider_uid="1")
        first = await mail_rule.create(name="First", mark_read=True)
        second = await mail_rule.create(name="Second", flag=True)
        dispatched = []

        async def require_action(account, kind):
            assert account.id == kept.id

        async def apply_action(message_id, kind):
            assert message_id == message.id
            dispatched.append(kind)

        async def remove_account():
            # Re-scoping a shared rule can leave historical runs on other accounts.
            await mail_rule.update(first.id, first.version, account_id=removed.id)
            assert await mail_account.delete_account(removed.id)

        if stage == "prepare":
            prepare = mail_rule_run.prepare

            async def prepare_after_delete(run_id, matcher, *, snapshot):
                if await _count(MailRuleRun, MailRuleRun.id == run_id, MailRuleRun.rule_id == first.id):
                    await remove_account()
                return await prepare(run_id, matcher, snapshot=snapshot)

            monkeypatch.setattr(mail_rule_run, "prepare", prepare_after_delete)
        else:
            dispatch = rules.dispatch_rule_run

            async def dispatch_after_delete(run, **kwargs):
                if run.rule_id == first.id:
                    assert run.status == "local_done"
                    await remove_account()
                return await dispatch(run, **kwargs)

            monkeypatch.setattr(rules, "dispatch_rule_run", dispatch_after_delete)

        monkeypatch.setattr(action_capabilities, "require_action", require_action)
        monkeypatch.setattr(actions, "apply_action", apply_action)
        payload = {"account_id": kept.id, "message_id": message.id,
                   "rules": [[first.id, first.version], [second.id, second.version]]}
        for attempt in (1, 2):
            await jobs._rules_with_lease(payload, "test-job", attempt)
        assert dispatched == ["flag"]
        assert await _count(MailRuleRun, MailRuleRun.rule_id == first.id) == 0
        assert await _count(MailRuleAction, MailRuleAction.rule_id == first.id) == 0
        assert await _count(MailRuleRun, MailRuleRun.rule_id == second.id, MailRuleRun.status == "done") == 1

    asyncio.run(run())
