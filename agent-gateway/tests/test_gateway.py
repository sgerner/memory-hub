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


class ExplainBackend(FakeBackend):
    def __init__(self, fail_multi: bool = False) -> None:
        super().__init__()
        self.fail_multi = fail_multi

    async def post(self, path: str, payload: dict) -> dict:
        self.calls.append((path, payload))
        if path == "/search-multi":
            if self.fail_multi:
                import httpx

                raise httpx.ConnectError("multi failed")
            item = {
                "id": "active-1",
                "category": "agent",
                "document": "active",
                "metadata": {},
                "score": 0.9,
                "distance": 0.2,
                "explanation": {
                    "matched_via": "hybrid",
                    "vector_score": 0.86,
                    "text_score": 1.0,
                    "recency_multiplier": 1.0,
                    "hybrid_score": 0.9,
                    "cross_encoder_score": None,
                    "ranked_by": "hybrid",
                },
            }
            response = {"results": [item]}
            if payload.get("explain"):
                response["explanation"] = {
                    "reranker_applied": False,
                    "lexical_timed_out": False,
                    "budget_timed_out": True,
                    "cache_hit": False,
                    "latency_ms": 14.2,
                }
            return response

        if path == "/search":
            category = payload["category"]
            item = {
                "id": f"{category}-1",
                "document": f"doc-{category}",
                "metadata": {},
                "score": 0.8 if category == "agent" else 0.7,
                "distance": 0.2,
                "explanation": {
                    "matched_via": "vector",
                    "vector_score": 0.86,
                    "text_score": 0.0,
                    "recency_multiplier": 1.0,
                    "hybrid_score": 0.62,
                    "cross_encoder_score": None,
                    "ranked_by": "hybrid",
                },
            }
            response = {"results": [item]}
            if payload.get("explain"):
                response["explanation"] = {
                    "reranker_applied": category == "agent",
                    "lexical_timed_out": category == "code",
                    "budget_timed_out": False,
                    "cache_hit": category == "agent",
                    "latency_ms": 12.5 if category == "agent" else 24.8,
                }
            return response

        return await super().post(path, payload)


def test_recall_explain_single_and_multi_category(monkeypatch):
    module = app(monkeypatch)
    backend = ExplainBackend()
    module.service.backend = backend
    headers = {"Authorization": "Bearer gateway-test"}

    with TestClient(module.app) as client:
        default_single = client.post(
            "/v1/recall",
            headers=headers,
            json={"query": "auth", "categories": ["agent"]},
        ).json()
        assert "explanation" not in default_single
        assert "explanation" not in default_single["results"][0]
        assert backend.calls[-1][1]["explain"] is False

        explained_single = client.post(
            "/v1/recall",
            headers=headers,
            json={"query": "auth", "categories": ["agent"], "explain": True},
        ).json()
        assert explained_single["explanation"]["reranker_applied"] is True
        assert explained_single["explanation"]["latency_ms"] == 12.5
        assert explained_single["results"][0]["explanation"]["matched_via"] == "vector"
        assert backend.calls[-1][1]["explain"] is True

        default_multi = client.post(
            "/v1/recall",
            headers=headers,
            json={"query": "auth", "categories": ["agent", "code"]},
        ).json()
        assert "explanation" not in default_multi
        assert "explanation" not in default_multi["results"][0]

        explained_multi = client.post(
            "/v1/recall",
            headers=headers,
            json={"query": "auth", "categories": ["agent", "code"], "explain": True},
        ).json()
        assert explained_multi["explanation"]["budget_timed_out"] is True
        assert explained_multi["results"][0]["explanation"]["matched_via"] == "hybrid"


def test_recall_fallback_aggregates_explanations(monkeypatch):
    module = app(monkeypatch)
    module.service.backend = ExplainBackend(fail_multi=True)
    headers = {"Authorization": "Bearer gateway-test"}

    with TestClient(module.app) as client:
        explained = client.post(
            "/v1/recall",
            headers=headers,
            json={"query": "auth", "categories": ["agent", "code"], "explain": True},
        ).json()
        assert explained["explanation"] == {
            "reranker_applied": True,
            "lexical_timed_out": True,
            "budget_timed_out": False,
            "cache_hit": False,
            "latency_ms": 24.8,
        }
        assert len(explained["results"]) == 2
        assert all("explanation" in item for item in explained["results"])

        default = client.post(
            "/v1/recall",
            headers=headers,
            json={"query": "auth", "categories": ["agent", "code"], "explain": False},
        ).json()
        assert "explanation" not in default
        assert all("explanation" not in item for item in default["results"])


def test_mcp_memory_recall_explain(monkeypatch):
    module = app(monkeypatch)
    module.service.backend = ExplainBackend()

    with TestClient(module.app) as client:
        headers = {
            "Authorization": "Bearer gateway-test",
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
        }
        res_explain = client.post(
            "/mcp",
            headers=headers,
            json={
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "memory_recall",
                    "arguments": {"query": "auth", "categories": ["agent", "code"], "explain": True},
                },
            },
        )
        assert res_explain.status_code == 200
        body = res_explain.json()
        structured = body["result"]["structuredContent"]
        assert structured["explanation"]["budget_timed_out"] is True
        assert structured["results"][0]["explanation"]["matched_via"] == "hybrid"

        res_default = client.post(
            "/mcp",
            headers=headers,
            json={
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {
                    "name": "memory_recall",
                    "arguments": {"query": "auth", "categories": ["agent", "code"]},
                },
            },
        )
        assert res_default.status_code == 200
        default_structured = res_default.json()["result"]["structuredContent"]
        assert "explanation" not in default_structured
        assert "explanation" not in default_structured["results"][0]
