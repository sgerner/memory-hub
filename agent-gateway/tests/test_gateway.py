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


class StarvationBackend:
    """Simulates a memorex-api backend with lifecycle pushdown where inactive rows outrank active rows."""

    def __init__(self, fail_multi: bool = False, legacy_ignore_filter: bool = False) -> None:
        self.calls: list[tuple[str, dict]] = []
        self.fail_multi = fail_multi
        self.legacy_ignore_filter = legacy_ignore_filter
        self.rows = [
            # Higher-ranked / newer inactive rows that would starve active rows without pushdown
            *(
                {
                    "id": f"inactive-{i}",
                    "category": "agent",
                    "document": f"superseded memory {i}",
                    "metadata": {"lifecycle_status": "archived" if i % 2 == 0 else "forgotten"},
                    "distance": 0.01 * i,
                    "score": 0.99 - 0.005 * i,
                }
                for i in range(1, 21)
            ),
            # Lower-ranked / older active rows (including missing and null lifecycle_status)
            {
                "id": "active-explicit-1",
                "category": "agent",
                "document": "active explicit 1",
                "metadata": {"lifecycle_status": "active"},
                "distance": 0.40,
                "score": 0.60,
            },
            {
                "id": "active-null-2",
                "category": "agent",
                "document": "active null status 2",
                "metadata": {"lifecycle_status": None},
                "distance": 0.45,
                "score": 0.55,
            },
            {
                "id": "active-missing-3",
                "category": "agent",
                "document": "active missing status 3",
                "metadata": {},
                "distance": 0.50,
                "score": 0.50,
            },
        ]

    @staticmethod
    def _is_active(row: dict) -> bool:
        status = row.get("metadata", {}).get("lifecycle_status")
        return status is None or status == "active"

    async def post(self, path: str, payload: dict) -> dict:
        self.calls.append((path, payload))
        if path == "/search-multi" and self.fail_multi:
            raise HTTPException(status_code=404, detail="Legacy backend")

        include_inactive = payload.get("include_inactive", True)
        rows = self.rows
        if not include_inactive and not self.legacy_ignore_filter:
            rows = [row for row in rows if self._is_active(row)]
        limit = int(payload.get("limit", 10))
        return {"results": rows[:limit]}

    async def get(self, path: str, params: dict | None = None) -> dict:
        params = params or {}
        self.calls.append((path, params))
        include_inactive = params.get("include_inactive", True)
        rows = self.rows
        if not include_inactive and not self.legacy_ignore_filter:
            rows = [row for row in rows if self._is_active(row)]
        offset = int(params.get("offset", 0))
        limit = int(params.get("limit", 50))
        return {"memories": rows[offset : offset + limit]}


def test_recall_and_list_forward_include_inactive_and_avoid_starvation(monkeypatch):
    module = app(monkeypatch)
    backend = StarvationBackend()
    module.service.backend = backend
    headers = {"Authorization": "Bearer gateway-test"}

    with TestClient(module.app) as client:
        # Single-category recall with include_inactive=False (default)
        single = client.post(
            "/v1/recall",
            headers=headers,
            json={"query": "deployment", "categories": ["agent"], "limit": 3},
        ).json()
        assert [row["id"] for row in single["results"]] == [
            "active-explicit-1",
            "active-null-2",
            "active-missing-3",
        ]
        assert backend.calls[-1] == (
            "/search",
            {
                "query": "deployment",
                "category": "agent",
                "limit": 9,
                "include_inactive": False,
                "metadata": None,
                "filters": None,
                "recency_decay": None,
            },
        )

        # Multi-category recall with include_inactive=False
        multi = client.post(
            "/v1/recall",
            headers=headers,
            json={"query": "deployment", "categories": ["agent", "code"], "limit": 3},
        ).json()
        assert [row["id"] for row in multi["results"]] == [
            "active-explicit-1",
            "active-null-2",
            "active-missing-3",
        ]
        assert backend.calls[-1][0] == "/search-multi"
        assert backend.calls[-1][1]["include_inactive"] is False

        # Control recall with include_inactive=True returns top inactive rows
        control = client.post(
            "/v1/recall",
            headers=headers,
            json={
                "query": "deployment",
                "categories": ["agent"],
                "limit": 3,
                "include_inactive": True,
            },
        ).json()
        assert [row["id"] for row in control["results"]] == [
            "inactive-1",
            "inactive-2",
            "inactive-3",
        ]
        assert backend.calls[-1][1]["include_inactive"] is True

        # Category listing with pagination under include_inactive=False
        page1 = client.get(
            "/v1/memories/agent?limit=2&offset=0&include_inactive=false", headers=headers
        ).json()
        page2 = client.get(
            "/v1/memories/agent?limit=2&offset=2&include_inactive=false", headers=headers
        ).json()
        assert [m["id"] for m in page1["memories"]] == ["active-explicit-1", "active-null-2"]
        assert [m["id"] for m in page2["memories"]] == ["active-missing-3"]
        assert backend.calls[-1] == (
            "/memories/agent",
            {"limit": 2, "offset": 2, "include_inactive": False},
        )

        # Category listing control with include_inactive=True
        all_rows = client.get(
            "/v1/memories/agent?limit=2&offset=0&include_inactive=true", headers=headers
        ).json()
        assert [m["id"] for m in all_rows["memories"]] == ["inactive-1", "inactive-2"]
        assert backend.calls[-1] == (
            "/memories/agent",
            {"limit": 2, "offset": 0, "include_inactive": True},
        )

        # Overview remains unfiltered so archived/forgotten counts are preserved
        overview = client.get("/v1/overview?sample_limit=25", headers=headers).json()
        overview_calls = [call for call in backend.calls[-5:] if call[0].startswith("/memories/")]
        assert all("include_inactive" not in params for _, params in overview_calls)
        assert overview["loaded_statuses"]["archived"] == 50
        assert overview["loaded_statuses"]["forgotten"] == 50
        assert overview["loaded_statuses"]["active"] == 15


def test_recall_fallback_forwards_include_inactive(monkeypatch):
    module = app(monkeypatch)
    backend = StarvationBackend(fail_multi=True)
    module.service.backend = backend
    headers = {"Authorization": "Bearer gateway-test"}

    with TestClient(module.app) as client:
        recalled = client.post(
            "/v1/recall",
            headers=headers,
            json={"query": "deployment", "categories": ["agent", "code"], "limit": 2},
        ).json()
        assert [row["id"] for row in recalled["results"]] == [
            "active-explicit-1",
            "active-explicit-1",
        ]
        fallback_calls = [payload for path, payload in backend.calls if path == "/search"]
        assert len(fallback_calls) == 2
        assert all(payload["include_inactive"] is False for payload in fallback_calls)


def test_gateway_defensive_filter_handles_legacy_backend_and_null_status(monkeypatch):
    module = app(monkeypatch)
    backend = StarvationBackend(legacy_ignore_filter=True)
    backend.rows = [
        {"id": "inactive-1", "category": "agent", "document": "old", "metadata": {"lifecycle_status": "archived"}, "distance": 0.1},
        {"id": "active-null", "category": "agent", "document": "worker", "metadata": {"lifecycle_status": None}, "distance": 0.2},
        {"id": "active-missing", "category": "agent", "document": "legacy", "metadata": {}, "distance": 0.3},
    ]
    module.service.backend = backend
    headers = {"Authorization": "Bearer gateway-test"}

    with TestClient(module.app) as client:
        recalled = client.post(
            "/v1/recall",
            headers=headers,
            json={"query": "worker", "categories": ["agent"], "limit": 5},
        ).json()
        assert [row["id"] for row in recalled["results"]] == ["active-null", "active-missing"]

        listed = client.get(
            "/v1/memories/agent?limit=5&offset=0&include_inactive=false", headers=headers
        ).json()
        assert [m["id"] for m in listed["memories"]] == ["active-null", "active-missing"]


def test_mcp_recall_and_list_avoid_starvation(monkeypatch):
    module = app(monkeypatch)
    backend = StarvationBackend()
    module.service.backend = backend

    with TestClient(module.app) as client:
        headers = {
            "Authorization": "Bearer gateway-test",
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
        }
        init_resp = client.post(
            "/mcp",
            headers=headers,
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {},
                    "clientInfo": {"name": "starvation-test", "version": "1"},
                },
            },
        )
        assert init_resp.status_code == 200

        recall_active = client.post(
            "/mcp",
            headers=headers,
            json={
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "memory_recall",
                    "arguments": {"query": "deployment", "categories": ["agent"], "limit": 3, "include_inactive": False},
                },
            },
        ).json()
        recall_active_ids = [r["id"] for r in recall_active["result"]["structuredContent"]["results"]]
        assert recall_active_ids == ["active-explicit-1", "active-null-2", "active-missing-3"]

        recall_inactive = client.post(
            "/mcp",
            headers=headers,
            json={
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "memory_recall",
                    "arguments": {"query": "deployment", "categories": ["agent"], "limit": 2, "include_inactive": True},
                },
            },
        ).json()
        recall_inactive_ids = [r["id"] for r in recall_inactive["result"]["structuredContent"]["results"]]
        assert recall_inactive_ids == ["inactive-1", "inactive-2"]

        list_active = client.post(
            "/mcp",
            headers=headers,
            json={
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {
                    "name": "memory_list",
                    "arguments": {"category": "agent", "limit": 3, "offset": 0, "include_inactive": False},
                },
            },
        ).json()
        list_active_ids = [m["id"] for m in list_active["result"]["structuredContent"]["memories"]]
        assert list_active_ids == ["active-explicit-1", "active-null-2", "active-missing-3"]

        list_inactive = client.post(
            "/mcp",
            headers=headers,
            json={
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {
                    "name": "memory_list",
                    "arguments": {"category": "agent", "limit": 2, "offset": 0, "include_inactive": True},
                },
            },
        ).json()
        list_inactive_ids = [m["id"] for m in list_inactive["result"]["structuredContent"]["memories"]]
        assert list_inactive_ids == ["inactive-1", "inactive-2"]


def test_rank_partial_and_outage(monkeypatch):
    from fastapi import HTTPException
    module = app(monkeypatch)
    headers = {"Authorization": "Bearer gateway-test"}
    rows = [{"id": str(i), "category": "agent", "score": i, "cross_encoder_score": -i} for i in (1, 2)]
    result = {"results": rows}

    class Backend(FakeBackend):
        async def post(self, path, payload):
            if result:
                return result
            raise HTTPException(502, "failed")

    module.service.backend = Backend()
    with TestClient(module.app) as client:
        def recall(categories):
            return client.post("/v1/recall", headers=headers, json={"query": "test", "categories": categories})
        for categories in (["agent"], ["agent", "code"]):
            assert recall(categories).json()["results"] == rows
        result.update(failed_categories=["code"])
        partial = recall(["agent", "code"]).json()
        assert partial["partial"] and partial["searched_categories"] == ["agent"]
        result.update(timed_out_categories=["agent"])
        assert recall(["agent", "code"]).status_code == 503
        result.clear()
        for categories in (["agent"], ["agent", "code"]):
            assert recall(categories).status_code == 503


def test_profiles_project_and_compact_budget(monkeypatch):
    module = app(monkeypatch)
    headers = {"Authorization": "Bearer gateway-test"}

    class Mixed(FakeBackend):
        async def post(self, path, payload):
            self.calls.append((path, payload))
            return {"results": [
                {"id": 1, "category": "agent", "metadata": {"project": "other", "enrichment_project": "demo"}},
                {"id": 2, "category": "emails", "metadata": {"project": "demo"}, "document": "private"},
                *[{"id": i, "category": "agent", "metadata": {"repo": "Owner/Demo", "summary": "a" * 900},
                   "document": "raw" * 4000} for i in (3, 4)],
                {"id": 5, "category": "agent", "metadata": {"enrichment_project": "demo"}, "document": "helpful"},
            ]}

    backend = module.service.backend = Mixed()
    with TestClient(module.app) as client:
        def recall(**options):
            return client.post("/v1/recall", json={"query": "test", **options}, headers=headers)
        result = recall(profile="coding", project="demo", compact=True)
        assert result.status_code == 200
        assert backend.calls[-1][1]["project"] == "demo"
        assert backend.calls[-1][1]["categories"] == ["agent", "code"]
        assert result.json()["results"] == [
            {"id": 3, "category": "agent", "summary": "a" * 259 + "…"},
            {"id": 5, "category": "agent", "summary": "helpful"},
        ]
        assert len(result.content) < 500
        assert recall(profile="coding", project="different/demo").json()["results"] == []
        assert recall(profile="email").json()["searched_categories"] == ["emails"]
        assert recall(profile="personal").json()["searched_categories"] == ["agent", "emails", "documents", "obsidian"]
        assert recall(profile="personal", categories=["code"]).json()["searched_categories"] == ["code"]
        for bad in ({"categories": []}, {"profile": "typo"}, {"project": " "}):
            assert recall(**bad).status_code == 422
        monkeypatch.setattr(module, "DEFAULT_CATEGORIES", ["agent"])
        assert recall(profile="email").status_code == 422
        assert recall(profile="personal").json()["searched_categories"] == ["agent"]


def test_gateway_allowlist_cannot_be_widened(monkeypatch):
    monkeypatch.setenv("MEMORY_GATEWAY_CATEGORIES", "emails")
    module = app(monkeypatch)
    headers = {"Authorization": "Bearer gateway-test"}
    with TestClient(module.app, headers=headers) as client:
        for payload in ({"profile": "coding"}, {"profile": "email", "categories": ["code"]}):
            assert client.post("/v1/recall", json={"query": "x", **payload}).status_code == 422
        assert client.get("/v1/memories/agent/1").status_code == 422
        assert client.post("/v1/memories", json={"content": "x"}).status_code == 422
        assert not module.service.backend.calls
        result = client.post("/v1/recall", json={"query": "x", "profile": "all"})
        assert result.json()["searched_categories"] == ["emails"]


def test_compact_dedup_uses_visible_summary_and_project(monkeypatch):
    module = app(monkeypatch)
    class Repeated(FakeBackend):
        async def post(self, path, payload):
            return {"results": [
                {"id": i, "document": text, "metadata": {"project": project, "summary": summary}}
                for i, (project, text, summary) in enumerate([
                    ("A", "same", "first"), ("A", "same", "second"),
                    ("A", "different", " first "), ("B", "same", "first")])
            ]}

    module.service.backend = Repeated()
    with TestClient(module.app, headers={"Authorization": "Bearer gateway-test"}) as client:
        for compact, expected in ((True, [0, 1, 3]), (False, [0, 1, 2, 3])):
            result = client.post("/v1/recall", json={"query": "x", "compact": compact, "categories": ["agent"]})
            assert [row["id"] for row in result.json()["results"]] == expected


def test_httpx_legacy_fallback_and_memory_id_validation(monkeypatch):
    import asyncio
    import httpx
    import pytest
    from fastapi import HTTPException

    module = app(monkeypatch)

    class Legacy(FakeBackend):
        async def post(self, path, payload):
            if path == "/search-multi":
                httpx.Response(404, request=httpx.Request("POST", "https://example.invalid")).raise_for_status()
            return await super().post(path, payload)

    module.service.backend = Legacy()
    result = asyncio.run(module.memory_recall("test", categories=["agent", "code"]))
    assert [row["category"] for row in result["results"]] == ["agent", "code"]
    with pytest.raises(HTTPException) as exc:
        asyncio.run(module.memory_get("code", "invalid/id"))
    assert exc.value.status_code == 422
