import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from work_items import run  # noqa: E402


@pytest.fixture()
def db(tmp_path):
    return str(tmp_path / "work-items.db")


def create(db, actor="alice", **overrides):
    args = {
        "kind": "commitment",
        "title": "Ship the report",
        "description": "Quarterly report",
        "owner": "alice",
        "due_date": "2026-01-15",
        "next_step": "Draft outline",
        "evidence_pointers": ["memory:agent/42", "https://example.invalid/doc"],
    }
    args.update(overrides)
    return run(db, actor, "create", args)


def test_create_defaults_and_get_shared_workspace(db):
    created = create(db)
    item = created["item"]
    assert created["id"] == item["id"]
    assert item["kind"] == "commitment"
    assert item["type"] == "commitment"
    assert item["title"] == "Ship the report"
    assert item["status"] == "open"
    assert item["owner"] == "alice"
    assert item["due_date"] == "2026-01-15"
    assert item["due"] == "2026-01-15"
    assert item["next_step"] == "Draft outline"
    assert item["evidence_pointers"][0] == "memory:agent/42"
    assert item["evidence"] == item["evidence_pointers"]
    assert item["version"] == 1
    assert item["created_by"] == "alice"
    assert item["updated_by"] == "alice"
    assert item["created_at"] and item["updated_at"]

    # A different actor in the same trusted workspace can read it.
    fetched = run(db, "bob", "get", {"id": item["id"]})
    assert fetched["item"] == item
    assert fetched["id"] == item["id"]


def test_create_owner_defaults_to_actor_and_kind_aliases(db):
    # owner omitted means "use the actor" for create.
    result = run(db, "carol", "create", {
        "kind": "decisions", "title": "Use SQLite", "description": "Chosen",
    })
    assert result["item"]["kind"] == "decision"
    assert result["item"]["owner"] == "carol"
    assert result["item"]["description"] == "Chosen"
    assert result["item"]["evidence_pointers"] == []
    assert result["item"]["due_date"] is None


@pytest.mark.parametrize("kind,plural", [
    ("commitment", "commitments"),
    ("decision", "decisions"),
    ("handoff", "handoffs"),
    ("objective", "objectives"),
])
def test_all_kinds(db, kind, plural):
    singular = run(db, "a", "create", {"kind": kind, "title": kind})["item"]
    assert singular["kind"] == kind
    listed = run(db, "a", "list", {"kind": plural})
    assert [i["id"] for i in listed["items"]] == [singular["id"]]


def test_list_filters_pagination_and_total(db):
    a = create(db, title="Alpha", owner="alice")["item"]
    b = create(db, title="Beta", kind="objective", owner="bob", status="in_progress",
               next_step="Beta step")["item"]
    c = create(db, title="Gamma", kind="handoff", owner="alice", status="done")["item"]

    all_items = run(db, "x", "list", {})
    assert all_items["total"] == 3
    assert [i["id"] for i in all_items["items"]] == [a["id"], b["id"], c["id"]]
    assert all_items["work_items"] == all_items["items"]

    assert [i["id"] for i in run(db, "x", "list", {"owner": "alice"})["items"]] == [a["id"], c["id"]]
    assert [i["id"] for i in run(db, "x", "list", {"status": "done"})["items"]] == [c["id"]]
    assert [i["id"] for i in run(db, "x", "list", {"search": "beta"})["items"]] == [b["id"]]

    page = run(db, "x", "list", {"limit": 2, "offset": 2})
    assert [i["id"] for i in page["items"]] == [c["id"]]
    assert page["total"] == 3 and page["has_more"] is False
    first = run(db, "x", "list", {"limit": 2})
    assert first["has_more"] is True


def test_list_overdue(db):
    create(db, title="Late", due_date="2000-01-01")
    create(db, title="Future", due_date="2999-01-01")
    create(db, title="Done late", due_date="2000-01-01", status="done")
    overdue = run(db, "x", "list", {"overdue": True})
    assert [i["title"] for i in overdue["items"]] == ["Late"]


def test_update_optimistic_concurrency_and_history(db):
    item = create(db)["item"]
    updated = run(db, "bob", "update", {
        "id": item["id"], "expected_version": 1,
        "status": "in_progress", "next_step": "Write draft",
    })
    assert updated["item"]["version"] == 2
    assert updated["item"]["status"] == "in_progress"
    assert updated["item"]["next_step"] == "Write draft"
    assert updated["item"]["updated_by"] == "bob"
    assert updated["item"]["created_by"] == "alice"

    with pytest.raises(ValueError, match="version conflict"):
        run(db, "bob", "update", {
            "id": item["id"], "expected_version": 1, "status": "done",
        })

    again = run(db, "alice", "update", {
        "id": item["id"], "expected_version": 2, "status": "done",
        "due_date": None, "evidence_pointers": ["memory:agent/99"],
    })["item"]
    assert again["version"] == 3
    assert again["due_date"] is None
    assert again["evidence_pointers"] == ["memory:agent/99"]

    history = run(db, "anyone", "history", {"id": item["id"]})
    assert history["id"] == item["id"]
    entries = history["history"]
    assert [e["version"] for e in entries] == [1, 2, 3]
    assert [e["actor"] for e in entries] == ["alice", "bob", "alice"]
    assert entries[0]["action"] == "create"
    assert entries[1]["status"] == "in_progress"
    assert "status" in entries[1]["changed_fields"]
    assert entries[2]["item"]["status"] == "done"
    assert entries[2]["snapshot"]["version"] == 3


def test_get_specific_version(db):
    item = create(db)["item"]
    run(db, "bob", "update", {"id": item["id"], "expected_version": 1, "title": "Renamed"})
    old = run(db, "x", "get", {"id": item["id"], "version": 1})
    assert old["item"]["title"] == "Ship the report"
    assert old["item"]["version"] == 1


def test_idempotent_create_replay(db):
    payload = {"kind": "objective", "title": "Grow", "idempotency_key": "req-1"}
    first = run(db, "alice", "create", payload)
    second = run(db, "alice", "create", dict(payload))
    assert second["item"] == first["item"]
    assert run(db, "alice", "list", {})["total"] == 1

    with pytest.raises(ValueError, match="idempotency"):
        run(db, "alice", "create", {**payload, "title": "Different"})


def test_idempotent_create_with_client_id(db):
    payload = {"id": "item-1", "kind": "decision", "title": "Decide", "owner": "alice"}
    first = run(db, "alice", "create", payload)
    assert first["item"]["id"] == "item-1"
    second = run(db, "bob", "create", dict(payload))
    assert second["item"]["id"] == "item-1"
    assert run(db, "alice", "list", {})["total"] == 1
    with pytest.raises(ValueError):
        run(db, "alice", "create", {**payload, "title": "Other"})


def test_idempotent_update_replay_does_not_bump_version(db):
    item = create(db)["item"]
    payload = {
        "id": item["id"], "expected_version": 1,
        "status": "blocked", "idempotency_key": "upd-1",
    }
    first = run(db, "alice", "update", payload)
    assert first["item"]["version"] == 2
    second = run(db, "alice", "update", dict(payload))
    assert second["item"] == first["item"]
    assert run(db, "alice", "history", {"id": item["id"]})["total"] == 2

    with pytest.raises(ValueError, match="idempotency"):
        run(db, "alice", "update", {**payload, "status": "done"})


def test_update_without_expected_version_is_unconditional(db):
    item = create(db)["item"]
    updated = run(db, "bob", "update", {"id": item["id"], "title": "New title"})
    assert updated["item"]["version"] == 2
    assert updated["item"]["title"] == "New title"


def test_evidence_and_alias_fields(db):
    result = run(db, "alice", "create", {
        "type": "handoff", "name": "Hand over keys",
        "assigned_to": "dave", "deadline": "2026-02-01T09:30:00Z",
        "next_action": "Pair review", "evidence": "memory:agent/7",
        "content": "Details here",
    })
    item = result["item"]
    assert item["kind"] == "handoff"
    assert item["title"] == "Hand over keys"
    assert item["owner"] == "dave"
    assert item["due_date"] == "2026-02-01T09:30:00Z"
    assert item["next_step"] == "Pair review"
    assert item["evidence_pointers"] == ["memory:agent/7"]
    assert item["description"] == "Details here"

    with_evidence_obj = run(db, "alice", "create", {
        "kind": "decision", "title": "Pick vendor",
        "evidence_pointers": [{"memory_id": "m-1", "category": "agent"}],
    })
    assert with_evidence_obj["item"]["evidence_pointers"] == [
        {"memory_id": "m-1", "category": "agent"}
    ]


def test_title_falls_back_to_description(db):
    result = run(db, "alice", "create", {
        "kind": "commitment", "description": "Only a description",
    })
    assert result["item"]["title"] == "Only a description"


def test_durability_across_calls(db):
    item = create(db)["item"]
    assert Path(db).exists()
    assert run(db, "z", "get", {"id": item["id"]})["item"]["id"] == item["id"]


@pytest.mark.parametrize("args", [
    {},
    {"kind": "commitment"},
    {"kind": "commitment", "title": ""},
    {"kind": "commitment", "title": "   "},
    {"kind": "nonsense", "title": "x"},
    {"kind": "commitment", "title": "x" * 501},
    {"kind": "commitment", "title": "x", "status": "banana"},
    {"kind": "commitment", "title": "x", "due_date": "2026-13-01"},
    {"kind": "commitment", "title": "x", "due_date": "tomorrow"},
    {"kind": "commitment", "title": "x", "owner": ""},
    {"kind": "commitment", "title": "x", "evidence_pointers": ["ok"] * 51},
    {"kind": "commitment", "title": "x", "evidence_pointers": [object()]},
    {"kind": "commitment", "title": "x", "bogus_field": 1},
    {"kind": "commitment", "title": "x", "created_by": "mallory"},
    {"kind": "commitment", "title": 42},
    {"kind": "commitment", "title": "x", "next_step": 42},
])
def test_create_validation(db, args):
    with pytest.raises(ValueError):
        run(db, "alice", "create", args)
    assert run(db, "alice", "list", {})["total"] == 0


@pytest.mark.parametrize("call", [
    lambda db: run(db, "alice", "get", {"id": "missing"}),
    lambda db: run(db, "alice", "get", {}),
    lambda db: run(db, "alice", "get", {"id": "bad/id"}),
    lambda db: run(db, "alice", "history", {"id": "missing"}),
    lambda db: run(db, "alice", "update", {"id": "missing", "title": "x"}),
    lambda db: run(db, "alice", "update", {"title": "x"}),
    lambda db: run(db, "alice", "bogus", {}),
    lambda db: run(db, "alice", "list", {"limit": 0}),
    lambda db: run(db, "alice", "list", {"limit": 101}),
    lambda db: run(db, "alice", "list", {"limit": "10"}),
    lambda db: run(db, "alice", "list", {"offset": -1}),
    lambda db: run(db, "alice", "list", {"bogus": 1}),
    lambda db: run(db, "", "list", {}),
    lambda db: run(db, "   ", "list", {}),
    lambda db: run(db, None, "list", {}),
    lambda db: run(db, "alice", "list", None),
    lambda db: run(db, "alice", "list", []),
    lambda db: run("", "alice", "list", {}),
    lambda db: run(123, "alice", "list", {}),
])
def test_client_errors_are_value_error(db, call):
    with pytest.raises(ValueError):
        call(db)


def test_update_validation(db):
    item = create(db)["item"]
    with pytest.raises(ValueError):
        run(db, "a", "update", {"id": item["id"], "expected_version": 1})
    with pytest.raises(ValueError):
        run(db, "a", "update", {"id": item["id"], "expected_version": 0, "title": "x"})
    with pytest.raises(ValueError):
        run(db, "a", "update", {"id": item["id"], "expected_version": "1", "title": "x"})
    with pytest.raises(ValueError):
        run(db, "a", "update", {"id": item["id"], "expected_version": 1, "owner": ""})
    with pytest.raises(ValueError):
        run(db, "a", "update", {"id": item["id"], "expected_version": 1, "version2": 2})
    # Failed updates must not bump the version.
    assert run(db, "a", "get", {"id": item["id"]})["item"]["version"] == 1


def test_agent_contract(db):
    from work_items import for_agent
    def call(action, **kwargs):
        return for_agent(db, "one", action, kwargs)
    args = dict(kind="decision", title="Private", evidence_pointers=["ref"])
    with pytest.raises(ValueError):
        call("create", **args)
    item = call("create", **args, idempotency_key="first")
    assert "item" not in item and "evidence" not in item
    assert call("create", **args, idempotency_key="first") == item
    assert "evidence_pointers" not in call("list")["items"][0]
    with pytest.raises(ValueError):
        call("update", id=item["id"], status="done", idempotency_key="second")
    call("update", id=item["id"], expected_version=1, status="done", idempotency_key="second")
    assert len(call("history", id=item["id"])["history"]) == 2


def test_brief(db):
    from work_items import for_agent
    create(db, title="done", status="done")
    create(db, title="blocked", status="blocked", due_date=None)
    create(db, title="overdue", due_date="2000-01-01")
    result = for_agent(db, "bob", "brief", {"limit":1})
    assert result["unresolved"] == 2
    assert [i["title"] for i in result["items"]] == ["overdue"]
    assert "description" not in result["items"][0]
    assert not for_agent(db, "bob", "brief", {"owner":"unknown"})["items"]


def test_due_date_filters_cover_iso_formats_null_and_max_date(db):
    from datetime import date, timedelta

    today = date.today().isoformat()
    yesterday = (date.today() - timedelta(days=1)).isoformat()

    create(db, title="d14", due_date="2025-06-14")
    create(db, title="d15_date", due_date="2025-06-15")
    create(db, title="d15_t_utc", due_date="2025-06-15T17:00:00Z")
    create(db, title="d15_space", due_date="2025-06-15 09:00")
    create(db, title="d15_tz_pos", due_date="2025-06-15T23:59:59+02:00")
    create(db, title="d15_tz_neg", due_date="2025-06-15T00:00:01-05:00")
    create(db, title="d16", due_date="2025-06-16")
    create(db, title="d_null", due_date=None)
    create(db, title="d_max_date", due_date="9999-12-31")
    create(db, title="d_max_dt", due_date="9999-12-31T23:59:59Z")
    create(db, title="d_max_space", due_date="9999-12-31 12:00")
    create(db, title="d_yesterday_dt", due_date=f"{yesterday}T23:59:59Z")
    create(db, title="d_today_date", due_date=today)
    create(db, title="d_today_dt", due_date=f"{today}T00:00:01Z")
    create(db, title="d_overdue_done", due_date="2025-06-14", status="done")

    d15_all = {"d15_date", "d15_t_utc", "d15_space", "d15_tz_pos", "d15_tz_neg"}
    dmax_all = {"d_max_date", "d_max_dt", "d_max_space"}

    def titles(args):
        return {i["title"] for i in run(db, "alice", "list", args)["items"]}

    # due_exact (exposed via due_date / due / deadline)
    assert titles({"due_date": "2025-06-15"}) == d15_all
    assert titles({"due_date": "9999-12-31"}) == dmax_all

    # due_before
    assert titles({"due_before": "2025-06-15"}) == {"d14", "d_overdue_done"}
    assert titles({"due_before": "2025-06-16"}) == {"d14", "d_overdue_done"} | d15_all

    # due_on_or_before
    assert titles({"due_on_or_before": "2025-06-15"}) == {"d14", "d_overdue_done"} | d15_all
    assert "d_null" not in titles({"due_on_or_before": "9999-12-31"})
    assert dmax_all <= titles({"due_on_or_before": "9999-12-31"})

    # due_after
    after_15 = titles({"due_after": "2025-06-15"})
    assert after_15.isdisjoint(d15_all | {"d14", "d_null", "d_overdue_done"})
    assert {"d16"} | dmax_all <= after_15
    assert titles({"due_after": "9999-12-31"}) == set()

    # due_on_or_after
    on_after_15 = titles({"due_on_or_after": "2025-06-15"})
    assert d15_all | {"d16"} | dmax_all <= on_after_15
    assert on_after_15.isdisjoint({"d14", "d_null", "d_overdue_done"})
    assert titles({"due_on_or_after": "9999-12-31"}) == dmax_all

    # overdue (excludes today's date/datetimes, NULL, and terminal statuses)
    overdue = titles({"overdue": True})
    assert "d_yesterday_dt" in overdue
    assert "d14" in overdue
    assert overdue.isdisjoint({"d_today_date", "d_today_dt", "d_null", "d_overdue_done"} | dmax_all)


def test_brief_ordering_with_iso_datetimes_null_and_max_date(db):
    from datetime import datetime, timedelta, timezone
    from work_items import brief

    today_dt = datetime.now(timezone.utc).date()
    today = today_dt.isoformat()
    yesterday = (today_dt - timedelta(days=1)).isoformat()
    tomorrow = (today_dt + timedelta(days=1)).isoformat()

    create(db, title="null_open", due_date=None, status="open")
    create(db, title="future_max", due_date="9999-12-31T23:59:59Z", status="open")
    create(db, title="future_tomorrow", due_date=f"{tomorrow}T00:00:00Z", status="open")
    create(db, title="blocked_null", due_date=None, status="blocked")
    create(db, title="today_tz", due_date=f"{today}T23:59:59+02:00", status="open")
    create(db, title="today_t", due_date=f"{today}T17:00:00Z", status="open")
    create(db, title="today_space", due_date=f"{today} 09:00", status="open")
    create(db, title="today_date", due_date=today, status="open")
    create(db, title="yesterday_dt", due_date=f"{yesterday}T23:59:59Z", status="open")

    res = brief(db, {"limit": 20})
    assert res["as_of_utc"] == today
    assert res["unresolved"] == 9
    ordered = [i["title"] for i in res["items"]]
    # Tier 0: due today or earlier (sorted by due_date)
    assert ordered[:5] == [
        "yesterday_dt",
        "today_date",
        "today_space",
        "today_t",
        "today_tz",
    ]
    # Tier 1: blocked (not due today or earlier)
    assert ordered[5] == "blocked_null"
    # Tier 2: future due_date (sorted by due_date)
    assert ordered[6:8] == ["future_tomorrow", "future_max"]
    # Tier 3: no due_date, non-blocked
    assert ordered[8] == "null_open"


def test_repeated_reads_skip_ddl_and_journal_mode_and_seek_due_index(db, monkeypatch):
    import sqlite3
    import work_items

    create(db, title="seed", due_date="2025-06-15")

    traced_sql = []
    real_connect = sqlite3.connect

    def tracing_connect(*args, **kwargs):
        conn = real_connect(*args, **kwargs)
        conn.set_trace_callback(traced_sql.append)
        return conn

    monkeypatch.setattr(work_items.sqlite3, "connect", tracing_connect)

    # Repeated reads on an already-initialized DB should skip DDL and journal_mode=WAL
    work_items.run(db, "alice", "list", {"due_date": "2025-06-15"})
    work_items.brief(db, {"limit": 5})

    upper_sql = [s.strip().upper() for s in traced_sql]
    assert not any(s.startswith("CREATE ") for s in upper_sql), traced_sql
    assert not any("JOURNAL_MODE" in s for s in upper_sql), traced_sql
    # Per-connection durability & concurrency PRAGMAs must still run on every connect
    assert sum("BUSY_TIMEOUT=5000" in s for s in upper_sql) == 2
    assert sum("SYNCHRONOUS=NORMAL" in s for s in upper_sql) == 2
    assert sum("FOREIGN_KEYS=ON" in s for s in upper_sql) == 2

    # Verify EXPLAIN QUERY PLAN seeks idx_work_items_due for all six date filters
    conn = work_items._connect(db)
    try:
        term = ", ".join(repr(s) for s in work_items._TERMINAL_STATUSES)
        predicates = [
            (f"due_date IS NOT NULL AND due_date < ? AND status NOT IN ({term})", ("2025-06-15",)),
            ("due_date >= ? AND due_date < ?", ("2025-06-15", "2025-06-16")),
            ("due_date < ?", ("2025-06-15",)),
            ("due_date < ?", ("2025-06-16",)),
            ("due_date >= ?", ("2025-06-16",)),
            ("due_date >= ?", ("2025-06-15",)),
        ]
        for where, params in predicates:
            for select in ("SELECT COUNT(*)", "SELECT *"):
                plan = " ".join(
                    row["detail"]
                    for row in conn.execute(
                        f"EXPLAIN QUERY PLAN {select} FROM work_items WHERE {where}",
                        params,
                    ).fetchall()
                )
                assert "idx_work_items_due" in plan, f"{select} WHERE {where} -> {plan}"
    finally:
        conn.close()


def test_schema_cache_invalidates_when_db_file_replaced_and_bypasses_memory(db, tmp_path):
    import os
    import sqlite3
    import work_items

    create(db, title="first")
    with sqlite3.connect(db) as raw:
        assert raw.execute("PRAGMA user_version").fetchone()[0] == work_items._SCHEMA_VERSION

    # Replace the file at the exact same path with a fresh empty SQLite file (new inode)
    replacement = tmp_path / "replacement.db"
    sqlite3.connect(str(replacement)).close()
    os.replace(replacement, db)

    # Next call must detect the new inode, re-initialize schema, and succeed
    listed = run(db, "alice", "list", {})
    assert listed["total"] == 0
    created = create(db, title="after-replace")
    assert created["item"]["title"] == "after-replace"
    with sqlite3.connect(db) as raw:
        assert raw.execute("PRAGMA user_version").fetchone()[0] == work_items._SCHEMA_VERSION

    # :memory: must always bypass _INITIALIZED and create schema on every call
    before_cache = set(work_items._INITIALIZED)
    assert run(":memory:", "alice", "list", {})["total"] == 0
    assert run(":memory:", "alice", "list", {})["total"] == 0
    assert set(work_items._INITIALIZED) == before_cache


def test_brief_uses_partial_index_for_unfiltered_and_owner_filtered_queries(db):
    import work_items

    for status in work_items._BRIEF_TERMINAL_STATUSES:
        create(db, title=f"term-{status}", status=status, owner="alice")
    create(db, title="alice-open", status="open", owner="alice")
    create(db, title="bob-blocked", status="blocked", owner="bob")

    unfiltered = work_items.brief(db, {"limit": 10})
    assert unfiltered["unresolved"] == 2
    assert {i["title"] for i in unfiltered["items"]} == {"alice-open", "bob-blocked"}

    filtered = work_items.brief(db, {"owner": "alice", "limit": 10})
    assert filtered["unresolved"] == 1
    assert [i["title"] for i in filtered["items"]] == ["alice-open"]

    conn = work_items._connect(db)
    try:
        base_where = f"status NOT IN ({work_items._BRIEF_TERMINAL_STATUSES_SQL})"
        unfiltered_plan = " ".join(
            row["detail"]
            for row in conn.execute(
                f"""EXPLAIN QUERY PLAN
                SELECT id, title, kind, version, owner, due_date, status, next_step,
                       count(*) OVER () AS total
                FROM work_items
                WHERE {base_where}
                ORDER BY CASE WHEN due_date < ? THEN 0
                              WHEN status='blocked' THEN 1
                              WHEN due_date IS NOT NULL THEN 2 ELSE 3 END,
                         due_date, updated_at DESC, id
                LIMIT ?""",
                ("2026-01-02", 8),
            ).fetchall()
        )
        assert "idx_work_items_brief_unresolved" in unfiltered_plan, unfiltered_plan

        filtered_plan = " ".join(
            row["detail"]
            for row in conn.execute(
                f"""EXPLAIN QUERY PLAN
                SELECT id, title, kind, version, owner, due_date, status, next_step,
                       count(*) OVER () AS total
                FROM work_items
                WHERE {base_where} AND owner = ?
                ORDER BY CASE WHEN due_date < ? THEN 0
                              WHEN status='blocked' THEN 1
                              WHEN due_date IS NOT NULL THEN 2 ELSE 3 END,
                         due_date, updated_at DESC, id
                LIMIT ?""",
                ("alice", "2026-01-02", 8),
            ).fetchall()
        )
        assert "idx_work_items_brief_unresolved" in filtered_plan, filtered_plan
        assert "owner=?" in filtered_plan, filtered_plan
    finally:
        conn.close()


def test_schema_v1_migrates_to_v2_and_adds_partial_index(tmp_path, monkeypatch):
    import sqlite3
    import work_items

    v1_db = tmp_path / "v1_work.sqlite"
    with sqlite3.connect(str(v1_db)) as raw:
        for stmt in work_items._SCHEMA_STATEMENTS:
            if "idx_work_items_brief_unresolved" in stmt:
                continue
            raw.execute(stmt)
        raw.execute("PRAGMA user_version = 1")
        raw.execute(
            """INSERT INTO work_items (
                id, kind, title, description, status, owner, due_date, next_step,
                evidence_json, tags_json, metadata_json, priority_json, version,
                created_by, updated_by, created_at, updated_at, idempotency_key
            ) VALUES
                ('w-1', 'task', 'still-open', '', 'open', 'alice', NULL, NULL,
                 '[]', '[]', '{}', '{}', 1, 'alice', 'alice',
                 '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00', NULL),
                ('w-2', 'task', 'already-done', '', 'done', 'alice', NULL, NULL,
                 '[]', '[]', '{}', '{}', 1, 'alice', 'alice',
                 '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00', NULL)
            """
        )
        raw.commit()
        indexes_before = {
            r[0] for r in raw.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()
        }
        assert "idx_work_items_brief_unresolved" not in indexes_before

    # First read migrates schema from v1 to v2 and creates the partial index
    res = work_items.brief(str(v1_db), {"owner": "alice", "limit": 8})
    assert res["unresolved"] == 1
    assert [i["title"] for i in res["items"]] == ["still-open"]

    with sqlite3.connect(str(v1_db)) as raw:
        assert raw.execute("PRAGMA user_version").fetchone()[0] == work_items._SCHEMA_VERSION
        indexes_after = {
            r[0] for r in raw.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()
        }
        assert "idx_work_items_brief_unresolved" in indexes_after
        assert "idx_work_item_history_created_at" in indexes_after

    # Subsequent reads must skip DDL
    traced_sql = []
    real_connect = sqlite3.connect

    def tracing_connect(*args, **kwargs):
        conn = real_connect(*args, **kwargs)
        conn.set_trace_callback(traced_sql.append)
        return conn

    monkeypatch.setattr(work_items.sqlite3, "connect", tracing_connect)
    work_items.brief(str(v1_db), {"limit": 8})
    upper_sql = [s.strip().upper() for s in traced_sql]
    assert not any(s.startswith("CREATE ") for s in upper_sql), traced_sql
    assert not any("JOURNAL_MODE" in s for s in upper_sql), traced_sql


def test_schema_v2_migrates_to_v3_and_adds_history_created_at_index(tmp_path, monkeypatch):
    import sqlite3
    import work_items

    v2_db = tmp_path / "v2_work.sqlite"
    with sqlite3.connect(str(v2_db)) as raw:
        for stmt in work_items._SCHEMA_STATEMENTS:
            if "idx_work_item_history_created_at" in stmt:
                continue
            raw.execute(stmt)
        raw.execute("PRAGMA user_version = 2")
        raw.commit()
        indexes_before = {
            r[0] for r in raw.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()
        }
        assert "idx_work_item_history_created_at" not in indexes_before

    work_items.run(str(v2_db), "alice", "list", {})

    with sqlite3.connect(str(v2_db)) as raw:
        assert raw.execute("PRAGMA user_version").fetchone()[0] == work_items._SCHEMA_VERSION
        indexes_after = {
            r[0] for r in raw.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()
        }
        assert "idx_work_item_history_created_at" in indexes_after

    traced_sql = []
    real_connect = sqlite3.connect

    def tracing_connect(*args, **kwargs):
        conn = real_connect(*args, **kwargs)
        conn.set_trace_callback(traced_sql.append)
        return conn

    monkeypatch.setattr(work_items.sqlite3, "connect", tracing_connect)
    work_items.run(str(v2_db), "alice", "list", {})
    upper_sql = [s.strip().upper() for s in traced_sql]
    assert not any(s.startswith("CREATE ") for s in upper_sql), traced_sql


def test_history_and_idempotency_store_canonical_fields_and_prune_expired(tmp_path):
    import json
    import sqlite3
    from datetime import datetime, timedelta, timezone
    import work_items

    db_path = str(tmp_path / "compact_work.sqlite")
    created = work_items.run(db_path, "alice", "create", {
        "kind": "commitment",
        "title": "Audit storage",
        "owner": "alice",
        "due_date": "2027-01-15",
        "next_step": "Measure JSON size",
        "evidence_pointers": ["agent:1", "emails:2"],
        "idempotency_key": "k-new",
    })
    assert created["item"]["evidence"] == ["agent:1", "emails:2"]
    assert created["item"]["evidence_refs"] == ["agent:1", "emails:2"]
    assert created["item"]["assignee"] == "alice"

    with sqlite3.connect(db_path) as raw:
        assert raw.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
        snap = json.loads(raw.execute("SELECT snapshot_json FROM work_item_history").fetchone()[0])
        res = json.loads(raw.execute("SELECT result_json FROM idempotency_keys").fetchone()[0])
        for alias in ("type", "assignee", "due", "deadline", "next_action", "evidence", "evidence_refs"):
            assert alias not in snap
            assert alias not in res
        assert snap["evidence_pointers"] == ["agent:1", "emails:2"]
        assert snap["status"] == "open"

        old_ts = (datetime.now(timezone.utc) - timedelta(days=31)).isoformat()
        raw.execute(
            "INSERT INTO idempotency_keys (key, actor, action, fingerprint, item_id, result_json, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("k-old", "alice", "create", "fp-old", "old-id", "{}", old_ts),
        )
        raw.commit()

    # Legacy run() replay still reconstructs alias keys.
    replayed = work_items.run(db_path, "alice", "create", {
        "kind": "commitment",
        "title": "Audit storage",
        "owner": "alice",
        "due_date": "2027-01-15",
        "next_step": "Measure JSON size",
        "evidence_pointers": ["agent:1", "emails:2"],
        "idempotency_key": "k-new",
    })
    assert replayed["item"]["evidence"] == ["agent:1", "emails:2"]
    assert replayed["item"]["next_action"] == "Measure JSON size"

    # Trigger prune cycle on write; expired key (>30d) is removed while recent key remains.
    work_items._PRUNE_STATE.clear()
    agent_item = work_items.for_agent(db_path, "alice", "create", {
        "kind": "commitment",
        "title": "Prune check",
        "idempotency_key": "k-prune",
    })
    assert "evidence" not in agent_item and "assignee" not in agent_item
    with sqlite3.connect(db_path) as raw:
        keys = {r[0] for r in raw.execute("SELECT key FROM idempotency_keys").fetchall()}
    assert "k-old" not in keys
    assert {"k-new", "k-prune"}.issubset(keys)


def test_sort_indexes_reach_existing_databases(tmp_path):
    import sqlite3
    import work_items

    db = str(tmp_path / "existing.sqlite")
    with sqlite3.connect(db) as raw:  # a v3 database from before the sort index
        raw.executescript(work_items._SCHEMA)
        raw.execute("DROP INDEX idx_work_items_updated_at")
        raw.execute("PRAGMA user_version = 3")
    ids = [create(db, title=f"row {n}", due_date=due)["item"]["id"]
           for n, due in enumerate((None, "2026-06-15", "2026-03-01", None))]
    listed = lambda **args: [i["id"] for i in run(db, "x", "list", args)["items"]]
    assert listed(sort="due_date") == [ids[2], ids[1], ids[0], ids[3]]
    assert listed(sort="-due_date") == [ids[1], ids[2], ids[0], ids[3]]
    assert listed(sort="-updated_at") == ids[::-1]
    assert listed(sort="-updated_at", search="row") == ids[::-1]

    conn = work_items._connect(db)
    try:
        statements = []
        conn.set_trace_callback(statements.append)
        for sort, index in (("-updated_at", "idx_work_items_updated_at"),
                            ("due_date", "idx_work_items_due")):
            statements.clear()
            work_items._do_list(conn, {}, {"sort": sort})
            query = next(s for s in statements if "ORDER BY" in s)
            plan = " ".join(row[3] for row in conn.execute("EXPLAIN QUERY PLAN " + query))
            assert index in plan and "TEMP B-TREE" not in plan, plan
    finally:
        conn.close()


def test_for_agent_projected_queries_sql_traces_and_plans(db, monkeypatch):
    import sqlite3
    import work_items

    first = create(
        db,
        title="Needle alpha",
        description="Large body text",
        due_date="2026-05-01",
        next_step="Follow up",
        evidence_pointers=[{"memory_id": "m-1", "tags": ["q1"]}],
    )["item"]
    create(db, title="Regular beta", due_date=None, next_step=None)
    create(db, title="Needle gamma", due_date="2026-05-02", next_step="Review")
    run(db, "bob", "update", {
        "id": first["id"],
        "expected_version": 1,
        "status": "in_progress",
        "next_step": "Ship patch",
    })
    run(db, "carol", "update", {
        "id": first["id"],
        "expected_version": 2,
        "status": "done",
        "due_date": None,
    })

    traced_sql = []
    real_connect = sqlite3.connect

    def tracing_connect(*args, **kwargs):
        conn = real_connect(*args, **kwargs)
        conn.set_trace_callback(traced_sql.append)
        return conn

    monkeypatch.setattr(work_items.sqlite3, "connect", tracing_connect)

    # 1. Unfiltered list: projected columns, no SELECT *, no window function.
    traced_sql.clear()
    listed = work_items.for_agent(db, "alice", "list", {"limit": 10, "sort": "-updated_at"})
    assert listed["total"] == 3
    assert len(listed["items"]) == 3
    assert not any("SELECT *" in s.upper() for s in traced_sql), traced_sql
    assert not any("OVER ()" in s.upper() for s in traced_sql), traced_sql

    # 2. Search list: projected columns, single LIKE scan via COUNT(*) OVER ().
    traced_sql.clear()
    searched = work_items.for_agent(db, "alice", "list", {"search": "Needle", "limit": 10})
    assert searched["total"] == 2
    assert {i["title"] for i in searched["items"]} == {"Needle alpha", "Needle gamma"}
    assert not any("SELECT *" in s.upper() for s in traced_sql), traced_sql
    like_queries = [s for s in traced_sql if " LIKE " in s.upper()]
    assert len(like_queries) == 1, traced_sql
    assert "COUNT(*) OVER ()" in like_queries[0].upper()

    # 3. Search list with 0 matches at offset 0: still a single LIKE scan.
    traced_sql.clear()
    empty_search = work_items.for_agent(db, "alice", "list", {"search": "NoSuchNeedle", "limit": 10})
    assert empty_search == {"items": [], "total": 0, "offset": 0, "has_more": False}
    assert len([s for s in traced_sql if " LIKE " in s.upper()]) == 1

    # 4. Search list with offset > total: falls back to COUNT(*) for accurate total.
    traced_sql.clear()
    past_end = work_items.for_agent(
        db, "alice", "list", {"search": "Needle", "limit": 10, "offset": 50}
    )
    assert past_end == {"items": [], "total": 2, "offset": 50, "has_more": False}
    assert not any("SELECT *" in s.upper() for s in traced_sql), traced_sql

    # 5. History: existence check via SELECT 1, projected json_extract, no SELECT *.
    traced_sql.clear()
    hist = work_items.for_agent(db, "alice", "history", {"id": first["id"], "limit": 10})
    assert hist["total"] == 3
    assert [e["version"] for e in hist["history"]] == [1, 2, 3]
    assert [e["actor"] for e in hist["history"]] == ["alice", "bob", "carol"]
    assert "due_date" not in hist["history"][2]
    assert not any("SELECT *" in s.upper() for s in traced_sql), traced_sql
    assert any("SELECT 1 FROM WORK_ITEMS" in s.upper() for s in traced_sql), traced_sql
    hist_queries = [s for s in traced_sql if "work_item_history" in s]
    assert len(hist_queries) == 1, hist_queries
    assert "json_extract(snapshot_json," in hist_queries[0]
    assert "SELECT snapshot_json" not in hist_queries[0]

    # 6. History with specific version: single projected query, no SELECT *.
    traced_sql.clear()
    hist_v2 = work_items.for_agent(
        db, "alice", "history", {"id": first["id"], "version": 2}
    )
    assert hist_v2["total"] == 1
    assert len(hist_v2["history"]) == 1
    assert hist_v2["history"][0]["version"] == 2
    assert hist_v2["history"][0]["status"] == "in_progress"
    assert hist_v2["history"][0]["actor"] == "bob"
    assert not any("SELECT *" in s.upper() for s in traced_sql), traced_sql

    # 7. History with offset > total: accurate total via fallback COUNT(*).
    traced_sql.clear()
    hist_past = work_items.for_agent(
        db, "alice", "history", {"id": first["id"], "limit": 10, "offset": 50}
    )
    assert hist_past == {"history": [], "total": 3, "offset": 50, "has_more": False}
    assert not any("SELECT *" in s.upper() for s in traced_sql), traced_sql

    # 8. Unfiltered projected list preserves sort index plans with no TEMP B-TREE.
    conn = work_items._connect(db)
    try:
        statements = []
        conn.set_trace_callback(statements.append)
        for sort, index in (
            ("-updated_at", "idx_work_items_updated_at"),
            ("due_date", "idx_work_items_due"),
        ):
            statements.clear()
            work_items._do_list(conn, {}, {"sort": sort}, expand=False)
            query = next(s for s in statements if "ORDER BY" in s)
            assert "SELECT *" not in query.upper()
            plan = " ".join(row[3] for row in conn.execute("EXPLAIN QUERY PLAN " + query))
            assert index in plan and "TEMP B-TREE" not in plan, plan
    finally:
        conn.close()


def test_for_agent_compact_contract_and_error_parity(db):
    from work_items import for_agent

    created = for_agent(db, "alice", "create", {
        "kind": "commitment",
        "title": "Compact test",
        "description": "Body",
        "due_date": "2026-09-01",
        "next_step": "Start",
        "evidence_pointers": ["memory:agent/1"],
        "idempotency_key": "compact-create-1",
    })
    for alias in ("type", "assignee", "due", "deadline", "next_action", "evidence", "evidence_refs", "item"):
        assert alias not in created
    assert created["evidence_pointers"] == ["memory:agent/1"]
    assert "tags" not in created and "metadata" not in created and "priority" not in created

    fetched = for_agent(db, "alice", "get", {"id": created["id"]})
    assert fetched == created

    updated = for_agent(db, "bob", "update", {
        "id": created["id"],
        "expected_version": 1,
        "status": "done",
        "due_date": None,
        "idempotency_key": "compact-update-1",
    })
    assert updated["version"] == 2
    assert updated["status"] == "done"
    assert "due_date" not in updated

    v1 = for_agent(db, "alice", "get", {"id": created["id"], "version": 1})
    assert v1 == created

    with pytest.raises(ValueError, match="work item not found"):
        for_agent(db, "alice", "history", {"id": "missing"})
    with pytest.raises(ValueError, match="version not found"):
        for_agent(db, "alice", "history", {"id": created["id"], "version": 99})
    with pytest.raises(ValueError, match="work item not found"):
        for_agent(db, "alice", "get", {"id": "missing", "version": 1})
    with pytest.raises(ValueError, match="version not found"):
        for_agent(db, "alice", "get", {"id": created["id"], "version": 99})


def test_run_expanded_alias_fields_are_independent(db):
    created = run(db, "alice", "create", {
        "kind": "decision",
        "title": "Alias isolation",
        "evidence_pointers": [{"memory_id": "m-1", "tags": ["a", "b"]}],
    })
    for source in (
        created["item"],
        run(db, "alice", "get", {"id": created["id"]})["item"],
        run(db, "alice", "list", {})["items"][0],
        run(db, "alice", "history", {"id": created["id"]})["history"][0],
    ):
        source["evidence"].append("mutated")
        source["evidence"][0]["tags"].append("mutated-tag")
        assert source["evidence_pointers"] == [{"memory_id": "m-1", "tags": ["a", "b"]}]
        assert source["evidence_refs"] == [{"memory_id": "m-1", "tags": ["a", "b"]}]

