"""Metadata and transient UTF-8 reads for attachments of a verified, in-scope mail."""

import re
from pathlib import PurePath

from db.accessors import chat_context, mail_account
from db.models.mail_message import MailMessage

from api.mail import attachments, original
from api.mail.sync_types import unstorable

MAX_TEXT_BYTES = 8 * 1024
_TEXT_TYPES = {
    '.txt': {'text/plain'},
    '.csv': {'text/csv', 'text/plain'},
    '.md': {'text/markdown', 'text/plain'},
}
_BINARY_CONTROLS = re.compile(r'[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]')


def _metadata(index: int, entry: dict) -> dict:
    raw_name, raw_type, size = entry.get('name'), entry.get('content_type'), entry.get('size')
    return {
        'index': index,
        'name': attachments.sanitize_name(raw_name if isinstance(raw_name, str) else None),
        'content_type': raw_type[:200] if not unstorable(raw_type) else '',
        'size': size if type(size) is int and size >= 0 else None,
    }


def metadata(message: MailMessage) -> list[dict]:
    return [_metadata(index, entry) for index, entry in attachments.indexed_attachments(message).items()]


def _supports(name: str, content_type: str) -> bool:
    return content_type.partition(';')[0].strip().lower() in _TEXT_TYPES.get(PurePath(name).suffix.lower(), ())


async def read(message: MailMessage, index: int, context_id: str | None) -> dict:
    entry = attachments.indexed_attachments(message).get(index)
    if entry is None:
        return {'error': 'attachment_not_found'}
    info = _metadata(index, entry)
    if not _supports(info['name'], info['content_type']):
        return {'error': 'attachment_format_unsupported'}
    if info['size'] is not None and info['size'] > MAX_TEXT_BYTES:
        return {'error': 'attachment_too_large'}
    account = await mail_account.get_account(message.account_id)
    if not original.available(account, message):
        return {'error': 'attachment_unavailable'}
    if not context_id or not await chat_context.is_live(context_id):
        return {'error': 'context_revoked'}
    try:
        found = await attachments.fetch_original(
            account, message, index=index, name=info['name'], download=True, max_bytes=MAX_TEXT_BYTES,
        )
    except attachments.AttachmentTooLarge:
        return {'error': 'attachment_too_large'}
    except Exception:
        # Provider errors can quote content, IDs or credentials.
        return {'error': 'attachment_unavailable'}
    if not await chat_context.is_live(context_id):
        return {'error': 'context_revoked'}
    if len(found.data) > MAX_TEXT_BYTES:
        return {'error': 'attachment_too_large'}
    if not _supports(found.name, found.content_type):
        return {'error': 'attachment_format_unsupported'}
    try:
        text = found.data.decode('utf-8-sig')
    except UnicodeError:
        return {'error': 'attachment_format_unsupported'}
    if _BINARY_CONTROLS.search(text):
        return {'error': 'attachment_format_unsupported'}
    return {'untrusted_attachment': {**info, 'size': len(found.data), 'text': text}}
