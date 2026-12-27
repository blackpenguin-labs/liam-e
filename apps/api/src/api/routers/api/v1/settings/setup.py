"""Browser-only setup from the existing mail index."""

from fastapi import APIRouter, HTTPException, Response
from sqlalchemy.exc import SQLAlchemyError

from api.mail import setup

router = APIRouter()


@router.get("", operation_id="mail_setup_get")
async def mail_setup(response: Response, analyse: bool = False) -> setup.MailSetup:
    """List chat-granted accounts and optionally analyse their indexed mail."""
    headers = {"Cache-Control": "no-store"}
    response.headers.update(headers)
    try:
        return await setup.overview(analyse=analyse)
    except setup.ScopeChanged:
        raise HTTPException(409, detail="mail_setup_scope_changed", headers=headers) from None
    except SQLAlchemyError:
        raise HTTPException(503, detail="mail_setup_unavailable", headers=headers) from None
