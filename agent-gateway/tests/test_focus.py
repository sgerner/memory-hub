import concurrent.futures
import sqlite3
import time

import pytest
import focus


def test_focus(tmp_path):
    path = tmp_path / "focus.sqlite"
    def call(action="context", **args):
        return focus.run(path, "a", action, args)
    hits = [{"summary":"penguin migration", "id":i} for i in range(6)]
    args = dict(query="penguin", results=hits, ms=15, session="s")
    first = call(**args)
    assert first["results"] == hits[:3]
    assert call(**args)["results"] == hits[3:]
    assert not call(**args)["results"]
    assert not call(**dict(args, query="unrelated", session="t"))["results"]
    assert not call(**dict(args, session="t", budget=2))["results"]
    with pytest.raises(ValueError):
        focus.run(path, "b", "rate", dict(id=first["id"], rating="missed"))
    call("rate", id=first["id"], rating="missed")
    assert len(call(**dict(args, session="t"))["results"]) == 6
    assert call("metrics")["p95_ms"] == 15
    call("preferences", depth=0)
    assert not call(**dict(args, session="u"))["results"]
    assert b"penguin" not in path.read_bytes()


def test_explicit_semantic_search_respects_preferences(tmp_path):
    path = tmp_path/"focus.sqlite"
    args = dict(query="automobile",semantic=True,results=[{"summary":"car"}],ms=1)
    assert focus.run(path,"me","context",args)["results"]
    focus.run(path,"me","preferences",dict(depth=0))
    assert not focus.run(path,"me","context",args)["results"]


def test_focus_queries_use_indexes_without_full_scans(tmp_path):
    path = tmp_path / "focus.sqlite"
    hits = [{"summary": "penguin migration", "id": 1}]
    first = focus.run(path, "alpha", "context", dict(query="penguin", results=hits, ms=12, session="s1"))
    focus.run(path, "alpha", "rate", dict(id=first["id"], rating="helpful"))

    with sqlite3.connect(path) as db:
        assert db.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"

        def plan(sql, params=()):
            return [row[3] for row in db.execute("EXPLAIN QUERY PLAN " + sql, params).fetchall()]

        seen_plan = plan("DELETE FROM seen WHERE ts < unixepoch()-86400")
        assert any("idx_seen_ts" in step for step in seen_plan)
        assert not any(step.startswith("SCAN ") for step in seen_plan)

        imp_del_plan = plan("DELETE FROM impressions WHERE ts < unixepoch()-7776000")
        assert any("idx_impressions_ts" in step for step in imp_del_plan)
        assert not any(step.startswith("SCAN ") for step in imp_del_plan)

        metrics_plan = plan(
            "SELECT rating,count,bytes,ms FROM impressions WHERE actor=? AND ts >= unixepoch()-7776000 ORDER BY ms",
            ("alpha",),
        )
        assert any("COVERING INDEX idx_impressions_actor_ms" in step for step in metrics_plan)
        assert not any(step.startswith("SCAN ") for step in metrics_plan)
        assert not any("TEMP B-TREE" in step for step in metrics_plan)

        prev_plan = plan(
            "SELECT rating FROM impressions WHERE actor=? AND query_hash=? AND rating IS NOT NULL ORDER BY rowid DESC LIMIT 1",
            ("alpha", focus.fingerprint(sorted(focus.words("penguin")))),
        )
        assert any("idx_impressions_actor_query_rated" in step for step in prev_plan)
        assert not any(step.startswith("SCAN ") for step in prev_plan)
        assert not any("TEMP B-TREE" in step for step in prev_plan)


def test_metrics_executes_no_ddl_or_write_statements(tmp_path, monkeypatch):
    path = tmp_path / "focus.sqlite"
    focus.run(
        path,
        "alpha",
        "context",
        dict(query="penguin", results=[{"summary": "penguin migration", "id": 1}], ms=10, session="s1"),
    )

    traced = []
    real_connect = sqlite3.connect

    def tracing_connect(*args, **kwargs):
        conn = real_connect(*args, **kwargs)
        conn.set_trace_callback(traced.append)
        return conn

    monkeypatch.setattr(focus.sqlite3, "connect", tracing_connect)
    result = focus.run(path, "alpha", "metrics", {})
    assert result["calls"] == 1
    assert traced
    forbidden = ("CREATE ", "BEGIN", "DELETE ", "INSERT ", "UPDATE ", "PRAGMA journal_mode")
    for sql in traced:
        upper = sql.strip().upper()
        for prefix in forbidden:
            assert not upper.startswith(prefix.upper()), f"Unexpected statement during metrics: {sql}"


def test_schema_init_and_retention_deletes_are_scoped_per_action(tmp_path, monkeypatch):
    path = tmp_path / "focus.sqlite"
    hits = [{"summary": "penguin migration", "id": 1}]
    first = focus.run(path, "alpha", "context", dict(query="penguin", results=hits, ms=10, session="s1"))

    real_connect = sqlite3.connect

    def trace_call(action, args):
        traced = []

        def tracing_connect(*cargs, **ckwargs):
            conn = real_connect(*cargs, **ckwargs)
            conn.set_trace_callback(traced.append)
            return conn

        monkeypatch.setattr(focus.sqlite3, "connect", tracing_connect)
        focus.run(path, "alpha", action, args)
        return traced

    pref_sql = trace_call("preferences", dict(depth=3, budget=1000))
    assert not any("CREATE " in s.upper() for s in pref_sql)
    assert not any("DELETE FROM seen" in s for s in pref_sql)
    assert not any("DELETE FROM impressions" in s for s in pref_sql)

    rate_sql = trace_call("rate", dict(id=first["id"], rating="helpful"))
    assert not any("CREATE " in s.upper() for s in rate_sql)
    assert not any("DELETE FROM seen" in s for s in rate_sql)
    assert any("DELETE FROM impressions" in s for s in rate_sql)

    ctx_sql = trace_call("context", dict(query="penguin", results=hits, ms=12, session="s2"))
    assert not any("CREATE " in s.upper() for s in ctx_sql)
    assert any("DELETE FROM seen" in s for s in ctx_sql)
    assert any("DELETE FROM impressions" in s for s in ctx_sql)


def test_metrics_missing_file_and_missing_table(tmp_path):
    missing = tmp_path / "missing-focus.sqlite"
    empty_expected = {
        "calls": 0,
        "ratings": {},
        "days": 90,
        "abstained": 0,
        "bytes": 0,
        "p95_ms": None,
    }
    assert focus.run(missing, "alpha", "metrics", {}) == empty_expected
    assert not missing.exists()

    no_table = tmp_path / "empty.sqlite"
    with sqlite3.connect(no_table) as db:
        db.execute("CREATE TABLE other(id INTEGER)")
    assert focus.run(no_table, "alpha", "metrics", {}) == empty_expected
    with sqlite3.connect(no_table) as db:
        assert db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='impressions'"
        ).fetchone() is None


def test_metrics_filters_90_day_window_without_deleting_and_old_rate_fails(tmp_path):
    path = tmp_path / "focus.sqlite"
    focus.run(
        path,
        "alpha",
        "context",
        dict(query="penguin", results=[{"summary": "penguin migration", "id": 1}], ms=25, session="s1"),
    )
    old_ts = int(time.time()) - 7776000 - 120
    with sqlite3.connect(path) as db:
        db.execute(
            "INSERT INTO impressions VALUES(?,?,?,?,?,?,?,?)",
            ("old-imp", "alpha", old_ts, 2, 200, 999, "stale", "qhash-old"),
        )

    metrics = focus.run(path, "alpha", "metrics", {})
    assert metrics["calls"] == 1
    assert metrics["p95_ms"] == 25
    assert metrics["ratings"] == {}

    # Read-only metrics must not delete the expired row.
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT COUNT(*) FROM impressions WHERE id='old-imp'").fetchone()[0] == 1

    # Rating an expired impression still fails because rate prunes >90d impressions.
    with pytest.raises(ValueError):
        focus.run(path, "alpha", "rate", dict(id="old-imp", rating="helpful"))


def test_wal_fallback_when_journal_mode_wal_fails(tmp_path, monkeypatch):
    path = tmp_path / "fallback.sqlite"
    real_connect = sqlite3.connect

    class WalFailingConnection:
        def __init__(self, inner):
            self._inner = inner

        def execute(self, sql, *args, **kwargs):
            if sql.strip().upper() == "PRAGMA JOURNAL_MODE=WAL":
                raise sqlite3.OperationalError("WAL not supported")
            return self._inner.execute(sql, *args, **kwargs)

        def __getattr__(self, name):
            return getattr(self._inner, name)

        def __enter__(self):
            self._inner.__enter__()
            return self

        def __exit__(self, *exc):
            return self._inner.__exit__(*exc)

    monkeypatch.setattr(focus.sqlite3, "connect", lambda *a, **kw: WalFailingConnection(real_connect(*a, **kw)))
    res = focus.run(
        path,
        "alpha",
        "context",
        dict(query="penguin", results=[{"summary": "penguin migration", "id": 1}], ms=10),
    )
    assert len(res["results"]) == 1


def test_concurrent_wal_metrics_reads_and_writes(tmp_path):
    path = tmp_path / "focus.sqlite"
    hits = [{"summary": "penguin migration", "id": 1}]
    focus.run(path, "alpha", "context", dict(query="penguin", results=hits, ms=10, session="init"))
    with sqlite3.connect(path) as db:
        assert db.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"

    def writer(worker_id):
        for i in range(25):
            res = focus.run(
                path,
                "alpha",
                "context",
                dict(query="penguin", results=hits, ms=10 + (i % 5), session=f"w{worker_id}-{i}"),
            )
            if i % 5 == 0:
                focus.run(path, "alpha", "rate", dict(id=res["id"], rating="helpful"))

    def reader():
        for _ in range(25):
            m = focus.run(path, "alpha", "metrics", {})
            assert m["calls"] >= 1
            assert m["days"] == 90

    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as executor:
        futures = [
            executor.submit(writer, 1),
            executor.submit(writer, 2),
            executor.submit(reader),
            executor.submit(reader),
        ]
        for fut in futures:
            fut.result()

    final = focus.run(path, "alpha", "metrics", {})
    assert final["calls"] == 51
    assert final["ratings"].get("helpful") == 10
