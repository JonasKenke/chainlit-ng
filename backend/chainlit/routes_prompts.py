"""Prompt gallery routes: CRUD, sharing, versions, diff, sync and detach."""

from typing import Any, Dict, Literal, Optional

from fastapi import APIRouter, HTTPException, Query, Request
from starlette.responses import JSONResponse

from chainlit.data.base import BaseDataLayer
from chainlit.prompt_versioning import (
    MAX_DIFF_BYTES,
    MAX_DIFF_ROWS,
    PromptContentTooLarge,
    PromptDiffTooLarge,
    PromptTitleTooLarge,
    PromptValidationError,
    build_diff,
    enforce_content_limit,
    enforce_title_limit,
    fingerprint,
    latest_head,
    public_version,
    public_versions,
)
from chainlit.route_helpers import (
    GenericUser,
    UserParam,
    _dl_prompt,
    _get_user_id,
    _locked_pinned_source,
    _mutation_lock,
    _mutation_locks,
    _no_store,
    _prompt_error,
    _prompt_gallery_enabled,
    _require_authenticated_sharing,
    _supports_prompt_versioning,
    get_data_layer,
)
from chainlit.share_author import resolve_shared_author_label
from chainlit.types import (
    AckPromptUpdateRequest,
    AddSharedPromptRequest,
    CreatePromptRequest,
    PromptDict,
    SharePromptRequest,
    SyncPromptRequest,
    UpdatePromptRequest,
)
from chainlit.utils import utc_now


def _validate_prompt_title(title: str) -> None:
    try:
        enforce_title_limit(title)
    except PromptValidationError as exc:
        raise _prompt_error(422, "validation_error", str(exc)) from exc
    except PromptTitleTooLarge as exc:
        raise _prompt_error(413, "title_too_large", str(exc)) from exc


def _validate_prompt_content(content: str) -> None:
    """Enforce the prompt body cap before any data-layer call."""
    try:
        enforce_content_limit(content)
    except PromptValidationError as exc:
        raise _prompt_error(422, "validation_error", str(exc)) from exc
    except PromptContentTooLarge as exc:
        raise _prompt_error(413, "content_too_large", str(exc)) from exc


def _validate_prompt(title: str, content: str) -> None:
    _validate_prompt_title(title)
    _validate_prompt_content(content)


async def _shared_prompt_or_404(
    data_layer: BaseDataLayer, prompt_id: str
) -> PromptDict:
    """Load a shared prompt for a reader, or raise 404."""
    prompt = await _dl_prompt(data_layer.get_prompt(prompt_id))
    if not prompt or not prompt.get("isShared"):
        raise HTTPException(status_code=404, detail="Prompt not found")
    return prompt


async def _prompt_for_reader(
    data_layer: BaseDataLayer, prompt_id: str, current_user: GenericUser
) -> tuple[PromptDict, bool]:
    """Load a prompt the caller may read; return ``(prompt, is_owner)``."""
    user_id = await _get_user_id(current_user, data_layer)
    prompt = await _dl_prompt(data_layer.get_prompt(prompt_id))
    if not prompt:
        raise HTTPException(status_code=404, detail="Prompt not found")
    is_owner = prompt["userId"] == user_id
    if not is_owner and not prompt.get("isShared"):
        raise HTTPException(status_code=404, detail="Prompt not found")
    return prompt, is_owner


def register(router: APIRouter) -> None:
    """Mount the prompt gallery routes on the private router."""

    @router.get("/project/prompts")
    async def list_prompts(
        request: Request,
        current_user: UserParam,
    ):
        """List the current user's saved prompts."""
        _prompt_gallery_enabled()
        data_layer = get_data_layer()
        if not data_layer:
            raise HTTPException(
                status_code=400, detail="Data persistence is not enabled"
            )
        prompts = await _dl_prompt(
            data_layer.list_prompts(await _get_user_id(current_user, data_layer))
        )
        return _no_store(JSONResponse(content=prompts))

    @router.post("/project/prompts")
    async def create_prompt(
        request: Request,
        payload: CreatePromptRequest,
        current_user: UserParam,
    ):
        """Save a new prompt to the gallery."""
        _prompt_gallery_enabled()
        data_layer = get_data_layer()
        if not data_layer:
            raise HTTPException(
                status_code=400, detail="Data persistence is not enabled"
            )
        _validate_prompt(payload.title, payload.content)
        import uuid as _uuid

        now = utc_now()
        prompt = {
            "id": str(_uuid.uuid4()),
            "title": payload.title,
            "content": payload.content,
            "userId": await _get_user_id(current_user, data_layer),
            "isShared": False,
            "createdAt": now,
            "updatedAt": now,
        }
        created = await _dl_prompt(data_layer.create_prompt(prompt))  # type: ignore[arg-type]
        return JSONResponse(content=created)

    @router.put("/project/prompts/{prompt_id}")
    async def update_prompt(
        request: Request,
        prompt_id: str,
        payload: UpdatePromptRequest,
        current_user: UserParam,
    ):
        """Edit a prompt (author only)."""
        _prompt_gallery_enabled()
        data_layer = get_data_layer()
        if not data_layer:
            raise HTTPException(
                status_code=400, detail="Data persistence is not enabled"
            )
        async with _mutation_lock(f"prompt-mutation:{prompt_id}", "Prompt"):
            user_id = await _get_user_id(current_user, data_layer)
            existing = await _dl_prompt(data_layer.get_prompt(prompt_id))
            if not existing or existing["userId"] != user_id:
                raise HTTPException(status_code=404, detail="Prompt not found")
            updated = dict(existing)
            if payload.title is not None:
                updated["title"] = payload.title
            if payload.content is not None:
                updated["content"] = payload.content
            _validate_prompt(updated["title"], updated["content"])
            updated["updatedAt"] = utc_now()
            result = await _dl_prompt(data_layer.update_prompt(updated))  # type: ignore[arg-type]
            return JSONResponse(content=result)

    @router.delete("/project/prompts/{prompt_id}")
    async def delete_prompt(
        request: Request,
        prompt_id: str,
        current_user: UserParam,
    ):
        """Delete a prompt (author only)."""
        _prompt_gallery_enabled()
        data_layer = get_data_layer()
        if not data_layer:
            raise HTTPException(
                status_code=400, detail="Data persistence is not enabled"
            )
        async with _mutation_lock(f"prompt-mutation:{prompt_id}", "Prompt"):
            deleted = await _dl_prompt(
                data_layer.delete_prompt(
                    prompt_id, await _get_user_id(current_user, data_layer)
                )
            )
            if not deleted:
                raise HTTPException(status_code=404, detail="Prompt not found")
            return JSONResponse(content={"success": True})

    @router.post("/project/prompts/{prompt_id}/share")
    async def share_prompt(
        request: Request,
        prompt_id: str,
        payload: SharePromptRequest,
        current_user: UserParam,
    ):
        """Toggle sharing of a prompt (author only). Returns share URL."""
        _prompt_gallery_enabled()
        _require_authenticated_sharing(current_user)
        data_layer = get_data_layer()
        if not data_layer:
            raise HTTPException(
                status_code=400, detail="Data persistence is not enabled"
            )
        async with _mutation_lock(f"prompt-mutation:{prompt_id}", "Prompt"):
            user_id = await _get_user_id(current_user, data_layer)
            existing = await _dl_prompt(data_layer.get_prompt(prompt_id))
            if not existing or existing["userId"] != user_id:
                raise HTTPException(status_code=404, detail="Prompt not found")
            if payload.isShared:
                _validate_prompt(existing["title"], existing["content"])
            updated = dict(existing)
            updated["isShared"] = payload.isShared
            updated["authorLabel"] = (
                await resolve_shared_author_label(current_user)
                if payload.isShared
                else None
            )
            if payload.isShared and not existing.get("isShared"):
                updated["sharedAt"] = utc_now()
                updated["sharedVersion"] = int(existing.get("version") or 1)
            updated["updatedAt"] = utc_now()
            result = await _dl_prompt(data_layer.update_prompt(updated))  # type: ignore[arg-type]
            return JSONResponse(
                content={"prompt": result, "shareUrl": f"/prompt/{prompt_id}"}
            )

    @router.get("/project/prompt/share/{prompt_id}")
    async def get_shared_prompt(
        request: Request,
        prompt_id: str,
    ):
        """Fetch a shared prompt. Login is required when auth is enabled."""
        _prompt_gallery_enabled()
        data_layer = get_data_layer()
        if not data_layer:
            raise HTTPException(
                status_code=400, detail="Data persistence is not enabled"
            )
        prompt = await _shared_prompt_or_404(data_layer, prompt_id)

        current_version_id = None
        if _supports_prompt_versioning(data_layer):
            versions = await _dl_prompt(data_layer.list_prompt_versions(prompt_id))
            head = latest_head(versions) if isinstance(versions, list) else None
            if head:
                current_version_id = head["id"]

        # Share projection only: owner-only fields (userId, createdBy and future
        # provenance fields) must never leak to a reader.
        # Version metadata is limited to the head number, id and content hash.
        content = {
            "id": prompt["id"],
            "title": prompt["title"],
            "content": prompt["content"],
            "isShared": prompt["isShared"],
            "createdAt": prompt["createdAt"],
            "updatedAt": prompt["updatedAt"],
            "version": int(prompt.get("version") or 1),
            "currentVersionId": current_version_id,
            "currentContentHash": prompt.get("contentHash"),
        }
        if "authorLabel" in prompt:
            content["authorLabel"] = prompt.get("authorLabel")
        return _no_store(JSONResponse(content=content))

    @router.get("/project/prompt/share/{prompt_id}/versions")
    async def get_shared_prompt_versions(
        request: Request,
        prompt_id: str,
    ):
        """List version metadata for a shared prompt, newest first.

        Non-owner callers never see the owner or version author identities.
        """
        _prompt_gallery_enabled()
        data_layer = get_data_layer()
        if not data_layer:
            raise HTTPException(
                status_code=400, detail="Data persistence is not enabled"
            )
        prompt = await _shared_prompt_or_404(data_layer, prompt_id)
        versions = await _dl_prompt(data_layer.list_prompt_versions(prompt_id))
        visible = public_versions(prompt, versions)
        ordered = sorted(
            visible, key=lambda version: int(version["version"]), reverse=True
        )
        return _no_store(
            JSONResponse(
                content=[
                    public_version(version, include_author=False) for version in ordered
                ]
            )
        )

    @router.get("/project/prompt/share/{prompt_id}/versions/{version_id}")
    async def get_shared_prompt_version(
        request: Request,
        prompt_id: str,
        version_id: str,
    ):
        """Return one public version snapshot of a shared prompt."""
        _prompt_gallery_enabled()
        data_layer = get_data_layer()
        if not data_layer:
            raise HTTPException(
                status_code=400, detail="Data persistence is not enabled"
            )
        prompt = await _shared_prompt_or_404(data_layer, prompt_id)
        versions = await _dl_prompt(data_layer.list_prompt_versions(prompt_id))
        if version_id not in {
            version["id"] for version in public_versions(prompt, versions)
        }:
            raise HTTPException(status_code=404, detail="Prompt version not found")
        version = await _dl_prompt(data_layer.get_prompt_version(prompt_id, version_id))
        if not version:
            raise HTTPException(status_code=404, detail="Prompt version not found")
        return _no_store(
            JSONResponse(content=public_version(version, include_author=False))
        )

    @router.post("/project/prompt/share/{prompt_id}/add")
    async def add_shared_prompt(
        request: Request,
        prompt_id: str,
        current_user: UserParam,
        payload: Optional[AddSharedPromptRequest] = None,
    ):
        """Copy a shared prompt into the current user's gallery, pinned to a version."""
        _prompt_gallery_enabled()
        _require_authenticated_sharing(current_user)
        data_layer = get_data_layer()
        if not data_layer:
            raise HTTPException(
                status_code=400, detail="Data persistence is not enabled"
            )
        user_id = await _get_user_id(current_user, data_layer)
        async with _mutation_locks(
            [f"prompt-copy:{user_id}:{prompt_id}", f"prompt-mutation:{prompt_id}"],
            "Prompt",
        ):
            source = await _dl_prompt(data_layer.get_prompt(prompt_id))
            if not source or not source["isShared"]:
                raise HTTPException(status_code=404, detail="Prompt not found")
            _validate_prompt(source["title"], source["content"])
            existing = await _dl_prompt(data_layer.list_prompts(user_id))
            if any(item.get("sourcePromptId") == prompt_id for item in existing):
                raise _prompt_error(
                    409,
                    "already_added",
                    "This shared prompt is already in your gallery",
                )

            title = source["title"]
            content = source["content"]
            pinned_version_id: Optional[str] = None
            pinned_content_hash: Optional[str] = source.get(
                "contentHash"
            ) or fingerprint(source)
            requested_version = payload.versionId if payload else None
            target: Optional[Dict[str, Any]] = None

            if _supports_prompt_versioning(data_layer):
                versions = await _dl_prompt(data_layer.list_prompt_versions(prompt_id))
                visible = (
                    public_versions(source, versions)
                    if isinstance(versions, list)
                    else []
                )
                if requested_version:
                    if requested_version not in {version["id"] for version in visible}:
                        raise HTTPException(
                            status_code=404, detail="Prompt version not found"
                        )
                    target = await _dl_prompt(
                        data_layer.get_prompt_version(prompt_id, requested_version)
                    )
                    if not target:
                        raise HTTPException(
                            status_code=404, detail="Prompt version not found"
                        )
                else:
                    head = latest_head(visible)
                    target = (
                        await _dl_prompt(
                            data_layer.get_prompt_version(prompt_id, head["id"])
                        )
                        if head
                        else None
                    )
                if target:
                    title = target["title"]
                    content = target["content"]
                    pinned_version_id = target["id"]
                    pinned_content_hash = target["contentHash"]
                else:
                    raise _prompt_error(
                        409,
                        "source_unavailable",
                        "The shared prompt has no public versions",
                    )
            elif requested_version:
                raise HTTPException(
                    status_code=501, detail="Prompt versioning is unavailable"
                )

            _validate_prompt(title, content)
            import uuid as _uuid

            now = utc_now()
            copy = {
                "id": str(_uuid.uuid4()),
                "title": title,
                "content": content,
                "userId": user_id,
                "isShared": False,
                "createdAt": now,
                "updatedAt": now,
                "sourcePromptId": prompt_id,
                "pinnedVersionId": pinned_version_id,
                "pinnedContentHash": pinned_content_hash,
                "pinnedAt": now,
            }
            if target:
                copy["pinnedVersion"] = target["version"]
            created = await _dl_prompt(data_layer.create_prompt(copy))  # type: ignore[arg-type]
            return JSONResponse(content=created)

    @router.get("/project/prompts/updates")
    async def list_prompt_updates(
        request: Request,
        current_user: UserParam,
    ):
        """List pinned copies whose shared source has a newer version."""
        _prompt_gallery_enabled()
        data_layer = get_data_layer()
        if not data_layer:
            raise HTTPException(
                status_code=400, detail="Data persistence is not enabled"
            )
        user_id = await _get_user_id(current_user, data_layer)
        updates = await _dl_prompt(data_layer.list_prompt_updates(user_id))
        return _no_store(JSONResponse(content=updates))

    @router.post("/project/prompts/updates/ack")
    async def ack_prompt_update(
        request: Request,
        payload: AckPromptUpdateRequest,
        current_user: UserParam,
    ):
        """Acknowledge an update; the notice version only moves forward."""
        _prompt_gallery_enabled()
        data_layer = get_data_layer()
        if not data_layer:
            raise HTTPException(
                status_code=400, detail="Data persistence is not enabled"
            )
        user_id = await _get_user_id(current_user, data_layer)
        prompt = await _dl_prompt(data_layer.get_prompt(payload.promptId))
        if not prompt or prompt["userId"] != user_id:
            raise HTTPException(status_code=404, detail="Prompt not found")
        updated = await _dl_prompt(
            data_layer.ack_prompt_update(user_id, payload.promptId, payload.version)
        )
        return JSONResponse(
            content={"promptId": payload.promptId, "notifiedVersion": updated}
        )

    @router.get("/project/prompts/{prompt_id}/versions")
    async def list_prompt_versions(
        request: Request,
        prompt_id: str,
        current_user: UserParam,
    ):
        """List version metadata for an owned or shared prompt."""
        _prompt_gallery_enabled()
        data_layer = get_data_layer()
        if not data_layer:
            raise HTTPException(
                status_code=400, detail="Data persistence is not enabled"
            )
        prompt, is_owner = await _prompt_for_reader(data_layer, prompt_id, current_user)
        versions = await _dl_prompt(data_layer.list_prompt_versions(prompt_id))
        if not is_owner:
            versions = public_versions(prompt, versions)
        projected = [
            public_version(version, include_author=is_owner) for version in versions
        ]
        return _no_store(JSONResponse(content=projected))

    @router.get("/project/prompts/{prompt_id}/versions/{version_id}")
    async def get_prompt_version(
        request: Request,
        prompt_id: str,
        version_id: str,
        current_user: UserParam,
    ):
        """Return one immutable version, with author identity only to the owner."""
        _prompt_gallery_enabled()
        data_layer = get_data_layer()
        if not data_layer:
            raise HTTPException(
                status_code=400, detail="Data persistence is not enabled"
            )
        prompt, is_owner = await _prompt_for_reader(data_layer, prompt_id, current_user)
        if not is_owner:
            versions = await _dl_prompt(data_layer.list_prompt_versions(prompt_id))
            if version_id not in {
                version["id"] for version in public_versions(prompt, versions)
            }:
                raise HTTPException(status_code=404, detail="Prompt version not found")
        version = await _dl_prompt(data_layer.get_prompt_version(prompt_id, version_id))
        if not version:
            raise HTTPException(status_code=404, detail="Prompt version not found")
        return _no_store(
            JSONResponse(content=public_version(version, include_author=is_owner))
        )

    @router.get("/project/prompts/{prompt_id}/diff")
    async def prompt_diff(
        request: Request,
        prompt_id: str,
        current_user: UserParam,
        from_: Literal["pinned", "local"] = Query("pinned", alias="from"),
        to: str = Query(..., description="Version id to compare against"),
    ):
        """Return line rows, never HTML, for a pinned/local to version comparison."""
        _prompt_gallery_enabled()
        data_layer = get_data_layer()
        if not data_layer:
            raise HTTPException(
                status_code=400, detail="Data persistence is not enabled"
            )
        prompt, is_owner = await _prompt_for_reader(data_layer, prompt_id, current_user)
        if not is_owner:
            versions = await _dl_prompt(data_layer.list_prompt_versions(prompt_id))
            if to not in {
                version["id"] for version in public_versions(prompt, versions)
            }:
                raise HTTPException(status_code=404, detail="Prompt version not found")

        target = await _dl_prompt(data_layer.get_prompt_version(prompt_id, to))
        if not target:
            raise HTTPException(status_code=404, detail="Prompt version not found")

        from_version_id: Optional[str] = None
        from_version: Optional[int] = None
        from_hash: Optional[str] = None
        if from_ == "pinned":
            pinned_hash = prompt.get("pinnedContentHash")
            pinned_id = prompt.get("pinnedVersionId")
            if not pinned_hash and not pinned_id:
                raise _prompt_error(
                    409, "not_pinned", "This prompt is not pinned to a source version"
                )
            old_text: Optional[str] = None
            versions = await _dl_prompt(data_layer.list_prompt_versions(prompt_id))
            for summary in versions:
                if pinned_hash and summary.get("contentHash") == pinned_hash:
                    local = await _dl_prompt(
                        data_layer.get_prompt_version(prompt_id, summary["id"])
                    )
                    if local:
                        old_text = local["content"]
                        from_version_id = local["id"]
                        from_version = local["version"]
                        from_hash = local["contentHash"]
                        break
            if old_text is None and pinned_id and prompt.get("sourcePromptId"):
                source_version = await _dl_prompt(
                    data_layer.get_prompt_version(prompt["sourcePromptId"], pinned_id)
                )
                if source_version:
                    old_text = source_version["content"]
                    from_version_id = source_version["id"]
                    from_version = source_version["version"]
                    from_hash = source_version["contentHash"]
            if old_text is None:
                raise _prompt_error(
                    409,
                    "pinned_unavailable",
                    "The pinned version is no longer available",
                )
        else:
            old_text = prompt["content"]
            from_hash = prompt.get("contentHash")
            from_version = int(prompt.get("version") or 1)
            versions = await _dl_prompt(data_layer.list_prompt_versions(prompt_id))
            if versions:
                from_version_id = versions[0]["id"]

        try:
            rows, truncated = build_diff(old_text, target["content"])
        except PromptDiffTooLarge as exc:
            raise _prompt_error(413, "diff_too_large", str(exc)) from exc
        return _no_store(
            JSONResponse(
                content={
                    "promptId": prompt_id,
                    "from": from_,
                    "to": to,
                    "fromVersionId": from_version_id,
                    "toVersionId": target["id"],
                    "fromVersion": from_version,
                    "toVersion": target["version"],
                    "fromContentHash": from_hash,
                    "toContentHash": target["contentHash"],
                    "rows": rows,
                    "truncated": truncated,
                    "maxRows": MAX_DIFF_ROWS,
                    "maxBytes": MAX_DIFF_BYTES,
                }
            )
        )

    @router.post("/project/prompts/{prompt_id}/sync")
    async def sync_prompt(
        request: Request,
        prompt_id: str,
        payload: SyncPromptRequest,
        current_user: UserParam,
    ):
        """Copy a source version into a pinned prompt, appending one version."""
        _prompt_gallery_enabled()
        data_layer = get_data_layer()
        if not data_layer:
            raise HTTPException(
                status_code=400, detail="Data persistence is not enabled"
            )
        user_id = await _get_user_id(current_user, data_layer)
        async with _locked_pinned_source(
            data_layer, user_id, prompt_id, skill=False
        ) as (
            prompt,
            source,
        ):
            source_id = source["id"]
            versions = await _dl_prompt(data_layer.list_prompt_versions(source_id))
            visible = (
                public_versions(source, versions) if isinstance(versions, list) else []
            )
            if payload.versionId:
                if payload.versionId not in {version["id"] for version in visible}:
                    raise _prompt_error(
                        409,
                        "version_conflict",
                        "That version does not belong to the source",
                    )
                target = await _dl_prompt(
                    data_layer.get_prompt_version(source_id, payload.versionId)
                )
                if not target:
                    raise _prompt_error(
                        409,
                        "version_conflict",
                        "That version does not belong to the source",
                    )
            else:
                head = latest_head(visible)
                if not head:
                    raise _prompt_error(
                        409, "source_unavailable", "The source prompt has no versions"
                    )
                target = await _dl_prompt(
                    data_layer.get_prompt_version(source_id, head["id"])
                )
                if not target:
                    raise _prompt_error(
                        409, "source_unavailable", "The source prompt has no versions"
                    )

            _validate_prompt(target["title"], target["content"])
            if prompt.get("contentHash") == target["contentHash"]:
                raise _prompt_error(
                    409, "already_current", "This prompt is already current"
                )
            if (
                payload.expectedLocalHash is not None
                and payload.expectedLocalHash != prompt.get("contentHash")
            ):
                raise _prompt_error(
                    409,
                    "preview_stale",
                    "The prompt changed after the preview; review the diff again",
                )
            pinned_hash = prompt.get("pinnedContentHash")
            if (
                pinned_hash
                and prompt.get("contentHash") != pinned_hash
                and not payload.confirm
            ):
                raise _prompt_error(
                    409,
                    "local_changes",
                    "This prompt has local edits; confirm to replace them",
                )

            now = utc_now()
            updated = dict(prompt)
            updated["title"] = target["title"]
            updated["content"] = target["content"]
            if target.get("kind") == "skill":
                updated["description"] = target.get("description") or ""
            updated["pinnedVersionId"] = target["id"]
            updated["pinnedVersion"] = target["version"]
            updated["pinnedContentHash"] = target["contentHash"]
            updated["pinnedAt"] = now
            # Syncing new source content must not publish it to the copy's
            # existing public link (mirrors skill update-from-source): a
            # fresh share action is required, and the stale author label
            # is cleared exactly as when unsharing. An unshared copy is
            # already private, so syncing it is unchanged.
            updated["isShared"] = False
            if prompt.get("isShared"):
                updated["authorLabel"] = None
            updated["updatedAt"] = now
            result = await _dl_prompt(data_layer.update_prompt(updated))  # type: ignore[arg-type]
            return JSONResponse(content=result)

    @router.post("/project/prompts/{prompt_id}/detach")
    async def detach_prompt(
        request: Request,
        prompt_id: str,
        current_user: UserParam,
    ):
        """Remove the source pin while keeping the prompt and its history."""
        _prompt_gallery_enabled()
        data_layer = get_data_layer()
        if not data_layer:
            raise HTTPException(
                status_code=400, detail="Data persistence is not enabled"
            )
        async with _mutation_lock(f"prompt-mutation:{prompt_id}", "Prompt"):
            user_id = await _get_user_id(current_user, data_layer)
            prompt = await _dl_prompt(data_layer.get_prompt(prompt_id))
            if not prompt or prompt["userId"] != user_id:
                raise HTTPException(status_code=404, detail="Prompt not found")
            if not prompt.get("sourcePromptId"):
                raise _prompt_error(
                    409, "not_pinned", "This prompt is not pinned to a source"
                )
            updated = dict(prompt)
            updated["sourcePromptId"] = None
            updated["pinnedVersionId"] = None
            updated["pinnedContentHash"] = None
            updated["pinnedAt"] = None
            updated["updatedAt"] = utc_now()
            result = await _dl_prompt(data_layer.update_prompt(updated))  # type: ignore[arg-type]
            return JSONResponse(content=result)
