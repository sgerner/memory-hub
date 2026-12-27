"""A restricted gateway never names a linked memory in a disabled category."""
import asyncio
import copy
import importlib
import json

import httpx
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

HEADERS = {"Authorization": "Bearer gw-secret"}

# "97" and "98" are only ever ids of memories in the disabled "emails" category.
LINKED = {
    "related_to": '["code/2", "emails/97", "7"]',
    "supersedes_category": "emails",
    "supersedes_id": "98",
    "superseded_by_category": "emails",
    "superseded_by_id": "97",
    "lifecycle_status": "active",
}
REDACTED = {"related_to": '["code/2", "7"]', "lifecycle_status": "active", "superseded": True}


def load(monkeypatch, enabled="agent,code"):
    monkeypatch.setenv("MEMORY_GATEWAY_TOKEN", "gw-secret")
    monkeypatch.setenv("MEMORY_CATEGORIES", "agent,emails,obsidian,documents,code")
    monkeypatch.setenv("MEMORY_GATEWAY_CATEGORIES", enabled)
    import main as gateway

    return importlib.reload(gateway)


def row(memory_id="42", category="agent", metadata=LINKED):
    return {"category": category, "id": memory_id, "document": "body", "metadata": copy.deepcopy(metadata)}


class Backend:
    def __init__(self, rows):
        self.rows = rows
        self.writes = []

    async def get(self, path, params=None):
        if path.endswith("/history"):
            return {"items": list(self.rows.values()), "requested_index": 0}
        if path.endswith("/thread"):
            return {"messages": list(self.rows.values()), "total": 1, "partial": False}
        parts = path.strip("/").split("/")
        if len(parts) == 2:
            return {"memories": [r for r in self.rows.values() if r["category"] == parts[1]]}
        return {"memory": self.rows[(parts[1], parts[2])]}

    async def post(self, path, payload):
        if path in ("/search", "/search-multi"):
            return {"results": list(self.rows.values())}
        self.writes.append((path, payload))
        if path == "/update":
            return {"success": True}
        memory = {"id": "50", "document": "body", "metadata": copy.deepcopy(LINKED)}
        return {"memory": memory}


def use(monkeypatch, gateway, *rows):
    backend = Backend({(r["category"], r["id"]): r for r in rows})
    monkeypatch.setattr(gateway.service, "backend", backend)
    return backend


def assert_clean(body):
    text = json.dumps(body)
    for leaked in ("emails", "#97", "#98", '"97"', '"98"'):
        assert leaked not in text, (leaked, text)


def test_raw_metadata_paths_redact_and_keep_superseded_status(monkeypatch):
    gateway = load(monkeypatch)
    stored = row()
    use(monkeypatch, gateway, stored)
    client = TestClient(gateway.app)

    got = client.get("/v1/memories/agent/42", headers=HEADERS).json()
    listed = client.get("/v1/memories/agent?include_inactive=true", headers=HEADERS).json()
    overview = client.get("/v1/overview", headers=HEADERS).json()
    recalled = client.post(
        "/v1/recall", headers=HEADERS,
        json={"query": "q", "compact": False, "include_inactive": True},
    ).json()
    tool_got = asyncio.run(gateway.memory_get("agent", "42"))

    records = [
        got, tool_got, listed["memories"][0],
        overview["categories"]["agent"]["memories"][0], recalled["results"][0],
    ]
    for record in records:
        assert record["metadata"] == REDACTED
        assert record["lifecycle_status"] == "superseded"
    assert overview["loaded_statuses"] == {"superseded": 1}
    for body in (got, listed, overview, recalled, tool_got):
        assert_clean(body)
    # The cached/shared row is untouched.
    assert stored["metadata"] == LINKED

    assert client.get("/v1/memories/agent", headers=HEADERS).json()["memories"] == []
    active_only = client.post("/v1/recall", headers=HEADERS, json={"query": "q", "compact": False})
    assert active_only.json()["results"] == []


def test_compact_paths_redact_refs_and_provenance(monkeypatch):
    gateway = load(monkeypatch)
    use(monkeypatch, gateway, row())

    compact = asyncio.run(gateway.memory_recall("q", include_inactive=True))
    read = asyncio.run(gateway.memory_read("agent", "42", include_inactive=True))
    history = asyncio.run(gateway.memory_history("agent", "42"))

    assert compact["results"][0]["lifecycle_status"] == "superseded"
    assert read["lifecycle_status"] == "superseded"
    assert "supersedes" not in read and "superseded_by" not in read
    assert history["items"][0]["lifecycle_status"] == "superseded"
    assert history["items"][0]["supersedes"] is None
    assert history["items"][0]["superseded_by"] is None
    for body in (compact, read, history):
        assert_clean(body)


def test_legacy_history_walk_stops_at_disabled_hop_without_leaking(monkeypatch):
    gateway = load(monkeypatch)
    start = row(metadata={
        "supersedes_id": "41",
        "superseded_by_category": "emails",
        "superseded_by_id": "97",
    })
    older = row("41", metadata={"supersedes_category": "emails", "supersedes_id": "98",
                                "superseded_by_id": "42"})

    class Legacy(Backend):
        async def get(self, path, params=None):
            if path.endswith("/history"):
                raise HTTPException(404, "Not Found")
            return await super().get(path, params)

    backend = Legacy({("agent", "42"): start, ("agent", "41"): older})
    monkeypatch.setattr(gateway.service, "backend", backend)

    result = asyncio.run(gateway.memory_history("agent", "42"))

    assert [item["id"] for item in result["items"]] == ["41", "42"]
    assert result["broken_link"] is True
    assert result["items"][1]["lifecycle_status"] == "superseded"
    assert result["items"][1]["supersedes"] == {"category": "agent", "id": "41"}
    assert_clean(result)


def test_store_supersede_and_thread_responses(monkeypatch):
    gateway = load(monkeypatch)
    use(monkeypatch, gateway)

    stored = asyncio.run(gateway.memory_store("text"))
    superseded = asyncio.run(gateway.memory_supersede("agent", "1", "text"))
    assert stored["metadata"] == REDACTED
    assert superseded["memory"]["metadata"] == REDACTED
    assert_clean([stored, superseded])

    mail = load(monkeypatch, "agent,emails")
    use(monkeypatch, mail, row("5", "emails", {"related_to": ["code/96", "emails/6"]}))
    thread = asyncio.run(mail.memory_thread("5"))
    assert thread["messages"][0]["metadata"] == {"related_to": ["emails/6"]}


def test_backend_superseded_errors_do_not_name_disabled_successor(monkeypatch):
    gateway = load(monkeypatch)
    for successor, expected in (("emails/97", "another memory"), ("code/3", "code/3")):
        response = httpx.Response(
            409, json={"detail": f"Memory agent/42 has already been superseded by {successor} and cannot be restored"}
        )
        with pytest.raises(HTTPException) as error:
            gateway.Backend._response(response)
        assert error.value.detail == f"Memory agent/42 has already been superseded by {expected} and cannot be restored"


def test_writes_never_carry_redacted_metadata(monkeypatch):
    gateway = load(monkeypatch)
    stored = row()
    backend = use(monkeypatch, gateway, stored)
    client = TestClient(gateway.app)

    patched = client.patch("/v1/memories/agent/42", headers=HEADERS, json={"metadata": {"project": "p"}})
    for action in ("archive", "forget", "restore"):
        response = client.post(f"/v1/memories/agent/42/{action}", headers=HEADERS, json={"reason": "r"})
        assert response.status_code == 200

    assert patched.status_code == 200
    assert len(backend.writes) == 4
    for _, payload in backend.writes:
        assert "related_to" not in payload and "related_to" not in payload["metadata"]
        assert not any(key.startswith("supersede") for key in payload["metadata"])
    assert stored["metadata"] == LINKED


@pytest.mark.parametrize("value,expected", [
    (["code/2", "emails/97", "a/b/c", {"id": 1}, 7], ["code/2", 7]),
    (["emails/97"], []),
    ('["emails/97"]', "[]"),
    ('["code/2"]', '["code/2"]'),
    ("code/2", "code/2"),
    ("emails/97", None),
    ("[not json", None),
    ({"id": "97"}, None),
    ("", ""),
])
def test_related_to_keeps_shape(monkeypatch, value, expected):
    gateway = load(monkeypatch)
    result = gateway.redact_links("agent", {"related_to": value})
    assert result == ({} if expected is None else {"related_to": expected})


def test_link_pairs(monkeypatch):
    gateway = load(monkeypatch)
    kept = {"supersedes_id": "1", "superseded_by_category": "code", "superseded_by_id": "2"}
    assert gateway.redact_links("agent", kept) == kept
    assert gateway.redact_links("agent", {"superseded_by_id": "emails/97"}) == {"superseded": True}
    assert gateway.redact_links("agent", {"supersedes_category": "emails", "supersedes_id": "98"}) == {}


def test_unrestricted_gateway_returns_metadata_unchanged(monkeypatch):
    gateway = load(monkeypatch, "agent,emails,obsidian,documents,code")
    metadata = {**LINKED, "related_to": '["emails/97","a/b/c"]'}
    stored = row(metadata=metadata)
    use(monkeypatch, gateway, stored)

    assert gateway.redact_links("agent", stored["metadata"]) is stored["metadata"]
    assert asyncio.run(gateway.memory_get("agent", "42"))["metadata"] == metadata
    read = asyncio.run(gateway.memory_read("agent", "42", include_inactive=True))
    assert read["superseded_by"] == {"category": "emails", "id": "97"}
    detail = "Memory agent/42 has already been superseded by gone/9"
    assert gateway.redact_error_detail(detail) == detail
