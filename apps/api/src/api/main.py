from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

from api.mcp.access_log import install as install_access_log_filter
from api.mcp.exposure import SelfhostAuthenticationMiddleware
from api.mcp.oauth import mount_oauth
from api.mcp.transport import MCP_MOUNT_PATH, mount_mcp_transport
from api.owner_access import selfhosted
from api.websocket_log import install as install_websocket_log_filter
from env.api import env as http_env
from env.logging import env as logging_env
from env.mistral import env as mistral_env
from env.telemetry import env as telemetry_env
from env.telemetry import export_enabled as telemetry_export_enabled
from env.telemetry import is_mistral_endpoint
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from mistralai_capabilities.fastapi.hooks import FastAPIHooks
from mistralai_capabilities.fastapi.openapi import operation_id
from mistralai_capabilities.fastapi.routing import create_api_router
from starlette.middleware.gzip import DEFAULT_EXCLUDED_CONTENT_TYPES
from starlette.types import Receive, Scope, Send
from utils.logging import configure_logging
from utils.telemetry import configure_telemetry, shutdown_telemetry


class AppCORS(CORSMiddleware):
    """The native self-hosted transport owns every method, including preflight OPTIONS."""

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if selfhosted() and scope.get("path") == MCP_MOUNT_PATH and scope.get("method") == "OPTIONS":
            await self.app(scope, receive, send)
            return
        await super().__call__(scope, receive, send)


def create_app(*, hooks: FastAPIHooks | None = None) -> FastAPI:
    configure_logging(log_level=logging_env.log_level, log_format=logging_env.log_format)
    install_access_log_filter()
    install_websocket_log_filter()
    if telemetry_export_enabled():
        endpoint = telemetry_env.telemetry_endpoint
        # Only Mistral's own endpoint may receive the Mistral key; a collector of your own never
        # does and needs no credential. Mistral's endpoint without a key stays inert, as before.
        mistral_endpoint = is_mistral_endpoint(endpoint)
        if not mistral_endpoint or mistral_env.mistral_api_key:
            configure_telemetry(
                endpoint=endpoint,
                api_key=mistral_env.mistral_api_key if mistral_endpoint else None,
                service_name=telemetry_env.telemetry_service_name,
                export_timeout_seconds=telemetry_env.telemetry_export_timeout_seconds,
            )

    manager = hooks if hooks is not None else FastAPIHooks.discover()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncGenerator[None]:
        try:
            await manager.startup(app)
            async with mcp_server.session_manager.run():
                yield
        finally:
            # Hooks first, so their shutdown logs still export; telemetry last, even if one raises.
            try:
                await manager.shutdown(app)
            finally:
                shutdown_telemetry()

    # FastAPI 0.142+ logs every unhandled exception, stack trace included, to the global OTel logger
    # provider. That provider exports to TELEMETRY_ENDPOINT, which takes evaluation results only, so
    # keep the API's own error logs out of it.
    # Studio HTTP connectors import this spec and name each MCP tool after its operationId.
    app = FastAPI(lifespan=lifespan, telemetry={"logs": False}, generate_unique_id_function=operation_id)
    app.state.fastapi_hooks = manager
    manager.configure(app)
    app.include_router(create_api_router("api.routers"))
    mcp_server = mount_mcp_transport(app)
    mount_oauth(app)
    app.add_middleware(SelfhostAuthenticationMiddleware)
    app.add_middleware(
        AppCORS,
        allow_origins=[http_env.cors_origin],
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=["*"],
    )
    # Outermost, so every answer passes it. Event streams are excluded by default; the live speech
    # audio is a byte stream too and must not be held back by a compressor.
    app.add_middleware(
        GZipMiddleware,
        minimum_size=1024,
        compresslevel=6,
        exclude_content_types=(*DEFAULT_EXCLUDED_CONTENT_TYPES, "application/octet-stream"),
    )
    return app


app = create_app()
