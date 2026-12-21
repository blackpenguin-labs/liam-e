import asyncio
import base64
import logging
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import dkim
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from db.accessors import mail_message
from db.accessors.mail_message import NewsletterRow
from db.models.mail_account import MailAccount

from api.mail import dkimcheck, newsletters


def run(coro):
    return asyncio.run(coro)


def sender(method, link):
    return newsletters.NewsletterSender('a|news@beispiel-shop.test', 'a', 'news@beispiel-shop.test', 'Shop', 2, 1, None, method, link)


# --- Synthetic DKIM messages: signed at test time with a generated key, no real mail. ---

SENDER_ADDRESS = 'news@beispiel-shop.test'
ONE_CLICK_URL = 'https://beispiel-shop.test/u?id=1'


def _key_and_dns():
    """A generated RSA key and the DNS function that answers every lookup with its record."""
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL, serialization.NoEncryption())
    record = b'v=DKIM1; k=rsa; p=' + base64.b64encode(
        key.public_key().public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo))

    def dns(name, timeout=5):
        return record

    return pem, dns


def _raw_message(list_unsubscribe: bytes = f'<{ONE_CLICK_URL}>, <mailto:ab@beispiel-shop.test>'.encode(),
                 list_unsubscribe_post: bytes = b'List-Unsubscribe=One-Click') -> bytes:
    return (b'From: Shop <' + SENDER_ADDRESS.encode() + b'>\r\n'
            b'To: kunde@example.test\r\n'
            b'Subject: Angebot\r\n'
            b'List-Unsubscribe: ' + list_unsubscribe + b'\r\n'
            b'List-Unsubscribe-Post: ' + list_unsubscribe_post + b'\r\n'
            b'\r\n'
            b'Angebotstext\r\n')


def _sign(pem: bytes, raw: bytes, *, domain: bytes = b'beispiel-shop.test',
          include=(b'From', b'To', b'Subject', b'List-Unsubscribe', b'List-Unsubscribe-Post')) -> bytes:
    return dkim.sign(raw, b'sel', domain, pem, include_headers=list(include)) + raw


def _dkim_env(monkeypatch, raw: bytes, *, original_available: bool = True, fetch_error: Exception | None = None,
              dns=None, list_unsubscribe: str = f'<{ONE_CLICK_URL}>, <mailto:ab@beispiel-shop.test>'):
    """Wire a sender row, its newest inbox mail and the original fetch to a synthetic message."""
    if dns is None:
        _pem, dns = _key_and_dns()
    monkeypatch.setattr(dkimcheck, '_dns_txt', dns)
    row = NewsletterRow('a', SENDER_ADDRESS, f'Shop <{SENDER_ADDRESS}>', 2, 1, None, list_unsubscribe, 'List-Unsubscribe=One-Click', '[]')
    monkeypatch.setattr(mail_message, 'newsletter_senders', AsyncMock(return_value=[row]))
    monkeypatch.setattr(newsletters.mail_account, 'list_accounts',
                        AsyncMock(return_value=[SimpleNamespace(id='a', auth_type='oauth', provider='google')]))
    monkeypatch.setattr(mail_message, 'newest_inbox_from_sender',
                        AsyncMock(return_value=SimpleNamespace(id='m1', account_id='a', folder='INBOX', provider_uid='1')))
    monkeypatch.setattr(newsletters.original, 'available', lambda account, message: original_available)

    async def fetch_raw(account, message):
        if fetch_error is not None:
            raise fetch_error
        return raw, False

    monkeypatch.setattr(newsletters.original, 'fetch_raw', fetch_raw)
    return row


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
    pem, dns = _key_and_dns()
    _dkim_env(monkeypatch, _sign(pem, _raw_message()), dns=dns)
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
    pem, dns = _key_and_dns()
    _dkim_env(monkeypatch, _sign(pem, _raw_message()), dns=dns)
    monkeypatch.setattr(newsletters.netguard, 'safe_https_post', AsyncMock(return_value=204))
    monkeypatch.setattr(mail_message, 'message_ids_from_sender', AsyncMock(return_value=['1', '2']))
    archive = AsyncMock(side_effect=[SimpleNamespace(id='x'), SimpleNamespace(id='y')])
    monkeypatch.setattr(newsletters.actions, 'apply_action', archive)
    outcome = run(newsletters.unsubscribe(sender('one_click', ONE_CLICK_URL), SimpleNamespace(id='a')))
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


# --- RFC 8058: one-click requires a valid DKIM signature over both unsubscribe headers ---


def test_dkimcheck_accepts_valid_signature_covering_both_headers():
    pem, dns = _key_and_dns()
    assert dkimcheck.one_click_verified(_sign(pem, _raw_message()), SENDER_ADDRESS, dnsfunc=dns)


def test_dkimcheck_accepts_aligned_subdomain_signing_domain():
    pem, dns = _key_and_dns()
    signed = _sign(pem, _raw_message(), domain=b'mail.beispiel-shop.test')
    assert dkimcheck.one_click_verified(signed, SENDER_ADDRESS, dnsfunc=dns)


def test_dkimcheck_rejects_message_without_dkim():
    _pem, dns = _key_and_dns()
    assert not dkimcheck.one_click_verified(_raw_message(), SENDER_ADDRESS, dnsfunc=dns)


def test_dkimcheck_rejects_failing_signature():
    pem, dns = _key_and_dns()
    signed = _sign(pem, _raw_message())
    tampered = signed.replace(b'<https://beispiel-shop.test/u?id=1>', b'<https://evil.example/u>')
    assert not dkimcheck.one_click_verified(tampered, SENDER_ADDRESS, dnsfunc=dns)


def test_dkimcheck_rejects_signature_without_both_headers():
    pem, dns = _key_and_dns()
    signed = _sign(pem, _raw_message(), include=(b'From', b'To', b'Subject', b'List-Unsubscribe'))
    assert not dkimcheck.one_click_verified(signed, SENDER_ADDRESS, dnsfunc=dns)
    signed = _sign(pem, _raw_message(), include=(b'From', b'Subject'))
    assert not dkimcheck.one_click_verified(signed, SENDER_ADDRESS, dnsfunc=dns)


def test_dkimcheck_rejects_unaligned_signing_domain():
    pem, dns = _key_and_dns()
    signed = _sign(pem, _raw_message(), domain=b'evil.example')
    assert not dkimcheck.one_click_verified(signed, SENDER_ADDRESS, dnsfunc=dns)


def test_dkimcheck_rejects_wrong_key_and_dns_errors():
    pem, _dns = _key_and_dns()
    _other_pem, wrong_key_dns = _key_and_dns()
    signed = _sign(pem, _raw_message())
    assert not dkimcheck.one_click_verified(signed, SENDER_ADDRESS, dnsfunc=wrong_key_dns)

    def dns_down(name, timeout=5):
        raise OSError('resolver down')

    assert not dkimcheck.one_click_verified(signed, SENDER_ADDRESS, dnsfunc=dns_down)
    assert not dkimcheck.one_click_verified(b'not a mail at all', SENDER_ADDRESS, dnsfunc=dns_down)


def test_sender_by_id_keeps_one_click_for_valid_dkim(monkeypatch):
    pem, dns = _key_and_dns()
    _dkim_env(monkeypatch, _sign(pem, _raw_message()), dns=dns)
    found = run(newsletters.sender_by_id(f'a|{SENDER_ADDRESS}', chat_only=True))
    assert (found.method, found.link) == ('one_click', ONE_CLICK_URL)


def test_sender_by_id_falls_back_to_mailto_without_dkim(monkeypatch):
    _dkim_env(monkeypatch, _raw_message())
    found = run(newsletters.sender_by_id(f'a|{SENDER_ADDRESS}', chat_only=True))
    assert (found.method, found.link) == ('mailto', 'mailto:ab@beispiel-shop.test')


def test_sender_by_id_gives_no_route_when_only_one_click_was_present(monkeypatch):
    _dkim_env(monkeypatch, _raw_message(), list_unsubscribe=f'<{ONE_CLICK_URL}>')
    found = run(newsletters.sender_by_id(f'a|{SENDER_ADDRESS}', chat_only=True))
    assert (found.method, found.link) == ('none', None)
    assert not newsletters.route_usable(found.method, found.link)


def test_sender_by_id_downgrades_one_click_for_each_negative_case(monkeypatch):
    pem, dns = _key_and_dns()
    cases = [
        _raw_message(),                                                            # no DKIM
        _sign(pem, _raw_message()).replace(b'Angebotstext', b'Boeser Text'),       # failing signature
        _sign(pem, _raw_message(), include=(b'From', b'Subject')),                 # no header coverage
        _sign(pem, _raw_message(), domain=b'evil.example'),                        # unaligned domain
    ]
    for raw in cases:
        _dkim_env(monkeypatch, raw, dns=dns)
        found = run(newsletters.sender_by_id(f'a|{SENDER_ADDRESS}', chat_only=True))
        assert (found.method, found.link) == ('mailto', 'mailto:ab@beispiel-shop.test'), found.method


def test_sender_by_id_downgrades_one_click_when_original_unavailable(monkeypatch):
    pem, dns = _key_and_dns()
    _dkim_env(monkeypatch, _sign(pem, _raw_message()), dns=dns, original_available=False)
    found = run(newsletters.sender_by_id(f'a|{SENDER_ADDRESS}', chat_only=True))
    assert (found.method, found.link) == ('mailto', 'mailto:ab@beispiel-shop.test')


def test_unsubscribe_posts_one_click_after_valid_dkim(monkeypatch):
    pem, dns = _key_and_dns()
    _dkim_env(monkeypatch, _sign(pem, _raw_message()), dns=dns)
    post = AsyncMock(return_value=204)
    monkeypatch.setattr(newsletters.netguard, 'safe_https_post', post)
    monkeypatch.setattr(mail_message, 'message_ids_from_sender', AsyncMock(return_value=['1']))
    archive = AsyncMock(return_value=SimpleNamespace(id='x'))
    monkeypatch.setattr(newsletters.actions, 'apply_action', archive)
    outcome = run(newsletters.unsubscribe(sender('one_click', ONE_CLICK_URL), SimpleNamespace(id='a')))
    assert outcome.status == 'done'
    post.assert_awaited_once_with(ONE_CLICK_URL, data='List-Unsubscribe=One-Click')
    archive.assert_awaited_once_with('1', 'archive')


def _assert_no_post_no_archive(monkeypatch):
    """A one-click sender whose DKIM check failed: no POST, no archive lookup, nothing archived."""
    post = AsyncMock()
    monkeypatch.setattr(newsletters.netguard, 'safe_https_post', post)
    archive = AsyncMock()
    monkeypatch.setattr(newsletters.actions, 'apply_action', archive)
    ids = AsyncMock(return_value=['1'])
    monkeypatch.setattr(mail_message, 'message_ids_from_sender', ids)
    result = run(newsletters.unsubscribe(sender('one_click', ONE_CLICK_URL), SimpleNamespace(id='a')))
    assert (result.status, result.error_code) == ('failed', 'unsubscribe_unverified')
    post.assert_not_called()
    archive.assert_not_called()
    ids.assert_not_called()


def test_unsubscribe_sends_no_post_without_dkim(monkeypatch):
    _dkim_env(monkeypatch, _raw_message())
    _assert_no_post_no_archive(monkeypatch)


def test_unsubscribe_sends_no_post_for_failing_signature(monkeypatch):
    pem, dns = _key_and_dns()
    _dkim_env(monkeypatch, _sign(pem, _raw_message()).replace(b'Angebotstext', b'Boeser Text'), dns=dns)
    _assert_no_post_no_archive(monkeypatch)


def test_unsubscribe_sends_no_post_without_header_coverage(monkeypatch):
    pem, dns = _key_and_dns()
    _dkim_env(monkeypatch, _sign(pem, _raw_message(), include=(b'From', b'Subject')), dns=dns)
    _assert_no_post_no_archive(monkeypatch)


def test_unsubscribe_sends_no_post_for_unaligned_domain(monkeypatch):
    pem, dns = _key_and_dns()
    _dkim_env(monkeypatch, _sign(pem, _raw_message(), domain=b'evil.example'), dns=dns)
    _assert_no_post_no_archive(monkeypatch)


def test_unsubscribe_sends_no_post_when_original_cannot_be_fetched(monkeypatch):
    _dkim_env(monkeypatch, _raw_message(), fetch_error=OSError('provider down'))
    _assert_no_post_no_archive(monkeypatch)


def test_unsubscribe_sends_no_post_when_verification_errors(monkeypatch):
    pem, _dns = _key_and_dns()

    def dns_down(name, timeout=5):
        raise OSError('resolver down')

    _dkim_env(monkeypatch, _sign(pem, _raw_message()), dns=dns_down)
    _assert_no_post_no_archive(monkeypatch)


def test_verification_failure_logs_no_mail_values(monkeypatch, caplog):
    _dkim_env(monkeypatch, _raw_message(), fetch_error=RuntimeError('boom'))
    with caplog.at_level(logging.WARNING):
        outcome = run(newsletters.unsubscribe(sender('one_click', ONE_CLICK_URL), SimpleNamespace(id='a')))
    assert outcome.error_code == 'unsubscribe_unverified'
    assert 'RuntimeError' in caplog.text
    for secret in (ONE_CLICK_URL, 'beispiel-shop.test', 'ab@beispiel-shop.test', 'Angebotstext', 'List-Unsubscribe=One-Click'):
        assert secret not in caplog.text
