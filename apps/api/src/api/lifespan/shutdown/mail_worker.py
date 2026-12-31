"""Stop all workers before disposing of the database."""

import asyncio
import logging

from fastapi import FastAPI

from api.mail import chat_turns

_logger = logging.getLogger(__name__)
_STOP_TIMEOUT = 10


async def shutdown(app: FastAPI) -> None:
    names = ("mail_worker", "summary_worker", "routine_worker", "backfill_worker")
    workers = [worker for name in names if (worker := getattr(app.state, name, None)) is not None]
    for stop, _ in workers:
        stop.set()
    # Start saving partial answers before waiting for slow worker shutdowns.
    await chat_turns.shutdown()
    results = await asyncio.gather(
        *(asyncio.wait_for(task, timeout=_STOP_TIMEOUT) for _, task in workers), return_exceptions=True,
    )
    for result in results:
        if isinstance(result, BaseException):
            _logger.warning("Worker stopped with %s", type(result).__name__)
