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

def get_memories(category, limit=50):
    headers = {"Authorization": f"Bearer {AGENTMEMORY_TOKEN}"}
    resp = requests.get(f"{AGENTMEMORY_URL}/memories/{category}?limit={limit}&include_inactive=false", headers=headers, timeout=30)
    if resp.status_code == 200:
        return resp.json().get("memories", [])
    return []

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
        project = meta.get("project") or meta.get("repo") or meta.get("repository")
        # Never mix unrelated projects or send unscoped personal notes for synthesis.
        if project and str(project).strip():
            groups.setdefault(project, []).append(memory)
    return groups


async def reflection_pass():
    memories = get_memories("agent", limit=20)
    for project, group in reflection_groups(memories).items():
        if len(group) < 5:
            continue
        summary = await synthesize_memories(group)
        if summary:
            store_reflection(summary, [str(m["id"]) for m in group], project)
            for memory in group:
                requests.post(
                    f"{AGENTMEMORY_URL}/update",
                    json={"id": memory["id"], "category": "agent", "metadata": {"reflected": True}},
                    headers={"Authorization": f"Bearer {AGENTMEMORY_TOKEN}"},
                    timeout=30,
                ).raise_for_status()


async def worker_loop():
    while True:
        try:
            await reflection_pass()
        except requests.RequestException as exc:
            logger.warning("Reflection request failed: %s", type(exc).__name__)
        await asyncio.sleep(3600)

if __name__ == "__main__":
    asyncio.run(worker_loop())
