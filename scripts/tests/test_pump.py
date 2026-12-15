import runpy
from pathlib import Path
import json
import subprocess


def test_delivery(monkeypatch):
    pump = runpy.run_path(str(Path(__file__).parents[1] / "hub-pump.py"))
    env = pump["process"].__globals__
    written, calls = [], []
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
            if "id=4" in statement:
                raise subprocess.CalledProcessError(1, "psql")
            if "id=3" in statement:
                return []
            return [
                json.dumps(
                    dict(
                        body="title",
                        meta=dict(created_at="1700000000", lifecycle_status=None),
                    )
                )
            ]
        written.append(statement)

    monkeypatch.setitem(env, "sql", sql)
    monkeypatch.setitem(
        env, "call", lambda tool, action, **args: calls.append((tool, action))
    )
    assert pump["process"](10) == {"processed": 4, "failed": 1}
    assert calls == [
        ("atlas", "ingest"),
        ("atlas", "ingest"),
        ("radar", "scan"),
        ("radar", "forget"),
        ("atlas", "forget"),
    ]
    assert "attempts+1" in written[-1] and "revision=4" in written[-1]
    assert all("DELETE" in q for q in written[:3])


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
