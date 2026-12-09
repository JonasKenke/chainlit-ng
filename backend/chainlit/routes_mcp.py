"""MCP client endpoints: OAuth callback, connect/disconnect, prompt/resource."""

import asyncio
import os
import urllib.parse
from contextlib import AsyncExitStack
from typing import Dict, Optional, cast

from fastapi import APIRouter, HTTPException, Request, status
from starlette.responses import HTMLResponse, JSONResponse

from chainlit.config import ChainlitConfig
from chainlit.logger import logger
from chainlit.mcp_protocol import (
    MCP_REQUEST_TIMEOUT_SECONDS,
    negotiate_protocol,
    read_resource,
    render_prompt,
)
from chainlit.route_helpers import (
    UserParam,
    _get_ws_session,
    _require_session_principal,
)
from chainlit.routes_auth import (
    _MAX_MCP_SESSIONS,
    MCP_CONNECT_FAILED_DETAIL,
    MCP_NOT_CONNECTED_DETAIL,
    MCP_OAUTH_CALLBACK_PAGE,
    MCP_OAUTH_CALLBACK_PATH,
    MCP_OAUTH_CHAINLIT_URL_DETAIL,
    MCP_OAUTH_DISABLED_DETAIL,
    MCP_OAUTH_HEADERS_DETAIL,
    MCP_OAUTH_NO_ORIGINS_DETAIL,
    MCP_OAUTH_RATE_DETAIL,
    MCP_OAUTH_SSE_UNSUPPORTED_DETAIL,
    MCP_OAUTH_URL_DETAIL,
    MCP_OAUTH_URL_REQUIRED_DETAIL,
    MCP_OAUTH_WELL_KNOWN_DETAIL,
    MCP_PROMPT_ARGUMENTS_DETAIL,
    MCP_PROMPT_FAILED_DETAIL,
    MCP_PROMPT_NOT_FOUND_DETAIL,
    MCP_PROMPT_TOO_LARGE_DETAIL,
    MCP_PROMPTS_UNSUPPORTED_DETAIL,
    MCP_RESOURCE_FAILED_DETAIL,
    MCP_RESOURCE_TOO_LARGE_DETAIL,
    MCP_USER_SERVERS_DISABLED_DETAIL,
    get_user_facing_url,
)
from chainlit.session import WebsocketSession
from chainlit.types import (
    ConnectMCPRequest,
    DisconnectMCPRequest,
    McpPromptRequest,
    McpResourceRequest,
)


def _websocket_session_cls():
    import chainlit.server as server_mod

    return server_mod.WebsocketSession


def _max_mcp_sessions() -> int:
    import chainlit.server as server_mod

    return getattr(server_mod, "_MAX_MCP_SESSIONS", _MAX_MCP_SESSIONS)


def describe_mcp_server(*args, **kwargs):
    import chainlit.server as server_mod

    return server_mod.describe_mcp_server(*args, **kwargs)


def _cfg():
    import chainlit.server as server_mod

    return server_mod.config


def _mcp_capacity_reached(session, name: str) -> bool:
    """Whether a new (non-replacement) MCP connection exceeds the cap."""
    if _max_mcp_sessions() <= 0:
        return False
    reservations = getattr(session, "mcp_reservations", None)
    if not isinstance(reservations, dict):
        reservations = {}
    if name in session.mcp_sessions or name in session.mcp_oauth_tasks:
        return False
    if name in reservations:
        return True
    occupied = (
        set(session.mcp_sessions) | set(session.mcp_oauth_tasks) | set(reservations)
    )
    return len(occupied) >= _max_mcp_sessions()


def get_mcp_oauth_callback_url(request: Request) -> str:
    """Return the absolute URL the authorization server redirects back to.

    Derived like the OAuth login callback: ``get_user_facing_url`` applies
    ``CHAINLIT_URL`` and ``CHAINLIT_ROOT_PATH`` keeps the app prefix in front of
    the route, so the two callbacks always share origin and prefix.
    """
    root_path = os.environ.get("CHAINLIT_ROOT_PATH", "")
    if root_path == "/":
        root_path = ""
    url = request.url.replace(
        path=f"{root_path}{MCP_OAUTH_CALLBACK_PATH}",
        query="",
        fragment="",
    )
    return get_user_facing_url(url)


async def _connect_mcp(
    request: Request,
    payload: ConnectMCPRequest,
    current_user: UserParam,
    session: WebsocketSession,
    config: ChainlitConfig,
):
    import asyncio
    import shlex

    import httpx2
    from mcp import ClientSession
    from mcp.client.sse import sse_client
    from mcp.client.stdio import (
        StdioServerParameters,
        get_default_environment,
        stdio_client,
    )
    from mcp.client.streamable_http import streamable_http_client

    from chainlit.config import SseMcpServer, StdioMcpServer, StreamableHttpMcpServer
    from chainlit.context import init_ws_context
    from chainlit.mcp import (
        _MCP_CONNECT_TIMEOUT_HTTP,
        _MCP_CONNECT_TIMEOUT_STDIO,
        HttpMcpConnection,
        McpConnection,
        McpDestinationError,
        McpHttpClientFactory,
        SseMcpConnection,
        StdioMcpConnection,
        _destination_in_allowlist,
        _destination_on_origin,
        make_mcp_http_client_factory,
        validate_mcp_headers,
        validate_mcp_url,
    )
    from chainlit.session import McpSession, stop_mcp_task

    init_ws_context(session)
    # Reject user-provided connections that try to claim a configured server's
    # name — must run BEFORE any eviction, otherwise a rejected attempt would
    # still have killed the legitimate session. Compared case-insensitively
    # and whitespace-stripped so a near-miss name can't impersonate a
    # configured server in the UI.
    if payload.url is not None and any(
        s.name.strip().casefold() == payload.name.strip().casefold()
        for s in _cfg().features.mcp.servers
    ):
        raise HTTPException(
            status_code=400,
            detail=(
                f"MCP server name {payload.name!r} is reserved by a configured server "
                "and cannot be used for a user-provided connection."
            ),
        )

    use_oauth = getattr(payload, "useOAuth", False)
    oauth_allowed_origins = None
    oauth_pending = None
    oauth_token_store = None
    oauth_server_key = None
    oauth_storage = None
    oauth_client_info = None
    oauth_url = None
    oauth_user_identifier = None

    if use_oauth:
        from chainlit.mcp_oauth import (
            MCP_OAUTH_FAILED_DETAIL,
            MCP_OAUTH_TIMEOUT_DETAIL,
            MCP_OAUTH_TOO_MANY_DETAIL,
            MarkedOAuthAuth,
            McpAuthorizationTimeout,
            McpOAuthError,
            McpTooManyFlows,
            OriginAllowlist,
            build_oauth_provider,
            canonical_server_key,
            get_pending_authorizations,
            get_rate_limiter,
            get_token_store,
            normalize_origin,
            oauth_request_guard,
        )

        if current_user is None:
            raise HTTPException(
                status_code=401,
                detail="Invalid authentication token",
            )

        if payload.url is None:
            raise HTTPException(
                status_code=400,
                detail=MCP_OAUTH_URL_REQUIRED_DETAIL,
            )

        if payload.clientType == "sse":
            raise HTTPException(
                status_code=400,
                detail=MCP_OAUTH_SSE_UNSUPPORTED_DETAIL,
            )
        oauth_url = payload.url

        origins = _cfg().features.mcp.oauth_authorization_origins
        if not origins:
            raise HTTPException(
                status_code=400,
                detail=MCP_OAUTH_NO_ORIGINS_DETAIL,
            )
        try:
            oauth_allowed_origins = OriginAllowlist(origins)
        except ValueError:
            logger.error(
                "features.mcp.oauth_authorization_origins is invalid; "
                "refusing MCP OAuth."
            )
            raise HTTPException(
                status_code=400,
                detail=MCP_OAUTH_NO_ORIGINS_DETAIL,
            )

        if not _cfg().features.mcp.user_oauth.enabled:
            raise HTTPException(
                status_code=400,
                detail=MCP_OAUTH_DISABLED_DETAIL,
            )

        chainlit_url = os.environ.get("CHAINLIT_URL")
        if not chainlit_url:
            raise HTTPException(
                status_code=400,
                detail=MCP_OAUTH_CHAINLIT_URL_DETAIL,
            )
        try:
            normalize_origin(chainlit_url)
        except ValueError:
            raise HTTPException(
                status_code=400,
                detail=MCP_OAUTH_CHAINLIT_URL_DETAIL,
            )

        if getattr(payload, "headers", None):
            raise HTTPException(
                status_code=400,
                detail=MCP_OAUTH_HEADERS_DETAIL,
            )

        try:
            normalize_origin(payload.url)
        except ValueError:
            raise HTTPException(
                status_code=400,
                detail=MCP_OAUTH_URL_DETAIL,
            )
        url_path = urllib.parse.urlsplit(payload.url).path
        decoded_path = urllib.parse.unquote(url_path)
        if (
            "/.well-known/" in url_path.lower()
            or "/.well-known/" in decoded_path.lower()
        ):
            raise HTTPException(
                status_code=400,
                detail=MCP_OAUTH_WELL_KNOWN_DETAIL,
            )

        # User-provided servers, including the OAuth flow, stay behind the
        # allowlist: the OAuth branch opens a transport to a client-supplied
        # URL before any named-server lookup, so leaving it ungated would
        # bypass the allowlist with "useOAuth": true. Runs after the OAuth
        # URL gates above so their fixed details keep precedence.
        if not _cfg().features.mcp.user_servers.enabled:
            raise HTTPException(
                status_code=400,
                detail=MCP_USER_SERVERS_DISABLED_DETAIL,
            )
        try:
            validate_mcp_url(oauth_url, _cfg().features.mcp.user_servers.allowed_urls)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        oauth_user_identifier = current_user.identifier
        oauth_pending = get_pending_authorizations()
        previous_pending = oauth_pending.get_for_session(session.id, payload.name)
        other_flows = oauth_pending.flow_count(oauth_user_identifier) - (
            1 if previous_pending else 0
        )
        user_oauth = _cfg().features.mcp.user_oauth

        if not get_rate_limiter().allow(
            oauth_user_identifier, user_oauth.max_starts_per_user_per_minute
        ):
            raise HTTPException(
                status_code=429,
                detail=MCP_OAUTH_RATE_DETAIL,
            )
        if other_flows >= user_oauth.max_pending_per_user:
            raise HTTPException(
                status_code=429,
                detail=MCP_OAUTH_TOO_MANY_DETAIL,
            )

        oauth_token_store = get_token_store()
        oauth_token_store.evict_for_new_flow(oauth_user_identifier)
        oauth_server_key = canonical_server_key(payload.url)
        oauth_storage = oauth_token_store.scoped(
            oauth_user_identifier, oauth_server_key
        )
        oauth_client_info = await oauth_storage.get_client_info()

    # Disconnect previous session for this name (reconnection) before a new
    # OAuth flow starts. The plain connect path evicts only after the new
    # session is known to work (swap_mcp_session below), so a failed reconnect
    # doesn't kill the session it was trying to replace.
    if use_oauth and payload.name in session.mcp_sessions:
        old_mcp = session.mcp_sessions.pop(payload.name)
        if on_mcp_disconnect := _cfg().code.on_mcp_disconnect:
            try:
                await on_mcp_disconnect(payload.name, old_mcp.client)
            except Exception:
                logger.debug(
                    "Error in on_mcp_disconnect callback for %s",
                    payload.name,
                    exc_info=True,
                )
        try:
            await old_mcp.close()
        except Exception:
            logger.debug(
                "Error closing old MCP session %s", payload.name, exc_info=True
            )

    # A new connect for this name supersedes any OAuth attempt still signing in,
    # whatever the new transport is.
    previous_oauth_task = session.mcp_oauth_tasks.pop(payload.name, None)
    if previous_oauth_task is not None:
        previous_oauth_task.cancel()
        try:
            await previous_oauth_task
        except BaseException:
            pass

    # ── OAuth: start the connect in the background, return the sign-in URL ──
    if use_oauth:
        assert oauth_allowed_origins is not None
        assert oauth_pending is not None
        assert oauth_token_store is not None
        assert oauth_server_key is not None
        assert oauth_storage is not None
        assert oauth_url is not None
        assert oauth_user_identifier is not None

        async def _emit_oauth_event(event: str, data: dict) -> None:
            try:
                await session.emit(event, data)  # type: ignore[misc]
            except BaseException:
                logger.debug(
                    "Error emitting %s for MCP OAuth connection %r",
                    event,
                    payload.name,
                    exc_info=True,
                )

        async def _on_oauth_redirect(authorization_url: str) -> None:
            await _emit_oauth_event(
                "mcp_authorization_required",
                {"name": payload.name, "url": authorization_url},
            )

        oauth_flow_failure: dict[str, McpOAuthError] = {}

        def _record_oauth_failure(exc: McpOAuthError) -> None:
            oauth_flow_failure["error"] = exc

        oauth_flow = build_oauth_provider(
            storage=oauth_storage,
            pending=oauth_pending,
            user_identifier=oauth_user_identifier,
            server_url=oauth_url,
            session_id=session.id,
            name=payload.name,
            redirect_uri=get_mcp_oauth_callback_url(request),
            on_redirect=_on_oauth_redirect,
            on_failure=_record_oauth_failure,
            max_pending=_cfg().features.mcp.user_oauth.max_pending_per_user,
        )
        # The SDK follows same-origin redirects itself, so the origin check
        # alone would let an allowlisted path redirect to a sibling path. The
        # guard also validates every transport request against the user-server
        # allowlist; this event is its fail-fast channel because the SDK
        # swallows request-hook exceptions.
        oauth_transport_blocked = asyncio.Event()
        oauth_transport_blocked_detail: list[str] = []
        oauth_task_holder: dict[str, asyncio.Task] = {}

        def _record_transport_blocked(detail: str) -> None:
            oauth_transport_blocked_detail.append(detail)
            oauth_transport_blocked.set()
            task = oauth_task_holder.get("task")
            if task is not None and not task.done():
                task.cancel()

        oauth_guard = oauth_request_guard(
            oauth_url,
            oauth_allowed_origins,
            _cfg().features.mcp.user_servers.allowed_urls,
            _record_transport_blocked,
        )
        oauth_connection = HttpMcpConnection(
            url=oauth_url, name=payload.name, headers=None
        )
        oauth_stop_event = asyncio.Event()
        oauth_connected = asyncio.Event()
        oauth_publish_lock = asyncio.Lock()
        oauth_result: dict[str, object] = {}

        def _oauth_failure_detail(exc: BaseException) -> str:
            # The SDK may wrap the flow's own exception, so walk the chain.
            pending: list[BaseException] = [exc]
            seen: set[int] = set()
            while pending:
                current = pending.pop()
                if id(current) in seen:
                    continue
                seen.add(id(current))
                if isinstance(current, McpTooManyFlows):
                    return MCP_OAUTH_TOO_MANY_DETAIL
                if isinstance(current, McpAuthorizationTimeout):
                    return MCP_OAUTH_TIMEOUT_DETAIL
                if current.__cause__ is not None:
                    pending.append(current.__cause__)
                if current.__context__ is not None:
                    pending.append(current.__context__)
                nested = getattr(current, "exceptions", None)
                if isinstance(nested, tuple):
                    pending.extend(nested)
            return MCP_OAUTH_FAILED_DETAIL

        async def _discard_oauth_client_info() -> None:
            current = await oauth_storage.get_client_info()
            if current is None:
                return
            if (
                oauth_client_info is not None
                and oauth_client_info.client_id != current.client_id
            ):
                return
            oauth_token_store.discard_client_info(
                oauth_user_identifier, oauth_server_key, current.client_id
            )

        async def _run_oauth_session() -> None:
            task = asyncio.current_task()
            assert task is not None
            connected = False
            detail = MCP_OAUTH_FAILED_DETAIL
            exit_stack = AsyncExitStack()
            try:
                try:
                    oauth_client_factory = make_mcp_http_client_factory(
                        on_blocked=lambda exc: _record_transport_blocked(str(exc)),
                        request_hooks=[oauth_guard],
                    )
                    http_client = await exit_stack.enter_async_context(
                        oauth_client_factory(
                            auth=MarkedOAuthAuth(oauth_flow.provider),
                            timeout=httpx2.Timeout(30, read=300),
                        )
                    )
                    transport = await exit_stack.enter_async_context(
                        streamable_http_client(url=oauth_url, http_client=http_client)
                    )

                    read, write = transport[:2]
                    mcp_client: ClientSession = await exit_stack.enter_async_context(
                        ClientSession(
                            read_stream=read,
                            write_stream=write,
                            sampling_callback=None,
                        )
                    )
                    await negotiate_protocol(mcp_client)

                    if _cfg().code.on_mcp_connect:
                        await _cfg().code.on_mcp_connect(oauth_connection, mcp_client)

                    mcp_data = {
                        "name": payload.name,
                        **await describe_mcp_server(mcp_client, payload.name),
                        "isUserProvided": True,
                        "clientType": payload.clientType,
                        "command": None,
                        "url": oauth_url,
                        "headers": None,
                    }
                    # Publishing the connection and cancelling the task from the
                    # endpoint must not interleave. The event is set inside the
                    # lock so a waiter that holds it never cancels a task whose
                    # session is already attached.
                    async with oauth_publish_lock:
                        mcp_session_obj = McpSession(
                            name=payload.name,
                            client=mcp_client,
                            task=task,
                            stop_event=oauth_stop_event,
                            oauth_server_key=oauth_server_key,
                        )
                        old_mcp = session.swap_mcp_session(
                            payload.name, mcp_session_obj
                        )
                        if session.mcp_oauth_tasks.get(payload.name) is task:
                            del session.mcp_oauth_tasks[payload.name]

                        connected = True
                        oauth_result["mcp"] = mcp_data
                        oauth_connected.set()

                    if old_mcp is not None:
                        # A plain connect may have published between our
                        # initialization and this swap. Close the displaced
                        # client instead of orphaning its transport/task.
                        if on_mcp_disconnect := _cfg().code.on_mcp_disconnect:
                            try:
                                await on_mcp_disconnect(payload.name, old_mcp.client)
                            except Exception:
                                logger.debug(
                                    "Error in on_mcp_disconnect callback for %s",
                                    payload.name,
                                    exc_info=True,
                                )
                        try:
                            await old_mcp.close()
                        except Exception:
                            logger.debug(
                                "Error closing displaced MCP session %s",
                                payload.name,
                                exc_info=True,
                            )

                    await _emit_oauth_event("mcp_connected", {"mcp": mcp_data})
                    await oauth_stop_event.wait()
                finally:
                    try:
                        await exit_stack.aclose()
                    except BaseException:
                        logger.debug(
                            "Error closing OAuth MCP exit stack for %r",
                            payload.name,
                            exc_info=True,
                        )
            except asyncio.CancelledError:
                # The SDK transport can turn an auth-flow error into a task
                # cancellation, dropping the exception. on_failure kept it.
                reported = oauth_flow_failure.get("error")
                detail = (
                    _oauth_failure_detail(reported)
                    if reported is not None
                    else MCP_OAUTH_FAILED_DETAIL
                )
                raise
            except BaseException as exc:
                detail = _oauth_failure_detail(exc)
                oauth_result["error"] = exc
                logger.warning(
                    "MCP OAuth connection %r failed (%s)",
                    payload.name,
                    type(exc).__name__,
                )
            finally:
                if session.mcp_oauth_tasks.get(payload.name) is task:
                    del session.mcp_oauth_tasks[payload.name]
                if not connected:
                    authorization = getattr(oauth_flow, "_authorization", None)
                    if authorization is not None:
                        oauth_pending.cancel(
                            authorization.state,
                            "The MCP OAuth connection ended.",
                        )
                    try:
                        await _discard_oauth_client_info()
                    except BaseException:
                        logger.debug(
                            "Error discarding OAuth client info for %r",
                            payload.name,
                            exc_info=True,
                        )
                    await _emit_oauth_event(
                        "mcp_connection_failed",
                        {"name": payload.name, "detail": detail},
                    )
                    oauth_result["detail"] = detail

        oauth_task = asyncio.create_task(
            _run_oauth_session(), name=f"mcp-oauth-{payload.name}"
        )
        oauth_task_holder["task"] = oauth_task
        session.mcp_oauth_tasks[payload.name] = oauth_task

        def _oauth_success_response() -> JSONResponse:
            return JSONResponse(content={"success": True, "mcp": oauth_result["mcp"]})

        # A stored token can connect without ever calling the redirect handler,
        # so wait for the first of: the sign-in URL, the connection, or the
        # task ending with a failure.
        url_waiter = asyncio.create_task(
            oauth_flow.wait_for_authorization_url(),
            name=f"mcp-oauth-url-{payload.name}",
        )
        connected_waiter = asyncio.create_task(oauth_connected.wait())
        blocked_waiter = asyncio.create_task(oauth_transport_blocked.wait())
        try:
            await asyncio.wait(
                {url_waiter, connected_waiter, oauth_task, blocked_waiter},
                return_when=asyncio.FIRST_COMPLETED,
            )
        finally:
            if not connected_waiter.done():
                connected_waiter.cancel()
            if not blocked_waiter.done():
                blocked_waiter.cancel()
            await asyncio.gather(
                connected_waiter, blocked_waiter, return_exceptions=True
            )

        # An allowlisted path that redirected to a sibling path (or any other
        # out-of-grant transport request) fails here, before the 202/connected
        # branches below can claim success.
        if oauth_transport_blocked.is_set():
            if not url_waiter.done():
                url_waiter.cancel()
            await asyncio.gather(url_waiter, return_exceptions=True)
            if not oauth_task.done():
                oauth_task.cancel()
            await asyncio.gather(oauth_task, return_exceptions=True)
            detail = (
                oauth_transport_blocked_detail[0]
                if oauth_transport_blocked_detail
                else MCP_OAUTH_FAILED_DETAIL
            )
            raise HTTPException(status_code=400, detail=detail)

        # A produced URL means the SDK is waiting for the browser callback,
        # even if a test or a pre-resolved callback already let it connect.
        if (
            url_waiter.done()
            and not url_waiter.cancelled()
            and url_waiter.exception() is None
        ):
            authorization_url = url_waiter.result()
            return JSONResponse(
                status_code=202,
                content={
                    "status": "authorization_required",
                    "url": authorization_url,
                    "mcp": {
                        "name": payload.name,
                        "tools": [],
                        "isUserProvided": True,
                        "clientType": payload.clientType,
                        "command": None,
                        "url": oauth_url,
                        "headers": None,
                    },
                },
            )

        if oauth_connected.is_set():
            if not url_waiter.done():
                url_waiter.cancel()
            await asyncio.gather(url_waiter, return_exceptions=True)
            return _oauth_success_response()

        error: Optional[BaseException] = None
        if url_waiter.done() and not url_waiter.cancelled():
            error = url_waiter.exception()
        if error is None:
            stored_error = oauth_result.get("error")
            if isinstance(stored_error, BaseException):
                error = stored_error

        # No URL and no connection: fail the connect. Cancel the task, unless
        # it published a connection while this handler was deciding.
        async with oauth_publish_lock:
            if oauth_connected.is_set():
                if not url_waiter.done():
                    url_waiter.cancel()
                await asyncio.gather(url_waiter, return_exceptions=True)
                return _oauth_success_response()
            if not oauth_task.done():
                oauth_task.cancel()
        if not url_waiter.done():
            url_waiter.cancel()
        await asyncio.gather(url_waiter, return_exceptions=True)
        try:
            await oauth_task
        except BaseException:
            pass

        detail = MCP_OAUTH_FAILED_DETAIL
        for candidate in (
            oauth_result.get("detail"),
            _oauth_failure_detail(error) if error is not None else None,
        ):
            if isinstance(candidate, str) and candidate != MCP_OAUTH_FAILED_DETAIL:
                detail = candidate
                break
        if detail == MCP_OAUTH_TOO_MANY_DETAIL:
            raise HTTPException(
                status_code=429,
                detail=detail,
            ) from None
        raise HTTPException(
            status_code=400,
            detail=detail,
        ) from None

    # ── Validate config before launching the background task ──
    mcp_connection: McpConnection
    # Computed once and reused by the destination-binding factory and the
    # connect-response / error-hygiene branches below.
    is_user_provided = payload.url is not None
    # Only set for stdio named servers; merged into the spawn environment in
    # the background runner.
    stdio_env: Optional[Dict[str, str]] = None

    try:
        if payload.url is None:
            # Named server: look it up in developer-configured servers. No
            # request field can describe a command, so the only stdio process
            # that can start is one the app operator configured.
            server_cfg = next(
                (s for s in _cfg().features.mcp.servers if s.name == payload.name),
                None,
            )
            if server_cfg is None:
                raise HTTPException(
                    status_code=400,
                    detail=(
                        f"MCP server {payload.name!r} is not configured. "
                        "Add it to [[features.mcp.servers]] in your .chainlit/_cfg().toml."
                    ),
                )
            if isinstance(server_cfg, StdioMcpServer):
                parts = shlex.split(server_cfg.command, posix=True)
                if not parts:
                    raise ValueError(f"Empty command for MCP server {payload.name!r}")
                mcp_connection = StdioMcpConnection(
                    command=parts[0], args=parts[1:], name=payload.name
                )
                stdio_env = server_cfg.env
            elif isinstance(server_cfg, SseMcpServer):
                mcp_connection = SseMcpConnection(
                    url=server_cfg.url,
                    name=payload.name,
                    headers=server_cfg.headers,
                )
            elif isinstance(server_cfg, StreamableHttpMcpServer):
                mcp_connection = HttpMcpConnection(
                    url=server_cfg.url,
                    name=payload.name,
                    headers=server_cfg.headers,
                )
            else:
                raise HTTPException(
                    status_code=500, detail="Unknown server config type"
                )
        else:
            # User-provided SSE/HTTP connections are enabled only behind the
            # operator's allowlist (CVE-2026-45019); an empty list denies all.
            if not _cfg().features.mcp.user_servers.enabled:
                raise HTTPException(
                    status_code=400,
                    detail=MCP_USER_SERVERS_DISABLED_DETAIL,
                )
            validate_mcp_url(payload.url, _cfg().features.mcp.user_servers.allowed_urls)
            filtered_headers = validate_mcp_headers(payload.headers)
            if payload.clientType == "sse":
                mcp_connection = SseMcpConnection(
                    url=payload.url,
                    name=payload.name,
                    headers=filtered_headers,
                )
            else:  # streamable-http
                mcp_connection = HttpMcpConnection(
                    url=payload.url,
                    name=payload.name,
                    headers=filtered_headers,
                )
    except HTTPException:
        raise
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    # ── Launch the MCP connection in its own background task ──
    #
    # The background task owns the AsyncExitStack: it enters all context
    # managers, calls initialize(), signals ``ready_event``, and then
    # blocks on ``stop_event.wait()``.  When the stop event fires the
    # task wakes up and closes the exit stack *in the same task* that
    # opened it — avoiding the cross-task cancel-scope corruption from
    # https://github.com/Chainlit/chainlit/issues/2182.

    ready_event: asyncio.Event = asyncio.Event()
    stop_event: asyncio.Event = asyncio.Event()
    # Mutable container to pass the ClientSession back from the bg task.
    result_holder: dict[str, object] = {}

    def _record_blocked(exc: McpDestinationError) -> None:
        # Fail-fast side channel: mcp/client/sse.py and
        # mcp/client/streamable_http.py swallow exceptions raised from the
        # httpx2 request hook (bare ``except Exception: logger.exception``,
        # no re-raise), so a blocked destination would otherwise never reach
        # ``ClientSession.initialize()`` and ``ready_event`` would never be
        # set — hanging the bounded wait below until its timeout. This
        # unblocks it immediately instead.
        if "error" not in result_holder:
            result_holder["error"] = exc
        ready_event.set()

    # ── Bind the destination-checking httpx2 client factory ──
    #
    # The SSE transport takes its POST target from the server's ``endpoint``
    # event, and the SDK only validates that event's netloc/scheme — not its
    # path. Re-checking every outgoing request against the *right* grant
    # closes that gap: user-provided connections are bound to the allowlist,
    # named servers to their configured origin (sibling paths are normal for
    # SSE message endpoints).
    mcp_http_client_factory: Optional[McpHttpClientFactory] = None
    if isinstance(mcp_connection, (SseMcpConnection, HttpMcpConnection)):
        if is_user_provided:
            mcp_http_client_factory = make_mcp_http_client_factory(
                _destination_in_allowlist(
                    _cfg().features.mcp.user_servers.allowed_urls
                ),
                on_blocked=_record_blocked,
            )
        else:
            mcp_http_client_factory = make_mcp_http_client_factory(
                _destination_on_origin(mcp_connection.url),
                on_blocked=_record_blocked,
            )

    async def _mcp_session_runner() -> None:
        exit_stack = AsyncExitStack()
        try:
            try:
                if isinstance(mcp_connection, SseMcpConnection):
                    assert mcp_http_client_factory is not None
                    transport = await exit_stack.enter_async_context(
                        sse_client(
                            url=mcp_connection.url,
                            headers=mcp_connection.headers,
                            httpx_client_factory=mcp_http_client_factory,
                        )
                    )
                elif isinstance(mcp_connection, StdioMcpConnection):
                    spawn_env = get_default_environment()
                    if stdio_env:
                        spawn_env.update(stdio_env)
                    transport = await exit_stack.enter_async_context(
                        stdio_client(
                            StdioServerParameters(
                                command=mcp_connection.command,
                                args=mcp_connection.args,
                                env=spawn_env,
                            )
                        )
                    )
                elif isinstance(mcp_connection, HttpMcpConnection):
                    assert mcp_http_client_factory is not None
                    http_client = await exit_stack.enter_async_context(
                        mcp_http_client_factory(
                            headers=mcp_connection.headers,
                            timeout=httpx2.Timeout(30, read=300),
                        )
                    )
                    transport = await exit_stack.enter_async_context(
                        streamable_http_client(
                            url=mcp_connection.url, http_client=http_client
                        )
                    )
                else:
                    raise ValueError(
                        f"Unknown client type: {mcp_connection.clientType}"
                    )

                read, write = transport[:2]

                mcp_client: ClientSession = await exit_stack.enter_async_context(
                    ClientSession(
                        read_stream=read,
                        write_stream=write,
                        sampling_callback=None,
                    )
                )

                await negotiate_protocol(mcp_client)
                result_holder["client"] = mcp_client

            except BaseException as exc:
                # First error wins. The caller may already have recorded the
                # causal failure — a blocked destination (_record_blocked) or
                # the synthesized connect timeout — and then cancelled us to
                # unstick ``initialize()``. The resulting CancelledError
                # arrives here second and carries no message, so overwriting
                # would replace the real reason with a blank one.
                if "error" not in result_holder:
                    result_holder["error"] = exc
                return  # outer finally closes exit_stack
            finally:
                # Always signal the caller so it doesn't wait forever.
                ready_event.set()

            # ── Keep the task (and the exit stack) alive ──
            try:
                await stop_event.wait()
            except asyncio.CancelledError:
                logger.debug("MCP background task for %r cancelled", payload.name)
        finally:
            # Close exit_stack in ALL paths (error, normal shutdown,
            # cancellation) — always in the same task that opened it.
            logger.debug("Closing MCP exit stack for %r (same-task)", payload.name)
            try:
                await exit_stack.aclose()
            except BaseException:
                logger.debug(
                    "Error closing MCP exit stack for %r",
                    payload.name,
                    exc_info=True,
                )

    task = asyncio.create_task(
        _mcp_session_runner(), name=f"mcp-session-{payload.name}"
    )

    # Wait for the background task to finish initialisation, bounded so a
    # blocked destination (swallowed by the SDK — see _record_blocked above)
    # or a slow/hanging transport can't hang the request (and its task)
    # forever. Stdio gets a much longer budget: `npx -y ...` can cold-download
    # a package on first run.
    connect_timeout = (
        _MCP_CONNECT_TIMEOUT_STDIO
        if isinstance(mcp_connection, StdioMcpConnection)
        else _MCP_CONNECT_TIMEOUT_HTTP
    )
    try:
        await asyncio.wait_for(ready_event.wait(), timeout=connect_timeout)
    except asyncio.TimeoutError:
        pass
    except asyncio.CancelledError:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        raise
    if "error" not in result_holder and "client" not in result_holder:
        result_holder["error"] = asyncio.TimeoutError(
            f"Timed out after {connect_timeout:.0f}s waiting for the MCP "
            "connection to initialize."
        )

    if "error" in result_holder:
        # The task already exited and cleaned up its exit stack, or is stuck
        # in initialize(); stop_mcp_task's bounded wait-then-cancel handles
        # both.
        await stop_mcp_task(task, stop_event, payload.name)
        error = cast(BaseException, result_holder["error"])
        logger.warning(
            "MCP connection %r failed: %s",
            payload.name,
            error,
            exc_info=error,
        )
        if is_user_provided:
            # The client already supplied this URL, so echoing the failure
            # detail back is useful and leaks nothing new.
            detail = f"Could not connect to the MCP: {error!s}"
        else:
            # Named servers are developer config and may embed secrets in
            # userinfo or query params; httpx2 errors routinely include the
            # request URL in their string form, so never return it verbatim.
            detail = MCP_CONNECT_FAILED_DETAIL
        return JSONResponse(
            status_code=400,
            content={"detail": detail},
        )

    mcp_client_session = cast("ClientSession", result_holder["client"])

    # Call the user callback
    if _cfg().code.on_mcp_connect:
        try:
            await _cfg().code.on_mcp_connect(mcp_connection, mcp_client_session)
        except asyncio.CancelledError:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            raise
        except Exception as e:
            # Callback failed — tear down the connection.
            await stop_mcp_task(task, stop_event, payload.name)
            logger.warning(
                "on_mcp_connect callback for %r failed", payload.name, exc_info=e
            )
            # A developer callback can raise anything (DB URLs, API tokens,
            # internal hostnames), so never reflect its text to the client --
            # not even for user-provided servers.
            return JSONResponse(
                status_code=400,
                content={"detail": MCP_CONNECT_FAILED_DETAIL},
            )

    # Store the session. The pop+store is a single await-free step, so a
    # concurrent reconnect for the same name can never observe a state where
    # the name is briefly absent and then have its own session overwritten.
    # Eviction happens only now that the replacement is known to work: a
    # reconnect that fails (bad config, server down, rejecting callback)
    # leaves the existing session intact instead of killing it up front.
    mcp_session_obj = McpSession(
        name=mcp_connection.name,
        client=mcp_client_session,
        task=task,
        stop_event=stop_event,
    )
    displaced_mcp = session.swap_mcp_session(mcp_connection.name, mcp_session_obj)
    if displaced_mcp is not None:
        if on_mcp_disconnect := _cfg().code.on_mcp_disconnect:
            try:
                await on_mcp_disconnect(payload.name, displaced_mcp.client)
            except Exception:
                logger.debug(
                    "Error in on_mcp_disconnect callback for %s",
                    payload.name,
                    exc_info=True,
                )
        try:
            await displaced_mcp.close()
        except Exception:
            logger.debug(
                "Error closing old MCP session %s", payload.name, exc_info=True
            )

    # Echo url/headers only for user-provided servers — the client already
    # sent those. Named servers come from developer config and may embed
    # secrets, so they expose only their name, transport type and tools.
    mcp_payload: Dict[str, object] = {
        "name": mcp_connection.name,
        **await describe_mcp_server(mcp_client_session, mcp_connection.name),
        "isUserProvided": is_user_provided,
    }
    if is_user_provided:
        mcp_payload["clientType"] = mcp_connection.clientType
        mcp_payload["url"] = getattr(mcp_connection, "url", None)
        # Headers are deliberately not echoed: the client already holds the
        # values it submitted, and the current frontend persists returned
        # headers to localStorage, which would make a bearer token readable by
        # same-origin JS and survive logout. P3 decides how to keep them for
        # reconnects.
    else:
        mcp_payload["type"] = mcp_connection.clientType

    return JSONResponse(
        content={
            "success": True,
            "mcp": mcp_payload,
        }
    )


def register(router: APIRouter) -> None:
    """Mount MCP routes on the private router."""

    @router.get(MCP_OAUTH_CALLBACK_PATH)
    async def mcp_oauth_callback(
        code: Optional[str] = None,
        state: Optional[str] = None,
        current_user: UserParam = None,
    ):
        """Deliver an authorization code to the flow that parked it.

        Every failure answers with a fixed detail: exception text can carry a state,
        a URL or a token, and a state mismatch names both states.
        """
        from chainlit.mcp_oauth import (
            MCP_OAUTH_OTHER_USER_DETAIL,
            MCP_OAUTH_UNKNOWN_STATE_DETAIL,
            McpAuthorizationTimeout,
            get_pending_authorizations,
        )

        if current_user is None:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid authentication token",
            )

        if not code or not state:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=MCP_OAUTH_UNKNOWN_STATE_DETAIL,
            )

        try:
            get_pending_authorizations().resolve(state, current_user.identifier, code)
        except PermissionError:
            # The flow is left alone: its owner can still complete it.
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=MCP_OAUTH_OTHER_USER_DETAIL,
            )
        except (KeyError, McpAuthorizationTimeout):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=MCP_OAUTH_UNKNOWN_STATE_DETAIL,
            )

        return HTMLResponse(
            content=MCP_OAUTH_CALLBACK_PAGE,
            headers={
                "Cache-Control": "no-store",
                "Referrer-Policy": "no-referrer",
            },
        )

    @router.post("/mcp")
    async def connect_mcp(
        request: Request,
        payload: ConnectMCPRequest,
        current_user: UserParam,
    ):
        session = _websocket_session_cls().get_by_id(payload.sessionId)
        session_config = session.get_config()
        _require_session_principal(session, current_user, detail="Unauthorized")
        if not session_config.features.mcp.enabled:
            raise HTTPException(
                status_code=400,
                detail="This app does not support MCP.",
            )
        if _mcp_capacity_reached(session, payload.name):
            raise HTTPException(
                status_code=429,
                detail="Too many MCP connections for this session",
            )

        reservations = session.mcp_reservations
        reservations[payload.name] = reservations.get(payload.name, 0) + 1
        try:
            return await _connect_mcp(
                request, payload, current_user, session, session_config
            )
        finally:
            remaining = reservations.get(payload.name, 0) - 1
            if remaining > 0:
                reservations[payload.name] = remaining
            else:
                reservations.pop(payload.name, None)

    @router.delete("/mcp")
    async def disconnect_mcp(
        payload: DisconnectMCPRequest,
        current_user: UserParam,
    ):
        from chainlit.context import init_ws_context
        from chainlit.mcp_oauth import get_pending_authorizations, get_token_store

        session = _websocket_session_cls().get_by_id(payload.sessionId)
        init_ws_context(session)

        _require_session_principal(session, current_user, detail="Unauthorized")

        # While a flow is still signing in there is no McpSession yet; the pending
        # entry carries the key that was used for the store.
        owner = current_user.identifier if current_user else None
        if owner is None and session.user is not None:
            owner = session.user.identifier
        oauth_server_key = None

        pending_map = get_pending_authorizations()
        pending_handle = pending_map.get_for_session(session.id, payload.name)
        if pending_handle is not None:
            owner = pending_handle.user_identifier
            oauth_server_key = pending_handle.server_key
            pending_map.cancel(pending_handle.state, "The MCP connection was removed.")

        pending_task = session.mcp_oauth_tasks.pop(payload.name, None)
        if pending_task is not None:
            pending_task.cancel()
            try:
                await pending_task
            except BaseException:
                pass

        attached = session.mcp_sessions.get(payload.name)
        if attached is not None and attached.oauth_server_key is not None:
            oauth_server_key = attached.oauth_server_key

        if oauth_server_key is not None and owner is not None:
            get_token_store().forget_server(owner, oauth_server_key)

        callback = _cfg().code.on_mcp_disconnect
        if payload.name in session.mcp_sessions:
            mcp_session_obj = session.mcp_sessions.pop(payload.name)
            try:
                if callback:
                    await callback(payload.name, mcp_session_obj.client)
            except Exception:
                logger.exception("MCP disconnect callback failed")
                raise HTTPException(
                    status_code=400,
                    detail="Could not disconnect from the MCP server.",
                ) from None
            finally:
                await mcp_session_obj.close()

        return JSONResponse(content={"success": True})

    @router.post("/mcp/prompt")
    async def invoke_mcp_prompt(
        payload: McpPromptRequest,
        current_user: UserParam,
    ):
        """Render one MCP prompt for the composer.

        Only ever called because the user picked the prompt: Chainlit never
        injects prompt messages into a conversation on its own.
        """
        from chainlit.context import init_ws_context
        from chainlit.mcp_protocol import (
            McpContentTooLarge,
            McpPromptArgumentsError,
            McpPromptNotFound,
            McpPromptsUnsupported,
        )

        session = _get_ws_session(payload.sessionId)
        init_ws_context(session)

        _require_session_principal(session, current_user, detail="Unauthorized")

        attached = session.mcp_sessions.get(payload.name)
        if attached is None:
            raise HTTPException(status_code=404, detail=MCP_NOT_CONNECTED_DETAIL)

        try:
            text = await asyncio.wait_for(
                render_prompt(attached.client, payload.prompt, payload.arguments),
                timeout=MCP_REQUEST_TIMEOUT_SECONDS,
            )
        except McpPromptNotFound:
            raise HTTPException(status_code=404, detail=MCP_PROMPT_NOT_FOUND_DETAIL)
        except McpPromptsUnsupported:
            raise HTTPException(status_code=400, detail=MCP_PROMPTS_UNSUPPORTED_DETAIL)
        except McpPromptArgumentsError:
            raise HTTPException(status_code=422, detail=MCP_PROMPT_ARGUMENTS_DETAIL)
        except McpContentTooLarge:
            raise HTTPException(status_code=413, detail=MCP_PROMPT_TOO_LARGE_DETAIL)
        except Exception:
            logger.warning(
                "MCP prompt %r from server %r failed",
                payload.prompt,
                payload.name,
                exc_info=True,
            )
            raise HTTPException(status_code=502, detail=MCP_PROMPT_FAILED_DETAIL)

        return JSONResponse(content={"text": text})

    @router.post("/mcp/resource")
    async def read_mcp_resource(
        payload: McpResourceRequest,
        current_user: UserParam,
    ):
        """Read one MCP resource and show it as an element in the chat."""
        from chainlit.context import init_ws_context
        from chainlit.element import File
        from chainlit.mcp_protocol import McpContentTooLarge, McpResourceReadError
        from chainlit.message import Message

        session = _get_ws_session(payload.sessionId)
        init_ws_context(session)

        _require_session_principal(session, current_user, detail="Unauthorized")

        attached = session.mcp_sessions.get(payload.name)
        if attached is None:
            raise HTTPException(status_code=404, detail=MCP_NOT_CONNECTED_DETAIL)

        try:
            resource = await asyncio.wait_for(
                read_resource(attached.client, payload.uri, payload.resourceName),
                timeout=MCP_REQUEST_TIMEOUT_SECONDS,
            )
        except McpContentTooLarge:
            raise HTTPException(status_code=413, detail=MCP_RESOURCE_TOO_LARGE_DETAIL)
        except McpResourceReadError:
            raise HTTPException(status_code=502, detail=MCP_RESOURCE_FAILED_DETAIL)
        except Exception:
            logger.warning(
                "MCP resource %r from server %r failed",
                payload.resourceName or "unnamed",
                payload.name,
                exc_info=True,
            )
            raise HTTPException(status_code=502, detail=MCP_RESOURCE_FAILED_DETAIL)

        # A plain File element: remote content is downloadable, never rendered as
        # markdown or HTML in the app. props records where it came from.
        element = File(
            name=resource.name,
            content=resource.data,
            mime=resource.mime_type,
            props={
                "mcp": {
                    "server": payload.name,
                    "uri": payload.uri,
                    "mimeType": resource.mime_type,
                }
            },
        )
        await Message(content="", elements=[element]).send()

        return JSONResponse(content={"element": element.to_dict()})
