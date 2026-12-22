"""Scoped mail rule reads and preparation of version-bound chat cards."""

from fastapi import HTTPException

from db.accessors import mail_account, mail_filing, mail_rule

from api.mail import providers

from api.mail.rule_schemas import RuleCommand, RuleSnapshot


class RuleRefused(Exception):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


async def _scope(account_ids: list[str]) -> set[str | None]:
    """A rule with no account affects every active account, including those outside chat."""
    permitted: set[str | None] = set(account_ids)
    active = {a.id for a in await mail_account.list_accounts() if a.is_active}
    if active and active <= permitted:
        permitted.add(None)
    return permitted


async def list_rules(account_ids: list[str]) -> list[dict]:
    if not account_ids:
        return []
    scope = await _scope(account_ids)
    return [RuleSnapshot.model_validate(row, from_attributes=True).model_dump()
            for row in await mail_rule.list_rules() if row.account_id in scope]


async def prepare(arguments: dict, account_ids: list[str]) -> RuleCommand:
    fields = arguments.copy()
    fields.pop("reason", None)
    action = fields.pop("action", "create")
    if "previous" in fields or "is_active" in fields:
        raise RuleRefused("rule_invalid")
    scope = await _scope(account_ids)
    previous = None
    if action != "create":
        rule_id = fields.pop("rule_id", None)
        version = fields.pop("expected_version", None)
        if not isinstance(rule_id, str) or not rule_id or type(version) is not int or version < 1:
            raise RuleRefused("rule_invalid")
        row = await mail_rule.get(rule_id)
        if row is None or row.account_id not in scope:
            raise RuleRefused("rule_not_found")
        if row.version != version:
            raise RuleRefused("rule_version_conflict")
        previous = RuleSnapshot.model_validate(row, from_attributes=True)
        if action == "update":
            if not fields:
                raise RuleRefused("rule_invalid")
        elif fields or action not in ("pause", "resume", "delete"):
            raise RuleRefused("rule_invalid")
        if action in ("pause", "resume"):
            fields["is_active"] = action == "resume"
        fields = previous.values() | fields
    command = RuleCommand.model_validate(dict(fields, action=action, previous=previous), strict=True)
    if command.account_id not in scope:
        raise RuleRefused("account_out_of_scope")
    if command.action in ("create", "update") and (command.provider_folder or command.provider_label_id):
        # A provider destination belongs to one account; re-scoping the rule to another account
        # while keeping the stored destination key is refused, no matter which fields were
        # supplied — only a new key fits the new account.
        if previous and command.account_id != previous.account_id and (
                (command.provider_folder and command.provider_folder == previous.provider_folder)
                or (command.provider_label_id and command.provider_label_id == previous.provider_label_id)):
            raise RuleRefused("rule_invalid")
        # It must fit the provider: named folders for Outlook and IMAP, a label for own-OAuth Gmail.
        account = next((item for item in await mail_account.list_accounts() if item.id == command.account_id), None)
        if account is None or (command.provider_folder and account.provider not in (providers.MICROSOFT, providers.IMAP)) \
                or (command.provider_label_id and (account.provider, account.auth_type) != (providers.GOOGLE, "oauth2")):
            raise RuleRefused("rule_invalid")
        # The stored key is resolved against the account's live inventory: the name shown on the
        # card comes from that inventory, a caller-supplied name never reaches it, and a key that
        # is not in the inventory is refused.
        from api.mail import actions
        try:
            names = await actions.resolve_rule_destination_names(command, account)
        except actions.ActionUnsupportedError:
            raise RuleRefused("provider_destination_not_found") from None
        except HTTPException as error:
            code = error.detail.get("code") if isinstance(error.detail, dict) else None
            raise RuleRefused(code or "provider_destination_unavailable") from None
        except Exception:
            raise RuleRefused("provider_destination_unavailable") from None
        command.provider_folder_name = names.get("provider_folder_name", "")
        command.provider_label_name = names.get("provider_label_name", "")
    if previous and action != "delete" and command.values() == previous.values():
        raise RuleRefused("rule_unchanged")
    if command.folder_id or command.label_ids:
        destinations = {row.id: row.kind for row in await mail_filing.list_destinations()}
        if (command.folder_id and destinations.get(command.folder_id) != "folder") or any(
            destinations.get(label_id) != "label" for label_id in command.label_ids
        ):
            raise RuleRefused("rule_invalid")
    return command
