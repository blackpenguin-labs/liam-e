"""Version-checked persistence for owner-defined mail rules."""

from sqlalchemy import select
from contextlib import asynccontextmanager

from db.engine import get_session_maker
from db.models._common import utcnow
from db.models.mail_account import MailAccount
from db.models.mail_folder import MailFolder
from db.models.mail_message import PROVIDER_FOLDER, folder_key_within_limit
from db.models.mail_rule import MailRule


class VersionConflict(Exception):
    pass


# Fields that carry a provider destination; changing the account while keeping one is refused,
# because the destination belongs to the account the rule was saved with.
DESTINATION_FIELDS = ("provider_folder", "provider_folder_name", "provider_label_id", "provider_label_name")


def moving_kinds(rule) -> list[str]:
    """The moving actions of a rule: archive, trash and a move to a named provider folder."""
    return [kind for kind, enabled in (("archive", rule.archive), ("trash", rule.trash),
                                       ("move", bool(rule.provider_folder))) if enabled]


def has_action(rule) -> bool:
    """Any action of any kind: app folder or labels, read marks, archive, trash, flag, provider destination."""
    return bool(rule.folder_id or rule.label_ids or rule.mark_read or rule.mark_unread or rule.archive
                or rule.trash or rule.flag or rule.provider_folder or rule.provider_label_id)


class RuleOutOfScope(Exception):
    pass


async def _lock_targets(session, rule: MailRule) -> dict[str, MailFolder]:
    """Lock all proposed destinations in one order before acquiring any rule lock."""
    ids = {destination_id for destination_id in [rule.folder_id, *rule.label_ids] if destination_id}
    if not ids:
        return {}
    rows = (await session.scalars(select(MailFolder).where(MailFolder.id.in_(ids))
                                  .order_by(MailFolder.id).with_for_update())).all()
    return {row.id: row for row in rows}


async def _check_targets(session, rule: MailRule, locked: dict[str, MailFolder] | None = None) -> None:
    rule.label_ids = list(dict.fromkeys(rule.label_ids))
    if len(rule.label_ids) > 20 or any(not label_id for label_id in rule.label_ids):
        raise ValueError("Invalid labels")
    destinations = await _lock_targets(session, rule) if locked is None else locked
    for destination_id, kind in [(rule.folder_id, "folder"), *((label_id, "label") for label_id in rule.label_ids)]:
        if destination_id:
            row = destinations.get(destination_id)
            if row is None or row.kind != kind:
                raise ValueError("Invalid destination")
    account = await session.get(MailAccount, rule.account_id) if rule.account_id else None
    if rule.account_id and account is None:
        raise ValueError("Invalid account")
    if rule.mark_read and rule.mark_unread:
        raise ValueError("Conflicting read actions")
    if len(moving_kinds(rule)) > 1:
        raise ValueError("Conflicting move actions")
    if rule.provider_folder and rule.provider_label_id:
        raise ValueError("Invalid destination")
    if rule.provider_folder:
        # Only a named provider folder key the index can store; the special folders are the
        # archive and trash actions.
        if not rule.provider_folder.startswith(PROVIDER_FOLDER) or not folder_key_within_limit(rule.provider_folder):
            raise ValueError("Invalid provider folder")
    if (rule.provider_folder or rule.provider_label_id) and account is None:
        # A provider destination belongs to exactly one account, so it needs the rule's account.
        raise ValueError("Invalid account")
    if rule.provider_folder and account.provider not in ("microsoft", "imap"):
        raise ValueError("Invalid destination")
    if rule.provider_label_id and (account.provider, account.auth_type) != ("google", "oauth2"):
        raise ValueError("Invalid destination")


@asynccontextmanager
async def _writer(session):
    if session is None:
        async with get_session_maker().begin() as owned:
            yield owned
    else:
        yield session


async def create(*, session=None, **values) -> MailRule:
    rule = MailRule(**values)
    async with _writer(session) as session:
        await _check_targets(session, rule)
        session.add(rule)
    return rule


async def create_from_message(source_message_id: str, source_account_id: str, **values) -> MailRule:
    from db.accessors import mail_message, user_preference
    from db.models.mail_message import MailMessage
    async with get_session_maker().begin() as session:
        await user_preference.lock(session)  # Serialize with account removal.
        account = (await session.scalars(select(MailAccount).where(MailAccount.id == source_account_id).with_for_update())).one_or_none()
        candidates = list((await session.scalars(select(MailMessage).where(
            mail_message.matches_ids([source_message_id])).order_by(MailMessage.id).with_for_update())).all())
        source = next((row for row in candidates if row.id == source_message_id), None) or (candidates[0] if len(candidates) == 1 else None)
        if account is None or source is None or source.account_id != source_account_id:
            raise LookupError('Source mail not found')
        return await create(session=session, **values)


async def scope_allows_rule(session, account_id: str | None, permitted: list[str]) -> bool:
    if account_id is not None:
        return account_id in permitted
    active = set((await session.scalars(select(MailAccount.id).where(MailAccount.is_active.is_(True)))).all())
    return bool(active) and active.issubset(set(permitted))


async def get(rule_id: str) -> MailRule | None:
    async with get_session_maker()() as session:
        return await session.get(MailRule, rule_id)


async def list_rules() -> list[MailRule]:
    async with get_session_maker()() as session:
        return list((await session.scalars(select(MailRule).order_by(MailRule.position, MailRule.created_at, MailRule.id))).all())


async def update(rule_id: str, expected_version: int, *, session=None, permitted: list[str] | None = None, **values) -> MailRule:
    allowed = {"name", "account_id", "sender_address", "sender_domain", "subject_contains", "recipient", "folder_id", "label_ids", "mark_read", "mark_unread", "archive", "trash", "flag", "provider_folder", "provider_folder_name", "provider_label_id", "provider_label_name", "position", "is_active"}
    async with _writer(session) as session:
        previous = await session.get(MailRule, rule_id)
        if previous is None:
            raise LookupError("Rule not found")
        if previous.version != expected_version:
            raise VersionConflict()
        if values.keys() - allowed:
            raise ValueError("Invalid rule fields")
        # Preview without mutating the attached row: autoflush would lock the rule too early.
        draft = MailRule.model_validate(previous.model_dump() | values)
        if (draft.provider_folder or draft.provider_label_id) and "account_id" in values \
                and values["account_id"] != previous.account_id and not (values.keys() & set(DESTINATION_FIELDS)):
            # The destination belongs to the account the rule was saved with; re-scoping the rule
            # to another account without a new destination is refused.
            raise ValueError("Invalid destination")
        destinations = await _lock_targets(session, draft)
        rule = (await session.scalars(select(MailRule).where(MailRule.id == rule_id)
                                      .with_for_update().execution_options(populate_existing=True))).one_or_none()
        if rule is None:
            raise LookupError("Rule not found")
        if rule.version != expected_version:
            raise VersionConflict()
        if permitted is not None and not await scope_allows_rule(session, rule.account_id, permitted):
            raise RuleOutOfScope()
        for key, value in values.items():
            setattr(rule, key, value)
        await _check_targets(session, rule, destinations)
        rule.version += 1
        rule.updated_at = utcnow()
        return rule


async def delete_rule(rule_id: str, expected_version: int, *, session=None, permitted: list[str] | None = None) -> None:
    async with _writer(session) as session:
        rule = (await session.scalars(select(MailRule).where(MailRule.id == rule_id).with_for_update())).one_or_none()
        if rule is None:
            raise LookupError("Rule not found")
        if rule.version != expected_version:
            raise VersionConflict()
        if permitted is not None and not await scope_allows_rule(session, rule.account_id, permitted):
            raise RuleOutOfScope()
        await session.delete(rule)
