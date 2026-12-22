"""Table-driven phrases for the propose_rule direct-request gate.

Rule proposals require a direct request in the current stored user message
(docs/agents/mail-filing-and-rules.md). These tables pin which phrasings count as one, in
German and English, and which stay out: questions and quotes about rules, negated requests,
and text that does not start with the request. The gate itself additionally checks role,
conversation and context of the stored message, which the live-Postgres suite
(packages/py/db/tests/test_mail_filing_chat_pg.py) covers.
"""

import time

import pytest

from api.mail.agent_tools import _is_direct_rule_request

ACCEPTED = [
    # Phrasings the gate used to refuse.
    "Erstelle eine neue Regel",
    "Lege bitte eine Regel an",
    "Leg eine Regel an",
    "Kannst du eine Regel anlegen, die Newsletter in den Ordner Newsletter verschiebt",
    "Ich möchte eine Regel",
    "Erstelle für Yahoo eine Regel",
    "Erstelle zwei Regeln",
    "Leg eine Regel an: Mails von news@example.org in den Ordner Newsletter",
    "Can you create a rule that files newsletters?",
    "Create a new rule",
    "I want a rule that files newsletters",
    "Create a rule for Yahoo",
    "Create two rules",
    # Phrasings the gate already accepted and must keep accepting.
    "Erstelle eine Regel für Newsletter",
    "Create a rule",
    "Create a rule for these messages",
    "Create me a rule",
    "Make a rule",
    "Add a rule",
    "Set up a rule",
    "Please create a rule",
    "Please set up a rule for Yahoo",
    "Create rule",
    "Erstelle mir eine Regel",
    "Erstelle Regel",
    "Bitte erstelle eine Regel",
    # Further direct requests in both languages.
    "Ich möchte eine Regel anlegen",
    "Ich möchte eine Regel, die Newsletter sortiert",
    "I want a rule for Yahoo",
    "I want to create a rule",
    "I'd like to create a rule",
    "I need a rule",
    "Kannst du mir bitte eine Regel anlegen?",
    "Kannst du zwei Regeln anlegen?",
    "Kannst du eine Regel für Yahoo anlegen?",
    "Könntest du eine Regel erstellen?",
    "Lege eine Regel an",
    "Richte eine Regel ein",
    "Would you create a rule for me?",
    "Could you please set up a new rule?",
    # Negation inside a relative clause, after the main clause has ended.
    "Erstelle eine Regel, die nicht gelesene Mails archiviert",
    "Create a rule that does not touch invoices",
    # Contractions count like the long form, with a straight or typographic apostrophe.
    "Create a rule that doesn't touch invoices.",
    "Create a rule that doesn’t touch invoices.",
    # A hyphen inside a word never ends the relative clause.
    "Create a rule that does not touch well-known invoices.",
    # Question forms with an auxiliary verb, not imperative questions.
    "Can you create a rule?",
    "Kannst du eine Regel anlegen?",
    # A plain request question stays accepted; only questions that offer an alternative are out.
    "Can you create a rule for newsletters?",
    # A dot inside an address never ends a clause, so the request still spans the address.
    "Erstelle für example.org eine Regel",
    "Create a rule for example.org",
]

REFUSED = [
    # Questions and quotes about rules, not requests for one.
    "What does the rule in this mail say?",
    "Welche Regeln habe ich?",
    "Can you explain the rule in this mail?",
    "Kannst du eine Regel erklären?",
    "Kannst du mir die Regel aus der Mail zeigen?",
    "Ich möchte wissen, welche Regeln ich habe",
    "Ich möchte eine Regel erklärt bekommen",
    "I want to know what the rules are",
    "I want rules explained",
    "I want the rule explained",
    "Show me the rule from that mail",
    "Will the rule apply to old mails?",
    "Welche Regel gilt für diese Mail?",
    "What rules do I have?",
    "Regeln verwalten",
    "Manage rules",
    # Negated requests: a negation in the main clause always refuses.
    "Erstelle keine Regel",
    "Lege bitte keine Regel an",
    "Erstelle nicht eine Regel",
    "Don't create a rule",
    "Do not create a rule",
    "I want no rule",
    "I don't want a rule",
    "Can you not create a rule?",
    "Kannst du eine Regel nicht anlegen?",
    "Erstelle für Yahoo keine Regel",
    "Erstelle bitte für Yahoo keine neue Regel",
    "Lege eine Regel nicht an",
    "Leg die Regel nicht an",
    # Imperatives that are themselves questions: the first sentence ends with '?' and more
    # text follows, whatever follows the rule object.
    "Create a rule? What does that option do?",
    "Regel erstellen? Was macht das?",
    "Richte eine Regel ein? Was macht das?",
    "Create a rule for example.org? What does that option do?",
    "Create a rule that moves newsletters? What does that option do?",
    # A dot inside an address never ends a clause, so the negation stays in the main clause.
    "Erstelle für example.org keine Regel.",
    # A relative clause starts only at a comma: German die without one is an article, so the
    # later negation stays in the main clause.
    "Lege eine Regel für die Newsletter bitte nicht an.",
    "Erstelle eine Regel die nicht gelesene Mails archiviert",
    # A relative clause ends at a dash, a semicolon or the end of the sentence, so a refusal
    # after it counts again.
    "Create a rule that does not touch invoices — actually don't create anything yet.",
    "Create a rule that doesn’t touch invoices — actually don’t create anything yet.",
    "Create a rule that does not touch invoices; actually don't create anything yet.",
    "Erstelle eine Regel, die nicht gelesene Mails archiviert — aber nicht für Spam.",
    # A question that offers an alternative asks about the app, not for a rule.
    "Can you create a rule in this app, or do I have to do it in Settings?",
    "Kannst du eine Regel in dieser App anlegen, oder muss ich das in den Einstellungen machen?",
    # Quotes and text that does not start with the request.
    "\"Create a rule for X\"",
    "„Create a rule for X“",
    "Hi, create a rule for X",
    "The mail says: create a rule for X",
    # Other requests and plural rule words without a quantifier, as before.
    "Create a summary of my inbox",
    "Summarize my email",
    "Erstelle eine Zusammenfassung",
    "Lege die Mail in den Ordner Newsletter",
    "File this mail into the newsletter folder",
    "Create rules",
    "Erstelle Regeln",
    "Mach Regeln kaputt",
]


@pytest.mark.parametrize("phrase", ACCEPTED)
def test_direct_rule_request_phrase_is_accepted(phrase):
    assert _is_direct_rule_request(phrase)


@pytest.mark.parametrize("phrase", REFUSED)
def test_non_request_phrase_is_refused(phrase):
    assert not _is_direct_rule_request(phrase)


def test_long_message_finishes_quickly():
    """Matching and negation checks take linear time: no step searches each suffix of the
    message. An 8,000-character message that stays long after whitespace normalization and has
    no sentence punctuation finishes quickly."""
    text = "Erstelle für " + "a" * 7987  # 8,000 chars, no whitespace runs, no sentence punctuation
    start = time.perf_counter()
    _is_direct_rule_request(text)
    elapsed = time.perf_counter() - start
    assert elapsed < 1.0, f"took {elapsed:.3f}s on an 8000-character message"
