import asyncio
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import pytest_asyncio

from chainlit.config import config
from chainlit.context import ChainlitContext, context_var
from chainlit.platform_files import (
    MAX_CONCURRENT_PLATFORM_DOWNLOADS,
    PlatformAttachment,
    download_platform_files,
)
from chainlit.session import HTTPSession


class FakeResponse:
    def __init__(self, body: bytes, client: "FakeClient", status_code=200):
        self.body = body
        self.client = client
        self.status_code = status_code

    async def __aenter__(self):
        self.client.active += 1
        self.client.peak = max(self.client.peak, self.client.active)
        return self

    async def __aexit__(self, *_):
        self.client.active -= 1

    async def aiter_bytes(self, chunk_size=64 * 1024):
        for offset in range(0, len(self.body), chunk_size):
            await asyncio.sleep(0)
            yield self.body[offset : offset + chunk_size]


class FakeClient:
    instances: list["FakeClient"] = []

    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.active = 0
        self.peak = 0
        self.requests = []
        type(self).instances.append(self)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return False

    def stream(self, method, url, **kwargs):
        self.requests.append((method, url, kwargs))
        return FakeResponse(self.client_body(url), self, self.status_code(url))

    @staticmethod
    def client_body(url):
        return bodies[url]

    @staticmethod
    def status_code(url):
        return statuses.get(url, 200)


bodies: dict[str, bytes] = {}
statuses: dict[str, int] = {}


@pytest_asyncio.fixture
async def session(tmp_path, monkeypatch):
    monkeypatch.setattr("chainlit.config.FILES_DIRECTORY", tmp_path)
    FakeClient.instances.clear()
    bodies.clear()
    statuses.clear()
    monkeypatch.setattr("chainlit.platform_files.httpx.AsyncClient", FakeClient)
    session = HTTPSession(
        id="platform-files",
        client_type="webapp",
        thread_id=None,
        user=None,
        token=None,
        user_env={},
    )
    token = context_var.set(ChainlitContext(session=session, emitter=Mock()))
    try:
        yield session
    finally:
        context_var.reset(token)


def configure(monkeypatch, *, max_files=20, max_total_size_mb=1):
    monkeypatch.setattr(
        config.features,
        "spontaneous_file_upload",
        SimpleNamespace(
            max_files=max_files,
            max_size_mb=1,
            max_total_size_mb=max_total_size_mb,
        ),
    )


def attachments(count):
    return [
        PlatformAttachment(
            url=f"https://cdn.example/{index}",
            name=f"file-{index}.bin",
            mime="application/octet-stream",
        )
        for index in range(count)
    ]


@pytest.mark.asyncio
async def test_attachment_count_is_limited_before_any_download(session, monkeypatch):
    configure(monkeypatch, max_files=1)
    for index, attachment in enumerate(attachments(2)):
        bodies[attachment.url] = b"x"

    with pytest.raises(ValueError, match="Too many attachments"):
        await download_platform_files(session, attachments(2))

    assert FakeClient.instances == []
    assert session.files == {}


@pytest.mark.asyncio
async def test_attachment_download_is_streamed_and_size_capped(session, monkeypatch):
    configure(monkeypatch, max_total_size_mb=2)
    attachment = attachments(1)[0]
    bodies[attachment.url] = b"x" * (1024 * 1024 + 1)

    with pytest.raises(ValueError, match="File size too large"):
        await download_platform_files(session, [attachment])

    assert session.files == {}
    assert not list(session.files_dir.glob("*"))


@pytest.mark.asyncio
async def test_aggregate_attachment_bytes_are_capped(session, monkeypatch):
    configure(monkeypatch)
    files = attachments(2)
    for attachment in files:
        bodies[attachment.url] = b"x" * (600 * 1024)

    with pytest.raises(ValueError, match="Total attachment size too large"):
        await download_platform_files(session, files)

    assert sum(item["size"] for item in session.files.values()) <= 1024 * 1024


@pytest.mark.asyncio
async def test_attachment_downloads_have_bounded_concurrency(session, monkeypatch):
    configure(monkeypatch, max_files=5, max_total_size_mb=4)
    files = attachments(MAX_CONCURRENT_PLATFORM_DOWNLOADS + 1)
    for attachment in files:
        bodies[attachment.url] = b"x" * 1024

    elements = await download_platform_files(session, files)

    assert len(elements) == len(files)
    assert FakeClient.instances[0].peak <= MAX_CONCURRENT_PLATFORM_DOWNLOADS
    assert FakeClient.instances[0].kwargs["follow_redirects"] is False
    assert FakeClient.instances[0].kwargs["trust_env"] is False


@pytest.mark.asyncio
async def test_slack_authorization_header_is_forwarded(session, monkeypatch):
    configure(monkeypatch)
    attachment = attachments(1)[0]
    bodies[attachment.url] = b"safe"

    elements = await download_platform_files(
        session,
        [attachment],
        headers={"Authorization": "Bearer slack-token"},
    )

    assert len(elements) == 1
    assert FakeClient.instances[0].requests[0][2]["headers"] == {
        "Authorization": "Bearer slack-token"
    }


@pytest.mark.asyncio
async def test_teams_style_mime_detection_preserves_image_elements(
    session, monkeypatch
):
    configure(monkeypatch)
    attachment = PlatformAttachment(
        url="https://cdn.example/image",
        name="image.png",
        mime="application/octet-stream",
        detect_mime=True,
    )
    bodies[attachment.url] = b"\x89PNG\r\n\x1a\nrest-of-image"

    elements = await download_platform_files(session, [attachment])

    assert elements[0].type == "image"
    stored = session.files[elements[0].chainlit_key]
    assert stored["type"] == "image/png"
