"""Stop the mail worker and the routine lane before disposing of the database."""

import asyncio

from fastapi import FastAPI

from api.mail import chat_turns


async def shutdown(app: FastAPI) -> None:
    workers = [worker for name in ("mail_worker", "routine_worker", "backfill_worker") if (worker := getattr(app.state, name, None)) is not None]
    for stop, _ in workers:
        stop.set()
    # Start saving partial answers before waiting for slow worker shutdowns.
    await chat_turns.shutdown()
    for _, task in workers:
        try:
            await asyncio.wait_for(task, timeout=10)
        except TimeoutError:
            pass
