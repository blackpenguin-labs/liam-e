"""Validated rule inputs shared by the browser and chat."""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator, model_validator

from api.mail.rule_patterns import valid_sender_address_pattern, valid_sender_domain_pattern
from db.models.mail_message import PROVIDER_FOLDER, folder_key_within_limit, stored_provider_destination_name
from db.models.mail_rule import CONDITION_FIELDS, condition_values


class NewFilingDestination(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120, pattern=r"^[^\x00]+$")]
    kind: Literal["folder", "label"]


Addresses = Annotated[list[Annotated[str, Field(max_length=320)]], Field(max_length=20)]
Domains = Annotated[list[Annotated[str, Field(max_length=255)]], Field(max_length=20)]
Subjects = Annotated[list[Annotated[str, Field(max_length=200)]], Field(max_length=20)]


class RuleFields(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=120)
    account_id: str | None = None
    sender_address: Addresses = Field(default_factory=list)
    sender_domain: Domains = Field(default_factory=list)
    subject_contains: Subjects = Field(default_factory=list)
    recipient: Addresses = Field(default_factory=list)
    except_sender_address: Addresses = Field(default_factory=list)
    except_sender_domain: Domains = Field(default_factory=list)
    except_subject_contains: Subjects = Field(default_factory=list)
    except_recipient: Addresses = Field(default_factory=list)
    newsletter: bool = False
    folder_id: str | None = None
    label_ids: list[Annotated[str, Field(min_length=1, max_length=100)]] = Field(default_factory=list, max_length=20)
    mark_read: bool = False
    mark_unread: bool = False
    archive: bool = False
    trash: bool = False
    flag: bool = False
    # A named provider folder (Outlook, IMAP) as its key, and one Gmail label by id; each binds the
    # rule to exactly one account. The display names carry no length limit here: they are
    # shortened to the shared bound (MAX_PROVIDER_DESTINATION_NAME_CHARS) when the rule is stored,
    # so no destination is unsaveable because of its name length.
    provider_folder: str | None = Field(default=None, max_length=2100)
    provider_folder_name: str = ""
    provider_label_id: str | None = Field(default=None, max_length=100)
    provider_label_name: str = ""
    position: int = 0
    is_active: bool = True

    @field_validator(*CONDITION_FIELDS, mode="before")
    @classmethod
    def legacy_condition(cls, value):
        # Also applies to both halves of a pending rule card from before the migration.
        return condition_values(value)

    @field_validator(*CONDITION_FIELDS, *("except_" + key for key in CONDITION_FIELDS))
    @classmethod
    def normalize_conditions(cls, values, info):
        key = info.field_name.removeprefix("except_")
        result = []
        for value in values:
            value = value.strip()
            if key != "subject_contains":
                value = value.casefold()
                if key == "sender_domain":
                    value = value.lstrip("@")
                valid_at = "@" not in value if key == "sender_domain" else "@" in value
                if not valid_at or any(c.isspace() for c in value):
                    raise ValueError("Invalid address or domain")
            if not value or "\x00" in value:
                raise ValueError("Invalid condition")
            result.append(value)
        return list(dict.fromkeys(result))

    @model_validator(mode="after")
    def check_rule(self):
        self.label_ids = list(dict.fromkeys(self.label_ids))
        self.name = self.name.strip()
        self.provider_folder_name = stored_provider_destination_name(self.provider_folder_name.strip())
        self.provider_label_name = stored_provider_destination_name(self.provider_label_name.strip())
        if not self.name or not any((self.account_id, self.newsletter, self.sender_address, self.sender_domain, self.subject_contains, self.recipient)):
            raise ValueError("A name and at least one condition are required")
        if self.mark_read and self.mark_unread:
            raise ValueError("Choose one read action")
        if self.provider_folder and self.provider_label_id:
            raise ValueError("Choose one provider destination")
        # A display name without its key is meaningless; the server takes the name from the
        # account's live inventory when it saves, so a caller-supplied name never stays stored.
        if not self.provider_folder:
            self.provider_folder_name = ""
        if not self.provider_label_id:
            self.provider_label_name = ""
        if sum(bool(value) for value in (self.archive, self.trash, self.provider_folder)) > 1:
            raise ValueError("Choose one moving action")
        if self.provider_folder and not (self.provider_folder.startswith(PROVIDER_FOLDER)
                                          and folder_key_within_limit(self.provider_folder)):
            raise ValueError("Invalid provider folder")
        if (self.provider_folder or self.provider_label_id) and not self.account_id:
            # A provider destination belongs to exactly one account.
            raise ValueError("A provider destination needs one account")
        return self

    def has_action(self) -> bool:
        return bool(self.folder_id or self.label_ids or self.mark_read or self.mark_unread or self.archive
                    or self.trash or self.flag or self.provider_folder or self.provider_label_id)

    def values(self) -> dict:
        return self.model_dump(include=set(RuleFields.model_fields))

    def validate_sender_patterns(self) -> None:
        if not all(map(valid_sender_address_pattern, self.sender_address + self.except_sender_address)):
            raise ValueError("A sender address placeholder needs a literal address character")
        if not all(map(valid_sender_domain_pattern, self.sender_domain + self.except_sender_domain)):
            raise ValueError("A sender domain placeholder must be a leading *. followed by a domain")


class RuleIn(RuleFields):
    @model_validator(mode="after")
    def check_sender_patterns(self):
        self.validate_sender_patterns()
        return self

    @model_validator(mode="after")
    def require_action(self):
        if not self.has_action():
            raise ValueError("An action is required")
        return self


class RuleUpdate(RuleIn):
    expected_version: int = Field(ge=1)


class RuleSnapshot(RuleFields):
    """The saved rule may be paused without a target after its last label was deleted."""

    id: str = Field(min_length=1)
    version: int = Field(ge=1)


class RuleCommand(RuleFields):
    """Old rule cards are creates. Only the server supplies the previous snapshot."""

    model_config = ConfigDict(from_attributes=True)
    action: Literal["create", "update", "pause", "resume", "delete"] = "create"
    previous: RuleSnapshot | None = None
    new_destination: NewFilingDestination | None = None

    @model_validator(mode="after")
    def check_command(self):
        if (self.action == "create") != (self.previous is None):
            raise ValueError("A change needs the saved rule")
        if self.new_destination:
            if self.action != "create" or (self.new_destination.kind == "folder" and self.folder_id):
                raise ValueError("Invalid new destination")
            if self.new_destination.kind == "label" and len(self.label_ids) >= 20:
                raise ValueError("Too many labels")
        elif self.action != "delete" and not self.has_action():
            raise ValueError("An action is required")
        if self.previous:
            expected = self.previous.values()
            if self.action in ("pause", "resume"):
                expected["is_active"] = self.action == "resume"
            if self.action == "update":
                if self.is_active != self.previous.is_active:
                    raise ValueError("Use pause or resume")
            elif self.values() != expected:
                raise ValueError("Unexpected rule edits")
        return self
