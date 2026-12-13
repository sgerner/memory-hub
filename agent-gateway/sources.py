"""Serve only the file associated with a worker's persisted memory ID."""
import json
import os
import stat
from pathlib import Path
from urllib.parse import quote

from fastapi import HTTPException

ROOTS = {"documents": Path("/data/ingest"), "obsidian": Path("/data/obsidian")}
STATE = Path("/source-state")
MAX_BYTES = 32 * 1024 * 1024


def download_headers(filename: str) -> dict[str, str]:
    return {
        "Content-Disposition": "attachment; filename*=UTF-8''" + quote(Path(filename).name, safe=""),
        "Cache-Control": "private, no-store",
        "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": "default-src 'none'; sandbox",
    }


def open_original(category: str, memory_id: str):
    # Never use writable memory metadata as authority for filesystem access.
    root = ROOTS[category]
    try:
        with (STATE / category / "state.json").open() as handle:
            records = json.load(handle)
        if not isinstance(records, dict):
            raise ValueError()
        matches = [path for path, row in records.items() if isinstance(row, dict)
                   and row.get("id") is not None and str(row["id"]) == memory_id]
        if len(matches) != 1:
            raise ValueError()
        path = Path(matches[0]).relative_to(root)
        if ".." in path.parts or not path.name:
            raise ValueError()
        # Open each component relative to the pinned directory descriptor.
        flags = os.O_RDONLY | os.O_NOFOLLOW
        folder = os.open(root, flags | os.O_DIRECTORY)
        try:
            for part in path.parts[:-1]:
                child = os.open(part, flags | os.O_DIRECTORY, dir_fd=folder)
                os.close(folder)
                folder = child
            fd = os.open(path.name, flags | os.O_NONBLOCK, dir_fd=folder)
        finally:
            os.close(folder)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                raise ValueError()
            if info.st_size > MAX_BYTES:
                raise HTTPException(413, "Original exceeds download limit")
            return os.fdopen(fd, "rb"), path.name, info.st_size
        except Exception:
            os.close(fd)
            raise
    except (OSError, ValueError, TypeError) as exc:
        raise HTTPException(404, "Indexed original unavailable") from exc
