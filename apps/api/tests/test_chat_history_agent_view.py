"""Agent callers read chat cards without the fields that browser-only reads cover."""
import pytest
from fastapi import HTTPException

from api.mail.proposals import FilingCommand, Proposal, ProposalItem, ProposalResult, ProposalSearch
from api.routers.api.v1.chat import history
from test_chat_agent import store  # noqa: F401

FOLDER_NAME = "Secret Folder"
LABEL_NAME = "Secret Label"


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
    assert (seen.reason, seen.irreversible, seen.result.done) == ("", True, 1)
    assert seen.result.rule_id is None and seen.result.skill_id is None
    # The browser's card is untouched.
    assert card.filing is not None and card.items[0].source_folder == "Projects/Secret"


@pytest.mark.anyio
@pytest.mark.parametrize("kind,by_search", [("archive", False), ("archive", True), ("delete", False), ("empty_trash", False)])
async def test_mail_action_text_gives_an_agent_caller_no_folder_or_label_name(client, store, monkeypatch, kind, by_search):
    from db.models.chat_message import ChatMessage

    conversation = await store.create(id="named-conversation")
    reason = f"Move to {FOLDER_NAME} and tag {LABEL_NAME}"
    card = Proposal(kind=kind, reason=reason, items=[_item()],
                    search=ProposalSearch(query=FOLDER_NAME, folder="INBOX", provider_folder=FOLDER_NAME,
                                          accounts={"a1": "a@example.org"}, match_count=1) if by_search else None)
    if by_search:
        card.result = ProposalResult(search_progress={"total": 2, "current_id": "outside-preview"})
    store.rows.append(ChatMessage(conversation_id=conversation.id, role="proposal", content=reason,
                                  proposal_json=card.model_dump_json(context={"storage": True}),
                                  proposal_status="running" if by_search else "pending"))
    params = {"conversation_id": conversation.id}

    browser = client.get("/api/v1/chat/history", params=params)
    assert browser.status_code == 200
    assert browser.json()[0]["content"] == reason and browser.json()[0]["proposal"]["reason"] == reason

    monkeypatch.setattr(history, "agent_caller", lambda request: True)
    seen = client.get("/api/v1/chat/history", params=params)
    assert seen.status_code == 200
    assert FOLDER_NAME not in seen.text and LABEL_NAME not in seen.text
    if by_search:
        assert "outside-preview" in browser.text and "outside-preview" not in seen.text
    assert seen.json()[0]["proposal"]["items"][0]["title"] == "Hello"


@pytest.mark.anyio
async def test_ordinary_conversation_stays_readable_for_an_agent_caller(client, store, monkeypatch):
    from db.models.chat_message import ChatMessage

    conversation = await store.create(id="plain-conversation")
    store.rows.append(ChatMessage(conversation_id=conversation.id, role="user", content="Hello there"))
    monkeypatch.setattr(history, "agent_caller", lambda request: True)
    response = client.get("/api/v1/chat/history", params={"conversation_id": conversation.id})
    assert response.status_code == 200 and response.json()[0]["content"] == "Hello there"


@pytest.mark.parametrize("kind", sorted(history.BROWSER_ONLY_PROPOSAL_KINDS))
def test_browser_only_card_kinds_are_refused(kind):
    with pytest.raises(HTTPException) as error:
        history._agent_proposal(Proposal.model_construct(kind=kind, reason="x", items=[]))
    assert error.value.status_code == 403


@pytest.mark.anyio
async def test_only_browser_history_attempts_interrupted_card_recovery(client, store, monkeypatch):
    from unittest.mock import AsyncMock

    from db.models.chat_message import ChatMessage

    conversation = await store.create(id="interrupted-conversation")
    proposal = Proposal(kind="archive", reason="Tidy up", items=[_item()],
                        result=ProposalResult(item_progress={"processed": 0, "total": 1, "current_id": "m1"}))
    row = ChatMessage(conversation_id=conversation.id, role="proposal", proposal_status="running",
                      proposal_json=proposal.model_dump_json())
    store.rows.append(row)
    recover = AsyncMock(return_value=row.model_copy(update={"proposal_status": "failed"}))
    monkeypatch.setattr(history.message_access, "end_interrupted_proposal", recover)
    params = {"conversation_id": conversation.id}

    monkeypatch.setattr(history, "agent_caller", lambda request: True)
    external = client.get("/api/v1/chat/history", params=params).json()[0]
    assert external["proposal_status"] == "running"
    assert external["proposal"]["result"]["item_progress"] == {"processed": 0, "total": 1}
    recover.assert_not_awaited()

    monkeypatch.setattr(history, "agent_caller", lambda request: False)
    assert client.get("/api/v1/chat/history", params=params).json()[0]["proposal_status"] == "failed"
    recover.assert_awaited_once_with(row)


@pytest.mark.anyio
async def test_unpublished_card_is_hidden_and_preserves_browser_only_access(client, store, monkeypatch):
    from db.models.chat_message import ChatMessage

    conversation = await store.create(id="queue")
    card = Proposal(kind="filing", reason=FOLDER_NAME, filing=FilingCommand(folder_id="folder"), items=[_item()])
    row = ChatMessage(conversation_id=conversation.id, role="proposal", proposal_status="queued",
                      proposal_json=card.model_dump_json())
    store.rows.append(row)
    params = {"conversation_id": conversation.id}
    assert client.get("/api/v1/chat/history", params=params).json() == []
    monkeypatch.setattr(history, "agent_caller", lambda request: True)
    assert client.get("/api/v1/chat/history", params=params).status_code == 403


@pytest.mark.anyio
@pytest.mark.parametrize("operation", ["confirm", "cancel", "check", "save-draft", "attachments"])
async def test_unpublished_card_cannot_be_used_even_by_id(client, store, operation):
    from db.models.chat_message import ChatMessage

    conversation = await store.create(id="queue")
    row = ChatMessage(conversation_id=conversation.id, role="proposal", proposal_status="queued", proposal_json="{")
    store.rows.append(row)
    response = client.post(f"/api/v1/chat/proposals/{row.id}/{operation}", json={"selected_ids": []})
    assert response.status_code == 409 and "proposal_not_pending" in response.text
    assert row.proposal_status == "queued"
