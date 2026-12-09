"""Confined resolution of public/asset file paths."""

from pathlib import Path

from fastapi import HTTPException

from chainlit._utils import is_path_inside


def _resolve_static_file(base_path: Path, filename: str) -> Path:
    """Resolve one request path under base_path, rejecting NUL and escapes.

    ``Path.resolve`` raises ValueError on an embedded NUL; the route used to
    turn that into an unauthenticated 500.
    """
    if "\x00" in filename:
        raise HTTPException(status_code=400, detail="Invalid filename")
    try:
        file_path = (base_path / filename).resolve()
    except (OSError, ValueError):
        raise HTTPException(status_code=400, detail="Invalid filename") from None
    if not is_path_inside(file_path, base_path):
        raise HTTPException(status_code=400, detail="Invalid filename")
    return file_path


def _resolve_selected_static_file(file_path: str, root_path: Path) -> Path:
    """Resolve a glob-selected file while confining it to root_path."""
    try:
        relative_path = Path(file_path).relative_to(root_path)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid filename") from None
    return _resolve_static_file(root_path, str(relative_path))
