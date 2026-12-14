"""Own Google sign-in for calendars when self-hosted (#259); Studio uses its connector instead."""

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.exc import SQLAlchemyError
from starlette.responses import RedirectResponse

from api.calendar import google_oauth as account
from api.calendar.google import GoogleError
from api.errors import quiet_validation_route, refuse
from api.mcp.access_log import install
from api.owner_access import owner_binding

install()
_CALLBACK_OPERATION = "calendar_google_account_callback"
_QuietRoute = quiet_validation_route("google_calendar_invalid", "The Google Calendar request is invalid.")


class PrivateRoute(_QuietRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def guarded(request):
            try:
                result = await handler(request)
            except HTTPException as error:
                code = error.detail.get("code") if isinstance(error.detail, dict) else error.detail
                if (
                    self.operation_id != _CALLBACK_OPERATION
                    or error.status_code != 503
                    or code != "caller_identity_unavailable"
                ):
                    raise
                result = _callback_result("failed")
            except account.StaleConnection:
                raise refuse(409, "google_calendar_stale", "Reload the current Google Calendar sign-in.") from None
            except (SQLAlchemyError, OSError):
                raise refuse(503, "google_calendar_unavailable", "Google Calendar is unavailable. Try again shortly.") from None
            result.headers["Cache-Control"] = "no-store"
            return result

        return guarded


router = APIRouter(route_class=PrivateRoute)


class Revision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    revision: int = Field(ge=1)


class AuthorizeOut(BaseModel):
    url: str


def _require_available() -> None:
    if not account.available():
        raise refuse(409, "google_calendar_unconfigured", "Set up the Google OAuth client first.")


@router.get("", operation_id="calendar_google_account_get")
async def get() -> account.GoogleCalendarAccountOut:
    return await account.status()


@router.post("/authorize", operation_id="calendar_google_account_authorize")
async def authorize(body: Revision, response: Response) -> AuthorizeOut:
    _require_available()
    owner = owner_binding()
    if owner is None:
        raise refuse(409, "google_calendar_unconfigured", "Set up the Google OAuth client first.")
    url, pending = await account.start(owner.origin, body.revision)
    response.set_cookie(account.COOKIE, pending, max_age=account.OAUTH_TTL,
                        path=account.CALLBACK, secure=True, httponly=True, samesite="lax")
    return AuthorizeOut(url=url)


def _callback_result(outcome: str) -> RedirectResponse:
    response = RedirectResponse(f"/settings/calendar?google={outcome}", status_code=303,
                                headers={"Referrer-Policy": "no-referrer"})
    response.delete_cookie(account.COOKIE, path=account.CALLBACK, secure=True, httponly=True, samesite="lax")
    return response


@router.get("/callback", operation_id=_CALLBACK_OPERATION, response_class=RedirectResponse)
async def callback(request: Request) -> RedirectResponse:
    owner = owner_binding()
    pending = request.cookies.get(account.COOKIE, "")
    code = request.query_params.get("code", "")
    state = request.query_params.get("state", "")
    outcome = "failed"
    if (account.available() and owner and pending and len(pending) <= 2048
            and 0 < len(code) <= 2048 and 0 < len(state) <= 100):
        try:
            await account.finish(owner.origin, code=code, state=state, pending=pending)
        except account.WrongAccount:
            outcome = "wrong_account"
        except (account.StaleConnection, GoogleError, ValueError, SQLAlchemyError):
            pass
        else:
            outcome = "connected"
    return _callback_result(outcome)


@router.delete("", operation_id="calendar_google_account_disconnect")
async def disconnect(body: Revision) -> account.GoogleCalendarAccountOut:
    # Studio's Google calendars run on its connector; removing the own sign-in there would stop
    # them all (#311).
    if not account.active():
        raise refuse(409, "google_calendar_unconfigured", "Set up the Google OAuth client first.")
    return await account.disconnect(body.revision)
