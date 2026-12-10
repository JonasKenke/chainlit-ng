"""Settings, feedback, thread listing, scheduled tasks and public misc routes."""

import glob
import mimetypes
import os
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, cast

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import FileResponse
from starlette.responses import JSONResponse

from chainlit._utils import is_path_inside
from chainlit.data.acl import ThreadAccess
from chainlit.data.base import BaseDataLayer
from chainlit.logger import logger
from chainlit.markdown import get_markdown_str
from chainlit.route_helpers import (
    GenericUser,
    UserParam,
    _no_store,
    _supports_delete_all_threads,
    _supports_prompt_gallery,
    _supports_prompt_versioning,
    _supports_skill_library,
    _supports_skill_sharing,
    get_data_layer,
    require_login,
)
from chainlit.routes_auth import _language_pattern
from chainlit.scheduled_task import (
    next_run_at,
    validate_cron,
    validate_timezone,
)
from chainlit.static_files import _resolve_selected_static_file
from chainlit.types import (
    CreateScheduledTaskRequest,
    DeleteFeedbackRequest,
    GetThreadsRequest,
    ScheduledTaskDict,
    Theme,
    UpdateFeedbackRequest,
    UpdateScheduledTaskRequest,
)
from chainlit.user import PersistedUser, User
from chainlit.utils import utc_now


def _supports_scheduled_tasks(data_layer: BaseDataLayer) -> bool:
    import chainlit.server as server_mod

    return server_mod._supports_scheduled_tasks(data_layer)


def _build_dir() -> str:
    import chainlit.server as server_mod

    return server_mod.build_dir


def _websocket_session_cls():
    import chainlit.server as server_mod

    return server_mod.WebsocketSession


def _same_principal(one, other) -> bool:
    import chainlit.server as server_mod

    return server_mod._same_principal(one, other)


async def authorize_thread_read(*args, **kwargs):
    import chainlit.server as server_mod

    return await server_mod.authorize_thread_read(*args, **kwargs)


def _thread_grants_active(*args, **kwargs):
    import chainlit.server as server_mod

    return server_mod._thread_grants_active(*args, **kwargs)


def get_configuration(*args, **kwargs):
    import chainlit.server as server_mod

    return server_mod.get_configuration(*args, **kwargs)


async def live_interaction_ids(*args, **kwargs):
    import chainlit.server as server_mod

    return await server_mod.live_interaction_ids(*args, **kwargs)


def public_thread(*args, **kwargs):
    import chainlit.server as server_mod

    return server_mod.public_thread(*args, **kwargs)


def validate_prompt(*args, **kwargs):
    import chainlit.server as server_mod

    return server_mod.validate_prompt(*args, **kwargs)


def _app_root() -> str:
    import chainlit.server as server_mod

    return server_mod.APP_ROOT


def _cfg():
    import chainlit.server as server_mod

    return server_mod.config


def _feedback_gate_active(data_layer: BaseDataLayer) -> bool:
    """Whether feedback mutations are owner-gated; 403 if the layer cannot.

    With login enabled, a capable data layer always enforces ownership. The
    thread-grants flag no longer decides this: otherwise every authenticated
    caller could update or delete another user's feedback by id. Anonymous
    (no-login) deployments keep the legacy behavior because they have no
    principal to compare.
    """
    if not getattr(data_layer, "feedback_authorization_supported", False):
        if _thread_grants_active(data_layer):
            raise HTTPException(
                status_code=403,
                detail="Feedback authorization is not supported by the data layer",
            )
        # Legacy/custom layers: still gate authenticated callers through the
        # thread-author check. Existing feedback ids fail closed in
        # _authorize_feedback_update because the row lookup is unsupported.
        return require_login()
    return require_login()


async def _authorize_feedback_update(
    update: UpdateFeedbackRequest,
    current_user: Optional[User],
    data_layer: BaseDataLayer,
) -> None:
    """Owner-gate a feedback write by the feedback's own thread and step."""
    session = _websocket_session_cls().get_by_id(update.sessionId)
    if session is None or not _same_principal(session.user, current_user):
        raise HTTPException(status_code=403, detail="Session does not match the caller")

    feedback = update.feedback
    if feedback.threadId is None:
        raise HTTPException(status_code=404, detail="Thread not found")

    access = await authorize_thread_read(
        feedback.threadId, current_user, data_layer=data_layer
    )
    if access != ThreadAccess.OWNER:
        raise HTTPException(status_code=404, detail="Thread not found")

    try:
        belongs = await data_layer.step_belongs_to_thread(
            feedback.threadId, feedback.forId
        )
    except Exception:
        belongs = False
    if not belongs:
        raise HTTPException(status_code=404, detail="Thread not found")

    if feedback.id is None:
        return

    try:
        lookup = await data_layer.get_feedback_thread_id(feedback.id)
    except Exception:
        raise HTTPException(status_code=404, detail="Thread not found")
    if lookup is not None and lookup.status == "not_found":
        return
    if (
        lookup is not None
        and lookup.status == "found"
        and lookup.thread_id
        and lookup.thread_id == feedback.threadId
    ):
        return
    raise HTTPException(status_code=404, detail="Thread not found")


async def _can_delete_feedback(
    feedback_id: str,
    current_user: Optional[User],
    data_layer: BaseDataLayer,
) -> bool:
    """Delete only a row whose thread resolves and whose owner is the caller."""
    try:
        lookup = await data_layer.get_feedback_thread_id(feedback_id)
    except Exception:
        return False
    if lookup is None or lookup.status != "found" or not lookup.thread_id:
        return False
    return (
        await authorize_thread_read(
            lookup.thread_id, current_user, data_layer=data_layer
        )
        == ThreadAccess.OWNER
    )


def _scheduled_feature_enabled() -> None:
    if not _cfg().features.prompt_scheduling:
        raise HTTPException(
            status_code=400, detail="Prompt scheduling feature is not enabled"
        )


async def _scheduled_user_id(
    current_user: GenericUser, data_layer: BaseDataLayer
) -> str:
    if current_user is None:
        raise HTTPException(status_code=401, detail="Unauthorized")
    persisted = await data_layer.get_user(identifier=current_user.identifier)
    if not persisted or (
        isinstance(current_user, PersistedUser) and persisted.id != current_user.id
    ):
        raise HTTPException(status_code=401, detail="Unauthorized")
    return persisted.id


async def _scheduled_layer(current_user: GenericUser) -> tuple[BaseDataLayer, str]:
    _scheduled_feature_enabled()
    if current_user is None:
        raise HTTPException(status_code=401, detail="Unauthorized")
    data_layer = get_data_layer()
    if data_layer is None:
        raise HTTPException(status_code=400, detail="Data persistence is not enabled")
    if not _supports_scheduled_tasks(data_layer):
        raise HTTPException(
            status_code=501,
            detail="Prompt scheduling is not supported by this data layer",
        )
    return data_layer, await _scheduled_user_id(current_user, data_layer)


_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def _validate_hook_input_value(
    hook_name: str, field: Dict[str, Any], value: Any
) -> None:
    field_type = field["type"]
    if value == "" and not field.get("required"):
        return
    if field_type == "text":
        valid = isinstance(value, str)
    elif field_type == "email":
        valid = isinstance(value, str) and bool(_EMAIL_RE.match(value))
    elif field_type == "number":
        valid = isinstance(value, (int, float)) and not isinstance(value, bool)
    elif field_type == "boolean":
        valid = isinstance(value, bool)
    else:  # select
        valid = value in (field.get("options") or [])
    if not valid:
        raise HTTPException(
            status_code=422,
            detail=f"Invalid value for input {field['name']} of after-hook {hook_name}",
        )


def _merge_after_hook_inputs(
    existing: Optional[Dict[str, Any]], new: Optional[Dict[str, Any]]
) -> Dict[str, Any]:
    """Merge stored per-hook inputs with newly provided values (per hook)."""
    merged: Dict[str, Any] = {}
    for source in (existing or {}, new or {}):
        if not isinstance(source, dict):
            continue
        for hook_name, values in source.items():
            if isinstance(values, dict):
                merged[hook_name] = {**(merged.get(hook_name) or {}), **values}
            else:
                merged[hook_name] = values
    return merged


def _validate_after_hook_inputs(hooks: Optional[List[str]], inputs: Any) -> None:
    """Validate per-hook input values against the registered input schemas."""
    available = _cfg().code.scheduled_task_after_hooks
    selected = set(hooks or [])
    if inputs is None:
        inputs = {}
    if not isinstance(inputs, dict):
        raise HTTPException(
            status_code=422, detail="Invalid scheduled task after-hook inputs"
        )
    for hook_name, values in inputs.items():
        if hook_name not in selected:
            raise HTTPException(
                status_code=422,
                detail=f"Inputs provided for unselected after-hook: {hook_name}",
            )
        if not isinstance(values, dict):
            raise HTTPException(
                status_code=422, detail=f"Invalid inputs for after-hook {hook_name}"
            )
        schema = {
            field["name"]: field
            for field in (available.get(hook_name) or {}).get("inputs", [])
        }
        for field_name, value in values.items():
            field = schema.get(field_name)
            if field is None:
                raise HTTPException(
                    status_code=422,
                    detail=f"Unknown input {field_name} for after-hook {hook_name}",
                )
            _validate_hook_input_value(hook_name, field, value)
    for hook_name in selected:
        schema = (available.get(hook_name) or {}).get("inputs", [])
        provided = inputs.get(hook_name) or {}
        for field in schema:
            if not field.get("required") or field.get("default") is not None:
                continue
            value = provided.get(field["name"])
            if value is None or value == "":
                raise HTTPException(
                    status_code=422,
                    detail=(
                        f"Missing required input {field['name']} "
                        f"for after-hook {hook_name}"
                    ),
                )


async def _validate_scheduled_payload(
    payload: CreateScheduledTaskRequest | UpdateScheduledTaskRequest,
    current_user: GenericUser,
    existing_hooks: Optional[List[str]] = None,
    existing_inputs: Optional[Dict[str, Any]] = None,
) -> None:
    if payload.prompt is not None:
        try:
            validate_prompt(payload.prompt)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
    for value, validator in (
        (payload.cron, validate_cron),
        (payload.timezone, validate_timezone),
    ):
        if value is not None:
            try:
                validator(value)
            except ValueError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
    hooks = payload.afterHooks
    if hooks is not None:
        available = _cfg().code.scheduled_task_after_hooks
        if len(hooks) != len(set(hooks)) or any(
            name not in available for name in hooks
        ):
            raise HTTPException(
                status_code=422, detail="Unknown scheduled task after-hook"
            )
    hook_inputs = getattr(payload, "afterHookInputs", None)
    if hook_inputs is not None and isinstance(hook_inputs, dict):
        merged_hooks = hooks if hooks is not None else (existing_hooks or [])
        for hook_name in hook_inputs:
            if hook_name not in merged_hooks:
                raise HTTPException(
                    status_code=422,
                    detail=f"Inputs provided for unselected after-hook: {hook_name}",
                )
        merged_inputs = _merge_after_hook_inputs(existing_inputs, hook_inputs)
        _validate_after_hook_inputs(
            merged_hooks,
            {
                hook_name: values
                for hook_name, values in merged_inputs.items()
                if hook_name in merged_hooks
            },
        )
    elif hook_inputs is not None:
        raise HTTPException(
            status_code=422, detail="Invalid scheduled task after-hook inputs"
        )
    elif hooks is not None and existing_hooks is not None:
        _validate_after_hook_inputs(
            hooks,
            {
                hook_name: values
                for hook_name, values in (existing_inputs or {}).items()
                if hook_name in hooks
            },
        )
    if payload.chatProfile is not None:
        if not _cfg().code.set_chat_profiles:
            raise HTTPException(status_code=422, detail="Unknown chat profile")
        profiles = await _cfg().code.set_chat_profiles(current_user, None)
        if not any(profile.name == payload.chatProfile for profile in profiles):
            raise HTTPException(status_code=422, detail="Unknown chat profile")
    if payload.model is not None:
        if not _cfg().code.set_scheduled_task_models:
            raise HTTPException(status_code=422, detail="Unknown scheduled task model")
        models = await _cfg().code.set_scheduled_task_models(current_user, None)
        if payload.model not in models:
            raise HTTPException(status_code=422, detail="Unknown scheduled task model")


def register(public_router: APIRouter, router: APIRouter) -> None:
    """Mount misc routes on the public/private routers."""

    @public_router.get("/auth/config")
    async def auth(request: Request):
        return get_configuration()

    @public_router.get("/project/translations")
    async def project_translations(
        language: str = Query(
            default="en-US", description="Language code", pattern=_language_pattern
        ),
    ):
        """Return project translations."""

        # Use configured language if set, otherwise use the language from query
        effective_language = _cfg().ui.language or language

        # Load translation based on the effective language
        translation = _cfg().load_translation(effective_language)

        return JSONResponse(
            content={
                "translation": translation,
            }
        )

    @router.get("/project/settings")
    async def project_settings(
        current_user: UserParam,
        language: str = Query(
            default="en-US", description="Language code", pattern=_language_pattern
        ),
        chat_profile: Optional[str] = Query(
            default=None, description="Current chat profile name"
        ),
    ):
        """Return project settings. This is called by the UI before the establishing the websocket connection."""

        # Use configured language if set, otherwise use the language from query
        effective_language = _cfg().ui.language or language

        # Load the markdown file based on the provided language
        markdown = get_markdown_str(_cfg().root, effective_language)

        chat_profiles = []
        profiles: list[dict] = []
        if _cfg().code.set_chat_profiles:
            chat_profiles = await _cfg().code.set_chat_profiles(
                current_user, effective_language
            )
            if chat_profiles:
                for p in chat_profiles:
                    d = p.to_dict()
                    d.pop("config_overrides", None)
                    profiles.append(d)

        scheduled_models: list[str] = []
        if _cfg().code.set_scheduled_task_models:
            scheduled_models = list(
                dict.fromkeys(
                    await _cfg().code.set_scheduled_task_models(
                        current_user, effective_language
                    )
                )
            )

        starters = []
        if _cfg().code.set_starters:
            s = await _cfg().code.set_starters(current_user, effective_language)
            if s:
                starters = [it.to_dict() for it in s]

        starter_categories = []
        if _cfg().code.set_starter_categories:
            sc = await _cfg().code.set_starter_categories(
                current_user, effective_language, chat_profile
            )
            if sc:
                starter_categories = [it.to_dict() for it in sc]

        data_layer = get_data_layer()

        cfg = _cfg()
        if chat_profile and chat_profiles:
            current_profile = next(
                (p for p in chat_profiles if p.name == chat_profile), None
            )
            if current_profile and getattr(current_profile, "config_overrides", None):
                cfg = _cfg().with_overrides(current_profile.config_overrides)

        scheduled_hooks = [
            {
                "name": name,
                "default": bool(value.get("default", True)),
                "inputs": value.get("inputs", []),
            }
            for name, value in _cfg().code.scheduled_task_after_hooks.items()
        ]
        scheduled_user = False
        if current_user is not None and data_layer:
            persisted = await data_layer.get_user(current_user.identifier)
            scheduled_user = bool(
                persisted
                and (
                    not isinstance(current_user, PersistedUser)
                    or persisted.id == current_user.id
                )
            )

        features_dict = cfg.features.model_dump()
        # Strip sensitive details from MCP server configs — only expose name and
        # type to clients. Read from the *effective* (profile-overridden) cfg:
        # a chat profile can set features.mcp.servers itself, and redacting the
        # base config would serve that profile's command/env/headers verbatim.
        if "mcp" in features_dict and isinstance(
            features_dict["mcp"].get("servers"), list
        ):
            features_dict["mcp"]["servers"] = [
                {"name": s.name, "type": s.type} for s in cfg.features.mcp.servers
            ]
        # Clients only need to know whether user-provided servers are enabled.
        if "mcp" in features_dict and isinstance(
            features_dict["mcp"].get("user_servers"), dict
        ):
            features_dict["mcp"]["user_servers"] = {
                "enabled": features_dict["mcp"]["user_servers"].get("enabled", False)
            }

        return JSONResponse(
            headers={"Cache-Control": "private, no-store"},
            content={
                "ui": cfg.ui.model_dump(),
                # Explicit origins are the only cross-origin window-message peers
                # the UI will trust. A wildcard is served as-is but is not matched
                # against event.origin by the client.
                "allowOrigins": list(_cfg().project.allow_origins),
                "features": features_dict,
                "userEnv": cfg.project.user_env,
                "maskUserEnv": cfg.project.mask_user_env,
                "dataPersistence": data_layer is not None,
                "threadResumable": bool(_cfg().code.on_chat_resume),
                # Expose whether shared threads feature is enabled (flag + app callback)
                "threadSharing": bool(
                    getattr(cfg.features, "allow_thread_sharing", False)
                    and getattr(_cfg().code, "on_shared_thread_view", None)
                ),
                "threadGrants": _thread_grants_active(data_layer),
                "promptGallery": bool(
                    getattr(cfg.features, "prompt_gallery", False)
                    and _supports_prompt_gallery(data_layer)
                ),
                "promptVersioning": bool(
                    getattr(cfg.features, "prompt_gallery", False)
                    and _supports_prompt_gallery(data_layer)
                    and _supports_prompt_versioning(data_layer)
                ),
                "skillsLibrary": bool(
                    getattr(cfg.features, "skills", False)
                    and _supports_skill_library(data_layer)
                ),
                "skillsSharing": bool(
                    getattr(cfg.features, "skills", False)
                    and _supports_skill_sharing(data_layer)
                ),
                "threadClearAll": _supports_delete_all_threads(data_layer),
                "promptScheduling": bool(
                    getattr(cfg.features, "prompt_scheduling", False)
                    and scheduled_user
                    and _supports_scheduled_tasks(data_layer)
                    and _cfg().code.on_message is not None
                ),
                "scheduledTaskAfterHooks": scheduled_hooks,
                "markdown": markdown,
                "chatProfiles": profiles,
                "scheduledTaskModels": scheduled_models,
                "starters": starters,
                "starterCategories": starter_categories,
            },
        )

    @router.put("/feedback")
    async def update_feedback(
        request: Request,
        update: UpdateFeedbackRequest,
        current_user: UserParam,
    ):
        """Update the human feedback for a particular message."""
        data_layer = get_data_layer()
        if not data_layer:
            raise HTTPException(
                status_code=500, detail="Data persistence is not enabled"
            )

        if _feedback_gate_active(data_layer):
            await _authorize_feedback_update(update, current_user, data_layer)

        try:
            feedback_id = await data_layer.upsert_feedback(feedback=update.feedback)

            if _cfg().code.on_feedback:
                try:
                    from chainlit.context import init_ws_context

                    session = _websocket_session_cls().get_by_id(update.sessionId)
                    init_ws_context(session)

                    await _cfg().code.on_feedback(update.feedback)
                except Exception as callback_error:
                    logger.error(
                        f"Error in user-provided on_feedback callback: {callback_error}"
                    )
                    # Optionally, you could continue without raising an exception to avoid disrupting the endpoint.
        except Exception:
            logger.exception("Failed to update feedback")
            raise HTTPException(
                status_code=500, detail="Failed to update feedback"
            ) from None

        return JSONResponse(content={"success": True, "feedbackId": feedback_id})

    @router.delete("/feedback")
    async def delete_feedback(
        request: Request,
        payload: DeleteFeedbackRequest,
        current_user: UserParam,
    ):
        """Delete a feedback."""

        data_layer = get_data_layer()

        if not data_layer:
            raise HTTPException(
                status_code=400, detail="Data persistence is not enabled"
            )

        feedback_id = payload.feedbackId

        if _feedback_gate_active(data_layer):
            if not current_user:
                raise HTTPException(status_code=401, detail="Unauthorized")
            if not await _can_delete_feedback(feedback_id, current_user, data_layer):
                return JSONResponse(content={"success": True})

        await data_layer.delete_feedback(feedback_id)
        return JSONResponse(content={"success": True})

    @router.post("/project/threads")
    async def get_user_threads(
        request: Request,
        payload: GetThreadsRequest,
        current_user: UserParam,
    ):
        """Get the threads page by page."""

        data_layer = get_data_layer()

        if not data_layer:
            raise HTTPException(
                status_code=400, detail="Data persistence is not enabled"
            )

        if not current_user:
            raise HTTPException(status_code=401, detail="Unauthorized")

        if not isinstance(current_user, PersistedUser):
            persisted_user = await data_layer.get_user(
                identifier=current_user.identifier
            )
            if not persisted_user:
                raise HTTPException(status_code=404, detail="User not found")
        else:
            persisted_user = current_user
        payload.filter.userId = persisted_user.id

        grants_active = _thread_grants_active(data_layer)
        if grants_active:
            payload.filter.sharedWithUserId = persisted_user.id
            payload.filter.sharedWithUserCreatedAt = persisted_user.createdAt
        else:
            # M7: a client-crafted filter can neither add rows nor survive the off path.
            payload.filter.sharedWithUserId = None
            payload.filter.sharedWithUserCreatedAt = None

        res = await data_layer.list_threads(payload.pagination, payload.filter)
        response = res.to_dict()
        live_ids = await live_interaction_ids(response["data"])
        if not grants_active:
            response["data"] = [
                public_thread(thread, live_ids=live_ids) for thread in response["data"]
            ]
            return JSONResponse(content=response)

        visible_threads = []
        visible_ids = []
        for thread in response["data"]:
            # L2: decide without the row, so an owner-only Dynamo list row is not
            # mistaken for an ownerless thread; this check can only remove rows.
            access = await authorize_thread_read(
                thread["id"], persisted_user, data_layer=data_layer
            )
            if access not in (ThreadAccess.OWNER, ThreadAccess.SHARED):
                continue
            visible_ids.append(thread["id"])
            visible_threads.append(
                public_thread(
                    thread,
                    include_owner=access == ThreadAccess.OWNER,
                    live_ids=live_ids,
                )
            )
        response["data"] = visible_threads
        response["pageInfo"]["startCursor"] = visible_ids[0] if visible_ids else None
        response["pageInfo"]["endCursor"] = visible_ids[-1] if visible_ids else None
        return JSONResponse(content=response)

    @router.get("/project/thread/{thread_id}")
    async def get_thread(
        request: Request,
        thread_id: str,
        current_user: UserParam,
    ):
        """Get a specific thread."""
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
        if access != ThreadAccess.OWNER:
            raise HTTPException(status_code=404, detail="Thread not found")

        try:
            res = await data_layer.get_thread(thread_id)
        except Exception as e:
            logger.error(f"Failed to get thread {thread_id}: {e!s}")
            raise HTTPException(
                status_code=500,
                detail="Failed to load conversation history",
            )
        live_ids = await live_interaction_ids([res]) if res else set()
        return _no_store(
            JSONResponse(
                content=public_thread(res, include_settings=True, live_ids=live_ids)
            )
        )

    @router.get("/project/share/{thread_id}")
    async def get_shared_thread(
        request: Request,
        thread_id: str,
        current_user: UserParam,
    ):
        """Get a shared thread (read-only for a reader with access).

        This endpoint is separate from the resume endpoint and does not require the caller
        to be the author of the thread. It only returns the thread if its metadata
        contains is_shared=True. Otherwise, it returns 404 to avoid leaking existence.
        When login is required the router answers 401 without a session; no-auth
        deployments keep anonymous share links.
        """

        data_layer = get_data_layer()

        if not data_layer:
            raise HTTPException(
                status_code=400, detail="Data persistence is not enabled"
            )

        # Login-gated deployments authenticated the caller at the router; no-auth
        # deployments keep anonymous access to shared threads.
        thread = await data_layer.get_thread(thread_id)

        if not thread:
            raise HTTPException(status_code=404, detail="Thread not found")

        access = await authorize_thread_read(
            thread_id,
            current_user,
            thread=thread,
            allow_public_share=True,
            data_layer=data_layer,
        )
        if access not in (ThreadAccess.OWNER, ThreadAccess.PUBLIC, ThreadAccess.SHARED):
            raise HTTPException(status_code=404, detail="Thread not found")

        # Sharer attribution on every share link: the persisted userId
        # never crosses to a link holder, but the owner userIdentifier
        # is shown (chosen policy), authenticated or not and regardless
        # of thread grants. Residual: for password-auth users whose
        # identifier IS an email address, that identifier is visible on
        # the share — accepted by the attribution policy. All storage
        # keys are still stripped by the public projection.
        live_ids = await live_interaction_ids([thread])
        return _no_store(
            JSONResponse(
                content=public_thread(
                    thread,
                    include_owner=False,
                    include_owner_identifier=True,
                    live_ids=live_ids,
                    strip_storage_keys=True,
                )
            )
        )

    # ---- Prompt scheduling endpoints ----

    @router.get("/project/scheduled-tasks")
    async def list_scheduled_tasks(current_user: UserParam):
        data_layer, user_id = await _scheduled_layer(current_user)
        try:
            tasks = await data_layer.list_scheduled_tasks(user_id)
        except NotImplementedError as exc:
            raise HTTPException(status_code=501, detail=str(exc)) from exc
        return _no_store(JSONResponse(content=tasks))

    @router.post("/project/scheduled-tasks")
    async def create_scheduled_task(
        payload: CreateScheduledTaskRequest, current_user: UserParam
    ):
        data_layer, user_id = await _scheduled_layer(current_user)
        await _validate_scheduled_payload(payload, current_user)
        now = utc_now()
        cron = validate_cron(payload.cron)
        timezone_name = validate_timezone(payload.timezone)
        import uuid as _uuid

        task: ScheduledTaskDict = {
            "id": str(_uuid.uuid4()),
            "userId": user_id,
            "userIdentifier": current_user.identifier,  # type: ignore[union-attr]
            "prompt": validate_prompt(payload.prompt),
            "chatProfile": payload.chatProfile,
            "model": payload.model,
            "cron": cron,
            "timezone": timezone_name,
            "enabled": payload.enabled,
            "afterHooks": payload.afterHooks,
            "afterHookInputs": payload.afterHookInputs or {},
            "nextRunAt": next_run_at(cron, timezone_name)
            .isoformat()
            .replace("+00:00", "Z"),
            "manualRunRequestedAt": None,
            "lastRunAt": None,
            "lastStatus": None,
            "lastError": None,
            "lastThreadId": None,
            "leaseId": None,
            "leaseUntil": None,
            "createdAt": now,
            "updatedAt": now,
        }
        try:
            return JSONResponse(content=await data_layer.create_scheduled_task(task))
        except NotImplementedError as exc:
            raise HTTPException(status_code=501, detail=str(exc)) from exc

    @router.put("/project/scheduled-tasks/{task_id}")
    async def update_scheduled_task(
        task_id: str, payload: UpdateScheduledTaskRequest, current_user: UserParam
    ):
        data_layer, user_id = await _scheduled_layer(current_user)
        existing = await data_layer.get_scheduled_task(task_id)
        if not existing or existing["userId"] != user_id:
            raise HTTPException(status_code=404, detail="Scheduled task not found")
        await _validate_scheduled_payload(
            payload,
            current_user,
            existing_hooks=existing.get("afterHooks") or [],
            existing_inputs=existing.get("afterHookInputs") or {},
        )
        updated = cast(ScheduledTaskDict, dict(existing))
        for field in (
            "prompt",
            "chatProfile",
            "model",
            "cron",
            "timezone",
            "enabled",
            "afterHooks",
        ):
            if field in payload.model_fields_set:
                updated[field] = getattr(payload, field)
        if "afterHookInputs" in payload.model_fields_set or (
            "afterHooks" in payload.model_fields_set
        ):
            existing_inputs = existing.get("afterHookInputs") or {}
            if "afterHookInputs" in payload.model_fields_set:
                merged_inputs = _merge_after_hook_inputs(
                    existing_inputs, payload.afterHookInputs
                )
            else:
                merged_inputs = existing_inputs
            updated["afterHookInputs"] = {
                hook_name: values
                for hook_name, values in merged_inputs.items()
                if hook_name in (updated.get("afterHooks") or [])
            }
        updated["prompt"] = validate_prompt(updated["prompt"])
        updated["cron"] = validate_cron(updated["cron"])
        updated["timezone"] = validate_timezone(updated["timezone"])
        if {"cron", "timezone"} & payload.model_fields_set or (
            "enabled" in payload.model_fields_set and updated["enabled"]
        ):
            updated["nextRunAt"] = (
                next_run_at(updated["cron"], updated["timezone"])
                .isoformat()
                .replace("+00:00", "Z")
            )
        updated["updatedAt"] = utc_now()
        return JSONResponse(content=await data_layer.update_scheduled_task(updated))

    @router.delete("/project/scheduled-tasks/{task_id}")
    async def delete_scheduled_task(task_id: str, current_user: UserParam):
        data_layer, user_id = await _scheduled_layer(current_user)
        if not await data_layer.delete_scheduled_task(task_id, user_id):
            raise HTTPException(status_code=404, detail="Scheduled task not found")
        return JSONResponse(content={"success": True})

    @router.post("/project/scheduled-tasks/{task_id}/run", status_code=202)
    async def run_scheduled_task(task_id: str, current_user: UserParam):
        data_layer, user_id = await _scheduled_layer(current_user)
        existing = await data_layer.get_scheduled_task(task_id)
        if not existing or existing["userId"] != user_id:
            raise HTTPException(status_code=404, detail="Scheduled task not found")
        requested_at = utc_now()
        try:
            queued = await data_layer.request_scheduled_task_run(
                task_id, user_id, requested_at
            )
        except NotImplementedError as exc:
            raise HTTPException(status_code=501, detail=str(exc)) from exc
        if not queued:
            raise HTTPException(
                status_code=400, detail="A scheduled task run is already queued"
            )
        updated = await data_layer.get_scheduled_task(task_id)
        return JSONResponse(
            status_code=202,
            content=updated or {**existing, "manualRunRequestedAt": requested_at},
        )

    @public_router.get("/favicon")
    async def get_favicon():
        """Get the favicon for the UI."""
        public_root = Path(_app_root()) / "public"
        files = glob.glob(str(public_root / "favicon.*"))

        if files:
            favicon_path = files[0]
            favicon_root = public_root
        else:
            favicon_root = Path(_build_dir())
            favicon_path = str(favicon_root / "favicon.svg")

        media_type, _ = mimetypes.guess_type(favicon_path)
        resolved_path = _resolve_selected_static_file(favicon_path, favicon_root)

        return FileResponse(resolved_path, media_type=media_type)

    @public_router.get("/logo")
    async def get_logo(theme: Optional[Theme] = Query(Theme.light)):
        """Get the default logo for the UI."""
        theme_value = theme.value if theme else Theme.light.value
        logo_path = None
        logo_root: Optional[Path] = None

        for root_path, pattern in (
            (Path(_app_root()) / "public", f"logo_{theme_value}.*"),
            (Path(_build_dir()), os.path.join("assets", f"logo_{theme_value}*.*")),
        ):
            files = glob.glob(str(root_path / pattern))
            if files:
                logo_path = files[0]
                logo_root = root_path
                break

        if not logo_path:
            logo_root = Path(__file__).parent / "frontend" / "dist"
            logo_path = str(logo_root / f"logo_{theme_value}.svg")
            logger.info("Missing custom logo. Falling back to default logo.")

        assert logo_root is not None
        media_type, _ = mimetypes.guess_type(logo_path)
        resolved_path = _resolve_selected_static_file(logo_path, logo_root)

        return FileResponse(resolved_path, media_type=media_type)

    @public_router.get("/avatars/{avatar_id:str}")
    async def get_avatar(avatar_id: str):
        """Get the avatar for the user based on the avatar_id."""
        if not re.match(r"^[a-zA-Z0-9_ .-]+$", avatar_id):
            raise HTTPException(status_code=400, detail="Invalid avatar_id")

        if avatar_id == "default":
            avatar_id = _cfg().ui.name

        avatar_id = avatar_id.strip().lower().replace(" ", "_").replace(".", "_")

        base_path = Path(_app_root()) / "public" / "avatars"
        avatar_pattern = f"{avatar_id}.*"

        matching_files = base_path.glob(avatar_pattern)

        if avatar_path := next(matching_files, None):
            if not is_path_inside(avatar_path, base_path):
                raise HTTPException(status_code=400, detail="Invalid filename")
            media_type, _ = mimetypes.guess_type(str(avatar_path))

            return FileResponse(avatar_path, media_type=media_type)

        return await get_favicon()

    @public_router.head("/")
    def status_check():
        """Check if the site is operational."""
        return {"message": "Site is operational"}

    @public_router.get("/health")
    def health_check():
        """Health check endpoint for container orchestration and monitoring."""
        return {"status": "ok"}
