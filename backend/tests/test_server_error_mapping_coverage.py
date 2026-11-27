from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

import chainlit.server as server_module
from chainlit.prompt_versioning import (
    PromptContentTooLarge,
    PromptDiffTooLarge,
    PromptTitleTooLarge,
    PromptValidationError,
    PromptVersionConflict,
    PromptVersionError,
    PromptVersionLimitReached,
)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "status", "code"),
    [
        (NotImplementedError("no support"), 501, None),
        (PromptValidationError("invalid"), 422, "validation_error"),
        (PromptTitleTooLarge("title"), 413, "title_too_large"),
        (PromptDiffTooLarge("diff"), 413, "diff_too_large"),
        (PromptContentTooLarge("content"), 413, "content_too_large"),
        (PromptVersionLimitReached("limit"), 409, "version_limit_reached"),
        (PromptVersionConflict("conflict"), 409, "version_conflict"),
        (PromptVersionError("version"), 409, "prompt_version_error"),
    ],
)
async def test_dl_prompt_maps_typed_errors(error, status, code):
    async def fail():
        raise error

    with pytest.raises(HTTPException) as exc_info:
        await server_module._dl_prompt(fail())
    assert exc_info.value.status_code == status
    if code:
        assert exc_info.value.detail["code"] == code


@pytest.mark.asyncio
async def test_dl_prompt_returns_success_value():
    async def succeed():
        return {"id": "p1"}

    assert await server_module._dl_prompt(succeed()) == {"id": "p1"}


@pytest.mark.asyncio
async def test_process_teams_activity_requires_auth_header():
    request = SimpleNamespace(headers={})
    with pytest.raises(HTTPException) as exc_info:
        await server_module._process_teams_activity(request)
    assert exc_info.value.status_code == 401


@pytest.mark.asyncio
async def test_process_teams_activity_rejects_invalid_body():
    request = SimpleNamespace(
        headers={"Authorization": "Bearer token"},
        json=AsyncMock(side_effect=ValueError("bad")),
    )
    with pytest.raises(HTTPException) as exc_info:
        await server_module._process_teams_activity(request)
    assert exc_info.value.status_code == 400


@pytest.mark.asyncio
async def test_process_teams_activity_maps_adapter_errors():
    body = {"type": "message"}
    request = SimpleNamespace(
        headers={"Authorization": "Bearer token"},
        json=AsyncMock(return_value=body),
    )
    adapter = SimpleNamespace(process_activity=AsyncMock(side_effect=PermissionError()))
    bot = SimpleNamespace(on_turn=AsyncMock())
    with pytest.raises(HTTPException) as exc_info:
        await server_module._process_teams_activity(request, adapter, bot)
    assert exc_info.value.status_code == 401

    adapter.process_activity.side_effect = RuntimeError("bad")
    with pytest.raises(HTTPException) as exc_info:
        await server_module._process_teams_activity(request, adapter, bot)
    assert exc_info.value.status_code == 400
