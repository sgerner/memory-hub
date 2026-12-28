"""Bounded file actions for a dedicated, flat workspace directory.

The public entry point is :func:`run`.  It intentionally uses only the
standard library and only files directly inside the supplied root:

* ``list`` -- paginate valid ``.md`` / ``.txt`` / ``.json`` text files
* ``read`` -- read a bounded character page of one file
* ``create`` -- create a new file without overwriting an existing entry
* ``replace`` -- replace a file only when its current SHA-256 matches
  ``expectedSha256``
* ``append`` -- append only when its current SHA-256 matches
  ``expectedSha256``

Client-caused problems (bad names, traversal, symlinks, hard links,
conflicts, bad paging arguments, invalid UTF-8, oversized content and
similar) are reported as ``ValueError``.

Safety properties:

* names are single flat file names, never paths;
* operations are performed relative to a pinned root directory fd and
  existing files are opened with ``O_NOFOLLOW``;
* regular files with more than one hard link are rejected;
* writes hold an exclusive ``flock`` on the root directory and publish
  via a same-directory temporary file (atomic rename, or link-then-unlink
  for create), so a failed check never leaves a partially written target;
* file sizes and read/list pages are bounded.
"""

from __future__ import annotations

import codecs
import collections
import contextlib
import dataclasses
import errno
import fcntl
import hashlib
import hmac
import os
import re
import secrets
import stat
import threading
import time

__all__ = [
    "run",
    "ALLOWED_EXTENSIONS",
    "MAX_FILE_BYTES",
    "MAX_LIST_LIMIT",
    "DEFAULT_LIST_LIMIT",
    "MAX_READ_LIMIT",
    "DEFAULT_READ_LIMIT",
]

ALLOWED_EXTENSIONS = {".md", ".txt", ".json"}
MAX_FILE_BYTES = 1024 * 1024
MAX_NAME_BYTES = 255
MAX_LIST_LIMIT = 100
DEFAULT_LIST_LIMIT = MAX_LIST_LIMIT
MAX_READ_LIMIT = 16_000
DEFAULT_READ_LIMIT = MAX_READ_LIMIT
_LOCK_TIMEOUT_SECONDS = 5.0
_UTF8_CACHE_MAX_ENTRIES = 32_768

@dataclasses.dataclass(frozen=True, slots=True)
class _CacheEntry:
    valid: bool
    size: int | None = None
    sha256: str | None = None


_UTF8_CACHE_LOCK = threading.Lock()
_UTF8_VALIDATION_CACHE: collections.OrderedDict[tuple[object, ...], _CacheEntry] = (
    collections.OrderedDict()
)

_ACTIONS = {"list", "read", "create", "replace", "append"}
_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")
_FAST_ASCII_NAME_RE = re.compile(
    r"^(?![.\s])[^\x00-\x1f\x7f/\\]*\.(?:md|txt|json)$", re.IGNORECASE
)
_TEMP_PREFIX = ".workspace-files-"

# Canonical argument name -> accepted spellings.  ``expectedSha256`` is
# the documented spelling; the snake_case form is accepted as an alias.
_ALIASES: dict[str, tuple[str, ...]] = {
    "name": ("name", "filename", "path"),
    "content": ("content", "text"),
    "expectedSha256": ("expectedSha256", "expected_sha256"),
    "offset": ("offset",),
    "limit": ("limit",),
}
_ALIAS_TO_CANONICAL = {
    alias: canonical for canonical, aliases in _ALIASES.items() for alias in aliases
}
_ALLOWED_ARGS: dict[str, set[str]] = {
    "list": {"offset", "limit"},
    "read": {"name", "offset", "limit"},
    "create": {"name", "content"},
    "replace": {"name", "content", "expectedSha256"},
    "append": {"name", "content", "expectedSha256"},
}
_REQUIRED_ARGS: dict[str, tuple[str, ...]] = {
    "list": (),
    "read": ("name",),
    "create": ("name", "content"),
    "replace": ("name", "content", "expectedSha256"),
    "append": ("name", "content", "expectedSha256"),
}


class _ChangedRace(Exception):
    """Internal signal: the entry changed while it was being read."""


# --------------------------------------------------------------------------
# validation helpers
# --------------------------------------------------------------------------


def _validate_name(name: object) -> str:
    if not isinstance(name, str):
        raise ValueError("name must be a string")
    if not name:
        raise ValueError("name must not be empty")
    if name in {".", ".."}:
        raise ValueError("name must be a flat file name")
    if "/" in name or "\\" in name or "\x00" in name:
        raise ValueError("name must be a flat file name without path separators")
    if _CONTROL_CHAR_RE.search(name):
        raise ValueError("name must not contain control characters")
    if name != name.strip():
        raise ValueError("name must not have surrounding whitespace")
    if name.startswith("."):
        raise ValueError("hidden file names are not allowed in the workspace")
    try:
        encoded = name.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ValueError("name must be valid UTF-8") from exc
    if len(encoded) > MAX_NAME_BYTES:
        raise ValueError("name is too long")
    dot = name.rfind(".")
    suffix = name[dot:].lower() if dot > 0 else ""
    if suffix not in ALLOWED_EXTENSIONS:
        raise ValueError("only .md, .txt, and .json files are allowed")
    return name


def _normalize_args(action: str, args: object) -> dict[str, object]:
    if not isinstance(args, dict):
        raise ValueError("args must be an object")
    normalized: dict[str, object] = {}
    for key, value in args.items():
        if not isinstance(key, str):
            raise ValueError("argument names must be strings")
        canonical = _ALIAS_TO_CANONICAL.get(key)
        if canonical is None:
            raise ValueError(f"unknown argument: {key}")
        if canonical in normalized and normalized[canonical] != value:
            raise ValueError(f"conflicting values for argument: {canonical}")
        normalized[canonical] = value
    extra = sorted(set(normalized) - _ALLOWED_ARGS[action])
    if extra:
        raise ValueError(f"argument(s) not allowed for {action}: {', '.join(extra)}")
    for required in _REQUIRED_ARGS[action]:
        if required not in normalized:
            raise ValueError(f"{required} is required for {action}")
    return normalized


def _page_args(
    args: dict[str, object], *, default_limit: int, max_limit: int
) -> tuple[int, int]:
    offset = args.get("offset", 0)
    limit = args.get("limit", default_limit)
    if isinstance(offset, bool) or not isinstance(offset, int):
        raise ValueError("offset must be an integer")
    if isinstance(limit, bool) or not isinstance(limit, int):
        raise ValueError("limit must be an integer")
    if offset < 0:
        raise ValueError("offset must be zero or greater")
    if limit < 1 or limit > max_limit:
        raise ValueError(f"limit must be between 1 and {max_limit}")
    return offset, limit


def _content_bytes(content: object) -> bytes:
    if not isinstance(content, str):
        raise ValueError("content must be a string")
    if "\x00" in content:
        raise ValueError("content must be text without NUL characters")
    try:
        data = content.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ValueError("content must be valid UTF-8 text") from exc
    if len(data) > MAX_FILE_BYTES:
        raise ValueError("content exceeds the maximum file size")
    return data


def _expected_sha256(args: dict[str, object]) -> str:
    value = args.get("expectedSha256")
    if not isinstance(value, str) or not _SHA256_RE.fullmatch(value):
        raise ValueError(
            "expectedSha256 must be a 64-character hexadecimal SHA-256 digest"
        )
    return value.lower()


def _decode(data: bytes) -> str:
    if b"\x00" in data:
        raise ValueError("file content is not valid UTF-8 text")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError("file content is not valid UTF-8") from exc


# --------------------------------------------------------------------------
# filesystem helpers (all relative to the pinned root fd)
# --------------------------------------------------------------------------


def _open_root(root: object) -> int:
    if isinstance(root, (bytes, bool)):
        raise ValueError("root must be a path string")
    try:
        root_str = os.fspath(root)  # type: ignore[arg-type]
    except TypeError as exc:
        raise ValueError("root must be a path string") from exc
    if not isinstance(root_str, str) or not root_str or "\x00" in root_str:
        raise ValueError("root must be a non-empty path string")
    # A trailing slash (or "/.") would let the kernel resolve a symlinked
    # root despite O_NOFOLLOW, so strip those decorations before opening.
    if root_str not in {"/", "."}:
        root_str = root_str.rstrip("/")
        while root_str.endswith("/."):
            root_str = root_str[:-2].rstrip("/")
        root_str = root_str or "/"
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    flags |= getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(root_str, flags)
    except FileNotFoundError as exc:
        raise ValueError("workspace root does not exist") from exc
    except NotADirectoryError as exc:
        raise ValueError("workspace root is not a directory") from exc
    except PermissionError as exc:
        raise ValueError("workspace root is not accessible") from exc
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ValueError("workspace root must not be a symlink") from exc
        raise ValueError("workspace root is not accessible") from exc
    try:
        info = os.fstat(fd)
    except OSError as exc:
        os.close(fd)
        raise ValueError("workspace root is not accessible") from exc
    if not stat.S_ISDIR(info.st_mode):
        os.close(fd)
        raise ValueError("workspace root is not a directory")
    return fd


@contextlib.contextmanager
def _locked(root_fd: int, *, exclusive: bool):
    operation = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
    deadline = time.monotonic() + _LOCK_TIMEOUT_SECONDS
    while True:
        try:
            fcntl.flock(root_fd, operation | fcntl.LOCK_NB)
            break
        except BlockingIOError:
            if time.monotonic() >= deadline:
                raise ValueError("workspace is busy; try again")
            time.sleep(0.01)
        except InterruptedError:
            continue
        except OSError as exc:
            raise ValueError("workspace cannot be locked") from exc
    try:
        yield
    finally:
        try:
            fcntl.flock(root_fd, fcntl.LOCK_UN)
        except OSError:
            pass


def _check_stat(info: os.stat_result) -> None:
    if stat.S_ISLNK(info.st_mode):
        raise ValueError("symlinks are not allowed in the workspace")
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("workspace entry is not a regular file")
    if info.st_nlink != 1:
        raise ValueError("hard-linked files are not allowed in the workspace")
    if info.st_size > MAX_FILE_BYTES:
        raise ValueError("file exceeds the maximum file size")


def _stat_entry(root_fd: int, name: str) -> os.stat_result:
    try:
        info = os.stat(name, dir_fd=root_fd, follow_symlinks=False)
    except FileNotFoundError as exc:
        raise ValueError(f"file does not exist: {name}") from exc
    except OSError as exc:
        raise ValueError(f"file is not accessible: {name}") from exc
    _check_stat(info)
    return info


def _identity(info: os.stat_result) -> tuple[int, int]:
    return (info.st_dev, info.st_ino)


def _snapshot(info: os.stat_result) -> tuple[object, ...]:
    return (
        info.st_dev,
        info.st_ino,
        info.st_mode,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
        info.st_nlink,
    )


def _validation_cache_key(info: os.stat_result) -> tuple[object, ...]:
    return (
        info.st_dev,
        info.st_ino,
        info.st_mode,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
        info.st_nlink,
        info.st_uid,
        info.st_gid,
    )


def _cache_get(key: tuple[object, ...]) -> _CacheEntry | None:
    with _UTF8_CACHE_LOCK:
        result = _UTF8_VALIDATION_CACHE.get(key)
        if result is not None:
            _UTF8_VALIDATION_CACHE.move_to_end(key)
        return result


def _cache_set(
    key: tuple[object, ...],
    entry: _CacheEntry,
    *,
    protect: set[tuple[object, ...]] | None = None,
) -> None:
    with _UTF8_CACHE_LOCK:
        if key in _UTF8_VALIDATION_CACHE:
            _UTF8_VALIDATION_CACHE[key] = entry
            _UTF8_VALIDATION_CACHE.move_to_end(key)
            return
        if (
            protect is not None
            and len(_UTF8_VALIDATION_CACHE) >= _UTF8_CACHE_MAX_ENTRIES
        ):
            oldest_key = next(iter(_UTF8_VALIDATION_CACHE), None)
            if oldest_key is None or oldest_key in protect:
                return
        _UTF8_VALIDATION_CACHE[key] = entry
        _UTF8_VALIDATION_CACHE.move_to_end(key)
        while len(_UTF8_VALIDATION_CACHE) > _UTF8_CACHE_MAX_ENTRIES:
            _UTF8_VALIDATION_CACHE.popitem(last=False)


def _read_existing(root_fd: int, name: str) -> tuple[bytes, os.stat_result]:
    """Read a snapshot of *name*, verifying the entry did not change under us."""
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    flags |= getattr(os, "O_CLOEXEC", 0)
    for _ in range(3):
        try:
            fd = os.open(name, flags, dir_fd=root_fd)
        except FileNotFoundError as exc:
            raise ValueError(f"file does not exist: {name}") from exc
        except PermissionError as exc:
            raise ValueError(f"file is not accessible: {name}") from exc
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise ValueError("symlinks are not allowed in the workspace") from exc
            raise ValueError(f"file is not accessible: {name}") from exc
        try:
            before = os.fstat(fd)
            _check_stat(before)
            chunks: list[bytes] = []
            total = 0
            while total <= MAX_FILE_BYTES:
                chunk = os.read(fd, min(65536, MAX_FILE_BYTES + 1 - total))
                if not chunk:
                    break
                chunks.append(chunk)
                total += len(chunk)
            if total > MAX_FILE_BYTES:
                raise ValueError("file exceeds the maximum file size")
            data = b"".join(chunks)
            after = os.fstat(fd)
            if _snapshot(before)[:2] != _snapshot(after)[:2] or (
                before.st_size,
                before.st_mtime_ns,
                before.st_ctime_ns,
            ) != (after.st_size, after.st_mtime_ns, after.st_ctime_ns):
                raise _ChangedRace
            try:
                current = os.stat(name, dir_fd=root_fd, follow_symlinks=False)
            except OSError as exc:
                raise _ChangedRace from exc
            if _identity(current) != _identity(before):
                raise _ChangedRace
            return data, before
        except _ChangedRace:
            continue
        except OSError as exc:
            raise ValueError(f"file is not accessible: {name}") from exc
        finally:
            os.close(fd)
    raise ValueError("file changed while it was being read; retry the operation")


def _validate_existing_utf8(
    root_fd: int, name: str
) -> tuple[bool, int, os.stat_result]:
    """Stream-validate *name* as UTF-8 text without buffering the whole file."""
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    flags |= getattr(os, "O_CLOEXEC", 0)
    for _ in range(3):
        try:
            fd = os.open(name, flags, dir_fd=root_fd)
        except FileNotFoundError as exc:
            raise ValueError(f"file does not exist: {name}") from exc
        except PermissionError as exc:
            raise ValueError(f"file is not accessible: {name}") from exc
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise ValueError("symlinks are not allowed in the workspace") from exc
            raise ValueError(f"file is not accessible: {name}") from exc
        try:
            before = os.fstat(fd)
            _check_stat(before)
            decoder = codecs.getincrementaldecoder("utf-8")()
            total = 0
            valid = True
            while total <= MAX_FILE_BYTES:
                chunk = os.read(fd, min(65536, MAX_FILE_BYTES + 1 - total))
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_FILE_BYTES:
                    raise ValueError("file exceeds the maximum file size")
                if b"\x00" in chunk:
                    valid = False
                    break
                try:
                    decoder.decode(chunk, final=False)
                except UnicodeDecodeError:
                    valid = False
                    break
            if valid:
                try:
                    decoder.decode(b"", final=True)
                except UnicodeDecodeError:
                    valid = False
            after = os.fstat(fd)
            if _snapshot(before)[:2] != _snapshot(after)[:2] or (
                before.st_size,
                before.st_mtime_ns,
                before.st_ctime_ns,
            ) != (after.st_size, after.st_mtime_ns, after.st_ctime_ns):
                raise _ChangedRace
            try:
                current = os.stat(name, dir_fd=root_fd, follow_symlinks=False)
            except OSError as exc:
                raise _ChangedRace from exc
            if _identity(current) != _identity(before):
                raise _ChangedRace
            return valid, total, before
        except _ChangedRace:
            continue
        except OSError as exc:
            raise ValueError(f"file is not accessible: {name}") from exc
        finally:
            os.close(fd)
    raise ValueError("file changed while it was being read; retry the operation")


def _cache_written_file(
    root_fd: int,
    name: str,
    fd: int,
    written_info: os.stat_result,
    size: int,
    digest: str,
) -> None:
    try:
        after_fd = os.fstat(fd)
        _check_stat(after_fd)
        current = os.stat(name, dir_fd=root_fd, follow_symlinks=False)
        _check_stat(current)
    except (ValueError, OSError):
        return
    if _identity(after_fd) != _identity(written_info):
        return
    if _validation_cache_key(current) != _validation_cache_key(after_fd):
        return
    if (
        after_fd.st_size != size
        or after_fd.st_mtime_ns != written_info.st_mtime_ns
        or after_fd.st_mode != written_info.st_mode
        or after_fd.st_uid != written_info.st_uid
        or after_fd.st_gid != written_info.st_gid
    ):
        return
    _cache_set(
        _validation_cache_key(current),
        _CacheEntry(valid=True, size=size, sha256=digest),
    )


def _revalidate_unchanged(
    root_fd: int, name: str, snapshot_info: os.stat_result
) -> None:
    current = _stat_entry(root_fd, name)
    if _snapshot(current) != _snapshot(snapshot_info):
        raise ValueError("file changed while it was being written; retry the operation")


def _unlink_quiet(root_fd: int, name: str) -> None:
    try:
        os.unlink(name, dir_fd=root_fd)
    except OSError:
        pass


def _fsync_root(root_fd: int) -> None:
    try:
        os.fsync(root_fd)
    except OSError:
        pass


def _write_temp(
    root_fd: int, data: bytes, mode: int
) -> tuple[str, int, os.stat_result]:
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    flags |= getattr(os, "O_CLOEXEC", 0)
    for _ in range(10):
        temp_name = f"{_TEMP_PREFIX}{os.getpid()}-{secrets.token_hex(8)}.tmp"
        try:
            fd = os.open(temp_name, flags, 0o600, dir_fd=root_fd)
        except FileExistsError:
            continue
        except OSError as exc:
            raise ValueError("could not create a temporary workspace file") from exc
        try:
            os.fchmod(fd, mode)
            view = memoryview(data)
            while view:
                written = os.write(fd, view)
                if written <= 0:
                    raise OSError("short write to temporary workspace file")
                view = view[written:]
            os.fsync(fd)
            written_info = os.fstat(fd)
        except BaseException:
            os.close(fd)
            _unlink_quiet(root_fd, temp_name)
            raise
        return temp_name, fd, written_info
    raise ValueError("could not create a temporary workspace file")


def _write_result(action: str, name: str, data: bytes) -> dict:
    return {
        "action": action,
        "name": name,
        "size": len(data),
        "size_bytes": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),
        "success": True,
    }


# --------------------------------------------------------------------------
# actions
# --------------------------------------------------------------------------


def _scan_candidates(root_fd: int) -> list[tuple[str, os.stat_result]]:
    dup_fd = os.dup(root_fd)
    candidates: list[tuple[str, os.stat_result]] = []
    fast_match = _FAST_ASCII_NAME_RE.match
    s_isreg = stat.S_ISREG
    max_file_bytes = MAX_FILE_BYTES
    max_name_bytes = MAX_NAME_BYTES
    try:
        # scandir does not take ownership of a caller-supplied fd.
        with os.scandir(dup_fd) as entries:
            for entry in entries:
                name = entry.name
                if not (
                    len(name) <= max_name_bytes
                    and name.isascii()
                    and fast_match(name) is not None
                ):
                    try:
                        _validate_name(name)
                    except ValueError:
                        continue
                try:
                    info = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                if (
                    not s_isreg(info.st_mode)
                    or info.st_nlink != 1
                    or info.st_size > max_file_bytes
                ):
                    continue
                candidates.append((name, info))
    finally:
        os.close(dup_fd)
    candidates.sort(key=lambda item: item[0])
    return candidates


def _do_list(root_fd: int, args: dict[str, object]) -> dict:
    offset, limit = _page_args(
        args, default_limit=DEFAULT_LIST_LIMIT, max_limit=MAX_LIST_LIMIT
    )
    page_end = offset + limit
    files: list[dict] = []
    valid_count = 0
    with _locked(root_fd, exclusive=False):
        candidates = _scan_candidates(root_fd)
    cache_keys = [_validation_cache_key(info) for _name, info in candidates]
    with _UTF8_CACHE_LOCK:
        cached_entries = [_UTF8_VALIDATION_CACHE.get(key) for key in cache_keys]
    scan_seen: set[tuple[object, ...]] | None = None
    for idx, (name, _info) in enumerate(candidates):
        on_page = offset <= valid_count < page_end
        cached = cached_entries[idx]
        if cached is not None:
            if scan_seen is not None:
                scan_seen.add(cache_keys[idx])
            if not cached.valid:
                continue
            if not on_page:
                valid_count += 1
                continue
            if cached.sha256 is not None:
                files.append(
                    {
                        "name": name,
                        "size": cached.size,
                        "size_bytes": cached.size,
                        "sha256": cached.sha256,
                    }
                )
                valid_count += 1
                continue

        if scan_seen is None:
            scan_seen = set(cache_keys[:idx])

        if on_page:
            try:
                data, read_info = _read_existing(root_fd, name)
            except (ValueError, OSError):
                continue
            read_key = _validation_cache_key(read_info)
            try:
                _decode(data)
            except ValueError:
                _cache_set(read_key, _CacheEntry(valid=False))
                scan_seen.add(read_key)
                continue
            size = len(data)
            digest = hashlib.sha256(data).hexdigest()
            _cache_set(
                read_key,
                _CacheEntry(valid=True, size=size, sha256=digest),
            )
            scan_seen.add(read_key)
            files.append(
                {
                    "name": name,
                    "size": size,
                    "size_bytes": size,
                    "sha256": digest,
                }
            )
            valid_count += 1
        else:
            try:
                is_valid, size, read_info = _validate_existing_utf8(root_fd, name)
            except (ValueError, OSError):
                continue
            read_key = _validation_cache_key(read_info)
            if not is_valid:
                _cache_set(
                    read_key, _CacheEntry(valid=False), protect=scan_seen
                )
                scan_seen.add(read_key)
                continue
            _cache_set(
                read_key,
                _CacheEntry(valid=True, size=size, sha256=None),
                protect=scan_seen,
            )
            scan_seen.add(read_key)
            valid_count += 1
    total = valid_count
    end = offset + len(files)
    next_offset = end if end < total else None
    return {
        "action": "list",
        "files": files,
        "entries": files,
        "offset": offset,
        "limit": limit,
        "total": total,
        "next_offset": next_offset,
    }


def _do_read(root_fd: int, args: dict[str, object]) -> dict:
    name = _validate_name(args.get("name"))
    offset, limit = _page_args(
        args, default_limit=DEFAULT_READ_LIMIT, max_limit=MAX_READ_LIMIT
    )
    with _locked(root_fd, exclusive=False):
        data, _info = _read_existing(root_fd, name)
        text = _decode(data)
    page_text = text[offset : offset + limit]
    end = offset + len(page_text)
    next_offset = end if end < len(text) else None
    return {
        "action": "read",
        "name": name,
        "content": page_text,
        "text": page_text,
        "offset": offset,
        "limit": limit,
        "total": len(text),
        "total_chars": len(text),
        "size": len(data),
        "size_bytes": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),
        "next_offset": next_offset,
        "truncated": next_offset is not None,
    }


def _do_create(
    root_fd: int, name: str, data: bytes
) -> dict:
    try:
        os.stat(name, dir_fd=root_fd, follow_symlinks=False)
    except FileNotFoundError:
        pass
    except OSError as exc:
        raise ValueError(f"file is not accessible: {name}") from exc
    else:
        # Any existing entry (file, link, directory, ...) blocks create.
        raise ValueError(f"file already exists: {name}")

    temp_name, fd, written_info = _write_temp(root_fd, data, 0o644)
    try:
        try:
            try:
                # link(2) atomically installs the new name without ever
                # overwriting an entry that appeared in the meantime.
                os.link(
                    temp_name,
                    name,
                    src_dir_fd=root_fd,
                    dst_dir_fd=root_fd,
                    follow_symlinks=False,
                )
            except FileExistsError as exc:
                raise ValueError(f"file already exists: {name}") from exc
            except OSError as exc:
                raise ValueError(f"could not create file: {name}") from exc
        finally:
            _unlink_quiet(root_fd, temp_name)
        _fsync_root(root_fd)
        result = _write_result("create", name, data)
        _cache_written_file(
            root_fd, name, fd, written_info, len(data), result["sha256"]
        )
        return result
    finally:
        os.close(fd)


def _do_replace_or_append(
    root_fd: int,
    action: str,
    name: str,
    content_data: bytes,
    expected: str,
) -> dict:
    data, info = _read_existing(root_fd, name)
    _decode(data)  # existing workspace files must be UTF-8 text
    digest = hashlib.sha256(data).hexdigest()
    if not hmac.compare_digest(digest, expected):
        raise ValueError(
            "expectedSha256 does not match the current file content; "
            "re-read the file and retry"
        )
    new_data = content_data if action == "replace" else data + content_data
    if len(new_data) > MAX_FILE_BYTES:
        raise ValueError("content exceeds the maximum file size")
    mode = stat.S_IMODE(info.st_mode) & 0o777 or 0o600
    _revalidate_unchanged(root_fd, name, info)

    temp_name, fd, written_info = _write_temp(root_fd, new_data, mode)
    try:
        try:
            _revalidate_unchanged(root_fd, name, info)
            try:
                os.replace(
                    temp_name, name, src_dir_fd=root_fd, dst_dir_fd=root_fd
                )
            except OSError as exc:
                raise ValueError(f"could not write file: {name}") from exc
        except BaseException:
            _unlink_quiet(root_fd, temp_name)
            raise
        _fsync_root(root_fd)
        result = _write_result(action, name, new_data)
        _cache_written_file(
            root_fd, name, fd, written_info, len(new_data), result["sha256"]
        )
        return result
    finally:
        os.close(fd)


# --------------------------------------------------------------------------
# public entry point
# --------------------------------------------------------------------------


def run(root: str, action: str, args: dict) -> dict:
    """Run one workspace action.  See the module docstring for the contract."""
    if not isinstance(action, str) or action not in _ACTIONS:
        raise ValueError(f"unknown action: {action!r}")
    normalized = _normalize_args(action, args)

    # Validate client payloads before touching the filesystem.
    if action == "read":
        _validate_name(normalized.get("name"))
        _page_args(
            normalized, default_limit=DEFAULT_READ_LIMIT, max_limit=MAX_READ_LIMIT
        )
    elif action == "list":
        _page_args(
            normalized, default_limit=DEFAULT_LIST_LIMIT, max_limit=MAX_LIST_LIMIT
        )
    elif action == "create":
        _validate_name(normalized.get("name"))
        _content_bytes(normalized.get("content"))
    elif action in {"replace", "append"}:
        _validate_name(normalized.get("name"))
        _content_bytes(normalized.get("content"))
        _expected_sha256(normalized)

    root_fd = _open_root(root)
    try:
        if action == "list":
            return _do_list(root_fd, normalized)
        if action == "read":
            return _do_read(root_fd, normalized)
        with _locked(root_fd, exclusive=True):
            if action == "create":
                name = _validate_name(normalized.get("name"))
                return _do_create(
                    root_fd, name, _content_bytes(normalized.get("content"))
                )
            name = _validate_name(normalized.get("name"))
            return _do_replace_or_append(
                root_fd,
                action,
                name,
                _content_bytes(normalized.get("content")),
                _expected_sha256(normalized),
            )
        raise AssertionError("unreachable")  # pragma: no cover
    except ValueError:
        raise
    except OSError as exc:
        raise ValueError("workspace operation failed") from exc
    finally:
        os.close(root_fd)
