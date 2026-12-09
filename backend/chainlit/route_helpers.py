"""Shared helpers for the route modules extracted from server.py.

Config, data-layer and state-store access goes through small delegating
helpers so existing monkeypatches on `chainlit.server` / `chainlit.config`
keep working after the split.
"""

import hashlib
import os
from contextlib import AsyncExitStack, asynccontextmanager
from typing import Annotated, Any, Dict, List, Optional, Union

from fastapi import Depends, HTTPException, Request, status
from starlette.responses import Response
from starlette.types import Receive

from chainlit.approval import ApprovalStatus
from chainlit.auth import get_current_user
from chainlit.data.base import BaseDataLayer
from chainlit.logger import logger
from chainlit.prompt_versioning import (
    PromptContentTooLarge,
    PromptDiffTooLarge,
    PromptTitleTooLarge,
    PromptValidationError,
    PromptVersionConflict,
    PromptVersionError,
    PromptVersionLimitReached,
    SkillNameConflict,
)
from chainlit.session import WebsocketSession
from chainlit.state_store import LockNotAcquired
from chainlit.user import PersistedUser, User

__all__ = [
    "GenericUser",
    "UserParam",
    "_dl_prompt",
    "_dl_skill",
    "_get_user_id",
    "_get_ws_session",
    "_locked_pinned_source",
    "_mutation_lock",
    "_mutation_locks",
    "_no_store",
    "_prompt_error",
    "_prompt_gallery_enabled",
    "_require_authenticated_sharing",
    "_supports_delete_all_threads",
    "_supports_prompt_gallery",
    "_supports_prompt_versioning",
    "_supports_scheduled_tasks",
    "_supports_skill_library",
    "_supports_skill_sharing",
    "_supports_skill_versions",
    "_thread_grants_active",
    "get_config",
    "get_data_layer",
    "get_state_store",
]


def require_login():
    import chainlit.server as server_mod

    return server_mod.require_login()


def get_config():
    """The active ChainlitConfig, resolved at call time."""
    from chainlit.config import config

    return config


def get_data_layer():
    """The app data layer, resolved through chainlit.server's seam."""
    import chainlit.server as server_mod

    return server_mod.get_data_layer()


def get_state_store():
    import chainlit.server as server_mod

    return server_mod.get_state_store()


_state_store = get_state_store


GenericUser = Union[User, PersistedUser, None]
UserParam = Annotated[GenericUser, Depends(get_current_user)]


_APPROVAL_STATUS_BY_DECISION: dict[str, ApprovalStatus] = {
    "approve": "approved",
    "reject": "rejected",
    "edit": "edited",
    "request_changes": "changes_requested",
}


_LOGIN_MAX_ATTEMPTS = int(os.environ.get("CHAINLIT_LOGIN_MAX_ATTEMPTS", "20") or 0)
_LOGIN_WINDOW_SECONDS = max(
    1, int(os.environ.get("CHAINLIT_LOGIN_WINDOW_SECONDS", "60") or 60)
)


def _login_max_attempts() -> int:
    import chainlit.server as server_mod

    return getattr(server_mod, "_LOGIN_MAX_ATTEMPTS", _LOGIN_MAX_ATTEMPTS)


def _login_window_seconds() -> int:
    import chainlit.server as server_mod

    return getattr(server_mod, "_LOGIN_WINDOW_SECONDS", _LOGIN_WINDOW_SECONDS)


def _login_attempt_key(request: Request, username: str) -> str:
    client = request.client.host if request.client else "unknown"
    identity = f"{client}\0{username.lower()}".encode()
    return f"login-attempt:{hashlib.sha256(identity).hexdigest()}"


async def _enforce_login_rate_limit(request: Request, username: str) -> None:
    max_attempts = _login_max_attempts()
    window_seconds = _login_window_seconds()
    if max_attempts <= 0:
        return
    try:
        count = await get_state_store().increment(
            _login_attempt_key(request, username), ttl=window_seconds
        )
    except Exception:
        # Availability over throttling: never take password login down when
        # the coordination store is unavailable.
        logger.exception("Unable to update login rate limiter")
        return
    if count > max_attempts:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many login attempts",
            headers={"Retry-After": str(window_seconds)},
        )


async def _clear_login_rate_limit(request: Request, username: str) -> None:
    try:
        await get_state_store().delete(_login_attempt_key(request, username))
    except Exception:
        pass


def _supports_scheduled_tasks(data_layer: Optional[BaseDataLayer]) -> bool:
    if data_layer is None:
        return False
    return all(
        callable(getattr(data_layer, method, None))
        and getattr(type(data_layer), method, None)
        is not getattr(BaseDataLayer, method)
        for method in _SCHEDULED_TASK_METHODS
    )


_PROMPT_GALLERY_METHODS = (
    "create_prompt",
    "list_prompts",
    "get_prompt",
    "update_prompt",
    "delete_prompt",
)


def _overrides_base_method(data_layer: BaseDataLayer, method: str) -> bool:
    """Return whether a layer really implements a base method.

    Check the class, not the instance: mocks carrying a spec expose callable
    attributes but have not implemented anything.
    """
    implementation = getattr(type(data_layer), method, None)
    return callable(implementation) and implementation is not getattr(
        BaseDataLayer, method, None
    )


def _supports_prompt_gallery(data_layer: Optional[BaseDataLayer]) -> bool:
    """Return whether a data layer implements all prompt gallery operations."""
    if data_layer is None:
        return False

    return all(
        _overrides_base_method(data_layer, method) for method in _PROMPT_GALLERY_METHODS
    )


_PROMPT_VERSION_METHODS = (
    "list_prompt_versions",
    "get_prompt_version",
    "list_prompt_updates",
    "ack_prompt_update",
)


def _supports_prompt_versioning(data_layer: Optional[BaseDataLayer]) -> bool:
    """Return whether a data layer stores immutable prompt versions and notices."""
    if data_layer is None:
        return False
    return all(
        _overrides_base_method(data_layer, method) for method in _PROMPT_VERSION_METHODS
    )


_SKILL_LIBRARY_METHODS = (
    "create_skill",
    "list_skills",
    "get_skill",
    "update_skill",
    "delete_skill",
)


def _supports_skill_library(data_layer: Optional[BaseDataLayer]) -> bool:
    """Return whether a data layer implements per-user skill persistence."""
    if data_layer is None:
        return False
    return all(
        _overrides_base_method(data_layer, method) for method in _SKILL_LIBRARY_METHODS
    )


_SKILL_VERSION_METHODS = ("list_prompt_versions", "get_prompt_version")


def _supports_skill_versions(data_layer: Optional[BaseDataLayer]) -> bool:
    """Return whether a layer can read the immutable version store."""
    if data_layer is None:
        return False
    return all(
        _overrides_base_method(data_layer, method) for method in _SKILL_VERSION_METHODS
    )


_SKILL_SHARING_METHODS = (
    "get_shared_skill",
    "list_skill_updates",
    "ack_skill_update",
)


def _supports_skill_sharing(data_layer: Optional[BaseDataLayer]) -> bool:
    """Return whether a layer stores shared skills, versions and notices."""
    if not _supports_skill_library(data_layer) or not _supports_skill_versions(
        data_layer
    ):
        return False
    assert data_layer is not None
    return all(
        _overrides_base_method(data_layer, method) for method in _SKILL_SHARING_METHODS
    )


def _supports_delete_all_threads(data_layer: Optional[BaseDataLayer]) -> bool:
    """Return whether a data layer overrides bulk thread deletion."""
    if data_layer is None:
        return False

    method = getattr(type(data_layer), "delete_all_threads", None)
    return callable(method) and method is not BaseDataLayer.delete_all_threads


def _thread_grants_active(data_layer: Optional[BaseDataLayer]) -> bool:
    """Named thread sharing needs the flag, login, and a capable data layer."""
    return bool(
        get_config().features.thread_grants
        and require_login()
        and data_layer is not None
        and getattr(data_layer, "thread_grants_supported", False)
    )


def _no_store(response: Response) -> Response:
    """Caller-varying thread responses must never be cached by a shared cache."""
    response.headers["Cache-Control"] = "private, no-store"
    return response


@asynccontextmanager
async def _mutation_lock(key: str, label: str):
    """Serialize one stateful HTTP mutation and map contention to HTTP 409."""
    try:
        async with get_state_store().lock(key, ttl=10, wait=5):
            yield
    except LockNotAcquired as exc:
        raise HTTPException(status_code=409, detail=f"{label} is busy; retry") from exc


@asynccontextmanager
async def _mutation_locks(keys: List[str], label: str):
    """Acquire related mutation locks in a stable order across workers."""
    async with AsyncExitStack() as stack:
        for key in sorted(set(keys)):
            await stack.enter_async_context(_mutation_lock(key, label))
        yield


@asynccontextmanager
async def _locked_pinned_source(
    data_layer: BaseDataLayer,
    user_id: str,
    copy_id: str,
    *,
    skill: bool,
):
    """Re-read a pinned copy and its source while both mutation locks are held."""
    label = "Skill" if skill else "Prompt"
    prefix = "skill-mutation" if skill else "prompt-mutation"
    while True:
        if skill:
            initial = await _dl_skill(data_layer.get_skill(copy_id, user_id))
        else:
            initial = await _dl_prompt(data_layer.get_prompt(copy_id))
        if not initial or initial["userId"] != user_id:
            raise HTTPException(status_code=404, detail=f"{label} not found")
        initial_source_id = initial.get("sourcePromptId")
        if not initial_source_id:
            raise _prompt_error(
                409, "not_pinned", f"This {label.lower()} is not pinned to a source"
            )

        async with _mutation_locks(
            [f"{prefix}:{copy_id}", f"{prefix}:{initial_source_id}"], label
        ):
            if skill:
                copy = await _dl_skill(data_layer.get_skill(copy_id, user_id))
            else:
                copy = await _dl_prompt(data_layer.get_prompt(copy_id))
            if not copy or copy["userId"] != user_id:
                raise HTTPException(status_code=404, detail=f"{label} not found")
            source_id = copy.get("sourcePromptId")
            if not source_id:
                raise _prompt_error(
                    409, "not_pinned", f"This {label.lower()} is not pinned to a source"
                )
            if source_id != initial_source_id:
                continue

            if skill:
                source = await _dl_skill(data_layer.get_shared_skill(source_id))
                available = bool(source)
            else:
                source = await _dl_prompt(data_layer.get_prompt(source_id))
                available = bool(source and source.get("isShared"))
            if not available:
                raise _prompt_error(
                    409,
                    "source_unavailable",
                    f"The source {label.lower()} is no longer available",
                )
            yield copy, source
        return


def _require_session_principal(
    session: "WebsocketSession",
    current_user: Optional[User],
    *,
    status_code: int = 401,
    detail: str = "You are not authorized to use this session",
) -> None:
    """Bind authenticated HTTP calls to the session's persisted generation."""
    if current_user is None:
        return
    if not _same_principal(session.user, current_user):
        raise HTTPException(status_code=status_code, detail=detail)


async def _get_user_id(current_user: GenericUser, data_layer: "BaseDataLayer") -> str:
    """Return the persisted user id, looking it up when current_user is an unpersisted User."""
    if isinstance(current_user, PersistedUser):
        return current_user.id
    if current_user is None:
        if require_login():
            raise HTTPException(status_code=401, detail="Unauthorized")
        # No-auth mode: use a stable anonymous user ID so prompt gallery works.
        return "anonymous"
    persisted = await data_layer.get_user(identifier=current_user.identifier)
    if not persisted:
        raise HTTPException(status_code=401, detail="Unauthorized")
    return persisted.id


def _require_authenticated_sharing(current_user: GenericUser) -> None:
    """Sharing needs a real identity; the no-auth anonymous user has none."""
    if current_user is None:
        raise HTTPException(
            status_code=403,
            detail="Sharing requires an authenticated user",
        )


def _prompt_gallery_enabled() -> None:
    """Raise 400 when the feature is disabled, to keep guards DRY."""
    if not get_config().features.prompt_gallery:
        raise HTTPException(
            status_code=400, detail="Prompt gallery feature is not enabled"
        )


async def _dl_prompt(coro: Any) -> Any:
    """Await a prompt data-layer call; map typed errors to HTTP responses."""
    try:
        return await coro
    except NotImplementedError as exc:
        raise HTTPException(
            status_code=501,
            detail=str(exc) or "Prompt gallery is not supported by this data layer",
        ) from exc
    except PromptValidationError as exc:
        raise HTTPException(
            status_code=422,
            detail={"code": "validation_error", "message": str(exc)},
        ) from exc
    except PromptTitleTooLarge as exc:
        raise HTTPException(
            status_code=413,
            detail={"code": "title_too_large", "message": str(exc)},
        ) from exc
    except PromptDiffTooLarge as exc:
        raise HTTPException(
            status_code=413,
            detail={"code": "diff_too_large", "message": str(exc)},
        ) from exc
    except PromptContentTooLarge as exc:
        raise HTTPException(
            status_code=413,
            detail={"code": "content_too_large", "message": str(exc)},
        ) from exc
    except PromptVersionLimitReached as exc:
        raise HTTPException(
            status_code=409,
            detail={"code": "version_limit_reached", "message": str(exc)},
        ) from exc
    except PromptVersionConflict as exc:
        raise HTTPException(
            status_code=409,
            detail={"code": exc.code, "message": str(exc)},
        ) from exc
    except PromptVersionError as exc:
        raise HTTPException(
            status_code=409,
            detail={"code": exc.code, "message": str(exc)},
        ) from exc


def _prompt_error(status_code: int, code: str, message: str) -> HTTPException:
    return HTTPException(
        status_code=status_code, detail={"code": code, "message": message}
    )


def _get_ws_session(session_id: str) -> "WebsocketSession":
    """Return the session or 404; an unknown id is caller input, not a fault."""

    import chainlit.server as server_mod

    session = server_mod.WebsocketSession.get_by_id(session_id)
    if session is None:
        raise HTTPException(status_code=404, detail="Session not found")
    return session


async def _dl_skill(coro: Any) -> Any:
    """Await a skills data-layer call; map typed errors to HTTP responses."""
    try:
        return await coro
    except NotImplementedError as exc:
        raise HTTPException(
            status_code=501,
            detail=str(exc) or "Skills are not supported by this data layer",
        ) from exc
    except PromptValidationError as exc:
        raise HTTPException(
            status_code=422,
            detail={"code": "validation_error", "message": str(exc)},
        ) from exc
    except PromptTitleTooLarge as exc:
        raise HTTPException(
            status_code=413,
            detail={"code": "title_too_large", "message": str(exc)},
        ) from exc
    except PromptDiffTooLarge as exc:
        raise HTTPException(
            status_code=413,
            detail={"code": "diff_too_large", "message": str(exc)},
        ) from exc
    except PromptContentTooLarge as exc:
        raise HTTPException(
            status_code=413,
            detail={"code": "content_too_large", "message": str(exc)},
        ) from exc
    except PromptVersionLimitReached as exc:
        raise HTTPException(
            status_code=409,
            detail={"code": "version_limit_reached", "message": str(exc)},
        ) from exc
    except SkillNameConflict as exc:
        raise HTTPException(
            status_code=409,
            detail={"code": "name_taken", "message": str(exc)},
        ) from exc
    except PromptVersionError as exc:
        raise HTTPException(
            status_code=409,
            detail={"code": exc.code, "message": str(exc)},
        ) from exc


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


def _same_principal(one: Optional[User], other: Optional[User]) -> bool:
    """Compare the persisted generation when both sides know it."""
    if one is None or other is None:
        return False
    if isinstance(one, PersistedUser) and isinstance(other, PersistedUser):
        return one.id == other.id and one.createdAt == other.createdAt
    return one.identifier == other.identifier


_MULTIPART_OVERHEAD_BYTES = 2 * 1024 * 1024


class _BodyTooLarge(HTTPException):
    def __init__(self) -> None:
        super().__init__(status_code=413, detail="Request body too large")


def _bounded_receive(receive: Receive, max_bytes: int) -> Receive:
    """Count streamed body bytes and reject before an extra chunk is delivered."""
    received = 0

    async def limited_receive() -> Dict[str, Any]:
        nonlocal received
        message = await receive()
        if message["type"] == "http.request":
            received += len(message.get("body", b""))
            if received > max_bytes:
                raise _BodyTooLarge
        return dict(message)

    return limited_receive
