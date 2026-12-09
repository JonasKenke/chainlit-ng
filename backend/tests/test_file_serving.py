"""Storage/serving policy adopted from upstream 3.1.0 (CVE-2026-110699)."""

import pytest

from chainlit.data.utils import upload_element_file
from chainlit.file_serving import (
    is_active_document,
    served_mime_type,
    storage_object_headers,
)


@pytest.mark.parametrize(
    ("claimed", "expected"),
    [
        ("text/html", ("text/html", False)),
        ("application/xhtml+xml", ("application/xhtml+xml", False)),
        ("image/svg+xml", ("image/svg+xml", False)),
        ("text/plain", ("text/plain", True)),
        ("text/plain; charset=utf-8", ("text/plain; charset=utf-8", True)),
        ("application/pdf", ("application/pdf", True)),
        ("audio/mpeg", ("audio/mpeg", True)),
        ("video/mp4", ("video/mp4", True)),
        ("application/json", ("application/json", False)),
        ("unknown/unknown", ("application/octet-stream", False)),
        ("application/unknown", ("application/octet-stream", False)),
        ("text/html, image/svg+xml", ("application/octet-stream", False)),
        ("", ("application/octet-stream", False)),
        (None, ("application/octet-stream", False)),
    ],
)
def test_served_mime_type(claimed, expected):
    assert served_mime_type(claimed) == expected


@pytest.mark.parametrize(
    ("mime", "expected"),
    [
        ("text/html", True),
        ("application/xhtml+xml", True),
        ("application/xml", True),
        ("text/xml", True),
        ("audio/xml", True),
        ("multipart/x-mixed-replace", True),
        ("image/svg+xml", False),
        ("text/plain", False),
        ("application/json", False),
        ("application/ld+json", False),
    ],
)
def test_is_active_document(mime, expected):
    assert is_active_document(mime) is expected


def test_storage_object_headers_active_document_becomes_octet_attachment():
    mime, disposition = storage_object_headers("text/html", "page.html")
    assert mime == "application/octet-stream"
    assert disposition == 'attachment; filename="page.html"'


def test_storage_object_headers_svg_is_attachment():
    mime, disposition = storage_object_headers("image/svg+xml", "icon.svg")
    assert mime == "image/svg+xml"
    assert disposition == 'attachment; filename="icon.svg"'


def test_storage_object_headers_inline_safe_with_safe_disposition():
    mime, disposition = storage_object_headers(
        "image/png", "shot.png", safe_disposition="inline"
    )
    assert mime == "image/png"
    assert disposition == 'inline; filename="shot.png"'


def test_storage_object_headers_inline_safe_without_safe_disposition():
    mime, disposition = storage_object_headers("text/plain", "notes.txt")
    assert mime == "text/plain"
    assert disposition is None


class DeclaringClient:
    def __init__(self):
        self.calls = []

    async def upload_file(
        self, object_key, data, mime, overwrite=True, content_disposition=None
    ):
        self.calls.append(
            {
                "object_key": object_key,
                "mime": mime,
                "content_disposition": content_disposition,
            }
        )
        return {"url": "https://storage.test/x", "object_key": object_key}


class UndeclaringClient:
    def __init__(self):
        self.calls = []

    async def upload_file(self, object_key, data, mime, overwrite=True):
        self.calls.append({"object_key": object_key, "mime": mime})
        return {"url": "https://storage.test/x", "object_key": object_key}


@pytest.mark.asyncio
@pytest.mark.asyncio
async def test_upload_element_file_passes_disposition_to_declaring_client():
    client = DeclaringClient()
    await upload_element_file(
        client,
        "k/1",
        (chr(60) + "svg/script" + chr(62)).encode(),
        mime="image/svg+xml",
        filename="icon.svg",
        safe_disposition="inline",
        always_passed_disposition=True,
    )
    assert client.calls[0]["mime"] == "image/svg+xml"
    assert client.calls[0]["content_disposition"] == 'attachment; filename="icon.svg"'


@pytest.mark.asyncio
async def test_upload_element_file_downgrades_svg_for_undeclaring_client():
    client = UndeclaringClient()
    await upload_element_file(
        client,
        "k/2",
        (chr(60) + "svg/script" + chr(62)).encode(),
        mime="image/svg+xml",
        filename="icon.svg",
        safe_disposition="inline",
        always_passed_disposition=True,
    )
    assert client.calls[0]["mime"] == "application/octet-stream"


@pytest.mark.asyncio
async def test_upload_element_file_normalizes_html_for_declaring_client():
    client = DeclaringClient()
    await upload_element_file(
        client,
        "k/3",
        (chr(60) + "html/script" + chr(62)).encode(),
        mime="text/html",
        filename="page.html",
        always_passed_disposition=True,
    )
    assert client.calls[0]["mime"] == "application/octet-stream"
    assert client.calls[0]["content_disposition"] == 'attachment; filename="page.html"'
