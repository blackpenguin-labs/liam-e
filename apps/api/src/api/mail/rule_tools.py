"""Scoped mail rule reads and preparation of version-bound chat cards."""

from fastapi import HTTPException

from db.accessors import mail_account, mail_filing, mail_rule

from api.mail import providers

from api.mail.rule_schemas import RuleCommand, RuleSnapshot


class RuleRefused(Exception):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


# A destination name field the model did not supply at all; None is an explicit null.
_ABSENT = object()


async def _scope(account_ids: list[str], every_account: bool = True) -> set[str | None]:
    """A rule with no account affects every active account, including those outside chat.

    ``every_account=False`` is the turn of a routine run, whether the routine stores accounts or
    follows the whole chat grant. Whether its accounts are every active one depends on the accounts
    outside them, which do not exist for that turn, so the accounts are not read: it never lists a
    rule for every account (#304). It proposes no rule at all, so only the listing takes the flag.
    """
    permitted: set[str | None] = set(account_ids)
    if not every_account:
        return permitted
    active = {a.id for a in await mail_account.list_accounts() if a.is_active}
    if active and active <= permitted:
        permitted.add(None)
    return permitted


async def list_rules(account_ids: list[str], *, every_account: bool = True) -> list[dict]:
    if not account_ids:
        return []
    scope = await _scope(account_ids, every_account)
    listed = []
    for row in await mail_rule.list_rules():
        if row.account_id not in scope:
            continue
        data = RuleSnapshot.model_validate(row, from_attributes=True).model_dump()
        # The model sees destination names only: provider folder keys and Gmail label ids stay
        # server-side. The proposal tool identifies rules by id and version and names the
        # destination it wants to set, change or clear.
        data["provider_folder"] = None
        data["provider_label_id"] = None
        listed.append(data)
    return listed


async def _resolve_supplied_destination(fields: dict, scope: set[str | None], folder_name, label_name) -> dict:
    """Resolve a chat-supplied destination name against the rule account's live inventory.

    The model names the destination (the list tools return names only); the server stores the
    inventory's key or id with the inventory's name and refuses an unknown or ambiguous name.
    A built-in folder from the list tool means its own action — the archive folder means the
    archive action, the trash folder the trash action — while inbox and spam are refused with
    their own code. An explicit null or empty name clears that destination. Provider keys are
    never accepted from chat.
    """
    for name in (folder_name, label_name):
        if name is not _ABSENT and name is not None and not isinstance(name, str):
            raise RuleRefused("rule_invalid")
    if folder_name is not _ABSENT and not folder_name:
        # An explicit null or empty name clears the stored destination.
        fields["provider_folder"] = None
        fields["provider_folder_name"] = ""
    if label_name is not _ABSENT and not label_name:
        fields["provider_label_id"] = None
        fields["provider_label_name"] = ""
    # From here on an absent field reads like a null one.
    folder_name = None if folder_name is _ABSENT else folder_name
    label_name = None if label_name is _ABSENT else label_name
    if folder_name and label_name:
        raise RuleRefused("rule_invalid")
    if not (folder_name or label_name):
        return fields
    account_id = fields.get("account_id")
    if not account_id:
        # A provider destination needs exactly one account; validation refuses it, too.
        raise RuleRefused("rule_invalid")
    if account_id not in scope:
        raise RuleRefused("account_out_of_scope")
    from api.mail import actions
    account = next((item for item in await mail_account.list_accounts() if item.id == account_id), None)
    if account is None:
        raise RuleRefused("rule_invalid")
    try:
        fields.update(await actions.resolve_named_rule_destination(
            account, folder_name=folder_name or "", label_name=label_name or ""))
    except actions.DestinationNotMovableError:
        # A built-in folder from the list tool that no rule can move mail to (inbox, spam).
        raise RuleRefused("provider_destination_not_movable") from None
    except actions.DestinationAmbiguousError:
        raise RuleRefused("provider_destination_ambiguous") from None
    except actions.ActionUnsupportedError:
        raise RuleRefused("rule_invalid") from None
    except LookupError:
        raise RuleRefused("provider_destination_not_found") from None
    except HTTPException as error:
        code = error.detail.get("code") if isinstance(error.detail, dict) else None
        raise RuleRefused(code or "provider_destination_unavailable") from None
    except Exception:
        raise RuleRefused("provider_destination_unavailable") from None
    return fields


def _replace_stored_move(merged: dict, supplied: dict, folder_name) -> None:
    """Choosing another moving action replaces the stored one (archive, trash, provider folder).

    An update names only the move it wants; the stored move must not survive the merge next to
    it, or the rule would end up with two moving actions and be refused.
    """
    chosen = {key for key in ("archive", "trash") if supplied.get(key) is True}
    if isinstance(folder_name, str) and folder_name:
        chosen.add("provider_folder")
    if not chosen:
        return
    if "archive" not in chosen:
        merged["archive"] = False
    if "trash" not in chosen:
        merged["trash"] = False
    if "provider_folder" not in chosen:
        merged["provider_folder"] = None
        merged["provider_folder_name"] = ""


async def prepare(arguments: dict, account_ids: list[str]) -> RuleCommand:
    fields = arguments.copy()
    fields.pop("reason", None)
    action = fields.pop("action", "create")
    if "previous" in fields or "is_active" in fields:
        raise RuleRefused("rule_invalid")
    # The model names a provider destination; a key could only be invented, because the list
    # tools return names only, so a chat-supplied key is refused outright.
    folder_name = fields.pop("provider_folder_name", _ABSENT)
    label_name = fields.pop("provider_label_name", _ABSENT)
    if fields.pop("provider_folder", None) is not None or fields.pop("provider_label_id", None) is not None:
        raise RuleRefused("rule_invalid")
    names_supplied = folder_name is not _ABSENT or label_name is not _ABSENT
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
            if not fields and not names_supplied:
                raise RuleRefused("rule_invalid")
        elif fields or names_supplied or action not in ("pause", "resume", "delete"):
            raise RuleRefused("rule_invalid")
        if action in ("pause", "resume"):
            fields["is_active"] = action == "resume"
        fields = previous.values() | fields
        if action == "update":
            _replace_stored_move(fields, arguments, folder_name)
    if action in ("create", "update"):
        fields = await _resolve_supplied_destination(fields, scope, folder_name, label_name)
    command = RuleCommand.model_validate(dict(fields, action=action, previous=previous), strict=True)
    if command.account_id not in scope:
        raise RuleRefused("account_out_of_scope")
    if command.action in ("create", "update"):
        try:
            command.validate_sender_patterns()
        except ValueError:
            raise RuleRefused("rule_invalid") from None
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
