"""Browser-only setup from the existing mail index."""

from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy.exc import SQLAlchemyError

from api.errors import quiet_validation_route
from api.locales import Locale
from api.mail import setup, setup_suggestions
from api.preferences import sent_mail

router = APIRouter(route_class=quiet_validation_route("mail_setup_invalid", "Prüfe die Angaben zur Auswertung."))
_NO_STORE = {"Cache-Control": "no-store"}


class SentMailAnalysis(BaseModel):
    model_config = ConfigDict(extra="forbid")
    recipient: str = Field(min_length=1, max_length=300)


class SetupSuggestionsIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    recipient: str = Field(min_length=1, max_length=300)
    timezone: str = Field(default="UTC", min_length=1, max_length=64)
    locale: Locale | None = None

    @field_validator("timezone")
    @classmethod
    def valid_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError, TypeError, OSError):
            raise ValueError("invalid timezone") from None
        return value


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


@router.post("/skills-routines", operation_id="mail_setup_skills_routines")
async def mail_setup_skills_routines(
    body: SetupSuggestionsIn, response: Response,
) -> setup_suggestions.SetupSuggestions:
    """Propose custom skills and read-only routines from a bounded summary of indexed mail."""
    response.headers.update(_NO_STORE)
    try:
        return await setup_suggestions.analyse(body.recipient, timezone=body.timezone, locale=body.locale)
    except setup.ScopeChanged:
        raise HTTPException(409, detail="mail_setup_scope_changed", headers=_NO_STORE) from None
    except sent_mail.RecipientChanged:
        raise HTTPException(409, detail="preference_recipient_changed", headers=_NO_STORE) from None
    except sent_mail.RecipientUnknown:
        raise HTTPException(409, detail="preference_recipient_unknown", headers=_NO_STORE) from None
    except TimeoutError:
        raise HTTPException(504, detail="mail_setup_suggestions_timeout", headers=_NO_STORE) from None
    except Exception:
        # Model, validation and database errors can carry mailbox metadata. Never expose their details.
        raise HTTPException(503, detail="mail_setup_suggestions_unavailable", headers=_NO_STORE) from None
