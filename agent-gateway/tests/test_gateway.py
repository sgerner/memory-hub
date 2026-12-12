import importlib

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


def _mcp_headers() -> dict[str, str]:
    return {
        "Authorization": "Bearer gateway-test",
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
    }


def _mcp_call(client: TestClient, method: str, params: dict, request_id: int = 1) -> dict:
    response = client.post(
        "/mcp",
        headers=_mcp_headers(),
        json={"jsonrpc": "2.0", "id": request_id, "method": method, "params": params},
    )
    assert response.status_code == 200
    return response.json()


def test_mcp_memory_recall_schema_and_forwarding(monkeypatch):
    module = app(monkeypatch)

    with TestClient(module.app) as client:
        tools_body = _mcp_call(client, "tools/list", {}, request_id=1)
        recall_tool = next(
            tool for tool in tools_body["result"]["tools"] if tool["name"] == "memory_recall"
        )
        props = recall_tool["inputSchema"]["properties"]
        assert "filters" in props
        assert "recency_decay" in props
        assert props["limit"]["default"] == 5

        single = _mcp_call(
            client,
            "tools/call",
            {
                "name": "memory_recall",
                "arguments": {
                    "query": "deploy",
                    "categories": ["agent"],
                    "filters": [
                        {"key": "project", "op": "IN", "value": "alpha"},
                        {"key": "priority", "op": ">=", "value": 2},
                    ],
                    "recency_decay": 7.5,
                },
            },
            request_id=2,
        )
        assert not single["result"].get("isError")
        path, payload = module.service.backend.calls[-1]
        assert path == "/search"
        assert payload["category"] == "agent"
        assert payload["limit"] == 15
        assert payload["recency_decay"] == 7.5
        assert payload["filters"] == [
            {"key": "project", "op": "in", "value": "alpha"},
            {"key": "priority", "op": ">=", "value": 2},
        ]

        multi = _mcp_call(
            client,
            "tools/call",
            {
                "name": "memory_recall",
                "arguments": {
                    "query": "deploy",
                    "categories": ["emails", "code"],
                    "filters": [{"key": "project", "op": "CONTAINS", "value": "beta"}],
                    "recency_decay": 14,
                },
            },
            request_id=3,
        )
        assert not multi["result"].get("isError")
        path, payload = module.service.backend.calls[-1]
        assert path == "/search-multi"
        assert payload["categories"] == ["emails", "code"]
        assert payload["limit"] == 15
        assert payload["recency_decay"] == 14.0
        assert payload["filters"] == [{"key": "project", "op": "contains", "value": "beta"}]


def test_recall_validation_parity_rest_and_mcp(monkeypatch):
    module = app(monkeypatch)
    rest_headers = {"Authorization": "Bearer gateway-test"}

    invalid_cases = [
        {"query": "deploy", "filters": [{"key": "lifecycle_status", "op": "=", "value": "forgotten"}]},
        {"query": "deploy", "filters": [{"key": "created_by", "op": "=", "value": "agent"}]},
        {"query": "deploy", "filters": [{"key": "BadKey", "op": "=", "value": "alpha"}]},
        {"query": "deploy", "filters": [{"key": "project", "value": "alpha"}]},
        {"query": "deploy", "filters": [{"key": "project", "op": "INVALID_OP", "value": "alpha"}]},
        {"query": "deploy", "filters": [{"key": "project", "op": "in", "value": ["alpha"]}]},
        {"query": "deploy", "recency_decay": 0},
        {"query": "deploy", "recency_decay": -2.5},
    ]

    with TestClient(module.app) as client:
        for index, case in enumerate(invalid_cases, start=1):
            module.service.backend.calls.clear()
            rest_response = client.post("/v1/recall", headers=rest_headers, json=case)
            assert rest_response.status_code == 422, f"REST should reject {case}"
            assert module.service.backend.calls == []

            mcp_response = _mcp_call(
                client,
                "tools/call",
                {"name": "memory_recall", "arguments": case},
                request_id=index,
            )
            is_error = "error" in mcp_response or bool(
                mcp_response.get("result", {}).get("isError")
            )
            assert is_error, f"MCP should reject {case}: {mcp_response}"
            assert module.service.backend.calls == []


def test_rest_recall_normalizes_filters_and_preserves_transient_fallback(monkeypatch):
    import httpx

    module = app(monkeypatch)
    headers = {"Authorization": "Bearer gateway-test"}

    with TestClient(module.app) as client:
        response = client.post(
            "/v1/recall",
            headers=headers,
            json={
                "query": "deploy",
                "categories": ["agent"],
                "filters": [{"key": "project", "op": "CONTAINS", "value": "hub"}],
                "recency_decay": 30,
            },
        )
        assert response.status_code == 200
        path, payload = module.service.backend.calls[-1]
        assert path == "/search"
        assert payload["limit"] == 15
        assert payload["filters"] == [{"key": "project", "op": "contains", "value": "hub"}]
        assert payload["recency_decay"] == 30.0

        async def failing_post(_path: str, _payload: dict) -> dict:
            raise httpx.ConnectError("backend unavailable")

        module.service.backend.post = failing_post
        fallback = client.post(
            "/v1/recall",
            headers=headers,
            json={"query": "deploy", "categories": ["agent"]},
        )
        assert fallback.status_code == 200
        assert fallback.json() == {"results": [], "searched_categories": ["agent"]}

