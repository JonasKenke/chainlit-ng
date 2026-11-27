import asyncio
from dataclasses import dataclass
from pathlib import Path
from typing import Optional, Sequence

import filetype
import httpx

from chainlit.config import config
from chainlit.element import Element
from chainlit.session import HTTPSession
from chainlit.types import FileReference

MAX_CONCURRENT_PLATFORM_DOWNLOADS = 4
_DEFAULT_MAX_FILES = 20
_DEFAULT_MAX_SIZE_MB = 500
_DEFAULT_MAX_TOTAL_SIZE_MB = 500


@dataclass(frozen=True)
class PlatformAttachment:
    url: str
    name: str
    mime: str
    detect_mime: bool = False


def _limits() -> tuple[Optional[int], Optional[int], Optional[int]]:
    feature = config.features.spontaneous_file_upload
    if feature is None:
        return (
            _DEFAULT_MAX_FILES,
            _DEFAULT_MAX_SIZE_MB * 1024 * 1024,
            _DEFAULT_MAX_TOTAL_SIZE_MB * 1024 * 1024,
        )

    def bytes_value(value: Optional[int]) -> Optional[int]:
        return None if value is None else value * 1024 * 1024

    return (
        feature.max_files,
        bytes_value(feature.max_size_mb),
        bytes_value(getattr(feature, "max_total_size_mb", 500)),
    )


async def download_platform_files(
    session: HTTPSession,
    attachments: Sequence[PlatformAttachment],
    *,
    headers: Optional[dict[str, str]] = None,
) -> list[Element]:
    """Download platform attachments with count, byte, and concurrency caps."""
    files = list(attachments)
    max_files, max_file_bytes, max_total_bytes = _limits()
    if max_files is not None and len(files) > max_files:
        raise ValueError("Too many attachments")
    if not files:
        return []

    semaphore = asyncio.Semaphore(MAX_CONCURRENT_PLATFORM_DOWNLOADS)
    total_lock = asyncio.Lock()
    total_bytes = 0
    persisted_refs: list[FileReference] = []

    async with httpx.AsyncClient(
        follow_redirects=False,
        timeout=httpx.Timeout(30.0),
        trust_env=False,
    ) as client:

        async def download(attachment: PlatformAttachment) -> Optional[Element]:
            nonlocal total_bytes
            if not attachment.url:
                return None
            async with semaphore:
                async with client.stream(
                    "GET", attachment.url, headers=headers
                ) as response:
                    if response.status_code != 200:
                        return None

                    mime = attachment.mime
                    stream = response.aiter_bytes(chunk_size=64 * 1024)
                    if attachment.detect_mime:
                        prefix = bytearray()
                        async for chunk in stream:
                            prefix.extend(chunk)
                            if len(prefix) >= 8192:
                                break
                        first_chunk = bytes(prefix)
                    else:
                        first_chunk = await anext(stream, b"")
                    if attachment.detect_mime:
                        guessed = filetype.guess(first_chunk)
                        if guessed is not None:
                            mime = guessed.mime

                    async def all_chunks():
                        yield first_chunk
                        async for chunk in stream:
                            yield chunk

                    async def capped_chunks():
                        nonlocal total_bytes
                        async for chunk in all_chunks():
                            async with total_lock:
                                if (
                                    max_total_bytes is not None
                                    and total_bytes + len(chunk) > max_total_bytes
                                ):
                                    raise ValueError("Total attachment size too large")
                                total_bytes += len(chunk)
                            yield chunk

                    reference = await session.persist_file(
                        name=attachment.name,
                        mime=mime,
                        fileobj=capped_chunks(),
                        max_bytes=max_file_bytes,
                    )
                    persisted_refs.append(reference)
                    stored = session.files.get(reference["id"])
                    if stored is None:
                        return None
                    return Element.from_dict(
                        {
                            "id": stored["id"],
                            "name": stored["name"],
                            "path": str(stored["path"]),
                            "chainlitKey": stored["id"],
                            "display": "inline",
                            "type": Element.infer_type_from_mime(stored["type"]),
                        }
                    )

        tasks = [asyncio.create_task(download(item)) for item in files]
        try:
            results = await asyncio.gather(*tasks)
        except BaseException:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            for reference in persisted_refs:
                stored = session.files.pop(reference["id"], None)
                if stored is not None:
                    Path(stored["path"]).unlink(missing_ok=True)
            raise

    return [element for element in results if element is not None]
