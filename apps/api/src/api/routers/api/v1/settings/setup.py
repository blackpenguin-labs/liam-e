"""Browser-only setup from the existing mail index."""

from fastapi import APIRouter, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.exc import SQLAlchemyError

from api.errors import quiet_validation_route
from api.mail import setup
from api.preferences import sent_mail

router = APIRouter(route_class=quiet_validation_route("mail_setup_invalid", "Prüfe die Angaben zur Auswertung."))
_NO_STORE = {"Cache-Control": "no-store"}


class SentMailAnalysis(BaseModel):
    model_config = ConfigDict(extra="forbid")
    recipient: str = Field(min_length=1, max_length=300)


@router.get("", operation_id="mail_setup_get")
async def mail_setup(response: Response, analyse: bool = False) -> setup.MailSetup:
    """List chat-granted accounts and optionally analyse their indexed mail."""
    response.headers.update(_NO_STORE)
    try:
        return await setup.overview(analyse=analyse)
    except setup.ScopeChanged:
        raise HTTPException(409, detail="mail_setup_scope_changed", headers=_NO_STORE) from None
    except SQLAlchemyError:
        raise HTTPException(503, detail="mail_setup_unavailable", headers=_NO_STORE) from None


@router.post("/preferences", operation_id="mail_setup_preferences")
async def mail_setup_preferences(body: SentMailAnalysis, response: Response) -> sent_mail.SentMailPreferences:
    """Analyse excerpts of indexed sent mail for the model recipient confirmed by the browser."""
    response.headers.update(_NO_STORE)
    try:
        return await sent_mail.analyse(body.recipient)
    except setup.ScopeChanged:
        raise HTTPException(409, detail="mail_setup_scope_changed", headers=_NO_STORE) from None
    except sent_mail.RecipientChanged:
        raise HTTPException(409, detail="preference_recipient_changed", headers=_NO_STORE) from None
    except sent_mail.RecipientUnknown:
        raise HTTPException(409, detail="preference_recipient_unknown", headers=_NO_STORE) from None
    except TimeoutError:
        raise HTTPException(504, detail="mail_setup_preferences_timeout", headers=_NO_STORE) from None
    except Exception:
        # Model, validation and database errors can carry the excerpts. Never expose their details.
        raise HTTPException(503, detail="mail_setup_preferences_unavailable", headers=_NO_STORE) from None
