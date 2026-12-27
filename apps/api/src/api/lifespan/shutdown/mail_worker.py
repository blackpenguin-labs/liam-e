"""Stop the mail worker and the routine lane before disposing of the database."""

import asyncio

from db.accessors import chat_message
from fastapi import FastAPI


async def shutdown(app: FastAPI) -> None:
    workers = [worker for name in ("mail_worker", "routine_worker", "backfill_worker", "proposal_recovery") if (worker := getattr(app.state, name, None)) is not None]
    for stop, _ in workers:
        stop.set()
    for _, task in workers:
        try:
            await asyncio.wait_for(task, timeout=10)
        except TimeoutError:
            pass
    await chat_message.release_process_lock()
