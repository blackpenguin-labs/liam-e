"""Priority and matching for global app-side mail rules."""

from db.models.mail_message import MailMessage
from db.models.mail_rule import MailRule
from api.mail.rules import select_assignments
from api.mail.rule_schemas import RuleIn
from pydantic import ValidationError
import pytest


def test_rule_needs_one_action_of_any_kind_and_archive_alone_is_valid():
    from pydantic import ValidationError
    # No action at all is still refused.
    with pytest.raises(ValidationError):
        RuleIn(name="Empty", sender_domain="example.test")
    # A rule whose only action is archive can be saved and runs (#212).
    rule = RuleIn(name="Archive", sender_domain="example.test", archive=True)
    assert rule.archive is True
    with pytest.raises(ValidationError):
        RuleIn(name="Read", sender_domain="example.test", archive=True, trash=True)


def test_provider_destination_needs_one_account_and_one_move():
    from pydantic import ValidationError
    with pytest.raises(ValidationError):
        RuleIn(name="Move", sender_domain="example.test", provider_folder="PROVIDER:abc", provider_folder_name="Projects")
    with pytest.raises(ValidationError):
        RuleIn(name="Move", sender_domain="example.test", account_id="a", provider_folder="ARCHIVE")
    with pytest.raises(ValidationError):
        RuleIn(name="Move", sender_domain="example.test", account_id="a", archive=True, provider_folder="PROVIDER:abc")
    rule = RuleIn(name="Move", sender_domain="example.test", account_id="a",
                  provider_folder="PROVIDER:abc", provider_folder_name="Projects")
    assert rule.provider_folder == "PROVIDER:abc"


def test_first_folder_wins_but_labels_accumulate_across_all_matches():
    message = MailMessage(id="m", account_id="a", provider_uid="uid", sender_address="ada@example.test", subject="Hello")
    rules = [
        MailRule(name="second", position=20, sender_domain="example.test", folder_id="folder-b", label_ids=["label-b", "label-a"]),
        MailRule(name="first", position=10, sender_address="ada@example.test", folder_id="folder-a", label_ids=["label-a", "label-c"]),
        MailRule(name="other account", position=1, account_id="b", folder_id="wrong"),
    ]
    result = select_assignments(rules, message)
    assert result.folder_id == "folder-a"
    assert result.label_ids == ["label-a", "label-c", "label-b"]


def test_conditions_do_not_cross_accounts_or_match_domain_suffixes():
    message = MailMessage(account_id="a", provider_uid="uid", sender_address="ada@sub.example.test", subject="Status report", recipients_json='["Team <team@example.test>"]')
    rules = [
        MailRule(name="wrong account", account_id="b", folder_id="a"),
        MailRule(name="wrong domain", sender_domain="example.test", folder_id="b"),
        MailRule(name="all conditions", account_id="a", sender_domain="sub.example.test", subject_contains="REPORT", recipient="team@example.test", folder_id="c"),
    ]
    assert select_assignments(rules, message).folder_id == "c"


def test_rule_deduplicates_labels_and_limits_the_list():
    rule = RuleIn(name="Labels", sender_domain="example.org", label_ids=["a", "b", "a"])
    assert rule.label_ids == ["a", "b"]
    with pytest.raises(ValidationError):
        RuleIn(name="Labels", sender_domain="example.org", label_ids=[str(i) for i in range(21)])
    with pytest.raises(ValidationError):
        RuleIn(name="Labels", sender_domain="example.org", label_ids=[""])


def test_existing_rule_proposal_keeps_its_label():
    import json
    from api.mail.proposals import proposal_view
    from db.models.chat_message import ChatMessage
    proposal = {"kind": "rule", "reason": "", "items": [], "rule": {
        "name": "Legacy", "sender_domain": "example.org", "label_id": "legacy"}}
    card = ChatMessage(conversation_id="synthetic", role="proposal", proposal_json=json.dumps(proposal))
    assert proposal_view(card).rule.label_ids == ["legacy"]
    assert proposal_view(card).rule.sender_domain == ["example.org"]


def test_a_listed_folder_path_of_any_length_is_stored_shortened_to_the_shared_bound():
    from db.models.mail_message import MAX_PROVIDER_DESTINATION_NAME_CHARS
    long_path = "Archive/" + "p" * 300
    assert len(long_path) > 255
    rule = RuleIn(name="Move", sender_domain="example.test", account_id="a",
                  provider_folder="PROVIDER:abc", provider_folder_name=long_path)
    assert rule.provider_folder_name == long_path
    # A name above the shared bound is shortened when stored, never refused: no listed destination
    # is unsaveable because of its name length.
    too_long = "x" * (MAX_PROVIDER_DESTINATION_NAME_CHARS + 1)
    rule = RuleIn(name="Move", sender_domain="example.test", account_id="a",
                  provider_folder="PROVIDER:abc", provider_folder_name=too_long)
    assert rule.provider_folder_name == too_long[:MAX_PROVIDER_DESTINATION_NAME_CHARS - 1] + "…"
    assert len(rule.provider_folder_name) == MAX_PROVIDER_DESTINATION_NAME_CHARS
    rule = RuleIn(name="Label", sender_domain="example.test", account_id="a",
                  provider_label_id="Label_1", provider_label_name=too_long)
    assert rule.provider_label_name == too_long[:MAX_PROVIDER_DESTINATION_NAME_CHARS - 1] + "…"
    assert len(rule.provider_label_name) == MAX_PROVIDER_DESTINATION_NAME_CHARS


@pytest.mark.parametrize("provider", ["gmail", "outlook", "imap"])
@pytest.mark.parametrize("value", ["<mailto:leave@example.org>", ""])
def test_sync_indexes_list_unsubscribe(provider, value):
    from api.mail import sync_gmail, sync_graph, sync_imap

    headers = [{"name": "LiSt-Unsubscribe", "value": value}] if value else []
    if provider == "gmail":
        row = sync_gmail.parse_message({"id": "m", "payload": {"headers": headers}}, max_body_chars=100)
    elif provider == "outlook":
        row = sync_graph.parse_message({"id": "m", "internetMessageHeaders": headers}, folder="INBOX", max_body_chars=100)
    else:
        raw = "".join(f"{h['name']}: {h['value']}\r\n" for h in headers) + "\r\nHello"
        row = sync_imap.parse_rfc822(raw.encode(), max_body_chars=100)
    assert row["list_unsubscribe"] == value


@pytest.mark.parametrize(("fields", "expected"), [
    ({"sender_address": ["other@example.org", " ADA@EXAMPLE.TEST "]}, True),
    ({"sender_address": ["ada@example.test", "other@example.org"]}, True),
    ({"sender_address": ["other@example.org", "team@example.test"]}, False),
    ({"sender_domain": ["example.org", "@Example.test"], "subject_contains": ["Hello", "report"],
      "recipient": ["other@example.org", "team@example.test"]}, True),
    ({"sender_domain": ["example.test"], "subject_contains": ["invoice", "order"]}, False),
    ({"newsletter": True, "except_sender_address": ["other@example.org", "ada@example.test"]}, False),
    ({"newsletter": True, "except_sender_domain": ["@EXAMPLE.TEST"], "except_recipient": ["other@example.org"]}, False),
    ({"newsletter": True, "except_subject_contains": ["Invoice", "REPORT"]}, False),
    ({"newsletter": True, "except_recipient": ["other@example.org", "Team@example.test"]}, False),
    ({"newsletter": True, "except_recipient": ["to@example.test"]}, False),
    ({"newsletter": True, "except_sender_domain": ["test"], "except_subject_contains": ["invoice"]}, True),
    ({"newsletter": True, "account_id": "other"}, False),
])
def test_rule_conditions(fields, expected):
    from api.mail.rules import matches

    message = MailMessage(account_id="a", provider_uid="m", sender_address="Ada@example.test",
                          subject="Status report", recipients_json='["to@example.test"]',
                          cc_json='["Team <team@example.test>"]', list_unsubscribe="<mailto:leave@example.org>")
    rule = MailRule(**RuleIn(name="Mail", archive=True, **fields).values())
    assert matches(rule, message) is expected


@pytest.mark.parametrize(("field", "pattern", "sender", "expected"), [
    ("sender_domain", "*.example.org", "me@news.example.org", True),
    ("sender_domain", "@*.EXAMPLE.ORG", "me@a.b.example.org", True),
    ("sender_domain", "*.example.org", "me@example.org", False),
    ("sender_domain", "*.example.org", "me@badexample.org", False),
    ("sender_domain", "*.example.org", "me@.example.org", False),
    ("sender_domain", "example.org", "me@news.example.org", False),
    ("sender_domain", "news.*.example.org", "me@news.sales.example.org", False),
    ("sender_address", "*@example.org", "me@example.org", True),
    ("sender_address", "*@example.org", "me@example.org.test", False),
    ("sender_address", "billing@*", "Billing@example.org", True),
    ("sender_address", "me**.*tag@example.org", "me.tag@example.org", True),
    ("sender_address", "a*ab@example.org", "ab@example.org", False),
    ("sender_address", "a*ab@example.org", "aab@example.org", True),
    ("sender_address", "[?]*@example.org", "[?]tag@example.org", True),
    ("sender_address", "[?]*@example.org", "atag@example.org", False),
    ("sender_address", "*@*", "me@example.org", False),
    ("sender_address", "*" + "a*" * 100 + "b*@example.org", "a" * 200 + "@example.org", False),
    ("except_sender_domain", "*.example.org", "me@news.example.org", False),
    ("except_sender_domain", "*.example.org", "me@example.org", True),
    ("except_sender_address", "*@example.org", "me@example.org", False),
    ("except_sender_address", "*@example.org", "me@example.org.test", True),
])
def test_stored_sender_placeholder_conditions(field, pattern, sender, expected):
    from api.mail.rules import matches

    message = MailMessage(account_id="a", provider_uid="m", sender_address=sender)
    rule = MailRule(name="Mail", account_id="a", folder_id="folder", label_ids=["label"],
                    archive=True, mark_read=True, **{field: [pattern]})
    assert matches(rule, message) is expected
    assignments = select_assignments([rule], message)
    assert (assignments.folder_id, assignments.label_ids) == (
        ("folder", ["label"]) if expected else (None, [])
    )


@pytest.mark.parametrize(("subject", "expected"), [("Tag ***SPAM*** detected", True), ("SPAM detected", False)])
def test_subject_asterisks_stay_literal(subject, expected):
    from api.mail.rules import matches

    message = MailMessage(account_id="a", provider_uid="m", subject=subject)
    rule = MailRule(name="Mail", subject_contains=["***SPAM***"], archive=True)
    assert matches(rule, message) is expected


@pytest.mark.parametrize("header", ["", "  "])
def test_newsletter_requires_header_on_this_message(header):
    from api.mail.rules import matches

    message = MailMessage(account_id="a", provider_uid="m", subject="Newsletter", list_unsubscribe=header)
    assert not matches(MailRule(name="Mail", newsletter=True, flag=True), message)


@pytest.mark.parametrize("fields", [
    {"except_subject_contains": ["invoice"]},
    {"sender_domain": [], "except_sender_address": ["ada@example.test"]},
    {"sender_address": ["ada@example.org", "bad"]},
    {"newsletter": True, "except_sender_domain": ["bad domain"]},
    {"newsletter": True, "except_recipient": ["bad"]},
    {"subject_contains": ["   "]},
    {"subject_contains": ["x" * 201]},
    {"sender_domain": ["example.test"] * 21},
])
def test_invalid_conditions(fields):
    with pytest.raises(ValidationError):
        RuleIn(name="Mail", archive=True, **fields)
