"""Persist proposals and execute them only after an explicit, atomic confirmation.

The confirmation is the owner's click on the card or, for a kind the owner approved once
(:func:`confirm_by_standing_approval`), the same :func:`confirm` call made right after the card was
stored. There is no other way to execute a proposal.
"""

import asyncio
import json
import logging
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime
from itertools import batched
from typing import Annotated, Any, Awaitable, Callable, Coroutine, Literal, Sequence

from db.accessors import calendar_proposal_queue
from db.accessors import chat_approval as approval_access
from db.accessors import chat_settings, mail_unsubscribe_attempt as attempts
from db.accessors import chat_message as message_access
from db.accessors import chat_context as context_access
from db.accessors import mail_account as account_access
from db.accessors import mail_draft_attachment as draft_attachment_access
from db.accessors import mail_message as mail_access
from db.models.mail_account import ProviderActionPermissionMissing, ProviderActionUnsupported
from db.models.chat_message import ChatMessage
from db.models.mail_folder import DestinationColor, MailFolder
from db.models.mail_message import PROVIDER_FOLDER, folder_key_within_limit
from db.engine import get_session_maker
from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator
from pydantic.json_schema import SkipJsonSchema
from sqlalchemy.exc import IntegrityError

from api.mail import action_capabilities, queued_proposals
from api.mail.provider_folders import FolderProtectedError, ProviderFolder, resolve as resolve_folder
from api.mail import provider_destinations
from api.mail.actions import DestinationExistsError
from api.mail.seed_ids import is_seed_account
from api.mail import attachments as attachments_module
from api.mail import drafts
from api.mail.rule_schemas import NewFilingDestination, RuleCommand, RuleIn
from api.mail import action_backends, actions, connectors, connector_write_results as write_result, gmail_requests, netguard, newsletters, providers, quotes, send, service, transport
from api.errors import refuse
from api.tasks import google_chat, google_connection, google_provider, google_write
from api.tasks import patch as task_patch
from api.tasks import proposals as task_proposals
from api.tasks import state as task_state
from api.preferences import candidates as preference_candidates
from api.calendar.proposals import CalendarCommand
from api.calendar import writes as calendar_writes
from api.routines.command import RoutineCommand
from api.skills.types import SKILL_CREATOR_SLUG, SkillDraft, SkillEdit

# All settlement paths, including interrupted claims, use the same typed validation.
calendar_proposal_queue.validate_command = queued_proposals.eligible

logger = logging.getLogger(__name__)
ProposalKind = Literal["send", "archive", "trash", "mark_read", "spam", "mark_unread", "restore", "move", "label",
                       "unsubscribe", "task", "google_task", "preference", "calendar", "filing", "rule", "routine", "skill", "flag", "unflag",
                       "provider_destination", "provider_destination_rename", "provider_destination_delete",
                       "destination_rename", "destination_delete", "delete", "empty_trash"]

# One kind per provider destination action: a client that only knows "provider_destination" (create)
# must not render a destructive card as a creation, so rename and delete carry their own kinds.
PROVIDER_DESTINATION_ACTIONS = {"provider_destination": "create", "provider_destination_rename": "rename",
                                "provider_destination_delete": "delete"}

MAIL_ACTION_FOLDERS = {
    "archive": ("INBOX",), "trash": ("INBOX",), "mark_read": ("INBOX",),
    "spam": actions.FOLDER_ACTION_SOURCES["spam"], "restore": actions.FOLDER_ACTION_SOURCES["restore"],
    "mark_unread": ("INBOX", "ARCHIVE", "TRASH"), "label": ("INBOX", "ARCHIVE", "TRASH"), "move": ("INBOX",),
    "flag": ("INBOX", "ARCHIVE", "TRASH"), "unflag": ("INBOX", "ARCHIVE", "TRASH"),
}
# Permanent deletion of trash mail: its own kinds, so an older client that does not know them cannot
# confirm the card. Irreversible and never covered by a standing approval.
TRASH_DELETE_KINDS = frozenset({"delete", "empty_trash"})
# The kinds propose_action accepts (unsubscribe is handled separately).
PROPOSE_ACTION_KINDS = frozenset(MAIL_ACTION_FOLDERS) | {"delete"}
SEARCH_PROPOSAL_KINDS = frozenset(MAIL_ACTION_FOLDERS) | {"filing"}
SEARCH_SAMPLE_SIZE = 5
SEARCH_BATCH_SIZE = 50
FILING_BATCH_SIZE = 10

ApprovableKind = Literal["archive", "trash", "mark_read", "mark_unread", "restore", "move", "label", "spam", "flag", "unflag",
                         "filing", "task", "google_task", "calendar"]
# The kinds a standing approval may cover: the mail actions with undo, filing, and task, Google
# Tasks and calendar changes. Never send, unsubscribe, permanent deletion, rule, preference or skill.
APPROVABLE_KINDS: frozenset[str] = frozenset(MAIL_ACTION_FOLDERS) | {"filing", "task", "google_task", "calendar"}


def acts_in_folder(kind: str, folder: str) -> bool:
    """Flags stay with the message, so named provider folders allow them too."""
    if kind in TRASH_DELETE_KINDS:
        # Permanent deletion acts only on mail already in the trash.
        return folder == "TRASH"
    return folder in MAIL_ACTION_FOLDERS[kind] or (kind in actions.FLAG_ACTIONS and folder.startswith(PROVIDER_FOLDER))


class ProposalItem(BaseModel):
    id: str
    kind: Literal["mail", "sender"]
    title: str
    subtitle: str
    count: int | None = None
    unread: int | None = None
    last_read_at: datetime | None = None
    method: str | None = None
    target: str | None = None
    # For an unsubscribe item: the message whose verified original supplied the one-click route.
    # Confirmation re-checks exactly this message and rejects a changed selection.
    message_id: str | None = None
    selected: bool = True
    source_folder: str | None = None


class DraftAttachment(BaseModel):
    """One file on a send card: an original of the forwarded mail or a browser upload.

    ``source="original"`` entries are only metadata; their content is fetched from the provider
    of the original mail when the card is confirmed. ``source="uploaded"`` entries reference a
    ``mail_draft_attachment`` row that lives until the card is confirmed or cancelled.
    """

    id: str
    name: str
    size: int = 0
    content_type: str = ""
    source: Literal["original", "uploaded"]
    selected: bool = True
    upload_id: str | None = None
    # MIME part order for immutable IMAP messages and legacy cards without provider IDs.
    index: int | None = None


class SendDraft(BaseModel):
    account_id: str
    mode: Literal["new", "reply", "reply_all", "forward"]
    to: list[str]
    cc: list[str]
    subject: str
    body: str
    quote: str
    # Legacy cards confirmed only the stored plain quote.
    quote_format: quotes.QuoteFormat = "plain"
    quote_revision: str | None = None
    reply_to_message_id: str | None
    attachments: list[DraftAttachment] = Field(default_factory=list)
    # False when the account's transport cannot send attachments; the card says so.
    attachments_supported: bool = True
    # True only when the account can store drafts at the provider; without it the card offers no
    # saving. Cards from before this field never offer it.
    draft_save_supported: bool = False


class FilingCommand(BaseModel):
    folder_id: str | None = None
    set_folder: bool = True
    add_labels: list[str] = Field(default_factory=list, max_length=100)
    remove_labels: list[str] = Field(default_factory=list, max_length=100)
    new_destination: NewFilingDestination | None = None

    @model_validator(mode="after")
    def validate_destination(self):
        if self.new_destination is not None and (self.folder_id is not None or self.set_folder or self.add_labels or self.remove_labels):
            raise ValueError("A new destination cannot be combined with other filing changes")
        return self


class ProviderLabelChange(BaseModel):
    """IDs and display names from one account's live Gmail label list."""
    add: dict[str, str] = Field(default_factory=dict)
    remove: dict[str, str] = Field(default_factory=dict)

    @model_validator(mode="after")
    def validate_change(self):
        if not (self.add or self.remove) or self.add.keys() & self.remove.keys():
            raise ValueError("provider labels require a nonempty change without overlapping IDs")
        return self


class DestinationRename(BaseModel):
    """Rename one app folder or label; assignments and rules reference it by ID and are kept."""
    model_config = ConfigDict(extra="forbid")

    destination_id: str = Field(min_length=1, max_length=100)
    # Snapshot of the row at proposal time, so the card can name it even after it changed.
    kind: Literal["folder", "label"]
    current_name: str = Field(min_length=1, max_length=120)
    # The new name.
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]
    color: DestinationColor | None = None


class DestinationDelete(BaseModel):
    """Delete one app folder or label; its mail becomes unassigned and referencing rules are disabled."""
    model_config = ConfigDict(extra="forbid")

    destination_id: str = Field(min_length=1, max_length=100)
    # Snapshot of the row at proposal time, so the card can name it even after it is gone.
    kind: Literal["folder", "label"]
    name: str = Field(min_length=1, max_length=120)


class ItemProblem(BaseModel):
    id: str
    code: str
    outcome: Literal["reconciled", "partial", "unconfirmed"] | None = Field(default=None, exclude_if=lambda value: value is None)


class ManualStep(BaseModel):
    attempt_id: str | None = None
    id: str
    link: str | None


class ProposalSearch(BaseModel):
    """The resolved search and its preview, stored on the card."""

    query: str = Field(max_length=500)
    sender_address: str | None = Field(default=None, min_length=1, max_length=320)
    sender_counts: dict[str, Annotated[int, Field(gt=0)]] | None = Field(default=None, min_length=1, max_length=50)
    overview_total: int | None = Field(default=None, gt=0)
    unread_only: bool = False
    folder: str
    provider_folder: str | None = None
    accounts: dict[str, str] = Field(min_length=1)
    match_count: int = Field(ge=0)
    # How the preview matched the query (mail_access.SEARCH_MATCHER then). A card stored before the
    # field existed was previewed with matcher 1. Confirmation runs only while this is still the
    # current matcher (_confirm_search): any other card would act on mail its preview never
    # counted. Stored on the card and of no use to a client, so it stays out of the API schema.
    matcher: SkipJsonSchema[int] = Field(default=1, ge=1)

    def filters(self, kind: str) -> mail_access.ProposalSearchFilters:
        return mail_access.ProposalSearchFilters(
            account_ids=[account_id for account_id in self.accounts if not is_seed_account(account_id)],
            folder=self.folder,
            query=self.query,
            sender_address=self.sender_address,
            sender_addresses=tuple(self.sender_counts) if self.sender_counts is not None else None,
            include_retired=kind == "filing",
            is_read=False if self.unread_only else {"mark_read": False, "mark_unread": True}.get(kind),
            is_flagged={"flag": False, "unflag": True}.get(kind) if self.folder == "INBOX" else None,
        )


class ItemProgress(BaseModel):
    """For listed items, processed counts the selection in card order."""

    total: int
    processed: int = 0
    current_id: str | None = Field(default=None, exclude_if=lambda value: value is None)


class SearchProgress(ItemProgress):
    skipped: int = 0


class ProposalResult(BaseModel):
    done: int = 0
    failed: list[ItemProblem] = Field(default_factory=list)
    manual: list[ManualStep] = Field(default_factory=list)
    undo_action_ids: list[str] = Field(default_factory=list)
    task_series_id: str | None = None
    preference_outcome: Literal['saved', 'unchanged', 'kept'] | None = None
    preferences_enabled: bool | None = None
    google_task: google_write.TaskWriteOut | None = None
    calendar_write_id: str | None = None
    calendar_status: str | None = None
    rule_id: str | None = None
    routine_id: str | None = None
    skill_id: str | None = None
    # A send card settled by "save as draft": the draft is in the provider's drafts folder, unsent.
    draft_saved: bool = False
    # A deleted app destination: how many mail assignments became unassigned and which rules were disabled.
    unassigned: int = 0
    disabled_rules: list[str] = Field(default_factory=list)
    search_progress: SearchProgress | None = None
    item_progress: ItemProgress | None = None

    @property
    def progress(self) -> ItemProgress:
        progress = self.item_progress or self.search_progress
        assert progress is not None
        return progress


class UnsubscribePage(BaseModel):
    offset: int = Field(ge=0)
    total: int = Field(gt=0)
    unchecked: int = Field(ge=0)
    unread_only: bool = False


class Proposal(BaseModel):
    kind: ProposalKind
    reason: str
    items: list[ProposalItem]
    search: ProposalSearch | None = None
    unsubscribe_page: UnsubscribePage | None = None
    draft: SendDraft | None = None
    google_task: google_chat.GoogleTaskProposal | None = None
    task: task_proposals.TaskProposal | None = None
    preference: preference_candidates.PreferenceReference | None = None
    calendar: CalendarCommand | None = None
    filing: FilingCommand | None = None
    rule: RuleCommand | None = None
    routine: RoutineCommand | None = None
    skill: SkillDraft | None = None
    provider_changes: dict[str, ProviderLabelChange] = Field(default_factory=dict)
    provider_folders: dict[str, ProviderFolder] = Field(default_factory=dict)
    provider_destination: provider_destinations.ProviderDestination | None = None
    destination_rename: DestinationRename | None = None
    destination_delete: DestinationDelete | None = None
    excluded_accounts: list[str] = Field(default_factory=list)
    irreversible: bool = False
    # True once a standing approval confirmed the card instead of the owner's click.
    standing_approval: bool = False
    result: ProposalResult | None = None

    @model_validator(mode="after")
    def validate_kind(self):
        if self.unsubscribe_page and (
            self.kind != "unsubscribe" or not self.items
            or self.unsubscribe_page.offset + len(self.items) > self.unsubscribe_page.total
        ):
            raise ValueError("invalid unsubscribe page")
        if self.search is not None and (
            self.kind not in SEARCH_PROPOSAL_KINDS or not self.search.match_count or len(self.items) > SEARCH_SAMPLE_SIZE
            or any(is_seed_account(account_id) for account_id in self.search.accounts)
            or ((self.search.sender_counts is not None or self.search.unread_only)
                and (self.kind not in ("archive", "trash") or self.search.folder != "INBOX"))
            or (self.search.sender_counts is not None and (
                self.search.sender_address is not None or sum(self.search.sender_counts.values()) != self.search.match_count
            ))
            or (self.kind in action_capabilities.DESTINATION_ACTIONS
                and self.search.accounts.keys() != self.provider_changes.keys() | self.provider_folders.keys())
        ):
            raise ValueError("invalid action or scope for a search proposal")
        if self.provider_folders and (self.kind != "move" or self.provider_folders.keys() & self.provider_changes.keys()):
            raise ValueError("provider folders require a move and one destination per account")
        if (self.kind in action_capabilities.DESTINATION_ACTIONS) != bool(self.provider_changes or self.provider_folders):
            raise ValueError("provider destination actions require account-specific destinations")
        if self.kind == "move" and any(len(change.add) != 1 or change.remove for change in self.provider_changes.values()):
            raise ValueError("a provider move requires one destination label per account")
        if (self.kind == "filing") != (self.filing is not None):
            raise ValueError("filing requires one typed command")
        if (self.kind == "rule") != (self.rule is not None):
            raise ValueError("rule requires one typed command")
        if self.kind in {"filing", "rule"} and (self.draft or self.task or self.preference or self.calendar):
            raise ValueError("filing and rule commands cannot contain other actions")
        if self.kind == "rule" and self.items:
            raise ValueError("rule commands do not select mail items")
        if (self.kind == "routine") != (self.routine is not None):
            raise ValueError("routine requires one typed command")
        if self.kind == "routine" and (self.items or self.draft or self.task or self.preference or self.calendar
                                       or self.filing or self.rule or self.skill or self.google_task or self.search):
            raise ValueError("routine commands cannot contain other actions")
        if (self.kind == "skill") != (self.skill is not None):
            raise ValueError("skill requires one typed draft")
        if self.kind == "skill" and (self.items or self.draft or self.task or self.preference or self.calendar or self.filing or self.rule):
            raise ValueError("skill drafts cannot contain other actions")
        if (self.kind in PROVIDER_DESTINATION_ACTIONS) != (self.provider_destination is not None):
            raise ValueError("provider destination kinds require exactly one typed destination")
        if self.kind in PROVIDER_DESTINATION_ACTIONS and (
            self.provider_destination.action != PROVIDER_DESTINATION_ACTIONS[self.kind]
            or self.items or self.draft or self.task or self.preference or self.calendar or self.filing or self.rule
            or self.skill or self.google_task or self.provider_changes or self.provider_folders
            or self.destination_rename or self.destination_delete
        ):
            raise ValueError("a provider destination kind takes exactly its own action and nothing else")
        if (self.kind == "destination_rename") != (self.destination_rename is not None):
            raise ValueError("destination_rename requires exactly one typed command")
        if (self.kind == "destination_delete") != (self.destination_delete is not None):
            raise ValueError("destination_delete requires exactly one typed command")
        for command in (self.destination_rename, self.destination_delete):
            if command is not None and (
                self.items or self.draft or self.task or self.preference or self.calendar or self.filing or self.rule
                or self.skill or self.google_task or self.provider_changes or self.provider_folders or self.provider_destination
            ):
                raise ValueError("a destination command cannot contain other actions")
        if self.kind in {"destination_rename", "destination_delete"} and self.items:
            raise ValueError("destination commands do not select mail items")
        self.irreversible = self.kind in {"send", "unsubscribe"} or self.kind in TRASH_DELETE_KINDS \
            or (self.calendar is not None and self.calendar.action == "delete") \
            or self.kind == "destination_delete" \
            or (self.provider_destination is not None and self.provider_destination.action == "delete" and self.provider_destination.deletes_mail)
        if self.rule and self.rule.action == "delete":
            self.irreversible = True
        if self.routine and self.routine.action == "delete":
            self.irreversible = True
        if (self.kind == "google_task") != (self.google_task is not None):
            raise ValueError("google_task requires one typed command")
        if self.google_task:
            if self.items or self.draft or self.task or self.preference or self.calendar or self.filing or self.rule or self.skill:
                raise ValueError("google_task cannot contain other actions")
            self.irreversible = self.google_task.change.action == "delete"
        if (self.kind == "calendar") != (self.calendar is not None):
            raise ValueError("calendar requires one typed command")
        if self.kind == "calendar" and (self.items or self.draft or self.task or self.preference):
            raise ValueError("calendar cannot contain other actions")
        if self.kind == "send" and self.draft is None:
            raise ValueError("send requires a draft")
        if (self.kind == 'task') != (self.task is not None):
            raise ValueError('task requires exactly one typed command')
        if self.kind == 'task' and (self.items or self.draft):
            raise ValueError('task commands do not select mail items')
        if (self.kind == 'preference') != (self.preference is not None):
            raise ValueError('preference requires a candidate reference')
        if self.kind == 'preference' and (self.items or self.draft or self.task):
            raise ValueError('preference cannot contain mail or task actions')
        expected = "sender" if self.kind == "unsubscribe" else "mail"
        if self.kind != "send" and any(item.kind != expected for item in self.items):
            raise ValueError("item kind does not match proposal")
        return self


class ProposalNotFoundError(Exception):
    pass


class ProposalStateError(Exception):
    pass


class ProposalContextRevokedError(Exception):
    pass


class ProposalSelectionError(Exception):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


class StandingApprovalRefused(Exception):
    """The card's kind or content may never be confirmed by a standing approval."""


def standing_approval_allowed(proposal: Proposal) -> bool:
    """Whether a standing approval may ever confirm this card.

    Only an approvable kind, and never a deletion that cannot be undone (permanent deletion of
    trash mail, a calendar or Google Tasks ``delete``), whatever is stored as approved.
    """
    return proposal.kind in APPROVABLE_KINDS and not proposal.irreversible and proposal.search is None


# The only kinds the turn of a routine run may store as a card (#304). Nobody is present in that
# turn and the scopes stored on its routine are a ceiling, so a card is allowed only if confirming
# it changes nothing outside the accounts, calendars and tasks the run reads: mail of its accounts
# (the mail actions, permanent deletion, sending, unsubscribing, filing), a folder or label at the
# provider of one of its accounts, a task in its task scope and an appointment in its calendars.
# Every other kind is refused, because its effect reaches the whole installation: app folders and
# labels are shared by every account (destination_rename, destination_delete), a rule keeps acting
# on later mail and may create a shared destination, a preference or a skill changes later turns,
# and Google Tasks needs the bound owner. A new kind is refused until it is added here.
ROUTINE_PROPOSAL_KINDS: frozenset[str] = frozenset({
    "archive", "trash", "mark_read", "mark_unread", "spam", "restore", "move", "label", "flag", "unflag",
    "delete", "empty_trash", "send", "unsubscribe", "filing", "task", "calendar",
    "provider_destination", "provider_destination_rename", "provider_destination_delete",
})


def routine_may_propose(proposal: Proposal) -> bool:
    """Whether the turn of a routine run may store this card: a kind from
    :data:`ROUTINE_PROPOSAL_KINDS`, and no filing that would create an app folder or label, which
    every account shares."""
    return proposal.kind in ROUTINE_PROPOSAL_KINDS and (proposal.filing is None or proposal.filing.new_destination is None)


def _claim_options(kind: str, standing: bool) -> dict[str, str]:
    """Extra claim arguments of a confirmation made without a click: the claim rechecks the approval."""
    return {"standing_kind": kind} if standing else {}


def proposal_view(message: ChatMessage) -> Proposal | None:
    if message.role == "proposal":
        stored = message_access.proposal_payload(message)
        rule = stored.get("rule")
        if isinstance(rule, dict) and "label_id" in rule and "label_ids" not in rule:
            label_id = rule.pop("label_id")
            rule["label_ids"] = [label_id] if label_id else []
        return Proposal.model_validate(stored)
    if message.role == "draft":
        old = json.loads(message.draft_json)
        return Proposal(kind="send", reason="", items=[], draft=SendDraft(
            account_id=old["account_id"], mode="new", to=old["to"], cc=[],
            subject=old["subject"], body=old["body"], quote="", reply_to_message_id=None,
        ))
    return None


async def create_proposal(conversation_id: str, proposal: Proposal, *, context_id: str | None = None,
                          extras_json: str = "", followups: tuple[Proposal, ...] = ()) -> ChatMessage:
    fields = dict(conversation_id=conversation_id, role="proposal", content=proposal.reason,
        proposal_json=proposal.model_dump_json(context={"storage": True}), proposal_status="pending",
        context_id=context_id, extras_json=extras_json)
    for attempt in range(2):
        try:
            if proposal.calendar is not None:
                return await message_access.replace_with_calendar_proposal(
                    ChatMessage(**fields), proposal.calendar.source_id, proposal.calendar.connection_ref)
            if followups:
                return await message_access.replace_with_proposal(ChatMessage(**fields), followups=tuple(
                    ChatMessage(conversation_id=conversation_id, role="proposal", content=page.reason,
                                context_id=context_id, proposal_json=page.model_dump_json(context={"storage": True}))
                    for page in followups))
            return await message_access.replace_with_proposal(ChatMessage(**fields))
        except IntegrityError:
            if attempt:
                raise
    raise AssertionError("unreachable")


async def _get_proposal(proposal_id: str) -> ChatMessage:
    message = await message_access.get_message(proposal_id)
    if message is None or message.role != "proposal":
        raise ProposalNotFoundError
    if message.proposal_status in message_access.UNPUBLISHED:
        raise ProposalStateError
    return message


class UploadRefused(Exception):
    """A browser upload was refused before anything was stored."""

    def __init__(self, status: int, code: str, message: str):
        self.status = status
        self.code = code
        self.message = message
        super().__init__(code)


async def add_uploads(proposal_id: str, files: Sequence[tuple[str, str, bytes]]) -> ChatMessage:
    """Store browser files on a pending send card atomically.

    ``files`` are ``(name, content_type, content)`` triples the caller already read. The limit
    checks, the upload inserts and the card update run in one transaction on the locked card row, so
    a refusal leaves no row, a concurrent confirm keeps its stored card, and two uploads cannot
    both pass the same cumulative limit.
    """
    max_bytes, max_count, max_total = attachments_module.limits()
    async with get_session_maker()() as session:
        async with session.begin():
            card = await message_access.pending_send_card_in_session(session, proposal_id)
            if card is None:
                raise ProposalStateError
            proposal = proposal_view(card)
            if proposal is None or proposal.kind != "send" or proposal.draft is None:
                raise ProposalStateError
            draft = proposal.draft
            if not draft.attachments_supported:
                raise UploadRefused(409, "attachment_unsupported", "Für dieses Konto sind keine Anhänge verfügbar.")
            existing = [attachment for attachment in draft.attachments if attachment.source == "uploaded"]
            if len(existing) + len(files) > max_count:
                raise UploadRefused(422, "attachment_limit", "Zu viele Dateien an dieser Karte.")
            stored_bytes = await draft_attachment_access.total_bytes_for_proposal_in_session(session, proposal_id)
            for name, content_type, content in files:
                if not content:
                    raise UploadRefused(422, "attachment_invalid", "Die Datei ist leer.")
                if len(content) > max_bytes:
                    raise UploadRefused(413, "attachment_too_large", "Die Datei ist zu groß.")
                if stored_bytes + len(content) > max_total:
                    raise UploadRefused(413, "attachment_too_large", "Die Anhänge dieser Karte sind zusammen zu groß.")
                stored_bytes += len(content)
                row = await draft_attachment_access.add_in_session(
                    session, proposal_id=proposal_id, name=name, content_type=content_type, content=content)
                draft.attachments.append(DraftAttachment(
                    id=f"upload-{row.id}", name=name, size=row.size, content_type=content_type,
                    source="uploaded", selected=True, upload_id=row.id))
            updated = await message_access.set_proposal_in_session(
                session, card.id, proposal_json=proposal.model_dump_json(context={"storage": True}),
                proposal_status="pending", expected_statuses=("pending",))
            if updated is None:
                raise ProposalStateError
            return updated


async def cancel(proposal_id: str) -> ChatMessage:
    row = await _get_proposal(proposal_id)
    proposal = proposal_view(row)
    if proposal and proposal.kind == 'preference':
        return await preference_candidates.cancel(proposal, proposal_id)
    message = await message_access.cancel_proposal(proposal_id)
    if message is None:
        raise ProposalStateError
    # A cancelled card releases its browser uploads at once.
    await draft_attachment_access.delete_for_proposal(proposal_id)
    return message


async def _resolve_attachments(draft: SendDraft, account, original) -> list:
    """Resolve every selected attachment before dispatch; one failure stops the whole send."""
    # A legacy card may be the only remaining record of a duplicate name.
    if account.provider != providers.IMAP and any(
        file.selected and _ambiguous_legacy_attachment(draft, file) for file in draft.attachments
    ):
        if (draft.mode == "forward" and original is not None and original.account_id == account.id
                and account.provider in providers.OAUTH_PROVIDERS and account.auth_type != connectors.CONNECTOR):
            raise attachments_module.AmbiguousLegacyAttachment()
        raise attachments_module.AttachmentUnavailableError()
    resolved = []
    for attachment in draft.attachments:
        if not attachment.selected:
            continue
        if attachment.source == "uploaded":
            row = await draft_attachment_access.get(attachment.upload_id) if attachment.upload_id else None
            if row is None:
                raise attachments_module.AttachmentUnavailableError()
            resolved.append(attachments_module.ResolvedAttachment(name=row.name, content_type=row.content_type, data=row.content))
        else:
            if draft.mode != "forward" or original is None:
                raise attachments_module.AttachmentUnavailableError()
            with quotes.provider_read():
                file = await attachments_module.fetch_original(
                    account, original, index=attachment.index if attachment.index is not None else 0,
                    name=attachment.name, draft_id=attachment.id)
            resolved.append(replace(file, original=True))
    return resolved


def _ambiguous_legacy_attachment(draft: SendDraft, attachment: DraftAttachment) -> bool:
    return (attachment.source == "original" and attachment.id == f"original-{attachment.index}"
            and sum(item.source == "original" and item.name == attachment.name for item in draft.attachments) > 1)


def quote_matches(draft: SendDraft, account, original) -> bool:
    """Plain cards keep their stored text. Formatted quotes bind the original at publication and dispatch."""
    return draft.quote_format == "plain" or (
        account is not None and original is not None and original.account_id == account.id
        and not original.unverified_connector and draft.quote_revision == quotes.revision(original)
        and send.quotation(account, original) == quotes.Quote(draft.quote, draft.quote_format)
    )


def _confirmed_quote(draft: SendDraft, account, original) -> quotes.Quote:
    if not quote_matches(draft, account, original):
        raise quotes.QuoteUnavailable()
    excluded = [file for file in draft.attachments if file.source == "original" and not file.selected]
    return quotes.Quote(draft.quote, draft.quote_format, frozenset(file.name for file in excluded),
                        frozenset(file.id for file in excluded))


async def preview_quote(proposal_id: str, account, original) -> quotes.Quote | None:
    """Only a live, pending card may initiate a provider read for its own original."""
    row = await message_access.get_message(proposal_id)
    if not row or row.proposal_status != "pending" or not row.context_id:
        return None
    proposal = proposal_view(row)
    if not proposal or proposal.kind != "send" or not (draft := proposal.draft):
        return None
    if (draft.reply_to_message_id != original.id or draft.account_id != account.id
            or draft.quote_format == "plain" or not await context_access.is_live(row.context_id)):
        return None
    context = await context_access.get_context(row.context_id)
    if not context or context.revoked or context.conversation_id != row.conversation_id:
        return None
    scope = json.loads(context.account_scope_json)
    if account.id not in scope.get("account_ids", []) or scope.get("selection") not in (None, account.id):
        return None
    return _confirmed_quote(draft, account, original)


async def _send(draft: SendDraft, result: ProposalResult) -> None:
    def fail(code: str):
        result.failed.append(ItemProblem(id="draft", code=code))

    try:
        account = await account_access.get_account(draft.account_id)
        if account is None:
            fail("account_gone")
            return
        # Sample accounts never reach a provider: fail before any attachment fetch or send.
        if send.is_seed_account(account.id):
            fail("send_failed")
            return
        original = None
        if draft.mode != "new":
            original = await mail_access.get_message(draft.reply_to_message_id, include_html=True) if draft.reply_to_message_id else None
            if original is None:
                fail("item_gone")
                return
        quoted = _confirmed_quote(draft, account, original)
        try:
            resolved = await _resolve_attachments(draft, account, original) if draft.attachments else []
        except attachments_module.AttachmentsUnsupportedError:
            fail("attachment_unsupported")
            return
        except attachments_module.AmbiguousLegacyAttachment:
            fail("attachment_reread_required")
            return
        except attachments_module.AttachmentUnavailableError:
            fail("attachment_unavailable")
            return
        await send.send_message(
            account, to=draft.to, cc=draft.cc, subject=draft.subject,
            body=draft.body, quoted=quoted,
            reply_to=original if draft.mode in {"reply", "reply_all"} else None,
            forward_of=original if draft.mode == "forward" else None,
            reply_all=draft.mode == "reply_all",
            attachments=resolved,
        )
        result.done = 1
    except (transport.MailHostNotAllowedError, netguard.BlockedAddressError):
        fail("host_not_allowed")
    except quotes.QuoteReadError:
        raise
    except service.CredentialError:
        fail("credentials_invalid")
    except attachments_module.AttachmentsUnsupportedError:
        fail("attachment_unsupported")
    except attachments_module.AttachmentUnavailableError:
        fail("attachment_unavailable")
    except write_result.PermissionMissing as error:
        fail(error.code)
    except (send.SendUnconfirmed, write_result.WriteUnconfirmed):
        logger.warning("send_unconfirmed")
        fail("send_unconfirmed")
    except quotes.QuoteUnavailable:
        fail("quote_unavailable")
    except attachments_module.MessageSizeError as error:
        fail(error.code)
    except send.SeedAccountError:
        fail("send_failed")
    except Exception as error:
        logger.warning("%s", type(error).__name__)
        fail("send_failed")


class DraftSaveError(Exception):
    """Saving the draft certainly stored nothing; the card stays open and the route answers ``code``."""

    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


async def _store_draft(draft: SendDraft) -> None:
    """Store the card's draft at the provider, with the same content and attachments as a send.

    A certain failure raises :class:`DraftSaveError`; ``drafts.DraftUnconfirmedError`` passes through.
    """
    try:
        account = await account_access.get_account(draft.account_id)
        if account is None:
            raise DraftSaveError("draft_account_gone")
        # Sample accounts never reach a provider: fail before any attachment fetch or write.
        if send.is_seed_account(account.id):
            raise DraftSaveError("draft_save_failed")
        if not drafts.provider_stores_drafts(account):
            raise DraftSaveError("draft_save_unsupported")
        original = None
        if draft.mode != "new":
            original = await mail_access.get_message(draft.reply_to_message_id, include_html=True) if draft.reply_to_message_id else None
            if original is None:
                raise DraftSaveError("item_gone")
        quoted = _confirmed_quote(draft, account, original)
        resolved = await _resolve_attachments(draft, account, original) if draft.attachments else []
        await drafts.save_draft(
            account, to=draft.to, cc=draft.cc, subject=draft.subject,
            body=draft.body, quoted=quoted,
            reply_to=original if draft.mode in {"reply", "reply_all"} else None,
            forward_of=original if draft.mode == "forward" else None,
            reply_all=draft.mode == "reply_all",
            attachments=resolved,
        )
    except (DraftSaveError, drafts.DraftUnconfirmedError):
        raise
    except (transport.MailHostNotAllowedError, netguard.BlockedAddressError):
        raise DraftSaveError("host_not_allowed") from None
    except service.CredentialError:
        raise DraftSaveError("draft_credentials_invalid") from None
    except quotes.QuoteReadError as error:
        raise DraftSaveError("draft_credentials_invalid" if error.code == "credentials_invalid" else error.code) from None
    except attachments_module.AttachmentsUnsupportedError:
        raise DraftSaveError("attachment_unsupported") from None
    except attachments_module.AttachmentUnavailableError:
        raise DraftSaveError("attachment_unavailable") from None
    except quotes.QuoteUnavailable:
        raise DraftSaveError("quote_unavailable") from None
    except attachments_module.MessageSizeError as error:
        raise DraftSaveError(error.code) from None
    except drafts.DraftsUnsupportedError:
        raise DraftSaveError("draft_save_unsupported") from None
    except Exception as error:
        logger.warning("%s", type(error).__name__)
        # A refused token or a rejected refresh fails again until the owner signs in anew.
        raise DraftSaveError("draft_credentials_invalid" if drafts.authentication_failed(error) else "draft_save_failed") from None


async def _reopen_send_card(claimed: ChatMessage, stored_json: str) -> ChatMessage:
    """Keep the original card and uploads on a certain failure, unless a newer card took its slot."""
    slot_taken = await message_access.open_proposal(claimed.conversation_id) is not None
    stored = await message_access.set_proposal(
        claimed.id, proposal_json=stored_json, proposal_status="cancelled" if slot_taken else "pending",
        expected_statuses=("running",), expected_claimed_at=claimed.claimed_at)
    if stored is None:
        raise ProposalStateError
    # The locked write also detects a replacement whose successor has already closed.
    if stored.proposal_status == "cancelled":
        await draft_attachment_access.delete_for_proposal(claimed.id)
    return stored


async def save_draft(proposal_id: str, *, body: str | None = None, attachment_ids: Sequence[str] = ()) -> ChatMessage:
    """Store a pending send card's draft in the provider's drafts folder. It never sends.

    The card is claimed like a confirmation, so one click stores one draft, and only while the
    turn context is live and the account granted. A stored draft settles the card. A certain
    failure reopens the card unchanged, with its uploads, and raises :class:`DraftSaveError`;
    an account that turned out to have no drafts folder stops offering the choice on that card.
    When the provider may hold the draft, the card settles as failed instead of inviting a
    second copy. Whichever way it ends, the card gets at most one final write.
    """
    message = await _get_proposal(proposal_id)
    proposal = proposal_view(message)
    if proposal is None or proposal.kind != "send" or proposal.draft is None:
        raise ProposalSelectionError("selection_invalid")
    selection = set(attachment_ids)
    if not selection.issubset({attachment.id for attachment in proposal.draft.attachments}):
        raise ProposalSelectionError("selection_invalid")
    mail_ids = {proposal.draft.reply_to_message_id} if proposal.draft.reply_to_message_id else set()
    try:
        claimed = await _claimed(message_access.claim_proposal(
            proposal_id, required_accounts={proposal.draft.account_id}, mail_ids=mail_ids, operation="save_draft"))
    except chat_settings.AccountNotGranted:
        raise ProposalContextRevokedError from None
    if claimed is None:
        current = await message_access.get_message(proposal_id)
        if current and current.proposal_status == "pending" and (not current.context_id or not await context_access.is_live(current.context_id)):
            raise ProposalContextRevokedError
        raise ProposalStateError
    stored_json = claimed.proposal_json
    proposal = proposal_view(claimed)
    assert proposal is not None and proposal.draft is not None
    if body is not None:
        proposal.draft.body = body
    for attachment in proposal.draft.attachments:
        attachment.selected = attachment.id in selection
    failure: DraftSaveError | None = None
    # Until the provider answers, the outcome counts as unknown (also for an interrupted call).
    proposal.result = ProposalResult(failed=[ItemProblem(id="draft", code="draft_save_unconfirmed")])
    status = "failed"

    async def settle() -> ChatMessage | None:
        if failure is None:
            stored = await message_access.set_proposal(proposal_id, proposal_json=proposal.model_dump_json(), proposal_status=status)
            # The card left the pending state: its browser uploads are released.
            await draft_attachment_access.delete_for_proposal(proposal_id)
            return stored
        return await _reopen_send_card(claimed, stored_json)

    async with _Ending(proposal_id, proposal.kind, settle) as ending:
        try:
            if not selection.issubset({file.id for file in proposal.draft.attachments}):
                raise DraftSaveError("attachment_selection_changed")
            await _store_draft(proposal.draft)
            proposal.result = ProposalResult(done=1, draft_saved=True)
            status = "done"
        except DraftSaveError as error:
            if error.code == "draft_save_unsupported":
                # No drafts folder was found: the reopened card no longer offers a choice that fails.
                stored = json.loads(stored_json)
                stored["draft"]["draft_save_supported"] = False
                stored_json = json.dumps(stored, ensure_ascii=False)
            failure = error
        except drafts.DraftUnconfirmedError:
            logger.warning("draft_save_unconfirmed")
    if failure is not None:
        if ending.stored is None or ending.stored.proposal_status != "pending":
            raise ProposalStateError from None
        raise failure
    assert ending.stored is not None
    return ending.stored


def same_unsubscribe_route(item: ProposalItem, sender: newsletters.NewsletterSender) -> bool:
    """Match the exact verified message and route bound to the card."""
    return (sender.method == item.method and sender.link == item.target
            and getattr(sender, "message_id", None) == item.message_id
            and newsletters.route_usable(sender.method, sender.link))


class _CheckpointError(Exception):
    """Stop before another dispatch if the claim or the database is unavailable."""


async def _checkpoint(claimed: ChatMessage, result: ProposalResult, *, initial: str | None = None) -> None:
    try:
        stored = await message_access.checkpoint_items(claimed.id, claimed.claimed_at, result.model_dump(mode="json", exclude_none=True), initial=initial)
    except Exception as error:
        logger.error("proposal_checkpoint_failed error=%s", type(error).__name__)
        raise _CheckpointError from None
    if not stored:
        raise _CheckpointError


def _cleanup_filters(account_id: str, address: str, claimed: ChatMessage) -> mail_access.ProposalSearchFilters:
    return mail_access.ProposalSearchFilters(
        [account_id], "INBOX", "", None, False, is_read=False,
        sender_addresses=(address.lower(),), created_before=claimed.claimed_at)


async def _archive_sender(account_id: str, address: str, claimed: ChatMessage, result: ProposalResult,
                          page: UnsubscribePage | None) -> None:
    async def archived(action_id: str) -> None:
        result.undo_action_ids.append(action_id)
        await _checkpoint(claimed, result)

    if page and page.unread_only:
        await newsletters.archive_sender(account_id, address, archived, filters=_cleanup_filters(account_id, address, claimed))
    else:
        await newsletters.archive_sender(account_id, address, archived)


@asynccontextmanager
async def _reuse_imap_action_connections():
    connections = action_backends.ImapActionConnections()
    with connections.activate():
        try:
            yield connections
        finally:
            await _uninterrupted(connections.close())


async def _unsubscribe(item: ProposalItem, result: ProposalResult, claimed: ChatMessage, page: UnsubscribePage | None) -> None:
    account_id, _, address = item.id.partition("|")
    if page and page.unread_only and not await mail_access.proposal_search_ids(_cleanup_filters(account_id, address, claimed)):
        result.failed.append(ItemProblem(id=item.id, code="item_changed"))
        return
    attempt_id = await attempts.begin(account_id, address, item.method or "none")
    outcome = newsletters.UnsubscribeOutcome(item.id, "failed", error_code="item_gone")
    sender = account = None
    try:
        sender = await newsletters.sender_by_id(item.id, chat_only=True)
        account = await account_access.get_account(sender.account_id) if sender else None
    except Exception as error:
        logger.warning("unsubscribe_card_resolve_failed provider=%s error=%s",
                       await newsletters.account_provider_kind(account_id), type(error).__name__)
        outcome.error_code = "unsubscribe_failed"
    if sender and account:
        # Confirmation must still name the same route and exact verified message.
        if not same_unsubscribe_route(item, sender):
            outcome.error_code = "item_changed"
        else:
            try:
                outcome = await newsletters.unsubscribe(sender, account)
            except Exception as error:
                logger.warning("unsubscribe_card_dispatch_unconfirmed provider=%s error=%s",
                               actions.provider_kind(account), type(error).__name__)
                outcome = newsletters.UnsubscribeOutcome(item.id, "unconfirmed")
    if outcome.status == "unconfirmed":
        # The request may have been accepted. Keep the receipt pending and leave the mail in place.
        result.failed.append(ItemProblem(id=item.id, code="interrupted", outcome="unconfirmed"))
        return
    if outcome.status == "done":
        # A receipt write failure cannot change the confirmed delivery.
        result.done += 1
        assert result.item_progress is not None
        result.item_progress.processed += 1
        result.item_progress.current_id = None
        await _checkpoint(claimed, result)
    try:
        await attempts.finish(attempt_id, outcome.status)
    except Exception as error:
        provider = actions.provider_kind(account) if account else await newsletters.account_provider_kind(account_id)
        logger.warning("unsubscribe_receipt_failed provider=%s error=%s", provider, type(error).__name__)
        try:
            # The update only takes a pending receipt, so a lost commit response is safe to retry.
            await attempts.finish(attempt_id, outcome.status)
        except Exception as retry_error:
            logger.warning("unsubscribe_receipt_retry_failed provider=%s error=%s", provider, type(retry_error).__name__)
            if outcome.status == "manual":
                # The manual step needs a stored receipt for its own confirmation.
                outcome = newsletters.UnsubscribeOutcome(item.id, "failed")
    if outcome.status == "failed":
        result.failed.append(ItemProblem(id=item.id, code=outcome.error_code or "unsubscribe_failed"))
        return
    if outcome.status == "manual":
        result.manual.append(ManualStep(id=item.id, link=outcome.link, attempt_id=attempt_id))
        return
    assert sender is not None
    # Keep each undo ID as the archive progresses, even if a later archive fails.
    try:
        await _archive_sender(sender.account_id, sender.address, claimed, result, page)
    except _CheckpointError:
        raise
    except Exception as error:
        logger.warning("unsubscribe_card_archive_failed provider=%s error=%s",
                       actions.provider_kind(account), type(error).__name__)


async def _complete_link(message: ChatMessage, proposal: Proposal, attempt_id: str) -> ChatMessage:
    result = proposal.result
    if proposal.kind != "unsubscribe" or not result or message.proposal_status not in ("done", "partial"):
        raise ProposalStateError
    step = next((entry for entry in result.manual if entry.attempt_id == attempt_id), None)
    if not step or not newsletters.route_usable("link", step.link):
        raise ProposalStateError
    account_id, _, address = step.id.partition("|")
    result.manual.remove(step)
    result.done += 1
    try:
        claimed = await _claimed(message_access.claim_manual_unsubscribe(
            message, attempt_id, account_id, address, proposal.model_dump_json()))
    except chat_settings.AccountNotGranted:
        raise ProposalContextRevokedError from None
    if not claimed:
        if not message.context_id or not await context_access.is_live(message.context_id):
            raise ProposalContextRevokedError
        raise ProposalStateError

    async def settle() -> ChatMessage | None:
        return await message_access.set_proposal(message.id, proposal_json=proposal.model_dump_json(),
            proposal_status="partial" if result.failed else "done", expected_statuses=("running",), expected_claimed_at=claimed.claimed_at)

    # The claim has taken the step: the card ends with it done, whatever becomes of the archiving.
    # Each archived mail's undo ID goes to the card at once, so an archiving that breaks off at a
    # later mail keeps the IDs of the mails it had moved. A stop of this step waits for the
    # archiving: no mail is left moved without its undo ID.
    async with _Ending(message.id, proposal.kind, settle) as ending, _reuse_imap_action_connections():
        await _uninterrupted(_archive_sender(account_id, address, claimed, result, proposal.unsubscribe_page))
    if ending.stored is None:
        raise ProposalStateError
    return ending.stored


async def _apply(item: ProposalItem, proposal: Proposal, result: ProposalResult, mail_targets: set[str],
                 label_lists: dict[str, dict[str, str]], folder_lists: dict[str, list[ProviderFolder]],
                 *, claimed: ChatMessage) -> None:
    kind = proposal.kind
    def fail(code: str):
        result.failed.append(ItemProblem(id=item.id, code=code))

    try:
        if kind == "unsubscribe":
            await _unsubscribe(item, result, claimed, proposal.unsubscribe_page)
            return
        mail = await mail_access.get_message(item.id)
        if mail is None:
            fail("item_gone")
            return
        if proposal.search is not None and (
            mail.id != item.id or mail.folder != proposal.search.folder or mail.account_id not in proposal.search.accounts
        ):
            fail("item_gone")
            return
        if mail.id in mail_targets:
            item.selected = False
            return
        mail_targets.add(mail.id)
        folder = proposal.provider_folders.get(mail.account_id) if kind == "move" else None
        if mail.unverified_connector or (folder is None and not acts_in_folder(kind, mail.folder)):
            fail("item_gone")
            return
        if folder is not None:
            if not folder_key_within_limit(folder.key):
                # Refused before any provider request: the database cannot index a longer key.
                fail("folder_key_too_long")
                return
            account = await account_access.get_account(mail.account_id)
            if account is None:
                fail("item_gone")
                return
            if mail.folder != item.source_folder:
                fail("provider_folder_changed")
                return
            await action_capabilities.require_action(account, "move")
            if account.id not in folder_lists:
                folder_lists[account.id] = await action_backends.folder_backend(account).list_folders()
            if resolve_folder(folder_lists[account.id], folder.name) != folder:
                fail("provider_folder_changed")
                return
            action = await actions.apply_provider_move(mail, account, folder)
        elif kind in ("move", "label"):
            change = proposal.provider_changes.get(mail.account_id)
            account = await account_access.get_account(mail.account_id)
            if change is None or account is None or account.provider != providers.GOOGLE:
                fail("item_gone")
                return
            await action_capabilities.require_action(account, kind)
            if account.id not in label_lists:
                label_lists[account.id] = await action_backends.LabelBackend(account).list_user_labels(paced=True)
            live = label_lists[account.id]
            if any(live.get(id) != name for id, name in (change.add | change.remove).items()):
                fail("provider_label_changed")
                return
            action = await actions.apply_provider_labels(mail, kind, add=set(change.add), remove=set(change.remove))
        elif kind in TRASH_DELETE_KINDS:
            # Irreversible: no undo record is kept and the index row goes only after the provider
            # confirms. Mail that left the trash meanwhile is refused above by acts_in_folder.
            await actions.apply_delete(mail.id)
            result.done += 1
            return
        else:
            action = await actions.apply_action(item.id, kind)
        result.undo_action_ids.append(action.id)
        result.done += 1
    except _CheckpointError:
        raise
    except actions.ActionUnsupportedError:
        fail("action_unsupported")
    except write_result.PermissionMissing as error:
        fail(error.code)
    except actions.ActionDeleteUnconfirmedError:
        result.failed.append(ItemProblem(id=item.id, code="delete_unconfirmed", outcome="unconfirmed"))
    except actions.ActionUpdateUnconfirmedError:
        result.failed.append(ItemProblem(id=item.id, code="interrupted", outcome="unconfirmed"))
    except actions.ActionPartialError as error:
        result.failed.append(ItemProblem(id=item.id, code=error.error_code or "action_failed", outcome=error.outcome))
    except gmail_requests.RateLimited as error:
        result.failed.append(ItemProblem(id=item.id, code=gmail_requests.CODE, outcome=None if error.retryable else "unconfirmed"))
    except actions.ActionUndoUnconfirmedError:
        fail("interrupted")
    except HTTPException as error:
        if error.status_code != 404:
            if kind == "unsubscribe":
                logger.warning("unsubscribe_card_apply_failed provider=%s error=%s",
                               await newsletters.account_provider_kind(item.id.partition("|")[0]), type(error).__name__)
            else:
                logger.warning("%s", type(error).__name__)
        code = error.detail.get("code") if isinstance(error.detail, dict) else None
        fail(code if code in (action_capabilities.ERROR_CODE, write_result.PERMISSION_MISSING, "folder_key_too_long") else "item_gone" if error.status_code == 404 else "action_failed")
    except Exception as error:
        if kind == "unsubscribe":
            logger.warning("unsubscribe_card_apply_failed provider=%s error=%s",
                           await newsletters.account_provider_kind(item.id.partition("|")[0]), type(error).__name__)
        else:
            logger.warning("%s", type(error).__name__)
        fail("action_failed")


async def _confirm_task(message: ChatMessage, edit: task_proposals.TaskCreateCommand | None = None, *, standing: bool = False) -> ChatMessage:
    """One local transaction; retries use the existing not-pending conflict."""
    async with get_session_maker()() as session:
        claimed = await message_access.claim_proposal_in_session(session, message.id, **_claim_options('task', standing))
        if claimed is None:
            current = await message_access.get_message(message.id)
            if current and current.proposal_status == 'pending' and (not current.context_id or not await context_access.is_live(current.context_id)):
                raise ProposalContextRevokedError
            raise ProposalStateError
        proposal = proposal_view(claimed)
        assert proposal is not None and proposal.task is not None
        proposal.standing_approval = standing
        if edit is not None:
            if not isinstance(proposal.task, task_proposals.TaskCreateCommand) or (
                edit.source_account_id, edit.source_message_id
            ) != (proposal.task.source_account_id, proposal.task.source_message_id):
                raise ProposalSelectionError('selection_invalid')
            proposal.task = edit
        context = await context_access.get_context_in_session(session, claimed.context_id) if claimed.context_id else None
        if context is None or context.revoked or context.conversation_id != claimed.conversation_id:
            raise ProposalContextRevokedError
        scope = json.loads(context.task_scope_json)
        account_scope = json.loads(context.account_scope_json)
        source = proposal.task.source_account_id
        selection = account_scope.get('selection')
        from api.tasks.chat import allowed_in_selection
        if not allowed_in_selection(scope, selection, account_scope.get('account_ids', []), source, proposal.task.source_message_id):
            raise refuse(403, 'task_scope_invalid', 'Die Aufgabe gehört nicht zur gewählten Auswahl.')
        try:
            series_id = await task_proposals.execute(session, proposal.task, proposal_id=claimed.id)
        except task_patch.RevisionConflict:
            raise refuse(409, 'task_revision_conflict', 'Die neue Wiederholung überschneidet sich mit einer erledigten Fälligkeit. Wähle einen anderen Zeitplan.') from None
        except task_state.StateConflict:
            raise refuse(409, 'task_version_conflict', 'Die Aufgabe wurde inzwischen geändert. Prüfe den aktuellen Stand.') from None
        except task_state.StateNotFound:
            raise refuse(404, 'task_not_found', 'Die Aufgabe ist nicht mehr verfügbar.') from None
        except task_proposals.TaskSourceGone:
            raise refuse(409, 'task_source_gone', 'Die verknüpfte Mail ist nicht mehr verfügbar.') from None
        except ValueError:
            raise refuse(422, 'task_invalid', 'Die Aufgabe konnte nicht geändert werden. Prüfe ihre Angaben.') from None
        proposal.result = ProposalResult(done=1, task_series_id=series_id)
        updated = await message_access.finish_proposal_in_session(session, claimed.id, proposal_json=proposal.model_dump_json())
        return await message_access.commit_and_publish(session, updated)


def _select_items(proposal: Proposal, selected: set[str]) -> list[ProposalItem]:
    """Freeze the checked entries in card order, once per ID even on an older card."""
    remaining = selected.copy()
    items = []
    for item in proposal.items:
        item.selected = item.id in remaining
        if item.selected:
            items.append(item)
            remaining.remove(item.id)
    return items


async def _confirm_filing(message: ChatMessage, selected_ids: list[str], *, standing: bool = False) -> ChatMessage:
    from db.accessors import mail_filing

    selected = set(selected_ids)
    options = _claim_options("filing", standing)
    if len(selected) > 1:
        options["operation"] = "confirm"
    async with get_session_maker()() as session:
        claimed = await message_access.claim_proposal_in_session(session, message.id, **options)
        if claimed is None:
            current = await message_access.get_message(message.id)
            if current and current.proposal_status == "pending" and (not current.context_id or not await context_access.is_live(current.context_id)):
                raise ProposalContextRevokedError
            raise ProposalStateError
        proposal = proposal_view(claimed)
        assert proposal is not None and proposal.filing is not None
        proposal.standing_approval = standing
        if not selected or not selected.issubset({item.id for item in proposal.items}):
            raise ProposalSelectionError("selection_invalid")
        context = await context_access.get_context_in_session(session, claimed.context_id) if claimed.context_id else None
        if context is None or context.revoked or context.conversation_id != claimed.conversation_id:
            raise ProposalContextRevokedError
        permitted = json.loads(context.account_scope_json)["account_ids"]
        ids = [item.id for item in _select_items(proposal, selected)]
        try:
            if len(selected) > 1:
                await mail_filing.resolve_selection(session, ids, permitted)
                proposal.result = ProposalResult(item_progress=ItemProgress(total=len(ids)))
                claimed.proposal_json = proposal.model_dump_json()
                await session.commit()
            else:
                await _assign_filing(proposal.filing, ids, session=session, permitted=permitted)
        except LookupError:
            raise ProposalContextRevokedError from None
        except ValueError:
            raise refuse(409, "folder_not_found", "Der Ordner oder das Label ist nicht mehr verfügbar.") from None
        if len(selected) == 1:
            proposal.result = ProposalResult(done=1)
            updated = await message_access.finish_proposal_in_session(session, claimed.id, proposal_json=proposal.model_dump_json())
            return await message_access.commit_and_publish(session, updated)
    return await _run_batches(claimed, proposal, permitted, ids=ids)


async def _assign_filing(command: FilingCommand, ids: list[str], *, session, permitted: list[str]) -> MailFolder | None:
    from db.accessors import mail_filing

    if target := command.new_destination:
        return await mail_filing.create_and_assign(ids, target.name, target.kind, session=session,
                                                   account_ids=permitted, reuse_existing=True)
    kwargs = {"add_labels": command.add_labels, "remove_labels": command.remove_labels}
    if command.set_folder:
        kwargs["folder_id"] = command.folder_id
    await mail_filing.assign(ids, session=session, account_ids=permitted, **kwargs)
    return None


async def _confirm_destination_rename(message: ChatMessage, *, standing: bool = False) -> ChatMessage:
    """Rename one app destination in the claim's transaction; assignments and rules keep their ID references."""
    from db.accessors import mail_filing

    async with get_session_maker()() as session:
        claimed = await message_access.claim_proposal_in_session(session, message.id, **_claim_options("destination_rename", standing))
        if claimed is None:
            current = await message_access.get_message(message.id)
            if current and current.proposal_status == "pending" and (not current.context_id or not await context_access.is_live(current.context_id)):
                raise ProposalContextRevokedError
            raise ProposalStateError
        proposal = proposal_view(claimed)
        assert proposal is not None and proposal.destination_rename is not None
        proposal.standing_approval = standing
        command = proposal.destination_rename
        context = await context_access.get_context_in_session(session, claimed.context_id) if claimed.context_id else None
        if context is None or context.revoked or context.conversation_id != claimed.conversation_id:
            raise ProposalContextRevokedError
        try:
            await mail_filing.rename_destination(command.destination_id, command.name, command.color, session=session)
        except LookupError:
            raise refuse(404, "folder_not_found", "Der Ordner oder das Label ist nicht mehr da.") from None
        except ValueError:
            raise refuse(422, "folder_invalid", "Der Name ist ungültig.") from None
        except IntegrityError:
            raise refuse(409, "folder_exists", "Diesen Namen gibt es schon.") from None
        proposal.result = ProposalResult(done=1)
        updated = await message_access.finish_proposal_in_session(session, claimed.id, proposal_json=proposal.model_dump_json())
        return await message_access.commit_and_publish(session, updated)


async def _confirm_destination_delete(message: ChatMessage, *, standing: bool = False) -> ChatMessage:
    """Delete one app destination; mail becomes unassigned, referencing rules are disabled and reported."""
    from db.accessors import mail_filing

    async with get_session_maker()() as session:
        claimed = await message_access.claim_proposal_in_session(session, message.id, **_claim_options("destination_delete", standing))
        if claimed is None:
            current = await message_access.get_message(message.id)
            if current and current.proposal_status == "pending" and (not current.context_id or not await context_access.is_live(current.context_id)):
                raise ProposalContextRevokedError
            raise ProposalStateError
        proposal = proposal_view(claimed)
        assert proposal is not None and proposal.destination_delete is not None
        proposal.standing_approval = standing
        command = proposal.destination_delete
        context = await context_access.get_context_in_session(session, claimed.context_id) if claimed.context_id else None
        if context is None or context.revoked or context.conversation_id != claimed.conversation_id:
            raise ProposalContextRevokedError
        try:
            report = await mail_filing.delete_destination(command.destination_id, session=session)
        except LookupError:
            raise refuse(404, "folder_not_found", "Der Ordner oder das Label ist nicht mehr da.") from None
        proposal.result = ProposalResult(done=1, unassigned=report.unassigned,
                                         disabled_rules=[rule.name for rule in report.rules])
        updated = await message_access.finish_proposal_in_session(session, claimed.id, proposal_json=proposal.model_dump_json())
        return await message_access.commit_and_publish(session, updated)


async def _confirm_rule(message: ChatMessage) -> ChatMessage:
    from db.accessors import mail_filing, mail_rule

    async with get_session_maker()() as session:
        claimed = await message_access.claim_proposal_in_session(session, message.id)
        if claimed is None:
            current = await message_access.get_message(message.id)
            if current and current.proposal_status == "pending" and (not current.context_id or not await context_access.is_live(current.context_id)):
                raise ProposalContextRevokedError
            raise ProposalStateError
        proposal = proposal_view(claimed)
        assert proposal is not None and proposal.rule is not None
        context = await context_access.get_context_in_session(session, claimed.context_id) if claimed.context_id else None
        if context is None or context.revoked or context.conversation_id != claimed.conversation_id:
            raise ProposalContextRevokedError
        permitted = json.loads(context.account_scope_json)["account_ids"]
        command = proposal.rule
        if not await mail_rule.scope_allows_rule(session, command.account_id, permitted):
            raise ProposalContextRevokedError
        previous = command.previous
        try:
            if command.action in ("create", "update"):
                command.validate_sender_patterns()
            if command.action in ("create", "update") and (command.provider_folder or command.provider_label_id):
                # The stored key is resolved against the account's live inventory at save time,
                # too: the name comes from that inventory, a caller-supplied name never reaches
                # the saved rule, and a key that is not in the inventory is refused.
                account = await account_access.get_account(command.account_id) if command.account_id else None
                if account is None:
                    raise refuse(404, "account_not_found", "Das Konto ist nicht mehr da.")
                try:
                    names = await actions.resolve_rule_destination_names(command, account)
                except actions.ActionUnsupportedError:
                    raise refuse(422, "provider_destination_not_found", "Der Ordner oder das Label ist nicht mehr verfügbar.") from None
                except HTTPException:
                    raise
                except Exception:
                    raise refuse(503, "provider_destination_unavailable", "Der Ordner oder das Label ist gerade nicht erreichbar.") from None
                command.provider_folder_name = names.get("provider_folder_name", "")
                command.provider_label_name = names.get("provider_label_name", "")
            if previous is None:
                values = command.values()
                if target := command.new_destination:
                    destination = await mail_filing.create_destination(
                        target.name, target.kind, session=session, reuse_existing=True)
                    if target.kind == "folder":
                        values["folder_id"] = destination.id
                    elif destination.id not in values["label_ids"]:
                        values["label_ids"].append(destination.id)
                rule = await mail_rule.create(session=session, **RuleIn.model_validate(values).model_dump())
                rule_id = rule.id
            else:
                rule_id = previous.id
                if command.action == "delete":
                    await mail_rule.delete_rule(rule_id, previous.version, session=session, permitted=permitted)
                else:
                    changes = command.values() if command.action == "update" else {"is_active": command.is_active}
                    await mail_rule.update(rule_id, previous.version, session=session, permitted=permitted, **changes)
            await session.flush()
        except mail_rule.RuleOutOfScope:
            raise ProposalContextRevokedError from None
        except mail_rule.VersionConflict:
            raise refuse(409, "rule_version_conflict", "Die Regel wurde inzwischen geändert.") from None
        except LookupError:
            raise refuse(404, "rule_not_found", "Die Regel ist nicht mehr da.") from None
        except (ValueError, IntegrityError):
            raise refuse(409, "rule_invalid", "Die Regel ist nicht mehr gültig.") from None
        proposal.result = ProposalResult(done=1, rule_id=rule_id)
        updated = await message_access.finish_proposal_in_session(session, claimed.id, proposal_json=proposal.model_dump_json())
        return await message_access.commit_and_publish(session, updated)


async def _confirm_routine(message: ChatMessage) -> ChatMessage:
    """Create, change, pause, resume or delete one routine: claim, write and finish in one transaction.

    Never reached by a standing approval (``routine`` is not an approvable kind). The values are
    checked against the current grant, calendars and skills before the claim, so a refusal leaves
    the card pending; a refusal after the claim rolls the transaction back and does the same. That
    includes a card whose routine reaches beyond the scopes of its own turn (``routines/chat.py``).
    """
    from datetime import UTC
    from db.accessors import calendar_source
    from db.accessors import routine as routine_access

    from api.routines import chat as routine_chat
    from api.routines import service

    stored = proposal_view(message)
    assert stored is not None and stored.routine is not None
    command, previous = stored.routine, stored.routine.previous
    values: dict = {}
    next_run_at = None
    if command.action in ("create", "update"):
        changed = frozenset(name for name in service.SCOPE_FIELDS if previous is None or getattr(command, name) != getattr(previous, name))
        values, next_run_at = await service.checked(command.values(), now=datetime.now(UTC), verify=changed)
    elif command.action == "resume":
        schedule = service.checked_schedule(command.start_local, command.timezone, command.rrule)
        next_run_at = schedule.next_after(datetime.now(UTC))
    async with get_session_maker()() as session:
        claimed = await message_access.claim_proposal_in_session(session, message.id)
        if claimed is None:
            current = await message_access.get_message(message.id)
            if current and current.proposal_status == "pending" and (not current.context_id or not await context_access.is_live(current.context_id)):
                raise ProposalContextRevokedError
            raise ProposalStateError
        proposal = proposal_view(claimed)
        assert proposal is not None and proposal.routine is not None
        context = await context_access.get_context_in_session(session, claimed.context_id) if claimed.context_id else None
        if context is None or context.revoked or context.conversation_id != claimed.conversation_id:
            raise ProposalContextRevokedError
        # A card cannot reach further than its turn did. The routine it names and the one it
        # changes stay inside the accounts, calendars and task scope stored on the turn context:
        # "every account" needs a turn that followed the whole grant, "every calendar" one whose
        # calendars are still all the chat can read.
        held = routine_chat.scopes(json.loads(context.account_scope_json), json.loads(context.calendar_scope_json),
                                   await calendar_source.readable_ids(session), json.loads(context.task_scope_json))
        if any(routine_chat.scope_refusal(named, held) is not None for named in (command, previous) if named is not None):
            raise ProposalContextRevokedError
        try:
            if previous is None:
                routine_id = (await routine_access.create_in_session(session, next_run_at=next_run_at, **values)).id
            else:
                routine_id = previous.id
                if command.action == "delete":
                    await routine_access.delete_in_session(session, routine_id, previous.version)
                elif command.action == "pause":
                    await routine_access.pause_in_session(session, routine_id, expected_version=previous.version)
                elif command.action == "resume":
                    await routine_access.resume_in_session(session, routine_id, previous.version, next_run_at=next_run_at)
                else:
                    reschedule = any(getattr(command, name) != getattr(previous, name) for name in ("start_local", "timezone", "rrule"))
                    await routine_access.update_in_session(session, routine_id, previous.version, next_run_at=next_run_at,
                                                           reschedule=reschedule, **values)
        except routine_access.VersionConflict:
            raise refuse(409, "routine_version_conflict", "Die Routine wurde inzwischen geändert.") from None
        except routine_access.ActiveLimit:
            raise refuse(409, "routine_limit", f"Mehr als {routine_access.MAX_ACTIVE} aktive Routinen sind nicht möglich. Pausiere oder lösche eine andere.") from None
        except LookupError:
            raise refuse(404, "routine_not_found", "Die Routine ist nicht mehr da.") from None
        proposal.result = ProposalResult(done=1, routine_id=routine_id)
        updated = await message_access.finish_proposal_in_session(session, claimed.id, proposal_json=proposal.model_dump_json())
        return await message_access.commit_and_publish(session, updated)


async def _confirm_provider_destination(message: ChatMessage, proposal: Proposal, *, standing: bool = False) -> ChatMessage:
    """Create, rename or delete exactly one folder or label at the provider; nothing local changes on a refusal."""
    assert proposal.provider_destination is not None
    try:
        claimed = await _claimed(message_access.claim_proposal(
            message.id, required_accounts={proposal.provider_destination.account_id},
            **_claim_options(proposal.kind, standing)))
    except ProviderActionPermissionMissing:
        raise action_capabilities.permission_missing() from None
    except ProviderActionUnsupported:
        raise action_capabilities.unsupported() from None
    except chat_settings.AccountNotGranted:
        raise ProposalContextRevokedError from None
    if claimed is None:
        current = await message_access.get_message(message.id)
        if current and current.proposal_status == "pending" and (not current.context_id or not await context_access.is_live(current.context_id)):
            raise ProposalContextRevokedError
        raise ProposalStateError
    proposal = proposal_view(claimed)
    assert proposal is not None and proposal.provider_destination is not None
    destination = proposal.provider_destination
    proposal.standing_approval = standing
    result = ProposalResult()
    proposal.result = result
    status = "failed"
    account_gone = False

    async def settle() -> ChatMessage | None:
        return await message_access.set_proposal(message.id, proposal_json=proposal.model_dump_json(), proposal_status=status)

    def lost() -> None:
        # Stopped during the provider call: the folder or label may or may not have changed.
        if not result.done and not result.failed:
            result.failed.append(ItemProblem(id=message.id, code="interrupted"))

    async with _Ending(message.id, proposal.kind, settle, lost) as ending:
        try:
            account = await account_access.get_account(destination.account_id)
            if account is None:
                raise LookupError("account gone")
            if destination.action == "create":
                await action_capabilities.require_action(account, "create_destination")
                if provider_destinations.name_taken(await provider_destinations.existing_names(account), destination.name):
                    raise DestinationExistsError(destination.name)
                created = await provider_destinations.create_destination(account, destination.name, destination.kind)
                destination.id = created.id
                destination.name = created.name
            elif destination.action == "rename":
                await action_capabilities.require_action(account, "rename_destination")
                assert destination.new_name is not None
                if provider_destinations.name_taken(await provider_destinations.rename_names(account, destination), destination.new_name):
                    raise DestinationExistsError(destination.new_name)
                renamed = await provider_destinations.rename_destination(account, destination)
                destination.id = renamed.id  # name stays the original, new_name carries the new one
            else:
                await action_capabilities.require_action(account, "delete_destination")
                await provider_destinations.delete_destination(account, destination, proposal_id=message.id)
                destination.id = None
            result.done = 1
            status = "done"
        except FolderProtectedError:
            result.failed.append(ItemProblem(id=message.id, code="folder_protected"))
        except LookupError as error:
            if str(error) == "account gone":
                account_gone = True
            result.failed.append(ItemProblem(id=message.id, code="account_gone" if account_gone else "destination_gone"))
        except DestinationExistsError:
            result.failed.append(ItemProblem(id=message.id, code="destination_exists"))
        except actions.FolderNotEmptyError:
            result.failed.append(ItemProblem(id=message.id, code="folder_not_empty"))
        except provider_destinations.FolderCleanupPending:
            destination.id = None
            result.done = 1
            status = "partial"
            result.failed.append(ItemProblem(id=message.id, code="folder_cleanup_pending"))
        except actions.ActionDeleteUnconfirmedError:
            result.failed.append(ItemProblem(id=message.id, code="interrupted"))
        except actions.ActionUnsupportedError:
            result.failed.append(ItemProblem(id=message.id, code="action_unsupported"))
        except write_result.PermissionMissing as error:
            result.failed.append(ItemProblem(id=message.id, code=error.code))
        except HTTPException as error:
            code = error.detail.get("code") if isinstance(error.detail, dict) else None
            result.failed.append(ItemProblem(id=message.id, code=code if code in (action_capabilities.ERROR_CODE, write_result.PERMISSION_MISSING) else "action_failed"))
        except Exception as error:
            logger.warning("%s", type(error).__name__)
            result.failed.append(ItemProblem(id=message.id, code="provider_failed"))
    return ending.stored or await _get_proposal(message.id)


async def _confirm_skill(message: ChatMessage, edit: SkillEdit | None) -> ChatMessage:
    """Create a drafted skill: claim, recheck, create and finish in one transaction.

    Any refusal raises before the commit, so the card stays pending and can be
    corrected and confirmed again.
    """
    from db.accessors import skill_definition as skill_access

    from api.skills.service import NAME_CONFLICT_MESSAGE, QUOTA_MESSAGE, validate_skill_payload
    from api.skills.types import SkillError

    async with get_session_maker()() as session:
        claimed = await message_access.claim_proposal_in_session(session, message.id)
        if claimed is None:
            current = await message_access.get_message(message.id)
            if current and current.proposal_status == "pending" and (not current.context_id or not await context_access.is_live(current.context_id)):
                raise ProposalContextRevokedError
            raise ProposalStateError
        proposal = proposal_view(claimed)
        assert proposal is not None and proposal.skill is not None
        context = await context_access.get_context_in_session(session, claimed.context_id) if claimed.context_id else None
        if context is None or context.revoked or context.conversation_id != claimed.conversation_id:
            raise ProposalContextRevokedError
        # Under the catalog lock a concurrent disable of the creator is either visible here or waits.
        await skill_access.lock_catalog(session)
        creator = await skill_access.context_skill_in_session(session, context)
        if creator is None or creator.origin != "builtin" or creator.slug != SKILL_CREATOR_SLUG:
            raise ProposalContextRevokedError
        draft = proposal.skill.model_copy(update=edit.model_dump()) if edit is not None else proposal.skill
        try:
            data = validate_skill_payload(
                slug=draft.slug,
                name=draft.name,
                description=draft.description,
                instructions=draft.instructions,
                workflow_steps=draft.workflow_steps,
                allowed_tools=draft.allowed_tools,
                authoring=True,
            )
        except SkillError as error:
            raise refuse(error.status, error.code, error.message) from None
        try:
            row = await skill_access.create_custom_skill_in_session(
                session,
                slug=data["slug"],
                name=data["name"],
                description=data["description"],
                instructions=data["instructions"],
                workflow_steps_json=json.dumps([step.model_dump() for step in data["workflow_steps"]], ensure_ascii=False),
                allowed_tools_json=json.dumps(data["allowed_tools"], ensure_ascii=False),
            )
        except skill_access.DuplicateSkillSlug:
            raise refuse(409, "skill_conflict", "Ein Skill mit diesem Befehl existiert bereits.") from None
        except skill_access.DuplicateSkillName:
            raise refuse(409, "skill_name_conflict", NAME_CONFLICT_MESSAGE) from None
        except skill_access.SkillQuotaExceeded:
            raise refuse(409, "skill_quota", QUOTA_MESSAGE) from None
        proposal.skill = SkillDraft(
            slug=data["slug"],
            name=data["name"],
            description=data["description"],
            instructions=data["instructions"],
            workflow_steps=data["workflow_steps"],
            allowed_tools=data["allowed_tools"],
        )
        proposal.result = ProposalResult(done=1, skill_id=row.id)
        updated = await message_access.finish_proposal_in_session(session, claimed.id, proposal_json=proposal.model_dump_json())
        return await message_access.commit_and_publish(session, updated)


async def _google_task_card(message: ChatMessage, proposal: Proposal, *, check: bool = False, standing: bool = False) -> ChatMessage:
    command = proposal.google_task
    assert command is not None
    # The time of this confirmation's own claim, once its checks passed. The claim commits inside
    # ``google_write.execute`` together with the receipt, or not at all.
    claim_times: list[datetime | None] = []
    outcome: google_write.TaskWriteOut | None = None

    async def claim(session):
        claimed = await message_access.claim_proposal_in_session(
            session, message.id, operation="confirm", **_claim_options("google_task", standing))
        if claimed is None:
            current = await message_access.get_message(message.id)
            if current and current.proposal_status == "pending":
                raise ProposalContextRevokedError
            raise ProposalStateError
        context = await context_access.get_context_in_session(session, claimed.context_id)
        if (not context or context.revoked or context.conversation_id != claimed.conversation_id
                # The claim itself may only have added the standing-approval marker.
                or proposal_view(claimed).model_copy(update={"standing_approval": False}) != proposal):
            raise ProposalContextRevokedError
        scope = json.loads(context.google_tasks_scope_json)
        if (scope.get("binding_id") != command.binding_id or scope.get("revision") != command.revision
                or command.list_id not in scope.get("list_ids", [])):
            raise ProposalContextRevokedError
        claim_times.append(claimed.claimed_at)

    async def store(result: google_write.TaskWriteOut) -> ChatMessage | None:
        if standing:
            proposal.standing_approval = True
        proposal.result = ProposalResult(done=int(result.status == "done"), google_task=result)
        return await message_access.set_proposal(
            message.id, proposal_json=proposal.model_dump_json(),
            proposal_status="failed" if result.status == "conflict" else result.status,
            expected_statuses=("running", "unknown"),
        )

    async def settle() -> ChatMessage | None:
        if outcome is not None:
            return await store(outcome)
        # The write gave no answer (an error or a cancellation). Only a card that still runs under
        # this very claim is ended, as unknown: its receipt is committed, so its check reads it back.
        # A claim that was rolled back left the card pending, perhaps for another request by now.
        current = await message_access.get_message(message.id) if claim_times else None
        if current is None or current.proposal_status != "running" or current.claimed_at != claim_times[0]:
            return None
        return await store(google_write.TaskWriteOut(write_id=message.id, status="unknown", current=None))

    try:
        if check:
            if message.proposal_status not in {"running", "unknown"}:
                raise ProposalStateError
            updated = await store(await google_write.check(command.binding_id, command.revision, message.id))
        else:
            async with _Ending(message.id, proposal.kind, settle) as ending:
                outcome = await google_write.execute(command.request(message.id), claim_card=claim)
            updated = ending.stored
    except google_connection.StaleConnection:
        raise refuse(409, "google_tasks_stale", "Check the selected Google Tasks lists and the current task.") from None
    except google_provider.ProviderUnavailable:
        raise refuse(503, "google_tasks_unavailable", "Google Tasks is unavailable. Try again shortly.") from None
    return updated or await _get_proposal(message.id)


async def recheck_card(proposal_id: str) -> ChatMessage:
    message = await _get_proposal(proposal_id)
    proposal = proposal_view(message)
    if proposal and proposal.google_task:
        return await _google_task_card(message, proposal, check=True)
    if proposal and proposal.kind == "send" and proposal.draft and proposal.draft.mode == "forward":
        return await _reread_forward_attachments(message, proposal.draft)
    return await recheck_calendar_card(proposal_id)


async def _reread_forward_attachments(message: ChatMessage, draft: SendDraft) -> ChatMessage:
    if not draft.reply_to_message_id or not any(_ambiguous_legacy_attachment(draft, file) for file in draft.attachments):
        raise ProposalStateError
    claimed = await _claim_mail_card(message.id, required_accounts={draft.account_id},
                                     mail_ids={draft.reply_to_message_id}, operation="attachment_reread")
    stored_json = claimed.proposal_json

    async def settle() -> ChatMessage:
        return await _reopen_send_card(claimed, stored_json)

    async with _Ending(message.id, "send", settle) as ending:
        proposal = proposal_view(claimed)
        assert proposal is not None and proposal.draft is not None
        draft = proposal.draft
        original = await mail_access.get_message(draft.reply_to_message_id) if draft.reply_to_message_id else None
        account = await account_access.get_account(draft.account_id)
        if (account is None or account.provider not in providers.OAUTH_PROVIDERS
                or account.auth_type == connectors.CONNECTOR or is_seed_account(account.id)
                or original is None or original.account_id != account.id or original.unverified_connector
                or not any(_ambiguous_legacy_attachment(draft, file) for file in draft.attachments)):
            raise ProposalStateError
        try:
            metadata = await attachments_module.reread_original_metadata(account, original)
            fresh = attachments_module.draft_attachments_of_original(
                original.model_copy(update={"attachments_json": json.dumps(metadata)}))
        except Exception as error:
            logger.warning("Forward attachment reread failed (%s)", type(error).__name__)
            raise refuse(502, "attachment_reread_failed", "Die Anhänge ließen sich nicht erneut abrufen.") from None
        originals = [file for file in draft.attachments if file.source == "original"]
        keys = {entry["id"] for entry in metadata}
        # A partial or changed inventory cannot repair this proposal. Already keyed files keep
        # their identity. The owner selects the newly identified files again before any write.
        if (None in keys or len(keys) != len(metadata) or len(fresh) != len(originals)
                or any(old.index != new["index"] or old.name != new["name"] or old.size != new["size"]
                       or (old.content_type or "") != new["content_type"]
                       or (old.id != f"original-{old.index}" and old.id != new["id"])
                       for old, new in zip(originals, fresh))):
            raise refuse(409, "attachment_reread_changed", "Die Anhänge passen nicht mehr zum Entwurf.")
        for old, new in zip(originals, fresh):
            if old.id != new["id"]:
                old.id = new["id"]
                old.selected = False
        proposal.result = None
        stored_json = proposal.model_dump_json()
    assert ending.stored is not None
    return ending.stored


async def _store_calendar(message: ChatMessage, proposal: Proposal, outcome: calendar_writes.WriteOutcome) -> ChatMessage:
    code = outcome.error_code or ("calendar_write_not_applied" if outcome.status == "not_applied" else None)
    proposal.result = ProposalResult(done=int(outcome.status == "done"), calendar_write_id=outcome.write_id,
        calendar_status=outcome.status, failed=[ItemProblem(id=message.id, code=code)] if code else [])
    status = "done" if outcome.status == "done" else "unknown" if outcome.status in {"unknown", "running"} else "failed"
    updated = await message_access.set_proposal(
        message.id, proposal_json=proposal.model_dump_json(context={"storage": True}), proposal_status=status,
        expected_statuses=("running", "unknown"),
    )
    if updated is None:
        # A late check must return the result already stored by a concurrent confirm.
        updated = await message_access.get_message(message.id)
    if updated is None:  # The card vanished concurrently, e.g. with its conversation.
        raise ProposalNotFoundError
    return updated


async def _unclaimed_outcome(proposal_id: str) -> calendar_writes.WriteOutcome:
    """Without a write record nothing was dispatched: the claim precedes every provider call."""
    from db.accessors import calendar_write
    if await calendar_write.get(proposal_id) is None:
        return calendar_writes.WriteOutcome(write_id=proposal_id, status="failed", error_code="calendar_unavailable")
    return calendar_writes.WriteOutcome(write_id=proposal_id, status="unknown", error_code="calendar_write_unknown")


async def _confirm_calendar(message: ChatMessage, *, standing: bool = False) -> ChatMessage:
    from db.accessors import calendar_source, calendar_write
    claimed = await _claimed(message_access.claim_proposal(message.id, **_claim_options("calendar", standing)))
    if claimed is None:
        current = await message_access.get_message(message.id)
        if current and current.proposal_status == "pending" and (not current.context_id or not await context_access.is_live(current.context_id)):
            raise ProposalContextRevokedError
        raise ProposalStateError
    proposal = proposal_view(claimed)
    assert proposal is not None and proposal.calendar is not None
    proposal.standing_approval = standing
    command = proposal.calendar
    outcome: calendar_writes.WriteOutcome | None = None

    async def settle() -> ChatMessage | None:
        try:
            # Without an outcome the confirmation was stopped: the write record says what is known,
            # and a card it leaves unknown is resolved by its check.
            return await _store_calendar(message, proposal, outcome or await _unclaimed_outcome(message.id))
        except ProposalNotFoundError:
            return None

    async with _Ending(message.id, proposal.kind, settle) as ending:
        try:
            context = await context_access.get_context(claimed.context_id) if claimed.context_id else None
            if context is None or context.revoked or context.conversation_id != claimed.conversation_id:
                raise calendar_writes.WriteError("proposal_context_revoked")
            if command.source_id not in json.loads(context.calendar_scope_json):
                raise calendar_writes.WriteError("calendar_out_of_scope", 403)
            entries = await calendar_source.catalog(ids=[command.source_id])
            if not entries or calendar_source.chat_access(*entries[0]) != "writable":
                raise calendar_writes.WriteError("calendar_not_writable", 403)
            source, _ = entries[0]
            if source.connection_ref != command.connection_ref:
                raise calendar_writes.WriteError("reconnect_required")
            outcome = await calendar_writes.execute(command.request(message.id), write_id=message.id)
        except calendar_writes.WriteError as error:
            outcome = calendar_writes.WriteOutcome(write_id=message.id, status="failed", error_code=error.code)
            if error.code == "calendar_write_conflict":
                stored = await calendar_write.get(message.id)
                # A card check may have settled the claim while this confirm was still alive.
                if (stored is not None and stored.request_hash == calendar_write.ABANDONED_REQUEST_HASH
                        and stored.source_id == command.source_id and stored.operation == command.action
                        and stored.status == "not_applied"):
                    outcome = calendar_writes.WriteOutcome(write_id=message.id, status="not_applied", error_code=stored.error_code)
        except Exception as error:
            # The write may already have reached the provider. Never release the card for retry.
            logger.warning("calendar_confirm_failed %s", type(error).__name__)
            outcome = await _unclaimed_outcome(message.id)
    if ending.stored is None:  # The card vanished concurrently, e.g. with its conversation.
        raise ProposalNotFoundError
    return ending.stored


async def recheck_calendar_card(proposal_id: str) -> ChatMessage:
    """Resolve an unknown card, or a running one whose confirm call died after claiming it."""
    message = await _get_proposal(proposal_id)
    proposal = proposal_view(message)
    if proposal is None or proposal.kind != "calendar" or message.proposal_status not in {"unknown", "running"}:
        raise ProposalStateError
    from db.accessors import calendar_write
    if await calendar_write.get(proposal_id) is None:
        if message.proposal_status != "running":
            return await _store_calendar(message, proposal, await _unclaimed_outcome(proposal_id))
        # The confirm died between its card claim and its write claim, or is there right now.
        # Taking the card's write ID settles the card; a confirm that is still alive then finds
        # the ID taken at its own claim and sends nothing. If the confirm won, read its write.
        command = proposal.calendar
        taken = await calendar_write.abandon(proposal_id, source_id=command.source_id, operation=command.action)
        if taken == "abandoned":
            return await _store_calendar(message, proposal, calendar_writes.WriteOutcome(
                write_id=proposal_id, status="not_applied", error_code="calendar_write_not_applied"))
        if taken == "source_gone":
            # The removed calendar took its finished records along: the write may have been
            # applied, so the card must not say otherwise, and nothing is left to check.
            return await _store_calendar(message, proposal, calendar_writes.WriteOutcome(
                write_id=proposal_id, status="failed", error_code="calendar_unavailable"))
    # get() first expires a running record older than 120 s, then checks an unknown one.
    outcome = await calendar_writes.get(proposal_id)
    return await _store_calendar(message, proposal, outcome)


async def _claim_mail_card(proposal_id: str, **targets) -> ChatMessage:
    try:
        claimed = await _claimed(message_access.claim_proposal(proposal_id, **targets))
    except ProviderActionPermissionMissing:
        raise action_capabilities.permission_missing() from None
    except ProviderActionUnsupported:
        raise action_capabilities.unsupported() from None
    except chat_settings.AccountNotGranted:
        raise ProposalContextRevokedError from None
    if claimed is None:
        current = await message_access.get_message(proposal_id)
        if current and current.proposal_status == "pending" and (not current.context_id or not await context_access.is_live(current.context_id)):
            raise ProposalContextRevokedError
        raise ProposalStateError
    return claimed


async def _file_batch(claimed: ChatMessage, proposal: Proposal, command: FilingCommand,
                      filters: mail_access.ProposalSearchFilters | None, permitted: list[str], batch: tuple[str, ...]) -> FilingCommand:
    from db.accessors import user_preference

    result = proposal.result
    assert result is not None
    async with get_session_maker()() as session:
        await user_preference.lock(session)
        matches = await mail_access.proposal_search_ids(filters, ids=batch, session=session) if filters else list(batch)
        destination = await _assign_filing(command, matches, session=session, permitted=permitted) if matches else None
        updated = result.model_copy(deep=True)
        updated.done += len(matches)
        updated.progress.processed += len(batch)
        if updated.search_progress:
            updated.search_progress.skipped += len(batch) - len(matches)
        stored = await message_access.set_proposal_in_session(
            session, claimed.id, proposal_json=proposal.model_copy(update={"result": updated}).model_dump_json(),
            proposal_status="running", expected_statuses=("running",), expected_claimed_at=claimed.claimed_at,
        )
        if stored is None:
            raise ProposalStateError
        await session.commit()
    proposal.result = updated
    if destination is not None:
        if destination.kind == "folder":
            return FilingCommand(folder_id=destination.id)
        return FilingCommand(set_folder=False, add_labels=[destination.id])
    return command


async def _keep_stored_progress(proposal_id: str, proposal: Proposal, claimed_at: datetime | None = None) -> bool | None:
    """Take over the search progress the card has stored when it is ahead of ``proposal``.

    A filing batch commits its mails and the card's count in one transaction
    (:func:`_file_batch`), so the stored card says whether a batch went through whose
    commit was not heard. Returns whether it did: ``True`` when the card was ahead and its
    result was taken over, ``False`` when the card was read and holds no more than ``proposal``.
    A card that cannot be read changes nothing and returns ``None``: whether the batch went
    through is then unknown.
    """
    result = proposal.result
    assert result is not None
    try:
        row = await message_access.get_message(proposal_id)
        if claimed_at is not None and (not row or row.claimed_at != claimed_at or row.proposal_status != "running"):
            raise ProposalStateError
        view = proposal_view(row) if row is not None and row.proposal_status == "running" else None
    except Exception as error:
        # The error or stop that led here goes on as it is, whatever becomes of this read.
        logger.warning("proposal_search_progress_unread %s", type(error).__name__)
        return None
    stored = view.result if view is not None else None
    if stored is not None and stored.progress.processed > result.progress.processed:
        proposal.result = stored
        return True
    return False


async def _confirm_search(proposal_id: str, proposal: Proposal, selected_senders: list[str] | None) -> ChatMessage:
    search = proposal.search
    assert search is not None
    if search.sender_counts is not None:
        selected = set(selected_senders or ())
        if not selected or len(selected) != len(selected_senders or ()) or not selected <= search.sender_counts.keys():
            raise ProposalSelectionError("selection_invalid")
        # Persist only the confirmed selection, in card order, with the first search checkpoint.
        search.sender_counts = {key: n for key, n in search.sender_counts.items() if key in selected}
        search.match_count = sum(search.sender_counts.values())
    elif selected_senders is not None:
        raise ProposalSelectionError("selection_invalid")
    filters = search.filters(proposal.kind)
    claimed = await _claim_mail_card(proposal_id, required_accounts=filters.account_ids)
    if filters.sender_addresses:
        filters = replace(filters, created_before=claimed.claimed_at)
    proposal.result = ProposalResult(search_progress=SearchProgress(total=0))
    return await _run_batches(claimed, proposal, filters.account_ids, filters=filters)


async def _run_batches(claimed: ChatMessage, proposal: Proposal, permitted: list[str], *,
                       filters: mail_access.ProposalSearchFilters | None = None, ids: list[str] | None = None) -> ChatMessage:
    proposal_id = claimed.id
    search = proposal.search
    result = proposal.result
    assert result is not None
    # Freeze membership at confirmation, then recheck it in each batch. Moving a message
    # out of the source cannot shift the next page, and arrivals during execution are left alone.
    progress = result.progress
    # A card previewed with another matcher would act on today's matches, which are not the ones it
    # counted and sampled. It ends as failed without a search; asking again previews the search as
    # it works now.
    current = search is None or search.matcher == mail_access.SEARCH_MATCHER
    if not current:
        result.failed.append(ItemProblem(id=proposal_id, code="search_failed"))
    ids = ids or []
    # Whether the lookup of the matches has answered: with matches, or with an error the result holds.
    looked_up = not current or filters is None
    checkpoint_unreadable = False

    async def recover_checkpoint() -> bool | None:
        nonlocal checkpoint_unreadable
        committed = await _keep_stored_progress(proposal_id, proposal, claimed.claimed_at)
        checkpoint_unreadable = committed is None
        return committed

    async def checkpoint() -> bool:
        try:
            stored = await message_access.set_proposal(
                proposal_id, proposal_json=proposal.model_dump_json(), proposal_status="running",
                expected_statuses=("running",), expected_claimed_at=claimed.claimed_at,
            )
        except (Exception, asyncio.CancelledError) as error:
            # The next provider call has not started. Only previously returned results
            # belong in the final write, even if the checkpoint committed without an answer.
            progress.current_id = None
            if isinstance(error, asyncio.CancelledError):
                raise
            logger.warning("proposal_search_checkpoint_failed %s", type(error).__name__)
            lost()
            return False
        if stored is None:
            raise ProposalStateError
        return True

    async def settle() -> ChatMessage | None:
        if checkpoint_unreadable:
            return None
        result = proposal.result
        assert result is not None
        status = "done" if not result.failed else "partial" if result.done or any(item.outcome for item in result.failed) else "failed"
        return await message_access.set_proposal(proposal_id, proposal_json=proposal.model_dump_json(),
                                                 proposal_status=status, expected_statuses=("running",), expected_claimed_at=claimed.claimed_at)

    def lost() -> None:
        if checkpoint_unreadable:
            return
        # The run broke off outside a batch's own handling: what it did not finish counts as not done.
        result = proposal.result
        assert result is not None
        if not looked_up:
            # Stopped before any match was known: no mail can stand for the break, and without
            # this entry the card would read as a finished search that found nothing.
            result.failed.append(ItemProblem(id=proposal_id, code="interrupted"))
        current_id = result.progress.current_id
        result.progress.current_id = None
        result.failed.extend(ItemProblem(id=id, code="interrupted", outcome="unconfirmed" if id == current_id else None)
                             for id in ids[result.progress.processed:])

    async with (
        _Ending(proposal_id, proposal.kind, settle, lost) as ending,
        gmail_requests.bulk(),
        _reuse_imap_action_connections() as connections,
    ):
        try:
            if filters is not None and current:
                ids = await mail_access.proposal_search_ids(filters)
                looked_up = True
                progress.total = len(ids)
                if ids and not await checkpoint():
                    ids = []
        except Exception as error:
            logger.warning("proposal_search_failed %s", type(error).__name__)
            result.failed.append(ItemProblem(id=proposal_id, code="search_failed"))
            ids = []
            looked_up = True
        command = proposal.filing
        label_lists: dict[str, dict[str, str]] = {}
        folder_lists: dict[str, list[ProviderFolder]] = {}

        async def apply(id: str, result: ProposalResult, mail_targets: set[str]) -> None:
            assert search is not None
            # A sender can acquire a flag or an insight while the preceding mail is in flight.
            matched = True
            if filters and filters.sender_addresses:
                try:
                    matched = bool(await mail_access.proposal_search_ids(filters, ids=[id]))
                    if not matched:
                        progress.skipped += 1
                except Exception as error:
                    logger.warning("proposal_search_recheck_failed %s", type(error).__name__)
                    result.failed.append(ItemProblem(id=id, code="search_failed"))
                    matched = False
            if matched:
                item = ProposalItem(id=id, kind="mail", title="", subtitle="", source_folder=search.folder)
                connections.begin_mail()
                await _apply(item, proposal, result, mail_targets, label_lists, folder_lists, claimed=claimed)
            result.progress.processed += 1
            result.progress.current_id = None

        for batch in batched(ids, SEARCH_BATCH_SIZE if filters else FILING_BATCH_SIZE):
            result = proposal.result
            assert result is not None
            progress = result.progress
            if command is not None:
                try:
                    command = await _file_batch(claimed, proposal, command, filters, permitted, batch)
                    continue
                except ProposalStateError:
                    raise
                except (Exception, asyncio.CancelledError) as error:
                    # The batch commits its mails together with the card's count. However it broke
                    # off (an error or a stop, at that commit or right after it), it may be stored
                    # although its answer never arrived here. So the stored card is read before
                    # anything is written to it again, and a batch it holds stays in the result.
                    checkpoint_unreadable = True
                    committed = await _uninterrupted(recover_checkpoint())
                    if isinstance(error, asyncio.CancelledError):
                        raise
                    logger.warning("proposal_search_batch_failed %s", type(error).__name__)
                    if checkpoint_unreadable:
                        # The database may hold the committed batch. Stop without replacing it
                        # with the older count, even in the final write.
                        break
                    if committed:
                        # The batch went through; a destination it created is found again by name.
                        continue
                    code = "folder_not_found" if isinstance(error, ValueError) else "action_failed"
                    result.failed.extend(ItemProblem(id=id, code=code) for id in batch)
            else:
                assert filters is not None and isinstance(progress, SearchProgress)
                try:
                    matches = set(await mail_access.proposal_search_ids(filters, ids=batch))
                except Exception as error:
                    logger.warning("proposal_search_batch_failed %s", type(error).__name__)
                    result.failed.extend(ItemProblem(id=id, code="search_failed") for id in batch)
                else:
                    mail_targets: set[str] = set()
                    for id in batch:
                        if id not in matches:
                            progress.skipped += 1
                            progress.processed += 1
                            continue
                        # As with a card's own mails, a stop ends the run between two mails, never
                        # inside one: a mail the provider has changed is recorded with its undo ID.
                        progress.current_id = id
                        if not await checkpoint():
                            break
                        await _uninterrupted(apply(id, result, mail_targets))
                    else:
                        if await checkpoint():
                            continue
                    break
            progress.processed += len(batch)
            if not await checkpoint():
                break
    return ending.stored or await _get_proposal(proposal_id)


async def confirm(proposal_id: str, *, selected_ids: list[str], body: str | None = None,
                  task_edit: task_proposals.TaskCreateCommand | None = None,
                  preference_decision: preference_candidates.PreferenceDecision | None = None,
                  skill_edit: SkillEdit | None = None, attachment_ids: Sequence[str] = (),
                  manual_attempt_id: str | None = None, standing: bool = False,
                  acknowledge: str | None = None, selected_senders: list[str] | None = None) -> ChatMessage:
    """Execute a pending card. ``standing`` marks a confirmation made by a standing approval
    instead of a click: every check is the same, the claim also requires the approval, and the
    card records it."""
    message = await _get_proposal(proposal_id)
    proposal = proposal_view(message)
    assert proposal is not None
    if standing and not standing_approval_allowed(proposal):
        raise StandingApprovalRefused
    if proposal.search is not None:
        if (acknowledge != "search" or selected_ids or body is not None or task_edit is not None
                or preference_decision is not None or skill_edit is not None or attachment_ids or manual_attempt_id is not None):
            raise ProposalSelectionError("selection_invalid")
        # A dropped confirmation response must not interrupt provider writes or lose their results.
        return await _uninterrupted(_confirm_search(proposal_id, proposal, selected_senders))
    if selected_senders is not None:
        raise ProposalSelectionError("selection_invalid")
    if proposal.kind in TRASH_DELETE_KINDS:
        # A destructive kind needs an explicit acknowledgement of that kind, so the confirmation
        # payload of an older client that does not know the kind is refused here.
        if acknowledge != proposal.kind:
            raise ProposalSelectionError("acknowledge_required")
    elif acknowledge is not None:
        raise ProposalSelectionError("selection_invalid")
    if manual_attempt_id is not None:
        if standing or selected_ids or body is not None or task_edit or preference_decision or skill_edit or attachment_ids:
            raise ProposalSelectionError("selection_invalid")
        return await _uninterrupted(_complete_link(message, proposal, manual_attempt_id))
    if proposal.kind == 'skill':
        if selected_ids or body is not None or task_edit is not None or preference_decision is not None:
            raise ProposalSelectionError('selection_invalid')
        return await _confirm_skill(message, skill_edit)
    if skill_edit is not None:
        raise ProposalSelectionError('selection_invalid')
    if proposal.kind == 'preference':
        if selected_ids or body is not None or task_edit is not None or preference_decision is None:
            raise ProposalSelectionError('selection_invalid')
        return await preference_candidates.confirm(proposal_id, preference_decision)
    if preference_decision is not None:
        raise ProposalSelectionError('selection_invalid')
    if proposal.kind == 'google_task':
        if selected_ids or body is not None or task_edit is not None:
            raise ProposalSelectionError('selection_invalid')
        return await _google_task_card(message, proposal, standing=standing)
    if proposal.kind == 'calendar':
        if selected_ids or body is not None or task_edit is not None:
            raise ProposalSelectionError('selection_invalid')
        return await _confirm_calendar(message, standing=standing)
    if proposal.kind == 'task':
        if selected_ids or body is not None:
            raise ProposalSelectionError('selection_invalid')
        return await _confirm_task(message, task_edit, standing=standing)
    if proposal.kind == 'filing':
        if body is not None or task_edit is not None:
            raise ProposalSelectionError('selection_invalid')
        return await _uninterrupted(_confirm_filing(message, selected_ids, standing=standing))
    if proposal.kind == 'rule':
        if selected_ids or body is not None or task_edit is not None or attachment_ids:
            raise ProposalSelectionError('selection_invalid')
        return await _confirm_rule(message)
    if proposal.kind == 'routine':
        if selected_ids or body is not None or task_edit is not None or attachment_ids:
            raise ProposalSelectionError('selection_invalid')
        return await _confirm_routine(message)
    if proposal.kind in PROVIDER_DESTINATION_ACTIONS:
        if selected_ids or body is not None or task_edit is not None:
            raise ProposalSelectionError('selection_invalid')
        return await _confirm_provider_destination(message, proposal, standing=standing)
    if proposal.kind == 'destination_rename':
        if selected_ids or body is not None or task_edit is not None:
            raise ProposalSelectionError('selection_invalid')
        return await _confirm_destination_rename(message, standing=standing)
    if proposal.kind == 'destination_delete':
        if selected_ids or body is not None or task_edit is not None:
            raise ProposalSelectionError('selection_invalid')
        return await _confirm_destination_delete(message, standing=standing)
    if task_edit is not None:
        raise ProposalSelectionError('selection_invalid')
    work = _confirm_items(proposal_id, proposal, selected_ids, body, attachment_ids, standing)
    # A click authorizes the whole selection. Stopping a streamed standing approval still
    # stops between items, and a send retains its separate uncertain-delivery handling.
    if standing or proposal.kind == "send":
        return await work
    return await _uninterrupted(work)


async def _confirm_items(proposal_id: str, proposal: Proposal, selected_ids: list[str], body: str | None,
                         attachment_ids: Sequence[str], standing: bool) -> ChatMessage:
    selected = set(selected_ids)
    if not selected.issubset({item.id for item in proposal.items}):
        raise ProposalSelectionError("selection_invalid")
    if proposal.kind != "send" and not selected:
        raise ProposalSelectionError("selection_empty")
    attachment_selection: set[str] = set()
    if proposal.kind == 'send' and proposal.draft:
        attachment_selection = set(attachment_ids)
        if not attachment_selection.issubset({attachment.id for attachment in proposal.draft.attachments}):
            raise ProposalSelectionError("selection_invalid")
    required_accounts, mail_ids = set(), set()
    if proposal.kind == 'send' and proposal.draft:
        required_accounts.add(proposal.draft.account_id)
        if proposal.draft.reply_to_message_id:
            mail_ids.add(proposal.draft.reply_to_message_id)
    elif proposal.kind == 'unsubscribe':
        required_accounts.update(id.partition('|')[0] for id in selected)
    else:
        mail_ids = selected
    claimed = await _claim_mail_card(proposal_id, required_accounts=required_accounts, mail_ids=mail_ids,
                                     label_write=proposal.kind if proposal.kind in MAIL_ACTION_FOLDERS else None,
                                     **_claim_options(proposal.kind, standing))
    read_failure: quotes.QuoteReadError | ProposalSelectionError | None = None
    result = ProposalResult()
    proposal.result = result
    proposal.standing_approval = standing
    status = "failed"

    def outcome() -> str:
        if not result.failed:
            return "done"
        if result.done or result.manual or any(item.outcome == "unconfirmed" for item in result.failed):
            return "partial"
        return "failed"

    async def settle() -> ChatMessage | None:
        if read_failure is not None:
            return await _reopen_send_card(claimed, claimed.proposal_json)
        if any(problem.code == "attachment_reread_required" for problem in result.failed):
            pending = proposal_view(claimed)
            assert pending is not None
            pending.result = result
            return await _reopen_send_card(claimed, pending.model_dump_json())
        stored = await message_access.set_proposal(proposal_id, proposal_json=proposal.model_dump_json(), proposal_status=status,
                                                   expected_statuses=("running",), expected_claimed_at=claimed.claimed_at)
        if stored is None:
            raise ProposalStateError
        # The card left the pending state: its browser uploads are released, sent or not.
        await draft_attachment_access.delete_for_proposal(proposal_id)
        return stored

    def lost() -> None:
        nonlocal status
        if proposal.kind != "send":
            # Only the item under way has an uncertain outcome. Preserve the existing
            # interrupted entries for the unstarted tail of a stopped standing approval.
            progress = result.item_progress
            if progress is not None:
                result.failed.extend(ItemProblem(id=item.id, code="interrupted",
                    outcome="unconfirmed" if item.id == progress.current_id else None)
                    for item in items[progress.processed:])
                progress.current_id = None
            status = outcome()
        elif not result.done and not result.failed:
            # The provider may already hold the mail: the card ends with an outcome that is unknown.
            result.failed.append(ItemProblem(id="draft", code="send_unconfirmed"))

    # The card must not stay claimed, nor a result be lost, when the stop arrives a second time.
    async with (
        _Ending(proposal_id, proposal.kind, settle, lost) as ending,
        gmail_requests.bulk(),
        _reuse_imap_action_connections() as connections,
    ):
        items = _select_items(proposal, selected)
        if proposal.kind == "send":
            # A reread or an upload may have updated the card since the initial selection check.
            current = proposal_view(claimed)
            assert current is not None
            proposal.draft = current.draft
            assert proposal.draft is not None
            if not attachment_selection.issubset({file.id for file in proposal.draft.attachments}):
                read_failure = ProposalSelectionError("attachment_selection_changed")
            else:
                if body is not None:
                    proposal.draft.body = body
                for attachment in proposal.draft.attachments:
                    attachment.selected = attachment.id in attachment_selection
                try:
                    await _send(proposal.draft, result)
                except quotes.QuoteReadError as error:
                    read_failure = error
        else:
            mail_targets: set[str] = set()
            label_lists: dict[str, dict[str, str]] = {}
            folder_lists: dict[str, list[ProviderFolder]] = {}

            progress = result.item_progress = ItemProgress(total=len(items))
            # Each checkpoint stores the preceding outcome and identifies the only item
            # that could be in flight if the process exits before the next checkpoint.
            async def apply(item: ProposalItem, *, first: bool) -> None:
                progress.current_id = item.id
                await _checkpoint(claimed, result, initial=proposal.model_dump_json() if first else None)
                connections.begin_mail()
                await _apply(item, proposal, result, mail_targets, label_lists, folder_lists, claimed=claimed)
                # A delivered unsubscribe has already advanced before its archive work.
                if progress.current_id is not None:
                    progress.processed += 1
                    progress.current_id = None

            try:
                for index, item in enumerate(items):
                    await _uninterrupted(apply(item, first=index == 0))
                await _checkpoint(claimed, result)
            except _CheckpointError:
                # A checkpoint failure never starts another provider action.
                progress.current_id = None
                result.failed.append(ItemProblem(id=proposal_id, code="interrupted"))
        status = outcome()
    assert ending.stored is not None
    if read_failure is not None:
        if ending.stored.proposal_status != "pending":
            raise ProposalStateError
        raise read_failure
    return ending.stored


async def _uninterrupted[T](work: Coroutine[Any, Any, T]) -> T:
    """Run ``work`` to its end even if the caller is cancelled meanwhile, then pass the cancellation on.

    An explicit stop can cancel a turn while it confirms a card under a standing approval.
    """
    task = asyncio.ensure_future(work)
    cancelled = False
    while True:
        try:
            value = await asyncio.shield(task)
            break
        except asyncio.CancelledError:
            if task.cancelled():
                raise
            cancelled = True
    if cancelled:
        raise asyncio.CancelledError
    return value


async def _claimed[T](claim: Coroutine[Any, Any, T]) -> T:
    """Run a claim that commits on its own to its end and hand back its answer, even if the caller
    is cancelled meanwhile.

    A cancellation that arrives while the claim commits must not leave a card ``running`` that no
    code ends. It is delivered at the caller's next await instead. After a successful claim that
    await lies inside the caller's :class:`_Ending` block, which ends the card.
    """
    task = asyncio.ensure_future(claim)
    caller = asyncio.current_task()
    assert caller is not None
    stops = 0
    try:
        while True:
            try:
                return await asyncio.shield(task)
            except asyncio.CancelledError:
                if task.cancelled():
                    raise
                stops += 1
    finally:
        for _ in range(stops):
            # Hand each request back unchanged, so a time limit around the caller still counts its own.
            caller.uncancel()
            caller.cancel()


class _Ending:
    """The one way a card leaves ``running`` after its claim was committed on its own.

    Every confirmation path that commits its claim before the effect (send, draft save, serial
    mail actions, unsubscribe and its manual step, search, provider folders and labels, calendar,
    Google Tasks) does the rest inside ``async with _Ending(...)``. A path that keeps claim, effect
    and result in one transaction needs none: its rollback restores the pending card.

    ``write`` stores the card's final state from what the path holds at that moment and returns
    the stored row. It runs on every way out of the block: after the work, after an error and
    after a cancellation. For the last two ``lost`` first records, in the path's own result, that
    the outcome is unknown. The write runs to its end even when the request is cancelled again
    meanwhile. It is tried once and never again: a write that reports a failure may have gone
    through all the same, and the card it settled or reopened may be claimed again by then, so a
    second write could change the card of another request. A failed write is logged; a card it
    leaves ``running`` can be recovered after the claiming process exits. While it is still running,
    the web app shows the unknown outcome hint after 15 minutes.

    The write can only store what the path holds, so a path keeps that current while it works:
    it records each undo ID as soon as its provider action has succeeded, not after the whole
    run, and a path that commits progress to the card on the way (a filing search) reads the
    card back when a commit broke off without an answer, before it writes to the card again.
    """

    def __init__(self, proposal_id: str, kind: str, write: Callable[[], Awaitable[ChatMessage | None]],
                 lost: Callable[[], None] | None = None) -> None:
        self._proposal_id, self._kind, self._write, self._lost = proposal_id, kind, write, lost
        self.stored: ChatMessage | None = None

    async def __aenter__(self) -> "_Ending":
        return self

    async def __aexit__(self, error_type, error, traceback) -> None:
        try:
            self.stored = await _uninterrupted(self._end(lost=error is not None))
        except Exception:
            # The failed write is logged. An error or cancellation of the work itself goes on as it is.
            if error is None:
                raise

    async def _end(self, *, lost: bool) -> ChatMessage | None:
        if lost and self._lost is not None:
            self._lost()
        try:
            return await self._write()
        except Exception as failure:
            logger.error("proposal_end_failed proposal=%s kind=%s error=%s",
                         self._proposal_id, self._kind, type(failure).__name__)
            raise


async def confirm_by_standing_approval(message: ChatMessage) -> ChatMessage:
    """Confirm a card the turn has just stored when the owner approved its kind once for all.

    Called only from the owner's own chat turn, right after the tool stored the pending card. It
    runs :func:`confirm` with everything the card offers and no edits, so the claim, the grant,
    scope, capability, version and conflict checks and the stored result are those of a click.
    Returns the card as it stands afterwards. It stays pending, for the owner to confirm or
    cancel, when no approval applies or the approvals cannot be read, the kind or card may never
    be approved, or the claim or a check refused it (a revoked turn context, a withdrawn grant or
    approval, a version conflict).
    Nothing is retried.
    """
    proposal = proposal_view(message)
    if proposal is None or message.proposal_status != "pending" or not standing_approval_allowed(proposal):
        return message
    try:
        approved = (await approval_access.state()).kinds
    except Exception as error:
        # Unreadable approvals are no approval: the card waits for the owner's click.
        logger.warning("standing_approval=unreadable kind=%s error=%s", proposal.kind, type(error).__name__)
        return message
    if proposal.kind not in approved:
        return message
    selected = [item.id for item in proposal.items] if proposal.kind in MAIL_ACTION_FOLDERS or proposal.kind == "filing" else []
    try:
        confirmed = await confirm(message.id, selected_ids=selected, standing=True)
    except (ProposalNotFoundError, ProposalStateError, ProposalContextRevokedError, ProposalSelectionError, StandingApprovalRefused) as error:
        logger.info("standing_approval=refused kind=%s reason=%s", proposal.kind, type(error).__name__)
    except HTTPException as error:
        # A refusal a click would have answered with this status; the card is still pending.
        logger.info("standing_approval=refused kind=%s status=%s", proposal.kind, error.status_code)
    except Exception as error:
        logger.warning("standing_approval=failed kind=%s error=%s", proposal.kind, type(error).__name__)
    else:
        logger.info("standing_approval=executed kind=%s status=%s", proposal.kind, confirmed.proposal_status)
        return confirmed
    return await message_access.get_message(message.id) or message
