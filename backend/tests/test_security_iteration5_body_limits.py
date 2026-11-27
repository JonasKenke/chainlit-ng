from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from starlette.requests import Request

from chainlit import server
from chainlit.auth import get_current_user
from chainlit.config import SpontaneousFileUploadFeature


@pytest.fixture
def client():
    test_client = TestClient(server.app)
    try:
        yield test_client
    finally:
        server.app.dependency_overrides.pop(get_current_user, None)
        test_client.close()


def _json_body(size: int = 2048) -> bytes:
    return b'{"padding":"' + b"x" * size + b'"}'


def _multipart_body(size: int) -> bytes:
    boundary = b"chainlit-iteration5-boundary"
    return (
        b"--"
        + boundary
        + b"\r\n"
        + b'Content-Disposition: form-data; name="file"; filename="large.bin"\r\n'
        + b"Content-Type: application/octet-stream\r\n\r\n"
        + b"x" * size
        + b"\r\n--"
        + boundary
        + b"--\r\n"
    )


def _record_form_calls(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    calls: list[str] = []
    original = Request.form

    async def record(request: Request, *args, **kwargs):
        calls.append(request.headers.get("content-type", ""))
        return await original(request, *args, **kwargs)

    monkeypatch.setattr(Request, "form", record)
    return calls


def test_json_limit_rejects_unauth_declared_body_before_parsing(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("CHAINLIT_CUSTOM_AUTH", "true")
    monkeypatch.setenv("CHAINLIT_MAX_REQUEST_BODY_BYTES", "1024")
    form_calls = _record_form_calls(monkeypatch)

    response = client.post(
        "/mcp", content=_json_body(), headers={"content-type": "application/json"}
    )

    assert response.status_code == 413
    assert form_calls == []


def test_json_limit_rejects_unauth_chunked_body_before_parsing(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("CHAINLIT_CUSTOM_AUTH", "true")
    monkeypatch.setenv("CHAINLIT_MAX_REQUEST_BODY_BYTES", "1024")
    form_calls = _record_form_calls(monkeypatch)
    body = _json_body()

    response = client.post(
        "/mcp",
        content=iter([body[:512], body[512:1024], body[1024:]]),
        headers={"content-type": "application/json"},
    )

    assert response.status_code == 413
    assert form_calls == []


@pytest.mark.parametrize("content_type", [None, "text/plain"])
def test_request_limit_rejects_unauth_body_without_json_content_type(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    content_type: str | None,
):
    monkeypatch.setenv("CHAINLIT_CUSTOM_AUTH", "true")
    monkeypatch.setenv("CHAINLIT_MAX_REQUEST_BODY_BYTES", "1024")
    form_calls = _record_form_calls(monkeypatch)
    headers = {"content-type": content_type} if content_type else {}

    response = client.post("/mcp", content=_json_body(), headers=headers)

    assert response.status_code == 413
    assert form_calls == []


def test_upload_authentication_precedes_multipart_parsing(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("CHAINLIT_CUSTOM_AUTH", "true")
    form_calls = _record_form_calls(monkeypatch)

    response = client.post(
        "/project/file",
        params={"session_id": "unauthenticated"},
        files={"file": ("small.bin", b"body", "application/octet-stream")},
    )

    assert response.status_code == 401
    assert form_calls == []


@pytest.mark.parametrize("chunked", [False, True])
def test_upload_limit_rejects_oversized_body_before_complete_spooling(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    chunked: bool,
):
    server.app.dependency_overrides[get_current_user] = lambda: None
    session = SimpleNamespace(
        id="body-limit-session",
        user=None,
        files={},
        files_spec={},
        uploaded_file_counts={},
        files_dir=tmp_path / "body-limit-session",
    )
    monkeypatch.setattr(
        server.WebsocketSession, "get_by_id", lambda _session_id: session
    )
    monkeypatch.setattr(
        server.config.features,
        "spontaneous_file_upload",
        SpontaneousFileUploadFeature(
            enabled=True,
            accept=["*/*"],
            max_files=20,
            max_size_mb=1,
        ),
    )
    form_calls = _record_form_calls(monkeypatch)
    body = _multipart_body(3 * 1024 * 1024)
    headers = {
        "content-type": "multipart/form-data; boundary=chainlit-iteration5-boundary"
    }
    content = (
        (body[index : index + 65536] for index in range(0, len(body), 65536))
        if chunked
        else body
    )

    response = client.post(
        "/project/file",
        params={"session_id": session.id},
        content=content,
        headers=headers,
    )

    assert response.status_code == 413
    assert len(form_calls) == (1 if chunked else 0)
