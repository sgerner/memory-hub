import concurrent.futures
import json
import sqlite3
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from insights import WINDOW_SECONDS, summary
import focus
import insights
import personal


def test_summary_aggregates_recent_audit_and_focus_outcomes_without_content(tmp_path):
    now = int(time.time())
    activity_path = tmp_path / "activity.sqlite"
    with sqlite3.connect(activity_path) as db:
        db.execute(
            """CREATE TABLE activity(
                ts INTEGER, actor TEXT, tool TEXT, action TEXT, status INTEGER,
                ms INTEGER, bytes INTEGER, feedback TEXT)"""
        )
        db.executemany(
            "INSERT INTO activity VALUES(?,?,?,?,?,?,?,?)",
            [
                (now, "alpha", "focus", "context", 200, 100, 120, None),
                (now, "alpha", "mail", "preview", 503, 250, 3, None),
                (now, "alpha", "operations", "feedback", 200, 20, 15, "helpful"),
                (now, "beta", "knowledge", "search", 403, 40, 20, "irrelevant"),
                (
                    now - WINDOW_SECONDS - 1,
                    "alpha",
                    "old",
                    "action",
                    500,
                    9000,
                    900,
                    None,
                ),
            ],
        )

    focus_path = tmp_path / "focus.sqlite"
    with sqlite3.connect(focus_path) as db:
        db.execute(
            """CREATE TABLE impressions(
                id TEXT PRIMARY KEY, actor TEXT, ts INTEGER, count INTEGER, bytes INTEGER,
                ms INTEGER, rating TEXT, query_hash TEXT)"""
        )
        db.executemany(
            "INSERT INTO impressions VALUES(?,?,?,?,?,?,?,?)",
            [
                ("1", "alpha", now, 2, 300, 110, "missed", "secret-query-hash"),
                ("2", "alpha", now, 0, 0, 150, "helpful", "another-secret"),
                ("3", "beta", now, 1, 80, 60, None, "private"),
                ("4", "alpha", now - WINDOW_SECONDS - 1, 1, 100, 1000, "stale", "old"),
            ],
        )

    result = summary(tmp_path)
    assert [item["name"] for item in result["items"]] == ["alpha", "beta"]
    alpha, beta = result["items"]
    assert alpha == {
        "name": "alpha",
        "calls": 3,
        "p95_ms": 250,
        "bytes": 138,
        "errors": 1,
        "ratings": {"helpful": 2, "missed": 1, "irrelevant": 0, "stale": 0},
        "helpful": 2,
        "abstained": 1,
        "context_calls": 2,
        "context_results": 2,
        "context_bytes": 300,
        "actions": [
            {"tool": "focus", "action": "context", "calls": 1, "errors": 0},
            {"tool": "mail", "action": "preview", "calls": 1, "errors": 1},
            {"tool": "operations", "action": "feedback", "calls": 1, "errors": 0},
        ],
    }
    assert beta["calls"] == 1
    assert beta["p95_ms"] == 40
    assert beta["errors"] == 1
    assert beta["context_calls"] == 1
    assert beta["ratings"]["irrelevant"] == 1
    assert "secret-query-hash" not in json.dumps(result)
    assert "another-secret" not in json.dumps(result)


def test_summary_includes_focus_only_actors_and_missing_databases(tmp_path):
    state = tmp_path / "empty"
    state.mkdir()
    assert summary(state) == {"items": []}
    assert list(state.iterdir()) == []

    with sqlite3.connect(state / "focus.sqlite") as db:
        db.execute(
            """CREATE TABLE impressions(
                id TEXT PRIMARY KEY, actor TEXT, ts INTEGER, count INTEGER, bytes INTEGER,
                ms INTEGER, rating TEXT, query_hash TEXT)"""
        )
        db.execute(
            "INSERT INTO impressions VALUES(?,?,?,?,?,?,?,?)",
            ("focus-only", "solo", int(time.time()), 0, 0, 10, None, "private"),
        )
    item = summary(state)["items"][0]
    assert item["name"] == "solo"
    assert item["calls"] == 0
    assert item["context_calls"] == 1
    assert item["abstained"] == 1
    assert item["p95_ms"] is None


def test_summary_reads_wal_activity_concurrently_with_writes(tmp_path, monkeypatch):
    monkeypatch.setattr(personal, "STATE", tmp_path)
    try:
        personal.audit("alpha", "knowledge", "search", 200, 25, 100)
        with sqlite3.connect(tmp_path / "activity.sqlite") as db:
            assert db.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"

        def writer():
            for i in range(40):
                personal.audit("alpha", "knowledge", "search", 200, 10 + (i % 5), 64)

        def reader():
            snapshots = []
            for _ in range(20):
                result = summary(tmp_path)
                assert result["items"]
                assert result["items"][0]["name"] == "alpha"
                snapshots.append(result["items"][0]["calls"])
            return snapshots

        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as executor:
            futures = [
                executor.submit(writer),
                executor.submit(writer),
                executor.submit(reader),
                executor.submit(reader),
            ]
            for fut in futures:
                fut.result()

        final = summary(tmp_path)
        assert len(final["items"]) == 1
        assert final["items"][0]["name"] == "alpha"
        assert final["items"][0]["calls"] == 81
    finally:
        personal._close_audit()


def test_summary_matches_between_indexed_and_unindexed_focus_databases(tmp_path):
    now = int(time.time())
    indexed_dir = tmp_path / "indexed"
    unindexed_dir = tmp_path / "unindexed"
    indexed_dir.mkdir()
    unindexed_dir.mkdir()

    # Create indexed DB via focus.run, then clear the seed row so both DBs hold identical rows.
    focus.run(
        indexed_dir / "focus.sqlite",
        "seed",
        "context",
        dict(query="penguin", results=[{"summary": "penguin migration", "id": 0}], ms=5),
    )
    with sqlite3.connect(indexed_dir / "focus.sqlite") as db:
        db.execute("DELETE FROM impressions")

    # Create legacy unindexed DB with no secondary indexes.
    with sqlite3.connect(unindexed_dir / "focus.sqlite") as db:
        db.execute(
            """CREATE TABLE impressions(
                id TEXT PRIMARY KEY, actor TEXT, ts INTEGER, count INTEGER, bytes INTEGER,
                ms INTEGER, rating TEXT, query_hash TEXT)"""
        )

    rows = [
        ("1", "alpha", now, 2, 300, 50, "helpful", "q1"),
        ("2", "alpha", now - 10, 0, 0, 75, "missed", "q2"),
        ("3", "alpha", now - 20, -3, -10, 20, "unknown-rating", "q3"),
        ("4", "alpha", now - 30, None, None, 30, None, "q4"),
        ("5", "beta", now - 40, 1, 120, 40, "irrelevant", "q5"),
        ("6", "beta", now - 50, 3, 240, 60, "stale", "q6"),
        ("7", "", now, 1, 50, 10, "helpful", "q7"),
        ("8", None, now, 1, 50, 10, "helpful", "q8"),
        ("9", b"raw-bytes", now, 1, 50, 10, "helpful", "q9"),
        ("10", "alpha", now - WINDOW_SECONDS - 5, 4, 400, 90, "helpful", "q10"),
    ]
    for directory in (indexed_dir, unindexed_dir):
        with sqlite3.connect(directory / "focus.sqlite") as db:
            db.executemany("INSERT INTO impressions VALUES(?,?,?,?,?,?,?,?)", rows)

    indexed_result = summary(indexed_dir)
    unindexed_result = summary(unindexed_dir)
    assert indexed_result == unindexed_result
    assert [item["name"] for item in indexed_result["items"]] == ["alpha", "beta"]
    alpha, beta = indexed_result["items"]
    assert alpha["context_calls"] == 4
    assert alpha["context_results"] == 2
    assert alpha["context_bytes"] == 300
    assert alpha["abstained"] == 1
    assert alpha["ratings"] == {"helpful": 1, "missed": 1, "irrelevant": 0, "stale": 0}
    assert beta["context_calls"] == 2
    assert beta["context_results"] == 4
    assert beta["context_bytes"] == 360
    assert beta["ratings"] == {"helpful": 0, "missed": 0, "irrelevant": 1, "stale": 1}

    with sqlite3.connect(indexed_dir / "focus.sqlite") as db:
        plan = [
            row[3]
            for row in db.execute(
                """EXPLAIN QUERY PLAN
                   SELECT actor,
                          COUNT(*),
                          COALESCE(SUM(CASE WHEN CAST(count AS INTEGER) > 0 THEN CAST(count AS INTEGER) ELSE 0 END), 0),
                          COALESCE(SUM(CASE WHEN CAST(bytes AS INTEGER) > 0 THEN CAST(bytes AS INTEGER) ELSE 0 END), 0),
                          COALESCE(SUM(CASE WHEN count = 0 THEN 1 ELSE 0 END), 0),
                          COALESCE(SUM(CASE WHEN rating = 'helpful' THEN 1 ELSE 0 END), 0),
                          COALESCE(SUM(CASE WHEN rating = 'missed' THEN 1 ELSE 0 END), 0),
                          COALESCE(SUM(CASE WHEN rating = 'irrelevant' THEN 1 ELSE 0 END), 0),
                          COALESCE(SUM(CASE WHEN rating = 'stale' THEN 1 ELSE 0 END), 0)
                   FROM impressions
                   WHERE ts >= ? AND typeof(actor) = 'text' AND actor != ''
                   GROUP BY actor""",
                (now - WINDOW_SECONDS,),
            ).fetchall()
        ]
        assert any("COVERING INDEX" in step for step in plan)
        assert not any(step == "SCAN impressions" for step in plan)
        assert not any("TEMP B-TREE" in step for step in plan)


def test_summary_reads_wal_focus_concurrently_with_writes(tmp_path):
    focus_path = tmp_path / "focus.sqlite"
    hits = [{"summary": "penguin migration", "id": 1}]
    focus.run(focus_path, "alpha", "context", dict(query="penguin", results=hits, ms=12, session="seed"))
    with sqlite3.connect(focus_path) as db:
        assert db.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"

    def writer(worker_id):
        for i in range(25):
            res = focus.run(
                focus_path,
                "alpha",
                "context",
                dict(query="penguin", results=hits, ms=10 + (i % 5), session=f"w{worker_id}-{i}"),
            )
            if i % 5 == 0:
                focus.run(focus_path, "alpha", "rate", dict(id=res["id"], rating="helpful"))

    def reader():
        for _ in range(20):
            res = summary(tmp_path)
            assert res["items"]
            assert res["items"][0]["name"] == "alpha"
            assert res["items"][0]["context_calls"] >= 1

    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as executor:
        futures = [
            executor.submit(writer, 1),
            executor.submit(writer, 2),
            executor.submit(reader),
            executor.submit(reader),
        ]
        for fut in futures:
            fut.result()

    final = summary(tmp_path)
    assert len(final["items"]) == 1
    assert final["items"][0]["name"] == "alpha"
    assert final["items"][0]["context_calls"] == 51
    assert final["items"][0]["ratings"]["helpful"] == 10


def test_summary_activity_query_uses_ts_index_without_analyze(tmp_path, monkeypatch):
    monkeypatch.setattr(personal, "STATE", tmp_path)
    try:
        conn = personal._audit_connection()
        indexes = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='activity'"
            ).fetchall()
        }
        assert {"idx_activity_ts", "idx_activity_actor_ts"}.issubset(indexes)
        assert (
            conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='sqlite_stat1'"
            ).fetchone()
            is None
        )

        captured = []
        orig_connect = insights._connect_readonly

        def traced_connect(path):
            db = orig_connect(path)
            db.set_trace_callback(captured.append)
            return db

        monkeypatch.setattr(insights, "_connect_readonly", traced_connect)
        summary(tmp_path)

        activity_queries = [sql for sql in captured if "FROM activity" in sql]
        assert len(activity_queries) == 1

        plan = [
            row[3]
            for row in conn.execute(
                f"EXPLAIN QUERY PLAN {activity_queries[0]}"
            ).fetchall()
        ]
        assert any(
            "SEARCH activity USING INDEX idx_activity_ts (ts>?)" in step
            for step in plan
        )
        assert not any("idx_activity_actor_ts" in step for step in plan)
        assert not any("SCAN activity" in step for step in plan)
    finally:
        personal._close_audit()




def test_review_and_work_outcomes_are_distinct_and_recent(tmp_path):
    with sqlite3.connect(tmp_path / "work.sqlite") as db:
        db.execute("CREATE TABLE work_item_history(item_id,version,created_at,snapshot_json)")
        for version, status in enumerate(["open", "done", "done", "open", "done"]):
            db.execute("INSERT INTO work_item_history VALUES(1,?,datetime('now'),?)",
                       (version, json.dumps({"status": status, "title": "private"})))
    with sqlite3.connect(tmp_path / "radar.sqlite") as db:
        db.execute("CREATE TABLE radar_items(status,reviewed_at)")
        db.execute("INSERT INTO radar_items VALUES ('accepted',unixepoch()),('dismissed',0),('dismissed',unixepoch())")
    with sqlite3.connect(tmp_path / "focus.sqlite") as db:
        db.execute("CREATE TABLE impressions(actor,ts,count,bytes,rating)")
        db.execute("INSERT INTO impressions VALUES('a',unixepoch(),1,42,'saved_repeat')")
    result = summary(tmp_path)
    assert result["outcomes"] == {"accepted": 1, "dismissed": 1, "completed": 1, "saved_repeat": 1}
    assert result["items"][0]["helpful"] == 1
    assert "private" not in json.dumps(result)


def test_summary_activity_sql_edge_cases_and_nearest_rank_p95(tmp_path):
    now = int(time.time())
    with sqlite3.connect(tmp_path / "activity.sqlite") as db:
        db.execute(
            """CREATE TABLE activity(
                ts INTEGER, actor TEXT, tool TEXT, action TEXT, status INTEGER,
                ms INTEGER, bytes INTEGER, feedback TEXT)"""
        )
        rows = [
            # Filtered out actors (empty, NULL, blob)
            (now, "", "focus", "context", 200, 10, 10, "helpful"),
            (now, None, "focus", "context", 200, 10, 10, "helpful"),
            (now, b"bytes-actor", "focus", "context", 200, 10, 10, "helpful"),
            # Actor with NULL ms only, negative bytes, NULL status, non-text tool/action, unknown feedback
            (now, "nullms", None, "act", None, None, -50, "unknown"),
            (now, "nullms", "tool-a", None, 200, None, None, 999),
            # Actor with 20 latencies 10..200 -> nearest-rank p95 is index 18 (190)
            *[
                (now, "p95_20", "t", "a", 200, (i + 1) * 10, 5, None)
                for i in range(20)
            ],
            # Actor with 21 latencies: negative clamped to 0, plus 1..20 -> index 19 (19)
            (now, "p95_21", "z_tool", "b_act", 400, -15, -5, "stale"),
            *[
                (now, "p95_21", "a_tool", "a_act", 200, i + 1, 1, "missed" if i == 0 else None)
                for i in range(20)
            ],
        ]
        db.executemany("INSERT INTO activity VALUES(?,?,?,?,?,?,?,?)", rows)

    result = summary(tmp_path)
    by_name = {item["name"]: item for item in result["items"]}
    assert list(by_name) == ["nullms", "p95_20", "p95_21"]

    assert by_name["nullms"] == {
        "name": "nullms",
        "calls": 2,
        "p95_ms": None,
        "bytes": 0,
        "errors": 1,
        "ratings": {"helpful": 0, "missed": 0, "irrelevant": 0, "stale": 0},
        "helpful": 0,
        "abstained": 0,
        "context_calls": 0,
        "context_results": 0,
        "context_bytes": 0,
        "actions": [],
    }
    assert by_name["p95_20"]["calls"] == 20
    assert by_name["p95_20"]["p95_ms"] == 190
    assert by_name["p95_20"]["bytes"] == 100
    assert by_name["p95_21"]["calls"] == 21
    assert by_name["p95_21"]["p95_ms"] == 19
    assert by_name["p95_21"]["errors"] == 1
    assert by_name["p95_21"]["ratings"] == {
        "helpful": 0,
        "missed": 1,
        "irrelevant": 0,
        "stale": 1,
    }
    assert by_name["p95_21"]["actions"] == [
        {"tool": "a_tool", "action": "a_act", "calls": 20, "errors": 0},
        {"tool": "z_tool", "action": "b_act", "calls": 1, "errors": 1},
    ]


def test_summary_indexed_and_legacy_parity_query_plans_and_readonly(tmp_path, monkeypatch):
    from datetime import datetime, timezone
    import radar
    import work_items

    now = int(time.time())
    indexed_dir = tmp_path / "indexed"
    legacy_dir = tmp_path / "legacy"
    indexed_dir.mkdir()
    legacy_dir.mkdir()

    # Build indexed v3 databases
    monkeypatch.setattr(personal, "STATE", indexed_dir)
    try:
        personal._audit_connection()
    finally:
        personal._close_audit()
    radar.run(str(indexed_dir / "radar.sqlite"), "seed", "inbox", {})
    work_items.run(str(indexed_dir / "work.sqlite"), "seed", "list", {})

    # Build legacy unindexed v2 databases (without new v3 indexes)
    with sqlite3.connect(legacy_dir / "activity.sqlite") as db:
        db.execute(
            """CREATE TABLE activity(
                ts INTEGER, actor TEXT, tool TEXT, action TEXT, status INTEGER,
                ms INTEGER, bytes INTEGER, feedback TEXT)"""
        )
    with sqlite3.connect(legacy_dir / "radar.sqlite") as db:
        for stmt in radar._SCHEMA_STATEMENTS:
            db.execute(stmt)
        db.execute("ALTER TABLE radar_items ADD COLUMN scope TEXT NOT NULL DEFAULT ''")
        db.execute("ALTER TABLE radar_items ADD COLUMN intent TEXT NOT NULL DEFAULT '{}'")
        db.execute("CREATE INDEX radar_scope ON radar_items(scope)")
        db.execute("ALTER TABLE radar_evidence ADD COLUMN snapshot TEXT")
        db.execute(
            """CREATE TABLE radar_versions (
                category TEXT NOT NULL, source_id TEXT NOT NULL, revision INTEGER NOT NULL,
                PRIMARY KEY(category,source_id))"""
        )
        db.execute("PRAGMA user_version = 2")
    legacy_v1_radar_dir = tmp_path / "legacy-v1-radar"
    legacy_v1_radar_dir.mkdir()
    with sqlite3.connect(legacy_v1_radar_dir / "radar.sqlite") as db:
        db.executescript(radar._SCHEMA + "PRAGMA user_version = 1;")
    with sqlite3.connect(legacy_dir / "work.sqlite") as db:
        for stmt in work_items._SCHEMA_STATEMENTS:
            if "idx_work_item_history_created_at" in stmt:
                continue
            db.execute(stmt)
        db.execute("PRAGMA user_version = 2")

    iso_recent = datetime.fromtimestamp(now - 60, timezone.utc).isoformat()
    space_recent = datetime.fromtimestamp(now - 120, timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    iso_old = datetime.fromtimestamp(now - WINDOW_SECONDS - 3600, timezone.utc).isoformat()
    space_old = datetime.fromtimestamp(now - WINDOW_SECONDS - 7200, timezone.utc).strftime("%Y-%m-%d %H:%M:%S")

    activity_rows = [
        (now - 10, "alpha", "focus", "context", 200, 120, 200, "helpful"),
        (now - 20, "alpha", "mail", "preview", 500, 300, 50, None),
        (now - WINDOW_SECONDS - 5, "alpha", "old", "act", 500, 999, 999, "missed"),
        (now - 15, "beta", "work", "list", 200, 45, 80, "stale"),
    ]
    radar_rows = [
        ("r1", "commitment", "t1", "k1", "accepted", "alice", now - 1000, "bob", now - 10),
        ("r2", "commitment", "t2", "k2", "accepted", "alice", now - 1000, "bob", now - WINDOW_SECONDS - 10),
        ("r3", "commitment", "t3", "k3", "dismissed", "alice", now - 1000, "bob", now - 20),
        ("r4", "commitment", "t4", "k4", "needs_review", "alice", now - 1000, None, None),
    ]
    # Include representative historical volume (>30 days old) so the 30-day
    # cutoff is selective and planner assertions reflect real workloads.
    work_history_rows = []
    for idx in range(400):
        old_open = datetime.fromtimestamp(
            now - WINDOW_SECONDS - 86400 * (idx % 90 + 5), timezone.utc
        ).isoformat()
        old_done = datetime.fromtimestamp(
            now - WINDOW_SECONDS - 86400 * (idx % 90 + 2), timezone.utc
        ).strftime("%Y-%m-%d %H:%M:%S")
        work_history_rows.append(
            (f"w-hist-{idx}", 1, "alice", "create", json.dumps({"status": "open"}), "[]", old_open)
        )
        work_history_rows.append(
            (f"w-hist-{idx}", 2, "alice", "update", json.dumps({"status": "done"}), '["status"]', old_done)
        )
    work_history_rows.extend([
        # ISO-8601 T-separated recent completion
        ("w-iso", 1, "alice", "create", json.dumps({"status": "open"}), "[]", iso_old),
        ("w-iso", 2, "alice", "update", json.dumps({"status": "done"}), '["status"]', iso_recent),
        # Space-separated datetime('now')-style recent completion
        ("w-space", 1, "alice", "create", json.dumps({"status": "open"}), "[]", space_old),
        ("w-space", 2, "alice", "update", json.dumps({"status": "completed"}), '["status"]', space_recent),
        # Old completion outside 30-day window
        ("w-old", 1, "alice", "create", json.dumps({"status": "open"}), "[]", iso_old),
        ("w-old", 2, "alice", "update", json.dumps({"status": "done"}), '["status"]', iso_old),
        # Later edit to already-completed item should not count
        ("w-edit", 1, "alice", "create", json.dumps({"status": "done"}), "[]", iso_old),
        ("w-edit", 2, "alice", "update", json.dumps({"status": "done"}), '["title"]', iso_recent),
    ])

    for directory in (indexed_dir, legacy_dir):
        with sqlite3.connect(directory / "activity.sqlite") as db:
            db.executemany("INSERT INTO activity VALUES(?,?,?,?,?,?,?,?)", activity_rows)
        with sqlite3.connect(directory / "radar.sqlite") as db:
            db.executemany(
                "INSERT INTO radar_items(id,kind,title,dedup_key,status,created_by,created_at,reviewed_by,reviewed_at) "
                "VALUES(?,?,?,?,?,?,?,?,?)",
                radar_rows,
            )
        with sqlite3.connect(directory / "work.sqlite") as db:
            db.executemany("INSERT INTO work_item_history VALUES(?,?,?,?,?,?,?)", work_history_rows)
    with sqlite3.connect(legacy_v1_radar_dir / "radar.sqlite") as db:
        db.executemany(
            "INSERT INTO radar_items(id,kind,title,dedup_key,status,created_by,created_at,reviewed_by,reviewed_at) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            radar_rows,
        )

    legacy_bytes_before = {
        path: path.read_bytes()
        for path in (
            legacy_dir / "radar.sqlite",
            legacy_dir / "work.sqlite",
            legacy_v1_radar_dir / "radar.sqlite",
        )
    }

    captured_by_db = {}
    orig_connect = insights._connect_readonly

    def traced_connect(path):
        db = orig_connect(path)
        queries = captured_by_db.setdefault(Path(path).name, [])
        db.set_trace_callback(queries.append)
        return db

    monkeypatch.setattr(insights, "_connect_readonly", traced_connect)
    indexed_result = summary(indexed_dir)
    monkeypatch.setattr(insights, "_connect_readonly", orig_connect)
    legacy_result = summary(legacy_dir)
    legacy_v1_radar_result = summary(legacy_v1_radar_dir)

    assert json.dumps(indexed_result, sort_keys=True) == json.dumps(legacy_result, sort_keys=True)
    assert indexed_result["outcomes"] == {"accepted": 1, "dismissed": 1, "completed": 2}
    assert legacy_v1_radar_result["outcomes"] == {"accepted": 1, "dismissed": 1}

    # Verify read-only guarantee: legacy DBs were not mutated or migrated
    for path, before in legacy_bytes_before.items():
        assert path.read_bytes() == before
    with sqlite3.connect(legacy_v1_radar_dir / "radar.sqlite") as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 1
        assert "radar_items_reviewed" not in {
            r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()
        }
    with sqlite3.connect(legacy_dir / "radar.sqlite") as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 2
        assert "radar_items_reviewed" not in {
            r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()
        }
    with sqlite3.connect(legacy_dir / "work.sqlite") as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 2
        assert "idx_work_item_history_created_at" not in {
            r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()
        }

    # Verify EXPLAIN QUERY PLAN on indexed v3 DBs
    activity_queries = [q for q in captured_by_db["activity.sqlite"] if "FROM activity" in q]
    assert len(activity_queries) == 1
    with sqlite3.connect(indexed_dir / "activity.sqlite") as db:
        plan = [r[3] for r in db.execute(f"EXPLAIN QUERY PLAN {activity_queries[0]}").fetchall()]
        assert any("SEARCH activity USING INDEX idx_activity_ts (ts>?)" in step for step in plan), plan
        assert not any("idx_activity_actor_ts" in step for step in plan), plan
        assert not any("SCAN activity" in step for step in plan), plan

    radar_queries = [q for q in captured_by_db["radar.sqlite"] if "FROM radar_items" in q]
    assert len(radar_queries) == 1
    with sqlite3.connect(indexed_dir / "radar.sqlite") as db:
        plan = [r[3] for r in db.execute(f"EXPLAIN QUERY PLAN {radar_queries[0]}").fetchall()]
        assert any("radar_items_reviewed" in step and "SEARCH radar_items" in step for step in plan), plan
        assert not any("SCAN radar_items" in step for step in plan), plan

    work_queries = [q for q in captured_by_db["work.sqlite"] if "FROM work_item_history" in q]
    assert len(work_queries) == 1
    with sqlite3.connect(indexed_dir / "work.sqlite") as db:
        for analyzed in (False, True):
            if analyzed:
                db.execute("ANALYZE")
            plan = [r[3] for r in db.execute(f"EXPLAIN QUERY PLAN {work_queries[0]}").fetchall()]
            assert any(
                "SEARCH work_item_history USING INDEX idx_work_item_history_created_at" in step
                for step in plan
            ), (analyzed, plan)
            assert any(
                "SEARCH prev USING INDEX sqlite_autoindex_work_item_history_1" in step
                for step in plan
            ), (analyzed, plan)
            assert not any("SCAN work_item_history" in step for step in plan), (analyzed, plan)
            assert not any(
                "SCAN h USING INDEX sqlite_autoindex_work_item_history_1" in step
                for step in plan
            ), (analyzed, plan)

