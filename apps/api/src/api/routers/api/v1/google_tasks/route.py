"""Owner settings, OAuth callback and read-only Google Tasks snapshots."""

from typing import Annotated

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.exc import SQLAlchemyError
from starlette.responses import RedirectResponse

from api.errors import quiet_validation_route, refuse
from api.mcp.access_log import install
from api.owner_access import owner_binding
from api.tasks import google_connection as connection
from api.tasks import google_provider as google

install()
_CALLBACK_OPERATION = "google_tasks_callback"
_QuietRoute = quiet_validation_route("google_tasks_invalid", "The Google Tasks request is invalid.")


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
            except connection.StaleConnection:
                raise refuse(409, "google_tasks_stale", "Reload the current Google Tasks connection.") from None
            except google.ReconnectRequired:
                raise refuse(409, "google_tasks_reconnect", "Reconnect to Google Tasks.") from None
            except (google.ProviderUnavailable, SQLAlchemyError, OSError):
                raise refuse(503, "google_tasks_unavailable", "Google Tasks is unavailable. Try again shortly.") from None
            result.headers["Cache-Control"] = "no-store"
            return result

        return guarded


router = APIRouter(route_class=PrivateRoute)
ListId = Annotated[str, Field(min_length=1, max_length=1024)]


class Revision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    revision: int = Field(ge=1)


class Selection(Revision):
    binding_id: Annotated[str, Field(min_length=1, max_length=36)]


class Lists(Selection):
    import_list_ids: list[ListId] = Field(max_length=2000)
    export_list_id: ListId | None


class AuthorizeOut(BaseModel):
    url: str


@router.get("", operation_id="google_tasks_get")
async def get() -> connection.ConnectionOut:
    return await connection.get()


@router.get("/snapshot", operation_id="google_tasks_snapshot")
async def snapshot() -> connection.SnapshotOut:
    return await connection.get_snapshot()


@router.post("/authorize", operation_id="google_tasks_authorize")
async def authorize(body: Revision, response: Response) -> AuthorizeOut:
    owner = owner_binding()
    if owner is None or not connection.configured():
        raise refuse(409, "google_tasks_unconfigured", "Set up the Google Tasks OAuth connection first.")
    url, pending = await connection.start(owner.origin, body.revision)
    response.set_cookie(connection.COOKIE, pending, max_age=connection.OAUTH_TTL,
                        path=connection.CALLBACK, secure=True, httponly=True, samesite="lax")
    return AuthorizeOut(url=url)


def _callback_result(outcome: str) -> RedirectResponse:
    response = RedirectResponse(f"/settings/tasks?google={outcome}", status_code=303,
                                headers={"Referrer-Policy": "no-referrer"})
    response.delete_cookie(connection.COOKIE, path=connection.CALLBACK, secure=True, httponly=True, samesite="lax")
    return response


@router.get("/callback", operation_id=_CALLBACK_OPERATION, response_class=RedirectResponse)
async def callback(request: Request) -> RedirectResponse:
    owner = owner_binding()
    pending = request.cookies.get(connection.COOKIE, "")
    code = request.query_params.get("code", "")
    state = request.query_params.get("state", "")
    outcome = "failed"
    if owner and pending and len(pending) <= 2048 and 0 < len(code) <= 2048 and 0 < len(state) <= 100:
        try:
            await connection.finish(owner.origin, code=code, state=state, pending=pending)
        except connection.WrongAccount:
            outcome = "wrong_account"
        except (connection.StaleConnection, google.ProviderUnavailable, ValueError, SQLAlchemyError):
            pass
        else:
            outcome = "connected"
    return _callback_result(outcome)


@router.get("/lists", operation_id="google_tasks_lists")
async def lists() -> list[google.ListOut]:
    return await connection.available_lists()


@router.patch("", operation_id="google_tasks_select")
async def select(body: Lists) -> connection.ConnectionOut:
    return await connection.select_lists(body.binding_id, body.revision, body.import_list_ids, body.export_list_id)


@router.post("/refresh", operation_id="google_tasks_refresh")
async def refresh(body: Selection) -> connection.SnapshotOut:
    return await connection.refresh_snapshot(body.binding_id, body.revision)


@router.delete("", operation_id="google_tasks_disconnect")
async def disconnect(body: Selection) -> connection.ConnectionOut:
    return await connection.disconnect(body.binding_id, body.revision)
