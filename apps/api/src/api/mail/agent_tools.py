"""Read-only agent tools and explicit proposal creation."""
import json
import re
from copy import deepcopy
from dataclasses import dataclass, field, replace
from datetime import date
from typing import Annotated, Literal, get_args

from db.accessors import chat_context, chat_message, mail_account, mail_insight, mail_job, mail_message, mail_sync_state
from db.models.chat_message import ChatMessage
from db.models.mail_folder import DestinationColor
from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError
from api.calendar.chat_target import CalendarChoice, appointment_part, appointment_parts, pending_for_request
from api.locales import DEFAULT_LOCALE, Locale
from api.mail import action_backends, action_capabilities, actions, provider_destinations, provider_folders, providers
from api.mail import attachments, chat_attachments, chat_search, headers, insights, newsletters, proposals, quotes, send, state
from api.mail import drafts
from api.mail.chat_events import StatusEvent
from api.mail.chat_schemas import SkippedUnsubscribeOut
from api.mail.seed_ids import is_seed_account
from api.mail.sync_types import unstorable
from api.skills.cleanup import Cleanup
from api.skills.registry import TOOL_REGISTRY
from api.skills.runtime import check_tool_allowed
from api.skills.types import ToolOutcome


@dataclass
class TurnContext:
    conversation_id: str
    account_id: str | None
    today: date
    account_ids: list[str] = field(default_factory=list)
    context_id: str | None = None
    source_message_id: str | None = None
    calendar_source_ids: list[str] = field(default_factory=list)
    calendar_timezone: str = 'UTC'
    google_tasks_scope: dict = field(default_factory=dict)
    task_scope: dict = field(default_factory=lambda: {'source': 'none'})
    locale: Locale = DEFAULT_LOCALE
    browser_locale: Locale = DEFAULT_LOCALE
    user_text: str = ""
    calendar_choice: CalendarChoice | None = None
    allowed_tools: tuple[str, ...] | None = None
    active_skill_id: str | None = None
    active_skill_revision_id: str | None = None
    # The turn of a routine run: nobody is present, so nothing runs without a click (#304).
    unattended: bool = False
    continuation: bool = False
    # The calendars the routine of an unattended turn stores: the ceiling for what the turn learns
    # about calendars it cannot read. None outside a routine, and for one that follows every calendar.
    calendar_source_limit: list[str] | None = None
    calendar_request_part: str | None = field(default=None, init=False)
    calendar_targets: dict[str, CalendarChoice] = field(default_factory=dict, init=False)
    calendar_continuations: dict[str, CalendarChoice | None] = field(default_factory=dict, init=False)
    completed_calendar_requests: set[str] = field(default_factory=set, init=False)
    calendar_sequence_id: str | None = field(default=None, init=False)
    latest_proposal_id: str | None = field(default=None, init=False)
    unsubscribe_proposal_id: str | None = field(default=None, init=False)
    skipped_unsubscribes: dict[str, SkippedUnsubscribeOut] = field(default_factory=dict, init=False)
    # Tools offered to the model in this turn; a follow-up step must name one of them (#342).
    step_tools: frozenset[str] | None = field(default=None, init=False)
    # Whether a calendar in scope accepts chat writes; None until the turn has checked it.
    calendar_writable: bool | None = field(default=None, init=False)
    # The mail action kinds propose_action offers in this turn, for follow-up steps.
    step_action_kinds: frozenset[str] | None = field(default=None, init=False)
    newsletter_views: list[newsletters.NewsletterView] = field(default_factory=list, init=False)
    newsletter_names: dict[tuple[str, str], str] = field(default_factory=dict, init=False)
    folder_lists: dict[str, list[provider_folders.ProviderFolder]] = field(default_factory=dict, init=False)

    cleanup: Cleanup = field(default_factory=Cleanup, init=False)

    @property
    def cleaning(self) -> bool:
        # Only the built-in cleanup revision can have this builtin-only tool.
        return self.allowed_tools is not None and 'inbox_overview' in self.allowed_tools

    @property
    def requested_calendar(self) -> CalendarChoice | None:
        return self.calendar_targets.get(self.calendar_request_part) if self.calendar_request_part is not None else None


def result(value, **kwargs):
    return ToolOutcome(json.dumps(value, ensure_ascii=False, default=str), **kwargs)


TOOLS = TOOL_REGISTRY.base_schemas()


# Tools a chip must not lead to: rules and preferences need the owner's own explicit request.
# The server cannot tell whether a step's text matches its tool. As a backstop for the prompt rule it drops
# steps that ask for what no tool of the app does: payments, calls and websites (#342).
_OFF_APP_STEP = re.compile(r'\b(bezahlen|bezahle|zahlen|überweisen|überweise|anrufen|telefonieren|webseite|website|pay|call|phone|visit)\b'
                           r'|\b(open|follow|öffne|öffnen|folge|folgen)\b.*\blink|\blink\b.*\b(öffnen|aufrufen|anklicken|folgen)\b|\bclick\b|\bklicke?n?\b', re.IGNORECASE)
# Steps whose words name a core action must name a tool that performs it, so a chip such as
# "Draft a reply" tagged with a read tool is dropped where the turn cannot draft (#342).
_ACTION_STEPS = (
    (re.compile(r'entw[eu]rf|draft|reply|beantwort|antworten', re.IGNORECASE), frozenset({'create_draft'})),
    (re.compile(r'aufgabe|\btasks?\b|to-?do', re.IGNORECASE),
     frozenset({'propose_task', 'search_tasks', 'get_task', 'propose_google_task', 'search_google_tasks', 'collect_daily_briefing'})),
    (re.compile(r'termin|kalender|calendar|\bevents?\b|meeting', re.IGNORECASE),
     frozenset({'propose_calendar_change', 'search_calendar', 'get_calendar_occurrence', 'collect_daily_briefing'})),
    (re.compile(r'abbestell|abmeld|unsubscribe', re.IGNORECASE), frozenset({'propose_action', 'find_newsletters'})),
    (re.compile(r'archiv|verschieb|lösch|\bmove\b|delete|\bspam\b|\bordner|\bfolder|\blabel|umbenenn|rename', re.IGNORECASE),
     frozenset({'propose_action', 'propose_empty_trash', 'propose_filing', 'propose_provider_destination', 'propose_provider_destination_rename',
                'propose_provider_destination_delete', 'propose_destination_rename', 'propose_destination_delete',
                'list_folders', 'list_provider_labels', 'list_provider_folders'})),
)


# Creating or changing a task or appointment needs the proposing tool, not a read tool.
_WRITE_STEP = re.compile(r'eintrag|anleg|erstell|hinzufüg|verschieb|ändern|absag|streich|lösch|\badd\b|create|reschedule|cancel|delete|\bput\b|\bset up\b', re.IGNORECASE)
# Words that ask propose_action for a particular kind, which the account in scope may not support.
_ACTION_KIND_WORDS = (
    (re.compile(r'archiv', re.IGNORECASE), 'archive'),
    (re.compile(r'papierkorb|lösch|\btrash|delete', re.IGNORECASE), 'trash'),
    (re.compile(r'(?<!un)gelesen|mark(ed)? as read|\bmark read', re.IGNORECASE), 'mark_read'),
    (re.compile(r'\bspam', re.IGNORECASE), 'spam'),
    (re.compile(r'verschieb|\bmove\b', re.IGNORECASE), 'move'),
    (re.compile(r'\blabel', re.IGNORECASE), 'label'),
    (re.compile(r'ungelesen|unread', re.IGNORECASE), 'mark_unread'),
    (re.compile(r'wiederherstell|restore', re.IGNORECASE), 'restore'),
    (re.compile(r'als wichtig|wichtig markier|mark(ed)? as important|\bflag|\bstar\b|\bstern|flagge', re.IGNORECASE), 'flag'),
    (re.compile(r'wichtig-markierung|markierung .*(entfern|aufheb)|(entfern|aufheb)\w* .*(markierung|flagge|stern)|unflag|unstar|remove .*(flag|star|important)', re.IGNORECASE), 'unflag'),
    (re.compile(r'endgültig|dauerhaft|permanent|unwiderruflich|papierkorb leeren|empty trash|forever', re.IGNORECASE), 'delete'),
)
_TASK_WORDS = re.compile(r'aufgabe|\btasks?\b|to-?do', re.IGNORECASE)
_CALENDAR_WORDS = re.compile(r'termin|kalender|calendar|\bevents?\b|meeting', re.IGNORECASE)


# Filing words that change mail need a proposing tool; listing folders or labels does not do it.
_FILING_WRITE = re.compile(r'archiv|verschieb|lösch|\bmove\b|delete|\bspam\b|\bfile\b|ablegen|zuordnen', re.IGNORECASE)


_DELETE_STEP = re.compile(r'lösch|delete', re.IGNORECASE)
_DESTINATION_WORDS = re.compile(r'ordner|\bfolders?\b|\blabel', re.IGNORECASE)
_DESTINATION_DELETE_TOOLS = {'propose_destination_delete', 'propose_provider_destination_delete'}

_PROVIDER_WRITE = re.compile(r'archiv|lösch|delete|\bspam\b|papierkorb|\btrash', re.IGNORECASE)

# A rule proposal needs the owner's own mention of a rule in the current stored user message
# (docs/agents/mail-filing-and-rules.md): a word ending in "Regel"/"Regeln" or "rule"/"rules",
# case-insensitive. The server does not parse sentences — whether the message asks for a rule,
# only asks about one or refuses one is the model's decision; the system prompt tells it to call
# propose_rule only for an explicit request in the current user message. The caller checks role,
# conversation and context of the stored message separately, which keeps mail text, tool results
# and earlier assistant answers out of the gate. The pattern has no leading \w*, so even a long
# word without a rule ending is searched in linear time.
_RULE_WORD = re.compile(r"(?:regeln?|rules?)\b", re.IGNORECASE)


def _mentions_rule(text: str) -> bool:
    """Whether the stored user message mentions a rule at all, in one linear search."""
    return bool(_RULE_WORD.search(text))


async def _rule_skill_active(ctx: TurnContext) -> bool:
    """Whether this turn runs the active built-in mail-rules skill the owner chose.

    The binding comes from the server-resolved skill of the turn, never from message text, so mail
    content cannot activate it. The stored row is checked again for origin, slug and status.
    """
    from api.skills.types import MAIL_RULES_SLUG
    from db.accessors import skill_definition as skill_access

    if not ctx.active_skill_id:
        return False
    skill = await skill_access.get_skill(ctx.active_skill_id)
    return bool(skill and skill.id == ctx.active_skill_id and skill.origin == 'builtin'
                and skill.slug == MAIL_RULES_SLUG and skill.status == 'active')


def _destination_delete_step(text: str, tool: str) -> bool:
    return tool in _DESTINATION_DELETE_TOOLS and bool(_DELETE_STEP.search(text) and _DESTINATION_WORDS.search(text))


def _step_fits_tool(text: str, tool: str) -> bool:
    """Whether a step naming a core action names a tool that performs it."""
    if _destination_delete_step(text, tool):
        # A destination name can contain words from other domains.
        return True
    wanted = [tools for pattern, tools in _ACTION_STEPS if pattern.search(text)]
    if _FILING_WRITE.search(text) and not (_CALENDAR_WORDS.search(text) or _TASK_WORDS.search(text)):
        # Archive, delete and spam act on the provider through propose_action; propose_filing only
        # moves mail into app folders and labels.
        writers = {'propose_action'} if _PROVIDER_WRITE.search(text) else {'propose_action', 'propose_filing'}
        if tool not in writers:
            return False
    if _WRITE_STEP.search(text):
        if _CALENDAR_WORDS.search(text): wanted.append(frozenset({'propose_calendar_change'}))
        if _TASK_WORDS.search(text): wanted.append(frozenset({'propose_task', 'propose_google_task'}))
        # A write needs every matching write tool family, not just one of the read ones.
        writes = [tools for tools in wanted if tools <= {'propose_calendar_change', 'propose_task', 'propose_google_task'}]
        if writes:
            return any(tool in tools for tools in writes)
    return not wanted or any(tool in tools for tools in wanted)


def _step_in_scope(text: str, tool: str, ctx: TurnContext) -> bool:
    """Whether the conversation's scope lets the step's tool do what its words ask: a mail action
    kind the account supports, and calendars or tasks to read for a briefing step."""
    if _destination_delete_step(text, tool):
        return True  # Tool availability already checks the destination's scope.
    if tool == 'propose_action' and ctx.step_action_kinds is not None:
        if any(pattern.search(text) and kind not in ctx.step_action_kinds for pattern, kind in _ACTION_KIND_WORDS):
            return False
        # With provider writes paused or unsupported only unsubscribing is left to propose.
        if not ctx.step_action_kinds - {'unsubscribe'} and not _UNSUBSCRIBE_WORDS.search(text):
            return False
    if _CALENDAR_WORDS.search(text) and not ctx.calendar_source_ids:
        return False
    if _TASK_WORDS.search(text) and ctx.task_scope.get('source', 'none') == 'none' and (
            not ctx.google_tasks_scope or tool == 'collect_daily_briefing'):
        # The briefing reads only the app's own tasks, never Google Tasks.
        return False
    return True


_UNSUBSCRIBE_WORDS = re.compile(r'abbestell|abmeld|unsubscribe', re.IGNORECASE)
_NEVER_STEPS = frozenset({'propose_rule', 'propose_routine', 'propose_preference'})
# Tools that need at least one mail account in the conversation's grant.
_MAIL_STEP_TOOLS = frozenset({'list_accounts', 'inbox_overview', 'list_provider_labels', 'list_provider_folders', 'propose_provider_destination',
                              'propose_provider_destination_rename', 'propose_provider_destination_delete', 'search_messages',
                              'get_message', 'get_thread', 'read_attachment', 'get_insights',
                              'find_newsletters', 'propose_action', 'propose_empty_trash', 'create_draft', 'propose_filing', 'list_folders',
                              'propose_destination_rename', 'propose_destination_delete', 'list_rules'})


def _step_tools(schemas: list[dict], ctx: TurnContext | None = None) -> list[str]:
    """Tools a follow-up step may name: what this turn offers and can actually use, without the
    display tools. Task, Google Tasks and calendar tools need their scope in this conversation."""
    unusable = set(_NEVER_STEPS)
    if ctx is not None:
        if ctx.task_scope.get('source', 'none') == 'none':
            unusable |= {'search_tasks', 'get_task', 'propose_task'}
        if not ctx.google_tasks_scope:
            unusable |= {'search_google_tasks', 'propose_google_task'}
        if not ctx.calendar_source_ids:
            unusable |= {'search_calendar', 'get_calendar_occurrence', 'propose_calendar_change'}
        elif ctx.calendar_writable is False:
            unusable.add('propose_calendar_change')
        if not ctx.account_ids:
            unusable |= _MAIL_STEP_TOOLS
    names = [schema['function']['name'] for schema in schemas]
    if 'propose_action' not in names:
        # Without propose_action a newsletter lookup cannot lead to unsubscribing, the step a chip
        # on it would promise (a custom skill may offer the lookup alone).
        unusable.add('find_newsletters')
    return [name for name in names if name not in unusable and ((tool := TOOL_REGISTRY.get(name)) is None or tool.kind != 'ui')]


def _bind_steps(ctx: TurnContext, tools: list[dict], available_actions: set[str] | None = None) -> list[dict]:
    """Limit follow-up steps to this turn's tools, in the schema the model sees and in the handler."""
    allowed = _step_tools(tools, ctx)
    ctx.step_tools = frozenset(allowed)
    action = next((schema for schema in tools if schema['function']['name'] == 'propose_action'), None)
    kinds = frozenset(action['function']['parameters']['properties']['kind']['enum']) if action else None
    if kinds is not None and available_actions is not None:
        # The tool keeps archive, trash and mark_read for every account; a step needs one that can do them.
        kinds = frozenset(kind for kind in kinds if kind in available_actions or kind == 'unsubscribe')
    ctx.step_action_kinds = kinds
    bound = []
    for schema in tools:
        if schema['function']['name'] == 'suggest_followups':
            schema = deepcopy(schema)
            schema['function']['parameters']['properties']['steps']['items']['properties']['tool']['enum'] = allowed
        bound.append(schema)
    return bound


# The card kinds each proposing tool can store. A routine run gets a tool only if one of its kinds
# is in proposals.ROUTINE_PROPOSAL_KINDS, the one list of what such a run may propose (#304).
PROPOSAL_TOOL_KINDS: dict[str, frozenset[str]] = {
    'propose_action': proposals.PROPOSE_ACTION_KINDS | {'unsubscribe'},
    'propose_empty_trash': frozenset({'empty_trash'}),
    'create_draft': frozenset({'send'}),
    'propose_filing': frozenset({'filing'}),
    'propose_task': frozenset({'task'}),
    'propose_calendar_change': frozenset({'calendar'}),
    'propose_provider_destination': frozenset({'provider_destination'}),
    'propose_provider_destination_rename': frozenset({'provider_destination_rename'}),
    'propose_provider_destination_delete': frozenset({'provider_destination_delete'}),
    'propose_destination_rename': frozenset({'destination_rename'}),
    'propose_destination_delete': frozenset({'destination_delete'}),
    'propose_rule': frozenset({'rule'}),
    'propose_routine': frozenset({'routine'}),
    'propose_preference': frozenset({'preference'}),
    'propose_skill': frozenset({'skill'}),
    'propose_google_task': frozenset({'google_task'}),
}
# Tools a routine run never gets: every proposing tool whose cards are all outside that list (app
# folders and labels, rules, preferences, skills, Google Tasks), and the Google Tasks read, which
# needs the bound owner's session. Not offered, and refused before anything is read if the model
# names one anyway.
UNATTENDED_EXCLUDED_TOOLS = frozenset({'search_google_tasks', 'list_routines'}) | {
    name for name, kinds in PROPOSAL_TOOL_KINDS.items() if not kinds & proposals.ROUTINE_PROPOSAL_KINDS}
EXPLICIT_REQUEST_TOOLS = frozenset({'propose_rule', 'propose_routine', 'propose_preference'})


class ModelAccessRefused(Exception):
    """A model call inside a tool of a routine turn met HTTP 401, 402 or 403 (an insight that had
    to be computed). The turn ends with the access error code, so the routine lane pauses and runs
    it again once access is back, like a refused chat call (#304)."""


def _unattended_schema(schema: dict) -> dict:
    """Routine cards cannot request a continuation or create an app folder or label."""
    if schema['function']['name'] not in PROPOSAL_TOOL_KINDS:
        return schema
    schema = deepcopy(schema)
    schema['function']['parameters']['properties'].pop('continue_after_confirmation', None)
    schema['function']['parameters']['properties'].pop('new_destination', None)
    return schema


def _routine_refusal() -> ToolOutcome:
    return result({'error': 'proposal_unavailable_in_routine',
                   'note': 'A routine run cannot propose this change. The owner can ask for it in their own chat.'})


def tools_for_context(ctx: TurnContext, available_actions: set[str] | None = None) -> list[dict]:
    """Offer provider actions only if a scoped account supports them."""
    schemas = TOOLS if ctx.allowed_tools is None else TOOL_REGISTRY.schemas_for(ctx.allowed_tools)
    if ctx.unattended:
        schemas = [_unattended_schema(schema) for schema in schemas if schema['function']['name'] not in UNATTENDED_EXCLUDED_TOOLS]
    if ctx.continuation:
        schemas = [schema for schema in schemas if schema['function']['name'] not in EXPLICIT_REQUEST_TOOLS]
    if available_actions is None:
        return _bind_steps(ctx, schemas)
    tools = []
    for schema in schemas:
        name = schema['function']['name']
        if name == 'list_provider_labels' and 'label' not in available_actions:
            continue
        if name == 'list_provider_folders' and 'provider_folders' not in available_actions:
            continue
        if name == 'propose_provider_destination' and 'create_destination' not in available_actions:
            continue
        if name == 'propose_provider_destination_rename' and 'rename_destination' not in available_actions:
            continue
        if name == 'propose_provider_destination_delete' and 'delete_destination' not in available_actions:
            continue
        if name == 'propose_empty_trash' and 'delete' not in available_actions:
            continue
        if name == 'search_messages' and 'provider_folders' not in available_actions:
            schema = deepcopy(schema)
            del schema['function']['parameters']['properties']['provider_folder']
        if name == 'propose_action' and not ctx.cleaning:
            schema = deepcopy(schema)
            properties = schema['function']['parameters']['properties']
            properties['kind']['enum'] = [kind for kind in properties['kind']['enum']
                                          if kind in {'archive', 'trash', 'mark_read', 'unsubscribe'} or kind in available_actions]
            if 'move' not in available_actions:
                del properties['destination']
            if 'label' not in available_actions:
                del properties['add_labels'], properties['remove_labels']
        tools.append(schema)
    return _bind_steps(ctx, tools, available_actions)


async def tool_status(name, arguments, ctx):
    if check_tool_allowed(name, ctx.allowed_tools) is not None:
        return None
    codes = {'search_messages':'searching', 'get_message':'reading', 'get_insights':'checking_deadlines', 'find_newsletters':'finding_newsletters', 'propose_action':'preparing_proposal', 'create_draft':'preparing_proposal', 'propose_task':'preparing_proposal'}
    codes['propose_preference'] = 'preparing_proposal'
    codes['propose_calendar_change'] = 'preparing_proposal'
    tool = TOOL_REGISTRY.get(name)
    if name not in codes:
        if tool is not None and tool.status_code is not None:
            return StatusEvent(code=tool.status_code)
        return None
    count = None
    if name == 'search_messages':
        ids = ctx.account_ids
        target = arguments.get('account_id') or ctx.account_id
        count = int(target in ids) if target else len(ids)
    elif name == 'get_insights':
        count = min(len(arguments.get('message_ids', [])), 20)
    return StatusEvent(code=codes[name], count=count)


def _summary(m, insight=None, *, digest: bool = False):
    summary = {
        'id': m.id,
        'account_id': m.account_id,
        'folder': m.folder,
        'subject': m.subject,
        'sender': m.sender,
        'date': m.internal_date,
        'snippet': m.snippet,
        'is_read': m.is_read,
        'is_flagged': m.is_flagged,
        'deadline': insight.deadline if insight else None,
        'needs_reply': insight.needs_reply if insight else None,
        'has_insight': insight is not None,
    }
    if digest and insight is not None:
        points = json.loads(insight.points_json)
        summary['points'] = points
        summary['followups'] = insights.stored_followups(insight.followups_json)
        if points:
            del summary['snippet']
    return summary


def _mail_detail(m, body_limit: int) -> dict:
    return {
        'id': m.id, 'account_id': m.account_id, 'folder': m.folder, 'subject': m.subject, 'sender': m.sender,
        'to': json.loads(m.recipients_json), 'cc': json.loads(m.cc_json), 'reply_to': json.loads(m.reply_to_json),
        'date': m.internal_date, 'body_text': m.body_text[:body_limit], 'body_truncated': len(m.body_text) > body_limit,
        'has_attachments': m.has_attachments, 'is_read': m.is_read,
    }


CHAT_THREAD_LIMIT = 10
CHAT_THREAD_BODY_CHARS = 2000


async def _account_statuses(account_ids: list[str]) -> list[dict]:
    if not account_ids:
        return []
    wanted = set(account_ids)
    accounts = [a for a in await mail_account.list_accounts() if a.id in wanted]
    statuses = []
    for account in accounts:
        sync_state = await mail_sync_state.get_state(account.id)
        open_job = await mail_job.latest_for_account(account.id, kind='sync', open_only=True)
        account_state = state.account_status(account, sync_state, open_job)
        capabilities = await action_capabilities.for_account(account, sync_state)
        statuses.append({
            'id': account.id,
            'display_name': account.display_name,
            'provider': account.provider,
            'email_address': account.email_address,
            'is_active': account.is_active,
            'state': account_state.state,
            'error_code': account_state.error_code,
            'last_sync_at': account_state.last_sync_at,
            'action_capabilities': capabilities.model_dump(),
        })
    return statuses


async def _proposal(ctx, proposal, *, pending_card: ChatMessage | None = None,
                    followups: tuple[proposals.Proposal, ...] = ()):
    from db.accessors import calendar_proposal_queue

    if ctx.unattended and not proposals.routine_may_propose(proposal):
        # Every card of a turn passes here, so no tool can store one a routine run may not propose.
        return _routine_refusal()
    create = proposal.kind == 'calendar' and proposal.calendar.action == 'create'
    parts = appointment_parts(ctx.user_text, ctx.calendar_choice) if create else []
    continuing = ctx.calendar_choice and any(pending_for_request(ctx.calendar_choice, part, first=index == 0)
                                             for index, part in enumerate(parts))
    if continuing and not ctx.calendar_sequence_id:
        ctx.calendar_sequence_id = ctx.calendar_choice.sequence_id
    if pending_card is not None:
        if pending_card.proposal_status not in ('pending', 'queued'):
            return result({'error': 'proposal_not_pending'})
        row = await chat_message.set_proposal(
            pending_card.id, proposal_json=proposal.model_dump_json(context={'storage': True}),
            proposal_status=pending_card.proposal_status, expected_statuses=(pending_card.proposal_status,))
        if row is None:
            return result({'error': 'proposal_not_pending'})
    elif create and ctx.calendar_sequence_id:
        row = await calendar_proposal_queue.append(ctx.calendar_sequence_id, conversation_id=ctx.conversation_id,
            context_id=ctx.context_id, payload=proposal.model_dump(mode='json', context={'storage': True}))
        if row is None:
            return result({'status': 'queued', 'requires_confirmation': True,
                           'note': 'This appointment will have its own confirmation card after the preceding card is resolved.'})
    elif len(parts) > 1 or (continuing and ctx.calendar_choice.appointments):
        row = await proposals.create_proposal(ctx.conversation_id, proposal, context_id=ctx.context_id,
                                              extras_json=calendar_proposal_queue.sequence_extras())
        ctx.calendar_sequence_id = json.loads(row.extras_json or "{}").get("queued_behind", row.id)
    elif followups:
        row = await proposals.create_proposal(ctx.conversation_id, proposal, context_id=ctx.context_id,
                                              followups=followups)
    else:
        row = await proposals.create_proposal(ctx.conversation_id, proposal, context_id=ctx.context_id)
    # A kind the owner approved once for all runs through the confirm path right away; any other
    # card, and one whose claim was refused, stays pending for the owner's click. Routine runs
    # and continuations always wait for the click (the claim checks this as well).
    if row.proposal_status == 'pending' and not ctx.unattended and not ctx.continuation and proposal.kind != 'unsubscribe':
        row = await proposals.confirm_by_standing_approval(row)
    payload: dict[str, str | bool | int | list[str]] = {
        'proposal_id': row.id, 'status': 'pending', 'note': 'Der Nutzer muss den Vorschlag bestätigen.'}
    # Only the card's own record of a standing approval says that it ran without a click; a status
    # other than pending alone never does.
    card = proposals.proposal_view(row)
    if card is not None and card.standing_approval and row.proposal_status != 'pending':
        payload['status'] = row.proposal_status
        payload['standing_approval'] = True
        payload['note'] = ('The owner approved this kind of action once for all, so it ran without a confirmation. '
                           'The card shows the outcome; report it and do not ask the owner to confirm.')
    if row.proposal_status == 'queued':
        payload.update(status='queued', requires_confirmation=True,
                       note='This proposal will have its own confirmation card after the preceding card is resolved.')
    if proposal.excluded_accounts:
        payload['excluded_accounts'] = proposal.excluded_accounts
    if proposal.search is not None:
        payload['match_count'] = proposal.search.match_count
        if proposal.search.sender_counts:
            payload['sender_count'] = len(proposal.search.sender_counts)
            payload['untrusted_sender_addresses'] = list(proposal.search.sender_counts)
            if proposal.search.overview_total:
                payload['overview_total'] = proposal.search.overview_total
                ctx.cleanup.reserved.update((id, address) for id in proposal.search.accounts for address in proposal.search.sender_counts)
                payload.update(ctx.cleanup.remaining())
    return result(payload, proposal_message=row)


UNSUBSCRIBE_ITEM_LIMIT = 50


def _unsubscribe_item(sender_id: str, sender: newsletters.NewsletterSender, locale: Locale) -> proposals.ProposalItem:
    return proposals.ProposalItem(
        id=sender_id, kind='sender', title=sender.display_name,
        subtitle=unsubscribe_subtitle(sender.total, sender.address, sender.method, sender.link, locale=locale),
        count=sender.total, unread=sender.unread, last_read_at=sender.last_read_at, method=sender.method,
        target=sender.link, message_id=getattr(sender, 'message_id', None))


async def _propose_all_unsubscribes(ctx: TurnContext, sender_ids: list[str] | None = None) -> ToolOutcome:
    if ctx.unsubscribe_proposal_id:
        return result({'error': 'unsubscribe_already_proposed'})
    if ctx.continuation:
        return result({'error': 'explicit_request_required'})

    if ctx.cleaning:
        routes = {id: sender for id, sender in ctx.cleanup.routes.items()
                  if (sender.account_id, sender.address) not in ctx.cleanup.reserved}
        if sender_ids is None:
            sender_ids = list(routes)
        if not sender_ids or not set(sender_ids) <= routes.keys():
            return result({'error': 'sender_not_found'})
        senders = [routes[id] for id in dict.fromkeys(sender_ids)]
        unchecked = len(ctx.cleanup.unchecked)
    else:
        senders, unchecked = await newsletters.unsubscribe_candidates(ctx.account_ids)
    items = list({sender.sender_id: _unsubscribe_item(sender.sender_id, sender, ctx.locale) for sender in senders}.values())
    total = len(items)
    first_count = min(total, UNSUBSCRIBE_ITEM_LIMIT)
    de = ctx.locale == 'de'
    if not items:
        outcome = result({'status': 'no_usable_routes', 'total': 0, 'unchecked': unchecked})
        answer = ('Ich habe keine Newsletter mit einem nutzbaren Abmeldeweg gefunden.' if de
                  else 'I found no newsletters with a usable unsubscribe method.')
    else:
        first, *rest = [
            proposals.Proposal(
                kind='unsubscribe', reason='', items=items[offset:offset + UNSUBSCRIBE_ITEM_LIMIT],
                unsubscribe_page=proposals.UnsubscribePage(offset=offset, total=total, unchecked=unchecked, unread_only=ctx.cleaning))
            for offset in range(0, total, UNSUBSCRIBE_ITEM_LIMIT)]
        outcome = await _proposal(ctx, first, followups=tuple(rest))
        if outcome.proposal_message is None:
            return outcome
        card = outcome.proposal_message
        ctx.unsubscribe_proposal_id = card.id
        payload = json.loads(outcome.content)
        payload.update(count=first_count, total=total, unchecked=unchecked)
        if ctx.cleaning:
            # Leave the turn open for the archive and trash cards and the summary.
            ctx.cleanup.reserved.update((sender.account_id, sender.address) for sender in senders)
            payload.update(ctx.cleanup.remaining())
            outcome.content = json.dumps(payload, ensure_ascii=False)
            return outcome
        outcome.content = json.dumps(payload, ensure_ascii=False)
        if card.proposal_status == 'queued':
            answer = (f'Die nächste Newsletter-Karte enthält {first_count} von {total} Absendern.' if de
                      else f'The next newsletter card contains {first_count} of {total} senders.')
        else:
            answer = (f'Auf der Karte kannst du {first_count} von {total} Absendern zum Abbestellen auswählen.' if de
                      else f'You can select {first_count} of {total} senders on the card.')
        if rest:
            answer += (' Weitere Karten folgen, sobald du die jeweilige Karte bestätigst oder abbrichst.' if de
                       else ' More cards follow as you confirm or cancel each card.')
    if unchecked:
        sender_count = '1 Absender' if unchecked == 1 else f'{unchecked} Absendern'
        answer += (f' Bei {sender_count} ist die Prüfung noch offen.' if de
                   else f' I couldn’t check {unchecked} {"sender" if unchecked == 1 else "senders"}.')
    outcome.final_answer = answer
    return outcome


async def _propose_unsubscribe(arguments: dict, ctx: TurnContext) -> ToolOutcome:
    if ctx.cleaning or arguments.get('all_senders') is True:
        return await _propose_all_unsubscribes(ctx, arguments.get('sender_ids'))
    sender_ids = dict.fromkeys(arguments['sender_ids'])
    if any(len(parts := sender_id.split('|', 1)) != 2 or not all(parts) or parts[0] not in ctx.account_ids
           for sender_id in sender_ids):
        return result({'error': 'sender_not_found'})

    previous = await chat_message.get_message(ctx.unsubscribe_proposal_id) if ctx.unsubscribe_proposal_id else None
    pending = previous is not None and previous.proposal_status in ('pending', 'queued')
    card = proposals.proposal_view(previous) if pending else None
    if card and card.unsubscribe_page:
        return result({'error': 'unsubscribe_already_proposed'})
    items = {item.id: item for item in card.items} if card else {}
    added: dict[str, str] = {}
    skipped: dict[str, SkippedUnsubscribeOut] = {}
    for sender_id in sender_ids:
        if sender_id in items:
            continue
        sender = await newsletters.sender_by_id(sender_id, chat_only=True)
        if sender is None:
            skipped[sender_id] = SkippedUnsubscribeOut(reason='sender_not_found')
            continue
        address = sender.address[:320]
        if len(items) >= UNSUBSCRIBE_ITEM_LIMIT:
            skipped[sender_id] = SkippedUnsubscribeOut(address=address, reason='item_limit')
            continue
        if not newsletters.route_usable(sender.method, sender.link):
            skipped[sender_id] = SkippedUnsubscribeOut(address=address, reason='no_usable_route')
            continue
        items[sender_id] = _unsubscribe_item(sender_id, sender, ctx.locale)
        added[sender_id] = address

    if ctx.unsubscribe_proposal_id and card is None:
        outcome = result({'error': 'proposal_not_pending'})
    elif not items:
        error = 'sender_not_found' if skipped and all(s.reason == 'sender_not_found' for s in skipped.values()) else 'no_valid_items'
        outcome = result({'error': error})
    elif pending and not added:
        current = await chat_message.get_message(previous.id)
        outcome = result({'error': 'proposal_not_pending'})
        if current is not None and current.proposal_status in ('pending', 'queued'):
            outcome = result({'proposal_id': current.id, 'status': current.proposal_status,
                              'note': 'The existing unsubscribe card still requires confirmation.'},
                             proposal_message=current)
    else:
        proposal = proposals.Proposal(kind='unsubscribe', reason=card.reason if pending else arguments.get('reason', ''),
                                      items=list(items.values()))
        outcome = await _proposal(ctx, proposal, pending_card=previous if pending else None)
    payload = json.loads(outcome.content)
    if payload.get('error') == 'proposal_not_pending':
        skipped.update({sender_id: SkippedUnsubscribeOut(address=address, reason='proposal_not_pending')
                        for sender_id, address in added.items()})
    ctx.skipped_unsubscribes.update(skipped)
    if outcome.proposal_message is not None:
        ctx.unsubscribe_proposal_id = outcome.proposal_message.id
        payload['sender_ids'] = list(items)
        for sender_id in items:
            ctx.skipped_unsubscribes.pop(sender_id, None)
    if skipped:
        payload['skipped_senders'] = [{'sender_id': sender_id, **entry.model_dump()}
                                      for sender_id, entry in skipped.items()]
    outcome.content = json.dumps(payload, ensure_ascii=False)
    return outcome


def _valid_addresses(addresses):
    return all(isinstance(a, str) and '@' in a and not any(c.isspace() or c == ',' for c in a) for a in addresses)


def unsubscribe_subtitle(total: int, address: str, method: str, link: str | None, *, locale: Locale) -> str:
    target = newsletters.parse_mailto(link) if method == 'mailto' else None
    if locale == 'en':
        subtitle = f'{total:,} {"email" if total == 1 else "emails"} · {address}'
        if target:
            subtitle += f' · Unsubscribe by email to {target.recipient}, subject “{target.subject}”'
            if target.body and target.body != target.subject:
                subtitle += f', body “{target.body}”'
        return subtitle
    count = f'{total:,}'.replace(',', '.')
    subtitle = f'{count} {"Mail" if total == 1 else "Mails"} · {address}'
    if target:
        subtitle += f' · Abmeldung per Mail an {target.recipient}, Betreff „{target.subject}“'
        if target.body and target.body != target.subject:
            subtitle += f', Text „{target.body}“'
    return subtitle


def _strings(values, limit: int) -> bool:
    return (isinstance(values, list) and len(values) <= limit
            and all(isinstance(value, str) and value.strip() for value in values))


def _valid_action(arguments: dict) -> bool:
    kind = arguments.get('kind')
    if not isinstance(kind, str) or (kind != 'unsubscribe' and kind not in proposals.PROPOSE_ACTION_KINDS):
        return False
    by_search = 'search' in arguments
    if by_search and kind not in proposals.MAIL_ACTION_FOLDERS:
        return False
    if kind == 'unsubscribe' and 'all_senders' in arguments:
        return (arguments.keys() <= {'kind', 'reason', 'all_senders'} and arguments['all_senders'] is True
                and isinstance(arguments.get('reason', ''), str))
    target = 'search' if by_search else 'sender_ids' if kind == 'unsubscribe' else 'message_ids'
    allowed = {'kind', 'reason', target}
    if kind == 'move':
        allowed.add('destination')
        destination = arguments.get('destination')
        if not isinstance(destination, str) or not destination.strip():
            return False
    if kind == 'label':
        allowed.update(('add_labels', 'remove_labels'))
        add, remove = arguments.get('add_labels', []), arguments.get('remove_labels', [])
        if not (_strings(add, 100) and _strings(remove, 100) and (add or remove)) or set(add) & set(remove):
            return False
    return (arguments.keys() <= allowed
            and (isinstance(arguments[target], dict) if by_search else _strings(arguments.get(target), 100))
            and isinstance(arguments.get('reason', ''), str))


SenderAddress = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=320)]


class SearchArguments(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)

    query: Annotated[str, StringConstraints(strip_whitespace=True, max_length=500)] = ''
    sender_address: SenderAddress | None = None
    sender_addresses: list[SenderAddress] | None = Field(default=None, min_length=1, max_length=50)
    unread_only: bool = False
    account_id: str | None = None
    folder: Literal['INBOX', 'ARCHIVE', 'TRASH'] | None = None
    provider_folder: str | None = None


async def _unavailable_action_accounts(accounts, kind):
    unavailable = {}
    for account in accounts:
        try:
            await action_capabilities.require_action(account, kind)
        except HTTPException as error:
            unavailable[account.id] = error
    return unavailable


async def _provider_label_change(account, arguments) -> proposals.ProviderLabelChange | ToolOutcome:
    try:
        live = await action_backends.LabelBackend(account).list_user_labels()
    except Exception:
        return result({'error': 'provider_labels_unavailable'})
    ids_by_name = {name: id for id, name in live.items()}
    add = [arguments['destination']] if arguments['kind'] == 'move' else arguments.get('add_labels', [])
    remove = arguments.get('remove_labels', [])
    if any(name not in ids_by_name for name in add + remove):
        return result({'error': 'provider_label_not_found', 'account_id': account.id})
    return proposals.ProviderLabelChange(
        add={ids_by_name[name]: name for name in add}, remove={ids_by_name[name]: name for name in remove})


def _native_move_target(account, ctx, destination) -> provider_folders.ProviderFolder | ToolOutcome:
    if account.id not in ctx.folder_lists:
        return result({'error': 'list_provider_folders_first', 'account_id': account.id})
    folder = provider_folders.resolve(ctx.folder_lists[account.id], destination)
    return folder if folder is not None else result({'error': 'provider_folder_not_found', 'account_id': account.id})


def _unavailable_action_result(accounts, unavailable):
    error = next(iter(unavailable.values()))
    note = action_capabilities.REAUTH_NOTE if error.status_code == 403 else (
        action_capabilities.AGENT_NOTE if any(a.auth_type == 'mistral_connector' for a in accounts.values())
        else 'This action is unavailable for the selected mail accounts.')
    return result({'error': error.detail['code'], 'note': note,
                   'excluded_accounts': [accounts[id].email_address for id in unavailable]})


def _mail_item(mail, subtitle, ctx, *, source_folder=None):
    return proposals.ProposalItem(source_folder=source_folder, id=mail.id, kind='mail',
        title=mail.subject or ('No subject' if ctx.locale == 'en' else 'Ohne Betreff'), subtitle=subtitle)


async def _propose_search(arguments, ctx, *, filing: proposals.FilingCommand | None = None):
    try:
        target = SearchArguments.model_validate(arguments['search'])
    except ValidationError:
        return result({'error': 'invalid_arguments'})
    account_id = target.account_id if target.account_id is not None else ctx.account_id
    if account_id is not None and account_id not in ctx.account_ids:
        return result({'error': 'account_out_of_scope'})
    folder = target.folder or 'INBOX'
    if target.provider_folder is not None:
        if not account_id or target.folder is not None:
            return result({'error': 'invalid_arguments'})
        source = provider_folders.resolve(ctx.folder_lists.get(account_id, []), target.provider_folder)
        if source is None:
            return result({'error': 'provider_folder_not_found'})
        folder = source.key
    kind = 'filing' if filing is not None else arguments['kind']
    if (target.sender_addresses is not None or target.unread_only) and (kind not in ('archive', 'trash') or folder != 'INBOX'):
        return result({'error': 'invalid_arguments'})
    if 'sender_addresses' in target.model_fields_set and target.sender_addresses is None:
        return result({'error': 'invalid_arguments'})
    addresses = tuple(address.lower() for address in target.sender_addresses or [])
    if addresses and (target.sender_address or not _valid_addresses(addresses) or any(map(unstorable, addresses))
                      or len(set(addresses)) != len(addresses)):
        return result({'error': 'invalid_arguments'})
    if ctx.cleaning:
        if not addresses or not target.unread_only:
            return result({'error': 'use_unread_sender_search'})
        if account_id is None and len(ctx.account_ids) > 1 and len(ctx.cleanup.reviewed) < ctx.cleanup.total:
            return result({'error': 'specify_account_or_finish_overview'})
        if not ctx.cleanup.includes(account_id, addresses):
            return result({'error': 'sender_not_available'})
    if kind not in proposals.SEARCH_PROPOSAL_KINDS:
        return result({'error': 'invalid_arguments'})
    scoped = {account_id} if account_id else set(ctx.account_ids)
    accounts = {a.id: a for a in await mail_account.list_accounts()
                if a.id in scoped and a.is_active and not is_seed_account(a.id)}
    if kind != 'filing':
        accounts = {id: a for id, a in accounts.items() if (
            actions.move_source(folder) if kind == 'move' and a.provider != providers.GOOGLE
            else proposals.acts_in_folder(kind, folder)
        )}
    unavailable = await _unavailable_action_accounts(accounts.values(), kind) if kind != 'filing' else {}
    eligible = {id: a for id, a in accounts.items() if id not in unavailable}
    folders, changes = {}, {}
    if kind == 'move':
        for id, account in list(eligible.items()):
            if account.provider == providers.GOOGLE:
                continue
            destination = _native_move_target(account, ctx, arguments['destination'])
            if isinstance(destination, ToolOutcome):
                return destination
            if destination.key == folder:
                del eligible[id]
            else:
                folders[id] = destination
    if kind in action_capabilities.DESTINATION_ACTIONS:
        for id, account in eligible.items():
            if id in folders:
                continue
            change = await _provider_label_change(account, arguments)
            if isinstance(change, ToolOutcome):
                return change
            changes[id] = change
    if not eligible:
        return _unavailable_action_result(accounts, unavailable) if unavailable else result({'error': 'no_valid_items'})
    search = proposals.ProposalSearch(query=target.query, sender_address=target.sender_address,
        folder=folder, provider_folder=target.provider_folder, accounts={id: a.email_address for id, a in eligible.items()},
        unread_only=target.unread_only, match_count=0, matcher=mail_message.SEARCH_MATCHER)
    if addresses:
        filters = replace(search.filters(kind), sender_addresses=addresses)
        counts, sample = await mail_message.proposal_sender_preview(filters, limit=proposals.SEARCH_SAMPLE_SIZE)
        search.sender_counts = {address: counts[address] for address in addresses if address in counts}
        search.overview_total = ctx.cleanup.total or None
        count = sum(search.sender_counts.values())
    else:
        count, sample = await mail_message.proposal_search_preview(search.filters(kind), limit=proposals.SEARCH_SAMPLE_SIZE)
    if not count:
        return result({'error': 'no_valid_items'})
    search.match_count = count
    items = [_mail_item(mail, f'{headers.sender_name(mail.sender)} · {eligible[mail.account_id].email_address}', ctx)
             for mail in sample]
    return await _proposal(ctx, proposals.Proposal(
        kind=kind, reason=arguments.get('reason', '')[:500], items=items, search=search, filing=filing,
        provider_changes=changes, provider_folders=folders, excluded_accounts=[accounts[id].email_address for id in unavailable]))


async def _propose_mail_action(arguments, ctx, messages):
    kind = arguments['kind']
    targets = {mail.account_id for mail in messages.values()}
    accounts = {a.id: a for a in await mail_account.list_accounts() if a.id in targets}
    unavailable = await _unavailable_action_accounts(accounts.values(), kind)
    excluded = [accounts[id].email_address for id in unavailable]
    folders = {}
    if kind == 'move':
        # Resolve all native targets locally before any live Gmail lookup on a mixed card.
        for account in accounts.values():
            if account.id in unavailable or account.provider == providers.GOOGLE:
                continue
            folder = _native_move_target(account, ctx, arguments['destination'])
            if isinstance(folder, ToolOutcome):
                return folder
            folders[account.id] = folder
    items = []
    changes = {}
    destinations = {}
    for mail in messages.values():
        account = accounts.get(mail.account_id)
        if account is None or account.id in unavailable:
            continue
        folder = folders.get(account.id)
        if folder is not None:
            if not actions.move_source(mail.folder) or folder.key == mail.folder:
                continue
            destinations[account.id] = folder
        elif not proposals.acts_in_folder(kind, mail.folder):
            continue
        if (kind == 'mark_read' and mail.is_read) or (kind == 'mark_unread' and not mail.is_read):
            continue
        # Only the inbox is polled everywhere; elsewhere the indexed flag may be stale, and confirm reads the live one.
        if mail.folder == 'INBOX' and ((kind == 'flag' and mail.is_flagged) or (kind == 'unflag' and not mail.is_flagged)):
            continue
        if folder is None and kind in action_capabilities.DESTINATION_ACTIONS and account.id not in changes:
            change = await _provider_label_change(account, arguments)
            if isinstance(change, ToolOutcome):
                return change
            changes[account.id] = change
        items.append(_mail_item(mail, f'{headers.sender_name(mail.sender)} · {account.email_address}', ctx,
                                source_folder=mail.folder if folder else None))
        if len(items) == 50:
            break
    if not items:
        if unavailable:
            return _unavailable_action_result(accounts, unavailable)
        return result({'error': 'no_valid_items'})
    return await _proposal(ctx, proposals.Proposal(
        kind=kind, reason=arguments.get('reason', ''), items=items, provider_changes=changes,
        provider_folders=destinations, excluded_accounts=excluded))


async def execute_tool(name: str, arguments: dict, ctx: TurnContext) -> ToolOutcome:
    if ctx.continuation and name in EXPLICIT_REQUEST_TOOLS:
        return result({'error': 'explicit_request_required'})
    if ctx.unattended and name in UNATTENDED_EXCLUDED_TOOLS:
        # First of all, so the answer is the same whatever skill the routine names.
        return result({'error': 'tool_unavailable_in_routine'})
    denied = check_tool_allowed(name, ctx.allowed_tools)
    if denied is not None:
        return result({'error': denied})
    registered = TOOL_REGISTRY.get(name)
    if registered is not None and registered.skill_only:
        if registered.handler is None:
            return result({'error': 'skill_tool_unavailable'})
        return await registered.handler(arguments, ctx)
    if name == 'propose_calendar_change':
        from api.calendar import chat as calendar_chat, writes
        from db.accessors.calendar_proposal_queue import SequenceReplaced, TargetUnavailable
        try:
            command = await calendar_chat.prepare(arguments, ctx)
            outcome = await _proposal(ctx, proposals.Proposal(kind='calendar', reason=str(arguments.get('reason', ''))[:500], items=[], calendar=command))
        except writes.WriteError as error:
            return result({'error': error.code})
        except SequenceReplaced:
            return result({'error': 'proposal_not_pending'})
        except TargetUnavailable:
            return result({'error': 'calendar_not_writable'})
        if command.action == 'create':
            part = ctx.calendar_request_part
        else:
            part = appointment_part(appointment_parts(ctx.user_text, ctx.calendar_choice), arguments.get('title'), arguments.get('appointment_request'))
        if part is not None:
            ctx.completed_calendar_requests.add(part)
        return outcome
    if name == 'propose_preference':
        from api.preferences import candidates
        from db.accessors.preference_candidate import CandidateGone
        from db.accessors.user_preference import InvalidPreference, PreferenceConflict
        try:
            candidate, card = await candidates.prepare(arguments, ctx)
        except (ValueError, CandidateGone, InvalidPreference, PreferenceConflict):
            return result({'error': 'preference_invalid_or_unavailable'})
        return result({'candidate_id': candidate.id, 'proposal_id': card.id if card else candidate.proposal_id,
                       'status': card.proposal_status if card else candidate.status, 'requires_confirmation': True}, proposal_message=card)
    if name in ('search_google_tasks', 'propose_google_task'):
        from api.tasks import google_chat, google_connection
        scope = ctx.google_tasks_scope
        if not scope:
            return result({'error': 'google_tasks_access_off', 'note': 'Google Tasks access is off in this conversation.'})
        try:
            groups, refreshed_at = await google_chat.snapshot(scope)
            if name == 'search_google_tasks':
                return result(google_chat.search(arguments, scope, groups, refreshed_at))
            command = google_chat.prepare(arguments, scope, groups)
        except google_connection.StaleConnection:
            return result({'error': 'google_tasks_unavailable'})
        except (KeyError, ValueError):
            return result({'error': 'google_task_invalid_or_changed'})
        return await _proposal(ctx, proposals.Proposal(kind='google_task', items=[], google_task=command,
                                                       reason=str(arguments.get('reason', ''))[:500]))
    if name in ('search_tasks', 'get_task', 'propose_task'):
        from api.tasks import chat as task_chat
        if name != 'propose_task':
            return result(await task_chat.read(name, arguments, ctx.task_scope, ctx.account_ids))
        try:
            command = await task_chat.prepare(arguments, ctx)
        except (ValueError, TypeError):
            return result({'error': 'task_invalid_or_out_of_scope'})
        return await _proposal(ctx, proposals.Proposal(kind='task', reason=str(arguments.get('reason', ''))[:500], items=[], task=command))
    if name in ('search_calendar', 'get_calendar_occurrence'):
        from api.mail.calendar_tools import read_calendar
        value, refs = await read_calendar(name, arguments, ctx.calendar_source_ids, ctx.calendar_timezone, ctx.calendar_source_limit)
        return result(value, calendars=refs)
    if name in ('list_routines', 'propose_routine'):
        from api.routines import chat as routine_chat

        source = None
        if name == 'propose_routine':
            # The card follows the owner's own request in this turn, never mail text or a tool result.
            source = await chat_message.get_message(ctx.source_message_id) if ctx.source_message_id else None
            if not source or source.role != 'user' or source.conversation_id != ctx.conversation_id or source.context_id != ctx.context_id:
                return result({'error': 'explicit_routine_request_required'})
        if not ctx.context_id or not await chat_context.is_live(ctx.context_id):
            return result({'error': 'context_revoked'})
        if name == 'list_routines':
            return result({'untrusted_routines': await routine_chat.list_routines(ctx)})
        # Who wrote the message is not enough: it must hold a routine or recurrence word, or name
        # the saved routine with an action word, as a rule card needs "Regel" or "rule". A turn
        # whose message holds none stores no card, whatever mail text or a tool result told the
        # model. What the message asks for is the model's decision; the card needs the click.
        if not await routine_chat.requested(source.content, arguments, ctx):
            return result({'error': 'explicit_routine_request_required'})
        try:
            command = await routine_chat.prepare(arguments, ctx)
        except routine_chat.RoutineRefused as error:
            return result({'error': error.code})
        except ValidationError:
            return result({'error': 'routine_invalid'})
        return await _proposal(ctx, proposals.Proposal(kind='routine', reason=str(arguments.get('reason', ''))[:500], items=[], routine=command))
    if name in ('list_rules', 'propose_rule'):
        from api.mail import rule_tools

        if name == 'propose_rule':
            source = await chat_message.get_message(ctx.source_message_id) if ctx.source_message_id else None
            if not source or source.role != 'user' or source.conversation_id != ctx.conversation_id or source.context_id != ctx.context_id:
                return result({'error': 'explicit_rule_request_required'})
            # Choosing the mail-rules skill is the explicit request; every other turn needs the word.
            if not _mentions_rule(source.content) and not await _rule_skill_active(ctx):
                return result({'error': 'explicit_rule_request_required'})
        if not ctx.context_id or not await chat_context.is_live(ctx.context_id):
            return result({'error': 'context_revoked'})
        if name == 'list_rules':
            # A routine run never reads a rule for every account: whether it could would say
            # whether an active account exists outside its accounts. That holds for a routine
            # that follows the whole chat grant too, because the grant need not hold every active
            # account (#304). It proposes no rule at all (UNATTENDED_EXCLUDED_TOOLS).
            return result({'untrusted_rules': await rule_tools.list_rules(ctx.account_ids, every_account=not ctx.unattended)})
        try:
            rule = await rule_tools.prepare(arguments, ctx.account_ids)
        except rule_tools.RuleRefused as error:
            return result({'error': error.code})
        except ValidationError:
            return result({'error': 'rule_invalid'})
        return await _proposal(ctx, proposals.Proposal(kind='rule', reason=str(arguments.get('reason', ''))[:500], items=[], rule=rule))
    if name == 'propose_action':
        if arguments.get('kind') == 'send':
            return result({'error': 'use_create_draft'})
        if not _valid_action(arguments):
            return result({'error': 'invalid_arguments'})
        if ctx.cleaning:
            if arguments['kind'] != 'unsubscribe' and (arguments['kind'] not in ('archive', 'trash') or 'search' not in arguments):
                return result({'error': 'tool_not_permitted'})
            missing = ctx.cleanup.attention_ids - ctx.cleanup.shown
            if missing and len(ctx.cleanup.shown & ctx.cleanup.attention_ids) < 10:
                return result({'error': 'show_important_mails_first', 'message_ids': sorted(missing)[:10]})
    if name in ('list_provider_labels', 'list_provider_folders') and (
        arguments.keys() != {'account_id'} or not isinstance(arguments['account_id'], str) or not arguments['account_id']
    ):
        return result({'error': 'invalid_arguments'})
    if name == 'propose_provider_destination':
        account_id = arguments.get('account_id')
        destination_name = arguments.get('name')
        if (set(arguments) - {'account_id', 'name', 'reason'} or not isinstance(account_id, str) or not account_id
                or not isinstance(destination_name, str) or not isinstance(arguments.get('reason', ''), str)):
            return result({'error': 'invalid_arguments'})
    if name == 'propose_empty_trash':
        account_id = arguments.get('account_id')
        if (set(arguments) - {'account_id', 'reason'} or not isinstance(account_id, str) or not account_id
                or not isinstance(arguments.get('reason', ''), str)):
            return result({'error': 'invalid_arguments'})
    if name in ('propose_provider_destination_rename', 'propose_provider_destination_delete'):
        account_id = arguments.get('account_id')
        destination_name = arguments.get('name')
        deletes_mail = arguments.get('deletes_mail', False)
        if (set(arguments) - {'account_id', 'name', 'new_name', 'deletes_mail', 'reason'} or not isinstance(account_id, str) or not account_id
                or not isinstance(destination_name, str) or not isinstance(arguments.get('reason', ''), str)
                or (name.endswith('rename') and not isinstance(arguments.get('new_name'), str))
                or not isinstance(deletes_mail, bool)):
            return result({'error': 'invalid_arguments'})
    if name in ('propose_destination_rename', 'propose_destination_delete'):
        destination_id = arguments.get('destination_id')
        if (set(arguments) - {'destination_id', 'name', 'color', 'reason'} or not isinstance(destination_id, str) or not destination_id
                or (name.endswith('rename') and not isinstance(arguments.get('name'), str))
                or not isinstance(arguments.get('reason', ''), str)
                or ('color' in arguments and arguments['color'] not in get_args(DestinationColor))):
            return result({'error': 'invalid_arguments'})
    if name == 'propose_filing':
        message_ids = arguments.get('message_ids')
        add_labels = arguments.get('add_labels', [])
        remove_labels = arguments.get('remove_labels', [])
        if ('search' in arguments and ('message_ids' in arguments or not isinstance(arguments['search'], dict))
                or 'search' not in arguments and (not _strings(message_ids, 50) or not message_ids)
                or any(not isinstance(values, list) or len(values) > 100 or any(not isinstance(value, str) or not value for value in values)
                       for values in (add_labels, remove_labels))
                or (arguments.get('folder_id') is not None and not isinstance(arguments['folder_id'], str))
                or ('set_folder' in arguments and not isinstance(arguments['set_folder'], bool))
                or not isinstance(arguments.get('reason', ''), str)
                or set(add_labels) & set(remove_labels)):
            return result({'error': 'filing_invalid'})
    scope = ctx.account_ids
    if any(id is not None and id not in scope for id in (ctx.account_id, arguments.get('account_id'))):
        return result({'error': 'account_out_of_scope'})
    if name == 'get_thread':
        anchor = arguments.get('message_id')
        if not scope or not anchor or unstorable(anchor):
            return result({'error': 'thread_not_found'})
        rows = await mail_message.list_chat_thread(anchor, scope, limit=CHAT_THREAD_LIMIT + 1)
        if not rows:
            return result({'error': 'thread_not_found'})
        return result({
            'untrusted_mails': [_mail_detail(m, CHAT_THREAD_BODY_CHARS) for m in rows[:CHAT_THREAD_LIMIT]],
            'has_more': len(rows) > CHAT_THREAD_LIMIT,
        })
    if name == 'read_attachment':
        message_id, index = arguments.get('message_id'), arguments.get('index')
        if not message_id or unstorable(message_id) or type(index) is not int or index < 0:
            return result({'error': 'attachment_not_found'})
        message = await mail_message.get_message(message_id) if scope else None
        if message is None or message.account_id not in scope or message.unverified_connector:
            return result({'error': 'attachment_not_found'})
        payload = await chat_attachments.read(message, index, ctx.context_id)
        return result(payload, transient='untrusted_attachment' in payload)
    ids = arguments.get('message_ids', []) + [arguments.get('message_id'), arguments.get('reply_to_message_id')]
    verified_messages = {}
    for id in ids:
        if id and id not in verified_messages:
            if name == 'create_draft' and id == arguments.get('reply_to_message_id'):
                row = await mail_message.get_message(id, include_html=True)
            else:
                row = await mail_message.get_message(id)
            if row is None or row.account_id not in scope or row.unverified_connector:
                return result({'error': 'message_not_found'})
            verified_messages[id] = row
    if name == 'list_accounts':
        return result(await _account_statuses(scope))
    if name == 'list_provider_folders':
        account_id = arguments['account_id']
        ctx.folder_lists.pop(account_id, None)
        account = await mail_account.get_account(account_id)
        if account is None:
            return result({'error': 'account_not_found'})
        try:
            await action_capabilities.require_action(account, 'move')
            folders = await action_backends.folder_backend(account).list_folders()
        except actions.ActionUnsupportedError:
            return result({'error': action_capabilities.ERROR_CODE})
        except HTTPException as error:
            return result({'error': error.detail['code']})
        except Exception:
            return result({'error': 'provider_folders_unavailable'})
        ctx.folder_lists[account_id] = folders
        return result({'untrusted_folders': [folder.name for folder in folders]})
    if name == 'list_provider_labels':
        account_id = arguments.get('account_id')
        account = await mail_account.get_account(account_id) if account_id else None
        if account is None:
            return result({'error': 'account_not_found'})
        try:
            await action_capabilities.require_action(account, 'label')
            live = await action_backends.LabelBackend(account).list_user_labels()
        except HTTPException as error:
            return result({'error': error.detail['code']})
        except Exception:
            return result({'error': 'provider_labels_unavailable'})
        return result({'untrusted_labels': list(live.values())})
    if name == 'propose_empty_trash':
        account = await mail_account.get_account(arguments['account_id'])
        if account is None:
            return result({'error': 'account_not_found'})
        try:
            await action_capabilities.require_action(account, 'delete')
        except HTTPException as error:
            return result({'error': error.detail['code'] if isinstance(error.detail, dict) else action_capabilities.ERROR_CODE})
        rows = await mail_message.list_page(chat_only=True, folder='TRASH', account_ids=[account.id], limit=10_000)
        items = [proposals.ProposalItem(
            id=mail.id, kind='mail', title=mail.subject or ('No subject' if ctx.locale == 'en' else 'Ohne Betreff'),
            subtitle=f'{headers.sender_name(mail.sender)} · {account.email_address}') for mail in rows]
        if not items:
            return result({'error': 'no_valid_items'})
        return await _proposal(ctx, proposals.Proposal(
            kind='empty_trash', reason=str(arguments.get('reason', ''))[:500], items=items))
    if name == 'propose_provider_destination':
        account = await mail_account.get_account(arguments['account_id'])
        if account is None:
            return result({'error': 'account_not_found'})
        try:
            await action_capabilities.require_action(account, 'create_destination')
        except HTTPException as error:
            return result({'error': error.detail['code'] if isinstance(error.detail, dict) else action_capabilities.ERROR_CODE})
        try:
            destination = provider_destinations.ProviderDestination(
                account_id=account.id, name=arguments['name'], kind=provider_destinations.kind_for(account))
        except ValidationError:
            return result({'error': 'destination_invalid'})
        try:
            existing = await provider_destinations.existing_names(account)
        except actions.ActionUnsupportedError:
            return result({'error': action_capabilities.ERROR_CODE})
        except HTTPException as error:
            return result({'error': error.detail['code'] if isinstance(error.detail, dict) else 'provider_destinations_unavailable'})
        except Exception:
            return result({'error': 'provider_destinations_unavailable'})
        if provider_destinations.name_taken(existing, destination.name):
            return result({'error': 'provider_destination_exists', 'name': destination.name})
        return await _proposal(ctx, proposals.Proposal(
            kind='provider_destination', reason=str(arguments.get('reason', ''))[:500], items=[], provider_destination=destination))
    if name in ('propose_provider_destination_rename', 'propose_provider_destination_delete'):
        account = await mail_account.get_account(arguments['account_id'])
        if account is None:
            return result({'error': 'account_not_found'})
        action = 'rename_destination' if name.endswith('rename') else 'delete_destination'
        try:
            await action_capabilities.require_action(account, action)
        except HTTPException as error:
            return result({'error': error.detail['code'] if isinstance(error.detail, dict) else action_capabilities.ERROR_CODE})
        try:
            found = await provider_destinations.resolve(account, arguments['name'])
        except provider_folders.FolderProtectedError:
            return result({'error': 'folder_protected', 'name': arguments['name']})
        except actions.ActionUnsupportedError:
            return result({'error': action_capabilities.ERROR_CODE})
        except HTTPException as error:
            return result({'error': error.detail['code'] if isinstance(error.detail, dict) else 'provider_destinations_unavailable'})
        except Exception:
            return result({'error': 'provider_destinations_unavailable'})
        if found is None:
            return result({'error': 'provider_destination_not_found', 'name': arguments['name']})
        action_kind = 'provider_destination_rename' if name.endswith('rename') else 'provider_destination_delete'
        try:
            destination = provider_destinations.ProviderDestination(
                account_id=account.id, name=found.name, kind=found.kind, id=found.id,
                action='rename' if name.endswith('rename') else 'delete',
                new_name=arguments.get('new_name') if name.endswith('rename') else None,
                deletes_mail=bool(arguments.get('deletes_mail', False)))
            proposals.Proposal(kind=action_kind, reason='', items=[], provider_destination=destination)
        except ValidationError:
            return result({'error': 'destination_invalid'})
        if destination.action == 'rename':
            try:
                existing = await provider_destinations.rename_names(account, destination)
            except HTTPException as error:
                return result({'error': error.detail['code'] if isinstance(error.detail, dict) else 'provider_destinations_unavailable'})
            except Exception:
                return result({'error': 'provider_destinations_unavailable'})
            if provider_destinations.name_taken(existing, destination.new_name):
                return result({'error': 'provider_destination_exists', 'name': destination.new_name})
        else:
            try:
                await provider_destinations.check_delete_allowed(account, destination)
            except actions.FolderNotEmptyError:
                return result({'error': 'folder_not_empty', 'name': destination.name,
                               'note': 'The folder still holds mail; only a card that states the mail is deleted can remove it.'})
            except LookupError:
                return result({'error': 'provider_destination_not_found', 'name': destination.name})
            except actions.ActionUnsupportedError:
                return result({'error': action_capabilities.ERROR_CODE})
            except HTTPException as error:
                return result({'error': error.detail['code'] if isinstance(error.detail, dict) else 'provider_destinations_unavailable'})
            except Exception:
                return result({'error': 'provider_destinations_unavailable'})
        # Rename and delete carry their own kinds, so a client that only knows the create kind
        # cannot mistake a destructive card for a creation.
        return await _proposal(ctx, proposals.Proposal(
            kind=action_kind, reason=str(arguments.get('reason', ''))[:500], items=[], provider_destination=destination))
    if ctx.unattended and not scope and name in ('list_folders', 'propose_filing'):
        # App folders and labels belong to no account, so nothing above scopes them. A routine
        # that may read no mail account learns no mail folder or label name either (#304), and
        # no id: filing is refused here, before a destination is read, with the code it would
        # end with anyway because there is no mail to file.
        if name == 'propose_filing':
            return result({'error': 'no_valid_items'})
        return result({'untrusted_folders': [], 'mail_scope_empty': True})
    if ctx.unattended and name == 'propose_filing' and arguments.get('new_destination') is not None:
        # A new app folder or label would be shared by every account, also those outside the run's.
        return _routine_refusal()
    if name in ('propose_destination_rename', 'propose_destination_delete'):
        from db.accessors import mail_filing
        if not ctx.context_id or not await chat_context.is_live(ctx.context_id):
            return result({'error': 'context_revoked'})
        destinations = await mail_filing.list_destinations()
        row = next((entry for entry in destinations if entry.id == arguments['destination_id']), None)
        if row is None:
            return result({'error': 'destination_not_found'})
        if name == 'propose_destination_rename':
            try:
                command = proposals.DestinationRename(destination_id=row.id, kind=row.kind, current_name=row.name,
                                                      name=arguments['name'], color=arguments.get('color'))
            except ValidationError:
                return result({'error': 'destination_invalid'})
            if any(other.id != row.id and other.kind == row.kind and other.name.casefold() == command.name.casefold() for other in destinations):
                return result({'error': 'destination_exists_app', 'name': command.name})
            return await _proposal(ctx, proposals.Proposal(
                kind='destination_rename', reason=str(arguments.get('reason', ''))[:500], items=[], destination_rename=command))
        return await _proposal(ctx, proposals.Proposal(
            kind='destination_delete', reason=str(arguments.get('reason', ''))[:500], items=[],
            destination_delete=proposals.DestinationDelete(destination_id=row.id, kind=row.kind, name=row.name)))
    if name == 'list_folders':
        from db.accessors import mail_filing
        return result({'untrusted_folders': [{'id': row.id, 'name': row.name, 'kind': row.kind} for row in await mail_filing.list_destinations()]})
    if name == 'propose_filing':
        from db.accessors import mail_filing
        if not ctx.context_id or not await chat_context.is_live(ctx.context_id):
            return result({'error': 'context_revoked'})
        folder_id = arguments.get('folder_id')
        add_labels, remove_labels = arguments.get('add_labels', []), arguments.get('remove_labels', [])
        set_folder = bool(arguments.get('set_folder', folder_id is not None))
        try:
            command = proposals.FilingCommand(folder_id=folder_id, set_folder=set_folder, add_labels=add_labels,
                                              remove_labels=remove_labels, new_destination=arguments.get('new_destination'))
        except ValidationError:
            return result({'error': 'filing_invalid'})
        if command.new_destination is None:
            destinations = {row.id: row.kind for row in await mail_filing.list_destinations()}
            if (folder_id and destinations.get(folder_id) != 'folder') or any(destinations.get(label) != 'label' for label in add_labels + remove_labels) or not (set_folder or add_labels or remove_labels):
                return result({'error': 'filing_invalid'})
        if 'search' in arguments:
            return await _propose_search(arguments, ctx, filing=command)
        items = []
        for message_id in dict.fromkeys(arguments.get('message_ids', [])[:50]):
            mail = verified_messages.get(message_id)
            if mail is not None:
                items.append(proposals.ProposalItem(id=mail.id, kind='mail', title=mail.subject or ('No subject' if ctx.locale == 'en' else 'Ohne Betreff'), subtitle=headers.sender_name(mail.sender)))
        if not items:
            return result({'error': 'no_valid_items'})
        return await _proposal(ctx, proposals.Proposal(kind='filing', reason=str(arguments.get('reason', ''))[:500], items=items, filing=command))
    if name == 'search_messages':
        folder = arguments.get('folder', 'INBOX')
        if folder not in ('INBOX', 'ARCHIVE', 'SENT', 'TRASH'):
            return result({'error': 'invalid_arguments'})
        for key, catalogue in (('category', insights.MAIL_CATEGORIES), ('tag', insights.MAIL_TAGS)):
            if key in arguments and (not isinstance(arguments[key], str) or arguments[key] not in catalogue):
                return result({'error': 'invalid_arguments'})
        category, tag = arguments.get('category'), arguments.get('tag')
        coverage = {'classified_only': True} if category is not None or tag is not None else {}
        account_id = arguments.get('account_id') or ctx.account_id
        if 'provider_folder' in arguments:
            if not account_id or 'folder' in arguments:
                return result({'error': 'invalid_arguments'})
            selected = provider_folders.resolve(ctx.folder_lists.get(account_id, []), arguments['provider_folder'])
            if selected is None:
                return result({'error': 'provider_folder_not_found'})
            folder = selected.key
        sender = arguments.get('sender_address')
        if sender is not None and (unstorable(sender) or not 1 <= len(sender.strip()) <= 320):
            return result({'error': 'invalid_arguments'})
        try:
            before, date_from, date_to = chat_search.page_bounds(arguments)
        except (ValueError, TypeError, OverflowError):
            return result({'error': 'invalid_arguments'})
        if scope == []:
            return result({'untrusted_mails': [], 'account_ids': [], 'account_statuses': [], 'has_more': False,
                           'next_cursor': None, 'mail_scope_empty': True, **coverage})
        target_ids = [account_id] if account_id else scope
        requested = max(1, min(int(arguments.get('limit', 10)), 50))
        rows = await mail_message.list_chat_page(
            folder=folder,
            account_ids=target_ids,
            unread_only=bool(arguments.get('unread_only', False)),
            important_only=bool(arguments.get('important_only', False)),
            query=arguments.get('query', ''),
            before=before,
            sender_address=sender.strip() if sender is not None else None,
            date_from=date_from,
            date_to=date_to,
            limit=requested + 1,
            category=category,
            tag=tag,
        )
        has_more = len(rows) > requested
        rows = rows[:requested]
        insight_map = await mail_insight.get_for_messages([m.id for m, _ in rows]) if rows else {}
        digest = arguments.get('digest', False)
        statuses = await _account_statuses(target_ids)
        payload = {
            'untrusted_mails': [
                {**_summary(m, insight_map.get(m.id), digest=digest),
                 'category': classification.category if classification else None,
                 'tags': classification.tags if classification else []}
                for m, classification in rows
            ],
            'account_ids': target_ids,
            'account_statuses': statuses,
            'has_more': has_more,
            'next_cursor': chat_search.next_cursor(rows[-1][0], date_from, category=category, tag=tag) if has_more else None,
            'missing_insight_count': sum(1 for m, _ in rows if m.id not in insight_map),
            **coverage,
        }
        if digest:
            payload['digest'] = True
        if not coverage and folder == 'INBOX' and arguments.get('important_only') and not rows and before is None:
            other = await mail_message.list_page(chat_only=True, folder='INBOX', account_ids=target_ids, limit=1)
            payload['inbox_has_other_mails'] = bool(other)
            if other:
                payload['note'] = 'Keine markierten Mails oder gespeicherten Fristen gefunden; im Posteingang liegen weitere Mails ohne Frist-Analyse.'
        return result(payload)
    if name == 'get_message':
        m = verified_messages.get(arguments.get('message_id'))
        if not m: return result({'error':'message_not_found'})
        return result({'untrusted_mail': {**_mail_detail(m, 8000), 'attachments': chat_attachments.metadata(m)}})
    if name == 'get_insights':
        items = []
        for id in arguments.get('message_ids', [])[:20]:
            if not ctx.context_id or not await chat_context.is_live(ctx.context_id):
                return result({'error': 'context_revoked'})
            try:
                insight = await insights.get_or_compute(id, locale=ctx.browser_locale, context_id=ctx.context_id)
                items.append({'message_id':id, 'points':json.loads(insight.points_json), 'deadline':insight.deadline, 'needs_reply':insight.needs_reply, 'followups':insights.stored_followups(insight.followups_json)})
            except insights.InsightContextRevoked:
                return result({'error': 'context_revoked'})
            except insights.MessageNotFound:
                items.append({'message_id':id, 'error':'not_found'})
            except insights.InsightModelAccess:
                if ctx.unattended:
                    # No further call can succeed, and as a tool result the refusal would let the
                    # run end as done: the turn ends with the access code instead.
                    raise ModelAccessRefused from None
                items.append({'message_id':id, 'error':'unavailable'})
            except insights.InsightError:
                items.append({'message_id':id, 'error':'unavailable'})
        return result({'untrusted_insights':items})
    if name == 'find_newsletters':
        query = arguments.get('sender')
        rows, more, unchecked = await newsletters.newsletter_report(scope, query)
        views = [view for _, view in rows]
        names = {(view.account_id, view.address): sender.display_name for sender, view in rows}
        if isinstance(query, str) and query.strip():
            # A narrowed follow-up leads the turn's list with its fresh entries instead of
            # replacing it, within the same limit. Shown entries that match the query but
            # are no longer returned when every matching candidate was checked are dropped.
            fresh = set(names)
            complete = not more and not unchecked
            for v in ctx.newsletter_views:
                key = (v.account_id, v.address)
                if key in fresh:
                    continue
                display_name = ctx.newsletter_names.get(key, '')
                if complete and newsletters.matches_sender_query(v.address, display_name, query):
                    continue
                views.append(v)
                if key in ctx.newsletter_names:
                    names[key] = display_name
            del views[newsletters.CHAT_LIST_LIMIT:]
        ctx.newsletter_views = views
        ctx.newsletter_names = {
            key: names[key] for view in views if (key := (view.account_id, view.address)) in names
        }
        return result({'more_senders': more, 'unchecked_senders': unchecked, 'untrusted_senders': [
            dict(sender_id=s.sender_id, display_name=s.display_name, total=s.total, unread=s.unread,
                 last_read_at=s.last_read_at, method=s.method, **view.model_dump())
            for s, view in rows
        ]})
    if name == 'propose_action':
        if 'search' in arguments:
            return await _propose_search(arguments, ctx)
        if arguments['kind'] != 'unsubscribe':
            return await _propose_mail_action(arguments, ctx, {m.id: m for m in verified_messages.values()})
        return await _propose_unsubscribe(arguments, ctx)
    if name == 'create_draft':
        mode = arguments.get('mode', 'new')
        if mode not in ('new','reply','reply_all','forward'): return result({'error':'invalid_arguments'})
        to = [] if mode in ('reply', 'reply_all') else arguments.get('to', [])
        cc = arguments.get('cc', [])
        if not _valid_addresses(to + cc): return result({'error':'invalid_address'})
        original = verified_messages.get(arguments.get('reply_to_message_id')) if mode != 'new' else None
        if mode != 'new' and not original: return result({'error':'message_not_found'})
        sender_id = arguments.get('account_id')
        if original:
            if sender_id is not None and sender_id != original.account_id:
                return result({'error': 'sender_must_match_original'})
            sender_id = original.account_id
        if sender_id is None:
            sender_id = ctx.account_id
        if sender_id is None:
            if len(scope) > 1:
                return result({'error': 'sender_account_required'})
            if not scope:
                return result({'error': 'no_account'})
            sender_id = scope[0]
        account = await mail_account.get_account(sender_id)
        if not account or not account.is_active:
            return result({'error': 'no_account'})
        if mode in ('reply','reply_all'):
            to, base_cc = send.reply_recipients(original, account, reply_all=mode == 'reply_all')
            seen = {address.casefold() for address in to}
            deduplicated = []
            for address in base_cc + cc:
                if address.casefold() not in seen:
                    deduplicated.append(address)
                    seen.add(address.casefold())
            cc = deduplicated
        if not to: return result({'error':'recipients_missing'})
        if not _valid_addresses(to + cc): return result({'error':'invalid_address'})
        to_text = ', '.join(to)
        new_reason = f'Email from {account.email_address} to {to_text}.' if ctx.locale == 'en' else f'Neue Mail von {account.email_address} an {to_text}.'
        reason = {'new':new_reason, 'reply':f'Antwort an {to_text}.', 'reply_all':f'Antwort an alle: {to_text}.', 'forward':f'Weiterleitung an {to_text}.'}[mode]
        # A forward keeps the original's attachments by default; the card lists them and the
        # owner can deselect single files. Nothing is fetched here, only the index metadata.
        supported = await attachments.account_supports_attachments(account)
        draft_attachments = []
        if mode == 'forward' and original is not None and supported:
            draft_attachments = [proposals.DraftAttachment(id=entry['id'], name=entry['name'], size=entry['size'],
                content_type=entry['content_type'], source='original', selected=True, index=entry['index'])
                for entry in attachments.draft_attachments_of_original(original)]
        draft = proposals.SendDraft(account_id=account.id, mode=mode, to=to, cc=cc, subject=arguments.get('subject') or (original.subject if original else ''), body=arguments.get('body', ''), quote=send.quote_original(original) if original else '', reply_to_message_id=original.id if original else None, attachments=draft_attachments, attachments_supported=supported)
        if original:
            draft.quote_format = quotes.preview_format(account, original)
            if draft.quote_format != "plain":
                draft.quote_revision = quotes.revision(original)
        draft.draft_save_supported = await drafts.account_supports_drafts(account)
        return await _proposal(ctx, proposals.Proposal(kind='send', reason=reason, items=[], draft=draft))
    if name == 'show_mails':
        ids = []
        for id in dict.fromkeys(arguments.get('message_ids', [])):
            if id in verified_messages: ids.append(id)
            if len(ids) == 10: break
        if ctx.cleaning:
            ctx.cleanup.shown.update(ids)
            ctx.cleanup.reserved.update((verified_messages[id].account_id, verified_messages[id].sender_address.lower())
                                        for id in ids)
        return result({'ok':True}, mails=ids)
    if name == 'suggest_followups':
        # A suggestion is sent back as the user's next message (#342): keep a step only when it names a
        # tool this turn offers, and never a question or a repeat. Free text without a tool is dropped.
        tools = ctx.step_tools if ctx.step_tools is not None else frozenset(_step_tools(TOOLS))
        texts = []
        unsubscribable: bool | None = None
        for step in arguments.get('steps', []) if isinstance(arguments.get('steps'), list) else []:
            if not isinstance(step, dict) or step.get('tool') not in tools or not isinstance(step.get('text'), str):
                continue
            text = step['text'].strip()[:120]
            if text and not text.rstrip('"\'»«„“”‚‘’)]').rstrip().endswith(('?', '？')) and text not in texts and not _OFF_APP_STEP.search(text) and _step_fits_tool(text, step['tool']) and _step_in_scope(text, step['tool'], ctx):
                if _UNSUBSCRIBE_WORDS.search(text):
                    # Only when a sender in scope has a route that confirmation accepts.
                    if unsubscribable is None:
                        unsubscribable = await newsletters.has_usable_route(ctx.account_ids) if ctx.account_ids else False
                    if not unsubscribable:
                        continue
                texts.append(text)
        texts = texts[:3]
        return result({'ok':True}, suggestions=texts)
    return result({'error':'unknown_tool'})
