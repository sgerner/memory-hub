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
