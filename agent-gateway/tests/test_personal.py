import hashlib
import json
import sqlite3
import time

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
    assert call("sources", query="Lee").json()["items"][0]["id"] == "meeting"
    assert call("forget", category="calendar", id="meeting").status_code == 403


def test_accept_once(client):
    p.POLICY.write_text(json.dumps({"one": dict(GRANT, allow=[
        "radar.scan","radar.inbox","radar.review","work.create","work.list"])}))
    def call(action, **args):
        return client.post("/tools/radar", json={"action":action,"args":args})
    assert call("scan",items=[dict(category="emails",id="23",title="Meeting",text="I'll send the plan.")]).is_success
    ref = call("inbox").json()["items"][0]["id"]
    assert call("review",id=ref,decision="accept").is_success
    assert call("review",id=ref,decision="accept").status_code == 422
    assert client.post("/tools/work",json={"action":"list"}).json()["total"] == 1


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

