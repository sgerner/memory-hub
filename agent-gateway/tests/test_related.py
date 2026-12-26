import asyncio
import importlib
import json
import os
import time

import pytest
from fastapi.testclient import TestClient


def _load_gateway(monkeypatch, *, categories: str = "agent,code"):
    monkeypatch.setenv("MEMORY_GATEWAY_TOKEN", "gw-secret")
    monkeypatch.setenv("MEMORY_ADMIN_TOKEN", "admin-secret")
    monkeypatch.setenv("MEMORY_BACKEND_TOKEN", "backend-secret")
    monkeypatch.setenv("MEMORY_BACKEND_URL", "http://backend.invalid")
    monkeypatch.setenv("MEMORY_CATEGORIES", "agent,emails,obsidian,documents,code")
    monkeypatch.setenv("MEMORY_GATEWAY_CATEGORIES", categories)
    import main as gateway

    return importlib.reload(gateway)


class FakeRelatedBackend:
    def __init__(self, responses: dict[str, dict]):
        self.responses = responses
        self.calls: list[tuple[str, dict]] = []

    async def get(self, path: str, params: dict | None = None) -> dict:
        self.calls.append((path, dict(params or {})))
        if path in self.responses:
            return self.responses[path]
        raise AssertionError(f"Unexpected backend GET: {path} {params}")

    async def close(self) -> None:
        pass


def test_related_rest_and_mcp_enforce_default_categories_and_filter_inactive(monkeypatch):
    gateway = _load_gateway(monkeypatch, categories="agent,code")
    old_ts = str(int(time.time()) - (30 * 86400))
    fake_backend = FakeRelatedBackend(
        {
            "/memories/agent/42/related": {
                "success": True,
                "requested": {"category": "agent", "id": "42"},
                "related_to": [
                    {
                        "category": "code",
                        "id": "7",
                        "document": "OAuth token rotation helper",
                        "metadata": {
                            "title": "Token Rotation",
                            "repo": "sgerner/memory-hub",
                            "created_at": "1733097600",
                            "lifecycle_status": "active",
                        },
                        "missing": False,
                    },
                    {
                        "category": "emails",
                        "id": "88",
                        "document": "Secret email that must never leak",
                        "metadata": {"lifecycle_status": "active"},
                        "missing": False,
                    },
                    {
                        "category": "agent",
                        "id": "99",
                        "document": "Archived note",
                        "metadata": {"lifecycle_status": "archived"},
                        "missing": False,
                    },
                    {
                        "category": "agent",
                        "id": "100",
                        "document": "Expired ephemeral note",
                        "metadata": {"lifecycle_status": "active", "retention": "ephemeral", "created_at": old_ts},
                        "missing": False,
                    },
                    {
                        "category": "agent",
                        "id": "404",
                        "document": "",
                        "missing": True,
                    },
                ],
                "referenced_by": [
                    {
                        "category": "agent",
                        "id": "55",
                        "document": "Follow-up task referencing agent/42",
                        "metadata": {"memory_kind": "decision", "created_at": "1733184000", "lifecycle_status": "active"},
                    },
                    {
                        "category": "emails",
                        "id": "77",
                        "document": "Disallowed email backlink",
                        "metadata": {"lifecycle_status": "active"},
                    },
                    {
                        "category": "code",
                        "id": "56",
                        "document": "Archived code backlink",
                        "metadata": {"lifecycle_status": "archived"},
                    },
                ],
                "limit": 10,
                "document_limit": 240,
                "include_inactive": False,
                "truncated": True,
            }
        }
    )
    monkeypatch.setattr(gateway.service, "backend", fake_backend)

    # Call MCP tool directly (avoids FastMCP lifespan reuse issues)
    mcp_res = asyncio.run(gateway.memory_related("agent", "42", limit=10, include_inactive=False))
    assert mcp_res["requested"] == {"category": "agent", "id": "42"}
    assert mcp_res["truncated"] is True
    assert fake_backend.calls[-1][0] == "/memories/agent/42/related"
    assert fake_backend.calls[-1][1]["categories"] == "agent,code"
    assert fake_backend.calls[-1][1]["include_inactive"] is False

    # Emails and inactive items are stripped; missing target preserved
    assert [(i["category"], i["id"], i["missing"]) for i in mcp_res["related_to"]] == [
        ("code", "7", False),
        ("agent", "404", True),
    ]
    assert mcp_res["related_to"][0]["lifecycle_status"] == "active"
    assert "Token Rotation" in mcp_res["related_to"][0]["document"]
    assert [(i["category"], i["id"]) for i in mcp_res["referenced_by"]] == [("agent", "55")]

    # With include_inactive=True, archived/expired items within DEFAULT_CATEGORIES are included (emails still excluded)
    mcp_all = asyncio.run(gateway.memory_related("agent", "42", limit=10, include_inactive=True))
    assert [(i["category"], i["id"]) for i in mcp_all["related_to"]] == [
        ("code", "7"),
        ("agent", "99"),
        ("agent", "100"),
        ("agent", "404"),
    ]
    assert mcp_all["related_to"][1]["lifecycle_status"] == "archived"
    assert mcp_all["related_to"][2]["lifecycle_status"] == "expired"
    assert [(i["category"], i["id"]) for i in mcp_all["referenced_by"]] == [
        ("agent", "55"),
        ("code", "56"),
    ]

    # REST endpoint check
    client = TestClient(gateway.app)
    resp = client.get(
        "/v1/memories/agent/42/related?limit=10",
        headers={"Authorization": "Bearer gw-secret"},
    )
    assert resp.status_code == 200
    assert resp.json() == mcp_res

    # Disallowed category rejected with 422
    disallowed = client.get(
        "/v1/memories/emails/1/related",
        headers={"Authorization": "Bearer gw-secret"},
    )
    assert disallowed.status_code == 422

    # Invalid limit rejected with 422
    bad_limit = client.get(
        "/v1/memories/agent/42/related?limit=51",
        headers={"Authorization": "Bearer gw-secret"},
    )
    assert bad_limit.status_code == 422


def test_memory_read_backward_compatible_and_include_related_at_offset_zero(monkeypatch):
    gateway = _load_gateway(monkeypatch, categories="agent,code")
    fake_backend = FakeRelatedBackend(
        {
            "/memories/agent/42": {
                "memory": {
                    "id": "42",
                    "document": "Primary decision text for testing.",
                    "document_length": 34,
                    "metadata": {
                        "lifecycle_status": "active",
                        "related_to": json.dumps(["code/7", "emails/99"]),
                    },
                }
            },
            "/memories/agent/42/related": {
                "success": True,
                "requested": {"category": "agent", "id": "42"},
                "related_to": [
                    {
                        "category": "code",
                        "id": "7",
                        "document": "Hydrated code preview",
                        "metadata": {"lifecycle_status": "active"},
                        "missing": False,
                    }
                ],
                "referenced_by": [
                    {
                        "category": "agent",
                        "id": "55",
                        "document": "Incoming backlink preview",
                        "metadata": {"lifecycle_status": "active"},
                    }
                ],
                "limit": 20,
                "document_limit": 240,
                "include_inactive": False,
                "truncated": False,
            },
        }
    )
    monkeypatch.setattr(gateway.service, "backend", fake_backend)

    # Default include_related=False: backward-compatible bare links (emails/99 filtered out) and no /related call
    default_read = asyncio.run(gateway.memory_read("agent", "42"))
    assert default_read["related_to"] == [{"category": "code", "id": "7"}]
    assert "referenced_by" not in default_read
    assert "related_truncated" not in default_read
    assert all(path != "/memories/agent/42/related" for path, _ in fake_backend.calls)

    # include_related=True at offset=0: hydrated outgoing + incoming backlinks
    enriched_read = asyncio.run(gateway.memory_read("agent", "42", offset=0, include_related=True))
    assert enriched_read["related_to"][0]["document"] == "Hydrated code preview"
    assert enriched_read["related_to"][0]["lifecycle_status"] == "active"
    assert enriched_read["referenced_by"][0]["id"] == "55"
    assert enriched_read["related_truncated"] is False

    # include_related=True at offset > 0: does NOT attach related fields or call /related again
    calls_before = len(fake_backend.calls)
    paged_read = asyncio.run(gateway.memory_read("agent", "42", offset=10, include_related=True))
    assert "related_to" not in paged_read
    assert "referenced_by" not in paged_read
    assert all(path != "/memories/agent/42/related" for path, _ in fake_backend.calls[calls_before:])


def test_read_include_related_survives_a_backend_without_the_endpoint(monkeypatch):
    import asyncio

    import main as gateway
    from fastapi import HTTPException

    async def fetch(*args, **kwargs):
        return {"id": "1", "document": "body", "metadata": {"related_to": '["2"]'}}

    async def missing(*args, **kwargs):
        raise HTTPException(404, "Not Found")

    monkeypatch.setattr(gateway, "fetch_memory_for_read", fetch)
    monkeypatch.setattr(gateway.service, "related", missing)

    result = asyncio.run(gateway.memory_read("agent", "1", include_related=True))

    assert result["text"] == "body"
    assert result["related_to"]
    assert result["related_unavailable"] is True
