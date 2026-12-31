"""Recheck a prepared command against the original turn and the current local state."""

import json
from functools import partial

from fastapi import HTTPException

from db.accessors import calendar_proposal_queue as queue
from db.accessors import calendar_source, google_tasks_connection, mail_account, mail_message, mail_rule, preference_candidate
from db.accessors import skill_definition, task_occurrence, task_series, user_preference

from api.calendar import writes
from api.mail import action_backends, action_capabilities, actions, newsletters, provider_destinations, provider_folders
from api.routines import chat as routine_chat
from api.tasks import chat as task_chat
from api.tasks import google_connection


async def _provider_targets(card):
    if target := card.provider_destination:
        account = await mail_account.get_account(target.account_id)
        if not account or provider_destinations.kind_for(account) != target.kind:
            return False
        await action_capabilities.require_action(account, f"{target.action}_destination")
        if target.action == "create":
            return not provider_destinations.name_taken(await provider_destinations.existing_names(account), target.name)
        live = await provider_destinations.resolve(account, target.name)
        if not live or live.id != target.id or live.name != target.name:
            return False
        if target.action == "rename":
            return not provider_destinations.name_taken(await provider_destinations.rename_names(account, target), target.new_name)
        await provider_destinations.check_delete_allowed(account, target)
    if card.rule and card.rule.action in ("create", "update") and (card.rule.provider_folder or card.rule.provider_label_id):
        account = await mail_account.get_account(card.rule.account_id)
        if not account:
            return False
        names = await actions.resolve_rule_destination_names(card.rule, account)
        if any(getattr(card.rule, key) != value for key, value in names.items()):
            return False
    for account_id, change in card.provider_changes.items():
        account = await mail_account.get_account(account_id)
        if not account:
            return False
        live = await action_backends.LabelBackend(account).list_user_labels()
        if any(live.get(key) != name for key, name in (change.add | change.remove).items()):
            return False
    for account_id, folder in card.provider_folders.items():
        account = await mail_account.get_account(account_id)
        if not account:
            return False
        live = await action_backends.folder_backend(account).list_folders()
        if provider_folders.resolve(live, folder.name) != folder:
            return False
    return True


async def _check_mail(card, account_ids=()):
    try:
        if not await _provider_targets(card):
            return False
        for account_id in account_ids:
            account = await mail_account.get_account(account_id)
            if not account:
                return False
            await action_capabilities.require_action(account, "delete" if card.kind == "empty_trash" else card.kind)
    except HTTPException as error:
        if isinstance(error.detail, dict) and error.detail.get("code") in {
            action_capabilities.ERROR_CODE, action_capabilities.PERMISSION_MISSING,
        }:
            return False
        raise
    except provider_destinations.FolderCountUnavailable:
        raise
    except (actions.ActionUnsupportedError, actions.FolderNotEmptyError, provider_folders.FolderProtectedError):
        return False
    return True


async def _check_event(command):
    try:
        live = await writes.live(command.occurrence_id)
    except writes.WriteError as error:
        if error.code == "calendar_event_gone":
            return False
        raise
    return live.editable and live.source_id == command.source_id and live.revision == command.expected_revision


async def _check_unsubscribe(card):
    from api.mail import proposals

    for item in card.items:
        sender = await newsletters.sender_by_id(item.id, chat_only=True, keep_unverified=True)
        if sender and sender.error_code == "unsubscribe_unverified":
            # One-click verification could not read the original. Confirmation retries it.
            continue
        if not sender or not proposals.same_unsubscribe_route(item, sender):
            return False
    return True


async def eligible(session, context, payload: dict, card_id: str) -> queue.CommandCheck:
    """Check local state and return any provider work to run after the transaction."""
    from api.mail import proposals

    card = proposals.Proposal.model_validate(payload)
    if card.standing_approval or card.result or (context.routine_run_id and not proposals.routine_may_propose(card)):
        return False
    scope = json.loads(context.account_scope_json)
    accounts = scope["account_ids"]
    if command := card.calendar:
        if command.action == "create":
            return True
        if not await queue.current_targets(session, occurrence=command):
            return False
        return partial(_check_event, command)
    if card.provider_destination and card.provider_destination.account_id not in accounts:
        return False
    if not (card.provider_changes.keys() | card.provider_folders.keys()).issubset(accounts):
        return False
    if card.rule and card.rule.account_id and card.rule.account_id not in accounts:
        return False
    if rule := card.rule:
        if (not await mail_rule.scope_allows_rule(session, rule.account_id, accounts)
                or (rule.previous and not await mail_rule.scope_allows_rule(session, rule.previous.account_id, accounts))
                or not await queue.current_targets(session, previous_rule=rule.previous, folder_id=rule.folder_id, labels=rule.label_ids)):
            return False
        if rule.action in ("create", "update") and (rule.provider_folder or rule.provider_label_id):
            return partial(_check_mail, card)
        return True
    if routine := card.routine:
        if routine.skill_id and (not routine.previous or routine.previous.skill_id != routine.skill_id):
            skill = await skill_definition.get_skill(routine.skill_id)
            if (not skill or skill.status != "active"
                    or (skill.origin == "builtin" and skill.slug == proposals.SKILL_CREATOR_SLUG)):
                return False
        held = routine_chat.scopes(scope, json.loads(context.calendar_scope_json),
                                   await calendar_source.readable_ids(session), json.loads(context.task_scope_json))
        return (all(routine_chat.scope_refusal(item, held) is None for item in (routine, routine.previous) if item)
                and await queue.current_targets(session, previous_routine=routine.previous))
    if task := card.task:
        if not task_chat.allowed_in_selection(json.loads(context.task_scope_json), scope.get("selection"), accounts,
                                              task.source_account_id, task.source_message_id):
            return False
        if task.action == "create":
            if not task.source_message_id:
                return True
            source = await mail_message.get_message(task.source_message_id, session)
            return bool(source and not source.unverified_connector and source.account_id == task.source_account_id)
        series = await task_series.get(session, "app", task.series_id, lock=True)
        if (not series or series.version != task.expected_version
                or (series.source_account_id, series.source_message_id) != (task.source_account_id, task.source_message_id)):
            return False
        if task.action == "archive":
            return True
        occurrence = await task_occurrence.get(session, task.occurrence_id)
        return bool(occurrence and occurrence.series_id == series.id and occurrence.version == task.expected_occurrence_version)
    if google := card.google_task:
        stored = json.loads(context.google_tasks_scope_json)
        current = await google_tasks_connection.get(session)
        if (google_tasks_connection.chat_scope(current) != stored or google.binding_id != stored.get("binding_id")
                or google.revision != stored.get("revision") or google.list_id not in stored.get("list_ids", [])):
            return False
        group = google_connection.SnapshotList.model_validate(current.snapshot.get(google.list_id))
        return group.id == google.list_id and any(task.id == google.before.id and task.etag == google.before.etag for task in group.tasks)
    if skill := card.skill:
        return not await skill_definition.creation_conflicts_in_session(session, slug=skill.slug, name=skill.name)
    if preference := card.preference:
        try:
            candidate = await preference_candidate.get(session, preference.candidate_id)
            if candidate.status != "pending" or candidate.proposal_id != card_id:
                return False
            source = await preference_candidate.validate(session, candidate)
        except (preference_candidate.CandidateGone, user_preference.InvalidPreference):
            return False
        current = await preference_candidate.current(session, candidate)
        return (source.context_id == context.id and candidate.target_id == (current.id if current else None)
                and candidate.expected_version == (current.version if current else 0)
                and candidate.expected_revision_id == (current.revision_id if current else None))
    if draft := card.draft:
        if draft.account_id not in accounts:
            return False
        if not draft.reply_to_message_id:
            return draft.mode == "new"
        source = await mail_message.get_message(draft.reply_to_message_id, session, include_html=draft.quote_format != "plain")
        if not source or source.unverified_connector or source.account_id != draft.account_id:
            return False
        return draft.quote_format == "plain" or proposals.quote_matches(
            draft, await mail_account.get_account(draft.account_id, session), source)
    if destination := card.destination_rename or card.destination_delete:
        return await queue.current_targets(session, destination=destination)
    if card.provider_destination:
        return partial(_check_mail, card)
    if filing := card.filing:
        if not await queue.current_targets(session, folder_id=filing.folder_id, labels=filing.add_labels + filing.remove_labels):
            return False
    if card.search:
        if card.search.matcher != mail_message.SEARCH_MATCHER or not set(card.search.accounts).issubset(accounts):
            return False
        return True if filing else partial(_check_mail, card, card.search.accounts)
    if not card.items:
        return False
    if card.kind == "unsubscribe":
        if any(item.id.partition("|")[0] not in accounts for item in card.items):
            return False
        if card.unsubscribe_page:
            # The bulk snapshot already resolved each route. Confirmation rechecks each selected
            # sender, so a change to one route cannot discard the rest of the page.
            return True
        return partial(_check_unsubscribe, card)
    targets = await queue.mail_targets(session, [item.id for item in card.items])
    for item in card.items:
        account, folder = targets.get(item.id, (None, None))
        if account not in accounts or (item.source_folder and folder != item.source_folder):
            return False
        if account in card.provider_folders:
            if not actions.move_source(folder) or card.provider_folders[account].key == folder:
                return False
        elif not filing and not proposals.acts_in_folder(card.kind, folder):
            return False
    return True if filing else partial(_check_mail, card, {targets[item.id][0] for item in card.items})
