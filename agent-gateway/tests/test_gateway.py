import asyncio
import importlib

import pytest
from fastapi.testclient import TestClient


class FakeBackend:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []
        self.rows_by_category: dict[str, list[dict]] = {
            "agent": [
                {"id": 1, "document": "oldest active", "metadata": {"lifecycle_status": "active"}},
                {"id": 2, "document": "forgotten", "metadata": {"lifecycle_status": "forgotten"}},
                {"id": 3, "document": "missing lifecycle", "metadata": {}},
                {"id": 4, "document": "archived", "metadata": {"lifecycle_status": "archived"}},
                {"id": 5, "document": "recent", "metadata": {}},
            ]
        }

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
        params = params or {}
        self.calls.append((path, params))
        if path == "/memories/agent/recent-1":
            return {
                "memory": {
                    "id": "recent-1",
                    "document": "recent details",
                    "metadata": {"lifecycle_status": "active"},
                }
            }
        category = path.removeprefix("/memories/")
        rows = list(
            self.rows_by_category.get(
                category,
                [
                    {"id": 2, "document": "recent", "metadata": {}},
                    {"id": 1, "document": "old", "metadata": {"lifecycle_status": "archived"}},
                ],
            )
        )
        include_inactive = params.get("include_inactive", True)
        if not include_inactive:
            rows = [
                row
                for row in rows
                if row.get("metadata", {}).get("lifecycle_status") in (None, "", "active")
            ]
        before_id = params.get("before_id")
        if before_id is not None:
            rows = [row for row in rows if int(row["id"]) < int(before_id)]
        rows.sort(key=lambda row: int(row["id"]), reverse=True)
        limit = int(params.get("limit", 25))
        offset = int(params.get("offset", 0)) if before_id is None else 0
        window = rows[offset : offset + limit + 1]
        has_more = len(window) > limit
        page = window[:limit]
        next_cursor = page[-1]["id"] if has_more and page else None
        return {
            "memories": page,
            "has_more": has_more,
            "next_cursor": next_cursor,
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
        assert [memory["id"] for memory in listed["memories"]] == [5, 3, 1]
        assert listed["offset"] == 0
        assert listed["has_more"] is False
        assert listed["next_cursor"] is None

        fetched = client.get("/v1/memories/agent/recent-1", headers=headers).json()
        assert fetched["id"] == "recent-1"
        assert fetched["category"] == "agent"
        assert fetched["document"] == "recent details"


def test_keyset_pagination_concurrent_insert_and_422(monkeypatch):
    module = app(monkeypatch)
    headers = {"Authorization": "Bearer gateway-test"}

    with TestClient(module.app) as client:
        page1 = client.get(
            "/v1/memories/agent?limit=2&include_inactive=false", headers=headers
        )
        assert page1.status_code == 200
        body1 = page1.json()
        assert [memory["id"] for memory in body1["memories"]] == [5, 3]
        assert body1["has_more"] is True
        assert body1["next_cursor"] == 3

        # Insert a newer active memory between page requests
        module.service.backend.rows_by_category["agent"].append(
            {"id": 6, "document": "concurrently inserted", "metadata": {"lifecycle_status": "active"}}
        )

        page2 = client.get(
            f"/v1/memories/agent?limit=2&include_inactive=false&before_id={body1['next_cursor']}",
            headers=headers,
        )
        assert page2.status_code == 200
        body2 = page2.json()
        assert [memory["id"] for memory in body2["memories"]] == [1]
        assert body2["has_more"] is False
        assert body2["next_cursor"] is None

        # Reject combining before_id with non-zero offset
        conflict = client.get(
            "/v1/memories/agent?limit=2&before_id=3&offset=10", headers=headers
        )
        assert conflict.status_code == 422

        # Verify backend received include_inactive and before_id without offset
        last_list_call = [
            (path, params)
            for path, params in module.service.backend.calls
            if path == "/memories/agent"
        ][-1]
        assert last_list_call == (
            "/memories/agent",
            {"limit": 2, "include_inactive": False, "before_id": 3},
        )


def test_mcp_memory_list_keyset_pagination(monkeypatch):
    module = app(monkeypatch)

    page1 = asyncio.run(module.memory_list(category="agent", limit=2, include_inactive=False))
    assert [memory["id"] for memory in page1["memories"]] == [5, 3]
    assert page1["has_more"] is True
    assert page1["next_cursor"] == 3

    page2 = asyncio.run(
        module.memory_list(
            category="agent",
            limit=2,
            before_id=page1["next_cursor"],
            include_inactive=False,
        )
    )
    assert [memory["id"] for memory in page2["memories"]] == [1]
    assert page2["has_more"] is False
    assert page2["next_cursor"] is None

    with pytest.raises(ValueError, match="before_id"):
        asyncio.run(module.memory_list(category="agent", limit=2, offset=5, before_id=3))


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
