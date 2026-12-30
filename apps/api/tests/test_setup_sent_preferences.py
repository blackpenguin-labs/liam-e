"""One-shot setup analysis uses only chat-scoped, authored mail excerpts."""

import asyncio
import json
from unittest.mock import AsyncMock, Mock

import pytest

from api.llm.base import ChatProviderHTTPError, ChatProviderResponseError
from api.preferences import sent_mail
from db.accessors import agent_access, chat_settings, mail_message, user_preference

PATH = "/api/v1/settings/setup/preferences"
BODY = {"recipient": "mistral"}
REPLY = mail_message.SetupSentMail(
    "sent-one",
    "Guten Tag,\r\n\r\nDer Termin passt für mich.\r\n\r\n"
    "Am Montag schrieb die Planung:\r\n\u00a0> Antwort von anderen\r\n> Fremde Grüße\r\n\r\n"
    "Viele Grüße\r\nAlex Beispiel",
    None, "absent", True,
)
HTML_REPLY = mail_message.SetupSentMail(
    "sent-two", "Flattened body includes HTML quote",
    '<p>Hallo zusammen,</p><p>Ich bringe den Plan.</p><div class="gmail_quote"><div>'
    '<blockquote>Text von anderen</blockquote></div></div><p>Bis bald<br>Alex</p>',
    "available", True,
)


def style(salutation, signature, *, mail=1):
    return json.dumps({
        "salutation": {"mail": mail, "value": salutation},
        "signature": {"mail": mail, "value": signature},
    })


@pytest.fixture
def model(monkeypatch):
    monkeypatch.setattr(sent_mail, "model_recipient", Mock(return_value="mistral"))
    monkeypatch.setattr(chat_settings, "granted_scope", AsyncMock(return_value=(4, ["empty", "work", "club"])))
    rows = {"empty": [], "work": [REPLY], "club": [HTML_REPLY]}
    monkeypatch.setattr(mail_message, "setup_sent_mail", AsyncMock(side_effect=lambda account, **_: rows[account]))
    monkeypatch.setattr(user_preference, "create", AsyncMock(side_effect=AssertionError("unexpected save")))
    provider = Mock(prepare=AsyncMock(), complete=AsyncMock(side_effect=[
        style("Guten Tag,", "Viele Grüße\nAlex Beispiel"),
        style("Hallo zusammen,", "Bis bald\nAlex"),
    ]))
    monkeypatch.setattr(sent_mail, "chat_provider", Mock(return_value=provider))
    return provider


def test_analysis_of_indexed_sent_mail_with_signature_below_quote(client, model):
    response = client.post(PATH, json=BODY)
    assert response.status_code == 200 and response.headers["Cache-Control"] == "no-store"
    assert response.json() == {
        "accounts": [
            {"account_id": "empty", "sample": "empty", "suggestions": []},
            {"account_id": "work", "sample": "ready", "suggestions": [
                {"key": "salutation", "value": "Guten Tag,", "source_message_id": REPLY.id},
                {"key": "signature", "value": "Viele Grüße\nAlex Beispiel", "source_message_id": REPLY.id},
            ]},
            {"account_id": "club", "sample": "ready", "suggestions": [
                {"key": "salutation", "value": "Hallo zusammen,", "source_message_id": HTML_REPLY.id},
                {"key": "signature", "value": "Bis bald\nAlex", "source_message_id": HTML_REPLY.id},
            ]},
        ],
        "answer_length": "short",
    }
    assert [call.args[0] for call in mail_message.setup_sent_mail.await_args_list] == ["empty", "work", "club"]
    model.prepare.assert_awaited_once()
    excerpts = [json.loads(call.kwargs["messages"][1]["content"]) for call in model.complete.await_args_list]
    assert excerpts == [
        [{"mail": 1, "pieces": ["Guten Tag,\n\nDer Termin passt für mich.", "Viele Grüße\nAlex Beispiel"]}],
        [{"mail": 1, "pieces": ["Hallo zusammen,\n\nIch bringe den Plan.", "Bis bald\nAlex"]}],
    ]
    user_preference.create.assert_not_awaited()


def test_only_verbatim_values_in_the_cited_excerpt_are_suggested(client, model):
    model.complete.side_effect = [
        style("guten tag", "Viele Grüße\nAlex Beispiel"),
        json.dumps({"salutation": {"mail": 2, "value": "Hallo zusammen,"},
                    "signature": {"mail": 1, "value": "Text von anderen"}}),
    ]
    response = client.post(PATH, json=BODY)
    assert response.status_code == 200
    assert [account["suggestions"] for account in response.json()["accounts"]] == [
        [],
        [{"key": "signature", "value": "Viele Grüße\nAlex Beispiel", "source_message_id": REPLY.id}],
        [],
    ]


def test_empty_index_uses_no_provider(client, model):
    mail_message.setup_sent_mail.side_effect = None
    mail_message.setup_sent_mail.return_value = []
    response = client.post(PATH, json=BODY)
    assert response.status_code == 200 and response.json()["answer_length"] is None
    sent_mail.chat_provider.assert_not_called()


@pytest.mark.parametrize("recipient", ["openai_compatible:https://model.example.test", "mistral:"])
def test_recipient_change_stops_before_index_or_model(client, model, recipient):
    sent_mail.model_recipient.return_value = recipient
    response = client.post(PATH, json=BODY)
    assert response.status_code == 409
    mail_message.setup_sent_mail.assert_not_awaited()
    sent_mail.chat_provider.assert_not_called()


def test_revoking_and_regranting_during_provider_prepare_stops_transfer(client, model):
    async def prepare():
        chat_settings.granted_scope.return_value = (6, ["empty", "work", "club"])

    model.prepare.side_effect = prepare
    response = client.post(PATH, json=BODY)
    assert response.status_code == 409
    model.complete.assert_not_awaited()


def test_revocation_after_transfer_hides_results_and_stops_other_accounts(client, model):
    async def complete(**kwargs):
        chat_settings.granted_scope.return_value = (5, [])
        assert not await kwargs["resend_allowed"]()
        return style("Guten Tag,", "Viele Grüße\nAlex Beispiel")

    model.complete.side_effect = complete
    response = client.post(PATH, json=BODY)
    assert response.status_code == 409
    assert response.json() == {"detail": "mail_setup_scope_changed"}
    model.complete.assert_awaited_once()


@pytest.mark.parametrize("accounts", [["work", "club"], ["club", "work"]])
def test_slow_account_does_not_discard_other_results(client, monkeypatch, model, accounts):
    monkeypatch.setattr(sent_mail, "TIMEOUT_SECONDS", 0.01)
    chat_settings.granted_scope.return_value = (4, ["empty", *accounts])

    async def complete(**kwargs):
        excerpts = json.loads(kwargs["messages"][1]["content"])
        if excerpts[0]["pieces"][0].startswith("Guten Tag,"):
            await asyncio.Event().wait()
        return style("Hallo zusammen,", "Bis bald\nAlex")

    model.complete.side_effect = complete
    response = client.post(PATH, json=BODY)
    assert response.status_code == 200 and response.headers["Cache-Control"] == "no-store"
    assert response.json() == {
        "accounts": [
            {"account_id": "empty", "sample": "empty", "suggestions": []},
            {"account_id": "club", "sample": "ready", "suggestions": [
                {"key": "salutation", "value": "Hallo zusammen,", "source_message_id": HTML_REPLY.id},
                {"key": "signature", "value": "Bis bald\nAlex", "source_message_id": HTML_REPLY.id},
            ]},
        ],
        "answer_length": "short",
    }
    assert model.complete.await_count == 2


def test_scope_revoked_during_timeout_discards_partial_results(client, monkeypatch, model):
    monkeypatch.setattr(sent_mail, "TIMEOUT_SECONDS", 0.01)

    async def complete(**_):
        if model.complete.await_count == 1:
            return style("Guten Tag,", "Viele Grüße\nAlex Beispiel")
        chat_settings.granted_scope.return_value = (5, [])
        await asyncio.Event().wait()

    model.complete.side_effect = complete
    response = client.post(PATH, json=BODY)
    assert response.status_code == 409
    assert response.json() == {"detail": "mail_setup_scope_changed"}


@pytest.mark.parametrize("failure, status", [("provider", 503), ("timeout", 504), ("invalid_json", 503), ("invalid_body", 422)])
def test_failures_hide_sensitive_details(client, monkeypatch, model, caplog, failure, status):
    sensitive = "Private excerpt from sample@example.test"
    payload = BODY
    if failure == "provider":
        model.complete.side_effect = RuntimeError(sensitive)
    elif failure == "timeout":
        monkeypatch.setattr(sent_mail, "TIMEOUT_SECONDS", 0.01)

        async def stall(**_):
            await asyncio.sleep(10)

        model.complete.side_effect = stall
    elif failure == "invalid_json":
        model.complete.side_effect = [sensitive]
    else:
        payload = {**BODY, "extra": sensitive}
    response = client.post(PATH, json=payload)
    assert response.status_code == status
    assert sensitive not in response.text and sensitive not in caplog.text
    assert "example.test" not in response.text and "example.test" not in caplog.text


@pytest.mark.parametrize("failure, logged", [
    (ChatProviderResponseError("Completion finished unsuccessfully"),
     "ChatProviderResponseError: Completion finished unsuccessfully"),
    (ChatProviderHTTPError(507), "ChatProviderHTTPError status=507"),
    (RuntimeError("Private excerpt from sample@example.test"), "RuntimeError"),
])
def test_failed_analysis_logs_the_error_kind_without_mail_content(client, model, caplog, failure, logged):
    model.complete.side_effect = failure
    assert client.post(PATH, json=BODY).status_code == 503
    assert f"Setup preference analysis failed: {logged}" in caplog.text
    assert "example.test" not in caplog.text


def test_timed_out_account_is_logged(client, monkeypatch, model, caplog):
    monkeypatch.setattr(sent_mail, "TIMEOUT_SECONDS", 0.01)

    async def stall(**_):
        await asyncio.sleep(10)

    model.complete.side_effect = stall
    assert client.post(PATH, json=BODY).status_code == 504
    assert caplog.text.count("Setup preference analysis timed out for one account") == 2


def test_model_gets_room_for_a_local_model(client, model):
    assert client.post(PATH, json=BODY).status_code == 200
    assert model.complete.await_args.kwargs["max_tokens"] == 2_000
    assert sent_mail.TIMEOUT_SECONDS == 60


@pytest.mark.parametrize("enabled, detail", [(False, "agent_access_disabled"), (True, "agent_operation_refused")])
def test_agent_cannot_run_analysis(client, monkeypatch, model, enabled, detail):
    monkeypatch.setattr(agent_access, "is_enabled", AsyncMock(return_value=enabled))
    response = client.post(PATH, json=BODY, headers={"x-api-key": "test-only"})
    assert response.status_code == 403 and response.json() == {"detail": detail}
    sent_mail.chat_provider.assert_not_called()


@pytest.mark.parametrize("text, html, expected", [
    ("Own message\n\nOn Monday, the team\nwrote:\nUnmarked reply text", None, ["Own message"]),
    ("Own message\n\nLe lundi, Sam Exemple\na écrit :\nUnmarked reply text", None, ["Own message"]),
    ("Own message\n\nSam Example schrieb:\nUnmarked reply text", None, ["Own message"]),
    ("Own message\n\n-----Original Message-----\nForwarded text", None, ["Own message"]),
    ("Own message\n\nVon: sample@example.test\nForwarded text", None, ["Own message"]),
    ("Flattened copy", '<p>Own message</p><div id="divRplyFwdMsg">From:</div><p>Forwarded text</p>', ["Own message"]),
])
def test_unprefixed_quote_tails_are_dropped(text, html, expected):
    sample = sent_mail._sample(mail_message.SetupSentMail("mail", text, html, "available" if html else "absent"))
    assert sample.pieces == expected


@pytest.mark.parametrize("separator, attribution, gap", [
    ("\n\n", "El lunes, Sam Muestra <sam@example.test> escribió:", "\n"),
    ("\n\n", "El lunes, Sam Muestra <sam@example.test> escribió: \t", "\n\n \t\n"),
    ("\n \t\n", "El lunes, Sam Muestra <sam@example.test>\nescribió:", "\n"),
    ("\n", "Il giorno lunedì, Sam Esempio <sam@example.test>\nha scritto:", "\n"),
    ("\n\n", "Montag, <sam@example.test>\nSam Beispiel schrieb:", "\n"),
    ("\n", "Montag, <sam@example.test>\nSam Beispiel\nschrieb:", "\n\n \t\n"),
    ("\n", "Sam Beispiel\n<sam@example.test>\nschrieb:", "\n"),
    ("\n\n", "Montag, 10 Uhr\nSam Beispiel schrieb\n<sam@example.test>:", "\n"),
    ("\n \t\n", "Montag, 10 Uhr\nSam Beispiel\nschrieb:", "\n"),
    ("\n", "Am Montag schrieb Sam Beispiel\n<sam@example.test>:", "\n"),
    ("\n", "Am Montag schrieb\nSam Beispiel\n<sam@example.test>:", "\n"),
    ("\n\n", "月曜日にサムさんが書きました：", "\n\n"),
])
def test_localized_reply_attribution_is_dropped_with_quote(separator, attribution, gap):
    authored = "Hello,\n\nMy answer:\nThat works for me."
    signature = "Regards\nAlex"
    text = f"{authored}{separator}{attribution}{gap} > Quoted text\n> More quoted text\n\n{signature}"
    sample = sent_mail._sample(mail_message.SetupSentMail("mail", text, None, "absent", True))
    assert sample.pieces == [authored, signature]


@pytest.mark.parametrize("attribution", [
    "El lunes, Sam Muestra <sam@example.test> escribió:",
    "El lunes, Sam Muestra\nescribió:",
    "Sam Beispiel schrieb:",
    "Sam Beispiel <sam@example.test>\nschrieb:",
    "Montag, <sam@example.test>\nSam Beispiel schrieb:",
    "Sam Beispiel schrieb\n<sam@example.test>:",
    "月曜日にサムさんが書きました：",
])
def test_attribution_directly_after_signature_keeps_authored_paragraph(attribution):
    authored = "Thanks.\nRegards\nAlex"
    text = f"{authored}\n{attribution}\n> Quoted text"
    sample = sent_mail._sample(mail_message.SetupSentMail("mail", text, None, "absent", True))
    assert sample.pieces == [authored]


@pytest.mark.parametrize("signature", ["Alex", "Viele Grüße\nAlex", "Montag, 10 Uhr\nAlex"])
@pytest.mark.parametrize("attribution", [
    "Sam Beispiel <sam@example.test> schrieb:",
    "<sam@example.test> schrieb:",
    "Sam Beispiel schrieb:",
    "Sam Beispiel <sam@example.test>\nschrieb:",
    "Sam Beispiel schrieb\n<sam@example.test>:",
])
@pytest.mark.parametrize("contact", ["", "\nalex@example.test"])
def test_complete_attribution_keeps_the_preceding_signature_paragraph(signature, attribution, contact):
    authored = f"Danke.\n\n{signature}{contact}"
    text = f"{authored}\n{attribution}\n> Quoted text"
    sample = sent_mail._sample(mail_message.SetupSentMail("mail", text, None, "absent", True))
    assert sample.pieces == [authored]


@pytest.mark.parametrize("ending", [
    "schrieb:",
    "sam@example.test\nschrieb:",
    "Sam Beispiel schrieb\n<sam@example.test>:",
])
def test_wrapped_attribution_without_a_date_preserves_ambiguous_line(ending):
    authored = "Danke.\n\nSam Beispiel"
    text = f"{authored}\n{ending}\n> Quoted text"
    sample = sent_mail._sample(mail_message.SetupSentMail("mail", text, None, "absent", True))
    assert sample.pieces == [authored]


def test_authored_colon_at_end_without_following_quote_is_kept():
    authored = "Hello,\n\nMy answer:"
    sample = sent_mail._sample(mail_message.SetupSentMail("mail", authored, None, "absent"))
    assert sample.pieces == [authored]


@pytest.mark.parametrize("attribution_like_text", [
    "Montag, <sam@example.test>\nSam Beispiel schrieb:",
    "Sam Beispiel <sam@example.test>\nschrieb:",
    "Sam Beispiel\n<sam@example.test>\nschrieb:",
    "Am Montag schrieb Sam Beispiel\n<sam@example.test>:",
    "Am Montag\nSam Beispiel schrieb:",
    "Am Montag\nSam Beispiel\nschrieb:",
])
def test_german_wrapped_attribution_without_following_quote_is_kept(attribution_like_text):
    authored = f"Hallo,\n\n{attribution_like_text}\nDer Plan steht.\n\nViele Grüße\nAlex"
    sample = sent_mail._sample(mail_message.SetupSentMail("mail", authored, None, "absent"))
    assert sample.pieces == [authored]


def test_excerpt_caps_and_length_use_authored_text():
    text = "Hello\n\n" + "word " * 400 + "\n\nRegards\nAlex\n> " + "quote " * 400
    sample = sent_mail._sample(mail_message.SetupSentMail("mail", text, None, "absent"))
    assert sum(map(len, sample.pieces)) == sent_mail.EXCERPT_CHARS
    assert sample.pieces[0].startswith("Hello") and sample.pieces[1].endswith("Regards\nAlex")
    assert all("quote" not in part for part in sample.pieces)
    assert sample.words == 403


@pytest.mark.parametrize("text", [
    "Own message\n\nUnmarked reply text",
    "Own message\n\nSam Beispiel <sam@example.test>\nschrieb:\nUnmarked reply text",
])
def test_legacy_flattened_reply_without_boundaries_is_not_sent(client, model, text):
    mail_message.setup_sent_mail.side_effect = None
    mail_message.setup_sent_mail.return_value = [
        mail_message.SetupSentMail("flattened", text, None, "pending", True),
    ]
    response = client.post(PATH, json=BODY)
    assert response.status_code == 200 and response.json()["answer_length"] is None
    assert {account["sample"] for account in response.json()["accounts"]} == {"unusable"}
    sent_mail.chat_provider.assert_not_called()
