import asyncio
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
        if path.startswith("/memories/") and path.endswith("/history"):
            raise HTTPException(status_code=404, detail="Not Found")
        if path == "/memories/agent/42":
            return {"memory": {"id": "42", "document": "numeric memory details", "metadata": {"lifecycle_status": "active"}}}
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


def test_recall_explicit_lifecycle_status_filter_skips_inactive_post_filter(monkeypatch):
    module = app(monkeypatch)
    headers = {"Authorization": "Bearer gateway-test"}
    old_ts = str(int(module.time.time()) - (30 * 86400))

    superseded_row = {
        "id": "sup-1",
        "document": "Old architecture decision",
        "score": 0.91,
        "metadata": {
            "lifecycle_status": "archived",
            "superseded_by_id": "new-1",
            "project": "memory-hub",
        },
    }
    archived_row = {
        "id": "arch-1",
        "document": "Manually archived note",
        "score": 0.85,
        "metadata": {
            "lifecycle_status": "archived",
            "project": "memory-hub",
        },
    }
    expired_row = {
        "id": "exp-1",
        "document": "Expired ephemeral scratchpad",
        "score": 0.80,
        "metadata": {
            "lifecycle_status": "active",
            "retention": "ephemeral",
            "created_at": old_ts,
            "project": "memory-hub",
        },
    }

    async def fake_post(path, payload):
        module.service.backend.calls.append((path, payload))
        if path == "/search":
            return {"results": [superseded_row, archived_row, expired_row]}
        raise AssertionError(f"Unexpected path: {path}")

    monkeypatch.setattr(module.service.backend, "post", fake_post)

    with TestClient(module.app) as client:
        # Without an explicit lifecycle_status filter and include_inactive=False, inactive rows are dropped
        default_resp = client.post(
            "/v1/recall",
            headers=headers,
            json={"query": "architecture", "categories": ["agent"], "explain": True},
        )
        assert default_resp.status_code == 200
        default_body = default_resp.json()
        assert default_body["results"] == []
        assert default_body["explanation"]["dropped"]["inactive"] == 3

        # With metadata={"lifecycle_status": "superseded"}, inactive rows are NOT dropped in post-filtering
        meta_resp = client.post(
            "/v1/recall",
            headers=headers,
            json={
                "query": "architecture",
                "categories": ["agent"],
                "metadata": {"lifecycle_status": "superseded"},
                "explain": True,
            },
        )
        assert meta_resp.status_code == 200
        meta_body = meta_resp.json()
        assert [row["id"] for row in meta_body["results"]] == ["sup-1", "arch-1", "exp-1"]
        assert meta_body["results"][0]["lifecycle_status"] == "superseded"
        assert meta_body["results"][1]["lifecycle_status"] == "archived"
        assert meta_body["results"][2]["lifecycle_status"] == "expired"
        assert meta_body["explanation"]["dropped"]["inactive"] == 0

        # With structured filters on lifecycle_status (op="in"), inactive rows are NOT dropped
        in_resp = client.post(
            "/v1/recall",
            headers=headers,
            json={
                "query": "architecture",
                "categories": ["agent"],
                "filters": [{"key": "lifecycle_status", "op": "in", "value": ["archived", "superseded"]}],
                "explain": True,
            },
        )
        assert in_resp.status_code == 200
        in_body = in_resp.json()
        assert [row["id"] for row in in_body["results"]] == ["sup-1", "arch-1", "exp-1"]
        assert in_body["explanation"]["dropped"]["inactive"] == 0

        # With structured filters on lifecycle_status (op="!="), inactive rows are NOT dropped
        neq_resp = client.post(
            "/v1/recall",
            headers=headers,
            json={
                "query": "architecture",
                "categories": ["agent"],
                "filters": [{"key": "lifecycle_status", "op": "!=", "value": "forgotten"}],
                "explain": True,
            },
        )
        assert neq_resp.status_code == 200
        neq_body = neq_resp.json()
        assert [row["id"] for row in neq_body["results"]] == ["sup-1", "arch-1", "exp-1"]
        assert neq_body["explanation"]["dropped"]["inactive"] == 0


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

        assert (
            client.post(
                "/v1/memories/agent/archived-1/restore",
                json={"reason": "needed again"},
            ).status_code
            == 401
        )

        restored = client.post(
            "/v1/memories/agent/archived-1/restore",
            headers=headers,
            json={"reason": "needed again", "source_agent": "dashboard"},
        )
        assert restored.status_code == 200
        restored_body = restored.json()
        assert restored_body["category"] == "agent"
        assert restored_body["id"] == "archived-1"
        assert restored_body["status"] == "active"

        update_path, update_payload = module.service.backend.calls[-1]
        assert update_path == "/update"
        assert update_payload["category"] == "agent"
        assert update_payload["id"] == "archived-1"
        assert update_payload["metadata"]["lifecycle_status"] == "active"
        assert update_payload["metadata"]["restore_reason"] == "needed again"
        assert update_payload["metadata"]["restored_by"] == "dashboard"
        assert update_payload["metadata"]["modified_by"] == "dashboard"
        assert update_payload["metadata"]["restored_at"]

        for protected_key in (
            "archive_reason",
            "restore_reason",
            "restored_at",
            "archived_by",
            "forgotten_by",
            "restored_by",
            "modified_at",
        ):
            rejected = client.patch(
                "/v1/memories/agent/recent-1",
                headers=headers,
                json={"metadata": {protected_key: "tampered"}},
            )
            assert rejected.status_code == 422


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
        assert "memory_recent" in tools.text
        assert "memory_get" in tools.text
        assert "memory_overview" in tools.text
        assert "memory_queue_status" in tools.text
        assert "memory_forget" in tools.text
        assert "memory_restore" in tools.text


def test_overview_fetches_categories_concurrently_with_bounded_semaphore(monkeypatch):
    module = app(monkeypatch)
    headers = {"Authorization": "Bearer gateway-test"}

    class DelayedBackend:
        def __init__(self, delay: float = 0.05) -> None:
            self.delay = delay
            self.in_flight = 0
            self.max_in_flight = 0

        async def get(self, path: str, params: dict | None = None) -> dict:
            self.in_flight += 1
            self.max_in_flight = max(self.max_in_flight, self.in_flight)
            try:
                await asyncio.sleep(self.delay)
                category = path.rsplit("/", 1)[-1]
                return {
                    "memories": [
                        {"id": f"{category}-1", "document": "doc", "metadata": {}},
                    ]
                }
            finally:
                self.in_flight -= 1

    backend = DelayedBackend(delay=0.05)
    module.service.backend = backend

    with TestClient(module.app) as client:
        response = client.get("/v1/overview?sample_limit=5", headers=headers)
        assert response.status_code == 200
        payload = response.json()
        assert list(payload["categories"].keys()) == module.DEFAULT_CATEGORIES
        assert backend.max_in_flight > 1
        assert backend.max_in_flight == len(module.DEFAULT_CATEGORIES)
        assert payload["loaded_statuses"] == {"active": len(module.DEFAULT_CATEGORIES)}

        many_categories = [f"cat_{index}" for index in range(12)]
        monkeypatch.setattr(module, "DEFAULT_CATEGORIES", many_categories)
        backend.max_in_flight = 0

        bounded_response = client.get("/v1/overview?sample_limit=5", headers=headers)
        assert bounded_response.status_code == 200
        bounded_payload = bounded_response.json()
        assert list(bounded_payload["categories"].keys()) == many_categories
        assert 1 < backend.max_in_flight <= module.OVERVIEW_CONCURRENCY_LIMIT


def test_overview_partial_failure_preserves_healthy_categories_and_order(monkeypatch):
    module = app(monkeypatch)
    headers = {"Authorization": "Bearer gateway-test"}

    class PartiallyFailingBackend:
        async def get(self, path: str, params: dict | None = None) -> dict:
            category = path.rsplit("/", 1)[-1]
            if category == "emails":
                raise HTTPException(status_code=502, detail="Memory backend error (500)")
            if category == "documents":
                raise httpx.ConnectError("Connection refused")
            return {
                "memories": [
                    {"id": f"{category}-active", "document": "active", "metadata": {}},
                    {
                        "id": f"{category}-archived",
                        "document": "archived",
                        "metadata": {"lifecycle_status": "archived"},
                    },
                ]
            }

    module.service.backend = PartiallyFailingBackend()

    with TestClient(module.app) as client:
        response = client.get("/v1/overview?sample_limit=10", headers=headers)
        assert response.status_code == 200
        payload = response.json()

        assert list(payload["categories"].keys()) == module.DEFAULT_CATEGORIES
        assert payload["categories"]["emails"] == {
            "memories": [],
            "loaded": 0,
            "error": "unavailable",
        }
        assert payload["categories"]["documents"] == {
            "memories": [],
            "loaded": 0,
            "error": "unavailable",
        }
        for healthy in ("agent", "obsidian", "code"):
            entry = payload["categories"][healthy]
            assert "error" not in entry
            assert entry["loaded"] == 2
            assert [m["category"] for m in entry["memories"]] == [healthy, healthy]
        assert payload["loaded_statuses"] == {"active": 3, "archived": 3}


def test_overview_empty_categories_and_unexpected_errors(monkeypatch):
    module = app(monkeypatch)
    headers = {"Authorization": "Bearer gateway-test"}

    monkeypatch.setattr(module, "DEFAULT_CATEGORIES", [])
    with TestClient(module.app) as client:
        response = client.get("/v1/overview", headers=headers)
        assert response.status_code == 200
        payload = response.json()
        assert payload["categories"] == {}
        assert payload["loaded_statuses"] == {}

    class UnexpectedErrorBackend:
        async def get(self, path: str, params: dict | None = None) -> dict:
            raise RuntimeError("unexpected failure")

    monkeypatch.setattr(module, "DEFAULT_CATEGORIES", ["agent"])
    module.service.backend = UnexpectedErrorBackend()
    with pytest.raises(RuntimeError, match="unexpected failure"):
        asyncio.run(module.service.overview(sample_limit=5))
class ExplainBackend(FakeBackend):
    def __init__(self, fail_multi: bool = False) -> None:
        super().__init__()
        self.fail_multi = fail_multi

    async def post(self, path: str, payload: dict) -> dict:
        self.calls.append((path, payload))
        if path == "/search-multi":
            if self.fail_multi:
                from fastapi import HTTPException

                raise HTTPException(404, "Not found")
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
        assert not backend.calls[-1][1].get("explain")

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
            "embedding_fallback": False,
            "latency_ms": 24.8,
            "scope": {
                "profile": "all",
                "categories": ["agent", "code"],
                "project": None,
                "include_inactive": False,
                "compact": False,
                "limit": 5,
                "candidate_limit": 10,
                "metadata": None,
                "filters": None,
                "recency_decay": None,
                "min_score": None,
            },
            "dropped": {
                "category_excluded": 0,
                "inactive": 0,
                "project_mismatch": 0,
                "below_min_score": 0,
                "duplicate_summary": 0,
                "limit_trimmed": 0,
            },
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


def test_recall_explain_scope_and_drop_counts_single_multi_and_fallback(monkeypatch):
    module = app(monkeypatch)
    headers = {"Authorization": "Bearer gateway-test"}

    class DropCountingBackend(FakeBackend):
        def __init__(self, *, fail_multi: bool = False, include_backend_explanation: bool = True) -> None:
            super().__init__()
            self.fail_multi = fail_multi
            self.include_backend_explanation = include_backend_explanation

        async def post(self, path: str, payload: dict) -> dict:
            self.calls.append((path, payload))
            if path == "/search-multi":
                if self.fail_multi:
                    raise HTTPException(404, "Not found")
                response: dict = {
                    "results": [
                        # Excluded because "emails" was not requested in searched categories
                        {
                            "id": "excluded-cat-1",
                            "category": "emails",
                            "document": "email hit",
                            "metadata": {"project": "memory-hub"},
                            "score": 0.99,
                        },
                        # Inactive row
                        {
                            "id": "inactive-1",
                            "category": "agent",
                            "document": "archived note",
                            "metadata": {"project": "memory-hub", "lifecycle_status": "archived"},
                            "score": 0.98,
                        },
                        # Project mismatch
                        {
                            "id": "other-proj-1",
                            "category": "agent",
                            "document": "other repo note",
                            "metadata": {"project": "other-repo"},
                            "score": 0.97,
                        },
                        # Kept #1
                        {
                            "id": "keep-1",
                            "category": "agent",
                            "document": "Deploy checklist for memory-hub",
                            "metadata": {"project": "memory-hub"},
                            "score": 0.96,
                        },
                        # Duplicate agent summary in compact mode
                        {
                            "id": "dup-1",
                            "category": "agent",
                            "document": "Deploy checklist for memory-hub",
                            "metadata": {"project": "memory-hub"},
                            "score": 0.95,
                        },
                        # Kept #2 (fills limit=2)
                        {
                            "id": "keep-2",
                            "category": "code",
                            "document": "gateway main.py",
                            "metadata": {"repo": "sgerner/memory-hub"},
                            "score": 0.94,
                        },
                        # Beyond limit=2: valid hit -> limit_trimmed
                        {
                            "id": "trimmed-1",
                            "category": "agent",
                            "document": "Another unique note",
                            "metadata": {"project": "memory-hub"},
                            "score": 0.93,
                        },
                        # Beyond limit=2: inactive -> counted as inactive, not limit_trimmed
                        {
                            "id": "inactive-after-limit",
                            "category": "agent",
                            "document": "forgotten note",
                            "metadata": {"project": "memory-hub", "lifecycle_status": "forgotten"},
                            "score": 0.92,
                        },
                        # Beyond limit=2: project mismatch -> counted as project_mismatch
                        {
                            "id": "mismatch-after-limit",
                            "category": "code",
                            "document": "other repo code",
                            "metadata": {"repo": "org/elsewhere"},
                            "score": 0.91,
                        },
                        # Beyond limit=2: duplicate of keep-1 -> counted as duplicate_summary
                        {
                            "id": "dup-after-limit",
                            "category": "agent",
                            "document": "Deploy checklist for memory-hub",
                            "metadata": {"project": "memory-hub"},
                            "score": 0.90,
                        },
                        # Beyond limit=2: valid hit -> limit_trimmed
                        {
                            "id": "trimmed-2",
                            "category": "code",
                            "document": "second trimmed code hit",
                            "metadata": {"repo": "sgerner/memory-hub"},
                            "score": 0.89,
                        },
                    ]
                }
                if payload.get("explain") and self.include_backend_explanation:
                    response["explanation"] = {
                        "reranker_applied": True,
                        "lexical_timed_out": False,
                        "budget_timed_out": False,
                        "cache_hit": True,
                        "latency_ms": 11.4,
                    }
                return response

            if path == "/search":
                category = payload["category"]
                if category == "agent":
                    rows = [
                        {
                            "id": "a-inactive",
                            "document": "archived",
                            "metadata": {"project": "memory-hub", "lifecycle_status": "archived"},
                            "score": 0.95,
                        },
                        {
                            "id": "a-keep",
                            "document": "Same summary",
                            "metadata": {"project": "memory-hub"},
                            "score": 0.90,
                        },
                        {
                            "id": "a-dup",
                            "document": "Same summary",
                            "metadata": {"project": "memory-hub"},
                            "score": 0.85,
                        },
                        {
                            "id": "a-mismatch",
                            "document": "other",
                            "metadata": {"project": "other-repo"},
                            "score": 0.80,
                        },
                        {
                            "id": "a-trimmed",
                            "document": "Unique second agent note",
                            "metadata": {"project": "memory-hub"},
                            "score": 0.70,
                        },
                    ]
                else:
                    rows = [
                        {
                            "id": "c-keep",
                            "document": "code match",
                            "metadata": {"repo": "sgerner/memory-hub"},
                            "score": 0.88,
                        },
                        {
                            "id": "c-trimmed",
                            "document": "extra code match",
                            "metadata": {"repo": "sgerner/memory-hub"},
                            "score": 0.60,
                        },
                    ]
                response = {"results": rows}
                if payload.get("explain") and self.include_backend_explanation:
                    response["explanation"] = {
                        "reranker_applied": category == "agent",
                        "lexical_timed_out": category == "code",
                        "budget_timed_out": False,
                        "cache_hit": False,
                        "latency_ms": 9.5 if category == "agent" else 15.2,
                    }
                return response

            return await super().post(path, payload)

    with TestClient(module.app) as client:
        # 1. Multi-category with explain=True vs explain=False
        module.service.backend = DropCountingBackend(fail_multi=False, include_backend_explanation=True)
        multi_request = {
            "query": "deploy checklist",
            "profile": "coding",
            "project": "memory-hub",
            "compact": True,
            "limit": 2,
            "metadata": {"source": "agent"},
            "filters": [{"key": "importance", "op": ">=", "value": 0.5}],
            "recency_decay": 14.0,
        }
        multi_plain = client.post("/v1/recall", headers=headers, json={**multi_request, "explain": False}).json()
        multi_explained = client.post("/v1/recall", headers=headers, json={**multi_request, "explain": True}).json()

        assert "explanation" not in multi_plain
        assert [hit["id"] for hit in multi_plain["results"]] == ["keep-1", "keep-2"]
        assert [hit["id"] for hit in multi_explained["results"]] == ["keep-1", "keep-2"]
        assert multi_explained["explanation"] == {
            "reranker_applied": True,
            "lexical_timed_out": False,
            "budget_timed_out": False,
            "cache_hit": True,
            "latency_ms": 11.4,
            "scope": {
                "profile": "coding",
                "categories": ["agent", "code"],
                "project": "memory-hub",
                "include_inactive": False,
                "compact": True,
                "limit": 2,
                "candidate_limit": 7,
                "metadata": {"source": "agent"},
                "filters": [{"key": "importance", "op": ">=", "value": 0.5}],
                "recency_decay": 14.0,
                "min_score": None,
            },
            "dropped": {
                "category_excluded": 1,
                "inactive": 2,
                "project_mismatch": 2,
                "below_min_score": 0,
                "duplicate_summary": 2,
                "limit_trimmed": 2,
            },
        }

        # 2. Single-category with explain=True vs explain=False
        single_request = {
            "query": "deploy checklist",
            "categories": ["agent"],
            "project": "memory-hub",
            "compact": True,
            "limit": 1,
            "include_inactive": False,
        }
        single_plain = client.post("/v1/recall", headers=headers, json={**single_request, "explain": False}).json()
        single_explained = client.post("/v1/recall", headers=headers, json={**single_request, "explain": True}).json()

        assert "explanation" not in single_plain
        assert [hit["id"] for hit in single_plain["results"]] == ["a-keep"]
        assert [hit["id"] for hit in single_explained["results"]] == ["a-keep"]
        assert single_explained["explanation"] == {
            "reranker_applied": True,
            "lexical_timed_out": False,
            "budget_timed_out": False,
            "cache_hit": False,
            "latency_ms": 9.5,
            "scope": {
                "profile": "all",
                "categories": ["agent"],
                "project": "memory-hub",
                "include_inactive": False,
                "compact": True,
                "limit": 1,
                "candidate_limit": 6,
                "metadata": None,
                "filters": None,
                "recency_decay": None,
                "min_score": None,
            },
            "dropped": {
                "category_excluded": 0,
                "inactive": 1,
                "project_mismatch": 1,
                "below_min_score": 0,
                "duplicate_summary": 1,
                "limit_trimmed": 1,
            },
        }

        # 3. Legacy 404 fallback path when backend omits explanation completely
        module.service.backend = DropCountingBackend(fail_multi=True, include_backend_explanation=False)
        fallback_request = {
            "query": "deploy checklist",
            "categories": ["agent", "code"],
            "project": "memory-hub",
            "compact": True,
            "limit": 2,
        }
        fallback_plain = client.post("/v1/recall", headers=headers, json={**fallback_request, "explain": False}).json()
        fallback_explained = client.post("/v1/recall", headers=headers, json={**fallback_request, "explain": True}).json()

        assert "explanation" not in fallback_plain
        assert [hit["id"] for hit in fallback_plain["results"]] == ["a-keep", "c-keep"]
        assert [hit["id"] for hit in fallback_explained["results"]] == ["a-keep", "c-keep"]
        assert fallback_explained["explanation"] == {
            "scope": {
                "profile": "all",
                "categories": ["agent", "code"],
                "project": "memory-hub",
                "include_inactive": False,
                "compact": True,
                "limit": 2,
                "candidate_limit": 7,
                "metadata": None,
                "filters": None,
                "recency_decay": None,
                "min_score": None,
            },
            "dropped": {
                "category_excluded": 0,
                "inactive": 1,
                "project_mismatch": 1,
                "below_min_score": 0,
                "duplicate_summary": 1,
                "limit_trimmed": 2,
            },
        }

        # 4. Single-category when backend omits explanation still initializes explanation on explain=True
        single_no_backend_exp = client.post(
            "/v1/recall",
            headers=headers,
            json={"query": "deploy checklist", "categories": ["agent"], "include_inactive": True, "limit": 2, "explain": True},
        ).json()
        assert single_no_backend_exp["explanation"] == {
            "scope": {
                "profile": "all",
                "categories": ["agent"],
                "project": None,
                "include_inactive": True,
                "compact": False,
                "limit": 2,
                "candidate_limit": 2,
                "metadata": None,
                "filters": None,
                "recency_decay": None,
                "min_score": None,
            },
            "dropped": {
                "category_excluded": 0,
                "inactive": 0,
                "project_mismatch": 0,
                "below_min_score": 0,
                "duplicate_summary": 0,
                "limit_trimmed": 3,
            },
        }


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
    assert "supersedes_id" not in payload["metadata"]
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

    route_not_found_json = httpx.Response(404, json={"detail": "Not Found"})
    with pytest.raises(HTTPException) as exc_info:
        module.Backend._response(route_not_found_json)
    assert exc_info.value.status_code == 404
    assert exc_info.value.detail == "Not Found"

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
                "limit": 8,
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
            assert recall(categories).json()["results"] == [
                {**row, "lifecycle_status": "active"} for row in rows
            ]
        result.update(failed_categories=["code"])
        partial = recall(["agent", "code"]).json()
        assert partial["partial"] and partial["searched_categories"] == ["agent"]
        result.update(results=[], timed_out_categories=["agent"])
        assert recall(["agent", "code"]).status_code == 503
        result.clear()
        for categories in (["agent"], ["agent", "code"]):
            assert recall(categories).status_code == 503


def test_recall_forwards_backend_partial_with_empty_failure_lists(monkeypatch):
    module = app(monkeypatch)
    headers = {"Authorization": "Bearer gateway-test"}
    rows = [
        {"id": "1", "category": "agent", "document": "agent hit", "metadata": {}, "score": 0.8},
        {"id": "2", "category": "code", "document": "code vector hit", "metadata": {}, "score": 0.7},
    ]
    backend_response = {
        "results": rows,
        "partial": True,
        "failed_categories": [],
        "timed_out_categories": [],
    }

    class PartialBackend(FakeBackend):
        async def post(self, path, payload):
            self.calls.append((path, payload))
            if path == "/search-multi":
                return dict(backend_response)
            return await super().post(path, payload)

    module.service.backend = PartialBackend()
    with TestClient(module.app) as client:
        recalled = client.post(
            "/v1/recall",
            headers=headers,
            json={"query": "auth", "categories": ["agent", "code"]},
        )
        assert recalled.status_code == 200
        body = recalled.json()
        assert body["partial"] is True
        assert body["searched_categories"] == ["agent", "code"]
        assert body["failed_categories"] == []
        assert body["timed_out_categories"] == []
        assert [row["id"] for row in body["results"]] == ["1", "2"]

        backend_response["partial"] = False
        healthy = client.post(
            "/v1/recall",
            headers=headers,
            json={"query": "auth", "categories": ["agent", "code"]},
        )
        assert healthy.status_code == 200
        healthy_body = healthy.json()
        assert "partial" not in healthy_body
        assert healthy_body["searched_categories"] == ["agent", "code"]


def test_recall_retains_timed_out_category_vector_hits_partial_timeout(monkeypatch):
    module = app(monkeypatch)
    headers = {"Authorization": "Bearer gateway-test"}
    rows = [
        {"id": "a1", "category": "agent", "document": "agent hit", "metadata": {}, "score": 0.9},
        {"id": "c1", "category": "code", "document": "code vector hit 1", "metadata": {}, "score": 0.85},
        {"id": "c2", "category": "code", "document": "code vector hit 2", "metadata": {}, "score": 0.75},
    ]

    class PartialTimeoutBackend(FakeBackend):
        async def post(self, path, payload):
            self.calls.append((path, payload))
            if path == "/search-multi":
                return {
                    "results": rows,
                    "partial": True,
                    "failed_categories": [],
                    "timed_out_categories": ["code"],
                }
            return await super().post(path, payload)

    module.service.backend = PartialTimeoutBackend()
    with TestClient(module.app) as client:
        recalled = client.post(
            "/v1/recall",
            headers=headers,
            json={"query": "auth", "categories": ["code", "agent"], "explain": True},
        )
        assert recalled.status_code == 200
        body = recalled.json()
        assert body["partial"] is True
        assert body["searched_categories"] == ["code", "agent"]
        assert body["failed_categories"] == []
        assert body["timed_out_categories"] == ["code"]
        assert [row["id"] for row in body["results"]] == ["a1", "c1", "c2"]
        assert body["explanation"]["dropped"]["category_excluded"] == 0


def test_recall_retains_vector_hits_when_all_categories_time_out(monkeypatch):
    module = app(monkeypatch)
    headers = {"Authorization": "Bearer gateway-test"}
    rows = [
        {"id": "c1", "category": "code", "document": "code vector hit", "metadata": {"project": "demo"}, "score": 0.91},
        {"id": "a1", "category": "agent", "document": "agent vector hit", "metadata": {"project": "demo"}, "score": 0.88},
        {"id": "c2", "category": "code", "document": "code vector hit 2", "metadata": {"project": "demo"}, "score": 0.82},
    ]

    class AllTimeoutRetainedBackend(FakeBackend):
        async def post(self, path, payload):
            self.calls.append((path, payload))
            if path == "/search-multi":
                return {
                    "results": rows,
                    "partial": True,
                    "failed_categories": [],
                    "timed_out_categories": ["code", "agent"],
                }
            return await super().post(path, payload)

    module.service.backend = AllTimeoutRetainedBackend()
    with TestClient(module.app) as client:
        recalled = client.post(
            "/v1/recall",
            headers=headers,
            json={"query": "auth", "categories": ["code", "agent"], "limit": 2},
        )
        assert recalled.status_code == 200
        body = recalled.json()
        assert body["partial"] is True
        assert body["searched_categories"] == ["code", "agent"]
        assert body["failed_categories"] == []
        assert body["timed_out_categories"] == ["code", "agent"]
        assert [row["id"] for row in body["results"]] == ["c1", "a1"]


def test_recall_empty_outage_returns_503_and_drops_failed_or_unrequested_rows(monkeypatch):
    module = app(monkeypatch)
    headers = {"Authorization": "Bearer gateway-test"}
    backend_response = {
        "results": [],
        "partial": True,
        "failed_categories": [],
        "timed_out_categories": ["code", "agent"],
    }

    class OutageBackend(FakeBackend):
        async def post(self, path, payload):
            self.calls.append((path, payload))
            if path == "/search-multi":
                return dict(backend_response)
            return await super().post(path, payload)

    module.service.backend = OutageBackend()
    with TestClient(module.app) as client:
        # True empty-result outage across all timed-out categories -> 503
        empty_timeout = client.post(
            "/v1/recall",
            headers=headers,
            json={"query": "auth", "categories": ["code", "agent"]},
        )
        assert empty_timeout.status_code == 503
        assert empty_timeout.json()["detail"] == "Memory search unavailable"

        # Rows only from failed or unrequested categories still yield empty searched -> 503
        backend_response.update(
            results=[
                {"id": "f1", "category": "code", "document": "failed row", "metadata": {}, "score": 0.9},
                {"id": "u1", "category": "emails", "document": "unrequested row", "metadata": {}, "score": 0.8},
            ],
            failed_categories=["code"],
            timed_out_categories=["agent"],
        )
        failed_and_unrequested = client.post(
            "/v1/recall",
            headers=headers,
            json={"query": "auth", "categories": ["code", "agent"]},
        )
        assert failed_and_unrequested.status_code == 503
        assert failed_and_unrequested.json()["detail"] == "Memory search unavailable"

        # When a timed-out category has retained rows, failed and unrequested rows are still dropped and counted
        backend_response.update(
            results=[
                {"id": "a1", "category": "agent", "document": "retained agent hit", "metadata": {}, "score": 0.9},
                {"id": "f1", "category": "code", "document": "failed code row", "metadata": {}, "score": 0.85},
                {"id": "u1", "category": "emails", "document": "unrequested email row", "metadata": {}, "score": 0.8},
            ],
            failed_categories=["code"],
            timed_out_categories=["agent"],
        )
        mixed = client.post(
            "/v1/recall",
            headers=headers,
            json={"query": "auth", "categories": ["code", "agent"], "explain": True},
        )
        assert mixed.status_code == 200
        mixed_body = mixed.json()
        assert mixed_body["partial"] is True
        assert mixed_body["searched_categories"] == ["agent"]
        assert mixed_body["failed_categories"] == ["code"]
        assert mixed_body["timed_out_categories"] == ["agent"]
        assert [row["id"] for row in mixed_body["results"]] == ["a1"]
        assert mixed_body["explanation"]["dropped"]["category_excluded"] == 2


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
            {"id": 3, "category": "agent", "summary": "a" * 259 + "…", "provenance": "repo: Owner/Demo"},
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


def test_compact_hit_provenance_dates_truncation_and_omission(monkeypatch):
    module = app(monkeypatch)

    # Agent memory with kind, source, creator, supersedes, and ISO timestamp
    agent_hit = module.compact_hit({
        "category": "agent",
        "id": 10,
        "document": "Prefer migration scripts.",
        "metadata": {
            "memory_kind": "decision",
            "source": "codex-hook",
            "created_by": "codex",
            "supersedes_id": "8c20b199a044",
            "lifecycle_status": "active",
            "recorded_at": "2026-12-09T18:30:00Z",
        },
    })
    assert agent_hit == {
        "category": "agent",
        "id": 10,
        "summary": "Prefer migration scripts.",
        "provenance": "decision · source: codex-hook · by: codex · supersedes: #8c20b1",
        "recorded_at": "2026-12-09",
    }

    # Code memory combines repo+path and suppresses redundant "code" source
    code_hit = module.compact_hit({
        "category": "code",
        "id": 11,
        "document": "Dashboard route",
        "metadata": {
            "repo": "sgerner/memory-hub",
            "path": "dashboard/src/routes/+page.svelte",
            "source": "code",
            "updated_at": 1731542400,
        },
    })
    assert code_hit["provenance"] == "repo: sgerner/memory-hub:…/src/routes/+page.svelte"
    assert code_hit["recorded_at"] == "2024-11-14"

    # Code memory secondary fallback to path when repo and file_path are absent
    code_path_hit = module.compact_hit({
        "category": "code",
        "id": 12,
        "document": "Snippet",
        "metadata": {"path": "src/main.py", "created_at": 1731542400000},
    })
    assert code_path_hit["provenance"] == "file: src/main.py"
    assert code_path_hit["recorded_at"] == "2024-11-14"

    # Emails memory uses sender and suppresses redundant "email" source
    email_hit = module.compact_hit({
        "category": "emails",
        "id": 13,
        "document": "Invoice attached",
        "metadata": {
            "sender": "Alice Example\n<alice@example.com>",
            "source": "email",
            "recorded_at": "Mon, 09 Dec 2026 18:30:00 +0000",
        },
    })
    assert email_hit["provenance"] == "from: Alice Example <alice@example.com>"
    assert "\n" not in email_hit["provenance"]
    assert email_hit["recorded_at"] == "2026-12-09"

    # Obsidian suppresses redundant source; documents keeps non-redundant source
    obsidian_hit = module.compact_hit({
        "category": "obsidian",
        "id": 14,
        "document": "Auth notes",
        "metadata": {"memory_kind": "note", "source": "obsidian", "file_path": "vault/auth-notes.md"},
    })
    assert obsidian_hit["provenance"] == "note · file: vault/auth-notes.md"
    assert "recorded_at" not in obsidian_hit

    doc_hit = module.compact_hit({
        "category": "documents",
        "id": 15,
        "document": "Topology",
        "metadata": {"file_path": "/ingest/docs/2026/network-topology.pdf", "source": "onedrive"},
    })
    assert doc_hit["provenance"] == "file: /ingest/docs/2026/network-topology.pdf · source: onedrive"

    # Truncation to <= 140 chars and newline/control-char sanitization
    long_hit = module.compact_hit({
        "category": "agent",
        "id": 16,
        "document": "Long metadata",
        "metadata": {
            "memory_kind": "decision",
            "repo": "organization-name/very-long-repository-name-here",
            "path": "services/authentication/internal/handlers/session_validation_middleware.py",
            "file_path": "/mnt/user/documents/projects/2026/infrastructure/reverse-proxy/migration-guide.pdf",
            "sender": "Very Long Automated Notification Service <notifications@example.org>",
            "source": "custom\r\nplugin\x00source",
            "created_by": "agent\tuser",
            "lifecycle_status": "archived",
            "modified_by": "dashboard",
            "archive_reason": "Superseded by a newer architecture decision after migrating all internal services",
            "recorded_at": "not-a-date",
        },
    })
    assert len(long_hit["provenance"]) <= 140
    assert long_hit["provenance"].endswith("…")
    assert "\n" not in long_hit["provenance"]
    assert "\r" not in long_hit["provenance"]
    assert "\x00" not in long_hit["provenance"]
    assert "recorded_at" not in long_hit

    # Empty metadata and invalid/boolean timestamps omit both provenance and recorded_at
    empty_hit = module.compact_hit({
        "category": "agent",
        "id": 17,
        "document": "Plain memory",
        "metadata": {"enrichment_project": "demo", "recorded_at": True},
    })
    assert empty_hit == {"category": "agent", "id": 17, "summary": "Plain memory"}
    assert "provenance" not in empty_hit
    assert "recorded_at" not in empty_hit

    # An invalid recorded_at falls back to the next date field instead of dropping the date.
    fallback_hit = module.compact_hit({
        "category": "agent",
        "id": 18,
        "document": "Fallback date",
        "metadata": {"recorded_at": "not-a-date", "updated_at": 1731542400},
    })
    assert fallback_hit["recorded_at"] == "2024-11-14"

    # Code path-only hits count as locators, so a redundant "code" source is suppressed.
    path_source_hit = module.compact_hit({
        "category": "code",
        "id": 19,
        "document": "Path only",
        "metadata": {"path": "src/main.py", "source": "code"},
    })
    assert path_source_hit["provenance"] == "file: src/main.py"

    # Degenerate limits stay bounded instead of returning the full text.
    assert len(module.format_provenance("agent", {"source": "codex-hook"}, limit=1)) <= 1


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


def test_canonical_profile_categories_intersect_with_gateway_allowlist(monkeypatch):
    monkeypatch.setenv("MEMORY_GATEWAY_CATEGORIES", "emails")
    module = app(monkeypatch)
    headers = {"Authorization": "Bearer gateway-test"}
    with TestClient(module.app, headers=headers) as client:
        for payload in (
            {"profile": "all", "categories": ["agent", "emails", "obsidian", "documents", "code"]},
            {"profile": "personal", "categories": ["agent", "emails", "documents", "obsidian"]},
            {"profile": "email", "categories": ["emails"]},
        ):
            module.service.backend.calls.clear()
            response = client.post("/v1/recall", json={"query": "invoice", **payload})
            assert response.status_code == 200
            assert response.json()["searched_categories"] == ["emails"]
            assert [call[1]["category"] for call in module.service.backend.calls] == ["emails"]

        module.service.backend.calls.clear()
        coding_response = client.post(
            "/v1/recall",
            json={"query": "invoice", "profile": "coding", "categories": ["agent", "code"]},
        )
        assert coding_response.status_code == 422
        assert coding_response.json()["detail"] == "No enabled categories for this profile"

        for rejected in (
            {"profile": "email", "categories": ["code"]},
            {"profile": "all", "categories": ["code"]},
            {"profile": "all", "categories": ["agent", "emails"]},
            {"profile": "personal", "categories": ["agent", "emails", "obsidian", "documents", "code"]},
            {"profile": "all", "categories": ["agent", "emails", "obsidian", "documents", "code", "extra"]},
        ):
            response = client.post("/v1/recall", json={"query": "invoice", **rejected})
            assert response.status_code == 422

        assert not module.service.backend.calls


def test_canonical_profile_categories_respect_custom_configured_categories_and_coding_allowlist(monkeypatch):
    monkeypatch.setenv("MEMORY_CATEGORIES", "agent,emails,custom")
    monkeypatch.setenv("MEMORY_GATEWAY_CATEGORIES", "agent,custom")
    module = app(monkeypatch)
    headers = {"Authorization": "Bearer gateway-test"}
    with TestClient(module.app, headers=headers) as client:
        all_response = client.post(
            "/v1/recall",
            json={"query": "notes", "profile": "all", "categories": ["agent", "emails", "custom"]},
        )
        assert all_response.status_code == 200
        assert all_response.json()["searched_categories"] == ["agent", "custom"]

        module.service.backend.calls.clear()
        email_response = client.post(
            "/v1/recall",
            json={"query": "notes", "profile": "email", "categories": ["emails"]},
        )
        assert email_response.status_code == 422
        assert email_response.json()["detail"] == "No enabled categories for this profile"

        module.service.backend.calls.clear()
        omitted_all_response = client.post(
            "/v1/recall",
            json={"query": "notes", "profile": "all"},
        )
        assert omitted_all_response.status_code == 200
        assert omitted_all_response.json()["searched_categories"] == ["agent", "custom"]
        assert module.service.backend.calls == [
            (
                "/search-multi",
                {
                    **module.service.backend.calls[0][1],
                    "categories": ["agent", "custom"],
                },
            )
        ]

        module.service.backend.calls.clear()
        for rejected in (
            {"profile": "all", "categories": ["agent", "emails", "obsidian", "documents", "code"]},
            {"profile": "all", "categories": ["code"]},
            {"profile": "all", "categories": ["agent", "obsidian"]},
            {"profile": "all", "categories": ["agent", "emails", "obsidian", "documents", "code", "extra"]},
            {"profile": "personal", "categories": ["agent", "emails", "obsidian", "documents", "code"]},
        ):
            response = client.post("/v1/recall", json={"query": "notes", **rejected})
            assert response.status_code == 422
        assert not module.service.backend.calls


def test_profile_all_subset_and_superset_memory_categories_strict_explicit_filters(monkeypatch):
    # Subset deployment: MEMORY_CATEGORIES omits obsidian and documents
    monkeypatch.setenv("MEMORY_CATEGORIES", "agent,emails,code")
    monkeypatch.delenv("MEMORY_GATEWAY_CATEGORIES", raising=False)
    subset_module = app(monkeypatch)
    headers = {"Authorization": "Bearer gateway-test"}
    with TestClient(subset_module.app, headers=headers) as client:
        omitted = client.post("/v1/recall", json={"query": "deploy checklist", "profile": "all"})
        assert omitted.status_code == 200
        assert omitted.json()["searched_categories"] == ["agent", "emails", "code"]

        subset_module.service.backend.calls.clear()
        for rejected in (
            {"profile": "all", "categories": ["agent", "emails", "obsidian", "documents", "code"]},
            {"profile": "all", "categories": ["obsidian"]},
            {"profile": "all", "categories": ["agent", "obsidian"]},
            {"profile": "coding", "categories": ["agent", "obsidian"]},
        ):
            assert client.post("/v1/recall", json={"query": "deploy checklist", **rejected}).status_code == 422
        assert not subset_module.service.backend.calls

    # Superset deployment: MEMORY_CATEGORIES adds custom category `notes`
    monkeypatch.setenv("MEMORY_CATEGORIES", "agent,emails,obsidian,documents,code,notes")
    monkeypatch.delenv("MEMORY_GATEWAY_CATEGORIES", raising=False)
    superset_module = app(monkeypatch)

    class SupersetBackend(FakeBackend):
        async def post(self, path: str, payload: dict) -> dict:
            self.calls.append((path, payload))
            if path == "/search-multi":
                results = [
                    {
                        "id": f"hit-{category}",
                        "category": category,
                        "document": f"deploy checklist from {category}",
                        "metadata": {},
                        "distance": 0.2,
                    }
                    for category in payload["categories"]
                ]
                return {"results": results}
            return {"success": True}

    superset_module.service.backend = SupersetBackend()
    with TestClient(superset_module.app, headers=headers) as client:
        superset_module.service.backend.calls.clear()
        omitted_response = client.post(
            "/v1/recall",
            json={"query": "deploy checklist", "profile": "all", "limit": 10},
        )
        assert omitted_response.status_code == 200
        omitted_body = omitted_response.json()
        assert omitted_body["searched_categories"] == ["agent", "emails", "obsidian", "documents", "code", "notes"]
        assert len(superset_module.service.backend.calls) == 1
        assert superset_module.service.backend.calls[0][1]["categories"] == [
            "agent", "emails", "obsidian", "documents", "code", "notes"
        ]
        assert any(row["category"] == "notes" for row in omitted_body["results"])

        superset_module.service.backend.calls.clear()
        explicit_five_response = client.post(
            "/v1/recall",
            json={
                "query": "deploy checklist",
                "profile": "all",
                "categories": ["agent", "emails", "obsidian", "documents", "code"],
                "limit": 10,
            },
        )
        assert explicit_five_response.status_code == 200
        explicit_five_body = explicit_five_response.json()
        assert explicit_five_body["searched_categories"] == ["agent", "emails", "obsidian", "documents", "code"]
        assert len(superset_module.service.backend.calls) == 1
        assert superset_module.service.backend.calls[0][1]["categories"] == [
            "agent", "emails", "obsidian", "documents", "code"
        ]
        assert not any(row["category"] == "notes" for row in explicit_five_body["results"])

        superset_module.service.backend.calls.clear()
        for rejected in (
            {"profile": "all", "categories": ["unknown_cat"]},
            {"profile": "all", "categories": ["agent", "unknown_cat"]},
        ):
            assert client.post("/v1/recall", json={"query": "deploy checklist", **rejected}).status_code == 422
        assert not superset_module.service.backend.calls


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


def test_compact_dedup_uses_full_normalized_summary_before_truncation(monkeypatch):
    module = app(monkeypatch)
    shared_prefix = "shared-prefix-" + ("x" * 260)
    shared_long_title = "T" * 95

    class LongSummaries(FakeBackend):
        async def post(self, path, payload):
            return {"results": [
                # Distinct memories sharing >260-char prefix
                {"id": 101, "category": "agent", "metadata": {"project": "alpha"}, "document": f"{shared_prefix} ending one"},
                {"id": 102, "category": "agent", "metadata": {"project": "alpha"}, "document": f"{shared_prefix} ending two"},
                # Exact duplicate of 101 with different whitespace (>260 chars) -> should collapse
                {"id": 103, "category": "agent", "metadata": {"project": "alpha"}, "document": f"  {shared_prefix}\n\tending   one  "},
                # Distinct memories sharing >90-char title prefix with identical body -> both kept
                {"id": 104, "category": "agent", "metadata": {"repo": "org/beta", "title": f"{shared_long_title} part A"}, "document": "same body"},
                {"id": 105, "category": "agent", "metadata": {"repo": "org/beta", "title": f"{shared_long_title} part B"}, "document": "same body"},
                # Duplicate of 104 with whitespace difference in title -> should collapse
                {"id": 106, "category": "agent", "metadata": {"repo": "org/beta", "title": f" {shared_long_title}  part   A "}, "document": "same body"},
                # Empty / whitespace-only agent summaries -> should not deduplicate
                {"id": 107, "category": "agent", "metadata": {"project": "alpha"}, "document": "   "},
                {"id": 108, "category": "agent", "metadata": {"project": "alpha"}, "document": ""},
                # Non-agent category with identical long summaries -> should not deduplicate
                {"id": 109, "category": "code", "metadata": {"project": "alpha"}, "document": f"{shared_prefix} same"},
                {"id": 110, "category": "code", "metadata": {"project": "alpha"}, "document": f"{shared_prefix} same"},
            ]}

    module.service.backend = LongSummaries()
    with TestClient(module.app, headers={"Authorization": "Bearer gateway-test"}) as client:
        resp = client.post(
            "/v1/recall",
            json={"query": "x", "compact": True, "categories": ["agent", "code"], "limit": 20},
        )
        assert resp.status_code == 200
        results = resp.json()["results"]
        assert [row["id"] for row in results] == [101, 102, 104, 105, 107, 108, 109, 110]
        # Compact display payload still truncates summary to 260 chars and title to 90 chars
        by_id = {row["id"]: row for row in results}
        assert len(by_id[101]["summary"]) == 260
        assert by_id[101]["summary"].endswith("…")
        assert by_id[101]["summary"] == by_id[102]["summary"]
        assert by_id[104]["summary"] == f"{'T' * 90}: same body"
        assert by_id[104]["summary"] == by_id[105]["summary"]
        assert by_id[107]["summary"] == ""
        assert by_id[108]["summary"] == ""


def test_compact_dedup_normalizes_project_variants_for_unqualified_filter(monkeypatch):
    module = app(monkeypatch)

    class ProjectVariantBackend(FakeBackend):
        async def post(self, path, payload):
            return {"results": [
                {"id": "1", "category": "agent", "metadata": {"project": "acme/memory-hub"}, "document": "Deploy checklist for gateway"},
                {"id": "2", "category": "agent", "metadata": {"project": "Memory Hub"}, "document": "Deploy checklist for gateway"},
                {"id": "3", "category": "agent", "metadata": {"project": "   ", "repo": "  other/memory_hub  "}, "document": "Deploy checklist for gateway"},
                {"id": "4", "category": "agent", "metadata": {"project": None, "enrichment_project": "memory.hub"}, "document": "Deploy checklist for gateway"},
                {"id": "5", "category": "agent", "metadata": {"project": "memory-hub"}, "document": "Distinct rollback checklist"},
            ]}

    module.service.backend = ProjectVariantBackend()
    with TestClient(module.app, headers={"Authorization": "Bearer gateway-test"}) as client:
        resp = client.post(
            "/v1/recall",
            json={
                "query": "deploy checklist",
                "project": "memory-hub",
                "compact": True,
                "categories": ["agent"],
                "limit": 2,
                "explain": True,
            },
        )
        assert resp.status_code == 200
        body = resp.json()
        assert [row["id"] for row in body["results"]] == ["1", "5"]
        assert body["explanation"]["dropped"]["duplicate_summary"] == 3
        assert body["explanation"]["dropped"]["limit_trimmed"] == 0

        # Non-compact recall still returns all matching rows up to limit
        non_compact = client.post(
            "/v1/recall",
            json={
                "query": "deploy checklist",
                "project": "memory-hub",
                "compact": False,
                "categories": ["agent"],
                "limit": 5,
            },
        )
        assert non_compact.status_code == 200
        assert [row["id"] for row in non_compact.json()["results"]] == ["1", "2", "3", "4", "5"]


def test_compact_dedup_project_key_edge_cases(monkeypatch):
    module = app(monkeypatch)

    # Helper checks for qualified, unqualified, unfiltered, and blank metadata
    assert module._compact_dedup_project_key({"project": "acme/memory-hub"}, "memory-hub") == "memoryhub"
    assert module._compact_dedup_project_key({"project": "Memory Hub"}, "memory-hub") == "memoryhub"
    assert module._compact_dedup_project_key({"project": "Fold & Tick"}, "fold-and-tick") == "foldandtick"
    assert module._compact_dedup_project_key({"project": "Acme/Demo_App"}, "acme/demo-app") == "acme/demoapp"
    assert module._compact_dedup_project_key({"project": "acme/demo"}, None) == "acme/demo"
    assert module._compact_dedup_project_key({"project": "other/demo"}, None) == "other/demo"
    assert module._compact_dedup_project_key({"project": "   ", "repo": "  ", "repository": "acme/demo"}, None) == "acme/demo"
    assert module._compact_dedup_project_key({"project": "   ", "repo": None, "repository": "", "enrichment_project": "  "}, None) is None
    assert module._compact_dedup_project_key({}, "memory-hub") is None
    assert module._compact_dedup_project_key(None, "memory-hub") is None

    class CrossProjectBackend(FakeBackend):
        async def post(self, path, payload):
            return {"results": [
                # Unfiltered: distinct owners with same repo basename must NOT collide
                {"id": "a1", "category": "agent", "metadata": {"project": "acme/demo"}, "document": "Shared summary"},
                {"id": "a2", "category": "agent", "metadata": {"project": "other/demo"}, "document": "Shared summary"},
                # Unfiltered: spelling/whitespace variant of acme/demo DOES collapse
                {"id": "a3", "category": "agent", "metadata": {"project": "  Acme/Demo  "}, "document": "Shared summary"},
                # Unfiltered: unqualified variant stays distinct from owner/demo, collapses with spelling variant
                {"id": "a4", "category": "agent", "metadata": {"project": "demo"}, "document": "Shared summary"},
                {"id": "a5", "category": "agent", "metadata": {"project": "Fold & Tick"}, "document": "Shared summary"},
                {"id": "a6", "category": "agent", "metadata": {"project": "  fold-and-tick  "}, "document": "Shared summary"},
                # Missing / blank project metadata: collapses with itself, does not collide with scoped memories
                {"id": "p1", "category": "agent", "metadata": {"project": "   ", "repo": None}, "document": "Shared summary"},
                {"id": "p2", "category": "agent", "metadata": {}, "document": "Shared summary"},
                # Lifecycle separation preserved even when project normalizes identically
                {"id": "l1", "category": "agent", "metadata": {"project": "acme/demo", "lifecycle_status": "archived"}, "document": "Shared summary"},
            ]}

    module.service.backend = CrossProjectBackend()
    with TestClient(module.app, headers={"Authorization": "Bearer gateway-test"}) as client:
        # Unfiltered cross-project recall
        unfiltered = client.post(
            "/v1/recall",
            json={
                "query": "shared",
                "compact": True,
                "categories": ["agent"],
                "include_inactive": True,
                "limit": 20,
                "explain": True,
            },
        )
        assert unfiltered.status_code == 200
        body = unfiltered.json()
        assert [row["id"] for row in body["results"]] == ["a1", "a2", "a4", "a5", "p1", "l1"]
        assert body["explanation"]["dropped"]["duplicate_summary"] == 3

        # Qualified owner/repo filter collapses variants of acme/demo and excludes other/demo
        qualified = client.post(
            "/v1/recall",
            json={
                "query": "shared",
                "project": "acme/demo",
                "compact": True,
                "categories": ["agent"],
                "include_inactive": False,
                "limit": 20,
                "explain": True,
            },
        )
        assert qualified.status_code == 200
        q_body = qualified.json()
        assert [row["id"] for row in q_body["results"]] == ["a1"]
        assert q_body["explanation"]["dropped"]["duplicate_summary"] == 1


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


def test_recall_rejects_invalid_filters_and_disallowed_keys(monkeypatch):
    module = app(monkeypatch)
    headers = {"Authorization": "Bearer gateway-test"}

    with TestClient(module.app) as client:
        # Unknown operator -> 422
        resp = client.post(
            "/v1/recall",
            headers=headers,
            json={"query": "x", "filters": [{"key": "tag", "op": "eq", "value": "prod"}]},
        )
        assert resp.status_code == 422

        # Malformed filter object (missing value) -> 422
        resp = client.post(
            "/v1/recall",
            headers=headers,
            json={"query": "x", "filters": [{"key": "tag", "op": "="}]},
        )
        assert resp.status_code == 422

        # Disallowed core/internal keys in filters -> 422
        for bad_key in ("id", "document", "document_tsv", "DOCUMENT_TSV", "embedding", "embedding_status", ""):
            resp = client.post(
                "/v1/recall",
                headers=headers,
                json={"query": "x", "filters": [{"key": bad_key, "op": "=", "value": "foo"}]},
            )
            assert resp.status_code == 422

        # Disallowed keys in metadata -> 422
        for bad_key in ("id", "document", "document_tsv", "DOCUMENT_TSV", "embedding", "embedding_status"):
            resp = client.post(
                "/v1/recall",
                headers=headers,
                json={"query": "x", "metadata": {bad_key: "foo"}},
            )
            assert resp.status_code == 422

        # Empty `in` value set -> 422
        resp = client.post(
            "/v1/recall",
            headers=headers,
            json={"query": "x", "filters": [{"key": "tag", "op": "in", "value": []}]},
        )
        assert resp.status_code == 422

        # Valid filters including lifecycle_status != and CSV/list `in` succeed and serialize cleanly
        resp = client.post(
            "/v1/recall",
            headers=headers,
            json={
                "query": "x",
                "categories": ["agent"],
                "filters": [
                    {"key": "lifecycle_status", "op": "!=", "value": "archived"},
                    {"key": "tag", "op": "in", "value": "prod,staging"},
                ],
            },
        )
        assert resp.status_code == 200
        path, payload = module.service.backend.calls[-1]
        assert path == "/search"
        assert payload["filters"] == [
            {"key": "lifecycle_status", "op": "!=", "value": "archived"},
            {"key": "tag", "op": "in", "value": ["prod", "staging"]},
        ]


def test_recall_preserves_scalar_types_in_filters(monkeypatch):
    import math

    module = app(monkeypatch)
    headers = {"Authorization": "Bearer gateway-test"}

    # Direct FilterCriteria validation preserves native scalar types including non-finite floats
    numeric_fc = module.FilterCriteria(key="rating", op="in", value=[10, 20.0])
    assert numeric_fc.value == [10, 20.0]
    assert [type(v) for v in numeric_fc.value] == [int, float]

    nan_fc = module.FilterCriteria(key="rating", op="in", value=[1, float("nan")])
    assert type(nan_fc.value[0]) is int and nan_fc.value[0] == 1
    assert type(nan_fc.value[1]) is float and math.isnan(nan_fc.value[1])

    for invalid in ([], [1, None], [" "], " , "):
        with pytest.raises(ValueError):
            module.FilterCriteria(key="rating", op="in", value=invalid)

    with TestClient(module.app) as client:
        # Invalid `in` lists still return 422
        for invalid in ([], [1, None], [" "]):
            resp = client.post(
                "/v1/recall",
                headers=headers,
                json={"query": "x", "filters": [{"key": "rating", "op": "in", "value": invalid}]},
            )
            assert resp.status_code == 422

        # Single-category /v1/recall -> /search preserves native numbers, strings, booleans, mixed lists, and CSV
        resp = client.post(
            "/v1/recall",
            headers=headers,
            json={
                "query": "x",
                "categories": ["agent"],
                "filters": [
                    {"key": "rating", "op": "in", "value": [10, 20.0]},
                    {"key": "project_id", "op": "in", "value": [" 007 ", "20"]},
                    {"key": "mixed", "op": "in", "value": [10, "20"]},
                    {"key": "flag", "op": "in", "value": [True, 1]},
                    {"key": "tag", "op": "in", "value": "prod, staging"},
                ],
            },
        )
        assert resp.status_code == 200
        path, payload = module.service.backend.calls[-1]
        assert path == "/search"
        forwarded = payload["filters"]
        assert forwarded == [
            {"key": "rating", "op": "in", "value": [10, 20.0]},
            {"key": "project_id", "op": "in", "value": ["007", "20"]},
            {"key": "mixed", "op": "in", "value": [10, "20"]},
            {"key": "flag", "op": "in", "value": [True, 1]},
            {"key": "tag", "op": "in", "value": ["prod", "staging"]},
        ]
        assert [type(v) for v in forwarded[0]["value"]] == [int, float]
        assert [type(v) for v in forwarded[1]["value"]] == [str, str]
        assert [type(v) for v in forwarded[2]["value"]] == [int, str]
        assert [type(v) for v in forwarded[3]["value"]] == [bool, int]
        assert [type(v) for v in forwarded[4]["value"]] == [str, str]

        # Multi-category /v1/recall -> /search-multi also preserves scalar types
        resp = client.post(
            "/v1/recall",
            headers=headers,
            json={
                "query": "x",
                "categories": ["agent", "code"],
                "filters": [{"key": "rating", "op": "in", "value": [10, 20.0]}],
            },
        )
        assert resp.status_code == 200
        path, payload = module.service.backend.calls[-1]
        assert path == "/search-multi"
        assert payload["filters"] == [{"key": "rating", "op": "in", "value": [10, 20.0]}]
        assert [type(v) for v in payload["filters"][0]["value"]] == [int, float]

def test_recall_preserves_backend_4xx_instead_of_swallowing(monkeypatch):
    import httpx
    from fastapi import HTTPException

    module = app(monkeypatch)
    headers = {"Authorization": "Bearer gateway-test"}

    # Verify Backend._response forwards 4xx status and detail (and keeps 5xx as 502)
    req = httpx.Request("POST", "http://backend/search")
    resp_422 = httpx.Response(422, json={"detail": "Invalid metadata filter key"}, request=req)
    try:
        module.Backend._response(resp_422)
        assert False, "Expected HTTPException for 422"
    except HTTPException as exc:
        assert exc.status_code == 422
        assert exc.detail == "Invalid metadata filter key"

    resp_500 = httpx.Response(500, json={"detail": "boom"}, request=req)
    try:
        module.Backend._response(resp_500)
        assert False, "Expected HTTPException for 500"
    except HTTPException as exc:
        assert exc.status_code == 502

    # Verify MemoryService.recall does not swallow backend 4xx into empty 200 (single & multi)
    class ValidationErrorBackend(FakeBackend):
        async def post(self, path: str, payload: dict) -> dict:
            raise HTTPException(status_code=422, detail="Backend rejected filter")

    module.service.backend = ValidationErrorBackend()
    with TestClient(module.app) as client:
        single = client.post(
            "/v1/recall",
            headers=headers,
            json={"query": "x", "categories": ["agent"]},
        )
        assert single.status_code == 422
        assert single.json()["detail"] == "Backend rejected filter"

        multi = client.post(
            "/v1/recall",
            headers=headers,
            json={"query": "x", "categories": ["agent", "emails"]},
        )
        assert multi.status_code == 422
        assert multi.json()["detail"] == "Backend rejected filter"


def test_recall_bounds_candidate_limit(monkeypatch):
    module = app(monkeypatch)
    headers = {"Authorization": "Bearer gateway-test"}

    with TestClient(module.app) as client:
        # include_inactive=False, limit=5 -> 5 + max(5, 2) = 10
        resp = client.post(
            "/v1/recall",
            headers=headers,
            json={"query": "architecture", "categories": ["agent", "code"], "limit": 5, "include_inactive": False},
        )
        assert resp.status_code == 200
        assert [row["id"] for row in resp.json()["results"]] == ["active-1"]

        # include_inactive=True, limit=5 -> 5
        resp_inactive = client.post(
            "/v1/recall",
            headers=headers,
            json={"query": "architecture", "categories": ["agent", "code"], "limit": 5, "include_inactive": True},
        )
        assert resp_inactive.status_code == 200
        assert {row["id"] for row in resp_inactive.json()["results"]} == {"active-1", "hidden-1"}

        # include_inactive=False, limit=50 -> min(100, 50 + max(5, 25)) = 75
        resp_50 = client.post(
            "/v1/recall",
            headers=headers,
            json={"query": "architecture", "categories": ["agent", "code"], "limit": 50, "include_inactive": False},
        )
        assert resp_50.status_code == 200

        # include_inactive=True, limit=50 -> 50
        resp_50_inactive = client.post(
            "/v1/recall",
            headers=headers,
            json={"query": "architecture", "categories": ["agent", "code"], "limit": 50, "include_inactive": True},
        )
        assert resp_50_inactive.status_code == 200

    search_multi_calls = [payload for path, payload in module.service.backend.calls if path == "/search-multi"]
    assert [payload["limit"] for payload in search_multi_calls] == [10, 5, 75, 50]


def test_recall_include_inactive_keeps_headroom_for_post_filters(monkeypatch):
    module = app(monkeypatch)
    headers = {"Authorization": "Bearer gateway-test"}

    class HeadroomBackend:
        def __init__(self) -> None:
            self.calls: list[tuple[str, dict]] = []

        async def post(self, path: str, payload: dict) -> dict:
            self.calls.append((path, payload))
            limit = payload["limit"]
            if path == "/search" and payload.get("category") == "emails":
                return {
                    "results": [
                        {"id": f"email-{i}", "document": f"mail {i}", "metadata": {}, "score": 0.9 - i * 0.05}
                        for i in range(limit)
                    ]
                }
            # Mix of unscored, low-score, duplicate, archived, and active rows so
            # post-filtering drops rows and requires headroom to fill limit=3.
            rows = [
                {
                    "id": "archived-dup-1",
                    "category": "agent",
                    "document": "Deploy checklist",
                    "metadata": {"lifecycle_status": "archived", "project": "alpha"},
                    "score": 0.95,
                },
                {
                    "id": "archived-dup-2",
                    "category": "agent",
                    "document": "Deploy checklist",
                    "metadata": {"lifecycle_status": "archived", "project": "alpha"},
                    "score": 0.92,
                },
                {
                    "id": "unscored-row",
                    "category": "agent",
                    "document": "Unscored note",
                    "metadata": {"lifecycle_status": "active", "project": "alpha"},
                },
                {
                    "id": "low-score-row",
                    "category": "agent",
                    "document": "Low score note",
                    "metadata": {"lifecycle_status": "active", "project": "alpha"},
                    "score": 0.2,
                },
                {
                    "id": "other-project-row",
                    "category": "agent",
                    "document": "Other project note",
                    "metadata": {"lifecycle_status": "active", "project": "beta"},
                    "score": 0.9,
                },
                {
                    "id": "active-same-summary",
                    "category": "agent",
                    "document": "Deploy checklist",
                    "metadata": {"lifecycle_status": "active", "project": "alpha"},
                    "score": 0.85,
                },
                {
                    "id": "active-missing-status-dup",
                    "category": "agent",
                    "document": "Deploy checklist",
                    "metadata": {"project": "alpha"},
                    "score": 0.84,
                },
                {
                    "id": "active-third",
                    "category": "agent",
                    "document": "Rollback runbook",
                    "metadata": {"lifecycle_status": "active", "project": "alpha"},
                    "score": 0.8,
                },
            ]
            return {"results": rows[:limit]}

    backend = HeadroomBackend()
    module.service.backend = backend

    with TestClient(module.app) as client:
        # 1. include_inactive=True + compact=True on agent: gets headroom (3 + 5 = 8),
        #    deduplicates archived-dup-2 against archived-dup-1, keeps active-same-summary
        #    even though archived-dup-1 ranked above it, and deduplicates missing-status active
        #    against explicit active.
        compact_resp = client.post(
            "/v1/recall",
            headers=headers,
            json={
                "query": "deploy",
                "categories": ["agent"],
                "include_inactive": True,
                "compact": True,
                "limit": 3,
                "explain": True,
            },
        )
        assert compact_resp.status_code == 200
        compact_body = compact_resp.json()
        assert compact_body["explanation"]["scope"]["candidate_limit"] == 8
        assert [row["id"] for row in compact_body["results"]] == [
            "archived-dup-1",
            "unscored-row",
            "low-score-row",
        ]
        assert compact_body["explanation"]["dropped"]["duplicate_summary"] == 2

        # 2. Archived hit ranked above active hit with identical summary must not drop active hit.
        compact_min_score_resp = client.post(
            "/v1/recall",
            headers=headers,
            json={
                "query": "deploy",
                "categories": ["agent"],
                "include_inactive": True,
                "compact": True,
                "min_score": 0.5,
                "project": "alpha",
                "limit": 3,
                "explain": True,
            },
        )
        assert compact_min_score_resp.status_code == 200
        cms_body = compact_min_score_resp.json()
        assert cms_body["explanation"]["scope"]["candidate_limit"] == 8
        assert [row["id"] for row in cms_body["results"]] == [
            "archived-dup-1",
            "active-same-summary",
            "active-third",
        ]
        assert cms_body["explanation"]["dropped"] == {
            "category_excluded": 0,
            "inactive": 0,
            "project_mismatch": 1,
            "below_min_score": 2,
            "duplicate_summary": 2,
            "limit_trimmed": 0,
        }

        # 3. include_inactive=True + min_score > 0 (non-compact): gets headroom so unscored/low-score rows don't starve limit.
        min_score_resp = client.post(
            "/v1/recall",
            headers=headers,
            json={
                "query": "deploy",
                "categories": ["agent"],
                "include_inactive": True,
                "compact": False,
                "min_score": 0.5,
                "limit": 3,
                "explain": True,
            },
        )
        assert min_score_resp.status_code == 200
        ms_body = min_score_resp.json()
        assert ms_body["explanation"]["scope"]["candidate_limit"] == 8
        assert [row["id"] for row in ms_body["results"]] == [
            "archived-dup-1",
            "archived-dup-2",
            "other-project-row",
        ]

        # 4. include_inactive=True + min_score=0.0 (no cutoff): keeps candidate_limit == request.limit.
        zero_score_resp = client.post(
            "/v1/recall",
            headers=headers,
            json={
                "query": "deploy",
                "categories": ["agent"],
                "include_inactive": True,
                "compact": False,
                "min_score": 0.0,
                "limit": 3,
                "explain": True,
            },
        )
        assert zero_score_resp.status_code == 200
        assert zero_score_resp.json()["explanation"]["scope"]["candidate_limit"] == 3

        # 5. include_inactive=True + project filter (non-compact): gets headroom.
        project_resp = client.post(
            "/v1/recall",
            headers=headers,
            json={
                "query": "deploy",
                "categories": ["agent"],
                "include_inactive": True,
                "compact": False,
                "project": "alpha",
                "limit": 3,
                "explain": True,
            },
        )
        assert project_resp.status_code == 200
        assert project_resp.json()["explanation"]["scope"]["candidate_limit"] == 8

        # 6. include_inactive=True + compact=True on non-agent category: keeps candidate_limit == request.limit.
        emails_compact_resp = client.post(
            "/v1/recall",
            headers=headers,
            json={
                "query": "deploy",
                "categories": ["emails"],
                "include_inactive": True,
                "compact": True,
                "limit": 3,
                "explain": True,
            },
        )
        assert emails_compact_resp.status_code == 200
        assert emails_compact_resp.json()["explanation"]["scope"]["candidate_limit"] == 3

    assert [payload["limit"] for _, payload in backend.calls] == [8, 8, 8, 3, 8, 3]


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


def test_reader_ranges_links_and_thread_scope(monkeypatch):
    module = app(monkeypatch)
    monkeypatch.setenv("MEMORY_DASHBOARD_ORIGIN", "https://reader.example/")
    headers = {"Authorization": "Bearer gateway-test"}
    path = "/v1/memories/agent/recent-1"
    with TestClient(module.app) as client:
        assert client.get(path + "/read").status_code == 401
        page = client.get(path + "/read?offset=1&limit=3", headers=headers).json()
        assert page["text"] == "ece" and page["next_offset"] == 4
        assert client.get(path + "/read?limit=16001", headers=headers).status_code == 422
        assert client.get(path + "/open", headers=headers).json()["url"] == "https://reader.example/memories/agent/recent-1"
        monkeypatch.setattr(module, "DEFAULT_CATEGORIES", ["agent"])
        for suffix in ("read", "open", "thread", "attachments"):
            assert client.get("/v1/memories/emails/42/" + suffix, headers=headers).status_code == 422


def test_read_and_open_include_inactive_opt_in_http_and_mcp(monkeypatch):
    module = app(monkeypatch)
    monkeypatch.setenv("MEMORY_DASHBOARD_ORIGIN", "https://reader.example/")
    headers = {"Authorization": "Bearer gateway-test"}
    mcp_headers = {
        "Authorization": "Bearer gateway-test",
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
    }

    records = {
        ("agent", "active-1"): {
            "id": "active-1",
            "document": "active memory text",
            "metadata": {"lifecycle_status": "active"},
        },
        ("agent", "arch-1"): {
            "id": "arch-1",
            "document": "archived audit text",
            "metadata": {"lifecycle_status": "archived"},
        },
        ("agent", "forg-1"): {
            "id": "forg-1",
            "document": "forgotten audit text",
            "metadata": {"lifecycle_status": "forgotten"},
        },
    }

    async def fake_get(path, params=None):
        parts = path.strip("/").split("/")
        if len(parts) == 3 and parts[0] == "memories":
            rec = records.get((parts[1], parts[2]))
            if rec:
                return {"memory": rec}
        raise HTTPException(404, "Memory not found")

    monkeypatch.setattr(module.service.backend, "get", fake_get)

    with TestClient(module.app) as client:
        # Active record succeeds by default and returns lifecycle_status
        active_read = client.get("/v1/memories/agent/active-1/read", headers=headers)
        assert active_read.status_code == 200
        assert active_read.json()["lifecycle_status"] == "active"
        assert active_read.json()["text"] == "active memory text"

        active_open = client.get("/v1/memories/agent/active-1/open", headers=headers)
        assert active_open.status_code == 200
        assert active_open.json()["lifecycle_status"] == "active"
        assert active_open.json()["url"] == "https://reader.example/memories/agent/active-1"

        # Archived and forgotten records return 404 by default, succeed with include_inactive=true
        for mem_id, expected_status, expected_text in [
            ("arch-1", "archived", "archived audit text"),
            ("forg-1", "forgotten", "forgotten audit text"),
        ]:
            assert client.get(f"/v1/memories/agent/{mem_id}/read", headers=headers).status_code == 404
            assert client.get(f"/v1/memories/agent/{mem_id}/open", headers=headers).status_code == 404

            read_resp = client.get(
                f"/v1/memories/agent/{mem_id}/read?include_inactive=true&offset=0&limit=10",
                headers=headers,
            )
            assert read_resp.status_code == 200
            read_body = read_resp.json()
            assert read_body["lifecycle_status"] == expected_status
            assert read_body["text"] == expected_text[:10]

            open_resp = client.get(
                f"/v1/memories/agent/{mem_id}/open?include_inactive=true",
                headers=headers,
            )
            assert open_resp.status_code == 200
            open_body = open_resp.json()
            assert open_body["lifecycle_status"] == expected_status
            assert open_body["url"] == f"https://reader.example/memories/agent/{mem_id}"

        # MCP tools follow the same default-404 and include_inactive=True behavior
        mcp_default = client.post(
            "/mcp",
            headers=mcp_headers,
            json={
                "jsonrpc": "2.0",
                "id": 101,
                "method": "tools/call",
                "params": {"name": "memory_read", "arguments": {"category": "agent", "memory_id": "arch-1"}},
            },
        ).json()
        assert mcp_default["result"]["isError"] is True

        mcp_read = client.post(
            "/mcp",
            headers=mcp_headers,
            json={
                "jsonrpc": "2.0",
                "id": 102,
                "method": "tools/call",
                "params": {
                    "name": "memory_read",
                    "arguments": {"category": "agent", "memory_id": "arch-1", "include_inactive": True},
                },
            },
        ).json()
        assert mcp_read["result"].get("isError") is not True
        assert mcp_read["result"]["structuredContent"]["lifecycle_status"] == "archived"
        assert mcp_read["result"]["structuredContent"]["text"] == "archived audit text"

        mcp_open = client.post(
            "/mcp",
            headers=mcp_headers,
            json={
                "jsonrpc": "2.0",
                "id": 103,
                "method": "tools/call",
                "params": {
                    "name": "memory_open",
                    "arguments": {"category": "agent", "memory_id": "forg-1", "include_inactive": True},
                },
            },
        ).json()
        assert mcp_open["result"].get("isError") is not True
        assert mcp_open["result"]["structuredContent"]["lifecycle_status"] == "forgotten"
        assert mcp_open["result"]["structuredContent"]["url"] == "https://reader.example/memories/agent/forg-1"


def test_original_requires_worker_binding_and_rejects_symlink(tmp_path, monkeypatch):
    import json
    import sources

    module = app(monkeypatch)
    root = tmp_path / "vault"
    root.mkdir()
    state = tmp_path / "obsidian"
    state.mkdir()
    note = root / "note.md"
    note.write_text("hello")
    monkeypatch.setattr(sources, "STATE", tmp_path)
    monkeypatch.setitem(sources.ROOTS, "obsidian", root)
    monkeypatch.setenv("MEMORY_FILE_SOURCES", "obsidian")
    headers = {"Authorization": "Bearer gateway-test"}

    async def fetch(*args, **kwargs):
        return {"memory": {"id": 7, "metadata": {"file_path": "/etc/passwd"}}}

    monkeypatch.setattr(module.service.backend, "get", fetch)
    path = "/v1/memories/obsidian/7/original"
    with TestClient(module.app) as client:
        assert client.get(path, headers=headers).status_code == 404
        (state / "state.json").write_text(json.dumps({str(note): {"id": "7"}}))
        result = client.get(path, headers=headers)
        assert result.content == b"hello"
        assert "attachment" in result.headers["content-disposition"]
        note.unlink()
        note.symlink_to(state / "state.json")
        assert client.get(path, headers=headers).status_code == 404


@pytest.mark.parametrize("field", ["account", "folder", "UID", "uidvalidity", "message_id"])
def test_mail_identity_reserved_for_ingestion(monkeypatch, field):
    module = app(monkeypatch)
    with pytest.raises(HTTPException) as error:
        module.protect_mail_identity("emails", {field: "redirect"})
    assert error.value.status_code == 403
    module.protect_mail_identity("agent", {field: "allowed"})
    module.protect_mail_identity("emails", {"label": "allowed"})


def test_mail_proxy_is_opt_in_and_rejects_memory_tokens(monkeypatch):
    module = app(monkeypatch)
    monkeypatch.delenv("MAIL_ACTIONS_URL", raising=False)
    with TestClient(module.app) as client:
        assert client.post("/v1/mail/list", json={}).status_code == 404
        monkeypatch.setenv("MAIL_ACTIONS_URL", "http://private")
        for token in ("gateway-test", "backend-test", "admin-test", ""):
            assert client.post("/v1/mail/list", json={}, headers={"Authorization": "Bearer " + token}).status_code == 401
        headers = {"Authorization": "Bearer scoped"}
        assert client.post("/v1/mail/delete", headers=headers).status_code == 404
        assert client.post("/v1/mail/draft", headers=headers, content=b"x" * 262145).status_code == 413

        async def post(self, url, *, content, headers):
            assert url == "http://private/list"
            assert headers["Authorization"] == "Bearer scoped"
            return httpx.Response(403, json={"detail": "Access denied"})

        monkeypatch.setattr(httpx.AsyncClient, "post", post)
        result = client.post("/v1/mail/list", json={}, headers=headers)
        assert result.status_code == 403 and result.headers["cache-control"] == "private, no-store"


def test_patch_marks_needs_enrichment_only_when_content_changes(monkeypatch):
    module = app(monkeypatch)
    headers = {"Authorization": "Bearer gateway-test"}

    with TestClient(module.app) as client:
        resp_content = client.patch(
            "/v1/memories/agent/42",
            headers=headers,
            json={"content": "Updated fact after correction", "source_agent": "tester"},
        )
        assert resp_content.status_code == 200
        path, payload = module.service.backend.calls[-1]
        assert path == "/update"
        assert payload["content"] == "Updated fact after correction"
        assert payload["metadata"]["needs_enrichment"] is True

        resp_override = client.patch(
            "/v1/memories/agent/42",
            headers=headers,
            json={
                "content": "Another update",
                "metadata": {"needs_enrichment": False},
                "source_agent": "tester",
            },
        )
        assert resp_override.status_code == 200
        _, override_payload = module.service.backend.calls[-1]
        assert override_payload["metadata"]["needs_enrichment"] is True

        resp_meta_only = client.patch(
            "/v1/memories/agent/42",
            headers=headers,
            json={"metadata": {"project": "demo"}, "source_agent": "tester"},
        )
        assert resp_meta_only.status_code == 200
        _, meta_payload = module.service.backend.calls[-1]
        assert "content" not in meta_payload
        assert "needs_enrichment" not in meta_payload["metadata"]


def test_compact_hit_skips_stale_enrichment_when_pending(monkeypatch):
    module = app(monkeypatch)

    for truthy in (True, "true", "TRUE", "1", "yes", " Yes "):
        row = {
            "category": "agent",
            "id": "42",
            "document": "Updated document text",
            "metadata": {
                "needs_enrichment": truthy,
                "enrichment_title": "Stale Title",
                "enrichment_summary": "Stale pre-patch summary",
            },
        }
        hit = module.compact_hit(row)
        assert hit["summary"] == "Updated document text"
        assert "Stale" not in hit["summary"]

    row_with_meta_title_summary = {
        "category": "agent",
        "id": "43",
        "document": "Raw body",
        "metadata": {
            "needs_enrichment": "true",
            "title": "Stale Metadata Title",
            "summary": "Stale Metadata Summary",
            "enrichment_title": "Stale Title",
            "enrichment_summary": "Stale Summary",
        },
    }
    assert module.summary_parts(row_with_meta_title_summary) == ("", "Raw body")
    assert module.compact_hit(row_with_meta_title_summary)["summary"] == "Raw body"

    for falsy in (False, "False", "false", "0", "no", "", None):
        meta = {
            "title": "Fallback Metadata Title",
            "summary": "Fallback Metadata Summary",
            "enrichment_title": "Fresh Title",
            "enrichment_summary": "Fresh post-enrichment summary",
        }
        if falsy is not None:
            meta["needs_enrichment"] = falsy
        row = {
            "category": "agent",
            "id": "44",
            "document": "Updated document text",
            "metadata": meta,
        }
        hit = module.compact_hit(row)
        assert hit["summary"] == "Fresh Title: Fresh post-enrichment summary"

    completed_meta_only = {
        "category": "agent",
        "id": "45",
        "document": "Raw body",
        "metadata": {
            "needs_enrichment": False,
            "title": "Explicit Title",
            "summary": "Explicit Summary",
        },
    }
    assert module.compact_hit(completed_meta_only)["summary"] == "Explicit Title: Explicit Summary"


def test_compact_recall_retains_distinct_patched_memories_with_shared_stale_metadata_summary(monkeypatch):
    module = app(monkeypatch)
    headers = {"Authorization": "Bearer gateway-test"}

    class PatchedBackend(FakeBackend):
        async def post(self, path: str, payload: dict) -> dict:
            self.calls.append((path, payload))
            if path in ("/search", "/search-multi"):
                return {
                    "results": [
                        {
                            "id": "101",
                            "category": "agent",
                            "document": "First updated document after patch",
                            "metadata": {
                                "project": "demo",
                                "needs_enrichment": True,
                                "title": "Shared Stale Title",
                                "summary": "Shared stale pre-patch summary",
                                "enrichment_title": "Shared Stale Enriched Title",
                                "enrichment_summary": "Shared stale enriched summary",
                            },
                            "score": 0.92,
                        },
                        {
                            "id": "102",
                            "category": "agent",
                            "document": "Second updated document after patch",
                            "metadata": {
                                "project": "demo",
                                "needs_enrichment": "true",
                                "title": "Shared Stale Title",
                                "summary": "Shared stale pre-patch summary",
                                "enrichment_title": "Shared Stale Enriched Title",
                                "enrichment_summary": "Shared stale enriched summary",
                            },
                            "score": 0.89,
                        },
                    ],
                    "searched_categories": ["agent"],
                }
            return await super().post(path, payload)

    module.service.backend = PatchedBackend()
    with TestClient(module.app) as client:
        compact_resp = client.post(
            "/v1/recall",
            headers=headers,
            json={"query": "updated document", "categories": ["agent"], "compact": True, "explain": True},
        )
        assert compact_resp.status_code == 200
        compact_data = compact_resp.json()
        assert [r["id"] for r in compact_data["results"]] == ["101", "102"]
        assert [r["summary"] for r in compact_data["results"]] == [
            "First updated document after patch",
            "Second updated document after patch",
        ]
        assert compact_data["explanation"]["dropped"]["duplicate_summary"] == 0

        full_resp = client.post(
            "/v1/recall",
            headers=headers,
            json={"query": "updated document", "categories": ["agent"], "compact": False},
        )
        assert full_resp.status_code == 200
        full_data = full_resp.json()
        assert full_data["results"][0]["metadata"]["title"] == "Shared Stale Title"
        assert full_data["results"][0]["metadata"]["summary"] == "Shared stale pre-patch summary"



def test_recall_recency_decay_preserves_multi_order_and_legacy_fallback_prefers_rerank_score(monkeypatch):
    module = app(monkeypatch)
    headers = {"Authorization": "Bearer gateway-test"}

    class RecencyBackend(FakeBackend):
        def __init__(self, *, fail_multi: bool = False) -> None:
            super().__init__()
            self.fail_multi = fail_multi

        async def post(self, path: str, payload: dict) -> dict:
            self.calls.append((path, payload))
            if path == "/search-multi":
                if self.fail_multi:
                    raise HTTPException(404, "Not found")
                return {
                    "results": [
                        {
                            "id": "fresh-2h",
                            "category": "agent",
                            "document": "fresh memory",
                            "metadata": {},
                            "score": 0.71,
                            "cross_encoder_score": 4.0,
                            "rerank_score": 0.974,
                            "explanation": {
                                "matched_via": "vector",
                                "vector_score": 0.85,
                                "text_score": 0.0,
                                "recency_multiplier": 0.9918,
                                "hybrid_score": 0.71,
                                "cross_encoder_score": 4.0,
                                "rerank_score": 0.974,
                                "ranked_by": "cross_encoder_recency",
                            },
                        },
                        {
                            "id": "stale-90d",
                            "category": "code",
                            "document": "stale memory",
                            "metadata": {},
                            "score": 0.0001,
                            "cross_encoder_score": 4.8,
                            "rerank_score": 0.00013,
                            "explanation": {
                                "matched_via": "vector",
                                "vector_score": 0.9,
                                "text_score": 0.0,
                                "recency_multiplier": 0.000135,
                                "hybrid_score": 0.0001,
                                "cross_encoder_score": 4.8,
                                "rerank_score": 0.00013,
                                "ranked_by": "cross_encoder_recency",
                            },
                        },
                    ],
                    "explanation": {
                        "reranker_applied": True,
                        "lexical_timed_out": False,
                        "budget_timed_out": False,
                        "cache_hit": False,
                        "latency_ms": 11.2,
                    },
                }

            if path == "/search":
                category = payload["category"]
                if category == "agent":
                    return {
                        "results": [
                            {
                                "id": "fresh-2h",
                                "document": "fresh memory",
                                "metadata": {},
                                "score": 0.71,
                                "cross_encoder_score": 4.0,
                                "rerank_score": 0.974,
                            }
                        ]
                    }
                return {
                    "results": [
                        {
                            "id": "stale-90d",
                            "document": "stale memory",
                            "metadata": {},
                            "score": 0.0001,
                            "cross_encoder_score": 4.8,
                            "rerank_score": 0.00013,
                        }
                    ]
                }
            return await super().post(path, payload)

    backend = RecencyBackend(fail_multi=False)
    module.service.backend = backend
    with TestClient(module.app) as client:
        multi = client.post(
            "/v1/recall",
            headers=headers,
            json={
                "query": "recent deploy",
                "categories": ["agent", "code"],
                "recency_decay": 7.0,
                "explain": True,
            },
        )
        assert multi.status_code == 200
        multi_body = multi.json()
        assert [r["id"] for r in multi_body["results"]] == ["fresh-2h", "stale-90d"]
        assert multi_body["results"][0]["explanation"]["ranked_by"] == "cross_encoder_recency"
        assert multi_body["results"][0]["explanation"]["rerank_score"] == 0.974
        assert backend.calls[-1][1]["recency_decay"] == 7.0

        # Legacy 404 fallback fan-out must sort by rerank_score before raw cross_encoder_score.
        module.service.backend = RecencyBackend(fail_multi=True)
        fallback = client.post(
            "/v1/recall",
            headers=headers,
            json={
                "query": "recent deploy",
                "categories": ["agent", "code"],
                "recency_decay": 7.0,
            },
        )
        assert fallback.status_code == 200
        assert [r["id"] for r in fallback.json()["results"]] == ["fresh-2h", "stale-90d"]


def test_recall_legacy_fallback_without_rerank_score_uses_cross_encoder_then_score(monkeypatch):
    module = app(monkeypatch)
    headers = {"Authorization": "Bearer gateway-test"}

    class LegacyBackend(FakeBackend):
        async def post(self, path: str, payload: dict) -> dict:
            if path == "/search-multi":
                raise HTTPException(404, "Not found")
            if path == "/search":
                if payload["category"] == "agent":
                    return {
                        "results": [
                            {"id": "ce-neg-low", "document": "a", "metadata": {}, "score": 0.9, "cross_encoder_score": -2.0},
                            {"id": "hybrid-only", "document": "b", "metadata": {}, "score": 0.95},
                        ]
                    }
                return {
                    "results": [
                        {"id": "ce-neg-high", "document": "c", "metadata": {}, "score": 0.1, "cross_encoder_score": -0.5},
                    ]
                }
            return await super().post(path, payload)

    module.service.backend = LegacyBackend()
    with TestClient(module.app) as client:
        resp = client.post(
            "/v1/recall",
            headers=headers,
            json={"query": "legacy", "categories": ["agent", "code"]},
        )
        assert resp.status_code == 200
        assert [r["id"] for r in resp.json()["results"]] == ["ce-neg-high", "ce-neg-low", "hybrid-only"]



def test_supersede_rest_and_mcp_forward_metadata_and_inherit_project_scope(monkeypatch):
    module = app(monkeypatch)
    headers = {"Authorization": "Bearer gateway-test"}
    mcp_headers = {
        "Authorization": "Bearer gateway-test",
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
    }

    with TestClient(module.app) as client:
        rest_resp = client.post(
            "/v1/memories/supersede",
            headers=headers,
            json={
                "previous_category": "agent",
                "previous_id": "12",
                "content": "Unscoped replacement",
                "category": "agent",
                "inherit_project_scope": False,
            },
        )
        assert rest_resp.status_code == 200

        mcp_resp = client.post(
            "/mcp",
            headers=mcp_headers,
            json={
                "jsonrpc": "2.0",
                "id": 10,
                "method": "tools/call",
                "params": {
                    "name": "memory_supersede",
                    "arguments": {
                        "previous_category": "documents",
                        "previous_id": "15",
                        "content": "Re-scoped fact",
                        "category": "agent",
                        "metadata": {"project": "other-repo", "topic": "deploy"},
                        "inherit_project_scope": False,
                    },
                },
            },
        )
        assert mcp_resp.status_code == 200
        assert not mcp_resp.json()["result"].get("isError")

        mcp_default_resp = client.post(
            "/mcp",
            headers=mcp_headers,
            json={
                "jsonrpc": "2.0",
                "id": 11,
                "method": "tools/call",
                "params": {
                    "name": "memory_supersede",
                    "arguments": {
                        "previous_category": "agent",
                        "previous_id": "16",
                        "content": "Inherited fact",
                    },
                },
            },
        )
        assert mcp_default_resp.status_code == 200
        assert not mcp_default_resp.json()["result"].get("isError")

    # Zero extra HTTP round trips: exactly 1 backend /supersede call per request.
    assert len(module.service.backend.calls) == 3

    path0, payload0 = module.service.backend.calls[0]
    assert path0 == "/supersede"
    assert payload0["inherit_project_scope"] is False
    assert "project" not in payload0["metadata"]

    path1, payload1 = module.service.backend.calls[1]
    assert path1 == "/supersede"
    assert payload1["metadata"]["project"] == "other-repo"
    assert payload1["metadata"]["topic"] == "deploy"
    assert payload1["inherit_project_scope"] is False

    path2, payload2 = module.service.backend.calls[2]
    assert path2 == "/supersede"
    assert payload2["inherit_project_scope"] is True
    assert "project" not in payload2["metadata"]

    # Verify matches_project works for all inherited scope shapes.
    assert module.matches_project({"metadata": {"project": "memory-hub"}}, "memory-hub")
    assert module.matches_project({"metadata": {"repo": "sgerner/memory-hub"}}, "memory-hub")
    assert module.matches_project({"metadata": {"repository": "sgerner/memory-hub"}}, "memory-hub")
    assert module.matches_project({"metadata": {"enrichment_project": "memory-hub"}}, "memory-hub")





def test_list_memories_document_max_chars_forwarding_and_validation(monkeypatch):
    module = app(monkeypatch)
    headers = {"Authorization": "Bearer gateway-test"}

    with TestClient(module.app) as client:
        res_with_limit = client.get(
            "/v1/memories/documents?limit=30&offset=0&include_inactive=false&document_max_chars=1500",
            headers=headers,
        )
        assert res_with_limit.status_code == 200
        path, params = module.service.backend.calls[-1]
        assert path == "/memories/documents"
        assert params == {
            "limit": 30,
            "offset": 0,
            "include_inactive": False,
            "document_max_chars": 1500,
        }

        res_without_limit = client.get(
            "/v1/memories/documents?limit=30&offset=0&include_inactive=false",
            headers=headers,
        )
        assert res_without_limit.status_code == 200
        path_omitted, params_omitted = module.service.backend.calls[-1]
        assert path_omitted == "/memories/documents"
        assert "document_max_chars" not in params_omitted
        assert params_omitted == {
            "limit": 30,
            "offset": 0,
            "include_inactive": False,
        }

        for boundary in (1, 500000):
            res_ok = client.get(
                f"/v1/memories/documents?document_max_chars={boundary}",
                headers=headers,
            )
            assert res_ok.status_code == 200
            assert module.service.backend.calls[-1][1]["document_max_chars"] == boundary

        for invalid in (0, -5, 500001):
            res_bad = client.get(
                f"/v1/memories/documents?document_max_chars={invalid}",
                headers=headers,
            )
            assert res_bad.status_code == 422


def test_recall_document_max_chars_truncation_and_validation(monkeypatch):
    module = app(monkeypatch)
    headers = {"Authorization": "Bearer gateway-test"}
    long_doc = "A" * 2000 + "TAIL_MARKER"
    short_doc = "Short preview"
    hit_explanation = {"matched_via": "hybrid", "hybrid_score": 0.88}

    class LongDocBackend(FakeBackend):
        async def post(self, path: str, payload: dict) -> dict:
            self.calls.append((path, payload))
            if path in ("/search", "/search-multi"):
                return {
                    "results": [
                        {
                            "id": "long-1",
                            "category": "documents",
                            "document": long_doc,
                            "metadata": {"source": "gdrive", "title": "Spec"},
                            "distance": 0.12,
                            "score": 0.91,
                            "cross_encoder_score": 0.95,
                            "explanation": hit_explanation,
                        },
                        {
                            "id": "short-1",
                            "category": "documents",
                            "document": short_doc,
                            "metadata": {"source": "gdrive"},
                            "distance": 0.25,
                        },
                        {
                            "id": "non-str-1",
                            "category": "documents",
                            "document": None,
                            "metadata": {"source": "gdrive"},
                            "distance": 0.3,
                        },
                    ]
                }
            return await super().post(path, payload)

    module.service.backend = LongDocBackend()

    with TestClient(module.app) as client:
        res_truncated = client.post(
            "/v1/recall",
            headers=headers,
            json={"query": "spec", "categories": ["documents"], "document_max_chars": 1500, "explain": True},
        )
        assert res_truncated.status_code == 200
        _, backend_payload = module.service.backend.calls[-1]
        assert backend_payload["document_max_chars"] == 1500
        results = res_truncated.json()["results"]
        assert len(results) == 3
        assert results[0]["document"] == long_doc[:1500]
        assert len(results[0]["document"]) == 1500
        assert "TAIL_MARKER" not in results[0]["document"]
        assert results[0]["metadata"] == {"source": "gdrive", "title": "Spec"}
        assert results[0]["distance"] == 0.12
        assert results[0]["score"] == 0.91
        assert results[0]["cross_encoder_score"] == 0.95
        assert results[0]["explanation"] == hit_explanation
        assert results[1]["document"] == short_doc
        assert results[2]["document"] is None

        # Also verify truncation still applies when explain is False and row has explanation
        res_no_explain = client.post(
            "/v1/recall",
            headers=headers,
            json={"query": "spec", "categories": ["documents"], "document_max_chars": 1500},
        )
        assert res_no_explain.status_code == 200
        first_no_explain = res_no_explain.json()["results"][0]
        assert len(first_no_explain["document"]) == 1500
        assert "explanation" not in first_no_explain

        # Omitting document_max_chars preserves the full document and omits backend cap
        res_full = client.post(
            "/v1/recall",
            headers=headers,
            json={"query": "spec", "categories": ["documents"]},
        )
        assert res_full.status_code == 200
        assert "document_max_chars" not in module.service.backend.calls[-1][1]
        assert res_full.json()["results"][0]["document"] == long_doc

        # Boundary values: 1 and 500000 succeed
        for boundary in (1, 500000):
            res_ok = client.post(
                "/v1/recall",
                headers=headers,
                json={"query": "spec", "categories": ["documents"], "document_max_chars": boundary},
            )
            assert res_ok.status_code == 200
            expected_len = min(len(long_doc), boundary)
            assert len(res_ok.json()["results"][0]["document"]) == expected_len

        # Out-of-range and boolean values return 422
        for invalid in (0, -5, 500001, True, False):
            res_bad = client.post(
                "/v1/recall",
                headers=headers,
                json={"query": "spec", "categories": ["documents"], "document_max_chars": invalid},
            )
            assert res_bad.status_code == 422



def test_memory_read_uses_backend_slicing_and_preserves_pagination_math(monkeypatch):
    module = app(monkeypatch)
    utf8_doc = "héllo 🌍 world 🚀!"  # 16 Unicode characters
    calls: list[tuple[str, dict | None]] = []

    async def sliced_get(path: str, params: dict | None = None):
        calls.append((path, params))
        assert params is not None
        assert "document_offset" in params and "document_limit" in params
        offset = params["document_offset"]
        limit = params["document_limit"]
        return {
            "memory": {
                "id": "u1",
                "document": utf8_doc[offset : offset + limit],
                "document_length": len(utf8_doc),
                "metadata": {"lifecycle_status": "active"},
            }
        }

    monkeypatch.setattr(module.service.backend, "get", sliced_get)
    headers = {"Authorization": "Bearer gateway-test"}
    with TestClient(module.app) as client:
        # First page
        p1 = client.get("/v1/memories/agent/u1/read?offset=0&limit=6", headers=headers).json()
        assert p1 == {
            "category": "agent",
            "id": "u1",
            "lifecycle_status": "active",
            "offset": 0,
            "total": 16,
            "text": "héllo ",
            "next_offset": 6,
        }
        # Middle page (includes multi-byte emoji)
        p2 = client.get("/v1/memories/agent/u1/read?offset=6&limit=6", headers=headers).json()
        assert p2 == {
            "category": "agent",
            "id": "u1",
            "lifecycle_status": "active",
            "offset": 6,
            "total": 16,
            "text": "🌍 worl",
            "next_offset": 12,
        }
        # Last page (exact boundary)
        p3 = client.get("/v1/memories/agent/u1/read?offset=12&limit=4", headers=headers).json()
        assert p3 == {
            "category": "agent",
            "id": "u1",
            "lifecycle_status": "active",
            "offset": 12,
            "total": 16,
            "text": "d 🚀!",
            "next_offset": None,
        }
        # Last page (partial)
        p4 = client.get("/v1/memories/agent/u1/read?offset=14&limit=10", headers=headers).json()
        assert p4 == {
            "category": "agent",
            "id": "u1",
            "lifecycle_status": "active",
            "offset": 14,
            "total": 16,
            "text": "🚀!",
            "next_offset": None,
        }
        # Out-of-range page
        p5 = client.get("/v1/memories/agent/u1/read?offset=50&limit=5", headers=headers).json()
        assert p5 == {
            "category": "agent",
            "id": "u1",
            "lifecycle_status": "active",
            "offset": 50,
            "total": 16,
            "text": "",
            "next_offset": None,
        }

    assert p1["text"] + p2["text"] + p3["text"] == utf8_doc
    assert calls == [
        ("/memories/agent/u1", {"document_offset": 0, "document_limit": 6}),
        ("/memories/agent/u1", {"document_offset": 6, "document_limit": 6}),
        ("/memories/agent/u1", {"document_offset": 12, "document_limit": 4}),
        ("/memories/agent/u1", {"document_offset": 14, "document_limit": 10}),
        ("/memories/agent/u1", {"document_offset": 50, "document_limit": 5}),
    ]


def test_memory_read_falls_back_when_backend_omits_document_length(monkeypatch):
    module = app(monkeypatch)
    full_doc = "abcdefghij"
    calls: list[tuple[str, dict | None]] = []

    async def legacy_get(path: str, params: dict | None = None):
        calls.append((path, params))
        return {
            "memory": {
                "id": "legacy-1",
                "document": full_doc,
                "metadata": {"lifecycle_status": "active"},
            }
        }

    monkeypatch.setattr(module.service.backend, "get", legacy_get)
    first = asyncio.run(module.memory_read("agent", "legacy-1", offset=0, limit=4))
    middle = asyncio.run(module.memory_read("agent", "legacy-1", offset=4, limit=4))
    last = asyncio.run(module.memory_read("agent", "legacy-1", offset=8, limit=4))
    oob = asyncio.run(module.memory_read("agent", "legacy-1", offset=20, limit=4))

    assert first == {"category": "agent", "id": "legacy-1", "lifecycle_status": "active", "offset": 0, "total": 10, "text": "abcd", "next_offset": 4}
    assert middle == {"category": "agent", "id": "legacy-1", "lifecycle_status": "active", "offset": 4, "total": 10, "text": "efgh", "next_offset": 8}
    assert last == {"category": "agent", "id": "legacy-1", "lifecycle_status": "active", "offset": 8, "total": 10, "text": "ij", "next_offset": None}
    assert oob == {"category": "agent", "id": "legacy-1", "lifecycle_status": "active", "offset": 20, "total": 10, "text": "", "next_offset": None}
    assert calls == [
        ("/memories/agent/legacy-1", {"document_offset": 0, "document_limit": 4}),
        ("/memories/agent/legacy-1", {"document_offset": 4, "document_limit": 4}),
        ("/memories/agent/legacy-1", {"document_offset": 8, "document_limit": 4}),
        ("/memories/agent/legacy-1", {"document_offset": 20, "document_limit": 4}),
    ]


def test_metadata_only_routes_pass_include_document_false_and_enforce_active_lifecycle(tmp_path, monkeypatch):
    import json
    import sources

    module = app(monkeypatch)
    monkeypatch.setenv("MEMORY_DASHBOARD_ORIGIN", "https://reader.example")
    monkeypatch.setenv("EMAIL_SOURCE_URL", "http://mail-source.local")
    monkeypatch.setenv("MEMORY_FILE_SOURCES", "obsidian")

    root = tmp_path / "vault"
    root.mkdir()
    state = tmp_path / "obsidian"
    state.mkdir()
    note = root / "note.md"
    note.write_text("hello")
    (state / "state.json").write_text(json.dumps({str(note): {"id": "7"}}))
    monkeypatch.setattr(sources, "STATE", tmp_path)
    monkeypatch.setitem(sources.ROOTS, "obsidian", root)

    statuses = {"active": "active", "archived": "archived", "forgotten": "forgotten"}
    calls: list[tuple[str, dict | None]] = []

    async def metadata_only_get(path: str, params: dict | None = None):
        calls.append((path, params))
        assert params == {"include_document": False}, f"Expected include_document=False for {path}, got {params}"
        mem_id = path.rsplit("/", 1)[-1]
        status_val = statuses.get(mem_id, "active")
        return {"memory": {"id": mem_id, "metadata": {"lifecycle_status": status_val}}}

    async def fake_mail_get(self, url, headers=None):
        return httpx.Response(200, json={"attachments": []})

    monkeypatch.setattr(module.service.backend, "get", metadata_only_get)
    monkeypatch.setattr(httpx.AsyncClient, "get", fake_mail_get)

    headers = {"Authorization": "Bearer gateway-test"}
    with TestClient(module.app) as client:
        # Active routes succeed and forward include_document=False
        assert client.get("/v1/memories/agent/active/open", headers=headers).status_code == 200
        assert asyncio.run(module.memory_open("agent", "active"))["url"] == "https://reader.example/memories/agent/active"
        assert client.get("/v1/memories/emails/active/attachments", headers=headers).status_code == 200
        assert client.get("/v1/memories/obsidian/7/original", headers=headers).status_code == 200

        # Archived and forgotten memories still return 404 on all metadata-only routes
        for inactive_id in ("archived", "forgotten"):
            assert client.get(f"/v1/memories/agent/{inactive_id}/open", headers=headers).status_code == 404
            assert client.get(f"/v1/memories/emails/{inactive_id}/attachments", headers=headers).status_code == 404
            assert client.get(f"/v1/memories/obsidian/{inactive_id}/original", headers=headers).status_code == 404
            with pytest.raises(HTTPException) as exc:
                asyncio.run(module.memory_open("agent", inactive_id))
            assert exc.value.status_code == 404

    assert len(calls) == 12
    assert all(params == {"include_document": False} for _, params in calls)


def test_memory_get_forwards_no_projection_or_slicing_params(monkeypatch):
    module = app(monkeypatch)
    seen: list[tuple[str, dict | None]] = []

    async def spy_get(path: str, params: dict | None = None):
        seen.append((path, params))
        return {"memory": {"id": "42", "document": "full body", "metadata": {"lifecycle_status": "active"}}}

    monkeypatch.setattr(module.service.backend, "get", spy_get)
    result = asyncio.run(module.memory_get("agent", "42"))
    assert result["document"] == "full body"
    assert seen == [("/memories/agent/42", None)]


def test_recall_accepts_all_managed_metadata_and_normalizes_uppercase_keys(monkeypatch):
    module = app(monkeypatch)
    headers = {"Authorization": "Bearer gateway-test"}

    assert len(module.MANAGED_METADATA) == 23

    with TestClient(module.app) as client:
        for managed_key in sorted(module.MANAGED_METADATA):
            resp = client.post(
                "/v1/recall",
                headers=headers,
                json={
                    "query": "x",
                    "categories": ["agent"],
                    "metadata": {managed_key: "synthetic-val"},
                },
            )
            assert resp.status_code == 200, f"Expected 200 for managed key {managed_key}, got {resp.status_code}: {resp.text}"
            path, payload = module.service.backend.calls[-1]
            assert path == "/search"
            assert payload["metadata"] == {managed_key: "synthetic-val"}

        # Uppercase and mixed-case keys (managed and custom) normalize to lowercase, and scalar/null values succeed
        resp = client.post(
            "/v1/recall",
            headers=headers,
            json={
                "query": "x",
                "categories": ["agent"],
                "metadata": {
                    "MEMORY_KIND": "procedure",
                    "Retention": "durable",
                    "IMPORTANCE": 0.9,
                    "Custom_Flag": True,
                    "Nullable_Field": None,
                },
            },
        )
        assert resp.status_code == 200
        _, payload = module.service.backend.calls[-1]
        assert payload["metadata"] == {
            "memory_kind": "procedure",
            "retention": "durable",
            "importance": 0.9,
            "custom_flag": True,
            "nullable_field": None,
        }

        # Disallowed internal keys (including uppercase) and non-scalar values fail with 422
        for bad_key in ("ID", "Document", "DOCUMENT_TSV", "EMBEDDING", "EMBEDDING_STATUS", "123bad", "bad-key"):
            resp = client.post(
                "/v1/recall",
                headers=headers,
                json={"query": "x", "categories": ["agent"], "metadata": {bad_key: "val"}},
            )
            assert resp.status_code == 422, f"Expected 422 for bad metadata key {bad_key!r}"

        for bad_val in (["a", "b"], {"nested": 1}):
            resp = client.post(
                "/v1/recall",
                headers=headers,
                json={"query": "x", "categories": ["agent"], "metadata": {"memory_kind": bad_val}},
            )
            assert resp.status_code == 422

        # Write-side MemoryStore, MemoryPatch, and MemorySupersede reject disallowed keys with 422
        for bad_key in ("document_tsv", "DOCUMENT_TSV"):
            store_resp = client.post(
                "/v1/memories",
                headers=headers,
                json={"content": "synthetic", "metadata": {bad_key: "tampered"}},
            )
            assert store_resp.status_code == 422, f"MemoryStore should reject {bad_key}"

            patch_resp = client.patch(
                "/v1/memories/agent/recent-1",
                headers=headers,
                json={"metadata": {bad_key: "tampered"}},
            )
            assert patch_resp.status_code == 422, f"MemoryPatch should reject {bad_key}"

            supersede_resp = client.post(
                "/v1/memories/supersede",
                headers=headers,
                json={
                    "previous_category": "agent",
                    "previous_id": "recent-1",
                    "content": "synthetic replacement",
                    "metadata": {bad_key: "tampered"},
                },
            )
            assert supersede_resp.status_code == 422, f"MemorySupersede should reject {bad_key}"

        # Write-side MemoryStore and MemoryPatch still reject all MANAGED_METADATA keys with 422
        for managed_key in sorted(module.MANAGED_METADATA):
            store_resp = client.post(
                "/v1/memories",
                headers=headers,
                json={"content": "synthetic", "metadata": {managed_key: "tampered"}},
            )
            assert store_resp.status_code == 422, f"MemoryStore should reject {managed_key}"

            patch_resp = client.patch(
                "/v1/memories/agent/recent-1",
                headers=headers,
                json={"metadata": {managed_key: "tampered"}},
            )
            assert patch_resp.status_code == 422, f"MemoryPatch should reject {managed_key}"


def test_mcp_memory_recall_supports_managed_metadata_and_filters(monkeypatch):
    module = app(monkeypatch)

    with TestClient(module.app) as client:
        headers = {
            "Authorization": "Bearer gateway-test",
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
        }

        # Tool schema exposes optional filters without breaking legacy callers
        tools_resp = client.post(
            "/mcp",
            headers=headers,
            json={"jsonrpc": "2.0", "id": 10, "method": "tools/list", "params": {}},
        )
        assert tools_resp.status_code == 200
        recall_tool = next(t for t in tools_resp.json()["result"]["tools"] if t["name"] == "memory_recall")
        assert "filters" in recall_tool["inputSchema"]["properties"]
        assert "filters" not in recall_tool["inputSchema"].get("required", [])

        # Managed metadata + uppercase key + structured filters across supported operators
        res_filtered = client.post(
            "/mcp",
            headers=headers,
            json={
                "jsonrpc": "2.0",
                "id": 11,
                "method": "tools/call",
                "params": {
                    "name": "memory_recall",
                    "arguments": {
                        "query": "deploy checklist",
                        "categories": ["agent"],
                        "metadata": {"MEMORY_KIND": "procedure", "retention": "durable"},
                        "filters": [
                            {"key": "importance", "op": ">=", "value": 0.8},
                            {"key": "confidence", "op": ">", "value": 0.5},
                            {"key": "importance", "op": "<=", "value": 1.0},
                            {"key": "confidence", "op": "<", "value": 1.0},
                            {"key": "MEMORY_KIND", "op": "in", "value": ["decision", "procedure"]},
                            {"key": "lifecycle_status", "op": "!=", "value": "archived"},
                            {"key": "retention", "op": "=", "value": "durable"},
                            {"key": "created_by", "op": "contains", "value": "agent"},
                        ],
                    },
                },
            },
        )
        assert res_filtered.status_code == 200
        body = res_filtered.json()
        assert not body["result"].get("isError"), body
        path, payload = module.service.backend.calls[-1]
        assert path == "/search"
        assert payload["metadata"] == {"memory_kind": "procedure", "retention": "durable"}
        assert payload["filters"] == [
            {"key": "importance", "op": ">=", "value": 0.8},
            {"key": "confidence", "op": ">", "value": 0.5},
            {"key": "importance", "op": "<=", "value": 1.0},
            {"key": "confidence", "op": "<", "value": 1.0},
            {"key": "memory_kind", "op": "in", "value": ["decision", "procedure"]},
            {"key": "lifecycle_status", "op": "!=", "value": "archived"},
            {"key": "retention", "op": "=", "value": "durable"},
            {"key": "created_by", "op": "contains", "value": "agent"},
        ]

        # Legacy call omitting filters still succeeds with filters=None
        res_legacy = client.post(
            "/mcp",
            headers=headers,
            json={
                "jsonrpc": "2.0",
                "id": 12,
                "method": "tools/call",
                "params": {
                    "name": "memory_recall",
                    "arguments": {
                        "query": "deploy checklist",
                        "categories": ["agent"],
                        "metadata": {"memory_kind": "procedure"},
                    },
                },
            },
        )
        assert res_legacy.status_code == 200
        assert not res_legacy.json()["result"].get("isError")
        _, legacy_payload = module.service.backend.calls[-1]
        assert legacy_payload["metadata"] == {"memory_kind": "procedure"}
        assert legacy_payload["filters"] is None

        # Invalid filters (unsupported operator, disallowed key, non-scalar value) fail validation
        for bad_args in (
            {"query": "x", "filters": [{"key": "importance", "op": "eq", "value": 0.8}]},
            {"query": "x", "filters": [{"key": "embedding_status", "op": "=", "value": "done"}]},
            {"query": "x", "filters": [{"key": "document_tsv", "op": "=", "value": "foo"}]},
            {"query": "x", "filters": [{"key": "DOCUMENT_TSV", "op": "=", "value": "foo"}]},
            {"query": "x", "filters": [{"key": "importance", "op": ">=", "value": [0.8]}]},
            {"query": "x", "metadata": {"embedding_status": "done"}},
            {"query": "x", "metadata": {"document_tsv": "foo"}},
            {"query": "x", "metadata": {"DOCUMENT_TSV": "foo"}},
            {"query": "x", "metadata": {"memory_kind": ["procedure"]}},
        ):
            res_bad = client.post(
                "/mcp",
                headers=headers,
                json={
                    "jsonrpc": "2.0",
                    "id": 13,
                    "method": "tools/call",
                    "params": {"name": "memory_recall", "arguments": bad_args},
                },
            )
            assert res_bad.status_code == 200
            bad_body = res_bad.json()
            assert bad_body.get("error") or bad_body.get("result", {}).get("isError"), (
                f"Expected MCP validation error for {bad_args}, got {bad_body}"
            )
def test_recent_returns_compact_active_notes_for_one_project(monkeypatch):
    module = app(monkeypatch)
    calls = []

    async def get(path, params=None):
        calls.append((path, params))
        return {"memories": [
            {"id": 3, "document": "x" * 900, "metadata": {"project": "Demo App", "recorded_at": "2026-12-20T00:00:00Z"}},
            {"id": 2, "document": "other", "metadata": {"project": "elsewhere"}},
            {"id": 1, "document": "old", "metadata": {"project": "demo-app", "lifecycle_status": "archived"}},
        ]}

    monkeypatch.setattr(module.service.backend, "get", get, raising=False)
    headers = {"Authorization": "Bearer gateway-test"}
    with TestClient(module.app) as client:
        body = client.get("/v1/recent?project=demo-app&limit=5", headers=headers).json()
        assert client.get("/v1/recent?project=demo-app").status_code == 401
        for query in ("", "?project=%20", "?project=x&limit=0", "?project=x&limit=51"):
            assert client.get(f"/v1/recent{query}", headers=headers).status_code == 422
    assert [hit["id"] for hit in body["results"]] == [3]
    assert body["results"][0]["category"] == "agent"
    assert len(body["results"][0]["summary"]) == 260
    assert body["results"][0]["recorded_at"] == "2026-12-20"
    assert calls == [("/memories/agent", {
        "project": "demo-app", "limit": 5, "include_inactive": False,
        "document_max_chars": module.COMPACT_DOCUMENT_MAX_CHARS,
    })]


def test_recent_resolves_custom_writable_category_and_rejects_synced_only(monkeypatch):
    module = app(monkeypatch)
    calls = []

    async def get(path, params=None):
        calls.append((path, params))
        return {
            "memories": [
                {
                    "id": 7,
                    "document": "shipped alpha fix",
                    "metadata": {"project": "alpha", "recorded_at": "2026-12-21T00:00:00Z"},
                },
            ]
        }

    monkeypatch.setattr(module.service.backend, "get", get, raising=False)
    headers = {"Authorization": "Bearer gateway-test"}

    with TestClient(module.app) as client:
        # Custom writable categories without 'agent' use the first enabled non-synced category.
        monkeypatch.setattr(module, "DEFAULT_CATEGORIES", ["emails", "notes", "work", "code"])
        resp = client.get("/v1/recent?project=alpha&limit=5", headers=headers)
        assert resp.status_code == 200
        body = resp.json()
        assert [hit["id"] for hit in body["results"]] == [7]
        assert body["results"][0]["category"] == "notes"
        assert calls[-1][0] == "/memories/notes"

        # When 'agent' is enabled alongside custom writable categories, 'agent' is preferred.
        monkeypatch.setattr(module, "DEFAULT_CATEGORIES", ["notes", "agent", "code"])
        resp_agent = client.get("/v1/recent?project=alpha&limit=5", headers=headers)
        assert resp_agent.status_code == 200
        agent_body = resp_agent.json()
        assert agent_body["results"][0]["category"] == "agent"
        assert calls[-1][0] == "/memories/agent"

        # Synced-only gateways have no writable category and must return HTTP 422.
        monkeypatch.setattr(module, "DEFAULT_CATEGORIES", ["emails", "obsidian", "documents", "code"])
        resp_none = client.get("/v1/recent?project=alpha&limit=5", headers=headers)
        assert resp_none.status_code == 422
        assert resp_none.json()["detail"] == "No writable memory category is enabled"

    # MCP memory_recent follows the same category resolution rules.
    monkeypatch.setattr(module, "DEFAULT_CATEGORIES", ["emails", "notes", "work", "code"])
    mcp_body = asyncio.run(module.memory_recent(project="alpha", limit=5))
    assert [hit["id"] for hit in mcp_body["results"]] == [7]
    assert mcp_body["results"][0]["category"] == "notes"
    assert calls[-1][0] == "/memories/notes"

    monkeypatch.setattr(module, "DEFAULT_CATEGORIES", ["emails", "obsidian", "documents", "code"])
    with pytest.raises(module.HTTPException) as exc_info:
        asyncio.run(module.memory_recent(project="alpha", limit=5))
    assert exc_info.value.status_code == 422
    assert exc_info.value.detail == "No writable memory category is enabled"


def test_matches_project_folds_case_and_separators(monkeypatch):
    module = app(monkeypatch)
    for stored, wanted in (
        ("Feed Me Maybe", "feed-me-maybe"),
        ("Fold & Tick", "fold-and-tick"),
        ("sgerner/farin.app", "farin-app"),
        ("sgerner/3fp_road_id", "sgerner/3fp-road-id"),
    ):
        assert module.matches_project({"metadata": {"project": stored}}, wanted)
    for stored, wanted in (
        ("memory-hub-ui", "memory-hub"),
        ("other/demo", "sgerner/demo"),
        ("日本", "中国"),
    ):
        assert not module.matches_project({"metadata": {"project": stored}}, wanted)


def test_matches_project_falls_back_when_project_is_none_or_absent(monkeypatch):
    module = app(monkeypatch)

    assert module.matches_project(
        {"metadata": {"project": None, "repo": "owner/my-app"}},
        "my-app",
    )
    assert module.matches_project(
        {"metadata": {"project": None, "repo": "owner/my-app"}},
        "owner/my-app",
    )
    assert module.matches_project(
        {"metadata": {"project": None, "repo": None, "repository": "owner/my-app"}},
        "my-app",
    )
    assert module.matches_project(
        {"metadata": {"project": None, "enrichment_project": "my-app"}},
        "my-app",
    )
    assert not module.matches_project(
        {"metadata": {"project": None, "repo": "owner/other-app"}},
        "my-app",
    )
    assert not module.matches_project(
        {"metadata": {"project": None, "repo": None}},
        "my-app",
    )


def test_format_provenance_omits_unset_or_none_locator_fields(monkeypatch):
    module = app(monkeypatch)

    # None or absent project/repo/file_path never renders "None"
    prov_repo_only = module.format_provenance(
        "agent",
        {"project": None, "repo": "owner/my-app", "file_path": None, "source": "codex"},
    )
    assert "repo: owner/my-app" in prov_repo_only
    assert "None" not in prov_repo_only
    assert "file:" not in prov_repo_only

    prov_all_none = module.format_provenance(
        "code",
        {"project": None, "repo": None, "file_path": None, "path": None, "source": "codex-hook"},
    )
    assert prov_all_none == "source: codex-hook"
    assert "None" not in prov_all_none

    prov_empty = module.format_provenance(
        "documents",
        {"project": None, "repo": None, "file_path": None},
    )
    assert prov_empty == ""


def test_provenance_tokens_repository_fallback_and_project_deduplication(monkeypatch):
    module = app(monkeypatch)

    assert module.format_provenance(
        "code",
        {
            "repository": "sgerner/memory-hub",
            "path": "agent-gateway/main.py",
            "source": "code",
        },
    ) == "repo: sgerner/memory-hub:agent-gateway/main.py"

    assert module.format_provenance(
        "agent",
        {
            "memory_kind": "decision",
            "project": "memory-hub",
            "source": "codex-hook",
            "created_by": "codex",
        },
    ) == "decision · project: memory-hub · source: codex-hook · by: codex"

    assert module.format_provenance(
        "agent",
        {
            "repository": "sgerner/infra-core",
            "project": "memory-hub",
            "source": "codex-hook",
        },
    ) == "repo: sgerner/infra-core · project: memory-hub · source: codex-hook"

    # Omit project when it matches repo or the trailing repository name after "/"
    assert module.provenance_tokens(
        "code",
        {"repo": "sgerner/memory-hub", "project": "memory-hub"},
    ) == ["repo: sgerner/memory-hub"]
    assert module.provenance_tokens(
        "agent",
        {"repository": "sgerner/memory-hub", "project": "Sgerner/Memory-Hub"},
    ) == ["repo: sgerner/memory-hub"]

    # Emitted project is recorded in seen_origins so source: and by: do not repeat it
    assert module.provenance_tokens(
        "agent",
        {"project": "memory-hub", "source": "memory-hub", "created_by": "Memory-Hub"},
    ) == ["project: memory-hub"]

    # Long project values are clipped to PROVENANCE_MAX_TOKEN_LEN
    long_project = "extremely-long-cross-project-workspace-identifier-2026"
    tokens = module.provenance_tokens("agent", {"project": long_project})
    assert len(tokens) == 1
    assert tokens[0].startswith("project: ")
    assert tokens[0].endswith("…")
    assert len(tokens[0]) <= len("project: ") + module.PROVENANCE_MAX_TOKEN_LEN


def test_validate_metadata_preserves_none_values(monkeypatch):
    module = app(monkeypatch)

    validated = module.validate_metadata(
        {"project": None, "file_path": None, "repo": "owner/my-app", "priority": 2, "verified": True}
    )
    assert validated == {
        "project": None,
        "file_path": None,
        "repo": "owner/my-app",
        "priority": 2,
        "verified": True,
    }


def test_supersede_forwards_backend_409_conflict_detail(monkeypatch):
    module = app(monkeypatch)
    headers = {"Authorization": "Bearer gateway-test"}

    conflict_detail = "Memory agent/7 has already been superseded by agent/42"

    class ConflictBackend(FakeBackend):
        async def post(self, path: str, payload: dict) -> dict:
            if path == "/supersede":
                response = httpx.Response(
                    status_code=409,
                    json={"detail": conflict_detail},
                    request=httpx.Request("POST", "http://backend/supersede"),
                )
                return module.Backend._response(response)
            return await super().post(path, payload)

    module.service.backend = ConflictBackend()

    with TestClient(module.app) as client:
        resp = client.post(
            "/v1/memories/supersede",
            headers=headers,
            json={
                "previous_category": "agent",
                "previous_id": "7",
                "content": "stale replacement",
                "category": "agent",
            },
        )
        assert resp.status_code == 409
        assert resp.json()["detail"] == conflict_detail

    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(
            module.memory_supersede(
                previous_category="agent",
                previous_id="7",
                content="stale replacement",
            )
        )
    assert exc_info.value.status_code == 409
    assert exc_info.value.detail == conflict_detail


def test_restore_forwards_backend_409_conflict_detail(monkeypatch):
    module = app(monkeypatch)
    headers = {"Authorization": "Bearer gateway-test"}

    conflict_detail = "Memory agent/7 has already been superseded by agent/42 and cannot be restored"

    class ConflictBackend(FakeBackend):
        async def post(self, path: str, payload: dict) -> dict:
            if path == "/update":
                response = httpx.Response(
                    status_code=409,
                    json={"detail": conflict_detail},
                    request=httpx.Request("POST", "http://backend/update"),
                )
                return module.Backend._response(response)
            return await super().post(path, payload)

    module.service.backend = ConflictBackend()

    with TestClient(module.app) as client:
        resp = client.post(
            "/v1/memories/agent/7/restore",
            headers=headers,
            json={"reason": "attempt restore", "source_agent": "dashboard"},
        )
        assert resp.status_code == 409
        assert resp.json()["detail"] == conflict_detail

    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(
            module.memory_restore(
                category="agent",
                memory_id="7",
                reason="attempt restore",
            )
        )
    assert exc_info.value.status_code == 409
    assert exc_info.value.detail == conflict_detail
    assert "superseded" in (module.memory_restore.__doc__ or "").lower()


def test_patch_forwards_backend_409_conflict_detail(monkeypatch):
    module = app(monkeypatch)
    headers = {"Authorization": "Bearer gateway-test"}

    conflict_detail = (
        "Memory agent/7 has already been superseded by agent/42 and cannot have its content edited"
    )

    class ConflictBackend(FakeBackend):
        async def post(self, path: str, payload: dict) -> dict:
            if path == "/update":
                response = httpx.Response(
                    status_code=409,
                    json={"detail": conflict_detail},
                    request=httpx.Request("POST", "http://backend/update"),
                )
                return module.Backend._response(response)
            return await super().post(path, payload)

    module.service.backend = ConflictBackend()

    with TestClient(module.app) as client:
        resp = client.patch(
            "/v1/memories/agent/7",
            headers=headers,
            json={"content": "rewritten content", "source_agent": "dashboard"},
        )
        assert resp.status_code == 409
        assert resp.json()["detail"] == conflict_detail

    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(
            module.memory_patch(
                category="agent",
                memory_id="7",
                content="rewritten content",
            )
        )
    assert exc_info.value.status_code == 409
    assert exc_info.value.detail == conflict_detail


def test_archive_forwards_backend_409_conflict_detail(monkeypatch):
    module = app(monkeypatch)
    headers = {"Authorization": "Bearer gateway-test"}

    conflict_detail = (
        "Memory agent/7 has already been superseded by agent/42 and cannot be re-archived"
    )

    class ConflictBackend(FakeBackend):
        async def post(self, path: str, payload: dict) -> dict:
            if path == "/update":
                response = httpx.Response(
                    status_code=409,
                    json={"detail": conflict_detail},
                    request=httpx.Request("POST", "http://backend/update"),
                )
                return module.Backend._response(response)
            return await super().post(path, payload)

    module.service.backend = ConflictBackend()

    with TestClient(module.app) as client:
        resp = client.post(
            "/v1/memories/agent/7/archive",
            headers=headers,
            json={"reason": "attempt re-archive", "source_agent": "dashboard"},
        )
        assert resp.status_code == 409
        assert resp.json()["detail"] == conflict_detail

    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(
            module.memory_archive(
                category="agent",
                memory_id="7",
                reason="attempt re-archive",
            )
        )
    assert exc_info.value.status_code == 409
    assert exc_info.value.detail == conflict_detail


def test_compact_hit_provenance_includes_superseded_by_and_cross_category_prefixes(monkeypatch):
    module = app(monkeypatch)

    same_cat_archived = module.compact_hit(
        {
            "category": "agent",
            "id": "7",
            "document": "old architectural note",
            "metadata": {
                "kind": "decision",
                "lifecycle_status": "archived",
                "supersedes_category": "agent",
                "supersedes_id": "2",
                "superseded_by_category": "agent",
                "superseded_by_id": "42",
            },
        }
    )
    assert "supersedes: #2" in same_cat_archived["provenance"]
    assert "superseded by: #42" in same_cat_archived["provenance"]
    assert "agent/#" not in same_cat_archived["provenance"]

    cross_cat_archived = module.compact_hit(
        {
            "category": "documents",
            "id": "5",
            "document": "legacy spec document",
            "metadata": {
                "lifecycle_status": "archived",
                "supersedes_category": "obsidian",
                "supersedes_id": "abcdef1234",
                "superseded_by_category": "agent",
                "superseded_by_id": "99887766",
            },
        }
    )
    assert cross_cat_archived["provenance"] == "supersedes: obsidian/#abcdef · superseded by: agent/#998877 · superseded"
    assert cross_cat_archived["lifecycle_status"] == "superseded"


def test_memory_history_rest_and_mcp_traverses_multi_hop_cross_category_chain(monkeypatch):
    module = app(monkeypatch)
    headers = {"Authorization": "Bearer gateway-test"}

    records = {
        ("documents", "1"): {
            "id": "1",
            "document": "v1 initial spec",
            "metadata": {
                "lifecycle_status": "archived",
                "recorded_at": "2026-01-01T00:00:00Z",
                "superseded_by_category": "agent",
                "superseded_by_id": "2",
            },
        },
        ("agent", "2"): {
            "id": "2",
            "document": "v2 middle revision",
            "metadata": {
                "kind": "decision",
                "lifecycle_status": "forgotten",
                "recorded_at": "2026-02-01T00:00:00Z",
                "supersedes_category": "documents",
                "supersedes_id": "1",
                "superseded_by_category": "agent",
                "superseded_by_id": "3",
            },
        },
        ("agent", "3"): {
            "id": "3",
            "document": "v3 active head",
            "metadata": {
                "kind": "decision",
                "lifecycle_status": "active",
                "recorded_at": "2026-03-01T00:00:00Z",
                "supersedes_category": "agent",
                "supersedes_id": "2",
            },
        },
    }

    class ChainBackend(FakeBackend):
        async def get(self, path: str, params: dict | None = None) -> dict:
            self.calls.append((path, params or {}))
            if path.startswith("/memories/"):
                parts = path.split("/")
                if len(parts) == 4:
                    key = (parts[2], parts[3])
                    if key in records:
                        return {"memory": records[key]}
                    raise HTTPException(status_code=404, detail="Memory not found")
            return await super().get(path, params)

    backend = ChainBackend()
    module.service.backend = backend

    with TestClient(module.app) as client:
        # Unauthenticated request rejected
        assert client.get("/v1/memories/agent/2/history").status_code == 401

        # Traverse from oldest, middle (inactive), and active head
        for start_cat, start_id, expected_index in (
            ("documents", "1", 0),
            ("agent", "2", 1),
            ("agent", "3", 2),
        ):
            resp = client.get(f"/v1/memories/{start_cat}/{start_id}/history", headers=headers)
            assert resp.status_code == 200
            body = resp.json()
            assert [(item["category"], item["id"]) for item in body["items"]] == [
                ("documents", "1"),
                ("agent", "2"),
                ("agent", "3"),
            ]
            assert body["requested"] == {"category": start_cat, "id": start_id}
            assert body["requested_index"] == expected_index
            assert body["head"] == {"category": "agent", "id": "3", "lifecycle_status": "active"}
            assert body["count"] == 3
            assert body["truncated"] is False
            assert body["broken_link"] is False

            # Check compact revision item fields
            middle = body["items"][1]
            assert middle["lifecycle_status"] == "forgotten"
            assert middle["recorded_at"] == "2026-02-01"
            assert middle["summary"] == "v2 middle revision"
            assert "supersedes: documents/#1" in middle["provenance"]
            assert "superseded by: #3" in middle["provenance"]
            assert middle["supersedes"] == {"category": "documents", "id": "1"}
            assert middle["superseded_by"] == {"category": "agent", "id": "3"}

        # Verify per-hop document fetches are bounded
        memory_get_calls = [
            params
            for path, params in backend.calls
            if path.startswith("/memories/") and not path.endswith("/history")
        ]
        assert memory_get_calls
        for params in memory_get_calls:
            assert params.get("document_offset") == 0
            assert isinstance(params.get("document_limit"), int) and params["document_limit"] <= 512

        # Verify memory_history is exposed in MCP tools/list
        mcp_headers = {
            "Authorization": "Bearer gateway-test",
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
        }
        init_resp = client.post(
            "/mcp",
            headers=mcp_headers,
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {},
                    "clientInfo": {"name": "history-test", "version": "1"},
                },
            },
        )
        assert init_resp.status_code == 200
        tools_resp = client.post(
            "/mcp",
            headers=mcp_headers,
            json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        )
        assert tools_resp.status_code == 200
        assert "memory_history" in tools_resp.text

    # Direct MCP tool call matches REST contract
    mcp_result = asyncio.run(module.memory_history("agent", "2"))
    assert mcp_result["requested_index"] == 1
    assert [item["id"] for item in mcp_result["items"]] == ["1", "2", "3"]


def test_memory_history_handles_max_hops_cycles_broken_links_and_validation(monkeypatch):
    module = app(monkeypatch)
    headers = {"Authorization": "Bearer gateway-test"}

    records = {
        # Long chain: 1 -> 2 -> 3 -> 4
        ("agent", "1"): {
            "id": "1",
            "document": "hop 1",
            "metadata": {"lifecycle_status": "archived", "superseded_by_category": "agent", "superseded_by_id": "2"},
        },
        ("agent", "2"): {
            "id": "2",
            "document": "hop 2",
            "metadata": {
                "lifecycle_status": "archived",
                "supersedes_category": "agent",
                "supersedes_id": "1",
                "superseded_by_category": "agent",
                "superseded_by_id": "3",
            },
        },
        ("agent", "3"): {
            "id": "3",
            "document": "hop 3",
            "metadata": {
                "lifecycle_status": "archived",
                "supersedes_category": "agent",
                "supersedes_id": "2",
                "superseded_by_category": "agent",
                "superseded_by_id": "4",
            },
        },
        ("agent", "4"): {
            "id": "4",
            "document": "hop 4",
            "metadata": {"lifecycle_status": "active", "supersedes_category": "agent", "supersedes_id": "3"},
        },
        # Cycle: c1 <-> c2
        ("agent", "c1"): {
            "id": "c1",
            "document": "cycle 1",
            "metadata": {
                "lifecycle_status": "archived",
                "supersedes_category": "agent",
                "supersedes_id": "c2",
                "superseded_by_category": "agent",
                "superseded_by_id": "c2",
            },
        },
        ("agent", "c2"): {
            "id": "c2",
            "document": "cycle 2",
            "metadata": {
                "lifecycle_status": "archived",
                "supersedes_category": "agent",
                "supersedes_id": "c1",
                "superseded_by_category": "agent",
                "superseded_by_id": "c1",
            },
        },
        # Broken link: b1 -> purged-99 (404)
        ("agent", "b1"): {
            "id": "b1",
            "document": "before purge",
            "metadata": {
                "lifecycle_status": "archived",
                "superseded_by_category": "agent",
                "superseded_by_id": "purged-99",
            },
        },
    }

    class EdgeCaseBackend(FakeBackend):
        async def get(self, path: str, params: dict | None = None) -> dict:
            self.calls.append((path, params or {}))
            parts = path.split("/")
            if len(parts) == 4 and parts[1] == "memories":
                key = (parts[2], parts[3])
                if key in records:
                    return {"memory": records[key]}
                raise HTTPException(status_code=404, detail="Memory not found")
            return await super().get(path, params)

    module.service.backend = EdgeCaseBackend()

    with TestClient(module.app) as client:
        # max_hops truncation
        trunc = client.get("/v1/memories/agent/1/history?max_hops=2", headers=headers)
        assert trunc.status_code == 200
        trunc_body = trunc.json()
        assert [item["id"] for item in trunc_body["items"]] == ["1", "2", "3"]
        assert trunc_body["truncated"] is True
        assert trunc_body["broken_link"] is False

        # Cycle terminates cleanly with HTTP 200 and truncated=True
        cyc = client.get("/v1/memories/agent/c1/history", headers=headers)
        assert cyc.status_code == 200
        cyc_body = cyc.json()
        assert [item["id"] for item in cyc_body["items"]] == ["c1", "c2"]
        assert cyc_body["truncated"] is True
        assert cyc_body["broken_link"] is False

        # Broken link degrades gracefully with HTTP 200 and broken_link=True
        broken = client.get("/v1/memories/agent/b1/history", headers=headers)
        assert broken.status_code == 200
        broken_body = broken.json()
        assert [item["id"] for item in broken_body["items"]] == ["b1"]
        assert broken_body["truncated"] is False
        assert broken_body["broken_link"] is True

        # Missing starting record returns 404
        missing = client.get("/v1/memories/agent/does-not-exist/history", headers=headers)
        assert missing.status_code == 404

        # Validation on max_hops bounds
        assert client.get("/v1/memories/agent/1/history?max_hops=0", headers=headers).status_code == 422
        assert client.get("/v1/memories/agent/1/history?max_hops=51", headers=headers).status_code == 422


def test_memory_history_walks_forward_and_backward_concurrently(monkeypatch):
    module = app(monkeypatch)
    headers = {"Authorization": "Bearer gateway-test"}

    records = {
        ("agent", "1"): {
            "id": "1",
            "document": "hop 1",
            "metadata": {"lifecycle_status": "archived", "superseded_by_category": "agent", "superseded_by_id": "2"},
        },
        ("agent", "2"): {
            "id": "2",
            "document": "hop 2",
            "metadata": {
                "lifecycle_status": "archived",
                "supersedes_category": "agent",
                "supersedes_id": "1",
                "superseded_by_category": "agent",
                "superseded_by_id": "3",
            },
        },
        ("agent", "3"): {
            "id": "3",
            "document": "hop 3 (start)",
            "metadata": {
                "lifecycle_status": "archived",
                "supersedes_category": "agent",
                "supersedes_id": "2",
                "superseded_by_category": "agent",
                "superseded_by_id": "4",
            },
        },
        ("agent", "4"): {
            "id": "4",
            "document": "hop 4",
            "metadata": {
                "lifecycle_status": "archived",
                "supersedes_category": "agent",
                "supersedes_id": "3",
                "superseded_by_category": "agent",
                "superseded_by_id": "5",
            },
        },
        ("agent", "5"): {
            "id": "5",
            "document": "hop 5",
            "metadata": {"lifecycle_status": "active", "supersedes_category": "agent", "supersedes_id": "4"},
        },
    }

    first_hop_ids = {"2", "4"}
    arrived: set[str] = set()
    both_started: asyncio.Event | None = None
    in_flight = 0
    max_in_flight = 0

    class ConcurrentBarrierBackend(FakeBackend):
        async def get(self, path: str, params: dict | None = None) -> dict:
            nonlocal both_started, in_flight, max_in_flight
            self.calls.append((path, params or {}))
            parts = path.split("/")
            if len(parts) == 4 and parts[1] == "memories":
                key = (parts[2], parts[3])
                in_flight += 1
                max_in_flight = max(max_in_flight, in_flight)
                try:
                    if parts[3] in first_hop_ids:
                        if both_started is None:
                            both_started = asyncio.Event()
                        arrived.add(parts[3])
                        if arrived >= first_hop_ids:
                            both_started.set()
                        else:
                            await asyncio.wait_for(both_started.wait(), timeout=1.0)
                    if key in records:
                        return {"memory": records[key]}
                    raise HTTPException(status_code=404, detail="Memory not found")
                finally:
                    in_flight -= 1
            return await super().get(path, params)

    module.service.backend = ConcurrentBarrierBackend()

    with TestClient(module.app) as client:
        resp = client.get("/v1/memories/agent/3/history", headers=headers)
        assert resp.status_code == 200
        body = resp.json()
        assert [item["id"] for item in body["items"]] == ["1", "2", "3", "4", "5"]
        assert body["requested_index"] == 2
        assert body["truncated"] is False
        assert body["broken_link"] is False
        assert arrived == first_hop_ids
        assert max_in_flight >= 2


def test_memory_history_concurrent_reconciliation_forward_first_cycles_and_broken_links(monkeypatch):
    module = app(monkeypatch)
    headers = {"Authorization": "Bearer gateway-test"}

    records = {
        # Bidirectional 5-node chain: 1 <-> 2 <-> 3 <-> 4 <-> 5
        ("agent", "1"): {
            "id": "1",
            "document": "hop 1",
            "metadata": {"lifecycle_status": "archived", "superseded_by_category": "agent", "superseded_by_id": "2"},
        },
        ("agent", "2"): {
            "id": "2",
            "document": "hop 2",
            "metadata": {
                "lifecycle_status": "archived",
                "supersedes_category": "agent",
                "supersedes_id": "1",
                "superseded_by_category": "agent",
                "superseded_by_id": "3",
            },
        },
        ("agent", "3"): {
            "id": "3",
            "document": "hop 3",
            "metadata": {
                "lifecycle_status": "archived",
                "supersedes_category": "agent",
                "supersedes_id": "2",
                "superseded_by_category": "agent",
                "superseded_by_id": "4",
            },
        },
        ("agent", "4"): {
            "id": "4",
            "document": "hop 4",
            "metadata": {
                "lifecycle_status": "archived",
                "supersedes_category": "agent",
                "supersedes_id": "3",
                "superseded_by_category": "agent",
                "superseded_by_id": "5",
            },
        },
        ("agent", "5"): {
            "id": "5",
            "document": "hop 5",
            "metadata": {"lifecycle_status": "active", "supersedes_category": "agent", "supersedes_id": "4"},
        },
        # Cross-walk cycle: x2 -> forward x3 -> x4; x2 -> backward x1 -> x4 (no single-direction cycle)
        ("agent", "x1"): {
            "id": "x1",
            "document": "cross 1",
            "metadata": {
                "lifecycle_status": "archived",
                "supersedes_category": "agent",
                "supersedes_id": "x4",
                "superseded_by_category": "agent",
                "superseded_by_id": "x2",
            },
        },
        ("agent", "x2"): {
            "id": "x2",
            "document": "cross 2",
            "metadata": {
                "lifecycle_status": "archived",
                "supersedes_category": "agent",
                "supersedes_id": "x1",
                "superseded_by_category": "agent",
                "superseded_by_id": "x3",
            },
        },
        ("agent", "x3"): {
            "id": "x3",
            "document": "cross 3",
            "metadata": {
                "lifecycle_status": "archived",
                "supersedes_category": "agent",
                "supersedes_id": "x2",
                "superseded_by_category": "agent",
                "superseded_by_id": "x4",
            },
        },
        ("agent", "x4"): {
            "id": "x4",
            "document": "cross 4",
            "metadata": {"lifecycle_status": "active"},
        },
        # Backward broken link after one valid backward hop: missing-0 <- m1 <- m2 -> m3
        ("agent", "m1"): {
            "id": "m1",
            "document": "m1",
            "metadata": {
                "lifecycle_status": "archived",
                "supersedes_category": "agent",
                "supersedes_id": "missing-0",
                "superseded_by_category": "agent",
                "superseded_by_id": "m2",
            },
        },
        ("agent", "m2"): {
            "id": "m2",
            "document": "m2",
            "metadata": {
                "lifecycle_status": "archived",
                "supersedes_category": "agent",
                "supersedes_id": "m1",
                "superseded_by_category": "agent",
                "superseded_by_id": "m3",
            },
        },
        ("agent", "m3"): {
            "id": "m3",
            "document": "m3",
            "metadata": {"lifecycle_status": "active", "supersedes_category": "agent", "supersedes_id": "m2"},
        },
        # Immediate backward broken link: missing-z0 <- z1 -> z2
        ("agent", "z1"): {
            "id": "z1",
            "document": "z1",
            "metadata": {
                "lifecycle_status": "archived",
                "supersedes_category": "agent",
                "supersedes_id": "missing-z0",
                "superseded_by_category": "agent",
                "superseded_by_id": "z2",
            },
        },
        ("agent", "z2"): {
            "id": "z2",
            "document": "z2",
            "metadata": {"lifecycle_status": "active", "supersedes_category": "agent", "supersedes_id": "z1"},
        },
    }

    class ReconciliationBackend(FakeBackend):
        async def get(self, path: str, params: dict | None = None) -> dict:
            self.calls.append((path, params or {}))
            parts = path.split("/")
            if len(parts) == 4 and parts[1] == "memories":
                key = (parts[2], parts[3])
                if key in records:
                    return {"memory": records[key]}
                raise HTTPException(status_code=404, detail="Memory not found")
            return await super().get(path, params)

    module.service.backend = ReconciliationBackend()

    with TestClient(module.app) as client:
        # Forward-first truncation: forward takes 2 hops (4, 5), backward gets remaining 1 hop (2)
        resp = client.get("/v1/memories/agent/3/history?max_hops=3", headers=headers)
        assert resp.status_code == 200
        body = resp.json()
        assert [item["id"] for item in body["items"]] == ["2", "3", "4", "5"]
        assert body["requested_index"] == 1
        assert body["truncated"] is True
        assert body["broken_link"] is False

        # Forward uses entire budget (max_hops=2): backward hops are discarded cleanly
        resp_full_fwd = client.get("/v1/memories/agent/3/history?max_hops=2", headers=headers)
        assert resp_full_fwd.status_code == 200
        body_full_fwd = resp_full_fwd.json()
        assert [item["id"] for item in body_full_fwd["items"]] == ["3", "4", "5"]
        assert body_full_fwd["requested_index"] == 0
        assert body_full_fwd["truncated"] is True
        assert body_full_fwd["broken_link"] is False

        # Cross-walk cycle stops before duplicating x4 and sets truncated=True
        resp_cross = client.get("/v1/memories/agent/x2/history", headers=headers)
        assert resp_cross.status_code == 200
        body_cross = resp_cross.json()
        assert [item["id"] for item in body_cross["items"]] == ["x1", "x2", "x3", "x4"]
        assert body_cross["requested_index"] == 1
        assert body_cross["truncated"] is True
        assert body_cross["broken_link"] is False

        # Retained backward broken link within budget sets broken_link=True, truncated=False
        resp_bwd_broken = client.get("/v1/memories/agent/m2/history?max_hops=3", headers=headers)
        assert resp_bwd_broken.status_code == 200
        body_bwd_broken = resp_bwd_broken.json()
        assert [item["id"] for item in body_bwd_broken["items"]] == ["m1", "m2", "m3"]
        assert body_bwd_broken["truncated"] is False
        assert body_bwd_broken["broken_link"] is True

        # Backward broken link after budget is exhausted sets truncated=True, broken_link=False
        resp_bwd_capped = client.get("/v1/memories/agent/m2/history?max_hops=2", headers=headers)
        assert resp_bwd_capped.status_code == 200
        body_bwd_capped = resp_bwd_capped.json()
        assert [item["id"] for item in body_bwd_capped["items"]] == ["m1", "m2", "m3"]
        assert body_bwd_capped["truncated"] is True
        assert body_bwd_capped["broken_link"] is False

        # Immediate backward broken link when forward exhausts budget sets truncated=True, broken_link=False
        resp_imm_capped = client.get("/v1/memories/agent/z1/history?max_hops=1", headers=headers)
        assert resp_imm_capped.status_code == 200
        body_imm_capped = resp_imm_capped.json()
        assert [item["id"] for item in body_imm_capped["items"]] == ["z1", "z2"]
        assert body_imm_capped["truncated"] is True
        assert body_imm_capped["broken_link"] is False

        # Immediate backward broken link when budget remains sets broken_link=True, truncated=False
        resp_imm_broken = client.get("/v1/memories/agent/z1/history?max_hops=2", headers=headers)
        assert resp_imm_broken.status_code == 200
        body_imm_broken = resp_imm_broken.json()
        assert [item["id"] for item in body_imm_broken["items"]] == ["z1", "z2"]
        assert body_imm_broken["truncated"] is False
        assert body_imm_broken["broken_link"] is True


def test_memory_history_include_start_false_skips_start_fetch_and_validates_link_hints(monkeypatch):
    module = app(monkeypatch)
    headers = {"Authorization": "Bearer gateway-test"}

    records = {
        ("agent", "1"): {
            "id": "1",
            "document": "initial policy",
            "metadata": {
                "lifecycle_status": "archived",
                "superseded_by_category": "code",
                "superseded_by_id": "2",
            },
        },
        ("code", "2"): {
            "id": "2",
            "document": "middle policy",
            "metadata": {
                "lifecycle_status": "archived",
                "supersedes_category": "agent",
                "supersedes_id": "1",
                "superseded_by_category": "agent",
                "superseded_by_id": "3",
            },
        },
        ("agent", "3"): {
            "id": "3",
            "document": "latest policy",
            "metadata": {
                "lifecycle_status": "active",
                "supersedes_category": "code",
                "supersedes_id": "2",
            },
        },
    }

    class TrackingBackend(FakeBackend):
        async def get(self, path: str, params: dict | None = None) -> dict:
            self.calls.append((path, params or {}))
            parts = path.split("/")
            if len(parts) == 4 and parts[1] == "memories":
                key = (parts[2], parts[3])
                if key in records:
                    return {"memory": records[key]}
                raise HTTPException(status_code=404, detail="Memory not found")
            return await super().get(path, params)

    backend = TrackingBackend()
    module.service.backend = backend

    with TestClient(module.app) as client:
        resp = client.get("/v1/memories/code/2/history?include_start=false", headers=headers)
        assert resp.status_code == 200
        assert [row["id"] for row in resp.json()["items"]] == ["1", "3"]
        missing = client.get("/v1/memories/code/missing/history?include_start=false", headers=headers)
        assert missing.status_code == 404

        # Middle node with include_start=false and both hints: never fetches code/2
        backend.calls.clear()
        resp = client.get(
            "/v1/memories/code/2/history?include_start=false&supersedes_category=agent&supersedes_id=1&superseded_by_category=agent&superseded_by_id=3",
            headers=headers,
        )
        assert resp.status_code == 200
        body = resp.json()
        assert [item["id"] for item in body["items"]] == ["1", "3"]
        assert body["requested"] == {"category": "code", "id": "2"}
        assert body["requested_index"] == 1
        assert body["head"] == {"category": "agent", "id": "3", "lifecycle_status": "active"}
        assert body["count"] == 2
        assert body["truncated"] is False
        assert body["broken_link"] is False
        fetched_paths = [call[0] for call in backend.calls if not call[0].endswith("/history")]
        assert "/memories/code/2" not in fetched_paths
        assert set(fetched_paths) == {"/memories/agent/1", "/memories/agent/3"}

        # Head node with include_start=false and supersedes hint only: head is None, requested_index is 2
        backend.calls.clear()
        resp_head = client.get(
            "/v1/memories/agent/3/history?include_start=false&supersedes_category=code&supersedes_id=2",
            headers=headers,
        )
        assert resp_head.status_code == 200
        body_head = resp_head.json()
        assert [item["id"] for item in body_head["items"]] == ["1", "2"]
        assert body_head["requested_index"] == 2
        assert body_head["head"] is None
        assert body_head["truncated"] is False
        assert body_head["broken_link"] is False
        assert "/memories/agent/3" not in [call[0] for call in backend.calls]

        # Broken link hint with include_start=false returns empty items and broken_link=True
        backend.calls.clear()
        resp_broken = client.get(
            "/v1/memories/agent/3/history?include_start=false&supersedes_category=agent&supersedes_id=missing",
            headers=headers,
        )
        assert resp_broken.status_code == 200
        body_broken = resp_broken.json()
        assert body_broken["items"] == []
        assert body_broken["requested_index"] == 0
        assert body_broken["head"] is None
        assert body_broken["broken_link"] is True
        assert body_broken["truncated"] is False
        assert [call[0] for call in backend.calls if not call[0].endswith("/history")] == [
            "/memories/agent/missing"
        ]

        # Malformed link-hint parameters are rejected with 422
        assert (
            client.get(
                "/v1/memories/agent/3/history?include_start=false&supersedes_category=invalid_cat&supersedes_id=1",
                headers=headers,
            ).status_code
            == 422
        )
        assert (
            client.get(
                "/v1/memories/agent/3/history?include_start=false&supersedes_id=../bad",
                headers=headers,
            ).status_code
            == 422
        )
        assert (
            client.get(
                "/v1/memories/agent/3/history?include_start=false&superseded_by_category=agent",
                headers=headers,
            ).status_code
            == 422
        )
        assert (
            client.get(
                "/v1/memories/agent/3/history?include_start=false&supersedes_category=agent",
                headers=headers,
            ).status_code
            == 422
        )
        assert (
            client.get(
                "/v1/memories/agent/3/history?include_start=false&superseded_by_id=bad.id",
                headers=headers,
            ).status_code
            == 422
        )

        # Default REST and MCP callers remain unchanged (include_start=True by default)
        backend.calls.clear()
        default_resp = client.get("/v1/memories/code/2/history", headers=headers)
        assert default_resp.status_code == 200
        default_body = default_resp.json()
        assert [item["id"] for item in default_body["items"]] == ["1", "2", "3"]
        assert default_body["requested_index"] == 1
        assert default_body["head"]["id"] == "3"
        assert "/memories/code/2" in [call[0] for call in backend.calls]

        mcp_result = asyncio.run(module.memory_history("code", "2"))
        assert [item["id"] for item in mcp_result["items"]] == ["1", "2", "3"]
        assert mcp_result["requested_index"] == 1


def test_memory_history_backward_walk_stops_when_shared_budget_exhausted(monkeypatch):
    module = app(monkeypatch)
    headers = {"Authorization": "Bearer gateway-test"}

    # Build a 17-node bidirectional chain: n0 <-> n1 <-> ... <-> n16, starting from n8
    # Forward has 8 hops (n9..n16), backward has 8 hops (n7..n0).
    records: dict[tuple[str, str], dict] = {}
    for i in range(17):
        meta: dict[str, str] = {"lifecycle_status": "active" if i == 16 else "archived"}
        if i > 0:
            meta["supersedes_category"] = "agent"
            meta["supersedes_id"] = f"n{i - 1}"
        if i < 16:
            meta["superseded_by_category"] = "agent"
            meta["superseded_by_id"] = f"n{i + 1}"
        records[("agent", f"n{i}")] = {"id": f"n{i}", "document": f"doc {i}", "metadata": meta}

    class TimedBackend(FakeBackend):
        async def get(self, path: str, params: dict | None = None) -> dict:
            self.calls.append((path, params or {}))
            parts = path.split("/")
            if len(parts) == 4 and parts[1] == "memories":
                key = (parts[2], parts[3])
                # Slight delay on backward hops so forward advances first and shares its live count
                node_num = int(key[1][1:])
                if node_num < 8:
                    await asyncio.sleep(0.005)
                else:
                    await asyncio.sleep(0.001)
                if key in records:
                    return {"memory": records[key]}
                raise HTTPException(status_code=404, detail="Memory not found")
            return await super().get(path, params)

    backend = TimedBackend()
    module.service.backend = backend

    with TestClient(module.app) as client:
        # With max_hops=6 and 8 forward hops, forward uses all 6 hops; backward should stop far below 6 hops.
        backend.calls.clear()
        resp = client.get(
            "/v1/memories/agent/n8/history?max_hops=6&include_start=false&supersedes_category=agent&supersedes_id=n7&superseded_by_category=agent&superseded_by_id=n9",
            headers=headers,
        )
        assert resp.status_code == 200
        body = resp.json()
        assert [item["id"] for item in body["items"]] == ["n9", "n10", "n11", "n12", "n13", "n14"]
        assert body["requested_index"] == 0
        assert body["truncated"] is True
        assert body["broken_link"] is False
        # Without shared budget, backward would fetch all 6 hops (12 total calls).
        # With shared budget, backward stops early once forward_count grows.
        backward_calls = [
            c[0]
            for c in backend.calls
            if not c[0].endswith("/history") and int(c[0].rsplit("/n", 1)[1]) < 8
        ]
        assert len(backward_calls) < 6, f"expected backward walk to stop early, got {backward_calls}"
        assert "/memories/agent/n8" not in [c[0] for c in backend.calls]


def test_memory_history_uses_single_backend_request_when_supported(monkeypatch):
    module = app(monkeypatch)
    headers = {"Authorization": "Bearer gateway-test"}

    class SingleRequestHistoryBackend(FakeBackend):
        async def get(self, path: str, params: dict | None = None) -> dict:
            self.calls.append((path, params or {}))
            if path == "/memories/agent/2/history":
                return {
                    "success": True,
                    "items": [
                        {
                            "category": "documents",
                            "id": "1",
                            "document": "v1 initial spec",
                            "metadata": {
                                "lifecycle_status": "archived",
                                "recorded_at": "2026-01-01T00:00:00Z",
                                "superseded_by_category": "agent",
                                "superseded_by_id": "2",
                            },
                        },
                        {
                            "category": "agent",
                            "id": "2",
                            "document": "v2 middle revision",
                            "metadata": {
                                "kind": "decision",
                                "lifecycle_status": "forgotten",
                                "recorded_at": "2026-02-01T00:00:00Z",
                                "supersedes_category": "documents",
                                "supersedes_id": "1",
                                "superseded_by_category": "agent",
                                "superseded_by_id": "3",
                            },
                        },
                        {
                            "category": "agent",
                            "id": "3",
                            "document": "v3 active head",
                            "metadata": {
                                "kind": "decision",
                                "lifecycle_status": "active",
                                "recorded_at": "2026-03-01T00:00:00Z",
                                "supersedes_category": "agent",
                                "supersedes_id": "2",
                            },
                        },
                    ],
                    "requested": {"category": "agent", "id": "2"},
                    "requested_index": 1,
                    "count": 3,
                    "max_hops": 20,
                    "truncated": False,
                    "broken_link": False,
                }
            if path == "/memories/agent/3/history":
                return {
                    "success": True,
                    "items": [
                        {
                            "category": "documents",
                            "id": "1",
                            "document": "v1 initial spec",
                            "metadata": {"lifecycle_status": "archived"},
                        },
                        {
                            "category": "agent",
                            "id": "2",
                            "document": "v2 middle revision",
                            "metadata": {"lifecycle_status": "forgotten"},
                        },
                    ],
                    "requested": {"category": "agent", "id": "3"},
                    "requested_index": 2,
                    "count": 2,
                    "max_hops": 15,
                    "truncated": False,
                    "broken_link": False,
                }
            raise AssertionError(f"Unexpected per-hop backend call: {path}")

    backend = SingleRequestHistoryBackend()
    module.service.backend = backend

    with TestClient(module.app) as client:
        resp = client.get("/v1/memories/agent/2/history", headers=headers)
        assert resp.status_code == 200
        body = resp.json()
        assert [(item["category"], item["id"]) for item in body["items"]] == [
            ("documents", "1"),
            ("agent", "2"),
            ("agent", "3"),
        ]
        assert body["requested"] == {"category": "agent", "id": "2"}
        assert body["requested_index"] == 1
        assert body["head"] == {"category": "agent", "id": "3", "lifecycle_status": "active"}
        assert body["count"] == 3
        assert body["truncated"] is False
        assert body["broken_link"] is False
        assert len(backend.calls) == 1
        assert backend.calls[0] == (
            "/memories/agent/2/history",
            {
                "max_hops": 20,
                "document_limit": 512,
                "include_start": True,
                "allowed_categories": ",".join(module.DEFAULT_CATEGORIES),
            },
        )

        # include_start=false with link hints forwards hints in 1 call and sets head=None at head
        backend.calls.clear()
        resp_hints = client.get(
            "/v1/memories/agent/3/history?max_hops=15&include_start=false&supersedes_category=agent&supersedes_id=2",
            headers=headers,
        )
        assert resp_hints.status_code == 200
        hints_body = resp_hints.json()
        assert [item["id"] for item in hints_body["items"]] == ["1", "2"]
        assert hints_body["requested_index"] == 2
        assert hints_body["head"] is None
        assert len(backend.calls) == 1
        assert backend.calls[0] == (
            "/memories/agent/3/history",
            {
                "max_hops": 15,
                "document_limit": 512,
                "include_start": False,
                "allowed_categories": ",".join(module.DEFAULT_CATEGORIES),
                "supersedes_category": "agent",
                "supersedes_id": "2",
            },
        )


def test_memory_history_propagates_allowed_categories_and_enforces_boundary_truncation(monkeypatch):
    monkeypatch.setenv("MEMORY_GATEWAY_CATEGORIES", "agent,code")
    module = app(monkeypatch)
    assert module.DEFAULT_CATEGORIES == ["agent", "code"]
    headers = {"Authorization": "Bearer gateway-test"}

    # Records matching the synthetic cross-category scenario: emails/99 <- agent/1 -> obsidian/7
    legacy_records = {
        ("emails", "99"): {
            "id": "99",
            "document": "private email body",
            "metadata": {
                "lifecycle_status": "archived",
                "superseded_by_category": "agent",
                "superseded_by_id": "1",
            },
        },
        ("agent", "1"): {
            "id": "1",
            "document": "coding agent memory",
            "metadata": {
                "lifecycle_status": "active",
                "supersedes_category": "emails",
                "supersedes_id": "99",
                "superseded_by_category": "obsidian",
                "superseded_by_id": "7",
            },
        },
        ("obsidian", "7"): {
            "id": "7",
            "document": "private obsidian note",
            "metadata": {
                "lifecycle_status": "active",
                "supersedes_category": "agent",
                "supersedes_id": "1",
            },
        },
    }

    class OlderUnfilteredHistoryBackend(FakeBackend):
        async def get(self, path: str, params: dict | None = None) -> dict:
            self.calls.append((path, params or {}))
            if path == "/memories/agent/1/history":
                # Simulates an older memorex-api ignoring allowed_categories
                return {
                    "success": True,
                    "items": [
                        {"category": "emails", **legacy_records[("emails", "99")]},
                        {"category": "agent", **legacy_records[("agent", "1")]},
                        {"category": "obsidian", **legacy_records[("obsidian", "7")]},
                    ],
                    "requested": {"category": "agent", "id": "1"},
                    "requested_index": 1,
                    "count": 3,
                    "max_hops": 20,
                    "truncated": False,
                    "broken_link": False,
                }
            if path == "/memories/agent/3/history":
                # Mid-chain disallowed hops in both directions:
                # agent/1 <- emails/2 <- agent/3 -> code/4 -> obsidian/5 -> agent/6
                return {
                    "success": True,
                    "items": [
                        {"category": "agent", "id": "1", "document": "beyond disallowed backward", "metadata": {"lifecycle_status": "archived"}},
                        {"category": "emails", "id": "2", "document": "disallowed email", "metadata": {"lifecycle_status": "archived"}},
                        {"category": "agent", "id": "3", "document": "start agent", "metadata": {"lifecycle_status": "superseded"}},
                        {"category": "code", "id": "4", "document": "allowed code", "metadata": {"lifecycle_status": "superseded"}},
                        {"category": "obsidian", "id": "5", "document": "disallowed obsidian", "metadata": {"lifecycle_status": "superseded"}},
                        {"category": "agent", "id": "6", "document": "beyond disallowed forward", "metadata": {"lifecycle_status": "active"}},
                    ],
                    "requested": {"category": "agent", "id": "3"},
                    "requested_index": 2,
                    "count": 6,
                    "max_hops": 20,
                    "truncated": False,
                    "broken_link": False,
                }
            if path == "/memories/agent/20/history":
                # include_start=False where backward is allowed and immediate forward is disallowed
                return {
                    "success": True,
                    "items": [
                        {"category": "agent", "id": "19", "document": "prev allowed", "metadata": {"lifecycle_status": "archived"}},
                        {"category": "obsidian", "id": "21", "document": "next disallowed", "metadata": {"lifecycle_status": "active"}},
                    ],
                    "requested": {"category": "agent", "id": "20"},
                    "requested_index": 1,
                    "count": 2,
                    "max_hops": 20,
                    "truncated": False,
                    "broken_link": False,
                }
            parts = path.split("/")
            if len(parts) == 4 and parts[1] == "memories":
                key = (parts[2], parts[3])
                if key in legacy_records:
                    return {"memory": legacy_records[key]}
                raise HTTPException(status_code=404, detail="Memory not found")
            return await super().get(path, params)

    backend = OlderUnfilteredHistoryBackend()
    module.service.backend = backend

    # Compare against _history_legacy_walk directly on the same records
    legacy_result = asyncio.run(
        module.service._history_legacy_walk(
            "agent",
            "1",
            max_hops=20,
            include_start=True,
            hop_document_limit=512,
            resolved_supersedes_category=None,
            resolved_supersedes_id=None,
            resolved_superseded_by_category=None,
            resolved_superseded_by_id=None,
        )
    )
    backend.calls.clear()

    with TestClient(module.app) as client:
        # REST route: sends allowed_categories="agent,code" and truncates disallowed hops
        rest_resp = client.get("/v1/memories/agent/1/history", headers=headers)
        assert rest_resp.status_code == 200
        rest_body = rest_resp.json()
        assert [(i["category"], i["id"]) for i in rest_body["items"]] == [("agent", "1")]
        assert rest_body["requested"] == {"category": "agent", "id": "1"}
        assert rest_body["requested_index"] == 0
        assert rest_body["count"] == 1
        assert rest_body["head"] == {"category": "agent", "id": "1", "lifecycle_status": "superseded"}
        assert rest_body["broken_link"] is True
        assert rest_body["truncated"] is False
        assert backend.calls[0] == (
            "/memories/agent/1/history",
            {
                "max_hops": 20,
                "document_limit": 512,
                "include_start": True,
                "allowed_categories": "agent,code",
            },
        )

        # Matches _history_legacy_walk semantics identically
        assert rest_body == legacy_result

        # MCP tool produces identical result and sends allowed_categories="agent,code"
        backend.calls.clear()
        mcp_body = asyncio.run(module.memory_history("agent", "1"))
        assert mcp_body == rest_body
        assert backend.calls[0][1]["allowed_categories"] == "agent,code"

        # Mid-chain truncation drops items AT AND BEYOND the first disallowed hop in each direction
        mid_resp = client.get("/v1/memories/agent/3/history", headers=headers)
        assert mid_resp.status_code == 200
        mid_body = mid_resp.json()
        assert [(i["category"], i["id"]) for i in mid_body["items"]] == [("agent", "3"), ("code", "4")]
        assert mid_body["requested_index"] == 0
        assert mid_body["count"] == 2
        assert mid_body["head"] == {"category": "code", "id": "4", "lifecycle_status": "superseded"}
        assert mid_body["broken_link"] is True

        # include_start=false with immediate disallowed forward hop sets head=None
        no_start_resp = client.get("/v1/memories/agent/20/history?include_start=false", headers=headers)
        assert no_start_resp.status_code == 200
        no_start_body = no_start_resp.json()
        assert [(i["category"], i["id"]) for i in no_start_body["items"]] == [("agent", "19")]
        assert no_start_body["requested_index"] == 1
        assert no_start_body["count"] == 1
        assert no_start_body["head"] is None
        assert no_start_body["broken_link"] is True


def test_memory_history_legacy_fallback_only_on_405_or_route_404(monkeypatch):
    module = app(monkeypatch)
    headers = {"Authorization": "Bearer gateway-test"}

    records = {
        ("agent", "1"): {
            "id": "1",
            "document": "v1",
            "metadata": {"lifecycle_status": "archived", "superseded_by_category": "agent", "superseded_by_id": "2"},
        },
        ("agent", "2"): {
            "id": "2",
            "document": "v2",
            "metadata": {"lifecycle_status": "active", "supersedes_category": "agent", "supersedes_id": "1"},
        },
    }

    with TestClient(module.app) as client:
        for status_code, detail, should_fallback in (
            (405, "Method Not Allowed", True),
            (404, "Not Found", True),
            (404, "Memory not found", False),
        ):
            class FallbackBackend(FakeBackend):
                async def get(self, path: str, params: dict | None = None) -> dict:
                    self.calls.append((path, params or {}))
                    if path.endswith("/history"):
                        raise HTTPException(status_code=status_code, detail=detail)
                    parts = path.split("/")
                    if len(parts) == 4 and parts[1] == "memories":
                        key = (parts[2], parts[3])
                        if key in records:
                            return {"memory": records[key]}
                        raise HTTPException(status_code=404, detail="Memory not found")
                    return await super().get(path, params)

            backend = FallbackBackend()
            module.service.backend = backend

            resp = client.get("/v1/memories/agent/1/history", headers=headers)
            if should_fallback:
                assert resp.status_code == 200
                assert [i["id"] for i in resp.json()["items"]] == ["1", "2"]
                assert any(p == "/memories/agent/1" for p, _ in backend.calls)
            else:
                assert resp.status_code == 404
                assert resp.json()["detail"] == "Memory not found"
                assert [p for p, _ in backend.calls] == ["/memories/agent/1/history"]


def test_memory_history_include_diff_rest_mcp_clipping_and_legacy(monkeypatch):
    module = app(monkeypatch)
    headers = {"Authorization": "Bearer gateway-test"}

    long_old = "\n".join(f"old line {i}: " + ("x" * 40) for i in range(60))
    long_new = "\n".join(f"new line {i}: " + ("y" * 40) for i in range(60))

    raw_chain = [
        {
            "category": "agent",
            "id": "v1",
            "document": "Policy header\nRotate tokens every 90 days.\nAudit weekly.",
            "metadata": {
                "lifecycle_status": "archived",
                "recorded_at": "2026-10-01T00:00:00Z",
                "superseded_by_category": "agent",
                "superseded_by_id": "v2",
            },
        },
        {
            "category": "agent",
            "id": "v2",
            "document": "Policy header\nRotate tokens every 30 days.\nAudit weekly.",
            "metadata": {
                "lifecycle_status": "archived",
                "recorded_at": "2026-11-01T00:00:00Z",
                "supersedes_category": "agent",
                "supersedes_id": "v1",
                "superseded_by_category": "agent",
                "superseded_by_id": "v3",
            },
        },
        {
            "category": "agent",
            "id": "v3",
            "document": "Policy header\nRotate tokens every 30 days.\nAudit weekly.",
            "metadata": {
                "lifecycle_status": "archived",
                "recorded_at": "2026-11-15T00:00:00Z",
                "supersedes_category": "agent",
                "supersedes_id": "v2",
                "superseded_by_category": "agent",
                "superseded_by_id": "v4",
            },
        },
        {
            "category": "agent",
            "id": "v4",
            "document": long_old,
            "metadata": {
                "lifecycle_status": "archived",
                "recorded_at": "2026-12-01T00:00:00Z",
                "supersedes_category": "agent",
                "supersedes_id": "v3",
                "superseded_by_category": "agent",
                "superseded_by_id": "v5",
            },
        },
        {
            "category": "agent",
            "id": "v5",
            "document": long_new,
            "metadata": {
                "lifecycle_status": "active",
                "recorded_at": "2026-12-10T00:00:00Z",
                "supersedes_category": "agent",
                "supersedes_id": "v4",
            },
        },
    ]

    class DiffHistoryBackend(FakeBackend):
        async def get(self, path: str, params: dict | None = None) -> dict:
            self.calls.append((path, params or {}))
            if path == "/memories/agent/v2/history":
                doc_limit = int((params or {}).get("document_limit", 512))
                include_start = bool((params or {}).get("include_start", True))
                sliced = [
                    {**row, "document": row["document"][:doc_limit]}
                    for row in raw_chain
                    if include_start or row["id"] != "v2"
                ]
                return {
                    "items": sliced,
                    "requested": {"category": "agent", "id": "v2"},
                    "requested_index": 1,
                    "truncated": False,
                    "broken_link": False,
                }
            return await super().get(path, params)

    backend = DiffHistoryBackend()
    module.service.backend = backend

    with TestClient(module.app) as client:
        # Default call keeps document_limit=512 and emits no diff fields
        default_resp = client.get("/v1/memories/agent/v2/history", headers=headers)
        assert default_resp.status_code == 200
        default_body = default_resp.json()
        assert backend.calls[-1][1]["document_limit"] == 512
        for item in default_body["items"]:
            assert "diff" not in item
            assert "diff_clipped" not in item

        # Opt-in include_diff=true requests document_limit=4000 and attaches bounded diffs
        diff_resp = client.get("/v1/memories/agent/v2/history?include_diff=true", headers=headers)
        assert diff_resp.status_code == 200
        diff_body = diff_resp.json()
        assert backend.calls[-1][1]["document_limit"] == 4000
        items = diff_body["items"]
        assert len(items) == 5

        # Oldest revision omits diff
        assert "diff" not in items[0]
        assert "diff_clipped" not in items[0]

        # Changed revision includes unified diff
        assert items[1]["diff_clipped"] is False
        assert "--- agent/v1" in items[1]["diff"]
        assert "+++ agent/v2" in items[1]["diff"]
        assert "-Rotate tokens every 90 days." in items[1]["diff"]
        assert "+Rotate tokens every 30 days." in items[1]["diff"]

        # Identical consecutive revision omits diff
        assert "diff" not in items[2]
        assert "diff_clipped" not in items[2]

        # Large diff is bounded and marks diff_clipped=True
        assert items[4]["diff_clipped"] is True
        assert len(items[4]["diff"]) <= module.HISTORY_DIFF_MAX_CHARS
        assert len(items[4]["diff"].splitlines()) <= module.HISTORY_DIFF_MAX_LINES

        # include_start=false&include_diff=true skips diff across the omitted start node
        gap_resp = client.get(
            "/v1/memories/agent/v2/history?include_start=false&include_diff=true",
            headers=headers,
        )
        assert gap_resp.status_code == 200
        gap_items = gap_resp.json()["items"]
        assert [i["id"] for i in gap_items] == ["v1", "v3", "v4", "v5"]
        assert "diff" not in gap_items[0]
        assert "diff" not in gap_items[1]  # v3 followed omitted v2
        assert "diff" in gap_items[2]      # v4 followed v3 directly

    # MCP memory_history tool supports include_diff=True
    mcp_default = asyncio.run(module.memory_history("agent", "v2"))
    assert all("diff" not in item for item in mcp_default["items"])
    mcp_diff = asyncio.run(module.memory_history("agent", "v2", include_diff=True))
    assert "-Rotate tokens every 90 days." in mcp_diff["items"][1]["diff"]
    assert "+Rotate tokens every 30 days." in mcp_diff["items"][1]["diff"]

    # Legacy fallback path also honors include_diff=True and document_limit=4000
    records = {(row["category"], row["id"]): row for row in raw_chain[:2]}

    class LegacyDiffBackend(FakeBackend):
        async def get(self, path: str, params: dict | None = None) -> dict:
            self.calls.append((path, params or {}))
            if path.endswith("/history"):
                raise HTTPException(status_code=405, detail="Method Not Allowed")
            parts = path.split("/")
            if len(parts) == 4 and parts[1] == "memories":
                key = (parts[2], parts[3])
                if key in records:
                    limit = int((params or {}).get("document_limit", 512))
                    row = records[key]
                    return {"memory": {**row, "document": row["document"][:limit]}}
                raise HTTPException(status_code=404, detail="Memory not found")
            return await super().get(path, params)

    legacy_backend = LegacyDiffBackend()
    module.service.backend = legacy_backend
    legacy_diff = asyncio.run(module.memory_history("agent", "v2", include_diff=True))
    assert any(
        p == "/memories/agent/v1" and params.get("document_limit") == 4000
        for p, params in legacy_backend.calls
    )
    assert "diff" not in legacy_diff["items"][0]
    assert "-Rotate tokens every 90 days." in legacy_diff["items"][1]["diff"]
    assert "+Rotate tokens every 30 days." in legacy_diff["items"][1]["diff"]


def test_recall_min_score_validation_filtering_explain_and_cache_invariance(monkeypatch):
    module = app(monkeypatch)
    headers = {"Authorization": "Bearer gateway-test"}

    class ScoredBackend(FakeBackend):
        async def post(self, path: str, payload: dict) -> dict:
            self.calls.append((path, payload))
            if path in ("/search", "/search-multi"):
                return {
                    "results": [
                        {
                            "id": "rerank-high",
                            "category": "agent",
                            "document": "high rerank",
                            "metadata": {"summary": "high rerank"},
                            "score": 0.2,
                            "rerank_score": 0.85,
                        },
                        {
                            "id": "rerank-zero",
                            "category": "agent",
                            "document": "zero rerank overrides high hybrid",
                            "metadata": {"summary": "zero rerank"},
                            "score": 0.95,
                            "rerank_score": 0.0,
                        },
                        {
                            "id": "hybrid-exact",
                            "category": "agent",
                            "document": "exact boundary",
                            "metadata": {"summary": "exact boundary"},
                            "score": 0.6,
                        },
                        {
                            "id": "hybrid-low",
                            "category": "agent",
                            "document": "low hybrid",
                            "metadata": {"summary": "low hybrid"},
                            "score": 0.59,
                        },
                        {
                            "id": "unscored",
                            "category": "agent",
                            "document": "no score",
                            "metadata": {"summary": "no score"},
                        },
                    ],
                    "explanation": {"reranker_applied": True, "latency_ms": 4.2},
                }
            return await super().post(path, payload)

    module.service.backend = ScoredBackend()

    with TestClient(module.app) as client:
        # 1. Invalid min_score values rejected with HTTP 422 without calling backend
        for bad in (-0.01, 1.01, "0.5", "high", "", "   ", True, False, 10**400, -10**400):
            resp = client.post(
                "/v1/recall",
                headers=headers,
                json={"query": "q", "categories": ["agent"], "min_score": bad},
            )
            assert resp.status_code == 422, f"expected 422 for min_score={bad!r}"

        for raw_token in ("NaN", "Infinity", "-Infinity"):
            resp = client.post(
                "/v1/recall",
                headers={**headers, "Content-Type": "application/json"},
                content=f'{{"query": "q", "categories": ["agent"], "min_score": {raw_token}}}',
            )
            assert resp.status_code == 422, f"expected 422 for raw min_score={raw_token}"

        assert module.service.backend.calls == []

        # Integer boundary values 0 and 1 still validate as floats 0.0 and 1.0
        zero_model = module.MemoryRecall(query="q", min_score=0)
        one_model = module.MemoryRecall(query="q", min_score=1)
        assert type(zero_model.min_score) is float and zero_model.min_score == 0.0
        assert type(one_model.min_score) is float and one_model.min_score == 1.0

        int_one_resp = client.post(
            "/v1/recall",
            headers=headers,
            json={"query": "q", "categories": ["agent"], "min_score": 1, "explain": True},
        )
        assert int_one_resp.status_code == 200
        assert int_one_resp.json()["explanation"]["scope"]["min_score"] == 1.0
        module.service.backend.calls.clear()

        # 2. Omitted min_score and min_score=0.0 return identical results and omit min_score from backend payload
        default_resp = client.post(
            "/v1/recall",
            headers=headers,
            json={"query": "q", "categories": ["agent", "code"], "limit": 5},
        ).json()
        zero_resp = client.post(
            "/v1/recall",
            headers=headers,
            json={"query": "q", "categories": ["agent", "code"], "limit": 5, "min_score": 0.0},
        ).json()
        assert default_resp == zero_resp
        assert [row["id"] for row in default_resp["results"]] == [
            "rerank-high",
            "rerank-zero",
            "hybrid-exact",
            "hybrid-low",
            "unscored",
        ]
        # Backend payloads must be identical and never contain min_score (cache key reuse)
        assert module.service.backend.calls[-2] == module.service.backend.calls[-1]
        assert "min_score" not in module.service.backend.calls[-1][1]

        # 3. Cutoff at 0.6 keeps rerank_score=0.85 and score=0.6, drops rerank_score=0.0, score=0.59, unscored
        cutoff_resp = client.post(
            "/v1/recall",
            headers=headers,
            json={
                "query": "q",
                "categories": ["agent", "code"],
                "limit": 5,
                "min_score": 0.6,
                "explain": True,
            },
        ).json()
        assert [row["id"] for row in cutoff_resp["results"]] == ["rerank-high", "hybrid-exact"]
        assert cutoff_resp["explanation"]["scope"]["min_score"] == 0.6
        assert cutoff_resp["explanation"]["dropped"]["below_min_score"] == 3
        assert "min_score" not in module.service.backend.calls[-1][1]

        # 4. Cutoff above all candidates returns empty results (abstention)
        abstain_resp = client.post(
            "/v1/recall",
            headers=headers,
            json={
                "query": "unrelated",
                "categories": ["agent"],
                "limit": 5,
                "min_score": 0.9,
                "explain": True,
            },
        ).json()
        assert abstain_resp["results"] == []
        assert abstain_resp["explanation"]["scope"]["min_score"] == 0.9
        assert abstain_resp["explanation"]["dropped"]["below_min_score"] == 5


def test_recall_min_score_filters_before_compact_dedupe_and_limit(monkeypatch):
    module = app(monkeypatch)
    headers = {"Authorization": "Bearer gateway-test"}

    class DedupeBackend(FakeBackend):
        async def post(self, path: str, payload: dict) -> dict:
            self.calls.append((path, payload))
            if path == "/search":
                return {
                    "results": [
                        {
                            "id": "low-dup",
                            "document": "same summary",
                            "metadata": {"summary": "same summary"},
                            "score": 0.3,
                        },
                        {
                            "id": "high-dup",
                            "document": "same summary",
                            "metadata": {"summary": "same summary"},
                            "score": 0.85,
                        },
                        {
                            "id": "high-second",
                            "document": "second summary",
                            "metadata": {"summary": "second summary"},
                            "score": 0.8,
                        },
                    ]
                }
            return await super().post(path, payload)

    module.service.backend = DedupeBackend()

    with TestClient(module.app) as client:
        resp = client.post(
            "/v1/recall",
            headers=headers,
            json={
                "query": "q",
                "categories": ["agent"],
                "compact": True,
                "limit": 1,
                "min_score": 0.7,
                "explain": True,
            },
        ).json()
        # low-dup must be dropped by min_score before consuming the compact summary key
        assert [row["id"] for row in resp["results"]] == ["high-dup"]
        assert resp["explanation"]["dropped"]["below_min_score"] == 1
        assert resp["explanation"]["dropped"]["duplicate_summary"] == 0
        assert resp["explanation"]["dropped"]["limit_trimmed"] == 1


def test_recall_compact_forwards_bounded_document_max_chars_default_and_override(monkeypatch):
    module = app(monkeypatch)
    headers = {"Authorization": "Bearer gateway-test"}

    class CapturingBackend(FakeBackend):
        async def post(self, path: str, payload: dict) -> dict:
            self.calls.append((path, payload))
            if path in ("/search", "/search-multi"):
                cap = payload.get("document_max_chars")
                doc = "Compact summary body " + ("x" * 2000)
                if cap is not None:
                    doc = doc[:cap]
                category = payload.get("category") or (payload.get("categories") or ["agent"])[0]
                return {
                    "results": [
                        {
                            "id": "c-1",
                            "category": category,
                            "document": doc,
                            "metadata": {"source": "agent", "recorded_at": "2026-04-10T10:00:00Z"},
                            "score": 0.9,
                        }
                    ]
                }
            return await super().post(path, payload)

    module.service.backend = CapturingBackend()

    with TestClient(module.app) as client:
        # Single-category compact recall defaults to COMPACT_DOCUMENT_MAX_CHARS (1024)
        res_single = client.post(
            "/v1/recall",
            headers=headers,
            json={"query": "summary", "categories": ["agent"], "compact": True},
        )
        assert res_single.status_code == 200
        path, payload = module.service.backend.calls[-1]
        assert path == "/search"
        assert payload["document_max_chars"] == module.COMPACT_DOCUMENT_MAX_CHARS
        hit = res_single.json()["results"][0]
        assert set(hit.keys()) >= {"category", "id", "summary"}
        assert len(hit["summary"]) <= 260

        # Multi-category compact recall also defaults to COMPACT_DOCUMENT_MAX_CHARS (1024)
        res_multi = client.post(
            "/v1/recall",
            headers=headers,
            json={"query": "summary", "categories": ["agent", "code"], "compact": True},
        )
        assert res_multi.status_code == 200
        path, payload = module.service.backend.calls[-1]
        assert path == "/search-multi"
        assert payload["document_max_chars"] == module.COMPACT_DOCUMENT_MAX_CHARS

        # Explicit document_max_chars overrides compact default
        res_override = client.post(
            "/v1/recall",
            headers=headers,
            json={"query": "summary", "categories": ["agent", "code"], "compact": True, "document_max_chars": 512},
        )
        assert res_override.status_code == 200
        _, payload = module.service.backend.calls[-1]
        assert payload["document_max_chars"] == 512


def test_overview_forwards_document_max_chars_default_override_and_validation(monkeypatch):
    module = app(monkeypatch)
    headers = {"Authorization": "Bearer gateway-test"}

    with TestClient(module.app) as client:
        # Default GET /v1/overview forwards OVERVIEW_DOCUMENT_MAX_CHARS (260)
        res_default = client.get("/v1/overview?sample_limit=5", headers=headers)
        assert res_default.status_code == 200
        data_default = res_default.json()
        assert data_default["sample_limit"] == 5
        assert set(data_default.keys()) == {"categories", "loaded_statuses", "sample_limit", "generated_at"}
        recent_calls = module.service.backend.calls[-len(module.DEFAULT_CATEGORIES):]
        assert all(
            params == {"limit": 5, "offset": 0, "document_max_chars": module.OVERVIEW_DOCUMENT_MAX_CHARS}
            for _, params in recent_calls
        )

        # Explicit document_max_chars override
        for boundary in (1, 1500, 500000):
            res_custom = client.get(
                f"/v1/overview?sample_limit=3&document_max_chars={boundary}",
                headers=headers,
            )
            assert res_custom.status_code == 200
            recent_calls = module.service.backend.calls[-len(module.DEFAULT_CATEGORIES):]
            assert all(params["document_max_chars"] == boundary for _, params in recent_calls)

        # Invalid values return 422
        for invalid in (0, -1, 500001):
            res_bad = client.get(
                f"/v1/overview?document_max_chars={invalid}",
                headers=headers,
            )
            assert res_bad.status_code == 422

    # MCP memory_overview tool defaults to 260, forwards custom values, and validates bounds/booleans
    asyncio.run(module.memory_overview(sample_limit=4))
    recent_calls = module.service.backend.calls[-len(module.DEFAULT_CATEGORIES):]
    assert all(
        params == {"limit": 4, "offset": 0, "document_max_chars": module.OVERVIEW_DOCUMENT_MAX_CHARS}
        for _, params in recent_calls
    )

    asyncio.run(module.memory_overview(sample_limit=4, document_max_chars=800))
    recent_calls = module.service.backend.calls[-len(module.DEFAULT_CATEGORIES):]
    assert all(params["document_max_chars"] == 800 for _, params in recent_calls)

    for invalid in (0, -10, 500001, True, False):
        with pytest.raises(ValueError):
            asyncio.run(module.memory_overview(sample_limit=4, document_max_chars=invalid))


def test_compact_dedup_summary_helper_boundaries(monkeypatch):
    module = app(monkeypatch)
    cap = 1024

    # Document fallback at exact cap or above skips dedup
    at_cap = {"category": "agent", "document": "a" * cap, "metadata": {"project": "alpha"}}
    above_cap = {"category": "agent", "document": "a" * (cap + 50), "metadata": {"project": "alpha"}}
    below_cap = {"category": "agent", "document": "a" * (cap - 1), "metadata": {"project": "alpha"}}
    assert module.compact_dedup_summary(at_cap, cap) is None
    assert module.compact_dedup_summary(above_cap, cap) is None
    assert module.compact_dedup_summary(below_cap, cap) == "a" * (cap - 1)

    # Whitespace-heavy fallback document that hits raw truncation cap still skips dedup
    whitespace_at_cap = {
        "category": "agent",
        "document": ("word   " * 200)[:cap],
        "metadata": {"project": "alpha"},
    }
    assert len(whitespace_at_cap["document"]) == cap
    assert len(" ".join(whitespace_at_cap["document"].split())) < cap
    assert module.compact_dedup_summary(whitespace_at_cap, cap) is None

    # Explicit enrichment_summary or summary still deduplicates even when raw document hits cap
    enriched = {
        "category": "agent",
        "document": "a" * cap,
        "metadata": {"enrichment_title": "Note", "enrichment_summary": "Concise summary"},
    }
    explicit = {
        "category": "agent",
        "document": "a" * cap,
        "metadata": {"summary": "Explicit summary"},
    }
    assert module.compact_dedup_summary(enriched, cap) == "Note: Concise summary"
    assert module.compact_dedup_summary(explicit, cap) == "Explicit summary"

    # needs_enrichment=True ignores stale summaries and skips dedup when fallback hits cap
    pending = {
        "category": "agent",
        "document": "a" * cap,
        "metadata": {
            "needs_enrichment": True,
            "enrichment_summary": "Stale summary",
            "summary": "Stale fallback",
        },
    }
    assert module.compact_dedup_summary(pending, cap) is None


def test_compact_recall_skips_dedup_when_fallback_hits_truncation_cap(monkeypatch):
    module = app(monkeypatch)
    headers = {"Authorization": "Bearer gateway-test"}

    class TruncatingBackend(FakeBackend):
        def __init__(self, rows: list[dict]):
            super().__init__()
            self._rows = rows

        async def post(self, path: str, payload: dict) -> dict:
            self.calls.append((path, payload))
            if path in ("/search", "/search-multi"):
                cap = payload.get("document_max_chars")
                results = []
                for row in self._rows:
                    item = {**row, "metadata": dict(row.get("metadata") or {})}
                    doc = item.get("document")
                    if cap is not None and isinstance(doc, str) and len(doc) > cap:
                        item["document"] = doc[:cap]
                    results.append(item)
                return {"results": results}
            return await super().post(path, payload)

    backend = TruncatingBackend([])
    module.service.backend = backend

    long_prefix = "Preamble template line: " + ("x" * 1070)
    assert len(long_prefix) > module.COMPACT_DOCUMENT_MAX_CHARS

    with TestClient(module.app, headers=headers) as client:
        # 1. Distinct unenriched agent memories sharing >1024-char prefix both appear (duplicate_summary=0)
        backend._rows = [
            {"id": "mem-a", "category": "agent", "metadata": {"project": "alpha"}, "document": f"{long_prefix} detail alpha one", "score": 0.95},
            {"id": "mem-b", "category": "agent", "metadata": {"project": "alpha"}, "document": f"{long_prefix} detail beta two!", "score": 0.90},
        ]
        resp = client.post(
            "/v1/recall",
            json={"query": "template", "compact": True, "categories": ["agent"], "limit": 10, "explain": True},
        )
        assert resp.status_code == 200
        body = resp.json()
        assert [row["id"] for row in body["results"]] == ["mem-a", "mem-b"]
        assert body["explanation"]["dropped"]["duplicate_summary"] == 0
        assert all(len(row["summary"]) <= 260 for row in body["results"])
        _, sent_payload = backend.calls[-1]
        assert sent_payload["document_max_chars"] == module.COMPACT_DOCUMENT_MAX_CHARS

        # 2. Distinct needs_enrichment=True agent memories (even with stale summaries) both appear
        backend._rows = [
            {
                "id": "pend-a",
                "category": "agent",
                "metadata": {
                    "project": "alpha",
                    "needs_enrichment": True,
                    "enrichment_summary": "Shared stale summary",
                    "summary": "Shared stale summary",
                },
                "document": f"{long_prefix} patched A",
                "score": 0.95,
            },
            {
                "id": "pend-b",
                "category": "agent",
                "metadata": {
                    "project": "alpha",
                    "needs_enrichment": True,
                    "enrichment_summary": "Shared stale summary",
                    "summary": "Shared stale summary",
                },
                "document": f"{long_prefix} patched B",
                "score": 0.90,
            },
        ]
        resp = client.post(
            "/v1/recall",
            json={"query": "patched", "compact": True, "categories": ["agent"], "limit": 10, "explain": True},
        )
        assert resp.status_code == 200
        body = resp.json()
        assert [row["id"] for row in body["results"]] == ["pend-a", "pend-b"]
        assert body["explanation"]["dropped"]["duplicate_summary"] == 0

        # 3. Explicit smaller document_max_chars override (512) skips dedup for truncated fallback rows
        override_prefix = ("Spaced   preamble   " * 30)  # 600 chars raw, <512 chars after whitespace collapse
        assert len(override_prefix) > 512
        backend._rows = [
            {"id": "ov-a", "category": "agent", "metadata": {"project": "alpha"}, "document": f"{override_prefix} ending A", "score": 0.95},
            {"id": "ov-b", "category": "agent", "metadata": {"project": "alpha"}, "document": f"{override_prefix} ending B", "score": 0.90},
        ]
        resp = client.post(
            "/v1/recall",
            json={
                "query": "preamble",
                "compact": True,
                "categories": ["agent"],
                "document_max_chars": 512,
                "limit": 10,
                "explain": True,
            },
        )
        assert resp.status_code == 200
        body = resp.json()
        assert [row["id"] for row in body["results"]] == ["ov-a", "ov-b"]
        assert body["explanation"]["dropped"]["duplicate_summary"] == 0
        _, sent_payload = backend.calls[-1]
        assert sent_payload["document_max_chars"] == 512

        # 4. Duplicate agent memories with populated enrichment_summary still collapse even with >1024-char docs
        backend._rows = [
            {
                "id": "enr-1",
                "category": "agent",
                "metadata": {"project": "alpha", "enrichment_summary": "Same enriched summary"},
                "document": f"{long_prefix} first",
                "score": 0.95,
            },
            {
                "id": "enr-2",
                "category": "agent",
                "metadata": {"project": "alpha", "enrichment_summary": "  Same   enriched\nsummary  "},
                "document": f"{long_prefix} second",
                "score": 0.90,
            },
        ]
        resp = client.post(
            "/v1/recall",
            json={"query": "enriched", "compact": True, "categories": ["agent"], "limit": 10, "explain": True},
        )
        assert resp.status_code == 200
        body = resp.json()
        assert [row["id"] for row in body["results"]] == ["enr-1"]
        assert body["explanation"]["dropped"]["duplicate_summary"] == 1

        # 5. Duplicate unenriched agent memories shorter than active cap still collapse (duplicate_summary=1)
        short_doc = "Short unenriched agent note " + ("y" * 300)
        assert len(short_doc) < 512
        backend._rows = [
            {"id": "short-1", "category": "agent", "metadata": {"project": "alpha"}, "document": short_doc, "score": 0.95},
            {"id": "short-2", "category": "agent", "metadata": {"project": "alpha"}, "document": f"  {short_doc}  ", "score": 0.90},
        ]
        for extra in ({}, {"document_max_chars": 512}):
            resp = client.post(
                "/v1/recall",
                json={"query": "short", "compact": True, "categories": ["agent"], "limit": 10, "explain": True, **extra},
            )
            assert resp.status_code == 200
            body = resp.json()
            assert [row["id"] for row in body["results"]] == ["short-1"]
            assert body["explanation"]["dropped"]["duplicate_summary"] == 1


def test_mail_clients_reused_across_requests_dynamic_urls_and_closed_on_shutdown(monkeypatch):
    module = app(monkeypatch)
    created = []
    post_calls = []
    get_calls = []
    real_async_client = httpx.AsyncClient

    class TrackingAsyncClient(real_async_client):
        def __init__(self, *args, **kwargs):
            self.init_kwargs = kwargs
            created.append(self)
            super().__init__(*args, **kwargs)

        async def post(self, url, *, content, headers):
            post_calls.append((self, url, content, headers))
            return httpx.Response(200, json={"ok": True, "url": url})

        async def get(self, url, headers=None):
            get_calls.append((self, url, headers))
            return httpx.Response(200, json={"attachments": [], "url": url})

    async def active_email_get(path: str, params: dict | None = None):
        return {"memory": {"id": "42", "metadata": {"lifecycle_status": "active"}}}

    monkeypatch.setattr(httpx, "AsyncClient", TrackingAsyncClient)
    monkeypatch.setattr(module.service.backend, "get", active_email_get)
    monkeypatch.setenv("MAIL_ACTIONS_URL", "http://mail-a.local")
    monkeypatch.setenv("EMAIL_SOURCE_URL", "http://source-a.local")

    gw_headers = {"Authorization": "Bearer gateway-test"}

    with TestClient(module.app) as client:
        assert len(created) == 2
        action_client = module._mail_action_client
        source_client = module._mail_source_client
        assert action_client is not None and source_client is not None
        assert action_client is not source_client
        assert action_client is not module.backend.client
        assert source_client is not module.backend.client
        assert action_client.init_kwargs["timeout"] == 65
        assert action_client.init_kwargs["trust_env"] is False
        assert source_client.init_kwargs["timeout"] == 40
        assert source_client.init_kwargs["trust_env"] is False
        assert str(action_client.base_url) == ""
        assert str(source_client.base_url) == ""
        assert not action_client.is_closed
        assert not source_client.is_closed

        # Repeated mail_action calls reuse action_client and pick up dynamic MAIL_ACTIONS_URL
        r1 = client.post("/v1/mail/list", json={"a": 1}, headers={"Authorization": "Bearer scoped-1"})
        assert r1.status_code == 200
        monkeypatch.setenv("MAIL_ACTIONS_URL", "http://mail-b.local")
        r2 = client.post("/v1/mail/accounts", json={}, headers={"Authorization": "Bearer scoped-2"})
        assert r2.status_code == 200

        assert len(post_calls) == 2
        assert post_calls[0][0] is action_client and post_calls[1][0] is action_client
        assert post_calls[0][1] == "http://mail-a.local/list"
        assert post_calls[0][3]["Authorization"] == "Bearer scoped-1"
        assert post_calls[1][1] == "http://mail-b.local/accounts"
        assert post_calls[1][3]["Authorization"] == "Bearer scoped-2"

        # Repeated mail_source calls reuse source_client and pick up dynamic EMAIL_SOURCE_URL
        s1 = client.get("/v1/memories/emails/42/attachments", headers=gw_headers)
        assert s1.status_code == 200
        monkeypatch.setenv("EMAIL_SOURCE_URL", "http://source-b.local")
        s2 = client.get("/v1/memories/emails/42/attachments", headers=gw_headers)
        assert s2.status_code == 200

        assert len(get_calls) == 2
        assert get_calls[0][0] is source_client and get_calls[1][0] is source_client
        assert get_calls[0][1] == "http://source-a.local/emails/42/attachments"
        assert get_calls[0][2]["Authorization"] == "Bearer backend-test"
        assert get_calls[1][1] == "http://source-b.local/emails/42/attachments"
        assert get_calls[1][2]["Authorization"] == "Bearer backend-test"
        assert len(created) == 2

    assert action_client.is_closed
    assert source_client.is_closed
    assert module._mail_action_client is None
    assert module._mail_source_client is None

    # Subsequent lifespan creates fresh clients and closes them on shutdown
    import contextlib

    @contextlib.asynccontextmanager
    async def noop_session_manager():
        yield

    monkeypatch.setattr(module.mcp.session_manager, "run", noop_session_manager)
    with TestClient(module.app) as client:
        assert len(created) == 4
        action_client_2 = module._mail_action_client
        source_client_2 = module._mail_source_client
        assert action_client_2 is not action_client and not action_client_2.is_closed
        assert source_client_2 is not source_client and not source_client_2.is_closed
        assert client.post("/v1/mail/list", json={}, headers={"Authorization": "Bearer scoped-3"}).status_code == 200
        assert client.get("/v1/memories/emails/42/attachments", headers=gw_headers).status_code == 200
        assert post_calls[-1][0] is action_client_2
        assert get_calls[-1][0] is source_client_2

    assert action_client_2.is_closed
    assert source_client_2.is_closed
    assert module._mail_action_client is None
    assert module._mail_source_client is None

    # Lazy creation outside lifespan reuses one client until closed
    async def run_lazy():
        res1 = await module.mail_source("42", "attachments")
        res2 = await module.mail_source("42", "attachments")
        assert res1["attachments"] == [] and res2["attachments"] == []
        assert len(created) == 5
        lazy_source = created[4]
        assert lazy_source.init_kwargs["timeout"] == 40
        assert lazy_source.init_kwargs["trust_env"] is False
        assert get_calls[-2][0] is lazy_source and get_calls[-1][0] is lazy_source
        await module._close_mail_clients()
        assert lazy_source.is_closed
        assert module._mail_source_client is None

    asyncio.run(run_lazy())


def test_mail_pooled_clients_do_not_replay_cookies_across_callers(monkeypatch):
    module = app(monkeypatch)
    seen_action = []
    seen_source = []

    def transport_handler(request: httpx.Request) -> httpx.Response:
        headers_lower = {k.lower(): v for k, v in request.headers.items()}
        if request.url.host == "mail-a.local":
            seen_action.append(headers_lower)
            return httpx.Response(
                200,
                headers=[("Set-Cookie", "mail_sid=caller-1-secret; Path=/; HttpOnly")],
                json={"ok": True},
            )
        seen_source.append(headers_lower)
        return httpx.Response(
            200,
            headers=[("Set-Cookie", "src_sid=caller-1-secret; Path=/; HttpOnly")],
            json={"attachments": []},
        )

    real_async_client = httpx.AsyncClient

    def make_client(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(transport_handler)
        return real_async_client(*args, **kwargs)

    async def active_email_get(path: str, params: dict | None = None):
        return {"memory": {"id": "42", "metadata": {"lifecycle_status": "active"}}}

    monkeypatch.setattr(httpx, "AsyncClient", make_client)
    monkeypatch.setattr(module.service.backend, "get", active_email_get)
    monkeypatch.setenv("MAIL_ACTIONS_URL", "http://mail-a.local")
    monkeypatch.setenv("EMAIL_SOURCE_URL", "http://source-a.local")

    gw_headers = {"Authorization": "Bearer gateway-test"}

    with TestClient(module.app) as client:
        r1 = client.post("/v1/mail/list", json={}, headers={"Authorization": "Bearer scoped-caller-1"})
        r2 = client.post("/v1/mail/list", json={}, headers={"Authorization": "Bearer scoped-caller-2"})
        assert r1.status_code == 200 and r2.status_code == 200
        assert len(seen_action) == 2
        assert seen_action[0]["authorization"] == "Bearer scoped-caller-1"
        assert seen_action[1]["authorization"] == "Bearer scoped-caller-2"
        assert "cookie" not in seen_action[0]
        assert "cookie" not in seen_action[1]
        assert len(module._mail_action_client.cookies) == 0

        s1 = client.get("/v1/memories/emails/42/attachments", headers=gw_headers)
        s2 = client.get("/v1/memories/emails/42/attachments", headers=gw_headers)
        assert s1.status_code == 200 and s2.status_code == 200
        assert len(seen_source) == 2
        assert "cookie" not in seen_source[0]
        assert "cookie" not in seen_source[1]
        assert len(module._mail_source_client.cookies) == 0


def test_recall_forwards_degraded_and_embedding_fallback_across_all_paths(monkeypatch):
    module = app(monkeypatch)
    headers = {"Authorization": "Bearer gateway-test"}

    state = {
        "fail_multi_404": False,
        "single_response": {},
        "multi_response": {},
    }

    class DegradedBackend(FakeBackend):
        async def post(self, path, payload):
            self.calls.append((path, payload))
            if path == "/search-multi":
                if state["fail_multi_404"]:
                    raise HTTPException(404, "not found")
                return dict(state["multi_response"])
            if path == "/search":
                category = payload["category"]
                if isinstance(state["single_response"], dict) and category in state["single_response"]:
                    return dict(state["single_response"][category])
                return dict(state["single_response"])
            return await super().post(path, payload)

    module.service.backend = DegradedBackend()

    with TestClient(module.app) as client:
        # 1. Single-category /search with embedding fallback
        state["fail_multi_404"] = False
        state["single_response"] = {
            "results": [{"id": "a1", "document": "agent hit", "metadata": {}, "score": 0.7}],
            "partial": True,
            "degraded": True,
            "embedding_fallback": True,
        }
        single_resp = client.post(
            "/v1/recall",
            headers=headers,
            json={"query": "auth", "categories": ["agent"]},
        )
        assert single_resp.status_code == 200
        single_body = single_resp.json()
        assert single_body["partial"] is True
        assert single_body["degraded"] is True
        assert single_body["embedding_fallback"] is True
        assert single_body["failed_categories"] == []
        assert single_body["timed_out_categories"] == []

        # 2. Single-category /search with lexical timeout only (partial=True, no degraded/embedding_fallback)
        state["single_response"] = {
            "results": [{"id": "a2", "document": "agent vector hit", "metadata": {}, "score": 0.8}],
            "partial": True,
        }
        lex_timeout_resp = client.post(
            "/v1/recall",
            headers=headers,
            json={"query": "auth", "categories": ["agent"]},
        )
        assert lex_timeout_resp.status_code == 200
        lex_timeout_body = lex_timeout_resp.json()
        assert lex_timeout_body["partial"] is True
        assert "degraded" not in lex_timeout_body
        assert "embedding_fallback" not in lex_timeout_body

        # 3. Multi-category /search-multi with embedding fallback
        state["multi_response"] = {
            "results": [
                {"id": "a1", "category": "agent", "document": "agent hit", "metadata": {}, "score": 0.7},
                {"id": "c1", "category": "code", "document": "code hit", "metadata": {}, "score": 0.6},
            ],
            "partial": True,
            "degraded": True,
            "embedding_fallback": True,
            "failed_categories": [],
            "timed_out_categories": [],
        }
        multi_resp = client.post(
            "/v1/recall",
            headers=headers,
            json={"query": "auth", "categories": ["agent", "code"]},
        )
        assert multi_resp.status_code == 200
        multi_body = multi_resp.json()
        assert multi_body["partial"] is True
        assert multi_body["degraded"] is True
        assert multi_body["embedding_fallback"] is True

        # 4. Legacy 404 fan-out aggregates partial, degraded, embedding_fallback, and explanation.embedding_fallback
        state["fail_multi_404"] = True
        state["single_response"] = {
            "agent": {
                "results": [{"id": "a1", "document": "agent hit", "metadata": {}, "score": 0.8}],
                "partial": False,
                "explanation": {
                    "reranker_applied": False,
                    "lexical_timed_out": False,
                    "budget_timed_out": False,
                    "cache_hit": False,
                    "embedding_fallback": False,
                    "latency_ms": 10.0,
                },
            },
            "code": {
                "results": [{"id": "c1", "document": "code hit", "metadata": {}, "score": 0.6}],
                "partial": True,
                "degraded": True,
                "embedding_fallback": True,
                "explanation": {
                    "reranker_applied": False,
                    "lexical_timed_out": False,
                    "budget_timed_out": False,
                    "cache_hit": False,
                    "embedding_fallback": True,
                    "latency_ms": 15.0,
                },
            },
        }
        fanout_resp = client.post(
            "/v1/recall",
            headers=headers,
            json={"query": "auth", "categories": ["agent", "code"], "explain": True},
        )
        assert fanout_resp.status_code == 200
        fanout_body = fanout_resp.json()
        assert fanout_body["partial"] is True
        assert fanout_body["degraded"] is True
        assert fanout_body["embedding_fallback"] is True
        assert fanout_body["explanation"]["embedding_fallback"] is True

        # 5. Healthy single and multi recalls omit partial, degraded, and embedding_fallback
        state["fail_multi_404"] = False
        state["single_response"] = {
            "results": [{"id": "a3", "document": "healthy agent", "metadata": {}, "score": 0.9}],
            "partial": False,
        }
        healthy_single = client.post(
            "/v1/recall",
            headers=headers,
            json={"query": "auth", "categories": ["agent"]},
        ).json()
        assert "partial" not in healthy_single
        assert "degraded" not in healthy_single
        assert "embedding_fallback" not in healthy_single

        state["multi_response"] = {
            "results": [{"id": "a3", "category": "agent", "document": "healthy agent", "metadata": {}, "score": 0.9}],
            "partial": False,
            "failed_categories": [],
            "timed_out_categories": [],
        }
        healthy_multi = client.post(
            "/v1/recall",
            headers=headers,
            json={"query": "auth", "categories": ["agent", "code"]},
        ).json()
        assert "partial" not in healthy_multi
        assert "degraded" not in healthy_multi
        assert "embedding_fallback" not in healthy_multi


def test_recall_fallback_min_score_scaling_default_custom_and_legacy_ceiling(monkeypatch):
    module = app(monkeypatch)
    headers = {"Authorization": "Bearer gateway-test"}

    state = {"response": {}}

    class FallbackBackend(FakeBackend):
        async def post(self, path: str, payload: dict) -> dict:
            self.calls.append((path, payload))
            if path in ("/search", "/search-multi"):
                return dict(state["response"])
            return await super().post(path, payload)

    module.service.backend = FallbackBackend()

    with TestClient(module.app) as client:
        # 1. Default ceiling (0.28): min_score=0.5 -> effective cutoff 0.14; min_score=0.29 retains 0.28
        state["response"] = {
            "results": [
                {"id": "exact", "category": "agent", "document": "exact hit", "metadata": {}, "score": 0.28},
                {"id": "boundary", "category": "agent", "document": "boundary hit", "metadata": {}, "score": 0.14},
                {"id": "weak", "category": "agent", "document": "weak hit", "metadata": {}, "score": 0.13},
            ],
            "partial": True,
            "degraded": True,
            "embedding_fallback": True,
            "fallback_score_ceiling": 0.28,
            "explanation": {"reranker_applied": False, "embedding_fallback": True, "latency_ms": 5.0},
        }
        resp = client.post(
            "/v1/recall",
            headers=headers,
            json={"query": "alpha", "categories": ["agent"], "min_score": 0.5, "explain": True},
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["embedding_fallback"] is True
        assert [row["id"] for row in body["results"]] == ["exact", "boundary"]
        assert [row["score"] for row in body["results"]] == [0.28, 0.14]
        assert body["explanation"]["dropped"]["below_min_score"] == 1
        assert body["explanation"]["scope"]["min_score"] == 0.5
        assert body["explanation"]["scope"]["effective_min_score"] == 0.14
        assert body["explanation"]["scope"]["fallback_score_ceiling"] == 0.28

        resp_029 = client.post(
            "/v1/recall",
            headers=headers,
            json={"query": "alpha", "categories": ["agent", "code"], "min_score": 0.29, "explain": True},
        )
        assert resp_029.status_code == 200
        body_029 = resp_029.json()
        assert [row["id"] for row in body_029["results"]] == ["exact", "boundary", "weak"]
        assert body_029["explanation"]["scope"]["effective_min_score"] == 0.0812

        # 2. Custom SEARCH_TEXT_WEIGHT ceiling (0.4): min_score=0.5 -> effective cutoff 0.20
        state["response"] = {
            "results": [
                {"id": "top", "category": "agent", "document": "top", "metadata": {}, "score": 0.4},
                {"id": "edge", "category": "agent", "document": "edge", "metadata": {}, "score": 0.2},
                {"id": "drop", "category": "agent", "document": "drop", "metadata": {}, "score": 0.19},
            ],
            "partial": True,
            "degraded": True,
            "embedding_fallback": True,
            "fallback_score_ceiling": 0.4,
            "explanation": {"reranker_applied": False, "embedding_fallback": True, "latency_ms": 4.0},
        }
        custom_resp = client.post(
            "/v1/recall",
            headers=headers,
            json={"query": "alpha", "categories": ["agent", "code"], "min_score": 0.5, "explain": True},
        )
        assert custom_resp.status_code == 200
        custom_body = custom_resp.json()
        assert [row["id"] for row in custom_body["results"]] == ["top", "edge"]
        assert custom_body["explanation"]["dropped"]["below_min_score"] == 1
        assert custom_body["explanation"]["scope"]["min_score"] == 0.5
        assert custom_body["explanation"]["scope"]["effective_min_score"] == 0.2
        assert custom_body["explanation"]["scope"]["fallback_score_ceiling"] == 0.4

        # 3. Legacy backend omitting fallback_score_ceiling falls back to default 0.28
        state["response"] = {
            "results": [
                {"id": "legacy-exact", "category": "agent", "document": "exact", "metadata": {}, "score": 0.28},
                {"id": "legacy-weak", "category": "agent", "document": "weak", "metadata": {}, "score": 0.13},
            ],
            "partial": True,
            "degraded": True,
            "embedding_fallback": True,
            "explanation": {"reranker_applied": False, "embedding_fallback": True, "latency_ms": 3.0},
        }
        legacy_resp = client.post(
            "/v1/recall",
            headers=headers,
            json={"query": "alpha", "categories": ["agent"], "min_score": 0.5, "explain": True},
        )
        assert legacy_resp.status_code == 200
        legacy_body = legacy_resp.json()
        assert [row["id"] for row in legacy_body["results"]] == ["legacy-exact"]
        assert legacy_body["explanation"]["dropped"]["below_min_score"] == 1
        assert legacy_body["explanation"]["scope"]["effective_min_score"] == 0.14
        assert legacy_body["explanation"]["scope"]["fallback_score_ceiling"] == 0.28

        # 4. Empty unreranked fallback still records effective_min_score in explanation.scope
        state["response"] = {
            "results": [],
            "partial": True,
            "degraded": True,
            "embedding_fallback": True,
            "fallback_score_ceiling": 0.28,
            "explanation": {"reranker_applied": False, "embedding_fallback": True, "latency_ms": 2.0},
        }
        empty_resp = client.post(
            "/v1/recall",
            headers=headers,
            json={"query": "none", "categories": ["agent"], "min_score": 0.5, "explain": True},
        )
        assert empty_resp.status_code == 200
        empty_body = empty_resp.json()
        assert empty_body["results"] == []
        assert empty_body["explanation"]["scope"]["min_score"] == 0.5
        assert empty_body["explanation"]["scope"]["effective_min_score"] == 0.14


def test_recall_fallback_reranked_candidates_use_unscaled_min_score(monkeypatch):
    module = app(monkeypatch)
    headers = {"Authorization": "Bearer gateway-test"}

    class RerankedFallbackBackend(FakeBackend):
        async def post(self, path: str, payload: dict) -> dict:
            self.calls.append((path, payload))
            if path in ("/search", "/search-multi"):
                return {
                    "results": [
                        {
                            "id": "rerank-pass",
                            "category": "agent",
                            "document": "strong rerank",
                            "metadata": {},
                            "score": 0.28,
                            "rerank_score": 0.75,
                        },
                        {
                            "id": "rerank-mid-drop",
                            "category": "agent",
                            "document": "below unscaled 0.5 but above scaled 0.14",
                            "metadata": {},
                            "score": 0.28,
                            "rerank_score": 0.30,
                        },
                        {
                            "id": "rerank-zero-drop",
                            "category": "agent",
                            "document": "zero rerank overrides fallback score",
                            "metadata": {},
                            "score": 0.28,
                            "rerank_score": 0.0,
                        },
                    ],
                    "partial": True,
                    "degraded": True,
                    "embedding_fallback": True,
                    "fallback_score_ceiling": 0.28,
                    "explanation": {"reranker_applied": True, "embedding_fallback": True, "latency_ms": 9.0},
                }
            return await super().post(path, payload)

    module.service.backend = RerankedFallbackBackend()

    with TestClient(module.app) as client:
        resp = client.post(
            "/v1/recall",
            headers=headers,
            json={"query": "alpha", "categories": ["agent"], "min_score": 0.5, "explain": True},
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["embedding_fallback"] is True
        assert [row["id"] for row in body["results"]] == ["rerank-pass"]
        assert body["explanation"]["dropped"]["below_min_score"] == 2
        assert body["explanation"]["scope"]["min_score"] == 0.5
        assert "effective_min_score" not in body["explanation"]["scope"]


def test_recall_legacy_fanout_mixed_fallback_applies_ceiling_only_to_fallback_categories(monkeypatch):
    module = app(monkeypatch)
    headers = {"Authorization": "Bearer gateway-test"}

    class MixedFanoutBackend(FakeBackend):
        async def post(self, path: str, payload: dict) -> dict:
            self.calls.append((path, payload))
            if path == "/search-multi":
                raise HTTPException(404, "not found")
            if path == "/search":
                if payload["category"] == "agent":
                    return {
                        "results": [
                            {"id": "agent-strong", "document": "strong hybrid", "metadata": {}, "score": 0.80},
                            {"id": "agent-weak", "document": "weak hybrid", "metadata": {}, "score": 0.20},
                        ],
                        "partial": False,
                        "explanation": {
                            "reranker_applied": False,
                            "lexical_timed_out": False,
                            "budget_timed_out": False,
                            "cache_hit": False,
                            "embedding_fallback": False,
                            "latency_ms": 8.0,
                        },
                    }
                if payload["category"] == "code":
                    return {
                        "results": [
                            {"id": "code-exact", "document": "exact lexical", "metadata": {}, "score": 0.28},
                            {"id": "code-weak", "document": "weak lexical", "metadata": {}, "score": 0.10},
                        ],
                        "partial": True,
                        "degraded": True,
                        "embedding_fallback": True,
                        "fallback_score_ceiling": 0.28,
                        "explanation": {
                            "reranker_applied": False,
                            "lexical_timed_out": False,
                            "budget_timed_out": False,
                            "cache_hit": False,
                            "embedding_fallback": True,
                            "latency_ms": 12.0,
                        },
                    }
            return await super().post(path, payload)

    module.service.backend = MixedFanoutBackend()

    with TestClient(module.app) as client:
        resp = client.post(
            "/v1/recall",
            headers=headers,
            json={"query": "auth", "categories": ["agent", "code"], "min_score": 0.5, "explain": True},
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["embedding_fallback"] is True
        # agent-weak (0.20) must NOT pass via code's scaled 0.14 cutoff; code-exact (0.28) MUST pass.
        assert [row["id"] for row in body["results"]] == ["agent-strong", "code-exact"]
        assert body["explanation"]["dropped"]["below_min_score"] == 2
        assert body["explanation"]["scope"]["min_score"] == 0.5
        assert body["explanation"]["scope"]["effective_min_score"] == 0.14
        assert body["explanation"]["scope"]["fallback_score_ceiling"] == 0.28


def test_fastmcp_write_tools_forward_related_to_and_enforce_limit(monkeypatch):
    module = app(monkeypatch)
    mcp_headers = {
        "Authorization": "Bearer gateway-test",
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
    }

    with TestClient(module.app) as client:
        store_resp = client.post(
            "/mcp",
            headers=mcp_headers,
            json={
                "jsonrpc": "2.0",
                "id": 201,
                "method": "tools/call",
                "params": {
                    "name": "memory_store",
                    "arguments": {
                        "content": "Synthesized decision",
                        "related_to": ["mem-4102", "emails/e-99"],
                    },
                },
            },
        )
        assert store_resp.status_code == 200
        assert not store_resp.json()["result"].get("isError")

        patch_resp = client.post(
            "/mcp",
            headers=mcp_headers,
            json={
                "jsonrpc": "2.0",
                "id": 202,
                "method": "tools/call",
                "params": {
                    "name": "memory_patch",
                    "arguments": {
                        "category": "agent",
                        "memory_id": "mem-9000",
                        "related_to": ["mem-4102", "mem-4108"],
                    },
                },
            },
        )
        assert patch_resp.status_code == 200
        assert not patch_resp.json()["result"].get("isError")

        supersede_resp = client.post(
            "/mcp",
            headers=mcp_headers,
            json={
                "jsonrpc": "2.0",
                "id": 203,
                "method": "tools/call",
                "params": {
                    "name": "memory_supersede",
                    "arguments": {
                        "previous_category": "agent",
                        "previous_id": "mem-9000",
                        "content": "Updated synthesized decision",
                        "related_to": ["mem-4102", "mem-4108", "mem-4115"],
                    },
                },
            },
        )
        assert supersede_resp.status_code == 200
        assert not supersede_resp.json()["result"].get("isError")

        too_many_resp = client.post(
            "/mcp",
            headers=mcp_headers,
            json={
                "jsonrpc": "2.0",
                "id": 204,
                "method": "tools/call",
                "params": {
                    "name": "memory_store",
                    "arguments": {
                        "content": "Too many links",
                        "related_to": [f"mem-{i}" for i in range(51)],
                    },
                },
            },
        )
        assert too_many_resp.status_code == 200
        assert too_many_resp.json()["result"].get("isError") is True

    assert len(module.service.backend.calls) == 3
    path0, payload0 = module.service.backend.calls[0]
    assert path0 == "/remember"
    assert payload0["related_to"] == ["mem-4102", "emails/e-99"]

    path1, payload1 = module.service.backend.calls[1]
    assert path1 == "/update"
    assert payload1["related_to"] == ["mem-4102", "mem-4108"]

    path2, payload2 = module.service.backend.calls[2]
    assert path2 == "/supersede"
    assert payload2["related_to"] == ["mem-4102", "mem-4108", "mem-4115"]


def test_ephemeral_recall_days_env_parsing_and_helper(monkeypatch):
    monkeypatch.delenv("EPHEMERAL_RECALL_DAYS", raising=False)
    module = app(monkeypatch)
    assert module.EPHEMERAL_RECALL_DAYS == 7

    now = 1_750_000_000.0
    expired_ts = str(int(now - 8 * 86400))
    fresh_ts = str(int(now - 2 * 86400))
    boundary_ts = str(int(now - 7 * 86400))

    assert module.is_expired_ephemeral({"metadata": {"retention": "ephemeral", "created_at": expired_ts}}, now=now)
    assert module.is_expired_ephemeral({"metadata": {"retention": "ephemeral", "created_at": now - 8 * 86400}}, now=now)
    assert not module.is_expired_ephemeral({"metadata": {"retention": "ephemeral", "created_at": fresh_ts}}, now=now)
    assert not module.is_expired_ephemeral({"metadata": {"retention": "ephemeral", "created_at": boundary_ts}}, now=now)
    assert not module.is_expired_ephemeral({"metadata": {"retention": "normal", "created_at": expired_ts}}, now=now)
    assert not module.is_expired_ephemeral({"metadata": {"created_at": expired_ts}}, now=now)
    for undated in (None, "", "2026-01-01T00:00:00Z", "not-a-number", True, -10, float("nan")):
        assert not module.is_expired_ephemeral(
            {"metadata": {"retention": "ephemeral", "created_at": undated}},
            now=now,
        )

    monkeypatch.setenv("EPHEMERAL_RECALL_DAYS", "0")
    module_zero = app(monkeypatch)
    assert module_zero.EPHEMERAL_RECALL_DAYS == 0
    assert not module_zero.is_expired_ephemeral(
        {"metadata": {"retention": "ephemeral", "created_at": expired_ts}},
        now=now,
    )

    monkeypatch.setenv("EPHEMERAL_RECALL_DAYS", "-5")
    module_neg = app(monkeypatch)
    assert module_neg.EPHEMERAL_RECALL_DAYS == 0

    monkeypatch.setenv("EPHEMERAL_RECALL_DAYS", "14")
    module_custom = app(monkeypatch)
    assert module_custom.EPHEMERAL_RECALL_DAYS == 14


def test_list_memories_filters_expired_ephemeral_when_active_only(monkeypatch):
    monkeypatch.setenv("EPHEMERAL_RECALL_DAYS", "7")
    module = app(monkeypatch)
    now = module.time.time()
    expired_ts = str(int(now - 30 * 86400))
    fresh_ts = str(int(now - 2 * 86400))

    async def get(path, params=None):
        return {
            "memories": [
                {"id": 1, "document": "expired ephemeral", "metadata": {"retention": "ephemeral", "created_at": expired_ts}},
                {"id": 2, "document": "fresh ephemeral", "metadata": {"retention": "ephemeral", "created_at": fresh_ts}},
                {"id": 3, "document": "undated ephemeral", "metadata": {"retention": "ephemeral"}},
                {"id": 4, "document": "legacy iso ephemeral", "metadata": {"retention": "ephemeral", "created_at": "2020-01-01T00:00:00Z"}},
                {"id": 5, "document": "old normal", "metadata": {"retention": "normal", "created_at": expired_ts}},
                {"id": 6, "document": "archived", "metadata": {"lifecycle_status": "archived", "created_at": fresh_ts}},
            ]
        }

    monkeypatch.setattr(module.service.backend, "get", get, raising=False)
    headers = {"Authorization": "Bearer gateway-test"}
    with TestClient(module.app) as client:
        active_body = client.get("/v1/memories/agent?limit=10", headers=headers).json()
        inactive_body = client.get("/v1/memories/agent?limit=10&include_inactive=true", headers=headers).json()
        monkeypatch.setattr(module, "EPHEMERAL_RECALL_DAYS", 0)
        disabled_body = client.get("/v1/memories/agent?limit=10", headers=headers).json()

    assert [item["id"] for item in active_body["memories"]] == [2, 3, 4, 5]
    assert [item["id"] for item in inactive_body["memories"]] == [1, 2, 3, 4, 5, 6]
    assert [item["id"] for item in disabled_body["memories"]] == [1, 2, 3, 4, 5]


def test_provenance_tokens_and_compact_hit_include_related_count_and_ordering(monkeypatch):
    module = app(monkeypatch)

    # JSON-encoded string array emits related: N in compact_hit provenance.
    synth_hit = module.compact_hit({
        "category": "agent",
        "id": 201,
        "document": "Synthesized decision",
        "metadata": {
            "memory_kind": "synthesis",
            "source": "reflection_worker",
            "related_to": '["mem-4102", "mem-4108", "mem-4115"]',
        },
    })
    assert synth_hit["provenance"] == "synthesis · source: reflection_worker · related: 3"

    # Native array deduplicates bare vs explicit category, accepts finite ints, ignores bools/invalid entries.
    mixed_tokens = module.provenance_tokens(
        "agent",
        {
            "source": "codex",
            "related_to": ["mem-1", "../bad", "emails/e-2", "agent/mem-1", 42, True, "unknown/99", "a/b/c"],
        },
    )
    assert mixed_tokens == ["source: codex", "related: 3"]

    # Token order: after supersedes / superseded by, before inactive lifecycle tokens.
    ordered_tokens = module.provenance_tokens(
        "agent",
        {
            "memory_kind": "decision",
            "source": "opencode",
            "supersedes_id": "4610",
            "superseded_by_id": "4905",
            "related_to": ["mem-1", "emails/e-2"],
            "lifecycle_status": "archived",
            "modified_by": "dashboard",
            "archive_reason": "Superseded",
        },
    )
    assert ordered_tokens == [
        "decision",
        "source: opencode",
        "supersedes: #4610",
        "superseded by: #4905",
        "related: 2",
        "superseded: Superseded",
    ]

    # Malformed JSON strings, invalid entries, and empty lists omit related token safely.
    for bad_related in (
        '["unterminated',
        ["../bad", "unknown/123", "not valid"],
        "[]",
        [],
        "",
        None,
        12345,
    ):
        tokens = module.provenance_tokens("agent", {"source": "codex", "related_to": bad_related})
        assert tokens == ["source: codex"]


def test_parse_related_links_normalization_matches_backend(monkeypatch):
    module = app(monkeypatch)

    links = module.parse_related_links(
        "agent",
        {"related_to": ["agent/6", "agent/06", "email/5", "Emails/6"]},
    )
    assert links == [
        {"category": "agent", "id": "6"},
        {"category": "emails", "id": "6"},
    ]
    assert module.provenance_tokens(
        "agent",
        {"related_to": ["agent/6", "agent/06", "email/5", "Emails/6"]},
    ) == ["related: 2"]

    # Integer-valued floats and leading-zero decimal IDs <= 2147483647 normalize and deduplicate.
    # IDs > 2147483647, string IDs, and rejected malformed/non-integer entries stay consistent.
    normalized = module.parse_related_links(
        "agent",
        {
            "related_to": [
                6.0,
                "06",
                "agent/6",
                "002147483647",
                "2147483647",
                "02147483648",
                "mem-4102",
                "emails/e-99",
                6.5,
                float("nan"),
                float("inf"),
                True,
                "a/b/c",
            ]
        },
    )
    assert normalized == [
        {"category": "agent", "id": "6"},
        {"category": "agent", "id": "2147483647"},
        {"category": "agent", "id": "02147483648"},
        {"category": "agent", "id": "mem-4102"},
        {"category": "emails", "id": "e-99"},
    ]


def test_memory_read_returns_compact_provenance_and_links_on_offset_zero_only(monkeypatch):
    module = app(monkeypatch)
    doc = "hello world"

    async def get(path: str, params: dict | None = None):
        offset = (params or {}).get("document_offset", 0)
        limit = (params or {}).get("document_limit", len(doc))
        if path.endswith("/active-1"):
            return {
                "memory": {
                    "id": "active-1",
                    "document": doc[offset : offset + limit],
                    "document_length": len(doc),
                    "metadata": {
                        "lifecycle_status": "active",
                        "memory_kind": "synthesis",
                        "source": "reflection_worker",
                        "recorded_at": "2026-12-09T18:30:00Z",
                        "supersedes_category": "agent",
                        "supersedes_id": "41",
                        "related_to": '["mem-4102", "emails/e-99", "agent/mem-4102", "../bad"]',
                    },
                }
            }
        return {
            "memory": {
                "id": "arch-1",
                "document": doc[offset : offset + limit],
                "document_length": len(doc),
                "metadata": {
                    "lifecycle_status": "archived",
                    "source": "dashboard",
                    "modified_by": "dashboard",
                    "archive_reason": "Updated",
                    "superseded_by_category": "documents",
                    "superseded_by_id": "88",
                    "related_to": '["unterminated',
                },
            }
        }

    monkeypatch.setattr(module.service.backend, "get", get)
    headers = {"Authorization": "Bearer gateway-test"}
    with TestClient(module.app) as client:
        first = client.get("/v1/memories/agent/active-1/read?offset=0&limit=5", headers=headers).json()
        assert first == {
            "category": "agent",
            "id": "active-1",
            "lifecycle_status": "active",
            "offset": 0,
            "total": 11,
            "text": "hello",
            "next_offset": 5,
            "provenance": "synthesis · source: reflection_worker · supersedes: #41 · related: 2",
            "recorded_at": "2026-12-09",
            "supersedes": {"category": "agent", "id": "41"},
            "related_to": [
                {"category": "agent", "id": "mem-4102"},
                {"category": "emails", "id": "e-99"},
            ],
        }

        cont = client.get("/v1/memories/agent/active-1/read?offset=5&limit=6", headers=headers).json()
        assert cont == {
            "category": "agent",
            "id": "active-1",
            "lifecycle_status": "active",
            "offset": 5,
            "total": 11,
            "text": " world",
            "next_offset": None,
        }

        archived = client.get(
            "/v1/memories/agent/arch-1/read?offset=0&limit=11&include_inactive=true",
            headers=headers,
        ).json()
        assert archived == {
            "category": "agent",
            "id": "arch-1",
            "lifecycle_status": "superseded",
            "offset": 0,
            "total": 11,
            "text": "hello world",
            "next_offset": None,
            "provenance": "source: dashboard · superseded by: documents/#88 · superseded: Updated",
            "superseded_by": {"category": "documents", "id": "88"},
        }


def test_supersede_forwards_explicit_empty_related_to_and_omits_when_none(monkeypatch):
    module = app(monkeypatch)
    headers = {"Authorization": "Bearer gateway-test"}
    mcp_headers = {
        "Authorization": "Bearer gateway-test",
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
    }

    with TestClient(module.app) as client:
        # HTTP endpoint with explicit empty related_to
        clear_resp = client.post(
            "/v1/memories/supersede",
            headers=headers,
            json={
                "previous_category": "agent",
                "previous_id": "10",
                "content": "Cleared links replacement",
                "category": "agent",
                "related_to": [],
            },
        )
        assert clear_resp.status_code == 200

        # HTTP endpoint omitting related_to (Dashboard-style)
        inherit_resp = client.post(
            "/v1/memories/supersede",
            headers=headers,
            json={
                "previous_category": "agent",
                "previous_id": "11",
                "content": "Inherited links replacement",
                "category": "agent",
            },
        )
        assert inherit_resp.status_code == 200

        # MCP tool with explicit empty related_to
        mcp_clear_resp = client.post(
            "/mcp",
            headers=mcp_headers,
            json={
                "jsonrpc": "2.0",
                "id": 301,
                "method": "tools/call",
                "params": {
                    "name": "memory_supersede",
                    "arguments": {
                        "previous_category": "agent",
                        "previous_id": "12",
                        "content": "MCP cleared links replacement",
                        "related_to": [],
                    },
                },
            },
        )
        assert mcp_clear_resp.status_code == 200
        assert not mcp_clear_resp.json()["result"].get("isError")

    assert len(module.service.backend.calls) == 3
    path0, payload0 = module.service.backend.calls[0]
    assert path0 == "/supersede"
    assert "related_to" in payload0
    assert payload0["related_to"] == []

    path1, payload1 = module.service.backend.calls[1]
    assert path1 == "/supersede"
    assert "related_to" not in payload1

    path2, payload2 = module.service.backend.calls[2]
    assert path2 == "/supersede"
    assert "related_to" in payload2
    assert payload2["related_to"] == []


def test_patch_forwards_explicit_empty_related_to_and_omits_when_none(monkeypatch):
    module = app(monkeypatch)
    headers = {"Authorization": "Bearer gateway-test"}
    mcp_headers = {
        "Authorization": "Bearer gateway-test",
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
    }

    with TestClient(module.app) as client:
        # HTTP PATCH with explicit empty related_to
        clear_resp = client.patch(
            "/v1/memories/agent/10",
            headers=headers,
            json={"related_to": []},
        )
        assert clear_resp.status_code == 200

        # HTTP PATCH with non-empty related_to
        set_resp = client.patch(
            "/v1/memories/agent/11",
            headers=headers,
            json={"related_to": ["mem-4102", "emails/e-99"]},
        )
        assert set_resp.status_code == 200

        # HTTP PATCH omitting related_to
        omit_resp = client.patch(
            "/v1/memories/agent/12",
            headers=headers,
            json={"content": "Updated body only"},
        )
        assert omit_resp.status_code == 200

        # MCP memory_patch with explicit empty related_to
        mcp_clear_resp = client.post(
            "/mcp",
            headers=mcp_headers,
            json={
                "jsonrpc": "2.0",
                "id": 302,
                "method": "tools/call",
                "params": {
                    "name": "memory_patch",
                    "arguments": {
                        "category": "agent",
                        "memory_id": "13",
                        "related_to": [],
                    },
                },
            },
        )
        assert mcp_clear_resp.status_code == 200
        assert not mcp_clear_resp.json()["result"].get("isError")

    assert len(module.service.backend.calls) == 4
    path0, payload0 = module.service.backend.calls[0]
    assert path0 == "/update"
    assert "related_to" in payload0
    assert payload0["related_to"] == []

    path1, payload1 = module.service.backend.calls[1]
    assert path1 == "/update"
    assert payload1["related_to"] == ["mem-4102", "emails/e-99"]

    path2, payload2 = module.service.backend.calls[2]
    assert path2 == "/update"
    assert "related_to" not in payload2

    path3, payload3 = module.service.backend.calls[3]
    assert path3 == "/update"
    assert "related_to" in payload3
    assert payload3["related_to"] == []


def test_recent_filters_expired_ephemeral_and_preserves_fresh_and_undated(monkeypatch):
    monkeypatch.setenv("EPHEMERAL_RECALL_DAYS", "7")
    module = app(monkeypatch)
    now = module.time.time()
    expired_ts = str(int(now - 30 * 86400))
    fresh_ts = str(int(now - 1 * 86400))

    async def get(path, params=None):
        return {
            "memories": [
                {"id": 10, "document": "expired ephemeral", "metadata": {"project": "demo-app", "retention": "ephemeral", "created_at": expired_ts}},
                {"id": 11, "document": "fresh ephemeral", "metadata": {"project": "Demo App", "retention": "ephemeral", "created_at": fresh_ts}},
                {"id": 12, "document": "undated ephemeral", "metadata": {"project": "demo-app", "retention": "ephemeral"}},
                {"id": 13, "document": "normal old", "metadata": {"project": "demo-app", "retention": "normal", "created_at": expired_ts}},
                {"id": 14, "document": "archived", "metadata": {"project": "demo-app", "lifecycle_status": "archived", "created_at": fresh_ts}},
            ]
        }

    monkeypatch.setattr(module.service.backend, "get", get, raising=False)
    headers = {"Authorization": "Bearer gateway-test"}
    with TestClient(module.app) as client:
        active_body = client.get("/v1/recent?project=demo-app&limit=10", headers=headers).json()
        monkeypatch.setattr(module, "EPHEMERAL_RECALL_DAYS", 0)
        disabled_body = client.get("/v1/recent?project=demo-app&limit=10", headers=headers).json()

    assert [hit["id"] for hit in active_body["results"]] == [11, 12, 13]
    assert [hit["id"] for hit in disabled_body["results"]] == [10, 11, 12, 13]


def test_is_inactive_memory_helper(monkeypatch):
    monkeypatch.setenv("EPHEMERAL_RECALL_DAYS", "7")
    module = app(monkeypatch)
    now = 1_750_000_000.0
    expired_ts = str(int(now - 8 * 86400))
    fresh_ts = str(int(now - 2 * 86400))

    assert not module.is_inactive_memory({"metadata": {"lifecycle_status": "active"}}, now=now)
    assert module.is_inactive_memory({"metadata": {"lifecycle_status": "archived"}}, now=now)
    assert module.is_inactive_memory({"metadata": {"lifecycle_status": "forgotten"}}, now=now)
    assert module.is_inactive_memory(
        {"metadata": {"lifecycle_status": "active", "retention": "ephemeral", "created_at": expired_ts}},
        now=now,
    )
    assert not module.is_inactive_memory(
        {"metadata": {"lifecycle_status": "active", "retention": "ephemeral", "created_at": fresh_ts}},
        now=now,
    )
    assert not module.is_inactive_memory(
        {"metadata": {"retention": "ephemeral"}},
        now=now,
    )
    assert not module.is_inactive_memory(
        {"metadata": {"retention": "ephemeral", "created_at": "2020-01-01T00:00:00Z"}},
        now=now,
    )

    monkeypatch.setattr(module, "EPHEMERAL_RECALL_DAYS", 0)
    assert not module.is_inactive_memory(
        {"metadata": {"lifecycle_status": "active", "retention": "ephemeral", "created_at": expired_ts}},
        now=now,
    )
    assert module.is_inactive_memory({"metadata": {"lifecycle_status": "archived"}}, now=now)


def test_read_and_open_enforce_ephemeral_expiry_and_allow_include_inactive(monkeypatch):
    monkeypatch.setenv("EPHEMERAL_RECALL_DAYS", "7")
    monkeypatch.setenv("MEMORY_DASHBOARD_ORIGIN", "https://reader.example/")
    module = app(monkeypatch)
    now = module.time.time()
    expired_ts = str(int(now - 30 * 86400))
    fresh_ts = str(int(now - 2 * 86400))

    headers = {"Authorization": "Bearer gateway-test"}
    mcp_headers = {
        "Authorization": "Bearer gateway-test",
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
    }

    records = {
        ("agent", "exp-1"): {
            "id": "exp-1",
            "document": "expired ephemeral note",
            "metadata": {"lifecycle_status": "active", "retention": "ephemeral", "created_at": expired_ts},
        },
        ("agent", "fresh-1"): {
            "id": "fresh-1",
            "document": "fresh ephemeral note",
            "metadata": {"lifecycle_status": "active", "retention": "ephemeral", "created_at": fresh_ts},
        },
        ("agent", "undated-1"): {
            "id": "undated-1",
            "document": "undated ephemeral note",
            "metadata": {"retention": "ephemeral"},
        },
        ("agent", "iso-1"): {
            "id": "iso-1",
            "document": "legacy iso ephemeral note",
            "metadata": {"retention": "ephemeral", "created_at": "2020-01-01T00:00:00Z"},
        },
        ("agent", "norm-1"): {
            "id": "norm-1",
            "document": "old normal note",
            "metadata": {"retention": "normal", "created_at": expired_ts},
        },
    }

    async def fake_get(path, params=None):
        parts = path.strip("/").split("/")
        if len(parts) == 3 and parts[0] == "memories":
            rec = records.get((parts[1], parts[2]))
            if rec:
                return {"memory": rec}
        raise HTTPException(404, "Memory not found")

    monkeypatch.setattr(module.service.backend, "get", fake_get, raising=False)

    with TestClient(module.app) as client:
        # Expired ephemeral is blocked by default on HTTP read and open
        assert client.get("/v1/memories/agent/exp-1/read", headers=headers).status_code == 404
        assert client.get("/v1/memories/agent/exp-1/open", headers=headers).status_code == 404

        # Fresh, undated, legacy ISO ephemeral, and old normal remain accessible
        for mem_id in ("fresh-1", "undated-1", "iso-1", "norm-1"):
            assert client.get(f"/v1/memories/agent/{mem_id}/read", headers=headers).status_code == 200
            assert client.get(f"/v1/memories/agent/{mem_id}/open", headers=headers).status_code == 200

        # include_inactive=true allows auditing expired ephemeral memories
        read_inactive = client.get("/v1/memories/agent/exp-1/read?include_inactive=true", headers=headers)
        assert read_inactive.status_code == 200
        assert read_inactive.json()["lifecycle_status"] == "expired"
        assert read_inactive.json()["text"] == "expired ephemeral note"
        assert "expired" in read_inactive.json()["provenance"]

        open_inactive = client.get("/v1/memories/agent/exp-1/open?include_inactive=true", headers=headers)
        assert open_inactive.status_code == 200
        assert open_inactive.json()["lifecycle_status"] == "expired"
        assert open_inactive.json()["url"] == "https://reader.example/memories/agent/exp-1"

        # MCP memory_read and memory_open enforce expiry by default and allow include_inactive=True
        mcp_read_default = client.post(
            "/mcp",
            headers=mcp_headers,
            json={
                "jsonrpc": "2.0",
                "id": 201,
                "method": "tools/call",
                "params": {"name": "memory_read", "arguments": {"category": "agent", "memory_id": "exp-1"}},
            },
        ).json()
        assert mcp_read_default["result"]["isError"] is True

        mcp_open_default = client.post(
            "/mcp",
            headers=mcp_headers,
            json={
                "jsonrpc": "2.0",
                "id": 202,
                "method": "tools/call",
                "params": {"name": "memory_open", "arguments": {"category": "agent", "memory_id": "exp-1"}},
            },
        ).json()
        assert mcp_open_default["result"]["isError"] is True

        mcp_read_inactive = client.post(
            "/mcp",
            headers=mcp_headers,
            json={
                "jsonrpc": "2.0",
                "id": 203,
                "method": "tools/call",
                "params": {
                    "name": "memory_read",
                    "arguments": {"category": "agent", "memory_id": "exp-1", "include_inactive": True},
                },
            },
        ).json()
        assert mcp_read_inactive["result"].get("isError") is not True
        assert mcp_read_inactive["result"]["structuredContent"]["text"] == "expired ephemeral note"

        mcp_open_inactive = client.post(
            "/mcp",
            headers=mcp_headers,
            json={
                "jsonrpc": "2.0",
                "id": 204,
                "method": "tools/call",
                "params": {
                    "name": "memory_open",
                    "arguments": {"category": "agent", "memory_id": "exp-1", "include_inactive": True},
                },
            },
        ).json()
        assert mcp_open_inactive["result"].get("isError") is not True
        assert mcp_open_inactive["result"]["structuredContent"]["url"] == "https://reader.example/memories/agent/exp-1"

        # Raw memory_get remains unchanged and still returns expired ephemeral records
        mcp_get = client.post(
            "/mcp",
            headers=mcp_headers,
            json={
                "jsonrpc": "2.0",
                "id": 205,
                "method": "tools/call",
                "params": {"name": "memory_get", "arguments": {"category": "agent", "memory_id": "exp-1"}},
            },
        ).json()
        assert mcp_get["result"].get("isError") is not True
        assert mcp_get["result"]["structuredContent"]["id"] == "exp-1"

        # Disabling ephemeral expiry (EPHEMERAL_RECALL_DAYS=0) restores default access
        monkeypatch.setattr(module, "EPHEMERAL_RECALL_DAYS", 0)
        assert client.get("/v1/memories/agent/exp-1/read", headers=headers).status_code == 200
        assert client.get("/v1/memories/agent/exp-1/open", headers=headers).status_code == 200


def test_source_downloads_reject_expired_ephemeral_when_active_only(tmp_path, monkeypatch):
    import json
    import sources

    monkeypatch.setenv("EPHEMERAL_RECALL_DAYS", "7")
    module = app(monkeypatch)
    now = module.time.time()
    expired_ts = str(int(now - 30 * 86400))
    fresh_ts = str(int(now - 2 * 86400))

    # Set up file source (obsidian)
    root = tmp_path / "vault"
    root.mkdir()
    state = tmp_path / "obsidian"
    state.mkdir()
    expired_note = root / "expired.md"
    expired_note.write_text("expired file")
    fresh_note = root / "fresh.md"
    fresh_note.write_text("fresh file")
    (state / "state.json").write_text(
        json.dumps({str(expired_note): {"id": "101"}, str(fresh_note): {"id": "102"}})
    )
    monkeypatch.setattr(sources, "STATE", tmp_path)
    monkeypatch.setitem(sources.ROOTS, "obsidian", root)
    monkeypatch.setenv("MEMORY_FILE_SOURCES", "obsidian")
    monkeypatch.setenv("EMAIL_SOURCE_URL", "http://mail-source.test")

    records = {
        ("obsidian", "101"): {
            "id": 101,
            "metadata": {"retention": "ephemeral", "created_at": expired_ts},
        },
        ("obsidian", "102"): {
            "id": 102,
            "metadata": {"retention": "ephemeral", "created_at": fresh_ts},
        },
        ("emails", "201"): {
            "id": 201,
            "metadata": {"retention": "ephemeral", "created_at": expired_ts},
        },
        ("emails", "202"): {
            "id": 202,
            "metadata": {"retention": "ephemeral", "created_at": fresh_ts},
        },
    }

    async def fake_get(path, params=None):
        parts = path.strip("/").split("/")
        if len(parts) == 3 and parts[0] == "memories":
            rec = records.get((parts[1], parts[2]))
            if rec:
                return {"memory": rec}
        raise HTTPException(404, "Memory not found")

    mail_calls = []

    class FakeMailResponse:
        def __init__(self, status_code, payload=None, content=b"", headers=None):
            self.status_code = status_code
            self._payload = payload
            self.content = content
            self.headers = headers or {}

        def json(self):
            return self._payload

    class FakeMailClient:
        async def get(self, url, headers=None):
            mail_calls.append(url)
            if url.endswith("/attachments"):
                return FakeMailResponse(200, payload={"attachments": []})
            return FakeMailResponse(
                200,
                content=b"raw-eml",
                headers={"content-disposition": 'attachment; filename="msg.eml"'},
            )

    monkeypatch.setattr(module.service.backend, "get", fake_get, raising=False)
    monkeypatch.setattr(module, "_get_mail_source_client", lambda: FakeMailClient())
    headers = {"Authorization": "Bearer gateway-test"}

    with TestClient(module.app) as client:
        # Expired ephemeral sources return 404 without hitting upstream mail source
        assert client.get("/v1/memories/obsidian/101/original", headers=headers).status_code == 404
        assert client.get("/v1/memories/emails/201/attachments", headers=headers).status_code == 404
        assert client.get("/v1/memories/emails/201/original", headers=headers).status_code == 404
        assert mail_calls == []

        # Fresh ephemeral sources succeed
        fresh_file_resp = client.get("/v1/memories/obsidian/102/original", headers=headers)
        assert fresh_file_resp.status_code == 200
        assert fresh_file_resp.content == b"fresh file"
        assert client.get("/v1/memories/emails/202/attachments", headers=headers).status_code == 200
        assert len(mail_calls) == 1

        # Disabling ephemeral expiry allows expired source downloads
        monkeypatch.setattr(module, "EPHEMERAL_RECALL_DAYS", 0)
        expired_file_resp = client.get("/v1/memories/obsidian/101/original", headers=headers)
        assert expired_file_resp.status_code == 200
        assert expired_file_resp.content == b"expired file"
        assert client.get("/v1/memories/emails/201/attachments", headers=headers).status_code == 200
        expired_mail_orig = client.get("/v1/memories/emails/201/original", headers=headers)
        assert expired_mail_orig.status_code == 200
        assert expired_mail_orig.content == b"raw-eml"


def test_recall_filters_expired_ephemeral_and_counts_explain_inactive(monkeypatch):
    monkeypatch.setenv("EPHEMERAL_RECALL_DAYS", "7")
    module = app(monkeypatch)
    now = module.time.time()
    expired_ts = str(int(now - 30 * 86400))
    fresh_ts = str(int(now - 2 * 86400))

    async def fake_post(path, payload):
        assert path == "/search"
        return {
            "results": [
                {
                    "id": "exp-1",
                    "category": "agent",
                    "document": "expired ephemeral note",
                    "metadata": {"retention": "ephemeral", "created_at": expired_ts},
                    "score": 0.99,
                },
                {
                    "id": "fresh-1",
                    "category": "agent",
                    "document": "fresh ephemeral note",
                    "metadata": {"retention": "ephemeral", "created_at": fresh_ts},
                    "score": 0.98,
                },
                {
                    "id": "undated-1",
                    "category": "agent",
                    "document": "undated ephemeral note",
                    "metadata": {"retention": "ephemeral"},
                    "score": 0.97,
                },
                {
                    "id": "iso-1",
                    "category": "agent",
                    "document": "legacy iso ephemeral note",
                    "metadata": {"retention": "ephemeral", "created_at": "2020-01-01T00:00:00Z"},
                    "score": 0.96,
                },
                {
                    "id": "norm-1",
                    "category": "agent",
                    "document": "old normal note",
                    "metadata": {"retention": "normal", "created_at": expired_ts},
                    "score": 0.95,
                },
                {
                    "id": "arch-1",
                    "category": "agent",
                    "document": "archived note",
                    "metadata": {"lifecycle_status": "archived", "created_at": fresh_ts},
                    "score": 0.94,
                },
            ]
        }

    monkeypatch.setattr(module.service.backend, "post", fake_post, raising=False)
    headers = {"Authorization": "Bearer gateway-test"}

    with TestClient(module.app) as client:
        active_resp = client.post(
            "/v1/recall",
            headers=headers,
            json={"query": "ephemeral note", "categories": ["agent"], "limit": 10, "explain": True},
        )
        assert active_resp.status_code == 200
        active_body = active_resp.json()
        assert [hit["id"] for hit in active_body["results"]] == ["fresh-1", "undated-1", "iso-1", "norm-1"]
        assert active_body["explanation"]["dropped"]["inactive"] == 2

        inactive_resp = client.post(
            "/v1/recall",
            headers=headers,
            json={
                "query": "ephemeral note",
                "categories": ["agent"],
                "limit": 10,
                "include_inactive": True,
                "explain": True,
            },
        )
        assert inactive_resp.status_code == 200
        inactive_body = inactive_resp.json()
        assert [hit["id"] for hit in inactive_body["results"]] == [
            "exp-1",
            "fresh-1",
            "undated-1",
            "iso-1",
            "norm-1",
            "arch-1",
        ]
        assert inactive_body["explanation"]["dropped"]["inactive"] == 0

        monkeypatch.setattr(module, "EPHEMERAL_RECALL_DAYS", 0)
        disabled_resp = client.post(
            "/v1/recall",
            headers=headers,
            json={"query": "ephemeral note", "categories": ["agent"], "limit": 10, "explain": True},
        )
        assert disabled_resp.status_code == 200
        disabled_body = disabled_resp.json()
        assert [hit["id"] for hit in disabled_body["results"]] == [
            "exp-1",
            "fresh-1",
            "undated-1",
            "iso-1",
            "norm-1",
        ]
        assert disabled_body["explanation"]["dropped"]["inactive"] == 1


def test_recall_preserves_pinned_code_hits_for_tail_and_slot_pins(monkeypatch):
    module = app(monkeypatch)
    headers = {"Authorization": "Bearer gateway-test"}

    tail_pin_rows = [
        {
            "id": f"agent-{i}",
            "category": "agent",
            "document": f"agent memory {i}",
            "metadata": {"lifecycle_status": "active", "project": "memory-hub"},
            "score": 0.95 - (i * 0.02),
            "rerank_score": 0.95 - (i * 0.02),
        }
        for i in range(1, 8)
    ] + [
        {
            "id": "code-exact-1",
            "category": "code",
            "document": "def budget_ms(): return 1234567890",
            "metadata": {"lifecycle_status": "active", "project": "memory-hub", "file_path": "src/budget.py"},
            "score": 0.40,
            "rerank_score": 0.40,
            "exact_name_pinned": True,
        }
    ]

    slot_pin_rows = [
        {
            "id": f"agent-{i}",
            "category": "agent",
            "document": f"agent memory {i}",
            "metadata": {"lifecycle_status": "active", "project": "memory-hub"},
            "score": 0.95 - (i * 0.02),
            "rerank_score": 0.95 - (i * 0.02),
        }
        for i in range(1, 5)
    ] + [
        {
            "id": "code-exact-1",
            "category": "code",
            "document": "def budget_ms(): return 1234567890",
            "metadata": {"lifecycle_status": "active", "project": "memory-hub", "file_path": "src/budget.py"},
            "score": 0.55,
            "rerank_score": 0.55,
            "exact_name_pinned": True,
        },
        {
            "id": "code-exact-2",
            "category": "code",
            "document": "def budget_ms_helper(): pass",
            "metadata": {"lifecycle_status": "active", "project": "memory-hub", "file_path": "src/helper.py"},
            "score": 0.50,
            "rerank_score": 0.50,
            "exact_name_pinned": True,
        },
    ]

    current_rows = tail_pin_rows

    async def fake_post(path, payload):
        assert path == "/search-multi"
        return {"results": [dict(row) for row in current_rows]}

    monkeypatch.setattr(module.service.backend, "post", fake_post, raising=False)

    with TestClient(module.app) as client:
        # Case A: tail pin at index 7 of 8 with limit=3, profile="coding", include_inactive=False, explain=False.
        resp_tail = client.post(
            "/v1/recall",
            headers=headers,
            json={"query": "budget_ms", "profile": "coding", "limit": 3, "include_inactive": False, "explain": False},
        )
        assert resp_tail.status_code == 200
        body_tail = resp_tail.json()
        assert [(hit["category"], hit["id"]) for hit in body_tail["results"]] == [
            ("agent", "agent-1"),
            ("agent", "agent-2"),
            ("code", "code-exact-1"),
        ]
        assert all("exact_name_pinned" not in hit for hit in body_tail["results"])

        # Compact mode and document_max_chars formatting on preserved pinned code hit.
        resp_compact = client.post(
            "/v1/recall",
            headers=headers,
            json={
                "query": "budget_ms",
                "profile": "coding",
                "limit": 3,
                "compact": True,
                "include_inactive": False,
                "explain": False,
            },
        )
        assert resp_compact.status_code == 200
        body_compact = resp_compact.json()
        assert [(hit["category"], hit["id"]) for hit in body_compact["results"]] == [
            ("agent", "agent-1"),
            ("agent", "agent-2"),
            ("code", "code-exact-1"),
        ]
        assert "summary" in body_compact["results"][2]
        assert all("exact_name_pinned" not in hit for hit in body_compact["results"])

        resp_truncated = client.post(
            "/v1/recall",
            headers=headers,
            json={
                "query": "budget_ms",
                "profile": "coding",
                "limit": 3,
                "document_max_chars": 12,
                "include_inactive": False,
                "explain": False,
            },
        )
        assert resp_truncated.status_code == 200
        body_truncated = resp_truncated.json()
        assert body_truncated["results"][2]["id"] == "code-exact-1"
        assert body_truncated["results"][2]["document"] == "def budget_m"
        assert all("exact_name_pinned" not in hit for hit in body_truncated["results"])

        # Case B: slot pin at index 4 of 6 with limit=3, profile="coding", include_inactive=False, explain=False.
        current_rows = slot_pin_rows
        resp_slot = client.post(
            "/v1/recall",
            headers=headers,
            json={"query": "budget_ms", "profile": "coding", "limit": 3, "include_inactive": False, "explain": False},
        )
        assert resp_slot.status_code == 200
        body_slot = resp_slot.json()
        assert [(hit["category"], hit["id"]) for hit in body_slot["results"]] == [
            ("agent", "agent-1"),
            ("agent", "agent-2"),
            ("code", "code-exact-1"),
        ]
        assert all("exact_name_pinned" not in hit for hit in body_slot["results"])


def test_recall_pinned_code_respects_limit_one_post_filters_and_explain(monkeypatch):
    module = app(monkeypatch)
    headers = {"Authorization": "Bearer gateway-test"}

    def make_rows(*, code_project="memory-hub", code_score=0.45, code_status="active", include_marker=True):
        rows = [
            {
                "id": f"agent-{i}",
                "category": "agent",
                "document": f"agent memory {i}",
                "metadata": {"lifecycle_status": "active", "project": "memory-hub"},
                "score": 0.95 - (i * 0.02),
                "rerank_score": 0.95 - (i * 0.02),
                "explanation": {"ranked_by": "cross_encoder"},
            }
            for i in range(1, 6)
        ]
        code_row = {
            "id": "code-exact-1",
            "category": "code",
            "document": "def budget_ms(): pass",
            "metadata": {"lifecycle_status": code_status, "project": code_project, "file_path": "src/budget.py"},
            "score": code_score,
            "rerank_score": code_score,
            "explanation": {"ranked_by": "cross_encoder", "exact_name_pinned": True},
        }
        if include_marker:
            code_row["exact_name_pinned"] = True
        rows.append(code_row)
        return rows

    backend_rows = make_rows()

    async def fake_post(path, payload):
        if path == "/search":
            return {
                "results": [
                    {
                        "id": "code-exact-1",
                        "document": "def budget_ms(): pass",
                        "metadata": {"lifecycle_status": "active", "project": "memory-hub"},
                        "score": 0.8,
                        "exact_name_pinned": True,
                    }
                ]
            }
        assert path == "/search-multi"
        return {"results": [dict(row) for row in backend_rows]}

    monkeypatch.setattr(module.service.backend, "post", fake_post, raising=False)

    with TestClient(module.app) as client:
        # limit=1 never displaces the top agent hit.
        resp_limit_one = client.post(
            "/v1/recall",
            headers=headers,
            json={"query": "budget_ms", "profile": "coding", "limit": 1, "explain": False},
        )
        assert resp_limit_one.status_code == 200
        body_limit_one = resp_limit_one.json()
        assert [(hit["category"], hit["id"]) for hit in body_limit_one["results"]] == [("agent", "agent-1")]
        assert all("exact_name_pinned" not in hit for hit in body_limit_one["results"])

        # explain=True preserves explanation.exact_name_pinned, strips top-level exact_name_pinned,
        # and counts all trimmed rows including the displaced tail hit.
        resp_explain = client.post(
            "/v1/recall",
            headers=headers,
            json={"query": "budget_ms", "profile": "coding", "limit": 3, "explain": True},
        )
        assert resp_explain.status_code == 200
        body_explain = resp_explain.json()
        assert [(hit["category"], hit["id"]) for hit in body_explain["results"]] == [
            ("agent", "agent-1"),
            ("agent", "agent-2"),
            ("code", "code-exact-1"),
        ]
        assert all("exact_name_pinned" not in hit for hit in body_explain["results"])
        assert body_explain["results"][2]["explanation"]["exact_name_pinned"] is True
        # 6 surviving rows - 3 returned = 3 trimmed (agent-4, agent-5, and displaced agent-3).
        assert body_explain["explanation"]["dropped"]["limit_trimmed"] == 3

        # Pinned code hit failing project filter is dropped.
        backend_rows = make_rows(code_project="other-repo")
        resp_project = client.post(
            "/v1/recall",
            headers=headers,
            json={"query": "budget_ms", "profile": "coding", "project": "memory-hub", "limit": 3, "explain": True},
        )
        assert resp_project.status_code == 200
        body_project = resp_project.json()
        assert [(hit["category"], hit["id"]) for hit in body_project["results"]] == [
            ("agent", "agent-1"),
            ("agent", "agent-2"),
            ("agent", "agent-3"),
        ]
        assert body_project["explanation"]["dropped"]["project_mismatch"] == 1
        assert body_project["explanation"]["dropped"]["limit_trimmed"] == 2

        # Pinned code hit failing min_score filter is dropped.
        backend_rows = make_rows(code_score=0.20)
        resp_score = client.post(
            "/v1/recall",
            headers=headers,
            json={"query": "budget_ms", "profile": "coding", "min_score": 0.50, "limit": 3, "explain": True},
        )
        assert resp_score.status_code == 200
        body_score = resp_score.json()
        assert [(hit["category"], hit["id"]) for hit in body_score["results"]] == [
            ("agent", "agent-1"),
            ("agent", "agent-2"),
            ("agent", "agent-3"),
        ]
        assert body_score["explanation"]["dropped"]["below_min_score"] == 1
        assert body_score["explanation"]["dropped"]["limit_trimmed"] == 2

        # Inactive pinned code hit is dropped when include_inactive=False.
        backend_rows = make_rows(code_status="archived")
        resp_inactive = client.post(
            "/v1/recall",
            headers=headers,
            json={"query": "budget_ms", "profile": "coding", "include_inactive": False, "limit": 3, "explain": True},
        )
        assert resp_inactive.status_code == 200
        body_inactive = resp_inactive.json()
        assert [(hit["category"], hit["id"]) for hit in body_inactive["results"]] == [
            ("agent", "agent-1"),
            ("agent", "agent-2"),
            ("agent", "agent-3"),
        ]
        assert body_inactive["explanation"]["dropped"]["inactive"] == 1
        assert body_inactive["explanation"]["dropped"]["limit_trimmed"] == 2

        # Graceful degradation when an older backend omits exact_name_pinned.
        backend_rows = make_rows(include_marker=False)
        resp_legacy = client.post(
            "/v1/recall",
            headers=headers,
            json={"query": "budget_ms", "profile": "coding", "limit": 3, "explain": False},
        )
        assert resp_legacy.status_code == 200
        body_legacy = resp_legacy.json()
        assert [(hit["category"], hit["id"]) for hit in body_legacy["results"]] == [
            ("agent", "agent-1"),
            ("agent", "agent-2"),
            ("agent", "agent-3"),
        ]

        # Single-category code recall also strips top-level exact_name_pinned.
        resp_single = client.post(
            "/v1/recall",
            headers=headers,
            json={"query": "budget_ms", "categories": ["code"], "limit": 3, "explain": False},
        )
        assert resp_single.status_code == 200
        body_single = resp_single.json()
        assert [(hit["category"], hit["id"]) for hit in body_single["results"]] == [("code", "code-exact-1")]
        assert "exact_name_pinned" not in body_single["results"][0]


def test_recall_explain_forwards_grounding_flags_and_ungrounded_drops(monkeypatch):
    module = app(monkeypatch)
    headers = {"Authorization": "Bearer gateway-test"}

    class GroundingExplainBackend:
        def __init__(self, *, fail_multi: bool = False) -> None:
            self.fail_multi = fail_multi

        async def post(self, path, payload):
            if path == "/search-multi":
                if self.fail_multi:
                    req = httpx.Request("POST", "http://memorex/search-multi")
                    resp = httpx.Response(404, request=req)
                    raise httpx.HTTPStatusError("not found", request=req, response=resp)
                response = {
                    "results": [
                        {
                            "category": "agent",
                            "id": "a-1",
                            "document": "The reflection worker writes durable memory.",
                            "metadata": {},
                            "score": 0.5,
                            "cross_encoder_score": 1.2,
                            "rerank_score": 0.77,
                            **(
                                {
                                    "explanation": {
                                        "matched_via": "hybrid",
                                        "ranked_by": "cross_encoder",
                                        "grounded": True,
                                        "grounding_coverage": 1.0,
                                    }
                                }
                                if payload.get("explain")
                                else {}
                            ),
                        }
                    ],
                }
                if payload.get("explain"):
                    response["explanation"] = {
                        "reranker_applied": True,
                        "lexical_timed_out": False,
                        "budget_timed_out": False,
                        "cache_hit": False,
                        "embedding_fallback": False,
                        "latency_ms": 18.2,
                        "grounding_dropped": 0,
                        "grounding_coverage_ranked": False,
                        "grounding_partitioned": True,
                    }
                return response

            assert path == "/search"
            category = payload["category"]
            if category == "agent":
                exp = {
                    "reranker_applied": False,
                    "lexical_timed_out": False,
                    "budget_timed_out": False,
                    "cache_hit": False,
                    "embedding_fallback": False,
                    "latency_ms": 14.0,
                    "grounding_dropped": 2,
                    "grounding_coverage_ranked": True,
                    "grounding_partitioned": False,
                }
            else:
                exp = {
                    "reranker_applied": True,
                    "lexical_timed_out": False,
                    "budget_timed_out": False,
                    "cache_hit": False,
                    "embedding_fallback": False,
                    "latency_ms": 21.5,
                    "grounding_dropped": 1,
                    "grounding_coverage_ranked": False,
                    "grounding_partitioned": True,
                }
            response = {
                "results": [
                    {
                        "id": f"{category}-1",
                        "document": "The reflection worker writes durable memory.",
                        "metadata": {},
                        "score": 0.5,
                        **(
                            {
                                "explanation": {
                                    "matched_via": "hybrid",
                                    "ranked_by": "grounding_coverage",
                                    "grounded": True,
                                    "grounding_coverage": 1.0,
                                }
                            }
                            if payload.get("explain")
                            else {}
                        ),
                    }
                ],
            }
            if payload.get("explain"):
                response["explanation"] = exp
            return response

    with TestClient(module.app) as client:
        # 1. Single-category unreranked path
        module.service.backend = GroundingExplainBackend(fail_multi=False)
        single = client.post(
            "/v1/recall",
            headers=headers,
            json={"query": "reflection worker memory", "categories": ["agent"], "explain": True},
        ).json()
        assert single["explanation"]["grounding_coverage_ranked"] is True
        assert single["explanation"]["grounding_partitioned"] is False
        assert "grounding_dropped" not in single["explanation"]
        assert single["explanation"]["dropped"]["ungrounded"] == 2
        assert single["results"][0]["explanation"]["ranked_by"] == "grounding_coverage"

        # 2. /search-multi reranked path
        multi = client.post(
            "/v1/recall",
            headers=headers,
            json={"query": "reflection worker memory", "categories": ["agent", "code"], "explain": True},
        ).json()
        assert multi["explanation"]["reranker_applied"] is True
        assert multi["explanation"]["grounding_partitioned"] is True
        assert multi["explanation"]["grounding_coverage_ranked"] is False
        assert "grounding_dropped" not in multi["explanation"]
        assert multi["explanation"]["dropped"]["ungrounded"] == 0

        # 3. Legacy fan-out sums grounding_dropped and ORs boolean flags
        module.service.backend = GroundingExplainBackend(fail_multi=True)
        fanout = client.post(
            "/v1/recall",
            headers=headers,
            json={"query": "reflection worker memory", "categories": ["agent", "code"], "explain": True},
        ).json()
        assert fanout["explanation"]["grounding_coverage_ranked"] is True
        assert fanout["explanation"]["grounding_partitioned"] is True
        assert "grounding_dropped" not in fanout["explanation"]
        assert fanout["explanation"]["dropped"]["ungrounded"] == 3

        # 4. explain=False emits no explanation
        plain = client.post(
            "/v1/recall",
            headers=headers,
            json={"query": "reflection worker memory", "categories": ["agent", "code"], "explain": False},
        ).json()
        assert "explanation" not in plain

def test_provenance_tokens_and_compact_history_item_expose_actor_and_lifecycle_reasons(monkeypatch):
    module = app(monkeypatch)
    headers = {"Authorization": "Bearer gateway-test"}

    long_reason = (
        "Superseded after security architecture review required 15-minute single-use "
        "refresh token rotation with strict session fingerprint binding and audit logging"
    )
    records = {
        ("agent", "v0_legacy"): {
            "id": "v0_legacy",
            "document": "Legacy static bearer token configuration.",
            "metadata": {
                "lifecycle_status": "archived",
                "recorded_at": "2026-09-01T00:00:00Z",
                "superseded_by_category": "agent",
                "superseded_by_id": "v1_forgotten",
            },
        },
        ("agent", "v1_forgotten"): {
            "id": "v1_forgotten",
            "document": "Temporary debug token bypass.",
            "metadata": {
                "memory_kind": "decision",
                "lifecycle_status": "forgotten",
                "recorded_at": "2026-10-01T00:00:00Z",
                "created_by": "codex",
                "modified_by": "sgerner",
                "forget_reason": "Contained staging secret reference",
                "archive_reason": "Older archive note should not override forget_reason",
                "supersedes_category": "agent",
                "supersedes_id": "v0_legacy",
                "superseded_by_category": "agent",
                "superseded_by_id": "v2_superseded",
            },
        },
        ("agent", "v2_superseded"): {
            "id": "v2_superseded",
            "document": "Use 24-hour OAuth refresh tokens for gateway sessions.",
            "metadata": {
                "memory_kind": "decision",
                "repo": "sgerner/memory-hub",
                "path": "agent-gateway/auth/refresh_tokens.py",
                "lifecycle_status": "archived",
                "recorded_at": "2026-11-01T00:00:00Z",
                "created_by": "codex",
                "modified_by": "claude-code",
                "archive_reason": long_reason,
                "supersedes_category": "agent",
                "supersedes_id": "v1_forgotten",
                "superseded_by_category": "agent",
                "superseded_by_id": "v3_restored",
            },
        },
        ("agent", "v3_restored"): {
            "id": "v3_restored",
            "document": "Use 15-minute OAuth refresh tokens with rotation on every use.",
            "metadata": {
                "memory_kind": "decision",
                "lifecycle_status": "active",
                "recorded_at": "2026-12-01T00:00:00Z",
                "created_by": "codex",
                "modified_by": "dashboard",
                "archive_reason": "Temporarily archived during incident",
                "restore_reason": "Restored after confirming rotation support",
                "supersedes_category": "agent",
                "supersedes_id": "v2_superseded",
            },
        },
    }

    # provenance_tokens emits restore_reason for restored active revisions without colliding with archive_reason
    restored_tokens = module.provenance_tokens("agent", records[("agent", "v3_restored")]["metadata"])
    assert any(t == "restored by dashboard: Restored after confirming rotation support" for t in restored_tokens)
    assert not any("Temporarily archived during incident" in t for t in restored_tokens)

    # Active revision with modified_by (e.g. patched) but no restore_reason emits no restored token
    patched_active_tokens = module.provenance_tokens(
        "agent",
        {"lifecycle_status": "active", "created_by": "codex", "modified_by": "sgerner", "archive_reason": "Stale"},
    )
    assert not any("restored" in t or "Stale" in t for t in patched_active_tokens)

    # Active revision with restore_reason and no modified_by
    restore_only_tokens = module.provenance_tokens(
        "agent",
        {"lifecycle_status": "active", "restore_reason": "Re-enabled for audit"},
    )
    assert "restored: Re-enabled for audit" in restore_only_tokens

    class AuditChainBackend(FakeBackend):
        async def get(self, path: str, params: dict | None = None) -> dict:
            if path.startswith("/memories/"):
                parts = path.split("/")
                if len(parts) == 4:
                    key = (parts[2], parts[3])
                    if key in records:
                        return {"memory": records[key]}
                    raise HTTPException(status_code=404, detail="Memory not found")
            return await super().get(path, params)

    module.service.backend = AuditChainBackend()

    with TestClient(module.app) as client:
        resp = client.get("/v1/memories/agent/v3_restored/history", headers=headers)
        assert resp.status_code == 200
        items = resp.json()["items"]
        assert [item["id"] for item in items] == ["v0_legacy", "v1_forgotten", "v2_superseded", "v3_restored"]

        # Legacy revision omits empty actor and lifecycle_reason keys
        legacy = items[0]
        assert "created_by" not in legacy
        assert "modified_by" not in legacy
        assert "lifecycle_reason" not in legacy

        # Forgotten revision resolves forget_reason over archive_reason
        forgotten = items[1]
        assert forgotten["created_by"] == "codex"
        assert forgotten["modified_by"] == "sgerner"
        assert forgotten["lifecycle_reason"] == "Contained staging secret reference"

        # Superseded revision preserves full lifecycle_reason even when provenance clips at 140 chars
        superseded = items[2]
        assert len(superseded["provenance"]) <= module.PROVENANCE_MAX_LEN
        assert superseded["created_by"] == "codex"
        assert superseded["modified_by"] == "claude-code"
        assert superseded["lifecycle_reason"] == long_reason

        # Restored active revision resolves restore_reason without colliding with older archive_reason
        restored = items[3]
        assert restored["lifecycle_status"] == "active"
        assert restored["created_by"] == "codex"
        assert restored["modified_by"] == "dashboard"
        assert restored["lifecycle_reason"] == "Restored after confirming rotation support"
        assert "restored by dashboard: Restored after confirming rotation support" in restored["provenance"]


def test_derived_expired_lifecycle_status_precedence_and_provenance(monkeypatch):
    monkeypatch.setenv("EPHEMERAL_RECALL_DAYS", "7")
    module = app(monkeypatch)
    now = module.time.time()
    expired_ts = str(int(now - 30 * 86400))
    fresh_ts = str(int(now - 2 * 86400))

    active_ephemeral = {
        "id": "eph-fresh",
        "metadata": {"lifecycle_status": "active", "retention": "ephemeral", "created_at": fresh_ts},
    }
    expired_ephemeral = {
        "id": "eph-expired",
        "metadata": {
            "lifecycle_status": "active",
            "retention": "ephemeral",
            "created_at": expired_ts,
            "memory_kind": "observation",
            "source": "agent",
        },
    }
    archived_expired = {
        "id": "eph-archived",
        "metadata": {
            "lifecycle_status": "archived",
            "retention": "ephemeral",
            "created_at": expired_ts,
            "modified_by": "operator",
            "archive_reason": "Reviewed and closed",
        },
    }
    forgotten_expired = {
        "id": "eph-forgotten",
        "metadata": {
            "lifecycle_status": "forgotten",
            "retention": "ephemeral",
            "created_at": expired_ts,
            "modified_by": "operator",
            "forget_reason": "Outdated secret",
        },
    }

    assert module.lifecycle_status_for(active_ephemeral, now=now) == "active"
    assert module.lifecycle_status_for(expired_ephemeral, now=now) == "expired"
    assert module.lifecycle_status_for(archived_expired, now=now) == "archived"
    assert module.lifecycle_status_for(forgotten_expired, now=now) == "forgotten"

    # Stored metadata is never mutated
    assert expired_ephemeral["metadata"]["lifecycle_status"] == "active"

    # Provenance emits "expired" for expired ephemerals and preserves archived/forgotten precedence
    expired_tokens = module.provenance_tokens("agent", expired_ephemeral["metadata"])
    assert "expired" in expired_tokens
    archived_tokens = module.provenance_tokens("agent", archived_expired["metadata"])
    assert "expired" not in archived_tokens
    assert "archived by operator: Reviewed and closed" in archived_tokens
    forgotten_tokens = module.provenance_tokens("agent", forgotten_expired["metadata"])
    assert "expired" not in forgotten_tokens
    assert "forgotten by operator: Outdated secret" in forgotten_tokens


def test_derived_expired_status_across_gateway_endpoints_and_restore_guard(monkeypatch):
    monkeypatch.setenv("EPHEMERAL_RECALL_DAYS", "7")
    monkeypatch.setenv("MEMORY_DASHBOARD_ORIGIN", "https://reader.example")
    module = app(monkeypatch)
    now = module.time.time()
    expired_ts = str(int(now - 30 * 86400))
    fresh_ts = str(int(now - 2 * 86400))

    records = {
        ("agent", "eph-active"): {
            "id": "eph-active",
            "document": "Fresh ephemeral note",
            "metadata": {"lifecycle_status": "active", "retention": "ephemeral", "created_at": fresh_ts},
        },
        ("agent", "eph-expired"): {
            "id": "eph-expired",
            "document": "Expired ephemeral note",
            "metadata": {
                "lifecycle_status": "active",
                "retention": "ephemeral",
                "created_at": expired_ts,
                "archive_reason": "Earlier archive",
                "memory_kind": "note",
            },
        },
        ("agent", "eph-archived-expired"): {
            "id": "eph-archived-expired",
            "document": "Archived expired ephemeral note",
            "metadata": {
                "lifecycle_status": "archived",
                "retention": "ephemeral",
                "created_at": expired_ts,
                "archive_reason": "Manually archived",
            },
        },
        ("agent", "eph-forgotten-expired"): {
            "id": "eph-forgotten-expired",
            "document": "Forgotten expired ephemeral note",
            "metadata": {
                "lifecycle_status": "forgotten",
                "retention": "ephemeral",
                "created_at": expired_ts,
                "forget_reason": "Manually forgotten",
            },
        },
        ("agent", "eph-archived-fresh"): {
            "id": "eph-archived-fresh",
            "document": "Archived fresh ephemeral note",
            "metadata": {
                "lifecycle_status": "archived",
                "retention": "ephemeral",
                "created_at": fresh_ts,
            },
        },
    }
    post_calls: list[tuple[str, dict]] = []

    class EphemeralBackend(FakeBackend):
        async def get(self, path: str, params: dict | None = None) -> dict:
            parts = path.strip("/").split("/")
            if len(parts) == 3 and parts[0] == "memories":
                rec = records.get((parts[1], parts[2]))
                if rec is None:
                    raise HTTPException(404, "Memory not found")
                return {"memory": rec}
            if len(parts) == 2 and parts[0] == "memories":
                cat = parts[1]
                return {"memories": [rec for (c, _), rec in records.items() if c == cat]}
            return await super().get(path, params)

        async def post(self, path: str, payload: dict) -> dict:
            post_calls.append((path, payload))
            if path == "/search":
                cat = payload["category"]
                return {
                    "results": [
                        {**rec, "category": cat, "score": 0.9}
                        for (c, _), rec in records.items()
                        if c == cat
                    ]
                }
            if path == "/update":
                return {"success": True}
            return await super().post(path, payload)

    module.service.backend = EphemeralBackend()
    headers = {"Authorization": "Bearer gateway-test"}

    with TestClient(module.app) as client:
        # get_memory returns derived top-level lifecycle_status without mutating metadata
        fetched = client.get("/v1/memories/agent/eph-expired", headers=headers).json()
        assert fetched["lifecycle_status"] == "expired"
        assert fetched["metadata"]["lifecycle_status"] == "active"

        # list_memories with include_inactive=true reports derived statuses
        listed = client.get("/v1/memories/agent?limit=10&include_inactive=true", headers=headers).json()
        statuses_by_id = {m["id"]: m["lifecycle_status"] for m in listed["memories"]}
        assert statuses_by_id["eph-active"] == "active"
        assert statuses_by_id["eph-expired"] == "expired"
        assert statuses_by_id["eph-archived-expired"] == "archived"
        assert statuses_by_id["eph-forgotten-expired"] == "forgotten"

        # non-compact recall with include_inactive=true reports derived statuses
        recalled = client.post(
            "/v1/recall",
            headers=headers,
            json={"query": "ephemeral", "categories": ["agent"], "include_inactive": True, "compact": False},
        ).json()
        recall_statuses = {m["id"]: m["lifecycle_status"] for m in recalled["results"]}
        assert recall_statuses["eph-active"] == "active"
        assert recall_statuses["eph-expired"] == "expired"
        assert recall_statuses["eph-archived-expired"] == "archived"
        assert recall_statuses["eph-forgotten-expired"] == "forgotten"

        # overview reports derived lifecycle_status on records and counts "expired"
        overview = client.get("/v1/overview?sample_limit=10", headers=headers).json()
        assert overview["loaded_statuses"]["expired"] == 1
        assert overview["loaded_statuses"]["active"] == 1
        assert overview["loaded_statuses"]["archived"] == 2
        assert overview["loaded_statuses"]["forgotten"] == 1
        overview_agent = {m["id"]: m["lifecycle_status"] for m in overview["categories"]["agent"]["memories"]}
        assert overview_agent["eph-expired"] == "expired"

        # history returns lifecycle_status: "expired" and expired provenance
        history = client.get("/v1/memories/agent/eph-expired/history", headers=headers).json()
        assert history["items"][0]["lifecycle_status"] == "expired"
        assert "lifecycle_reason" not in history["items"][0]
        assert "expired" in history["items"][0]["provenance"]
        assert history["head"]["lifecycle_status"] == "expired"

        # restore rejects active-expired, archived-expired, and forgotten-expired ephemerals with HTTP 409 without calling /update
        post_calls.clear()
        for expired_id in ("eph-expired", "eph-archived-expired", "eph-forgotten-expired"):
            resp = client.post(
                f"/v1/memories/agent/{expired_id}/restore",
                headers=headers,
                json={"reason": "try restore", "source_agent": "dashboard"},
            )
            assert resp.status_code == 409
            detail = resp.json()["detail"].lower()
            assert "expired ephemeral" in detail
            assert "retention" in detail
        assert [p for p, _ in post_calls if p == "/update"] == []

        # restore still succeeds for a non-expired archived ephemeral
        ok_resp = client.post(
            "/v1/memories/agent/eph-archived-fresh/restore",
            headers=headers,
            json={"reason": "still within window", "source_agent": "dashboard"},
        )
        assert ok_resp.status_code == 200
        assert ok_resp.json()["status"] == "active"
        assert [p for p, _ in post_calls if p == "/update"] == ["/update"]








def test_history_diffs_skip_disallowed_rows_and_flag_clipped_sources(monkeypatch):
    import main as gateway

    monkeypatch.setattr(gateway, "DEFAULT_CATEGORIES", ["agent"])
    head = "x" * gateway.HISTORY_DIFF_DOCUMENT_LIMIT
    rows = [
        {"category": "emails", "id": "1", "document": "private"},
        {"category": "agent", "id": "2", "document": head},
        {"category": "agent", "id": "3", "document": head},
    ]
    items = [{}, {}, {}]

    gateway._attach_history_diffs(items, rows)

    assert items[1] == {}
    assert items[2] == {"diff_clipped": True}


def test_supersede_expired_ephemeral_memory_archives_previous_and_creates_active_replacement(monkeypatch):
    monkeypatch.setenv("EPHEMERAL_RECALL_DAYS", "7")
    module = app(monkeypatch)
    now = module.time.time()
    expired_ts = str(int(now - 30 * 86400))

    records: dict[tuple[str, str], dict] = {
        ("documents", "doc-ephemeral-042"): {
            "id": "doc-ephemeral-042",
            "document": "Expired sprint triage notes.",
            "metadata": {
                "title": "Q4 Sprint Triage Notes",
                "lifecycle_status": "active",
                "retention": "ephemeral",
                "created_at": expired_ts,
                "project": "memory-hub",
            },
        }
    }
    supersede_payloads: list[dict] = []

    class SupersedeExpiredBackend(FakeBackend):
        async def get(self, path: str, params: dict | None = None) -> dict:
            parts = path.strip("/").split("/")
            if len(parts) == 3 and parts[0] == "memories":
                rec = records.get((parts[1], parts[2]))
                if rec is None:
                    raise HTTPException(404, "Memory not found")
                return {"memory": rec}
            return await super().get(path, params)

        async def post(self, path: str, payload: dict) -> dict:
            if path == "/supersede":
                supersede_payloads.append(payload)
                prev_key = (payload["previous_category"], payload["previous_id"])
                prev = records.get(prev_key)
                if prev is None:
                    raise HTTPException(404, "Memory not found")
                new_id = "mem-promoted-001"
                new_cat = payload["category"]
                new_meta = {**payload["metadata"]}
                if payload.get("inherit_project_scope") and "project" in prev["metadata"]:
                    new_meta.setdefault("project", prev["metadata"]["project"])
                prev["metadata"] = {
                    **prev["metadata"],
                    **payload["previous_metadata"],
                    "superseded_by_id": new_id,
                    "superseded_by_category": new_cat,
                }
                records[(new_cat, new_id)] = {
                    "id": new_id,
                    "document": payload["content"],
                    "metadata": new_meta,
                }
                return {
                    "memory": {"id": new_id, "document": payload["content"], "metadata": new_meta},
                    "previous": {"id": payload["previous_id"], "status": "archived"},
                }
            return await super().post(path, payload)

    module.service.backend = SupersedeExpiredBackend()
    headers = {"Authorization": "Bearer gateway-test"}

    with TestClient(module.app) as client:
        before = client.get("/v1/memories/documents/doc-ephemeral-042", headers=headers)
        assert before.status_code == 200
        assert before.json()["lifecycle_status"] == "expired"

        resp = client.post(
            "/v1/memories/supersede",
            headers=headers,
            json={
                "previous_category": "documents",
                "previous_id": "doc-ephemeral-042",
                "category": "agent",
                "content": "Promoted sprint triage notes.",
                "kind": "fact",
                "retention": "normal",
                "reason": "Promote expired triage notes",
                "source_agent": "dashboard",
                "inherit_project_scope": True,
            },
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["memory"]["category"] == "agent"
        assert body["memory"]["id"] == "mem-promoted-001"
        assert body["previous"]["category"] == "documents"
        assert body["previous"]["id"] == "doc-ephemeral-042"
        assert body["previous"]["status"] == "archived"

        assert len(supersede_payloads) == 1
        sent = supersede_payloads[0]
        assert sent["previous_metadata"]["lifecycle_status"] == "archived"
        assert sent["previous_metadata"]["archive_reason"] == "Promote expired triage notes"
        assert sent["metadata"]["lifecycle_status"] == "active"
        assert sent["metadata"]["retention"] == "normal"
        assert "supersedes_id" not in sent["metadata"]
        assert sent["inherit_project_scope"] is True

        archived_prev = client.get("/v1/memories/documents/doc-ephemeral-042", headers=headers).json()
        assert archived_prev["lifecycle_status"] == "superseded"
        assert archived_prev["metadata"]["lifecycle_status"] == "archived"
        assert archived_prev["metadata"]["superseded_by_id"] == "mem-promoted-001"

        replacement = client.get("/v1/memories/agent/mem-promoted-001", headers=headers).json()
        assert replacement["lifecycle_status"] == "active"
        assert replacement["metadata"]["retention"] == "normal"
        assert replacement["metadata"]["project"] == "memory-hub"


def test_mcp_memory_supersede_supports_retention_importance_and_confidence(monkeypatch):
    from pydantic import ValidationError

    module = app(monkeypatch)
    headers = {"Authorization": "Bearer gateway-test"}
    supersede_payloads: list[dict] = []

    class CaptureSupersedeBackend(FakeBackend):
        async def post(self, path: str, payload: dict) -> dict:
            if path == "/supersede":
                supersede_payloads.append(payload)
            return await super().post(path, payload)

    module.service.backend = CaptureSupersedeBackend()

    # Explicit retention, importance, and confidence are forwarded to backend /supersede.
    asyncio.run(
        module.memory_supersede(
            previous_category="agent",
            previous_id="42",
            content="promoted durable fact",
            retention="durable",
            importance=0.95,
            confidence=0.9,
        )
    )
    assert len(supersede_payloads) == 1
    meta = supersede_payloads[0]["metadata"]
    assert meta["retention"] == "durable"
    assert meta["importance"] == 0.95
    assert meta["confidence"] == 0.9

    # Boundary zero values are preserved rather than replaced by defaults.
    asyncio.run(
        module.memory_supersede(
            previous_category="agent",
            previous_id="43",
            content="zero-scored ephemeral note",
            retention="ephemeral",
            importance=0.0,
            confidence=0.0,
        )
    )
    assert len(supersede_payloads) == 2
    zero_meta = supersede_payloads[1]["metadata"]
    assert zero_meta["retention"] == "ephemeral"
    assert zero_meta["importance"] == 0.0
    assert zero_meta["confidence"] == 0.0

    # Omitting the optional parameters preserves MemoryStore defaults.
    asyncio.run(
        module.memory_supersede(
            previous_category="agent",
            previous_id="44",
            content="default-scored replacement",
        )
    )
    assert len(supersede_payloads) == 3
    default_meta = supersede_payloads[2]["metadata"]
    assert default_meta["retention"] == "normal"
    assert default_meta["importance"] == 0.5
    assert default_meta["confidence"] == 0.8

    # Invalid scores and retention tiers fail Pydantic validation before calling backend.
    for bad_kwargs in (
        {"importance": 1.5},
        {"importance": -0.1},
        {"confidence": 1.2},
        {"confidence": -0.5},
        {"retention": "permanent"},
        {"metadata": {"retention": "durable"}},
    ):
        with pytest.raises(ValidationError):
            asyncio.run(
                module.memory_supersede(
                    previous_category="agent",
                    previous_id="45",
                    content="invalid replacement",
                    **bad_kwargs,
                )
            )
    assert len(supersede_payloads) == 3

    # REST /v1/memories/supersede returns HTTP 422 for out-of-range scores and invalid retention.
    with TestClient(module.app) as client:
        for bad_field in (
            {"importance": 1.5},
            {"confidence": -0.1},
            {"retention": "permanent"},
        ):
            resp = client.post(
                "/v1/memories/supersede",
                headers=headers,
                json={
                    "previous_category": "agent",
                    "previous_id": "45",
                    "content": "invalid replacement",
                    **bad_field,
                },
            )
            assert resp.status_code == 422
    assert len(supersede_payloads) == 3


def test_recall_recency_decay_validation(monkeypatch):
    module = app(monkeypatch)
    headers = {"Authorization": "Bearer gateway-test"}
    backend = FakeBackend()
    module.service.backend = backend

    with TestClient(module.app) as client:
        for bad in (0, 0.0, -7.0, True, False, "7.0", "", "   ", 10**400):
            resp = client.post(
                "/v1/recall",
                headers=headers,
                json={"query": "q", "categories": ["agent"], "recency_decay": bad},
            )
            assert resp.status_code == 422, f"expected 422 for recency_decay={bad!r}"

        for raw_token in ("NaN", "Infinity", "-Infinity"):
            resp = client.post(
                "/v1/recall",
                headers={**headers, "Content-Type": "application/json"},
                content=f'{{"query": "q", "categories": ["agent"], "recency_decay": {raw_token}}}',
            )
            assert resp.status_code == 422, f"expected 422 for raw recency_decay={raw_token}"

        assert backend.calls == []

        null_resp = client.post(
            "/v1/recall",
            headers=headers,
            json={"query": "q", "categories": ["agent"], "recency_decay": None},
        )
        assert null_resp.status_code == 200
        assert backend.calls[-1][1]["recency_decay"] is None

        valid_resp = client.post(
            "/v1/recall",
            headers=headers,
            json={"query": "q", "categories": ["agent"], "recency_decay": 7.0},
        )
        assert valid_resp.status_code == 200
        assert backend.calls[-1][1]["recency_decay"] == 7.0


def test_transition_actors_preserved_across_patches_and_legacy_fallbacks(monkeypatch):
    module = app(monkeypatch)
    headers = {"Authorization": "Bearer gateway-test"}

    store: dict[tuple[str, str], dict] = {
        ("agent", "m_restore"): {
            "id": "m_restore",
            "document": "Keep OAuth rotation enabled.",
            "metadata": {
                "lifecycle_status": "archived",
                "created_by": "codex",
                "archived_by": "charlie",
                "archive_reason": "Temporarily archived",
                "modified_by": "charlie",
            },
        },
        ("agent", "m_archive"): {
            "id": "m_archive",
            "document": "Old proxy config.",
            "metadata": {
                "lifecycle_status": "active",
                "created_by": "codex",
            },
        },
        ("agent", "m_forget"): {
            "id": "m_forget",
            "document": "Staging token note.",
            "metadata": {
                "lifecycle_status": "active",
                "created_by": "codex",
            },
        },
        ("agent", "m_supersede_old"): {
            "id": "m_supersede_old",
            "document": "Previous TLS policy.",
            "metadata": {
                "lifecycle_status": "active",
                "created_by": "codex",
            },
        },
        ("agent", "m_active_patched"): {
            "id": "m_active_patched",
            "document": "Active memory patched without restore.",
            "metadata": {
                "lifecycle_status": "active",
                "created_by": "codex",
            },
        },
        ("agent", "m_legacy_restored"): {
            "id": "m_legacy_restored",
            "document": "Legacy restored memory.",
            "metadata": {
                "lifecycle_status": "active",
                "created_by": "codex",
                "modified_by": "dashboard",
                "restore_reason": "Needed again",
            },
        },
        ("agent", "m_legacy_archived"): {
            "id": "m_legacy_archived",
            "document": "Legacy archived memory.",
            "metadata": {
                "lifecycle_status": "archived",
                "created_by": "codex",
                "modified_by": "operator",
                "archive_reason": "Closed before transition actors",
            },
        },
    }

    class StatefulBackend(FakeBackend):
        async def get(self, path: str, params: dict | None = None) -> dict:
            parts = path.strip("/").split("/")
            if len(parts) == 3 and parts[0] == "memories":
                rec = store.get((parts[1], parts[2]))
                if rec is None:
                    raise HTTPException(404, "Memory not found")
                return {"memory": rec}
            return await super().get(path, params)

        async def post(self, path: str, payload: dict) -> dict:
            self.calls.append((path, payload))
            if path == "/update":
                key = (payload["category"], str(payload["id"]))
                rec = store[key]
                rec["metadata"] = {**rec["metadata"], **payload.get("metadata", {})}
                if "content" in payload:
                    rec["document"] = payload["content"]
                return {"success": True, "embedding_queued": False}
            if path == "/supersede":
                prev_key = (payload["previous_category"], str(payload["previous_id"]))
                prev = store[prev_key]
                prev["metadata"] = {
                    **prev["metadata"],
                    **payload["previous_metadata"],
                    "superseded_by_category": payload["category"],
                    "superseded_by_id": "m_supersede_new",
                }
                new_rec = {
                    "id": "m_supersede_new",
                    "document": payload["content"],
                    "metadata": {
                        **payload["metadata"],
                        "supersedes_category": payload["previous_category"],
                        "supersedes_id": payload["previous_id"],
                    },
                }
                store[(payload["category"], "m_supersede_new")] = new_rec
                return {
                    "success": True,
                    "memory": {"category": payload["category"], **new_rec},
                    "previous": {
                        "id": payload["previous_id"],
                        "category": payload["previous_category"],
                        "status": "archived",
                        "success": True,
                    },
                }
            return await super().post(path, payload)

    module.service.backend = StatefulBackend()

    with TestClient(module.app) as client:
        # Patch rejects transition actor keys with HTTP 422
        for protected_key in ("archived_by", "forgotten_by", "restored_by"):
            rejected = client.patch(
                "/v1/memories/agent/m_active_patched",
                headers=headers,
                json={"metadata": {protected_key: "spoofed"}, "source_agent": "mallory"},
            )
            assert rejected.status_code == 422

        # 1. Restore-then-patch: alice restores, bob patches
        assert (
            client.post(
                "/v1/memories/agent/m_restore/restore",
                headers=headers,
                json={"reason": "Still needed", "source_agent": "alice"},
            ).status_code
            == 200
        )
        assert store[("agent", "m_restore")]["metadata"]["restored_by"] == "alice"
        assert store[("agent", "m_restore")]["metadata"]["modified_by"] == "alice"

        assert (
            client.patch(
                "/v1/memories/agent/m_restore",
                headers=headers,
                json={"metadata": {"tag": "reviewed"}, "source_agent": "bob"},
            ).status_code
            == 200
        )
        assert store[("agent", "m_restore")]["metadata"]["restored_by"] == "alice"
        assert store[("agent", "m_restore")]["metadata"]["modified_by"] == "bob"

        restore_tokens = module.provenance_tokens("agent", store[("agent", "m_restore")]["metadata"])
        assert "restored by alice: Still needed" in restore_tokens
        restore_hist = client.get("/v1/memories/agent/m_restore/history", headers=headers).json()["items"][0]
        assert restore_hist["modified_by"] == "bob"
        assert restore_hist["lifecycle_actor"] == "alice"
        assert restore_hist["lifecycle_reason"] == "Still needed"
        assert "restored by alice: Still needed" in restore_hist["provenance"]

        # 2. Archive-then-patch: alice archives, bob patches
        assert (
            client.post(
                "/v1/memories/agent/m_archive/archive",
                headers=headers,
                json={"reason": "Replaced by v2", "source_agent": "alice"},
            ).status_code
            == 200
        )
        assert (
            client.patch(
                "/v1/memories/agent/m_archive",
                headers=headers,
                json={"metadata": {"tag": "indexed"}, "source_agent": "bob"},
            ).status_code
            == 200
        )
        assert store[("agent", "m_archive")]["metadata"]["archived_by"] == "alice"
        assert store[("agent", "m_archive")]["metadata"]["modified_by"] == "bob"
        archive_tokens = module.provenance_tokens("agent", store[("agent", "m_archive")]["metadata"])
        assert "archived by alice: Replaced by v2" in archive_tokens
        archive_hist = client.get("/v1/memories/agent/m_archive/history", headers=headers).json()["items"][0]
        assert archive_hist["modified_by"] == "bob"
        assert archive_hist["lifecycle_actor"] == "alice"
        assert archive_hist["lifecycle_reason"] == "Replaced by v2"

        # 3. Forget-then-patch: alice forgets, bob patches
        assert (
            client.post(
                "/v1/memories/agent/m_forget/forget",
                headers=headers,
                json={"reason": "Leaked token", "source_agent": "alice"},
            ).status_code
            == 200
        )
        assert (
            client.patch(
                "/v1/memories/agent/m_forget",
                headers=headers,
                json={"metadata": {"tag": "audited"}, "source_agent": "bob"},
            ).status_code
            == 200
        )
        assert store[("agent", "m_forget")]["metadata"]["forgotten_by"] == "alice"
        assert store[("agent", "m_forget")]["metadata"]["modified_by"] == "bob"
        forget_tokens = module.provenance_tokens("agent", store[("agent", "m_forget")]["metadata"])
        assert "forgotten by alice: Leaked token" in forget_tokens
        forget_hist = client.get("/v1/memories/agent/m_forget/history", headers=headers).json()["items"][0]
        assert forget_hist["modified_by"] == "bob"
        assert forget_hist["lifecycle_actor"] == "alice"
        assert forget_hist["lifecycle_reason"] == "Leaked token"

        # 4. Supersede-then-patch: alice supersedes, bob patches the archived previous memory
        assert (
            client.post(
                "/v1/memories/supersede",
                headers=headers,
                json={
                    "previous_category": "agent",
                    "previous_id": "m_supersede_old",
                    "category": "agent",
                    "content": "Updated TLS policy.",
                    "reason": "Updated policy",
                    "source_agent": "alice",
                },
            ).status_code
            == 200
        )
        assert store[("agent", "m_supersede_old")]["metadata"]["archived_by"] == "alice"
        assert (
            client.patch(
                "/v1/memories/agent/m_supersede_old",
                headers=headers,
                json={"metadata": {"tag": "cataloged"}, "source_agent": "bob"},
            ).status_code
            == 200
        )
        sup_tokens = module.provenance_tokens("agent", store[("agent", "m_supersede_old")]["metadata"])
        assert "superseded by alice: Updated policy" in sup_tokens
        sup_hist = client.get("/v1/memories/agent/m_supersede_old/history", headers=headers).json()["items"][0]
        assert sup_hist["modified_by"] == "bob"
        assert sup_hist["lifecycle_actor"] == "alice"
        assert sup_hist["lifecycle_reason"] == "Updated policy"

        # 5. Active patched memory without restore omits lifecycle_actor and restore badge
        assert (
            client.patch(
                "/v1/memories/agent/m_active_patched",
                headers=headers,
                json={"metadata": {"tag": "edited"}, "source_agent": "bob"},
            ).status_code
            == 200
        )
        patched_hist = client.get("/v1/memories/agent/m_active_patched/history", headers=headers).json()["items"][0]
        assert patched_hist["modified_by"] == "bob"
        assert "lifecycle_actor" not in patched_hist
        assert "lifecycle_reason" not in patched_hist

        # 6. Legacy records without transition actor fields fall back cleanly to modified_by
        legacy_restored_hist = client.get("/v1/memories/agent/m_legacy_restored/history", headers=headers).json()["items"][0]
        assert legacy_restored_hist["lifecycle_actor"] == "dashboard"
        assert legacy_restored_hist["lifecycle_reason"] == "Needed again"
        assert "restored by dashboard: Needed again" in legacy_restored_hist["provenance"]

        legacy_archived_hist = client.get("/v1/memories/agent/m_legacy_archived/history", headers=headers).json()["items"][0]
        assert legacy_archived_hist["lifecycle_actor"] == "operator"
        assert legacy_archived_hist["lifecycle_reason"] == "Closed before transition actors"
        assert "archived by operator: Closed before transition actors" in legacy_archived_hist["provenance"]








def test_derived_superseded_status_is_not_attributed_to_last_editor(monkeypatch):
    module = app(monkeypatch)
    metadata = {"modified_by": "patcher", "archive_reason": "Replaced"}
    assert module._resolve_lifecycle_actor("superseded", metadata) == ""
    assert module._resolve_lifecycle_actor("superseded", {**metadata, "archived_by": "op"}) == "op"


def test_derived_superseded_lifecycle_status_precedence_and_provenance(monkeypatch):
    monkeypatch.setenv("EPHEMERAL_RECALL_DAYS", "7")
    module = app(monkeypatch)
    now = module.time.time()
    expired_ts = str(int(now - 30 * 86400))

    # is_superseded_memory edge cases
    assert module.is_superseded_memory({"metadata": {"superseded_by_id": "mem-2"}}) is True
    assert module.is_superseded_memory({"metadata": {"superseded_by_id": "  mem-2  "}}) is True
    assert module.is_superseded_memory({"metadata": {"superseded_by_id": 42}}) is True
    assert module.is_superseded_memory({"metadata": {"superseded_by_id": ""}}) is False
    assert module.is_superseded_memory({"metadata": {"superseded_by_id": "   "}}) is False
    assert module.is_superseded_memory({"metadata": {"superseded_by_id": None}}) is False
    assert module.is_superseded_memory({"metadata": {"superseded_by_id": True}}) is False
    assert module.is_superseded_memory({"metadata": {"superseded_by_id": False}}) is False
    assert module.is_superseded_memory({"metadata": {"superseded_by_id": float("nan")}}) is False
    assert module.is_superseded_memory({"metadata": None}) is False
    assert module.is_superseded_memory({}) is False

    superseded_active = {
        "id": "sup-active",
        "metadata": {
            "lifecycle_status": "active",
            "superseded_by_id": "mem-new",
            "modified_by": "operator",
            "restore_reason": "Earlier restore",
        },
    }
    superseded_missing = {
        "id": "sup-missing",
        "metadata": {
            "superseded_by_id": "mem-new",
            "modified_by": "operator",
            "archive_reason": "Replaced by mem-new",
            "restore_reason": "Earlier restore",
        },
    }
    superseded_blank = {
        "id": "sup-blank",
        "metadata": {
            "lifecycle_status": "   ",
            "superseded_by_id": "mem-new",
            "forget_reason": "Superseded stale fact",
            "restore_reason": "Earlier restore",
        },
    }
    superseded_expired_ephemeral = {
        "id": "sup-ephemeral",
        "metadata": {
            "lifecycle_status": "active",
            "retention": "ephemeral",
            "created_at": expired_ts,
            "superseded_by_id": "mem-new",
        },
    }
    superseded_archived = {
        "id": "sup-archived",
        "metadata": {
            "lifecycle_status": "archived",
            "superseded_by_id": "mem-new",
            "archived_by": "operator",
            "archive_reason": "Explicitly archived",
        },
    }
    superseded_literal = {
        "id": "sup-literal",
        "metadata": {
            "lifecycle_status": "  SUPERSEDED ",
        },
    }
    manually_archived = {
        "id": "manual-archived",
        "metadata": {
            "lifecycle_status": "archived",
            "modified_by": "operator",
            "archive_reason": "Explicitly archived",
        },
    }
    archived_with_blank_link = {
        "id": "archived-blank-link",
        "metadata": {"lifecycle_status": "archived", "superseded_by_id": "   "},
    }
    archived_with_bool_link = {
        "id": "archived-bool-link",
        "metadata": {"lifecycle_status": "archived", "superseded_by_id": True},
    }
    superseded_forgotten = {
        "id": "sup-forgotten",
        "metadata": {
            "lifecycle_status": "forgotten",
            "superseded_by_id": "mem-new",
            "modified_by": "operator",
            "forget_reason": "Explicitly forgotten",
        },
    }
    active_with_blank_link = {
        "id": "active-blank-link",
        "metadata": {"lifecycle_status": "active", "superseded_by_id": "   "},
    }
    active_with_bool_link = {
        "id": "active-bool-link",
        "metadata": {"lifecycle_status": "active", "superseded_by_id": True},
    }

    assert module.lifecycle_status_for(superseded_active, now=now) == "superseded"
    assert module.is_inactive_memory(superseded_active, now=now) is True
    assert module.lifecycle_status_for(superseded_missing, now=now) == "superseded"
    assert module.is_inactive_memory(superseded_missing, now=now) is True
    assert module.lifecycle_status_for(superseded_blank, now=now) == "superseded"
    assert module.is_inactive_memory(superseded_blank, now=now) is True
    # Supersession takes precedence over ephemeral expiration and stored archived status
    assert module.lifecycle_status_for(superseded_expired_ephemeral, now=now) == "superseded"
    assert module.is_inactive_memory(superseded_expired_ephemeral, now=now) is True
    assert module.lifecycle_status_for(superseded_archived, now=now) == "superseded"
    assert module.is_inactive_memory(superseded_archived, now=now) is True
    assert module.lifecycle_status_for(superseded_literal, now=now) == "superseded"
    assert module.is_inactive_memory(superseded_literal, now=now) is True
    # Manually archived rows without valid superseded_by_id stay archived; forgotten takes highest precedence
    assert module.lifecycle_status_for(manually_archived, now=now) == "archived"
    assert module.lifecycle_status_for(archived_with_blank_link, now=now) == "archived"
    assert module.lifecycle_status_for(archived_with_bool_link, now=now) == "archived"
    assert module.lifecycle_status_for(superseded_forgotten, now=now) == "forgotten"
    # Blank or boolean superseded_by_id does not trigger superseded
    assert module.lifecycle_status_for(active_with_blank_link, now=now) == "active"
    assert module.is_inactive_memory(active_with_blank_link, now=now) is False
    assert module.lifecycle_status_for(active_with_bool_link, now=now) == "active"
    assert module.is_inactive_memory(active_with_bool_link, now=now) is False

    # Stored metadata is never mutated
    assert superseded_active["metadata"]["lifecycle_status"] == "active"
    assert "lifecycle_status" not in superseded_missing["metadata"]
    assert superseded_expired_ephemeral["metadata"]["lifecycle_status"] == "active"
    assert superseded_archived["metadata"]["lifecycle_status"] == "archived"

    # _resolve_lifecycle_reason and provenance_tokens ignore restore_reason for derived superseded
    assert module._resolve_lifecycle_reason("superseded", superseded_active["metadata"]) == ""
    assert module._resolve_lifecycle_reason("superseded", superseded_missing["metadata"]) == "Replaced by mem-new"
    assert module._resolve_lifecycle_reason("superseded", superseded_blank["metadata"]) == "Superseded stale fact"

    active_sup_tokens = module.provenance_tokens("agent", superseded_active["metadata"])
    assert "superseded by: #mem-ne" in active_sup_tokens
    assert not any(t.startswith("superseded by operator") for t in active_sup_tokens)
    assert not any("restored" in t.lower() for t in active_sup_tokens)

    missing_sup_tokens = module.provenance_tokens("agent", superseded_missing["metadata"])
    assert "superseded: Replaced by mem-new" in missing_sup_tokens
    assert not any("restored" in t.lower() for t in missing_sup_tokens)

    blank_sup_tokens = module.provenance_tokens("agent", superseded_blank["metadata"])
    assert "superseded: Superseded stale fact" in blank_sup_tokens
    assert not any("restored" in t.lower() for t in blank_sup_tokens)

    superseded_archived_tokens = module.provenance_tokens("agent", superseded_archived["metadata"])
    assert "superseded by operator: Explicitly archived" in superseded_archived_tokens
    archived_tokens = module.provenance_tokens("agent", manually_archived["metadata"])
    assert "archived by operator: Explicitly archived" in archived_tokens
    forgotten_tokens = module.provenance_tokens("agent", superseded_forgotten["metadata"])
    assert "forgotten by operator: Explicitly forgotten" in forgotten_tokens


def test_derived_superseded_status_across_gateway_endpoints(monkeypatch):
    monkeypatch.setenv("MEMORY_DASHBOARD_ORIGIN", "https://reader.example")
    module = app(monkeypatch)

    records = {
        ("agent", "sup-current"): {
            "id": "sup-current",
            "document": "Current authoritative fact",
            "metadata": {
                "lifecycle_status": "active",
                "project": "alpha",
                "supersedes_id": "sup-active-stored",
            },
        },
        ("agent", "sup-active-stored"): {
            "id": "sup-active-stored",
            "document": "Legacy superseded fact with active stored status",
            "metadata": {
                "lifecycle_status": "active",
                "project": "alpha",
                "superseded_by_id": "sup-current",
                "modified_by": "operator",
                "restore_reason": "Stale restore reason",
            },
        },
        ("agent", "sup-missing-stored"): {
            "id": "sup-missing-stored",
            "document": "Legacy superseded fact with missing stored status",
            "metadata": {
                "project": "alpha",
                "superseded_by_id": "sup-current",
                "modified_by": "operator",
                "archive_reason": "Replaced by sup-current",
                "restore_reason": "Stale restore reason",
            },
        },
        ("agent", "sup-archived"): {
            "id": "sup-archived",
            "document": "Archived superseded fact",
            "metadata": {
                "lifecycle_status": "archived",
                "project": "alpha",
                "superseded_by_id": "sup-current",
                "archive_reason": "Archived on supersede",
            },
        },
        ("agent", "manual-archived"): {
            "id": "manual-archived",
            "document": "Manually archived fact",
            "metadata": {
                "lifecycle_status": "archived",
                "project": "alpha",
                "archive_reason": "Manually archived",
            },
        },
        ("agent", "sup-forgotten"): {
            "id": "sup-forgotten",
            "document": "Forgotten superseded fact",
            "metadata": {
                "lifecycle_status": "forgotten",
                "project": "alpha",
                "superseded_by_id": "sup-current",
                "forget_reason": "Forgotten on supersede",
            },
        },
    }

    class SupersededBackend(FakeBackend):
        async def get(self, path: str, params: dict | None = None) -> dict:
            parts = path.strip("/").split("/")
            if len(parts) == 3 and parts[0] == "memories":
                rec = records.get((parts[1], parts[2]))
                if rec is None:
                    raise HTTPException(404, "Memory not found")
                return {"memory": rec}
            if len(parts) == 2 and parts[0] == "memories":
                cat = parts[1]
                return {"memories": [rec for (c, _), rec in records.items() if c == cat]}
            return await super().get(path, params)

        async def post(self, path: str, payload: dict) -> dict:
            if path == "/search":
                cat = payload["category"]
                return {
                    "results": [
                        {**rec, "category": cat, "score": 0.9}
                        for (c, _), rec in records.items()
                        if c == cat
                    ]
                }
            return await super().post(path, payload)

    module.service.backend = SupersededBackend()
    headers = {"Authorization": "Bearer gateway-test"}

    # memory_read and memory_open return 404 by default for superseded rows and lifecycle_status: "superseded" when include_inactive=True
    for sup_id in ("sup-active-stored", "sup-missing-stored"):
        with pytest.raises(HTTPException) as read_exc:
            asyncio.run(module.memory_read("agent", sup_id))
        assert read_exc.value.status_code == 404

        with pytest.raises(HTTPException) as open_exc:
            asyncio.run(module.memory_open("agent", sup_id))
        assert open_exc.value.status_code == 404

        read_audit = asyncio.run(module.memory_read("agent", sup_id, include_inactive=True))
        assert read_audit["lifecycle_status"] == "superseded"
        assert read_audit["superseded_by"] == {"category": "agent", "id": "sup-current"}
        assert "restored" not in read_audit.get("provenance", "").lower()

        open_audit = asyncio.run(module.memory_open("agent", sup_id, include_inactive=True))
        assert open_audit["lifecycle_status"] == "superseded"
        assert open_audit["url"] == f"https://reader.example/memories/agent/{sup_id}"

    with TestClient(module.app) as client:
        # get_memory returns derived top-level lifecycle_status without mutating stored metadata
        fetched_active = client.get("/v1/memories/agent/sup-active-stored", headers=headers).json()
        assert fetched_active["lifecycle_status"] == "superseded"
        assert fetched_active["metadata"]["lifecycle_status"] == "active"

        fetched_missing = client.get("/v1/memories/agent/sup-missing-stored", headers=headers).json()
        assert fetched_missing["lifecycle_status"] == "superseded"
        assert "lifecycle_status" not in fetched_missing["metadata"]

        # recall excludes superseded rows when include_inactive=false
        recalled_active = client.post(
            "/v1/recall",
            headers=headers,
            json={"query": "fact", "categories": ["agent"], "include_inactive": False, "compact": False},
        ).json()
        assert [m["id"] for m in recalled_active["results"]] == ["sup-current"]

        # recall with include_inactive=true reports derived "superseded" and preserves archived/forgotten
        recalled_all = client.post(
            "/v1/recall",
            headers=headers,
            json={"query": "fact", "categories": ["agent"], "limit": 10, "include_inactive": True, "compact": False},
        ).json()
        recall_statuses = {m["id"]: m["lifecycle_status"] for m in recalled_all["results"]}
        assert recall_statuses == {
            "sup-current": "active",
            "sup-active-stored": "superseded",
            "sup-missing-stored": "superseded",
            "sup-archived": "superseded",
            "manual-archived": "archived",
            "sup-forgotten": "forgotten",
        }

        # list_memories excludes superseded rows by default and reports derived status with include_inactive=true
        listed_active = client.get("/v1/memories/agent?limit=10", headers=headers).json()
        assert [m["id"] for m in listed_active["memories"]] == ["sup-current"]

        listed_all = client.get("/v1/memories/agent?limit=10&include_inactive=true", headers=headers).json()
        listed_statuses = {m["id"]: m["lifecycle_status"] for m in listed_all["memories"]}
        assert listed_statuses == {
            "sup-current": "active",
            "sup-active-stored": "superseded",
            "sup-missing-stored": "superseded",
            "sup-archived": "superseded",
            "manual-archived": "archived",
            "sup-forgotten": "forgotten",
        }

        # recent excludes superseded rows
        recent = client.get("/v1/recent?project=alpha&limit=10", headers=headers).json()
        assert [m["id"] for m in recent["results"]] == ["sup-current"]

        # overview reports derived lifecycle_status and counts "superseded"
        overview = client.get("/v1/overview?sample_limit=10", headers=headers).json()
        assert overview["loaded_statuses"]["active"] == 1
        assert overview["loaded_statuses"]["superseded"] == 3
        assert overview["loaded_statuses"]["archived"] == 1
        assert overview["loaded_statuses"]["forgotten"] == 1
        overview_agent = {m["id"]: m["lifecycle_status"] for m in overview["categories"]["agent"]["memories"]}
        assert overview_agent["sup-active-stored"] == "superseded"
        assert overview_agent["sup-missing-stored"] == "superseded"

        # history reports derived "superseded" without emitting restore_reason
        history_active = client.get("/v1/memories/agent/sup-active-stored/history", headers=headers).json()
        assert history_active["items"][0]["id"] == "sup-active-stored"
        assert history_active["items"][0]["lifecycle_status"] == "superseded"
        assert "lifecycle_reason" not in history_active["items"][0]
        assert "restored" not in history_active["items"][0]["provenance"].lower()
        assert history_active["head"] == {
            "category": "agent",
            "id": "sup-current",
            "lifecycle_status": "active",
        }

        history_missing = client.get("/v1/memories/agent/sup-missing-stored/history", headers=headers).json()
        assert history_missing["items"][0]["id"] == "sup-missing-stored"
        assert history_missing["items"][0]["lifecycle_status"] == "superseded"
        assert history_missing["items"][0]["lifecycle_reason"] == "Replaced by sup-current"
        assert "restored" not in history_missing["items"][0]["provenance"].lower()


def test_purge_memory_propagates_404_via_backend_client(monkeypatch):
    import json

    module = app(monkeypatch)
    seen_requests: list[tuple[str, dict]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8")) if request.content else {}
        seen_requests.append((request.url.path, body))
        if request.url.path == "/delete" and body.get("id") == "999":
            return httpx.Response(404, json={"detail": "Memory not found"})
        if request.url.path == "/delete" and body.get("id") == "42":
            return httpx.Response(200, json={"success": True})
        return httpx.Response(500, json={"detail": "Unexpected request"})

    module.backend.client = httpx.AsyncClient(
        base_url="http://backend.test",
        transport=httpx.MockTransport(handler),
    )

    admin_headers = {"Authorization": "Bearer admin-test"}
    with TestClient(module.app) as client:
        missing = client.delete("/v1/memories/agent/999", headers=admin_headers)
        assert missing.status_code == 404
        assert missing.json()["detail"] == "Memory not found"

        purged = client.delete("/v1/memories/agent/42", headers=admin_headers)
        assert purged.status_code == 200
        assert purged.json() == {
            "success": True,
            "category": "agent",
            "id": "42",
            "status": "purged",
        }

    assert seen_requests == [
        ("/delete", {"category": "agent", "id": "999"}),
        ("/delete", {"category": "agent", "id": "42"}),
    ]


def test_compact_hit_lifecycle_status_for_active_and_inactive_states(monkeypatch):
    monkeypatch.setenv("EPHEMERAL_RECALL_DAYS", "7")
    module = app(monkeypatch)
    expired_ts = str(int(module.time.time() - 30 * 86400))

    # Active hits (implicit, explicit, or uppercase) omit lifecycle_status
    for idx, meta in enumerate(
        [
            {},
            {"lifecycle_status": "active"},
            {"lifecycle_status": "  ACTIVE  "},
        ],
        start=1,
    ):
        hit = module.compact_hit(
            {"category": "agent", "id": f"active-{idx}", "document": "Current fact", "metadata": meta}
        )
        assert "lifecycle_status" not in hit

    # Inactive hits emit their resolved lifecycle_status
    cases = [
        ("sup-1", {"lifecycle_status": "active", "superseded_by_id": "new-1"}, "superseded"),
        ("arch-1", {"lifecycle_status": "archived"}, "archived"),
        ("forg-1", {"lifecycle_status": "forgotten"}, "forgotten"),
        ("exp-1", {"lifecycle_status": "active", "retention": "ephemeral", "created_at": expired_ts}, "expired"),
    ]
    for mem_id, meta, expected_status in cases:
        hit = module.compact_hit(
            {"category": "agent", "id": mem_id, "document": f"Fact {mem_id}", "metadata": meta}
        )
        assert hit["lifecycle_status"] == expected_status
        assert expected_status in hit["provenance"]


def test_provenance_tokens_bare_status_and_format_provenance_clipping_preserves_inactive_status(monkeypatch):
    monkeypatch.setenv("EPHEMERAL_RECALL_DAYS", "7")
    module = app(monkeypatch)
    expired_ts = str(int(module.time.time() - 30 * 86400))

    # Bare non-active status tokens are emitted even when actor and reason are absent
    assert "superseded" in module.provenance_tokens("agent", {"superseded_by_id": "new-1"})
    assert "archived" in module.provenance_tokens("agent", {"lifecycle_status": "archived"})
    assert "forgotten" in module.provenance_tokens("agent", {"lifecycle_status": "forgotten"})
    assert "expired" in module.provenance_tokens(
        "agent", {"lifecycle_status": "active", "retention": "ephemeral", "created_at": expired_ts}
    )
    assert "quarantined" in module.provenance_tokens("agent", {"lifecycle_status": "quarantined"})

    # format_provenance preserves non-active lifecycle status even when metadata exceeds PROVENANCE_MAX_LEN (140)
    long_base = {
        "memory_kind": "decision",
        "repo": "organization-name/very-long-repository-name-here",
        "path": "services/authentication/internal/handlers/session_validation_middleware.py",
        "file_path": "/mnt/user/documents/projects/2026/infrastructure/reverse-proxy/migration-guide.pdf",
        "sender": "Very Long Automated Notification Service <notifications@example.org>",
        "source": "custom-plugin-source",
        "created_by": "agent-user",
    }
    for meta_extra, expected_token in [
        ({"superseded_by_id": "next-99"}, "superseded"),
        ({"lifecycle_status": "archived"}, "archived"),
        ({"lifecycle_status": "forgotten"}, "forgotten"),
        ({"lifecycle_status": "active", "retention": "ephemeral", "created_at": expired_ts}, "expired"),
        (
            {
                "lifecycle_status": "archived",
                "modified_by": "dashboard",
                "archive_reason": "Replaced after migration to new cluster",
            },
            "archived by dashboard: Replaced after migration to new cluster",
        ),
    ]:
        prov = module.format_provenance("agent", {**long_base, **meta_extra})
        assert len(prov) <= module.PROVENANCE_MAX_LEN
        assert prov.endswith(f" · {expected_token}")

    # A long lifecycle reason is clipped before it can push out the repository and project
    prov = module.format_provenance(
        "agent",
        {
            "memory_kind": "procedure",
            "repo": "sgerner/memory-hub",
            "project": "deploy-notes",
            "lifecycle_status": "archived",
            "archived_by": "dashboard-operator-account",
            "archive_reason": "Replaced by the consolidated deployment runbook after the migration",
        },
    )
    assert len(prov) <= module.PROVENANCE_MAX_LEN
    assert prov.startswith("procedure · repo: sgerner/memory-hub · project: deploy-notes")
    assert " · archived by dashboard-operator-account: " in prov


def test_compact_recall_dedup_keeps_distinguishable_active_and_inactive_hits(monkeypatch):
    module = app(monkeypatch)
    headers = {"Authorization": "Bearer gateway-test"}

    shared_text = "Use PostgreSQL 16 with pgvector for semantic indexing."
    rows = [
        {
            "id": "mem-active",
            "document": shared_text,
            "score": 0.95,
            "metadata": {"project": "alpha", "lifecycle_status": "active"},
        },
        {
            "id": "mem-superseded",
            "document": shared_text,
            "score": 0.92,
            "metadata": {"project": "alpha", "lifecycle_status": "active", "superseded_by_id": "mem-active"},
        },
        {
            "id": "mem-archived",
            "document": shared_text,
            "score": 0.90,
            "metadata": {"project": "alpha", "lifecycle_status": "archived"},
        },
    ]

    class DedupRecallBackend(FakeBackend):
        async def post(self, path: str, payload: dict) -> dict:
            if path == "/search":
                return {"results": [{**r, "category": payload["category"]} for r in rows]}
            return await super().post(path, payload)

    module.service.backend = DedupRecallBackend()

    with TestClient(module.app) as client:
        resp = client.post(
            "/v1/recall",
            headers=headers,
            json={
                "query": "pgvector",
                "categories": ["agent"],
                "project": "alpha",
                "compact": True,
                "include_inactive": True,
                "limit": 10,
            },
        )
        assert resp.status_code == 200
        results = resp.json()["results"]
        by_id = {hit["id"]: hit for hit in results}
        assert set(by_id) == {"mem-active", "mem-superseded", "mem-archived"}
        assert "lifecycle_status" not in by_id["mem-active"]
        assert by_id["mem-superseded"]["lifecycle_status"] == "superseded"
        assert by_id["mem-archived"]["lifecycle_status"] == "archived"


def test_list_memories_lifecycle_status_and_project_filters(monkeypatch):
    monkeypatch.setenv("EPHEMERAL_RECALL_DAYS", "7")
    module = app(monkeypatch)
    now = module.time.time()
    expired_ts = str(int(now - 30 * 86400))
    fresh_ts = str(int(now - 2 * 86400))

    recorded_calls: list[tuple[str, dict[str, Any]]] = []
    # Simulate an older backend that ignores lifecycle_status and project so defensive post-filtering is exercised.
    legacy_rows = [
        {"id": 1, "document": "active demo", "metadata": {"project": "demo-app", "created_at": fresh_ts}},
        {"id": 2, "document": "archived demo", "metadata": {"project": "Demo App", "lifecycle_status": "archived"}},
        {"id": 3, "document": "archived other", "metadata": {"project": "other-repo", "lifecycle_status": "archived"}},
        {"id": 4, "document": "forgotten demo", "metadata": {"project": "demo-app", "lifecycle_status": "forgotten"}},
        {"id": 5, "document": "superseded demo", "metadata": {"project": "demo-app", "superseded_by_id": "1"}},
        {
            "id": 6,
            "document": "expired demo",
            "metadata": {"project": "demo-app", "retention": "ephemeral", "created_at": expired_ts},
        },
        {"id": 7, "document": "active other", "metadata": {"project": "other-repo", "created_at": fresh_ts}},
    ]

    async def get(path, params=None):
        recorded_calls.append((path, dict(params or {})))
        return {"memories": legacy_rows}

    monkeypatch.setattr(module.service.backend, "get", get, raising=False)
    headers = {"Authorization": "Bearer gateway-test"}

    with TestClient(module.app) as client:
        # Default behavior when both omitted: active only across all projects, no extra response keys
        default_resp = client.get("/v1/memories/agent?limit=10", headers=headers)
        assert default_resp.status_code == 200
        default_body = default_resp.json()
        assert [m["id"] for m in default_body["memories"]] == [1, 7]
        assert "lifecycle_status" not in default_body
        assert "project" not in default_body
        assert "lifecycle_status" not in recorded_calls[-1][1]
        assert "project" not in recorded_calls[-1][1]

        # Each of the 5 lifecycle statuses combined with project filter
        expected_by_status = {
            "active": [1],
            "archived": [2],
            "forgotten": [4],
            "superseded": [5],
            "expired": [6],
        }
        for status_name, expected_ids in expected_by_status.items():
            resp = client.get(
                f"/v1/memories/agent?limit=10&lifecycle_status={status_name.upper()}&project=demo-app",
                headers=headers,
            )
            assert resp.status_code == 200
            body = resp.json()
            assert [m["id"] for m in body["memories"]] == expected_ids
            assert all(m["lifecycle_status"] == status_name for m in body["memories"])
            assert body["lifecycle_status"] == status_name
            assert body["project"] == "demo-app"
            assert recorded_calls[-1][1]["lifecycle_status"] == status_name
            assert recorded_calls[-1][1]["project"] == "demo-app"

        # Validation errors return HTTP 422
        assert client.get("/v1/memories/agent?lifecycle_status=deleted", headers=headers).status_code == 422
        assert client.get("/v1/memories/agent?project=%20%20", headers=headers).status_code == 422
        assert client.get(f"/v1/memories/agent?project={'a' * 201}", headers=headers).status_code == 422

    # FastMCP memory_list forwards lifecycle_status and project and validates inputs
    mcp_res = asyncio.run(
        module.memory_list(category="agent", limit=15, offset=5, lifecycle_status="archived", project="demo-app")
    )
    assert [m["id"] for m in mcp_res["memories"]] == [2]
    assert mcp_res["lifecycle_status"] == "archived"
    assert mcp_res["project"] == "demo-app"
    assert recorded_calls[-1][1]["lifecycle_status"] == "archived"
    assert recorded_calls[-1][1]["project"] == "demo-app"

    with pytest.raises(HTTPException) as exc_status:
        asyncio.run(module.memory_list(category="agent", lifecycle_status="bogus"))
    assert exc_status.value.status_code == 422

    with pytest.raises(HTTPException) as exc_proj:
        asyncio.run(module.memory_list(category="agent", project="   "))
    assert exc_proj.value.status_code == 422


def test_restricted_gateway_queue_status_filters_categories_and_recomputes_totals(monkeypatch):
    monkeypatch.setenv("MEMORY_CATEGORIES", "agent,emails,obsidian")
    monkeypatch.setenv("MEMORY_GATEWAY_CATEGORIES", "agent")
    module = app(monkeypatch)
    headers = {"Authorization": "Bearer gateway-test"}

    backend_payload = {
        "success": True,
        "generated_at": "2026-12-27T00:00:00Z",
        "totals": {"embedding_pending": 11, "enrichment_pending": 6},
        "categories": {
            "agent": {"embedding_pending": 4, "enrichment_pending": 1},
            "emails": {"embedding_pending": 2, "enrichment_pending": 3},
            "obsidian": {"embedding_pending": 5, "enrichment_pending": 2},
        },
    }

    async def get(path, params=None):
        assert path == "/queue-status"
        return backend_payload

    monkeypatch.setattr(module.service.backend, "get", get, raising=False)

    with TestClient(module.app, headers=headers) as client:
        resp = client.get("/v1/queue-status")
        assert resp.status_code == 200
        body = resp.json()

    expected = {
        "success": True,
        "generated_at": "2026-12-27T00:00:00Z",
        "totals": {"embedding_pending": 4, "enrichment_pending": 1},
        "categories": {
            "agent": {"embedding_pending": 4, "enrichment_pending": 1},
        },
    }
    assert body == expected

    mcp_body = asyncio.run(module.memory_queue_status())
    assert mcp_body == expected

    # Ensure the backend's shared payload dict was not mutated in place
    assert set(backend_payload["categories"].keys()) == {"agent", "emails", "obsidian"}
    assert backend_payload["totals"] == {"embedding_pending": 11, "enrichment_pending": 6}


def test_unrestricted_gateway_queue_status_returns_all_categories_and_totals(monkeypatch):
    monkeypatch.setenv("MEMORY_CATEGORIES", "agent,emails,obsidian")
    monkeypatch.delenv("MEMORY_GATEWAY_CATEGORIES", raising=False)
    module = app(monkeypatch)
    headers = {"Authorization": "Bearer gateway-test"}

    backend_payload = {
        "success": True,
        "generated_at": "2026-12-27T00:00:00Z",
        "totals": {"embedding_pending": 11, "enrichment_pending": 6},
        "categories": {
            "agent": {"embedding_pending": 4, "enrichment_pending": 1},
            "emails": {"embedding_pending": 2, "enrichment_pending": 3},
            "obsidian": {"embedding_pending": 5, "enrichment_pending": 2},
        },
    }

    async def get(path, params=None):
        assert path == "/queue-status"
        return backend_payload

    monkeypatch.setattr(module.service.backend, "get", get, raising=False)

    with TestClient(module.app, headers=headers) as client:
        resp = client.get("/v1/queue-status")
        assert resp.status_code == 200
        assert resp.json() == backend_payload

    assert asyncio.run(module.memory_queue_status()) == backend_payload


def test_restricted_gateway_queue_status_reproduction_and_edge_cases(monkeypatch):
    monkeypatch.setenv("MEMORY_CATEGORIES", "agent,emails,restricted_marker")
    monkeypatch.setenv("MEMORY_GATEWAY_CATEGORIES", "agent")
    module = app(monkeypatch)
    headers = {"Authorization": "Bearer gateway-test"}

    current_payload: dict = {
        "success": True,
        "totals": {"embedding_pending": 7, "enrichment_pending": 3},
        "categories": {
            "agent": {"embedding_pending": 0, "enrichment_pending": 0},
            "emails": {"embedding_pending": 2, "enrichment_pending": 1},
            "restricted_marker": {"embedding_pending": 5, "enrichment_pending": 2},
        },
    }

    async def get(path, params=None):
        if path == "/queue-status":
            return current_payload
        raise AssertionError(f"Unexpected backend call: {path}")

    monkeypatch.setattr(module.service.backend, "get", get, raising=False)

    with TestClient(module.app, headers=headers) as client:
        # Restricted category is rejected with HTTP 422
        assert client.get("/v1/memories/restricted_marker").status_code == 422

        # Queue status exposes only agent with zeroed totals
        resp = client.get("/v1/queue-status")
        assert resp.status_code == 200
        assert resp.json() == {
            "success": True,
            "totals": {"embedding_pending": 0, "enrichment_pending": 0},
            "categories": {
                "agent": {"embedding_pending": 0, "enrichment_pending": 0},
            },
        }

        # Edge case: enabled category absent from backend categories map
        current_payload = {
            "success": True,
            "generated_at": "2026-12-27T00:00:00Z",
            "totals": {"embedding_pending": 7, "enrichment_pending": 3},
            "categories": {
                "emails": {"embedding_pending": 2, "enrichment_pending": 1},
                "restricted_marker": {"embedding_pending": 5, "enrichment_pending": 2},
            },
        }
        absent_resp = client.get("/v1/queue-status")
        assert absent_resp.status_code == 200
        assert absent_resp.json() == {
            "success": True,
            "generated_at": "2026-12-27T00:00:00Z",
            "totals": {"embedding_pending": 0, "enrichment_pending": 0},
            "categories": {},
        }

        # Edge case: missing or null categories field
        for malformed in (
            {"success": True, "totals": {"embedding_pending": 9, "enrichment_pending": 4}},
            {"success": True, "totals": {"embedding_pending": 9, "enrichment_pending": 4}, "categories": None},
        ):
            current_payload = malformed
            malformed_resp = client.get("/v1/queue-status")
            assert malformed_resp.status_code == 200
            assert malformed_resp.json() == {
                "success": True,
                "totals": {"embedding_pending": 0, "enrichment_pending": 0},
                "categories": {},
            }


def test_supersede_then_list_superseded_and_archived_filters(monkeypatch):
    module = app(monkeypatch)
    headers = {"Authorization": "Bearer gateway-test"}

    store: dict[tuple[str, str], dict[str, Any]] = {
        ("agent", "m-orig"): {
            "id": "m-orig",
            "document": "Original fact",
            "metadata": {"lifecycle_status": "active", "project": "memory-hub"},
        },
        ("agent", "m-manual-archived"): {
            "id": "m-manual-archived",
            "document": "Manually archived fact",
            "metadata": {"lifecycle_status": "archived", "project": "memory-hub"},
        },
        ("agent", "m-forgotten-superseded"): {
            "id": "m-forgotten-superseded",
            "document": "Forgotten superseded fact",
            "metadata": {
                "lifecycle_status": "forgotten",
                "superseded_by_id": "m-orig",
                "project": "memory-hub",
            },
        },
    }

    class SupersedeListBackend(FakeBackend):
        async def get(self, path: str, params: dict | None = None) -> dict:
            parts = path.strip("/").split("/")
            if len(parts) == 3 and parts[0] == "memories":
                rec = store.get((parts[1], parts[2]))
                if rec is None:
                    raise HTTPException(404, "Memory not found")
                return {"memory": rec}
            if len(parts) == 2 and parts[0] == "memories":
                cat = parts[1]
                return {"memories": [rec for (c, _), rec in store.items() if c == cat]}
            return await super().get(path, params)

        async def post(self, path: str, payload: dict) -> dict:
            if path == "/supersede":
                prev_key = (payload["previous_category"], str(payload["previous_id"]))
                prev = store[prev_key]
                new_id = "m-new"
                prev_meta = dict(prev["metadata"])
                prev_meta.update(payload.get("previous_metadata") or {})
                prev_meta["superseded_by_category"] = payload["category"]
                prev_meta["superseded_by_id"] = new_id
                prev["metadata"] = prev_meta
                new_meta = dict(payload.get("metadata") or {})
                new_meta["supersedes_category"] = payload["previous_category"]
                new_meta["supersedes_id"] = str(payload["previous_id"])
                store[(payload["category"], new_id)] = {
                    "id": new_id,
                    "document": payload["content"],
                    "metadata": new_meta,
                }
                return {
                    "success": True,
                    "memory": {"category": payload["category"], "id": new_id},
                    "previous": {
                        "category": payload["previous_category"],
                        "id": str(payload["previous_id"]),
                        "status": prev_meta.get("lifecycle_status", "archived"),
                    },
                }
            return await super().post(path, payload)

    module.service.backend = SupersedeListBackend()

    with TestClient(module.app) as client:
        sup_resp = client.post(
            "/v1/memories/supersede",
            headers=headers,
            json={
                "previous_category": "agent",
                "previous_id": "m-orig",
                "category": "agent",
                "content": "Updated fact",
                "reason": "Corrected value",
                "source_agent": "alice",
            },
        )
        assert sup_resp.status_code == 200
        sup_body = sup_resp.json()
        assert sup_body["previous"]["status"] == "archived"
        assert store[("agent", "m-orig")]["metadata"]["lifecycle_status"] == "archived"
        assert store[("agent", "m-orig")]["metadata"]["superseded_by_id"] == "m-new"

        # Listing superseded returns the replaced row with lifecycle_status="superseded"
        sup_list = client.get("/v1/memories/agent?lifecycle_status=superseded", headers=headers).json()
        assert [m["id"] for m in sup_list["memories"]] == ["m-orig"]
        assert sup_list["memories"][0]["lifecycle_status"] == "superseded"
        assert sup_list["memories"][0]["metadata"]["superseded_by_id"] == "m-new"

        # Listing archived excludes superseded rows and returns only manually archived rows
        arch_list = client.get("/v1/memories/agent?lifecycle_status=archived", headers=headers).json()
        assert [m["id"] for m in arch_list["memories"]] == ["m-manual-archived"]
        assert arch_list["memories"][0]["lifecycle_status"] == "archived"

        # Listing forgotten preserves forgotten precedence even when superseded_by_id is set
        forg_list = client.get("/v1/memories/agent?lifecycle_status=forgotten", headers=headers).json()
        assert [m["id"] for m in forg_list["memories"]] == ["m-forgotten-superseded"]
        assert forg_list["memories"][0]["lifecycle_status"] == "forgotten"

    # MCP memory_list with lifecycle_status="superseded" returns the replaced memory
    mcp_sup = asyncio.run(module.memory_list(category="agent", lifecycle_status="superseded"))
    assert [m["id"] for m in mcp_sup["memories"]] == ["m-orig"]
    assert mcp_sup["memories"][0]["lifecycle_status"] == "superseded"


def test_supersede_preserves_writable_previous_category_and_falls_back_for_synced(monkeypatch):
    from pydantic import ValidationError

    module = app(monkeypatch)
    headers = {"Authorization": "Bearer gateway-test"}
    supersede_payloads: list[dict] = []

    class CaptureSupersedeBackend(FakeBackend):
        async def post(self, path: str, payload: dict) -> dict:
            if path == "/supersede":
                supersede_payloads.append(payload)
            return await super().post(path, payload)

    module.service.backend = CaptureSupersedeBackend()
    monkeypatch.setattr(
        module,
        "DEFAULT_CATEGORIES",
        ["agent", "emails", "obsidian", "documents", "code", "work", "notes"],
    )

    with TestClient(module.app) as client:
        # Omitting category on a writable custom category preserves previous_category.
        resp = client.post(
            "/v1/memories/supersede",
            headers=headers,
            json={"previous_category": "work", "previous_id": "10", "content": "updated work note"},
        )
        assert resp.status_code == 200
        assert resp.json()["memory"]["category"] == "work"
        assert supersede_payloads[-1]["category"] == "work"

        # Explicit category override is preserved.
        resp_override = client.post(
            "/v1/memories/supersede",
            headers=headers,
            json={
                "previous_category": "work",
                "previous_id": "10",
                "content": "moved to notes",
                "category": "notes",
            },
        )
        assert resp_override.status_code == 200
        assert resp_override.json()["memory"]["category"] == "notes"
        assert supersede_payloads[-1]["category"] == "notes"

        # Synced read-only categories fall back to agent when enabled.
        for synced in ("emails", "obsidian", "documents", "code"):
            resp_synced = client.post(
                "/v1/memories/supersede",
                headers=headers,
                json={"previous_category": synced, "previous_id": "20", "content": f"corrected {synced}"},
            )
            assert resp_synced.status_code == 200
            assert resp_synced.json()["memory"]["category"] == "agent"
            assert supersede_payloads[-1]["category"] == "agent"

        # When agent is disabled, synced categories fall back to the first enabled writable category.
        monkeypatch.setattr(
            module,
            "DEFAULT_CATEGORIES",
            ["emails", "obsidian", "documents", "code", "notes", "work"],
        )
        resp_no_agent = client.post(
            "/v1/memories/supersede",
            headers=headers,
            json={"previous_category": "emails", "previous_id": "21", "content": "fallback to notes"},
        )
        assert resp_no_agent.status_code == 200
        assert resp_no_agent.json()["memory"]["category"] == "notes"
        assert supersede_payloads[-1]["category"] == "notes"

        # When no writable category is enabled, omitting category fails with 422.
        monkeypatch.setattr(
            module,
            "DEFAULT_CATEGORIES",
            ["emails", "obsidian", "documents", "code"],
        )
        resp_none = client.post(
            "/v1/memories/supersede",
            headers=headers,
            json={"previous_category": "emails", "previous_id": "22", "content": "nowhere to write"},
        )
        assert resp_none.status_code == 422

    # FastMCP memory_supersede follows the same default resolution and override rules.
    monkeypatch.setattr(
        module,
        "DEFAULT_CATEGORIES",
        ["agent", "emails", "obsidian", "documents", "code", "work", "notes"],
    )
    mcp_custom = asyncio.run(
        module.memory_supersede(previous_category="work", previous_id="30", content="mcp work update")
    )
    assert mcp_custom["memory"]["category"] == "work"
    assert supersede_payloads[-1]["category"] == "work"

    mcp_override = asyncio.run(
        module.memory_supersede(
            previous_category="work",
            previous_id="30",
            content="mcp moved",
            category="notes",
        )
    )
    assert mcp_override["memory"]["category"] == "notes"
    assert supersede_payloads[-1]["category"] == "notes"

    mcp_synced = asyncio.run(
        module.memory_supersede(previous_category="documents", previous_id="31", content="mcp doc fix")
    )
    assert mcp_synced["memory"]["category"] == "agent"
    assert supersede_payloads[-1]["category"] == "agent"

    monkeypatch.setattr(
        module,
        "DEFAULT_CATEGORIES",
        ["emails", "obsidian", "documents", "code"],
    )
    with pytest.raises(ValidationError):
        asyncio.run(
            module.memory_supersede(previous_category="emails", previous_id="32", content="no writable")
        )


def test_supersede_treats_blank_category_as_omitted(monkeypatch):
    from pydantic import ValidationError

    module = app(monkeypatch)
    headers = {"Authorization": "Bearer gateway-test"}
    supersede_payloads: list[dict] = []

    class CaptureSupersedeBackend(FakeBackend):
        async def post(self, path: str, payload: dict) -> dict:
            if path == "/supersede":
                supersede_payloads.append(payload)
            return await super().post(path, payload)

    module.service.backend = CaptureSupersedeBackend()
    monkeypatch.setattr(
        module,
        "DEFAULT_CATEGORIES",
        ["agent", "emails", "obsidian", "documents", "code", "work", "notes"],
    )

    with TestClient(module.app) as client:
        # Omitted, empty, and whitespace-only categories preserve writable previous_category.
        for extra in ({}, {"category": ""}, {"category": "   \t "}):
            resp = client.post(
                "/v1/memories/supersede",
                headers=headers,
                json={"previous_category": "work", "previous_id": "10", "content": "updated work", **extra},
            )
            assert resp.status_code == 200
            assert resp.json()["memory"]["category"] == "work"
            assert supersede_payloads[-1]["category"] == "work"

        # Synced previous_category with blank category still falls back to default_write_category().
        for blank in ("", "   "):
            resp_synced = client.post(
                "/v1/memories/supersede",
                headers=headers,
                json={
                    "previous_category": "emails",
                    "previous_id": "20",
                    "content": "corrected email",
                    "category": blank,
                },
            )
            assert resp_synced.status_code == 200
            assert resp_synced.json()["memory"]["category"] == "agent"
            assert supersede_payloads[-1]["category"] == "agent"

        # Valid explicit override continues to be honored.
        resp_override = client.post(
            "/v1/memories/supersede",
            headers=headers,
            json={
                "previous_category": "work",
                "previous_id": "10",
                "content": "moved to notes",
                "category": "notes",
            },
        )
        assert resp_override.status_code == 200
        assert resp_override.json()["memory"]["category"] == "notes"
        assert supersede_payloads[-1]["category"] == "notes"

        # Invalid or disabled non-blank categories still fail with HTTP 422.
        for bad_category in ("INVALID!", "disabled_cat"):
            resp_bad = client.post(
                "/v1/memories/supersede",
                headers=headers,
                json={
                    "previous_category": "work",
                    "previous_id": "10",
                    "content": "bad category",
                    "category": bad_category,
                },
            )
            assert resp_bad.status_code == 422

        # Blank previous_category still fails with HTTP 422.
        for bad_prev in ("", "   "):
            resp_bad_prev = client.post(
                "/v1/memories/supersede",
                headers=headers,
                json={
                    "previous_category": bad_prev,
                    "previous_id": "10",
                    "content": "blank previous category",
                },
            )
            assert resp_bad_prev.status_code == 422

    # FastMCP memory_supersede follows the same blank-category normalization rules.
    for blank in (None, "", "   \t "):
        mcp_work = asyncio.run(
            module.memory_supersede(
                previous_category="work",
                previous_id="30",
                content="mcp work update",
                category=blank,
            )
        )
        assert mcp_work["memory"]["category"] == "work"
        assert supersede_payloads[-1]["category"] == "work"

    for blank in ("", "   "):
        mcp_synced = asyncio.run(
            module.memory_supersede(
                previous_category="documents",
                previous_id="31",
                content="mcp doc fix",
                category=blank,
            )
        )
        assert mcp_synced["memory"]["category"] == "agent"
        assert supersede_payloads[-1]["category"] == "agent"

    mcp_override = asyncio.run(
        module.memory_supersede(
            previous_category="work",
            previous_id="30",
            content="mcp override",
            category="notes",
        )
    )
    assert mcp_override["memory"]["category"] == "notes"
    assert supersede_payloads[-1]["category"] == "notes"

    for bad_category in ("INVALID!", "disabled_cat"):
        with pytest.raises(ValidationError):
            asyncio.run(
                module.memory_supersede(
                    previous_category="work",
                    previous_id="30",
                    content="mcp bad category",
                    category=bad_category,
                )
            )

    for bad_prev in ("", "   "):
        with pytest.raises(ValidationError):
            asyncio.run(
                module.memory_supersede(
                    previous_category=bad_prev,
                    previous_id="30",
                    content="mcp blank previous",
                )
            )


def test_store_default_skips_similarity_lookup_and_preserves_response_shape(monkeypatch):
    module = app(monkeypatch)
    headers = {"Authorization": "Bearer gateway-test"}

    with TestClient(module.app) as client:
        resp = client.post(
            "/v1/memories",
            headers=headers,
            json={
                "content": "Use uv for Python virtual environments.",
                "metadata": {"project": "alpha"},
            },
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["id"] == "new-1"
        assert body["category"] == "agent"
        assert "stored" not in body
        assert "similar_memories" not in body
        assert "similar_check_status" not in body

        resp_explicit_false = client.post(
            "/v1/memories",
            headers=headers,
            json={
                "content": "Another default write.",
                "check_similar": False,
                "dry_run": False,
            },
        )
        assert resp_explicit_false.status_code == 200
        body_false = resp_explicit_false.json()
        assert "stored" not in body_false
        assert "similar_memories" not in body_false
        assert "similar_check_status" not in body_false

    paths = [path for path, _ in module.service.backend.calls]
    assert paths == ["/remember", "/remember"]


def test_store_dry_run_and_check_similar_scope_active_project_and_cap_three(monkeypatch):
    module = app(monkeypatch)
    headers = {"Authorization": "Bearer gateway-test"}

    class ScopedSearchBackend(FakeBackend):
        async def post(self, path: str, payload: dict) -> dict:
            if path == "/search":
                self.calls.append((path, payload))
                return {
                    "results": [
                        {
                            "id": "a-1",
                            "document": "Deploy with blue-green strategy.",
                            "metadata": {
                                "lifecycle_status": "active",
                                "project": "alpha",
                                "recorded_at": "2026-03-01T10:00:00Z",
                                "created_by": "codex",
                            },
                            "score": 0.95,
                        },
                        {
                            "id": "inactive-1",
                            "document": "Old archived deploy rule.",
                            "metadata": {
                                "lifecycle_status": "archived",
                                "project": "alpha",
                                "recorded_at": "2026-02-01T10:00:00Z",
                            },
                            "score": 0.94,
                        },
                        {
                            "id": "other-proj-1",
                            "document": "Deploy rule for beta.",
                            "metadata": {
                                "lifecycle_status": "active",
                                "project": "beta",
                                "recorded_at": "2026-03-02T10:00:00Z",
                            },
                            "score": 0.93,
                        },
                        {
                            "id": "a-2",
                            "document": "Run smoke tests before switching traffic.",
                            "metadata": {
                                "lifecycle_status": "active",
                                "project": "alpha",
                                "recorded_at": "2026-03-03T10:00:00Z",
                                "created_by": "claude",
                            },
                            "score": 0.90,
                        },
                        {
                            "id": "a-3",
                            "document": "Keep canary metrics green for 15 minutes.",
                            "metadata": {
                                "lifecycle_status": "active",
                                "project": "alpha",
                                "recorded_at": "2026-03-04T10:00:00Z",
                            },
                            "score": 0.88,
                        },
                        {
                            "id": "a-4",
                            "document": "Fourth match should be capped out.",
                            "metadata": {
                                "lifecycle_status": "active",
                                "project": "alpha",
                                "recorded_at": "2026-03-05T10:00:00Z",
                            },
                            "score": 0.85,
                        },
                    ]
                }
            return await super().post(path, payload)

    backend = ScopedSearchBackend()
    module.service.backend = backend

    with TestClient(module.app) as client:
        # 1. dry_run=True previews up to 3 active project-scoped compact hits and skips /remember.
        dry_resp = client.post(
            "/v1/memories",
            headers=headers,
            json={
                "content": "Switch deployments to rolling updates." + (" extra" * 300),
                "category": "agent",
                "metadata": {"project": "alpha"},
                "dry_run": True,
            },
        )
        assert dry_resp.status_code == 200
        dry_body = dry_resp.json()
        assert dry_body["stored"] is False
        assert dry_body["similar_check_status"] == "ok"
        assert [hit["id"] for hit in dry_body["similar_memories"]] == ["a-1", "a-2", "a-3"]
        for hit in dry_body["similar_memories"]:
            assert hit["category"] == "agent"
            assert isinstance(hit["summary"], str) and hit["summary"]
            assert hit["recorded_at"].startswith("2026-03-")
            assert "provenance" in hit
        assert [p for p, _ in backend.calls] == ["/search"]
        search_payload = backend.calls[0][1]
        assert search_payload["category"] == "agent"
        assert search_payload["project"] == "alpha"
        assert search_payload["include_inactive"] is False
        assert len(search_payload["query"]) <= 1000

        # 2. check_similar=True with dry_run=False searches first, then writes and attaches similar_memories.
        backend.calls.clear()
        store_resp = client.post(
            "/v1/memories",
            headers=headers,
            json={
                "content": "Switch deployments to rolling updates.",
                "category": "agent",
                "metadata": {"repo": "alpha"},
                "check_similar": True,
                "dry_run": False,
            },
        )
        assert store_resp.status_code == 200
        store_body = store_resp.json()
        assert store_body["id"] == "new-1"
        assert store_body["category"] == "agent"
        assert store_body["similar_check_status"] == "ok"
        assert [hit["id"] for hit in store_body["similar_memories"]] == ["a-1", "a-2", "a-3"]
        assert [p for p, _ in backend.calls] == ["/search", "/remember"]

    # 3. FastMCP memory_store forwards check_similar and dry_run.
    backend.calls.clear()
    mcp_dry = asyncio.run(
        module.memory_store(
            content="Switch deployments to rolling updates.",
            metadata={"project": "alpha"},
            dry_run=True,
        )
    )
    assert mcp_dry["stored"] is False
    assert mcp_dry["similar_check_status"] == "ok"
    assert [hit["id"] for hit in mcp_dry["similar_memories"]] == ["a-1", "a-2", "a-3"]
    assert [p for p, _ in backend.calls] == ["/search"]

    backend.calls.clear()
    mcp_check = asyncio.run(
        module.memory_store(
            content="Switch deployments to rolling updates.",
            metadata={"project": "alpha"},
            check_similar=True,
        )
    )
    assert mcp_check["id"] == "new-1"
    assert mcp_check["similar_check_status"] == "ok"
    assert [hit["id"] for hit in mcp_check["similar_memories"]] == ["a-1", "a-2", "a-3"]
    assert [p for p, _ in backend.calls] == ["/search", "/remember"]


def test_store_similarity_check_fails_open_on_search_error_or_timeout(monkeypatch):
    module = app(monkeypatch)
    headers = {"Authorization": "Bearer gateway-test"}

    class FailingSearchBackend(FakeBackend):
        def __init__(self, exc: Exception) -> None:
            super().__init__()
            self.exc = exc

        async def post(self, path: str, payload: dict) -> dict:
            if path == "/search":
                self.calls.append((path, payload))
                raise self.exc
            return await super().post(path, payload)

    with TestClient(module.app) as client:
        for exc in (
            httpx.ReadTimeout("search timed out"),
            HTTPException(status_code=503, detail="backend down"),
            TimeoutError("timed out"),
        ):
            backend = FailingSearchBackend(exc)
            module.service.backend = backend
            # Non-dry-run write fails open and still writes to /remember.
            resp = client.post(
                "/v1/memories",
                headers=headers,
                json={
                    "content": "Keep API pagination cursor-based.",
                    "check_similar": True,
                    "dry_run": False,
                },
            )
            assert resp.status_code == 200
            body = resp.json()
            assert body["id"] == "new-1"
            assert body["similar_memories"] == []
            assert body["similar_check_status"] == "unavailable"
            assert [p for p, _ in backend.calls] == ["/search", "/remember"]

            # dry_run returns stored: false and unavailable without writing.
            backend.calls.clear()
            dry_resp = client.post(
                "/v1/memories",
                headers=headers,
                json={
                    "content": "Keep API pagination cursor-based.",
                    "dry_run": True,
                },
            )
            assert dry_resp.status_code == 200
            dry_body = dry_resp.json()
            assert dry_body["stored"] is False
            assert dry_body["similar_memories"] == []
            assert dry_body["similar_check_status"] == "unavailable"
            assert [p for p, _ in backend.calls] == ["/search"]


def test_store_dry_run_enforces_category_and_mail_identity_permissions(monkeypatch):
    monkeypatch.setenv("MEMORY_CATEGORIES", "agent")
    module = app(monkeypatch)
    headers = {"Authorization": "Bearer gateway-test"}

    with TestClient(module.app) as client:
        # Restricted category is rejected before any search or write.
        resp = client.post(
            "/v1/memories",
            headers=headers,
            json={
                "content": "Trying to probe disabled category.",
                "category": "emails",
                "dry_run": True,
            },
        )
        assert resp.status_code == 422
        assert module.service.backend.calls == []


def test_memory_preview_forces_dry_run_and_never_writes(monkeypatch):
    module = app(monkeypatch)
    headers = {"Authorization": "Bearer gateway-test"}

    with TestClient(module.app) as client:
        response = client.post(
            "/v1/memories/preview",
            headers=headers,
            json={"content": "Preview this rule.", "dry_run": False},
        )

    assert response.status_code == 200
    assert response.json()["stored"] is False
    assert [path for path, _ in module.service.backend.calls] == ["/search"]


@pytest.mark.parametrize("flag", ["dry_run", "check_similar"])
def test_memory_supersede_rejects_store_only_flags_before_write(monkeypatch, flag):
    module = app(monkeypatch)
    headers = {"Authorization": "Bearer gateway-test"}

    with TestClient(module.app) as client:
        response = client.post(
            "/v1/memories/supersede",
            headers=headers,
            json={
                "previous_category": "agent",
                "previous_id": "old-1",
                "content": "Replacement rule.",
                flag: True,
            },
        )

    assert response.status_code == 422
    assert module.service.backend.calls == []



def test_store_signature_omits_supersedes_id_and_gateway_forwards_link_guard_422(monkeypatch):
    import inspect

    module = app(monkeypatch)
    assert "supersedes_id" not in inspect.signature(module.MemoryService.store).parameters

    class RejectLinksBackend(FakeBackend):
        async def post(self, path: str, payload: dict):
            self.calls.append((path, payload))
            if path in ("/remember", "/supersede"):
                raise module.HTTPException(
                    status_code=422,
                    detail=f"Supersession link metadata cannot be set directly via {path} (superseded_by_id)",
                )
            return await super().post(path, payload)

    module.service.backend = RejectLinksBackend()
    headers = {"Authorization": "Bearer gateway-test"}
    with TestClient(module.app) as client:
        store_resp = client.post(
            "/v1/memories",
            headers=headers,
            json={
                "content": "forged memory",
                "category": "agent",
                "metadata": {"topic": "billing"},
            },
        )
        supersede_resp = client.post(
            "/v1/memories/supersede",
            headers=headers,
            json={
                "previous_category": "agent",
                "previous_id": "12",
                "content": "replacement",
                "category": "agent",
                "metadata": {"topic": "billing"},
            },
        )

    assert store_resp.status_code == 422
    assert "superseded_by_id" in store_resp.json()["detail"]
    assert supersede_resp.status_code == 422
    assert "superseded_by_id" in supersede_resp.json()["detail"]
    assert [path for path, _ in module.service.backend.calls] == ["/remember", "/supersede"]
    assert "supersedes_id" not in module.service.backend.calls[0][1]["metadata"]
    assert "supersedes_id" not in module.service.backend.calls[1][1]["metadata"]


def test_forget_agent_returns_active_derived_syntheses_and_keeps_them_active_by_default(monkeypatch):
    module = app(monkeypatch)
    headers = {"Authorization": "Bearer gateway-test"}
    updates: list[dict] = []
    related_calls: list[tuple[str, dict]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path == "/update":
            payload = module.json.loads(request.content)
            updates.append(payload)
            return httpx.Response(200, json={"success": True})
        if request.method == "GET" and request.url.path == "/memories/agent/42/related":
            related_calls.append((request.url.path, dict(request.url.params)))
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "requested": {"category": "agent", "id": "42"},
                    "related_to": [],
                    "referenced_by": [
                        {
                            "category": "agent",
                            "id": "99",
                            "document": "Weekly synthesis covering note 42 and deployment rules.",
                            "metadata": {
                                "source": "reflection_worker",
                                "kind": "synthesis",
                                "lifecycle_status": "active",
                                "recorded_at": "2026-08-01T10:00:00Z",
                            },
                        },
                        {
                            "category": "agent",
                            "id": "100",
                            "document": "Archived reflection synthesis should be excluded.",
                            "metadata": {
                                "source": "reflection_worker",
                                "kind": "synthesis",
                                "lifecycle_status": "archived",
                            },
                        },
                        {
                            "category": "agent",
                            "id": "101",
                            "document": "Manual agent note referencing 42 should be excluded.",
                            "metadata": {
                                "source": "agent",
                                "lifecycle_status": "active",
                            },
                        },
                        {
                            "category": "agent",
                            "id": "99",
                            "document": "Duplicate entry should be deduplicated.",
                            "metadata": {
                                "source": "reflection_worker",
                                "lifecycle_status": "active",
                            },
                        },
                    ],
                    "truncated": True,
                },
            )
        return httpx.Response(404, json={"detail": "Not Found"})

    module.backend.client = httpx.AsyncClient(
        base_url="http://backend.test", transport=httpx.MockTransport(handler)
    )
    module.service.backend = module.backend
    with TestClient(module.app) as client:
        res = client.post(
            "/v1/memories/agent/42/forget",
            headers=headers,
            json={"reason": "Contains stale secret", "source_agent": "alice"},
        )
        assert res.status_code == 200
        body = res.json()
        assert body["status"] == "forgotten"
        assert body["derived_syntheses_truncated"] is True
        assert len(body["derived_syntheses"]) == 1
        synth = body["derived_syntheses"][0]
        assert synth["category"] == "agent"
        assert synth["id"] == "99"
        assert synth["lifecycle_status"] == "active"
        assert "Weekly synthesis" in synth["document"]
        assert "archived_derived_syntheses" not in body
        assert "failed_derived_syntheses" not in body
        assert "agent/99" in body["warning"]
        assert "more may exist" in body["warning"]

    # Primary forget was the only /update call; synthesis remained active.
    assert len(updates) == 1
    assert updates[0]["id"] == "42"
    assert updates[0]["metadata"]["lifecycle_status"] == "forgotten"
    assert len(related_calls) == 1
    assert related_calls[0][1] == {
        "categories": "agent",
        "limit": "20",
        "document_limit": str(module.RELATED_PREVIEW_CHARS),
        "include_inactive": "false",
    }


def test_forget_agent_archives_derived_syntheses_and_reports_partial_failures(monkeypatch):
    module = app(monkeypatch)
    headers = {"Authorization": "Bearer gateway-test"}
    updates: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path == "/update":
            payload = module.json.loads(request.content)
            updates.append(payload)
            if payload["id"] == "202":
                return httpx.Response(503, json={"detail": "Backend busy"})
            return httpx.Response(200, json={"success": True})
        if request.method == "GET" and request.url.path == "/memories/agent/42/related":
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "requested": {"category": "agent", "id": "42"},
                    "related_to": [],
                    "referenced_by": [
                        {
                            "category": "agent",
                            "id": "201",
                            "document": "First derived synthesis.",
                            "metadata": {"source": "reflection_worker", "lifecycle_status": "active"},
                        },
                        {
                            "category": "agent",
                            "id": "202",
                            "document": "Second derived synthesis.",
                            "metadata": {"source": "reflection_worker", "lifecycle_status": "active"},
                        },
                    ],
                    "truncated": False,
                },
            )
        return httpx.Response(404, json={"detail": "Not Found"})

    module.backend.client = httpx.AsyncClient(
        base_url="http://backend.test", transport=httpx.MockTransport(handler)
    )
    module.service.backend = module.backend
    with TestClient(module.app) as client:
        res = client.post(
            "/v1/memories/agent/42/forget",
            headers=headers,
            json={
                "reason": "Sensitive credential",
                "source_agent": "security-bot",
                "archive_derived_syntheses": True,
            },
        )
        assert res.status_code == 200
        body = res.json()
        assert body["status"] == "forgotten"
        assert [item["id"] for item in body["derived_syntheses"]] == ["201", "202"]
        assert [item["id"] for item in body["archived_derived_syntheses"]] == ["201"]
        assert body["archived_derived_syntheses"][0]["lifecycle_status"] == "archived"
        assert len(body["failed_derived_syntheses"]) == 1
        assert body["failed_derived_syntheses"][0]["id"] == "202"
        assert "agent/202" in body["warning"]

    assert len(updates) == 3
    archive_update = updates[1]
    assert archive_update["category"] == "agent"
    assert archive_update["id"] == "201"
    meta = archive_update["metadata"]
    assert meta["lifecycle_status"] == "archived"
    assert meta["archived_by"] == "security-bot"
    assert meta["modified_by"] == "security-bot"
    assert "agent/42" in meta["archive_reason"]
    assert "Sensitive credential" in meta["archive_reason"]
    assert meta["archived_at"]


def test_forget_non_agent_skips_related_lookup_and_preserves_shape(monkeypatch):
    module = app(monkeypatch)
    headers = {"Authorization": "Bearer gateway-test"}
    related_called = False

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal related_called
        if request.method == "POST" and request.url.path == "/update":
            return httpx.Response(200, json={"success": True})
        if "/related" in request.url.path:
            related_called = True
            return httpx.Response(500, json={"detail": "should not be called"})
        return httpx.Response(404, json={"detail": "Not Found"})

    module.backend.client = httpx.AsyncClient(
        base_url="http://backend.test", transport=httpx.MockTransport(handler)
    )
    module.service.backend = module.backend
    with TestClient(module.app) as client:
        res = client.post(
            "/v1/memories/emails/e1/forget",
            headers=headers,
            json={"reason": "Outdated email", "source_agent": "alice", "archive_derived_syntheses": True},
        )
        assert res.status_code == 200
        body = res.json()
        assert body == {"category": "emails", "id": "e1", "status": "forgotten", "success": True}
        assert related_called is False


def test_forget_agent_handles_related_lookup_errors_and_timeouts_fail_open(monkeypatch):
    headers = {"Authorization": "Bearer gateway-test"}

    for mode in ("timeout", "http_503"):
        module = app(monkeypatch)

        def handler(request: httpx.Request, current_mode: str = mode) -> httpx.Response:
            if request.method == "POST" and request.url.path == "/update":
                return httpx.Response(200, json={"success": True})
            if request.method == "GET" and request.url.path == "/memories/agent/77/related":
                if current_mode == "timeout":
                    raise httpx.ReadTimeout("related lookup timed out")
                return httpx.Response(503, json={"detail": "Related lookup unavailable"})
            return httpx.Response(404, json={"detail": "Not Found"})

        module.backend.client = httpx.AsyncClient(
            base_url="http://backend.test", transport=httpx.MockTransport(handler)
        )
        module.service.backend = module.backend
        with TestClient(module.app) as client:
            res = client.post(
                "/v1/memories/agent/77/forget",
                headers=headers,
                json={"reason": "Cleanup", "source_agent": "alice", "archive_derived_syntheses": True},
            )
            assert res.status_code == 200
            body = res.json()
            assert body["status"] == "forgotten"
            assert body["derived_syntheses"] == []
            assert body["derived_syntheses_truncated"] is False
            assert body["derived_syntheses_lookup_unavailable"] is True
            assert body["archived_derived_syntheses"] == []
            assert body["failed_derived_syntheses"] == []
            assert "unavailable" in body["warning"].lower()


def test_forget_agent_warns_when_related_lookup_is_truncated_without_matches(monkeypatch):
    module = app(monkeypatch)
    headers = {"Authorization": "Bearer gateway-test"}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path == "/update":
            return httpx.Response(200, json={"success": True})
        if request.method == "GET" and request.url.path == "/memories/agent/77/related":
            return httpx.Response(
                200,
                json={"success": True, "referenced_by": [], "truncated": True},
            )
        return httpx.Response(404, json={"detail": "Not Found"})

    module.backend.client = httpx.AsyncClient(
        base_url="http://backend.test", transport=httpx.MockTransport(handler)
    )
    module.service.backend = module.backend
    with TestClient(module.app) as client:
        res = client.post(
            "/v1/memories/agent/77/forget",
            headers=headers,
            json={"reason": "Cleanup", "source_agent": "alice"},
        )

    assert res.status_code == 200
    body = res.json()
    assert body["derived_syntheses"] == []
    assert body["derived_syntheses_truncated"] is True
    assert "warning" in body
    assert "truncated" in body["warning"].lower()
    assert "additional active derived syntheses" in body["warning"]


def test_fastmcp_memory_forget_accepts_archive_derived_syntheses(monkeypatch):
    module = app(monkeypatch)

    class DerivedBackend(FakeBackend):
        async def get(self, path: str, params: dict | None = None) -> dict:
            self.calls.append((path, params or {}))
            return {
                "referenced_by": [
                    {
                        "category": "agent",
                        "id": "99",
                        "document": "Derived weekly synthesis.",
                        "metadata": {
                            "source": "reflection_worker",
                            "lifecycle_status": "active",
                        },
                    }
                ],
                "truncated": False,
            }

    backend = DerivedBackend()
    module.service.backend = backend
    headers = {
        "Authorization": "Bearer gateway-test",
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
    }

    with TestClient(module.app) as client:
        listed = client.post(
            "/mcp",
            headers=headers,
            json={"jsonrpc": "2.0", "id": 301, "method": "tools/list", "params": {}},
        )
        assert listed.status_code == 200
        forget_tool = next(
            tool for tool in listed.json()["result"]["tools"] if tool["name"] == "memory_forget"
        )
        assert forget_tool["inputSchema"]["properties"]["archive_derived_syntheses"]["type"] == "boolean"
        assert "archive_derived_syntheses" not in forget_tool["inputSchema"].get("required", [])

        called = client.post(
            "/mcp",
            headers=headers,
            json={
                "jsonrpc": "2.0",
                "id": 302,
                "method": "tools/call",
                "params": {
                    "name": "memory_forget",
                    "arguments": {
                        "category": "agent",
                        "memory_id": "42",
                        "reason": "Sensitive note",
                        "source_agent": "codex",
                        "archive_derived_syntheses": True,
                    },
                },
            },
        )
        assert called.status_code == 200
        body = called.json()["result"]
        assert body.get("isError") is not True
        result = module.json.loads(body["content"][0]["text"])
        assert result["archived_derived_syntheses"][0]["id"] == "99"
        assert result["archived_derived_syntheses"][0]["lifecycle_status"] == "archived"

    assert [path for path, _ in backend.calls] == [
        "/update",
        "/memories/agent/42/related",
        "/update",
    ]



