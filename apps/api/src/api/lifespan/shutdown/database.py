from db import dispose_engine
from fastapi import FastAPI

from api.mail import chat_turns


async def shutdown(_app: FastAPI) -> None:
    await chat_turns.shutdown()
    await dispose_engine()
