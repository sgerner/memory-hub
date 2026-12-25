"""Serve only the file associated with a worker's persisted memory ID."""
import json
import os
import stat
import threading
from pathlib import Path
from urllib.parse import quote

from fastapi import HTTPException

ROOTS = {"documents": Path("/data/ingest"), "obsidian": Path("/data/obsidian")}
STATE = Path("/source-state")
MAX_BYTES = 32 * 1024 * 1024
_STATE_LOCK = threading.Lock()
_STATE_CACHE: dict[Path, tuple[tuple[int, int], dict[str, str | None]]] = {}


def _load_id_index(state_path: Path) -> dict[str, str | None]:
    st = state_path.stat()
    sig = (st.st_mtime_ns, st.st_size)
    with _STATE_LOCK:
        cached = _STATE_CACHE.get(state_path)
        if cached is not None and cached[0] == sig:
            return cached[1]
    try:
        with state_path.open() as handle:
            records = json.load(handle)
        if not isinstance(records, dict):
            raise ValueError()
        index: dict[str, str | None] = {}
        for rec_path, row in records.items():
            if isinstance(row, dict) and row.get("id") is not None:
                key = str(row["id"])
                index[key] = None if key in index else rec_path
    except Exception:
        with _STATE_LOCK:
            _STATE_CACHE.pop(state_path, None)
        raise
    with _STATE_LOCK:
        _STATE_CACHE[state_path] = (sig, index)
    return index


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
        index = _load_id_index(STATE / category / "state.json")
        matched = index.get(memory_id)
        if not matched:
            raise ValueError()
        path = Path(matched).relative_to(root)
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
