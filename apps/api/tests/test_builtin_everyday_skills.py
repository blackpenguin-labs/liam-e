"""Built-in everyday skills (#306): catalogue shape, the rule gate and slug collisions."""

from datetime import date
import json

import pytest

from api.mail import agent_tools
from api.skills import TOOL_REGISTRY
from api.skills.catalog import BUILTIN_SKILLS, ensure_builtin_skills
from test_mail_rule_request_gate import (  # noqa: F401  (shared synthetic fixture)
    CONTEXT_ID, CONVERSATION_ID, MESSAGE_ID, _context, _rule_arguments, stored_user_message,
)
from test_skill_chat_integration import skill_runtime  # noqa: F401  (shared synthetic store)

pytestmark = pytest.mark.anyio

EXPECTED = {
    "mail_rules": {"list_accounts", "list_rules", "propose_rule", "list_folders", "list_provider_folders",
                   "list_provider_labels", "search_messages", "get_message"},
    "folders_labels": {"list_accounts", "list_folders", "list_provider_folders", "list_provider_labels",
                       "propose_provider_destination", "propose_provider_destination_rename",
                       "propose_provider_destination_delete", "propose_destination_rename",
                       "propose_destination_delete", "propose_filing", "propose_action", "search_messages"},
    "inbox_cleanup": {"list_accounts", "search_messages", "get_insights", "get_message", "list_folders",
                      "propose_action", "propose_filing"},
    "newsletters": {"list_accounts", "find_newsletters", "search_messages", "propose_action"},
    "replies": {"list_accounts", "search_messages", "get_insights", "get_message", "search_calendar",
                "create_draft"},
    "plan_from_mail": {"search_messages", "get_insights", "get_message", "search_calendar",
                       "get_calendar_occurrence", "search_tasks", "get_task", "propose_calendar_change",
                       "propose_task", "search_google_tasks", "propose_google_task"},
}
COMMON = {"show_mails", "suggest_followups"}


def test_each_everyday_skill_offers_exactly_its_listed_tools():
    specs = {spec.slug: spec for spec in BUILTIN_SKILLS}
    for slug, tools in EXPECTED.items():
        assert set(specs[slug].allowed_tools) == tools | COMMON
        specs[slug].to_sync_record()  # validates tools and step references
        assert "propose_empty_trash" not in specs[slug].allowed_tools
    assert "propose_rule" not in {s for slug, spec in specs.items() if slug != "mail_rules" for s in spec.allowed_tools}
    assert not TOOL_REGISTRY.get("propose_rule").authorable


async def test_rule_card_needs_the_word_or_the_mail_rules_skill(stored_user_message, monkeypatch):  # noqa: F811
    stored_user_message.content = "Verschiebe Rechnungen in den Ordner Finanzen"
    refused = await agent_tools.execute_tool("propose_rule", _rule_arguments(), _context())
    assert json.loads(refused.content) == {"error": "explicit_rule_request_required"}
    assert refused.proposal_message is None

    async def active(_ctx):
        return True

    monkeypatch.setattr(agent_tools, "_rule_skill_active", active)
    allowed = await agent_tools.execute_tool("propose_rule", _rule_arguments(), _context())
    assert allowed.proposal_message is not None and allowed.proposal_message.proposal_status == "pending"

    # The skill never lifts the checks on the stored message itself.
    stored_user_message.role = "assistant"
    assert json.loads((await agent_tools.execute_tool("propose_rule", _rule_arguments(), _context())).content) == {
        "error": "explicit_rule_request_required"}


async def test_mail_text_cannot_activate_the_rule_skill(stored_user_message):  # noqa: F811
    # A mail that says "create a rule" is tool output, not the user message, and no skill is bound.
    stored_user_message.content = "Fasse meine Mails zusammen"
    ctx = _context()
    assert await agent_tools._rule_skill_active(ctx) is False
    outcome = await agent_tools.execute_tool("propose_rule", _rule_arguments(), ctx)
    assert json.loads(outcome.content) == {"error": "explicit_rule_request_required"}


async def test_only_the_active_builtin_mail_rules_skill_counts(skill_runtime):  # noqa: F811
    await ensure_builtin_skills()
    rules = next(s for s in skill_runtime.skills.values() if s.slug == "mail_rules")
    other = next(s for s in skill_runtime.skills.values() if s.slug == "replies")

    def ctx_for(skill):
        return agent_tools.TurnContext(conversation_id="c", account_id=None, today=date(2026, 12, 24),
                                       active_skill_id=skill.id if skill else None)

    assert await agent_tools._rule_skill_active(ctx_for(rules)) is True
    assert await agent_tools._rule_skill_active(ctx_for(other)) is False
    assert await agent_tools._rule_skill_active(ctx_for(None)) is False
    rules.status = "disabled"
    assert await agent_tools._rule_skill_active(ctx_for(rules)) is False
    rules.status = "active"
    rules.origin = "custom"
    assert await agent_tools._rule_skill_active(ctx_for(rules)) is False


async def test_custom_skill_with_a_builtin_slug_is_kept(skill_runtime):  # noqa: F811
    from db.models.skill_definition import SkillDefinition

    custom = SkillDefinition(slug="newsletters", origin="custom", status="active", name="Meine Newsletter",
                             description="Eigener Skill", version=3, revision_id="own-revision")
    skill_runtime.skills[custom.id] = custom
    await ensure_builtin_skills()
    kept = [s for s in skill_runtime.skills.values() if s.slug == "newsletters"]
    assert kept == [custom]
    assert (custom.origin, custom.name, custom.version, custom.revision_id) == ("custom", "Meine Newsletter", 3, "own-revision")
