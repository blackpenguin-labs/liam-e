import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

from db.accessors import mail_message
from db.accessors.mail_message import NewsletterRow
from db.models.mail_account import MailAccount

from api.mail import newsletters


def run(coro):
    return asyncio.run(coro)


def sender(method, link):
    return newsletters.NewsletterSender('a|news@beispiel-shop.test', 'a', 'news@beispiel-shop.test', 'Shop', 2, 1, None, method, link)


def test_unsubscribe_method_prefers_one_click_https():
    assert newsletters.unsubscribe_method('<mailto:news@beispiel-shop.test>, <https://example.test/u>', ' List-Unsubscribe=One-Click ') == ('one_click', 'https://example.test/u')


def test_unsubscribe_method_mailto_without_post_header():
    assert newsletters.unsubscribe_method('<https://example.test/u>, <MAILTO:news@beispiel-shop.test>', '') == ('mailto', 'MAILTO:news@beispiel-shop.test')


def test_unsubscribe_method_http_link_is_manual_only():
    assert newsletters.unsubscribe_method('<http://example.test/u>', 'List-Unsubscribe=One-Click') == ('link', 'http://example.test/u')
    # One-click only where the confirmation will accept the URL; otherwise the next route or the link.
    assert newsletters.unsubscribe_method('<https://user@example.test/u>, <mailto:news@beispiel-shop.test>', 'List-Unsubscribe=One-Click') == ('mailto', 'mailto:news@beispiel-shop.test')
    assert newsletters.unsubscribe_method('<https://example.test:abc/u>', 'List-Unsubscribe=One-Click') == ('none', None)
    assert newsletters.unsubscribe_method('<https://user@example.test/u>', '') == ('none', None)
    assert newsletters.unsubscribe_method('<https://192.0.2.10/u>', 'List-Unsubscribe=One-Click') == ('none', None)
    assert newsletters.unsubscribe_method('<https://192.0.2.10/u>, <https://192.0.2.10/u>', 'List-Unsubscribe=One-Click') == ('none', None)
    assert not newsletters.route_usable('one_click', 'https://198.51.100.7/u') and newsletters.route_usable('one_click', 'https://example.test/u')


def test_one_click_to_private_target_fails_and_does_not_archive(monkeypatch):
    archive = AsyncMock()
    monkeypatch.setattr(newsletters.actions, 'apply_action', archive)
    outcome = run(newsletters.unsubscribe(sender('one_click', 'https://198.51.100.7/u'), SimpleNamespace(id='a')))
    assert (outcome.status, outcome.error_code) == ('failed', 'unsubscribe_blocked')
    archive.assert_not_called()


def test_parse_mailto_sanitizes_subject_and_body():
    target = newsletters.parse_mailto('mailto:leave@list.example.test?Subject=Stop%0D%0ABcc:%20x@y.test&body=line1%0Aline2%09end')
    assert target == newsletters.MailtoTarget('leave@list.example.test', 'Stop Bcc: x@y.test', 'line1 line2 end')


def test_parse_mailto_caps_subject_and_body_at_200():
    long = 'a' * 500
    target = newsletters.parse_mailto(f'mailto:leave@list.example.test?subject={long}&body={long}')
    assert (len(target.subject), len(target.body)) == (200, 200)


def test_parse_mailto_defaults_to_unsubscribe():
    plain = newsletters.parse_mailto('mailto:leave@list.example.test')
    assert (plain.subject, plain.body) == ('unsubscribe', 'unsubscribe')
    blank = newsletters.parse_mailto('mailto:leave@list.example.test?subject=%0D%0A&body=%09')
    assert (blank.subject, blank.body) == ('unsubscribe', 'unsubscribe')


def test_parse_mailto_rejects_bad_recipient_and_scheme():
    assert newsletters.parse_mailto('mailto:a@b.test,c@d.test') is None
    assert newsletters.parse_mailto('mailto:no-at-sign') is None
    assert newsletters.parse_mailto('mailto:%20a@b.test') is None
    assert newsletters.parse_mailto('https://x.test/u') is None


def test_parse_mailto_returns_none_for_malformed_uri():
    assert newsletters.parse_mailto('mailto://[invalid]/leave@list.example.test') is None


def test_mailto_sends_sanitized_values(monkeypatch):
    send = AsyncMock()
    monkeypatch.setattr(newsletters.send, 'send_message', send)
    monkeypatch.setattr(mail_message, 'message_ids_from_sender', AsyncMock(return_value=[]))
    account = SimpleNamespace(id='a')
    link = 'mailto:leave@list.example.test?subject=Stop%0D%0ABcc:%20x@y.test&body=line1%0Aline2%09end'
    outcome = run(newsletters.unsubscribe(sender('mailto', link), account))
    assert outcome.status == 'done'
    send.assert_awaited_once_with(account, to=['leave@list.example.test'], subject='Stop Bcc: x@y.test', body='line1 line2 end')


def test_mailto_invalid_target_sends_nothing(monkeypatch):
    send = AsyncMock()
    monkeypatch.setattr(newsletters.send, 'send_message', send)
    outcome = run(newsletters.unsubscribe(sender('mailto', 'mailto:a@b.test,c@d.test'), SimpleNamespace(id='a')))
    assert (outcome.status, outcome.error_code) == ('failed', 'unsubscribe_invalid')
    send.assert_not_called()


def test_unsubscribe_malformed_mailto_fails_without_send_or_archive(monkeypatch):
    send = AsyncMock()
    monkeypatch.setattr(newsletters.send, 'send_message', send)
    archive = AsyncMock()
    monkeypatch.setattr(newsletters.actions, 'apply_action', archive)
    archive_ids = AsyncMock(return_value=['1'])
    monkeypatch.setattr(mail_message, 'message_ids_from_sender', archive_ids)
    outcome = run(newsletters.unsubscribe(sender('mailto', 'mailto://[invalid]/leave@list.example.test'), SimpleNamespace(id='a')))
    assert (outcome.status, outcome.error_code) == ('failed', 'unsubscribe_invalid')
    send.assert_not_called()
    archive_ids.assert_not_called()
    archive.assert_not_called()


def test_mailto_sends_through_the_account(monkeypatch):
    send = AsyncMock()
    monkeypatch.setattr(newsletters.send, 'send_message', send)
    monkeypatch.setattr(mail_message, 'message_ids_from_sender', AsyncMock(return_value=[]))
    account = SimpleNamespace(id='a')
    outcome = run(newsletters.unsubscribe(sender('mailto', 'mailto:news@beispiel-shop.test?Subject=Stop&body=Please'), account))
    assert outcome.status == 'done'
    send.assert_awaited_once_with(account, to=['news@beispiel-shop.test'], subject='Stop', body='Please')


def test_done_archives_all_inbox_mails_of_sender(monkeypatch):
    monkeypatch.setattr(newsletters.netguard, 'safe_https_post', AsyncMock(return_value=204))
    monkeypatch.setattr(mail_message, 'message_ids_from_sender', AsyncMock(return_value=['1', '2']))
    archive = AsyncMock(side_effect=[SimpleNamespace(id='x'), SimpleNamespace(id='y')])
    monkeypatch.setattr(newsletters.actions, 'apply_action', archive)
    outcome = run(newsletters.unsubscribe(sender('one_click', 'https://example.test/u'), SimpleNamespace(id='a')))
    assert outcome.archived_action_ids == ['x', 'y']
    assert archive.await_count == 2


def test_find_newsletters_includes_never_opened_and_last_read(monkeypatch):
    date = datetime(2025, 1, 1, tzinfo=UTC)
    rows = [NewsletterRow('a', 'news@beispiel-shop.test', 'Shop <news@beispiel-shop.test>', 3, 3, None, '<https://example.test/u>', '', '[]'), NewsletterRow('b', 'other@example.test', '', 2, 1, date, '', '', '["CATEGORY_PROMOTIONS"]')]
    monkeypatch.setattr(mail_message, 'newsletter_senders', AsyncMock(return_value=rows))
    monkeypatch.setattr(newsletters.mail_account, 'list_accounts', AsyncMock(return_value=[SimpleNamespace(id='b', auth_type='mistral_connector')]))
    found = run(newsletters.find_newsletters())
    assert [s.last_read_at for s in found] == [None, date]
    assert [s.method for s in found] == ['link', 'none']


def _methods(monkeypatch, row):
    monkeypatch.setattr(mail_message, 'newsletter_senders', AsyncMock(return_value=[row]))
    monkeypatch.setattr(newsletters.mail_account, 'list_accounts', AsyncMock(return_value=[]))
    return [(s.method, s.link) for s in run(newsletters.find_newsletters())]


def test_find_newsletters_falls_back_to_older_mail_without_header(monkeypatch):
    older = (('<https://example.test/old>', ''),)
    row = NewsletterRow('a', 'news@beispiel-shop.test', '', 3, 1, None, '', '', '[]', older)
    assert _methods(monkeypatch, row) == [('link', 'https://example.test/old')]


def test_find_newsletters_falls_back_past_unusable_value(monkeypatch):
    older = (('<https://user@example.test/u>', ''), ('<mailto:leave@list.example.test>', ''))
    row = NewsletterRow('a', 'news@beispiel-shop.test', '', 3, 1, None, '<https://user@example.test/u>', '', '[]', older)
    assert _methods(monkeypatch, row) == [('mailto', 'mailto:leave@list.example.test')]


def test_find_newsletters_keeps_usable_route_of_newest_mail(monkeypatch):
    older = (('<mailto:leave@list.example.test>', ''),)
    row = NewsletterRow('a', 'news@beispiel-shop.test', '', 3, 1, None, '<https://example.test/new>', '', '[]', older)
    assert _methods(monkeypatch, row) == [('link', 'https://example.test/new')]


def test_find_newsletters_without_any_usable_route_gives_none(monkeypatch):
    older = (('<https://user@example.test/u>', ''), ('<ftp://example.test/u>', ''))
    row = NewsletterRow('a', 'news@beispiel-shop.test', '', 3, 1, None, '<https://192.0.2.10/u>', 'List-Unsubscribe=One-Click', '[]', older)
    assert _methods(monkeypatch, row) == [('none', None)]


def test_find_newsletters_with_only_an_unparseable_mailto_gives_none(monkeypatch):
    row = NewsletterRow('a', 'news@beispiel-shop.test', '', 1, 1, None, '<mailto:no-at-sign>', '', '[]')
    assert _methods(monkeypatch, row) == [('none', None)]


def test_find_newsletters_takes_link_after_unparseable_mailto_of_newest_mail(monkeypatch):
    older = (('<mailto:leave@list.example.test>', ''),)
    row = NewsletterRow('a', 'news@beispiel-shop.test', '', 2, 1, None, '<mailto:no-at-sign>, <https://example.test/new>', '', '[]', older)
    assert _methods(monkeypatch, row) == [('link', 'https://example.test/new')]


def test_find_newsletters_ignores_category_updates_on_connector_accounts(monkeypatch):
    rows = [NewsletterRow('b', 'orders@example.test', '', 2, 1, None, '', '', labels) for labels in ('["CATEGORY_UPDATES"]', '["CATEGORY_UPDATES", "INBOX"]', '["INBOX"]', 'not json', '{"CATEGORY_PROMOTIONS": 1}')]
    monkeypatch.setattr(mail_message, 'newsletter_senders', AsyncMock(return_value=rows))
    monkeypatch.setattr(newsletters.mail_account, 'list_accounts', AsyncMock(return_value=[SimpleNamespace(id='b', auth_type='mistral_connector')]))
    assert run(newsletters.find_newsletters()) == []
    rows[:] = [NewsletterRow('b', 'shop@example.test', '', 2, 1, None, '', '', '["CATEGORY_UPDATES", "CATEGORY_PROMOTIONS"]')]
    assert [s.address for s in run(newsletters.find_newsletters())] == ['shop@example.test']


def test_summary_counts_newsletter_senders(client, fake_store, monkeypatch):
    monkeypatch.setattr(newsletters, 'find_newsletters', AsyncMock(return_value=[sender('none', None)]))
    assert client.get('/api/v1/mail/summary').json()['newsletter_senders'] == 1
