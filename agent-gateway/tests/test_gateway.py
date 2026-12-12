import importlib

import httpx
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient


class FakeBackend:
    def __init__(self, *, missing_ids: set[str] | None = None) -> None:
        self.calls: list[tuple[str, dict]] = []
        self.missing_ids = missing_ids or set()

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
        if path == "/supersede":
            if payload.get("previous_id") in self.missing_ids:
                raise HTTPException(status_code=404, detail="Memory not found")
            return {
                "success": True,
                "memory": {
                    "id": 42,
                    "category": payload["category"],
                    "document": payload["content"],
                    "metadata": payload["metadata"],
                },
                "previous": {
                    "id": payload["previous_id"],
                    "category": payload["previous_category"],
                    "status": "archived",
                    "success": True,
                    "embedding_queued": False,
                },
            }
        if path == "/update":
            if payload.get("id") in self.missing_ids:
                raise HTTPException(status_code=404, detail="Memory not found")
            return {"success": True, "embedding_queued": False}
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


def test_supersede_delegates_to_single_backend_call(monkeypatch):
    module = app(monkeypatch)
    headers = {"Authorization": "Bearer gateway-test"}

    with TestClient(module.app) as client:
        response = client.post(
            "/v1/memories/supersede",
            headers=headers,
            json={
                "previous_category": "documents",
                "previous_id": "12",
                "content": "Updated fact",
                "category": "agent",
                "kind": "fact",
                "source_agent": "tester",
                "reason": "Corrected value",
                "metadata": {"topic": "billing"},
            },
        )
        assert response.status_code == 200
        body = response.json()

    assert len(module.service.backend.calls) == 1
    path, payload = module.service.backend.calls[0]
    assert path == "/supersede"
    assert payload["previous_category"] == "documents"
    assert payload["previous_id"] == "12"
    assert payload["category"] == "agent"
    assert payload["content"] == "Updated fact"
    assert payload["metadata"]["lifecycle_status"] == "active"
    assert payload["metadata"]["supersedes_id"] == "12"
    assert payload["metadata"]["created_by"] == "tester"
    assert payload["metadata"]["topic"] == "billing"
    assert payload["previous_metadata"]["lifecycle_status"] == "archived"
    assert payload["previous_metadata"]["archive_reason"] == "Corrected value"
    assert payload["previous_metadata"]["modified_by"] == "tester"
    assert "archived_at" in payload["previous_metadata"]

    assert body["memory"]["id"] == 42
    assert body["memory"]["category"] == "agent"
    assert body["memory"]["document"] == "Updated fact"
    assert body["previous"]["id"] == "12"
    assert body["previous"]["category"] == "documents"
    assert body["previous"]["status"] == "archived"
    assert body["previous"]["success"] is True


def test_backend_response_maps_404_and_502(monkeypatch):
    module = app(monkeypatch)

    not_found_json = httpx.Response(404, json={"detail": "Memory not found"})
    with pytest.raises(HTTPException) as exc_info:
        module.Backend._response(not_found_json)
    assert exc_info.value.status_code == 404
    assert exc_info.value.detail == "Memory not found"

    not_found_text = httpx.Response(404, text="not found")
    with pytest.raises(HTTPException) as exc_info:
        module.Backend._response(not_found_text)
    assert exc_info.value.status_code == 404
    assert exc_info.value.detail == "Memory not found"

    server_error = httpx.Response(500, json={"detail": "boom"})
    with pytest.raises(HTTPException) as exc_info:
        module.Backend._response(server_error)
    assert exc_info.value.status_code == 502


def test_supersede_and_update_propagate_404(monkeypatch):
    module = app(monkeypatch)
    module.service.backend = FakeBackend(missing_ids={"999"})
    headers = {"Authorization": "Bearer gateway-test"}

    with TestClient(module.app) as client:
        supersede_resp = client.post(
            "/v1/memories/supersede",
            headers=headers,
            json={
                "previous_category": "agent",
                "previous_id": "999",
                "content": "Replacement",
                "category": "agent",
            },
        )
        assert supersede_resp.status_code == 404
        assert supersede_resp.json()["detail"] == "Memory not found"

        patch_resp = client.patch(
            "/v1/memories/agent/999",
            headers=headers,
            json={"content": "Updated"},
        )
        assert patch_resp.status_code == 404

        archive_resp = client.post(
            "/v1/memories/agent/999/archive",
            headers=headers,
            json={"reason": "stale"},
        )
        assert archive_resp.status_code == 404

