"""Start the durable mail worker and the lane that runs routines."""

import asyncio
import logging
from datetime import timedelta

from db.accessors import chat_message
from db.models._common import utcnow
from env.mail import env as mail_env
from env.mail_backfill_days import env as backfill_env
from fastapi import FastAPI

from api.calendar.sync import register_worker
from api.mail.backfill import backfill_loop
from api.mail.jobs import worker_loop
from api.routines.worker import routine_loop

logger = logging.getLogger(__name__)


async def _recovery_loop(stop: asyncio.Event) -> None:
    """End cards whose confirming process is gone: no sign of life for the stale window."""
    while not stop.is_set():
        try:
            await chat_message.end_interrupted_proposals(
                alive_before=utcnow() - timedelta(seconds=chat_message.STALE_AFTER_SECONDS))
        except Exception as error:  # a failed recovery must never keep the app running badly
            logger.warning("proposal_recovery_failed %s", type(error).__name__)
        try:
            await asyncio.wait_for(stop.wait(), timeout=60)
        except TimeoutError:
            pass


async def startup(app: FastAPI) -> None:
    register_worker()
    recovery_stop = asyncio.Event()
    app.state.proposal_recovery = (recovery_stop, asyncio.create_task(_recovery_loop(recovery_stop)))
    if mail_env.mail_worker_enabled:
        stop = asyncio.Event()
        app.state.mail_worker = (stop, asyncio.create_task(worker_loop(stop)))
        if backfill_env.mail_backfill_days and mail_env.mail_sync_interval_minutes > 0:
            history_stop = asyncio.Event()
            app.state.backfill_worker = (history_stop, asyncio.create_task(backfill_loop(history_stop)))
        # Its own task, so a routine run that waits for the model never holds up a mail job.
        routine_stop = asyncio.Event()
        app.state.routine_worker = (routine_stop, asyncio.create_task(routine_loop(routine_stop)))
