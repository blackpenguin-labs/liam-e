"""Start the durable mail worker and the lane that runs routines."""

import asyncio

from env.mail import env as mail_env
from fastapi import FastAPI

from api.calendar.sync import register_worker
from api.mail.jobs import worker_loop
from api.routines.worker import routine_loop


async def startup(app: FastAPI) -> None:
    register_worker()
    if mail_env.mail_worker_enabled:
        stop = asyncio.Event()
        app.state.mail_worker = (stop, asyncio.create_task(worker_loop(stop)))
        # Its own task, so a routine run that waits for the model never holds up a mail job.
        routine_stop = asyncio.Event()
        app.state.routine_worker = (routine_stop, asyncio.create_task(routine_loop(routine_stop)))
