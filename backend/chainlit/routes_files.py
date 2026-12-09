"""File upload/download routes."""

from typing import Optional

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse
from starlette.datastructures import UploadFile as StarletteUploadFile
from starlette.responses import JSONResponse

from chainlit.route_helpers import (
    _MULTIPART_OVERHEAD_BYTES,
    UserParam,
    _BodyTooLarge,
    _bounded_receive,
    _require_session_principal,
)
from chainlit.types import AskFileSpec
from chainlit.uploads import (
    _UPLOAD_STREAM_THRESHOLD,
    get_max_upload_files,
    get_max_upload_size_bytes,
    validate_file_upload,
)


def _upload_stream_threshold() -> int:
    import chainlit.server as server_mod

    return getattr(server_mod, "_UPLOAD_STREAM_THRESHOLD", _UPLOAD_STREAM_THRESHOLD)


def _cfg():
    import chainlit.server as server_mod

    return server_mod.config


async def upload_file(
    request: Request,
    current_user: UserParam,
    session_id: str,
    ask_parent_id: Optional[str] = None,
):
    """Upload a file to the session files directory."""

    from chainlit.session import WebsocketSession

    session = WebsocketSession.get_by_id(session_id)

    if not session:
        raise HTTPException(
            status_code=404,
            detail="Session not found",
        )

    _require_session_principal(
        session,
        current_user,
        detail="You are not authorized to upload files for this session",
    )

    spec: AskFileSpec = session.files_spec.get(ask_parent_id, None)
    if not spec and ask_parent_id:
        raise HTTPException(
            status_code=404,
            detail="Parent message not found",
        )

    get_config = getattr(session, "get_config", None)
    spontaneous = (
        get_config().features.spontaneous_file_upload
        if callable(get_config)
        else _cfg().features.spontaneous_file_upload
    )
    if not spec and spontaneous is None:
        raise HTTPException(status_code=400, detail="File upload is not enabled")
    if not spec and spontaneous is not None and not spontaneous.enabled:
        raise HTTPException(status_code=400, detail="File upload is not enabled")

    max_files = get_max_upload_files(spec, spontaneous)
    # Consecutive ask prompts can share a parent step (for example two
    # on_chat_start prompts). Budget each prompt by its own step id so the
    # second prompt does not inherit the first prompt's used slots.
    upload_key = spec.step_id if spec is not None else ask_parent_id
    uploaded = session.uploaded_file_counts.get(upload_key, 0)
    if max_files is not None and uploaded >= max_files:
        raise HTTPException(
            status_code=400,
            detail="File upload limit reached",
        )

    max_bytes = get_max_upload_size_bytes(spec, spontaneous)
    body_limit = (
        max_bytes + _MULTIPART_OVERHEAD_BYTES if max_bytes is not None else None
    )
    if body_limit is not None:
        content_length = request.headers.get("content-length")
        if content_length:
            try:
                declared = int(content_length)
            except ValueError:
                declared = 0
            if declared > body_limit:
                raise _BodyTooLarge

    # FastAPI otherwise calls request.form() before solving current_user. Parse
    # manually only after authentication, session ownership, and count checks,
    # and bound chunked bodies while Starlette is still spooling them.
    limited_request = (
        Request(
            request.scope,
            receive=_bounded_receive(request.receive, body_limit),
        )
        if body_limit is not None
        else request
    )
    # Reserve the slot without an intervening await so concurrent uploads
    # cannot race past max_files; failed parses/validations release it below.
    session.uploaded_file_counts[upload_key] = uploaded + 1
    reserved = True
    form = None
    try:
        form = await limited_request.form(max_files=max_files or 1000)
        file = form.get("file")
        if file is None:
            raise HTTPException(status_code=400, detail="No file uploaded")
        if not isinstance(file, StarletteUploadFile):
            raise HTTPException(status_code=400, detail="No filename for uploaded file")
        if not file.filename:
            raise HTTPException(
                status_code=400,
                detail="No filename for uploaded file",
            )

        if not file.content_type:
            raise HTTPException(
                status_code=400,
                detail="No content type for uploaded file",
            )

        try:
            validate_file_upload(file, spec=spec, spontaneous=spontaneous)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e

        session.files_dir.mkdir(exist_ok=True)

        try:
            if file.size is None or file.size > _upload_stream_threshold():
                # Large or unknown-size bodies are streamed with a hard byte
                # cap instead of being materialized with read().
                file.file.seek(0)
                file_response = await session.persist_file(
                    name=file.filename,
                    mime=file.content_type,
                    fileobj=file.file,
                    max_bytes=max_bytes,
                )
            else:
                content = await file.read()
                if max_bytes is not None and len(content) > max_bytes:
                    raise ValueError("File size too large")
                file_response = await session.persist_file(
                    name=file.filename, content=content, mime=file.content_type
                )
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e)) from None

        response = JSONResponse(content=file_response)
        reserved = False
        return response
    finally:
        if form is not None:
            await form.close()
        if reserved:
            session.uploaded_file_counts[upload_key] -= 1


def register(router: APIRouter) -> None:
    """Mount file routes on the private router."""

    router.post(
        "/project/file",
        openapi_extra={
            "requestBody": {
                "required": True,
                "content": {
                    "multipart/form-data": {
                        "schema": {
                            "type": "object",
                            "required": ["file"],
                            "properties": {
                                "file": {"type": "string", "format": "binary"}
                            },
                        }
                    }
                },
            }
        },
    )(upload_file)

    @router.get("/project/file/{file_id}")
    async def get_file(
        file_id: str,
        session_id: str,
        current_user: UserParam,
    ):
        """Get a file from the session files directory."""
        from chainlit.session import WebsocketSession

        session = WebsocketSession.get_by_id(session_id) if session_id else None

        if not session:
            raise HTTPException(
                status_code=401,
                detail="Unauthorized",
            )

        _require_session_principal(
            session,
            current_user,
            detail="You are not authorized to download files from this session",
        )

        if file_id in session.files:
            from chainlit.element import Element

            file = session.files[file_id]
            mime = Element.normalize_mime(file["type"]) or "application/octet-stream"
            return FileResponse(
                file["path"],
                media_type=mime,
                filename=file.get("name"),
                content_disposition_type=(
                    "inline" if Element.is_browser_rendered_mime(mime) else "attachment"
                ),
                headers={
                    "X-Content-Type-Options": "nosniff",
                    # The URL carries the session id; keep it out of Referer
                    # headers when the rendered document links elsewhere.
                    "Referrer-Policy": "no-referrer",
                },
            )
        else:
            raise HTTPException(status_code=404, detail="File not found")
