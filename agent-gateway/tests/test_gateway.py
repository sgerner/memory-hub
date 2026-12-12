import importlib

import httpx
from fastapi.testclient import TestClient


class FakeBackend:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []

    async def post(self, path: str, payload: dict) -> dict:
        self.calls.append((path, payload))
        if path == "/remember":
            return {
                "memory": {
                    "id": "new-1",
                    "document": payload["content"],
                    "metadata": payload["metadata"],
                }
            }
        if path == "/search":
            return {
                "results": [
                    {"id": "active-1", "document": "active", "metadata": {}, "distance": 0.2},
                    {
                        "id": "hidden-1",
                        "document": "hidden",
                        "metadata": {"lifecycle_status": "forgotten"},
                        "distance": 0.1,
                    },
                ]
            }
        if path == "/search-multi":
            return {
                "results": [
                    {
                        "id": "active-1",
                        "category": "agent",
                        "document": "active",
                        "metadata": {},
                        "distance": 0.2,
                    },
                    {
                        "id": "hidden-1",
                        "category": "agent",
                        "document": "hidden",
                        "metadata": {"lifecycle_status": "forgotten"},
                        "distance": 0.1,
                    },
                ]
            }
        return {"success": True}

    async def get(self, path: str, params: dict | None = None) -> dict:
        self.calls.append((path, params or {}))
        if path == "/memories/agent/recent-1":
            return {
                "memory": {
                    "id": "recent-1",
                    "document": "recent details",
                    "metadata": {"lifecycle_status": "active"},
                }
            }
        return {
            "memories": [
                {"id": "recent-1", "document": "recent", "metadata": {}},
                {
                    "id": "archived-1",
                    "document": "old",
                    "metadata": {"lifecycle_status": "archived"},
                },
            ]
        }


def app(monkeypatch):
    monkeypatch.setenv("MEMORY_BACKEND_TOKEN", "backend-test")
    monkeypatch.setenv("MEMORY_GATEWAY_TOKEN", "gateway-test")
    monkeypatch.setenv("MEMORY_ADMIN_TOKEN", "admin-test")
    monkeypatch.setenv("MCP_ALLOWED_HOSTS", "testserver")

    import main

    module = importlib.reload(main)
    module.service.backend = FakeBackend()
    return module


def test_rest_lifecycle_and_auth(monkeypatch):
    module = app(monkeypatch)
    headers = {"Authorization": "Bearer gateway-test"}

    with TestClient(module.app) as client:
        assert client.post("/v1/memories", json={"content": "x"}).status_code == 401

        stored = client.post(
            "/v1/memories",
            headers=headers,
            json={"content": "remember this", "source_agent": "test"},
        ).json()
        assert stored["metadata"]["lifecycle_status"] == "active"
        assert stored["metadata"]["created_by"] == "test"

        recalled = client.post(
            "/v1/recall",
            headers=headers,
            json={"query": "x", "categories": ["agent"]},
        ).json()
        assert [result["id"] for result in recalled["results"]] == ["active-1"]

        invalid = client.patch(
            "/v1/memories/Bad/id",
            headers=headers,
            json={"content": "x"},
        )
        assert invalid.status_code == 422

        overview = client.get("/v1/overview?sample_limit=2", headers=headers).json()
        assert overview["sample_limit"] == 2
        assert overview["loaded_statuses"]["archived"] == 5

        listed = client.get(
            "/v1/memories/agent?limit=10&offset=0&include_inactive=false", headers=headers
        ).json()
        assert [memory["id"] for memory in listed["memories"]] == ["recent-1"]
        assert listed["offset"] == 0

        fetched = client.get("/v1/memories/agent/recent-1", headers=headers).json()
        assert fetched["id"] == "recent-1"
        assert fetched["category"] == "agent"
        assert fetched["document"] == "recent details"


def test_streamable_http_mcp_lists_memory_tools(monkeypatch):
    module = app(monkeypatch)

    with TestClient(module.app) as client:
        assert client.post("/mcp", json={}).status_code == 401
        headers = {
            "Authorization": "Bearer gateway-test",
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
        }
        initialized = client.post(
            "/mcp",
            headers=headers,
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {},
                    "clientInfo": {"name": "smoke", "version": "1"},
                },
            },
        )
        assert initialized.status_code == 200
        tools = client.post(
            "/mcp",
            headers=headers,
            json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        )
        assert tools.status_code == 200
        assert "memory_recall" in tools.text
        assert "memory_store" in tools.text
        assert "memory_list" in tools.text
        assert "memory_get" in tools.text
        assert "memory_overview" in tools.text
        assert "memory_queue_status" in tools.text
        assert "memory_forget" in tools.text


def test_recall_propagates_partial_metadata_from_search_multi(monkeypatch):
    module = app(monkeypatch)

    class PartialBackend(FakeBackend):
        async def post(self, path: str, payload: dict) -> dict:
            if path == "/search-multi":
                return {
                    "success": True,
                    "partial": True,
                    "failed_categories": ["emails"],
                    "timed_out_categories": ["code"],
                    "results": [
                        {
                            "id": "agent-1",
                            "category": "agent",
                            "document": "active agent note",
                            "metadata": {},
                            "distance": 0.1,
                        },
                        {
                            "id": "agent-hidden",
                            "category": "agent",
                            "document": "hidden",
                            "metadata": {"lifecycle_status": "forgotten"},
                            "distance": 0.05,
                        },
                    ],
                }
            return await super().post(path, payload)

    module.service.backend = PartialBackend()
    headers = {"Authorization": "Bearer gateway-test"}

    with TestClient(module.app) as client:
        recalled = client.post(
            "/v1/recall",
            headers=headers,
            json={"query": "project notes", "categories": ["agent", "emails", "code"]},
        ).json()

    assert [row["id"] for row in recalled["results"]] == ["agent-1"]
    assert recalled["partial"] is True
    assert recalled["failed_categories"] == ["emails"]
    assert recalled["timed_out_categories"] == ["code"]
    assert recalled["searched_categories"] == ["agent"]


def test_recall_complete_multi_category_returns_non_partial(monkeypatch):
    module = app(monkeypatch)
    headers = {"Authorization": "Bearer gateway-test"}

    with TestClient(module.app) as client:
        recalled = client.post(
            "/v1/recall",
            headers=headers,
            json={"query": "x", "categories": ["agent", "code"]},
        ).json()

    assert [row["id"] for row in recalled["results"]] == ["active-1"]
    assert recalled["partial"] is False
    assert recalled["failed_categories"] == []
    assert recalled["timed_out_categories"] == []
    assert recalled["searched_categories"] == ["agent", "code"]


def test_recall_fallback_tracks_failed_categories(monkeypatch):
    module = app(monkeypatch)

    class FallbackPartialBackend(FakeBackend):
        async def post(self, path: str, payload: dict) -> dict:
            if path == "/search-multi":
                raise httpx.ConnectError("search-multi unavailable")
            if path == "/search":
                category = payload["category"]
                if category == "emails":
                    raise httpx.ReadTimeout("emails timed out")
                return {
                    "results": [
                        {
                            "id": f"{category}-1",
                            "document": f"{category} doc",
                            "metadata": {},
                            "distance": 0.2,
                        }
                    ]
                }
            return await super().post(path, payload)

    module.service.backend = FallbackPartialBackend()
    headers = {"Authorization": "Bearer gateway-test"}

    with TestClient(module.app) as client:
        recalled = client.post(
            "/v1/recall",
            headers=headers,
            json={"query": "fallback check", "categories": ["agent", "emails", "code"]},
        ).json()

    assert {row["id"] for row in recalled["results"]} == {"agent-1", "code-1"}
    assert recalled["partial"] is True
    assert recalled["failed_categories"] == ["emails"]
    assert recalled["timed_out_categories"] == []
    assert recalled["searched_categories"] == ["agent", "code"]

