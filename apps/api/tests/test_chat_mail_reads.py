"""The chat-only mail readers fail closed before fetching or disclosing data."""

import json
from datetime import date
from unittest.mock import AsyncMock

import pytest
from db.models.mail_message import MailMessage

from api.mail import attachments, chat_attachments
from api.mail.agent_tools import TurnContext, execute_tool

pytestmark = pytest.mark.anyio


@pytest.fixture
async def mail_read(fake_store, monkeypatch):
    account = await fake_store.create_account(provider='imap', auth_type='imap_password', email_address='me@example.org')
    row = MailMessage(account_id=account.id, provider_uid='1', has_attachments=True, attachments_json=json.dumps(
        [None, {'name': 'test.csv', 'content_type': 'text/csv', 'size': 5}]))
    fake_store.messages[row.id] = row
    ctx = TurnContext('chat', None, date.today(), account_ids=[account.id], context_id='context')
    monkeypatch.setattr(chat_attachments.chat_context, 'is_live', AsyncMock(return_value=True))
    fetch = AsyncMock(return_value=attachments.ResolvedAttachment('test.csv', 'text/csv', b'a,b\n'))
    monkeypatch.setattr(attachments, 'fetch_original', fetch)
    return ctx, row, fetch


async def test_chat_attachment_index_preserves_positions_in_legacy_metadata(mail_read):
    ctx, row, fetch = mail_read
    details = json.loads((await execute_tool('get_message', {'message_id': row.id}, ctx)).content)
    assert details['untrusted_mail']['attachments'] == [
        {'index': 1, 'name': 'test.csv', 'content_type': 'text/csv', 'size': 5},
    ]
    missing = await execute_tool('read_attachment', {'message_id': row.id, 'index': 0}, ctx)
    assert json.loads(missing.content) == {'error': 'attachment_not_found'}
    fetch.assert_not_awaited()
    found = await execute_tool('read_attachment', {'message_id': row.id, 'index': 1}, ctx)
    assert found.transient
    assert json.loads(found.content)['untrusted_attachment']['text'] == 'a,b\n'


@pytest.mark.parametrize('missing', ['unknown', 'outside_grant', 'unverified', 'no_grant', 'not_in_skill'])
async def test_chat_attachment_refuses_inaccessible_messages(mail_read, missing):
    ctx, row, fetch = mail_read
    message_id = row.id
    if missing == 'unknown':
        message_id = 'missing'
    elif missing == 'outside_grant':
        ctx.account_ids = ['another-account']
    elif missing == 'unverified':
        row.unverified_connector = True
    elif missing == 'no_grant':
        ctx.account_ids = []
    else:
        ctx.allowed_tools = ('get_message',)
    found = await execute_tool('read_attachment', {'message_id': message_id, 'index': 1}, ctx)
    expected = 'tool_not_permitted' if missing == 'not_in_skill' else 'attachment_not_found'
    assert json.loads(found.content) == {'error': expected}
    fetch.assert_not_awaited()


@pytest.mark.parametrize(('kind', 'error', 'reads_provider'), [
    ('unsupported', 'attachment_format_unsupported', False),
    ('indexed_size', 'attachment_too_large', False),
    ('actual_size', 'attachment_too_large', True),
    ('provider_size', 'attachment_too_large', True),
    ('invalid_utf8', 'attachment_format_unsupported', True),
    ('binary_controls', 'attachment_format_unsupported', True),
    ('changed_type', 'attachment_format_unsupported', True),
    ('provider_error', 'attachment_unavailable', True),
    ('revoked', 'context_revoked', False),
])
async def test_chat_attachment_refusals_return_only_a_fixed_code(mail_read, kind, error, reads_provider, caplog):
    ctx, row, fetch = mail_read
    info = json.loads(row.attachments_json)[1]
    if kind == 'unsupported':
        info.update(name='test.html', content_type='text/html')
    elif kind == 'indexed_size':
        info['size'] = chat_attachments.MAX_TEXT_BYTES + 1
    elif kind == 'actual_size':
        fetch.return_value = attachments.ResolvedAttachment('test.csv', 'text/csv', b'a' * (chat_attachments.MAX_TEXT_BYTES + 1))
    elif kind == 'provider_size':
        fetch.side_effect = attachments.AttachmentTooLarge()
    elif kind == 'invalid_utf8':
        fetch.return_value = attachments.ResolvedAttachment('test.csv', 'text/csv', b'\xff')
    elif kind == 'binary_controls':
        fetch.return_value = attachments.ResolvedAttachment('test.csv', 'text/csv', b'a\x00b')
    elif kind == 'changed_type':
        fetch.return_value = attachments.ResolvedAttachment('test.csv', 'text/html', b'Synthetic file')
    elif kind == 'provider_error':
        fetch.side_effect = ValueError('Synthetic file')
    else:
        chat_attachments.chat_context.is_live.return_value = False
    row.attachments_json = json.dumps([info])
    found = await execute_tool('read_attachment', {'message_id': row.id, 'index': 0}, ctx)
    assert json.loads(found.content) == {'error': error}
    assert not found.transient
    assert fetch.await_count == int(reads_provider)
    assert 'Synthetic file' not in caplog.text


@pytest.mark.parametrize('filters', [
    {'cursor': 'bad|cursor'}, {'until_date': '2026-02-30'}, {'sender_address': ' '},
    {'category': 'receipt'}, {'tag': 'invoice'}, {'tag': ''}, {'tag': None}, {'category': ['invoice']},
])
async def test_bad_search_filters_fail_without_querying(mail_read, filters, monkeypatch):
    from db.accessors import mail_message

    ctx, _, _ = mail_read
    query = AsyncMock()
    monkeypatch.setattr(mail_message, 'list_chat_page', query)
    assert json.loads((await execute_tool('search_messages', filters, ctx)).content) == {'error': 'invalid_arguments'}
    query.assert_not_awaited()


async def test_classified_search_tool_uses_scope_and_reports_coverage(mail_read, monkeypatch):
    from db.accessors import mail_insight, mail_message
    from db.models.mail_classification import MailClassification

    from api.mail.agent_tools import tools_for_context
    from api.mail.insights import MAIL_CATEGORIES, MAIL_TAGS

    ctx, row, _ = mail_read
    classification = MailClassification(message_id=row.id, category='invoice', tags=['tax', 'receipt'], model='test-only')
    search = AsyncMock(return_value=[(row, classification)])
    monkeypatch.setattr(mail_message, 'list_chat_page', search)
    monkeypatch.setattr(mail_insight, 'get_for_messages', AsyncMock(return_value={}))

    schema = next(tool['function']['parameters'] for tool in tools_for_context(ctx)
                  if tool['function']['name'] == 'search_messages')
    assert schema['properties']['category']['enum'] == list(MAIL_CATEGORIES)
    assert schema['properties']['tag']['enum'] == list(MAIL_TAGS)
    assert not {'category', 'tag'} & set(schema['required'])

    async def page(arguments):
        return json.loads((await execute_tool('search_messages', arguments, ctx)).content)

    filters = {'category': 'invoice', 'tag': 'tax', 'unread_only': True, 'query': 'December'}
    result = await page(filters)
    search.assert_awaited_once()
    params = search.await_args.kwargs
    assert {key: params[key] for key in filters} == filters
    assert params['account_ids'] == [row.account_id]
    assert result['classified_only'] is True
    assert [status['id'] for status in result['account_statuses']] == [row.account_id]
    mail, = result['untrusted_mails']
    assert (mail['id'], mail['category'], mail['tags']) == (row.id, 'invoice', ['tax', 'receipt'])

    assert await page({**filters, 'account_id': 'outside-grant'}) == {'error': 'account_out_of_scope'}
    ctx.account_ids.clear()
    empty = await page(filters)
    assert empty['mail_scope_empty'] and empty['classified_only']
    assert empty['untrusted_mails'] == empty['account_statuses'] == []
    search.assert_awaited_once()
