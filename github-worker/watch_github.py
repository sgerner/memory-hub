import base64
from collections import deque
import concurrent.futures
import json
import logging
import os
import re
import signal
import threading
import time
from datetime import datetime, timezone
from typing import NamedTuple, Optional
from urllib.parse import quote, urlparse

import requests

logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')
logger = logging.getLogger(__name__)

STATE_PATH = "/app/config/state.json"
SETTINGS_PATH = "/app/config/settings.json"
STATUS_PATH = os.getenv("STATUS_PATH", "/app/status/github-worker.json")
SECRETS_PATH = os.getenv("SECRETS_PATH", "/app/shared-settings/secrets.json")

AGENTMEMORY_URL = os.getenv("AGENTMEMORY_URL", "http://agentmemory:3111")
AGENTMEMORY_TOKEN = os.getenv("AGENTMEMORY_TOKEN")
GITHUB_USERNAME = os.getenv("GITHUB_USERNAME", "").strip() or "unknown"
DEFAULT_SLEEP_INTERVAL = int(os.getenv("SLEEP_INTERVAL", "3600"))
RECONCILE_PAGE_LIMIT = 250
MEMORY_CATEGORY = "code"

PUSH_OK = "ok"
PERMANENT_FAILURE = "permanent"
TRANSIENT_FAILURE = "transient"


def _parse_positive_int_env(name, default):
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        return max(1, int(raw))
    except (TypeError, ValueError):
        return default


def _parse_optional_positive_int_env(name):
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return None
    try:
        return max(1, int(raw))
    except (TypeError, ValueError):
        return None


def _parse_non_negative_int_env(name, default):
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        return max(0, int(raw))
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
GITHUB_REPO_CONCURRENCY = _parse_positive_int_env("GITHUB_REPO_CONCURRENCY", 4)
GITHUB_INDEX_CONCURRENCY = _parse_positive_int_env("GITHUB_INDEX_CONCURRENCY", 4)
GITHUB_MEMORY_PUSH_CONCURRENCY = _parse_optional_positive_int_env("GITHUB_MEMORY_PUSH_CONCURRENCY")
GITHUB_GRAPHQL_URL = "https://api.github.com/graphql"
GITHUB_GRAPHQL_BATCH_SIZE = _parse_non_negative_int_env("GITHUB_GRAPHQL_BATCH_SIZE", 50)
GITHUB_GRAPHQL_MAX_BATCH_BYTES = _parse_positive_int_env("GITHUB_GRAPHQL_MAX_BATCH_BYTES", 2 * 1024 * 1024)
_shutdown_requested = False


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


SOURCE_EXTENSIONS = {
    '.svelte', '.ts', '.tsx', '.js', '.jsx', '.py',
    '.sh', '.yml', '.yaml', '.sql', '.json', '.md',
    '.html', '.css', '.conf', '.dockerfile', 'Dockerfile'
}

IGNORE_DIRS = {'node_modules', '.git', '.github', 'dist', 'build', 'vending', 'vendor', '__pycache__', '.svelte-kit'}

def _configure_session_pool(session, pool_size):
    try:
        from requests.adapters import HTTPAdapter
    except Exception:
        return
    if not hasattr(session, "mount"):
        return
    effective_pool_size = max(10, int(pool_size))
    adapter = HTTPAdapter(pool_connections=effective_pool_size, pool_maxsize=effective_pool_size)
    session.mount("https://", adapter)
    session.mount("http://", adapter)


def _effective_push_concurrency():
    fallback = max(1, int(GITHUB_INDEX_CONCURRENCY))
    raw = GITHUB_MEMORY_PUSH_CONCURRENCY if GITHUB_MEMORY_PUSH_CONCURRENCY is not None else fallback
    return max(1, int(raw))


github_session = requests.Session()
memory_session = requests.Session()
_configure_session_pool(github_session, GITHUB_REPO_CONCURRENCY * GITHUB_INDEX_CONCURRENCY)
_configure_session_pool(memory_session, GITHUB_REPO_CONCURRENCY * _effective_push_concurrency())
if AGENTMEMORY_TOKEN:
    memory_session.headers.update({"Authorization": f"Bearer {AGENTMEMORY_TOKEN}"})


class ReconciliationError(RuntimeError):
    """Raised when state loading or reconciliation against /memories fails."""


class TransientWorkerError(RuntimeError):
    """Raised when a transient GitHub or memory backend error requires deferring the cycle."""


class GitHubRateLimitError(TransientWorkerError):
    """Raised when GitHub returns an HTTP 403 rate-limit or HTTP 429 throttling response."""


class PushResult(NamedTuple):
    status: str
    memory_id: Optional[str] = None
    error: Optional[str] = None


def classify_http_status(status_code):
    # Auth and throttling failures are worker-wide, not per-item: defer the
    # whole scan instead of isolating individual items.
    if 400 <= status_code < 500 and status_code not in (401, 403, 404, 408, 429):
        return PERMANENT_FAILURE
    return TRANSIENT_FAILURE


def _response_error_detail(response, status_code):
    try:
        payload = response.json()
        if isinstance(payload, dict):
            detail = payload.get("detail") or payload.get("message")
            if detail:
                return f"HTTP {status_code}: {detail}"
    except Exception:
        pass
    text = getattr(response, "text", None)
    if isinstance(text, str) and text.strip():
        return f"HTTP {status_code}: {text.strip()[:200]}"
    return f"HTTP {status_code}"


def utc_now():
    return datetime.now(timezone.utc).isoformat()


def save_status(status):
    status_dir = os.path.dirname(STATUS_PATH)
    if status_dir:
        os.makedirs(status_dir, exist_ok=True)
    temp_path = f"{STATUS_PATH}.tmp"
    with open(temp_path, 'w', encoding='utf-8') as handle:
        json.dump(status, handle)
    os.replace(temp_path, STATUS_PATH)


def load_json(path, fallback):
    try:
        with open(path, 'r', encoding='utf-8') as handle:
            return json.load(handle)
    except FileNotFoundError:
        return fallback
    except (OSError, ValueError, TypeError, json.JSONDecodeError) as exc:
        logger.error("Could not load %s: %s", path, exc)
        return fallback


def load_settings():
    settings = {"sleep_interval": DEFAULT_SLEEP_INTERVAL, "content_limit": 100000, "issues_per_repo": 50}
    configured = load_json(SETTINGS_PATH, {})
    for key in settings:
        if key in configured:
            settings[key] = int(configured[key])
    return settings


def load_github_token():
    secrets = load_json(SECRETS_PATH, {})
    secret_token = str(secrets.get('github_token', '')).strip()
    return secret_token or os.getenv("GITHUB_TOKEN", "").strip()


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


def _extract_repo_id_from_metadata(metadata):
    repo_id = metadata.get("repo_id")
    if repo_id is not None and str(repo_id).strip():
        return str(repo_id).strip()
    uid = str(metadata.get("uid") or "").strip()
    if "_" in uid:
        candidate = uid.split("_", 1)[0].strip()
        if candidate:
            return candidate
    return None


def fetch_memories_from_api(category=MEMORY_CATEGORY, page_limit=RECONCILE_PAGE_LIMIT):
    effective_limit = max(1, min(int(page_limit), 250))
    rebuilt = {}
    before_id = None

    while True:
        params = {"limit": effective_limit, "include_inactive": "false", "document_max_chars": 1}
        if before_id is not None:
            params["before_id"] = before_id
        try:
            response = memory_session.get(
                f"{AGENTMEMORY_URL}/memories/{category}",
                params=params,
                timeout=35,
            )
            status_code = getattr(response, "status_code", 200)
            if status_code >= 400:
                raise ReconciliationError(
                    f"Failed to reconcile state from /memories/{category}: {_response_error_detail(response, status_code)}"
                )
            if hasattr(response, "raise_for_status"):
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
            if metadata.get("source") != "github":
                continue

            item_type = metadata.get("type")
            if item_type == "source_code":
                path = metadata.get("path")
                repo_id = _extract_repo_id_from_metadata(metadata)
                if not path or not repo_id:
                    continue
                state_key = f"file_{repo_id}_{path}"
                if state_key in rebuilt:
                    continue
                sha = metadata.get("sha")
                rebuilt[state_key] = {
                    "sha": str(sha) if sha is not None else None,
                    "memory_id": str(raw_id),
                }
            elif item_type == "github_discussion":
                uid = str(metadata.get("uid") or "").strip()
                if not uid.startswith("issue_") or len(uid) <= len("issue_"):
                    continue
                if uid in rebuilt:
                    continue
                updated_at = metadata.get("github_updated_at") or metadata.get("updated_at")
                rebuilt[uid] = {
                    "updated_at": str(updated_at) if updated_at is not None else None,
                    "memory_id": str(raw_id),
                }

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


def _append_pending_key(key):
    sidecar = _pending_sidecar_path()
    line = f"{json.dumps(key)}\n"
    try:
        with open(sidecar, "a", encoding="utf-8") as handle:
            handle.write(line)
    except FileNotFoundError:
        sidecar_dir = os.path.dirname(sidecar)
        if sidecar_dir:
            os.makedirs(sidecar_dir, exist_ok=True)
        with open(sidecar, "a", encoding="utf-8") as handle:
            handle.write(line)


def _load_pending_sidecar():
    sidecar = _pending_sidecar_path()
    pending_keys = []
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
                    pending_keys.append(decoded)
    except FileNotFoundError:
        return []
    except OSError as exc:
        logger.warning("Could not read pending sidecar %s: %s", sidecar, exc)
        return []
    return pending_keys


def _clear_pending_sidecar():
    sidecar = _pending_sidecar_path()
    try:
        os.remove(sidecar)
    except FileNotFoundError:
        pass
    except OSError as exc:
        logger.warning("Could not remove pending sidecar %s: %s", sidecar, exc)


def _pending_entry_for_key(key):
    if key.startswith("issue_"):
        return {"updated_at": None, "memory_id": None, "pending": True}
    return {"sha": None, "memory_id": None, "pending": True}


def _merge_pending_sidecar(state):
    for key in _load_pending_sidecar():
        state[key] = _pending_entry_for_key(key)
    return state


def load_state():
    try:
        with open(STATE_PATH, "r", encoding="utf-8") as handle:
            data = json.load(handle)
        if not isinstance(data, dict):
            raise json.JSONDecodeError("State root must be a JSON object", "", 0)
        return _merge_pending_sidecar(data)
    except FileNotFoundError:
        if os.path.exists(_reconcile_marker_path()):
            logger.warning(
                "State file missing with pending reconciliation marker; rebuilding from /memories/%s",
                MEMORY_CATEGORY,
            )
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
        logger.info("Rebuilt state with %d tracked GitHub items from /memories/%s", len(rebuilt), MEMORY_CATEGORY)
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
    with open(temp_path, 'w', encoding='utf-8') as handle:
        handle.write(payload)
    os.replace(temp_path, STATE_PATH)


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

    def mark_dirty(self, count=1):
        with self._lock:
            self.dirty_count += count
            if self.should_flush():
                self.flush()

    def should_flush(self):
        with self._lock:
            if self.dirty_count <= 0:
                return False
            if self.dirty_count >= self.flush_interval:
                return True
            if (time.monotonic() - self.last_flush_monotonic) >= self.flush_max_seconds:
                return True
            return False

    def flush(self, force=False):
        with self._lock:
            if self.dirty_count <= 0 and not force:
                return False
            save_state(self.state)
            self.dirty_count = 0
            self.last_flush_monotonic = time.monotonic()
            if self.on_flush is not None:
                self.on_flush()
            return True


def state_marker(entry, key):
    if isinstance(entry, dict):
        return entry.get(key)
    if isinstance(entry, str):
        return entry
    return None


def state_memory_id(entry):
    if isinstance(entry, dict):
        memory_id = entry.get("memory_id") or entry.get("id")
        return str(memory_id) if memory_id else None
    return None


def state_is_pending(entry):
    return isinstance(entry, dict) and bool(entry.get("pending"))


def reconcile_pending_entries(state, category=MEMORY_CATEGORY):
    pending_keys = []
    seen = set()
    for key, entry in state.items():
        if state_is_pending(entry) and key not in seen:
            seen.add(key)
            pending_keys.append(key)
    for key in _load_pending_sidecar():
        if key not in seen:
            seen.add(key)
            pending_keys.append(key)
    if not pending_keys:
        _clear_pending_sidecar()
        return state
    logger.warning(
        "Reconciling %d pending GitHub item(s) against /memories/%s",
        len(pending_keys),
        category,
    )
    remote_state = fetch_memories_from_api(category)
    for key in pending_keys:
        remote_entry = remote_state.get(key)
        if remote_entry is not None:
            state[key] = dict(remote_entry)
            logger.info("Recovered existing memory %s for pending GitHub item %s", remote_entry["memory_id"], key)
        else:
            state.pop(key, None)
    save_state(state)
    _clear_pending_sidecar()
    return state


GITHUB_API_ALLOWED_HOSTS = {"api.github.com"}
_LINK_ENTRY_RE = re.compile(r'<([^>]+)>((?:[^,"]|"[^"]*")*)')


def _parse_iso_timestamp(value):
    if not isinstance(value, str) or not value.strip():
        return None
    raw = value.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _is_newer_timestamp(candidate, current):
    if not isinstance(candidate, str) or not candidate.strip():
        return False
    if current is None:
        return True
    cand_dt = _parse_iso_timestamp(candidate)
    curr_dt = _parse_iso_timestamp(current)
    if cand_dt is not None and curr_dt is not None:
        return cand_dt > curr_dt
    return candidate > current


def _validate_github_api_next_url(url):
    if not isinstance(url, str):
        return None
    candidate = url.strip()
    if not candidate:
        return None
    try:
        parsed = urlparse(candidate)
    except ValueError:
        return None
    if parsed.scheme.lower() != "https":
        return None
    if parsed.username is not None or parsed.password is not None:
        return None
    hostname = (parsed.hostname or "").lower()
    if hostname not in GITHUB_API_ALLOWED_HOSTS:
        return None
    if parsed.port not in (None, 443):
        return None
    return candidate


def _parse_next_link(link_header):
    """Parse RFC 5988 Link header for rel="next".

    Returns (next_url, invalid_next_link). If no rel="next" entry exists,
    returns (None, False). If a rel="next" entry exists but is malformed or
    targets a disallowed host, returns (None, True).
    """
    if not isinstance(link_header, str) or not link_header.strip():
        return None, False

    for match in _LINK_ENTRY_RE.finditer(link_header):
        raw_url = match.group(1).strip()
        params_str = match.group(2)
        for param in params_str.split(";"):
            param = param.strip()
            if not param or "=" not in param:
                continue
            key, value = param.split("=", 1)
            if key.strip().lower() != "rel":
                continue
            rel_value = value.strip()
            if len(rel_value) >= 2 and rel_value[0] == rel_value[-1] and rel_value[0] in ('"', "'"):
                rel_value = rel_value[1:-1]
            rels = {token.lower() for token in rel_value.split()}
            if "next" in rels:
                validated = _validate_github_api_next_url(raw_url)
                if validated is None:
                    logger.warning("Ignoring disallowed or malformed GitHub pagination Link URL: %s", raw_url)
                    return None, True
                return validated, False
    return None, False


def _github_api_get_page(url, token, if_none_match=None):
    try:
        headers = {
            "Accept": "application/vnd.github.v3+json",
            "Authorization": f"token {token}",
        }
        if isinstance(if_none_match, str) and if_none_match.strip():
            headers["If-None-Match"] = if_none_match.strip()
        response = github_session.get(url, headers=headers, timeout=20)
        status_code = getattr(response, "status_code", 200)
        response_headers = {
            str(k).lower(): str(v)
            for k, v in (getattr(response, "headers", None) or {}).items()
        }
        raw_etag = response_headers.get("etag")
        etag = raw_etag.strip() if isinstance(raw_etag, str) and raw_etag.strip() else None
        if status_code == 304:
            return None, None, False, etag, True
        body_text = getattr(response, "text", "") or ""
        if status_code == 429 or (
            status_code == 403
            and (
                "rate limit" in body_text.lower()
                or "abuse detection" in body_text.lower()
                or response_headers.get("x-ratelimit-remaining") == "0"
                or "retry-after" in response_headers
            )
        ):
            detail = _response_error_detail(response, status_code)
            logger.warning("GitHub rate limit hit on %s: %s", url, detail)
            raise GitHubRateLimitError(f"GitHub rate limit hit: {detail}")
        if status_code in (401, 408) or status_code >= 500:
            detail = _response_error_detail(response, status_code)
            logger.error("GitHub API transient error on %s: %s", url, detail)
            raise TransientWorkerError(f"GitHub API transient error: {detail}")
        if status_code >= 400:
            detail = _response_error_detail(response, status_code)
            logger.error("GitHub API error on %s: %s", url, detail)
            return None, None, False, None, False
        if hasattr(response, "raise_for_status"):
            response.raise_for_status()
        next_url, invalid_next = _parse_next_link(response_headers.get("link"))
        return response.json(), next_url, invalid_next, etag, False
    except TransientWorkerError:
        raise
    except Exception as exc:
        logger.error("GitHub API error on %s: %s", url, exc)
        raise TransientWorkerError(f"GitHub API error on {url}: {exc}") from exc


def github_api_get(url, token):
    payload, _, _, _, _ = _github_api_get_page(url, token)
    return payload


def _is_graphql_rate_limit_error(errors):
    if not isinstance(errors, list):
        return False
    for err in errors:
        if not isinstance(err, dict):
            continue
        err_type = str(err.get("type") or "").strip().upper()
        extensions = err.get("extensions")
        ext_code = str(extensions.get("code") or "").strip().upper() if isinstance(extensions, dict) else ""
        message = str(err.get("message") or "").lower()
        if err_type == "RATE_LIMITED" or ext_code == "RATE_LIMITED" or "rate limit" in message:
            return True
    return False


def github_graphql_post(query, variables, token):
    try:
        headers = {
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        }
        response = github_session.post(
            GITHUB_GRAPHQL_URL,
            headers=headers,
            json={"query": query, "variables": variables},
            timeout=30,
        )
        status_code = getattr(response, "status_code", 200)
        response_headers = {
            str(k).lower(): str(v)
            for k, v in (getattr(response, "headers", None) or {}).items()
        }
        body_text = getattr(response, "text", "") or ""
        if status_code == 429 or (
            status_code == 403
            and (
                "rate limit" in body_text.lower()
                or "abuse detection" in body_text.lower()
                or response_headers.get("x-ratelimit-remaining") == "0"
                or "retry-after" in response_headers
            )
        ):
            detail = _response_error_detail(response, status_code)
            logger.warning("GitHub GraphQL rate limit hit: %s", detail)
            raise GitHubRateLimitError(f"GitHub GraphQL rate limit hit: {detail}")
        if status_code in (401, 408) or status_code >= 500:
            detail = _response_error_detail(response, status_code)
            logger.error("GitHub GraphQL transient error: %s", detail)
            raise TransientWorkerError(f"GitHub GraphQL transient error: {detail}")
        if status_code >= 400:
            detail = _response_error_detail(response, status_code)
            logger.error("GitHub GraphQL error: %s", detail)
            return None
        if hasattr(response, "raise_for_status"):
            response.raise_for_status()
        payload = response.json()
        if isinstance(payload, dict) and _is_graphql_rate_limit_error(payload.get("errors")):
            first_msg = ""
            for err in payload.get("errors") or []:
                if isinstance(err, dict) and err.get("message"):
                    first_msg = str(err["message"])
                    break
            detail = first_msg or "RATE_LIMITED"
            logger.warning("GitHub GraphQL rate limit hit: %s", detail)
            raise GitHubRateLimitError(f"GitHub GraphQL rate limit hit: {detail}")
        return payload
    except TransientWorkerError:
        raise
    except Exception as exc:
        logger.error("GitHub GraphQL error: %s", exc)
        raise TransientWorkerError(f"GitHub GraphQL error: {exc}") from exc


_ORIGINAL_GITHUB_API_GET = github_api_get


def github_api_iter_pages(url, token, max_pages=None, status=None, if_none_match=None, stop_event=None):
    """Yield pages from a GitHub REST collection endpoint following RFC 5988 Link rel="next"."""
    def _is_stopped():
        return _shutdown_requested or (stop_event is not None and stop_event.is_set())

    if status is not None:
        status["complete"] = False
        status["not_modified"] = False
        status["etag"] = None

    if github_api_get is not _ORIGINAL_GITHUB_API_GET:
        if _is_stopped():
            return
        payload = github_api_get(url, token)
        if payload is None:
            return
        yield payload
        if status is not None and not _is_stopped():
            status["complete"] = True
        return

    visited = set()
    current_url = url
    pages_fetched = 0

    while current_url:
        if _is_stopped():
            return
        if max_pages is not None and pages_fetched >= max_pages:
            if status is not None:
                status["complete"] = True
            return
        if current_url in visited:
            logger.warning("Stopping GitHub pagination due to cyclic Link URL: %s", current_url)
            return
        visited.add(current_url)

        page_if_none_match = if_none_match if pages_fetched == 0 else None
        payload, next_url, invalid_next, page_etag, not_modified = _github_api_get_page(
            current_url, token, if_none_match=page_if_none_match
        )
        if pages_fetched == 0 and status is not None:
            status["etag"] = page_etag
        pages_fetched += 1
        if not_modified:
            if status is not None:
                status["complete"] = True
                status["not_modified"] = True
            return
        if payload is None:
            return
        yield payload

        if _is_stopped():
            return
        if max_pages is not None and pages_fetched >= max_pages:
            if status is not None:
                status["complete"] = True
            return
        if invalid_next:
            return
        if not next_url:
            if status is not None:
                status["complete"] = True
            return
        if next_url in visited:
            logger.warning("Stopping GitHub pagination due to cyclic Link URL: %s", next_url)
            return
        current_url = next_url


def push_to_memory(uid, title, content, category, metadata, content_limit, memory_id=None, on_before_remember=None):
    payload = {
        "content": f"Title: {title}\n\n{content[:content_limit]}",
        "category": category,
        "metadata": {
            **metadata,
            "uid": str(uid),
            "needs_enrichment": True,
            "source": "github",
        },
    }
    try:
        if memory_id:
            update_payload = {**payload, "id": str(memory_id)}
            response = memory_session.post(f"{AGENTMEMORY_URL}/update", json=update_payload, timeout=35)
            status_code = getattr(response, "status_code", 200)
            if status_code == 404:
                logger.warning("Memory %s for %s not found; recreating via /remember", memory_id, title)
                memory_id = None
            elif status_code == 409:
                # Superseded memories are read-only. Retrying cannot succeed, so keep the replacement.
                logger.warning("Memory %s for %s was superseded; leaving it unchanged", memory_id, title)
                return PushResult(PUSH_OK, str(memory_id), None)
            elif status_code >= 400:
                detail = _response_error_detail(response, status_code)
                classification = classify_http_status(status_code)
                logger.error("Agentmemory update error (%s) for %s: %s", classification, title, detail)
                return PushResult(classification, None, detail)
            else:
                if hasattr(response, "raise_for_status"):
                    response.raise_for_status()
                return PushResult(PUSH_OK, str(memory_id), None)

        if on_before_remember is not None:
            on_before_remember()
        response = memory_session.post(f"{AGENTMEMORY_URL}/remember", json=payload, timeout=35)
        status_code = getattr(response, "status_code", 200)
        if status_code >= 400:
            detail = _response_error_detail(response, status_code)
            classification = classify_http_status(status_code)
            logger.error("Agentmemory error (%s) for %s: %s", classification, title, detail)
            return PushResult(classification, None, detail)
        if hasattr(response, "raise_for_status"):
            response.raise_for_status()
        body = response.json()
        new_id = (body.get("memory") or {}).get("id") or body.get("id")
        if not new_id:
            detail = f"Agentmemory response missing memory id for {title}: {body}"
            logger.error("%s", detail)
            return PushResult(TRANSIENT_FAILURE, None, detail)
        return PushResult(PUSH_OK, str(new_id), None)
    except Exception as exc:
        resp = getattr(exc, "response", None)
        resp_status = getattr(resp, "status_code", None)
        if isinstance(resp_status, int) and resp_status >= 400:
            classification = classify_http_status(resp_status)
        else:
            classification = TRANSIENT_FAILURE
        logger.error("Failed to push %s to memory (%s): %s", title, classification, exc)
        return PushResult(classification, None, str(exc))


def _normalize_push_result(result):
    if isinstance(result, PushResult):
        return result
    if isinstance(result, str) and result:
        return PushResult(PUSH_OK, result, None)
    return None


_TASK_CANCELLED = object()


def _filter_tree_candidates(tree_items, repo_id, state):
    candidates = []
    for item in tree_items:
        if item['type'] != 'blob':
            continue

        path = item['path']
        if any(ignore in path.split('/') for ignore in IGNORE_DIRS):
            continue

        ext = os.path.splitext(path)[1].lower()
        filename = os.path.basename(path)
        if ext not in SOURCE_EXTENSIONS and filename not in SOURCE_EXTENSIONS:
            continue

        sha = item['sha']
        file_state_key = f"file_{repo_id}_{path}"
        previous = state.get(file_state_key)
        if previous is not None and not state_is_pending(previous) and state_marker(previous, "sha") == sha:
            continue

        candidates.append((path, sha, file_state_key, state_memory_id(previous)))
    return candidates


def _partition_blob_batches(candidates, size_by_path, max_batch_size, max_batch_bytes):
    batch_limit = max(1, int(max_batch_size))
    byte_limit = max(1, int(max_batch_bytes))
    batches = []
    current_batch = []
    current_bytes = 0

    for candidate in candidates:
        path = candidate[0]
        raw_size = size_by_path.get(path, 0) if size_by_path else 0
        estimated_size = raw_size if isinstance(raw_size, int) and raw_size > 0 else 0
        if current_batch and (
            len(current_batch) >= batch_limit or (current_bytes + estimated_size) > byte_limit
        ):
            batches.append(current_batch)
            current_batch = []
            current_bytes = 0
        current_batch.append(candidate)
        current_bytes += estimated_size

    if current_batch:
        batches.append(current_batch)
    return batches


def _build_blob_batch_query(owner, name, batch):
    var_defs = ["$owner: String!", "$name: String!"]
    selections = []
    variables = {"owner": owner, "name": name}
    sha_to_alias = {}

    for candidate in batch:
        sha = candidate[1]
        if sha in sha_to_alias:
            continue
        idx = len(sha_to_alias)
        alias = f"b{idx}"
        var_name = f"sha{idx}"
        sha_to_alias[sha] = alias
        var_defs.append(f"${var_name}: GitObjectID!")
        variables[var_name] = sha
        selections.append(
            f"{alias}: object(oid: ${var_name}) {{ ... on Blob {{ text isBinary byteSize }} }}"
        )

    query = (
        f"query FetchBlobs({', '.join(var_defs)}) {{\n"
        f"  repository(owner: $owner, name: $name) {{\n"
        f"    " + "\n    ".join(selections) + "\n"
        f"  }}\n"
        f"}}"
    )
    return query, variables, sha_to_alias


def _extract_graphql_alias_errors(errors, alias_set):
    failed_aliases = set()
    if not isinstance(errors, list):
        return failed_aliases
    for err in errors:
        if not isinstance(err, dict):
            continue
        err_path = err.get("path")
        if not isinstance(err_path, list):
            continue
        for segment in err_path:
            if isinstance(segment, str) and segment in alias_set:
                failed_aliases.add(segment)
                break
    return failed_aliases


def _fetch_blob_batch_graphql(owner, name, batch, token):
    if not batch:
        return [], []

    query, variables, sha_to_alias = _build_blob_batch_query(owner, name, batch)
    payload = github_graphql_post(query, variables, token)
    if not isinstance(payload, dict):
        return [], list(batch)

    data = payload.get("data")
    repo_data = data.get("repository") if isinstance(data, dict) else None
    if not isinstance(repo_data, dict):
        return [], list(batch)

    errors = payload.get("errors")
    alias_set = set(sha_to_alias.values())
    failed_aliases = _extract_graphql_alias_errors(errors, alias_set)

    fetched = []
    fallback = []
    for candidate in batch:
        path, sha, _file_state_key, _previous_memory_id = candidate
        alias = sha_to_alias[sha]
        if alias in failed_aliases:
            logger.warning(
                "GraphQL partial error for %s (%s/%s); falling back to REST blob fetch",
                path,
                owner,
                name,
            )
            fallback.append(candidate)
            continue

        blob_obj = repo_data.get(alias)
        if not isinstance(blob_obj, dict):
            fallback.append(candidate)
            continue

        if blob_obj.get("isBinary") is True:
            logger.info("Skipping binary blob %s in %s/%s", path, owner, name)
            continue

        text = blob_obj.get("text")
        if isinstance(text, str):
            fetched.append((candidate, text))
        else:
            fallback.append(candidate)

    return fetched, fallback


def index_repo_content(
    repo,
    state,
    settings,
    token,
    failed_items=None,
    progress=None,
    checkpointer=None,
    state_lock=None,
    stop_event=None,
):
    repo_name = repo['full_name']
    repo_id = str(repo['id'])
    last_pushed = repo['pushed_at']
    active_state_lock = state_lock if state_lock is not None else threading.RLock()

    def _stop_requested():
        return _shutdown_requested or (stop_event is not None and stop_event.is_set())

    with active_state_lock:
        if state.get(f"repo_meta_{repo_id}") == last_pushed:
            logger.info("Skipping content scan for %s (no new pushes)", repo_name)
            return 0

    if _stop_requested():
        return 0

    logger.info("Deep scanning repository: %s...", repo_name)
    branch = repo.get('default_branch', 'main')
    try:
        tree_data = github_api_get(f"https://api.github.com/repos/{repo_name}/git/trees/{branch}?recursive=1", token)
    except TransientWorkerError:
        if stop_event is not None:
            stop_event.set()
        raise
    if not tree_data:
        return 0

    active_checkpointer = (
        checkpointer
        if checkpointer is not None
        else StateCheckpointer(state, on_flush=_clear_pending_sidecar, lock=active_state_lock)
    )
    files_indexed = 0
    tree_items = tree_data.get("tree")
    scan_complete = not tree_data.get("truncated") and isinstance(tree_items, list)
    stop_fetching = threading.Event()
    stop_pushing = threading.Event()

    def mark_pending_for(key):
        with active_state_lock:
            state[key] = {"sha": None, "memory_id": None, "pending": True}
            try:
                _append_pending_key(key)
            except OSError as exc:
                logger.warning(
                    "Could not append pending key %s to sidecar (%s); falling back to immediate state flush",
                    key,
                    exc,
                )
                active_checkpointer.flush(force=True)

    def apply_push_outcome(path, sha, file_state_key, raw_result):
        nonlocal files_indexed, scan_complete
        result = _normalize_push_result(raw_result)
        if result is None:
            scan_complete = False
            return None
        if result.status == PUSH_OK and result.memory_id:
            with active_state_lock:
                state[file_state_key] = {"sha": sha, "memory_id": result.memory_id}
                files_indexed += 1
                if progress is not None:
                    progress["files_indexed"] = progress.get("files_indexed", 0) + 1
                active_checkpointer.mark_dirty()
            return None
        if result.status == PERMANENT_FAILURE:
            scan_complete = False
            with active_state_lock:
                if state_is_pending(state.get(file_state_key)):
                    state.pop(file_state_key, None)
                    active_checkpointer.mark_dirty()
                if failed_items is not None:
                    failed_items.append(
                        {"key": file_state_key, "repo": repo_name, "path": path, "error": result.error}
                    )
            logger.error(
                "Skipping file %s in %s after permanent backend error: %s",
                path,
                repo_name,
                result.error,
            )
            return None
        return TransientWorkerError(
            result.error or f"Transient memory backend error while indexing {path}"
        )

    def build_metadata(path, sha):
        return {
            "repo": repo_name,
            "repo_id": repo_id,
            "path": path,
            "sha": sha,
            "language": repo.get('language'),
            "type": "source_code",
        }

    def decode_blob(path, sha, file_data):
        raw_content = base64.b64decode(file_data['content']).decode('utf-8', errors='ignore')
        return raw_content, build_metadata(path, sha)

    try:
        with active_state_lock:
            candidates = _filter_tree_candidates(tree_items if isinstance(tree_items, list) else [], repo_id, state)
        if _stop_requested():
            scan_complete = False
            return files_indexed

        size_by_path = {}
        if isinstance(tree_items, list):
            for item in tree_items:
                if isinstance(item, dict) and item.get("type") == "blob" and "path" in item:
                    raw_size = item.get("size")
                    if isinstance(raw_size, int) and raw_size > 0:
                        size_by_path[item["path"]] = raw_size

        blob_concurrency = max(1, int(GITHUB_INDEX_CONCURRENCY))
        push_concurrency = _effective_push_concurrency()
        graphql_batch_size = max(0, int(GITHUB_GRAPHQL_BATCH_SIZE))
        graphql_max_bytes = max(1, int(GITHUB_GRAPHQL_MAX_BATCH_BYTES))
        use_graphql = graphql_batch_size > 0 and "/" in repo_name
        repo_owner, repo_short_name = repo_name.split("/", 1) if use_graphql else (None, None)

        def push_candidate_content(path, sha, file_state_key, previous_memory_id, raw_content, metadata):
            nonlocal scan_complete
            try:
                raw_result = push_to_memory(
                    f"{repo_id}_{sha}",
                    f"File: {path} ({repo_name})",
                    raw_content,
                    MEMORY_CATEGORY,
                    metadata,
                    settings["content_limit"],
                    memory_id=previous_memory_id,
                    on_before_remember=lambda key=file_state_key: mark_pending_for(key),
                )
                transient_err = apply_push_outcome(path, sha, file_state_key, raw_result)
                if transient_err is not None:
                    if stop_event is not None:
                        stop_event.set()
                    raise transient_err
            except TransientWorkerError:
                if stop_event is not None:
                    stop_event.set()
                raise
            except Exception as exc:
                scan_complete = False
                logger.error("Error decoding/pushing %s: %s", path, exc)

        def fetch_and_push_rest(path, sha, file_state_key, previous_memory_id):
            nonlocal scan_complete
            try:
                file_data = github_api_get(f"https://api.github.com/repos/{repo_name}/git/blobs/{sha}", token)
            except TransientWorkerError:
                if stop_event is not None:
                    stop_event.set()
                raise

            if file_data and 'content' in file_data:
                try:
                    raw_content, metadata = decode_blob(path, sha, file_data)
                except Exception as exc:
                    scan_complete = False
                    logger.error("Error decoding/pushing %s: %s", path, exc)
                    return
                push_candidate_content(path, sha, file_state_key, previous_memory_id, raw_content, metadata)
            else:
                scan_complete = False

        if len(candidates) <= 1 or (blob_concurrency == 1 and push_concurrency == 1):
            if use_graphql:
                batches = _partition_blob_batches(
                    candidates, size_by_path, graphql_batch_size, graphql_max_bytes
                )
                for batch in batches:
                    if _stop_requested():
                        scan_complete = False
                        break
                    try:
                        fetched, fallback = _fetch_blob_batch_graphql(
                            repo_owner, repo_short_name, batch, token
                        )
                    except TransientWorkerError:
                        if stop_event is not None:
                            stop_event.set()
                        raise

                    for candidate, raw_content in fetched:
                        if _stop_requested():
                            scan_complete = False
                            break
                        path, sha, file_state_key, previous_memory_id = candidate
                        push_candidate_content(
                            path,
                            sha,
                            file_state_key,
                            previous_memory_id,
                            raw_content,
                            build_metadata(path, sha),
                        )

                    if _stop_requested():
                        scan_complete = False
                        break

                    for candidate in fallback:
                        if _stop_requested():
                            scan_complete = False
                            break
                        path, sha, file_state_key, previous_memory_id = candidate
                        fetch_and_push_rest(path, sha, file_state_key, previous_memory_id)
            else:
                for path, sha, file_state_key, previous_memory_id in candidates:
                    if _stop_requested():
                        scan_complete = False
                        break
                    fetch_and_push_rest(path, sha, file_state_key, previous_memory_id)
        else:
            def fetch_blob_task(candidate):
                path, sha, _file_state_key, _previous_memory_id = candidate
                if stop_fetching.is_set() or _stop_requested():
                    return (_TASK_CANCELLED, None)
                try:
                    file_data = github_api_get(f"https://api.github.com/repos/{repo_name}/git/blobs/{sha}", token)
                except TransientWorkerError:
                    stop_fetching.set()
                    if stop_event is not None:
                        stop_event.set()
                    raise
                if not file_data or 'content' not in file_data:
                    return (None, None)
                try:
                    return decode_blob(path, sha, file_data)
                except Exception as exc:
                    logger.error("Error decoding/pushing %s: %s", path, exc)
                    return (None, None)

            def fetch_batch_task(batch):
                if stop_fetching.is_set() or _stop_requested():
                    return (_TASK_CANCELLED, None)
                try:
                    fetched, fallback = _fetch_blob_batch_graphql(
                        repo_owner, repo_short_name, batch, token
                    )
                except TransientWorkerError:
                    stop_fetching.set()
                    if stop_event is not None:
                        stop_event.set()
                    raise
                ready_items = [
                    (candidate, raw_content, build_metadata(candidate[0], candidate[1]))
                    for candidate, raw_content in fetched
                ]
                return (ready_items, fallback)

            def push_memory_task(candidate, raw_content, metadata):
                path, sha, file_state_key, previous_memory_id = candidate
                if stop_pushing.is_set() or _shutdown_requested:
                    return _TASK_CANCELLED
                raw_result = push_to_memory(
                    f"{repo_id}_{sha}",
                    f"File: {path} ({repo_name})",
                    raw_content,
                    MEMORY_CATEGORY,
                    metadata,
                    settings["content_limit"],
                    memory_id=previous_memory_id,
                    on_before_remember=lambda key=file_state_key: mark_pending_for(key),
                )
                normalized = _normalize_push_result(raw_result)
                if normalized is not None and normalized.status not in (PUSH_OK, PERMANENT_FAILURE):
                    stop_fetching.set()
                    stop_pushing.set()
                    if stop_event is not None:
                        stop_event.set()
                return raw_result

            if use_graphql:
                batch_iter = iter(
                    _partition_blob_batches(
                        candidates, size_by_path, graphql_batch_size, graphql_max_bytes
                    )
                )
                candidate_iter = None
                max_pipeline_items = max(
                    blob_concurrency + push_concurrency,
                    graphql_batch_size * blob_concurrency,
                )
            else:
                batch_iter = None
                candidate_iter = iter(candidates)
                max_pipeline_items = blob_concurrency + push_concurrency

            exhausted = False
            batch_futures = {}
            blob_futures = {}
            push_futures = {}
            ready_to_push = deque()
            fallback_candidates = deque()
            first_transient_error = None

            with (
                concurrent.futures.ThreadPoolExecutor(max_workers=blob_concurrency) as blob_pool,
                concurrent.futures.ThreadPoolExecutor(max_workers=push_concurrency) as push_pool,
            ):
                while True:
                    if _shutdown_requested:
                        stop_fetching.set()
                        stop_pushing.set()
                        scan_complete = False
                    elif stop_event is not None and stop_event.is_set():
                        stop_fetching.set()
                        scan_complete = False

                    while (
                        ready_to_push
                        and not stop_pushing.is_set()
                        and not _shutdown_requested
                        and len(push_futures) < push_concurrency
                    ):
                        candidate, raw_content, metadata = ready_to_push.popleft()
                        fut = push_pool.submit(push_memory_task, candidate, raw_content, metadata)
                        push_futures[fut] = candidate

                    while (
                        fallback_candidates
                        and not stop_fetching.is_set()
                        and not _stop_requested()
                        and (len(blob_futures) + len(batch_futures)) < blob_concurrency
                        and (len(blob_futures) + len(ready_to_push) + len(push_futures)) < max_pipeline_items
                    ):
                        candidate = fallback_candidates.popleft()
                        fut = blob_pool.submit(fetch_blob_task, candidate)
                        blob_futures[fut] = candidate

                    while (
                        not exhausted
                        and not stop_fetching.is_set()
                        and not _stop_requested()
                        and (len(blob_futures) + len(batch_futures)) < blob_concurrency
                        and (len(blob_futures) + len(ready_to_push) + len(push_futures)) < max_pipeline_items
                    ):
                        if use_graphql:
                            try:
                                batch = next(batch_iter)
                            except StopIteration:
                                exhausted = True
                                break
                            fut = blob_pool.submit(fetch_batch_task, batch)
                            batch_futures[fut] = batch
                        else:
                            try:
                                candidate = next(candidate_iter)
                            except StopIteration:
                                exhausted = True
                                break
                            fut = blob_pool.submit(fetch_blob_task, candidate)
                            blob_futures[fut] = candidate

                    active_futures = set(batch_futures) | set(blob_futures) | set(push_futures)
                    if not active_futures:
                        break

                    done, _ = concurrent.futures.wait(
                        active_futures,
                        return_when=concurrent.futures.FIRST_COMPLETED,
                    )

                    for fut in done:
                        if fut in batch_futures:
                            batch_futures.pop(fut)
                            try:
                                ready_items, fallback = fut.result()
                            except TransientWorkerError as exc:
                                stop_fetching.set()
                                if stop_event is not None:
                                    stop_event.set()
                                scan_complete = False
                                if first_transient_error is None:
                                    first_transient_error = exc
                                continue
                            except Exception as exc:
                                scan_complete = False
                                logger.error("Error fetching GraphQL blob batch for %s: %s", repo_name, exc)
                                continue

                            if ready_items is _TASK_CANCELLED:
                                scan_complete = False
                                continue

                            if stop_pushing.is_set() or _shutdown_requested:
                                if ready_items or fallback:
                                    scan_complete = False
                                continue

                            if ready_items:
                                ready_to_push.extend(ready_items)
                            if fallback:
                                if stop_fetching.is_set() or _stop_requested():
                                    scan_complete = False
                                else:
                                    fallback_candidates.extend(fallback)
                        elif fut in blob_futures:
                            candidate = blob_futures.pop(fut)
                            path = candidate[0]
                            try:
                                raw_content, metadata = fut.result()
                            except TransientWorkerError as exc:
                                stop_fetching.set()
                                if stop_event is not None:
                                    stop_event.set()
                                scan_complete = False
                                if first_transient_error is None:
                                    first_transient_error = exc
                                continue
                            except Exception as exc:
                                scan_complete = False
                                logger.error("Error decoding/pushing %s: %s", path, exc)
                                continue

                            if raw_content is _TASK_CANCELLED:
                                scan_complete = False
                            elif raw_content is None:
                                scan_complete = False
                            elif stop_pushing.is_set() or _shutdown_requested:
                                scan_complete = False
                            else:
                                ready_to_push.append((candidate, raw_content, metadata))
                        else:
                            candidate = push_futures.pop(fut)
                            path, sha, file_state_key, _previous_memory_id = candidate
                            try:
                                raw_result = fut.result()
                            except TransientWorkerError as exc:
                                stop_fetching.set()
                                stop_pushing.set()
                                if stop_event is not None:
                                    stop_event.set()
                                scan_complete = False
                                if first_transient_error is None:
                                    first_transient_error = exc
                                continue
                            except Exception as exc:
                                scan_complete = False
                                logger.error("Error decoding/pushing %s: %s", path, exc)
                                continue

                            if raw_result is _TASK_CANCELLED:
                                scan_complete = False
                                continue

                            transient_err = apply_push_outcome(path, sha, file_state_key, raw_result)
                            if transient_err is not None:
                                stop_fetching.set()
                                stop_pushing.set()
                                if stop_event is not None:
                                    stop_event.set()
                                scan_complete = False
                                if first_transient_error is None:
                                    first_transient_error = transient_err

            if (
                stop_fetching.is_set()
                or stop_pushing.is_set()
                or _stop_requested()
                or ready_to_push
                or fallback_candidates
                or not exhausted
            ):
                scan_complete = False
            if first_transient_error is not None:
                raise first_transient_error

        if scan_complete:
            with active_state_lock:
                if state.get(f"repo_meta_{repo_id}") != last_pushed:
                    state[f"repo_meta_{repo_id}"] = last_pushed
                    active_checkpointer.mark_dirty()
        return files_indexed
    finally:
        with active_state_lock:
            active_checkpointer.flush()


def index_issues_and_prs(
    repo,
    state,
    settings,
    token,
    failed_items=None,
    progress=None,
    checkpointer=None,
    state_lock=None,
    stop_event=None,
):
    repo_name = repo['full_name']
    repo_id = str(repo['id'])
    watermark_key = f"repo_issues_since_{repo_id}"
    etag_key = f"repo_issues_etag_{repo_id}"
    active_state_lock = state_lock if state_lock is not None else threading.RLock()

    def _stop_requested():
        return _shutdown_requested or (stop_event is not None and stop_event.is_set())

    if _stop_requested():
        return 0

    with active_state_lock:
        raw_watermark = state.get(watermark_key)
        raw_etag_entry = state.get(etag_key)

    since_watermark = raw_watermark.strip() if isinstance(raw_watermark, str) and raw_watermark.strip() else None

    logger.info("Checking issues and PRs for %s...", repo_name)

    if since_watermark:
        encoded_since = quote(since_watermark, safe=":-TZ.")
        issues_url = (
            f"https://api.github.com/repos/{repo_name}/issues"
            f"?state=all&sort=updated&direction=desc&per_page=100&since={encoded_since}"
        )
        max_pages = None
    else:
        per_page = max(1, min(int(settings["issues_per_repo"]), 100))
        issues_url = (
            f"https://api.github.com/repos/{repo_name}/issues"
            f"?state=all&sort=updated&direction=desc&per_page={per_page}"
        )
        max_pages = 1

    if_none_match = None
    if isinstance(raw_etag_entry, dict):
        stored_url = raw_etag_entry.get("url")
        stored_etag = raw_etag_entry.get("etag")
        if (
            isinstance(stored_url, str)
            and stored_url == issues_url
            and isinstance(stored_etag, str)
            and stored_etag.strip()
        ):
            if_none_match = stored_etag.strip()

    active_checkpointer = (
        checkpointer
        if checkpointer is not None
        else StateCheckpointer(state, on_flush=_clear_pending_sidecar, lock=active_state_lock)
    )
    indexed = 0
    highest_updated_at = since_watermark
    scan_complete = True
    pagination_status = {"complete": False, "not_modified": False, "etag": None}
    stop_pushing = threading.Event()
    push_concurrency = _effective_push_concurrency()
    push_pool = None

    def mark_pending_for(key):
        with active_state_lock:
            state[key] = {"updated_at": None, "memory_id": None, "pending": True}
            try:
                _append_pending_key(key)
            except OSError as exc:
                logger.warning(
                    "Could not append pending key %s to sidecar (%s); falling back to immediate state flush",
                    key,
                    exc,
                )
                active_checkpointer.flush(force=True)

    def apply_push_outcome(issue_id, issue_number, type_str, updated_at, raw_result):
        nonlocal indexed, scan_complete
        result = _normalize_push_result(raw_result)
        if result is None:
            scan_complete = False
            return None
        if result.status == PUSH_OK and result.memory_id:
            with active_state_lock:
                state[issue_id] = {"updated_at": updated_at, "memory_id": result.memory_id}
                indexed += 1
                if progress is not None:
                    progress["discussions_indexed"] = progress.get("discussions_indexed", 0) + 1
                active_checkpointer.mark_dirty()
            return None
        if result.status == PERMANENT_FAILURE:
            scan_complete = False
            with active_state_lock:
                if state_is_pending(state.get(issue_id)):
                    state.pop(issue_id, None)
                    active_checkpointer.mark_dirty()
                if failed_items is not None:
                    failed_items.append(
                        {"key": issue_id, "repo": repo_name, "number": issue_number, "error": result.error}
                    )
            logger.error(
                "Skipping %s #%s in %s after permanent backend error: %s",
                type_str,
                issue_number,
                repo_name,
                result.error,
            )
            return None
        return TransientWorkerError(
            result.error or f"Transient memory backend error while indexing {issue_id}"
        )

    def push_issue_task(candidate):
        issue_id, _issue_number, _type_str, title, content, metadata, _updated_at, previous_memory_id = candidate
        if stop_pushing.is_set() or _stop_requested():
            return _TASK_CANCELLED
        raw_result = push_to_memory(
            issue_id,
            title,
            content,
            MEMORY_CATEGORY,
            metadata,
            settings["content_limit"],
            memory_id=previous_memory_id,
            on_before_remember=lambda key=issue_id: mark_pending_for(key),
        )
        normalized = _normalize_push_result(raw_result)
        if normalized is not None and normalized.status not in (PUSH_OK, PERMANENT_FAILURE):
            stop_pushing.set()
            if stop_event is not None:
                stop_event.set()
        return raw_result

    try:
        for issues_page in github_api_iter_pages(
            issues_url,
            token,
            max_pages=max_pages,
            status=pagination_status,
            if_none_match=if_none_match,
            stop_event=stop_event,
        ):
            if _stop_requested():
                scan_complete = False
                break
            if not isinstance(issues_page, list):
                scan_complete = False
                break

            page_candidates = []
            seen_page_issue_ids = set()
            for issue in issues_page:
                if _stop_requested():
                    scan_complete = False
                    break
                issue_id = f"issue_{issue['id']}"
                updated_at = issue['updated_at']
                if _is_newer_timestamp(updated_at, highest_updated_at):
                    highest_updated_at = updated_at
                if issue_id in seen_page_issue_ids:
                    continue
                seen_page_issue_ids.add(issue_id)
                with active_state_lock:
                    previous = state.get(issue_id)
                if previous is not None and not state_is_pending(previous) and state_marker(previous, "updated_at") == updated_at:
                    continue

                is_pr = 'pull_request' in issue
                type_str = "Pull Request" if is_pr else "Issue"
                content = f"{type_str} #{issue['number']}: {issue['title']}\n"
                content += f"Status: {issue['state']}\n"
                content += f"Author: {issue['user']['login']}\n\n"
                content += f"Description:\n{issue.get('body', 'No description provided.')}\n"

                metadata = {
                    "repo": repo_name,
                    "number": issue['number'],
                    "type": "github_discussion",
                    "is_pr": is_pr,
                    "url": issue['html_url'],
                    "github_updated_at": updated_at,
                }
                page_candidates.append(
                    (
                        issue_id,
                        issue['number'],
                        type_str,
                        f"{type_str} #{issue['number']} in {repo_name}",
                        content,
                        metadata,
                        updated_at,
                        state_memory_id(previous),
                    )
                )

            if _stop_requested():
                scan_complete = False
                break

            if not page_candidates:
                continue

            if len(page_candidates) <= 1 or push_concurrency == 1:
                for candidate in page_candidates:
                    if _stop_requested():
                        scan_complete = False
                        break
                    issue_id, issue_number, type_str, title, content, metadata, updated_at, previous_memory_id = candidate
                    raw_result = push_to_memory(
                        issue_id,
                        title,
                        content,
                        MEMORY_CATEGORY,
                        metadata,
                        settings["content_limit"],
                        memory_id=previous_memory_id,
                        on_before_remember=lambda key=issue_id: mark_pending_for(key),
                    )
                    transient_err = apply_push_outcome(issue_id, issue_number, type_str, updated_at, raw_result)
                    if transient_err is not None:
                        if stop_event is not None:
                            stop_event.set()
                        raise transient_err
            else:
                if push_pool is None:
                    push_pool = concurrent.futures.ThreadPoolExecutor(max_workers=push_concurrency)

                candidate_iter = iter(page_candidates)
                exhausted = False
                push_futures = {}
                first_transient_error = None

                while True:
                    if _stop_requested():
                        stop_pushing.set()
                        scan_complete = False

                    while (
                        not exhausted
                        and not stop_pushing.is_set()
                        and not _stop_requested()
                        and len(push_futures) < push_concurrency
                    ):
                        try:
                            candidate = next(candidate_iter)
                        except StopIteration:
                            exhausted = True
                            break
                        fut = push_pool.submit(push_issue_task, candidate)
                        push_futures[fut] = candidate

                    if not push_futures:
                        break

                    done, _ = concurrent.futures.wait(
                        push_futures,
                        return_when=concurrent.futures.FIRST_COMPLETED,
                    )

                    for fut in done:
                        candidate = push_futures.pop(fut)
                        issue_id, issue_number, type_str, _title, _content, _metadata, updated_at, _previous_memory_id = candidate
                        try:
                            raw_result = fut.result()
                        except TransientWorkerError as exc:
                            stop_pushing.set()
                            if stop_event is not None:
                                stop_event.set()
                            scan_complete = False
                            if first_transient_error is None:
                                first_transient_error = exc
                            continue
                        except Exception as exc:
                            scan_complete = False
                            logger.error(
                                "Error pushing %s #%s in %s: %s",
                                type_str,
                                issue_number,
                                repo_name,
                                exc,
                            )
                            continue

                        if raw_result is _TASK_CANCELLED:
                            scan_complete = False
                            continue

                        transient_err = apply_push_outcome(issue_id, issue_number, type_str, updated_at, raw_result)
                        if transient_err is not None:
                            stop_pushing.set()
                            if stop_event is not None:
                                stop_event.set()
                            scan_complete = False
                            if first_transient_error is None:
                                first_transient_error = transient_err

                if stop_pushing.is_set() or _stop_requested() or not exhausted:
                    scan_complete = False
                if first_transient_error is not None:
                    raise first_transient_error

            if _stop_requested():
                scan_complete = False
                break

        if _stop_requested() or not pagination_status.get("complete", False):
            scan_complete = False

        with active_state_lock:
            if scan_complete and highest_updated_at and state.get(watermark_key) != highest_updated_at:
                state[watermark_key] = highest_updated_at
                active_checkpointer.mark_dirty()

            response_etag = pagination_status.get("etag")
            if scan_complete and response_etag:
                new_etag_entry = {"url": issues_url, "etag": response_etag}
                if state.get(etag_key) != new_etag_entry:
                    state[etag_key] = new_etag_entry
                    active_checkpointer.mark_dirty()

        return indexed
    except TransientWorkerError:
        if stop_event is not None:
            stop_event.set()
        raise
    finally:
        stop_pushing.set()
        if push_pool is not None:
            push_pool.shutdown(wait=True)
        with active_state_lock:
            active_checkpointer.flush()


def run_cycle(settings=None, token=None):
    settings = settings if settings is not None else load_settings()
    token = token if token is not None else load_github_token()

    if not token:
        logger.error("GitHub token missing. Sleeping...")
        now = utc_now()
        save_status({
            "service": "github-worker",
            "status": "waiting",
            "last_cycle_started_at": now,
            "last_cycle_finished_at": now,
            "last_error": "GitHub token missing.",
            "updated_at": now,
        })
        return "waiting"

    logger.info("Starting GitHub deep index cycle...")
    started_at = utc_now()
    repos_scanned = 0
    progress = {"files_indexed": 0, "discussions_indexed": 0}
    failed_items = []

    save_status({
        "service": "github-worker",
        "status": "running",
        "last_cycle_started_at": started_at,
        "updated_at": started_at,
        "primary_provider": "github",
        "source": GITHUB_USERNAME,
    })

    try:
        state = load_state()
        state = reconcile_pending_entries(state, MEMORY_CATEGORY)
    except (ReconciliationError, OSError) as exc:
        logger.error("Aborting GitHub scan because state reconciliation failed: %s", exc)
        finished_at = utc_now()
        save_status({
            "service": "github-worker",
            "status": "deferred",
            "last_cycle_started_at": started_at,
            "last_cycle_finished_at": finished_at,
            "last_error": str(exc),
            "items_processed": 0,
            "primary_provider": "github",
            "source": GITHUB_USERNAME,
            "details": {
                "repos_scanned": 0,
                "files_indexed": 0,
                "discussions_indexed": 0,
                "failed_items": [],
                "source": GITHUB_USERNAME,
            },
            "updated_at": finished_at,
        })
        return "deferred"

    state_lock = threading.RLock()
    stop_event = threading.Event()
    checkpointer = StateCheckpointer(state, on_flush=_clear_pending_sidecar, lock=state_lock)
    repo_concurrency = max(1, int(GITHUB_REPO_CONCURRENCY))

    def _process_repo(repo):
        nonlocal repos_scanned
        if stop_event.is_set() or _shutdown_requested:
            return
        with state_lock:
            repos_scanned += 1
        try:
            index_repo_content(
                repo,
                state,
                settings,
                token,
                failed_items=failed_items,
                progress=progress,
                checkpointer=checkpointer,
                state_lock=state_lock,
                stop_event=stop_event,
            )
            if stop_event.is_set() or _shutdown_requested:
                return
            index_issues_and_prs(
                repo,
                state,
                settings,
                token,
                failed_items=failed_items,
                progress=progress,
                checkpointer=checkpointer,
                state_lock=state_lock,
                stop_event=stop_event,
            )
        except TransientWorkerError:
            stop_event.set()
            raise
        except Exception as exc:
            repo_name = repo.get('full_name', 'unknown') if isinstance(repo, dict) else 'unknown'
            logger.error("Failed to process repo %s: %s", repo_name, exc)

    try:
        seen_repo_ids = set()
        repos_url = "https://api.github.com/user/repos?affiliation=owner&sort=updated&per_page=100"
        if repo_concurrency == 1:
            for repos_page in github_api_iter_pages(repos_url, token, stop_event=stop_event):
                if stop_event.is_set() or _shutdown_requested:
                    break
                if not isinstance(repos_page, list):
                    continue
                for repo in repos_page:
                    if stop_event.is_set() or _shutdown_requested:
                        break
                    repo_id = repo.get("id") if isinstance(repo, dict) else None
                    if repo_id is not None:
                        if repo_id in seen_repo_ids:
                            continue
                        seen_repo_ids.add(repo_id)
                    if isinstance(repo, dict) and repo.get("fork"):
                        logger.info("Skipping fork %s", repo.get("full_name", "unknown"))
                        continue
                    _process_repo(repo)
        else:
            first_transient_error = None
            with concurrent.futures.ThreadPoolExecutor(max_workers=repo_concurrency) as repo_pool:
                for repos_page in github_api_iter_pages(repos_url, token, stop_event=stop_event):
                    if stop_event.is_set() or _shutdown_requested:
                        break
                    if not isinstance(repos_page, list):
                        continue

                    page_repos = []
                    for repo in repos_page:
                        if stop_event.is_set() or _shutdown_requested:
                            break
                        repo_id = repo.get("id") if isinstance(repo, dict) else None
                        if repo_id is not None:
                            if repo_id in seen_repo_ids:
                                continue
                            seen_repo_ids.add(repo_id)
                        if isinstance(repo, dict) and repo.get("fork"):
                            logger.info("Skipping fork %s", repo.get("full_name", "unknown"))
                            continue
                        page_repos.append(repo)

                    if not page_repos:
                        continue

                    repo_iter = iter(page_repos)
                    exhausted = False
                    repo_futures = {}

                    while True:
                        if _shutdown_requested:
                            stop_event.set()

                        while (
                            not exhausted
                            and not stop_event.is_set()
                            and not _shutdown_requested
                            and len(repo_futures) < repo_concurrency
                        ):
                            try:
                                repo = next(repo_iter)
                            except StopIteration:
                                exhausted = True
                                break
                            fut = repo_pool.submit(_process_repo, repo)
                            repo_futures[fut] = repo

                        if not repo_futures:
                            break

                        done, _ = concurrent.futures.wait(
                            repo_futures,
                            return_when=concurrent.futures.FIRST_COMPLETED,
                        )

                        for fut in done:
                            repo = repo_futures.pop(fut)
                            try:
                                fut.result()
                            except TransientWorkerError as exc:
                                stop_event.set()
                                if first_transient_error is None:
                                    first_transient_error = exc
                            except Exception as exc:
                                repo_name = repo.get('full_name', 'unknown') if isinstance(repo, dict) else 'unknown'
                                logger.error("Failed to process repo %s: %s", repo_name, exc)

                    if first_transient_error is not None:
                        raise first_transient_error
    except TransientWorkerError as exc:
        logger.warning("Deferring GitHub cycle after transient error: %s", exc)
        try:
            checkpointer.flush(force=True)
        except OSError as save_exc:
            logger.error("Failed to save partial state on deferral: %s", save_exc)
        finished_at = utc_now()
        files_indexed = progress["files_indexed"]
        discussions_indexed = progress["discussions_indexed"]
        save_status({
            "service": "github-worker",
            "status": "deferred",
            "last_cycle_started_at": started_at,
            "last_cycle_finished_at": finished_at,
            "last_error": str(exc),
            "items_processed": files_indexed + discussions_indexed,
            "primary_provider": "github",
            "source": GITHUB_USERNAME,
            "details": {
                "repos_scanned": repos_scanned,
                "files_indexed": files_indexed,
                "discussions_indexed": discussions_indexed,
                "failed_items": failed_items,
                "source": GITHUB_USERNAME,
            },
            "updated_at": finished_at,
        })
        return "deferred"

    checkpointer.flush()

    finished_at = utc_now()
    files_indexed = progress["files_indexed"]
    discussions_indexed = progress["discussions_indexed"]
    save_status({
        "service": "github-worker",
        "status": "idle",
        "last_cycle_started_at": started_at,
        "last_cycle_finished_at": finished_at,
        "last_success_at": finished_at,
        "items_processed": files_indexed + discussions_indexed,
        "primary_provider": "github",
        "source": GITHUB_USERNAME,
        "details": {
            "repos_scanned": repos_scanned,
            "files_indexed": files_indexed,
            "discussions_indexed": discussions_indexed,
            "failed_items": failed_items,
            "source": GITHUB_USERNAME,
        },
        "updated_at": finished_at,
    })

    logger.info(
        "Cycle complete. Indexed %s new files and %s discussions.",
        files_indexed,
        discussions_indexed,
    )
    return "idle"


def main():
    _install_signal_handlers()
    while not _shutdown_requested:
        settings = load_settings()
        run_cycle(settings=settings)
        if _shutdown_requested:
            break
        logger.info("Sleeping for %s seconds...", settings["sleep_interval"])
        _sleep_interruptible(settings["sleep_interval"])


if __name__ == "__main__":
    main()
