import runpy
from pathlib import Path
import json
import subprocess
import pytest


@pytest.fixture(autouse=True)
def _default_categories(monkeypatch):
    # Keep the developer's own .env out of these tests.
    monkeypatch.setenv("MEMORY_CATEGORIES", "agent,emails,obsidian,documents,code")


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
            return ["agent|created_at", "agent|lifecycle_status"]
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
        if tool == "atlas" and action == "ingest" and "items" in args:
            if any(it.get("id") == "4" for it in args["items"]):
                raise pump["HubError"]("Upstream HTTP 503", status=503)
        elif args.get("id") == "4":
            raise pump["HubError"]("Upstream HTTP 503", status=503)
        calls.append((tool, action))

    monkeypatch.setitem(env, "sql", sql)
    monkeypatch.setitem(env, "call", fake_call)
    assert pump["process"](10) == {"processed": 4, "failed": 1}
    assert len(selects) == 1
    assert sorted(calls) == sorted(
        [
            ("atlas", "ingest"),
            ("atlas", "ingest"),
            ("radar", "scan"),
            ("radar", "forget"),
            ("atlas", "forget"),
        ]
    )
    assert calls.index(("radar", "forget")) < calls.index(("atlas", "forget"))
    assert calls[-1] == ("radar", "scan")
    assert written == [
        "DELETE FROM hub_pending WHERE revision IN (1,2,3);\n"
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
    assert len(queries) == 1
    assert "to_regclass('memory_code')" in queries[0]
    assert "::regclass" not in queries[0]
    assert "NULL AS date" in cols
    assert "NULL AS lifecycle_status" in cols
    # Subsequent lookups across all categories reuse the single batched query.
    for cat in pump["CATEGORIES"]:
        pump["columns"](cat)
    assert len(queries) == 1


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
            return [
                "emails|id",
                "emails|document",
                "emails|created_at",
                "emails|updated_at",
            ]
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
            return [
                "agent|created_at",
                "agent|date",
                "agent|lifecycle_status",
                "emails|created_at",
                "emails|date",
                "emails|lifecycle_status",
            ]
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

    def fake_call(tool, action, **args):
        if "items" in args:
            for item in args["items"]:
                calls.append((tool, action, item["id"]))
        else:
            calls.append((tool, action, args["id"]))

    monkeypatch.setitem(env, "sql", sql)
    monkeypatch.setitem(env, "call", fake_call)

    assert pump["process"](10) == {"processed": 5, "failed": 3}
    assert sorted(calls) == [("atlas", "ingest", "1"), ("atlas", "ingest", "5")]
    assert any("FROM memory_agent" in q and "WHERE id IN (1,2)" in q for q in selects)
    assert any("FROM memory_agent" in q and "WHERE id=1" in q for q in selects)
    assert any("FROM memory_agent" in q and "WHERE id=2" in q for q in selects)
    assert written == [
        "DELETE FROM hub_pending WHERE revision IN (10,14);\n"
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
        if "SELECT DISTINCT category FROM hub_pending" in statement:
            return ["agent"]
        if "pg_attribute" in statement:
            return ["agent|created_at", "agent|lifecycle_status"]
        if "LEFT JOIN memory_agent" in statement:
            return [json.dumps(r) for r in rows]
        written.append(statement)
        return []

    monkeypatch.setitem(env, "sql", sql)
    assert pump["history"](tmp_path, 100) == 2
    assert written == [
        "UPDATE hub_pending SET attempts=1 WHERE historical AND revision IN (1,2)",
        "DELETE FROM hub_pending WHERE historical AND revision IN (3,4)",
    ]


def test_history_defers_failed_batch_and_process_isolates_poison_row(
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
        if "SELECT DISTINCT category FROM hub_pending" in statement:
            return [
                cat
                for cat in pump["CATEGORIES"]
                if any(r["category"] == cat and r["historical"] for r in pending)
            ]
        if "pg_attribute" in statement:
            return ["agent|created_at", "agent|lifecycle_status"]
        if "LEFT JOIN memory_agent" in statement:
            limit = int(statement.rsplit("LIMIT ", 1)[1])
            window = sorted(
                (r for r in pending if r["category"] == "agent" and r["historical"] and not r["attempts"]),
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
                if r["attempts"] <= 1
            ]
        if "FROM memory_agent t WHERE id IN (" in statement:
            mids = parse_revs(statement)
            return [json.dumps(memory_rows[mid]) for mid in sorted(mids)]

        written.append(statement)
        for part in (p.strip() for p in statement.split(";") if p.strip()):
            if part.startswith("UPDATE hub_pending SET attempts=1 WHERE historical AND revision IN ("):
                revs = parse_revs(part)
                for row in pending:
                    if row["historical"] and row["revision"] in revs:
                        row["attempts"] = 1
            elif part.startswith("DELETE FROM hub_pending WHERE historical AND revision IN ("):
                revs = parse_revs(part)
                pending[:] = [
                    row
                    for row in pending
                    if not (row["historical"] and row["revision"] in revs)
                ]
            elif part.startswith("DELETE FROM hub_pending WHERE revision IN ("):
                revs = parse_revs(part)
                pending[:] = [row for row in pending if row["revision"] not in revs]
            elif part.startswith("UPDATE hub_pending SET attempts=attempts+1"):
                revs = parse_revs(part)
                for row in pending:
                    if row["revision"] in revs:
                        row["attempts"] += 1
            else:
                raise AssertionError(f"Unexpected SQL: {part}")
        return []

    monkeypatch.setitem(env, "sql", sql)

    # First history() window (revisions 1 and 2) fails due to poison created_at on rev 2
    # and must retain the historical flag during individual retries.
    assert pump["history"](tmp_path, 2) == 0
    assert "Batch deferred for individual delivery" in capsys.readouterr().err
    assert written == [
        "UPDATE hub_pending SET attempts=1 WHERE historical AND revision IN (1,2)",
    ]

    # Second history() call skips the deferred window and indexes revision 3.
    assert pump["history"](tmp_path, 2) == 1
    assert written[-1] == "DELETE FROM hub_pending WHERE historical AND revision IN (3)"

    # process() delivers the deferred rows individually, deleting healthy rev 1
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
    assert written[-1] == (
        "DELETE FROM hub_pending WHERE revision IN (1);\n"
        "UPDATE hub_pending SET attempts=attempts+1, due=now()+interval '1 minute' * (1 << least(attempts,10)) WHERE revision IN (2)"
    )
    assert radar_scans == []

    # Atlas contains both the later historical row (30) and the healthy deferred row (10).
    indexed_ids = {
        s["id"] for s in atlas.run(state / "atlas.sqlite", "operator", "sources", {})["items"]
    }
    assert indexed_ids == {"10", "30"}
    assert pending == [
        dict(category="agent", source_id=20, revision=2, historical=True, attempts=2)
    ]


def test_history_subprocess_budget_and_category_order(tmp_path, monkeypatch):
    # 1. Empty backlog must execute exactly one batched sql() probe and never touch columns/LEFT JOIN.
    pump = runpy.run_path(str(Path(__file__).parents[1] / "hub-pump.py"))
    env = pump["history"].__globals__
    empty_queries = []

    def empty_sql(statement):
        empty_queries.append(statement)
        return []

    monkeypatch.setitem(env, "sql", empty_sql)
    assert pump["history"](tmp_path, 1000) == 0
    assert len(empty_queries) == 1
    assert "SELECT DISTINCT category FROM hub_pending" in empty_queries[0]
    assert "EXISTS" not in empty_queries[0]
    assert "due <= now()" in empty_queries[0]
    assert not any("pg_attribute" in q or "LEFT JOIN" in q for q in empty_queries)

    # 2. Active 5-category round (with warm columns cache) uses 11 sql() calls (1 probe + 5 fetches + 5 deletes),
    #    never issues per-category SELECT 1 probes, and iterates in CATEGORIES order.
    pump = runpy.run_path(str(Path(__file__).parents[1] / "hub-pump.py"))
    env = pump["history"].__globals__
    state = tmp_path / "state"
    state.mkdir()
    active_queries = []
    fetched_cats = []

    def active_sql(statement):
        active_queries.append(statement)
        if "SELECT DISTINCT category FROM hub_pending" in statement:
            # Return categories in reverse order to verify CATEGORIES ordering is preserved.
            return list(reversed(pump["CATEGORIES"]))
        if "pg_attribute" in statement:
            return [
                line
                for cat in pump["CATEGORIES"]
                for line in (f"{cat}|created_at", f"{cat}|lifecycle_status")
            ]
        if "LEFT JOIN memory_" in statement:
            cat = statement.split("LEFT JOIN memory_", 1)[1].split()[0]
            fetched_cats.append(cat)
            rev = pump["CATEGORIES"].index(cat) + 1
            return [
                json.dumps(
                    dict(
                        revision=rev,
                        id=rev * 10,
                        body=f"doc-{cat}",
                        meta=dict(
                            created_at="2026-01-01T00:00:00Z",
                            lifecycle_status="active",
                        ),
                    )
                )
            ]
        return []

    monkeypatch.setitem(env, "sql", active_sql)
    # Warm columns cache (single batched pg_attribute query across all 5 categories).
    for cat in pump["CATEGORIES"]:
        pump["columns"](cat)
    assert sum(1 for q in active_queries if "pg_attribute" in q) == 1
    active_queries.clear()

    assert pump["history"](tmp_path, 1000) == len(pump["CATEGORIES"])
    assert len(active_queries) == 1 + 2 * len(pump["CATEGORIES"])
    assert fetched_cats == list(pump["CATEGORIES"])
    assert sum(1 for q in active_queries if "SELECT DISTINCT category FROM hub_pending" in q) == 1
    assert not any(q.lstrip().startswith("SELECT 1 FROM hub_pending") for q in active_queries)

    # 3. Partial backlog skips absent categories' LEFT JOIN fetches.
    pump = runpy.run_path(str(Path(__file__).parents[1] / "hub-pump.py"))
    env = pump["history"].__globals__
    partial_queries = []

    def partial_sql(statement):
        partial_queries.append(statement)
        if "SELECT DISTINCT category FROM hub_pending" in statement:
            return ["emails"]
        if "pg_attribute" in statement:
            return ["emails|created_at", "emails|lifecycle_status"]
        if "LEFT JOIN memory_emails" in statement:
            return [
                json.dumps(
                    dict(
                        revision=99,
                        id=990,
                        body="only-email",
                        meta=dict(
                            created_at="2026-01-01T00:00:00Z",
                            lifecycle_status="active",
                        ),
                    )
                )
            ]
        return []

    monkeypatch.setitem(env, "sql", partial_sql)
    assert pump["history"](tmp_path, 1000) == 1
    assert sum(1 for q in partial_queries if "pg_attribute" in q) == 1
    assert not any(
        f"LEFT JOIN memory_{cat}" in q
        for q in partial_queries
        for cat in pump["CATEGORIES"]
        if cat != "emails"
    )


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
                cmd,
                0,
                "\n".join(
                    f"{c}|{col}"
                    for c in categories
                    for col in ("created_at", "date", "lifecycle_status", "title")
                )
                + "\n",
            )
        if "FROM memory_" in stmt:
            if "UNION ALL" in stmt:
                out_rows = [
                    json.dumps(
                        dict(
                            category=e["category"],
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
                ]
            else:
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
    # 1 hub_pending + 1 pg_attribute + 1 UNION ALL prefetch + 1 DELETE = 4 spawns.
    assert len(spawns) == 4
    # 1 batched atlas/ingest call + 1 batched radar/scan call for all 100 eligible items.
    assert len(http_calls) == 2
    atlas_calls = [u for _, u in http_calls if u.endswith("/tools/atlas")]
    radar_calls = [u for _, u in http_calls if u.endswith("/tools/radar")]
    assert len(atlas_calls) == 1
    assert len(radar_calls) == 1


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
            return [
                "code|id",
                "code|document",
                "code|lifecycle_status",
                "documents|id",
                "documents|document",
                "documents|created_at",
            ]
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
            return ["code|id", "code|document", "code|lifecycle_status"]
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
            return [
                "code|id",
                "code|document",
                "code|lifecycle_status",
                "documents|id",
                "documents|document",
                "documents|lifecycle_status",
            ]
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
    attr_calls = 0

    def fake_sql(statement):
        nonlocal attr_calls
        if "FROM unnest(" in statement:
            return ["code", "documents"]
        if "pg_attribute" in statement:
            attr_calls += 1
            if attr_calls == 1:
                raise subprocess.CalledProcessError(
                    1,
                    ["docker", "exec", "-i", "memory-db", "sh", "-ec", "psql"],
                    stderr="ERROR:  relation memory_code does not exist\n",
                )
            return ["documents|id", "documents|document"]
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
            return [
                "code|id",
                "code|document",
                "code|lifecycle_status",
                "documents|id",
                "documents|document",
                "documents|lifecycle_status",
            ]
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


def test_reconcile_triggers_silent_on_standalone_and_current_schemas(monkeypatch, capsys):
    pump = runpy.run_path(str(Path(__file__).parents[1] / "hub-pump.py"))
    env = pump["reconcile_triggers"].__globals__
    queries = []

    def fake_sql(statement):
        queries.append(statement)
        return []

    monkeypatch.setitem(env, "sql", fake_sql)
    assert pump["reconcile_triggers"]() == []
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == ""
    assert len(queries) == 1
    assert "hub_pending" in queries[0]
    assert "hub_notify" in queries[0]
    assert "hub_notify_update" in queries[0]
    assert "hub_historical_cat_rev" in queries[0]
    assert "hub_historical_ready_cat_rev" in queries[0]
    assert "hub_live_pending_due" in queries[0]
    assert "reloptions" in queries[0]
    assert "autovacuum_vacuum_threshold" in queries[0]
    assert "autovacuum_vacuum_scale_factor" in queries[0]
    assert "autovacuum_analyze_threshold" in queries[0]
    assert "autovacuum_analyze_scale_factor" in queries[0]
    assert "CREATE OR REPLACE FUNCTION" not in queries[0]
    assert "CREATE OR REPLACE TRIGGER" not in queries[0]


@pytest.mark.parametrize(
    "missing_rows,expected_names",
    [
        (
            ["missing:hub_notify_update()", "missing:hub_historical_cat_rev"],
            ["hub_notify_update()", "hub_historical_cat_rev"],
        ),
        (
            ["missing:hub_notify_update()"],
            ["hub_notify_update()"],
        ),
        (
            ["missing:hub_historical_cat_rev"],
            ["hub_historical_cat_rev"],
        ),
        (
            ["missing:hub_historical_ready_cat_rev"],
            ["hub_historical_ready_cat_rev"],
        ),
        (
            ["missing:hub_live_pending_due"],
            ["hub_live_pending_due"],
        ),
        (
            ["missing:hub_pending autovacuum"],
            ["hub_pending autovacuum"],
        ),
        (
            [
                "missing:hub_historical_ready_cat_rev",
                "missing:hub_live_pending_due",
                "missing:hub_pending autovacuum",
            ],
            [
                "hub_historical_ready_cat_rev",
                "hub_live_pending_due",
                "hub_pending autovacuum",
            ],
        ),
    ],
)
def test_reconcile_triggers_fails_loudly_on_partial_schema(
    monkeypatch, capsys, missing_rows, expected_names
):
    pump = runpy.run_path(str(Path(__file__).parents[1] / "hub-pump.py"))
    env = pump["reconcile_triggers"].__globals__
    queries = []

    def fake_sql(statement):
        queries.append(statement)
        return list(missing_rows)

    monkeypatch.setitem(env, "sql", fake_sql)
    with pytest.raises(SystemExit) as exc_info:
        pump["reconcile_triggers"]()
    assert exc_info.value.code != 0
    captured = capsys.readouterr()
    assert captured.out == ""
    for name in expected_names:
        assert name in captured.err
    assert "python3 scripts/hub-pump.py --install" in captured.err
    assert len(queries) == 1
    assert not any("CREATE OR REPLACE FUNCTION" in q for q in queries)
    assert not any("CREATE OR REPLACE TRIGGER" in q for q in queries)


def test_main_exits_nonzero_before_draining_on_partial_outbox_schema(
    tmp_path, monkeypatch, capsys
):
    pump = runpy.run_path(str(Path(__file__).parents[1] / "hub-pump.py"))
    env = pump["main"].__globals__
    called = []

    def fake_sql(statement):
        called.append("sql")
        return ["missing:hub_notify_update()", "missing:hub_historical_cat_rev"]

    monkeypatch.setitem(env, "sql", fake_sql)
    monkeypatch.setitem(env, "history", lambda home, size: called.append("history") or 0)
    monkeypatch.setitem(
        env, "process", lambda limit: called.append("process") or {"processed": 0, "failed": 0}
    )
    monkeypatch.setitem(env, "research", lambda: called.append("research") or 0)
    monkeypatch.setenv("HUB_HOME", str(tmp_path))
    monkeypatch.setenv("HUB_AGENT_TOKEN", "test-token")
    monkeypatch.setattr(
        "sys.argv", ["hub-pump.py", "--history-batches", "3", "--limit", "100"]
    )

    with pytest.raises(SystemExit) as exc_info:
        pump["main"]()
    assert exc_info.value.code != 0
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "hub_notify_update()" in captured.err
    assert "hub_historical_cat_rev" in captured.err
    assert "python3 scripts/hub-pump.py --install" in captured.err
    assert called == ["sql"]


def test_process_batches_radar_scan_by_item_limit(monkeypatch):
    pump = runpy.run_path(str(Path(__file__).parents[1] / "hub-pump.py"))
    env = pump["process"].__globals__
    events = [
        dict(category="agent", source_id=i, revision=i, historical=False)
        for i in range(1, 151)
    ]
    radar_batches = []
    atlas_count = 0
    written = []

    def fake_sql(statement):
        if "hub_pending p" in statement:
            return list(map(json.dumps, events))
        if "pg_attribute" in statement:
            return ["agent|created_at", "agent|lifecycle_status"]
        if "FROM memory_agent" in statement:
            return [
                json.dumps(
                    dict(
                        id=i,
                        body=f"note {i}",
                        meta=dict(created_at="2026-12-15T00:00:00Z", lifecycle_status=None),
                    )
                )
                for i in range(1, 151)
            ]
        written.append(statement)
        return []

    def fake_call(tool, action, **args):
        nonlocal atlas_count
        if tool == "atlas" and action == "ingest":
            atlas_count += len(args["items"]) if "items" in args else 1
            return {"ok": True}
        if tool == "radar" and action == "scan":
            radar_batches.append(args["items"])
            return {"ok": True}
        raise AssertionError(f"Unexpected call: {tool} {action}")

    monkeypatch.setitem(env, "sql", fake_sql)
    monkeypatch.setitem(env, "call", fake_call)

    assert pump["process"](150) == {"processed": 150, "failed": 0}
    assert atlas_count == 150
    assert [len(batch) for batch in radar_batches] == [100, 50]
    assert len(written) == 1 and written[0].startswith("DELETE FROM hub_pending WHERE revision IN (")


def test_process_batches_radar_scan_by_payload_bytes(monkeypatch):
    pump = runpy.run_path(str(Path(__file__).parents[1] / "hub-pump.py"))
    env = pump["process"].__globals__
    n_events = 80
    events = [
        dict(category="documents", source_id=i, revision=i, historical=False)
        for i in range(1, n_events + 1)
    ]
    radar_batches = []

    def fake_sql(statement):
        if "hub_pending p" in statement:
            return list(map(json.dumps, events))
        if "pg_attribute" in statement:
            return ["documents|created_at", "documents|lifecycle_status", "documents|title"]
        if "FROM memory_documents" in statement:
            return [
                json.dumps(
                    dict(
                        id=i,
                        body="A" * 6000,
                        meta=dict(
                            created_at="2026-12-15T00:00:00Z",
                            lifecycle_status=None,
                            title=f"Doc {i}",
                        ),
                    )
                )
                for i in range(1, n_events + 1)
            ]
        return []

    def fake_call(tool, action, **args):
        if tool == "radar" and action == "scan":
            radar_batches.append(args["items"])
        return {"ok": True}

    monkeypatch.setitem(env, "sql", fake_sql)
    monkeypatch.setitem(env, "call", fake_call)

    assert pump["process"](n_events) == {"processed": n_events, "failed": 0}
    # 80 * ~6 KiB > 400 KiB limit, so it must split into at least 2 chunks.
    assert len(radar_batches) >= 2
    assert sum(len(b) for b in radar_batches) == n_events
    for batch in radar_batches:
        payload = json.dumps({"action": "scan", "args": {"items": batch}}, ensure_ascii=False).encode("utf-8")
        assert len(payload) <= pump["MAX_RADAR_SCAN_BYTES"]
        assert len(payload) < 512 * 1024


def test_process_radar_scan_chunk_failure_falls_back_per_item(monkeypatch):
    pump = runpy.run_path(str(Path(__file__).parents[1] / "hub-pump.py"))
    env = pump["process"].__globals__
    events = [
        dict(category="agent", source_id=i, revision=i, historical=False)
        for i in range(1, 6)
    ]
    radar_calls = []
    written = []

    def fake_sql(statement):
        if "hub_pending p" in statement:
            return list(map(json.dumps, events))
        if "pg_attribute" in statement:
            return ["agent|created_at", "agent|lifecycle_status"]
        if "FROM memory_agent" in statement:
            return [
                json.dumps(
                    dict(
                        id=i,
                        body=f"body-{i}",
                        meta=dict(created_at="2026-12-15T00:00:00Z", lifecycle_status=None),
                    )
                )
                for i in range(1, 6)
            ]
        written.append(statement)
        return []

    def fake_call(tool, action, **args):
        if tool == "radar" and action == "scan":
            items = args["items"]
            radar_calls.append([it["id"] for it in items])
            if any(it["id"] == "3" for it in items):
                raise pump["HubError"]("Upstream HTTP 400: bad item 3", status=400)
        return {"ok": True}

    monkeypatch.setitem(env, "sql", fake_sql)
    monkeypatch.setitem(env, "call", fake_call)

    assert pump["process"](10) == {"processed": 5, "failed": 1}
    # First attempt is the full 5-item batch, followed by 5 single-item fallbacks.
    assert radar_calls[0] == ["1", "2", "3", "4", "5"]
    assert radar_calls[1:] == [["1"], ["2"], ["3"], ["4"], ["5"]]
    assert written == [
        "DELETE FROM hub_pending WHERE revision IN (1,2,4,5);\n"
        "UPDATE hub_pending SET attempts=attempts+1, due=now()+interval '1 minute' * (1 << least(attempts,10)) WHERE revision IN (3)",
    ]


def test_process_and_research_reuse_pooled_connections_over_loopback(monkeypatch):
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class CountingServer(ThreadingHTTPServer):
        def __init__(self, addr, handler_cls):
            super().__init__(addr, handler_cls)
            self._lock = threading.Lock()
            self.connection_count = 0
            self.requests = []

        def get_request(self):
            sock, addr = super().get_request()
            with self._lock:
                self.connection_count += 1
            return sock, addr

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length) if length else b""
            payload = json.loads(body) if body else {}
            action = payload.get("action")
            args = payload.get("args", {})
            with self.server._lock:
                self.server.requests.append((self.path, action, args))
            if self.path == "/tools/radar" and action == "research":
                resp = {"due": [{"id": f"m{i}", "query": f"q{i}"} for i in range(6)]}
            elif self.path == "/tools/knowledge" and action == "search":
                resp = {"results": [{"id": "1", "category": "agent", "summary": "match"}]}
            else:
                resp = {"ok": True}
            raw = json.dumps(resp).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    server = CountingServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{server.server_address[1]}"

    try:
        pump = runpy.run_path(str(Path(__file__).parents[1] / "hub-pump.py"))
        env = pump["process"].__globals__
        events = [
            dict(category="agent", source_id=i, revision=i, historical=False)
            for i in range(1, 26)
        ]

        def fake_sql(statement):
            if "hub_pending p" in statement:
                return list(map(json.dumps, events))
            if "pg_attribute" in statement:
                return ["agent|created_at", "agent|lifecycle_status"]
            if "FROM memory_agent" in statement:
                return [
                    json.dumps(
                        dict(
                            id=i,
                            body=f"item {i}",
                            meta=dict(created_at="2026-12-15T00:00:00Z", lifecycle_status=None),
                        )
                    )
                    for i in range(1, 26)
                ]
            return []

        monkeypatch.setitem(env, "sql", fake_sql)
        monkeypatch.setenv("HUB_AGENT_URL", base_url)
        monkeypatch.setenv("HUB_AGENT_TOKEN", "loopback-token")

        assert pump["process"](25) == {"processed": 25, "failed": 0}
        assert pump["research"]() == 6

        atlas_ingests = [r for r in server.requests if r[0] == "/tools/atlas" and r[1] == "ingest"]
        event_radar_scans = [
            r
            for r in server.requests
            if r[0] == "/tools/radar" and r[1] == "scan" and "subscription_id" not in r[2]
        ]
        monitor_radar_scans = [
            r
            for r in server.requests
            if r[0] == "/tools/radar" and r[1] == "scan" and "subscription_id" in r[2]
        ]

        assert len(atlas_ingests) == 1
        assert len(atlas_ingests[0][2]["items"]) == 25
        assert len(event_radar_scans) == 1
        assert len(event_radar_scans[0][2]["items"]) == 25
        assert len(monitor_radar_scans) == 6
        # Total requests = 1 atlas batch + 1 radar scan + 1 research + 6 search + 6 monitor scan = 15.
        # Pooled connections must stay bounded by MAX_WORKERS.
        assert len(server.requests) == 15
        assert 1 <= server.connection_count <= pump["MAX_WORKERS"]
    finally:
        server.shutdown()
        server.server_close()





def test_radar_receives_live_provenance_while_atlas_keeps_code(monkeypatch):
    pump = runpy.run_path(str(Path(__file__).parents[1] / "hub-pump.py"))
    calls = []
    monkeypatch.setitem(pump["deliver"].__globals__, "call",
                        lambda tool, action, **args: calls.append((tool, args)))
    event = dict(category="code", source_id=1, revision=10)
    row = dict(body="TODO: example", meta=dict(lifecycle_status=None, created_at=None, type="source_code"))
    pump["deliver"](event, row)
    assert [tool for tool, _ in calls] == ["atlas"]
    row["meta"]["type"] = "github_discussion"
    pump["deliver"](event, row)
    assert calls[-1][1]["items"][0]["source_type"] == "github_discussion"
    row["meta"].update(account="work", folder="INBOX", references_ids="root@test child@test",
                       sender="alex@test", date=pump["datetime"].now(pump["timezone"].utc).isoformat())
    pump["deliver"](dict(event, category="emails"), row)
    item = calls[-1][1]["items"][0]
    assert (item["account"], item["references_ids"], item["source_revision"]) == (
        "work", "root@test child@test", 10)
    assert item["occurred_at"] == row["meta"]["date"]
    assert "account" not in calls[-2][1]


def test_process_batches_atlas_ingest_by_item_limit_and_bytes(monkeypatch):
    pump = runpy.run_path(str(Path(__file__).parents[1] / "hub-pump.py"))
    env = pump["process"].__globals__
    events = [
        dict(category="agent", source_id=i, revision=i, historical=True)
        for i in range(1, 151)
    ]
    atlas_batches = []

    def fake_sql(statement):
        if "hub_pending p" in statement:
            return list(map(json.dumps, events))
        if "pg_attribute" in statement:
            return ["agent|created_at", "agent|lifecycle_status"]
        if "FROM memory_agent" in statement:
            return [
                json.dumps(
                    dict(
                        id=i,
                        body=f"note {i}",
                        meta=dict(created_at="2026-12-15T00:00:00Z", lifecycle_status=None),
                    )
                )
                for i in range(1, 151)
            ]
        return []

    def fake_call(tool, action, **args):
        assert tool == "atlas" and action == "ingest"
        atlas_batches.append(args["items"] if "items" in args else [args])
        return {"ok": True}

    monkeypatch.setitem(env, "sql", fake_sql)
    monkeypatch.setitem(env, "call", fake_call)

    assert pump["process"](150) == {"processed": 150, "failed": 0}
    assert [len(batch) for batch in atlas_batches] == [100, 50]

    # Byte-bounded chunking keeps every Atlas batch payload under MAX_ATLAS_INGEST_BYTES.
    chunks = pump["_chunk_atlas_items"](
        [
            (i, dict(category="agent", id=str(i), title="T", text="X" * 400), None)
            for i in range(10)
        ],
        max_items=100,
        max_bytes=1200,
    )
    assert len(chunks) > 1
    assert sum(len(c) for c in chunks) == 10
    for chunk in chunks:
        payload = json.dumps(
            {"action": "ingest", "args": {"items": [s for _, s, _ in chunk]}},
            ensure_ascii=False,
        ).encode("utf-8")
        assert len(payload) <= 1200


def test_process_atlas_ingest_chunk_failure_falls_back_per_item(monkeypatch):
    pump = runpy.run_path(str(Path(__file__).parents[1] / "hub-pump.py"))
    env = pump["process"].__globals__
    events = [
        dict(category="agent", source_id=i, revision=i, historical=False)
        for i in range(1, 6)
    ]
    atlas_calls = []
    radar_calls = []
    written = []

    def fake_sql(statement):
        if "hub_pending p" in statement:
            return list(map(json.dumps, events))
        if "pg_attribute" in statement:
            return ["agent|created_at", "agent|lifecycle_status"]
        if "FROM memory_agent" in statement:
            return [
                json.dumps(
                    dict(
                        id=i,
                        body=f"body-{i}",
                        meta=dict(created_at="2026-12-15T00:00:00Z", lifecycle_status=None),
                    )
                )
                for i in range(1, 6)
            ]
        written.append(statement)
        return []

    def fake_call(tool, action, **args):
        if tool == "atlas" and action == "ingest":
            if "items" in args:
                ids = [it["id"] for it in args["items"]]
                atlas_calls.append(("batch", ids))
                if "3" in ids:
                    raise pump["HubError"]("Upstream HTTP 422: bad item 3", status=422)
            else:
                atlas_calls.append(("single", [args["id"]]))
                if args["id"] == "3":
                    raise pump["HubError"]("Upstream HTTP 422: bad item 3", status=422)
            return {"ok": True}
        if tool == "radar" and action == "scan":
            radar_calls.append([it["id"] for it in args["items"]])
            return {"ok": True}
        raise AssertionError(f"Unexpected call: {tool} {action}")

    monkeypatch.setitem(env, "sql", fake_sql)
    monkeypatch.setitem(env, "call", fake_call)

    assert pump["process"](10) == {"processed": 5, "failed": 1}
    assert atlas_calls[0] == ("batch", ["1", "2", "3", "4", "5"])
    assert atlas_calls[1:] == [
        ("single", ["1"]),
        ("single", ["2"]),
        ("single", ["3"]),
        ("single", ["4"]),
        ("single", ["5"]),
    ]
    # Failed item 3 must not be sent to radar.scan.
    assert radar_calls == [["1", "2", "4", "5"]]
    assert written == [
        "DELETE FROM hub_pending WHERE revision IN (1,2,4,5);\n"
        "UPDATE hub_pending SET attempts=attempts+1, due=now()+interval '1 minute' * (1 << least(attempts,10)) WHERE revision IN (3)",
    ]


def test_sql_session_reuses_single_psql_subprocess_and_recovers_on_error(
    tmp_path, monkeypatch
):
    import sys

    pump = runpy.run_path(str(Path(__file__).parents[1] / "hub-pump.py"))
    env = pump["sql"].__globals__

    # Small Python script mimicking `psql -XqAt -v ON_ERROR_STOP=1` framing.
    fake_psql = tmp_path / "fake_psql.py"
    fake_psql.write_text(
        "import sys\n"
        "buf = []\n"
        "for line in sys.stdin:\n"
        "    if line.startswith('\\\\echo '):\n"
        "        sql_text = ''.join(buf).strip()\n"
        "        buf.clear()\n"
        "        if 'FAIL_NOW' in sql_text:\n"
        "            sys.stderr.write('ERROR: simulated failure\\n')\n"
        "            sys.stderr.flush()\n"
        "            sys.exit(3)\n"
        "        if 'UNICODE' in sql_text:\n"
        "            sys.stdout.write('One\\u2028Two\\u2029Three\\n')\n"
        "        elif 'SELECT 1' in sql_text:\n"
        "            sys.stdout.write('1\\n')\n"
        "        sys.stdout.write(line[6:])\n"
        "        sys.stdout.flush()\n"
        "    else:\n"
        "        buf.append(line)\n",
        encoding="utf-8",
    )

    real_popen = subprocess.Popen
    popen_calls = []

    def fake_popen(cmd, **kwargs):
        popen_calls.append(cmd)
        return real_popen([sys.executable, "-u", str(fake_psql)], **kwargs)

    monkeypatch.setattr(subprocess, "Popen", fake_popen)

    with pump["sql_session"]():
        # Lazy: no process spawned until first sql() call.
        assert len(popen_calls) == 0
        assert pump["sql"]("SELECT 1 -- trailing comment") == ["1"]
        assert pump["sql"]("SELECT UNICODE") == ["One\u2028Two\u2029Three"]
        assert pump["sql"]("DELETE FROM hub_pending WHERE false") == []
        # All 3 queries reused the same single subprocess.
        assert len(popen_calls) == 1

        # Error terminates the session cleanly and surfaces stderr.
        with pytest.raises(subprocess.CalledProcessError) as exc_info:
            pump["sql"]("SELECT FAIL_NOW")
        assert exc_info.value.returncode == 3
        assert "simulated failure" in exc_info.value.stderr

        # Next query transparently starts a fresh subprocess.
        assert pump["sql"]("SELECT 1") == ["1"]
        assert len(popen_calls) == 2

    # Session is cleared after context exit.
    assert env["_SQL_SESSION"] is None



@pytest.mark.parametrize(
    "environ, dotenv, custom",
    [
        ("agent,notes", None, ("notes",)),
        ("agent,notes", "MEMORY_CATEGORIES=ignored\n", ("notes",)),
        ("", 'export MEMORY_CATEGORIES="agent, notes,my_log" # mine\n', ("notes", "my_log")),
        ("", "# MEMORY_CATEGORIES=notes\n", ()),
        ("agent,Bad-Name,x'y", None, ()),
        ("", None, ()),
    ],
)
def test_categories_include_custom_ones(tmp_path, monkeypatch, environ, dotenv, custom):
    pump = runpy.run_path(str(Path(__file__).parents[1] / "hub-pump.py"))
    if dotenv:
        (tmp_path / ".env").write_text(dotenv)
    monkeypatch.setitem(pump["load_categories"].__globals__, "ENV_FILE", tmp_path / ".env")
    monkeypatch.setenv("MEMORY_CATEGORIES", environ)
    assert pump["load_categories"]() == ("agent", "emails", "documents", "obsidian", "code", *custom)


def test_process_batches_atlas_forgets_after_radar_and_respects_limits(monkeypatch):
    pump = runpy.run_path(str(Path(__file__).parents[1] / "hub-pump.py"))
    env = pump["process"].__globals__
    events = [
        dict(category="agent", source_id=i, revision=i, historical=True)
        for i in range(1, 152)
    ]
    call_log = []
    written = []

    def fake_sql(statement):
        if "hub_pending p" in statement:
            return list(map(json.dumps, events))
        if "pg_attribute" in statement:
            return ["agent|created_at", "agent|lifecycle_status"]
        if "FROM memory_agent" in statement:
            # Return empty so every event is treated as deleted and forgotten.
            return []
        written.append(statement)
        return []

    def fake_call(tool, action, **args):
        assert action == "forget"
        if tool == "radar" and args.get("id") == "50":
            raise pump["HubError"]("radar forget failed", status=503)
        call_log.append((tool, args))
        return {"ok": True}

    monkeypatch.setitem(env, "sql", fake_sql)
    monkeypatch.setitem(env, "call", fake_call)

    assert pump["process"](151) == {"processed": 151, "failed": 1}

    radar_indices = [i for i, (tool, _) in enumerate(call_log) if tool == "radar"]
    atlas_indices = [i for i, (tool, _) in enumerate(call_log) if tool == "atlas"]
    assert len(radar_indices) == 150
    assert len(atlas_indices) == 2
    # Every radar.forget completes before any atlas.forget is issued.
    assert max(radar_indices) < min(atlas_indices)

    atlas_batches = [call_log[i][1]["items"] for i in atlas_indices]
    assert [len(batch) for batch in atlas_batches] == [100, 50]
    forgotten_atlas_ids = {ref["id"] for batch in atlas_batches for ref in batch}
    # Failed radar.forget (id 50) must never be sent to atlas.forget.
    assert "50" not in forgotten_atlas_ids
    assert len(forgotten_atlas_ids) == 150
    assert "WHERE revision IN (50)" in written[0]

    # Byte-bounded chunking keeps every Atlas forget batch payload under max_bytes.
    chunks = pump["_chunk_atlas_forgets"](
        [(i, dict(category="agent", id=f"id-{i:04d}-" + ("x" * 30))) for i in range(15)],
        max_items=100,
        max_bytes=300,
    )
    assert len(chunks) > 1
    assert sum(len(c) for c in chunks) == 15
    for chunk in chunks:
        payload = json.dumps(
            {"action": "forget", "args": {"items": [ref for _, ref in chunk]}},
            ensure_ascii=False,
        ).encode("utf-8")
        assert len(payload) <= 300


def test_process_atlas_forget_chunk_failure_falls_back_per_item(monkeypatch):
    pump = runpy.run_path(str(Path(__file__).parents[1] / "hub-pump.py"))
    env = pump["process"].__globals__
    events = [
        dict(category="agent", source_id=i, revision=i, historical=True)
        for i in range(1, 6)
    ]
    atlas_calls = []
    radar_calls = []
    written = []

    def fake_sql(statement):
        if "hub_pending p" in statement:
            return list(map(json.dumps, events))
        if "pg_attribute" in statement:
            return ["agent|created_at", "agent|lifecycle_status"]
        if "FROM memory_agent" in statement:
            return []
        written.append(statement)
        return []

    def fake_call(tool, action, **args):
        assert action == "forget"
        if tool == "radar":
            radar_calls.append(args)
            return {"ok": True}
        atlas_calls.append(args)
        if "items" in args:
            raise pump["HubError"]("Upstream HTTP 422", status=422)
        if args.get("id") in ("2", "4"):
            raise pump["HubError"]("Upstream HTTP 503", status=503)
        return {"ok": True}

    monkeypatch.setitem(env, "sql", fake_sql)
    monkeypatch.setitem(env, "call", fake_call)

    assert pump["process"](5) == {"processed": 5, "failed": 2}
    assert len(radar_calls) == 5
    # 1 failed batch call + 5 per-item fallback calls.
    assert len(atlas_calls) == 6
    assert "items" in atlas_calls[0] and len(atlas_calls[0]["items"]) == 5
    assert [c["id"] for c in atlas_calls[1:]] == ["1", "2", "3", "4", "5"]
    assert written == [
        "DELETE FROM hub_pending WHERE revision IN (1,3,5);\n"
        "UPDATE hub_pending SET attempts=attempts+1, due=now()+interval '1 minute' * (1 << least(attempts,10)) WHERE revision IN (2,4)"
    ]

