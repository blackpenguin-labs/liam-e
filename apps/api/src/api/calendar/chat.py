"""Prepare calendar cards from scoped server reads, never execute changes."""

from uuid import uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from db.accessors import calendar_occurrence, calendar_settings, calendar_source
from pydantic import ValidationError

from api.calendar import writes
from api.calendar.chat_target import CalendarChoice, appointment_destination, appointment_part, appointment_parts, name_limit, named_choice, owner_selection, stated_destination
from api.calendar.proposals import CalendarCommand, CalendarValues, values


async def _create_source(arguments, ctx):
    named = arguments.get("calendar_name")
    source_id = arguments.get("source_id")
    if source_id and source_id not in ctx.calendar_source_ids:
        raise writes.WriteError("calendar_out_of_scope", 403)
    parts = appointment_parts(ctx.user_text, ctx.calendar_choice)
    part = appointment_part(parts, arguments.get("title"), arguments.get("appointment_request"))
    if part is None or part in ctx.completed_calendar_requests:
        raise writes.WriteError("calendar_appointment_ambiguous", 422)
    ctx.calendar_request_part = part
    entries = await calendar_source.catalog(ids=ctx.calendar_source_ids)
    selection = owner_selection(part, arguments.get("title"), entries=entries, location=arguments.get("location"))
    previous = ctx.requested_calendar
    # A routine turn recognizes the names of the calendars its routine stores and no other, and
    # knows the write default only within them (#304). None in the owner's own turn.
    named_within = name_limit(ctx)
    if previous is None:
        previous, target = await appointment_destination(ctx.calendar_choice, part, arguments.get("title"),
            first=part == parts[0], selection=selection, entries=entries, source_limit=named_within)
        if ctx.calendar_choice and ctx.calendar_choice.appointments:
            ctx.calendar_continuations[part] = previous
    else:
        target = await stated_destination(selection, entries, previous, named_within)
    if previous and previous.appointments:
        raise writes.WriteError("calendar_appointment_ambiguous", 422)
    if (previous and target and previous.source_id and previous.source_id == target.source_id
            and previous.connection_ref != target.connection_ref):
        raise writes.WriteError("calendar_not_writable", 403)
    current = ctx.requested_calendar
    if target and current and current.source_id and (
            target.source_id == current.source_id or (target.use_default and current.use_default)):
        # Another tool attempt on the same owner message retains the original binding.
        target = current
    if target:
        ctx.calendar_targets[part] = target
        if target.error:
            raise writes.WriteError(target.error, 422)
    pending = target or previous
    if not target and previous and previous.error and named is None:
        names = {source.name for source, _ in entries if selection.names_target(source.name)}
        if len(names) == 1:
            pending = named_choice(names.pop(), entries, selection, offered=previous.offered)
    if named is not None and not (target and target.use_default):
        if not isinstance(named, str) or not named.strip():
            raise writes.WriteError("calendar_name_required", 422)
        matches_pending = pending and pending.name.strip().casefold() == named.strip().casefold()
        if target and target.name and not matches_pending:
            raise writes.WriteError("calendar_name_required", 422)
        if selection.names_target(named) and not matches_pending:
            pending = named_choice(named, entries, selection, offered=previous.offered if previous else ())
            if target:
                pending = pending.model_copy(update={"excluded_source_ids": target.excluded_source_ids,
                                                     "exclude_default": target.exclude_default})
        elif not matches_pending:
            raise writes.WriteError("calendar_name_required", 422)
    if pending:
        ctx.calendar_targets[part] = pending
        if pending.error:
            raise writes.WriteError(pending.error, 422)

    async def scoped_default():
        # The default is resolved within the turn's calendars before anything is compared with it:
        # one outside the calendars a routine stores does not exist for its turn (#304).
        default = (await calendar_settings.get()).default_source_id
        return default if default and (named_within is None or default in named_within) else None

    using_default = pending is None or pending.source_id is None
    if using_default:
        chosen = await scoped_default()
        if not chosen:
            raise writes.WriteError("calendar_default_missing", 422)
        if chosen not in ctx.calendar_source_ids:
            raise writes.WriteError("calendar_default_unavailable", 409)
        # The state of the default answers before a source the model names on its own is compared
        # with it, so that source cannot turn a missing default into a question for a name. That
        # includes a default that is readable but no longer writable.
        if source_id and source_id != chosen:
            entry = await calendar_source.catalog(ids=[chosen])
            if not entry or calendar_source.chat_access(*entry[0]) != "writable":
                raise writes.WriteError("calendar_not_writable", 403)
            raise writes.WriteError("calendar_name_required", 422)
    else:
        if pending.source_id not in ctx.calendar_source_ids or (source_id and source_id != pending.source_id):
            raise writes.WriteError("calendar_out_of_scope", 403)
        chosen = pending.source_id
    if pending and (chosen in pending.excluded_source_ids or
                    pending.exclude_default and (using_default or chosen == await scoped_default())):
        ctx.calendar_targets[part] = pending.model_copy(update={"error": "calendar_name_required"})
        raise writes.WriteError("calendar_name_required", 422)
    return chosen


async def prepare(arguments: dict, ctx) -> CalendarCommand:
    allowed = {"action", "reason", "source_id", "calendar_name", "appointment_request", "occurrence_id", "title", "start_local", "end_local",
               "start_date", "end_date", "timezone", "location", "description"}
    if set(arguments) - allowed:
        raise writes.WriteError("calendar_time_invalid", 422)
    action = arguments.get("action")
    source_id = arguments.get("source_id")
    occurrence_id = arguments.get("occurrence_id")
    if action == "create":
        source_id = await _create_source(arguments, ctx)
    if action in {"update", "delete"}:
        if getattr(ctx, "unattended", False):
            # The lookup of a routine turn is limited to its calendars: an appointment outside them
            # answers exactly like one that does not exist, whatever source the model names (#304).
            row = await calendar_occurrence.get_visible(occurrence_id or "", source_ids=ctx.calendar_source_ids)
        else:
            row = await calendar_occurrence.get_visible(occurrence_id or "")
        if row is None:
            raise writes.WriteError("calendar_event_gone", 404)
        if source_id and source_id != row.source_id:
            raise writes.WriteError("calendar_out_of_scope", 403)
        source_id = row.source_id
    if source_id not in ctx.calendar_source_ids:
        raise writes.WriteError("calendar_out_of_scope", 403)
    entry = await calendar_source.catalog(ids=[source_id])
    if not entry or calendar_source.chat_access(*entry[0]) != "writable":
        raise writes.WriteError("calendar_not_writable", 403)
    source, _ = entry[0]
    choice = ctx.requested_calendar
    if action == "create" and choice and source.id == choice.source_id and source.connection_ref != choice.connection_ref:
        raise writes.WriteError("calendar_not_writable", 403)
    if action == "create" and (choice is None or not choice.source_id):
        ctx.calendar_targets[ctx.calendar_request_part] = (choice or CalendarChoice()).bind_default(source)
    before = await writes.live(occurrence_id) if action in {"update", "delete"} else None
    if before and (before.source_id != source_id or not before.editable):
        raise writes.WriteError("calendar_event_not_editable")
    if before is not None:
        # Google's htmlLink encodes event and calendar IDs; cards reach chat history and SSE.
        before = before.model_copy(update={"html_link": None})
    zone = arguments.get("timezone") or ctx.calendar_timezone
    try:
        ZoneInfo(zone)
        after = None
        if action != "delete":
            supplied = {k: v for k, v in arguments.items() if k in CalendarValues.model_fields and v is not None}
            if "start_local" in supplied or "end_local" in supplied:
                supplied.update(timezone=zone, start_date=None, end_date=None)
            elif "start_date" in supplied or "end_date" in supplied:
                supplied.update(start_local=None, end_local=None, timezone=None)
            base = values(before, zone).model_dump() if before else {}
            after = CalendarValues.model_validate({**base, **supplied})
        command = CalendarCommand(action=action, source_id=source_id, connection_ref=source.connection_ref,
            occurrence_id=occurrence_id, expected_revision=before.revision if before else None,
            timezone=zone, before=before, after=after)
        command.request(str(uuid4()))
        if action == "create" and choice is None:
            # The validated command owns this binding. There is no outstanding
            # clarification to carry into a separate create.
            del ctx.calendar_targets[ctx.calendar_request_part]
        return command
    except (ValidationError, ValueError, TypeError, ZoneInfoNotFoundError):
        raise writes.WriteError("calendar_time_invalid", 422) from None
