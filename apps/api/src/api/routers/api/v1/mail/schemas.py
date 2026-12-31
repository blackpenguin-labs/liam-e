"""Response schemas for the indexed inbox."""

from datetime import date, datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from api.mail.actions import ActionKind
from api.mail.insights import InsightFollowup
from api.mail.replies import ReplyPreview


class AttachmentOut(BaseModel):
    name: str
    size: int
    content_type: str


class MessageListItemOut(BaseModel):
    id: str
    account_id: str
    folder: str = Field(description="The indexed folder key: a built-in folder or PROVIDER: plus the Graph folder ID or IMAP wire name (#361). List items reach only browser callers for named folders, because the list filter refuses PROVIDER: keys to agent callers.")
    imported_read_only: bool = Field(default=False, description="Provider spam or trash for the browser's plain-text reader only.")
    provider_actions_read_only: bool = Field(default=False, description="Whether provider mutations are unavailable for this indexed message.")
    color_index: int
    subject: str
    sender_name: str
    sender_address: str
    snippet: str
    internal_date: datetime | None
    is_read: bool
    is_flagged: bool
    has_attachments: bool
    deadline: date | None
    needs_reply: bool
    app_folder_id: str | None = None
    app_label_ids: list[str] = Field(default_factory=list)


class InsightOut(BaseModel):
    points: list[str]
    deadline: date | None
    needs_reply: bool
    followups: list[InsightFollowup] = Field(description="Follow-up action keys from a fixed catalogue; free text is never returned.")
    model: str
    created_at: datetime


class MessageHeaderOut(BaseModel):
    name: str
    value: str


class MessageOriginalOut(BaseModel):
    headers: list[MessageHeaderOut]
    source: str
    truncated: bool


class MessageHtmlOut(BaseModel):
    html: str | None


# The folder category of one message. The detail returns it instead of a raw PROVIDER: key, which
# names a private per-account mailbox and must not reach any caller.
FolderCategory = Literal["inbox", "archive", "sent", "trash", "spam", "named"]


class MessageDetailOut(MessageListItemOut):
    folder: FolderCategory = Field(description="Folder category of the message: inbox, archive, sent, trash, spam, or named for a named provider folder whose raw key stays private. Enough for the reader to hide the actions the backend refuses in a named folder.")
    local_reference_only: bool = False
    reply: ReplyPreview | None = None
    to: list[str]
    cc: list[str]
    body_text: str
    attachments: list[AttachmentOut]
    thread_id: str
    can_unsubscribe: bool
    can_show_original: bool
    chat_reference: bool = Field(default=True, description="Whether chat may use this mail as its reference; false for local references and unverified connector mail.")


class MessagePageOut(BaseModel):
    items: list[MessageListItemOut]
    next_cursor: str | None


class MessageActionIn(BaseModel):
    kind: ActionKind


class MessageActionOut(BaseModel):
    action_id: str
    message: MessageListItemOut


class ProviderRateLimitDetail(BaseModel):
    code: Literal["provider_rate_limited"]
    message: str
    retryable: bool


class ProviderRateLimitOut(BaseModel):
    detail: ProviderRateLimitDetail


class BulkMessageActionIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    message_ids: list[str] = Field(min_length=1, max_length=100)
    kind: Literal["archive", "trash", "spam", "mark_read", "mark_unread"]

    @field_validator("message_ids")
    @classmethod
    def unique_ids(cls, value: list[str]) -> list[str]:
        if len(set(value)) != len(value):
            raise ValueError("Duplicate message IDs")
        return value


class BulkMessageActionResult(BaseModel):
    message_id: str
    status: Literal["done", "not_found", "unsupported", "failed", "partial"]
    reconciled: bool = Field(default=False, exclude_if=lambda flag: not flag)
    retryable: bool = Field(default=False, exclude_if=lambda flag: not flag)
    folder: Literal["INBOX", "TRASH", "ARCHIVE", "SPAM"] | None = None
    action_id: str | None = None
    message: MessageListItemOut | None = None
    error_code: str | None = Field(default=None, exclude_if=lambda code: code is None)


class BulkMessageActionOut(BaseModel):
    results: list[BulkMessageActionResult]


class UndoIn(BaseModel):
    action_ids: list[str] = Field(min_length=1, max_length=200)


class UndoOut(BaseModel):
    restored: list[str]
    expired: list[str]
    skipped: list[str]
    failed: list[str]
    error_code: str | None = Field(default=None, exclude_if=lambda code: code is None)
    unsupported: list[str] = Field(default_factory=list, exclude_if=lambda ids: not ids)
    retryable: list[str] = Field(default_factory=list, exclude_if=lambda ids: not ids)
    unconfirmed: list[str] = Field(default_factory=list, exclude_if=lambda ids: not ids)
