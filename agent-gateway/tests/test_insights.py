import concurrent.futures
import json
import sqlite3
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from insights import WINDOW_SECONDS, summary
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

