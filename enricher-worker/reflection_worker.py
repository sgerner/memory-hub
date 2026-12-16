import json
import asyncio
import os
import time
import logging
import requests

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
MIN_REFLECTION_GROUP_SIZE = 5
REFLECTION_BATCH_SIZE = 20
MAX_SYNTHESIS_BATCHES_PER_PASS = 5


def get_memories(
    category,
    limit=MEMORY_PAGE_SIZE,
    max_pages=MAX_MEMORY_PAGES,
    reflected=None,
    source=None,
    exclude_source=None,
    exclude_retention=None,
    document_max_chars=1000,
):
    headers = {"Authorization": f"Bearer {AGENTMEMORY_TOKEN}"}
    page_size = max(1, min(int(limit), MEMORY_PAGE_SIZE))
    page_cap = max(0, int(max_pages))
    memories = []
    before_id = None

    for _ in range(page_cap):
        params = {"limit": page_size, "include_inactive": "false"}
        if document_max_chars is not None:
            params["document_max_chars"] = document_max_chars
        if reflected is not None:
            params["reflected"] = reflected
        if source is not None:
            params["source"] = source
        if exclude_source is not None:
            params["exclude_source"] = exclude_source
        if exclude_retention is not None:
            params["exclude_retention"] = exclude_retention
        if before_id is not None:
            params["before_id"] = before_id
        resp = requests.get(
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
        if before_id is not None and next_before_id >= before_id:
            break
        before_id = next_before_id

    return memories


def parse_related_to(value):
    if value is None:
        return set()
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            return set()
        try:
            parsed = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            return set()
        if not isinstance(parsed, list):
            return set()
    elif isinstance(value, (list, tuple, set)):
        parsed = value
    else:
        return set()

    ids = set()
    for item in parsed:
        if isinstance(item, bool):
            continue
        if isinstance(item, int):
            ids.add(str(item))
        elif isinstance(item, str):
            normalized = item.strip()
            if normalized:
                ids.add(normalized)
    return ids


def synthesized_memory_ids(memories):
    ids = set()
    for memory in memories:
        meta = memory.get("metadata") or {}
        if (meta.get("lifecycle_status") or "active") != "active":
            continue
        if meta.get("source") != "reflection_worker":
            continue
        ids.update(parse_related_to(meta.get("related_to")))
    return ids


def unreflected_synthesized_memories(memories, synthesized_ids):
    if not synthesized_ids:
        return []
    pending_backfill = []
    for memory in memories:
        memory_id = memory.get("id")
        if memory_id is None or str(memory_id) not in synthesized_ids:
            continue
        meta = memory.get("metadata") or {}
        if (meta.get("lifecycle_status") or "active") != "active":
            continue
        if meta.get("source") == "reflection_worker":
            continue
        if str(meta.get("reflected")).lower() in {"true", "1"}:
            continue
        pending_backfill.append(memory)
    return pending_backfill


def mark_memory_reflected(memory_id):
    try:
        resp = requests.post(
            f"{AGENTMEMORY_URL}/update",
            json={"id": memory_id, "category": "agent", "metadata": {"reflected": True}},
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

def store_reflection(content, related_to, project):
    headers = {"Authorization": f"Bearer {AGENTMEMORY_TOKEN}"}
    payload = {
        "content": content,
        "category": "agent",
        "metadata": {"kind": "synthesis", "source": "reflection_worker", "project": project},
        "related_to": related_to
    }
    requests.post(f"{AGENTMEMORY_URL}/remember", json=payload, headers=headers, timeout=30).raise_for_status()

async def synthesize_memories(memories):
    if not NVIDIA_API_KEY:
        logger.warning("No NVIDIA_API_KEY provided.")
        return None
    
    docs = "\n".join(f"- {m['id']}: {m['document'][:1000]}" for m in memories)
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
    
    try:
        resp = requests.post(f"{NVIDIA_BASE_URL}/chat/completions", json=payload, headers=headers, timeout=90)
        if resp.status_code == 200:
            return resp.json()["choices"][0]["message"]["content"]
    except Exception as e:
        logger.error(f"Synthesis error: {e}")
    return None

def reflection_groups(memories, synthesized_ids=None):
    already_synthesized = (
        synthesized_memory_ids(memories) if synthesized_ids is None else synthesized_ids
    )
    groups = {}
    for memory in memories:
        meta = memory.get("metadata") or {}
        if (meta.get("lifecycle_status") or "active") != "active":
            continue
        if meta.get("retention") == "ephemeral" or meta.get("source") == "reflection_worker":
            continue
        if str(meta.get("reflected")).lower() in {"true", "1"}:
            continue
        memory_id = memory.get("id")
        if memory_id is not None and str(memory_id) in already_synthesized:
            continue
        project = meta.get("project") or meta.get("repo") or meta.get("repository")
        # Never mix unrelated projects or send unscoped personal notes for synthesis.
        if project and str(project).strip():
            groups.setdefault(project, []).append(memory)
    return groups


async def reflection_pass():
    candidates = get_memories(
        "agent",
        reflected="false",
        exclude_source="reflection_worker",
        exclude_retention="ephemeral",
        document_max_chars=1000,
    )
    if not candidates:
        return

    has_synthesis_rows = any(
        (memory.get("metadata") or {}).get("source") == "reflection_worker"
        for memory in candidates
    )
    if has_synthesis_rows:
        synthesis_rows = candidates
    else:
        synthesis_rows = get_memories(
            "agent",
            source="reflection_worker",
            document_max_chars=1,
        )

    synthesized_ids = synthesized_memory_ids(synthesis_rows)
    for memory in unreflected_synthesized_memories(candidates, synthesized_ids):
        mark_memory_reflected(memory["id"])

    remaining = MAX_SYNTHESIS_BATCHES_PER_PASS
    for project, group in reflection_groups(candidates, synthesized_ids=synthesized_ids).items():
        for start in range(0, len(group), REFLECTION_BATCH_SIZE):
            batch = group[start : start + REFLECTION_BATCH_SIZE]
            if len(batch) < MIN_REFLECTION_GROUP_SIZE:
                continue
            if remaining == 0:
                return
            remaining -= 1
            summary = await synthesize_memories(batch)
            if summary:
                store_reflection(summary, [str(m["id"]) for m in batch], project)
                for memory in batch:
                    mark_memory_reflected(memory["id"])


async def worker_loop():
    while True:
        try:
            await reflection_pass()
        except requests.RequestException as exc:
            logger.warning("Reflection request failed: %s", type(exc).__name__)
        await asyncio.sleep(3600)

if __name__ == "__main__":
    asyncio.run(worker_loop())
