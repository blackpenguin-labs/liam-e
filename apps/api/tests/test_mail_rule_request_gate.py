"""Table-driven phrases for the propose_rule gate.

The server only checks that the current stored user message mentions a rule: a word ending in
"Regel"/"Regeln" or "rule"/"rules", case-insensitive (docs/agents/mail-filing-and-rules.md).
Whether the message asks for a rule, only asks about one or refuses one is the model's decision —
the system prompt tells it to call propose_rule only for an explicit request in the current user
message. Every request phrasing named in the issue is exercised through propose_rule itself and
must return a pending card; the unit suite replaces the database accessors behind the gate, and
the live-Postgres suite (packages/py/db/tests/test_mail_filing_chat_pg.py) covers role,
conversation and context of the stored message.
"""

import json
import time
from datetime import date
from types import SimpleNamespace

import pytest

from api.mail.agent_tools import TurnContext, _mentions_rule, execute_tool

pytestmark = pytest.mark.anyio

ACCOUNT_ID = "acc-1"
FOLDER_ID = "folder-1"
CONVERSATION_ID = "conv-1"
CONTEXT_ID = "ctx-1"
MESSAGE_ID = "msg-1"

ACCEPTED = [
    # Every request phrasing named in the issue, in German and English.
    "Erstelle eine Regel für Newsletter",
    "Erstelle eine neue Regel",
    "Lege bitte eine Regel an",
    "Leg eine Regel an",
    "Leg eine Regel an: Mails von news@example.org in den Ordner Newsletter",
    "Kannst du eine Regel anlegen, die Newsletter in den Ordner Newsletter verschiebt?",
    "Kannst du eine Regel anlegen?",
    "Ich möchte eine Regel",
    "Erstelle für Yahoo eine Regel",
    "Erstelle zwei Regeln",
    "Erstelle eine Regel, die nicht gelesene Mails archiviert",
    "Can you create a rule that files newsletters?",
    "Can you create a rule for newsletters?",
    "Can you create a rule?",
    "Create a new rule",
    "Create a rule",
    "Create a rule for Yahoo",
    "Create a rule for these messages",
    "Create two rules",
    "Create a rule that does not touch invoices",
    "Create a rule that doesn't touch invoices.",
    "Create a rule that doesn’t touch invoices.",
    "I want a rule that files newsletters",
    "I want a rule for Yahoo",
    # Further direct requests in both languages.
    "Erstelle mir eine Regel",
    "Erstelle Regel",
    "Bitte erstelle eine Regel",
    "Ich möchte eine Regel anlegen",
    "Richte eine Regel ein",
    "Kannst du mir bitte eine Regel anlegen?",
    "Kannst du zwei Regeln anlegen?",
    "Könntest du eine Regel erstellen?",
    "Create me a rule",
    "Make a rule",
    "Add a rule",
    "Set up a rule",
    "Please create a rule",
    "Please set up a rule for Yahoo",
    "Create rule",
    "I want to create a rule",
    "I'd like to create a rule",
    "I need a rule",
    "Would you create a rule for me?",
    "Could you please set up a new rule?",
]

# A message that mentions a rule but only asks about rules or refuses one still passes the server
# gate: the server does not parse sentences, the model decides not to propose (system prompt).
MENTION_ONLY = [
    "Welche Regeln habe ich?",
    "What does the rule in this mail say?",
    "What rules do I have?",
    "Kannst du eine Regel erklären?",
    "Erstelle keine Regel",
    "Don't create a rule",
    "Erstelle für Yahoo keine Regel",
    "Erstelle bitte für Yahoo keine neue Regel",
    "Erstelle für example.org keine Regel.",
    "Lege eine Regel nicht an",
    "Leg die Regel nicht an",
    "Lege eine Regel für die Newsletter bitte nicht an.",
    "Regel erstellen? Was macht das?",
    "Richte eine Regel ein? Was macht das?",
    "Create a rule? What does that option do?",
    "Create a rule for example.org? What does that option do?",
    "Create a rule that moves newsletters? What does that option do?",
    "Can you create a rule in this app, or do I have to do it in Settings?",
    "Kannst du eine Regel in dieser App erstellen, oder muss ich das in den Einstellungen?",
    "Create a rule that does not touch invoices — actually don't create anything yet.",
]

REFUSED = [
    # No rule word at all: the gate refuses before the model is involved.
    "Summarize my email",
    "Create a summary of my inbox",
    "Erstelle eine Zusammenfassung",
    "Lege die Mail in den Ordner Newsletter",
    "File this mail into the newsletter folder",
    "Hi, wie geht es dir?",
    "Create a task for tomorrow",
]


@pytest.fixture
def stored_user_message(monkeypatch):
    """The propose_rule gate reads the current stored user message of the same conversation and
    context; the unit suite replaces the database accessors and the proposal store behind it."""
    message = SimpleNamespace(id=MESSAGE_ID, role="user", conversation_id=CONVERSATION_ID,
                              context_id=CONTEXT_ID, content="")
    card = SimpleNamespace(id="proposal-1", role="proposal", conversation_id=CONVERSATION_ID,
                           context_id=CONTEXT_ID, proposal_status="pending", proposal_json="{}")

    async def get_message(message_id):
        return message if message_id == MESSAGE_ID else None

    async def is_live(context_id):
        return context_id == CONTEXT_ID

    async def list_accounts():
        return [SimpleNamespace(id=ACCOUNT_ID, is_active=True)]

    async def list_destinations():
        return [SimpleNamespace(id=FOLDER_ID, kind="folder")]

    async def create_proposal(conversation_id, proposal, *, context_id=None, extras_json=""):
        assert conversation_id == CONVERSATION_ID and context_id == CONTEXT_ID
        card.proposal_json = proposal.model_dump_json()
        return card

    async def confirm_by_standing_approval(row):
        return row

    monkeypatch.setattr("db.accessors.chat_message.get_message", get_message)
    monkeypatch.setattr("db.accessors.chat_context.is_live", is_live)
    monkeypatch.setattr("db.accessors.mail_account.list_accounts", list_accounts)
    monkeypatch.setattr("db.accessors.mail_filing.list_destinations", list_destinations)
    monkeypatch.setattr("api.mail.proposals.create_proposal", create_proposal)
    monkeypatch.setattr("api.mail.proposals.confirm_by_standing_approval", confirm_by_standing_approval)
    monkeypatch.setattr("api.mail.proposals.proposal_view", lambda row: None)
    return message


def _context() -> TurnContext:
    return TurnContext(conversation_id=CONVERSATION_ID, account_id=ACCOUNT_ID, today=date(2026, 12, 22),
                       account_ids=[ACCOUNT_ID], context_id=CONTEXT_ID, source_message_id=MESSAGE_ID)


def _rule_arguments() -> dict:
    return {"name": "Newsletter", "account_id": ACCOUNT_ID, "sender_domain": "example.org",
            "folder_id": FOLDER_ID, "reason": "Aus dem Chat"}


@pytest.mark.parametrize("phrase", ACCEPTED)
async def test_request_phrasing_returns_a_pending_rule_card(stored_user_message, phrase):
    stored_user_message.content = phrase
    outcome = await execute_tool("propose_rule", _rule_arguments(), _context())
    assert outcome.proposal_message is not None
    assert outcome.proposal_message.proposal_status == "pending"
    assert json.loads(outcome.content)["status"] == "pending"


@pytest.mark.parametrize(("fields", "valid"), [
    ({"sender_domain": ["*.example.org"], "except_sender_address": ["billing@*"]}, True),
    ({"sender_domain": ["news.*.example.org"]}, False),
    ({"except_sender_address": ["*@*"]}, False),
])
async def test_chat_rule_sender_patterns_use_editor_validation(stored_user_message, fields, valid):
    stored_user_message.content = "Create a rule"
    outcome = await execute_tool("propose_rule", _rule_arguments() | fields, _context())
    if valid:
        assert outcome.proposal_message.proposal_status == "pending"
        rule = json.loads(outcome.proposal_message.proposal_json)["rule"]
        assert {field: rule[field] for field in fields} == fields
    else:
        assert outcome.proposal_message is None
        assert json.loads(outcome.content)["error"] == "rule_invalid"


@pytest.mark.parametrize("phrase", MENTION_ONLY)
def test_message_with_rule_word_passes_gate(phrase):
    assert _mentions_rule(phrase)


@pytest.mark.parametrize("phrase", REFUSED)
def test_message_without_rule_word_is_refused(phrase):
    assert not _mentions_rule(phrase)


def test_long_word_without_rule_ending_matches_in_linear_time():
    # One 8,000-character word without a rule ending: a leading \w* in the pattern would make the
    # search quadratic, the shipped pattern stays linear.
    word = "r" * 8000
    start = time.perf_counter()
    assert not _mentions_rule(word)
    assert time.perf_counter() - start < 0.5
    assert _mentions_rule("x" * 7999 + "Regel")


def test_system_prompt_restricts_propose_rule_to_an_explicit_request():
    """The system prompt says plainly: call propose_rule only for an explicit request in the
    current user message — a question about rules or a refusal is not a request."""
    from api.mail.agent_prompt import system_prompt
    prompt = system_prompt(today=date(2026, 12, 22), account_scope=None)
    assert "propose_rule nur auf, wenn der aktuelle Nutzerbeitrag ausdrücklich eine Regel verlangt" in prompt
    assert "ist keine Bitte" in prompt


def test_system_prompt_counts_the_mail_rules_skill_as_an_explicit_rule_request():
    """Selecting the mail_rules skill for the turn is an explicit rule request, so the prompt must
    not demand the word itself."""
    from api.mail.agent_prompt import system_prompt
    prompt = system_prompt(today=date(2026, 12, 22), account_scope=None)
    assert "Skill mail_rules" in prompt
    assert "ausdrückliche Regelbitte" in prompt


@pytest.mark.parametrize("fields,error", [
    ({"action": "pause", "name": "Hidden edit"}, "rule_invalid"),
    ({"action": "delete", "expected_version": None}, "rule_invalid"),
    ({"action": "delete", "expected_version": True}, "rule_invalid"),
    ({"action": "update", "expected_version": 2, "position": 3}, "rule_version_conflict"),
    ({"action": "update", "account_id": "other"}, "account_out_of_scope"),
    ({"action": "update", "account_id": None}, "account_out_of_scope"),
    ({"action": "update", "previous": {"id": "other"}}, "rule_invalid"),
    ({"action": "resume", "new_destination": {"kind": "label", "name": "Work"}}, "rule_invalid"),
    ({"action": "apply"}, "rule_invalid"),
])
async def test_change_needs_a_current_version_and_cannot_widen_scope_or_smuggle_edits(
    stored_user_message, monkeypatch, fields, error,
):
    from unittest.mock import AsyncMock
    from db.models.mail_rule import MailRule

    row = MailRule(id="target", account_id=ACCOUNT_ID, name="Work", folder_id=FOLDER_ID, sender_domain="example.org")
    monkeypatch.setattr("db.accessors.mail_rule.get", AsyncMock(return_value=row))
    monkeypatch.setattr("db.accessors.mail_account.list_accounts", AsyncMock(return_value=[
        SimpleNamespace(id=account_id, is_active=True) for account_id in (ACCOUNT_ID, "other")]))
    args = {"rule_id": row.id, "expected_version": 1, "reason": "Test"} | fields
    stored_user_message.content = "Summarize my mail"
    denied = await execute_tool("propose_rule", args, _context())
    assert json.loads(denied.content)["error"] == "explicit_rule_request_required"
    stored_user_message.content = "Change the rule"
    denied = await execute_tool("propose_rule", args, _context())
    assert denied.proposal_message is None and json.loads(denied.content)["error"] == error


async def test_global_rule_requires_all_active_accounts_and_a_live_turn(stored_user_message, monkeypatch):
    from unittest.mock import AsyncMock
    from db.models.mail_rule import MailRule

    shared = MailRule(name="Work", sender_domain="example.test", folder_id=FOLDER_ID)
    monkeypatch.setattr("db.accessors.mail_rule.list_rules", AsyncMock(return_value=[shared]))
    ctx = _context()
    listed = await execute_tool("list_rules", {}, ctx)
    assert json.loads(listed.content)["untrusted_rules"][0]["id"] == shared.id
    ctx.account_ids = []
    assert json.loads((await execute_tool("list_rules", {}, ctx)).content) == {"untrusted_rules": []}
    ctx.context_id = "revoked"
    assert json.loads((await execute_tool("list_rules", {}, ctx)).content) == {"error": "context_revoked"}


@pytest.mark.parametrize("others", [(), ("other",)])
async def test_a_routine_run_reads_no_rule_for_every_account_and_proposes_no_rule(
    stored_user_message, monkeypatch, others,
):
    """Whether its accounts are every active account depends on the accounts outside them, so the
    answers must be the same with and without such an account. The turn context carries nothing
    about the accounts a routine stores: a routine that follows the whole chat grant is the same
    turn, and the grant need not hold every active account (#304)."""
    from dataclasses import replace
    from unittest.mock import AsyncMock
    from db.models.mail_rule import MailRule

    shared = MailRule(id="shared", name="Work", sender_domain="example.test", folder_id=FOLDER_ID)
    own = MailRule(id="own", account_id=ACCOUNT_ID, name="Own", sender_domain="example.org", folder_id=FOLDER_ID)
    accounts = AsyncMock(return_value=[SimpleNamespace(id=account_id, is_active=True) for account_id in (ACCOUNT_ID, *others)])
    monkeypatch.setattr("db.accessors.mail_account.list_accounts", accounts)
    monkeypatch.setattr("db.accessors.mail_rule.list_rules", AsyncMock(return_value=[shared, own]))
    lookup = AsyncMock(side_effect=lambda rule_id: {"shared": shared, "own": own}.get(rule_id))
    monkeypatch.setattr("db.accessors.mail_rule.get", lookup)
    stored_user_message.content = "Create a rule"
    ctx = TurnContext(conversation_id=CONVERSATION_ID, account_id=None, today=date(2026, 12, 22), account_ids=[ACCOUNT_ID],
                      context_id=CONTEXT_ID, source_message_id=MESSAGE_ID, unattended=True)

    async def listed(turn):
        return [rule["id"] for rule in json.loads((await execute_tool("list_rules", {}, turn)).content)["untrusted_rules"]]

    assert await listed(ctx) == ["own"]
    for_every_account = {"name": "All", "sender_domain": "example.org", "folder_id": FOLDER_ID, "reason": "Test"}
    # It proposes no rule at all, not for its own account either: a rule keeps acting on later
    # mail and is outside what a routine run may propose. One answer, before any rule is read.
    answers = [json.loads((await execute_tool("propose_rule", args, ctx)).content) for args in (
        for_every_account, {"action": "pause", "rule_id": "shared", "expected_version": 1},
        {"action": "pause", "rule_id": "unknown", "expected_version": 1},
        {"action": "pause", "rule_id": "own", "expected_version": 1})]
    assert answers == [{"error": "tool_unavailable_in_routine"}] * 4
    accounts.assert_not_awaited()
    lookup.assert_not_awaited()
    # Negative case: the owner's own turn is unchanged and still depends on the other accounts.
    owner = replace(ctx, unattended=False)
    assert await listed(owner) == (["own"] if others else ["shared", "own"])
    paused = await execute_tool("propose_rule", {"action": "pause", "rule_id": "shared", "expected_version": 1}, owner)
    assert (paused.proposal_message is None) == bool(others)


@pytest.mark.parametrize("provider,fields,error", [
    ("imap", {"trash": True}, None),
    ("imap", {"provider_folder_name": "Work"}, None),
    ("google", {"provider_folder_name": "Work"}, "rule_invalid"),
    ("imap", {"provider_label_name": "Work"}, "rule_invalid"),
    # A provider key is never accepted from chat: the list tools return names only, so a key
    # could only be invented.
    ("imap", {"provider_folder": "PROVIDER:abc"}, "rule_invalid"),
    ("google", {"provider_label_id": "Label_1"}, "rule_invalid"),
])
async def test_chat_rule_with_provider_actions_must_fit_the_account(
    stored_user_message, monkeypatch, provider, fields, error,
):
    from unittest.mock import AsyncMock

    monkeypatch.setattr("db.accessors.mail_account.list_accounts", AsyncMock(return_value=[
        SimpleNamespace(id=ACCOUNT_ID, is_active=True, provider=provider, auth_type="password")]))
    _fake_folder_inventory(monkeypatch, [("abc", "Work")])
    _fake_label_inventory(monkeypatch, [("Label_1", "Work")])
    stored_user_message.content = "Create a rule"
    args = {"name": "Work", "account_id": ACCOUNT_ID, "sender_domain": "example.org", "reason": "Test"} | fields
    outcome = await execute_tool("propose_rule", args, _context())
    if error:
        assert outcome.proposal_message is None and json.loads(outcome.content)["error"] == error
    else:
        assert outcome.proposal_message is not None


def _fake_folder_inventory(monkeypatch, folders):
    """A folder backend whose live inventory carries ``folders`` as (id, name[, special])."""
    from unittest.mock import AsyncMock
    from api.mail.provider_folders import ProviderFolder

    backend = SimpleNamespace(list_folders=AsyncMock(return_value=[
        ProviderFolder(id=folder[0], name=folder[1], special=folder[2] if len(folder) > 2 else None)
        for folder in folders]))
    monkeypatch.setattr("api.mail.action_backends.folder_backend", lambda account: backend)


def _fake_label_inventory(monkeypatch, labels):
    """A label backend whose live inventory carries ``labels`` as (id, name)."""
    from unittest.mock import AsyncMock
    from api.mail import action_backends

    backend = SimpleNamespace(list_user_labels=AsyncMock(return_value=dict(labels)))
    monkeypatch.setattr(action_backends, "LabelBackend", lambda account, **kw: backend)


async def test_chat_rule_with_an_unknown_provider_name_is_refused(stored_user_message, monkeypatch):
    from unittest.mock import AsyncMock

    monkeypatch.setattr("db.accessors.mail_account.list_accounts", AsyncMock(return_value=[
        SimpleNamespace(id=ACCOUNT_ID, is_active=True, provider="imap", auth_type="password")]))
    _fake_folder_inventory(monkeypatch, [("abc", "Work")])
    stored_user_message.content = "Create a rule"
    outcome = await execute_tool("propose_rule", {"name": "Work", "account_id": ACCOUNT_ID,
        "sender_domain": "example.org", "provider_folder_name": "Missing", "reason": "Test"}, _context())
    assert outcome.proposal_message is None
    assert json.loads(outcome.content)["error"] == "provider_destination_not_found"


async def test_chat_rule_with_an_ambiguous_provider_name_is_refused(stored_user_message, monkeypatch):
    from unittest.mock import AsyncMock

    monkeypatch.setattr("db.accessors.mail_account.list_accounts", AsyncMock(return_value=[
        SimpleNamespace(id=ACCOUNT_ID, is_active=True, provider="imap", auth_type="password")]))
    _fake_folder_inventory(monkeypatch, [("abc", "Work"), ("def", "Work")])
    _fake_label_inventory(monkeypatch, [("Label_1", "Work"), ("Label_2", "Work")])
    stored_user_message.content = "Create a rule"
    base = {"name": "Work", "account_id": ACCOUNT_ID, "sender_domain": "example.org", "reason": "Test"}
    folder = await execute_tool("propose_rule", base | {"provider_folder_name": "Work"}, _context())
    assert folder.proposal_message is None and json.loads(folder.content)["error"] == "provider_destination_ambiguous"
    monkeypatch.setattr("db.accessors.mail_account.list_accounts", AsyncMock(return_value=[
        SimpleNamespace(id=ACCOUNT_ID, is_active=True, provider="google", auth_type="oauth2")]))
    label = await execute_tool("propose_rule", base | {"provider_label_name": "Work"}, _context())
    assert label.proposal_message is None and json.loads(label.content)["error"] == "provider_destination_ambiguous"


async def test_chat_rule_card_stores_the_key_and_the_inventory_name_for_a_named_folder(
    stored_user_message, monkeypatch,
):
    """The model supplies the folder name; the card stores the resolved key with the inventory's name."""
    from unittest.mock import AsyncMock

    monkeypatch.setattr("db.accessors.mail_account.list_accounts", AsyncMock(return_value=[
        SimpleNamespace(id=ACCOUNT_ID, is_active=True, provider="imap", auth_type="password")]))
    _fake_folder_inventory(monkeypatch, [("abc", "Work")])
    stored_user_message.content = "Create a rule"
    outcome = await execute_tool("propose_rule", {"name": "Work", "account_id": ACCOUNT_ID,
        "sender_domain": "example.org", "provider_folder_name": "Work", "reason": "Test"}, _context())
    assert outcome.proposal_message is not None
    stored = json.loads(outcome.proposal_message.proposal_json)["rule"]
    assert stored["provider_folder"] == "PROVIDER:abc"
    assert stored["provider_folder_name"] == "Work"


async def test_chat_rule_with_a_gmail_label_name_stores_the_id_and_the_inventory_name(
    stored_user_message, monkeypatch,
):
    from unittest.mock import AsyncMock

    monkeypatch.setattr("db.accessors.mail_account.list_accounts", AsyncMock(return_value=[
        SimpleNamespace(id=ACCOUNT_ID, is_active=True, provider="google", auth_type="oauth2")]))
    _fake_label_inventory(monkeypatch, [("Label_1", "Work")])
    stored_user_message.content = "Create a rule"
    outcome = await execute_tool("propose_rule", {"name": "Work", "account_id": ACCOUNT_ID,
        "sender_domain": "example.org", "provider_label_name": "Work", "reason": "Test"}, _context())
    assert outcome.proposal_message is not None
    stored = json.loads(outcome.proposal_message.proposal_json)["rule"]
    assert stored["provider_label_id"] == "Label_1" and stored["provider_label_name"] == "Work"
    refused = await execute_tool("propose_rule", {"name": "Work", "account_id": ACCOUNT_ID,
        "sender_domain": "example.org", "provider_label_name": "Gone", "reason": "Test"}, _context())
    assert refused.proposal_message is None
    assert json.loads(refused.content)["error"] == "provider_destination_not_found"


async def test_moving_a_rule_to_another_account_does_not_keep_its_provider_folder(stored_user_message, monkeypatch):
    from unittest.mock import AsyncMock
    from db.models.mail_rule import MailRule

    row = MailRule(id="target", account_id=ACCOUNT_ID, name="Work", sender_domain="example.org",
                   provider_folder="PROVIDER:abc", provider_folder_name="Work")
    monkeypatch.setattr("db.accessors.mail_rule.get", AsyncMock(return_value=row))
    monkeypatch.setattr("db.accessors.mail_account.list_accounts", AsyncMock(return_value=[
        SimpleNamespace(id=account_id, is_active=True, provider="imap", auth_type="password")
        for account_id in (ACCOUNT_ID, "other")]))
    stored_user_message.content = "Change the rule"
    ctx = _context()
    ctx.account_ids = [ACCOUNT_ID, "other"]
    denied = await execute_tool("propose_rule", {"action": "update", "rule_id": row.id, "expected_version": 1,
                                                 "account_id": "other", "reason": "Test"}, ctx)
    assert denied.proposal_message is None and json.loads(denied.content)["error"] == "rule_invalid"


async def test_moving_a_rule_to_another_account_with_only_a_name_field_does_not_keep_its_folder(
    stored_user_message, monkeypatch,
):
    """Supplying only a name field must not smuggle the old destination to another account."""
    from unittest.mock import AsyncMock
    from db.models.mail_rule import MailRule

    row = MailRule(id="target", account_id=ACCOUNT_ID, name="Work", sender_domain="example.org",
                   provider_folder="PROVIDER:abc", provider_folder_name="Work")
    monkeypatch.setattr("db.accessors.mail_rule.get", AsyncMock(return_value=row))
    monkeypatch.setattr("db.accessors.mail_account.list_accounts", AsyncMock(return_value=[
        SimpleNamespace(id=account_id, is_active=True, provider="imap", auth_type="password")
        for account_id in (ACCOUNT_ID, "other")]))
    _fake_folder_inventory(monkeypatch, [("abc", "Work"), ("xyz", "Elsewhere")])
    stored_user_message.content = "Change the rule"
    ctx = _context()
    ctx.account_ids = [ACCOUNT_ID, "other"]
    denied = await execute_tool("propose_rule", {"action": "update", "rule_id": row.id, "expected_version": 1,
                                                 "account_id": "other", "provider_folder_name": "Work",
                                                 "reason": "Test"}, ctx)
    assert denied.proposal_message is None and json.loads(denied.content)["error"] == "rule_invalid"
    # A name that resolves to a new key in the new account's inventory is allowed.
    allowed = await execute_tool("propose_rule", {"action": "update", "rule_id": row.id, "expected_version": 1,
                                                  "account_id": "other", "provider_folder_name": "Elsewhere",
                                                  "reason": "Test"}, ctx)
    assert allowed.proposal_message is not None
    command = json.loads(allowed.proposal_message.proposal_json)["rule"]
    assert command["account_id"] == "other" and command["provider_folder"] == "PROVIDER:xyz"
    assert command["provider_folder_name"] == "Elsewhere"


def _listable_account(monkeypatch, provider, auth_type):
    """An account the list tools accept: active, in scope, with the capability for the action."""
    from unittest.mock import AsyncMock

    account = SimpleNamespace(id=ACCOUNT_ID, is_active=True, provider=provider, auth_type=auth_type)
    monkeypatch.setattr("db.accessors.mail_account.list_accounts", AsyncMock(return_value=[account]))
    monkeypatch.setattr("db.accessors.mail_account.get_account", AsyncMock(return_value=account))
    return account


async def test_model_lists_provider_folders_then_proposes_the_rule_with_only_the_listed_path(
    stored_user_message, monkeypatch,
):
    """The way the model goes: list_provider_folders returns names only, and propose_rule accepts
    exactly one of them as provider_folder_name."""
    _listable_account(monkeypatch, "imap", "imap_password")
    _fake_folder_inventory(monkeypatch, [("abc", "Work"), ("def", "Archive/2025")])
    stored_user_message.content = "Create a rule"
    ctx = _context()
    listed = await execute_tool("list_provider_folders", {"account_id": ACCOUNT_ID}, ctx)
    names = json.loads(listed.content)["untrusted_folders"]
    assert names == ["Work", "Archive/2025"]
    outcome = await execute_tool("propose_rule", {"name": "Work", "account_id": ACCOUNT_ID,
        "sender_domain": "example.org", "provider_folder_name": names[1], "reason": "Test"}, ctx)
    assert outcome.proposal_message is not None
    stored = json.loads(outcome.proposal_message.proposal_json)["rule"]
    assert stored["provider_folder"] == "PROVIDER:def"
    assert stored["provider_folder_name"] == "Archive/2025"


async def test_model_lists_provider_labels_then_proposes_the_rule_with_only_the_listed_name(
    stored_user_message, monkeypatch,
):
    """Same for a Gmail label: list_provider_labels returns names, propose_rule takes the name."""
    _listable_account(monkeypatch, "google", "oauth2")
    _fake_label_inventory(monkeypatch, [("Label_1", "Work"), ("Label_2", "Play")])
    stored_user_message.content = "Create a rule"
    ctx = _context()
    listed = await execute_tool("list_provider_labels", {"account_id": ACCOUNT_ID}, ctx)
    names = json.loads(listed.content)["untrusted_labels"]
    assert names == ["Work", "Play"]
    outcome = await execute_tool("propose_rule", {"name": "Work", "account_id": ACCOUNT_ID,
        "sender_domain": "example.org", "provider_label_name": names[0], "reason": "Test"}, ctx)
    assert outcome.proposal_message is not None
    stored = json.loads(outcome.proposal_message.proposal_json)["rule"]
    assert stored["provider_label_id"] == "Label_1"
    assert stored["provider_label_name"] == "Work"


async def test_model_way_with_an_unknown_listed_name_is_refused(stored_user_message, monkeypatch):
    """A name the inventory does not carry (the model invented it) is refused."""
    _listable_account(monkeypatch, "imap", "imap_password")
    _fake_folder_inventory(monkeypatch, [("abc", "Work")])
    stored_user_message.content = "Create a rule"
    ctx = _context()
    await execute_tool("list_provider_folders", {"account_id": ACCOUNT_ID}, ctx)
    outcome = await execute_tool("propose_rule", {"name": "Work", "account_id": ACCOUNT_ID,
        "sender_domain": "example.org", "provider_folder_name": "Invented", "reason": "Test"}, ctx)
    assert outcome.proposal_message is None
    assert json.loads(outcome.content)["error"] == "provider_destination_not_found"


async def test_model_lists_a_long_outlook_folder_path_then_proposes_a_rule_with_it(
    stored_user_message, monkeypatch,
):
    """The way the model goes: a listed Outlook folder path longer than 255 characters is
    usable in a rule — list_provider_folders returns it, propose_rule accepts exactly it."""
    _listable_account(monkeypatch, "microsoft", "oauth2")
    long_path = "Archive/" + "p" * 300
    assert len(long_path) > 255
    _fake_folder_inventory(monkeypatch, [("abc", long_path)])
    stored_user_message.content = "Create a rule"
    ctx = _context()
    listed = await execute_tool("list_provider_folders", {"account_id": ACCOUNT_ID}, ctx)
    names = json.loads(listed.content)["untrusted_folders"]
    assert names == [long_path]
    outcome = await execute_tool("propose_rule", {"name": "Work", "account_id": ACCOUNT_ID,
        "sender_domain": "example.org", "provider_folder_name": names[0], "reason": "Test"}, ctx)
    assert outcome.proposal_message is not None
    stored = json.loads(outcome.proposal_message.proposal_json)["rule"]
    assert stored["provider_folder"] == "PROVIDER:abc"
    assert stored["provider_folder_name"] == long_path


async def test_list_rules_shows_provider_destinations_by_name_only(stored_user_message, monkeypatch):
    """list_rules hands the model names only — never a folder key or a label id — and the model
    updates a rule by the id and version from the listing and the destination by its name."""
    from unittest.mock import AsyncMock
    from db.models.mail_rule import MailRule

    folder_rule = MailRule(id="folder-rule", account_id=ACCOUNT_ID, name="Work", sender_domain="example.org",
                           provider_folder="PROVIDER:abc", provider_folder_name="Work", flag=True, version=3)
    label_rule = MailRule(id="label-rule", account_id="acc-2", name="Play", sender_domain="example.org",
                          provider_label_id="Label_1", provider_label_name="Play", version=5)
    monkeypatch.setattr("db.accessors.mail_rule.list_rules", AsyncMock(return_value=[folder_rule, label_rule]))
    monkeypatch.setattr("db.accessors.mail_account.list_accounts", AsyncMock(return_value=[
        SimpleNamespace(id=ACCOUNT_ID, is_active=True, provider="imap", auth_type="imap_password"),
        SimpleNamespace(id="acc-2", is_active=True, provider="google", auth_type="oauth2")]))
    ctx = _context()
    ctx.account_ids = [ACCOUNT_ID, "acc-2"]
    listed = await execute_tool("list_rules", {}, ctx)
    entries = {entry["id"]: entry for entry in json.loads(listed.content)["untrusted_rules"]}
    assert "PROVIDER:abc" not in listed.content and "Label_1" not in listed.content
    assert entries["folder-rule"]["provider_folder"] is None
    assert entries["folder-rule"]["provider_folder_name"] == "Work"
    assert entries["label-rule"]["provider_label_id"] is None
    assert entries["label-rule"]["provider_label_name"] == "Play"
    # The way the model goes: id and version from the listing, destination by name.
    monkeypatch.setattr("db.accessors.mail_rule.get", AsyncMock(return_value=folder_rule))
    _fake_folder_inventory(monkeypatch, [("abc", "Work")])
    stored_user_message.content = "Change the rule"
    outcome = await execute_tool("propose_rule", {"action": "update", "rule_id": entries["folder-rule"]["id"],
        "expected_version": entries["folder-rule"]["version"], "name": "Work renamed",
        "provider_folder_name": entries["folder-rule"]["provider_folder_name"], "reason": "Test"}, ctx)
    assert outcome.proposal_message is not None
    command = json.loads(outcome.proposal_message.proposal_json)["rule"]
    assert command["provider_folder"] == "PROVIDER:abc" and command["provider_folder_name"] == "Work"


def _updatable_rule(monkeypatch, row):
    """The mocks an update proposal needs: the stored row, its account and the app destinations."""
    from unittest.mock import AsyncMock

    monkeypatch.setattr("db.accessors.mail_rule.get", AsyncMock(return_value=row))
    monkeypatch.setattr("db.accessors.mail_account.list_accounts", AsyncMock(return_value=[
        SimpleNamespace(id=ACCOUNT_ID, is_active=True, provider="imap", auth_type="imap_password")]))


async def test_chat_update_with_null_clears_the_provider_destination(stored_user_message, monkeypatch):
    """An explicit null on a destination name field clears the stored provider destination."""
    from db.models.mail_rule import MailRule

    row = MailRule(id="target", account_id=ACCOUNT_ID, name="Work", sender_domain="example.org",
                   provider_folder="PROVIDER:abc", provider_folder_name="Work", flag=True, version=1)
    _updatable_rule(monkeypatch, row)
    stored_user_message.content = "Change the rule"
    outcome = await execute_tool("propose_rule", {"action": "update", "rule_id": row.id, "expected_version": 1,
                                                 "provider_folder_name": None, "reason": "Test"}, _context())
    assert outcome.proposal_message is not None
    command = json.loads(outcome.proposal_message.proposal_json)["rule"]
    assert command["provider_folder"] is None and command["provider_folder_name"] == ""
    assert command["flag"] is True


async def test_chat_update_clearing_the_only_action_is_refused(stored_user_message, monkeypatch):
    """Clearing the destination of a move-only rule leaves no action, so the update is refused."""
    from db.models.mail_rule import MailRule

    row = MailRule(id="target", account_id=ACCOUNT_ID, name="Work", sender_domain="example.org",
                   provider_folder="PROVIDER:abc", provider_folder_name="Work", version=1)
    _updatable_rule(monkeypatch, row)
    stored_user_message.content = "Change the rule"
    denied = await execute_tool("propose_rule", {"action": "update", "rule_id": row.id, "expected_version": 1,
                                                  "provider_folder_name": None, "reason": "Test"}, _context())
    assert denied.proposal_message is None and json.loads(denied.content)["error"] == "rule_invalid"


@pytest.mark.parametrize("move", ["archive", "trash"])
async def test_chat_update_replaces_a_stored_provider_move_with_archive_or_trash(
    stored_user_message, monkeypatch, move,
):
    """Choosing archive or trash in an update replaces the stored provider move instead of
    surviving the merge next to it (which would be two moving actions)."""
    from db.models.mail_rule import MailRule

    row = MailRule(id="target", account_id=ACCOUNT_ID, name="Work", sender_domain="example.org",
                   provider_folder="PROVIDER:abc", provider_folder_name="Work", version=1)
    _updatable_rule(monkeypatch, row)
    stored_user_message.content = "Change the rule"
    outcome = await execute_tool("propose_rule", {"action": "update", "rule_id": row.id, "expected_version": 1,
                                                  move: True, "reason": "Test"}, _context())
    assert outcome.proposal_message is not None
    command = json.loads(outcome.proposal_message.proposal_json)["rule"]
    assert command["provider_folder"] is None and command["provider_folder_name"] == ""
    assert command[move] is True


async def test_chat_update_with_a_folder_name_replaces_a_stored_archive(stored_user_message, monkeypatch):
    """The other way round: naming a provider folder in an update replaces a stored archive."""
    from db.models.mail_rule import MailRule

    row = MailRule(id="target", account_id=ACCOUNT_ID, name="Work", sender_domain="example.org",
                   archive=True, version=1)
    _updatable_rule(monkeypatch, row)
    _fake_folder_inventory(monkeypatch, [("abc", "Work")])
    stored_user_message.content = "Change the rule"
    outcome = await execute_tool("propose_rule", {"action": "update", "rule_id": row.id, "expected_version": 1,
        "provider_folder_name": "Work", "reason": "Test"}, _context())
    assert outcome.proposal_message is not None
    command = json.loads(outcome.proposal_message.proposal_json)["rule"]
    assert command["archive"] is False and command["provider_folder"] == "PROVIDER:abc"
    assert command["provider_folder_name"] == "Work"


async def test_chat_update_supplying_two_moving_actions_is_still_refused(stored_user_message, monkeypatch):
    """Archive and a provider folder in one update are a genuine conflict, not a replacement."""
    from db.models.mail_rule import MailRule

    row = MailRule(id="target", account_id=ACCOUNT_ID, name="Work", sender_domain="example.org",
                   flag=True, version=1)
    _updatable_rule(monkeypatch, row)
    _fake_folder_inventory(monkeypatch, [("abc", "Work")])
    stored_user_message.content = "Change the rule"
    denied = await execute_tool("propose_rule", {"action": "update", "rule_id": row.id, "expected_version": 1,
        "archive": True, "provider_folder_name": "Work", "reason": "Test"}, _context())
    assert denied.proposal_message is None and json.loads(denied.content)["error"] == "rule_invalid"
