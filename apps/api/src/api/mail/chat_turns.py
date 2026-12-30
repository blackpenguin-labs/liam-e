"""Typed turns belong to the API process. Only their subscriptions belong to requests."""

import asyncio
import logging
from collections.abc import AsyncGenerator, Iterator
from contextlib import aclosing, contextmanager

from fastapi import HTTPException

from api.errors import refuse
from api.mail.chat_events import ChatEvent, DoneEvent, ErrorEvent

logger = logging.getLogger(__name__)
TURN_SECONDS = 15 * 60
MAX_BUFFERED_EVENTS = 512
_running: dict[str, "Turn"] = {}
_tasks: set[asyncio.Task] = set()


@contextmanager
def reserve(conversation_id: str | None, *, stream: bool = True) -> Iterator["Turn"]:
    """Exclude competing requests during preflight too. Hand the slot to the task on start."""
    turn = Turn(stream=stream)
    if conversation_id is not None:
        turn.bind(conversation_id)
    try:
        yield turn
    finally:
        if turn.task is None and conversation_id is not None:
            del _running[conversation_id]


def running_message(conversation_id: str) -> str | None:
    turn = _running.get(conversation_id)
    return turn.user_message_id if turn else None


class Turn:
    def __init__(self, *, stream: bool) -> None:
        self._stream = stream
        self.task: asyncio.Task | None = None
        self.conversation_id: str | None = None
        self.user_message_id: str | None = None
        self.answer: DoneEvent | None = None
        self._queue: asyncio.Queue[ChatEvent | Exception | None] | None = asyncio.Queue()

    def bind(self, conversation_id: str) -> None:
        """Reserve without yielding, including newly created conversations before their first write."""
        if self.conversation_id is None:
            if conversation_id in _running:
                raise refuse(409, "turn_running", "In dieser Unterhaltung läuft noch eine Antwort. Warte, bis sie fertig ist.")
            _running[conversation_id] = self
            self.conversation_id = conversation_id

    def start(self, events: AsyncGenerator[ChatEvent]) -> AsyncGenerator[ChatEvent]:
        queue = self._queue
        assert queue is not None and self.task is None
        self.task = asyncio.create_task(self._run(events))
        _tasks.add(self.task)
        deadline = asyncio.get_running_loop().call_later(TURN_SECONDS, _cancel, self.task)

        def release(task: asyncio.Task) -> None:
            deadline.cancel()
            _tasks.discard(task)
            if self.conversation_id is not None:
                del _running[self.conversation_id]
            if self._queue is not None:
                self._queue.put_nowait(None)

        self.task.add_done_callback(release)
        return self._subscribe(queue)

    async def _run(self, events: AsyncGenerator[ChatEvent]) -> None:
        try:
            async with aclosing(events):
                async for event in events:
                    if event.event == "start":
                        self.bind(event.conversation_id)
                        self.user_message_id = event.user_message_id
                    if self._stream or event.event in ("start", "done", "error"):
                        self._publish(event)
        except asyncio.CancelledError:
            self._publish(self.answer or ErrorEvent(code="aborted"))
        except (HTTPException, LookupError) as error:
            self._publish(error)
        except Exception as error:
            logger.warning("Chat turn failed: %s", type(error).__name__)
            self._publish(ErrorEvent(code="internal"))

    def _publish(self, event: ChatEvent | Exception) -> None:
        if self._queue is None:
            return
        # A stalled reader must neither block a tool nor retain an unbounded answer.
        # End its stream so it can switch to stored history.
        if self._stream and self._queue.qsize() >= MAX_BUFFERED_EVENTS:
            self._queue.put_nowait(None)
            self._queue = None
        else:
            self._queue.put_nowait(event)

    async def _subscribe(self, queue: asyncio.Queue[ChatEvent | Exception | None]) -> AsyncGenerator[ChatEvent]:
        try:
            while (event := await queue.get()) is not None:
                if isinstance(event, Exception):
                    raise event
                yield event
        finally:
            self._queue = None


def _cancel(task: asyncio.Task) -> None:
    if not task.cancelling():
        task.cancel()


async def stop(conversation_id: str, user_message_id: str) -> bool:
    turn = _running.get(conversation_id)
    if not turn or turn.task is None or turn.user_message_id != user_message_id:
        return False
    _cancel(turn.task)
    await asyncio.shield(turn.task)
    return bool(turn.answer and turn.answer.stopped)


async def shutdown() -> None:
    tasks = list(_tasks)
    for task in tasks:
        _cancel(task)
    await asyncio.gather(*tasks, return_exceptions=True)
