"""Suggestions derived from the chat-granted mail index."""

from collections import Counter
from typing import Literal

from pydantic import BaseModel

from db.accessors import chat_settings, mail_account, mail_filing, mail_message, mail_rule
from db.models.mail_folder import MailFolder
from db.models.mail_rule import CONDITION_FIELDS, MailRule

from api.mail.providers import IMAP_PRESETS
from api.mail.rule_patterns import matches_sender_address, matches_sender_domain, valid_sender_address_pattern

DestinationKind = Literal["folder", "label"]
RuleCondition = Literal["sender_address", "sender_domain", "newsletter"]

MAX_DESTINATIONS = {"folder": 3, "label": 6}
_PER_SOURCE = 3
_MAIL_PROVIDER_DOMAINS = frozenset(IMAP_PRESETS) | {
    "aol.com", "gmx.com", "gmx.de", "gmx.net", "hotmail.co.uk", "hotmail.de", "hotmail.fr",
    "live.de", "mail.com", "msn.com", "pm.me", "proton.me", "protonmail.com", "protonmail.ch",
    "t-online.de", "web.de", "zoho.com", "zohomail.com",
}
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


def rule_coverage(rules: list[MailRule]) -> set[tuple[str, str, DestinationKind]]:
    """Single-condition triggers that already file into an app destination, even if renamed."""
    covered = set()
    for rule in rules:
        if rule.account_id or any(getattr(rule, "except_" + field) for field in CONDITION_FIELDS):
            continue
        conditions = [(field, getattr(rule, field)) for field in CONDITION_FIELDS if getattr(rule, field)]
        if rule.newsletter:
            conditions.append(("newsletter", [""]))
        if len(conditions) != 1:
            continue
        condition, values = conditions[0]
        for value in values:
            value = value.strip().casefold()
            if condition == "sender_domain":
                value = value.lstrip("@")
            if rule.folder_id:
                covered.add((condition, value, "folder"))
            if rule.label_ids:
                covered.add((condition, value, "label"))
    return covered


def covered_by_rule(coverage: set[tuple[str, str, DestinationKind]], condition: str, value: str, kind: DestinationKind) -> bool:
    if (condition, value, kind) in coverage:
        return True
    matcher = {"sender_address": matches_sender_address, "sender_domain": matches_sender_domain}.get(condition)
    return matcher is not None and any(
        field == condition and target == kind and "*" in pattern and matcher(value, pattern)
        for field, pattern, target in coverage
    )


def destinations_by_name(rows: list[MailFolder]) -> dict[tuple[str, str], MailFolder]:
    existing = {}
    for row in sorted(rows, key=lambda row: row.id):
        existing.setdefault((row.kind, row.name.casefold()), row)
    return existing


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
    existing = destinations_by_name(await mail_filing.list_destinations())
    covered = rule_coverage(await mail_rule.list_rules())
    # A domain folder can overlap an existing address rule. For patterns that span domains,
    # count overlap only where the ranked senders include a matching address.
    ranked_senders = [sender.casefold() for sender, _ in stats.senders]
    covered_folder_domains = set()
    for condition, value, kind in covered:
        if condition != "sender_address" or kind != "folder" or not valid_sender_address_pattern(value):
            continue
        domain = value.rsplit("@", 1)[-1]
        if "*" in domain:
            covered_folder_domains.update(
                sender.rsplit("@", 1)[-1] for sender in ranked_senders if matches_sender_address(sender, value)
            )
        else:
            covered_folder_domains.add(domain)
    added: Counter[DestinationKind] = Counter()
    seen = set()

    def add(kind: DestinationKind, name: str, reason: RuleCondition | Literal["provider_label"], count: int):
        value = name.casefold() if reason in ("sender_address", "sender_domain") else ""
        key = (kind, name.casefold())
        if key in seen or covered_by_rule(covered, reason, value, kind):
            return False
        row = existing.get(key)
        if row is None:
            if added[kind] >= MAX_DESTINATIONS[kind]:
                return False
            result.destinations.append(SetupDestination(kind=kind, name=name, reason=reason, count=count))
            added[kind] += 1
        if reason != "provider_label":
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
            if reason == "sender_domain":
                domain = value.casefold()
                if domain.rstrip(".") in _MAIL_PROVIDER_DOMAINS or domain in covered_folder_domains:
                    continue
            if add(kind, _CATEGORY_NAMES.get(value, value) if reason == "provider_label" else value, reason, count):
                accepted += 1
                if accepted == _PER_SOURCE:
                    break
