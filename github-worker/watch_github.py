import base64
import json
import logging
import os
import signal
import time
from datetime import datetime, timezone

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

github_session = requests.Session()
memory_session = requests.Session()
if AGENTMEMORY_TOKEN:
    memory_session.headers.update({"Authorization": f"Bearer {AGENTMEMORY_TOKEN}"})


def utc_now():
    return datetime.now(timezone.utc).isoformat()


def save_status(status):
    os.makedirs(os.path.dirname(STATUS_PATH), exist_ok=True)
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
    def __init__(self, state, flush_interval=None, flush_max_seconds=None):
        self.state = state
        raw_interval = STATE_FLUSH_INTERVAL if flush_interval is None else flush_interval
        raw_max_seconds = STATE_FLUSH_MAX_SECONDS if flush_max_seconds is None else flush_max_seconds
        self.flush_interval = max(1, int(raw_interval))
        self.flush_max_seconds = max(0.0, float(raw_max_seconds))
        self.dirty_count = 0
        self.last_flush_monotonic = time.monotonic()

    def mark_dirty(self, count=1):
        self.dirty_count += count
        if self.should_flush():
            self.flush()

    def should_flush(self):
        if self.dirty_count <= 0:
            return False
        if self.dirty_count >= self.flush_interval:
            return True
        if (time.monotonic() - self.last_flush_monotonic) >= self.flush_max_seconds:
            return True
        return False

    def flush(self, force=False):
        if self.dirty_count <= 0 and not force:
            return False
        save_state(self.state)
        self.dirty_count = 0
        self.last_flush_monotonic = time.monotonic()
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


def github_api_get(url, token):
    try:
        headers = {
            "Accept": "application/vnd.github.v3+json",
            "Authorization": f"token {token}",
        }
        response = github_session.get(url, headers=headers, timeout=20)
        if response.status_code == 403 and 'rate limit' in response.text.lower():
            logger.warning("GitHub rate limit hit. Waiting...")
            time.sleep(60)
            return None
        response.raise_for_status()
        return response.json()
    except Exception as exc:
        logger.error("GitHub API error on %s: %s", url, exc)
        return None


def push_to_memory(uid, title, content, category, metadata, content_limit, memory_id=None):
    try:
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

        if memory_id:
            update_payload = {**payload, "id": str(memory_id)}
            response = memory_session.post(f"{AGENTMEMORY_URL}/update", json=update_payload, timeout=35)
            if response.status_code == 404:
                logger.warning("Memory %s for %s not found; recreating via /remember", memory_id, title)
                memory_id = None
            elif response.status_code not in (200, 201):
                logger.error("Agentmemory error %s: %s", response.status_code, response.text)
                return None
            else:
                return str(memory_id)

        response = memory_session.post(f"{AGENTMEMORY_URL}/remember", json=payload, timeout=35)
        if response.status_code not in (200, 201):
            logger.error("Agentmemory error %s: %s", response.status_code, response.text)
            return None
        body = response.json()
        new_id = (body.get("memory") or {}).get("id") or body.get("id")
        if not new_id:
            logger.error("Agentmemory response missing memory id for %s: %s", title, body)
            return None
        return str(new_id)
    except Exception as exc:
        logger.error("Failed to push to memory: %s", exc)
        return None


def index_repo_content(repo, state, settings, token, checkpointer=None):
    repo_name = repo['full_name']
    repo_id = str(repo['id'])
    last_pushed = repo['pushed_at']

    if state.get(f"repo_meta_{repo_id}") == last_pushed:
        logger.info("Skipping content scan for %s (no new pushes)", repo_name)
        return 0

    logger.info("Deep scanning repository: %s...", repo_name)
    branch = repo.get('default_branch', 'main')
    tree_data = github_api_get(f"https://api.github.com/repos/{repo_name}/git/trees/{branch}?recursive=1", token)
    if not tree_data:
        return 0

    active_checkpointer = checkpointer if checkpointer is not None else StateCheckpointer(state)
    files_indexed = 0
    scan_complete = not tree_data.get("truncated") and isinstance(tree_data.get("tree"), list)
    try:
        for item in tree_data.get('tree', []):
            if _shutdown_requested:
                scan_complete = False
                break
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
            if state_marker(previous, "sha") == sha:
                continue

            file_data = github_api_get(f"https://api.github.com/repos/{repo_name}/git/blobs/{sha}", token)
            if file_data and 'content' in file_data:
                try:
                    raw_content = base64.b64decode(file_data['content']).decode('utf-8', errors='ignore')
                    metadata = {
                        "repo": repo_name,
                        "path": path,
                        "sha": sha,
                        "language": repo.get('language'),
                        "type": "source_code",
                    }

                    memory_id = push_to_memory(
                        f"{repo_id}_{sha}",
                        f"File: {path} ({repo_name})",
                        raw_content,
                        "code",
                        metadata,
                        settings["content_limit"],
                        memory_id=state_memory_id(previous),
                    )
                    if memory_id:
                        state[file_state_key] = {"sha": sha, "memory_id": memory_id}
                        files_indexed += 1
                        active_checkpointer.mark_dirty()
                    else:
                        scan_complete = False
                except Exception as exc:
                    scan_complete = False
                    logger.error("Error decoding/pushing %s: %s", path, exc)

            else:
                scan_complete = False

        if scan_complete and state.get(f"repo_meta_{repo_id}") != last_pushed:
            state[f"repo_meta_{repo_id}"] = last_pushed
            active_checkpointer.mark_dirty()
        return files_indexed
    finally:
        active_checkpointer.flush()


def index_issues_and_prs(repo, state, settings, token, checkpointer=None):
    repo_name = repo['full_name']
    logger.info("Checking issues and PRs for %s...", repo_name)

    issues = github_api_get(
        f"https://api.github.com/repos/{repo_name}/issues?state=all&per_page={settings['issues_per_repo']}",
        token,
    )
    if not issues:
        return 0

    active_checkpointer = checkpointer if checkpointer is not None else StateCheckpointer(state)
    indexed = 0
    try:
        for issue in issues:
            if _shutdown_requested:
                break
            issue_id = f"issue_{issue['id']}"
            updated_at = issue['updated_at']
            previous = state.get(issue_id)
            if state_marker(previous, "updated_at") == updated_at:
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
            }

            memory_id = push_to_memory(
                issue_id,
                f"{type_str} #{issue['number']} in {repo_name}",
                content,
                "code",
                metadata,
                settings["content_limit"],
                memory_id=state_memory_id(previous),
            )
            if memory_id:
                state[issue_id] = {"updated_at": updated_at, "memory_id": memory_id}
                indexed += 1
                active_checkpointer.mark_dirty()

        return indexed
    finally:
        active_checkpointer.flush()


def main():
    _install_signal_handlers()
    while not _shutdown_requested:
        settings = load_settings()
        token = load_github_token()

        if not token:
            logger.error("GitHub token missing. Sleeping...")
            save_status({
                "service": "github-worker",
                "status": "waiting",
                "last_cycle_started_at": utc_now(),
                "last_cycle_finished_at": utc_now(),
                "last_error": "GitHub token missing.",
                "updated_at": utc_now(),
            })
            _sleep_interruptible(settings["sleep_interval"])
            continue

        logger.info("Starting GitHub deep index cycle...")
        state = load_json(STATE_PATH, {})
        checkpointer = StateCheckpointer(state)
        started_at = utc_now()
        repos_scanned = 0
        files_indexed = 0
        discussions_indexed = 0

        save_status({
            "service": "github-worker",
            "status": "running",
            "last_cycle_started_at": started_at,
            "updated_at": started_at,
            "primary_provider": "github",
            "source": GITHUB_USERNAME,
        })

        try:
            repos = github_api_get("https://api.github.com/user/repos?affiliation=owner&sort=updated", token)
            if repos:
                for repo in repos:
                    if _shutdown_requested:
                        break
                    try:
                        repos_scanned += 1
                        files_indexed += index_repo_content(repo, state, settings, token, checkpointer=checkpointer)
                        if _shutdown_requested:
                            break
                        discussions_indexed += index_issues_and_prs(repo, state, settings, token, checkpointer=checkpointer)
                    except Exception as exc:
                        logger.error("Failed to process repo %s: %s", repo.get('full_name', 'unknown'), exc)
        finally:
            checkpointer.flush()

        finished_at = utc_now()
        save_status({
            "service": "github-worker",
            "status": "idle",
            "last_cycle_started_at": started_at,
            "last_cycle_finished_at": finished_at,
            "last_success_at": finished_at,
            "items_processed": files_indexed + discussions_indexed,
            "details": {
                "repos_scanned": repos_scanned,
                "files_indexed": files_indexed,
                "discussions_indexed": discussions_indexed,
                "source": GITHUB_USERNAME,
            },
            "updated_at": finished_at,
        })

        logger.info(
            "Cycle complete. Indexed %s new files and %s discussions.",
            files_indexed,
            discussions_indexed,
        )

        if _shutdown_requested:
            break
        logger.info("Sleeping for %s seconds...", settings["sleep_interval"])
        _sleep_interruptible(settings["sleep_interval"])


if __name__ == "__main__":
    main()
