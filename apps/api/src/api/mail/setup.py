"""Suggestions derived from the chat-granted mail index."""

from collections import Counter
from typing import Literal

from pydantic import BaseModel

from db.accessors import chat_settings, mail_account, mail_filing, mail_message, mail_rule
from db.models.mail_rule import CONDITION_FIELDS, MailRule

DestinationKind = Literal["folder", "label"]
RuleCondition = Literal["sender_address", "sender_domain", "newsletter"]

MAX_DESTINATIONS = {"folder": 3, "label": 6}
MAX_RULES = 6
_PER_SOURCE = 3
_CATEGORY_NAMES = {
    "CATEGORY_PERSONAL": "Personal",
    "CATEGORY_SOCIAL": "Social",
    "CATEGORY_PROMOTIONS": "Promotions",
    "CATEGORY_UPDATES": "Updates",
    "CATEGORY_FORUMS": "Forums",
}


class SetupAccount(BaseModel):
    id: str
    name: str
    count: int
    has_sent_mail: bool


class SetupTarget(BaseModel):
    kind: DestinationKind
    name: str
    existing_id: str | None


class SetupDestination(BaseModel):
    kind: DestinationKind
    name: str
    reason: Literal["sender_address", "sender_domain", "newsletter", "provider_label"]
    count: int


class SetupRule(BaseModel):
    name: str
    condition: RuleCondition
    value: str
    count: int
    target: SetupTarget


class MailSetup(BaseModel):
    accounts: list[SetupAccount]
    destinations: list[SetupDestination]
    rules: list[SetupRule]


class ScopeChanged(Exception):
    pass


def _rule_coverage(rules: list[MailRule]) -> set[tuple[str, str, DestinationKind]]:
    """Single-condition triggers that already file into an app destination, even if renamed."""
    covered = set()
    for rule in rules:
        if rule.account_id or any(getattr(rule, "except_" + field) for field in CONDITION_FIELDS):
            continue
        conditions = [(field, value.strip().casefold()) for field in CONDITION_FIELDS for value in getattr(rule, field)]
        if rule.newsletter:
            conditions.append(("newsletter", ""))
        if len(conditions) != 1:
            continue
        condition, value = conditions[0]
        if condition == "sender_domain":
            value = value.lstrip("@")
        if rule.folder_id:
            covered.add((condition, value, "folder"))
        if rule.label_ids:
            covered.add((condition, value, "label"))
    return covered


async def overview(*, analyse: bool) -> MailSetup:
    ids = await chat_settings.granted_ids()
    counts = await mail_message.setup_counts(ids)
    sent = await mail_message.setup_sent_accounts(ids)
    accounts = [SetupAccount(id=account.id, name=account.display_name or account.email_address,
                             count=counts.get(account.id, 0), has_sent_mail=account.id in sent)
                for account in await mail_account.list_for_ids(ids)] if ids else []
    result = MailSetup(accounts=accounts, destinations=[], rules=[])
    if analyse and any(counts.values()):
        await _suggest(ids, result)
    # A grant can be withdrawn while the aggregates are running.
    if ids != await chat_settings.granted_ids():
        raise ScopeChanged
    return result


async def _suggest(ids: list[str], result: MailSetup) -> None:
    stats = await mail_message.setup_mail_stats(ids)
    existing = {}
    for row in sorted(await mail_filing.list_destinations(), key=lambda row: row.id):
        existing.setdefault((row.kind, row.name.casefold()), row)
    covered = _rule_coverage(await mail_rule.list_rules())
    added: Counter[DestinationKind] = Counter()
    seen = set()

    def add(kind: DestinationKind, name: str, reason: RuleCondition | Literal["provider_label"], count: int):
        value = name.casefold() if reason in ("sender_address", "sender_domain") else ""
        key = (kind, name.casefold())
        if key in seen or (reason, value, kind) in covered:
            return False
        row = existing.get(key)
        if row is None:
            if added[kind] >= MAX_DESTINATIONS[kind]:
                return False
            result.destinations.append(SetupDestination(kind=kind, name=name, reason=reason, count=count))
            added[kind] += 1
        if reason != "provider_label" and len(result.rules) < MAX_RULES:
            target = SetupTarget(kind=kind, name=row.name if row else name, existing_id=row.id if row else None)
            result.rules.append(SetupRule(name=name, condition=reason, value=value, count=count, target=target))
        seen.add(key)
        return row is None or reason != "provider_label"

    if stats.newsletters:
        add("label", "Newsletter", "newsletter", stats.newsletters)
    for kind, reason, candidates in (
        ("folder", "sender_domain", stats.domains),
        ("label", "sender_address", stats.senders),
        ("label", "provider_label", stats.provider_labels),
    ):
        accepted = 0
        for value, count in candidates:
            if add(kind, _CATEGORY_NAMES.get(value, value) if reason == "provider_label" else value, reason, count):
                accepted += 1
                if accepted == _PER_SOURCE:
                    break
