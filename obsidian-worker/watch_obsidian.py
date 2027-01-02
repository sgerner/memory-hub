import atexit
import concurrent.futures
import contextlib
import errno
import io
import json
import logging
import os
import signal
import stat
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import NamedTuple, Optional

import requests

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")
logger = logging.getLogger(__name__)

OBSIDIAN_DIR = "/data/obsidian"
STATE_PATH = "/app/config/state.json"
SETTINGS_PATH = "/app/config/settings.json"
STATUS_PATH = os.getenv("STATUS_PATH", "/app/status/obsidian-worker.json")
AGENTMEMORY_URL = os.getenv("AGENTMEMORY_URL", "http://agentmemory:3111")
DEFAULT_SLEEP_INTERVAL = int(os.getenv("SLEEP_INTERVAL", "60"))
DEFAULT_CONTENT_LIMIT = 100000
RECONCILE_PAGE_LIMIT = 250
MEMORY_CATEGORY = "obsidian"


def _parse_positive_int_env(name, default):
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        return max(1, int(raw))
    except (TypeError, ValueError):
        return default


def _parse_non_negative_float_env(name, default):
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        return max(0.0, float(raw))
    except (TypeError, ValueError):
        return default


STATE_FLUSH_INTERVAL = _parse_positive_int_env("STATE_FLUSH_INTERVAL", 50)
STATE_FLUSH_MAX_SECONDS = _parse_non_negative_float_env("STATE_FLUSH_MAX_SECONDS", 5.0)
OBSIDIAN_MEMORY_CONCURRENCY = _parse_positive_int_env("OBSIDIAN_MEMORY_CONCURRENCY", 8)
_shutdown_requested = False
_TASK_CANCELLED = object()


def _resolve_memory_concurrency(concurrency=None):
    raw = OBSIDIAN_MEMORY_CONCURRENCY if concurrency is None else concurrency
    try:
        return max(1, int(raw))
    except (TypeError, ValueError):
        return 8

PUSH_OK = "ok"
PERMANENT_FAILURE = "permanent"
TRANSIENT_FAILURE = "transient"


def _handle_shutdown_signal(signum, _frame):
    global _shutdown_requested
    logger.info("Received signal %s; finishing current item and shutting down...", signum)
    _shutdown_requested = True


def _install_signal_handlers():
    signal.signal(signal.SIGTERM, _handle_shutdown_signal)
    signal.signal(signal.SIGINT, _handle_shutdown_signal)


def _sleep_interruptible(seconds):
    deadline = time.monotonic() + max(0.0, float(seconds))
    while not _shutdown_requested:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(remaining, 1.0))


class ReconciliationError(RuntimeError):
    """Raised when state reconciliation against /memories fails."""


class PushResult(NamedTuple):
    status: str
    memory_id: Optional[str] = None
    error: Optional[str] = None


def classify_http_status(status_code):
    # Auth and throttling failures are worker-wide, not per-file: defer the
    # whole scan (and skip deletions) instead of isolating individual files.
    if 400 <= status_code < 500 and status_code not in (401, 403, 404, 408, 429):
        return PERMANENT_FAILURE
    return TRANSIENT_FAILURE


def _response_error_detail(response, status_code):
    try:
        payload = response.json()
        if isinstance(payload, dict) and payload.get("detail"):
            return f"HTTP {status_code}: {payload['detail']}"
    except Exception:
        pass
    text = getattr(response, "text", None)
    if isinstance(text, str) and text.strip():
        return f"HTTP {status_code}: {text.strip()[:200]}"
    return f"HTTP {status_code}"

def _configure_session_pool(target_session, pool_size):
    try:
        from requests.adapters import HTTPAdapter
    except Exception:
        return
    if not hasattr(target_session, "mount"):
        return
    effective_pool_size = max(10, int(pool_size))
    adapter = HTTPAdapter(pool_connections=effective_pool_size, pool_maxsize=effective_pool_size)
    target_session.mount("http://", adapter)
    target_session.mount("https://", adapter)


session = requests.Session()
_configure_session_pool(session, OBSIDIAN_MEMORY_CONCURRENCY)
session.headers.update({"Authorization": f"Bearer {os.getenv('AGENTMEMORY_TOKEN', '')}"})


def utc_now():
    return datetime.now(timezone.utc).isoformat()


def load_settings():
    settings = {"sleep_interval": DEFAULT_SLEEP_INTERVAL, "content_limit": DEFAULT_CONTENT_LIMIT, "vault_path": ""}
    try:
        with open(SETTINGS_PATH, "r", encoding="utf-8") as handle:
            configured = json.load(handle)
        for key in ("sleep_interval", "content_limit"):
            if key in configured:
                settings[key] = int(configured[key])
        if "vault_path" in configured:
            settings["vault_path"] = str(configured["vault_path"]).strip()
    except FileNotFoundError:
        pass
    except (OSError, ValueError, TypeError, json.JSONDecodeError) as exc:
        logger.error("Could not load settings: %s", exc)
    return settings


def save_status(status):
    os.makedirs(os.path.dirname(STATUS_PATH), exist_ok=True)
    temp_path = f"{STATUS_PATH}.tmp"
    with open(temp_path, "w", encoding="utf-8") as handle:
        json.dump(status, handle)
    os.replace(temp_path, STATUS_PATH)


def _reconcile_marker_path():
    return f"{STATE_PATH}.reconcile"


def _mark_reconcile_needed():
    marker = _reconcile_marker_path()
    marker_dir = os.path.dirname(marker)
    if marker_dir:
        os.makedirs(marker_dir, exist_ok=True)
    with open(marker, "w", encoding="utf-8") as handle:
        handle.write(utc_now())


def _clear_reconcile_marker():
    marker = _reconcile_marker_path()
    try:
        os.remove(marker)
    except FileNotFoundError:
        pass


def quarantine_corrupt_state():
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    backup_path = f"{STATE_PATH}.{timestamp}.corrupt"
    suffix = 1
    while os.path.exists(backup_path):
        backup_path = f"{STATE_PATH}.{timestamp}.{suffix}.corrupt"
        suffix += 1
    # Mark first: a crash between the rename and the marker would otherwise
    # lose the rebuild signal and silently re-remember everything.
    _mark_reconcile_needed()
    os.replace(STATE_PATH, backup_path)
    logger.error("Quarantined corrupt state file to %s", backup_path)
    return backup_path


def fetch_memories_from_api(category=MEMORY_CATEGORY, page_limit=RECONCILE_PAGE_LIMIT):
    effective_limit = max(1, min(int(page_limit), 250))
    rebuilt = {}
    before_id = None

    while True:
        params = {"limit": effective_limit, "include_inactive": "false", "document_max_chars": 1}
        if before_id is not None:
            params["before_id"] = before_id
        try:
            response = session.get(
                f"{AGENTMEMORY_URL}/memories/{category}",
                params=params,
                timeout=35,
            )
            status_code = getattr(response, "status_code", 200)
            if status_code >= 400:
                raise ReconciliationError(
                    f"Failed to reconcile state from /memories/{category}: {_response_error_detail(response, status_code)}"
                )
            response.raise_for_status()
            payload = response.json()
        except ReconciliationError:
            raise
        except Exception as exc:
            raise ReconciliationError(f"Failed to reconcile state from /memories/{category}: {exc}") from exc

        memories = payload.get("memories") if isinstance(payload, dict) else None
        if not isinstance(memories, list):
            raise ReconciliationError(f"Unexpected /memories/{category} payload during state reconciliation")

        if not memories:
            break

        page_ids = []
        for item in memories:
            if not isinstance(item, dict):
                continue
            raw_id = item.get("id")
            if raw_id is None:
                continue
            try:
                numeric_id = int(raw_id)
            except (TypeError, ValueError):
                numeric_id = None
            if numeric_id is not None:
                page_ids.append(numeric_id)

            metadata = item.get("metadata") or {}
            if not isinstance(metadata, dict):
                continue
            file_path = metadata.get("file_path")
            if not file_path or file_path in rebuilt:
                continue
            raw_mtime = metadata.get("mtime")
            try:
                parsed_mtime = float(raw_mtime) if raw_mtime is not None else 0.0
            except (TypeError, ValueError):
                parsed_mtime = 0.0
            rebuilt[str(file_path)] = {"mtime": parsed_mtime, "id": str(raw_id)}

        if len(memories) < effective_limit:
            break

        if not page_ids:
            raise ReconciliationError(f"Cannot advance before_id cursor for /memories/{category}: missing numeric IDs")
        next_before_id = min(page_ids)
        if before_id is not None and next_before_id >= before_id:
            raise ReconciliationError(
                f"Cursor before_id did not advance for /memories/{category}: {next_before_id} >= {before_id}"
            )
        before_id = next_before_id

    return rebuilt


def _pending_sidecar_path():
    state_dir = os.path.dirname(STATE_PATH)
    return os.path.join(state_dir, "state.pending") if state_dir else "state.pending"


_sidecar_lock = threading.Lock()
_sidecar_handle = None
_sidecar_handle_path = None
_sidecar_seq = 0


def _close_pending_sidecar_handle_locked():
    global _sidecar_handle, _sidecar_handle_path
    handle = _sidecar_handle
    _sidecar_handle = None
    _sidecar_handle_path = None
    if handle is not None:
        try:
            handle.close()
        except OSError as exc:
            logger.warning("Could not close pending sidecar handle: %s", exc)


def _close_pending_sidecar_handle():
    with _sidecar_lock:
        _close_pending_sidecar_handle_locked()


def _get_pending_sidecar_seq():
    with _sidecar_lock:
        return _sidecar_seq


atexit.register(_close_pending_sidecar_handle)


def _open_pending_sidecar_handle_locked(sidecar):
    global _sidecar_handle, _sidecar_handle_path
    if _sidecar_handle is not None and (
        _sidecar_handle.closed or _sidecar_handle_path != sidecar
    ):
        _close_pending_sidecar_handle_locked()
    if _sidecar_handle is None:
        try:
            _sidecar_handle = open(sidecar, "a", encoding="utf-8")
        except FileNotFoundError:
            sidecar_dir = os.path.dirname(sidecar)
            if sidecar_dir:
                os.makedirs(sidecar_dir, exist_ok=True)
            _sidecar_handle = open(sidecar, "a", encoding="utf-8")
        _sidecar_handle_path = sidecar
    return _sidecar_handle


def _append_pending_path(file_path):
    global _sidecar_seq
    sidecar = _pending_sidecar_path()
    line = f"{json.dumps(file_path)}\n"
    with _sidecar_lock:
        try:
            handle = _open_pending_sidecar_handle_locked(sidecar)
            handle.write(line)
            handle.flush()
            _sidecar_seq += 1
        except OSError:
            _close_pending_sidecar_handle_locked()
            raise


def _load_pending_sidecar():
    sidecar = _pending_sidecar_path()
    pending_paths = []
    seen = set()
    try:
        with open(sidecar, "r", encoding="utf-8") as handle:
            for raw_line in handle:
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    decoded = json.loads(line)
                except json.JSONDecodeError:
                    logger.warning("Ignoring malformed line in pending sidecar %s", sidecar)
                    continue
                if isinstance(decoded, str) and decoded and decoded not in seen:
                    seen.add(decoded)
                    pending_paths.append(decoded)
    except FileNotFoundError:
        return []
    except OSError as exc:
        logger.warning("Could not read pending sidecar %s: %s", sidecar, exc)
        return []
    return pending_paths


def _clear_pending_sidecar(expected_seq=None):
    sidecar = _pending_sidecar_path()
    with _sidecar_lock:
        if expected_seq is not None and _sidecar_seq != expected_seq:
            return False
        _close_pending_sidecar_handle_locked()
        try:
            os.remove(sidecar)
        except FileNotFoundError:
            pass
        except OSError as exc:
            logger.warning("Could not remove pending sidecar %s: %s", sidecar, exc)
        return True


def _merge_pending_sidecar(state):
    for path in _load_pending_sidecar():
        state[path] = {"mtime": 0, "id": None, "pending": True}
    return state


class StateCheckpointer:
    def __init__(self, state, flush_interval=None, flush_max_seconds=None, on_flush=None, lock=None):
        self.state = state
        raw_interval = STATE_FLUSH_INTERVAL if flush_interval is None else flush_interval
        raw_max_seconds = STATE_FLUSH_MAX_SECONDS if flush_max_seconds is None else flush_max_seconds
        self.flush_interval = max(1, int(raw_interval))
        self.flush_max_seconds = max(0.0, float(raw_max_seconds))
        self.on_flush = on_flush
        self.dirty_count = 0
        self.last_flush_monotonic = time.monotonic()
        self._lock = lock if lock is not None else threading.RLock()
        self._flush_lock = threading.Lock()
        self._generation = 0
        self._flushed_generation = 0

    def record_pending(self):
        with self._lock:
            self._generation += 1
            return self._generation

    def record_dirty(self, count=1):
        with self._lock:
            self._generation += 1
            self.dirty_count += count
            return self._should_flush_locked()

    def mark_dirty(self, count=1):
        if self.record_dirty(count=count):
            self.flush()

    def _should_flush_locked(self):
        if self.dirty_count <= 0:
            return False
        if self.dirty_count >= self.flush_interval:
            return True
        if (time.monotonic() - self.last_flush_monotonic) >= self.flush_max_seconds:
            return True
        return False

    def should_flush(self):
        with self._lock:
            return self._should_flush_locked()

    def flush(self, force=False):
        if force:
            self._flush_lock.acquire()
        elif not self._flush_lock.acquire(blocking=False):
            return False
        try:
            pre_sidecar_seq = _get_pending_sidecar_seq()
            with self._lock:
                if self.dirty_count <= 0 and not force:
                    return False
                snapshot_gen = self._generation
                if snapshot_gen < self._flushed_generation:
                    return False
                snapshot = dict(self.state)
                flushed_dirty = self.dirty_count
            save_state(snapshot)
            with self._lock:
                if snapshot_gen > self._flushed_generation:
                    self._flushed_generation = snapshot_gen
                self.dirty_count = max(0, self.dirty_count - flushed_dirty)
                self.last_flush_monotonic = time.monotonic()
            if self.on_flush is not None:
                if self.on_flush is _clear_pending_sidecar:
                    _clear_pending_sidecar(expected_seq=pre_sidecar_seq)
                else:
                    self.on_flush()
            return True
        finally:
            self._flush_lock.release()


def load_state():
    try:
        with open(STATE_PATH, "r", encoding="utf-8") as handle:
            data = json.load(handle)
        if not isinstance(data, dict):
            raise json.JSONDecodeError("State root must be a JSON object", "", 0)
        return _merge_pending_sidecar(data)
    except FileNotFoundError:
        if os.path.exists(_reconcile_marker_path()):
            logger.warning("State file missing with pending reconciliation marker; rebuilding from /memories/%s", MEMORY_CATEGORY)
            rebuilt = fetch_memories_from_api(MEMORY_CATEGORY)
            save_state(rebuilt)
            _clear_pending_sidecar()
            _clear_reconcile_marker()
            return rebuilt
        return _merge_pending_sidecar({})
    except json.JSONDecodeError as exc:
        logger.error("Corrupt state JSON in %s: %s", STATE_PATH, exc)
        quarantine_corrupt_state()
        rebuilt = fetch_memories_from_api(MEMORY_CATEGORY)
        save_state(rebuilt)
        _clear_pending_sidecar()
        _clear_reconcile_marker()
        logger.info("Rebuilt state with %d tracked notes from /memories/%s", len(rebuilt), MEMORY_CATEGORY)
        return rebuilt
    except OSError as exc:
        logger.error("Could not load state %s: %s", STATE_PATH, exc)
        raise ReconciliationError(f"Could not load state file: {exc}") from exc


def save_state(state):
    state_dir = os.path.dirname(STATE_PATH)
    if state_dir:
        os.makedirs(state_dir, exist_ok=True)
    temp_path = f"{STATE_PATH}.tmp"
    payload = json.dumps(state)
    with open(temp_path, "w", encoding="utf-8") as handle:
        handle.write(payload)
    os.replace(temp_path, STATE_PATH)


def state_mtime(entry):
    return float(entry.get("mtime", 0)) if isinstance(entry, dict) else float(entry)


def state_id(entry):
    return entry.get("id") if isinstance(entry, dict) else None


def state_is_pending(entry):
    return isinstance(entry, dict) and bool(entry.get("pending"))


def reconcile_pending_entries(state, category=MEMORY_CATEGORY):
    pending_paths = []
    seen = set()
    for path, entry in state.items():
        if state_is_pending(entry) and path not in seen:
            seen.add(path)
            pending_paths.append(path)
    for path in _load_pending_sidecar():
        if path not in seen:
            seen.add(path)
            pending_paths.append(path)
    if not pending_paths:
        _clear_pending_sidecar()
        return state
    logger.warning(
        "Reconciling %d pending note(s) against /memories/%s",
        len(pending_paths),
        category,
    )
    remote_state = fetch_memories_from_api(category)
    for path in pending_paths:
        remote_entry = remote_state.get(path)
        if remote_entry is not None:
            state[path] = {"mtime": 0, "id": remote_entry["id"]}
            logger.info("Recovered existing memory %s for pending note %s", remote_entry["id"], path)
        else:
            state.pop(path, None)
    save_state(state)
    _clear_pending_sidecar()
    return state


def push_to_memory(file_path, content, mtime, content_limit, memory_id=None, on_before_remember=None):
    filename = os.path.basename(file_path)
    title = filename.removesuffix(".md")
    payload = {
        "content": f"Title: {title}\n\n{content[:content_limit]}",
        "category": MEMORY_CATEGORY,
        "metadata": {
            "title": title,
            "file_path": file_path,
            "mtime": mtime,
            "needs_enrichment": True,
            "source": "obsidian",
        },
    }
    try:
        if memory_id:
            update_payload = {**payload, "id": str(memory_id)}
            response = session.post(f"{AGENTMEMORY_URL}/update", json=update_payload, timeout=35)
            status_code = getattr(response, "status_code", 200)
            if status_code == 404:
                logger.warning("Memory %s for %s not found; recreating via /remember", memory_id, filename)
                memory_id = None
            elif status_code == 409:
                # Superseded memories are read-only. Retrying cannot succeed, so keep the replacement.
                logger.warning("Memory %s for %s was superseded; leaving it unchanged", memory_id, filename)
                return PushResult(PUSH_OK, str(memory_id), None)
            elif status_code >= 400:
                detail = _response_error_detail(response, status_code)
                classification = classify_http_status(status_code)
                logger.error("Failed to update %s in memory (%s): %s", filename, classification, detail)
                return PushResult(classification, None, detail)
            else:
                response.raise_for_status()
                logger.info("Updated note %s in memory", filename)
                return PushResult(PUSH_OK, str(memory_id), None)

        if on_before_remember is not None:
            on_before_remember()
        response = session.post(f"{AGENTMEMORY_URL}/remember", json=payload, timeout=35)
        status_code = getattr(response, "status_code", 200)
        if status_code >= 400:
            detail = _response_error_detail(response, status_code)
            classification = classify_http_status(status_code)
            logger.error("Failed to save %s to memory (%s): %s", filename, classification, detail)
            return PushResult(classification, None, detail)
        response.raise_for_status()
        new_id = response.json()["memory"]["id"]
        logger.info("Stored note %s in memory", filename)
        return PushResult(PUSH_OK, str(new_id), None)
    except Exception as exc:
        resp = getattr(exc, "response", None)
        resp_status = getattr(resp, "status_code", None)
        if isinstance(resp_status, int) and resp_status >= 400:
            classification = classify_http_status(resp_status)
        else:
            classification = TRANSIENT_FAILURE
        logger.error("Failed to save %s to memory (%s): %s", filename, classification, exc)
        return PushResult(classification, None, str(exc))


def delete_from_memory(file_path, memory_id=None):
    try:
        if memory_id:
            response = session.post(
                f"{AGENTMEMORY_URL}/delete",
                json={"category": MEMORY_CATEGORY, "id": str(memory_id)},
                timeout=10,
            )
        else:
            response = session.post(
                f"{AGENTMEMORY_URL}/search",
                json={"query": "*", "category": MEMORY_CATEGORY, "metadata": {"file_path": file_path}, "limit": 1},
                timeout=35,
            )
            response.raise_for_status()
            results = response.json().get("results", [])
            if not results:
                return True
            response = session.post(
                f"{AGENTMEMORY_URL}/delete",
                json={"category": MEMORY_CATEGORY, "id": str(results[0]["id"])},
                timeout=10,
            )
        if getattr(response, "status_code", None) == 404:
            logger.info("Memory for %s already deleted (HTTP 404)", os.path.basename(file_path))
            return True
        response.raise_for_status()
        logger.info("Deleted %s from memory", os.path.basename(file_path))
        return True
    except Exception as exc:
        logger.error("Failed to delete %s from memory: %s", file_path, exc)
        return False


def is_within_root(base_dir, target_path):
    try:
        base_real = os.path.realpath(base_dir)
        target_real = os.path.realpath(target_path)
        return os.path.commonpath([base_real, target_real]) == base_real
    except (OSError, ValueError):
        return False


def has_symlink_component(base_dir, target_path):
    try:
        if os.path.islink(base_dir):
            return True
        base_abs = os.path.abspath(base_dir)
        target_abs = os.path.abspath(target_path)
        rel_path = os.path.relpath(target_abs, base_abs)
        if rel_path == ".":
            return False
        if rel_path == ".." or rel_path.startswith(f"..{os.sep}") or os.path.isabs(rel_path):
            return True
        current = base_abs
        for part in rel_path.split(os.sep):
            if not part or part == ".":
                continue
            current = os.path.join(current, part)
            if os.path.islink(current):
                return True
        return False
    except (OSError, ValueError):
        return True


def resolve_configured_root(base_dir, configured_path):
    if configured_path is None:
        raw_path = ""
    else:
        raw_path = str(configured_path).strip()

    if raw_path:
        normalized_slashes = raw_path.replace("\\", "/")
        if os.path.isabs(raw_path) or normalized_slashes.startswith("/"):
            logger.warning("Rejecting absolute configured path %r outside %s", raw_path, base_dir)
            return None
        if any(part == ".." for part in normalized_slashes.split("/")):
            logger.warning("Rejecting parent-traversing configured path %r outside %s", raw_path, base_dir)
            return None
        candidate = os.path.join(base_dir, raw_path)
    else:
        candidate = base_dir

    if has_symlink_component(base_dir, candidate) or not is_within_root(base_dir, candidate):
        logger.warning("Rejecting configured path %r that resolves outside or via symlink from %s", raw_path, base_dir)
        return None
    return candidate


def is_safe_regular_file(base_dir, file_path):
    try:
        if os.path.islink(file_path) or has_symlink_component(base_dir, file_path):
            return False
        if not is_within_root(base_dir, file_path):
            return False
        st = os.lstat(file_path)
        return stat.S_ISREG(st.st_mode)
    except (OSError, ValueError):
        return False


_SAFE_OPEN_REJECT_ERRNOS = frozenset(
    err
    for err in (
        errno.ELOOP,
        errno.ENOTDIR,
        errno.ENOENT,
        errno.ENXIO,
        errno.EISDIR,
        getattr(errno, "EOPNOTSUPP", None),
    )
    if err is not None
)


def open_safe_binary_file(base_dir, file_path):
    base_path = Path(base_dir)
    target_path = Path(file_path)
    if base_path.is_absolute() != target_path.is_absolute():
        base_path = Path(os.path.abspath(base_dir))
        target_path = Path(os.path.abspath(file_path))
    try:
        rel_path = target_path.relative_to(base_path)
    except ValueError:
        logger.warning("Skipping unsafe or symlinked file %s", file_path)
        return None
    parts = [part for part in rel_path.parts if part not in ("", ".")]
    if not parts or any(part == ".." for part in parts):
        logger.warning("Skipping unsafe or symlinked file %s", file_path)
        return None

    base_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    dir_flags = base_flags | getattr(os, "O_DIRECTORY", 0)
    file_flags = base_flags | getattr(os, "O_NONBLOCK", 0)

    try:
        folder_fd = os.open(base_dir, dir_flags)
    except OSError as exc:
        if exc.errno in _SAFE_OPEN_REJECT_ERRNOS:
            logger.warning("Refusing to open unsafe base directory for %s: %s", file_path, exc)
            return None
        raise

    try:
        for part in parts[:-1]:
            child_fd = os.open(part, dir_flags, dir_fd=folder_fd)
            os.close(folder_fd)
            folder_fd = child_fd
        fd = os.open(parts[-1], file_flags, dir_fd=folder_fd)
    except OSError as exc:
        if exc.errno in _SAFE_OPEN_REJECT_ERRNOS:
            logger.warning("Refusing to open unsafe or symlinked file %s: %s", file_path, exc)
            return None
        raise
    finally:
        os.close(folder_fd)

    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            logger.warning("Skipping non-regular file %s", file_path)
            os.close(fd)
            return None
        return os.fdopen(fd, "rb")
    except Exception:
        os.close(fd)
        raise


def read_safe_text_file(base_dir, file_path):
    handle = open_safe_binary_file(base_dir, file_path)
    if handle is None:
        return None
    with io.TextIOWrapper(handle, encoding="utf-8", errors="ignore") as text_handle:
        return text_handle.read()


def is_path_under_root(path, root):
    norm_root = os.path.normpath(root)
    norm_path = os.path.normpath(path)
    try:
        return os.path.commonpath([norm_root, norm_path]) == norm_root
    except ValueError:
        return False


def scan_directory(settings):
    logger.info("Scanning Obsidian vault...")
    cycle_started_at = utc_now()
    for mount in filter(None, os.environ.get("OBSIDIAN_REQUIRED_MOUNTS", "").split(os.pathsep)):
        if not os.path.ismount(mount):
            logger.warning("Required Obsidian mount %s unavailable, skipping scan", mount)
            finished_at = utc_now()
            save_status(
                {
                    "service": "obsidian-worker",
                    "status": "waiting",
                    "last_cycle_started_at": cycle_started_at,
                    "last_cycle_finished_at": finished_at,
                    "last_error": f"Required mount unavailable: {mount}",
                    "source": OBSIDIAN_DIR,
                    "updated_at": finished_at,
                }
            )
            return

    vault_root = resolve_configured_root(OBSIDIAN_DIR, settings["vault_path"])
    if vault_root is None:
        finished_at = utc_now()
        save_status(
            {
                "service": "obsidian-worker",
                "status": "waiting",
                "last_cycle_started_at": cycle_started_at,
                "last_cycle_finished_at": finished_at,
                "last_error": f"Invalid vault path: {settings['vault_path']}",
                "source": OBSIDIAN_DIR,
                "updated_at": finished_at,
            }
        )
        return

    if not os.path.exists(vault_root):
        logger.warning("Directory %s does not exist. Waiting...", vault_root)
        finished_at = utc_now()
        save_status(
            {
                "service": "obsidian-worker",
                "status": "waiting",
                "last_cycle_started_at": cycle_started_at,
                "last_cycle_finished_at": finished_at,
                "last_error": f"Missing vault path: {vault_root}",
                "source": vault_root,
                "updated_at": finished_at,
            }
        )
        return

    try:
        state = load_state()
        state = reconcile_pending_entries(state, MEMORY_CATEGORY)
    except (ReconciliationError, OSError) as exc:
        logger.error("Aborting Obsidian scan because state reconciliation failed: %s", exc)
        finished_at = utc_now()
        save_status(
            {
                "service": "obsidian-worker",
                "status": "deferred",
                "last_cycle_started_at": cycle_started_at,
                "last_cycle_finished_at": finished_at,
                "last_error": str(exc),
                "items_processed": 0,
                "source": vault_root,
                "details": {
                    "skipped_roots": [],
                    "failed_files": [],
                },
                "updated_at": finished_at,
            }
        )
        return

    protected_roots = {}

    def skipped_roots_details():
        return [
            {"path": root, "reason": reason}
            for root, reason in protected_roots.items()
        ]

    try:
        entries = os.listdir(vault_root)
    except OSError as exc:
        logger.warning("Vault directory %s is unreadable (%s). Waiting...", vault_root, exc)
        finished_at = utc_now()
        save_status(
            {
                "service": "obsidian-worker",
                "status": "waiting",
                "last_cycle_started_at": cycle_started_at,
                "last_cycle_finished_at": finished_at,
                "last_error": f"Unreadable vault path: {vault_root} ({exc})",
                "source": vault_root,
                "updated_at": finished_at,
            }
        )
        return

    if not entries and any(is_path_under_root(tracked_path, vault_root) for tracked_path in state):
        logger.warning("Vault directory %s is empty while tracked notes exist. Waiting...", vault_root)
        finished_at = utc_now()
        save_status(
            {
                "service": "obsidian-worker",
                "status": "waiting",
                "last_cycle_started_at": cycle_started_at,
                "last_cycle_finished_at": finished_at,
                "last_error": f"Empty vault path while tracked notes exist: {vault_root}",
                "source": vault_root,
                "updated_at": finished_at,
            }
        )
        return

    current_files = set()
    protected_files = set()
    updated_count = 0
    failed_files = []
    state_lock = threading.RLock()
    checkpointer = StateCheckpointer(state, on_flush=_clear_pending_sidecar, lock=state_lock)
    stop_submitting = threading.Event()
    concurrency = _resolve_memory_concurrency()
    transient_error = None

    def mark_pending(path):
        with state_lock:
            state[path] = {"mtime": 0, "id": None, "pending": True}
            checkpointer.record_pending()
        try:
            _append_pending_path(path)
        except OSError as exc:
            logger.warning(
                "Could not append pending path %s to sidecar (%s); falling back to immediate state flush",
                path,
                exc,
            )
            checkpointer.flush(force=True)

    def process_note_task(file_path, mtime, previous_memory_id):
        if stop_submitting.is_set() or _shutdown_requested:
            return _TASK_CANCELLED
        content = read_safe_text_file(OBSIDIAN_DIR, file_path)
        if content is None:
            return None
        if stop_submitting.is_set() or _shutdown_requested:
            return _TASK_CANCELLED
        result = push_to_memory(
            file_path,
            content,
            mtime,
            settings["content_limit"],
            previous_memory_id,
            on_before_remember=lambda path=file_path: mark_pending(path),
        )
        if result.status not in (PUSH_OK, PERMANENT_FAILURE):
            stop_submitting.set()
        return result

    def apply_push_result(file_path, mtime, result):
        nonlocal updated_count, transient_error
        if result is None or result is _TASK_CANCELLED:
            return
        if result.status == PUSH_OK and result.memory_id:
            with state_lock:
                state[file_path] = {"mtime": mtime, "id": result.memory_id}
                updated_count += 1
                should_flush = checkpointer.record_dirty()
            if should_flush:
                checkpointer.flush()
        elif result.status == PERMANENT_FAILURE:
            should_flush = False
            with state_lock:
                if state_is_pending(state.get(file_path)):
                    state.pop(file_path, None)
                    should_flush = checkpointer.record_dirty()
            if should_flush:
                checkpointer.flush()
            failed_files.append({"path": file_path, "error": result.error})
            logger.error(
                "Skipping note %s after permanent backend error: %s",
                file_path,
                result.error,
            )
        else:
            stop_submitting.set()
            if transient_error is None:
                transient_error = result.error

    def drain_push_futures(in_flight, wait_all=False):
        while in_flight:
            done, _ = concurrent.futures.wait(
                in_flight,
                return_when=(
                    concurrent.futures.ALL_COMPLETED
                    if wait_all
                    else concurrent.futures.FIRST_COMPLETED
                ),
            )
            base_exc = None
            for fut in done:
                file_path, mtime = in_flight.pop(fut)
                try:
                    result = fut.result()
                except Exception as exc:
                    logger.error("Error processing %s: %s", file_path, exc)
                    continue
                except BaseException as exc:
                    if base_exc is None:
                        base_exc = exc
                    continue
                apply_push_result(file_path, mtime, result)
            if base_exc is not None:
                raise base_exc
            if not wait_all:
                break

    def delete_note_task(missing_file, memory_id):
        if _shutdown_requested:
            return None
        return delete_from_memory(missing_file, memory_id)

    def handle_walk_error(exc):
        failed_path = exc.filename or vault_root
        logger.warning(
            "Error walking Obsidian vault path %s (%s). Protecting tracked notes under this path.",
            failed_path,
            exc,
        )
        protected_roots[failed_path] = "walk_error"

    executor_cm = (
        concurrent.futures.ThreadPoolExecutor(max_workers=concurrency)
        if concurrency > 1
        else contextlib.nullcontext(None)
    )

    try:
        with executor_cm as executor:
            in_flight_pushes = {}
            try:
                for root, dirs, files in os.walk(vault_root, followlinks=False, onerror=handle_walk_error):
                    if _shutdown_requested or stop_submitting.is_set():
                        break
                    if any(part.startswith(".") for part in root.split(os.sep)):
                        dirs[:] = []
                        continue
                    safe_dirs = []
                    for dirname in dirs:
                        dir_path = os.path.join(root, dirname)
                        try:
                            dir_stat = os.lstat(dir_path)
                        except OSError as exc:
                            logger.warning(
                                "Error inspecting Obsidian vault directory %s (%s). Protecting tracked notes under this path.",
                                dir_path,
                                exc,
                            )
                            protected_roots[dir_path] = "walk_error"
                            continue
                        if not stat.S_ISDIR(dir_stat.st_mode):
                            logger.warning("Skipping symlinked or out-of-root directory %s", dir_path)
                            continue
                        safe_dirs.append(dirname)
                    dirs[:] = safe_dirs
                    for filename in files:
                        if _shutdown_requested or stop_submitting.is_set():
                            break
                        if not filename.endswith(".md"):
                            continue
                        file_path = os.path.join(root, filename)
                        try:
                            file_stat = os.lstat(file_path)
                        except FileNotFoundError:
                            logger.warning("Obsidian note %s vanished during scan", file_path)
                            continue
                        except OSError as exc:
                            logger.warning(
                                "Error inspecting Obsidian note %s (%s). Protecting tracked note from deletion.",
                                file_path,
                                exc,
                            )
                            protected_files.add(file_path)
                            continue
                        if not stat.S_ISREG(file_stat.st_mode):
                            logger.warning("Skipping symlinked or out-of-root file %s", file_path)
                            continue
                        current_files.add(file_path)
                        try:
                            mtime = file_stat.st_mtime
                            with state_lock:
                                previous = state.get(file_path)
                            if previous is not None and not state_is_pending(previous) and state_mtime(previous) >= mtime:
                                continue
                            previous_memory_id = state_id(previous)
                            if executor is None:
                                result = process_note_task(file_path, mtime, previous_memory_id)
                                apply_push_result(file_path, mtime, result)
                            else:
                                while len(in_flight_pushes) >= concurrency:
                                    drain_push_futures(in_flight_pushes, wait_all=False)
                                if _shutdown_requested or stop_submitting.is_set():
                                    break
                                fut = executor.submit(process_note_task, file_path, mtime, previous_memory_id)
                                in_flight_pushes[fut] = (file_path, mtime)
                        except Exception as exc:
                            logger.error("Error processing %s: %s", file_path, exc)
            except OSError as exc:
                logger.warning(
                    "Error walking Obsidian vault %s (%s). Protecting tracked notes under this root.",
                    vault_root,
                    exc,
                )
                protected_roots[vault_root] = "walk_error"
            finally:
                if in_flight_pushes:
                    drain_push_futures(in_flight_pushes, wait_all=True)

            if transient_error is not None or stop_submitting.is_set():
                if not _shutdown_requested:
                    checkpointer.flush()
                    logger.warning("Memory backend is busy; deferring remaining notes until the next scan.")
                    finished_at = utc_now()
                    save_status(
                        {
                            "service": "obsidian-worker",
                            "status": "deferred",
                            "last_cycle_started_at": cycle_started_at,
                            "last_cycle_finished_at": finished_at,
                            "last_error": transient_error,
                            "items_processed": updated_count,
                            "source": vault_root,
                            "details": {
                                "failed_files": failed_files,
                            },
                            "updated_at": finished_at,
                        }
                    )
                    return

            if _shutdown_requested:
                logger.info("Shutdown requested during scan; skipping deletion phase and flushing state.")
                return

            deleted_count = 0
            protected_count = 0
            with state_lock:
                missing = set(state) - current_files
                total_tracked = len(state)
            if len(missing) > 20 and len(missing) > total_tracked * 0.1:
                logger.warning("Protecting %d notes after unusually large disappearance", len(missing))
                protected_count = len(missing)
                missing.clear()

            deletable = []
            for missing_file in missing:
                if missing_file in protected_files or any(is_path_under_root(missing_file, root) for root in protected_roots):
                    protected_count += 1
                    continue
                with state_lock:
                    mem_id = state_id(state[missing_file])
                deletable.append((missing_file, mem_id))

            if executor is None:
                for missing_file, mem_id in deletable:
                    if _shutdown_requested:
                        break
                    if delete_from_memory(missing_file, mem_id):
                        with state_lock:
                            del state[missing_file]
                            deleted_count += 1
                            should_flush = checkpointer.record_dirty()
                        if should_flush:
                            checkpointer.flush()
            else:
                in_flight_deletes = {}

                def drain_delete_futures(wait_all=False):
                    nonlocal deleted_count
                    while in_flight_deletes:
                        done, _ = concurrent.futures.wait(
                            in_flight_deletes,
                            return_when=(
                                concurrent.futures.ALL_COMPLETED
                                if wait_all
                                else concurrent.futures.FIRST_COMPLETED
                            ),
                        )
                        base_exc = None
                        for fut in done:
                            missing_file = in_flight_deletes.pop(fut)
                            try:
                                deleted = fut.result()
                            except BaseException as exc:
                                if base_exc is None:
                                    base_exc = exc
                                continue
                            if deleted:
                                with state_lock:
                                    del state[missing_file]
                                    deleted_count += 1
                                    should_flush = checkpointer.record_dirty()
                                if should_flush:
                                    checkpointer.flush()
                        if base_exc is not None:
                            raise base_exc
                        if not wait_all:
                            break

                try:
                    for missing_file, mem_id in deletable:
                        if _shutdown_requested:
                            break
                        while len(in_flight_deletes) >= concurrency:
                            drain_delete_futures(wait_all=False)
                        if _shutdown_requested:
                            break
                        fut = executor.submit(delete_note_task, missing_file, mem_id)
                        in_flight_deletes[fut] = missing_file
                finally:
                    if in_flight_deletes:
                        drain_delete_futures(wait_all=True)

            checkpointer.flush()
            logger.info("Scan complete. %s notes updated. %s deleted.", updated_count, deleted_count)
            finished_at = utc_now()
            save_status(
                {
                    "service": "obsidian-worker",
                    "status": "idle",
                    "last_cycle_started_at": cycle_started_at,
                    "last_cycle_finished_at": finished_at,
                    "last_success_at": finished_at,
                    "items_processed": updated_count,
                    "items_deleted": deleted_count,
                    "source": vault_root,
                    "details": {
                        "skipped_roots": skipped_roots_details(),
                        "protected_files": protected_count,
                        "failed_files": failed_files,
                    },
                    "updated_at": finished_at,
                }
            )
    finally:
        try:
            checkpointer.flush()
        finally:
            _close_pending_sidecar_handle()


def main():
    _install_signal_handlers()
    try:
        while not _shutdown_requested:
            settings = load_settings()
            scan_directory(settings)
            if _shutdown_requested:
                break
            logger.info("Sleeping for %s seconds...", settings["sleep_interval"])
            _sleep_interruptible(settings["sleep_interval"])
    finally:
        _close_pending_sidecar_handle()


if __name__ == "__main__":
    main()
