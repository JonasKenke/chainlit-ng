"""Thread elements, rename/share/delete, grants and bulk-delete routes."""

import json
import time
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import asdict
from typing import TYPE_CHECKING, Optional, cast

from fastapi import APIRouter, HTTPException, Request
from pydantic import ValidationError
from starlette.responses import JSONResponse

from chainlit.approval import (
    clear_thread_deleted,
    mark_thread_deleted,
)
from chainlit.data.acl import (
    MAX_THREAD_GRANTS_PER_THREAD,
    ThreadAccess,
)
from chainlit.data.base import BaseDataLayer
from chainlit.logger import logger
from chainlit.types import (
    CreateThreadGrantRequest,
    DeleteThreadRequest,
    ElementRequest,
    ShareThreadRequest,
    ThreadGrant,
    UpdateThreadRequest,
)
from chainlit.user import User
from chainlit.utils import utc_now

if TYPE_CHECKING:
    from chainlit.element import CustomElement, ElementDict
from chainlit.origin_guard import _require_same_origin
from chainlit.route_helpers import (
    UserParam,
    _get_user_id,
    _get_ws_session,
    _mutation_lock,
    _no_store,
    _require_session_principal,
    _supports_delete_all_threads,
    get_data_layer,
)
from chainlit.session import WebsocketSession
from chainlit.state_store import LockNotAcquired


def _websocket_session_cls():
    import chainlit.server as server_mod

    return server_mod.WebsocketSession


async def is_thread_author(user_id: str, thread_id: str) -> bool:
    import chainlit.server as server_mod

    return await server_mod.is_thread_author(user_id, thread_id)


async def _require_owner_or_404(*args, **kwargs):
    import chainlit.server as server_mod

    return await server_mod._require_owner_or_404(*args, **kwargs)


async def authorize_thread_read(*args, **kwargs):
    import chainlit.server as server_mod

    return await server_mod.authorize_thread_read(*args, **kwargs)


async def clear_persisted_thread_deleted(*args, **kwargs):
    import chainlit.server as server_mod

    return await server_mod.clear_persisted_thread_deleted(*args, **kwargs)


async def persist_thread_deleted(*args, **kwargs):
    import chainlit.server as server_mod

    return await server_mod.persist_thread_deleted(*args, **kwargs)


async def supersede_thread_approvals(*args, **kwargs):
    import chainlit.server as server_mod

    return await server_mod.supersede_thread_approvals(*args, **kwargs)


def managed_thread_ids_for(*args, **kwargs):
    import chainlit.server as server_mod

    return server_mod.managed_thread_ids_for(*args, **kwargs)


def thread_metadata_lock(*args, **kwargs):
    import chainlit.server as server_mod

    return server_mod.thread_metadata_lock(*args, **kwargs)


def _thread_grants_layer():
    import chainlit.server as server_mod

    return server_mod._thread_grants_layer()


def shared_managed_thread_ids(*args, **kwargs):
    import chainlit.server as server_mod

    return server_mod.shared_managed_thread_ids(*args, **kwargs)


def _cfg():
    import chainlit.server as server_mod

    return server_mod.config


def _default_thread_grants_layer() -> BaseDataLayer:
    """Grant routes: 400 without a layer, 404 while off, 501 without support."""
    data_layer = get_data_layer()
    if not data_layer:
        raise HTTPException(status_code=400, detail="Data persistence is not enabled")
    if not _cfg().features.thread_grants:
        raise HTTPException(status_code=404, detail="Thread not found")
    if not getattr(data_layer, "thread_grants_supported", False):
        raise HTTPException(
            status_code=501,
            detail="Thread grants are not supported by the data layer",
        )
    return data_layer


def _sanitize_custom_element(element_dict: "ElementDict") -> "CustomElement":
    from chainlit.element import CustomElement

    return CustomElement(
        id=element_dict["id"],
        for_id=element_dict.get("forId") or "",
        thread_id=element_dict.get("threadId") or "",
        name=element_dict["name"],
        props=element_dict.get("props") or {},
        display=element_dict["display"],
        auto_expand=element_dict.get("autoExpand", True),
    )


async def _authorize_custom_element(
    session: "WebsocketSession",
    element: "CustomElement",
    current_user: Optional[User],
) -> None:
    """Reject mutations of elements that are not in the caller's session thread."""
    data_layer = get_data_layer()
    if not data_layer or not current_user:
        return

    if not await data_layer.get_element(session.thread_id, element.id):
        # Element writes are queued until the first user message, so a new
        # element may not have a row yet. The data layer still scopes the
        # write to the session thread.
        if not session.has_first_interaction:
            return
        raise HTTPException(status_code=404, detail="Element not found")

    await is_thread_author(current_user.identifier, session.thread_id)


@asynccontextmanager
async def _thread_grant_mutation_lock(thread_id: str, data_layer: BaseDataLayer):
    """Order grant changes against each other and clear-all-threads deletion."""
    async with AsyncExitStack() as stack:
        await stack.enter_async_context(
            _mutation_lock(f"thread-grants:{thread_id}", "Thread grants")
        )
        if _supports_delete_all_threads(data_layer):
            await stack.enter_async_context(
                _mutation_lock("thread-grants:bulk-delete", "Thread grants")
            )
        yield


async def delete_thread(
    request: Request,
    payload: DeleteThreadRequest,
    current_user: UserParam,
):
    """Delete a thread."""

    data_layer = get_data_layer()

    if not data_layer:
        raise HTTPException(status_code=400, detail="Data persistence is not enabled")

    if not current_user:
        raise HTTPException(status_code=401, detail="Unauthorized")

    thread_id = payload.threadId

    await is_thread_author(current_user.identifier, thread_id)

    try:
        async with thread_metadata_lock(thread_id):
            await supersede_thread_approvals(thread_id)
            mark_thread_deleted(thread_id)
            try:
                await persist_thread_deleted(thread_id)
                await data_layer.delete_thread(thread_id)
            except Exception:
                clear_thread_deleted(thread_id)
                await clear_persisted_thread_deleted(thread_id)
                raise
    except LockNotAcquired as exc:
        raise HTTPException(status_code=409, detail="Thread is busy; retry") from exc

    for session in _websocket_session_cls().sessions_for_thread(thread_id):
        await session.invalidate_thread()
    return JSONResponse(content={"success": True})


def register(router: APIRouter) -> None:
    """Mount thread/element/grant routes on the private router."""

    @router.get("/project/thread/{thread_id}/element/{element_id}")
    async def get_thread_element(
        request: Request,
        thread_id: str,
        element_id: str,
        current_user: UserParam,
    ):
        """Get a specific thread element."""
        data_layer = get_data_layer()

        if not data_layer:
            raise HTTPException(
                status_code=400, detail="Data persistence is not enabled"
            )

        if not current_user:
            raise HTTPException(status_code=401, detail="Unauthorized")

        access = await authorize_thread_read(
            thread_id, current_user, data_layer=data_layer
        )
        if access in (ThreadAccess.MISSING, ThreadAccess.OWNERLESS):
            raise HTTPException(status_code=404, detail="Thread not found")
        if access not in (ThreadAccess.OWNER, ThreadAccess.SHARED):
            raise HTTPException(status_code=404, detail="Thread not found")

        res = await data_layer.get_element(thread_id, element_id)
        if res is None:
            raise HTTPException(status_code=404, detail="Element not found")
        # Storage ids are not needed by any renderer and must not reach named
        # share readers (or the owner's browser).
        res = {
            key: value
            for key, value in res.items()
            if key not in ("PK", "SK", "objectKey")
        }
        return _no_store(JSONResponse(content=res))

    @router.put("/project/element")
    async def update_thread_element(
        payload: ElementRequest,
        current_user: UserParam,
    ):
        """Update a specific thread element."""

        from chainlit.context import init_ws_context
        from chainlit.element import ElementDict

        session = _get_ws_session(payload.sessionId)
        context = init_ws_context(session)

        element_dict = cast(ElementDict, payload.element)

        try:
            if element_dict["type"] != "custom":
                return {"success": False}

            element = _sanitize_custom_element(element_dict)
        except (KeyError, TypeError, ValidationError) as exc:
            raise HTTPException(
                status_code=422, detail="Invalid element payload"
            ) from exc

        _require_session_principal(
            session,
            current_user,
            detail="You are not authorized to update elements for this session",
        )

        # The session thread is server-side state; the body's threadId is not
        # trusted for authorization.
        element.thread_id = context.session.thread_id
        await _authorize_custom_element(session, element, current_user)

        await element.update()

        return {"success": True}

    @router.delete("/project/element")
    async def delete_thread_element(
        payload: ElementRequest,
        current_user: UserParam,
    ):
        """Delete a specific thread element."""

        from chainlit.context import init_ws_context
        from chainlit.element import ElementDict

        session = _get_ws_session(payload.sessionId)
        context = init_ws_context(session)

        element_dict = cast(ElementDict, payload.element)

        try:
            if element_dict["type"] != "custom":
                return {"success": False}

            element = _sanitize_custom_element(element_dict)
        except (KeyError, TypeError, ValidationError) as exc:
            raise HTTPException(
                status_code=422, detail="Invalid element payload"
            ) from exc

        _require_session_principal(
            session,
            current_user,
            detail="You are not authorized to remove elements for this session",
        )

        # The session thread is server-side state; the body's threadId is not
        # trusted for authorization.
        element.thread_id = context.session.thread_id
        await _authorize_custom_element(session, element, current_user)

        await element.remove()

        return {"success": True}

    @router.put("/project/thread")
    async def rename_thread(
        request: Request,
        payload: UpdateThreadRequest,
        current_user: UserParam,
    ):
        """Rename a thread."""

        data_layer = get_data_layer()

        if not data_layer:
            raise HTTPException(
                status_code=400, detail="Data persistence is not enabled"
            )

        if not current_user:
            raise HTTPException(status_code=401, detail="Unauthorized")

        thread_id = payload.threadId

        await is_thread_author(current_user.identifier, thread_id)

        await data_layer.update_thread(thread_id, name=payload.name)

        return JSONResponse(content={"success": True})

    @router.put("/project/thread/share")
    async def share_thread(
        request: Request,
        payload: ShareThreadRequest,
        current_user: UserParam,
    ):
        """Share or un-share a thread (author only)."""

        data_layer = get_data_layer()

        if not data_layer:
            raise HTTPException(
                status_code=400, detail="Data persistence is not enabled"
            )

        if not current_user:
            raise HTTPException(status_code=401, detail="Unauthorized")

        thread_id = payload.threadId

        await is_thread_author(current_user.identifier, thread_id)

        # Fetch current thread and metadata, then toggle is_shared
        thread = await data_layer.get_thread(thread_id=thread_id)
        metadata = (thread.get("metadata") if thread else {}) or {}
        if isinstance(metadata, str):
            try:
                metadata = json.loads(metadata)
            except Exception:
                metadata = {}
        if not isinstance(metadata, dict):
            metadata = {}

        metadata = dict(metadata)
        is_shared = bool(payload.isShared)
        metadata["is_shared"] = is_shared
        if is_shared:
            metadata["shared_at"] = utc_now()
        else:
            metadata.pop("shared_at", None)
        try:
            await data_layer.update_thread(thread_id=thread_id, metadata=metadata)
            logger.debug(
                "[share_thread] updated metadata for thread=%s to %s",
                thread_id,
                metadata,
            )
        except Exception as e:
            logger.exception("[share_thread] update_thread failed: %s", e)
            raise

        return JSONResponse(content={"success": True})

    router.delete("/project/thread")(delete_thread)

    @router.get("/project/thread/{thread_id}/grants")
    async def list_thread_grants(
        request: Request,
        thread_id: str,
        current_user: UserParam,
    ):
        """List the read grants of a thread (owner only)."""
        data_layer = _thread_grants_layer()

        if not current_user:
            raise HTTPException(status_code=401, detail="Unauthorized")

        await _require_owner_or_404(thread_id, current_user)

        grants = await data_layer.list_thread_grants(thread_id)
        return _no_store(JSONResponse(content=[asdict(grant) for grant in grants]))

    @router.post("/project/thread/{thread_id}/grants")
    async def create_thread_grant(
        request: Request,
        thread_id: str,
        payload: CreateThreadGrantRequest,
        current_user: UserParam,
    ):
        """Grant read access to one identifier (owner only, idempotent)."""
        data_layer = _thread_grants_layer()

        if not current_user:
            raise HTTPException(status_code=401, detail="Unauthorized")

        _require_same_origin(request)

        async with _thread_grant_mutation_lock(thread_id, data_layer):
            await _require_owner_or_404(thread_id, current_user)

            if payload.grantee == current_user.identifier:
                raise HTTPException(
                    status_code=400, detail="Cannot grant a thread to its owner"
                )

            # Quiet lookup: the grant path must not log the grantee identifier.
            grantee = await data_layer.get_user_for_acl(payload.grantee)
            if not grantee or not getattr(grantee, "createdAt", None):
                # Same body as a created grant: no one-request existence oracle.
                return _no_store(JSONResponse(content={"success": True}))

            current_user_id = getattr(current_user, "id", None)
            if current_user_id is not None and grantee.id == current_user_id:
                raise HTTPException(
                    status_code=400, detail="Cannot grant a thread to its owner"
                )

            grants = await data_layer.list_thread_grants(thread_id)
            if any(grant.grantee_user_id == grantee.id for grant in grants):
                return _no_store(JSONResponse(content={"success": True}))
            if len(grants) >= MAX_THREAD_GRANTS_PER_THREAD:
                raise HTTPException(
                    status_code=409, detail="Thread grant limit reached"
                )

            await data_layer.create_thread_grant(
                ThreadGrant(
                    thread_id=thread_id,
                    grantee_user_id=grantee.id,
                    grantee_user_created_at=grantee.createdAt,
                    grantee_identifier=grantee.identifier,
                    granted_by_user_id=current_user_id or current_user.identifier,
                    granted_at=utc_now(),
                )
            )
            return _no_store(JSONResponse(content={"success": True}))

    @router.delete("/project/thread/{thread_id}/grants/{grantee_user_id}")
    async def delete_thread_grant(
        request: Request,
        thread_id: str,
        grantee_user_id: str,
        current_user: UserParam,
    ):
        """Revoke a read grant (owner only, idempotent)."""
        data_layer = _thread_grants_layer()

        if not current_user:
            raise HTTPException(status_code=401, detail="Unauthorized")

        _require_same_origin(request)
        async with _thread_grant_mutation_lock(thread_id, data_layer):
            await _require_owner_or_404(thread_id, current_user)
            await data_layer.delete_thread_grant(thread_id, grantee_user_id)
            return _no_store(JSONResponse(content={"success": True}))

    @router.delete("/project/threads")
    async def delete_user_threads(current_user: UserParam):
        """Delete all threads owned by the current user."""

        if not current_user:
            raise HTTPException(status_code=401, detail="Unauthorized")

        data_layer = get_data_layer()

        if not data_layer:
            raise HTTPException(
                status_code=400, detail="Data persistence is not enabled"
            )

        identifier = current_user.identifier
        user_id = await _get_user_id(current_user, data_layer)
        start = time.perf_counter()

        async with _mutation_lock("thread-grants:bulk-delete", "Thread grants"):
            from chainlit.types import Pagination, ThreadFilter

            pending_thread_ids = managed_thread_ids_for(
                identifier
            ) | await shared_managed_thread_ids(identifier)
            thread_ids = set(pending_thread_ids)
            try:
                cursor: Optional[str] = None
                while True:
                    page = await data_layer.list_threads(
                        Pagination(first=100, cursor=cursor),
                        ThreadFilter(userId=user_id),
                    )
                    for item in page.data:
                        owner = await data_layer.get_thread_owner(item["id"])
                        if owner is not None and str(owner.user_id) == str(user_id):
                            thread_ids.add(item["id"])
                    if not page.pageInfo.hasNextPage or not page.pageInfo.endCursor:
                        break
                    cursor = page.pageInfo.endCursor
            except (AttributeError, NotImplementedError):
                # Legacy custom layers may implement bulk deletion without the
                # enumeration API. Managed approvals and live sessions still get
                # tombstones; the layer remains responsible for its own ownership.
                logger.debug(
                    "Thread enumeration unavailable for bulk deletion", exc_info=True
                )

            # Invalidate even a just-created thread that has no persisted row yet.
            session_thread_ids = {
                session.thread_id
                for session in _websocket_session_cls().sessions_for_user(identifier)
                if session.thread_id
            }
            for thread_id in thread_ids:
                await supersede_thread_approvals(thread_id)
                mark_thread_deleted(thread_id)
            try:
                for thread_id in thread_ids:
                    await persist_thread_deleted(thread_id)
                deleted = await data_layer.delete_all_threads(user_id)
            except NotImplementedError as exc:
                for thread_id in thread_ids:
                    clear_thread_deleted(thread_id)
                    await clear_persisted_thread_deleted(thread_id)
                raise HTTPException(
                    status_code=501,
                    detail=str(exc)
                    or "Bulk thread deletion is not supported by this data layer",
                ) from exc
            except Exception:
                for thread_id in thread_ids:
                    clear_thread_deleted(thread_id)
                    await clear_persisted_thread_deleted(thread_id)
                raise

            sessions = {
                id(session): session
                for thread_id in thread_ids | session_thread_ids
                for session in _websocket_session_cls().sessions_for_thread(thread_id)
            }
            for session in sessions.values():
                try:
                    await session.invalidate_thread()
                except Exception:
                    logger.warning(
                        "Unable to invalidate socket session for deleted thread",
                        exc_info=True,
                    )

            duration_ms = round((time.perf_counter() - start) * 1000, 2)
            logger.info(
                "Deleted %s threads for user %s in %sms",
                deleted,
                identifier,
                duration_ms,
            )
            return JSONResponse(content={"success": True, "deleted": deleted})
