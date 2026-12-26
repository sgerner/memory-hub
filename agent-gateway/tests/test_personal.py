import asyncio
import hashlib
import json
import os
import sqlite3
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient

import personal as p

TOKEN = "test" * 10
HEADER = {"Authorization": "Bearer " + TOKEN}
GRANT = {"sha256": hashlib.sha256(TOKEN.encode()).hexdigest(),
         "categories": ["agent"], "allow": ["knowledge.search", "operations.usage", "operations.feedback"]}


@pytest.fixture
def client(tmp_path, monkeypatch):
    import importlib
    importlib.reload(p)
    monkeypatch.setattr(p, "STATE", tmp_path)
    monkeypatch.setattr(p, "POLICY", tmp_path / "agents.json")
    p.POLICY.write_text(json.dumps({"one": GRANT}))
    with TestClient(p.app, base_url="http://localhost:3122", headers=HEADER) as c:
        yield c


def rpc(client, method, **params):
    result = client.post("/mcp", json={"jsonrpc": "2.0", "method": method, "params": params, "id": 1},
                         headers={"Accept": "application/json, text/event-stream"})
    return result.json()["result"]


def test_mcp(client):
    tools = rpc(client, "tools/list")["tools"]
    assert {t["name"] for t in tools} == {"knowledge", "operations"}
    assert tools[0]["inputSchema"]["properties"]["action"]["enum"] == ["search"]
    assert rpc(client, "tools/call", name="mail", arguments={"action": "send"})["isError"]
    assert rpc(client, "tools/call", name="files", arguments={"action": "list"})["isError"]
    assert not rpc(client, "tools/call", name="operations", arguments={"action": "usage"})["isError"]


def test_revocation(client):
    assert client.get("/capabilities").json()["actor"] == "one"
    for data in ({}, {"one": dict(GRANT, expires=time.time()-1)}, {"a": GRANT, "b": GRANT}):
        p.POLICY.write_text(json.dumps(data))
        for path in ("/capabilities", "/mcp"):
            assert client.get(path).status_code == 401


def test_scope(client, monkeypatch):
    async def upstream(path, body):
        assert body["categories"] == ["agent"]
        assert body["compact"] and body["limit"] == 10
        return {"results": []}
    monkeypatch.setattr(p, "upstream", upstream)
    def call(action, **args):
        return client.post("/tools/knowledge", json={"action": action, "args": args})
    assert call("search", query="private", categories=["emails"], limit=20).status_code == 200
    assert call("search", query="private", category="emails").status_code == 403
    assert call("read", category="agent", id=7).status_code == 403
    assert call("send").status_code == 404
    assert client.post("/tools/operations", json={"action":"feedback","args":{"rating":"helpful"}}).is_success
    assert b"private" not in (p.STATE / "activity.sqlite").read_bytes()
    assert not p.usage("two")["activity"]
    assert len(p.usage("one")["activity"]) == 4


def test_workspace_and_history(client):
    p.POLICY.write_text(json.dumps({"one": dict(GRANT, allow=[
        "work.create", "work.get", "files.create", "files.read", "files.replace"])}))
    def call(name, action, **args):
        return rpc(client, "tools/call", name=name, arguments={"action":action, "args":args})
    f = call("files", "create", name_file="secret")
    assert f["isError"]
    def tool(name, action, args):
        return rpc(client, "tools/call", name=name, arguments={"action":action, "args":args})
    data = {"name":"memo.md","content":"test"}
    assert not tool("files", "create", data)["isError"]
    assert tool("files", "replace", data)["isError"]
    result = tool("work", "create", {"title":"test", "kind":"handoff", "idempotency_key":"example"})
    assert not result["isError"]
    assert json.loads(result["content"][0]["text"])["version"] == 1


def test_mail_scoped(client, monkeypatch):
    p.POLICY.write_text(json.dumps({"one": dict(GRANT, allow=["mail.draft","mail.send"], mailToken="limited")}))
    async def upstream(path, body, mail):
        assert path == "/v1/mail/draft" and mail == "limited"
        return {"draft_id":"saved"}
    monkeypatch.setattr(p, "upstream", upstream)
    assert client.post("/tools/mail",json={"action":"send"}).status_code == 404
    assert client.post("/tools/mail",json={"action":"draft"}).json()["draft_id"] == "saved"


def test_context(client, monkeypatch):
    p.POLICY.write_text(json.dumps({"one": dict(GRANT, allow=["knowledge.search", "focus.context"])}))
    async def search(path, body):
        assert body["categories"] == ["agent"]
        return {"partial": True, "results": [{"id": 4, "summary": "migration notes"}]}
    monkeypatch.setattr(p, "upstream", search)
    response = client.post("/tools/focus", json={"action":"context","args":{"query":"migration"}})
    assert response.json()["partial"] and response.json()["results"][0]["id"] == 4


def test_registry(client):
    p.POLICY.write_text(json.dumps({"one": dict(GRANT, allow=["atlas.ingest", "atlas.sources"])}))
    def call(action, **args):
        return client.post("/tools/atlas", json={"action":action,"args":args})
    assert call("ingest", category="calendar", id="meeting", title="Planning", text="Meet Lee").is_success
    batch_resp = call(
        "ingest",
        items=[
            dict(category="documents", id="doc-1", title="Spec", text="Batch item 1"),
            dict(category="documents", id="doc-2", title="Notes", text="Batch item 2"),
        ],
    )
    assert batch_resp.is_success
    assert batch_resp.json() == {"ingested": 2, "created": 2}
    assert call("sources", query="Lee").json()["items"][0]["id"] == "meeting"
    assert len(call("sources", category="documents").json()["items"]) == 2
    assert call("forget", category="calendar", id="meeting").status_code == 403


def test_accept_once(client):
    p.POLICY.write_text(json.dumps({"one": dict(GRANT, allow=[
        "radar.scan","radar.inbox","radar.review","work.create","work.list"])}))
    def call(action, **args):
        return client.post("/tools/radar", json={"action":action,"args":args})
    assert call("scan",items=[dict(category="emails",id="23",title="Meeting",text="I'll send the plan.")]).is_success
    ref = call("inbox").json()["items"][0]["id"]
    assert call("review",id=ref,decision="accept",direction="invalid").status_code == 422
    assert call("review",id=ref,decision="accept",revision="changed").status_code == 422
    assert call("review",id=ref,decision="accept",direction="waiting",owner="Lee",
                next_step="Verify",due_date="2027-01-01").is_success
    assert call("review",id=ref,decision="accept").status_code == 422
    tasks = client.post("/tools/work",json={"action":"list"}).json()
    assert tasks["total"] == 1
    assert tasks["items"][0]["owner"] == "Lee"
    assert tasks["items"][0]["due_date"] == "2027-01-01"


def test_optional_oauth(client, monkeypatch):
    path = "/.well-known/oauth-protected-resource"
    assert client.get(path).status_code == 404
    monkeypatch.setattr(p.oauth_bridge, "metadata", lambda: {"resource":"https://hub.example/mcp"})
    monkeypatch.setattr(p.oauth_bridge, "actor", lambda token: "one")
    headers = {"Authorization":"Bearer " + "x"*40+".abc.def"}
    assert client.get(path, headers=headers).status_code == 200
    assert client.get("/capabilities",headers=headers).json()["actor"] == "one"
    p.POLICY.write_text("{}")
    denied = client.get("/capabilities",headers=headers)
    assert denied.status_code == 401 and path in denied.headers["WWW-Authenticate"]


def test_audit_failure_preserves_result(client, monkeypatch):
    def unavailable(*args):
        raise OSError
    monkeypatch.setattr(p,"audit",unavailable)
    assert client.post("/tools/operations",json={"action":"feedback","args":{"rating":"helpful"}}).json() == {"recorded":True}


def test_audit_wal_indexes_query_plans_and_retention(client):
    db_path = p.STATE / "activity.sqlite"
    with sqlite3.connect(db_path) as db:
        mode = db.execute("PRAGMA journal_mode").fetchone()[0]
        assert mode.lower() == "wal"

        indexes = {
            row[0]
            for row in db.execute(
                "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='activity'"
            ).fetchall()
        }
        assert {"idx_activity_ts", "idx_activity_actor_ts"}.issubset(indexes)

        delete_plan = [
            row[3]
            for row in db.execute(
                "EXPLAIN QUERY PLAN DELETE FROM activity WHERE ts < unixepoch('now','-90 days')"
            ).fetchall()
        ]
        assert any("SEARCH activity USING INDEX idx_activity_ts" in step for step in delete_plan)
        assert not any("SCAN activity" in step for step in delete_plan)

        usage_plan = [
            row[3]
            for row in db.execute(
                """EXPLAIN QUERY PLAN SELECT tool, action, status, feedback, count(*) calls,
                   round(avg(ms)) mean_ms, sum(bytes) result_bytes FROM activity
                   WHERE actor=? AND ts >= unixepoch('now','-30 days')
                   GROUP BY tool,action,status,feedback ORDER BY calls DESC""",
                ("one",),
            ).fetchall()
        ]
        assert any("idx_activity_actor_ts" in step for step in usage_plan)
        assert not any("SCAN activity" in step for step in usage_plan)

        now = int(time.time())
        db.execute(
            "INSERT INTO activity VALUES (?,?,?,?,?,?,?,?)",
            (now - 91 * 86400, "one", "knowledge", "old_action", 200, 10, 50, None),
        )
        db.execute(
            "INSERT INTO activity VALUES (?,?,?,?,?,?,?,?)",
            (now - 10 * 86400, "one", "knowledge", "recent_action", 200, 15, 75, None),
        )

    # Startup already pruned this DB; the next write within the window amortizes the DELETE.
    p.audit("one", "knowledge", "search", 200, 20, 100)
    with sqlite3.connect(db_path) as db:
        actions_before = {
            row[0]
            for row in db.execute(
                "SELECT action FROM activity WHERE actor='one'"
            ).fetchall()
        }
        assert "old_action" in actions_before

    # When the prune window resets (or hits the write/time threshold), stale rows are deleted.
    p._audit_prune_state.clear()
    p.audit("one", "knowledge", "search", 200, 20, 100)

    with sqlite3.connect(db_path) as db:
        actions = {
            row[0]
            for row in db.execute(
                "SELECT action FROM activity WHERE actor='one'"
            ).fetchall()
        }
        assert "old_action" not in actions
        assert "recent_action" in actions
        assert "search" in actions

    usage_actions = {row["action"] for row in p.usage("one")["activity"]}
    assert "old_action" not in usage_actions
    assert {"recent_action", "search"}.issubset(usage_actions)


def test_audit_connection_resets_on_state_change_and_error(tmp_path, monkeypatch):
    dir_a = tmp_path / "a"
    dir_b = tmp_path / "b"
    dir_a.mkdir()
    dir_b.mkdir()
    try:
        monkeypatch.setattr(p, "STATE", dir_a)
        p.audit("one", "operations", "usage", 200, 5, 10)
        first_conn = p._audit_conn
        assert first_conn is not None
        assert p._audit_path == dir_a / "activity.sqlite"

        monkeypatch.setattr(p, "STATE", dir_b)
        p.audit("one", "operations", "usage", 200, 5, 10)
        assert p._audit_conn is not None
        assert p._audit_conn is not first_conn
        assert p._audit_path == dir_b / "activity.sqlite"

        # Closing the underlying connection triggers a sqlite3.Error on next audit,
        # which must reset the cache so subsequent calls recover cleanly.
        p._audit_conn.close()
        with pytest.raises(sqlite3.Error):
            p.audit("one", "operations", "usage", 200, 5, 10)
        assert p._audit_conn is None
        assert p._audit_path is None

        p.audit("one", "operations", "usage", 200, 5, 10)
        assert p._audit_conn is not None
    finally:
        p._close_audit()


def test_policy_cache_off_loop_and_reuses_request_identity(tmp_path, monkeypatch):
    import importlib
    importlib.reload(p)
    monkeypatch.setattr(p, "STATE", tmp_path)
    monkeypatch.setattr(p, "POLICY", tmp_path / "agents.json")
    p.POLICY.write_text(json.dumps({"one": GRANT}))

    counts = {"loop_reads": 0, "total_reads": 0, "loop_stats": 0, "total_stats": 0}
    orig_read_text = Path.read_text
    orig_stat = Path.stat

    async def exercise():
        loop_thread = threading.get_ident()

        def tracked_stat(self, *args, **kwargs):
            if self == p.POLICY:
                counts["total_stats"] += 1
                if threading.get_ident() == loop_thread:
                    counts["loop_stats"] += 1
            return orig_stat(self, *args, **kwargs)

        def tracked_read_text(self, *args, **kwargs):
            if self == p.POLICY:
                counts["total_reads"] += 1
                if threading.get_ident() == loop_thread:
                    counts["loop_reads"] += 1
            return orig_read_text(self, *args, **kwargs)

        monkeypatch.setattr(Path, "stat", tracked_stat)
        monkeypatch.setattr(Path, "read_text", tracked_read_text)

        async with p.lifespan(p.app):
            transport = httpx.ASGITransport(app=p.app)
            async with httpx.AsyncClient(
                transport=transport, base_url="http://localhost:3122", headers=HEADER
            ) as ac:
                mcp_headers = {"Accept": "application/json, text/event-stream"}
                responses = [
                    await ac.get("/capabilities"),
                    await ac.get("/capabilities"),
                    await ac.post("/tools/operations", json={"action": "feedback", "args": {"rating": "helpful"}}),
                    await ac.post("/tools/operations", json={"action": "feedback", "args": {"rating": "helpful"}}),
                    await ac.post("/mcp", json={"jsonrpc": "2.0", "method": "tools/list", "params": {}, "id": 1}, headers=mcp_headers),
                    await ac.post("/mcp", json={"jsonrpc": "2.0", "method": "tools/list", "params": {}, "id": 2}, headers=mcp_headers),
                    await ac.post("/mcp", json={"jsonrpc": "2.0", "method": "tools/call", "params": {"name": "operations", "arguments": {"action": "feedback", "args": {"rating": "helpful"}}}, "id": 3}, headers=mcp_headers),
                ]
                for resp in responses:
                    assert resp.status_code == 200
                    assert resp.headers["Cache-Control"] == "private, no-store"
                assert responses[0].json()["actor"] == "one"
                assert responses[2].json() == {"recorded": True}
                assert not responses[6].json()["result"]["isError"]
                return len(responses)

    total_requests = asyncio.run(exercise())
    assert counts["loop_reads"] == 0
    assert counts["loop_stats"] == 0
    assert counts["total_reads"] == 1
    assert counts["total_stats"] == total_requests


def test_policy_cache_invalidation_and_edge_cases(client, tmp_path, monkeypatch):
    # Warm cache
    assert client.get("/capabilities").json()["actor"] == "one"
    assert p._policy_cache_data is not None

    # 1. In-place write invalidates immediately
    updated = dict(GRANT, allow=["operations.usage"])
    p.POLICY.write_text(json.dumps({"one": updated}))
    tools = client.get("/capabilities").json()["tools"]
    assert [t["name"] for t in tools] == ["operations"]

    # 2. Atomic os.replace invalidates immediately
    staged = tmp_path / "agents.json.tmp"
    staged.write_text(json.dumps({"renamed": GRANT}))
    os.replace(staged, p.POLICY)
    assert client.get("/capabilities").json()["actor"] == "renamed"

    # 3. Monkeypatching p.POLICY invalidates immediately
    alt_policy = tmp_path / "alt-agents.json"
    alt_policy.write_text(json.dumps({"alt": GRANT}))
    monkeypatch.setattr(p, "POLICY", alt_policy)
    assert client.get("/capabilities").json()["actor"] == "alt"

    # 4. Token expiry is checked on every cache hit without touching the file
    now = time.time()
    alt_policy.write_text(json.dumps({"expiring": dict(GRANT, expires=now + 10)}))
    monkeypatch.setattr(p.time, "time", lambda: now)
    assert client.get("/capabilities").json()["actor"] == "expiring"
    reads = 0
    orig_read_text = Path.read_text

    def count_reads(self, *args, **kwargs):
        nonlocal reads
        if self == alt_policy:
            reads += 1
        return orig_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", count_reads)
    monkeypatch.setattr(p.time, "time", lambda: now + 20)
    assert client.get("/capabilities").status_code == 401
    assert reads == 0
    monkeypatch.setattr(Path, "read_text", orig_read_text)
    monkeypatch.setattr(p.time, "time", time.time)

    # 5. Duplicate sha256 rejection stays ahead of oauth_actor fallback
    jwt_like = "x" * 40 + ".abc.def"
    jwt_grant = dict(GRANT, sha256=hashlib.sha256(jwt_like.encode()).hexdigest())
    alt_policy.write_text(json.dumps({"a": jwt_grant, "b": jwt_grant}))
    monkeypatch.setattr(p.oauth_bridge, "metadata", lambda: {"resource": "https://hub.example/mcp"})
    monkeypatch.setattr(p.oauth_bridge, "actor", lambda token: "a")
    dup_resp = client.get("/capabilities", headers={"Authorization": "Bearer " + jwt_like})
    assert dup_resp.status_code == 401
    assert "/.well-known/oauth-protected-resource" in dup_resp.headers["WWW-Authenticate"]
    monkeypatch.setattr(p.oauth_bridge, "metadata", lambda: None)

    # 6. Missing file, invalid JSON, and malformed entries clear cache and fail closed with 503
    alt_policy.unlink()
    missing = client.get("/capabilities")
    assert missing.status_code == 503
    assert missing.json() == {"detail": "Policy unavailable"}
    assert p._policy_cache_key is None and p._policy_cache_data is None

    for bad_content in (
        "{not valid json",
        "[]",
        json.dumps({"one": {"allow": ["operations.usage"]}}),
        json.dumps({"one": {"sha256": GRANT["sha256"]}}),
    ):
        alt_policy.write_text(bad_content)
        bad = client.get("/capabilities")
        assert bad.status_code == 503
        assert bad.json() == {"detail": "Policy unavailable"}
        assert p._policy_cache_key is None and p._policy_cache_data is None

    # Recovery after restoring valid policy
    alt_policy.write_text(json.dumps({"one": GRANT}))
    assert client.get("/capabilities").json()["actor"] == "one"

    # 7. Direct identity() caller fallback without request.state.identity
    direct_req = SimpleNamespace(headers={"authorization": "Bearer " + TOKEN}, state=SimpleNamespace())
    assert p.identity(direct_req) == ("one", GRANT)


def test_min_score_forwarding_validation_and_focus_context(client, monkeypatch):
    p.POLICY.write_text(json.dumps({"one": dict(GRANT, allow=["knowledge.search", "focus.context"])}))
    captured = []

    async def fake_upstream(path, body):
        captured.append((path, body))
        results = [
            {"id": "hi", "summary": "quarterly budget plan", "score": 0.85},
            {"id": "lo", "summary": "unrelated recipe note", "score": 0.25},
        ]
        cutoff = body.get("min_score")
        if cutoff is not None and cutoff > 0.0:
            results = [r for r in results if r["score"] >= cutoff]
        return {"results": results}

    monkeypatch.setattr(p, "upstream", fake_upstream)

    # 1. knowledge.search omits min_score when unset and forwards valid min_score
    r_default = client.post("/tools/knowledge", json={"action": "search", "args": {"query": "budget"}})
    assert r_default.status_code == 200
    assert "min_score" not in captured[-1][1]

    r_cutoff = client.post("/tools/knowledge", json={"action": "search", "args": {"query": "budget", "min_score": 0.6}})
    assert r_cutoff.status_code == 200
    assert captured[-1][0] == "/v1/recall"
    assert captured[-1][1]["min_score"] == 0.6
    assert [r["id"] for r in r_cutoff.json()["results"]] == ["hi"]

    # 2. Invalid min_score values rejected with HTTP 422 on both knowledge.search and focus.context
    for bad in (-0.1, 1.1, "0.5", "bad", True, False):
        assert client.post(
            "/tools/knowledge",
            json={"action": "search", "args": {"query": "budget", "min_score": bad}},
        ).status_code == 422
        assert client.post(
            "/tools/focus",
            json={"action": "context", "args": {"query": "budget", "min_score": bad}},
        ).status_code == 422

    # 3. focus.context with semantic=True forwards min_score to filter before depth/budget selection
    r_sem = client.post(
        "/tools/focus",
        json={"action": "context", "args": {"query": "unrelated words", "semantic": True, "min_score": 0.6}},
    )
    assert r_sem.status_code == 200
    assert captured[-1][1]["min_score"] == 0.6
    assert [r["id"] for r in r_sem.json()["results"]] == ["hi"]

    # 4. focus.context without semantic=True preserves lexical filtering
    r_lex = client.post(
        "/tools/focus",
        json={"action": "context", "args": {"query": "unrelated words"}},
    )
    assert r_lex.status_code == 200
    assert "min_score" not in captured[-1][1]
    assert [r["id"] for r in r_lex.json()["results"]] == ["lo"]


def test_explain_mode_knowledge_search_and_focus_context(client, monkeypatch):
    p.POLICY.write_text(json.dumps({"one": dict(GRANT, allow=["knowledge.search", "focus.context"])}))
    captured = []

    async def fake_upstream(path, body):
        captured.append((path, dict(body)))
        base_hits = [
            {"category": "agent", "id": "h1", "summary": "secretquery migration plan alpha"},
            {"category": "agent", "id": "h2", "summary": "unrelated culinary memo"},
            {"category": "agent", "id": "h3", "summary": "secretquery migration plan beta"},
            {"category": "agent", "id": "h4", "summary": "secretquery migration plan gamma"},
        ]
        if body.get("explain") is True:
            hits = [
                dict(h, explanation={"score": 0.9 - idx * 0.1, "signal": "secret_signal", "padding": "p" * 400})
                for idx, h in enumerate(base_hits)
            ]
            return {
                "results": hits,
                "searched_categories": ["agent"],
                "explanation": {
                    "scope": {"categories": ["agent"], "limit": body["limit"]},
                    "dropped": {"inactive": 1, "below_min_score": 0, "limit_trimmed": 0},
                },
            }
        return {"results": base_hits, "searched_categories": ["agent"]}

    monkeypatch.setattr(p, "upstream", fake_upstream)

    # 1. knowledge.search omits explain when unset or false, forwards when true.
    r_default = client.post("/tools/knowledge", json={"action": "search", "args": {"query": "secretquery"}})
    assert r_default.status_code == 200
    assert "explain" not in captured[-1][1]
    assert "explanation" not in r_default.json()

    r_false = client.post("/tools/knowledge", json={"action": "search", "args": {"query": "secretquery", "explain": False}})
    assert r_false.status_code == 200
    assert "explain" not in captured[-1][1]
    assert "explanation" not in r_false.json()

    r_true = client.post("/tools/knowledge", json={"action": "search", "args": {"query": "secretquery", "explain": True}})
    assert r_true.status_code == 200
    assert captured[-1][0] == "/v1/recall"
    assert captured[-1][1]["explain"] is True
    payload_true = r_true.json()
    assert payload_true["explanation"]["dropped"]["inactive"] == 1
    assert all(isinstance(h.get("explanation"), dict) for h in payload_true["results"])

    # 2. Non-boolean explain values rejected with HTTP 422 on both knowledge.search and focus.context.
    for bad in ("true", "false", 1, 0, [], {}):
        assert client.post(
            "/tools/knowledge",
            json={"action": "search", "args": {"query": "secretquery", "explain": bad}},
        ).status_code == 422
        assert client.post(
            "/tools/focus",
            json={"action": "context", "args": {"query": "secretquery", "explain": bad}},
        ).status_code == 422

    # 3. focus.context without explain returns default shape with no explanation key.
    f_plain = client.post(
        "/tools/focus",
        json={"action": "context", "args": {"query": "secretquery", "session": "s-plain", "depth": 1, "budget": 200}},
    )
    assert f_plain.status_code == 200
    assert "explain" not in captured[-1][1]
    plain_json = f_plain.json()
    assert "explanation" not in plain_json
    assert [h["id"] for h in plain_json["results"]] == ["h1"]

    # 4. focus.context with explain=True returns merged upstream + focus explanation
    #    with identical selected hit IDs, bytes, and depth.
    f_exp = client.post(
        "/tools/focus",
        json={"action": "context", "args": {"query": "secretquery", "session": "s-exp", "depth": 1, "budget": 200, "explain": True}},
    )
    assert f_exp.status_code == 200
    assert captured[-1][1]["explain"] is True
    exp_json = f_exp.json()
    assert [h["id"] for h in exp_json["results"]] == [h["id"] for h in plain_json["results"]]
    assert exp_json["bytes"] == plain_json["bytes"]
    assert exp_json["depth"] == plain_json["depth"]
    assert exp_json["results"][0]["explanation"]["signal"] == "secret_signal"
    assert exp_json["explanation"]["dropped"]["inactive"] == 1
    assert exp_json["explanation"]["scope"]["limit"] == 3
    assert exp_json["explanation"]["focus"] == {
        "candidates": 4,
        "selected": 1,
        "depth": 1,
        "depth_cap": 1,
        "budget_bytes": 200,
        "used_bytes": plain_json["bytes"],
        "semantic": False,
        "rating_adjusted": False,
        "dropped": {
            "depth_cap": 3,
            "lexical_mismatch": 0,
            "byte_budget": 0,
            "session_dedup": 0,
        },
    }

    # Repeat same session with explain=True to confirm session_dedup and lexical_mismatch counts.
    f_exp_2 = client.post(
        "/tools/focus",
        json={"action": "context", "args": {"query": "secretquery", "session": "s-exp", "depth": 1, "budget": 200, "explain": True}},
    )
    assert f_exp_2.status_code == 200
    exp2_json = f_exp_2.json()
    assert [h["id"] for h in exp2_json["results"]] == ["h3"]
    assert exp2_json["explanation"]["focus"]["dropped"] == {
        "depth_cap": 1,
        "lexical_mismatch": 1,
        "byte_budget": 0,
        "session_dedup": 1,
    }

    # 5. MCP tool descriptions document explain?:bool and semantic?:bool.
    tools = {t["name"]: t["description"] for t in rpc(client, "tools/list")["tools"]}
    assert "explain?:bool" in tools["focus"]
    assert "semantic?:bool" in tools["focus"]
    assert "explain?:bool" in tools["knowledge"]

    # 6. Zero query text or explanation payloads persisted in activity.sqlite or focus.sqlite.
    for db_name in ("activity.sqlite", "focus.sqlite"):
        raw = (p.STATE / db_name).read_bytes()
        assert b"secretquery" not in raw
        assert b"secret_signal" not in raw


def test_focus_short_token_queries_and_rating_isolation_via_personal_hub(client, monkeypatch):
    p.POLICY.write_text(
        json.dumps({"one": dict(GRANT, allow=["knowledge.search", "focus.context", "focus.rate"])})
    )

    async def fake_upstream(path, body):
        return {
            "results": [
                {"category": "agent", "id": "cicd-1", "summary": "CI/CD pipeline deployment steps"},
                {"category": "agent", "id": "godb-1", "summary": "Go DB connection pool limits"},
                {"category": "agent", "id": "other-1", "summary": "Unrelated dinner recipe"},
            ],
            "searched_categories": ["agent"],
        }

    monkeypatch.setattr(p, "upstream", fake_upstream)

    # Short-token query "CI/CD" returns only the matching hit with lexical_mismatch for unrelated hits.
    r_cicd = client.post(
        "/tools/focus",
        json={"action": "context", "args": {"query": "CI/CD", "explain": True}},
    )
    assert r_cicd.status_code == 200
    cicd_body = r_cicd.json()
    assert [h["id"] for h in cicd_body["results"]] == ["cicd-1"]
    assert cicd_body["depth"] == 2
    assert cicd_body["explanation"]["focus"]["dropped"]["lexical_mismatch"] == 2

    # Rate "CI/CD" as irrelevant -> reduces depth for "CI/CD", leaves "Go DB" unaffected.
    r_rate = client.post(
        "/tools/focus",
        json={"action": "rate", "args": {"id": cicd_body["id"], "rating": "irrelevant"}},
    )
    assert r_rate.status_code == 200

    r_cicd_2 = client.post(
        "/tools/focus",
        json={"action": "context", "args": {"query": "CI/CD", "explain": True}},
    )
    assert r_cicd_2.status_code == 200
    assert r_cicd_2.json()["depth"] == 1
    assert r_cicd_2.json()["explanation"]["focus"]["rating_adjusted"] is True

    r_godb = client.post(
        "/tools/focus",
        json={"action": "context", "args": {"query": "Go DB", "explain": True}},
    )
    assert r_godb.status_code == 200
    godb_body = r_godb.json()
    assert [h["id"] for h in godb_body["results"]] == ["godb-1"]
    assert godb_body["depth"] == 2
    assert godb_body["explanation"]["focus"]["rating_adjusted"] is False

    # Zero plaintext query strings persisted on disk.
    for db_name in ("activity.sqlite", "focus.sqlite"):
        raw = (p.STATE / db_name).read_bytes()
        assert b"CI/CD" not in raw
        assert b"Go DB" not in raw


def test_upstream_reuses_lifespan_client_and_closes_on_shutdown(tmp_path, monkeypatch):
    import importlib

    importlib.reload(p)
    monkeypatch.setattr(p, "STATE", tmp_path)
    monkeypatch.setattr(p, "POLICY", tmp_path / "agents.json")
    monkeypatch.setenv("MEMORY_GATEWAY_TOKEN", "gw-secret")
    p.POLICY.write_text(json.dumps({
        "one": dict(GRANT, allow=["knowledge.search", "operations.ready"]),
    }))

    created = []
    calls = []
    real_async_client = httpx.AsyncClient

    class TrackingAsyncClient(real_async_client):
        def __init__(self, *args, **kwargs):
            self.init_kwargs = kwargs
            created.append(self)
            super().__init__(*args, **kwargs)

        async def request(self, method, url, *, headers=None, params=None, json=None):
            calls.append((self, method, url, headers, params, json))
            return httpx.Response(200, json={"ok": True, "results": []})

    monkeypatch.setattr(httpx, "AsyncClient", TrackingAsyncClient)

    with TestClient(p.app, base_url="http://localhost:3122", headers=HEADER) as c:
        assert len(created) == 1
        first_client = created[0]
        assert first_client.init_kwargs["timeout"] == httpx.Timeout(connect=3.0, read=25.0, write=10.0, pool=5.0)
        assert first_client.init_kwargs["limits"] == httpx.Limits(max_connections=40, max_keepalive_connections=20)
        assert first_client.init_kwargs["trust_env"] is False
        assert not first_client.is_closed

        assert c.post("/tools/operations", json={"action": "ready", "args": {}}).status_code == 200
        assert c.post("/tools/knowledge", json={"action": "search", "args": {"query": "test"}}).status_code == 200
        assert c.post("/tools/operations", json={"action": "ready", "args": {}}).status_code == 200

        assert len(created) == 1
        assert len(calls) == 3
        assert all(call_client is first_client for call_client, *_ in calls)
        assert all(headers["Authorization"] == "Bearer gw-secret" for _, _, _, headers, _, _ in calls)

    assert first_client.is_closed
    assert p._upstream_client is None

    # Subsequent lifespan creates a fresh client and closes it on exit
    import contextlib

    @contextlib.asynccontextmanager
    async def noop_session_manager():
        yield

    monkeypatch.setattr(p.mcp.session_manager, "run", noop_session_manager)
    with TestClient(p.app, base_url="http://localhost:3122", headers=HEADER) as c:
        assert len(created) == 2
        second_client = created[1]
        assert second_client is not first_client
        assert not second_client.is_closed
        assert c.post("/tools/operations", json={"action": "ready", "args": {}}).status_code == 200
        assert calls[-1][0] is second_client

    assert second_client.is_closed
    assert p._upstream_client is None

    # Lazy creation outside lifespan reuses one client until closed
    async def run_lazy():
        r1 = await p.upstream("/ready")
        r2 = await p.upstream("/ready")
        assert r1["ok"] and r2["ok"]
        assert len(created) == 3
        lazy_client = created[2]
        assert lazy_client.init_kwargs["timeout"] == httpx.Timeout(connect=3.0, read=25.0, write=10.0, pool=5.0)
        assert lazy_client.init_kwargs["limits"] == httpx.Limits(max_connections=40, max_keepalive_connections=20)
        assert lazy_client.init_kwargs["trust_env"] is False
        assert calls[-2][0] is lazy_client and calls[-1][0] is lazy_client
        await p._close_upstream_client()
        assert lazy_client.is_closed
        assert p._upstream_client is None

    asyncio.run(run_lazy())


def test_upstream_pooled_client_does_not_replay_cookies_across_callers(tmp_path, monkeypatch):
    import importlib

    importlib.reload(p)
    monkeypatch.setattr(p, "STATE", tmp_path)
    monkeypatch.setattr(p, "POLICY", tmp_path / "agents.json")
    monkeypatch.setenv("MEMORY_GATEWAY_TOKEN", "gw-secret")
    p.POLICY.write_text(json.dumps({
        "one": dict(GRANT, allow=["operations.ready"]),
    }))

    seen_requests = []

    def transport_handler(request: httpx.Request) -> httpx.Response:
        seen_requests.append({k.lower(): v for k, v in request.headers.items()})
        return httpx.Response(
            200,
            headers=[
                ("Set-Cookie", "session=caller-a-secret; Path=/; HttpOnly"),
                ("Set-Cookie", "pref=caller-a; Path=/"),
            ],
            json={"ok": True},
        )

    real_async_client = httpx.AsyncClient

    def make_client(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(transport_handler)
        return real_async_client(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", make_client)

    async def run_calls():
        try:
            r1 = await p.upstream("/v1/mail/list", body={}, mail="mail-token-caller-a")
            r2 = await p.upstream("/v1/mail/list", body={}, mail="mail-token-caller-b")
            assert r1["ok"] and r2["ok"]
            assert len(seen_requests) == 2
            assert seen_requests[0]["authorization"] == "Bearer mail-token-caller-a"
            assert seen_requests[1]["authorization"] == "Bearer mail-token-caller-b"
            assert "cookie" not in seen_requests[0]
            assert "cookie" not in seen_requests[1]
            assert len(p._upstream_client.cookies) == 0
        finally:
            await p._close_upstream_client()

    asyncio.run(run_calls())







def test_outcomes_and_cold_resume(client, monkeypatch):
    p.POLICY.write_text(json.dumps({"one": dict(GRANT, allow=[
        "outcomes.list", "outcomes.brief", "outcomes.publish", "focus.check", "knowledge.read",
        "work.resume", "work.get", "work.history", "work.create", "work.update"])}))

    def call(tool, action, **args):
        return client.post("/tools/" + tool, json={"action": action, "args": args})

    assert call("outcomes", "decide", id="test").status_code == 403
    item = call("work", "create", kind="task", title="Deploy", idempotency_key="item",
                evidence_pointers=["emails:1","agent:22"], next_step="Test the backup").json()
    for n in range(1, 8):
        call("work", "update", id=item["id"], expected_version=n, next_step=f"Review {n}",
             idempotency_key=f"each-{n}").raise_for_status()
    finding = dict(key=item["id"], title="Deploy", reason="A test failed",
                   work_id=item["id"], project="hub")
    call("outcomes", "publish", feed="work", state="ok", items=[finding]).raise_for_status()
    assert call("focus", "check", project="hub").json()["total"] == 1
    resume = call("work", "resume", id=item["id"], since_version=2).json()
    assert resume["updates"][0]["title"] == "Deploy"
    assert resume["evidence"] == ["agent:22"]
    with monkeypatch.context() as scoped:
        scoped.setattr(p, "CATEGORIES", {"documents"})
        assert call("work", "resume", id=item["id"]).json()["evidence"] == []
    assert resume["changes"][-1]["version"] == 8 and resume["more_history"]
    assert resume["next_step"] == "Review 7"
    call("work", "update", id=item["id"], expected_version=8, status="done",
         idempotency_key="complete").raise_for_status()
    assert call("outcomes", "brief").json()["total"] == 0
    assert call("work", "resume", id=item["id"], since_version=10).status_code == 422
    assert "outcomes" in [t["name"] for t in rpc(client, "tools/list")["tools"]]


def test_configured_categories_custom_subset_and_memory_recall_validation(tmp_path, monkeypatch):
    import importlib
    import main as gateway_main

    monkeypatch.setenv("MEMORY_CATEGORIES", " agent , emails , , code , notes ")
    monkeypatch.delenv("MEMORY_GATEWAY_CATEGORIES", raising=False)
    importlib.reload(p)
    importlib.reload(gateway_main)
    try:
        assert p.CATEGORIES == {"agent", "emails", "code", "notes"}
        monkeypatch.setattr(p, "STATE", tmp_path)
        monkeypatch.setattr(p, "POLICY", tmp_path / "agents.json")
        grant = dict(
            GRANT,
            categories=["agent", "documents", "obsidian", "notes"],
            allow=[
                "knowledge.search",
                "knowledge.read",
                "knowledge.open",
                "knowledge.thread",
                "focus.context",
            ],
        )
        p.POLICY.write_text(json.dumps({"one": grant}))

        captured = []

        async def fake_upstream(path, body=None, mail=None, params=None):
            captured.append((path, body, params))
            if path == "/v1/recall":
                validated = gateway_main.MemoryRecall(**body)
                assert validated.categories == body["categories"]
                return {
                    "results": [
                        {
                            "category": "notes",
                            "id": "n1",
                            "summary": "custom notes roadmap",
                        }
                    ],
                    "searched_categories": body["categories"],
                }
            return {"ok": True, "path": path, "params": params}

        monkeypatch.setattr(p, "upstream", fake_upstream)

        with TestClient(p.app, base_url="http://localhost:3122", headers=HEADER) as c:
            caps = c.get("/capabilities")
            assert caps.status_code == 200
            assert caps.json()["categories"] == ["agent", "notes"]

            # Unscoped knowledge.search omits disabled legacy categories and includes custom category.
            r_all = c.post("/tools/knowledge", json={"action": "search", "args": {"query": "roadmap"}})
            assert r_all.status_code == 200
            assert captured[-1] == (
                "/v1/recall",
                {"query": "roadmap", "compact": True, "limit": 3, "categories": ["agent", "notes"]},
                None,
            )

            # Explicit custom category works for search, read, and open.
            r_notes = c.post(
                "/tools/knowledge",
                json={"action": "search", "args": {"query": "roadmap", "category": "notes"}},
            )
            assert r_notes.status_code == 200
            assert captured[-1][1]["categories"] == ["notes"]

            r_read = c.post(
                "/tools/knowledge",
                json={"action": "read", "args": {"category": "notes", "id": "n1", "limit": 5}},
            )
            assert r_read.status_code == 200
            assert captured[-1] == ("/v1/memories/notes/n1/read", None, {"limit": 5})

            r_open = c.post(
                "/tools/knowledge",
                json={"action": "open", "args": {"category": "notes", "id": "n1"}},
            )
            assert r_open.status_code == 200
            assert captured[-1] == ("/v1/memories/notes/n1/open", None, {})

            # focus.context delegates to knowledge.search and passes validated active categories.
            r_focus = c.post(
                "/tools/focus",
                json={"action": "context", "args": {"query": "roadmap"}},
            )
            assert r_focus.status_code == 200
            assert captured[-1][0] == "/v1/recall"
            assert captured[-1][1]["categories"] == ["agent", "notes"]
            assert [hit["id"] for hit in r_focus.json()["results"]] == ["n1"]

            # Disabled granted categories and ungranted enabled categories return HTTP 403 without calling upstream.
            before = len(captured)
            for req in (
                {"action": "search", "args": {"query": "roadmap", "category": "documents"}},
                {"action": "search", "args": {"query": "roadmap", "category": "obsidian"}},
                {"action": "search", "args": {"query": "roadmap", "category": "code"}},
                {"action": "read", "args": {"category": "documents", "id": "d1"}},
                {"action": "open", "args": {"category": "obsidian", "id": "o1"}},
                {"action": "thread", "args": {"id": "e1"}},
            ):
                assert c.post("/tools/knowledge", json=req).status_code == 403
            assert len(captured) == before
    finally:
        monkeypatch.delenv("MEMORY_CATEGORIES", raising=False)
        monkeypatch.delenv("MEMORY_GATEWAY_CATEGORIES", raising=False)
        importlib.reload(p)
        importlib.reload(gateway_main)


def test_gateway_categories_narrowing_and_disabled_grants(tmp_path, monkeypatch):
    import importlib
    import main as gateway_main

    monkeypatch.setenv("MEMORY_CATEGORIES", "agent,emails,code,notes")
    monkeypatch.setenv("MEMORY_GATEWAY_CATEGORIES", " agent , notes , unconfigured_cat ")
    importlib.reload(p)
    importlib.reload(gateway_main)
    try:
        assert p.CATEGORIES == {"agent", "notes"}
        monkeypatch.setattr(p, "STATE", tmp_path)
        monkeypatch.setattr(p, "POLICY", tmp_path / "agents.json")
        p.POLICY.write_text(
            json.dumps(
                {
                    "one": dict(
                        GRANT,
                        categories=["agent", "emails", "code", "notes"],
                        allow=[
                            "knowledge.search",
                            "knowledge.read",
                            "knowledge.thread",
                            "focus.context",
                        ],
                    )
                }
            )
        )

        captured = []

        async def fake_upstream(path, body=None, mail=None, params=None):
            captured.append((path, body, params))
            if path == "/v1/recall":
                validated = gateway_main.MemoryRecall(**body)
                assert validated.categories == body["categories"]
                return {"results": [{"category": "agent", "id": "a1", "summary": "gateway narrow"}]}
            return {"ok": True}

        monkeypatch.setattr(p, "upstream", fake_upstream)

        with TestClient(p.app, base_url="http://localhost:3122", headers=HEADER) as c:
            assert c.get("/capabilities").json()["categories"] == ["agent", "notes"]

            r_search = c.post("/tools/knowledge", json={"action": "search", "args": {"query": "narrow"}})
            assert r_search.status_code == 200
            assert captured[-1][1]["categories"] == ["agent", "notes"]

            r_focus = c.post("/tools/focus", json={"action": "context", "args": {"query": "narrow"}})
            assert r_focus.status_code == 200
            assert captured[-1][1]["categories"] == ["agent", "notes"]

            # Narrowed-out categories (including emails for thread) fail with 403 before upstream.
            before = len(captured)
            assert c.post(
                "/tools/knowledge",
                json={"action": "search", "args": {"query": "narrow", "category": "emails"}},
            ).status_code == 403
            assert c.post(
                "/tools/knowledge",
                json={"action": "thread", "args": {"id": "m1"}},
            ).status_code == 403
            assert len(captured) == before

            # Grant containing only disabled categories returns empty capabilities and 403 before upstream.
            p.POLICY.write_text(
                json.dumps(
                    {
                        "one": dict(
                            GRANT,
                            categories=["emails", "code", "documents"],
                            allow=[
                                "knowledge.search",
                                "knowledge.read",
                                "knowledge.thread",
                                "focus.context",
                            ],
                        )
                    }
                )
            )
            assert c.get("/capabilities").json()["categories"] == []
            assert c.post("/tools/knowledge", json={"action": "search", "args": {"query": "narrow"}}).status_code == 403
            assert c.post("/tools/knowledge", json={"action": "read", "args": {"category": "emails", "id": "m1"}}).status_code == 403
            assert c.post("/tools/knowledge", json={"action": "thread", "args": {"id": "m1"}}).status_code == 403
            assert c.post("/tools/focus", json={"action": "context", "args": {"query": "narrow"}}).status_code == 403
            assert len(captured) == before
    finally:
        monkeypatch.delenv("MEMORY_CATEGORIES", raising=False)
        monkeypatch.delenv("MEMORY_GATEWAY_CATEGORIES", raising=False)
        importlib.reload(p)
        importlib.reload(gateway_main)


def test_category_env_startup_validation_fails_fast(monkeypatch):
    import importlib

    try:
        # Empty intersection with MEMORY_GATEWAY_CATEGORIES fails fast like main.py.
        monkeypatch.setenv("MEMORY_CATEGORIES", "agent,emails,code")
        for bad_gateway_cats in ("documents,obsidian", "", " , "):
            monkeypatch.setenv("MEMORY_GATEWAY_CATEGORIES", bad_gateway_cats)
            with pytest.raises(RuntimeError, match="MEMORY_GATEWAY_CATEGORIES enables no configured categories"):
                importlib.reload(p)

        # Empty MEMORY_CATEGORIES fails fast.
        monkeypatch.delenv("MEMORY_GATEWAY_CATEGORIES", raising=False)
        for empty_cats in ("", " , "):
            monkeypatch.setenv("MEMORY_CATEGORIES", empty_cats)
            with pytest.raises(RuntimeError):
                importlib.reload(p)

        # Invalid category names fail fast.
        for invalid in ("agent,BadName", "agent,../escape", "123invalid", "agent,foo-bar"):
            monkeypatch.setenv("MEMORY_CATEGORIES", invalid)
            with pytest.raises(RuntimeError):
                importlib.reload(p)

        monkeypatch.setenv("MEMORY_CATEGORIES", "agent,emails")
        monkeypatch.setenv("MEMORY_GATEWAY_CATEGORIES", "agent,BadName")
        with pytest.raises(RuntimeError):
            importlib.reload(p)
    finally:
        monkeypatch.delenv("MEMORY_CATEGORIES", raising=False)
        monkeypatch.delenv("MEMORY_GATEWAY_CATEGORIES", raising=False)
        importlib.reload(p)


def test_focus_context_forwards_degraded_recall_flags(client, monkeypatch):
    p.POLICY.write_text(json.dumps({"one": dict(GRANT, allow=["knowledge.search", "focus.context"])}))
    upstream_payload = {}

    async def fake_upstream(path, body):
        assert path == "/v1/recall"
        return dict(upstream_payload)

    monkeypatch.setattr(p, "upstream", fake_upstream)

    upstream_payload.update({
        "results": [{"category": "agent", "id": "h1", "summary": "degraded context hit"}],
        "searched_categories": ["agent"],
        "partial": True,
        "degraded": True,
        "embedding_fallback": True,
        "failed_categories": ["emails"],
        "timed_out_categories": ["code"],
    })
    degraded = client.post(
        "/tools/focus",
        json={"action": "context", "args": {"query": "degraded context", "session": "s-deg"}},
    )
    assert degraded.status_code == 200
    body = degraded.json()
    assert body["partial"] is True
    assert body["degraded"] is True
    assert body["embedding_fallback"] is True
    assert body["failed_categories"] == ["emails"]
    assert body["timed_out_categories"] == ["code"]

    upstream_payload.clear()
    upstream_payload.update({
        "results": [{"category": "agent", "id": "h2", "summary": "healthy context hit"}],
        "searched_categories": ["agent"],
    })
    healthy = client.post(
        "/tools/focus",
        json={"action": "context", "args": {"query": "healthy context", "session": "s-ok"}},
    )
    assert healthy.status_code == 200
    healthy_body = healthy.json()
    assert "partial" not in healthy_body
    assert "degraded" not in healthy_body
    assert "embedding_fallback" not in healthy_body
    assert "failed_categories" not in healthy_body
    assert "timed_out_categories" not in healthy_body


def test_focus_context_retains_provenance_matches_from_compact_recall(client, monkeypatch):
    p.POLICY.write_text(json.dumps({"one": dict(GRANT, allow=["knowledge.search", "focus.context"])}))
    captured = []
    compact_hits = [
        {
            "category": "code",
            "id": "hit-jwt",
            "summary": "Rotate signing keys every 30 days",
            "provenance": "repo: acme/api:src/auth/jwt.py",
        },
        {
            "category": "emails",
            "id": "hit-billing",
            "summary": "Updated Q4 invoice approval workflow",
            "provenance": "from: billing-team@northwind.example",
        },
        {
            "category": "documents",
            "id": "hit-failover",
            "summary": "Primary region promotion checklist",
            "provenance": "file: docs/runbooks/failover.md",
        },
        {
            "category": "agent",
            "id": "hit-sre",
            "summary": "Raise alert threshold during maintenance windows",
            "provenance": "decision · source: slack · by: sre-oncall",
        },
    ]

    async def fake_upstream(path, body):
        assert path == "/v1/recall"
        assert body["compact"] is True
        captured.append(body)
        return {
            "results": compact_hits,
            "searched_categories": ["agent", "code", "documents", "emails"],
        }

    monkeypatch.setattr(p, "upstream", fake_upstream)

    expected_matches = [
        ("jwt.py", ["hit-jwt"]),
        ("acme/api", ["hit-jwt"]),
        ("billing-team@northwind.example", ["hit-billing"]),
        ("failover.md", ["hit-failover"]),
        ("sre-oncall", ["hit-sre"]),
    ]
    for query, expected_ids in expected_matches:
        resp = client.post(
            "/tools/focus",
            json={"action": "context", "args": {"query": query, "explain": True}},
        )
        assert resp.status_code == 200
        data = resp.json()
        assert [h["id"] for h in data["results"]] == expected_ids, f"Failed for query={query!r}"
        assert data["explanation"]["focus"]["dropped"]["lexical_mismatch"] == len(compact_hits) - len(expected_ids)

    # Label-only and unrelated queries drop all compact hits as lexical_mismatch.
    for query in ("repo", "file", "source", "grocery list"):
        resp = client.post(
            "/tools/focus",
            json={"action": "context", "args": {"query": query, "explain": True}},
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["results"] == [], f"Unexpected match for query={query!r}"
        assert data["explanation"]["focus"]["dropped"]["lexical_mismatch"] == len(compact_hits)

    assert len(captured) == len(expected_matches) + 4

    # Privacy invariant: no plaintext provenance or query terms persisted in SQLite.
    for db_name in ("activity.sqlite", "focus.sqlite"):
        raw = (p.STATE / db_name).read_bytes()
        for secret in (
            b"acme/api",
            b"jwt.py",
            b"billing-team@northwind.example",
            b"failover.md",
            b"sre-oncall",
        ):
            assert secret not in raw

