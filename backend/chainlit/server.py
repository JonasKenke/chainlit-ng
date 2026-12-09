import asyncio
import glob as glob
import json
import mimetypes
import os
import re
import shutil
import webbrowser
from contextlib import asynccontextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, Optional

import socketio
from fastapi import (
    APIRouter,
    Depends,
    FastAPI,
    HTTPException,
    Request,
    Response,
)
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from starlette.datastructures import URL, Headers
from starlette.middleware.cors import CORSMiddleware
from starlette.types import Receive, Scope, Send
from watchfiles import awatch

from chainlit import (
    otel,
    routes_approvals,
    routes_auth,
    routes_files,
    routes_mcp,
    routes_misc,
    routes_prompts,
    routes_skills,
    routes_threads,
)
from chainlit.approval import (
    clear_persisted_thread_deleted as clear_persisted_thread_deleted,
    live_interaction_ids as live_interaction_ids,
    managed_thread_ids_for as managed_thread_ids_for,
    persist_thread_deleted as persist_thread_deleted,
    shared_managed_thread_ids as shared_managed_thread_ids,
    supersede_thread_approvals as supersede_thread_approvals,
    thread_metadata_lock as thread_metadata_lock,
)
from chainlit.auth import (
    create_jwt as create_jwt,
    get_configuration as get_configuration,
    get_current_user,
    is_oauth_enabled,
    require_login,
    resolve_current_user_optional as resolve_current_user_optional,
)
from chainlit.auth.cookie import (
    clear_auth_cookie as clear_auth_cookie,
    get_token_from_cookies as get_token_from_cookies,
    set_auth_cookie as set_auth_cookie,
)
from chainlit.config import (
    APP_ROOT,
    BACKEND_ROOT,
    DEFAULT_HOST,
    FILES_DIRECTORY,
    PACKAGE_ROOT,
    config,
    load_module,
    public_dir,
    reload_config,
)
from chainlit.context import RequestContextMiddleware
from chainlit.data import get_data_layer
from chainlit.data.acl import (
    _require_owner_or_404 as _require_owner_or_404,
    authorize_thread_read as authorize_thread_read,
    is_thread_author as is_thread_author,
)
from chainlit.logger import logger
from chainlit.mcp_protocol import describe_mcp_server as describe_mcp_server
from chainlit.oauth_providers import get_oauth_provider as get_oauth_provider
from chainlit.origin_guard import (
    _cors_allow_credentials,
    _csrf_guard,
    _require_same_origin as _require_same_origin,
    _socket_origin_allowed,
)
from chainlit.route_helpers import (
    _APPROVAL_STATUS_BY_DECISION as _APPROVAL_STATUS_BY_DECISION,
    _SCHEDULED_TASK_METHODS as _SCHEDULED_TASK_METHODS,
    _BodyTooLarge,
    _bounded_receive,
    _clear_login_rate_limit as _clear_login_rate_limit,
    _dl_prompt as _dl_prompt,
    _enforce_login_rate_limit as _enforce_login_rate_limit,
    _get_user_id as _get_user_id,
    _get_ws_session as _get_ws_session,
    _login_attempt_key as _login_attempt_key,
    _mutation_locks as _mutation_locks,
    _require_authenticated_sharing as _require_authenticated_sharing,
    _same_principal as _same_principal,
    _supports_delete_all_threads as _supports_delete_all_threads,
    _supports_prompt_versioning as _supports_prompt_versioning,
    _supports_scheduled_tasks,
    _thread_grants_active as _thread_grants_active,
)
from chainlit.routes_approvals import call_action as call_action
from chainlit.routes_auth import (
    _LOGIN_MAX_ATTEMPTS as _LOGIN_MAX_ATTEMPTS,
    _LOGIN_WINDOW_SECONDS as _LOGIN_WINDOW_SECONDS,
    _MAX_MCP_SESSIONS as _MAX_MCP_SESSIONS,
    MCP_CONNECT_FAILED_DETAIL as MCP_CONNECT_FAILED_DETAIL,
    MCP_NOT_CONNECTED_DETAIL as MCP_NOT_CONNECTED_DETAIL,
    MCP_OAUTH_CALLBACK_PATH as MCP_OAUTH_CALLBACK_PATH,
    MCP_OAUTH_CHAINLIT_URL_DETAIL as MCP_OAUTH_CHAINLIT_URL_DETAIL,
    MCP_OAUTH_HEADERS_DETAIL as MCP_OAUTH_HEADERS_DETAIL,
    MCP_OAUTH_NO_ORIGINS_DETAIL as MCP_OAUTH_NO_ORIGINS_DETAIL,
    MCP_OAUTH_RATE_DETAIL as MCP_OAUTH_RATE_DETAIL,
    MCP_OAUTH_SSE_UNSUPPORTED_DETAIL as MCP_OAUTH_SSE_UNSUPPORTED_DETAIL,
    MCP_OAUTH_URL_DETAIL as MCP_OAUTH_URL_DETAIL,
    MCP_OAUTH_WELL_KNOWN_DETAIL as MCP_OAUTH_WELL_KNOWN_DETAIL,
    MCP_PROMPT_ARGUMENTS_DETAIL as MCP_PROMPT_ARGUMENTS_DETAIL,
    MCP_PROMPT_NOT_FOUND_DETAIL as MCP_PROMPT_NOT_FOUND_DETAIL,
    MCP_PROMPTS_UNSUPPORTED_DETAIL as MCP_PROMPTS_UNSUPPORTED_DETAIL,
    MCP_RESOURCE_FAILED_DETAIL as MCP_RESOURCE_FAILED_DETAIL,
    MCP_RESOURCE_TOO_LARGE_DETAIL as MCP_RESOURCE_TOO_LARGE_DETAIL,
    MCP_USER_SERVERS_DISABLED_DETAIL as MCP_USER_SERVERS_DISABLED_DETAIL,
    _authenticate_user as _authenticate_user,
    _azure_hf_authority as _azure_hf_authority,
    _azure_hf_issuer_allowed as _azure_hf_issuer_allowed,
    _azure_hf_jwks_client as _azure_hf_jwks_client,
    _azure_hf_jwks_url as _azure_hf_jwks_url,
    _azure_hf_pinned_issuer as _azure_hf_pinned_issuer,
    _azure_hf_tenant as _azure_hf_tenant,
    _get_auth_response as _get_auth_response,
    _get_oauth_redirect_error as _get_oauth_redirect_error,
    _get_response_dict as _get_response_dict,
    _verify_azure_hf_id_token as _verify_azure_hf_id_token,
    get_user_facing_url as get_user_facing_url,
    logout as logout,
)
from chainlit.routes_files import upload_file as upload_file
from chainlit.routes_mcp import (
    _mcp_capacity_reached as _mcp_capacity_reached,
    get_mcp_oauth_callback_url as get_mcp_oauth_callback_url,
)
from chainlit.routes_misc import (
    _validate_scheduled_payload as _validate_scheduled_payload,
)
from chainlit.routes_skills import (
    _skill_review_hash as _skill_review_hash,
    skills_router as skills_router,
)
from chainlit.routes_threads import (
    _sanitize_custom_element as _sanitize_custom_element,
    delete_thread as delete_thread,
)
from chainlit.scheduled_task import validate_prompt as validate_prompt
from chainlit.scheduler import ScheduledTaskWorker
from chainlit.session import WebsocketSession as WebsocketSession
from chainlit.skill import (
    MAX_SKILLS as MAX_SKILLS,
    load_skills,
)
from chainlit.state_store import (
    close_state_store,
    get_state_store as get_state_store,
)
from chainlit.static_files import (
    _resolve_selected_static_file as _resolve_selected_static_file,
    _resolve_static_file,
)
from chainlit.thread_metadata import public_thread as public_thread
from chainlit.uploads import (
    _UPLOAD_STREAM_THRESHOLD as _UPLOAD_STREAM_THRESHOLD,
    get_max_upload_files as get_max_upload_files,
    get_max_upload_size_bytes as get_max_upload_size_bytes,
    validate_file_mime_type as validate_file_mime_type,
    validate_file_size as validate_file_size,
)

from ._utils import is_path_inside

if TYPE_CHECKING:
    pass

mimetypes.add_type("application/javascript", ".js")
mimetypes.add_type("application/javascript", ".mjs")
mimetypes.add_type("text/css", ".css")


def _cleanup_files_directory() -> None:
    """Remove only the legacy default upload directory on shutdown.

    A configured directory may contain operator data, so it is preserved
    exactly like a directory outside APP_ROOT.
    """
    feature = config.features.spontaneous_file_upload
    if feature is not None and feature.directory is not None:
        return
    default_directory = (Path(APP_ROOT) / ".files").resolve()
    if FILES_DIRECTORY.resolve() != default_directory:
        return
    if FILES_DIRECTORY.is_dir():
        shutil.rmtree(FILES_DIRECTORY)


def _warn_if_oauth_is_misconfigured() -> None:
    """Surface the silent fail-open when no login method is actually available.

    ``require_login`` is false when an OAuth callback is registered but no
    provider credential is configured, which turns every private route into an
    anonymous one. Keep the legacy behavior (an operator may be configuring the
    app incrementally) but make the state visible at startup.
    """
    if (
        config.code.oauth_callback is not None
        and not is_oauth_enabled()
        and config.code.password_auth_callback is None
        and config.code.header_auth_callback is None
        and not os.environ.get("CHAINLIT_CUSTOM_AUTH")
    ):
        logger.warning(
            "An OAuth callback is registered but no OAuth provider is configured. "
            "Login is disabled and private routes are anonymous; configure a "
            "provider (for example OAUTH_GITHUB_CLIENT_ID/SECRET) or remove the "
            "callback."
        )


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Context manager to handle app start and shutdown."""
    load_skills()
    otel.init()
    _warn_if_oauth_is_misconfigured()

    if config.code.on_app_startup:
        await config.code.on_app_startup()

    host = config.run.host
    port = config.run.port
    root_path = os.getenv("CHAINLIT_ROOT_PATH", "")
    scheme = "https" if config.run.ssl_cert else "http"

    if host == DEFAULT_HOST:
        url = f"{scheme}://localhost:{port}{root_path}"
    else:
        url = f"{scheme}://{host}:{port}{root_path}"

    logger.info(f"Your app is available at {url}")

    if not config.run.headless:
        # Add a delay before opening the browser
        await asyncio.sleep(1)
        webbrowser.open(url)

    watch_task = None
    stop_event = asyncio.Event()

    if config.run.watch:

        async def watch_files_for_changes():
            extensions = [".py"]
            files = ["chainlit.md", "config.toml"]
            async for changes in awatch(config.root, stop_event=stop_event):
                for change_type, file_path in changes:
                    file_name = os.path.basename(file_path)
                    file_ext = os.path.splitext(file_name)[1]

                    if file_ext.lower() in extensions or file_name.lower() in files:
                        logger.info(
                            f"File {change_type.name}: {file_name}. Reloading app..."
                        )

                        try:
                            reload_config()
                        except Exception as e:
                            logger.error(f"Error reloading config: {e}")
                            break

                        # Reload the module if the module name is specified in the config
                        if config.run.module_name:
                            try:
                                load_module(config.run.module_name, force_refresh=True)
                            except Exception as e:
                                logger.error(f"Error reloading module: {e}")

                        await asyncio.sleep(1)
                        await sio.emit("reload", {})

                        break

        watch_task = asyncio.create_task(watch_files_for_changes())

    discord_task = None

    if discord_bot_token := os.environ.get("DISCORD_BOT_TOKEN"):
        from chainlit.discord.app import client

        discord_task = asyncio.create_task(client.start(discord_bot_token))

    slack_task = None
    scheduler: Optional[ScheduledTaskWorker] = None
    scheduler_task = None
    if (
        config.features.prompt_scheduling
        and require_login()
        and config.code.on_message
        and (data_layer := get_data_layer())
        and _supports_scheduled_tasks(data_layer)
    ):
        scheduler = ScheduledTaskWorker(data_layer)
        scheduler_task = asyncio.create_task(scheduler.run())

    # Slack Socket Handler if env variable SLACK_WEBSOCKET_TOKEN is set
    if os.environ.get("SLACK_BOT_TOKEN") and os.environ.get("SLACK_WEBSOCKET_TOKEN"):
        from chainlit.slack.app import start_socket_mode

        slack_task = asyncio.create_task(start_socket_mode())

    try:
        yield
    finally:
        try:
            if config.code.on_app_shutdown:
                await config.code.on_app_shutdown()

            if watch_task:
                stop_event.set()
                watch_task.cancel()
                await watch_task

            if discord_task:
                discord_task.cancel()
                await discord_task

            if slack_task:
                slack_task.cancel()
                await slack_task

            if scheduler:
                await scheduler.shutdown()
                if scheduler_task:
                    scheduler_task.cancel()
                    await scheduler_task

            if data_layer := get_data_layer():
                await data_layer.close()

            try:
                await asyncio.wait_for(close_state_store(), timeout=2)
            except asyncio.TimeoutError:
                logger.warning("Timed out while closing the state store")
        except asyncio.exceptions.CancelledError:
            pass

        _cleanup_files_directory()

        try:
            otel.shutdown()
        finally:
            # Force exit the process to avoid potential AnyIO threads still running
            os._exit(0)


def get_build_dir(local_target: str, packaged_target: str) -> str:
    """
    Get the build directory based on the UI build strategy.

    Args:
        local_target (str): The local target directory.
        packaged_target (str): The packaged target directory.

    Returns:
        str: The build directory
    """

    local_build_dir = os.path.join(PACKAGE_ROOT, local_target, "dist")
    packaged_build_dir = os.path.join(BACKEND_ROOT, packaged_target, "dist")

    if config.ui.custom_build and os.path.exists(
        os.path.join(APP_ROOT, config.ui.custom_build)
    ):
        return os.path.join(APP_ROOT, config.ui.custom_build)
    elif os.path.exists(local_build_dir):
        return local_build_dir
    elif os.path.exists(packaged_build_dir):
        return packaged_build_dir
    else:
        raise FileNotFoundError(f"{local_target} built UI dir not found")


build_dir = get_build_dir("frontend", "frontend")


def _thread_grants_layer():
    import chainlit.routes_threads as routes_threads_mod

    return routes_threads_mod._default_thread_grants_layer()


copilot_build_dir = get_build_dir(os.path.join("libs", "copilot"), "copilot")

app = FastAPI(lifespan=lifespan)


@app.exception_handler(RequestValidationError)
async def request_validation_exception_handler(
    request: Request, exc: RequestValidationError
) -> Response:
    # Rejected input is not echoed back: it can hold lone surrogates that
    # JSONResponse cannot encode. ensure_ascii keeps the body valid even when a
    # field name (loc) carries one.
    errors = [
        {key: value for key, value in error.items() if key not in ("input", "ctx")}
        for error in exc.errors()
    ]
    return Response(
        content=json.dumps({"detail": errors}, ensure_ascii=True),
        status_code=422,
        media_type="application/json",
    )


_cors_credentials = _cors_allow_credentials()
if _cors_credentials and "*" in config.project.allow_origins:
    logger.warning(
        "CORS: allow_credentials=true with a wildcard allow_origins list reflects "
        "every Origin. Configure allow_origins explicitly."
    )

# Engine.IO silently drops frames above this limit. The composer enforces the
# same limit (isMessageTooLarge in frontend/src/lib/utils.ts) so an oversized
# message is reported instead of being rendered and lost.
sio = socketio.AsyncServer(
    cors_allowed_origins=_socket_origin_allowed,
    async_mode="asgi",
    max_http_buffer_size=1_000_000,
)

asgi_app = socketio.ASGIApp(socketio_server=sio, socketio_path="")

# config.run.root_path is only set when started with --root-path. Not on submounts.
SOCKET_IO_PATH = f"{config.run.root_path}/ws/socket.io"
app.mount(SOCKET_IO_PATH, asgi_app)

app.add_middleware(
    CORSMiddleware,
    allow_origins=config.project.allow_origins,
    allow_credentials=_cors_credentials,
    allow_methods=["*"],
    allow_headers=["*"],
)


_DEFAULT_MAX_REQUEST_BODY_BYTES = 2 * 1024 * 1024


def _max_request_body_bytes() -> int:
    raw = os.environ.get(
        "CHAINLIT_MAX_REQUEST_BODY_BYTES", str(_DEFAULT_MAX_REQUEST_BODY_BYTES)
    )
    try:
        return max(1, int(raw))
    except ValueError:
        return _DEFAULT_MAX_REQUEST_BODY_BYTES


class RequestBodyLimitMiddleware:
    """Bound request bodies before FastAPI buffers or decodes them."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        headers = Headers(scope=scope)
        media_type = headers.get("content-type", "").split(";", 1)[0].strip().lower()
        is_upload = (
            scope.get("method") == "POST"
            and str(scope.get("path") or "").rstrip("/").endswith("/project/file")
            and media_type == "multipart/form-data"
        )
        if is_upload:
            # The upload handler authenticates first and applies the configured
            # per-file limit plus multipart overhead to this route only.
            await self.app(scope, receive, send)
            return

        max_bytes = _max_request_body_bytes()
        content_length = headers.get("content-length")
        if content_length:
            try:
                declared = int(content_length)
            except ValueError:
                declared = 0
            if declared > max_bytes:
                await JSONResponse(
                    {"detail": "Request body too large"}, status_code=413
                )(scope, receive, send)
                return

        response_started = False

        async def limited_send(message: Dict[str, Any]) -> None:
            nonlocal response_started
            if message["type"] == "http.response.start":
                response_started = True
            await send(message)

        try:
            await self.app(scope, _bounded_receive(receive, max_bytes), limited_send)
        except _BodyTooLarge:
            if response_started:
                raise
            await JSONResponse({"detail": "Request body too large"}, status_code=413)(
                scope, receive, send
            )


app.add_middleware(RequestBodyLimitMiddleware)


class SafariWebSocketsCompatibleGZipMiddleware(GZipMiddleware):
    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            return await self.app(scope, receive, send)

        # Prevent gzip compression for HTTP requests to socket.io path due to a bug in Safari
        if URL(scope=scope).path.startswith(SOCKET_IO_PATH):
            await self.app(scope, receive, send)
        else:
            await super().__call__(scope, receive, send)


app.add_middleware(SafariWebSocketsCompatibleGZipMiddleware)
app.add_middleware(RequestContextMiddleware)

# config.run.root_path is only set when started with --root-path. Not on submounts.

# Authentication is enforced on the router, not only on handlers that declare
# ``UserParam``: a new private route cannot be exposed by forgetting the
# dependency. Public routes live on ``public_router`` (login, static assets, the
# SPA shell); share reads stay on ``router`` and are anonymous only when login
# is not required.
router = APIRouter(
    prefix=config.run.root_path,
    dependencies=[Depends(_csrf_guard), Depends(get_current_user)],
)
public_router = APIRouter(
    prefix=config.run.root_path,
    dependencies=[Depends(_csrf_guard)],
)


@public_router.get("/public/{filename:path}")
async def serve_public_file(
    filename: str,
):
    """Serve a file from public dir."""

    file_path = _resolve_static_file(Path(public_dir), filename)
    if file_path.is_file():
        return FileResponse(file_path)
    raise HTTPException(status_code=404, detail="File not found")


@public_router.get("/assets/{filename:path}")
async def serve_asset_file(
    filename: str,
):
    """Serve a file from assets dir."""

    file_path = _resolve_static_file(Path(os.path.join(build_dir, "assets")), filename)
    if file_path.is_file():
        return FileResponse(file_path)
    raise HTTPException(status_code=404, detail="File not found")


@public_router.get("/copilot/{filename:path}")
async def serve_copilot_file(
    filename: str,
):
    """Serve a file from assets dir."""

    file_path = _resolve_static_file(Path(copilot_build_dir), filename)
    if file_path.is_file():
        return FileResponse(file_path)
    raise HTTPException(status_code=404, detail="File not found")


# -------------------------------------------------------------------------------
#                               SLACK HTTP HANDLER
# -------------------------------------------------------------------------------


def _validate_slack_timestamp(timestamp: Optional[str]) -> None:
    """Reject malformed Slack timestamps before Bolt's verifier raises 500."""
    if timestamp is None:
        return
    try:
        int(timestamp)
    except (TypeError, ValueError):
        raise HTTPException(status_code=401, detail="Unauthorized") from None


if (
    os.environ.get("SLACK_BOT_TOKEN")
    and os.environ.get("SLACK_SIGNING_SECRET")
    and not os.environ.get("SLACK_WEBSOCKET_TOKEN")
):
    from chainlit.slack.app import slack_app_handler

    @public_router.post("/slack/events")
    async def slack_endpoint(req: Request):
        _validate_slack_timestamp(req.headers.get("X-Slack-Request-Timestamp"))
        return await slack_app_handler.handle(req)


# -------------------------------------------------------------------------------
#                               TEAMS HANDLER
# -------------------------------------------------------------------------------


async def _process_teams_activity(request: Request, adapter=None, bot=None):
    """Validate and dispatch one Teams activity without leaking 500s.

    Bot Framework authentication failures are 401s, malformed activities are
    400s. Keeping this helper independent of the conditional route makes the
    failure mapping testable without a Teams tenant.
    """
    from botbuilder.schema import Activity

    auth_header = request.headers.get("Authorization", "")
    if not auth_header:
        raise HTTPException(status_code=401, detail="Unauthorized")

    if adapter is None or bot is None:
        from chainlit.teams.app import adapter as teams_adapter, bot as teams_bot

        adapter, bot = teams_adapter, teams_bot

    try:
        body = await request.json()
        activity = Activity().deserialize(body)
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid activity") from None

    expected_tenant = os.environ.get("TEAMS_APP_TENANT_ID")
    if expected_tenant:
        conversation = getattr(activity, "conversation", None)
        tenant_id = getattr(conversation, "tenant_id", None)
        if str(tenant_id or "") != expected_tenant:
            raise HTTPException(status_code=403, detail="Unexpected tenant")

    try:
        return await adapter.process_activity(activity, auth_header, bot.on_turn)
    except PermissionError:
        raise HTTPException(status_code=401, detail="Unauthorized") from None
    except Exception:
        logger.warning("Teams activity rejected", exc_info=True)
        raise HTTPException(status_code=400, detail="Invalid activity") from None


if os.environ.get("TEAMS_APP_ID") and os.environ.get("TEAMS_APP_PASSWORD"):

    @public_router.post("/teams/events")
    async def teams_endpoint(req: Request):
        return await _process_teams_activity(req)


# -------------------------------------------------------------------------------
#                               HTTP HANDLERS
# -------------------------------------------------------------------------------


def replace_between_tags(
    text: str, start_tag: str, end_tag: str, replacement: str
) -> str:
    """Replace text between two tags in a string."""

    pattern = start_tag + ".*?" + end_tag
    return re.sub(pattern, start_tag + replacement + end_tag, text, flags=re.DOTALL)


def prefix_asset_url(url: Optional[str], root_path: str) -> Optional[str]:
    """Prefix a root-relative asset URL with the app root path."""
    if not url or not root_path or not url.startswith("/") or url.startswith("//"):
        return url
    return f"{root_path.rstrip('/')}{url}"


def get_html_template(root_path):
    """
    Get HTML template for the index view.
    """
    root_path = root_path.rstrip("/")  # Avoid duplicated / when joining with root path.

    custom_theme = None
    custom_theme_file_path = Path(public_dir) / "theme.json"
    if (
        is_path_inside(custom_theme_file_path, Path(public_dir))
        and custom_theme_file_path.is_file()
    ):
        custom_theme = json.loads(custom_theme_file_path.read_text(encoding="utf-8"))

    PLACEHOLDER = "<!-- TAG INJECTION PLACEHOLDER -->"
    JS_PLACEHOLDER = "<!-- JS INJECTION PLACEHOLDER -->"
    CSS_PLACEHOLDER = "<!-- CSS INJECTION PLACEHOLDER -->"

    default_url = (
        config.ui.custom_meta_url or "https://github.com/JonasKenke/chainlit-ng"
    )
    default_meta_image_url = (
        "https://chainlit-cloud.s3.eu-west-3.amazonaws.com/logo/chainlit_banner.png"
    )
    meta_image_url = prefix_asset_url(
        config.ui.custom_meta_image_url or default_meta_image_url, root_path
    )
    favicon_path = prefix_asset_url("/favicon", root_path)

    tags = f"""<title>{config.ui.name}</title>
    <link rel="icon" href="{favicon_path}" />
    <meta name="description" content="{config.ui.description}">
    <meta property="og:type" content="website">
    <meta property="og:title" content="{config.ui.name}">
    <meta property="og:description" content="{config.ui.description}">
    <meta property="og:image" content="{meta_image_url}">
    <meta property="og:url" content="{default_url}">
    <meta property="og:root_path" content="{root_path}">"""

    js = f"""<script>
{f"window.theme = {json.dumps(custom_theme.get('variables'))};" if custom_theme and custom_theme.get("variables") else "undefined"}
{f"window.transports = {json.dumps(config.project.transports)};" if config.project.transports else "undefined"}
</script>"""

    css = None
    if config.ui.custom_css:
        css_url = prefix_asset_url(config.ui.custom_css, root_path)
        css = f"""<link rel="stylesheet" type="text/css" href="{css_url}" {config.ui.custom_css_attributes}>"""

    if config.ui.custom_js:
        js_url = prefix_asset_url(config.ui.custom_js, root_path)
        js += f"""<script src="{js_url}" {config.ui.custom_js_attributes}></script>"""

    font = None
    if custom_theme and "custom_fonts" in custom_theme:
        font = "\n".join(
            f"""<link rel="stylesheet" href="{prefix_asset_url(f, root_path)}">"""
            for f in custom_theme["custom_fonts"]
        )

    index_html_file_path = os.path.join(build_dir, "index.html")

    with open(index_html_file_path, encoding="utf-8") as f:
        content = f.read()
        content = content.replace('href="/', f'href="{root_path}/')
        content = content.replace('src="/', f'src="{root_path}/')
        content = content.replace(PLACEHOLDER, tags)
        if js:
            content = content.replace(JS_PLACEHOLDER, js)
        if css:
            content = content.replace(CSS_PLACEHOLDER, css)
        if font is not None:
            content = replace_between_tags(
                content, "<!-- FONT START -->", "<!-- FONT END -->", font
            )
        return content


routes_auth.register(public_router, router)
routes_prompts.register(router)
routes_threads.register(router)
routes_files.register(router)
routes_approvals.register(router)
routes_misc.register(public_router, router)
routes_mcp.register(router)


@public_router.get("/{full_path:path}")
async def serve(request: Request):
    """Serve the UI files."""
    root_path = os.getenv("CHAINLIT_PARENT_ROOT_PATH", "") + os.getenv(
        "CHAINLIT_ROOT_PATH", ""
    )
    html_template = get_html_template(root_path)
    response = HTMLResponse(content=html_template, status_code=200)

    return response


# Register skills routes only when the flag is on: the flag is startup-time so a
# disabled app has no route, no data-layer call and no schema change.
def _register_skills_routes(target: FastAPI) -> bool:
    """Mount the skills router when the flag is on; return whether it mounted."""
    if not config.features.skills:
        return False
    return routes_skills.mount(target)


_SKILLS_ROUTES_MOUNTED = _register_skills_routes(app)

app.include_router(router)
# The SPA catch-all lives on the public router, so it must be included last.
app.include_router(public_router)

import chainlit.socket  # noqa
