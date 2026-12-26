"""Agent callers read chat cards without the fields that browser-only reads cover."""
import pytest
from fastapi import HTTPException

from api.mail.proposals import FilingCommand, Proposal, ProposalItem, ProposalResult
from api.routers.api.v1.chat import history


def _item(**extra):
    return ProposalItem(id="m1", kind="mail", title="Hello", subtitle="a@example.org", **extra)


def test_every_proposal_field_is_classified():
    readable, browser_only = history.AGENT_READABLE_PROPOSAL_FIELDS, history.BROWSER_ONLY_PROPOSAL_FIELDS
    assert not readable & browser_only
    assert readable | browser_only == set(Proposal.model_fields)


def test_browser_only_fields_are_stripped_and_readable_ones_kept():
    card = Proposal.model_construct(
        kind="move", reason="Tidy up", items=[_item(source_folder="Projects/Secret")],
        filing=FilingCommand(folder_id="folder-1"), irreversible=True,
        result=ProposalResult(done=1, rule_id="rule-1", skill_id="skill-1"),
    )
    seen = history._agent_proposal(card)
    assert seen.filing is None
    assert seen.items[0].source_folder is None and seen.items[0].title == "Hello"
    assert (seen.reason, seen.irreversible, seen.result.done) == ("Tidy up", True, 1)
    assert seen.result.rule_id is None and seen.result.skill_id is None
    # The browser's card is untouched.
    assert card.filing is not None and card.items[0].source_folder == "Projects/Secret"


@pytest.mark.parametrize("kind", sorted(history.BROWSER_ONLY_PROPOSAL_KINDS))
def test_browser_only_card_kinds_are_refused(kind):
    with pytest.raises(HTTPException) as error:
        history._agent_proposal(Proposal.model_construct(kind=kind, reason="x", items=[]))
    assert error.value.status_code == 403
