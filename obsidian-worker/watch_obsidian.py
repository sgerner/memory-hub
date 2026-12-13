import errno
import json
import logging
import os
import stat
import time
from datetime import datetime, timezone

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

session = requests.Session()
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


def load_state():
    try:
        with open(STATE_PATH, "r", encoding="utf-8") as handle:
            return json.load(handle)
    except FileNotFoundError:
        return {}
    except (OSError, json.JSONDecodeError) as exc:
        logger.error("Could not load state: %s", exc)
        return {}


def save_state(state):
    state_dir = os.path.dirname(STATE_PATH)
    if state_dir:
        os.makedirs(state_dir, exist_ok=True)
    temp_path = f"{STATE_PATH}.tmp"
    with open(temp_path, "w", encoding="utf-8") as handle:
        json.dump(state, handle)
    os.replace(temp_path, STATE_PATH)


def state_mtime(entry):
    return float(entry.get("mtime", 0)) if isinstance(entry, dict) else float(entry)


def state_id(entry):
    return entry.get("id") if isinstance(entry, dict) else None


def push_to_memory(file_path, content, mtime, content_limit, memory_id=None):
    filename = os.path.basename(file_path)
    title = filename.removesuffix(".md")
    payload = {
        "content": f"Title: {title}\n\n{content[:content_limit]}",
        "category": "obsidian",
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
            if response.status_code == 404:
                logger.warning("Memory %s for %s not found; recreating via /remember", memory_id, filename)
                memory_id = None
            else:
                response.raise_for_status()
                logger.info("Updated note %s in memory", filename)
                return str(memory_id)

        response = session.post(f"{AGENTMEMORY_URL}/remember", json=payload, timeout=35)
        response.raise_for_status()
        new_id = response.json()["memory"]["id"]
        logger.info("Stored note %s in memory", filename)
        return str(new_id)
    except Exception as exc:
        logger.error("Failed to save %s to memory: %s", filename, exc)
        return None


def delete_from_memory(file_path, memory_id=None):
    try:
        if memory_id:
            response = session.post(
                f"{AGENTMEMORY_URL}/delete",
                json={"category": "obsidian", "id": str(memory_id)},
                timeout=10,
            )
        else:
            response = session.post(
                f"{AGENTMEMORY_URL}/search",
                json={"query": "*", "category": "obsidian", "metadata": {"file_path": file_path}, "limit": 1},
                timeout=35,
            )
            response.raise_for_status()
            results = response.json().get("results", [])
            if not results:
                return True
            response = session.post(
                f"{AGENTMEMORY_URL}/delete",
                json={"category": "obsidian", "id": str(results[0]["id"])},
                timeout=10,
            )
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


def read_safe_text_file(base_dir, file_path):
    if not is_safe_regular_file(base_dir, file_path):
        logger.warning("Skipping unsafe or symlinked file %s", file_path)
        return None
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(file_path, flags)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            logger.warning("Refusing to follow symlink %s", file_path)
            return None
        raise
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            logger.warning("Skipping non-regular file %s", file_path)
            os.close(fd)
            return None
        handle = os.fdopen(fd, "r", encoding="utf-8", errors="ignore")
    except Exception:
        os.close(fd)
        raise
    with handle:
        return handle.read()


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
    state = load_state()
    updated_count = 0
    current_files = set()
    protected_roots = {}

    def skipped_roots_details():
        return [
            {"path": root, "reason": reason}
            for root, reason in protected_roots.items()
        ]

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

    def handle_walk_error(exc):
        failed_path = exc.filename or vault_root
        logger.warning(
            "Error walking Obsidian vault path %s (%s). Protecting tracked notes under this path.",
            failed_path,
            exc,
        )
        protected_roots[failed_path] = "walk_error"

    try:
        for root, dirs, files in os.walk(vault_root, followlinks=False, onerror=handle_walk_error):
            if any(part.startswith(".") for part in root.split(os.sep)):
                dirs[:] = []
                continue
            if os.path.islink(root) or not is_within_root(OBSIDIAN_DIR, root):
                logger.warning("Skipping symlinked or out-of-root directory %s", root)
                dirs[:] = []
                continue
            safe_dirs = []
            for dirname in dirs:
                dir_path = os.path.join(root, dirname)
                if os.path.islink(dir_path) or not is_within_root(OBSIDIAN_DIR, dir_path):
                    logger.warning("Skipping symlinked or out-of-root directory %s", dir_path)
                    continue
                safe_dirs.append(dirname)
            dirs[:] = safe_dirs
            for filename in files:
                if not filename.endswith(".md"):
                    continue
                file_path = os.path.join(root, filename)
                if os.path.islink(file_path) or not is_safe_regular_file(OBSIDIAN_DIR, file_path):
                    logger.warning("Skipping symlinked or out-of-root file %s", file_path)
                    continue
                current_files.add(file_path)
                try:
                    mtime = os.lstat(file_path).st_mtime
                    previous = state.get(file_path)
                    if previous is not None and state_mtime(previous) >= mtime:
                        continue
                    content = read_safe_text_file(OBSIDIAN_DIR, file_path)
                    if content is None:
                        continue
                    memory_id = push_to_memory(
                        file_path,
                        content,
                        mtime,
                        settings["content_limit"],
                        state_id(previous),
                    )
                    if memory_id:
                        state[file_path] = {"mtime": mtime, "id": memory_id}
                        updated_count += 1
                        save_state(state)
                    else:
                        save_state(state)
                        logger.warning("Memory backend is busy; deferring remaining notes until the next scan.")
                        return
                except Exception as exc:
                    logger.error("Error processing %s: %s", file_path, exc)
    except OSError as exc:
        logger.warning(
            "Error walking Obsidian vault %s (%s). Protecting tracked notes under this root.",
            vault_root,
            exc,
        )
        protected_roots[vault_root] = "walk_error"

    deleted_count = 0
    protected_count = 0
    missing = set(state) - current_files
    if len(missing) > 20 and len(missing) > len(state) * 0.1:
        logger.warning("Protecting %d notes after unusually large disappearance", len(missing))
        protected_count = len(missing)
        missing.clear()
    for missing_file in missing:
        if any(is_path_under_root(missing_file, root) for root in protected_roots):
            protected_count += 1
            continue
        if delete_from_memory(missing_file, state_id(state[missing_file])):
            del state[missing_file]
            deleted_count += 1
            save_state(state)
    save_state(state)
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
            },
            "updated_at": finished_at,
        }
    )


def main():
    while True:
        settings = load_settings()
        scan_directory(settings)
        logger.info("Sleeping for %s seconds...", settings["sleep_interval"])
        time.sleep(settings["sleep_interval"])


if __name__ == "__main__":
    main()
