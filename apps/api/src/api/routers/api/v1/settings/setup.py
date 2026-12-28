"""Browser-only setup from the existing mail index."""

import logging
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy.exc import SQLAlchemyError

from api.errors import quiet_validation_route
from api.llm.base import ChatCompletionTruncated, ChatProviderResponseError
from api.locales import DEFAULT_LOCALE, Locale
from api.mail import setup, setup_suggestions, setup_topics
from api.mail.chat_client import status_code
from api.preferences import sent_mail

router = APIRouter(route_class=quiet_validation_route("mail_setup_invalid", "Prüfe die Angaben zur Auswertung."))
_NO_STORE = {"Cache-Control": "no-store"}

logger = logging.getLogger(__name__)


class SentMailAnalysis(BaseModel):
    model_config = ConfigDict(extra="forbid")
    recipient: str = Field(min_length=1, max_length=300)


class SetupTopicsIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    recipient: str = Field(min_length=1, max_length=300)
    locale: Locale = DEFAULT_LOCALE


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


def _log_preference_failure(error: Exception) -> None:
    """The kind of failure only. ``ChatProviderResponseError`` texts are fixed; every other message
    can quote a mail and stays out of the log."""
    kind = type(error).__name__
    if isinstance(error, ChatProviderResponseError):
        kind = f"{kind}: {error}"
    elif (status := status_code(error)) is not None:
        kind = f"{kind} status={status}"
    logger.warning("Setup preference analysis failed: %s", kind)


@router.post("/topics", operation_id="mail_setup_topics")
async def mail_setup_topics(body: SetupTopicsIn, response: Response) -> setup_topics.SetupTopics:
    """Suggest app folders and labels from metadata for the confirmed model recipient."""
    response.headers.update(_NO_STORE)
    try:
        return await setup_topics.analyse(body.recipient, locale=body.locale)
    except setup.ScopeChanged:
        raise HTTPException(409, detail="mail_setup_scope_changed", headers=_NO_STORE) from None
    except sent_mail.RecipientChanged:
        raise HTTPException(409, detail="preference_recipient_changed", headers=_NO_STORE) from None
    except sent_mail.RecipientUnknown:
        raise HTTPException(409, detail="preference_recipient_unknown", headers=_NO_STORE) from None
    except Exception as error:
        # Model, validation and database errors can contain mail metadata or model output.
        logger.warning("Setup topic analysis failed: %s", type(error).__name__)
        code = 504 if isinstance(error, TimeoutError) else 503
        raise HTTPException(code, detail="mail_setup_topics_unavailable", headers=_NO_STORE) from None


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
    except Exception as error:
        # Model, validation and database errors can carry the excerpts. Never expose their details.
        _log_preference_failure(error)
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
    except Exception as error:
        # Exception messages and tracebacks can carry model output or mailbox metadata.
        kind = type(error).__name__
        if (status := status_code(error)) is not None:
            kind = f"{kind} status={status}"
        logger.warning("Setup skills and routines analysis failed: %s", kind)
        if isinstance(error, ChatCompletionTruncated):
            raise HTTPException(503, detail={"code": "mail_setup_suggestions_truncated"}, headers=_NO_STORE) from None
        if isinstance(error, TimeoutError):
            raise HTTPException(504, detail="mail_setup_suggestions_timeout", headers=_NO_STORE) from None
        raise HTTPException(503, detail="mail_setup_suggestions_unavailable", headers=_NO_STORE) from None
