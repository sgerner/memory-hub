import concurrent.futures
import sqlite3
import time
import tracemalloc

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

        cutoff = int(time.time()) - focus._METRICS_WINDOW_SECONDS
        metrics_plan = plan(
            focus._METRICS_SQL,
            ("alpha", cutoff, "alpha", cutoff),
        )
        impressions_steps = [step for step in metrics_plan if "impressions" in step]
        assert len(impressions_steps) == 2
        assert all(
            "SEARCH impressions USING COVERING INDEX idx_impressions_actor_ts (actor=? AND ts>?)" in step
            for step in impressions_steps
        )
        assert not any(step.startswith("SCAN impressions") for step in metrics_plan)
        indexes = {
            row[0]
            for row in db.execute(
                "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='impressions'"
            ).fetchall()
        }
        assert "idx_impressions_actor_ts" in indexes
        assert "idx_impressions_actor_ms" not in indexes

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

    # First context call already pruned seen + impressions; second call within window amortizes DELETEs.
    ctx_cached_sql = trace_call("context", dict(query="penguin", results=hits, ms=11, session="s2"))
    assert not any("CREATE " in s.upper() for s in ctx_cached_sql)
    assert not any("DELETE FROM seen" in s for s in ctx_cached_sql)
    assert not any("DELETE FROM impressions" in s for s in ctx_cached_sql)

    # When pruning window resets, retention deletes remain scoped per action.
    focus._PRUNE_STATE.clear()
    rate_sql = trace_call("rate", dict(id=first["id"], rating="helpful"))
    assert not any("CREATE " in s.upper() for s in rate_sql)
    assert not any("DELETE FROM seen" in s for s in rate_sql)
    assert any("DELETE FROM impressions" in s for s in rate_sql)

    focus._PRUNE_STATE.clear()
    ctx_sql = trace_call("context", dict(query="penguin", results=hits, ms=12, session="s3"))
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


def test_short_token_queries_match_and_reject_unrelated_hits(tmp_path):
    path = tmp_path / "focus.sqlite"
    cases = [
        ("CI/CD", "Migrated CI/CD pipeline to GitHub Actions", "Weekly grocery list"),
        ("PR #42", "Merged PR #42 for auth retry fix", "Quarterly travel itinerary"),
        ("Go DB", "Go DB connection pool tuning notes", "Weekend hiking trails"),
        ("C++", "Updated C++ compiler flags for release", "C language pointer primer"),
        ("S3 UI", "Built S3 UI bucket browser component", "Kitchen renovation checklist"),
    ]
    hashes = {}
    empty_hash = focus.fingerprint([])

    for idx, (query, matching_summary, unrelated_summary) in enumerate(cases):
        # Matching summary alone passes with lexical_mismatch == 0.
        match_only = focus.run(
            path,
            "alpha",
            "context",
            dict(
                query=query,
                results=[{"id": f"m-{idx}", "summary": matching_summary}],
                ms=8,
                explain=True,
            ),
        )
        assert [h["id"] for h in match_only["results"]] == [f"m-{idx}"]
        assert match_only["explanation"]["focus"]["dropped"]["lexical_mismatch"] == 0

        # Mixed candidates keep the matching hit and drop the unrelated hit as lexical_mismatch.
        mixed = focus.run(
            path,
            "alpha",
            "context",
            dict(
                query=query,
                results=[
                    {"id": f"u-{idx}", "summary": unrelated_summary},
                    {"id": f"m2-{idx}", "summary": matching_summary},
                ],
                ms=9,
                explain=True,
            ),
        )
        assert [h["id"] for h in mixed["results"]] == [f"m2-{idx}"]
        assert mixed["explanation"]["focus"]["dropped"]["lexical_mismatch"] == 1

        with sqlite3.connect(path) as db:
            qhash = db.execute(
                "SELECT query_hash FROM impressions WHERE id=?", (match_only["id"],)
            ).fetchone()[0]
        assert qhash != empty_hash
        hashes[query] = qhash

    # All 5 short-token queries must produce distinct query_hash values.
    assert len(set(hashes.values())) == len(cases)

    # Primary >=3-char queries keep their exact legacy query_hash.
    primary_imp = focus.run(
        path,
        "alpha",
        "context",
        dict(query="penguin migration", results=[{"id": "p1", "summary": "penguin migration"}], ms=5),
    )
    with sqlite3.connect(path) as db:
        primary_hash = db.execute(
            "SELECT query_hash FROM impressions WHERE id=?", (primary_imp["id"],)
        ).fetchone()[0]
        assert primary_hash == focus.fingerprint(sorted(focus.words("penguin migration")))
        assert primary_hash not in hashes.values()

        # Index check on short-token query_hash lookup.
        plan = [
            row[3]
            for row in db.execute(
                "EXPLAIN QUERY PLAN SELECT rating FROM impressions WHERE actor=? AND query_hash=? "
                "AND rating IS NOT NULL ORDER BY rowid DESC LIMIT 1",
                ("alpha", hashes["CI/CD"]),
            ).fetchall()
        ]
        assert any("idx_impressions_actor_query_rated" in step for step in plan)
        assert not any(step.startswith("SCAN ") for step in plan)

    # Privacy invariant: zero plaintext short-token queries or summaries persisted on disk.
    raw_db = path.read_bytes()
    for token in (b"CI/CD", b"ci/cd", b"PR #42", b"Go DB", b"C++", b"c++", b"S3 UI", b"grocery"):
        assert token not in raw_db


def test_short_token_rating_isolation_and_blank_or_punctuation_queries(tmp_path):
    path = tmp_path / "focus.sqlite"

    def call(action="context", **args):
        return focus.run(path, "alpha", action, args)

    cicd_hits = [{"id": "c1", "summary": "CI/CD pipeline failure triage"}]
    godb_hits = [{"id": "g1", "summary": "Go DB transaction timeout"}]

    # Rate "CI/CD" as irrelevant -> lowers depth for "CI/CD" only.
    first_cicd = call(query="CI/CD", results=cicd_hits, ms=10, explain=True)
    assert first_cicd["depth"] == 2
    assert first_cicd["explanation"]["focus"]["rating_adjusted"] is False

    call("rate", id=first_cicd["id"], rating="irrelevant")

    second_cicd = call(query="CI/CD", results=cicd_hits, ms=10, explain=True)
    assert second_cicd["depth"] == 1
    assert second_cicd["explanation"]["focus"]["rating_adjusted"] is True

    # Unrelated short-token query "Go DB" stays at default depth 2 with rating_adjusted=False.
    godb = call(query="Go DB", results=godb_hits, ms=10, explain=True)
    assert [h["id"] for h in godb["results"]] == ["g1"]
    assert godb["depth"] == 2
    assert godb["explanation"]["focus"]["rating_adjusted"] is False

    # Pure punctuation and whitespace-only queries skip the lexical gate instead of dropping hits.
    punct_a = call(query="???", results=godb_hits, ms=7, explain=True)
    punct_b = call(query="---", results=godb_hits, ms=7, explain=True)
    assert [h["id"] for h in punct_a["results"]] == ["g1"]
    assert punct_a["explanation"]["focus"]["dropped"]["lexical_mismatch"] == 0
    assert [h["id"] for h in punct_b["results"]] == ["g1"]
    assert punct_b["explanation"]["focus"]["dropped"]["lexical_mismatch"] == 0

    # Blank query skips lexical gate AND skips rating lookup / depth adjustment.
    blank_1 = call(query="   ", results=godb_hits, ms=6, explain=True)
    assert [h["id"] for h in blank_1["results"]] == ["g1"]
    assert blank_1["depth"] == 2
    assert blank_1["explanation"]["focus"]["rating_adjusted"] is False

    call("rate", id=blank_1["id"], rating="irrelevant")
    blank_2 = call(query="\t  \n", results=godb_hits, ms=6, explain=True)
    assert [h["id"] for h in blank_2["results"]] == ["g1"]
    assert blank_2["depth"] == 2
    assert blank_2["explanation"]["focus"]["rating_adjusted"] is False

    # Punctuation queries have distinct hashes and never collide with fingerprint([]).
    empty_hash = focus.fingerprint([])
    with sqlite3.connect(path) as db:
        ha = db.execute("SELECT query_hash FROM impressions WHERE id=?", (punct_a["id"],)).fetchone()[0]
        hb = db.execute("SELECT query_hash FROM impressions WHERE id=?", (punct_b["id"],)).fetchone()[0]
    assert ha != hb
    assert ha != empty_hash
    assert hb != empty_hash


def test_short_token_natural_language_stopwords_filtered(tmp_path):
    path = tmp_path / "focus.sqlite"

    def call(action="context", **args):
        return focus.run(path, "alpha", action, args)

    # Natural-language short-token questions reject unrelated summaries containing
    # common 1-2 char English stopwords ("is", "in", "on", "to", "of", "it").
    cases = [
        ("What is AI?", "AI model evaluation notes", "The lunch menu is in the kitchen"),
        ("Where is CI?", "CI build pipeline status", "The meeting is on Tuesday to review it"),
        ("What is in Go?", "Go concurrency patterns", "Coffee is in the breakroom of building B"),
        ("What is C++?", "C++ memory safety guidelines", "The report is ready for review"),
    ]
    for idx, (query, matching_summary, unrelated_summary) in enumerate(cases):
        res = call(
            query=query,
            results=[
                {"id": f"u1-{idx}", "summary": unrelated_summary},
                {"id": f"u2-{idx}", "summary": "Status is green in production"},
                {"id": f"m-{idx}", "summary": matching_summary},
            ],
            ms=8,
            explain=True,
        )
        assert [h["id"] for h in res["results"]] == [f"m-{idx}"]
        assert res["explanation"]["focus"]["dropped"]["lexical_mismatch"] == 2

    # Technical 1-2 char tokens remain preserved in short_tokens().
    for token in ("go", "c", "r", "id", "db", "ui", "ai", "ci", "cd", "pr", "c++"):
        assert token in focus.short_tokens(f"What is in {token}?")

    # Cross-phrasing query_hash equivalence and rating reuse between "What is AI?" and "AI".
    ai_hits = [{"id": "ai-1", "summary": "AI inference latency notes"}]
    nl_first = call(query="What is AI?", results=ai_hits, ms=9, explain=True)
    bare_first = call(query="AI", results=ai_hits, ms=9, explain=True)
    assert nl_first["depth"] == 2
    assert bare_first["depth"] == 2

    with sqlite3.connect(path) as db:
        nl_hash = db.execute(
            "SELECT query_hash FROM impressions WHERE id=?", (nl_first["id"],)
        ).fetchone()[0]
        bare_hash = db.execute(
            "SELECT query_hash FROM impressions WHERE id=?", (bare_first["id"],)
        ).fetchone()[0]
    assert nl_hash == bare_hash
    assert nl_hash == focus.fingerprint({"v": "short", "tokens": ["ai"]})

    call("rate", id=nl_first["id"], rating="irrelevant")
    bare_after_rate = call(query="AI", results=ai_hits, ms=9, explain=True)
    assert bare_after_rate["depth"] == 1
    assert bare_after_rate["explanation"]["focus"]["rating_adjusted"] is True

    # Stopword-only short query produces an empty fallback set and falls through to
    # the raw-query branch without stopword-based lexical filtering.
    assert focus.short_tokens("is it in") == set()
    stopword_only = call(
        query="is it in",
        results=[{"id": "s1", "summary": "Quarterly roadmap draft"}],
        ms=7,
        explain=True,
    )
    assert [h["id"] for h in stopword_only["results"]] == ["s1"]
    assert stopword_only["explanation"]["focus"]["dropped"]["lexical_mismatch"] == 0
    with sqlite3.connect(path) as db:
        sw_hash = db.execute(
            "SELECT query_hash FROM impressions WHERE id=?", (stopword_only["id"],)
        ).fetchone()[0]
    assert sw_hash == focus.fingerprint({"v": "raw", "query": "is it in"})
    assert sw_hash != focus.fingerprint([])

    # Privacy invariant: no plaintext queries or summaries persisted in SQLite.
    raw_db = path.read_bytes()
    for text in (b"What is AI?", b"is it in", b"breakroom", b"concurrency"):
        assert text not in raw_db


def test_mixed_short_token_queries_retain_short_and_symbol_tokens(tmp_path):
    path = tmp_path / "focus.sqlite"
    cases = [
        ("Go timeout", "Go concurrency patterns and goroutines", "Weekly grocery list"),
        ("AI latency", "AI model evaluation rubric", "Kitchen renovation checklist"),
        ("DB migration", "DB connection pool sizing guide", "Weekend hiking trails"),
        ("S3 upload", "S3 bucket lifecycle policy", "Quarterly travel itinerary"),
        ("C++ compiler", "C++ memory safety guidelines", "C language pointer primer"),
        ("C# runtime", "C# async task guidelines", "C language pointer primer"),
        ("PR #42 auth", "Merged PR #42 yesterday", "Office supply inventory"),
        ("UI layout", "UI accessibility contrast audit", "Lunch menu options"),
    ]
    for idx, (query, matching_summary, unrelated_summary) in enumerate(cases):
        res = focus.run(
            path,
            "alpha",
            "context",
            dict(
                query=query,
                results=[
                    {"id": f"u-{idx}", "summary": unrelated_summary},
                    {"id": f"m-{idx}", "summary": matching_summary},
                ],
                ms=7,
                explain=True,
            ),
        )
        assert [h["id"] for h in res["results"]] == [f"m-{idx}"], f"Failed for query={query!r}"
        assert res["explanation"]["focus"]["dropped"]["lexical_mismatch"] == 1

    # C++ mixed query must never match a summary that only mentions C.
    cpp_vs_c = focus.run(
        path,
        "alpha",
        "context",
        dict(
            query="C++ templates",
            results=[{"id": "c-only", "summary": "C language pointer primer"}],
            ms=5,
            explain=True,
        ),
    )
    assert cpp_vs_c["results"] == []
    assert cpp_vs_c["explanation"]["focus"]["dropped"]["lexical_mismatch"] == 1


def test_morphological_stems_and_slash_expansion_recall_and_precision(tmp_path):
    path = tmp_path / "focus.sqlite"

    morph_cases = [
        ("deploying", "Production deploy checklist", "Weekly grocery list"),
        ("deployments", "Deployed service to staging", "Weekend hiking trails"),
        ("migrating", "Database migration runbook", "Kitchen renovation checklist"),
        ("migrations", "Migrate legacy user table", "Quarterly travel itinerary"),
        ("retries", "Auth retry backoff strategy", "Office supply inventory"),
        ("retried", "Retrying webhook delivery", "Lunch menu options"),
        ("caching", "HTTP cache invalidation rules", "Garden watering schedule"),
        ("configuring", "Gateway configuration reference", "Book club reading list"),
        ("crashes", "Worker crash dump analysis", "Holiday flight booking"),
        ("debugging", "Debug memory leak in worker", "Coffee bean roast notes"),
        ("verification", "Verify backup snapshot integrity", "Gym workout routine"),
    ]
    for idx, (query, matching_summary, unrelated_summary) in enumerate(morph_cases):
        res = focus.run(
            path,
            "alpha",
            "context",
            dict(
                query=query,
                results=[
                    {"id": f"mu-{idx}", "summary": unrelated_summary},
                    {"id": f"mm-{idx}", "summary": matching_summary},
                ],
                ms=6,
                explain=True,
            ),
        )
        assert [h["id"] for h in res["results"]] == [f"mm-{idx}"], f"Failed morph pair: {query!r}"
        assert res["explanation"]["focus"]["dropped"]["lexical_mismatch"] == 1

    # Slash-versus-spaced bidirectional matching.
    slash_cases = [
        ("CI/CD", "CI CD pipeline rollout notes", "Weekly grocery list"),
        ("CI CD", "Migrated CI/CD workflow to runners", "Weekend hiking trails"),
        ("UI/UX", "UX research interview synthesis", "Kitchen renovation checklist"),
        ("UX design", "UI/UX component library audit", "Quarterly travel itinerary"),
    ]
    for idx, (query, matching_summary, unrelated_summary) in enumerate(slash_cases):
        res = focus.run(
            path,
            "alpha",
            "context",
            dict(
                query=query,
                results=[
                    {"id": f"su-{idx}", "summary": unrelated_summary},
                    {"id": f"sm-{idx}", "summary": matching_summary},
                ],
                ms=6,
                explain=True,
            ),
        )
        assert [h["id"] for h in res["results"]] == [f"sm-{idx}"], f"Failed slash pair: {query!r}"
        assert res["explanation"]["focus"]["dropped"]["lexical_mismatch"] == 1

    # Single-character slash segments ("a", "b") must not be expanded from "a/b".
    ab_res = focus.run(
        path,
        "alpha",
        "context",
        dict(
            query="a/b",
            results=[
                {"id": "single-b", "summary": "Building b conference room schedule"},
                {"id": "exact-ab", "summary": "Ran an A/B pricing experiment"},
            ],
            ms=5,
            explain=True,
        ),
    )
    assert [h["id"] for h in ab_res["results"]] == ["exact-ab"]
    assert ab_res["explanation"]["focus"]["dropped"]["lexical_mismatch"] == 1


def test_mixed_query_hash_stability_and_rating_isolation(tmp_path):
    path = tmp_path / "focus.sqlite"

    def call(action="context", **args):
        return focus.run(path, "alpha", action, args)

    pure_hit = [{"id": "t1", "summary": "Timeout budget tuning notes"}]
    mixed_hit = [{"id": "g1", "summary": "Go timeout handling notes"}]

    # Pure >=3-char query keeps exact legacy query_hash.
    pure = call(query="timeout", results=pure_hit, ms=8, explain=True)
    mixed = call(query="Go timeout", results=mixed_hit, ms=8, explain=True)
    pure_short = call(query="CI/CD", results=[{"id": "c1", "summary": "CI/CD pipeline"}], ms=8)

    with sqlite3.connect(path) as db:
        pure_hash = db.execute(
            "SELECT query_hash FROM impressions WHERE id=?", (pure["id"],)
        ).fetchone()[0]
        mixed_hash = db.execute(
            "SELECT query_hash FROM impressions WHERE id=?", (mixed["id"],)
        ).fetchone()[0]
        short_hash = db.execute(
            "SELECT query_hash FROM impressions WHERE id=?", (pure_short["id"],)
        ).fetchone()[0]

    assert pure_hash == focus.fingerprint(sorted(focus.words("timeout")))
    assert mixed_hash == focus.fingerprint({"v": "short", "tokens": ["go", "timeout"]})
    assert short_hash == focus.fingerprint({"v": "short", "tokens": ["ci/cd"]})
    assert len({pure_hash, mixed_hash, short_hash}) == 3

    # Rating the mixed query must not affect the single-word query's depth.
    call("rate", id=mixed["id"], rating="irrelevant")

    mixed_after = call(query="Go timeout", results=mixed_hit, ms=8, explain=True)
    assert mixed_after["depth"] == 1
    assert mixed_after["explanation"]["focus"]["rating_adjusted"] is True

    pure_after = call(query="timeout", results=pure_hit, ms=8, explain=True)
    assert pure_after["depth"] == 2
    assert pure_after["explanation"]["focus"]["rating_adjusted"] is False

    # Privacy invariant: no plaintext queries or summaries stored on disk.
    raw_db = path.read_bytes()
    for text in (b"Go timeout", b"timeout", b"CI/CD", b"goroutines", b"pricing"):
        assert text not in raw_db


def test_provenance_tokens_included_in_lexical_gate_with_prefix_stripping(tmp_path):
    path = tmp_path / "focus.sqlite"

    cases = [
        (
            "jwt.py",
            {
                "id": "code-jwt",
                "summary": "Rotate signing keys every 30 days",
                "provenance": "repo: acme/api:src/auth/jwt.py",
            },
        ),
        (
            "acme/api",
            {
                "id": "code-repo",
                "summary": "Enforce strict bearer token audience checks",
                "provenance": "repo: acme/api:src/auth/jwt.py",
            },
        ),
        (
            "billing-team@northwind.example",
            {
                "id": "email-sender",
                "summary": "Updated Q4 invoice approval workflow",
                "provenance": "from: billing-team@northwind.example",
            },
        ),
        (
            "failover.md",
            {
                "id": "doc-path",
                "summary": "Primary region promotion checklist",
                "provenance": "file: docs/runbooks/failover.md",
            },
        ),
        (
            "sre-oncall",
            {
                "id": "author-by",
                "summary": "Raise alert threshold during maintenance windows",
                "provenance": "decision · source: slack · by: sre-oncall",
            },
        ),
    ]
    unrelated_hit = {
        "id": "unrelated",
        "summary": "Weekend dinner recipe notes",
        "provenance": "file: personal/recipes/pasta.txt",
    }

    for query, matching_hit in cases:
        res = focus.run(
            path,
            "alpha",
            "context",
            dict(
                query=query,
                results=[unrelated_hit, matching_hit],
                ms=7,
                explain=True,
            ),
        )
        assert [h["id"] for h in res["results"]] == [matching_hit["id"]], f"Failed for query={query!r}"
        assert res["explanation"]["focus"]["dropped"]["lexical_mismatch"] == 1

    # Unrelated query and structural label-only queries must still drop with lexical_mismatch.
    labeled_hits = [
        {
            "id": "lbl-1",
            "summary": "Rotate signing keys every 30 days",
            "provenance": "repo: acme/api:src/auth/jwt.py · supersedes: #abc123",
        },
        {
            "id": "lbl-2",
            "summary": "Primary region promotion checklist",
            "provenance": "file: docs/runbooks/failover.md · superseded by: #def456",
        },
        {
            "id": "lbl-3",
            "summary": "Raise alert threshold during maintenance windows",
            "provenance": "source: slack · by: sre-oncall",
        },
    ]
    for non_matching_query in ("grocery list", "repo", "file", "source", "supersedes", "superseded"):
        res = focus.run(
            path,
            "alpha",
            "context",
            dict(
                query=non_matching_query,
                results=labeled_hits,
                ms=6,
                explain=True,
            ),
        )
        assert res["results"] == [], f"Unexpected match for query={non_matching_query!r}"
        assert res["explanation"]["focus"]["dropped"]["lexical_mismatch"] == len(labeled_hits)

    # Missing, None, empty, or non-string provenance values fall back cleanly to summary tokens.
    edge_hits = [
        {"id": "no-prov", "summary": "Fallback summary alpha"},
        {"id": "none-prov", "summary": "Fallback summary alpha", "provenance": None},
        {"id": "empty-prov", "summary": "Fallback summary alpha", "provenance": "   "},
        {"id": "int-prov", "summary": "Fallback summary alpha", "provenance": 12345},
        {"id": "list-prov", "summary": "Fallback summary alpha", "provenance": ["repo: acme/api"]},
    ]
    edge_res = focus.run(
        path,
        "alpha",
        "context",
        dict(query="fallback", results=edge_hits, depth=4, budget=4000, ms=5, explain=True),
    )
    assert [h["id"] for h in edge_res["results"]] == [h["id"] for h in edge_hits]
    assert edge_res["explanation"]["focus"]["dropped"]["lexical_mismatch"] == 0

    # Non-string provenance does not crash or falsely match on non-matching query.
    edge_miss = focus.run(
        path,
        "alpha",
        "context",
        dict(query="acme/api", results=edge_hits, depth=4, budget=4000, ms=5, explain=True),
    )
    assert edge_miss["results"] == []
    assert edge_miss["explanation"]["focus"]["dropped"]["lexical_mismatch"] == len(edge_hits)

    # Privacy invariant: focus.sqlite must not store plaintext provenance strings.
    raw_db = path.read_bytes()
    for secret in (
        b"acme/api",
        b"jwt.py",
        b"billing-team@northwind.example",
        b"failover.md",
        b"sre-oncall",
        b"pasta.txt",
    ):
        assert secret not in raw_db


def test_generic_provenance_words_do_not_open_the_lexical_gate(tmp_path):
    path = tmp_path / "focus.sqlite"
    hits = [
        {"id": "code", "summary": "Rotate signing keys",
         "provenance": "decision · repo: acme/api:src/auth/jwt.py · source: agent · by: claude"},
        {"id": "mail", "summary": "Invoice workflow",
         "provenance": "from: billing-team@northwind.example"},
        {"id": "doc", "summary": "Promotion checklist",
         "provenance": "file: docs/runbooks/failover.md · superseded by codex: outdated notes"},
    ]
    for query in ("decision", "agent", "claude", "codex", "outdated", "py", "api", "src",
                  "auth", "com", "example", "docs", "runbooks", "md", "billing"):
        res = focus.run(path, "alpha", "context",
                        dict(query=query, results=hits, depth=4, budget=4000, ms=1))
        assert res["results"] == [], query
    for query, expected in (("src/auth/jwt.py", "code"), ("docs/runbooks/failover.md", "doc")):
        res = focus.run(path, "alpha", "context",
                        dict(query=query, results=hits, depth=4, budget=4000, ms=1))
        assert [h["id"] for h in res["results"]] == [expected], query


def test_metrics_sql_aggregation_matches_reference_across_edge_cases(tmp_path):
    path = tmp_path / "focus.sqlite"
    focus.run(path, "seed", "preferences", dict(depth=2))

    now = int(time.time())
    old_ts = now - focus._METRICS_WINDOW_SECONDS - 600
    rows = []

    def add(actor, ts, count, size, ms, rating=None):
        rows.append((f"id-{len(rows)}", actor, ts, count, size, ms, rating, "qh"))

    # Actor with only expired rows -> empty metrics.
    add("expired_only", old_ts, 0, 500, 999, "helpful")

    # Percentile boundary sizes: 1, 2, 19, 20, 21.
    for size in (1, 2, 19, 20, 21):
        actor = f"n_{size}"
        for i in range(size):
            add(actor, now - i, i % 2, 10 + i, (size - i) * 10, "helpful" if i == 0 else None)

    # Rich actor: ties, NULL ms, abstentions, all standard ratings, empty string, custom rating, expired rows.
    rating_cycle = (
        None,
        "",
        "helpful",
        "saved_repeat",
        "missed",
        "irrelevant",
        "stale",
        "custom_tag",
    )
    for i in range(105):
        ms = None if i % 25 == 0 else (i % 17) * 5
        add(
            "mixed",
            now - i * 100,
            0 if i % 3 == 0 else (i % 4) + 1,
            25 * (i % 7),
            ms,
            rating_cycle[i % len(rating_cycle)],
        )
    for i in range(20):
        add("mixed", old_ts - i, 0, 9999, 99999, "stale")

    with sqlite3.connect(path) as db:
        db.executemany("INSERT INTO impressions VALUES(?,?,?,?,?,?,?,?)", rows)

    def reference_metrics(actor):
        with sqlite3.connect(path) as db:
            fetched = db.execute(
                """SELECT rating, count, bytes, ms FROM impressions
                   WHERE actor=? AND ts >= ?
                   ORDER BY ms""",
                (actor, now - focus._METRICS_WINDOW_SECONDS),
            ).fetchall()
        ratings = {}
        for rating, *_ in fetched:
            if rating:
                ratings[rating] = ratings.get(rating, 0) + 1
        return {
            "calls": len(fetched),
            "ratings": ratings,
            "days": 90,
            "abstained": sum(r[1] == 0 for r in fetched),
            "bytes": sum(r[2] for r in fetched),
            "p95_ms": fetched[(95 * len(fetched) - 1) // 100][3] if fetched else None,
        }

    for actor in ("missing_actor", "expired_only", "n_1", "n_2", "n_19", "n_20", "n_21", "mixed"):
        assert focus.run(path, actor, "metrics", {}) == reference_metrics(actor), actor


def test_metrics_legacy_index_migration_and_readonly_compat(tmp_path):
    path = tmp_path / "legacy-focus.sqlite"
    now = int(time.time())
    with sqlite3.connect(path) as db:
        db.executescript(
            """
            CREATE TABLE impressions(
              id TEXT PRIMARY KEY, actor TEXT, ts INTEGER, count INTEGER, bytes INTEGER,
              ms INTEGER, rating TEXT, query_hash TEXT);
            CREATE TABLE seen(
              actor TEXT, session TEXT, item TEXT, ts INTEGER, PRIMARY KEY(actor,session,item));
            CREATE TABLE limits(actor TEXT PRIMARY KEY, depth INTEGER, budget INTEGER);
            CREATE INDEX idx_impressions_ts ON impressions(ts, actor, count, bytes, rating);
            CREATE INDEX idx_impressions_actor_ms ON impressions(actor, ms, ts, rating, count, bytes);
            """
        )
        db.executemany(
            "INSERT INTO impressions VALUES(?,?,?,?,?,?,?,?)",
            [
                ("r1", "alpha", now - 10, 0, 0, 12, None, "q1"),
                ("r2", "alpha", now - 5, 2, 120, 45, "helpful", "q2"),
                ("old", "alpha", now - focus._METRICS_WINDOW_SECONDS - 50, 1, 900, 999, "stale", "q3"),
            ],
        )

    expected = {
        "calls": 2,
        "ratings": {"helpful": 1},
        "days": 90,
        "abstained": 1,
        "bytes": 120,
        "p95_ms": 45,
    }
    # Read-only metrics works before migration without altering schema.
    assert focus.run(path, "alpha", "metrics", {}) == expected
    with sqlite3.connect(path) as db:
        indexes_before = {
            r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()
        }
    assert "idx_impressions_actor_ms" in indexes_before
    assert "idx_impressions_actor_ts" not in indexes_before

    # Next write initializes the new index and drops the legacy ms-first index.
    focus.run(path, "alpha", "preferences", dict(depth=2))
    with sqlite3.connect(path) as db:
        indexes_after = {
            r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()
        }
    assert "idx_impressions_actor_ts" in indexes_after
    assert "idx_impressions_actor_ms" not in indexes_after
    assert focus.run(path, "alpha", "metrics", {}) == expected


def test_metrics_bounded_memory_without_streaming_rows(tmp_path):
    path = tmp_path / "scale-focus.sqlite"
    focus.run(path, "alpha", "preferences", dict(depth=2))

    now = int(time.time())
    old_ts = now - focus._METRICS_WINDOW_SECONDS - 1000
    recent_n = 10_000
    old_n = 10_000
    rows = [
        (
            f"r-{i}",
            "alpha",
            now - (i % 100_000),
            0 if i % 4 == 0 else 2,
            100,
            (i % 100) + 1,
            "helpful" if i % 10 == 0 else None,
            "qh",
        )
        for i in range(recent_n)
    ]
    rows.extend(
        (f"o-{i}", "alpha", old_ts - i, 0, 500, 9999, "stale", "qh")
        for i in range(old_n)
    )
    with sqlite3.connect(path) as db:
        db.executemany("INSERT INTO impressions VALUES(?,?,?,?,?,?,?,?)", rows)

    # Warm up connection/module caches, then assert peak Python heap stays tiny.
    first = focus.run(path, "alpha", "metrics", {})
    tracemalloc.start()
    try:
        result = focus.run(path, "alpha", "metrics", {})
        _, peak_bytes = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert result == first == {
        "calls": recent_n,
        "ratings": {"helpful": recent_n // 10},
        "days": 90,
        "abstained": recent_n // 4,
        "bytes": recent_n * 100,
        "p95_ms": 95,
    }
    assert peak_bytes < 256 * 1024, f"Expected bounded Python memory, got {peak_bytes} bytes"
