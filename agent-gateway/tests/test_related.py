import asyncio
import importlib

from fastapi.testclient import TestClient


def _load_gateway(monkeypatch):
    monkeypatch.setenv("MEMORY_GATEWAY_TOKEN", "gw-secret")
    monkeypatch.setenv("MEMORY_GATEWAY_CATEGORIES", "agent,code")
    monkeypatch.setenv("MEMORY_CATEGORIES", "agent,emails,obsidian,documents,code")
    import main as gateway

    return importlib.reload(gateway)


def test_related_compacts_rows_and_enforces_the_category_boundary(monkeypatch):
    gateway = _load_gateway(monkeypatch)
    calls = []

    class Backend:
        async def get(self, path, params=None):
            calls.append((path, params))
            full = {"category": "code", "id": "7", "document": "x" * 241, "metadata": {"repo": "o/r"}}
            secret = {"category": "emails", "id": "8", "document": "secret", "metadata": {}}
            return {
                "related_to": [
                    full,
                    secret,
                    {"category": "agent", "id": "9", "inactive": True},
                    {"category": "agent", "id": "10", "missing": True},
                ],
                "referenced_by": [secret],
                "truncated": True,
            }

    monkeypatch.setattr(gateway.service, "backend", Backend())

    result = asyncio.run(gateway.memory_related("agent", "42"))

    assert calls[0][0] == "/memories/agent/42/related"
    assert calls[0][1]["categories"] == "agent,code"
    assert calls[0][1]["include_inactive"] is False
    full, inactive, missing = result["related_to"]
    assert len(full["document"]) == 240
    assert full["lifecycle_status"] == "active"
    assert full["provenance"] == "repo: o/r"
    assert inactive == {"category": "agent", "id": "9", "inactive": True}
    assert missing == {"category": "agent", "id": "10", "missing": True}
    assert result["referenced_by"] == []
    assert result["truncated"] is True

    client = TestClient(gateway.app)
    headers = {"Authorization": "Bearer gw-secret"}
    assert client.get("/v1/memories/agent/42/related", headers=headers).json() == result
    assert client.get("/v1/memories/emails/1/related", headers=headers).status_code == 422
    assert client.get("/v1/memories/agent/42/related?limit=51", headers=headers).status_code == 422


def test_memory_read_omits_links_to_disabled_categories(monkeypatch):
    gateway = _load_gateway(monkeypatch)

    async def fetch(*args, **kwargs):
        return {"id": "1", "document": "body", "metadata": {"related_to": '["code/2", "emails/3"]'}}

    monkeypatch.setattr(gateway, "fetch_memory_for_read", fetch)

    result = asyncio.run(gateway.memory_read("agent", "1"))

    assert result["related_to"] == [{"category": "code", "id": "2"}]
