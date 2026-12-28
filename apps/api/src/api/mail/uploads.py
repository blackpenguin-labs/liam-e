"""Bounded browser uploads shared by send cards and owner-written replies."""

import asyncio

from fastapi import Request
from starlette.datastructures import UploadFile
from starlette.formparsers import MultiPartException, MultiPartParser
from starlette.requests import ClientDisconnect

from api.errors import refuse
from api.mail import attachments

_UPLOAD_OVERHEAD = 64 * 1024
_UPLOAD_TIMEOUT = 30


async def read_uploads(request: Request, *, field_count: int = 0, field_bytes: int = 0) -> tuple[dict[str, str], list[tuple[str, str, bytes]]]:
    max_bytes, max_count, max_total = attachments.limits()
    if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "multipart/form-data":
        raise refuse(422, "attachment_invalid", "Erwarte eine Datei.")
    try:
        async with asyncio.timeout(_UPLOAD_TIMEOUT):
            form = await MultiPartParser(
                request.headers, _bounded_body(request, max_total + _UPLOAD_OVERHEAD + field_bytes),
                max_files=32, max_fields=field_count, max_part_size=max(256, field_bytes),
            ).parse()
    except TimeoutError:
        raise refuse(413, "attachment_too_large", "Die Datei ist zu groß.") from None
    except (MultiPartException, ClientDisconnect, ValueError):
        raise refuse(422, "attachment_invalid", "Die Datei ließ sich nicht lesen.") from None
    try:
        fields = {}
        files = []
        for key, value in form.multi_items():
            if key == "files" and isinstance(value, UploadFile):
                files.append(value)
            elif field_count and isinstance(value, str) and key not in fields:
                fields[key] = value
            else:
                raise refuse(422, "attachment_invalid", "Die Datei ließ sich nicht lesen.")
        if not field_count and not files:
            raise refuse(422, "attachment_invalid", "Erwarte eine Datei.")
        if len(files) > max_count:
            raise refuse(422, "attachment_limit", "Zu viele Dateien.")
        # Read and validate every file before the transaction, so a refusal stores nothing.
        pending = []
        total = 0
        for upload in files:
            if not upload.size:
                raise refuse(422, "attachment_invalid", "Die Datei ist leer.")
            total += upload.size
            if upload.size > max_bytes or total > max_total:
                raise refuse(413, "attachment_too_large", "Die Datei ist zu groß.")
            content = await upload.read()
            if len(content) > max_bytes:
                raise refuse(413, "attachment_too_large", "Die Datei ist zu groß.")
            if not content:
                raise refuse(422, "attachment_invalid", "Die Datei ist leer.")
            name = attachments.sanitize_name(upload.filename)
            pending.append((name, attachments.guess_content_type(name, upload.content_type), content))
        return fields, pending
    finally:
        await form.close()


async def _bounded_body(request: Request, limit: int):
    received = 0
    async for chunk in request.stream():
        received += len(chunk)
        if received > limit:
            raise refuse(413, "attachment_too_large", "Die Datei ist zu groß.")
        yield chunk
