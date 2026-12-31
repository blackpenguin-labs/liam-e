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
    prose = message['role'] == 'system'
    if message['role'] == 'tool':
        name = message.get('name')
        prose = name in ('get_message', 'get_thread', 'inbox_overview')
        if name == 'search_messages':
            payload = _tool_payload(message)
            prose = isinstance(payload, dict) and payload.get('digest') is True
    return _cost(message, prose=prose)


def _mail_reference(mail: dict) -> dict:
    return {key: mail[key] for key in ('id', 'account_id', 'subject', 'sender', 'date', 'category', 'tags') if key in mail}


def _short_result(payload) -> dict:
    short: dict = {'shortened': True}
    if isinstance(payload, dict):
        if isinstance(mail := payload.get('untrusted_mail'), dict):
            short['untrusted_mail'] = _mail_reference(mail)
        if isinstance(mails := payload.get('untrusted_mails'), list):
            short['untrusted_mails'] = [_mail_reference(m) for m in mails if isinstance(m, dict)]
            short.update({key: payload[key] for key in ('has_more', 'next_cursor', 'classified_only', 'digest') if key in payload})
    return short


def _tool_payload(message: dict):
    try:
        return json.loads(message['content'])
    except (ValueError, TypeError, RecursionError):
        return None


def _is_proposal(payload) -> bool:
    return isinstance(payload, dict) and ('proposal_id' in payload or payload.get('requires_confirmation') is True)


def fit_request(request: dict, turns: dict[str, list[int]], live_start: int | None = None) -> bool:
    """Fit the round's private message list, keeping live tool calls and results paired.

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
    live_start = len(messages) if live_start is None else live_start

    def shorten(i: int, payload: dict) -> None:
        nonlocal excess
        short = {**messages[i], 'content': json.dumps(payload, ensure_ascii=False)}
        size = _message_cost(short)
        if size < sizes[i]:
            excess -= sizes[i] - size
            messages[i], sizes[i] = short, size

    if turns:
        messages[0] = {**messages[0], 'content': messages[0]['content'] + HISTORY_NOTE}
        excess += _message_cost(messages[0]) - sizes[0]
    cards = {}
    for indices in turns.values():
        for i in indices:
            message = messages[i]
            if message['role'] != 'tool':
                continue
            payload = _tool_payload(message)
            if _is_proposal(payload):
                # If the whole turn goes, retain the card state without an orphan tool result.
                cards[i] = {k: payload[k] for k in ('proposal_id', 'status', 'standing_approval',
                                                     'requires_confirmation') if k in payload}
                continue
            if isinstance(payload, dict) and 'error' in payload:
                continue  # A failed or expired read is not a shortened success.
            shorten(i, _short_result(payload))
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
            break
    if excess > 0:
        eligible = []
        for i in range(live_start, len(messages)):
            if messages[i]['role'] != 'tool':
                continue
            payload = _tool_payload(messages[i])
            if _is_proposal(payload) or isinstance(payload, dict) and 'error' in payload:
                continue
            eligible.append(i)
            short = _short_result(payload)
            if isinstance(payload, dict):
                # Preserve search coverage and account availability along with page cursors.
                short.update({key: payload[key] for key in ('account_ids', 'account_statuses',
                             'mail_scope_empty', 'inbox_has_other_mails', 'missing_insight_count') if key in payload})
            if len(short) == 1:
                short['omitted'] = True
            shorten(i, short)
            if excess <= 0:
                break
        # When even mail references do not fit, omit whole payloads oldest first.
        # A cursor past omitted mail would skip unseen results, so omit it as well.
        for i in eligible:
            if excess <= 0:
                break
            shorten(i, {'shortened': True, 'omitted': True})
    if excess <= 0 and removed:
        request['messages'] = [m for i, m in enumerate(messages) if i not in removed]
    return excess <= 0
