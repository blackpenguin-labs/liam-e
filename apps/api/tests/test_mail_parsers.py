import base64
import json
import time
from email.message import EmailMessage
from pathlib import Path

import pytest

from api.mail import headers, sync_connector, sync_gmail, sync_graph, sync_imap, sync_types


def test_sender_address_decodes_and_lowercases():
    value = '=?utf-8?q?M=C3=BCller?= <Max.Mueller@Example.org>'
    assert headers.sender_address(value) == 'max.mueller@example.org'
    assert headers.sender_name(value) == 'Müller'
    assert headers.sender_name('sender@example.org') == 'sender'
    assert headers.parse_list_unsubscribe('<https://example.org/u>, <mailto:u@example.org>') == ['https://example.org/u', 'mailto:u@example.org']


def test_parse_rfc822_reads_unsubscribe_headers():
    parsed = sync_imap.parse_rfc822(RAW, max_body_chars=100)
    assert parsed['list_unsubscribe'] == '<https://news.example/u?id=1>, <mailto:abmelden@news.example>'
    assert parsed['list_unsubscribe_post'] == 'List-Unsubscribe=One-Click'


def test_parse_rfc822_splits_to_and_cc():
    parsed = sync_imap.parse_rfc822(RAW, max_body_chars=100)
    assert json.loads(parsed['recipients_json']) == ['a@example.org']
    assert json.loads(parsed['cc_json']) == ['b@example.org']


def test_parse_rfc822_reads_message_id_and_references():
    parsed = sync_imap.parse_rfc822(RAW, max_body_chars=100)
    assert parsed['rfc_message_id'] == '<id@example.org>'
    assert parsed['references'] == '<parent@example.org>'


def test_parse_rfc822_attachment_metadata():
    parsed = sync_imap.parse_rfc822(RAW, max_body_chars=100)
    assert json.loads(parsed['attachments_json']) == [{'name': 'Abrechnung_2025.pdf', 'size': 217088, 'content_type': 'application/pdf'}]


def test_gmail_parse_flags_and_labels():
    parsed = sync_gmail.parse_message(fixture('gmail_message.json'), max_body_chars=100)
    assert not parsed['is_read'] and parsed['is_flagged']
    assert json.loads(parsed['labels_json']) == ['UNREAD', 'STARRED']


def test_graph_parse_headers_and_flag():
    parsed = sync_graph.parse_message(fixture('graph_message.json'), folder='INBOX', max_body_chars=100)
    assert parsed['rfc_message_id'] == '<id>' and parsed['is_flagged']
    assert parsed['list_unsubscribe'] == '<https://example.org>'


def test_connector_parse_labels():
    parsed = sync_connector.parse_message(fixture('connector_thread.json')['messages'][0], thread_id='1', folder='INBOX', max_body_chars=100)
    assert not parsed['is_read'] and not parsed['is_flagged']
    assert json.loads(parsed['labels_json']) == ['CATEGORY_PROMOTIONS', 'UNREAD', 'INBOX']
    assert parsed['rfc_message_id'] == ''
    assert parsed['references'] == parsed['list_unsubscribe'] == parsed['list_unsubscribe_post'] == ''
    assert parsed['sender_address'] == 'news@gartenmarkt.example'
    assert json.loads(parsed['cc_json']) == json.loads(parsed['attachments_json']) == []


FIXTURES = Path(__file__).parent / 'fixtures'
RAW = (FIXTURES / 'newsletter.eml').read_bytes()


def fixture(name):
    return json.loads((FIXTURES / name).read_text())


def test_sender_address_unknown_charset_does_not_raise():
    value = "=?x-unknown?q?abc?= <a@example.org>"
    assert headers.sender_address(value) == "a@example.org"
    assert headers.sender_name(value)


def test_sender_address_ignores_encoded_word_as_address():
    assert headers.sender_address("=?utf-8?q?boss@corp.example?= <evil@attacker.example>") == "evil@attacker.example"
    assert headers.sender_address("=?utf-8?q?boss@corp.example?=") == ""


def test_sender_address_unquoted_comma_falls_back_to_angle_address():
    assert headers.sender_address("Doe, John <john@example.org>") == "john@example.org"


def test_parse_rfc822_survives_unknown_charset():
    raw = b"From: =?x-unknown?q?abc?= <a@example.org>\r\nSubject: =?x-unknown?q?xyz?=\r\n\r\nBody"
    assert sync_imap.parse_rfc822(raw, max_body_chars=100)["sender_address"] == "a@example.org"


def test_parse_rfc822_display_name_with_encoded_comma():
    raw = b"From: =?utf-8?q?M=C3=BCller=2C_Max?= <max@example.org>\r\n\r\nBody"
    assert sync_imap.parse_rfc822(raw, max_body_chars=100)["sender_address"] == "max@example.org"


def test_graph_fetch_attachments_follows_next_link():
    import asyncio
    import httpx

    def handler(request):
        if request.url.path == "/next":
            return httpx.Response(200, json={"value": [{"name": "second"}]})
        assert request.url.params["$select"] == "id,name,size,contentType"
        return httpx.Response(200, json={"value": [{"name": "first"}], "@odata.nextLink": "https://graph.microsoft.com/next"})

    async def run():
        async with httpx.AsyncClient(base_url="https://graph.microsoft.com", transport=httpx.MockTransport(handler)) as client:
            return await sync_graph.fetch_attachments(client, "id", {})

    assert asyncio.run(run()) == [{"name": "first"}, {"name": "second"}]


def test_graph_fetch_attachments_error_returns_none():
    import asyncio
    import httpx

    async def run():
        async with httpx.AsyncClient(base_url="https://graph.microsoft.com", transport=httpx.MockTransport(lambda request: httpx.Response(429))) as client:
            return await sync_graph.fetch_attachments(client, "id", {})

    assert asyncio.run(run()) is None


def test_graph_parse_keeps_has_attachments_without_metadata():
    parsed = sync_graph.parse_message({"id": "id", "hasAttachments": True}, folder="INBOX", max_body_chars=100)
    assert parsed["has_attachments"] is True
    assert parsed["attachments_json"] == "[]"


def test_parse_rfc822_recipients_with_encoded_commas():
    raw = (b"From: =?utf-8?q?M=C3=BCller=2C_Max?= <max@example.org>\r\n"
           b"To: =?utf-8?q?M=C3=BCller=2C_Max?= <to@example.org>\r\n"
           b"Cc: =?utf-8?q?M=C3=BCller=2C_Max?= <cc@example.org>\r\n\r\n")
    parsed = sync_imap.parse_rfc822(raw, max_body_chars=100)
    assert json.loads(parsed["recipients_json"]) == ["to@example.org"]
    assert json.loads(parsed["cc_json"]) == ["cc@example.org"]


def test_graph_fetch_attachments_limits_pages():
    import asyncio
    import httpx

    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(200, json={"value": [{"name": str(len(calls))}], "@odata.nextLink": "https://graph.microsoft.com/next"})

    async def run():
        async with httpx.AsyncClient(base_url="https://graph.microsoft.com", transport=httpx.MockTransport(handler)) as client:
            return await sync_graph.fetch_attachments(client, "id", {})

    assert len(asyncio.run(run())) == 5
    assert len(calls) == 5


def test_sender_address_ignores_angle_address_inside_encoded_word():
    assert headers.sender_address("Doe, John <real@sender.example> =?utf-8?q?_<victim@corp.example>?=") == "real@sender.example"
    assert headers.sender_address("real@sender.example =?utf-8?q?_<victim@corp.example>?=") == "real@sender.example"


def test_sender_address_ignores_angle_address_inside_comment():
    assert headers.sender_address("(Attacker <victim@corp.example>)") == ""
    assert headers.sender_address("x (Attacker <victim@corp.example>)") == ""


def test_sender_address_domain_bearing_invalid_mailbox_is_ambiguous():
    assert headers.sender_address("\"evil x\"@attacker.example, Bank <service@bank.example>") == ""


@pytest.mark.parametrize(("value", "expected"), [
    ("=?utf-8?q?M=C3=BCller?= <Max.Mueller@Example.org>", "max.mueller@example.org"),
    ("=?x-unknown?q?abc?= <a@example.org>", "a@example.org"),
    ("=?utf-8?q?boss@corp.example?= <evil@attacker.example>", "evil@attacker.example"),
    ("=?utf-8?q?boss@corp.example?=", ""),
    ("Doe, John <john@example.org>", "john@example.org"),
    ("\"Doe, John\" <john@example.org>", "john@example.org"),
    ("=?utf-8?q?M=C3=BCller=2C_Max?= <max@example.org>", "max@example.org"),
    ("Doe, John <real@sender.example> =?utf-8?q?_<victim@corp.example>?=", "real@sender.example"),
    ("real@sender.example =?utf-8?q?_<victim@corp.example>?=", "real@sender.example"),
    ("=?utf-8?q?_<victim@corp.example>?= <real@sender.example>", "real@sender.example"),
    ("(Attacker <victim@corp.example>)", ""),
    ("x (Attacker <victim@corp.example>)", ""),
    ("a, b \"q <victim@corp.example>\"", ""),
    ("\"x <victim@corp.example>\"", ""),
    ("a@evil.example, Bank <service@bank.example>", ""),
    ("\"evil x\"@attacker.example, Bank <service@bank.example>", ""),
    ("plain@Example.ORG", "plain@example.org"),
    ("<A@Example.ORG>", "a@example.org"),
    ("", ""),
    ("Group: a@example.org, c@example.net;", ""),
])
def test_sender_paths_agree(value, expected):
    raw = b"From: " + value.encode() + b"\r\nSubject: s\r\n\r\nx\r\n"
    assert headers.sender_address(value) == sync_imap.parse_rfc822(raw, max_body_chars=100)["sender_address"] == expected


def test_sender_address_ignores_angle_address_inside_quotes():
    assert headers.sender_address('a, b "q <victim@corp.example>"') == ""
    assert headers.sender_address('"x <victim@corp.example>"') == ""


def test_parse_rfc822_unquoted_comma_display_name():
    raw = b"From: Doe, John <john@example.org>\r\n\r\n"
    assert sync_imap.parse_rfc822(raw, max_body_chars=100)["sender_address"] == "john@example.org"


def test_sender_address_several_mailboxes_is_empty_on_both_paths():
    value = "a@evil.example, Bank <service@bank.example>"
    assert headers.sender_address(value) == ""
    assert sync_imap.parse_rfc822(f"From: {value}\r\n\r\n".encode(), max_body_chars=100)["sender_address"] == ""


def test_graph_fetch_attachments_refuses_foreign_next_link():
    assert _graph_next_link("https://evil.example/collect") == (None, 1)


def test_graph_fetch_attachments_refuses_other_port():
    assert _graph_next_link("https://graph.microsoft.com:8443/v1.0/me/messages/1/attachments?$skip=1") == (None, 1)
    assert _graph_next_link("https://graph.microsoft.com:0/next") == (None, 1)


def test_graph_fetch_attachments_refuses_plain_http_next_link():
    assert _graph_next_link("http://graph.microsoft.com/next") == (None, 1)


def test_graph_fetch_attachments_refuses_userinfo_and_invalid_url():
    assert _graph_next_link("https://user@graph.microsoft.com/next") == (None, 1)
    assert _graph_next_link("https://[invalid") == (None, 1)


def _graph_next_link(link):
    import asyncio
    import httpx

    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(200, json={"value": [], "@odata.nextLink": link})

    async def run():
        async with httpx.AsyncClient(base_url="https://graph.microsoft.com", transport=httpx.MockTransport(handler)) as client:
            return await sync_graph.fetch_attachments(client, "id", {"Authorization": "Bearer test"})

    result = asyncio.run(run())
    return result, len(calls)


def test_graph_fetch_attachments_malformed_json_returns_none():
    import asyncio
    import httpx

    async def run():
        async with httpx.AsyncClient(base_url="https://graph.microsoft.com", transport=httpx.MockTransport(lambda request: httpx.Response(200, text="not json"))) as client:
            return await sync_graph.fetch_attachments(client, "id", {})

    assert asyncio.run(run()) is None


def test_parse_rfc822_reads_reply_to():
    raw = b"From: Ada <ada@example.org>\r\nReply-To: Support <help@example.org>, other@example.org\r\n\r\nBody"
    parsed = sync_imap.parse_rfc822(raw, max_body_chars=100)
    assert json.loads(parsed["reply_to_json"]) == ["help@example.org", "other@example.org"]
    assert json.loads(sync_imap.parse_rfc822(RAW, max_body_chars=100)["reply_to_json"]) == []


def test_gmail_parse_reads_reply_to_header():
    message = {"id": "1", "payload": {"headers": [{"name": "From", "value": "ada@example.org"}, {"name": "Reply-To", "value": "Help <help@example.org>"}]}}
    assert json.loads(sync_gmail.parse_message(message, max_body_chars=100)["reply_to_json"]) == ["help@example.org"]
    assert json.loads(sync_gmail.parse_message(fixture("gmail_message.json"), max_body_chars=100)["reply_to_json"]) == []


def test_graph_parse_reads_reply_to():
    message = {"id": "1", "replyTo": [{"emailAddress": {"address": "help@example.org"}}, {"emailAddress": {}}]}
    assert json.loads(sync_graph.parse_message(message, folder="INBOX", max_body_chars=100)["reply_to_json"]) == ["help@example.org"]
    assert json.loads(sync_graph.parse_message(fixture("graph_message.json"), folder="INBOX", max_body_chars=100)["reply_to_json"]) == []


def test_graph_parse_falls_back_to_the_reply_to_header_without_reply_to_field():
    # An old delta cursor's projection has no replyTo, but it still selects internetMessageHeaders.
    message = {"id": "1", "internetMessageHeaders": [{"name": "Reply-To", "value": "Help <help@example.org>, other@example.org"}]}
    assert json.loads(sync_graph.parse_message(message, folder="INBOX", max_body_chars=100)["reply_to_json"]) == ["help@example.org", "other@example.org"]
    selected = {**message, "replyTo": [{"emailAddress": {"address": "field@example.org"}}]}
    assert json.loads(sync_graph.parse_message(selected, folder="INBOX", max_body_chars=100)["reply_to_json"]) == ["field@example.org"]


def test_connector_parse_has_no_reply_to():
    parsed = sync_connector.parse_message(fixture("connector_thread.json")["messages"][0], thread_id="1", folder="INBOX", max_body_chars=100)
    assert "reply_to_json" not in parsed


# Mail bodies: every provider path turns HTML into the same readable text (DESIGN.md §9.3: mail shows as text).
TEMPLATE_HTML = (FIXTURES / 'template_mail.html').read_text()
TEMPLATE_TEXT = (
    'Waffeltag – Helfer gesucht\n\n'
    'Am Freitag, 21. November, findet der Waffeltag statt.\nWir suchen Helfer & Kuchenspenden.\n\n'
    '• Aufbau ab 8 Uhr\n• Verkauf ab 10 Uhr\n\n'
    'Hallo,\n\nbis bald!\n\n'
    'Melde dich bis Donnerstag: Jetzt anmelden'
)


def _imap_raw(plain: str | None, html: str | None) -> bytes:
    message = EmailMessage()
    message['From'] = 'Fox Education <no-reply@fox.example>'
    message['Subject'] = 'Waffeltag'
    if plain is not None:
        message.set_content(plain)
    if html is not None:
        if plain is None:
            message.set_content(html, subtype='html')
        else:
            message.add_alternative(html, subtype='html')
    return bytes(message)


def _b64(text: str) -> str:
    return base64.urlsafe_b64encode(text.encode()).decode().rstrip('=')


def _parse(provider: str, plain: str | None, html: str | None) -> dict:
    if provider == 'imap':
        return sync_imap.parse_rfc822(_imap_raw(plain, html), max_body_chars=200_000)
    if provider == 'gmail':
        parts = [{'mimeType': mime, 'body': {'data': _b64(text)}} for mime, text in (('text/plain', plain), ('text/html', html)) if text is not None]
        return sync_gmail.parse_message({'id': 'g1', 'payload': {'mimeType': 'multipart/alternative', 'headers': [], 'parts': parts}}, max_body_chars=200_000)
    if provider == 'graph':
        # Graph hands out one body: HTML when the mail has HTML.
        body = {'contentType': 'html', 'content': html} if html is not None else {'contentType': 'text', 'content': plain}
        return sync_graph.parse_message({'id': 'm1', 'body': body}, folder='INBOX', max_body_chars=200_000)
    return sync_connector.parse_message({'id': 'c1', 'plaintextBody': plain or '', 'htmlBody': html or ''}, thread_id='t1', folder='INBOX', max_body_chars=200_000)


PROVIDERS = ['imap', 'gmail', 'graph', 'connector']


@pytest.mark.parametrize('provider', PROVIDERS)
def test_html_only_mail_becomes_readable_text_on_every_provider(provider):
    parsed = _parse(provider, None, TEMPLATE_HTML)
    assert parsed['body_text'] == TEMPLATE_TEXT
    assert parsed['snippet'].startswith('Waffeltag – Helfer gesucht Am Freitag')


PLAIN_LETTER = 'Hallo zusammen,\n\n' + 'am Freitag ist Waffeltag, und wir suchen noch Helfer für den Stand. ' * 4 + '\n\nViele Grüße'


@pytest.mark.parametrize('provider', ['imap', 'gmail', 'connector'])
def test_plain_part_wins_over_html_part(provider):
    assert _parse(provider, PLAIN_LETTER + '\n', TEMPLATE_HTML)['body_text'] == PLAIN_LETTER


@pytest.mark.parametrize('provider', ['imap', 'gmail', 'connector'])
def test_a_short_plain_part_wins_over_html_saying_the_same(provider):
    assert _parse(provider, 'Danke, bis morgen.\n', '<p>Danke, bis <b>morgen</b>.</p>')['body_text'] == 'Danke, bis morgen.'


@pytest.mark.parametrize('provider', ['imap', 'gmail', 'connector'])
def test_a_stub_plain_part_gives_way_to_the_html_text(provider):
    # Newsletters often send only "view this in your browser" as their plain-text part.
    assert _parse(provider, 'Diese E-Mail im Browser ansehen.\n', TEMPLATE_HTML)['body_text'] == TEMPLATE_TEXT


@pytest.mark.parametrize('provider', ['imap', 'gmail', 'connector'])
def test_blank_plain_part_falls_back_to_html(provider):
    assert _parse(provider, ' \n', TEMPLATE_HTML)['body_text'] == TEMPLATE_TEXT


@pytest.mark.parametrize('html, text', [
    ('<title>Hallo<body><p>Inhalt</p>', 'Hallo\n\nInhalt'),  # an unclosed <title> would swallow the mail
    ('<html><title>Hallo<p>Inhalt</p>', 'Hallo\n\nInhalt'),
    ('<head><style>p{color:red}</style><p>Inhalt', 'Inhalt'),  # body content ends an open <head>
    ('<body><p>a</p><head><p>b</p>', 'a\n\nb'),  # a stray <head> inside the body hides nothing
    ('<noscript>Ohne Skript<p>sichtbar</p></noscript>', 'Ohne Skript\n\nsichtbar'),  # mail clients run no scripts
    ('<ul><li><img src="x"></li></ul><p>Danach</p>', 'Danach'),  # an image-only item leaves no bullet behind
    ('<pre>def f():\n    return 1</pre>', 'def f():\n    return 1'),  # <pre> keeps its indentation
    ('<p>vor</p><pre>\n  eingerückt\n    tiefer</pre><p>nach</p>', 'vor\n\n  eingerückt\n    tiefer\n\nnach'),
])
def test_html_to_text_survives_broken_and_unusual_markup(html, text):
    assert sync_types.html_to_text(html) == text


def test_an_unclosed_style_still_hides_what_follows():
    # Negative case: browsers render nothing after an unclosed <style> either; no retry brings CSS back.
    assert sync_types.html_to_text('<p>Text</p><style>p { margin: 0 }') == 'Text'


def test_deeply_nested_skipped_elements_cost_linear_time():
    # Mail is untrusted: 50 000 nested <template> and stray end tags took a minute with an unbounded
    # stack (every end tag searched it), and the sync worker stood still.
    count = 50_000
    html = '<template>' * count + '</style></head>' * count + '</template>' * count + '<p>Hallo</p>'
    started = time.perf_counter()
    assert sync_types.html_to_text(html) == 'Hallo'
    assert sync_types.html_to_text('<template>' * count + 'Versteckt') == ''
    assert time.perf_counter() - started < 3


def test_text_stays_hidden_while_untracked_deep_elements_close():
    # Beyond the tracked depth, end tags first close the untracked openings, never the outer ones.
    depth = sync_types._MAX_SKIP_DEPTH + 1
    html = '<template>' * depth + '</template>' * (depth - 1) + 'Versteckt' + '</template>' + 'Sichtbar'
    assert sync_types.html_to_text(html) == 'Sichtbar'
    assert sync_types.html_to_text('<template>' * depth + '</template>' * depth + '<p>Danach</p>') == 'Danach'


def test_large_html_is_read_to_the_end():
    # An inline image of several MB before the text (data URI) must not cost the text.
    image = '<img src="data:image/png;base64,' + 'A' * 5_000_000 + '">'
    started = time.perf_counter()
    assert sync_types.html_to_text(image + '<p>Frist am Freitag</p>') == 'Frist am Freitag'
    assert time.perf_counter() - started < 3


def test_html_to_text_drops_styles_scripts_title_and_comments():
    text = sync_types.html_to_text(TEMPLATE_HTML)
    for leaked in ('margin', '{', '96', 'Neue Mitteilung', 'nicht anzeigen', 'mso', '<'):
        assert leaked not in text


def test_html_to_text_without_readable_content_is_empty():
    assert sync_types.html_to_text('<html><head><style>p{margin:0}</style></head><body><img src="x.png"></body></html>') == ''


def test_html_to_text_survives_broken_markup():
    # An unclosed <head> must not swallow the mail, and a self-closed <style/> must not hide what follows.
    assert sync_types.html_to_text('<head><style>p{margin:0}</style><body><p>Hallo</p>') == 'Hallo'
    assert sync_types.html_to_text('<p>Vor</p><style/><p>Nach</p>') == 'Vor\n\nNach'


def test_html_to_text_keeps_preformatted_lines():
    assert sync_types.html_to_text('<pre>Zeile 1\nZeile 2</pre>') == 'Zeile 1\nZeile 2'


def test_parse_rfc822_reads_text_with_unknown_charset():
    raw = b'From: a@example.org\r\nContent-Type: text/plain; charset="x-unknown"\r\n\r\nHallo Welt'
    assert sync_imap.parse_rfc822(raw, max_body_chars=100)['body_text'] == 'Hallo Welt'


# What the mail index cannot hold as it is (#524): U+0000, half a surrogate pair, a subject or From
# header of any length, and an "address" longer than an address can be.
NUL, HALF = "\x00", "\ud83d"


def _rfc822(subject, sender, body, snippet):
    head = f"From: {sender}\r\nSubject: {subject}\r\nMessage-ID: <id{NUL}@example.org>\r\n"
    return sync_imap.parse_rfc822((head + f"Content-Type: text/plain; charset=utf-8\r\n\r\n{body}").encode(), max_body_chars=10_000)


def _gmail(subject, sender, body, snippet):
    return sync_gmail.parse_message({"id": "1", "threadId": "t1", "snippet": snippet, "payload": {
        "mimeType": "text/plain", "headers": [{"name": "From", "value": sender}, {"name": "Subject", "value": subject}],
        "body": {"data": base64.urlsafe_b64encode(body.encode()).decode()}}}, max_body_chars=10_000)


def _graph(subject, sender, body, snippet):
    return sync_graph.parse_message({"id": "1", "subject": subject, "from": {"emailAddress": {"address": sender}},
                                     "body": {"contentType": "html", "content": f"<p>{body}</p>"}}, folder="INBOX", max_body_chars=10_000)


def _connector(subject, sender, body, snippet):
    return sync_connector.parse_message({"id": "1", "subject": subject, "sender": sender, "snippet": snippet,
                                         "plaintextBody": body, "htmlBody": f"<p>{body}</p>"}, thread_id="t", folder="INBOX", max_body_chars=10_000)


PARSERS = {"imap": _rfc822, "gmail": _gmail, "graph": _graph, "connector": _connector}
# Raw IMAP bytes cannot carry half a surrogate pair: the mail parser already replaces such bytes.
UNSTORABLE = [(provider, char) for provider in PARSERS for char in (NUL, HALF) if (provider, char) != ("imap", HALF)]


def _strings(row):
    return {key: value for key, value in row.items() if isinstance(value, str)}


@pytest.mark.parametrize(("provider", "char"), UNSTORABLE, ids=lambda value: value if value in PARSERS else f"U+{ord(value):04X}")
def test_every_parser_removes_characters_the_database_rejects(provider, char):
    row = PARSERS[provider](f"Quar{char}terly re{char}port", f"Sen{char}der <sender@example.org>", f"First{NUL} line", f"First{char} line")
    assert (row["subject"], row["sender"], row["sender_address"]) == ("Quarterly report", "Sender <sender@example.org>", "sender@example.org")
    assert (row["body_text"], row["snippet"]) == ("First line", "First line")
    if provider in ("graph", "connector"):
        assert row["body_html"] == "<p>First line</p>"
    assert not [key for key, value in _strings(row).items() if sync_types._UNSTORABLE.search(value)]


@pytest.mark.parametrize("provider", PARSERS)
def test_every_parser_caps_subject_and_sender(provider):
    row = PARSERS[provider]("S" * 5_000, "N" * 5_000 + " <sender@example.org>", "Body", "Body")
    assert row["subject"] == "S" * sync_types.MAX_HEADER_CHARS
    assert row["sender"] == "N" * sync_types.MAX_HEADER_CHARS
    # The address is read from the whole header, before the cap.
    assert row["sender_address"] == "sender@example.org"


@pytest.mark.parametrize("provider", PARSERS)
def test_every_parser_stores_no_address_longer_than_an_address(provider):
    longest = "a" * 64 + "@" + "b" * 251 + ".org"
    assert len(longest) == sync_types.MAX_ADDRESS_CHARS
    assert PARSERS[provider]("Subject", longest, "Body", "Body")["sender_address"] == longest
    row = PARSERS[provider]("Subject", "a" + longest, "Body", "Body")
    assert row["sender_address"] == ""
    assert row["sender"] == "a" + longest  # what the mail claimed stays readable


@pytest.mark.parametrize("provider", PARSERS)
def test_every_parser_keeps_an_ordinary_mail_unchanged(provider):
    subject, sender, body = "Größe der Lieferung 東京 🙂", "Erika Beispiel <erika@example.org>", "Zeile eins\nZeile zwei 🙂"
    row = PARSERS[provider](subject, sender, body, "Zeile eins Zeile zwei 🙂")
    assert (row["subject"], row["sender"], row["sender_address"]) == (subject, sender, "erika@example.org")
    assert row["body_text"] == (body if provider != "graph" else "Zeile eins Zeile zwei 🙂")
    assert row["snippet"] == "Zeile eins Zeile zwei 🙂"
    assert row.get("provider_uid") == (None if provider == "imap" else "1")


def test_storable_leaves_the_provider_ids_alone():
    ids = {"folder": "INBOX", "provider_uid": f"a{NUL}b", "imap_uidvalidity": "7", "thread_id": f"t{HALF}1"}
    row = sync_types.storable({**ids, "subject": f"a{NUL}b", "is_read": False})
    assert row == {**ids, "subject": "ab", "is_read": False}


def _provider_thread(provider, thread):
    """The thread id a provider's own answer names, as its parser returns it."""
    if provider == "gmail":
        return sync_gmail.parse_message({"id": "1", "threadId": thread, "payload": {}}, max_body_chars=100)["thread_id"]
    if provider == "graph":
        return sync_graph.parse_message({"id": "1", "conversationId": thread}, folder="INBOX", max_body_chars=100)["thread_id"]
    return sync_connector.parse_message({"id": "1"}, thread_id=thread, folder="INBOX", max_body_chars=100)["thread_id"]


@pytest.mark.parametrize("provider", ["gmail", "graph", "connector"])
@pytest.mark.parametrize("thread", ["AAQkAGI2-thread_1=", f"thread{NUL}1", f"thread{HALF}1"], ids=["ordinary", "U+0000", "U+D83D"])
def test_a_thread_id_from_the_provider_is_never_changed(provider, thread):
    # It goes back to the provider (a reread by thread, a reply): a cleaned id would name another thread.
    assert _provider_thread(provider, thread) == thread


def _imap_thread(message_id):
    raw = f"From: sender@example.org\r\nMessage-ID: {message_id}\r\n\r\nBody".encode()
    row = sync_imap.parse_rfc822(raw, max_body_chars=100)
    return row["thread_id"], row["rfc_message_id"]


def test_an_imap_mail_is_linked_by_its_message_id_unless_the_index_cannot_hold_it():
    assert _imap_thread("<thread-1@example.org>") == ("<thread-1@example.org>", "<thread-1@example.org>")
    # No link and no Message-ID instead of changed ones.
    assert _imap_thread(f"<thread{NUL}1@example.org>") == ("", "")


def _stated_ids(provider, message_id, references):
    """The Message-ID and References headers of a mail, as the provider's parser returns them."""
    if provider == "imap":
        raw = f"From: sender@example.org\r\nMessage-ID: {message_id}\r\nReferences: {references}\r\n\r\nBody".encode()
        row = sync_imap.parse_rfc822(raw, max_body_chars=100)
    elif provider == "gmail":
        headers = [{"name": "Message-ID", "value": message_id}, {"name": "References", "value": references}]
        row = sync_gmail.parse_message({"id": "1", "payload": {"headers": headers}}, max_body_chars=100)
    else:
        headers = [{"name": "Message-ID", "value": message_id}, {"name": "References", "value": references}]
        row = sync_graph.parse_message({"id": "1", "internetMessageHeaders": headers}, folder="INBOX", max_body_chars=100)
    return row["rfc_message_id"], row["references"]


# The connector returns no headers, so its rows state no id of their own.
@pytest.mark.parametrize("provider", ["imap", "gmail", "graph"])
def test_an_id_the_mail_states_is_stored_as_it_came_or_not_at_all(provider):
    ordinary = ("<m1@example.org>", "<m0@example.org> <m00@example.org>")
    assert _stated_ids(provider, *ordinary) == ordinary
    # Cleaned, "<m{NUL}1@...>" would read "<m1@...>": the id of another mail.
    chars = [NUL] if provider == "imap" else [NUL, HALF]
    for char in chars:
        assert _stated_ids(provider, f"<m{char}1@example.org>", ordinary[1]) == ("", ordinary[1])
        assert _stated_ids(provider, ordinary[0], f"<m{char}0@example.org> <m00@example.org>") == (ordinary[0], "")


def test_storable_drops_a_stated_id_only_when_the_index_cannot_hold_it():
    row = sync_types.storable({"rfc_message_id": f"<a{NUL}b@example.org>", "references": "<ab@example.org>", "subject": "Subject"})
    assert row == {"rfc_message_id": "", "references": "<ab@example.org>", "subject": "Subject"}
    assert sync_types.storable({"subject": "Subject"}) == {"subject": "Subject"}


def test_storable_id_names_what_the_database_takes_as_an_id():
    assert all(map(sync_types.storable_id, ["", "18c2f0a1b2c3d4e5", "AAMkAGI2=_-", "7:42", "id 東京 🙂"]))
    assert not any(map(sync_types.storable_id, [f"a{NUL}b", f"a{HALF}", "\udc00", None, 7]))


def test_dropping_unstorable_ids_leaves_out_every_reference_to_them_and_counts_each_mail_once():
    bad = [f"a{NUL}", f"b{HALF}"]
    upserts, moved_out = [{"provider_uid": uid} for uid in ("1", *bad, "2")], ["3", *bad]
    changes = sync_types.SyncChanges(
        upserts=upserts, moved_out=moved_out, read_updates=dict.fromkeys(["1", *bad], True), flag_updates=dict.fromkeys(["2", *bad], False),
        deleted={"3", *bad}, confirmed_inbox={"1", *bad}, trashed={"3", *bad}, unconfirmed_uids={"2", *bad})

    changes.drop_unstorable_ids()
    changes.drop_unstorable_ids()

    assert [row["provider_uid"] for row in changes.upserts] == ["1", "2"] and changes.unstorable_ids == 2
    # In place: a provider still filling the page keeps writing to the same collections.
    assert changes.upserts is upserts and changes.moved_out is moved_out and moved_out == ["3"]
    assert (changes.read_updates, changes.flag_updates) == ({"1": True}, {"2": False})
    assert (changes.deleted, changes.confirmed_inbox, changes.trashed, changes.unconfirmed_uids) == ({"3"}, {"1"}, {"3"}, {"2"})
