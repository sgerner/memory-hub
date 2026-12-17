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


def test_explain_tracks_all_four_gates_and_rating_adjustment(tmp_path):
    path = tmp_path / "focus.sqlite"

    def call(action="context", **args):
        return focus.run(path, "alpha", action, args)

    # Default and explain=False omit explanation.
    base_hits = [{"summary": "penguin migration", "id": 1}]
    assert "explanation" not in call(query="penguin", results=base_hits, ms=10, session="s0")
    assert "explanation" not in call(query="penguin", results=base_hits, ms=10, session="s0", explain=False)
    assert "explanation" not in call(query="penguin", results=base_hits, ms=10, session="s0", explain=None)

    # Invalid non-boolean explain raises ValueError.
    for bad in ("true", "false", 1, 0, [], {}):
        with pytest.raises(ValueError):
            call(query="penguin", results=base_hits, ms=10, explain=bad)

    # Seed one hit into session "s1" so it triggers session_dedup on the next call.
    seen_hit = {"summary": "penguin seen before", "id": "seen-1"}
    call(query="penguin", results=[seen_hit], ms=5, session="s1")

    oversized = {"summary": "penguin " + ("z" * 400), "id": "big-1"}
    candidates = [
        {"summary": "unrelated recipe note", "id": "lex-1"},   # lexical_mismatch
        seen_hit,                                              # session_dedup
        oversized,                                             # byte_budget
        {"summary": "penguin match one", "id": "ok-1"},        # selected (1/1 at depth=1)
        {"summary": "penguin match two", "id": "cap-1"},       # depth_cap
        {"summary": "unrelated trailing", "id": "cap-2"},      # depth_cap (counted when cap reached)
    ]
    res = call(
        query="penguin",
        results=candidates,
        ms=12,
        session="s1",
        depth=1,
        budget=200,
        explain=True,
    )
    assert [h["id"] for h in res["results"]] == ["ok-1"]
    fexp = res["explanation"]["focus"]
    assert fexp == {
        "candidates": 6,
        "selected": 1,
        "depth": 1,
        "depth_cap": 1,
        "budget_bytes": 200,
        "used_bytes": res["bytes"],
        "semantic": False,
        "rating_adjusted": False,
        "dropped": {
            "depth_cap": 2,
            "lexical_mismatch": 1,
            "byte_budget": 1,
            "session_dedup": 1,
        },
    }
    assert fexp["selected"] + sum(fexp["dropped"].values()) == fexp["candidates"]

    # depth=0 counts all candidates under depth_cap.
    zero = call(query="penguin", results=candidates, ms=8, depth=0, explain=True)
    assert zero["results"] == []
    assert zero["explanation"]["focus"]["depth_cap"] == 0
    assert zero["explanation"]["focus"]["dropped"] == {
        "depth_cap": 6,
        "lexical_mismatch": 0,
        "byte_budget": 0,
        "session_dedup": 0,
    }

    # semantic=True bypasses lexical_mismatch.
    sem = call(
        query="automobile",
        semantic=True,
        results=[{"summary": "electric car", "id": "car-1"}],
        ms=4,
        explain=True,
    )
    assert [h["id"] for h in sem["results"]] == ["car-1"]
    assert sem["explanation"]["focus"]["semantic"] is True
    assert sem["explanation"]["focus"]["dropped"]["lexical_mismatch"] == 0

    # Rating adjustment sets rating_adjusted=True only when it actually changes effective depth.
    imp = call(query="glacier", results=[{"summary": "glacier melt", "id": "g1"}], ms=9, explain=True)
    assert imp["explanation"]["focus"]["depth"] == 2
    assert imp["explanation"]["focus"]["rating_adjusted"] is False

    call("rate", id=imp["id"], rating="missed")
    boosted = call(query="glacier", results=[{"summary": "glacier melt", "id": "g1"}], ms=9, explain=True)
    assert boosted["explanation"]["focus"]["depth"] == 3
    assert boosted["explanation"]["focus"]["depth_cap"] == 6
    assert boosted["explanation"]["focus"]["rating_adjusted"] is True

    # Explicit depth override disables rating_adjusted.
    overridden = call(query="glacier", results=[{"summary": "glacier melt", "id": "g1"}], ms=9, depth=3, explain=True)
    assert overridden["explanation"]["focus"]["rating_adjusted"] is False

    # Helpful rating does not adjust depth.
    call("rate", id=boosted["id"], rating="helpful")
    steady = call(query="glacier", results=[{"summary": "glacier melt", "id": "g1"}], ms=9, explain=True)
    assert steady["explanation"]["focus"]["depth"] == 2
    assert steady["explanation"]["focus"]["rating_adjusted"] is False

    # Privacy invariant: no query text persisted in focus.sqlite.
    raw_db = path.read_bytes()
    assert b"penguin" not in raw_db
    assert b"glacier" not in raw_db


def test_explain_has_no_observer_effect_on_selection_bytes_or_dedup(tmp_path):
    plain_db = tmp_path / "plain.sqlite"
    exp_db = tmp_path / "explained.sqlite"

    plain_hits = [
        {"category": "agent", "id": f"m{i}", "summary": f"penguin migration note {i}"}
        for i in range(4)
    ]
    explained_hits = [
        dict(h, explanation={"score": 0.9 - i * 0.1, "signals": {"bm25": 0.8}, "padding": "x" * 500})
        for i, h in enumerate(plain_hits)
    ]

    # Tight budget fits 2 plain hits, but would fit 0 hits if per-hit explanation were counted.
    budget = 160
    r_plain = focus.run(plain_db, "alpha", "context", dict(query="penguin", results=plain_hits, ms=10, session="s", budget=budget))
    r_exp = focus.run(exp_db, "alpha", "context", dict(query="penguin", results=explained_hits, ms=10, session="s", budget=budget, explain=True))

    assert len(r_plain["results"]) == 2
    assert [h["id"] for h in r_exp["results"]] == [h["id"] for h in r_plain["results"]]
    assert r_exp["bytes"] == r_plain["bytes"]
    assert r_exp["depth"] == r_plain["depth"]
    # Per-hit explanations remain attached in explained output.
    assert all(isinstance(h.get("explanation"), dict) for h in r_exp["results"])
    assert r_exp["explanation"]["focus"]["used_bytes"] == r_plain["bytes"]
    assert r_exp["explanation"]["focus"]["dropped"]["byte_budget"] == 2

    # Cross-mode session dedup: plain -> explained and explained -> plain must share fingerprints.
    r_plain_to_exp = focus.run(plain_db, "alpha", "context", dict(query="penguin", results=explained_hits[:2], ms=10, session="s", budget=budget, explain=True))
    assert r_plain_to_exp["results"] == []
    assert r_plain_to_exp["explanation"]["focus"]["dropped"]["session_dedup"] == 2

    r_exp_to_plain = focus.run(exp_db, "alpha", "context", dict(query="penguin", results=plain_hits[:2], ms=10, session="s", budget=budget))
    assert r_exp_to_plain["results"] == []

    # Per-hit explanation strings must not leak into SQLite.
    assert b"bm25" not in exp_db.read_bytes()
    assert b"x" * 50 not in exp_db.read_bytes()

