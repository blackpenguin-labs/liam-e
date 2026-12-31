import asyncio
import base64
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import dkim
import nacl.encoding
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from db.accessors import mail_message
from db.accessors.mail_message import NewsletterRow
from db.models.mail_account import MailAccount
from db.models.mail_message import MailMessage
from nacl.signing import SigningKey

from api.mail import dkimcheck, newsletters, proposals
from api.mail.agent_tools import TurnContext, execute_tool
from api.mail.seed_ids import seed_id
from api.routers.api.v1.mail.messages import _chat_can_unsubscribe


def run(coro):
    return asyncio.run(coro)


@pytest.fixture(autouse=True)
def verdict_store(monkeypatch):
    rows = {}

    async def get(account_id, message_id, fingerprint, rule_version):
        stored = rows.get((account_id, message_id))
        if stored and stored[:2] == (fingerprint, rule_version) and stored[3] > datetime.now(UTC):
            return stored[2]
        return None

    async def put(account_id, message_id, fingerprint, rule_version, *, passed, checked_at):
        rows[account_id, message_id] = (
            fingerprint, rule_version, passed, checked_at + timedelta(days=7 if passed else 1),
        )

    monkeypatch.setattr(newsletters.verdicts, 'get', AsyncMock(side_effect=get))
    monkeypatch.setattr(newsletters.verdicts, 'put', AsyncMock(side_effect=put))
    return rows


def sender(method, link, error_code=None, message_id='m1'):
    return newsletters.NewsletterSender('a|news@beispiel-shop.test', 'a', 'news@beispiel-shop.test', 'Shop', 2, 1, None, method, link, error_code, message_id)


# --- Synthetic DKIM messages: signed at test time with a generated key, no real mail. ---

SENDER_ADDRESS = 'news@beispiel-shop.test'
ONE_CLICK_URL = 'https://beispiel-shop.test/u?id=1'
ONE_CLICK_POST = 'List-Unsubscribe=One-Click'


def _key_and_dns():
    """A generated RSA key and the DNS function that answers every lookup with its record."""
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL, serialization.NoEncryption())
    record = b'v=DKIM1; k=rsa; p=' + base64.b64encode(
        key.public_key().public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo))

    def dns(name, timeout=5):
        return record

    return pem, dns


def _ed25519_key_and_dns():
    """A generated Ed25519 key (base64 seed for dkimpy) and its DNS record."""
    signing_key = SigningKey.generate()
    privkey = signing_key.encode(encoder=nacl.encoding.Base64Encoder)
    record = b'v=DKIM1; k=ed25519; p=' + base64.b64encode(bytes(signing_key.verify_key))

    def dns(name, timeout=5):
        return record

    return privkey, dns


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


def _sign_ed25519(privkey: bytes, raw: bytes, *, domain: bytes = b'beispiel-shop.test',
                  include=(b'From', b'To', b'Subject', b'List-Unsubscribe', b'List-Unsubscribe-Post')) -> bytes:
    return dkim.sign(raw, b'sel', domain, privkey, signature_algorithm=b'ed25519-sha256',
                     include_headers=list(include)) + raw


def _dkim_env(monkeypatch, raw=None, *, originals=None, original_available: bool = True, fetch_error: Exception | None = None,
              truncated: bool = False, dns=None,
              list_unsubscribe: str = f'<{ONE_CLICK_URL}>, <mailto:ab@beispiel-shop.test>',
              older_headers=(), older_mails=()):
    """Wire a sender row, its inbox mails and the original fetch to synthetic messages.

    ``originals`` maps a message id to a list of fetch results consumed one per read, so
    different messages can carry different originals and successive reads of one message can
    return distinct originals; a bare bytes/Exception value is returned on every read.
    """
    if dns is None:
        _pem, dns = _key_and_dns()
    monkeypatch.setattr(dkimcheck, '_dns_txt', dns)
    row = NewsletterRow('a', SENDER_ADDRESS, f'Shop <{SENDER_ADDRESS}>', 2, 1, None, list_unsubscribe, 'List-Unsubscribe=One-Click', '[]',
                        older_headers=older_headers, older_mails=older_mails)
    monkeypatch.setattr(mail_message, 'newsletter_senders', AsyncMock(return_value=[row]))
    monkeypatch.setattr(newsletters.mail_account, 'list_accounts',
                        AsyncMock(return_value=[SimpleNamespace(id='a', auth_type='oauth', provider='google')]))
    messages = {
        'm1': MailMessage(id='m1', account_id='a', folder='INBOX', provider_uid='1', sender_address=SENDER_ADDRESS,
                          list_unsubscribe=list_unsubscribe, list_unsubscribe_post=ONE_CLICK_POST),
        'm2': MailMessage(id='m2', account_id='a', folder='INBOX', provider_uid='2', sender_address=SENDER_ADDRESS,
                          list_unsubscribe=list_unsubscribe, list_unsubscribe_post=ONE_CLICK_POST),
    }
    monkeypatch.setattr(mail_message, 'newest_inbox_from_sender', AsyncMock(return_value=messages['m1']))

    async def get_message(message_id, *args, **kwargs):
        return messages.get(message_id)

    monkeypatch.setattr(mail_message, 'get_message', get_message)
    monkeypatch.setattr(newsletters.original, 'available', lambda account, message: original_available)

    if originals is None:
        originals = {'m1': [raw], 'm2': [raw]}

    async def fetch_raw(account, message, **kwargs):
        if fetch_error is not None:
            raise fetch_error
        seq = originals.get(message.id, [raw])
        item = seq.pop(0) if len(seq) > 1 else seq[0]
        if isinstance(item, Exception):
            raise item
        if isinstance(item, tuple):
            return item
        return item, truncated

    monkeypatch.setattr(newsletters.original, 'fetch_raw', AsyncMock(side_effect=fetch_raw))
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


def test_seed_unsubscribe_does_not_dispatch(monkeypatch):
    post = AsyncMock()
    send = AsyncMock()
    monkeypatch.setattr(newsletters.netguard, 'safe_https_post', post)
    monkeypatch.setattr(newsletters.send, 'send_message', send)
    outcome = run(newsletters.unsubscribe(sender('mailto', 'mailto:news@example.test'), SimpleNamespace(id=seed_id('account', 'privat'))))
    assert (outcome.status, outcome.error_code) == ('failed', 'unsubscribe_seed')
    post.assert_not_called()
    send.assert_not_called()


def test_one_click_to_private_target_fails_and_does_not_archive(monkeypatch):
    # The signed URL itself must pass the netguard checks; a private target is never posted to.
    pem, dns = _key_and_dns()
    _dkim_env(monkeypatch, _sign(pem, _raw_message(list_unsubscribe=b'<https://192.0.2.10/u>')), dns=dns,
              list_unsubscribe='<https://192.0.2.10/u>')
    post = AsyncMock()
    monkeypatch.setattr(newsletters.netguard, 'safe_https_post', post)
    archive = AsyncMock()
    monkeypatch.setattr(newsletters.actions, 'apply_action', archive)
    outcome = run(newsletters.unsubscribe(sender('one_click', 'https://192.0.2.10/u'), SimpleNamespace(id='a')))
    assert (outcome.status, outcome.error_code) == ('failed', 'unsubscribe_blocked')
    post.assert_not_called()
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


@pytest.mark.parametrize("error", [newsletters.send.SendUnconfirmed, newsletters.write_result.WriteUnconfirmed])
def test_mailto_reports_unknown_send_outcome(monkeypatch, caplog, error):
    send = AsyncMock(side_effect=error())
    monkeypatch.setattr(newsletters.send, "send_message", send)
    account = SimpleNamespace(id="a", auth_type=newsletters.connectors.CONNECTOR)
    outcome = run(newsletters.unsubscribe(sender("mailto", "mailto:leave@example.org"), account))
    assert (outcome.status, outcome.error_code) == ("unconfirmed", None)
    assert caplog.messages == [f"unsubscribe_mailto_send_unconfirmed provider=connector error={error.__name__}"]
    send.assert_awaited_once()


def test_archive_sender_archives_all_inbox_mails_of_sender(monkeypatch):
    monkeypatch.setattr(mail_message, 'message_ids_from_sender', AsyncMock(return_value=['1', '2']))
    archive = AsyncMock(side_effect=[SimpleNamespace(id='x'), SimpleNamespace(id='y')])
    monkeypatch.setattr(newsletters.actions, 'apply_action', archive)
    assert run(newsletters.archive_sender('a', SENDER_ADDRESS)) == ['x', 'y']
    assert archive.await_count == 2


@pytest.mark.parametrize('failed_step', ['list', 'message'])
def test_archive_sender_warning_names_the_failed_step(monkeypatch, caplog, failed_step):
    error = RuntimeError(f'{SENDER_ADDRESS} {ONE_CLICK_URL} {ONE_CLICK_POST} Synthetic subject')
    account = SimpleNamespace(provider='imap')
    monkeypatch.setattr(newsletters.mail_account, 'get_account', AsyncMock(return_value=account))
    find = AsyncMock(return_value=['1', '2'], side_effect=error if failed_step == 'list' else None)
    archive = AsyncMock(side_effect=[error, SimpleNamespace(id='undo')])
    monkeypatch.setattr(mail_message, 'message_ids_from_sender', find)
    monkeypatch.setattr(newsletters.actions, 'apply_action', archive)

    assert run(newsletters.archive_sender('a', SENDER_ADDRESS)) == ([] if failed_step == 'list' else ['undo'])
    assert caplog.messages == [f'unsubscribe_archive_{failed_step}_failed provider=imap error=RuntimeError']
    assert archive.await_count == (0 if failed_step == 'list' else 2)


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


def test_queue_read_can_distinguish_unverified_older_route_from_missing_sender(monkeypatch):
    address = 'news@example.test'
    older = (('<https://example.test/leave>', 'List-Unsubscribe=One-Click'),)
    row = NewsletterRow('a', address, '', 3, 1, None, '', '', '[]', older, (('older-mail', 'one', 'INBOX'),))
    monkeypatch.setattr(mail_message, 'newsletter_senders', AsyncMock(return_value=[row]))
    monkeypatch.setattr(mail_message, 'get_message', AsyncMock(return_value=SimpleNamespace(id='older-mail')))
    monkeypatch.setattr(newsletters.mail_account, 'list_accounts', AsyncMock(return_value=[]))
    monkeypatch.setattr(newsletters, '_check_original_one_click', AsyncMock(return_value=(None, True)))

    assert run(newsletters.sender_by_id(f'a|{address}', chat_only=True)) is None
    deferred = run(newsletters.sender_by_id(f'a|{address}', chat_only=True, keep_unverified=True))
    assert (deferred.method, deferred.error_code) == ('none', 'unsubscribe_unverified')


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
    count = AsyncMock(return_value=3)
    listing = AsyncMock(side_effect=AssertionError('The summary must only query the count'))
    monkeypatch.setattr(mail_message, 'count_newsletter_senders', count)
    monkeypatch.setattr(mail_message, 'newsletter_senders', listing)
    assert client.get('/api/v1/mail/summary').json()['newsletter_senders'] == 3
    count.assert_awaited_once_with(account_ids=None, chat_only=False)
    listing.assert_not_awaited()


# --- RFC 8058: one-click requires a valid DKIM signature over both unsubscribe headers ---


def test_dkimcheck_accepts_valid_signature_covering_both_headers():
    pem, dns = _key_and_dns()
    proof = dkimcheck.check_one_click(_sign(pem, _raw_message()), SENDER_ADDRESS, dnsfunc=dns)
    # The proof binds the route to the signed URL and the signed one-click directive.
    assert proof == dkimcheck.OneClickProof(url=ONE_CLICK_URL, post=ONE_CLICK_POST)


def test_dkimcheck_accepts_ed25519_signature():
    privkey, dns = _ed25519_key_and_dns()
    proof = dkimcheck.check_one_click(_sign_ed25519(privkey, _raw_message()), SENDER_ADDRESS, dnsfunc=dns)
    assert proof == dkimcheck.OneClickProof(url=ONE_CLICK_URL, post=ONE_CLICK_POST)


def test_dkimcheck_accepts_aligned_subdomain_signing_domain():
    pem, dns = _key_and_dns()
    signed = _sign(pem, _raw_message(), domain=b'mail.beispiel-shop.test')
    assert dkimcheck.check_one_click(signed, SENDER_ADDRESS, dnsfunc=dns) is not None


def test_dkimcheck_aligns_sibling_subdomains_via_public_suffix_list():
    pem, dns = _key_and_dns()
    signed = _sign(pem, _raw_message(), domain=b'verteiler.beispiel-shop.test')
    # Sender and signing domain are siblings under one organizational domain.
    assert dkimcheck.check_one_click(signed, 'news@mail.beispiel-shop.test', dnsfunc=dns) is not None
    assert dkimcheck.aligned(b'mail.shop.co.uk', 'shop.co.uk')
    # A public suffix itself or an unrelated registrant of it never aligns.
    assert not dkimcheck.aligned(b'co.uk', 'shop.co.uk')
    assert not dkimcheck.aligned(b'other.co.uk', 'shop.co.uk')


def test_dkimcheck_rejects_duplicate_unsubscribe_headers_despite_valid_signature():
    pem, dns = _key_and_dns()
    duplicated = (b'From: Shop <' + SENDER_ADDRESS.encode() + b'>\r\n'
                  b'Subject: Angebot\r\n'
                  b'List-Unsubscribe: <https://evil.example/u>\r\n'
                  b'List-Unsubscribe: <' + ONE_CLICK_URL.encode() + b'>, <mailto:ab@beispiel-shop.test>\r\n'
                  b'List-Unsubscribe-Post: List-Unsubscribe=One-Click\r\n'
                  b'\r\nAngebotstext\r\n')
    signed = _sign(pem, duplicated, include=(b'From', b'Subject', b'List-Unsubscribe', b'List-Unsubscribe-Post'))
    # The signature itself is valid (DKIM signs the bottom occurrence), but the duplicated
    # header can never be bound to one signed URL, so the check rejects it.
    assert dkim.DKIM(signed).verify(dnsfunc=dns)
    assert dkimcheck.check_one_click(signed, SENDER_ADDRESS, dnsfunc=dns) is None
    duplicated_post = _raw_message().replace(b'\r\n\r\n', b'\r\nList-Unsubscribe-Post: List-Unsubscribe=One-Click\r\n\r\n')
    signed_post = _sign(pem, duplicated_post)
    assert dkimcheck.check_one_click(signed_post, SENDER_ADDRESS, dnsfunc=dns) is None


def test_dkimcheck_rejects_message_without_dkim():
    _pem, dns = _key_and_dns()
    assert dkimcheck.check_one_click(_raw_message(), SENDER_ADDRESS, dnsfunc=dns) is None


def test_dkimcheck_rejects_failing_signature():
    pem, dns = _key_and_dns()
    signed = _sign(pem, _raw_message())
    tampered = signed.replace(b'<https://beispiel-shop.test/u?id=1>', b'<https://evil.example/u>')
    assert dkimcheck.check_one_click(tampered, SENDER_ADDRESS, dnsfunc=dns) is None


def test_dkimcheck_rejects_signature_without_both_headers():
    pem, dns = _key_and_dns()
    signed = _sign(pem, _raw_message(), include=(b'From', b'To', b'Subject', b'List-Unsubscribe'))
    assert dkimcheck.check_one_click(signed, SENDER_ADDRESS, dnsfunc=dns) is None
    signed = _sign(pem, _raw_message(), include=(b'From', b'Subject'))
    assert dkimcheck.check_one_click(signed, SENDER_ADDRESS, dnsfunc=dns) is None


def test_dkimcheck_rejects_unaligned_signing_domain():
    pem, dns = _key_and_dns()
    signed = _sign(pem, _raw_message(), domain=b'evil.example')
    assert dkimcheck.check_one_click(signed, SENDER_ADDRESS, dnsfunc=dns) is None


def test_dkimcheck_rejects_wrong_key_and_missing_key():
    pem, _dns = _key_and_dns()
    _other_pem, wrong_key_dns = _key_and_dns()
    signed = _sign(pem, _raw_message())
    assert dkimcheck.check_one_click(signed, SENDER_ADDRESS, dnsfunc=wrong_key_dns) is None
    # A missing key record is a definitive "no valid signature", not an error.
    assert dkimcheck.check_one_click(signed, SENDER_ADDRESS, dnsfunc=lambda name, timeout=5: None) is None
    assert dkimcheck.check_one_click(b'not a mail at all', SENDER_ADDRESS, dnsfunc=lambda name, timeout=5: None) is None


def test_dkimcheck_dns_failure_raises_verification_error():
    pem, _dns = _key_and_dns()

    def dns_down(name, timeout=5):
        raise OSError('resolver down')

    signed = _sign(pem, _raw_message())
    with pytest.raises(dkimcheck.VerificationError):
        dkimcheck.check_one_click(signed, SENDER_ADDRESS, dnsfunc=dns_down)


def test_dkimcheck_malformed_message_is_a_negative_verdict(monkeypatch):
    # Only malformed input is a negative verdict; the constructor rejecting it means "no".
    def malformed(message, **kwargs):
        raise dkim.MessageFormatError('not a mail')

    monkeypatch.setattr(dkim, 'DKIM', malformed)
    assert dkimcheck.check_one_click(b'x', SENDER_ADDRESS, dnsfunc=lambda name, timeout=5: None) is None


def test_dkimcheck_verifier_setup_failure_is_an_error_not_a_verdict(monkeypatch):
    # An operational failure while setting up the verifier is not a verdict on the message.
    def broken(message, **kwargs):
        raise RuntimeError('verifier broken')

    monkeypatch.setattr(dkim, 'DKIM', broken)
    with pytest.raises(dkimcheck.VerificationError):
        dkimcheck.check_one_click(_raw_message(), SENDER_ADDRESS, dnsfunc=lambda name, timeout=5: None)


def test_dkimcheck_verify_backend_failure_is_an_error_not_a_verdict(monkeypatch):
    pem, dns = _key_and_dns()
    signed = _sign(pem, _raw_message())

    class FakeVerifier:
        headers = [(b'dkim-signature', b'v=1; d=beispiel-shop.test')]

        def verify_headerprep(self, index):
            return ({b'd': b'beispiel-shop.test'},
                    [b'from', b'list-unsubscribe', b'list-unsubscribe-post'], self.headers)

        def verify(self, idx=0, dnsfunc=None):
            raise ValueError('crypto backend down')

    monkeypatch.setattr(dkim, 'DKIM', lambda message, **kwargs: FakeVerifier())
    with pytest.raises(dkimcheck.VerificationError):
        dkimcheck.check_one_click(signed, SENDER_ADDRESS, dnsfunc=dns)


def test_dkimcheck_rejects_signed_but_wrong_one_click_directive():
    # Valid signature covering both headers, but the signed POST directive is not the
    # RFC 8058 one-click value: no one-click route.
    pem, dns = _key_and_dns()
    signed = _sign(pem, _raw_message(list_unsubscribe_post=b'List-Unsubscribe=Bulk'))
    assert dkim.DKIM(signed).verify(dnsfunc=dns)
    assert dkimcheck.check_one_click(signed, SENDER_ADDRESS, dnsfunc=dns) is None


def test_sender_by_id_keeps_one_click_for_valid_dkim(monkeypatch):
    pem, dns = _key_and_dns()
    _dkim_env(monkeypatch, _sign(pem, _raw_message()), dns=dns)
    found = run(newsletters.sender_by_id(f'a|{SENDER_ADDRESS}', chat_only=True))
    assert (found.method, found.link, found.error_code) == ('one_click', ONE_CLICK_URL, None)


def test_sender_by_id_keeps_one_click_for_valid_ed25519_dkim(monkeypatch):
    privkey, dns = _ed25519_key_and_dns()
    _dkim_env(monkeypatch, _sign_ed25519(privkey, _raw_message()), dns=dns)
    found = run(newsletters.sender_by_id(f'a|{SENDER_ADDRESS}', chat_only=True))
    assert (found.method, found.link) == ('one_click', ONE_CLICK_URL)


def test_sender_by_id_binds_route_to_the_signed_url_not_the_indexed_one(monkeypatch):
    # The indexed header offers another URL; only the signed one may be offered and posted.
    pem, dns = _key_and_dns()
    other_url = 'https://beispiel-shop.test/u?id=999'
    _dkim_env(monkeypatch, _sign(pem, _raw_message()), dns=dns,
              list_unsubscribe=f'<{other_url}>, <mailto:ab@beispiel-shop.test>')
    found = run(newsletters.sender_by_id(f'a|{SENDER_ADDRESS}', chat_only=True))
    assert (found.method, found.link) == ('one_click', ONE_CLICK_URL)
    post = AsyncMock(return_value=204)
    monkeypatch.setattr(newsletters.netguard, 'safe_https_post', post)
    monkeypatch.setattr(mail_message, 'message_ids_from_sender', AsyncMock(return_value=[]))
    outcome = run(newsletters.unsubscribe(found, SimpleNamespace(id='a')))
    assert outcome.status == 'done'
    post.assert_awaited_once_with(ONE_CLICK_URL, data=ONE_CLICK_POST, max_redirects=0)


def test_sender_by_id_falls_back_to_mailto_without_dkim(monkeypatch):
    _dkim_env(monkeypatch, _raw_message())
    found = run(newsletters.sender_by_id(f'a|{SENDER_ADDRESS}', chat_only=True))
    assert (found.method, found.link, found.error_code) == ('mailto', 'mailto:ab@beispiel-shop.test', None)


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


def test_sender_by_id_keeps_error_state_when_original_unavailable(monkeypatch):
    # A connector account has no original to check: stop and report, do not fall back.
    pem, dns = _key_and_dns()
    _dkim_env(monkeypatch, _sign(pem, _raw_message()), dns=dns, original_available=False)
    found = run(newsletters.sender_by_id(f'a|{SENDER_ADDRESS}', chat_only=True))
    assert (found.method, found.link, found.error_code) == ('none', None, 'unsubscribe_unverified')
    assert not newsletters.route_usable(found.method, found.link)


def test_sender_by_id_keeps_error_state_on_fetch_error_and_truncation(monkeypatch):
    pem, dns = _key_and_dns()
    signed = _sign(pem, _raw_message())
    _dkim_env(monkeypatch, signed, dns=dns, fetch_error=OSError('provider down'))
    found = run(newsletters.sender_by_id(f'a|{SENDER_ADDRESS}', chat_only=True))
    assert (found.method, found.link, found.error_code) == ('none', None, 'unsubscribe_unverified')
    # Only complete original bytes are verified; a truncated message does not pass.
    _dkim_env(monkeypatch, signed, dns=dns, truncated=True)
    found = run(newsletters.sender_by_id(f'a|{SENDER_ADDRESS}', chat_only=True))
    assert (found.method, found.link, found.error_code) == ('none', None, 'unsubscribe_unverified')


def test_sender_by_id_keeps_error_state_when_verification_errors(monkeypatch):
    pem, _dns = _key_and_dns()

    def dns_down(name, timeout=5):
        raise OSError('resolver down')

    _dkim_env(monkeypatch, _sign(pem, _raw_message()), dns=dns_down)
    found = run(newsletters.sender_by_id(f'a|{SENDER_ADDRESS}', chat_only=True))
    assert (found.method, found.link, found.error_code) == ('none', None, 'unsubscribe_unverified')


def test_sender_by_id_keeps_one_click_from_older_signed_mail(monkeypatch):
    # The newest mail has no usable route; an older mail's original is signed validly.
    pem, dns = _key_and_dns()
    signed_older = _sign(pem, _raw_message())
    _dkim_env(monkeypatch, originals={'m1': [_raw_message()], 'm2': [signed_older]}, dns=dns,
              list_unsubscribe='<https://192.0.2.10/u>',
              older_headers=((f'<{ONE_CLICK_URL}>, <mailto:ab@beispiel-shop.test>', 'List-Unsubscribe=One-Click'),),
              older_mails=(('m2', '2', 'INBOX'),))
    found = run(newsletters.sender_by_id(f'a|{SENDER_ADDRESS}', chat_only=True))
    assert (found.method, found.link, found.error_code, found.message_id) == ('one_click', ONE_CLICK_URL, None, 'm2')


def test_sender_by_id_downgrades_older_one_click_when_its_signature_fails(monkeypatch):
    pem, dns = _key_and_dns()
    _dkim_env(monkeypatch, originals={'m1': [_raw_message()], 'm2': [_raw_message()]}, dns=dns,
              list_unsubscribe='<https://192.0.2.10/u>',
              older_headers=((f'<{ONE_CLICK_URL}>, <mailto:ab@beispiel-shop.test>', 'List-Unsubscribe=One-Click'),),
              older_mails=(('m2', '2', 'INBOX'),))
    found = run(newsletters.sender_by_id(f'a|{SENDER_ADDRESS}', chat_only=True))
    assert (found.method, found.link) == ('mailto', 'mailto:ab@beispiel-shop.test')


def test_unsubscribe_posts_one_click_after_valid_dkim_without_redirects(monkeypatch):
    pem, dns = _key_and_dns()
    _dkim_env(monkeypatch, _sign(pem, _raw_message()), dns=dns)
    post = AsyncMock(return_value=204)
    monkeypatch.setattr(newsletters.netguard, 'safe_https_post', post)
    outcome = run(newsletters.unsubscribe(sender('one_click', ONE_CLICK_URL), SimpleNamespace(id='a')))
    assert outcome.status == 'done'
    # Only the verified URL is posted, with the signed directive, and redirects are not followed.
    post.assert_awaited_once_with(ONE_CLICK_URL, data=ONE_CLICK_POST, max_redirects=0)


def test_unsubscribe_rejects_when_the_reread_original_offers_a_different_url(monkeypatch):
    # The route was offered from the first read of m1's original (URL A); the original read
    # again at confirmation is validly signed but carries URL B. Only the offered, verified
    # URL may be posted: the changed target is rejected before sending — no POST, no archive.
    pem, dns = _key_and_dns()
    other_url = 'https://beispiel-shop.test/u?id=2'
    signed_a = _sign(pem, _raw_message())
    signed_b = _sign(pem, _raw_message(list_unsubscribe=f'<{other_url}>, <mailto:ab@beispiel-shop.test>'.encode()))
    _dkim_env(monkeypatch, originals={'m1': [signed_a, signed_b], 'm2': [signed_b]}, dns=dns)
    found = run(newsletters.sender_by_id(f'a|{SENDER_ADDRESS}', chat_only=True))
    assert (found.method, found.link, found.message_id) == ('one_click', ONE_CLICK_URL, 'm1')
    post = AsyncMock()
    monkeypatch.setattr(newsletters.netguard, 'safe_https_post', post)
    archive = AsyncMock()
    monkeypatch.setattr(newsletters.actions, 'apply_action', archive)
    ids = AsyncMock(return_value=['1'])
    monkeypatch.setattr(mail_message, 'message_ids_from_sender', ids)
    outcome = run(newsletters.unsubscribe(found, SimpleNamespace(id='a')))
    assert (outcome.status, outcome.error_code) == ('failed', 'unsubscribe_unverified')
    post.assert_not_called()
    archive.assert_not_called()
    ids.assert_not_called()


def test_unsubscribe_rejects_when_the_offered_message_is_gone(monkeypatch):
    # The message behind the offered route no longer exists at confirmation time.
    pem, dns = _key_and_dns()
    _dkim_env(monkeypatch, _sign(pem, _raw_message()), dns=dns)
    found = run(newsletters.sender_by_id(f'a|{SENDER_ADDRESS}', chat_only=True))
    assert (found.method, found.link, found.message_id) == ('one_click', ONE_CLICK_URL, 'm1')
    monkeypatch.setattr(mail_message, 'get_message', AsyncMock(return_value=None))
    post = AsyncMock()
    monkeypatch.setattr(newsletters.netguard, 'safe_https_post', post)
    archive = AsyncMock()
    monkeypatch.setattr(newsletters.actions, 'apply_action', archive)
    ids = AsyncMock(return_value=['1'])
    monkeypatch.setattr(mail_message, 'message_ids_from_sender', ids)
    outcome = run(newsletters.unsubscribe(found, SimpleNamespace(id='a')))
    assert (outcome.status, outcome.error_code) == ('failed', 'unsubscribe_unverified')
    post.assert_not_called()
    archive.assert_not_called()
    ids.assert_not_called()


def test_unsubscribe_confirms_the_older_signed_message_that_supplied_the_route(monkeypatch):
    # The newest mail is unsigned with an unusable header; the older mail m2 carries the
    # signed one-click route. Confirmation must verify and post m2's original, not the
    # newest mail's, and the two originals are distinct.
    pem, dns = _key_and_dns()
    old_url = 'https://beispiel-shop.test/old?id=7'
    signed_older = _sign(pem, _raw_message(list_unsubscribe=f'<{old_url}>, <mailto:ab@beispiel-shop.test>'.encode()))
    _dkim_env(monkeypatch, originals={'m1': [_raw_message()], 'm2': [signed_older]}, dns=dns,
              list_unsubscribe='<https://192.0.2.10/u>',
              older_headers=((f'<{old_url}>, <mailto:ab@beispiel-shop.test>', 'List-Unsubscribe=One-Click'),),
              older_mails=(('m2', '2', 'INBOX'),))
    found = run(newsletters.sender_by_id(f'a|{SENDER_ADDRESS}', chat_only=True))
    assert (found.method, found.link, found.message_id) == ('one_click', old_url, 'm2')
    post = AsyncMock(return_value=204)
    monkeypatch.setattr(newsletters.netguard, 'safe_https_post', post)
    monkeypatch.setattr(mail_message, 'message_ids_from_sender', AsyncMock(return_value=[]))
    outcome = run(newsletters.unsubscribe(found, SimpleNamespace(id='a')))
    assert outcome.status == 'done'
    post.assert_awaited_once_with(old_url, data=ONE_CLICK_POST, max_redirects=0)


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


def test_unsubscribe_sends_no_post_for_duplicate_headers(monkeypatch):
    pem, dns = _key_and_dns()
    duplicated = (b'From: Shop <' + SENDER_ADDRESS.encode() + b'>\r\n'
                  b'List-Unsubscribe: <https://evil.example/u>\r\n'
                  b'List-Unsubscribe: <' + ONE_CLICK_URL.encode() + b'>\r\n'
                  b'List-Unsubscribe-Post: List-Unsubscribe=One-Click\r\n'
                  b'\r\nAngebotstext\r\n')
    _dkim_env(monkeypatch, _sign(pem, duplicated), dns=dns)
    _assert_no_post_no_archive(monkeypatch)


def test_unsubscribe_sends_no_post_when_original_cannot_be_fetched(monkeypatch):
    _dkim_env(monkeypatch, _raw_message(), fetch_error=OSError('provider down'))
    _assert_no_post_no_archive(monkeypatch)


def test_unsubscribe_sends_no_post_when_original_is_truncated(monkeypatch):
    pem, dns = _key_and_dns()
    _dkim_env(monkeypatch, _sign(pem, _raw_message()), dns=dns, truncated=True)
    _assert_no_post_no_archive(monkeypatch)


def test_unsubscribe_sends_no_post_when_verification_errors(monkeypatch):
    pem, _dns = _key_and_dns()

    def dns_down(name, timeout=5):
        raise OSError('resolver down')

    _dkim_env(monkeypatch, _sign(pem, _raw_message()), dns=dns_down)
    _assert_no_post_no_archive(monkeypatch)


def test_unsubscribe_sends_no_post_when_the_verifier_cannot_run(monkeypatch):
    # An operational verifier failure at confirmation is an error state, not a negative
    # verdict: no POST, no fallback send, no archive.
    pem, dns = _key_and_dns()
    _dkim_env(monkeypatch, _sign(pem, _raw_message()), dns=dns)

    def broken(message, **kwargs):
        raise RuntimeError('verifier broken')

    monkeypatch.setattr(dkim, 'DKIM', broken)
    _assert_no_post_no_archive(monkeypatch)


def test_unsubscribe_sends_no_post_for_signed_wrong_one_click_directive(monkeypatch):
    # Valid signature over both headers, but the signed directive is not one-click.
    pem, dns = _key_and_dns()
    _dkim_env(monkeypatch, _sign(pem, _raw_message(list_unsubscribe_post=b'List-Unsubscribe=Bulk')), dns=dns)
    _assert_no_post_no_archive(monkeypatch)


def test_sender_by_id_keeps_error_state_when_the_verifier_cannot_run(monkeypatch):
    # The verifier could not run: the error state is kept — no route at all, and in
    # particular no mailto fallback that would send and archive without a check.
    pem, dns = _key_and_dns()
    _dkim_env(monkeypatch, _sign(pem, _raw_message()), dns=dns)

    def broken(message, **kwargs):
        raise RuntimeError('verifier broken')

    monkeypatch.setattr(dkim, 'DKIM', broken)
    found = run(newsletters.sender_by_id(f'a|{SENDER_ADDRESS}', chat_only=True))
    assert (found.method, found.link, found.error_code) == ('none', None, 'unsubscribe_unverified')
    assert not newsletters.route_usable(found.method, found.link)


def test_unsubscribe_keeps_error_state_without_fallback_send_or_archive(monkeypatch):
    # The route resolution hit a verification error: no POST, no mailto fallback, no archive.
    pem, dns = _key_and_dns()
    _dkim_env(monkeypatch, _sign(pem, _raw_message()), dns=dns, fetch_error=OSError('provider down'))
    found = run(newsletters.sender_by_id(f'a|{SENDER_ADDRESS}', chat_only=True))
    assert found.error_code == 'unsubscribe_unverified'
    post = AsyncMock()
    monkeypatch.setattr(newsletters.netguard, 'safe_https_post', post)
    send = AsyncMock()
    monkeypatch.setattr(newsletters.send, 'send_message', send)
    archive = AsyncMock()
    monkeypatch.setattr(newsletters.actions, 'apply_action', archive)
    ids = AsyncMock(return_value=['1'])
    monkeypatch.setattr(mail_message, 'message_ids_from_sender', ids)
    # Even a card saved with a fallback target must not send or archive through it.
    for method, link in ((found.method, found.link), ('mailto', 'mailto:ab@beispiel-shop.test')):
        outcome = run(newsletters.unsubscribe(sender(method, link, found.error_code), SimpleNamespace(id='a')))
        assert (outcome.status, outcome.error_code) == ('failed', 'unsubscribe_unverified')
    post.assert_not_called()
    send.assert_not_called()
    archive.assert_not_called()
    ids.assert_not_called()


@pytest.mark.parametrize('failed_step', ['fetch', 'verify'])
def test_verification_failure_logs_no_mail_values(monkeypatch, caplog, failed_step):
    error = RuntimeError(f'{SENDER_ADDRESS} {ONE_CLICK_URL} {ONE_CLICK_POST} Synthetic subject')
    _dkim_env(monkeypatch, _raw_message(), fetch_error=error if failed_step == 'fetch' else None)
    monkeypatch.setattr(dkimcheck, 'check_one_click', Mock(side_effect=error))
    account = SimpleNamespace(id='a', provider='google')
    outcome = run(newsletters.unsubscribe(sender('one_click', ONE_CLICK_URL), account))
    assert outcome.error_code == 'unsubscribe_unverified'
    assert caplog.messages == [f'unsubscribe_original_{failed_step}_failed provider=google error=RuntimeError']
    assert caplog.records[0].exc_info is None


# --- Review round: operational verifier failures stay errors; the stored card binds the offered
# --- message; an IMAP inbox row without a mailbox generation is never fetched by its UID. ---


def test_dkimcheck_public_suffix_lookup_failure_is_an_error_not_a_verdict(monkeypatch):
    # A failing suffix lookup is operational: the check could not run, it is not a negative verdict.
    pem, dns = _key_and_dns()
    signed = _sign(pem, _raw_message())
    broken_psl = Mock()
    broken_psl.privatesuffix.side_effect = OSError('psl down')
    monkeypatch.setattr(dkimcheck, '_PSL', broken_psl)
    with pytest.raises(dkimcheck.VerificationError):
        dkimcheck.check_one_click(signed, SENDER_ADDRESS, dnsfunc=dns)


def test_dkimcheck_signed_header_parse_failure_is_an_error_not_a_verdict(monkeypatch):
    # The signature verified, but parsing the signed headers failed operationally: an error,
    # not a negative verdict.
    pem, dns = _key_and_dns()
    signed = _sign(pem, _raw_message())

    class BrokenParser:
        def __init__(self, *args, **kwargs):
            pass

        def parsebytes(self, *args, **kwargs):
            raise ValueError('parser backend down')

    monkeypatch.setattr(dkimcheck, 'BytesParser', BrokenParser)
    with pytest.raises(dkimcheck.VerificationError):
        dkimcheck.check_one_click(signed, SENDER_ADDRESS, dnsfunc=dns)


def test_sender_by_id_keeps_error_state_when_the_suffix_lookup_fails(monkeypatch):
    # The PSL lookup failed while verifying: an error state, not a negative verdict — no route
    # at all, and in particular no mailto fallback that would send and archive without a check.
    pem, dns = _key_and_dns()
    _dkim_env(monkeypatch, _sign(pem, _raw_message()), dns=dns)
    broken_psl = Mock()
    broken_psl.privatesuffix.side_effect = OSError('psl down')
    monkeypatch.setattr(dkimcheck, '_PSL', broken_psl)
    found = run(newsletters.sender_by_id(f'a|{SENDER_ADDRESS}', chat_only=True))
    assert (found.method, found.link, found.error_code) == ('none', None, 'unsubscribe_unverified')
    assert not newsletters.route_usable(found.method, found.link)
    post = AsyncMock()
    monkeypatch.setattr(newsletters.netguard, 'safe_https_post', post)
    send = AsyncMock()
    monkeypatch.setattr(newsletters.send, 'send_message', send)
    archive = AsyncMock()
    monkeypatch.setattr(newsletters.actions, 'apply_action', archive)
    ids = AsyncMock(return_value=['1'])
    monkeypatch.setattr(mail_message, 'message_ids_from_sender', ids)
    outcome = run(newsletters.unsubscribe(found, SimpleNamespace(id='a')))
    assert (outcome.status, outcome.error_code) == ('failed', 'unsubscribe_unverified')
    post.assert_not_called()
    send.assert_not_called()
    archive.assert_not_called()
    ids.assert_not_called()


def _proposal_store(monkeypatch):
    """In-memory card store so a test can go through the stored proposal and its confirmation."""
    cards = {}

    async def add_message(**fields):
        card = SimpleNamespace(id=f'card-{len(cards) + 1}', **fields)
        cards[card.id] = card
        return card

    async def get_message(message_id, *args, **kwargs):
        return cards.get(message_id)

    async def claim(proposal_id, **options):
        card = cards[proposal_id]
        card.proposal_status = 'running'
        return card

    async def set_proposal(proposal_id, *, expected_statuses=None, expected_claimed_at=None, **fields):
        card = cards[proposal_id]
        for key, value in fields.items():
            setattr(card, key, value)
        return card

    monkeypatch.setattr(proposals.message_access, "checkpoint_items", AsyncMock(return_value=True))
    monkeypatch.setattr(proposals.message_access, 'add_message', add_message)
    monkeypatch.setattr(proposals.message_access, 'get_message', get_message)
    async def replace_card(card):
        cards[card.id] = card
        return card

    monkeypatch.setattr(proposals.message_access, 'replace_with_proposal', replace_card)
    monkeypatch.setattr(proposals.message_access, 'claim_proposal', claim)
    monkeypatch.setattr(proposals.message_access, 'set_proposal', set_proposal)
    monkeypatch.setattr(proposals.draft_attachment_access, 'delete_for_proposal', AsyncMock())
    monkeypatch.setattr(proposals.account_access, 'get_account', AsyncMock(return_value=SimpleNamespace(id='a')))
    return cards


def _unsubscribe_card(monkeypatch, originals, *, dns, warm_verdict=False):
    """Store an unsubscribe card through the agent tool: the stored item keeps the offered message."""
    _dkim_env(monkeypatch, originals=originals, dns=dns)
    if warm_verdict:
        assert run(newsletters.has_usable_route(['a']))
        newsletters.verdicts.put.assert_awaited_once()
        newsletters.original.fetch_raw.reset_mock()
        newsletters.verdicts.get.reset_mock()
        newsletters.verdicts.put.reset_mock()
    _proposal_store(monkeypatch)
    sender_id = f'a|{SENDER_ADDRESS}'
    ctx = TurnContext('conv-1', None, date(2026, 12, 22), account_ids=['a'], context_id='ctx-1')
    outcome = run(execute_tool('propose_action', {'kind': 'unsubscribe', 'sender_ids': [sender_id], 'reason': 'Alt'}, ctx))
    return sender_id, outcome.proposal_message


def test_confirmed_unsubscribe_card_posts_the_offered_message(monkeypatch, fake_store):
    # The stored card keeps the offered message; unchanged at confirmation, the verified POST
    # goes to exactly that message's signed URL.
    pem, dns = _key_and_dns()
    signed = _sign(pem, _raw_message())
    sender_id, card = _unsubscribe_card(monkeypatch, {'m1': [signed], 'm2': [signed]}, dns=dns, warm_verdict=True)
    stored = proposals.proposal_view(card)
    assert stored.kind == 'unsubscribe' and stored.items[0].message_id == 'm1'
    assert not fake_store.attempts
    assert newsletters.original.fetch_raw.await_count == 1
    post = AsyncMock(return_value=204)
    monkeypatch.setattr(newsletters.netguard, 'safe_https_post', post)
    monkeypatch.setattr(mail_message, 'message_ids_from_sender', AsyncMock(return_value=['1']))
    archive = AsyncMock(return_value=SimpleNamespace(id='x'))
    monkeypatch.setattr(newsletters.actions, 'apply_action', archive)
    result = run(proposals.confirm(card.id, selected_ids=[sender_id]))
    assert result.proposal_status == 'done'
    assert newsletters.original.fetch_raw.await_count == 3  # proposal, confirmation, pre-POST
    newsletters.verdicts.get.assert_not_awaited()
    newsletters.verdicts.put.assert_not_awaited()
    attempt, = fake_store.attempts.values()
    assert (attempt.method, attempt.outcome) == ('one_click', 'done')
    post.assert_awaited_once_with(ONE_CLICK_URL, data=ONE_CLICK_POST, max_redirects=0)
    archive.assert_awaited_once_with('1', 'archive')


def test_confirmed_unsubscribe_card_rejects_a_changed_message_selection(monkeypatch, fake_store):
    # The card stored the message that supplied the route; at confirmation another mail carries
    # the same URL. The changed selection is rejected before any POST or archive.
    pem, dns = _key_and_dns()
    signed = _sign(pem, _raw_message())
    sender_id, card = _unsubscribe_card(monkeypatch, {'m1': [signed], 'm2': [signed]}, dns=dns)
    assert proposals.proposal_view(card).items[0].message_id == 'm1'
    monkeypatch.setattr(mail_message, 'newest_inbox_from_sender',
                        AsyncMock(return_value=SimpleNamespace(id='m2', account_id='a', folder='INBOX', provider_uid='2')))
    post = AsyncMock()
    monkeypatch.setattr(newsletters.netguard, 'safe_https_post', post)
    archive = AsyncMock()
    monkeypatch.setattr(newsletters.actions, 'apply_action', archive)
    ids = AsyncMock(return_value=['1'])
    monkeypatch.setattr(mail_message, 'message_ids_from_sender', ids)
    result = run(proposals.confirm(card.id, selected_ids=[sender_id]))
    settled = proposals.proposal_view(result)
    assert result.proposal_status == 'failed'
    attempt, = fake_store.attempts.values()
    assert (attempt.method, attempt.outcome) == ('one_click', 'failed')
    assert [(problem.id, problem.code) for problem in settled.result.failed] == [(sender_id, 'item_changed')]
    post.assert_not_called()
    archive.assert_not_called()
    ids.assert_not_called()


def test_sender_by_id_keeps_error_state_for_an_imap_row_without_mailbox_generation(monkeypatch):
    # An IMAP inbox row without a mailbox generation (and no resolvable sync cursor): its UID is
    # a reusable message number, so the original is never fetched by it — error state, no route,
    # and nothing is sent or archived.
    pem, dns = _key_and_dns()
    monkeypatch.setattr(dkimcheck, '_dns_txt', dns)
    row = NewsletterRow('a', SENDER_ADDRESS, f'Shop <{SENDER_ADDRESS}>', 2, 1, None,
                        f'<{ONE_CLICK_URL}>, <mailto:ab@beispiel-shop.test>', 'List-Unsubscribe=One-Click', '[]')
    monkeypatch.setattr(mail_message, 'newsletter_senders', AsyncMock(return_value=[row]))
    imap_account = SimpleNamespace(id='a', auth_type='imap_password', provider='imap')
    monkeypatch.setattr(newsletters.mail_account, 'list_accounts', AsyncMock(return_value=[imap_account]))
    newest = SimpleNamespace(id='m1', account_id='a', folder='INBOX', provider_uid='9', imap_uidvalidity=None)
    monkeypatch.setattr(mail_message, 'newest_inbox_from_sender', AsyncMock(return_value=newest))
    monkeypatch.setattr(mail_message, 'get_message', AsyncMock(return_value=newest))
    open_imap = Mock()
    monkeypatch.setattr(newsletters.original.transport, 'open_imap', open_imap)
    monkeypatch.setattr(newsletters.original.service, 'load_credentials', AsyncMock(return_value={'imap_host': 'imap.example.test'}))
    monkeypatch.setattr(newsletters.original.transport, 'check_mail_host', AsyncMock())
    monkeypatch.setattr(newsletters.original.service, 'imap_password', AsyncMock(return_value='test-only'))
    monkeypatch.setattr(newsletters.original.message_access, 'legacy_imap_uidvalidity', AsyncMock(return_value=None))
    found = run(newsletters.sender_by_id(f'a|{SENDER_ADDRESS}', chat_only=True))
    assert (found.method, found.link, found.error_code) == ('none', None, 'unsubscribe_unverified')
    open_imap.assert_not_called()
    post = AsyncMock()
    monkeypatch.setattr(newsletters.netguard, 'safe_https_post', post)
    send = AsyncMock()
    monkeypatch.setattr(newsletters.send, 'send_message', send)
    archive = AsyncMock()
    monkeypatch.setattr(newsletters.actions, 'apply_action', archive)
    ids = AsyncMock(return_value=['1'])
    monkeypatch.setattr(mail_message, 'message_ids_from_sender', ids)
    outcome = run(newsletters.unsubscribe(found, imap_account))
    assert (outcome.status, outcome.error_code) == ('failed', 'unsubscribe_unverified')
    post.assert_not_called()
    send.assert_not_called()
    archive.assert_not_called()
    ids.assert_not_called()


def test_proposing_one_of_ten_senders_fetches_only_that_originals(monkeypatch, fake_store):
    pem, dns = _key_and_dns()
    signed = _sign(pem, _raw_message())
    _dkim_env(monkeypatch, originals={'m1': [signed], 'm2': [signed]}, dns=dns)
    _proposal_store(monkeypatch)
    rows = [NewsletterRow('a', f'n{i}@beispiel-shop.test', f'N{i} <n{i}@beispiel-shop.test>', 2, 1, None,
                          f'<{ONE_CLICK_URL}>', 'List-Unsubscribe=One-Click', '[]', older_headers=(), older_mails=())
            for i in range(9)]
    rows.append(NewsletterRow('a', SENDER_ADDRESS, f'Shop <{SENDER_ADDRESS}>', 2, 1, None,
                              f'<{ONE_CLICK_URL}>', 'List-Unsubscribe=One-Click', '[]', older_headers=(), older_mails=()))

    async def newsletter_senders(*, account_ids=None, chat_only=False, sender_address=None):
        return [r for r in rows if sender_address is None or r.sender_address == sender_address]

    monkeypatch.setattr(mail_message, 'newsletter_senders', newsletter_senders)
    fetched = []
    inner = newsletters.original.fetch_raw

    async def counting(account, message, **kwargs):
        fetched.append(message.id)
        return await inner(account, message, **kwargs)

    monkeypatch.setattr(newsletters.original, 'fetch_raw', counting)
    ctx = TurnContext('conv-1', None, date(2026, 12, 22), account_ids=['a'], context_id='ctx-1')
    outcome = run(execute_tool('propose_action', {'kind': 'unsubscribe', 'sender_ids': [f'a|{SENDER_ADDRESS}'], 'reason': 'Alt'}, ctx))
    assert outcome.proposal_message is not None
    assert len(fetched) == 1


def test_exact_gmail_original_above_the_cap_is_not_downloaded(monkeypatch):
    from api.mail import original

    requests = []

    class Client:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def get(self, path, params=None):
            requests.append(params["format"])
            return SimpleNamespace(raise_for_status=lambda: None,
                                   json=lambda: {"sizeEstimate": original.MAX_EXACT_BYTES + 1})

    monkeypatch.setattr(original.httpx, 'AsyncClient', Client)
    monkeypatch.setattr(original, 'available', lambda account, message: True)
    monkeypatch.setattr(original, '_headers', AsyncMock(return_value={}))
    account = SimpleNamespace(provider=original.providers.GOOGLE, id='a')
    raw, truncated = run(original.fetch_raw(account, SimpleNamespace(provider_uid='1'), max_bytes=original.MAX_EXACT_BYTES, exact=True))
    assert (raw, truncated) == (b'', True)
    assert requests == ['minimal']


def test_newest_inbox_from_sender_limits_the_query_to_one_row(monkeypatch):
    seen = []

    class Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def scalar(self, stmt):
            seen.append(stmt)

    monkeypatch.setattr(mail_message, 'get_session_maker', lambda: (lambda: Session()))
    assert run(mail_message.newest_inbox_from_sender('a', SENDER_ADDRESS, chat_only=True)) is None
    assert seen[0]._limit == 1


# --- The chat listing is bounded and reuses verdicts (#570). ---


def _listing(monkeypatch, count: int, *, history=None, fetch_error: Exception | None = None, unproven: int = 0,
             older: int = 1, older_header: str = f'<{ONE_CLICK_URL}>'):
    """``count`` one-click senders, largest first, each with its own signed newest mail."""
    pem, dns = _key_and_dns()
    signed = _sign(pem, _raw_message())
    header = f'<{ONE_CLICK_URL}>, <mailto:ab@beispiel-shop.test>'
    addresses = [f'news{index:02d}@beispiel-shop.test' for index in range(count)]
    rows = [NewsletterRow('a', address, f'Shop {index:02d} <{address}>', count - index, 0, None, header, ONE_CLICK_POST, '[]')
            for index, address in enumerate(addresses)]
    messages = {address: MailMessage(id=address, account_id='a', folder='INBOX', provider_uid=address,
                                     sender_address=address, list_unsubscribe=header, list_unsubscribe_post=ONE_CLICK_POST)
                for address in addresses}
    fetched: list[str] = []

    async def newest(account_id, address, **kwargs):
        return messages[address]

    async def get_message(message_id, *args, **kwargs):
        return messages.get(message_id)

    async def fetch_raw(account, message, **kwargs):
        fetched.append(message.id)
        if fetch_error is not None:
            raise fetch_error
        return (_raw_message() if message.id.startswith('old') else signed), False

    # The ``unproven`` largest senders name a route only in an older, unsigned mail.
    dropped = []
    for index in range(unproven):
        ids = [f'old{index:02d}-{mail:02d}' for mail in range(older)]
        address = f'old{index:02d}@beispiel-shop.test'
        messages.update({id: MailMessage(id=id, account_id='a', folder='INBOX', provider_uid=id,
                                         sender_address=address, list_unsubscribe=older_header,
                                         list_unsubscribe_post=ONE_CLICK_POST) for id in ids})
        dropped.append(NewsletterRow('a', f'old{index:02d}@beispiel-shop.test', 'Old', 1000 - index, 0, None, '', '', '[]',
                                     ((older_header, ONE_CLICK_POST),) * older, tuple((id, id, 'INBOX') for id in ids)))
    rows = dropped + rows
    monkeypatch.setattr(dkimcheck, '_dns_txt', dns)
    monkeypatch.setattr(mail_message, 'newsletter_senders', AsyncMock(return_value=rows))
    monkeypatch.setattr(mail_message, 'newest_inbox_from_sender', newest)
    monkeypatch.setattr(mail_message, 'get_message', get_message)
    monkeypatch.setattr(newsletters.mail_account, 'list_accounts',
                        AsyncMock(return_value=[SimpleNamespace(id='a', auth_type='oauth', provider='google')]))
    monkeypatch.setattr(newsletters.attempts, 'history', AsyncMock(return_value=history or {}))
    monkeypatch.setattr(newsletters.original, 'available', lambda account, message: True)
    monkeypatch.setattr(newsletters.original, 'fetch_raw', fetch_raw)
    return addresses, fetched


def test_report_lists_and_verifies_only_the_first_senders(monkeypatch):
    addresses, fetched = _listing(monkeypatch, 30)
    rows, more, _unchecked = run(newsletters.newsletter_report(['a']))
    assert [s.address for s, _ in rows] == addresses[:20] and more == 10
    assert sorted(fetched) == addresses[:20]
    # The DKIM checks of these synthetic senders fail alignment or pass alike; either is a verdict.
    fetched.clear()
    again, _, _ = run(newsletters.newsletter_report(['a']))
    assert fetched == [] and [(s.method, s.link) for s, _ in again] == [(s.method, s.link) for s, _ in rows]


def test_bulk_candidates_keep_checking_local_routes_after_the_original_budget(monkeypatch, verdict_store):
    addresses, fetched = _listing(monkeypatch, 5)
    monkeypatch.setattr(newsletters, 'CHAT_FETCH_LIMIT', 2)
    rows = mail_message.newsletter_senders.return_value
    rows.append(NewsletterRow('a', 'local@example.org', 'Local', 1, 0, None, '<mailto:leave@example.org>', '', '[]'))

    senders, unchecked = run(newsletters.unsubscribe_candidates(['a']))
    assert len(fetched) == 2 and unchecked == 3
    assert {s.address for s in senders} == {*fetched, 'local@example.org'}
    assert all(s.method == 'one_click' and s.message_id == s.address
               for s in senders if s.address in addresses)


def _precheck_candidates(monkeypatch, addresses):
    async def newest_unsubscribe_mails(account_id, *, after_sender, limit):
        page = [address for address in addresses if address > after_sender][:limit]
        return [await mail_message.newest_inbox_from_sender(account_id, address) for address in page]

    account = MailAccount(id='a', email_address='mail@example.test', provider='google', auth_type='oauth')
    monkeypatch.setattr(newsletters.mail_account, 'get_account', AsyncMock(return_value=account))
    monkeypatch.setattr(mail_message, 'newest_unsubscribe_mails', newest_unsubscribe_mails)
    monkeypatch.setattr(newsletters, 'PRECHECK_INTERVAL', 0)
    return account


def test_precheck_bounds_reads_and_later_listings_reuse_both_verdicts(monkeypatch):
    addresses, fetched = _listing(monkeypatch, 4)
    _precheck_candidates(monkeypatch, addresses)
    monkeypatch.setattr(newsletters, 'PRECHECK_FETCH_LIMIT', 2)
    fetch_raw = newsletters.original.fetch_raw

    async def fetch(account, message, **kwargs):
        assert kwargs['exact']
        raw, truncated = await fetch_raw(account, message, **kwargs)
        return (_raw_message() if message.id == addresses[1] else raw), truncated

    monkeypatch.setattr(newsletters.original, 'fetch_raw', fetch)
    after_sender = run(newsletters.precheck_sender_originals('a', may_fetch=lambda: True))
    assert fetched == addresses[:2]
    for address, method in zip(addresses, ('one_click', 'mailto')):
        listed, _, _ = run(newsletters.newsletter_report(['a'], address))
        assert [sender.method for sender, _ in listed] == [method]
    assert fetched == addresses[:2]
    run(newsletters.precheck_sender_originals('a', may_fetch=lambda: True, after_sender=after_sender))
    assert fetched == addresses


def test_precheck_shares_inflight_reads_and_capacity_with_listings(monkeypatch):
    addresses, fetched = _listing(monkeypatch, 6)
    _precheck_candidates(monkeypatch, addresses)
    monkeypatch.setattr(newsletters, 'PRECHECK_FETCH_LIMIT', 1)
    fetch_raw = newsletters.original.fetch_raw

    async def scenario():
        started = asyncio.Queue()
        release = asyncio.Event()
        active = 0
        peak = 0

        async def fetch(account, message, **kwargs):
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            started.put_nowait(message.id)
            try:
                await release.wait()
                return await fetch_raw(account, message, **kwargs)
            finally:
                active -= 1

        monkeypatch.setattr(newsletters.original, 'fetch_raw', fetch)
        async with asyncio.TaskGroup() as group:
            group.create_task(newsletters.precheck_sender_originals('a', may_fetch=lambda: True))
            assert await started.get() == addresses[0]
            for address in addresses:
                group.create_task(newsletters.newsletter_report(['a'], address))
            for _ in range(newsletters.VERIFY_PARALLEL - 1):
                assert await started.get() != addresses[0]
            release.set()
        assert peak == newsletters.VERIFY_PARALLEL
        assert sorted(fetched) == addresses

    run(asyncio.wait_for(scenario(), timeout=5))


def test_precheck_retries_failed_and_skipped_checks_on_a_later_run(monkeypatch, verdict_store, caplog):
    addresses, fetched = _listing(monkeypatch, 1)
    _precheck_candidates(monkeypatch, addresses)
    fetch_raw = newsletters.original.fetch_raw
    failing = AsyncMock(side_effect=OSError(f'{SENDER_ADDRESS} {ONE_CLICK_POST} {ONE_CLICK_URL}'))
    monkeypatch.setattr(newsletters.original, 'fetch_raw', failing)
    run(newsletters.precheck_sender_originals('a', may_fetch=lambda: False))
    failing.assert_not_awaited()
    run(newsletters.precheck_sender_originals('a', may_fetch=lambda: True))
    failing.assert_awaited_once()
    assert verdict_store == {}
    assert caplog.messages == ['unsubscribe_original_fetch_failed provider=google error=OSError']
    monkeypatch.setattr(newsletters.original, 'fetch_raw', fetch_raw)
    run(newsletters.precheck_sender_originals('a', may_fetch=lambda: True))
    run(newsletters.newsletter_report(['a']))
    assert fetched == addresses
    assert all(value not in caplog.text for value in (SENDER_ADDRESS, ONE_CLICK_POST, ONE_CLICK_URL))


def test_precheck_skips_seed_and_accounts_without_originals(monkeypatch):
    account = _precheck_candidates(monkeypatch, [])
    newest = AsyncMock()
    monkeypatch.setattr(mail_message, 'newest_unsubscribe_mails', newest)
    run(newsletters.precheck_sender_originals(seed_id('account', 'privat'), may_fetch=lambda: True))
    newsletters.mail_account.get_account.assert_not_awaited()
    account.auth_type = newsletters.connectors.CONNECTOR
    run(newsletters.precheck_sender_originals(account.id, may_fetch=lambda: True))
    account.auth_type, account.provider = 'oauth', 'unsupported'
    run(newsletters.precheck_sender_originals(account.id, may_fetch=lambda: True))
    newest.assert_not_awaited()


def test_report_fills_the_list_past_senders_verification_drops(monkeypatch):
    addresses, fetched = _listing(monkeypatch, 30, unproven=20)
    rows, more, _unchecked = run(newsletters.newsletter_report(['a']))
    assert [s.address for s, _ in rows] == addresses[:20] and more == 10
    assert len(fetched) == newsletters.CHAT_CHECK_LIMIT


def test_report_counts_no_dropped_sender_as_more(monkeypatch):
    _addresses, fetched = _listing(monkeypatch, 0, unproven=21)
    assert run(newsletters.newsletter_report(['a'])) == ([], 0, 0)
    assert len(fetched) == 21


def test_report_counts_unchecked_senders_apart(monkeypatch, verdict_store):
    addresses, fetched = _listing(monkeypatch, 30, unproven=35)
    rows, more, unchecked = run(newsletters.newsletter_report(['a']))
    assert [s.address for s, _ in rows] == addresses[:5] and (more, unchecked) == (25, 0)
    assert len(fetched) == newsletters.CHAT_CHECK_LIMIT
    _listing(monkeypatch, 0, unproven=50)
    verdict_store.clear()
    assert run(newsletters.newsletter_report(['a'])) == ([], 0, 10)


def test_report_bounds_originals_across_older_mails(monkeypatch):
    _addresses, fetched = _listing(monkeypatch, 0, unproven=40, older=20)
    rows, more, unchecked = run(newsletters.newsletter_report(['a']))
    assert rows == [] and more == 0 and unchecked == 40
    assert len(fetched) == newsletters.CHAT_FETCH_LIMIT
    # Kept verdicts cost nothing, so asking again gets further.
    seen = set(fetched)
    fetched.clear()
    run(newsletters.newsletter_report(['a']))
    assert len(fetched) == newsletters.CHAT_FETCH_LIMIT and not seen & set(fetched)


def test_report_counts_older_mailto_routes_as_newsletters(monkeypatch):
    _addresses, fetched = _listing(monkeypatch, 0, unproven=30, older_header='<mailto:ab@beispiel-shop.test>')
    rows, more, unchecked = run(newsletters.newsletter_report(['a']))
    assert (len(rows), more, unchecked) == (20, 10, 0) and fetched == []


def test_report_keeps_certain_newsletters_when_fetches_run_out(monkeypatch):
    monkeypatch.setattr(newsletters, 'CHAT_FETCH_LIMIT', 5)
    addresses, fetched = _listing(monkeypatch, 30)
    rows, more, unchecked = run(newsletters.newsletter_report(['a']))
    assert [s.address for s, _ in rows] == addresses[:20] and (more, unchecked) == (10, 0)
    assert len(fetched) == 5
    unverified = [(s.method, s.link) for s, _ in rows if s.error_code == 'unsubscribe_unverified']
    assert unverified == [('none', None)] * 15


def test_report_counts_a_sender_whose_check_failed_as_unchecked(monkeypatch):
    _listing(monkeypatch, 0, unproven=1, fetch_error=OSError('provider down'))
    for query in (None, 'old00'):
        assert run(newsletters.newsletter_report(['a'], query)) == ([], 0, 1)


def test_report_checks_every_older_mail_of_the_one_sender_asked_for(monkeypatch):
    _addresses, fetched = _listing(monkeypatch, 0, unproven=3, older=20)
    assert run(newsletters.newsletter_report(['a'], 'old01')) == ([], 0, 0)
    assert len(fetched) == 20


def test_report_finds_an_unlisted_sender_by_name(monkeypatch):
    addresses, fetched = _listing(monkeypatch, 30)
    rows, more, _unchecked = run(newsletters.newsletter_report(['a'], 'shop 27'))
    assert [s.address for s, _ in rows] == [addresses[27]] and more == 0
    assert fetched == [addresses[27]]


def test_report_lists_still_sending_first_and_unsubscribed_last(monkeypatch):
    done = SimpleNamespace(outcome='done', completed_at=datetime(2025, 1, 1, tzinfo=UTC), latest_mail_at=None, message_id=None)
    ignored = SimpleNamespace(outcome='done', completed_at=datetime(2025, 1, 1, tzinfo=UTC),
                              latest_mail_at=datetime(2025, 6, 1, tzinfo=UTC), message_id=None)
    history = {('a', 'news00@beispiel-shop.test'): done, ('a', 'news29@beispiel-shop.test'): ignored}
    addresses, _ = _listing(monkeypatch, 30, history=history)
    rows, more, _unchecked = run(newsletters.newsletter_report(['a']))
    assert [s.address for s, _ in rows] == [addresses[29], *addresses[1:20]] and more == 10
    assert rows[0][1].still_sending


def test_report_does_not_keep_a_check_that_could_not_run(monkeypatch, verdict_store, caplog):
    addresses, fetched = _listing(monkeypatch, 1, fetch_error=OSError(f'{SENDER_ADDRESS} {ONE_CLICK_POST} {ONE_CLICK_URL}'))
    for _ in range(2):
        rows, _more, _unchecked = run(newsletters.newsletter_report(['a']))
        assert [(s.method, s.error_code) for s, _ in rows] == [('none', 'unsubscribe_unverified')]
    assert fetched == addresses * 2
    assert verdict_store == {}
    assert all(value not in caplog.text for value in (SENDER_ADDRESS, ONE_CLICK_POST, ONE_CLICK_URL))


def test_listing_cannot_reuse_a_pass_for_a_different_indexed_url(monkeypatch, verdict_store):
    pem, dns = _key_and_dns()
    _dkim_env(monkeypatch, _sign(pem, _raw_message()), dns=dns,
              list_unsubscribe='<https://beispiel-shop.test/u?id=2>')
    monkeypatch.setattr(newsletters.attempts, 'history', AsyncMock(return_value={}))
    for _ in range(2):
        rows, _, _ = run(newsletters.newsletter_report(['a']))
        assert [(sender.method, sender.link) for sender, _ in rows] == [('one_click', ONE_CLICK_URL)]
    assert newsletters.original.fetch_raw.await_count == 2
    assert verdict_store == {}


@pytest.mark.parametrize('change', ['list_unsubscribe', 'list_unsubscribe_post', 'version', 'expiry'])
def test_report_rechecks_when_the_verdict_no_longer_matches(monkeypatch, verdict_store, change):
    [address], fetched = _listing(monkeypatch, 1)
    rows, _, _ = run(newsletters.newsletter_report(['a']))
    assert [s.method for s, _ in rows] == ['one_click']
    if change == 'version':
        monkeypatch.setattr(newsletters, 'VERDICT_RULE_VERSION', newsletters.VERDICT_RULE_VERSION + 1)
    elif change == 'expiry':
        fingerprint, version, passed, _expiry = verdict_store['a', address]
        verdict_store['a', address] = (fingerprint, version, passed, datetime.now(UTC))
    else:
        [row] = run(mail_message.newsletter_senders())
        message = run(mail_message.newest_inbox_from_sender('a', address))
        # A header edit invalidates the verdict even if the parsed URL and directive are the same.
        changed = getattr(row, change) + ' '
        setattr(row, change, changed)
        setattr(message, change, changed)
    run(newsletters.newsletter_report(['a']))
    assert fetched == [address, address]


def test_mail_detail_and_followup_chip_reuse_the_listing_verdict(monkeypatch):
    [address], fetched = _listing(monkeypatch, 1)
    rows, _, _ = run(newsletters.newsletter_report(['a']))
    assert [s.method for s, _ in rows] == ['one_click']
    fetched.clear()
    message = run(mail_message.newest_inbox_from_sender('a', address))
    assert run(_chat_can_unsubscribe(message, local_reference=False))
    assert run(newsletters.has_usable_route(['a']))
    assert fetched == []


def test_usable_route_check_stops_at_the_first_route(monkeypatch):
    addresses, fetched = _listing(monkeypatch, 30)
    assert run(newsletters.has_usable_route(['a'])) is True
    assert fetched == addresses[:1]
