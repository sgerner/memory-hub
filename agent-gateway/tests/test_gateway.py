import asyncio
import importlib

import pytest
from fastapi import HTTPException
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
        if path == "/memories/agent/42":
            return {
                "memory": {
                    "id": "42",
                    "document": "numeric memory details",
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


@pytest.mark.parametrize(
    "valid_id",
    ["42", "recent-1", "mem_123", "A", "a" * 128],
)
def test_validate_memory_id_accepts_valid_ids(monkeypatch, valid_id):
    module = app(monkeypatch)
    assert module.validate_memory_id(valid_id) == valid_id
    assert module.require_memory_id(valid_id) == valid_id


@pytest.mark.parametrize(
    "invalid_id",
    [
        "",
        ".",
        "..",
        "../emails/42",
        "../../health",
        "42?limit=1",
        "42#frag",
        "42%2f43",
        "%2f",
        "a\\b",
        "42 bad",
        "42\n",
        "a" * 129,
    ],
)
def test_validate_memory_id_rejects_malformed_ids(monkeypatch, invalid_id):
    module = app(monkeypatch)
    with pytest.raises(ValueError):
        module.validate_memory_id(invalid_id)
    with pytest.raises(HTTPException) as exc_info:
        module.require_memory_id(invalid_id)
    assert exc_info.value.status_code == 422


def test_rest_get_memory_rejects_traversal_and_allows_valid_ids(monkeypatch):
    module = app(monkeypatch)
    headers = {"Authorization": "Bearer gateway-test"}

    with TestClient(module.app) as client:
        for encoded_id in [
            "42%3Flimit=1",
            "42%23frag",
            "42%25",
            "42%20bad",
            "..%5Cemails%5C42",
        ]:
            resp = client.get(f"/v1/memories/agent/{encoded_id}", headers=headers)
            assert resp.status_code == 422, f"Expected 422 for {encoded_id}, got {resp.status_code}"

        for encoded_slash_id in [
            "..%2Femails%2F42",
            "..%2F..%2Fhealth",
            "%252f",
            "%2e%2e",
            "%2e",
        ]:
            resp = client.get(f"/v1/memories/agent/{encoded_slash_id}", headers=headers)
            assert resp.status_code in (404, 422), (
                f"Expected 404 or 422 for {encoded_slash_id}, got {resp.status_code}"
            )

        assert module.service.backend.calls == []

        numeric = client.get("/v1/memories/agent/42", headers=headers)
        assert numeric.status_code == 200
        assert numeric.json()["id"] == "42"
        assert numeric.json()["document"] == "numeric memory details"

        slug = client.get("/v1/memories/agent/recent-1", headers=headers)
        assert slug.status_code == 200
        assert slug.json()["id"] == "recent-1"
        assert slug.json()["document"] == "recent details"

        assert [path for path, _ in module.service.backend.calls] == [
            "/memories/agent/42",
            "/memories/agent/recent-1",
        ]


def test_mcp_memory_get_rejects_traversal_and_allows_valid_ids(monkeypatch):
    monkeypatch.setenv("MEMORY_CATEGORIES", "agent")
    module = app(monkeypatch)
    headers = {
        "Authorization": "Bearer gateway-test",
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
    }

    with TestClient(module.app) as client:
        for idx, bad_id in enumerate(
            [
                "../emails/42",
                "../../health",
                "42?limit=1",
                "42#frag",
                ".",
                "..",
                "%2f",
                "",
            ],
            start=10,
        ):
            resp = client.post(
                "/mcp",
                headers=headers,
                json={
                    "jsonrpc": "2.0",
                    "id": idx,
                    "method": "tools/call",
                    "params": {
                        "name": "memory_get",
                        "arguments": {"category": "agent", "memory_id": bad_id},
                    },
                },
            )
            assert resp.status_code == 200
            body = resp.json()
            assert body["result"]["isError"] is True
            assert "422" in body["result"]["content"][0]["text"]

        assert module.service.backend.calls == []

        for idx, (valid_id, expected_doc) in enumerate(
            [("42", "numeric memory details"), ("recent-1", "recent details")],
            start=50,
        ):
            resp = client.post(
                "/mcp",
                headers=headers,
                json={
                    "jsonrpc": "2.0",
                    "id": idx,
                    "method": "tools/call",
                    "params": {
                        "name": "memory_get",
                        "arguments": {"category": "agent", "memory_id": valid_id},
                    },
                },
            )
            assert resp.status_code == 200
            body = resp.json()
            assert body["result"].get("isError") is not True
            assert expected_doc in body["result"]["content"][0]["text"]

        assert [path for path, _ in module.service.backend.calls] == [
            "/memories/agent/42",
            "/memories/agent/recent-1",
        ]


def test_other_endpoints_reject_invalid_memory_id(monkeypatch):
    module = app(monkeypatch)
    headers = {"Authorization": "Bearer gateway-test"}
    admin_headers = {"Authorization": "Bearer admin-test"}

    with TestClient(module.app) as client:
        assert (
            client.patch(
                "/v1/memories/agent/42%3Flimit=1",
                headers=headers,
                json={"content": "updated"},
            ).status_code
            == 422
        )
        assert (
            client.post(
                "/v1/memories/agent/42%3Flimit=1/archive",
                headers=headers,
                json={"reason": "stale"},
            ).status_code
            == 422
        )
        assert (
            client.post(
                "/v1/memories/agent/42%23frag/forget",
                headers=headers,
                json={"reason": "wrong"},
            ).status_code
            == 422
        )
        assert (
            client.post(
                "/v1/memories/supersede",
                headers=headers,
                json={
                    "previous_category": "agent",
                    "previous_id": "../emails/42",
                    "content": "new",
                },
            ).status_code
            == 422
        )
        assert (
            client.delete(
                "/v1/memories/agent/42%23frag",
                headers=admin_headers,
            ).status_code
            == 422
        )

    assert module.service.backend.calls == []


def test_service_get_memory_validates_directly(monkeypatch):
    module = app(monkeypatch)

    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(module.service.get_memory("agent", "../emails/42"))
    assert exc_info.value.status_code == 422
    assert module.service.backend.calls == []
