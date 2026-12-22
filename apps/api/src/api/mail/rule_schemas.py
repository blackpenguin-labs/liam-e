"""Validated rule inputs shared by the browser and chat."""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from db.models.mail_message import PROVIDER_FOLDER, folder_key_within_limit, stored_provider_destination_name


class NewFilingDestination(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120, pattern=r"^[^\x00]+$")]
    kind: Literal["folder", "label"]


class RuleFields(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=120)
    account_id: str | None = None
    sender_address: str = Field(default="", max_length=320)
    sender_domain: str = Field(default="", max_length=255)
    subject_contains: str = Field(default="", max_length=200)
    recipient: str = Field(default="", max_length=320)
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

    @model_validator(mode="after")
    def check_rule(self):
        self.label_ids = list(dict.fromkeys(self.label_ids))
        self.name = self.name.strip()
        self.sender_address = self.sender_address.strip().casefold()
        self.sender_domain = self.sender_domain.strip().lstrip("@").casefold()
        self.subject_contains = self.subject_contains.strip()
        self.recipient = self.recipient.strip().casefold()
        self.provider_folder_name = stored_provider_destination_name(self.provider_folder_name.strip())
        self.provider_label_name = stored_provider_destination_name(self.provider_label_name.strip())
        if not self.name or not any((self.account_id, self.sender_address, self.sender_domain, self.subject_contains, self.recipient)):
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
        if self.sender_address and ("@" not in self.sender_address or any(c.isspace() for c in self.sender_address)):
            raise ValueError("Invalid sender")
        if self.sender_domain and ("@" in self.sender_domain or any(c.isspace() for c in self.sender_domain)):
            raise ValueError("Invalid domain")
        if self.recipient and ("@" not in self.recipient or any(c.isspace() for c in self.recipient)):
            raise ValueError("Invalid recipient")
        return self

    def has_action(self) -> bool:
        return bool(self.folder_id or self.label_ids or self.mark_read or self.mark_unread or self.archive
                    or self.trash or self.flag or self.provider_folder or self.provider_label_id)

    def values(self) -> dict:
        return self.model_dump(include=set(RuleFields.model_fields))


class RuleIn(RuleFields):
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
