"""Authentication routes: login/logout, JWT/header auth, OAuth callbacks."""

import asyncio
import hmac
import os
import re
import urllib.parse
from functools import lru_cache
from typing import Annotated, Optional

from fastapi import APIRouter, Depends, Form, HTTPException, Request, Response, status
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.security import OAuth2PasswordRequestForm
from starlette.datastructures import URL

from chainlit.auth import decode_jwt
from chainlit.auth.cookie import (
    clear_oauth_cookies,
    get_oauth_nonce_cookie,
    set_oauth_nonce_cookie,
    set_oauth_state_cookie,
    validate_oauth_state_cookie,
)
from chainlit.logger import logger
from chainlit.origin_guard import _require_same_origin
from chainlit.route_helpers import (
    GenericUser,
    UserParam,
    _clear_login_rate_limit,
    _enforce_login_rate_limit,
    get_data_layer,
)
from chainlit.secret import random_secret
from chainlit.user import User, redact_sensitive_metadata


async def resolve_current_user_optional(*args, **kwargs):
    import chainlit.server as server_mod

    return await server_mod.resolve_current_user_optional(*args, **kwargs)


def clear_auth_cookie(*args, **kwargs):
    import chainlit.server as server_mod

    return server_mod.clear_auth_cookie(*args, **kwargs)


def _cfg():
    import chainlit.server as server_mod

    return server_mod.config


def create_jwt(user):
    import chainlit.server as server_mod

    return server_mod.create_jwt(user)


def set_auth_cookie(request, response, token):
    import chainlit.server as server_mod

    return server_mod.set_auth_cookie(request, response, token)


def get_oauth_provider(provider_id):
    import chainlit.server as server_mod

    return server_mod.get_oauth_provider(provider_id)


def get_token_from_cookies(request):
    import chainlit.server as server_mod

    return server_mod.get_token_from_cookies(request)


def _authenticate_via_server(*args, **kwargs):
    import chainlit.server as server_mod

    return server_mod._authenticate_user(*args, **kwargs)


def _verify_via_server(*args, **kwargs):
    import chainlit.server as server_mod

    return server_mod._verify_azure_hf_id_token(*args, **kwargs)


def _jwks_client(*args, **kwargs):
    import chainlit.server as server_mod

    return server_mod._azure_hf_jwks_client(*args, **kwargs)


def _login_max_attempts() -> int:
    import chainlit.server as server_mod

    return getattr(server_mod, "_LOGIN_MAX_ATTEMPTS", _LOGIN_MAX_ATTEMPTS)


def _login_window_seconds() -> int:
    import chainlit.server as server_mod

    return getattr(server_mod, "_LOGIN_WINDOW_SECONDS", _LOGIN_WINDOW_SECONDS)


def get_sio():
    import chainlit.server as server_mod

    return server_mod.sio


def _get_response_dict(access_token: str) -> dict:
    """Get the response dictionary for the auth response."""

    return {"success": True}


def _get_auth_response(access_token: str, redirect_to_callback: bool) -> Response:
    """Get the redirect params for the OAuth callback."""

    response_dict = _get_response_dict(access_token)

    if redirect_to_callback:
        root_path = os.environ.get("CHAINLIT_ROOT_PATH", "")
        root_path = "" if root_path == "/" else root_path
        redirect_url = (
            f"{root_path}/login/callback?{urllib.parse.urlencode(response_dict)}"
        )

        return RedirectResponse(
            # FIXME: redirect to the right frontend base url to improve the dev environment
            url=redirect_url,
            status_code=302,
        )

    return JSONResponse(response_dict)


def _get_oauth_redirect_error(
    request: Request, error: str, status_code: int = 307
) -> Response:
    """Get the redirect response for an OAuth error."""
    params = urllib.parse.urlencode(
        {
            "error": error,
        }
    )
    # Root-relative: request.url_for() would turn an attacker-influenced Host
    # header into an absolute open redirect.
    root_path = _cfg().run.root_path.rstrip("/")
    response = RedirectResponse(
        url=f"{root_path}/login?{params}",
        status_code=status_code,
    )
    clear_oauth_cookies(response)
    return response


async def _authenticate_user(
    request: Request, user: Optional[User], redirect_to_callback: bool = False
) -> Response:
    """Authenticate a user and return the response."""

    if not user:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="credentialssignin",
        )

    # Resolve provider collisions and persist the identity under one
    # cross-worker lock. Never mint a JWT for an unresolved shared identifier.
    if data_layer := get_data_layer():
        from chainlit.auth import persist_user_identity

        try:
            user = await persist_user_identity(user, data_layer)
        except Exception as e:
            logger.error("Error persisting authenticated user: %s", e)
            raise HTTPException(
                status_code=503, detail="Authentication unavailable"
            ) from e

    access_token = create_jwt(user)

    response = _get_auth_response(access_token, redirect_to_callback)

    set_auth_cookie(request, response, access_token)

    return response


_LOGIN_MAX_ATTEMPTS = int(os.environ.get("CHAINLIT_LOGIN_MAX_ATTEMPTS", "20") or 0)

_LOGIN_WINDOW_SECONDS = max(
    1, int(os.environ.get("CHAINLIT_LOGIN_WINDOW_SECONDS", "60") or 60)
)


def _azure_hf_authority() -> str:
    return os.environ.get(
        "OAUTH_AZURE_AD_HYBRID_AUTHORITY",
        "https://login.microsoftonline.com",
    ).rstrip("/")


def _azure_hf_tenant() -> str:
    return os.environ.get("OAUTH_AZURE_AD_HYBRID_TENANT_ID", "common")


def _azure_hf_pinned_issuer() -> Optional[str]:
    if not os.environ.get("OAUTH_AZURE_AD_HYBRID_ENABLE_SINGLE_TENANT"):
        return None
    tenant = _azure_hf_tenant()
    if tenant.lower() in {"common", "organizations", "consumers"}:
        return None
    return f"{_azure_hf_authority()}/{tenant}/v2.0"


def _azure_hf_jwks_url() -> str:
    tenant = _azure_hf_tenant() if _azure_hf_pinned_issuer() else "common"
    return f"{_azure_hf_authority()}/{tenant}/discovery/v2.0/keys"


@lru_cache(maxsize=4)
def _azure_hf_jwks_client(url: str):
    import jwt

    return jwt.PyJWKClient(url, cache_keys=True)


def _azure_hf_issuer_allowed(decoded: dict) -> bool:
    issuer = str(decoded.get("iss") or "")
    parsed = urllib.parse.urlparse(issuer)
    authority = urllib.parse.urlparse(_azure_hf_authority())
    if parsed.scheme != "https" or parsed.netloc != authority.netloc:
        return False
    parts = [part for part in parsed.path.split("/") if part]
    if len(parts) != 2 or parts[1] != "v2.0":
        return False
    tenant_id = parts[0]
    if not re.fullmatch(r"[0-9a-fA-F-]{36}", tenant_id):
        return False
    token_tenant = decoded.get("tid")
    return not token_tenant or str(token_tenant).lower() == tenant_id.lower()


async def _verify_azure_hf_id_token(
    provider, id_token: str, expected_nonce: Optional[str]
) -> dict:
    """Verify the browser-supplied azure-ad-hybrid id_token before trusting it."""
    import jwt

    if not expected_nonce:
        raise ValueError("missing nonce cookie for azure-ad-hybrid login")
    if not provider.client_id:
        raise ValueError("azure-ad-hybrid client id is not configured")

    jwks_client = _jwks_client(_azure_hf_jwks_url())
    signing_key = await asyncio.to_thread(
        jwks_client.get_signing_key_from_jwt, id_token
    )

    decode_kwargs: dict = {
        "algorithms": ["RS256"],
        "audience": provider.client_id,
        "options": {"require": ["exp", "aud", "iss", "nonce"]},
    }
    if pinned_issuer := _azure_hf_pinned_issuer():
        decode_kwargs["issuer"] = pinned_issuer

    decoded = jwt.decode(id_token, signing_key.key, **decode_kwargs)

    if not _azure_hf_pinned_issuer() and not _azure_hf_issuer_allowed(decoded):
        raise ValueError("unexpected id_token issuer")

    token_nonce = decoded.get("nonce")
    if not isinstance(token_nonce, str) or not hmac.compare_digest(
        token_nonce, expected_nonce
    ):
        raise ValueError("id_token nonce does not match the login nonce")

    return decoded


_SCHEDULED_TASK_METHODS = (
    "create_scheduled_task",
    "list_scheduled_tasks",
    "get_scheduled_task",
    "update_scheduled_task",
    "delete_scheduled_task",
    "request_scheduled_task_run",
    "claim_due_scheduled_tasks",
    "renew_scheduled_task_lease",
    "complete_scheduled_task_run",
)


_PROMPT_GALLERY_METHODS = (
    "create_prompt",
    "list_prompts",
    "get_prompt",
    "update_prompt",
    "delete_prompt",
)


_PROMPT_VERSION_METHODS = (
    "list_prompt_versions",
    "get_prompt_version",
    "list_prompt_updates",
    "ack_prompt_update",
)


_SKILL_LIBRARY_METHODS = (
    "create_skill",
    "list_skills",
    "get_skill",
    "update_skill",
    "delete_skill",
)


_SKILL_VERSION_METHODS = ("list_prompt_versions", "get_prompt_version")


_SKILL_SHARING_METHODS = (
    "get_shared_skill",
    "list_skill_updates",
    "ack_skill_update",
)


_language_pattern = (
    "^[a-zA-Z]{2,3}(-[a-zA-Z0-9]{2,4})?(-[a-zA-Z0-9]{2,8})?(-x-[a-zA-Z0-9]{1,8})?$"
)


def get_user_facing_url(url: URL):
    """
    Return the user facing URL for a given URL.
    Handles deployment with proxies (like cloud run).
    """
    chainlit_url = os.environ.get("CHAINLIT_URL")

    # No config, we keep the URL as is
    if not chainlit_url:
        url = url.replace(query="", fragment="")
        return url.__str__()

    config_url = URL(chainlit_url).replace(
        query="",
        fragment="",
    )
    # Remove trailing slash from config URL
    if config_url.path.endswith("/"):
        config_url = config_url.replace(path=config_url.path[:-1])

    return config_url.__str__() + url.path


# The OAuth callback sits on the same router as every other route, so it moves
# with config.run.root_path like the login callback does.
MCP_OAUTH_CALLBACK_PATH = "/mcp/oauth/callback"

MCP_OAUTH_CALLBACK_PAGE = """<!doctype html>
<html lang="en">
  <head><meta charset="utf-8"><title>MCP authorization complete</title></head>
  <body><p>Authorization complete. You can close this window and return to the chat.</p></body>
</html>
"""

# A failed /mcp connect answers with this instead of the exception text: the SDK
# error can quote a URL, a PRM document or a token from the OAuth flow.
MCP_CONNECT_FAILED_DETAIL = "Could not connect to the MCP server."

# P1 (CVE-2026-45018) closes the client-supplied connection path entirely.
# KRE-61 re-enables user-provided SSE/HTTP connections behind an allowlist.
MCP_USER_SERVERS_DISABLED_DETAIL = (
    "User-provided MCP servers are not enabled. "
    "Connect a server configured in features.mcp.servers instead."
)

# Fixed details for the OAuth gates. They are configuration advice, not error
# text: no user input, URL or exception is echoed.
MCP_OAUTH_SSE_UNSUPPORTED_DETAIL = (
    "OAuth is not supported for SSE MCP connections; use streamable HTTP."
)
MCP_OAUTH_URL_REQUIRED_DETAIL = "OAuth requires a user-provided MCP URL."
MCP_OAUTH_DISABLED_DETAIL = (
    "MCP OAuth is disabled. Set features.mcp.user_oauth.enabled = true."
)
MCP_OAUTH_NO_ORIGINS_DETAIL = (
    "MCP OAuth requires an authorization server origin in "
    "features.mcp.oauth_authorization_origins."
)
MCP_OAUTH_CHAINLIT_URL_DETAIL = (
    "OAuth requires an https CHAINLIT_URL (http is only allowed for localhost)."
)
MCP_OAUTH_HEADERS_DETAIL = "OAuth cannot be combined with custom headers."
MCP_OAUTH_URL_DETAIL = (
    "OAuth requires an http(s) MCP URL without userinfo and https outside localhost."
)
MCP_OAUTH_WELL_KNOWN_DETAIL = "OAuth MCP URLs cannot contain /.well-known/."
MCP_OAUTH_RATE_DETAIL = "Too many MCP authorization attempts; wait a minute and retry."

# Prompt/resource failures answer with fixed details: the server's error text
# can quote a URL, a token, or another user's data.
MCP_NOT_CONNECTED_DETAIL = "This MCP server is not connected."
MCP_PROMPT_FAILED_DETAIL = "Could not get the prompt from the MCP server."
MCP_PROMPT_NOT_FOUND_DETAIL = "This MCP server has no prompt with that name."
MCP_PROMPTS_UNSUPPORTED_DETAIL = "This MCP server does not support prompts."
MCP_PROMPT_ARGUMENTS_DETAIL = "This prompt needs different arguments."
MCP_RESOURCE_FAILED_DETAIL = "Could not read the resource from the MCP server."
MCP_RESOURCE_TOO_LARGE_DETAIL = (
    "The resource is larger than the size limit and was not loaded."
)
MCP_PROMPT_TOO_LARGE_DETAIL = (
    "The prompt is larger than the size limit and was not loaded."
)

_MAX_MCP_SESSIONS = int(os.environ.get("CHAINLIT_MAX_MCP_SESSIONS", "16") or 0)


async def logout(request: Request, response: Response):
    """Logout the user by calling the on_logout callback.

    Identity is resolved best effort: an absent, expired or invalid token must
    not turn logout into a 401 before the cookie is cleared. When it resolves,
    the user's MCP credentials and in-flight authorizations are dropped before
    ``on_logout`` runs, so a failing callback cannot leave them behind.
    """
    from chainlit.auth.jwt import revoke_token
    from chainlit.mcp_oauth import get_pending_authorizations, get_token_store

    _require_same_origin(request)

    token = get_token_from_cookies(request.cookies)
    if not token:
        authorization = request.headers.get("Authorization", "")
        scheme, _, credentials = authorization.partition(" ")
        if scheme.lower() == "bearer" and credentials:
            token = credentials
    if token:
        await revoke_token(token)

    user = await resolve_current_user_optional(request)
    if user is not None:
        from chainlit.session import WebsocketSession

        get_token_store().forget_user(user.identifier)
        get_pending_authorizations().cancel_user(user.identifier)
        for session in WebsocketSession.sessions_for_user(user.identifier):
            session.to_clear = True
            try:
                await get_sio().disconnect(session.socket_id)
            except Exception:
                logger.exception("Unable to disconnect a logged-out session")

    clear_auth_cookie(request, response)

    if _cfg().code.on_logout:
        try:
            return await _cfg().code.on_logout(request, response)
        except Exception:
            # Still answer with the response that carries the cleared cookie.
            logger.exception("on_logout callback failed")
            return {"success": True}

    return {"success": True}


def register(public_router: APIRouter, router: APIRouter) -> None:
    """Mount the auth routes on the app's public/private routers."""

    @public_router.post("/login")
    async def login(
        request: Request,
        response: Response,
        form_data: OAuth2PasswordRequestForm = Depends(),
    ):
        """
        Login a user using the password auth callback.
        """
        _require_same_origin(request)

        if not _cfg().code.password_auth_callback:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="No auth_callback defined",
            )

        await _enforce_login_rate_limit(request, form_data.username)

        user = await _cfg().code.password_auth_callback(
            form_data.username, form_data.password
        )
        if user:
            await _clear_login_rate_limit(request, form_data.username)

        return await _authenticate_via_server(request, user)

    public_router.post("/logout")(logout)

    @public_router.post("/auth/jwt")
    async def jwt_auth(request: Request):
        """Login a user using a valid jwt."""
        from jwt import InvalidTokenError

        from chainlit.auth.jwt import is_token_revoked

        _require_same_origin(request)

        auth_header: Optional[str] = request.headers.get("Authorization")
        if not auth_header:
            raise HTTPException(status_code=401, detail="Authorization header missing")

        # Check if it starts with "Bearer "
        try:
            scheme, token = auth_header.split()
            if scheme.lower() != "bearer":
                raise HTTPException(
                    status_code=401,
                    detail="Invalid authentication scheme. Please use Bearer",
                )
        except ValueError:
            raise HTTPException(
                status_code=401, detail="Invalid authorization header format"
            )

        try:
            if await is_token_revoked(token):
                raise HTTPException(status_code=401, detail="Invalid token")
            user = decode_jwt(token)
            return await _authenticate_via_server(request, user)
        except InvalidTokenError:
            raise HTTPException(status_code=401, detail="Invalid token")

    @public_router.post("/auth/header")
    async def header_auth(request: Request):
        """Login a user using the header_auth_callback."""
        _require_same_origin(request)

        if not _cfg().code.header_auth_callback:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="No header_auth_callback defined",
            )

        user = await _cfg().code.header_auth_callback(request.headers)

        return await _authenticate_via_server(request, user)

    @public_router.get("/auth/oauth/{provider_id}")
    async def oauth_login(provider_id: str, request: Request):
        """Redirect the user to the oauth provider login page."""
        if _cfg().code.oauth_callback is None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="No oauth_callback defined",
            )

        provider = get_oauth_provider(provider_id)
        if not provider:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Provider {provider_id} not found",
            )

        random = random_secret(32)

        authorize_params = dict(provider.authorize_params)
        nonce = None
        if getattr(provider, "uses_per_login_nonce", False):
            nonce = random_secret(16)
            authorize_params["nonce"] = nonce

        params = urllib.parse.urlencode(
            {
                "client_id": provider.client_id,
                "redirect_uri": f"{get_user_facing_url(request.url)}/callback",
                "state": random,
                **authorize_params,
            }
        )
        response = RedirectResponse(
            url=f"{provider.authorize_url}?{params}",
        )

        set_oauth_state_cookie(response, random, request)
        if nonce is not None:
            set_oauth_nonce_cookie(response, nonce, request)

        return response

    @public_router.get("/auth/oauth/{provider_id}/callback")
    async def oauth_callback(
        provider_id: str,
        request: Request,
        error: Optional[str] = None,
        code: Optional[str] = None,
        state: Optional[str] = None,
    ):
        """Handle the oauth callback and login the user."""

        if _cfg().code.oauth_callback is None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="No oauth_callback defined",
            )

        provider = get_oauth_provider(provider_id)
        if not provider:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Provider {provider_id} not found",
            )

        if error:
            return _get_oauth_redirect_error(request, error)

        if not code or not state:
            return _get_oauth_redirect_error(request, "oauthSignin", status_code=303)

        try:
            validate_oauth_state_cookie(request, state)
        except Exception:
            logger.warning(
                "Unable to validate oauth state for provider %s", provider_id
            )
            return _get_oauth_redirect_error(request, "oauthSignin", status_code=303)

        url = get_user_facing_url(request.url)
        try:
            token = await provider.get_token(code, url)
        except Exception:
            logger.warning(
                "OAuth token exchange failed for provider %s",
                provider_id,
                exc_info=True,
            )
            return _get_oauth_redirect_error(request, "oauthSignin", status_code=303)

        try:
            (raw_user_data, default_user) = await provider.get_user_info(token)
        except Exception:
            logger.warning(
                "OAuth user info failed for provider %s", provider_id, exc_info=True
            )
            return _get_oauth_redirect_error(request, "oauthSignin", status_code=303)

        try:
            user = await _cfg().code.oauth_callback(
                provider_id, token, raw_user_data, default_user
            )
        except Exception as e:
            logger.warning(
                "OAuth callback failed for provider %s: %s",
                provider_id,
                type(e).__name__,
            )
            return _get_oauth_redirect_error(request, "oauthSignin", status_code=303)

        try:
            response = await _authenticate_via_server(
                request, user, redirect_to_callback=True
            )
        except Exception:
            logger.warning("OAuth authentication failed for provider %s", provider_id)
            return _get_oauth_redirect_error(request, "oauthSignin", status_code=303)

        clear_oauth_cookies(response)

        return response

    # specific route for azure ad hybrid flow

    @public_router.post("/auth/oauth/azure-ad-hybrid/callback")
    async def oauth_azure_hf_callback(
        request: Request,
        error: Annotated[Optional[str], Form()] = None,
        code: Annotated[Optional[str], Form()] = None,
        state: Annotated[Optional[str], Form()] = None,
        id_token: Annotated[Optional[str], Form()] = None,
    ):
        """Handle the azure ad hybrid flow callback and login the user."""

        provider_id = "azure-ad-hybrid"
        if _cfg().code.oauth_callback is None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="No oauth_callback defined",
            )

        provider = get_oauth_provider(provider_id)
        if not provider:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Provider {provider_id} not found",
            )

        if error:
            return _get_oauth_redirect_error(request, error)

        if not code:
            return _get_oauth_redirect_error(request, "oauthSignin", status_code=303)

        # The provider posts both code and id_token back to the browser
        # (response_mode=form_post). Validate the state cookie, then verify the
        # id_token before it is trusted or forwarded to the app callback.
        if not state:
            return _get_oauth_redirect_error(request, "oauthSignin", status_code=303)

        try:
            validate_oauth_state_cookie(request, state)
        except Exception:
            logger.warning(
                "Unable to validate oauth state for provider %s", provider_id
            )
            return _get_oauth_redirect_error(request, "oauthSignin", status_code=303)

        if not id_token:
            return _get_oauth_redirect_error(request, "oauthSignin", status_code=303)

        try:
            await _verify_via_server(
                provider, id_token, get_oauth_nonce_cookie(request)
            )
        except Exception:
            logger.warning("Unable to verify azure-ad-hybrid id_token", exc_info=True)
            return _get_oauth_redirect_error(request, "oauthSignin", status_code=303)

        url = get_user_facing_url(request.url)
        try:
            token = await provider.get_token(code, url)
        except Exception:
            logger.warning(
                "OAuth token exchange failed for provider %s",
                provider_id,
                exc_info=True,
            )
            return _get_oauth_redirect_error(request, "oauthSignin", status_code=303)

        try:
            (raw_user_data, default_user) = await provider.get_user_info(token)
        except Exception:
            logger.warning(
                "OAuth user info failed for provider %s", provider_id, exc_info=True
            )
            return _get_oauth_redirect_error(request, "oauthSignin", status_code=303)

        try:
            user = await _cfg().code.oauth_callback(
                provider_id, token, raw_user_data, default_user, id_token
            )
        except Exception as e:
            logger.warning(
                "OAuth callback failed for provider %s: %s",
                provider_id,
                type(e).__name__,
            )
            return _get_oauth_redirect_error(request, "oauthSignin", status_code=303)

        try:
            response = await _authenticate_via_server(
                request, user, redirect_to_callback=True
            )
        except Exception:
            logger.warning("OAuth authentication failed for provider %s", provider_id)
            return _get_oauth_redirect_error(request, "oauthSignin", status_code=303)

        clear_oauth_cookies(response)

        return response

    @router.get("/user")
    async def get_user(current_user: UserParam, response: Response) -> GenericUser:
        response.headers["Cache-Control"] = "private, no-store"
        return redact_sensitive_metadata(current_user)

    @public_router.post("/set-session-cookie")
    async def set_session_cookie(request: Request, response: Response):
        from chainlit.session import is_valid_session_id

        _require_same_origin(request)

        body = await request.json()
        session_id = body.get("session_id")

        if not is_valid_session_id(session_id):
            raise HTTPException(status_code=400, detail="Invalid session id")

        is_local = request.client and request.client.host in ["127.0.0.1", "localhost"]

        response.set_cookie(
            key="X-Chainlit-Session-id",
            value=session_id,
            path="/",
            httponly=True,
            secure=not is_local,
            samesite="lax" if is_local else "none",
        )

        return {"message": "Session cookie set"}
