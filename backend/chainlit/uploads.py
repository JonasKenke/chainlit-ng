"""Spontaneous-upload limits and validation (effective-config aware)."""

import fnmatch
from typing import List, Optional

from starlette.datastructures import UploadFile

from chainlit.config import config
from chainlit.types import AskFileSpec

# Bodies above this size are streamed to disk instead of being read into one
# bytes object. Small uploads keep the existing in-memory path.
_UPLOAD_STREAM_THRESHOLD = 8 * 1024 * 1024
_DEFAULT_MAX_UPLOAD_FILES = 20
_DEFAULT_MAX_UPLOAD_SIZE_MB = 500


def _effective_spontaneous(spontaneous):
    return (
        config.features.spontaneous_file_upload if spontaneous is None else spontaneous
    )


def get_max_upload_files(
    spec: Optional[AskFileSpec], spontaneous=None
) -> Optional[int]:
    """Return the upload limit for an ask, or for spontaneous uploads."""
    if spec is not None:
        return spec.max_files

    spontaneous = _effective_spontaneous(spontaneous)
    if spontaneous is None:
        return _DEFAULT_MAX_UPLOAD_FILES
    return spontaneous.max_files


def get_max_upload_size_bytes(
    spec: Optional[AskFileSpec], spontaneous=None
) -> Optional[int]:
    """Return the configured byte cap, the safety default, or None."""
    if spec is not None:
        max_size_mb = spec.max_size_mb
    else:
        spontaneous = _effective_spontaneous(spontaneous)
        max_size_mb = (
            _DEFAULT_MAX_UPLOAD_SIZE_MB
            if spontaneous is None
            else spontaneous.max_size_mb
        )
    if max_size_mb is None:
        return None
    return int(max_size_mb * 1024 * 1024)


def validate_file_upload(
    file: UploadFile,
    spec: Optional[AskFileSpec] = None,
    spontaneous=None,
):
    """Validate the file upload as configured in config.features.spontaneous_file_upload or by AskFileSpec
    for a specific message.

    Args:
        file (UploadFile): The file to validate.
        spec (AskFileSpec): The file spec to validate against if any.
    Raises:
        ValueError: If the file is not allowed.
    """
    spontaneous = _effective_spontaneous(spontaneous)
    if not spec and spontaneous is not None and not spontaneous.enabled:
        raise ValueError("File upload is not enabled")

    validate_file_mime_type(file, spec, spontaneous)
    validate_file_size(file, spec, spontaneous)


def validate_file_mime_type(
    file: UploadFile, spec: Optional[AskFileSpec], spontaneous=None
):
    """Validate the file mime type as configured in config.features.spontaneous_file_upload.
    Args:
        file (UploadFile): The file to validate.
    Raises:
        ValueError: If the file type is not allowed.
    """

    spontaneous = _effective_spontaneous(spontaneous)
    if not spec and (spontaneous is None or spontaneous.accept is None):
        "Accept is not configured, allowing all file types"
        return

    accept = spontaneous.accept if not spec else spec.accept

    assert isinstance(accept, List) or isinstance(accept, dict), (
        "Invalid configuration for spontaneous_file_upload, accept must be a list or a dict"
    )

    if isinstance(accept, List):
        for pattern in accept:
            if fnmatch.fnmatch(str(file.content_type), pattern):
                return
    elif isinstance(accept, dict):
        for pattern, extensions in accept.items():
            if fnmatch.fnmatch(str(file.content_type), pattern):
                if len(extensions) == 0:
                    return
                for extension in extensions:
                    if file.filename is not None and file.filename.lower().endswith(
                        extension.lower()
                    ):
                        return
    raise ValueError("File type not allowed")


def validate_file_size(file: UploadFile, spec: Optional[AskFileSpec], spontaneous=None):
    """Validate the file size as configured in config.features.spontaneous_file_upload.
    Args:
        file (UploadFile): The file to validate.
    Raises:
        ValueError: If the file size is too large.
    """
    if not spec:
        spontaneous = _effective_spontaneous(spontaneous)
        if spontaneous is not None and spontaneous.max_size_mb is None:
            return

    max_bytes = get_max_upload_size_bytes(spec, spontaneous)
    if max_bytes is not None and file.size is not None and file.size > max_bytes:
        raise ValueError("File size too large")
