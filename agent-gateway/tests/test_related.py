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
    assert result["provenance"] == "related: 1"


def test_restricted_gateway_filters_provenance_across_all_endpoints(monkeypatch):
    gateway = _load_gateway(monkeypatch)
    mixed_related = '["code/2", "emails/3"]'

    class Backend:
        async def get(self, path, params=None):
            if path == "/memories/agent/42/related":
                return {
                    "related_to": [
                        {
                            "category": "code",
                            "id": "7",
                            "document": "Related code note",
                            "metadata": {"related_to": mixed_related},
                        }
                    ],
                    "referenced_by": [],
                    "truncated": False,
                }
            if path == "/memories/agent/42/history":
                return {
                    "requested": {"category": "agent", "id": "42"},
                    "requested_index": 0,
                    "items": [
                        {
                            "category": "agent",
                            "id": "42",
                            "document": "History entry",
                            "metadata": {"related_to": mixed_related},
                        }
                    ],
                    "truncated": False,
                    "broken_link": False,
                }
            raise AssertionError(f"Unexpected GET {path}")

        async def post(self, path, payload):
            if path == "/search-multi":
                return {
                    "results": [
                        {
                            "category": "agent",
                            "id": "11",
                            "document": "Recalled memory",
                            "metadata": {"related_to": mixed_related},
                        }
                    ]
                }
            raise AssertionError(f"Unexpected POST {path}")

    async def fetch(*args, **kwargs):
        return {"id": "1", "document": "body", "metadata": {"related_to": mixed_related}}

    monkeypatch.setattr(gateway.service, "backend", Backend())
    monkeypatch.setattr(gateway, "fetch_memory_for_read", fetch)

    read_result = asyncio.run(gateway.memory_read("agent", "1"))
    recall_result = asyncio.run(gateway.memory_recall("test query"))
    history_result = asyncio.run(gateway.memory_history("agent", "42"))
    related_result = asyncio.run(gateway.memory_related("agent", "42"))

    assert read_result["provenance"] == "related: 1"
    assert recall_result["results"][0]["provenance"] == "related: 1"
    assert history_result["items"][0]["provenance"] == "related: 1"
    assert related_result["related_to"][0]["provenance"] == "related: 1"


def test_custom_categories_emit_related_provenance_and_links(monkeypatch):
    monkeypatch.setenv("MEMORY_GATEWAY_TOKEN", "gw-secret")
    monkeypatch.setenv("MEMORY_CATEGORIES", "agent,notes")
    monkeypatch.setenv("MEMORY_GATEWAY_CATEGORIES", "agent,notes")
    import main as gateway

    gateway = importlib.reload(gateway)

    async def fetch(*args, **kwargs):
        return {"id": "1", "document": "body", "metadata": {"related_to": '["notes/5"]'}}

    monkeypatch.setattr(gateway, "fetch_memory_for_read", fetch)

    result = asyncio.run(gateway.memory_read("agent", "1"))

    assert result["related_to"] == [{"category": "notes", "id": "5"}]
    assert result["provenance"] == "related: 1"
    assert gateway.parse_related_links("agent", {"related_to": ["notes/5"]}) == [
        {"category": "notes", "id": "5"}
    ]
