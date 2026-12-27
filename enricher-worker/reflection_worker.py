import atexit
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from http.cookiejar import DefaultCookiePolicy
import json
import asyncio
import os
import logging
import time
import requests
from requests.adapters import HTTPAdapter

from prune_notes import HOOK_SOURCES, is_status_report, is_status_report_candidate

logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')
logger = logging.getLogger(__name__)

AGENTMEMORY_URL = os.getenv("AGENTMEMORY_URL", "http://agentmemory:3111")
AGENTMEMORY_TOKEN = os.getenv("AGENTMEMORY_TOKEN", "memorex")

SECRETS_PATH = os.getenv("SECRETS_PATH", "/app/shared-settings/secrets.json")
NVIDIA_API_KEY = os.getenv("NVIDIA_API_KEY", "").strip()
if not NVIDIA_API_KEY:
    try:
        with open(SECRETS_PATH, "r", encoding="utf-8") as secrets_file:
            NVIDIA_API_KEY = str(json.load(secrets_file).get("nvidia_api_key") or "").strip()
    except (OSError, json.JSONDecodeError):
        pass
NVIDIA_BASE_URL = os.getenv("NVIDIA_BASE_URL", "https://integrate.api.nvidia.com/v1")
NVIDIA_MODEL = os.getenv("NVIDIA_MODEL", "nvidia/nemotron-3-super-120b-a12b").strip()

MEMORY_PAGE_SIZE = 250
MAX_MEMORY_PAGES = 100
MAX_CANDIDATE_PAGES = 4
RELATED_LOOKUP_LIMIT = 50
MIN_REFLECTION_GROUP_SIZE = 5
REFLECTION_BATCH_SIZE = 20
MAX_SYNTHESIS_BATCHES_PER_PASS = 5
DEFAULT_UPDATE_CONCURRENCY = 8
PRUNE_INTERVAL_SECONDS = 86400
MAX_PRUNE_PAGES_PER_SOURCE = 20

candidate_before_id = None
prune_before_ids = {}


def reset_candidate_cursor():
    global candidate_before_id
    candidate_before_id = None


def reset_prune_cursors():
    prune_before_ids.clear()


def _parse_positive_int(raw_value, default):
    try:
        parsed = int(raw_value)
    except (TypeError, ValueError):
        return default
    return max(1, parsed)


REFLECTION_UPDATE_CONCURRENCY = _parse_positive_int(
    os.getenv("REFLECTION_UPDATE_CONCURRENCY"),
    DEFAULT_UPDATE_CONCURRENCY,
)


def _resolve_update_concurrency(concurrency=None):
    raw = REFLECTION_UPDATE_CONCURRENCY if concurrency is None else concurrency
    return _parse_positive_int(raw, DEFAULT_UPDATE_CONCURRENCY)


def create_http_session(pool_maxsize=None):
    pool_size = max(10, _resolve_update_concurrency(pool_maxsize))
    session = requests.Session()
    session.cookies.set_policy(DefaultCookiePolicy(allowed_domains=[]))
    adapter = HTTPAdapter(pool_connections=pool_size, pool_maxsize=pool_size)
    session.mount("http://", adapter)
    session.mount("https://", adapter)
    return session


http_session = create_http_session()


def get_http_session():
    global http_session
    if http_session is None:
        http_session = create_http_session()
    return http_session


def close_http_session():
    global http_session
    if http_session is not None:
        http_session.close()
        http_session = None


atexit.register(close_http_session)


def _normalize_memory_ids(ids):
    if isinstance(ids, str):
        raw_items = [part.strip() for part in ids.split(",") if part.strip()]
    else:
        raw_items = list(ids)
    normalized = []
    seen = set()
    for raw in raw_items:
        if isinstance(raw, bool):
            raise ValueError("Memory IDs must be positive integers")
        try:
            value = int(raw)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"Invalid memory ID: {raw!r}") from exc
        if value < 1:
            raise ValueError(f"Memory IDs must be positive integers, got {value}")
        if value not in seen:
            seen.add(value)
            normalized.append(value)
    return normalized


def get_memories(
    category,
    limit=MEMORY_PAGE_SIZE,
    max_pages=MAX_MEMORY_PAGES,
    before_id=None,
    reflected=None,
    source=None,
    exclude_source=None,
    exclude_retention=None,
    has_scope=None,
    document_max_chars=1000,
    include_document=True,
    ids=None,
    session=None,
):
    active_session = session or get_http_session()
    headers = {"Authorization": f"Bearer {AGENTMEMORY_TOKEN}"}
    base_params = {"include_inactive": "false"}
    if not include_document:
        base_params["include_document"] = "false"
    elif document_max_chars is not None:
        base_params["document_max_chars"] = document_max_chars
    if reflected is not None:
        base_params["reflected"] = reflected
    if source is not None:
        base_params["source"] = source
    if exclude_source is not None:
        base_params["exclude_source"] = exclude_source
    if exclude_retention is not None:
        base_params["exclude_retention"] = exclude_retention
    if has_scope is not None:
        base_params["has_scope"] = str(has_scope).lower() if isinstance(has_scope, bool) else has_scope

    if ids is not None:
        if before_id is not None:
            raise ValueError("Cannot combine ids with before_id")
        normalized_ids = _normalize_memory_ids(ids)
        if not normalized_ids:
            return [], None
        memories = []
        for start in range(0, len(normalized_ids), MEMORY_PAGE_SIZE):
            chunk = normalized_ids[start : start + MEMORY_PAGE_SIZE]
            params = {
                **base_params,
                "ids": ",".join(str(item) for item in chunk),
                "limit": len(chunk),
            }
            resp = active_session.get(
                f"{AGENTMEMORY_URL}/memories/{category}",
                params=params,
                headers=headers,
                timeout=30,
            )
            resp.raise_for_status()
            if resp.status_code != 200:
                raise requests.HTTPError(
                    f"Unexpected HTTP {resp.status_code} fetching {category} memories",
                    response=resp,
                )
            memories.extend(resp.json().get("memories") or [])
        return memories, None

    page_size = max(1, min(int(limit), MEMORY_PAGE_SIZE))
    page_cap = max(0, int(max_pages))
    memories = []
    current_before_id = int(before_id) if before_id is not None else None
    next_cursor = None

    for _ in range(page_cap):
        params = {**base_params, "limit": page_size}
        if current_before_id is not None:
            params["before_id"] = current_before_id
        resp = active_session.get(
            f"{AGENTMEMORY_URL}/memories/{category}",
            params=params,
            headers=headers,
            timeout=30,
        )
        resp.raise_for_status()
        if resp.status_code != 200:
            raise requests.HTTPError(
                f"Unexpected HTTP {resp.status_code} fetching {category} memories",
                response=resp,
            )
        page = resp.json().get("memories") or []
        if not page:
            break
        memories.extend(page)
        if len(page) < page_size:
            break
        raw_last_id = page[-1].get("id") if isinstance(page[-1], dict) else None
        try:
            next_before_id = int(raw_last_id)
        except (TypeError, ValueError):
            break
        if current_before_id is not None and next_before_id >= current_before_id:
            break
        current_before_id = next_before_id
    else:
        if page_cap > 0:
            next_cursor = current_before_id

    return memories, next_cursor


def mark_memory_reflected(memory_id, session=None):
    active_session = session or get_http_session()
    try:
        resp = active_session.post(
            f"{AGENTMEMORY_URL}/update",
            json={"id": str(memory_id), "category": "agent", "metadata": {"reflected": True}},
            headers={"Authorization": f"Bearer {AGENTMEMORY_TOKEN}"},
            timeout=30,
        )
        if resp.status_code == 404:
            logger.info("Skipping reflected update for missing memory %s (HTTP 404)", memory_id)
            return False
        resp.raise_for_status()
        return True
    except requests.HTTPError as exc:
        status = exc.response.status_code if exc.response is not None else None
        if status == 404:
            logger.info("Skipping reflected update for missing memory %s (HTTP 404)", memory_id)
            return False
        logger.warning("Failed to mark memory %s as reflected (HTTP %s): %s", memory_id, status, exc)
        return False
    except requests.RequestException as exc:
        logger.warning("Failed to mark memory %s as reflected: %s", memory_id, exc)
        return False


async def mark_memories_reflected(memory_ids, concurrency=None, session=None):
    ids = list(memory_ids)
    if not ids:
        return []
    limit = _resolve_update_concurrency(concurrency)
    semaphore = asyncio.Semaphore(limit)
    loop = asyncio.get_running_loop()

    with ThreadPoolExecutor(max_workers=min(limit, len(ids))) as executor:
        async def _mark_one(memory_id):
            async with semaphore:
                if session is None:
                    return await loop.run_in_executor(executor, mark_memory_reflected, memory_id)
                return await loop.run_in_executor(executor, mark_memory_reflected, memory_id, session)

        return await asyncio.gather(*(_mark_one(memory_id) for memory_id in ids))


def store_reflection(content, related_to, project, session=None):
    active_session = session or get_http_session()
    headers = {"Authorization": f"Bearer {AGENTMEMORY_TOKEN}"}
    payload = {
        "content": content,
        "category": "agent",
        "metadata": {"kind": "synthesis", "source": "reflection_worker", "project": project},
        "related_to": related_to
    }
    active_session.post(f"{AGENTMEMORY_URL}/remember", json=payload, headers=headers, timeout=30).raise_for_status()


async def synthesize_memories(memories, session=None):
    if not NVIDIA_API_KEY:
        logger.warning("No NVIDIA_API_KEY provided.")
        return None

    docs = "\n".join(f"- {m['id']}: {(m.get('document') or '')[:1000]}" for m in memories)
    prompt = f"Synthesize these memories into broader concepts:\n{docs}\nProvide a concise summary of the key themes."

    headers = {
        "Authorization": f"Bearer {NVIDIA_API_KEY}",
        "Content-Type": "application/json"
    }
    payload = {
        "model": NVIDIA_MODEL,
        "messages": [{"role": "user", "content": prompt}],
        "max_tokens": 512,
        "temperature": 0.2
    }

    active_session = session or get_http_session()
    try:
        resp = await asyncio.to_thread(
            active_session.post,
            f"{NVIDIA_BASE_URL}/chat/completions",
            json=payload,
            headers=headers,
            timeout=90,
        )
        if resp.status_code == 200:
            return resp.json()["choices"][0]["message"]["content"]
    except Exception as e:
        logger.error(f"Synthesis error: {e}")
    return None

def check_memory_synthesis_status(memory_id, session=None):
    active_session = session or get_http_session()
    try:
        resp = active_session.get(
            f"{AGENTMEMORY_URL}/memories/agent/{memory_id}/related",
            params={
                "categories": "agent",
                "limit": RELATED_LOOKUP_LIMIT,
                "document_limit": 1,
                "include_inactive": "false",
            },
            headers={"Authorization": f"Bearer {AGENTMEMORY_TOKEN}"},
            timeout=30,
        )
        if resp.status_code == 404:
            logger.info("Skipping related-memory lookup for missing memory %s (HTTP 404)", memory_id)
            return "missing"
        resp.raise_for_status()
        if resp.status_code != 200:
            raise requests.HTTPError(
                f"Unexpected HTTP {resp.status_code} fetching related memories for {memory_id}",
                response=resp,
            )
    except requests.HTTPError as exc:
        status = exc.response.status_code if exc.response is not None else None
        if status == 404:
            logger.info("Skipping related-memory lookup for missing memory %s (HTTP 404)", memory_id)
            return "missing"
        raise

    payload = resp.json() or {}
    for entry in payload.get("referenced_by") or []:
        if not isinstance(entry, dict):
            continue
        meta = entry.get("metadata") or {}
        if (meta.get("lifecycle_status") or "active") != "active":
            continue
        if meta.get("source") == "reflection_worker":
            return "synthesized"

    if payload.get("truncated"):
        logger.warning(
            "Related-memory lookup truncated for memory %s without reflection_worker backlink; skipping synthesis",
            memory_id,
        )
        return "truncated"
    return "unreflected"


async def check_memories_synthesis_status(memory_ids, concurrency=None, session=None):
    ids = list(memory_ids)
    if not ids:
        return []
    limit = _resolve_update_concurrency(concurrency)
    semaphore = asyncio.Semaphore(limit)
    loop = asyncio.get_running_loop()

    with ThreadPoolExecutor(max_workers=min(limit, len(ids))) as executor:
        async def _check_one(memory_id):
            async with semaphore:
                if session is None:
                    return await loop.run_in_executor(executor, check_memory_synthesis_status, memory_id)
                return await loop.run_in_executor(executor, check_memory_synthesis_status, memory_id, session)

        results = await asyncio.gather(
            *(_check_one(memory_id) for memory_id in ids), return_exceptions=True
        )

    # One memory whose lookup always fails must not abort the pass and pin the
    # cursor forever; skip it. If a group's worth of lookups all fail, treat it
    # as an outage.
    errors = [result for result in results if isinstance(result, BaseException)]
    for error in errors:
        if not isinstance(error, requests.RequestException):
            raise error
    if errors:
        if len(errors) == len(results) >= MIN_REFLECTION_GROUP_SIZE:
            raise errors[0]
        for memory_id, result in zip(ids, results):
            if isinstance(result, BaseException):
                logger.warning(
                    "Related-memory lookup failed for memory %s (%s); skipping it this pass",
                    memory_id,
                    type(result).__name__,
                )
    return ["error" if isinstance(result, BaseException) else result for result in results]


def _resolve_scope(meta):
    for key in ("project", "repo", "repository"):
        value = meta.get(key)
        if value is None:
            continue
        cleaned = str(value).strip()
        if cleaned:
            return cleaned
    return None


def reflection_groups(memories):
    groups = {}
    for memory in memories:
        meta = memory.get("metadata") or {}
        if (meta.get("lifecycle_status") or "active") != "active":
            continue
        if meta.get("retention") == "ephemeral" or meta.get("source") == "reflection_worker":
            continue
        if str(meta.get("reflected")).lower() in {"true", "1"}:
            continue
        project = _resolve_scope(meta)
        # Never mix unrelated projects or send unscoped personal notes for synthesis.
        if project:
            groups.setdefault(project, []).append(memory)
    return groups


async def reflection_pass():
    global candidate_before_id
    candidates, next_before_id = await asyncio.to_thread(
        get_memories,
        "agent",
        max_pages=MAX_CANDIDATE_PAGES,
        before_id=candidate_before_id,
        reflected="false",
        exclude_source="reflection_worker",
        exclude_retention="ephemeral",
        has_scope="true",
        document_max_chars=1000,
    )

    if not candidates:
        candidate_before_id = None
        return

    remaining = MAX_SYNTHESIS_BATCHES_PER_PASS
    for project, group in reflection_groups(candidates).items():
        if len(group) < MIN_REFLECTION_GROUP_SIZE:
            continue

        unchecked = [memory for memory in group if memory.get("id") is not None]
        eligible = []
        # Look up only as many memories as the remaining synthesis budget can use.
        while remaining and (unchecked or len(eligible) >= MIN_REFLECTION_GROUP_SIZE):
            chunk, unchecked = unchecked[:REFLECTION_BATCH_SIZE], unchecked[REFLECTION_BATCH_SIZE:]
            statuses = await check_memories_synthesis_status(memory["id"] for memory in chunk)
            backfill_ids = []
            for memory, status in zip(chunk, statuses):
                if status == "synthesized":
                    backfill_ids.append(memory["id"])
                elif status == "unreflected":
                    eligible.append(memory)
            if backfill_ids:
                await mark_memories_reflected(backfill_ids)

            # Keep looking until a batch is full or the group runs out.
            if len(eligible) < (REFLECTION_BATCH_SIZE if unchecked else MIN_REFLECTION_GROUP_SIZE):
                continue
            batch, eligible = eligible[:REFLECTION_BATCH_SIZE], eligible[REFLECTION_BATCH_SIZE:]
            remaining -= 1
            summary = await synthesize_memories(batch)
            if summary:
                try:
                    await asyncio.to_thread(store_reflection, summary, [str(m["id"]) for m in batch], project)
                except requests.RequestException as exc:
                    # Leave the batch unmarked for a later cycle; aborting here would pin the cursor.
                    logger.warning("Storing reflection for %s failed: %s", project, type(exc).__name__)
                    continue
                await mark_memories_reflected(memory["id"] for memory in batch)

    candidate_before_id = next_before_id


def prune_status_notes(max_pages_per_source=None):
    now = time.time()
    page_budget = (
        MAX_PRUNE_PAGES_PER_SOURCE
        if max_pages_per_source is None
        else max(0, int(max_pages_per_source))
    )
    archived = 0
    for source in HOOK_SOURCES:
        cursor = prune_before_ids.get(source)
        for _ in range(page_budget):
            page, next_cursor = get_memories(
                "agent",
                limit=MEMORY_PAGE_SIZE,
                max_pages=1,
                before_id=cursor,
                source=source,
                exclude_retention="durable",
                include_document=False,
                document_max_chars=None,
            )
            if not page:
                prune_before_ids[source] = None
                break
            candidate_ids = [
                memory["id"]
                for memory in page
                if memory.get("id") is not None and is_status_report_candidate(memory, now)
            ]
            if candidate_ids:
                full_memories, _ = get_memories(
                    "agent",
                    ids=candidate_ids,
                    include_document=True,
                    document_max_chars=None,
                )
                for memory in full_memories:
                    if not is_status_report(memory, now):
                        continue
                    try:
                        get_http_session().post(
                            f"{AGENTMEMORY_URL}/update",
                            json={
                                "id": str(memory["id"]),
                                "category": "agent",
                                "metadata": {
                                    "lifecycle_status": "archived",
                                    "archived_at": datetime.now(timezone.utc).isoformat(),
                                    "archive_reason": "Automatic note that only reports finished work",
                                    "archived_by": "memory-pruner",
                                    "modified_by": "memory-pruner",
                                },
                            },
                            headers={"Authorization": f"Bearer {AGENTMEMORY_TOKEN}"},
                            timeout=30,
                        ).raise_for_status()
                        archived += 1
                    except requests.RequestException as exc:
                        logger.warning("Could not archive memory %s: %s", memory["id"], type(exc).__name__)
            cursor = next_cursor
            prune_before_ids[source] = cursor
            if cursor is None:
                break
    logger.info("Archived %d automatic status notes", archived)
    return archived


async def worker_loop():
    next_prune = 0.0
    try:
        while True:
            if time.monotonic() >= next_prune:
                try:
                    await asyncio.to_thread(prune_status_notes)
                    next_prune = time.monotonic() + PRUNE_INTERVAL_SECONDS
                except requests.RequestException as exc:
                    logger.warning("Pruning status notes failed: %s", type(exc).__name__)
            try:
                await reflection_pass()
            except requests.RequestException as exc:
                logger.warning("Reflection request failed: %s", type(exc).__name__)
            await asyncio.sleep(3600)
    finally:
        close_http_session()

if __name__ == "__main__":
    asyncio.run(worker_loop())
