"""Table-driven phrases for the propose_rule gate.

The server only checks that the current stored user message mentions a rule: a word ending in
"Regel"/"Regeln" or "rule"/"rules", case-insensitive (docs/agents/mail-filing-and-rules.md).
Whether the message asks for a rule, only asks about one or refuses one is the model's decision —
the system prompt tells it to call propose_rule only for an explicit request in the current user
message. The gate itself additionally checks role, conversation and context of the stored
message, which the live-Postgres suite (packages/py/db/tests/test_mail_filing_chat_pg.py) covers.
"""

from datetime import date

import pytest

from api.mail.agent_tools import _mentions_rule

ACCEPTED = [
    # Every request phrasing named in the issue, in German and English.
    "Erstelle eine Regel für Newsletter",
    "Erstelle eine neue Regel",
    "Lege bitte eine Regel an",
    "Leg eine Regel an",
    "Leg eine Regel an: Mails von news@example.org in den Ordner Newsletter",
    "Kannst du eine Regel anlegen, die Newsletter in den Ordner Newsletter verschiebt?",
    "Ich möchte eine Regel",
    "Erstelle für Yahoo eine Regel",
    "Erstelle zwei Regeln",
    "Can you create a rule that files newsletters?",
    "Can you create a rule for newsletters?",
    "Create a new rule",
    "Create a rule",
    "Create a rule for Yahoo",
    "Create a rule for these messages",
    "Create two rules",
    "I want a rule that files newsletters",
    "I want a rule for Yahoo",
    # Further direct requests in both languages.
    "Erstelle mir eine Regel",
    "Erstelle Regel",
    "Bitte erstelle eine Regel",
    "Ich möchte eine Regel anlegen",
    "Lege eine Regel an",
    "Richte eine Regel ein",
    "Kannst du mir bitte eine Regel anlegen?",
    "Kannst du zwei Regeln anlegen?",
    "Könntest du eine Regel erstellen?",
    "Kannst du eine Regel anlegen?",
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
    "Lege eine Regel nicht an",
    "Create a rule? What does that option do?",
    "Can you create a rule in this app, or do I have to do it in Settings?",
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


@pytest.mark.parametrize("phrase", ACCEPTED + MENTION_ONLY)
def test_message_with_rule_word_passes_gate(phrase):
    assert _mentions_rule(phrase)


@pytest.mark.parametrize("phrase", REFUSED)
def test_message_without_rule_word_is_refused(phrase):
    assert not _mentions_rule(phrase)


def test_system_prompt_restricts_propose_rule_to_an_explicit_request():
    """The system prompt says plainly: call propose_rule only for an explicit request in the
    current user message — a question about rules or a refusal is not a request."""
    from api.mail.agent_prompt import system_prompt
    prompt = system_prompt(today=date(2026, 12, 22), account_scope=None)
    assert "propose_rule nur auf, wenn der aktuelle Nutzerbeitrag ausdrücklich eine Regel verlangt" in prompt
    assert "ist keine Bitte" in prompt
