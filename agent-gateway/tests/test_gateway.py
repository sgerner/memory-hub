import importlib

from fastapi.testclient import TestClient


class FakeBackend:
    def __init__(self, next_id: str | int = "new-1") -> None:
        self.calls: list[tuple[str, dict]] = []
        self.next_id = next_id

    async def post(self, path: str, payload: dict) -> dict:
        self.calls.append((path, payload))
        if path == "/remember":
            return {
                "memory": {
                    "id": self.next_id,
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


def test_supersede_records_bidirectional_links_and_casts_int_id(monkeypatch):
    module = app(monkeypatch)
    backend = FakeBackend(next_id=42)
    module.service.backend = backend
    headers = {"Authorization": "Bearer gateway-test"}

    with TestClient(module.app) as client:
        response = client.post(
            "/v1/memories/supersede",
            headers=headers,
            json={
                "previous_category": "documents",
                "previous_id": "17",
                "category": "agent",
                "content": "Updated deployment rule",
                "kind": "decision",
                "source_agent": "codex",
                "reason": "Replaced outdated document rule",
            },
        )
        assert response.status_code == 200
        body = response.json()

        assert body["memory"]["id"] == 42
        assert body["memory"]["category"] == "agent"
        assert body["memory"]["metadata"]["supersedes_id"] == "17"
        assert body["memory"]["metadata"]["supersedes_category"] == "documents"
        assert body["previous"]["category"] == "documents"
        assert body["previous"]["id"] == "17"
        assert body["previous"]["status"] == "archived"

    assert len(backend.calls) == 2
    remember_path, remember_payload = backend.calls[0]
    update_path, update_payload = backend.calls[1]

    assert remember_path == "/remember"
    assert remember_payload["category"] == "agent"
    assert remember_payload["metadata"]["supersedes_id"] == "17"
    assert remember_payload["metadata"]["supersedes_category"] == "documents"

    assert update_path == "/update"
    assert update_payload["category"] == "documents"
    assert update_payload["id"] == "17"
    assert update_payload["metadata"]["lifecycle_status"] == "archived"
    assert update_payload["metadata"]["superseded_by_id"] == "42"
    assert isinstance(update_payload["metadata"]["superseded_by_id"], str)
    assert update_payload["metadata"]["superseded_by_category"] == "agent"
    assert update_payload["metadata"]["archive_reason"] == "Replaced outdated document rule"
    assert update_payload["metadata"]["modified_by"] == "codex"


def test_managed_supersede_metadata_keys_are_rejected(monkeypatch):
    module = app(monkeypatch)
    headers = {"Authorization": "Bearer gateway-test"}

    with TestClient(module.app) as client:
        for key in ("supersedes_id", "supersedes_category", "superseded_by_id", "superseded_by_category"):
            store_res = client.post(
                "/v1/memories",
                headers=headers,
                json={"content": "attempt spoof", "metadata": {key: "spoofed"}},
            )
            assert store_res.status_code == 422

            patch_res = client.patch(
                "/v1/memories/agent/12",
                headers=headers,
                json={"metadata": {key: "spoofed"}},
            )
            assert patch_res.status_code == 422

            supersede_res = client.post(
                "/v1/memories/supersede",
                headers=headers,
                json={
                    "previous_category": "agent",
                    "previous_id": "12",
                    "content": "attempt spoof",
                    "metadata": {key: "spoofed"},
                },
            )
            assert supersede_res.status_code == 422

