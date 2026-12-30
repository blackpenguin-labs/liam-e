"""Typed turns belong to the API process. Only their subscriptions belong to requests."""

import asyncio
import logging
from collections import OrderedDict
from collections.abc import AsyncGenerator, Iterator
from contextlib import aclosing, contextmanager
from typing import Literal
from uuid import UUID

from db.accessors import chat_message
from fastapi import HTTPException

from api.errors import refuse
from api.mail.chat_events import ChatEvent, DoneEvent, ErrorEvent, StartEvent

logger = logging.getLogger(__name__)
TURN_SECONDS = 15 * 60
MAX_BUFFERED_EVENTS = 512
_running: dict[str, "Turn"] = {}
_tasks: set[asyncio.Task] = set()
_requests: dict[UUID, "Turn"] = {}
# A short turn can finish before the browser notices a lost start. Retain only its
# first event, never the task, request text, deltas or cards.
_recent: OrderedDict[UUID, StartEvent | ErrorEvent | None] = OrderedDict()


def _remember(request_id: UUID, first: StartEvent | ErrorEvent | None) -> None:
    _recent[request_id] = first
    if len(_recent) > 256:
        _recent.popitem(last=False)


def recover(request_id: UUID, *, stop_requested: bool) -> StartEvent | ErrorEvent | Literal["pending", "unknown"]:
    turn = _requests.get(request_id)
    if turn is None:
        if stop_requested and request_id not in _recent:
            # Stop can overtake the original POST. Refuse that late submission.
            _remember(request_id, None)
        return _recent.get(request_id) or "unknown"
    if stop_requested:
        turn.stop_requested = True
        if turn.user_message_id and turn.task:
            _cancel(turn.task)
    return turn.first or "pending"


@contextmanager
def reserve(conversation_id: str | None, *, stream: bool = True, request_id: UUID | None = None) -> Iterator["Turn"]:
    """Exclude competing requests during preflight too. Hand the slot to the task on start."""
    if request_id is not None and (request_id in _requests or request_id in _recent):
        raise refuse(409, "turn_unknown", "Prüfe die Unterhaltung, bevor du die Anfrage erneut sendest.")
    turn = Turn(stream=stream, request_id=request_id)
    if conversation_id is not None:
        turn.bind(conversation_id)
    if request_id is not None:
        _requests[request_id] = turn
    try:
        yield turn
    finally:
        if turn.task is None:
            turn.release()


def running_message(conversation_id: str) -> str | None:
    turn = _running.get(conversation_id)
    return turn.user_message_id if turn else None


class Turn:
    def __init__(self, *, stream: bool, request_id: UUID | None = None) -> None:
        self._stream = stream
        self.request_id = request_id
        self.first: StartEvent | ErrorEvent | None = None
        self.stop_requested = False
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

    def release(self) -> None:
        if self.conversation_id is not None:
            del _running[self.conversation_id]
        if self.request_id is not None:
            del _requests[self.request_id]
            _remember(self.request_id, self.first)

    def start(self, events: AsyncGenerator[ChatEvent]) -> AsyncGenerator[ChatEvent]:
        queue = self._queue
        assert queue is not None and self.task is None
        self.task = asyncio.create_task(self._run(events))
        _tasks.add(self.task)
        deadline = asyncio.get_running_loop().call_later(TURN_SECONDS, _cancel, self.task)

        def release(task: asyncio.Task) -> None:
            deadline.cancel()
            _tasks.discard(task)
            self.release()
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
                    if event.event == "error":
                        await self._fail(event)
                    elif self._stream or event.event in ("start", "done"):
                        self._publish(event)
                    if event.event == "start" and self.stop_requested:
                        # Closing at the first yield saves a stopped answer before any tools run.
                        raise asyncio.CancelledError
        except asyncio.CancelledError:
            if self.answer:
                self._publish(self.answer)
            else:
                await self._fail(ErrorEvent(code="aborted"))
        except (HTTPException, LookupError) as error:
            if self.user_message_id:
                await self._fail(ErrorEvent(code="internal"))
            else:
                self._publish(error)
        except Exception as error:
            logger.warning("Chat turn failed: %s", type(error).__name__)
            await self._fail(ErrorEvent(code="internal"))

    async def _fail(self, event: ErrorEvent) -> None:
        # Keep the slot until history can explain the failure, even if Stop races the write.
        self.answer = None
        if self.user_message_id:
            write = asyncio.create_task(chat_message.record_turn_error(self.user_message_id, event.code))
            try:
                try:
                    await asyncio.shield(write)
                except asyncio.CancelledError:
                    await write
            except Exception as error:
                logger.warning("Chat error storage failed: %s", type(error).__name__)
        self._publish(event)

    def _publish(self, event: ChatEvent | Exception) -> None:
        if self.first is None and isinstance(event, (StartEvent, ErrorEvent)):
            self.first = event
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
