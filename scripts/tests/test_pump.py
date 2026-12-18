import runpy
from pathlib import Path
import json
import subprocess
import pytest


def test_delivery(monkeypatch):
    pump = runpy.run_path(str(Path(__file__).parents[1] / "hub-pump.py"))
    env = pump["process"].__globals__
    written, calls, selects = [], [], []
    events = [
        dict(category="agent", source_id=i, revision=i, historical=i == 1)
        for i in range(1, 5)
    ]

    def sql(statement):
        if "hub_pending p" in statement:
            return list(map(json.dumps, events))
        if "pg_attribute" in statement:
            return ["created_at", "lifecycle_status"]
        if "FROM memory_agent" in statement:
            selects.append(statement)
            assert "WHERE id IN (1,2,3,4)" in statement
            return [
                json.dumps(
                    dict(
                        id=i,
                        body="title",
                        meta=dict(created_at="1700000000", lifecycle_status=None),
                    )
                )
                for i in (1, 2, 4)
            ]
        written.append(statement)
        return []

    def fake_call(tool, action, **args):
        if args.get("id") == "4":
            raise pump["HubError"]("Upstream HTTP 503", status=503)
        calls.append((tool, action))

    monkeypatch.setitem(env, "sql", sql)
    monkeypatch.setitem(env, "call", fake_call)
    assert pump["process"](10) == {"processed": 4, "failed": 1}
    assert len(selects) == 1
    assert calls == [
        ("atlas", "ingest"),
        ("atlas", "ingest"),
        ("radar", "scan"),
        ("radar", "forget"),
        ("atlas", "forget"),
    ]
    assert written == [
        "DELETE FROM hub_pending WHERE revision IN (1,2,3)",
        "UPDATE hub_pending SET attempts=attempts+1, due=now()+interval '1 minute' * (1 << least(attempts,10)) WHERE revision IN (4)",
    ]


def test_sql_preserves_unicode_separators(monkeypatch):
    pump = runpy.run_path(str(Path(__file__).parents[1] / "hub-pump.py"))
    row = json.dumps({"body": "One\u2028Two\u2029Three"}, ensure_ascii=False)
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **kw: subprocess.CompletedProcess([], 0, row + "\n"),
    )
    assert pump["sql"]("select") == [row]


def test_research_isolates_failures(monkeypatch):
    pump = runpy.run_path(str(Path(__file__).parents[1] / "hub-pump.py"))

    def call(tool, action, **args):
        if action == "research":
            return {"due": [dict(id=i, query=str(i)) for i in range(3)]}
        if action == "search":
            if args["query"] == "0":
                raise subprocess.CalledProcessError(1, "search")
            if args["query"] == "1":
                return {"partial": True}
            return {"results": [dict(id="1", category="emails", summary="ok\vtest")]}
        assert args["items"][0]["text"] == "ok test" and args["subscription_id"] == 2

    monkeypatch.setitem(pump["research"].__globals__, "call", call)
    assert pump["research"]() == 1


def test_old_mail_is_not_new_work(tmp_path, monkeypatch):

    monkeypatch.syspath_prepend(str(Path(__file__).parents[2] / "agent-gateway"))
    import atlas, radar

    pump = runpy.run_path(str(Path(__file__).parents[1] / "hub-pump.py"))
    env = pump["deliver"].__globals__
    calls = []
    row = dict(
        body="I'll review the draft.",
        meta=dict(
            date="2006-04-03 14:30:00", created_at="1797000000", lifecycle_status=None
        ),
    )
    monkeypatch.setitem(env, "sql", lambda q: [json.dumps(row)])
    monkeypatch.setitem(env, "columns", lambda _: "date")
    monkeypatch.setitem(
        env, "call", lambda tool, action, **args: calls.append((tool, args))
    )
    pump["deliver"](dict(category="emails", source_id=8))
    assert len(calls) == 1 and calls[0][1]["occurred_at"].startswith("2006")
    state = tmp_path / "state"
    state.mkdir()
    item = dict(calls[0][1], occurred_at="2026-03-03")
    atlas.ingest_batch(state / "atlas.sqlite", "operator", [item])
    radar.run(state / "radar.sqlite", "operator", "scan", dict(items=[item]))
    monkeypatch.setitem(env, "sql", lambda q: [json.dumps([8, row["meta"]["date"]])])
    pump["repair_dates"](tmp_path)
    assert not radar.run(state / "radar.sqlite", "operator", "inbox", {})["items"]
    assert atlas.run(state / "atlas.sqlite", "operator", "sources", {})["items"][0][
        "occurred_at"
    ].startswith("2006")


def test_columns_uses_to_regclass_for_missing_table(monkeypatch):
    pump = runpy.run_path(str(Path(__file__).parents[1] / "hub-pump.py"))
    env = pump["main"].__globals__
    queries = []

    def fake_sql(statement):
        queries.append(statement)
        return []

    monkeypatch.setitem(env, "sql", fake_sql)
    cols = pump["columns"]("code")
    assert "to_regclass('memory_code')" in queries[0]
    assert "::regclass" not in queries[0]
    assert "NULL AS date" in cols
    assert "NULL AS lifecycle_status" in cols


def test_install_seed_partial_schema(tmp_path, monkeypatch):
    pump = runpy.run_path(str(Path(__file__).parents[1] / "hub-pump.py"))
    env = pump["main"].__globals__
    queries = []

    def fake_sql(statement):
        queries.append(statement)
        if "to_regclass('memory_emails') IS NOT NULL" in statement:
            return ["1"]
        if "to_regclass('memory_" in statement and "IS NOT NULL" in statement:
            return []
        if "pg_attribute" in statement:
            if "memory_emails" in statement:
                return ["id", "document", "created_at", "updated_at"]
            return []
        return []

    monkeypatch.setitem(env, "sql", fake_sql)
    monkeypatch.setenv("HUB_HOME", str(tmp_path))
    monkeypatch.setattr(
        "sys.argv", ["hub-pump.py", "--install", "--seed", "100", "--limit", "0"]
    )
    pump["main"]()

    assert any("CREATE OR REPLACE FUNCTION hub_notify()" in q for q in queries)
    assert any("CREATE OR REPLACE FUNCTION hub_notify_update()" in q for q in queries)
    inserts = [q for q in queries if q.lstrip().startswith("INSERT INTO hub_pending")]
    assert len(inserts) == 1
    assert "FROM memory_emails" in inserts[0]
    assert "lifecycle_status" not in inserts[0]


def test_repair_dates_guards_missing_schema_and_atlas(tmp_path, monkeypatch, capsys):
    # Missing atlas.sqlite returns cleanly without querying Postgres or creating the file.
    pump = runpy.run_path(str(Path(__file__).parents[1] / "hub-pump.py"))
    env = pump["repair_dates"].__globals__
    queries = []
    monkeypatch.setitem(env, "sql", lambda q: queries.append(q) or [])
    pump["repair_dates"](tmp_path)
    assert capsys.readouterr().out.strip() == "Corrected email dates 0"
    assert not (tmp_path / "state" / "atlas.sqlite").exists()
    assert not queries

    # Existing atlas.sqlite but missing memory_emails table (or missing date column).
    state = tmp_path / "state"
    state.mkdir()
    (state / "atlas.sqlite").write_bytes(b"")

    for found_cols in ([], ["id", "document", "created_at", "updated_at"]):
        pump = runpy.run_path(str(Path(__file__).parents[1] / "hub-pump.py"))
        env = pump["repair_dates"].__globals__
        queries = []

        def fake_sql(q, cols=found_cols):
            queries.append(q)
            if "pg_attribute" in q:
                return cols
            raise AssertionError(f"Unexpected query: {q}")

        monkeypatch.setitem(env, "sql", fake_sql)
        monkeypatch.setenv("HUB_HOME", str(tmp_path))
        monkeypatch.setattr(
            "sys.argv", ["hub-pump.py", "--repair-dates", "--limit", "0"]
        )
        pump["main"]()
        assert capsys.readouterr().out.strip() == "Corrected email dates 0"
        assert len(queries) == 1 and "to_regclass('memory_emails')" in queries[0]


def test_call_uses_inprocess_hub_client(monkeypatch):
    pump = runpy.run_path(str(Path(__file__).parents[1] / "hub-pump.py"))
    agent = pump["_AGENT"]
    created = []
    requests = []

    class FakeClient:
        def __init__(self, base_url, token):
            self.base_url = base_url
            self.token = token
            created.append(self)

        def call_tool(self, tool, action, args):
            requests.append((self, tool, action, args))
            return {"ok": True, "tool": tool, "action": action}

    monkeypatch.setattr(agent, "HubClient", FakeClient)
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("unexpected subprocess")),
    )
    monkeypatch.setenv("HUB_AGENT_URL", "http://127.0.0.1:3122")
    monkeypatch.setenv("HUB_AGENT_TOKEN", "secret-token")

    r1 = pump["call"]("atlas", "ingest", id="1")
    r2 = pump["call"]("radar", "scan", items=[])
    assert r1 == {"ok": True, "tool": "atlas", "action": "ingest"}
    assert r2 == {"ok": True, "tool": "radar", "action": "scan"}
    assert len(created) == 1
    assert created[0].base_url == "http://127.0.0.1:3122"
    assert created[0].token == "secret-token"
    assert requests[0][0] is requests[1][0]

    monkeypatch.setenv("HUB_AGENT_TOKEN", "bad token with space")
    try:
        pump["call"]("atlas", "ingest", id="2")
    except pump["HubError"]:
        pass
    else:
        raise AssertionError("Expected HubError for invalid HUB_AGENT_TOKEN")


def test_research_catches_hub_error(monkeypatch):
    pump = runpy.run_path(str(Path(__file__).parents[1] / "hub-pump.py"))

    def call(tool, action, **args):
        if action == "research":
            return {"due": [dict(id=1, query="fail"), dict(id=2, query="ok")]}
        if action == "search":
            if args["query"] == "fail":
                raise pump["HubError"]("Upstream unavailable")
            return {"results": [dict(id="9", category="agent", summary="note")]}
        return {}

    monkeypatch.setitem(pump["research"].__globals__, "call", call)
    assert pump["research"]() == 1


def test_process_batch_fallback_and_invalid_event_isolation(monkeypatch):
    pump = runpy.run_path(str(Path(__file__).parents[1] / "hub-pump.py"))
    env = pump["process"].__globals__
    written, calls, selects = [], [], []
    events = [
        dict(category="agent", source_id=1, revision=10, historical=True),
        dict(category="agent", source_id=2, revision=11, historical=True),
        dict(category="unknown", source_id=3, revision=12, historical=True),
        dict(category="emails", source_id="bad-id", revision=13, historical=True),
        dict(category="emails", source_id=5, revision=14, historical=True),
    ]

    def sql(statement):
        if "hub_pending p" in statement:
            return list(map(json.dumps, events))
        if "pg_attribute" in statement:
            return ["created_at", "date", "lifecycle_status"]
        if "FROM memory_agent" in statement:
            selects.append(statement)
            if "WHERE id IN (" in statement:
                raise subprocess.CalledProcessError(1, "psql")
            if "WHERE id=2" in statement:
                raise subprocess.CalledProcessError(1, "psql")
            return [
                json.dumps(
                    dict(
                        body="agent-1",
                        meta=dict(created_at="1700000000", lifecycle_status=None),
                    )
                )
            ]
        if "FROM memory_emails" in statement:
            selects.append(statement)
            assert "WHERE id IN (5)" in statement
            return [
                json.dumps(
                    dict(
                        id=5,
                        body="email-5",
                        meta=dict(
                            created_at="1700000000",
                            date="2026-12-14T00:00:00Z",
                            lifecycle_status=None,
                        ),
                    )
                )
            ]
        written.append(statement)
        return []

    monkeypatch.setitem(env, "sql", sql)
    monkeypatch.setitem(
        env, "call", lambda tool, action, **args: calls.append((tool, action, args["id"]))
    )

    assert pump["process"](10) == {"processed": 5, "failed": 3}
    assert calls == [("atlas", "ingest", "1"), ("atlas", "ingest", "5")]
    assert any("FROM memory_agent" in q and "WHERE id IN (1,2)" in q for q in selects)
    assert any("FROM memory_agent" in q and "WHERE id=1" in q for q in selects)
    assert any("FROM memory_agent" in q and "WHERE id=2" in q for q in selects)
    assert written == [
        "DELETE FROM hub_pending WHERE revision IN (10,14)",
        "UPDATE hub_pending SET attempts=attempts+1, due=now()+interval '1 minute' * (1 << least(attempts,10)) WHERE revision IN (11,12,13)",
    ]


def test_history_batches_inactive_updates(tmp_path, monkeypatch):
    pump = runpy.run_path(str(Path(__file__).parents[1] / "hub-pump.py"))
    env = pump["history"].__globals__
    state = tmp_path / "state"
    state.mkdir()
    written = []

    rows = [
        dict(revision=1, id=None, body=None, meta=dict(created_at=None, lifecycle_status=None)),
        dict(revision=2, id=20, body="old", meta=dict(created_at="2026-01-01", lifecycle_status="archived")),
        dict(revision=3, id=30, body="live", meta=dict(created_at="2026-01-01", lifecycle_status="active")),
        dict(revision=4, id=40, body="live2", meta=dict(created_at="2026-01-02", lifecycle_status=None)),
    ]

    def sql(statement):
        if "SELECT 1 FROM hub_pending WHERE category='agent'" in statement:
            return ["1"]
        if "SELECT 1 FROM hub_pending" in statement:
            return []
        if "pg_attribute" in statement:
            return ["created_at", "lifecycle_status"]
        if "LEFT JOIN memory_agent" in statement:
            return [json.dumps(r) for r in rows]
        written.append(statement)
        return []

    monkeypatch.setitem(env, "sql", sql)
    assert pump["history"](tmp_path, 100) == 2
    assert written == [
        "UPDATE hub_pending SET historical=false WHERE revision IN (1,2)",
        "DELETE FROM hub_pending WHERE historical AND revision IN (3,4)",
    ]


def test_history_demotes_failed_batch_and_process_isolates_poison_row(
    tmp_path, monkeypatch, capsys
):
    monkeypatch.syspath_prepend(str(Path(__file__).parents[2] / "agent-gateway"))
    import atlas

    pump = runpy.run_path(str(Path(__file__).parents[1] / "hub-pump.py"))
    env = pump["history"].__globals__
    state = tmp_path / "state"
    state.mkdir()

    pending = [
        dict(category="agent", source_id=10, revision=1, historical=True, attempts=0),
        dict(category="agent", source_id=20, revision=2, historical=True, attempts=0),
        dict(category="agent", source_id=30, revision=3, historical=True, attempts=0),
    ]
    memory_rows = {
        10: dict(
            id=10,
            body="healthy-1",
            meta=dict(created_at="2026-01-01T00:00:00Z", lifecycle_status="active"),
        ),
        20: dict(
            id=20,
            body="poison-row",
            meta=dict(created_at="not-a-timestamp", lifecycle_status="active"),
        ),
        30: dict(
            id=30,
            body="healthy-later",
            meta=dict(created_at="2026-01-02T00:00:00Z", lifecycle_status="active"),
        ),
    }
    written = []

    def parse_revs(statement):
        inner = statement.split("IN (", 1)[1].split(")", 1)[0]
        return {int(r.strip()) for r in inner.split(",") if r.strip()}

    def sql(statement):
        if "SELECT 1 FROM hub_pending WHERE category='agent'" in statement:
            return (
                ["1"]
                if any(
                    r["category"] == "agent" and r["historical"] for r in pending
                )
                else []
            )
        if "SELECT 1 FROM hub_pending" in statement:
            return []
        if "pg_attribute" in statement:
            return ["created_at", "lifecycle_status"]
        if "LEFT JOIN memory_agent" in statement:
            limit = int(statement.rsplit("LIMIT ", 1)[1])
            window = sorted(
                (r for r in pending if r["category"] == "agent" and r["historical"]),
                key=lambda r: r["revision"],
            )[:limit]
            return [
                json.dumps(dict(revision=r["revision"], **memory_rows[r["source_id"]]))
                for r in window
            ]
        if "SELECT row_to_json(p) FROM hub_pending p" in statement:
            return [
                json.dumps(r)
                for r in sorted(pending, key=lambda r: r["revision"])
                if r["attempts"] == 0
            ]
        if "FROM memory_agent t WHERE id IN (" in statement:
            mids = parse_revs(statement)
            return [json.dumps(memory_rows[mid]) for mid in sorted(mids)]

        written.append(statement)
        if statement.startswith("UPDATE hub_pending SET historical=false WHERE historical AND revision IN ("):
            revs = parse_revs(statement)
            for row in pending:
                if row["historical"] and row["revision"] in revs:
                    row["historical"] = False
            return []
        if statement.startswith("DELETE FROM hub_pending WHERE historical AND revision IN ("):
            revs = parse_revs(statement)
            pending[:] = [
                row
                for row in pending
                if not (row["historical"] and row["revision"] in revs)
            ]
            return []
        if statement.startswith("DELETE FROM hub_pending WHERE revision IN ("):
            revs = parse_revs(statement)
            pending[:] = [row for row in pending if row["revision"] not in revs]
            return []
        if statement.startswith("UPDATE hub_pending SET attempts=attempts+1"):
            revs = parse_revs(statement)
            for row in pending:
                if row["revision"] in revs:
                    row["attempts"] += 1
            return []
        raise AssertionError(f"Unexpected SQL: {statement}")

    monkeypatch.setitem(env, "sql", sql)

    # First history() window (revisions 1 and 2) fails due to poison created_at on rev 2
    # and must demote both revisions to historical=false.
    assert pump["history"](tmp_path, 2) == 0
    assert "Batch deferred for individual delivery" in capsys.readouterr().err
    assert written == [
        "UPDATE hub_pending SET historical=false WHERE historical AND revision IN (1,2)",
    ]

    # Second history() call skips the demoted window and indexes revision 3.
    assert pump["history"](tmp_path, 2) == 1
    assert written[-1] == "DELETE FROM hub_pending WHERE historical AND revision IN (3)"

    # process() delivers the demoted rows individually, deleting healthy rev 1
    # and backing off only poison rev 2.
    radar_scans = []

    def fake_call(tool, action, **args):
        if tool == "atlas":
            return atlas.run(state / "atlas.sqlite", "operator", action, args)
        if tool == "radar" and action == "scan":
            radar_scans.append(args["items"])
            return {"ok": True}
        raise AssertionError(f"Unexpected call: {tool} {action}")

    monkeypatch.setitem(env, "call", fake_call)
    assert pump["process"](10) == {"processed": 2, "failed": 1}
    assert written[-2:] == [
        "DELETE FROM hub_pending WHERE revision IN (1)",
        "UPDATE hub_pending SET attempts=attempts+1, due=now()+interval '1 minute' * (1 << least(attempts,10)) WHERE revision IN (2)",
    ]
    assert len(radar_scans) == 1 and radar_scans[0][0]["id"] == "10"

    # Atlas contains both the later historical row (30) and the healthy demoted row (10).
    indexed_ids = {
        s["id"] for s in atlas.run(state / "atlas.sqlite", "operator", "sources", {})["items"]
    }
    assert indexed_ids == {"10", "30"}
    assert pending == [
        dict(category="agent", source_id=20, revision=2, historical=False, attempts=1)
    ]


def test_process_100_events_subprocess_budget(monkeypatch):
    pump = runpy.run_path(str(Path(__file__).parents[1] / "hub-pump.py"))
    agent = pump["_AGENT"]
    categories = pump["CATEGORIES"]
    events = [
        dict(
            category=categories[i % len(categories)],
            source_id=i + 1,
            revision=i + 1,
            historical=False,
        )
        for i in range(100)
    ]

    spawns = []
    http_calls = []

    def fake_transport(method, url, headers, body, timeout):
        http_calls.append((method, url))
        return 200, "application/json", b'{"ok": true}'

    monkeypatch.setattr(agent, "_urllib_transport", fake_transport)
    monkeypatch.setenv("HUB_AGENT_URL", "http://127.0.0.1:3122")
    monkeypatch.setenv("HUB_AGENT_TOKEN", "test-token")

    def fake_run(cmd, *args, **kwargs):
        spawns.append(cmd)
        assert cmd[0] == "docker"
        stmt = kwargs.get("input", "")
        if "hub_pending p" in stmt:
            return subprocess.CompletedProcess(
                cmd, 0, "\n".join(map(json.dumps, events)) + "\n"
            )
        if "pg_attribute" in stmt:
            return subprocess.CompletedProcess(
                cmd, 0, "created_at\ndate\nlifecycle_status\ntitle\n"
            )
        if "FROM memory_" in stmt:
            cat = stmt.split("FROM memory_")[1].split()[0]
            out_rows = [
                json.dumps(
                    dict(
                        id=e["source_id"],
                        body="hello",
                        meta=dict(
                            created_at="2026-01-01T00:00:00Z",
                            date="2026-12-14T00:00:00Z",
                            lifecycle_status=None,
                            title="t",
                        ),
                    )
                )
                for e in events
                if e["category"] == cat
            ]
            return subprocess.CompletedProcess(cmd, 0, "\n".join(out_rows) + "\n")
        return subprocess.CompletedProcess(cmd, 0, "")

    monkeypatch.setattr(subprocess, "run", fake_run)
    result = pump["process"](100)
    assert result == {"processed": 100, "failed": 0}
    assert len(spawns) <= 12
    assert len(http_calls) == 200


def test_main_uses_env_token_without_operator_file(tmp_path, monkeypatch, capsys):
    import os

    pump = runpy.run_path(str(Path(__file__).parents[1] / "hub-pump.py"))
    env = pump["main"].__globals__
    seen = {}

    def fake_process(limit):
        seen["limit"] = limit
        seen["token"] = os.environ.get("HUB_AGENT_TOKEN")
        seen["url"] = os.environ.get("HUB_AGENT_URL")
        return {"processed": 0, "failed": 0}

    monkeypatch.setitem(env, "reconcile_triggers", lambda: [])
    monkeypatch.setitem(env, "process", fake_process)
    monkeypatch.setitem(env, "research", lambda: 0)
    monkeypatch.setenv("HUB_HOME", str(tmp_path))
    monkeypatch.setenv("HUB_AGENT_TOKEN", "env-operator-token-value")
    monkeypatch.delenv("HUB_AGENT_URL", raising=False)
    monkeypatch.setattr("sys.argv", ["hub-pump.py", "--limit", "10"])

    pump["main"]()
    out = capsys.readouterr()
    assert seen == {
        "limit": 10,
        "token": "env-operator-token-value",
        "url": "http://127.0.0.1:3122",
    }
    assert json.loads(out.out) == {"processed": 0, "failed": 0, "monitors": 0}
    assert "env-operator-token-value" not in out.out
    assert "env-operator-token-value" not in out.err


def test_main_falls_back_to_operator_file_and_errors_when_missing(
    tmp_path, monkeypatch, capsys
):
    import os
    import pytest

    pump = runpy.run_path(str(Path(__file__).parents[1] / "hub-pump.py"))
    env = pump["main"].__globals__
    seen = {}

    def fake_process(limit):
        seen["token"] = os.environ.get("HUB_AGENT_TOKEN")
        seen["url"] = os.environ.get("HUB_AGENT_URL")
        return {"processed": 1, "failed": 0}

    monkeypatch.setitem(env, "reconcile_triggers", lambda: [])
    monkeypatch.setitem(env, "process", fake_process)
    monkeypatch.setitem(env, "research", lambda: 0)
    monkeypatch.setenv("HUB_HOME", str(tmp_path))
    monkeypatch.delenv("HUB_AGENT_TOKEN", raising=False)
    monkeypatch.delenv("HUB_AGENT_URL", raising=False)
    monkeypatch.setattr("sys.argv", ["hub-pump.py", "--limit", "10"])

    # Missing both env token and clients/operator must exit non-zero with concise stderr.
    with pytest.raises(SystemExit) as exc_info:
        pump["main"]()
    assert exc_info.value.code != 0
    captured = capsys.readouterr()
    assert "HUB_AGENT_TOKEN" in captured.err
    assert "clients/operator" in captured.err

    # Fallback to clients/operator when HUB_AGENT_TOKEN is unset.
    clients = tmp_path / "clients"
    clients.mkdir(mode=0o700)
    (clients / "operator").write_text("file-operator-token\n")
    pump["main"]()
    captured = capsys.readouterr()
    assert seen == {
        "token": "file-operator-token",
        "url": "http://127.0.0.1:3122",
    }
    assert json.loads(captured.out) == {"processed": 1, "failed": 0, "monitors": 0}
    assert "file-operator-token" not in captured.out
    assert "file-operator-token" not in captured.err


def test_main_preserves_custom_agent_url_and_defaults_when_unset(
    tmp_path, monkeypatch, capsys
):
    import os

    pump = runpy.run_path(str(Path(__file__).parents[1] / "hub-pump.py"))
    env = pump["main"].__globals__
    seen_urls = []

    def fake_process(limit):
        seen_urls.append(os.environ.get("HUB_AGENT_URL"))
        return {"processed": 0, "failed": 0}

    monkeypatch.setitem(env, "reconcile_triggers", lambda: [])
    monkeypatch.setitem(env, "process", fake_process)
    monkeypatch.setitem(env, "research", lambda: 0)
    monkeypatch.setenv("HUB_HOME", str(tmp_path))
    monkeypatch.setenv("HUB_AGENT_TOKEN", "env-token")
    monkeypatch.setattr("sys.argv", ["hub-pump.py", "--limit", "10"])

    # Custom URL is preserved.
    monkeypatch.setenv("HUB_AGENT_URL", "http://127.0.0.1:4122")
    pump["main"]()
    capsys.readouterr()

    # Blank URL falls back to default.
    monkeypatch.setenv("HUB_AGENT_URL", "   ")
    pump["main"]()
    capsys.readouterr()

    # Unset URL falls back to default.
    monkeypatch.delenv("HUB_AGENT_URL", raising=False)
    pump["main"]()
    capsys.readouterr()

    assert seen_urls == [
        "http://127.0.0.1:4122",
        "http://127.0.0.1:3122",
        "http://127.0.0.1:3122",
    ]


def test_install_reports_installed_and_skipped_tables(tmp_path, monkeypatch, capsys):
    pump = runpy.run_path(str(Path(__file__).parents[1] / "hub-pump.py"))
    env = pump["main"].__globals__
    queries = []

    def fake_sql(statement):
        queries.append(statement)
        if "to_regclass('memory_agent') IS NOT NULL" in statement:
            return ["1"]
        if "to_regclass('memory_" in statement and "IS NOT NULL" in statement:
            return []
        return []

    monkeypatch.setitem(env, "sql", fake_sql)
    monkeypatch.setenv("HUB_HOME", str(tmp_path))
    monkeypatch.setattr("sys.argv", ["hub-pump.py", "--install", "--limit", "0"])

    pump["main"]()
    out = capsys.readouterr().out
    assert "Outbox installed triggers: memory_agent" in out
    assert (
        "Outbox skipped absent tables: memory_emails, memory_documents, memory_obsidian, memory_code"
        in out
    )
    assert any("CREATE OR REPLACE FUNCTION hub_notify()" in q for q in queries)
    assert any("CREATE OR REPLACE FUNCTION hub_notify_update()" in q for q in queries)


def test_reconcile_triggers_noop_when_all_present(monkeypatch):
    pump = runpy.run_path(str(Path(__file__).parents[1] / "hub-pump.py"))
    env = pump["reconcile_triggers"].__globals__
    queries = []

    def fake_sql(statement):
        queries.append(statement)
        return []

    monkeypatch.setitem(env, "sql", fake_sql)
    assert pump["reconcile_triggers"]() == []
    assert len(queries) == 1
    assert "pg_trigger" in queries[0]
    assert "hub_notify" in queries[0]
    assert "hub_notify_update" in queries[0]
    assert "hub_change_event_update" in queries[0]
    assert "CREATE OR REPLACE TRIGGER" not in queries[0]


def test_reconcile_triggers_attaches_and_backfills_missing_table(monkeypatch, capsys):
    pump = runpy.run_path(str(Path(__file__).parents[1] / "hub-pump.py"))
    env = pump["reconcile_triggers"].__globals__
    queries = []

    def fake_sql(statement):
        queries.append(statement)
        if "FROM unnest(" in statement:
            return ["code", "documents"]
        if "pg_attribute" in statement:
            if "memory_code" in statement:
                return ["id", "document", "lifecycle_status"]
            return ["id", "document", "created_at"]
        return []

    monkeypatch.setitem(env, "sql", fake_sql)
    reconciled = pump["reconcile_triggers"]()
    captured = capsys.readouterr()

    assert reconciled == ["code", "documents"]
    assert captured.out == ""
    assert "Reconciled outbox trigger for memory_code" in captured.err
    assert "Reconciled outbox trigger for memory_documents" in captured.err

    reconcile_sqls = [q for q in queries if "CREATE OR REPLACE TRIGGER hub_change_event" in q]
    assert len(reconcile_sqls) == 2

    code_sql = reconcile_sqls[0]
    assert "SET LOCAL lock_timeout = '2s'" in code_sql
    assert "pg_trigger" in code_sql
    assert "memory_code" in code_sql
    assert "CREATE OR REPLACE TRIGGER hub_change_event AFTER INSERT OR DELETE ON %I FOR EACH ROW EXECUTE FUNCTION %I.hub_notify(%L)" in code_sql
    assert "CREATE OR REPLACE TRIGGER hub_change_event_update AFTER UPDATE ON %I REFERENCING OLD TABLE AS old_rows NEW TABLE AS new_rows FOR EACH STATEMENT EXECUTE FUNCTION %I.hub_notify_update(%L)" in code_sql
    assert "INSERT INTO hub_pending(category,source_id,historical)" in code_sql
    assert "SELECT 'code',id,true FROM memory_code WHERE lifecycle_status IS NULL OR lifecycle_status='active'" in code_sql
    assert "ON CONFLICT DO NOTHING" in code_sql

    docs_sql = reconcile_sqls[1]
    assert "memory_documents" in docs_sql
    assert "CREATE OR REPLACE TRIGGER hub_change_event AFTER INSERT OR DELETE ON %I FOR EACH ROW EXECUTE FUNCTION %I.hub_notify(%L)" in docs_sql
    assert "CREATE OR REPLACE TRIGGER hub_change_event_update AFTER UPDATE ON %I REFERENCING OLD TABLE AS old_rows NEW TABLE AS new_rows FOR EACH STATEMENT EXECUTE FUNCTION %I.hub_notify_update(%L)" in docs_sql
    assert "SELECT 'documents',id,true FROM memory_documents" in docs_sql
    assert "WHERE lifecycle_status" not in docs_sql
    assert "ON CONFLICT DO NOTHING" in docs_sql


def test_main_reconciles_triggers_before_draining(tmp_path, monkeypatch, capsys):
    pump = runpy.run_path(str(Path(__file__).parents[1] / "hub-pump.py"))
    env = pump["main"].__globals__
    order = []

    def fake_sql(statement):
        if "FROM unnest(" in statement:
            order.append("reconcile_check")
            return ["code"]
        if "pg_attribute" in statement:
            return ["id", "document", "lifecycle_status"]
        if "CREATE OR REPLACE TRIGGER hub_change_event" in statement:
            order.append("reconcile_apply_code")
            return []
        return []

    def fake_history(home, size):
        order.append("history")
        return 0

    def fake_process(limit):
        order.append("process")
        return {"processed": 0, "failed": 0}

    monkeypatch.setitem(env, "sql", fake_sql)
    monkeypatch.setitem(env, "history", fake_history)
    monkeypatch.setitem(env, "process", fake_process)
    monkeypatch.setitem(env, "research", lambda: 0)
    monkeypatch.setenv("HUB_HOME", str(tmp_path))
    monkeypatch.setenv("HUB_AGENT_TOKEN", "test-token")
    monkeypatch.setattr(
        "sys.argv", ["hub-pump.py", "--history-batches", "3", "--limit", "100"]
    )

    pump["main"]()
    captured = capsys.readouterr()
    assert order == ["reconcile_check", "reconcile_apply_code", "history", "process"]
    assert "Indexed 0" in captured.out
    assert json.loads(captured.out.splitlines()[-1]) == {
        "processed": 0,
        "failed": 0,
        "monitors": 0,
    }
    assert "Reconciled outbox trigger for memory_code" in captured.err


def test_reconcile_triggers_isolates_per_table_lock_timeout(monkeypatch, capsys):
    pump = runpy.run_path(str(Path(__file__).parents[1] / "hub-pump.py"))
    env = pump["reconcile_triggers"].__globals__
    attempted = []

    def fake_sql(statement):
        if "FROM unnest(" in statement:
            return ["code", "documents"]
        if "pg_attribute" in statement:
            return ["id", "document", "lifecycle_status"]
        if "CREATE OR REPLACE TRIGGER hub_change_event" in statement:
            if "memory_code" in statement:
                attempted.append("code")
                raise subprocess.CalledProcessError(
                    3,
                    ["docker", "exec", "-i", "memory-db", "sh", "-ec", "psql"],
                    stderr="ERROR:  canceling statement due to lock timeout\n",
                )
            if "memory_documents" in statement:
                attempted.append("documents")
                return []
        return []

    monkeypatch.setitem(env, "sql", fake_sql)
    reconciled = pump["reconcile_triggers"]()
    captured = capsys.readouterr()

    assert attempted == ["code", "documents"]
    assert reconciled == ["documents"]
    assert captured.out == ""
    assert "memory_code" in captured.err
    assert "canceling statement due to lock timeout" in captured.err
    assert "Reconciled outbox trigger for memory_code" not in captured.err
    assert "Reconciled outbox trigger for memory_documents" in captured.err


def test_reconcile_triggers_isolates_columns_lookup_failure(monkeypatch, capsys):
    pump = runpy.run_path(str(Path(__file__).parents[1] / "hub-pump.py"))
    env = pump["reconcile_triggers"].__globals__

    def fake_sql(statement):
        if "FROM unnest(" in statement:
            return ["code", "documents"]
        if "pg_attribute" in statement:
            if "memory_code" in statement:
                raise subprocess.CalledProcessError(
                    1,
                    ["docker", "exec", "-i", "memory-db", "sh", "-ec", "psql"],
                    stderr="ERROR:  relation memory_code does not exist\n",
                )
            return ["id", "document"]
        return []

    monkeypatch.setitem(env, "sql", fake_sql)
    reconciled = pump["reconcile_triggers"]()
    captured = capsys.readouterr()

    assert reconciled == ["documents"]
    assert captured.out == ""
    assert "memory_code" in captured.err
    assert "relation memory_code does not exist" in captured.err
    assert "Reconciled outbox trigger for memory_code" not in captured.err
    assert "Reconciled outbox trigger for memory_documents" in captured.err


def test_reconcile_triggers_initial_discovery_fails_fast(monkeypatch):
    pump = runpy.run_path(str(Path(__file__).parents[1] / "hub-pump.py"))
    env = pump["reconcile_triggers"].__globals__

    def fake_sql(statement):
        raise subprocess.CalledProcessError(
            2,
            ["docker", "exec", "-i", "memory-db", "sh", "-ec", "psql"],
            stderr="psql: error: connection to server failed\n",
        )

    monkeypatch.setitem(env, "sql", fake_sql)
    with pytest.raises(subprocess.CalledProcessError):
        pump["reconcile_triggers"]()


def test_main_drains_after_reconcile_trigger_timeout(tmp_path, monkeypatch, capsys):
    pump = runpy.run_path(str(Path(__file__).parents[1] / "hub-pump.py"))
    env = pump["main"].__globals__
    order = []

    def fake_sql(statement):
        if "FROM unnest(" in statement:
            order.append("reconcile_check")
            return ["code", "documents"]
        if "pg_attribute" in statement:
            return ["id", "document", "lifecycle_status"]
        if "CREATE OR REPLACE TRIGGER hub_change_event" in statement:
            if "memory_code" in statement:
                order.append("reconcile_timeout_code")
                raise subprocess.CalledProcessError(
                    3,
                    ["docker", "exec", "-i", "memory-db", "sh", "-ec", "psql"],
                    stderr="ERROR:  canceling statement due to lock timeout\n",
                )
            if "memory_documents" in statement:
                order.append("reconcile_apply_documents")
                return []
        return []

    def fake_history(home, size):
        order.append("history")
        return 0

    def fake_process(limit):
        order.append("process")
        return {"processed": 2, "failed": 0}

    monkeypatch.setitem(env, "sql", fake_sql)
    monkeypatch.setitem(env, "history", fake_history)
    monkeypatch.setitem(env, "process", fake_process)
    monkeypatch.setitem(env, "research", lambda: 0)
    monkeypatch.setenv("HUB_HOME", str(tmp_path))
    monkeypatch.setenv("HUB_AGENT_TOKEN", "test-token")
    monkeypatch.setattr(
        "sys.argv", ["hub-pump.py", "--history-batches", "3", "--limit", "100"]
    )

    pump["main"]()
    captured = capsys.readouterr()
    assert order == [
        "reconcile_check",
        "reconcile_timeout_code",
        "reconcile_apply_documents",
        "history",
        "process",
    ]
    assert "Indexed 0" in captured.out
    assert json.loads(captured.out.splitlines()[-1]) == {
        "processed": 2,
        "failed": 0,
        "monitors": 0,
    }
    assert "memory_code" in captured.err
    assert "canceling statement due to lock timeout" in captured.err
    assert "Reconciled outbox trigger for memory_documents" in captured.err



