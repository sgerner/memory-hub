import json
import sqlite3

import pytest
import proposals
from proposals import run


def test_immutable_review(tmp_path):
    def call(action, **args):
        return run(tmp_path / "queue", "owner", action, args, {"obsidian": tmp_path})

    args = dict(
        root="obsidian",
        operation="create",
        name="Note.md",
        content="One",
        request_id="a",
    )
    ref = call("propose", **args)["id"]
    assert ref == call("pending")["items"][0]["id"]
    assert not (tmp_path / "Note.md").exists()
    with pytest.raises(ValueError):
        call("propose", **dict(args, content="Two"))
    digest = call("review", id=ref, decision="approve")["sha256"]
    assert digest
    with pytest.raises(ValueError):
        call("review", id=ref, decision="approve")
    change = dict(args, operation="append", expectedSha256=digest, request_id="b")
    second = call("propose", **change)
    (tmp_path / "Note.md").write_text("Three")
    assert call("review", id=second["id"], decision="approve")["status"] == "conflict"
    assert (tmp_path / "Note.md").read_text() == "Three"
    with pytest.raises(ValueError):
        call("propose", **dict(args, name="../a.md"))


def test_legacy_user_version_zero_proposals_db_upgrades_atomically_and_skips_ddl(
    tmp_path, monkeypatch
):
    path = tmp_path / "changes.sqlite"
    with sqlite3.connect(path) as db:
        db.execute(
            """CREATE TABLE proposals(
              id TEXT PRIMARY KEY, actor TEXT, requested INTEGER, body TEXT,
              status TEXT DEFAULT 'pending', reviewer TEXT, result TEXT)"""
        )
        body = json.dumps(
            {
                "root": "obsidian",
                "operation": "create",
                "name": "Note.md",
                "content": "Hello",
            }
        )
        db.execute(
            "INSERT INTO proposals VALUES('p1','alice',1700000001,?,'pending',NULL,NULL)",
            (body,),
        )
        db.execute(
            "INSERT INTO proposals VALUES('p2','alice',1700000002,?,'applied','owner','abc')",
            (body,),
        )
        assert db.execute("PRAGMA user_version").fetchone()[0] == 0

    pending = run(path, "owner", "pending", {}, {"obsidian": tmp_path})["items"]
    history = run(path, "owner", "history", {}, {"obsidian": tmp_path})["items"]
    assert [item["id"] for item in pending] == ["p1"]
    assert [item["id"] for item in history] == ["p2"]

    with sqlite3.connect(path) as db:
        assert (
            db.execute("PRAGMA user_version").fetchone()[0]
            == proposals._SCHEMA_VERSION
        )
        indexes = {
            row[0]
            for row in db.execute(
                "SELECT name FROM sqlite_master WHERE type='index'"
            )
        }
    assert {
        "proposals_status_requested",
        "proposals_history_requested",
    }.issubset(indexes)

    # Subsequent calls hit the per-file schema cache and skip DDL and user_version.
    orig_connect = proposals.sqlite3.connect
    statements = []

    def traced_connect(*cargs, **ckwargs):
        conn = orig_connect(*cargs, **ckwargs)
        conn.set_trace_callback(statements.append)
        return conn

    monkeypatch.setattr(proposals.sqlite3, "connect", traced_connect)
    assert run(path, "owner", "pending", {}, {"obsidian": tmp_path})["items"][0]["id"] == "p1"
    assert run(path, "owner", "history", {}, {"obsidian": tmp_path})["items"][0]["id"] == "p2"
    assert not any("CREATE " in sql.upper() for sql in statements)
    assert not any("PRAGMA user_version" in sql for sql in statements)

    # Clearing the cache falls back to the PRAGMA user_version fast check without DDL.
    statements.clear()
    proposals._INITIALIZED.clear()
    assert run(path, "owner", "pending", {}, {"obsidian": tmp_path})["items"][0]["id"] == "p1"
    assert not any("CREATE " in sql.upper() for sql in statements)
    assert any("PRAGMA user_version" in sql for sql in statements)


def test_proposals_migration_rolls_back_cleanly_on_failure(tmp_path, monkeypatch):
    path = tmp_path / "broken_changes.sqlite"
    broken_statements = proposals._SCHEMA_STATEMENTS[:1] + ("INVALID SQL STATEMENT",)
    monkeypatch.setattr(proposals, "_SCHEMA_STATEMENTS", broken_statements)

    with pytest.raises(sqlite3.OperationalError):
        run(path, "owner", "pending", {}, {"obsidian": tmp_path})

    with sqlite3.connect(path) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 0
        objects = db.execute(
            "SELECT name FROM sqlite_master WHERE type IN ('table', 'index')"
        ).fetchall()
    assert objects == []


def test_proposals_queries_use_composite_and_partial_indexes_without_temp_btree(
    tmp_path,
):
    path = tmp_path / "changes_plans.sqlite"
    run(path, "owner", "pending", {}, {"obsidian": tmp_path})

    queries = [
        (
            "pending",
            "SELECT * FROM proposals WHERE status='pending' ORDER BY requested DESC LIMIT 20",
            "proposals_status_requested",
        ),
        (
            "history",
            "SELECT * FROM proposals WHERE status!='pending' ORDER BY requested DESC LIMIT 20",
            "proposals_history_requested",
        ),
    ]

    with sqlite3.connect(path) as db:
        for label, sql, expected_index in queries:
            plan = [
                row[3] for row in db.execute(f"EXPLAIN QUERY PLAN {sql}").fetchall()
            ]
            joined = " | ".join(plan)
            assert f"USING INDEX {expected_index}" in joined, f"{label}: {joined}"
            assert "USE TEMP B-TREE" not in joined.upper(), f"{label}: {joined}"
            assert all(
                step != "SCAN proposals" for step in plan
            ), f"{label}: {joined}"

