"""A queued, recording stand-in for the Mistral SDK."""

from types import SimpleNamespace


class Unfinished(list):
    """A stream whose last choice carries no finish reason (the SDK iterator just ends)."""


class FakeMistral:
    def __init__(self, responses=(), streams=(), models=(), strict_order=False):
        self.strict_order = strict_order
        self.responses = list(responses)
        self.streams = list(streams)
        self.model_lists = list(models)
        self.requests = []
        self.chat = self
        self.models = self

    async def complete_async(self, **kwargs):
        self.requests.append(kwargs)
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        if isinstance(response, str):
            return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=response, tool_calls=None), finish_reason='stop')])
        return response

    async def stream_async(self, **kwargs):
        if self.strict_order:
            messages = kwargs['messages']
            assert messages[-1]['role'] in ('user', 'tool') or (messages[-1]['role'] == 'assistant' and messages[-1].get('prefix') is True)
            seen_non_system = False
            for index, message in enumerate(messages):
                role = message['role']
                if role == 'system': assert not seen_non_system
                else: seen_non_system = True
                if index:
                    previous = messages[index - 1]['role']
                    if previous == 'tool': assert role in ('tool', 'assistant')
                    if previous == 'assistant': assert role in ('user', 'tool')
        self.requests.append(kwargs)
        chunks = self.streams.pop(0)
        if isinstance(chunks, Exception):
            raise chunks
        return FakeStream(chunks, finished=not isinstance(chunks, Unfinished))

    async def list_async(self, **kwargs):
        self.requests.append(kwargs)
        result = self.model_lists.pop(0)
        if isinstance(result, Exception):
            raise result
        return result


class FakeStream:
    """Like the SDK stream, a finished one ends with a choice that carries its finish reason: a final
    empty chunk is added unless a chunk already set one (``Unfinished`` adds none)."""

    def __init__(self, chunks, finished=True):
        self.chunks = iter(chunks)
        self.finished = finished
        self.reason_seen = False

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        await self.aclose()

    def __aiter__(self):
        return self

    async def __anext__(self):
        try:
            chunk = next(self.chunks)
        except StopIteration:
            if self.finished and not self.reason_seen:
                self.reason_seen = True
                return SimpleNamespace(data=SimpleNamespace(choices=[SimpleNamespace(
                    delta=SimpleNamespace(content=None, tool_calls=None), finish_reason='stop')]))
            raise StopAsyncIteration from None
        if isinstance(chunk, Exception):
            raise chunk
        if isinstance(chunk, str):
            chunk = SimpleNamespace(data=SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content=chunk, tool_calls=None))]))
        choices = getattr(getattr(chunk, 'data', None), 'choices', None) or [None]
        if getattr(choices[0], 'finish_reason', None) is not None:
            self.reason_seen = True
        return chunk

    async def aclose(self):
        pass

    async def close(self):
        await self.aclose()
