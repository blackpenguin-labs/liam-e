"""Start the mail, summary and routine workers."""

import asyncio

from env.mail import env as mail_env
from env.mail_backfill_days import env as backfill_env
from fastapi import FastAPI

from api.calendar.sync import register_worker
from api.mail.backfill import backfill_loop
from api.mail.jobs import summary_loop, worker_loop
from api.routines.worker import routine_loop


async def startup(app: FastAPI) -> None:
    register_worker()
    if mail_env.mail_worker_enabled:
        stop = asyncio.Event()
        app.state.mail_worker = (stop, asyncio.create_task(worker_loop(stop)))
        summary_stop = asyncio.Event()
        app.state.summary_worker = (summary_stop, asyncio.create_task(summary_loop(summary_stop)))
        if backfill_env.mail_backfill_days and mail_env.mail_sync_interval_minutes > 0:
            history_stop = asyncio.Event()
            app.state.backfill_worker = (history_stop, asyncio.create_task(backfill_loop(history_stop)))
        # Its own task, so a routine run that waits for the model never holds up a mail job.
        routine_stop = asyncio.Event()
        app.state.routine_worker = (routine_stop, asyncio.create_task(routine_loop(routine_stop)))
