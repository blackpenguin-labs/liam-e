"""Fit a single model request without editing the conversation or the live tool loop."""
import json
import string

from env.chat_context import env

REPLY_RESERVE = 2048
HISTORY_NOTE = (
    '\nOlder conversation content was shortened or omitted. Do not infer missing details. '
    'If available, use get_message to read a mail again before relying on its contents.'
)
_LETTERS = (string.ascii_letters + ' ').encode()


def _cost(value, *, prose=False) -> int:
    """Estimate tokens including JSON structure, plus framing for the provider's chat template.

    The app prompt, schemas and mail text use 2.5 UTF-8 bytes per token. For other data allow
    only two ASCII letters/spaces per token and charge other bytes individually (including
    digits, punctuation, non-Latin text and opaque tool data). No provider tokenizer is assumed.
    """
    data = json.dumps(value, ensure_ascii=False).encode()
    if prose:
        return 16 + (len(data) * 2 + 4) // 5
    return 16 + (len(data) + len(data.translate(None, _LETTERS)) + 1) // 2


def _message_cost(message: dict) -> int:
    # These reads return bounded mail prose. Charging each non-ASCII byte as a token
    # would price an 8,000-character CJK mail at 24,000 tokens before the app rules.
    mail_read = message['role'] == 'tool' and message.get('name') in ('get_message', 'get_thread', 'inbox_overview')
    return _cost(message, prose=message['role'] == 'system' or mail_read)


def _mail_reference(mail: dict) -> dict:
    return {key: mail[key] for key in ('id', 'account_id', 'subject', 'sender', 'date', 'category', 'tags') if key in mail}


def _short_result(payload) -> str:
    short: dict = {'shortened': True}
    if isinstance(payload, dict):
        if isinstance(mail := payload.get('untrusted_mail'), dict):
            short['untrusted_mail'] = _mail_reference(mail)
        if isinstance(mails := payload.get('untrusted_mails'), list):
            short['untrusted_mails'] = [_mail_reference(m) for m in mails if isinstance(m, dict)]
            short.update({key: payload[key] for key in ('has_more', 'next_cursor', 'classified_only') if key in payload})
    return json.dumps(short, ensure_ascii=False)


def fit_request(request: dict, turns: dict[str, list[int]]) -> bool:
    """Trim the round's private message list in place. Only indexed historical turns may change.

    Results already follow their calls, with the current proposal status applied. Keep the
    original order even for interleaved turns. Count each message once and update the total
    by differences so removing many turns takes linear time.
    """
    messages = request['messages']
    sizes = [_message_cost(m) for m in messages]
    overhead = _cost({**request, 'messages': []}, prose=True)
    excess = overhead + sum(sizes) + REPLY_RESERVE - env.mail_chat_context_tokens
    if excess <= 0:
        return True
    if not turns:
        return False

    messages[0] = {**messages[0], 'content': messages[0]['content'] + HISTORY_NOTE}
    excess += _message_cost(messages[0]) - sizes[0]
    cards = {}
    for indices in turns.values():
        for i in indices:
            message = messages[i]
            if message['role'] != 'tool':
                continue
            try:
                payload = json.loads(message['content'])
            except (ValueError, TypeError, RecursionError):
                payload = None
            if isinstance(payload, dict) and ('proposal_id' in payload or payload.get('requires_confirmation') is True):
                # If the whole turn goes, retain the card state without an orphan tool result.
                cards[i] = {k: payload[k] for k in ('proposal_id', 'status', 'standing_approval',
                                                     'requires_confirmation') if k in payload}
                continue
            if isinstance(payload, dict) and 'error' in payload:
                continue  # A failed or expired read is not a shortened success.
            short = {**message, 'content': _short_result(payload)}
            size = _message_cost(short)
            if size < sizes[i]:
                excess -= sizes[i] - size
                messages[i], sizes[i] = short, size
                if excess <= 0:
                    return True

    removed = set()
    for indices in turns.values():
        states = [cards[i] for i in indices if i in cards]
        excess -= sum(sizes[i] for i in indices)
        removed.update(indices)
        if states:
            status = {'role': 'assistant', 'content': json.dumps({'proposal_statuses': states}, ensure_ascii=False)}
            messages[indices[0]] = status
            removed.remove(indices[0])
            excess += _message_cost(status)
        if excess <= 0:
            request['messages'] = [m for i, m in enumerate(messages) if i not in removed]
            return True
    return False
