"""In-memory accessor replacement for mail tests, scoped to each fixture invocation."""

import json
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from sqlalchemy.exc import IntegrityError
from db.accessors import mail_account, mail_action, mail_credential, mail_draft_attachment, mail_filing, mail_insight, mail_sync_state, mail_job, mail_message, mail_oauth_intent, mail_reference_snapshot, mail_rule_run
from db.accessors import mail_unsubscribe_attempt, notification, notification_settings, push_subscription
from db.models.notification import Notification
from db.models.notification_settings import NotificationSettings
from db.models.push_subscription import PushSubscription
from db.models.mail_unsubscribe_attempt import MailUnsubscribeAttempt
from db.models.mail_draft_attachment import MailDraftAttachment
from db.models.mail_job import MailJob
from db.models.mail_account import MailAccount
from db.models.mail_message import PROVIDER_FOLDER
from db.models.mail_sync_state import MailSyncState


class FakeStore:
    def __init__(self, monkeypatch):
        self.accounts = {}
        self.credentials = {}
        self.states = {}
        self.jobs = {}
        self.unread = {}
        self.messages = {}
        self.actions = {}
        self.attempts = {}

        async def begin(account_id, address, method):
            row = MailUnsubscribeAttempt(account_id=account_id, sender_address=address, method=method)
            self.attempts[row.id] = row
            return row.id

        async def finish(attempt_id, outcome):
            self.attempts[attempt_id].outcome = outcome

        async def history(account_ids):
            return {}

        self.notifications = {}
        self.notification_failure = None

        async def create_notification(kind, params, target, dedupe_key, *, now=None, job_kind=None):
            """The unique dedupe key keeps one row per key, as the table's constraint does.

            Like the accessor's transaction, a new row and its job are stored together or not at all.
            """
            if self.notification_failure is not None:
                raise self.notification_failure
            if dedupe_key in self.notifications:
                return None
            row = Notification(kind=kind, params_json=params, target=target, dedupe_key=dedupe_key)
            if job_kind is not None:
                await self.job_enqueue(job_kind, {"notification_id": row.id}, dedupe_key=f"{job_kind}:{row.id}")
            self.notifications[dedupe_key] = row
            return row

        def listed():
            return sorted((row for row in self.notifications.values() if row.dismissed_at is None),
                          key=lambda row: (row.created_at, row.id), reverse=True)

        async def list_notifications(cursor, limit, *, now=None):
            """One page, whether more follow, and the unread count, like the accessor's one snapshot."""
            shown_from = (now or datetime.now(UTC)) - notification.RETENTION
            rows = [row for row in listed() if (row.read_at is None or row.read_at > shown_from)
                    and (cursor is None or (row.created_at, row.id) < cursor)]
            return rows[:limit], len(rows) > limit, sum(row.read_at is None for row in listed())

        async def mark_notification_read(notification_id, *, now=None):
            row = next((row for row in listed() if row.id == notification_id), None)
            if row is not None and row.read_at is None:
                row.read_at = now or datetime.now(UTC)
            return row is not None

        async def mark_all_notifications_read(*, now=None):
            unread = [row for row in listed() if row.read_at is None]
            for row in unread:
                row.read_at = now or datetime.now(UTC)
            return len(unread)

        async def cleanup_notifications(now=None, *, keep_keys=()):
            limit = (now or datetime.now(UTC)) - notification.RETENTION
            gone = [key for key, row in self.notifications.items()
                    if row.read_at is not None and row.read_at <= limit and key not in keep_keys]
            for key in gone:
                del self.notifications[key]
            return len(gone)

        async def sign_in_epochs(*, expired_only=False, account_id=None):
            return {state.account_id: state.auth_epoch for state in self.states.values()
                    if state.account_id in self.accounts and account_id in (None, state.account_id)
                    and (not expired_only or state.sign_in_expired or state.last_error == mail_sync_state.AUTH_EXPIRED)}

        def end_sign_in_episode(account_id, *, observed=None) -> bool:
            """``end_sign_in_episode`` as the accessor commits it."""
            state = self.states.get(account_id)
            if state is None:
                return False
            if observed is not None and not mail_sync_state.same_sign_in_state(state, observed):
                return False
            # A copy, so a poll that still holds the row it claimed is stale, as its row lock would find.
            state = self.states[account_id] = state.model_copy(update={"connector_generation": state.connector_generation + 1})
            state.start_sign_in_episode()
            if state.status == "syncing" or state.last_error == mail_sync_state.AUTH_EXPIRED:
                state.status, state.last_error = "idle", ""
            return True

        async def renew_sign_in(account_id, observed):
            return end_sign_in_episode(account_id, observed=observed)

        async def store_sign_in(*, account_id, kind, encrypted_payload):
            """One step, as the accessor's one commit: the credential and the ended sign-in episode."""
            end_sign_in_episode(account_id)
            self.credentials[account_id, kind] = encrypted_payload

        monkeypatch.setattr(mail_sync_state, "sign_in_epochs", sign_in_epochs)
        monkeypatch.setattr(mail_sync_state, "renew_sign_in", renew_sign_in)
        monkeypatch.setattr(mail_credential, "store_sign_in", store_sign_in)
        async def unread_notification_of_kind(notification_id, *, switches=None):
            """The accessor's rule: an entry of a switched kind belongs to the activation that stored it."""
            row = next((row for row in listed() if row.id == notification_id and row.read_at is None), None)
            if row is None:
                return None
            unread = [other for other in listed() if other.kind == row.kind and other.read_at is None]
            column = (switches or {}).get(row.kind)
            if column is not None:
                since = getattr(self.notification_settings, column)
                if since is None or row.created_at < since:
                    return None
                unread = [other for other in unread if other.created_at >= since]
            return row, len(unread)

        # Web Push subscriptions by endpoint hash, bounded like the accessor's table.
        self.push_subscriptions = {}

        async def store_subscription(endpoint_hash, encrypted_payload, *, keep):
            row = self.push_subscriptions.get(endpoint_hash)
            if row is None:
                row = self.push_subscriptions[endpoint_hash] = PushSubscription(endpoint_hash=endpoint_hash, encrypted_payload=encrypted_payload)
            row.encrypted_payload, row.updated_at = encrypted_payload, datetime.now(UTC)
            newest = sorted(self.push_subscriptions.values(), key=lambda item: (item.updated_at, item.id), reverse=True)[:keep]
            self.push_subscriptions = {item.endpoint_hash: item for item in self.push_subscriptions.values() if item in newest or item is row}
            return row

        async def get_subscription(endpoint_hash):
            return self.push_subscriptions.get(endpoint_hash)

        async def list_subscriptions():
            return sorted(self.push_subscriptions.values(), key=lambda item: (item.created_at, item.id))

        async def count_subscriptions():
            return len(self.push_subscriptions)

        async def set_subscription_details(endpoint_hash, details):
            row = self.push_subscriptions.get(endpoint_hash)
            if row is not None:
                row.details = details
            return row

        async def remove_subscription(endpoint_hash):
            return self.push_subscriptions.pop(endpoint_hash, None) is not None

        async def remove_subscription_by_id(subscription_id):
            found = [key for key, row in self.push_subscriptions.items() if row.id == subscription_id]
            for key in found:
                del self.push_subscriptions[key]
            return bool(found)

        monkeypatch.setattr(push_subscription, "store", store_subscription)
        monkeypatch.setattr(push_subscription, "get", get_subscription)
        monkeypatch.setattr(push_subscription, "list_all", list_subscriptions)
        monkeypatch.setattr(push_subscription, "count", count_subscriptions)
        monkeypatch.setattr(push_subscription, "set_details", set_subscription_details)
        monkeypatch.setattr(push_subscription, "remove", remove_subscription)
        monkeypatch.setattr(push_subscription, "remove_by_id", remove_subscription_by_id)
        async def notification_has_key(dedupe_key):
            return dedupe_key in self.notifications

        monkeypatch.setattr(notification, "has_key", notification_has_key)

        # The owner's notification switches, and the "important mail" rules of the accessors: which
        # new deliveries become candidates and how a notification step decides them. ``filed``
        # holds the IDs of mail in an app folder.
        self.notification_settings = NotificationSettings()
        self.filed = set()
        self.batches = 0

        async def get_notification_settings():
            return self.notification_settings

        async def store_due_summary(entry, *, expected_since, now=None):
            since = self.notification_settings.due_tasks_since
            if since is None or since != expected_since:
                return False
            return await create_notification(
                entry.kind, entry.params, entry.target, entry.dedupe_key,
                now=max(now or datetime.now(UTC), since), job_kind=entry.job_kind) is not None

        async def mark_important_candidates(session, deliveries, *, not_before=None):
            since = self.notification_settings.important_mail_since
            cutoff = since if since is None or not_before is None else max(since, not_before)
            marked = 0
            # One call is one sync run: its candidates share a batch.
            self.batches += 1
            for message_id, delivered_at in deliveries.items():
                row = self.messages.get(message_id)
                if since is None or row is None or delivered_at is None or delivered_at < cutoff or row.is_read or row.unverified_connector:
                    continue
                # Mail the account already holds under another row is no delivery, and neither is
                # mail that was reported once.
                held = row.rfc_message_id and any(
                    other.account_id == row.account_id and other.rfc_message_id == row.rfc_message_id and other.id not in deliveries
                    for other in self.messages.values())
                if held or row.important_notified_at is not None:
                    continue
                row.important_candidate_at, row.important_batch, row.important_waiting_since = delivered_at, f"batch-{self.batches}", None
                marked += 1
            return marked

        async def settle_important_candidates(account_id, *, not_before, patience, entry_of, now):
            since = self.notification_settings.important_mail_since
            if since is None:
                return mail_message.ImportantReport()
            cutoff = max(since, not_before)
            important, open_batches, dropped, first_wait, waiting = {}, set(), [], [], 0
            for row in sorted(self.messages.values(), key=lambda row: row.id):
                if row.account_id != account_id or row.important_candidate_at is None:
                    continue
                insight = self.insights.get(row.id)
                batch = row.important_batch or ""
                listed = row.folder == "INBOX" and not row.is_read and not row.unverified_connector and row.id not in self.filed
                if not listed or row.important_candidate_at < cutoff:
                    dropped.append(row)
                elif row.is_flagged or (insight is not None and (insight.deadline is not None or insight.needs_reply)):
                    important.setdefault(batch, []).append(row)
                elif insight is not None or (row.important_waiting_since is not None and row.important_waiting_since + patience <= now):
                    dropped.append(row)
                else:
                    waiting += 1
                    open_batches.add(batch)
                    if row.important_waiting_since is None:
                        first_wait.append(row)
            # A batch is reported once none of its candidates waits; until then its mails keep their marker.
            finished = [rows for batch, rows in important.items() if batch not in open_batches]
            # One transaction, as in the accessor: a store that fails changes no marker.
            stored = 0
            for rows in finished:
                entry = entry_of(sorted(row.id for row in rows))
                stored += await create_notification(entry.kind, entry.params, entry.target, entry.dedupe_key, now=now, job_kind=entry.job_kind) is not None
            for rows in finished:
                for row in rows:
                    row.important_notified_at = now
            for row in [row for rows in finished for row in rows] + dropped:
                row.important_candidate_at = row.important_batch = row.important_waiting_since = None
            for row in first_wait:
                row.important_waiting_since = now
            return mail_message.ImportantReport(reported=sum(len(rows) for rows in finished), stored=stored, waiting=waiting)

        async def important_candidate_accounts():
            return sorted({row.account_id for row in self.messages.values() if row.important_candidate_at is not None})

        async def job_has_open(dedupe_key):
            return any(job.dedupe_key == dedupe_key and job.status in ("queued", "running") for job in self.jobs.values())

        async def queue_insights(session, account_id):
            """The accessor's rule: with the sync's commit; an open job stays, a waiting one is moved to now."""
            if self.queue_insights_failure is not None:
                raise self.queue_insights_failure
            now = datetime.now(UTC)
            job = next((job for job in self.jobs.values() if job.dedupe_key == f"insights:{account_id}" and job.status in ("queued", "running")), None)
            if job is None:
                await self.job_enqueue("insights", {"account_id": account_id}, dedupe_key=f"insights:{account_id}")
            elif job.status == "queued" and job.run_after > now:
                job.run_after = now

        @asynccontextmanager
        async def writing(*, account_id=None):
            yield None

        self.queue_insights_failure = None
        monkeypatch.setattr(mail_job, "queue_insights", queue_insights)
        monkeypatch.setattr(mail_message, "writing", writing)

        monkeypatch.setattr(notification_settings, "get", get_notification_settings)
        monkeypatch.setattr(notification_settings, "store_due_summary", store_due_summary)
        monkeypatch.setattr(mail_message, "mark_important_candidates", mark_important_candidates)
        monkeypatch.setattr(mail_message, "settle_important_candidates", settle_important_candidates)
        monkeypatch.setattr(mail_message, "important_candidate_accounts", important_candidate_accounts)
        monkeypatch.setattr(mail_job, "has_open", job_has_open)
        monkeypatch.setattr(notification, "unread_of_kind", unread_notification_of_kind)
        monkeypatch.setattr(notification, "cleanup", cleanup_notifications)
        monkeypatch.setattr(notification, "create", create_notification)
        monkeypatch.setattr(notification, "listing", list_notifications)
        monkeypatch.setattr(notification, "mark_read", mark_notification_read)
        monkeypatch.setattr(notification, "mark_all_read", mark_all_notifications_read)
        monkeypatch.setattr(mail_unsubscribe_attempt, "begin", begin)
        monkeypatch.setattr(mail_unsubscribe_attempt, "finish", finish)
        monkeypatch.setattr(mail_unsubscribe_attempt, "history", history)
        self.insights = {}
        self.oauth_intents = {}
        self.draft_attachments = {}

        async def add_upload(*, proposal_id, name, content_type, content):
            row = MailDraftAttachment(proposal_id=proposal_id, name=name, content_type=content_type, content=content)
            row.size = len(content)
            self.draft_attachments[row.id] = row
            return row

        async def get_upload(upload_id):
            row = self.draft_attachments.get(upload_id)
            return row.model_copy() if row else None

        async def list_uploads(proposal_id):
            return [row.model_copy() for row in self.draft_attachments.values() if row.proposal_id == proposal_id]

        async def total_upload_bytes(proposal_id):
            return sum(row.size for row in self.draft_attachments.values() if row.proposal_id == proposal_id)

        async def delete_uploads(proposal_id):
            for key in [key for key, row in self.draft_attachments.items() if row.proposal_id == proposal_id]:
                del self.draft_attachments[key]

        async def sweep_uploads():
            return 0

        async def add_upload_in_session(session, *, proposal_id, name, content_type, content):
            return await add_upload(proposal_id=proposal_id, name=name, content_type=content_type, content=content)

        async def total_upload_bytes_in_session(session, proposal_id):
            return await total_upload_bytes(proposal_id)

        async def delete_uploads_in_session(session, proposal_id):
            await delete_uploads(proposal_id)

        async def delete_uploads_many_in_session(session, proposal_ids):
            for proposal_id in proposal_ids:
                await delete_uploads(proposal_id)

        monkeypatch.setattr(mail_draft_attachment, "add", add_upload)
        monkeypatch.setattr(mail_draft_attachment, "get", get_upload)
        monkeypatch.setattr(mail_draft_attachment, "list_for_proposal", list_uploads)
        monkeypatch.setattr(mail_draft_attachment, "total_bytes_for_proposal", total_upload_bytes)
        monkeypatch.setattr(mail_draft_attachment, "delete_for_proposal", delete_uploads)
        monkeypatch.setattr(mail_draft_attachment, "sweep_expired", sweep_uploads)
        monkeypatch.setattr(mail_draft_attachment, "add_in_session", add_upload_in_session)
        monkeypatch.setattr(mail_draft_attachment, "total_bytes_for_proposal_in_session", total_upload_bytes_in_session)
        monkeypatch.setattr(mail_draft_attachment, "delete_for_proposal_in_session", delete_uploads_in_session)
        monkeypatch.setattr(mail_draft_attachment, "delete_for_proposals_in_session", delete_uploads_many_in_session)

        async def add_intent(row, *, now, keep):
            live = sorted((item for item in self.oauth_intents.values() if item.expires_at > now), key=lambda item: item.expires_at)
            self.oauth_intents = {item.state_digest: item for item in live[max(len(live) - (keep - 1), 0):]}
            self.oauth_intents[row.state_digest] = row

        async def consume_intent(state_digest):
            return self.oauth_intents.pop(state_digest, None)

        async def count_intents():
            return len(self.oauth_intents)

        monkeypatch.setattr(mail_oauth_intent, "add", add_intent)
        monkeypatch.setattr(mail_oauth_intent, "consume", consume_intent)
        monkeypatch.setattr(mail_oauth_intent, "count", count_intents)
        async def no_filings(message_ids):
            return {}
        monkeypatch.setattr(mail_filing, "for_messages", no_filings)
        for name in ("save", "get_many", "mark_undone", "release", "latest_open", "delete_for_account"):
            monkeypatch.setattr(mail_action, name, getattr(self, "action_" + name))
        monkeypatch.setattr(mail_message, "get_message", self.get_message)
        monkeypatch.setattr(mail_message, "known_uids", self.known_uids)
        monkeypatch.setattr(mail_message, "legacy_imap_uidvalidity", self.legacy_imap_uidvalidity)
        async def imap_generation_reset(session, account_id, generation):
            state = self.states.get(account_id)
            return bool(state and state.cursor) and state.cursor.partition(':')[0] != generation
        monkeypatch.setattr(mail_message, "imap_generation_reset", imap_generation_reset)
        monkeypatch.setattr(mail_message, "commit_trash_move", self.commit_trash_move)
        monkeypatch.setattr(mail_sync_state, "sync_transaction", self.sync_transaction)
        monkeypatch.setattr(mail_message, "savepoint", self.savepoint)
        monkeypatch.setattr(mail_message, "resolve_aliases", self.resolve_aliases)
        monkeypatch.setattr(mail_message, "has_messages_from_accounts", self.has_messages_from_accounts)
        async def no_snapshot(message_id):
            return None
        monkeypatch.setattr(mail_reference_snapshot, "read", no_snapshot)
        monkeypatch.setattr(mail_message, "set_state", self.set_message_state)
        monkeypatch.setattr(mail_message, "delete_duplicate", self.delete_duplicate)

        async def no_loaded_copies(session, *args, **options):
            """This store holds no rows of the historical import."""
            return 0

        monkeypatch.setattr(mail_message, "absorb_loaded_copies", no_loaded_copies)
        monkeypatch.setattr(mail_message, "drop_gone", no_loaded_copies)

        def remove_message_rows(message_id):
            del self.messages[message_id]
            self.actions = {key: row for key, row in self.actions.items() if row.message_id != message_id}
            self.insights.pop(message_id, None)

        async def delete_message(message):
            """Remove only the trash identity the provider confirmed."""
            message_id = message.id
            current = self.messages.get(message_id)
            if current is None or (current.account_id, current.folder, current.provider_uid) != (
                message.account_id, "TRASH", message.provider_uid
            ):
                return False
            remove_message_rows(message_id)
            return True

        monkeypatch.setattr(mail_message, "delete_message", delete_message)

        async def delete_folder(account_id, folder, *, provider_deleted, indexed_before=None,
                                imap_aliases=(), alias_indexed_before=None):
            assert provider_deleted
            keys = {folder} if isinstance(folder, str) else set(folder)
            ids = [
                row.id for row in self.messages.values() if row.account_id == account_id and (
                    (row.folder in keys and (indexed_before is None or row.created_at <= indexed_before))
                    or (alias_indexed_before is not None and row.created_at <= alias_indexed_before
                        and self.is_imap_alias_mail(row, imap_aliases))
                )
            ]
            for message_id in ids:
                remove_message_rows(message_id)
            return len(ids)

        monkeypatch.setattr(mail_message, "delete_folder", delete_folder)

        async def rename_provider_folder_key(account_id, old_key, new_key, *, session=None, imap_aliases=()):
            changed = 0
            for row in self.messages.values():
                if row.account_id == account_id and (row.folder == old_key or self.is_imap_alias_mail(row, imap_aliases)):
                    row.folder = new_key
                    changed += 1
            return changed

        monkeypatch.setattr(mail_message, "rename_provider_folder_key", rename_provider_folder_key)
        async def publish_flag(message, updates):
            await self.set_message_state(message.id, **updates)
        monkeypatch.setattr(mail_message, "publish_flag", publish_flag)
        monkeypatch.setattr(mail_message, "stale_body_texts", self.stale_body_texts)
        monkeypatch.setattr(mail_message, "stale_bodies", self.stale_bodies)
        monkeypatch.setattr(mail_message, "set_body", self.set_body)
        for name in ("enqueue", "claim_next", "cancel", "finish", "fail", "defer", "latest_for_account", "delete_for_account", "connector_label_checks"):
            monkeypatch.setattr(mail_job, name, getattr(self, "job_" + name))
        async def no_rules(session, account_id, message_ids):
            return None
        monkeypatch.setattr(mail_job, "queue_mail_rules", no_rules)
        async def no_rebuild_notice(session, account_id, generation):
            return None
        monkeypatch.setattr(mail_rule_run, "record_imap_rebuild", no_rebuild_notice)
        async def no_import_notice(session, account_id, notice_id, status):
            return None
        monkeypatch.setattr(mail_rule_run, "record_import_notice", no_import_notice)
        monkeypatch.setattr(mail_message, "count_unread", self.count_unread)
        async def count_newsletter_senders(*, account_ids=None, chat_only=False):
            return 0
        monkeypatch.setattr(mail_message, "count_newsletter_senders", count_newsletter_senders)
        monkeypatch.setattr(mail_message, "count_for_account", self.count_for_account)
        monkeypatch.setattr(mail_message, "stored_provider_folders", self.stored_provider_folders)
        async def newsletter_senders(*, account_ids=None, chat_only=False, sender_address=None):
            return []
        monkeypatch.setattr(mail_message, "newsletter_senders", newsletter_senders)
        for module, names in (
            (mail_account, ("list_accounts", "get_account", "get_account_by_email", "create_account", "touch_account", "update_display_name", "update_backfill", "delete_account")),
            (mail_credential, ("load_credential", "store_credential")),
            (mail_sync_state, ("get_state", "save_state", "fail_poll")),
        ):
            for name in names:
                monkeypatch.setattr(module, name, getattr(self, name))
        async def delete_credentials(account_id):
            for key in list(self.credentials):
                if key[0] == account_id:
                    del self.credentials[key]
        async def delete_state(account_id):
            self.states.pop(account_id, None)
        monkeypatch.setattr(mail_credential, "delete_for_account", delete_credentials)
        monkeypatch.setattr(mail_sync_state, "delete_for_account", delete_state)

    async def get_message(self, message_id, *, include_html=False, owner_view=False, local_spam=False):
        row = self.messages.get(message_id)
        if row is None:
            target = (await self.resolve_aliases([message_id])).get(message_id)
            row = self.messages.get(target)
        from db.models.mail_message import READ_ONLY_FOLDERS
        return row.model_copy() if row and (owner_view or row.folder not in READ_ONLY_FOLDERS or (local_spam and row.folder == "SPAM")) else None

    async def known_uids(self, account_id, folder, *, verified_only=False, session=None):
        return {row.provider_uid: row.id for row in self.messages.values()
                if row.account_id == account_id and row.folder == folder and (not verified_only or not row.unverified_connector)}

    async def legacy_imap_uidvalidity(self, message):
        row = self.messages.get(message.id)
        state = self.states.get(message.account_id)
        if row is None or state is None or (row.account_id, row.folder, row.provider_uid, row.rfc_message_id) != (
            message.account_id, "INBOX", message.provider_uid, message.rfc_message_id
        ):
            return None
        validity, _, position = state.cursor.partition(":")
        return validity if validity.isdigit() and position.partition(":")[0].isdigit() else None

    @asynccontextmanager
    async def sync_transaction(self, account_id, previous, *, verified):
        yield None, self.states[account_id]

    @asynccontextmanager
    async def savepoint(self, session):
        """As the accessor: when the block raises, the stored mails are as they were before it."""
        before = [(key, row, row.model_dump()) for key, row in self.messages.items()]
        try:
            yield
        except BaseException:
            self.messages.clear()
            for key, row, values in before:
                for name, value in values.items():
                    setattr(row, name, value)
                self.messages[key] = row
            raise

    async def commit_trash_move(self, message, updates, *, action=None, undo_id=None):
        updates = updates.copy()
        validity = updates.pop("imap_source_uidvalidity", None)
        if message.folder == "INBOX" and updates["folder"] != "INBOX" and self.accounts[message.account_id].provider in ("imap", "microsoft"):
            record = action or self.actions[undo_id]
            record.inbox_source_uid = message.provider_uid
            record.imap_source_uidvalidity = validity
        await self.set_message_state(message.id, **updates)
        if "imap_uidvalidity" in updates:
            self.messages[message.id].imap_uidvalidity = updates["imap_uidvalidity"]
        if action:
            self.actions[action.id] = action

    async def has_messages_from_accounts(self, message_ids, account_ids):
        for message_id in message_ids:
            row = await self.get_message(message_id)
            if row and row.account_id in account_ids:
                return True
        return False

    async def resolve_aliases(self, message_ids):
        return {alias: row.id for row in self.messages.values() if not row.unverified_connector
                for alias in set(message_ids).intersection(row.connector_alias_ids)}

    async def set_message_state(self, message_id, **kwargs):
        target = (await self.resolve_aliases([message_id])).get(message_id, message_id)
        row = self.messages.get(target)
        if row:
            folder = kwargs.get("folder", row.folder)
            uid = kwargs.get("provider_uid", row.provider_uid)
            if any(other.id != row.id and (other.account_id, other.folder, other.provider_uid) == (row.account_id, folder, uid) for other in self.messages.values()):
                raise IntegrityError("unique", {}, Exception())
            for key, value in kwargs.items():
                if value is not None:
                    setattr(row, key, value)
            return row.model_copy()
        return None

    def _stale(self, account_id, folder, version):
        return [row for row in self.messages.values() if row.account_id == account_id and row.folder == folder and row.body_version < version]

    async def stale_body_texts(self, account_id, folder, version, uids, *, session=None):
        return {row.provider_uid: row.body_text for row in self._stale(account_id, folder, version) if row.provider_uid in uids}

    async def stale_bodies(self, account_id, folder, version, *, limit, exclude=()):
        return [row.model_copy() for row in self._stale(account_id, folder, version) if row.id not in exclude][:limit]

    async def set_body(self, message_id, *, body_version, body_text=None, snippet=None, body_complete=False, drop_insight=False):
        row = self.messages[message_id]
        row.body_version = body_version
        row.body_complete = body_complete and body_text is not None
        if body_text is not None:
            row.body_text = body_text
        if snippet is not None:
            row.snippet = snippet
        if drop_insight:
            self.insights.pop(message_id, None)

    async def delete_duplicate(self, account_id, folder, provider_uid, *, keep_id, rfc_message_id):
        for key, row in list(self.messages.items()):
            if key != keep_id and rfc_message_id and (row.account_id, row.folder, row.provider_uid, row.rfc_message_id) == (account_id, folder, provider_uid, rfc_message_id):
                del self.messages[key]
                return True
        return False

    async def action_record(self, **kwargs):
        return await mail_action.record(**kwargs)

    async def action_save(self, row):
        self.actions[row.id] = row

    async def action_get_many(self, ids):
        return [row for key, row in self.actions.items() if key in ids]

    async def action_mark_undone(self, action_id, at):
        row = self.actions.get(action_id)
        if row is None or row.undone_at is not None:
            return False
        row.undone_at = at
        return True

    async def action_release(self, action_id):
        if action_id in self.actions:
            self.actions[action_id].undone_at = None

    async def action_latest_open(self, message_id, *, excluding=frozenset()):
        return max((row for row in self.actions.values()
                    if row.message_id == message_id and row.undone_at is None and row.kind not in excluding),
                   key=lambda row: (row.created_at, row.id), default=None)

    async def action_delete_for_account(self, account_id):
        self.actions = {key: row for key, row in self.actions.items() if row.account_id != account_id}

    async def count_for_account(self, account_id):
        return sum(row.account_id == account_id for row in self.messages.values())

    @staticmethod
    def is_imap_alias_mail(row, aliases):
        return row.folder in aliases and (
            row.folder != "ARCHIVE" or not row.provider_uid.startswith(("inbox:", "retired:"))
        )

    async def stored_provider_folders(self, account_id, *, imap_aliases=(), alias_indexed_before=None):
        return sorted({row.folder for row in self.messages.values() if row.account_id == account_id and (
            row.folder.startswith(PROVIDER_FOLDER)
            or (alias_indexed_before is not None and row.created_at <= alias_indexed_before
                and self.is_imap_alias_mail(row, imap_aliases))
        )})

    async def count_unread(self, *, folder="INBOX", account_ids=None, chat_only=False):
        return {id: count for id, count in self.unread.items() if account_ids is None or id in account_ids}

    async def job_enqueue(self, kind, payload, *, dedupe_key, run_after=None):
        if any(j.dedupe_key == dedupe_key and j.status in ("queued", "running") for j in self.jobs.values()):
            return None
        job = MailJob(kind=kind, payload_json=json.dumps(payload), dedupe_key=dedupe_key)
        if run_after is not None:
            job.run_after = run_after
        self.jobs[job.id] = job
        return job

    enqueue = job_enqueue

    async def job_claim_next(self, now, *, stale_after, summaries=None):
        eligible = [
            j for j in self.jobs.values()
            if (summaries is None or summaries == (j.kind in mail_job.INSIGHT_KINDS))
            and ((j.status in ("queued", mail_job.READY_REFRESH) and j.run_after <= now)
                 or (j.status in mail_job.RUNNING and j.locked_at and j.locked_at < now - stale_after))
        ]
        if not eligible:
            return None
        job = min(eligible, key=lambda j: (j.run_after, j.id))
        job.status = mail_job.RUNNING_REFRESH if job.kind == mail_job.VERIFIED_INSIGHTS else "running"
        job.locked_at, job.attempts = now, job.attempts + 1
        return job

    async def job_cancel(self, job_id):
        job = self.jobs.get(job_id)
        if job is not None and job.status in ("queued", "running"):
            job.status = "cancelled"
            job.locked_at = None

    async def job_finish(self, job_id, attempt):
        job = self.jobs[job_id]
        if job.status not in mail_job.RUNNING or job.attempts != attempt:
            return False
        job.status = "done"
        job.locked_at = None
        return True

    async def job_fail(self, job_id, attempt, error_code, *, retry_at):
        job = self.jobs[job_id]
        if job.status not in mail_job.RUNNING or job.attempts != attempt:
            return False
        job.status = "failed"
        job.last_error = error_code
        job.locked_at = None
        if retry_at:
            job.status = mail_job.READY_REFRESH if job.kind == mail_job.VERIFIED_INSIGHTS else "queued"
            job.run_after = retry_at
        return True

    async def job_defer(self, job_id, attempt, *, run_after, payload=None):
        job = self.jobs[job_id]
        if job.status not in mail_job.RUNNING or job.attempts != attempt:
            return False
        job.status = mail_job.READY_REFRESH if job.kind == mail_job.VERIFIED_INSIGHTS else "queued"
        job.attempts -= 1
        job.locked_at = None
        job.run_after = run_after
        if payload is not None:
            job.payload_json = json.dumps(payload)
        return True

    async def job_latest_for_account(self, account_id, *, kind=None, open_only=False):
        rows = [j for j in self.jobs.values() if json.loads(j.payload_json).get("account_id") == account_id and (kind is None or j.kind == kind) and (not open_only or j.status in ("queued", "running"))]
        return max(rows, key=lambda j: (j.created_at, j.id), default=None)

    async def job_connector_label_checks(self, account_id):
        return [job for job in self.jobs.values()
                if job.status == mail_job.PENDING_LABEL_CHECK and json.loads(job.payload_json)["account_id"] == account_id]

    async def job_delete_for_account(self, account_id):
        for job in list(self.jobs.values()):
            if json.loads(job.payload_json).get("account_id") == account_id:
                del self.jobs[job.id]

    async def list_accounts(self, session=None):
        return list(self.accounts.values())

    async def get_account(self, account_id):
        return self.accounts.get(account_id)

    async def get_account_by_email(self, email_address):
        return next((a for a in sorted(self.accounts.values(), key=lambda a: (a.created_at, a.id)) if a.email_address.lower() == email_address.lower()), None)

    async def create_account(self, **kwargs):
        return await self.touch_account(MailAccount(**kwargs))

    async def touch_account(self, account):
        self.accounts[account.id] = account
        return account

    async def update_display_name(self, account_id, display_name):
        account = self.accounts.get(account_id)
        if account:
            account.display_name = display_name
        return account

    async def update_backfill(self, account_id, *, enabled, span):
        account = self.accounts.get(account_id)
        if account:
            account.backfill_enabled = enabled
            account.backfill_span = span
        return account

    async def delete_account(self, account_id):
        return self.accounts.pop(account_id, None) is not None

    async def load_credential(self, account_id, kind):
        return self.credentials.get((account_id, kind))

    async def store_credential(self, *, account_id, kind, encrypted_payload):
        self.credentials[account_id, kind] = encrypted_payload

    async def get_state(self, account_id):
        state = self.states.get(account_id)
        return state.model_copy() if state is not None else None

    async def fail_poll(self, account_id, previous, code):
        current = self.states.get(account_id)
        if current and mail_sync_state.same_connector_attempt(current, previous):
            current.record_error(code)

    async def save_state(self, *, account_id, **kwargs):
        claim_poll = kwargs.pop("claim_poll", False)
        previous = self.states.get(account_id)
        for key in ("connector_verified", "connector_cursor", "connector_generation", "connector_proof_revision", "connector_deferred_threads", "rules_initial_import", "cursor", "auth_epoch", "sign_in_expired"):
            if kwargs.get(key) is None:
                kwargs.pop(key, None)
                if previous:
                    kwargs[key] = getattr(previous, key)
        state = MailSyncState(account_id=account_id, **kwargs)
        if claim_poll:
            state.connector_generation += 1
        self.states[account_id] = state
        return state
