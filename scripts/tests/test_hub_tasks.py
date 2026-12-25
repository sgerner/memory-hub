"""Synthetic Mindwtr snapshots only. No Docker or external storage access."""

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import shutil
import sqlite3
import stat
import subprocess
import sys

import pytest

ROOT = Path(__file__).parents[2]
sys.path.insert(0, str(ROOT / "agent-gateway"))
sys.path.insert(0, str(ROOT / "scripts"))
import hub_tasks as tasks
import outcomes
import work_items


NOW = datetime(2026, 12, 19, 16, tzinfo=timezone.utc)
BUN = shutil.which("bun")
NAME = "a" * 64 + ".json"


def row(sid="1", **fields):
    return {**dict(id=sid, title=f"Review proposal {sid}", status="next", dueDate="2026-12-20"), **fields}


def setup(home, monkeypatch, rows):
    (home / "mindwtr.enabled").touch()
    monkeypatch.setenv("HUB_CALENDAR_TZ", "America/Phoenix")
    monkeypatch.setattr(tasks, "_stat_snapshot", lambda: None)
    monkeypatch.setattr(tasks, "_read", lambda: rows)


def test_disabled_never_executes(tmp_path, monkeypatch):
    monkeypatch.setattr(tasks, "_stat_snapshot", lambda: pytest.fail("should be disabled"))
    monkeypatch.setattr(tasks, "_read", lambda: pytest.fail("should be disabled"))
    assert tasks.collect(tmp_path, now=NOW)["state"] == "unconfigured"
    (tmp_path / "mindwtr.enabled").symlink_to(__file__)
    assert tasks.collect(tmp_path, now=NOW)["state"] == "unconfigured"


def test_empty_is_success_and_reader_uses_fixed_command(tmp_path, monkeypatch):
    (tmp_path / "mindwtr.enabled").touch()
    calls = []

    def invoke(args, **options):
        calls.append(args)
        assert options["check"] and options["timeout"] <= 15
        assert options["stdin"] == options["stderr"] == subprocess.DEVNULL
        if args == ["docker", "exec", "mindwtr-cloud", "sh", "-ec", tasks.STAT_SCRIPT]:
            return subprocess.CompletedProcess(args, 0, stdout=b"1700000000:2\n")
        assert args == ["docker", "exec", "mindwtr-cloud", "bun", "-e", tasks.READER]
        return subprocess.CompletedProcess(args, 0, stdout=b"[]")
    monkeypatch.setattr(tasks.subprocess, "run", invoke)
    snapshot = tasks.collect(tmp_path, now=NOW)
    assert snapshot["state"] == "ok" and not snapshot["items"]
    assert not (tmp_path / "state").exists()
    assert ["docker", "exec", "mindwtr-cloud", "bun", "-e", tasks.READER] in calls

    # Second collect with unchanged stat skips bun reader completely
    calls.clear()
    snapshot2 = tasks.collect(tmp_path, now=NOW)
    assert snapshot2["state"] == "ok" and not snapshot2["items"]
    assert calls == [["docker", "exec", "mindwtr-cloud", "sh", "-ec", tasks.STAT_SCRIPT]]


def test_stat_cache_host_path_hit_miss_and_fallback(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    (home / "mindwtr.enabled").touch()
    cloud = tmp_path / "cloud_data"
    cloud.mkdir()
    target = cloud / NAME
    target.write_text('{"tasks":[],"projects":[]}')
    monkeypatch.setenv("MINDWTR_CLOUD_DATA_DIR", str(cloud))
    monkeypatch.setenv("HUB_CALENDAR_TZ", "America/Phoenix")
    monkeypatch.setattr(tasks.subprocess, "run", lambda *a, **kw: pytest.fail("unexpected subprocess"))

    reads = []
    monkeypatch.setattr(tasks, "_read", lambda: reads.append(1) or [row("1")])

    snap1 = tasks.collect(home, now=NOW)
    assert len(reads) == 1 and [i["key"] for i in snap1["items"]] == ["1"]

    # Unchanged mtime/size hits cache without calling _read()
    snap2 = tasks.collect(home, now=NOW)
    assert len(reads) == 1 and [i["key"] for i in snap2["items"]] == ["1"]

    # Changing size invalidates cache and calls _read() again
    target.write_text('{"tasks":[1],"projects":[]}')
    snap3 = tasks.collect(home, now=NOW)
    assert len(reads) == 2 and [i["key"] for i in snap3["items"]] == ["1"]

    # Invalid/missing cloud dir safely falls back to _read() instead of returning stale cache
    target.unlink()
    snap4 = tasks.collect(home, now=NOW)
    assert len(reads) == 3 and [i["key"] for i in snap4["items"]] == ["1"]


@pytest.mark.parametrize("payload", [None, b"bad data", b"{}", b" " * 1048576 + b"[]"],
                         ids=["timeout", "invalid", "shape", "oversize"])
def test_failure_is_private_and_never_ok(tmp_path, monkeypatch, payload, capsys):
    (tmp_path / "mindwtr.enabled").touch()

    def invoke(args, **options):
        if payload is None:
            raise subprocess.TimeoutExpired("sensitive", 2)
        return subprocess.CompletedProcess(args, 0, stdout=payload)
    monkeypatch.setattr(tasks.subprocess, "run", invoke)
    snapshot = tasks.collect(tmp_path, now=NOW)
    assert snapshot["state"] == "offline" and not snapshot["items"]
    assert "sensitive" not in str(snapshot)
    assert capsys.readouterr() == ("", "")


def test_due_and_waiting_windows_and_stable_replay(tmp_path, monkeypatch):
    rows = [
        row("late", dueDate="2026-12-19T08:59:00-07:00"),
        row("today", dueDate="2026-12-19"),
        row("soon", dueDate="2026-12-22"),
        row("future", dueDate="2026-12-23"),
        row("deferred", startTime="2026-12-20"),
        row("fresh", status="waiting", dueDate=None, updatedAt="2026-12-18T09:00:00-07:00"),
        row("stale", status="waiting", dueDate=None, updatedAt="2026-12-12T09:00:00-07:00"),
        row("later", status="waiting", dueDate=None, reviewAt="2026-12-20"),
        row("review", status="waiting", dueDate=None, reviewAt="2026-12-19"),
    ]
    setup(tmp_path, monkeypatch, rows)
    first = tasks.collect(tmp_path, now=NOW)
    assert first["state"] == "ok"
    assert [item["key"] for item in first["items"]] == ["late", "today", "soon", "review", "stale"]
    assert first["metrics"] == dict(candidates=9, overdue=1, due_soon=2, waiting=2, linked=0, limited=0)
    assert first["items"][-1]["evidence"] == ["task:stale"]
    assert "Follow-up draft" in first["items"][-1]["prepared"]
    rows.reverse()
    second = tasks.collect(tmp_path, now=NOW+timedelta(minutes=5))
    assert [item["revision"] for item in second["items"]] == [item["revision"] for item in first["items"]]
    assert outcomes.run(tmp_path / "outcomes.sqlite", "test", "publish", second,
                        now=int(NOW.timestamp()))["observed"] == 5
    rows[-1]["dueDate"] = "2026-12-18"
    assert tasks.collect(tmp_path, now=NOW)["items"][0]["revision"] != first["items"][0]["revision"]


def test_existing_work_suppresses_source_or_exact_title_and_date(tmp_path, monkeypatch):
    setup(tmp_path, monkeypatch, [row(str(i)) for i in range(1, 6)])
    state = tmp_path / "state"
    state.mkdir()
    db = state / "work.sqlite"
    for fields in [
        dict(title="Linked", evidence_pointers=["task:1"]),
        dict(title="New name", metadata={"mindwtr_task_id": "2"}),
        dict(title="REVIEW   PROPOSAL 3", due_date="2026-12-20"),
        dict(title="Review proposal 4", due_date="2027-12-20"),
    ]:
        work_items.run(str(db), "operator", "create", dict(kind="task", **fields))
    with sqlite3.connect(db) as conn:
        before = conn.execute("SELECT * FROM work_items").fetchall()
    result = tasks.collect(tmp_path, now=NOW)
    assert [item["key"] for item in result["items"]] == ["4", "5"]
    assert result["metrics"]["linked"] == 3
    with sqlite3.connect(db) as conn:
        assert before == conn.execute("SELECT * FROM work_items").fetchall()


@pytest.mark.parametrize("rows", [[row("bad id")], [row(), row()], [row(dueDate="2026-02-31")]])
def test_invalid_identity_or_date_cannot_withdraw_tasks(tmp_path, monkeypatch, rows):
    setup(tmp_path, monkeypatch, rows)
    result = tasks.collect(tmp_path, now=NOW)
    assert result["state"] == "partial" and not result["items"]


def test_unreadable_work_and_excess_volume_are_partial(tmp_path, monkeypatch):
    setup(tmp_path, monkeypatch, [row("a"), row("b")])
    monkeypatch.setattr(tasks, "MAX_ITEMS", 1)
    assert tasks.collect(tmp_path, now=NOW)["state"] == "partial"
    (tmp_path / "state").mkdir()
    (tmp_path / "state/work.sqlite").write_text("unavailable")
    result = tasks.collect(tmp_path, now=NOW)
    assert result["state"] == "partial" and not result["items"]
    assert not tasks._trusted_cache_path(tmp_path / "state/work.sqlite").exists()


def test_trusted_retains_terminal_mindwtr_links_and_skips_terminal_titles(tmp_path, monkeypatch):
    state = tmp_path / "state"
    state.mkdir()
    db = state / "work.sqlite"
    created = [
        ("done", dict(title="Done task link", evidence_pointers=["task:t1"])),
        ("completed", dict(title="Completed mindwtr link", evidence_pointers=["mindwtr:t2"])),
        ("cancelled", dict(title="Cancelled mindwtr_id", metadata={"mindwtr_id": "t5"})),
        ("archived", dict(title="Archived mindwtr_task_id", metadata={"mindwtr_task_id": "t6"})),
        ("done", dict(title="Review proposal t7", due_date="2026-12-20")),
        ("open", dict(title="Open tracked item", due_date="2026-12-20")),
    ]
    for status, fields in created:
        item = work_items.run(str(db), "operator", "create", dict(kind="task", **fields))
        if status != "open":
            work_items.run(str(db), "operator", "update", dict(id=item["id"], status=status))
    # Also cover dict-shaped evidence entries for task and mindwtr categories on terminal rows.
    with sqlite3.connect(db) as conn:
        for wid, ev in [
            ("dict-task", json.dumps([{"category": "task", "id": "t3"}])),
            ("dict-mindwtr", json.dumps([{"category": "mindwtr", "id": "t4"}])),
        ]:
            conn.execute(
                """INSERT INTO work_items
                   (id, kind, title, description, status, owner, due_date, next_step,
                    evidence_json, tags_json, metadata_json, priority_json, version,
                    created_by, updated_by, created_at, updated_at, idempotency_key)
                   VALUES (?, 'task', ?, '', 'closed', 'operator', '2026-12-20', NULL,
                           ?, '[]', '{}', '{}', 1, 'operator', 'operator',
                           '2026-12-19T00:00:00Z', '2026-12-19T00:00:00Z', NULL)""",
                (wid, f"Closed {wid}", ev),
            )

    links, titles = tasks._trusted(db)
    assert links == {"t1", "t2", "t3", "t4", "t5", "t6"}
    assert titles == {("open tracked item", "2026-12-20")}

    setup(tmp_path, monkeypatch, [row(f"t{i}") for i in range(1, 8)])
    result = tasks.collect(tmp_path, now=NOW)
    assert [item["key"] for item in result["items"]] == ["t7"]
    assert result["metrics"]["linked"] == 6


def test_trusted_wal_cache_hit_write_and_checkpoint_invalidation(tmp_path, monkeypatch):
    state = tmp_path / "state"
    state.mkdir()
    db = state / "work.sqlite"
    work_items.run(str(db), "operator", "create", dict(
        kind="task", title="Initial item", due_date="2026-12-20", evidence_pointers=["task:init1"],
    ))

    # Keep a WAL writer open with autocheckpoint disabled so subsequent writes only touch -wal.
    writer = sqlite3.connect(db)
    try:
        assert writer.execute("PRAGMA journal_mode=WAL").fetchone()[0].lower() == "wal"
        writer.execute("PRAGMA wal_autocheckpoint=0")

        links1, titles1 = tasks._trusted(db)
        assert links1 == {"init1"}
        assert titles1 == {("initial item", "2026-12-20")}

        cache_path = tasks._trusted_cache_path(db)
        assert cache_path.exists()
        assert stat.S_IMODE(os.stat(cache_path).st_mode) == 0o600

        # Cache hit: unchanged work.sqlite + work.sqlite-wal skips SQLite completely.
        real_connect = tasks.sqlite3.connect
        monkeypatch.setattr(tasks.sqlite3, "connect", lambda *a, **kw: pytest.fail("expected cache hit"))
        assert tasks._trusted(db) == (links1, titles1)
        monkeypatch.setattr(tasks.sqlite3, "connect", real_connect)

        # WAL write invalidation: append a row into work.sqlite-wal without checkpointing.
        db_stat_before = os.stat(db)
        writer.execute(
            """INSERT INTO work_items
               (id, kind, title, description, status, owner, due_date, next_step,
                evidence_json, tags_json, metadata_json, priority_json, version,
                created_by, updated_by, created_at, updated_at, idempotency_key)
               VALUES ('wal-1', 'task', 'WAL Added', '', 'open', 'operator', '2026-12-21', NULL,
                       '["task:wal1"]', '[]', '{}', '{}', 1, 'operator', 'operator',
                       '2026-12-19T00:00:00Z', '2026-12-19T00:00:00Z', NULL)"""
        )
        writer.commit()
        wal_path = db.with_name(f"{db.name}-wal")
        assert wal_path.exists() and os.stat(wal_path).st_size > 0
        assert (os.stat(db).st_mtime_ns, os.stat(db).st_size) == (db_stat_before.st_mtime_ns, db_stat_before.st_size)

        links2, titles2 = tasks._trusted(db)
        assert links2 == {"init1", "wal1"}
        assert titles2 == {("initial item", "2026-12-20"), ("wal added", "2026-12-21")}

        # Second read after WAL write hits cache again.
        monkeypatch.setattr(tasks.sqlite3, "connect", lambda *a, **kw: pytest.fail("expected cache hit"))
        assert tasks._trusted(db) == (links2, titles2)
        monkeypatch.setattr(tasks.sqlite3, "connect", real_connect)

        # WAL checkpoint invalidation: TRUNCATE flushes WAL to main DB and shrinks -wal.
        stat_before_ckpt = tasks._trusted_stat(db)
        writer.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        assert tasks._trusted_stat(db) != stat_before_ckpt

        connect_calls = []

        def tracked_connect(*args, **kwargs):
            connect_calls.append(args)
            return real_connect(*args, **kwargs)

        monkeypatch.setattr(tasks.sqlite3, "connect", tracked_connect)
        assert tasks._trusted(db) == (links2, titles2)
        assert len(connect_calls) == 1

        # Post-checkpoint read is cached again.
        assert tasks._trusted(db) == (links2, titles2)
        assert len(connect_calls) == 1
    finally:
        writer.close()


def test_trusted_corrupt_cache_missing_db_and_concurrent_change(tmp_path, monkeypatch):
    missing = tmp_path / "missing" / "work.sqlite"
    assert tasks._trusted(missing) == (set(), set())
    assert not tasks._trusted_cache_path(missing).exists()

    state = tmp_path / "state"
    state.mkdir()
    db = state / "work.sqlite"
    work_items.run(str(db), "operator", "create", dict(
        kind="task", title="Fallback item", due_date="2026-12-20", evidence_pointers=["task:fb1"],
    ))
    cache_path = tasks._trusted_cache_path(db)
    stat_key = tasks._trusted_stat(db)

    for bad_payload in [
        "{not valid json",
        json.dumps({"stat": stat_key, "links": "not-a-list", "titles": []}),
        json.dumps({"stat": stat_key, "links": [123], "titles": []}),
        json.dumps({"stat": stat_key, "links": [], "titles": [["missing-due"]]}),
    ]:
        cache_path.write_text(bad_payload, encoding="utf-8")
        links, titles = tasks._trusted(db)
        assert links == {"fb1"}
        assert titles == {("fallback item", "2026-12-20")}
        # Cache is healed with a valid payload.
        assert tasks._load_trusted_cache(cache_path, stat_key) == (links, titles)

    # Concurrent stat change during read skips persisting a potentially stale cache.
    cache_path.unlink()
    stats = iter(["1:100:10|none", "1:200:20|none"])
    monkeypatch.setattr(tasks, "_trusted_stat", lambda _p: next(stats))
    links, titles = tasks._trusted(db)
    assert links == {"fb1"}
    assert titles == {("fallback item", "2026-12-20")}
    assert not cache_path.exists()


def run_reader(tmp_path):
    # Run the exact fixed script with a disposable working directory.
    return subprocess.run([BUN, "-e", tasks.READER], cwd=tmp_path,
                          capture_output=True, timeout=10, text=True)


@pytest.mark.skipif(not BUN, reason="Optional Bun runtime")
def test_reader_only_emits_eligible_minimal_fields(tmp_path):
    cloud = tmp_path / "cloud_data"
    cloud.mkdir()
    fixture = dict(tasks=[
        row("ok", description="private", assignedTo="private", attachments=["private"]),
        row("waiting", status="waiting", reviewAt="2026-01-01", updatedAt="private"),
        row("unplanned", dueDate=None),
        row("list", taskMode="list"),
        row("inactive", projectId="archived"),
        row("quiet", suppressMindwtrReminders=True),
        *(row(status, status=status) for status in ("someday", "reference", "done", "archived")),
        *(row(field, **{field: "deleted"}) for field in (
            "cancelledAt", "completedAt", "purgedAt", "deletedAt", "archivedAt", "projectArchivedAt")),
    ], projects=[dict(id="archived", status="archived")], settings={"private": "private"})
    (cloud / NAME).write_text(json.dumps(fixture))
    process = run_reader(tmp_path)
    assert process.returncode == 0 and not process.stderr
    assert json.loads(process.stdout) == [row("ok"), row("waiting", status="waiting", reviewAt="2026-01-01")]
    assert "private" not in process.stdout and NAME not in process.stdout


@pytest.mark.skipif(not BUN, reason="Optional Bun runtime")
@pytest.mark.parametrize("mode", ["none", "two", "hidden", "name", "bad", "oversize", "symlink"])
def test_reader_namespace_and_input_guards(tmp_path, mode):
    cloud = tmp_path / "cloud_data"
    cloud.mkdir()
    valid = '{"tasks":[],"projects":[]}'
    if mode == "two":
        (cloud / NAME).write_text(valid)
        (cloud / ("b" * 64 + ".json")).write_text(valid)
    elif mode == "hidden":
        (cloud / NAME).write_text(valid)
        (cloud / ".another.json").write_text(valid)
    elif mode == "name":
        (cloud / ("A" * 64 + ".json")).write_text(valid)
    elif mode == "bad":
        (cloud / NAME).write_text("private")
    elif mode == "oversize":
        (cloud / NAME).write_text(valid + " " * (8 * 1024 * 1024))
    elif mode == "symlink":
        (tmp_path / "private").write_text(valid)
        (cloud / NAME).symlink_to(tmp_path / "private")
    process = run_reader(tmp_path)
    assert process.returncode != 0 and not process.stderr and not process.stdout
