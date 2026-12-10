import asyncio
from contextlib import asynccontextmanager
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
from chainlit.url_fetch import URLFetchHTTPError, stream_url as real_stream_url

stream_calls: list[dict] = []
fake_state = {"active": 0, "peak": 0}


@asynccontextmanager
async def fake_stream_url(url, *, headers=None, credential_host=None, timeout=None):
    stream_calls.append(
        {
            "url": url,
            "headers": headers,
            "credential_host": credential_host,
            "timeout": timeout,
        }
    )
    status = statuses.get(url, 200)
    if status != 200:
        raise URLFetchHTTPError(status)
    fake_state["active"] += 1
    fake_state["peak"] = max(fake_state["peak"], fake_state["active"])
    try:

        async def chunks():
            body = bodies[url]
            for offset in range(0, len(body), 64 * 1024):
                await asyncio.sleep(0)
                yield body[offset : offset + 64 * 1024]

        yield chunks()
    finally:
        fake_state["active"] -= 1


bodies: dict[str, bytes] = {}
statuses: dict[str, int] = {}


@pytest_asyncio.fixture
async def session(tmp_path, monkeypatch):
    monkeypatch.setattr("chainlit.config.FILES_DIRECTORY", tmp_path)
    stream_calls.clear()
    fake_state.update(active=0, peak=0)
    bodies.clear()
    statuses.clear()
    monkeypatch.setattr("chainlit.platform_files.stream_url", fake_stream_url)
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

    assert stream_calls == []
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
    assert fake_state["peak"] <= MAX_CONCURRENT_PLATFORM_DOWNLOADS
    assert all(call["timeout"] == 30.0 for call in stream_calls)


@pytest.mark.asyncio
async def test_slack_authorization_header_is_forwarded(session, monkeypatch):
    configure(monkeypatch)
    attachment = attachments(1)[0]
    bodies[attachment.url] = b"safe"

    elements = await download_platform_files(
        session,
        [attachment],
        headers={"Authorization": "Bearer slack-token"},
        credential_host="files.slack.com",
    )

    assert len(elements) == 1
    assert stream_calls[0]["headers"] == {"Authorization": "Bearer slack-token"}
    assert stream_calls[0]["credential_host"] == "files.slack.com"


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


@pytest.mark.asyncio
async def test_private_attachment_url_is_skipped_without_download(session, monkeypatch):
    configure(monkeypatch)
    monkeypatch.delenv("CHAINLIT_URL_FETCH_ALLOW_PRIVATE", raising=False)
    monkeypatch.setattr("chainlit.platform_files.stream_url", real_stream_url)
    attachment = PlatformAttachment(
        url="http://169.254.169.254/latest/meta-data/iam/security-credentials/",
        name="credentials.txt",
        mime="text/plain",
    )

    elements = await download_platform_files(session, [attachment])

    assert elements == []
    assert session.files == {}
