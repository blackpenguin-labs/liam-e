"""Deterministic classification of indexed mail."""

import json
from collections.abc import Callable
from dataclasses import dataclass
from email.utils import getaddresses

from api.mail.rule_patterns import matches_sender_address, matches_sender_domain
from db.models.mail_message import MailMessage
from db.models.mail_rule import MailRule


@dataclass(frozen=True)
class Assignments:
    folder_id: str | None
    label_ids: list[str]


def _accepts(choices: list[str], exceptions: list[str], test: Callable[[str], bool]) -> bool:
    return (not choices or any(map(test, choices))) and not any(map(test, exceptions))


def matches(rule: MailRule, message: MailMessage) -> bool:
    if not rule.is_active or message.folder != "INBOX":
        return False
    if rule.account_id and rule.account_id != message.account_id:
        return False
    if rule.newsletter and not (message.list_unsubscribe or "").strip():
        return False
    sender = message.sender_address.strip().casefold()
    if not _accepts(rule.sender_address, rule.except_sender_address, lambda value: matches_sender_address(sender, value)):
        return False
    domain = sender.rpartition("@")[2]
    if not _accepts(rule.sender_domain, rule.except_sender_domain, lambda value: matches_sender_domain(domain, value)):
        return False
    if rule.subject_contains or rule.except_subject_contains:
        subject = message.subject.casefold()
        if not _accepts(rule.subject_contains, rule.except_subject_contains, lambda value: value.strip().casefold() in subject):
            return False
    if rule.recipient or rule.except_recipient:
        values = []
        for raw in (message.recipients_json, message.cc_json):
            try:
                decoded = json.loads(raw)
                if isinstance(decoded, list):
                    values.extend(value for value in decoded if isinstance(value, str))
            except (TypeError, ValueError):
                pass
        addresses = {address.casefold() for _, address in getaddresses(values)}
        return _accepts(rule.recipient, rule.except_recipient, lambda value: value.strip().casefold() in addresses)
    return True


def select_assignments(rules: list[MailRule], message: MailMessage) -> Assignments:
    folder = None
    labels: list[str] = []
    for rule in sorted(rules, key=lambda row: (row.position, row.created_at, row.id)):
        if not matches(rule, message):
            continue
        if folder is None and rule.folder_id:
            folder = rule.folder_id
        for label_id in rule.label_ids:
            if label_id not in labels:
                labels.append(label_id)
    return Assignments(folder_id=folder, label_ids=labels)


async def prepare_rule_run(rule_id: str, expected_version: int, message_id: str, *, snapshot: dict[str, int] | None = None):
    """Persist the app-side result before any provider action is dispatched."""
    from db.accessors import mail_message, mail_rule_run

    message = await mail_message.get_message(message_id)
    if message is None:
        raise mail_rule_run.RuleGone("Message not found")
    run, _ = await mail_rule_run.create_once(rule_id, expected_version, message.id, message.account_id)
    return await mail_rule_run.prepare(run.id, matches, snapshot=snapshot)


class DestinationLookupFailed(Exception):
    """The live inventory could not be read before dispatch."""


async def dispatch_rule_run(run, *, recover: bool = False, final_attempt: bool = False):
    """Dispatch supported provider actions at most once for a prepared run."""
    from fastapi import HTTPException
    from db.accessors import mail_account, mail_rule, mail_rule_run
    from api.mail import action_capabilities, actions, connector_write_results

    if run.status not in {"local_done", "unknown"}:
        return run
    lookup_failed = False
    states = json.loads(run.provider_results_json)
    rule = await mail_rule.get(run.rule_id)
    for kind, state in states.items():
        if state == "dispatching":
            if recover:
                run, _ = await mail_rule_run.record_action(run.id, kind, expected="dispatching", result="unknown")
            continue
        if state != "pending" or run.status == "unknown":
            continue
        account = await mail_account.get_account(run.account_id)
        if account is None:
            run, _ = await mail_rule_run.record_action(run.id, kind, expected="pending", result="skipped_stale")
            continue
        try:
            await action_capabilities.require_action(account, kind)
        except HTTPException as error:
            if error.status_code not in (403, 409):
                raise
            outcome = "skipped_permission" if error.status_code == 403 else "skipped_unsupported"
            run, _ = await mail_rule_run.record_action(run.id, kind, expected="pending", result=outcome)
            continue
        if kind in ("move", "label"):
            # Resolve the stored destination against the live inventory before anything is sent:
            # a missing folder or label is a proven skip, never an uncertain result.
            try:
                destination = await actions.resolve_rule_destination(rule, account)
            except actions.ActionUnsupportedError:
                run, _ = await mail_rule_run.record_action(run.id, kind, expected="pending", result="skipped_unsupported")
                continue
            except Exception:
                lookup_failed = True
                if final_attempt:
                    run, _ = await mail_rule_run.record_action(
                        run.id, kind, expected="pending", result="skipped_inventory")
                continue
        run, claimed = await mail_rule_run.record_action(run.id, kind, expected="pending", result="dispatching")
        if not claimed:
            continue
        try:
            if kind in ("move", "label"):
                await actions.apply_rule_destination(run.message_id, destination, account)
            else:
                await actions.apply_action(run.message_id, kind)
        except actions.ActionUnsupportedError:
            run, _ = await mail_rule_run.record_action(run.id, kind, expected="dispatching", result="skipped_unsupported")
        except actions.ActionPartialError as error:
            outcome = error.outcome + ("_permission" if error.error_code == connector_write_results.PERMISSION_MISSING else "")
            run, _ = await mail_rule_run.record_action(run.id, kind, expected="dispatching", result=outcome)
        except connector_write_results.PermissionMissing:
            run, _ = await mail_rule_run.record_action(run.id, kind, expected="dispatching", result="skipped_permission")
        except HTTPException as error:
            outcome = "skipped_permission" if error.status_code == 403 else "unknown"
            run, _ = await mail_rule_run.record_action(run.id, kind, expected="dispatching", result=outcome)
        except Exception:
            run, _ = await mail_rule_run.record_action(run.id, kind, expected="dispatching", result="unknown")
        else:
            run, _ = await mail_rule_run.record_action(run.id, kind, expected="dispatching", result="done")
    if lookup_failed:
        raise DestinationLookupFailed()
    return run


async def execute_rule_run(rule_id: str, expected_version: int, message_id: str, *, recover: bool = False):
    run = await prepare_rule_run(rule_id, expected_version, message_id)
    return await dispatch_rule_run(run, recover=recover)
