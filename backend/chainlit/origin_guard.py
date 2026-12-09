"""Browser-origin and CSRF checks shared by the HTTP and socket layers."""

import os
import urllib.parse
from typing import Any, Dict, Optional

from fastapi import HTTPException
from starlette.datastructures import URL
from starlette.requests import Request

from chainlit.config import config


def _cors_allow_credentials() -> bool:
    """Resolve CORS credentials without reflecting every origin.

    An unset value enables credentials only for an explicit origin allowlist.
    A wildcard allowlist keeps the pre-3.1 behavior only when the deployment
    opts in, because Starlette then reflects any caller's Origin together with
    ``Access-Control-Allow-Credentials: true``.
    """
    configured = config.project.allow_credentials
    if configured is not None:
        return configured
    return "*" not in config.project.allow_origins


def _socket_origin_allowed(origin: Optional[str], environ: Dict[str, Any]) -> bool:
    """Validate a browser Origin for Engine.IO (HTTP polling and WebSocket).

    Same-origin and explicitly configured origins always pass. A wildcard
    allowlist passes only when login is not required: without an identity
    there are no credentials for a cross-site handshake to steal. With login
    enabled a wildcard must not silently authorize cross-site WebSockets.
    """
    if not origin:
        return True

    try:
        parsed = URL(origin)
    except Exception:
        return False

    if not parsed.netloc:
        return False

    chainlit_url = os.environ.get("CHAINLIT_URL")
    effective_scheme = None
    if chainlit_url:
        try:
            effective_scheme = URL(chainlit_url).scheme.lower()
        except Exception:
            pass
    if effective_scheme is None:
        forwarded_proto = str(environ.get("HTTP_X_FORWARDED_PROTO") or "")
        forwarded_scheme = forwarded_proto.split(",", 1)[0].strip().lower()
        if forwarded_scheme in ("http", "https"):
            effective_scheme = forwarded_scheme
    if effective_scheme is None:
        scope = environ.get("asgi.scope")
        if isinstance(scope, dict):
            scope_scheme = str(scope.get("scheme") or "").lower()
            effective_scheme = {"ws": "http", "wss": "https"}.get(
                scope_scheme, scope_scheme
            )
    if effective_scheme is None:
        request_scheme = str(environ.get("wsgi.url_scheme") or "").lower()
        effective_scheme = {"ws": "http", "wss": "https"}.get(
            request_scheme, request_scheme
        )
    if effective_scheme not in ("http", "https"):
        # Preserve compatibility for non-browser/internal transports that do
        # not provide enough scheme information to enforce a comparison.
        effective_scheme = parsed.scheme.lower()

    host = str(environ.get("HTTP_HOST") or "").lower()
    if (
        effective_scheme == parsed.scheme.lower()
        and host
        and parsed.netloc.lower() == host
    ):
        return True

    if chainlit_url:
        try:
            configured = URL(chainlit_url)
            if (
                parsed.scheme.lower() == configured.scheme.lower()
                and parsed.netloc.lower() == configured.netloc.lower()
            ):
                return True
        except Exception:
            pass

    normalized = origin.rstrip("/")
    explicit = {
        candidate.rstrip("/")
        for candidate in config.project.allow_origins
        if candidate != "*"
    }
    if normalized in explicit:
        return True

    if "*" in config.project.allow_origins:
        # Deferred: server owns require_login and tests/deployments patch it
        # there; resolving at call time keeps that seam working.
        from chainlit.server import require_login

        return not require_login()

    return False


def _configured_external_origin(request: Request) -> Optional[tuple[str, str]]:
    """Return the browser origin this deployment expects, or None.

    ``CHAINLIT_URL`` is authoritative when configured. A reverse proxy may
    present a different Host/scheme to the app than the browser used, so the
    configured external URL must win over the request-derived origin.
    """
    chainlit_url = os.environ.get("CHAINLIT_URL")
    if chainlit_url:
        parsed = urllib.parse.urlsplit(chainlit_url)
        if parsed.scheme.lower() in ("http", "https") and parsed.netloc:
            return parsed.scheme.lower(), parsed.netloc.lower()
        return None

    host = request.headers.get("host")
    if not host:
        return None
    return request.url.scheme.lower(), host.lower()


def _is_json_same_origin(request: Request) -> bool:
    content_type = request.headers.get("content-type", "").split(";")[0].strip().lower()
    if content_type != "application/json":
        return False
    origin = request.headers.get("origin")
    if not origin:
        return True
    parsed = urllib.parse.urlsplit(origin)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        return False
    # Preserve the original downgrade check: an HTTPS request must not accept
    # an HTTP Origin solely because CHAINLIT_URL was configured as HTTP.
    if request.url.scheme == "https" and parsed.scheme.lower() != "https":
        return False
    expected = _configured_external_origin(request)
    return expected is not None and (
        parsed.scheme.lower() == expected[0] and parsed.netloc.lower() == expected[1]
    )


def _require_same_origin(request: Request) -> None:
    """Reject a present cross-origin Origin header on state-changing routes.

    An absent Origin (CLI/API clients) is allowed. Explicit entries in
    ``project.allow_origins`` are trusted for cross-origin frontends; a
    wildcard is deliberately not, because it would make the check a no-op.
    Scheme is part of the comparison: an HTTP page on the HTTPS host must not
    be able to drive a credentialed login.
    """
    origin = request.headers.get("origin")
    if not origin:
        return

    try:
        parsed = URL(origin)
        origin_scheme = parsed.scheme
        origin_netloc = parsed.netloc
    except Exception:
        origin_scheme = ""
        origin_netloc = ""

    if origin_scheme not in ("http", "https") or not origin_netloc:
        raise HTTPException(status_code=403, detail="Cross-origin request rejected")

    # Keep the pre-CHAINLIT_URL downgrade protection: an HTTPS request must not
    # be driven by an HTTP browser origin, even if the configured external URL
    # or an explicit allowlist says HTTP.
    if request.url.scheme == "https" and origin_scheme.lower() != "https":
        raise HTTPException(status_code=403, detail="Cross-origin request rejected")

    expected = _configured_external_origin(request)
    if expected is not None:
        if expected[0] == "https" and origin_scheme.lower() != "https":
            raise HTTPException(status_code=403, detail="Cross-origin request rejected")
        if (
            origin_scheme.lower() == expected[0]
            and origin_netloc.lower() == expected[1]
        ):
            return

    for entry in config.project.allow_origins:
        if entry == "*":
            continue
        try:
            allowed_origin = URL(entry)
        except Exception:
            continue
        if (
            allowed_origin.scheme == origin_scheme
            and allowed_origin.netloc == origin_netloc
        ):
            return

    raise HTTPException(status_code=403, detail="Cross-origin request rejected")


_CSRF_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
_CSRF_EXEMPT_SUFFIXES = (
    "/slack/events",
    "/teams/events",
    "/auth/oauth/azure-ad-hybrid/callback",
)


async def _csrf_guard(request: Request) -> None:
    """Require a trusted Origin for every state-changing browser route."""
    if request.method not in _CSRF_METHODS:
        return
    path = request.url.path.rstrip("/") or "/"
    if path.endswith(_CSRF_EXEMPT_SUFFIXES):
        return
    _require_same_origin(request)
