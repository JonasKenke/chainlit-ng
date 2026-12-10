"""Per-user skills routes; mounted only when features.skills is on."""

from typing import Any, Dict, List, Optional, cast

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from starlette.responses import JSONResponse

from chainlit.auth import get_current_user
from chainlit.config import config
from chainlit.data.base import BaseDataLayer
from chainlit.origin_guard import _csrf_guard
from chainlit.prompt_versioning import (
    PromptValidationError,
    latest_head,
    public_version,
    public_versions,
    validate_unicode_scalar,
)
from chainlit.route_helpers import (
    UserParam,
    _dl_skill,
    _get_user_id,
    _locked_pinned_source,
    _mutation_lock,
    _mutation_locks,
    _no_store,
    _prompt_error,
    _require_authenticated_sharing,
    _supports_skill_sharing,
    _supports_skill_versions,
    get_data_layer,
)
from chainlit.share_author import resolve_shared_author_label
from chainlit.skill import (
    MAX_SKILLS,
    Skill,
    SkillError,
    parse_skill_markdown,
    skill_content_hash,
    skill_to_markdown,
)
from chainlit.types import (
    AddSharedSkillRequest,
    CreateSkillRequest,
    ImportSkillRequest,
    PromptDict,
    ShareSkillRequest,
    SkillSeenUpdateRequest,
    UpdateSkillFromSourceRequest,
    UpdateSkillRequest,
)
from chainlit.utils import utc_now


def _load_skills():
    import chainlit.server as server_mod

    return server_mod.load_skills()


skills_router = APIRouter(
    prefix=config.run.root_path,
    dependencies=[Depends(_csrf_guard), Depends(get_current_user)],
)


def _skills_data_layer() -> BaseDataLayer:
    data_layer = get_data_layer()
    if not data_layer:
        raise HTTPException(status_code=400, detail="Data persistence is not enabled")
    return data_layer


def _require_skill_sharing(data_layer: BaseDataLayer) -> None:
    if not _supports_skill_sharing(data_layer):
        raise HTTPException(
            status_code=501,
            detail="Skill sharing is not supported by this data layer",
        )


def _require_skill_versions(data_layer: BaseDataLayer) -> None:
    if not _supports_skill_versions(data_layer):
        raise HTTPException(
            status_code=501,
            detail="Skill versioning is not supported by this data layer",
        )


def _skill_markdown(name: str, description: str, content: str) -> str:
    for value, field in (
        (name, "skill name"),
        (description, "skill description"),
        (content, "content"),
    ):
        try:
            validate_unicode_scalar(value, field)
        except PromptValidationError as exc:
            raise HTTPException(
                status_code=422,
                detail={"code": "validation_error", "message": str(exc)},
            ) from exc
    if "\n" in description or "\r" in description:
        raise HTTPException(
            status_code=400, detail="Skill description must be a single line"
        )
    return f"---\nname: {name}\ndescription: {description}\n---\n{content}"


def _validate_skill(name: str, description: str, content: str) -> Skill:
    try:
        return parse_skill_markdown(
            _skill_markdown(name, description, content), origin="skill"
        )
    except SkillError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def _check_skill_name(
    name: str,
    existing: List[Dict[str, Any]],
    skill_id: Optional[str] = None,
    code: Optional[str] = None,
) -> None:
    def conflict(message: str) -> HTTPException:
        detail: Any = {"code": code, "message": message} if code else message
        return HTTPException(status_code=409, detail=detail)

    if name in {skill.name for skill in _load_skills()}:
        raise conflict(f"Skill name {name!r} is reserved by an app skill")
    if any(item["title"] == name and item["id"] != skill_id for item in existing):
        raise conflict(f"Skill name {name!r} already exists")


def _skill_row(
    skill_id: str,
    user_id: str,
    name: str,
    description: str,
    content: str,
    enabled: bool,
    imported_from: Optional[str] = None,
    imported_at: Optional[str] = None,
    content_hash: Optional[str] = None,
    is_shared: bool = False,
    version: int = 1,
    source_prompt_id: Optional[str] = None,
    pinned_version_id: Optional[str] = None,
    pinned_content_hash: Optional[str] = None,
    pinned_at: Optional[str] = None,
    update_seen_version_id: Optional[str] = None,
) -> PromptDict:
    now = utc_now()
    return {
        "id": skill_id,
        "userId": user_id,
        "title": name,
        "content": content,
        "isShared": is_shared,
        "kind": "skill",
        "description": description,
        "enabled": enabled,
        "importedFrom": imported_from,
        "importedAt": imported_at,
        "contentHash": content_hash,
        "createdAt": now,
        "updatedAt": now,
        "version": version,
        "sourcePromptId": source_prompt_id,
        "pinnedVersionId": pinned_version_id,
        "pinnedContentHash": pinned_content_hash,
        "pinnedAt": pinned_at,
        "updateSeenVersionId": update_seen_version_id,
    }


async def _skill_versions(
    data_layer: BaseDataLayer, skill_id: str
) -> List[Dict[str, Any]]:
    versions = await _dl_skill(data_layer.list_prompt_versions(skill_id))
    if not isinstance(versions, list):
        raise HTTPException(status_code=500, detail="Could not read skill versions")
    return versions


async def _skill_review_hash(
    data_layer: BaseDataLayer, skill: PromptDict
) -> Optional[str]:
    """Return the current version fingerprint used by the enable review gate.

    Accepted residual (pass-2 finding #3): this is an anti-stale/race
    guard, NOT an authorization proof that a human reviewed the body
    within an authenticated session. The enable branch compares the
    client-submitted ``reviewedContentHash`` against this fingerprint,
    but the same fingerprint is exposed to any session holder (e.g.
    ``contentHash`` via ``GET /project/skills/{id}/versions``), so a
    match proves only that the client knows the current hash. Proof
    of human review would require a server-minted single-use token.
    """
    if skill.get("reviewHash"):
        return skill["reviewHash"]
    if _supports_skill_versions(data_layer):
        try:
            versions = await data_layer.list_prompt_versions(skill["id"])
        except NotImplementedError:
            versions = None
        if isinstance(versions, list):
            head = latest_head(cast(List[Dict[str, Any]], versions))
            if head:
                return head["contentHash"]
    return skill.get("contentHash")


async def _shared_skill_or_404(data_layer: BaseDataLayer, skill_id: str) -> PromptDict:
    skill = await _dl_skill(data_layer.get_shared_skill(skill_id))
    if not skill:
        raise HTTPException(status_code=404, detail="Skill not found")
    return skill


@skills_router.get("/project/skills")
async def list_user_skills(
    request: Request,
    current_user: UserParam,
):
    """List the current user's skills, including disabled ones."""
    data_layer = _skills_data_layer()
    user_id = await _get_user_id(current_user, data_layer)
    skills = await _dl_skill(data_layer.list_skills(user_id))
    return _no_store(JSONResponse(content=skills))


@skills_router.post("/project/skills")
async def create_user_skill(
    request: Request,
    payload: CreateSkillRequest,
    current_user: UserParam,
):
    """Create a skill owned by the current user."""
    data_layer = _skills_data_layer()
    user_id = await _get_user_id(current_user, data_layer)
    skill = _validate_skill(payload.name, payload.description, payload.content)
    async with _mutation_lock(f"skill-library:{user_id}", "Skill library"):
        existing = await _dl_skill(data_layer.list_skills(user_id))
        if len(existing) >= MAX_SKILLS:
            raise HTTPException(
                status_code=400, detail=f"At most {MAX_SKILLS} skills per user"
            )
        _check_skill_name(skill.name, existing)

        import uuid as _uuid

        created = await _dl_skill(
            data_layer.create_skill(
                _skill_row(
                    str(_uuid.uuid4()),
                    user_id,
                    skill.name,
                    skill.description,
                    skill.body,
                    payload.enabled,
                )
            )
        )
        return JSONResponse(status_code=201, content=created)


@skills_router.post("/project/skills/import")
async def import_user_skill(
    request: Request,
    payload: ImportSkillRequest,
    current_user: UserParam,
):
    """Import exported Markdown as a disabled, provenance-tagged skill."""
    data_layer = _skills_data_layer()
    user_id = await _get_user_id(current_user, data_layer)
    try:
        validate_unicode_scalar(payload.markdown, "skill Markdown")
        validate_unicode_scalar(payload.imported_from, "imported_from")
    except PromptValidationError as exc:
        raise HTTPException(
            status_code=422,
            detail={"code": "validation_error", "message": str(exc)},
        ) from exc
    if "\n" in payload.imported_from or "\r" in payload.imported_from:
        raise HTTPException(
            status_code=400, detail="imported_from must be a single line"
        )
    try:
        skill = parse_skill_markdown(payload.markdown, origin="imported skill")
    except SkillError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    async with _mutation_lock(f"skill-library:{user_id}", "Skill library"):
        existing = await _dl_skill(data_layer.list_skills(user_id))
        if len(existing) >= MAX_SKILLS:
            raise HTTPException(
                status_code=400, detail=f"At most {MAX_SKILLS} skills per user"
            )
        _check_skill_name(skill.name, existing)

        import uuid as _uuid

        created = await _dl_skill(
            data_layer.create_skill(
                _skill_row(
                    str(_uuid.uuid4()),
                    user_id,
                    skill.name,
                    skill.description,
                    skill.body,
                    False,
                    imported_from=payload.imported_from,
                    imported_at=utc_now(),
                    content_hash=skill_content_hash(skill_to_markdown(skill)),
                )
            )
        )
        return JSONResponse(status_code=201, content=created)


@skills_router.get("/project/skills/updates")
async def list_skill_updates(
    request: Request,
    current_user: UserParam,
):
    """List pinned skill copies whose shared source has a newer version."""
    data_layer = _skills_data_layer()
    _require_skill_sharing(data_layer)
    user_id = await _get_user_id(current_user, data_layer)
    updates = await _dl_skill(data_layer.list_skill_updates(user_id))
    return _no_store(JSONResponse(content=updates))


@skills_router.get("/project/skills/{skill_id}")
async def get_user_skill(
    request: Request,
    skill_id: str,
    current_user: UserParam,
):
    """Return one of the current user's skills."""
    data_layer = _skills_data_layer()
    user_id = await _get_user_id(current_user, data_layer)
    skill = await _dl_skill(data_layer.get_skill(skill_id, user_id))
    if not skill:
        raise HTTPException(status_code=404, detail="Skill not found")
    return _no_store(JSONResponse(content=skill))


@skills_router.get("/project/skills/{skill_id}/export")
async def export_user_skill(
    request: Request,
    skill_id: str,
    current_user: UserParam,
):
    """Export one of the current user's skills as Markdown."""
    data_layer = _skills_data_layer()
    user_id = await _get_user_id(current_user, data_layer)
    skill = await _dl_skill(data_layer.get_skill(skill_id, user_id))
    if not skill:
        raise HTTPException(status_code=404, detail="Skill not found")
    markdown = _skill_markdown(
        skill["title"], skill.get("description", ""), skill["content"]
    )
    return _no_store(
        Response(
            content=markdown,
            media_type="text/markdown",
            headers={
                "Content-Disposition": f'attachment; filename="{skill["title"]}.md"',
                "X-Skill-Content-Hash": skill_content_hash(markdown),
            },
        )
    )


@skills_router.put("/project/skills/{skill_id}")
async def update_user_skill(
    request: Request,
    skill_id: str,
    payload: UpdateSkillRequest,
    current_user: UserParam,
):
    """Edit, share-toggle or enable one of the current user's skills.

    Imported and pinned skills must be reviewed before they are enabled. Their
    content, description or name edits disable the skill for a fresh review.
    Local, self-authored skills keep their enabled state across edits.
    """
    data_layer = _skills_data_layer()
    async with _mutation_lock(f"skill-mutation:{skill_id}", "Skill"):
        user_id = await _get_user_id(current_user, data_layer)
        existing = await _dl_skill(data_layer.get_skill(skill_id, user_id))
        if not existing:
            raise HTTPException(status_code=404, detail="Skill not found")

        updated = dict(existing)
        if payload.name is not None:
            updated["title"] = payload.name
        if payload.description is not None:
            updated["description"] = payload.description
        if payload.content is not None:
            updated["content"] = payload.content
        skill = _validate_skill(
            updated["title"], updated.get("description", ""), updated["content"]
        )
        if skill.name != existing["title"]:
            all_skills = await _dl_skill(data_layer.list_skills(user_id))
            _check_skill_name(skill.name, all_skills, skill_id)
        updated["title"] = skill.name
        updated["description"] = skill.description
        updated["content"] = skill.body

        content_changed = (
            skill.name != existing["title"]
            or skill.description != existing.get("description", "")
            or skill.body != existing["content"]
        )
        imported_or_shared = bool(
            existing.get("sourcePromptId") or existing.get("importedFrom")
        )
        expected_hash = (
            await _skill_review_hash(data_layer, existing)
            if imported_or_shared
            else None
        )
        if content_changed:
            # A local, self-authored skill stays enabled across edits. Imported and
            # linked skills must be reviewed again because their body is untrusted.
            updated["enabled"] = (
                False if imported_or_shared else existing.get("enabled", False)
            )
            if imported_or_shared:
                updated["reviewedContentHash"] = None
        elif payload.enabled is True:
            if imported_or_shared:
                if not expected_hash:
                    raise _prompt_error(
                        409,
                        "content_changed",
                        "Review the current skill version before enabling it",
                    )
                # Anti-stale guard only (pass-2 #3) — see
                # _skill_review_hash: not proof of human review.
                submitted_hash = payload.reviewedContentHash
                if submitted_hash is not None:
                    if submitted_hash != expected_hash:
                        raise _prompt_error(
                            409,
                            "content_changed",
                            "Review the current skill version before enabling it",
                        )
                elif existing.get("reviewedContentHash") != expected_hash:
                    raise _prompt_error(
                        409,
                        "content_changed",
                        "Review the current skill version before enabling it",
                    )
                updated["reviewHash"] = expected_hash
                updated["reviewedContentHash"] = expected_hash
            updated["enabled"] = True
        elif payload.enabled is False:
            updated["enabled"] = False
            # An enabled skill has already crossed the review gate. Record that
            # fact when disabling so another replica can re-enable it without
            # showing the warning again.
            if (
                imported_or_shared
                and existing.get("enabled")
                and expected_hash
                and not existing.get("reviewedContentHash")
            ):
                updated["reviewHash"] = expected_hash
                updated["reviewedContentHash"] = expected_hash
        updated["updatedAt"] = utc_now()

        result = await _dl_skill(data_layer.update_skill(updated))  # type: ignore[arg-type]
        return JSONResponse(content=result)


@skills_router.delete("/project/skills/{skill_id}")
async def delete_user_skill(
    request: Request,
    skill_id: str,
    current_user: UserParam,
):
    """Delete one of the current user's skills."""
    data_layer = _skills_data_layer()
    async with _mutation_lock(f"skill-mutation:{skill_id}", "Skill"):
        user_id = await _get_user_id(current_user, data_layer)
        deleted = await _dl_skill(data_layer.delete_skill(skill_id, user_id))
        if not deleted:
            raise HTTPException(status_code=404, detail="Skill not found")
        return JSONResponse(content={"success": True})


@skills_router.post("/project/skills/{skill_id}/share")
async def share_user_skill(
    request: Request,
    skill_id: str,
    payload: ShareSkillRequest,
    current_user: UserParam,
):
    """Toggle sharing of a skill (owner only). Returns the public URL."""
    data_layer = _skills_data_layer()
    _require_skill_sharing(data_layer)
    _require_authenticated_sharing(current_user)
    async with _mutation_lock(f"skill-mutation:{skill_id}", "Skill"):
        user_id = await _get_user_id(current_user, data_layer)
        existing = await _dl_skill(data_layer.get_skill(skill_id, user_id))
        if not existing:
            raise HTTPException(status_code=404, detail="Skill not found")
        if payload.isShared:
            _validate_skill(
                existing["title"],
                existing.get("description", ""),
                existing["content"],
            )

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
        result = await _dl_skill(data_layer.update_skill(updated))  # type: ignore[arg-type]
        return JSONResponse(content={"skill": result, "shareUrl": f"/skill/{skill_id}"})


@skills_router.get("/project/skill/share/{skill_id}")
async def get_shared_skill(
    request: Request,
    skill_id: str,
):
    """Return a sanitized preview of a shared skill."""
    data_layer = _skills_data_layer()
    _require_skill_sharing(data_layer)
    skill = await _shared_skill_or_404(data_layer, skill_id)
    versions = await _skill_versions(data_layer, skill_id)
    head = latest_head(versions)

    # Public projection only: no userId, createdBy, enabled or import label.
    return _no_store(
        JSONResponse(
            content={
                "id": skill["id"],
                "title": skill["title"],
                "description": skill.get("description", ""),
                "content": skill["content"],
                "version": int(head["version"])
                if head
                else int(skill.get("version") or 1),
                "currentVersionId": head["id"] if head else None,
                "contentHash": head["contentHash"]
                if head
                else skill.get("contentHash"),
                "updatedAt": skill["updatedAt"],
                "sharedAt": skill.get("sharedAt"),
                "authorLabel": skill.get("authorLabel", "Chainlit NG user"),
            }
        )
    )


@skills_router.get("/project/skill/share/{skill_id}/versions")
async def get_shared_skill_versions(
    request: Request,
    skill_id: str,
):
    """List version metadata for a shared skill, newest first."""
    data_layer = _skills_data_layer()
    _require_skill_sharing(data_layer)
    skill = await _shared_skill_or_404(data_layer, skill_id)
    versions = await _skill_versions(data_layer, skill_id)
    ordered = sorted(
        public_versions(skill, versions),
        key=lambda version: int(version["version"]),
        reverse=True,
    )
    return _no_store(
        JSONResponse(
            content=[
                public_version(version, include_author=False) for version in ordered
            ]
        )
    )


@skills_router.get("/project/skill/share/{skill_id}/versions/{version_id}")
async def get_shared_skill_version(
    request: Request,
    skill_id: str,
    version_id: str,
):
    """Return one version snapshot of a shared skill."""
    data_layer = _skills_data_layer()
    _require_skill_sharing(data_layer)
    skill = await _shared_skill_or_404(data_layer, skill_id)
    versions = await _skill_versions(data_layer, skill_id)
    if version_id not in {
        version["id"] for version in public_versions(skill, versions)
    }:
        raise HTTPException(status_code=404, detail="Skill version not found")
    version = await _dl_skill(data_layer.get_prompt_version(skill_id, version_id))
    if not version:
        raise HTTPException(status_code=404, detail="Skill version not found")
    return _no_store(
        JSONResponse(content=public_version(version, include_author=False))
    )


@skills_router.post("/project/skill/share/{skill_id}/add")
async def add_shared_skill(
    request: Request,
    skill_id: str,
    current_user: UserParam,
    payload: Optional[AddSharedSkillRequest] = None,
):
    """Copy a shared skill as a disabled, pinned copy owned by the caller."""
    data_layer = _skills_data_layer()
    _require_skill_sharing(data_layer)
    _require_authenticated_sharing(current_user)
    user_id = await _get_user_id(current_user, data_layer)
    async with _mutation_locks(
        [
            f"skill-library:{user_id}",
            f"skill-copy:{user_id}:{skill_id}",
            f"skill-mutation:{skill_id}",
        ],
        "Skill",
    ):
        source = await _shared_skill_or_404(data_layer, skill_id)
        existing = await _dl_skill(data_layer.list_skills(user_id))
        if any(item.get("sourcePromptId") == skill_id for item in existing):
            raise _prompt_error(
                409, "already_added", "This shared skill is already in your library"
            )
        if len(existing) >= MAX_SKILLS:
            raise HTTPException(
                status_code=400, detail=f"At most {MAX_SKILLS} skills per user"
            )

        versions = await _skill_versions(data_layer, skill_id)
        visible = public_versions(source, versions)
        target: Optional[Dict[str, Any]] = None
        requested_version = payload.versionId if payload else None
        if requested_version:
            if requested_version not in {version["id"] for version in visible}:
                raise HTTPException(status_code=404, detail="Skill version not found")
            target = await _dl_skill(
                data_layer.get_prompt_version(skill_id, requested_version)
            )
            if not target:
                raise HTTPException(status_code=404, detail="Skill version not found")
        else:
            head = latest_head(visible)
            if head:
                target = await _dl_skill(
                    data_layer.get_prompt_version(skill_id, head["id"])
                )
        if target is None:
            raise _prompt_error(
                409, "source_unavailable", "The shared skill has no versions"
            )

        _validate_skill(
            target["title"], target.get("description") or "", target["content"]
        )
        _check_skill_name(target["title"], existing, code="name_taken")

        import uuid as _uuid

        now = utc_now()
        copy = _skill_row(
            str(_uuid.uuid4()),
            user_id,
            target["title"],
            target.get("description") or "",
            target["content"],
            False,
            content_hash=target["contentHash"],
            source_prompt_id=skill_id,
            pinned_version_id=target["id"],
            pinned_content_hash=target["contentHash"],
            pinned_at=now,
            update_seen_version_id=target["id"],
        )
        copy["pinnedVersion"] = target["version"]
        copy["createdAt"] = now
        copy["updatedAt"] = now
        created = await _dl_skill(data_layer.create_skill(copy))
        return JSONResponse(content=created)


@skills_router.post("/project/skills/{skill_id}/updates/seen")
async def mark_skill_update_seen(
    request: Request,
    skill_id: str,
    payload: SkillSeenUpdateRequest,
    current_user: UserParam,
):
    """Acknowledge a source version; the stored notice never moves down."""
    data_layer = _skills_data_layer()
    _require_skill_sharing(data_layer)
    async with _mutation_lock(f"skill-mutation:{skill_id}", "Skill"):
        user_id = await _get_user_id(current_user, data_layer)
        skill = await _dl_skill(data_layer.get_skill(skill_id, user_id))
        if not skill:
            raise HTTPException(status_code=404, detail="Skill not found")
        if not skill.get("sourcePromptId"):
            raise _prompt_error(
                409, "not_pinned", "This skill is not pinned to a source"
            )
        source = await _dl_skill(data_layer.get_shared_skill(skill["sourcePromptId"]))
        if not source:
            raise _prompt_error(
                409, "source_unavailable", "The source skill is no longer available"
            )

        clamped = await _dl_skill(
            data_layer.ack_skill_update(user_id, skill_id, payload.version)
        )
        updated = await _dl_skill(data_layer.get_skill(skill_id, user_id))
        return JSONResponse(
            content={
                "skillId": skill_id,
                "version": clamped,
                "updateSeenVersionId": (updated or {}).get("updateSeenVersionId"),
            }
        )


@skills_router.post("/project/skills/{skill_id}/update-from-source")
async def update_skill_from_source(
    request: Request,
    skill_id: str,
    payload: UpdateSkillFromSourceRequest,
    current_user: UserParam,
):
    """Apply a source version to a pinned skill, disabling it for review."""
    data_layer = _skills_data_layer()
    _require_skill_sharing(data_layer)
    user_id = await _get_user_id(current_user, data_layer)
    async with _locked_pinned_source(data_layer, user_id, skill_id, skill=True) as (
        skill,
        source,
    ):
        source_id = source["id"]
        source_versions = await _skill_versions(data_layer, source_id)
        visible = public_versions(source, source_versions)
        if not visible:
            raise _prompt_error(
                409, "source_unavailable", "The source skill has no versions"
            )

        target: Optional[Dict[str, Any]] = None
        if payload.versionId:
            if payload.versionId not in {version["id"] for version in visible}:
                raise _prompt_error(
                    409,
                    "version_conflict",
                    "That version does not belong to the source",
                )
            target = await _dl_skill(
                data_layer.get_prompt_version(source_id, payload.versionId)
            )
            if not target or target.get("kind") != "skill":
                raise _prompt_error(
                    409,
                    "version_conflict",
                    "That version does not belong to the source",
                )
        else:
            head = latest_head(visible)
            if head:
                target = await _dl_skill(
                    data_layer.get_prompt_version(source_id, head["id"])
                )
        if target is None:
            raise _prompt_error(
                409, "source_unavailable", "The source skill has no versions"
            )

        _validate_skill(
            target["title"], target.get("description") or "", target["content"]
        )
        local_versions = await _skill_versions(data_layer, skill_id)
        local_head = latest_head(local_versions)
        local_hash = local_head["contentHash"] if local_head else None

        if (
            payload.expectedLocalHash is not None
            and payload.expectedLocalHash != local_hash
        ):
            raise _prompt_error(
                409,
                "preview_stale",
                "The skill changed after the preview; review the update again",
            )
        pinned_hash = skill.get("pinnedContentHash")
        if pinned_hash and local_hash != pinned_hash and not payload.confirm:
            raise _prompt_error(
                409,
                "local_changes",
                "This skill has local edits; confirm to replace them",
            )

        now = utc_now()
        updated = dict(skill)
        updated["title"] = target["title"]
        updated["description"] = target.get("description") or ""
        updated["content"] = target["content"]
        updated["enabled"] = False
        updated["isShared"] = False
        updated["pinnedVersionId"] = target["id"]
        updated["pinnedVersion"] = target["version"]
        updated["pinnedContentHash"] = target["contentHash"]
        updated["pinnedAt"] = now
        updated["updateSeenVersionId"] = target["id"]
        updated["reviewedContentHash"] = None
        updated["updatedAt"] = now
        result = await _dl_skill(data_layer.update_skill(updated))  # type: ignore[arg-type]
        return JSONResponse(content=result)


@skills_router.post("/project/skills/{skill_id}/detach")
async def detach_skill(
    request: Request,
    skill_id: str,
    current_user: UserParam,
):
    """Remove a skill's source pin while keeping the skill and its history."""
    data_layer = _skills_data_layer()
    _require_skill_sharing(data_layer)
    async with _mutation_lock(f"skill-mutation:{skill_id}", "Skill"):
        user_id = await _get_user_id(current_user, data_layer)
        skill = await _dl_skill(data_layer.get_skill(skill_id, user_id))
        if not skill:
            raise HTTPException(status_code=404, detail="Skill not found")
        if not skill.get("sourcePromptId"):
            raise _prompt_error(
                409, "not_pinned", "This skill is not pinned to a source"
            )
        if not skill.get("enabled"):
            raise _prompt_error(
                409,
                "review_required",
                "Review and enable this skill before detaching it",
            )

        updated = dict(skill)
        updated["sourcePromptId"] = None
        updated["pinnedVersionId"] = None
        updated["pinnedContentHash"] = None
        updated["pinnedAt"] = None
        updated["updateSeenVersionId"] = None
        updated["updatedAt"] = utc_now()
        result = await _dl_skill(data_layer.update_skill(updated))  # type: ignore[arg-type]
        return JSONResponse(content=result)


@skills_router.get("/project/skills/{skill_id}/versions")
async def list_skill_versions(
    request: Request,
    skill_id: str,
    current_user: UserParam,
):
    """List immutable versions for one of the current user's skills."""
    data_layer = _skills_data_layer()
    _require_skill_versions(data_layer)
    user_id = await _get_user_id(current_user, data_layer)
    skill = await _dl_skill(data_layer.get_skill(skill_id, user_id))
    if not skill:
        raise HTTPException(status_code=404, detail="Skill not found")
    versions = await _skill_versions(data_layer, skill_id)
    ordered = sorted(
        versions, key=lambda version: int(version["version"]), reverse=True
    )
    return _no_store(
        JSONResponse(
            content=[
                public_version(version, include_author=True) for version in ordered
            ]
        )
    )


@skills_router.get("/project/skills/{skill_id}/versions/{version_id}")
async def get_skill_version(
    request: Request,
    skill_id: str,
    version_id: str,
    current_user: UserParam,
):
    """Return one immutable version of the current user's skill."""
    data_layer = _skills_data_layer()
    _require_skill_versions(data_layer)
    user_id = await _get_user_id(current_user, data_layer)
    skill = await _dl_skill(data_layer.get_skill(skill_id, user_id))
    if not skill:
        raise HTTPException(status_code=404, detail="Skill not found")
    version = await _dl_skill(data_layer.get_prompt_version(skill_id, version_id))
    if not version:
        raise HTTPException(status_code=404, detail="Skill version not found")
    return _no_store(JSONResponse(content=public_version(version, include_author=True)))


def mount(target) -> bool:
    """Mount the skills router on the app; return True (flag checked by caller)."""
    target.include_router(skills_router)
    return True
