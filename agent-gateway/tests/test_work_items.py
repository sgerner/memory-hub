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


def test_fts5_search_special_chars_columns_and_trigger_sync(db):
    import sqlite3

    a = create(
        db,
        title='Quote "alpha-beta" *star* OR NOT (test)',
        description="Deeply nested description_token",
        next_step="Followup:step-99",
        owner="owner_zulu",
    )["item"]
    b = create(
        db,
        title="Plain item",
        description="Nothing special here",
        next_step=None,
        owner="alice",
    )["item"]

    # Matches across all 5 indexed columns (case-insensitive substring)
    assert [i["id"] for i in run(db, "x", "list", {"search": "ALPHA-BETA"})["items"]] == [a["id"]]
    assert [i["id"] for i in run(db, "x", "list", {"search": '"alpha-beta"'})["items"]] == [a["id"]]
    assert [i["id"] for i in run(db, "x", "list", {"search": "*star* OR NOT"})["items"]] == [a["id"]]
    assert [i["id"] for i in run(db, "x", "list", {"search": "(test)"})["items"]] == [a["id"]]
    assert [i["id"] for i in run(db, "x", "list", {"search": "description_token"})["items"]] == [a["id"]]
    assert [i["id"] for i in run(db, "x", "list", {"search": "Followup:step-99"})["items"]] == [a["id"]]
    assert [i["id"] for i in run(db, "x", "list", {"search": "owner_zulu"})["items"]] == [a["id"]]
    assert [i["id"] for i in run(db, "x", "list", {"search": b["id"][:10]})["items"]] == [b["id"]]

    # Combined FTS search + filters + sorting (verifies no ambiguous column errors)
    combined = run(db, "x", "list", {
        "search": "alpha-beta",
        "owner": "owner_zulu",
        "status": "open",
        "sort": "-updated_at",
    })
    assert [i["id"] for i in combined["items"]] == [a["id"]]
    assert combined["total"] == 1

    # Post-update sync (including NULL <-> non-NULL on next_step)
    run(db, "alice", "update", {
        "id": a["id"],
        "expected_version": 1,
        "title": "Renamed phoenix title",
        "next_step": None,
    })
    assert run(db, "x", "list", {"search": "alpha-beta"})["items"] == []
    assert run(db, "x", "list", {"search": "Followup:step-99"})["items"] == []
    assert [i["id"] for i in run(db, "x", "list", {"search": "phoenix"})["items"]] == [a["id"]]

    run(db, "alice", "update", {
        "id": b["id"],
        "expected_version": 1,
        "next_step": "Added nebular step",
    })
    assert [i["id"] for i in run(db, "x", "list", {"search": "nebular"})["items"]] == [b["id"]]

    # Verify FTS5 integrity and AFTER DELETE trigger sync
    with sqlite3.connect(db) as raw:
        raw.execute("INSERT INTO work_items_fts(work_items_fts) VALUES('integrity-check')")
        raw.execute("DELETE FROM work_items WHERE id = ?", (b["id"],))
        raw.commit()
        raw.execute("INSERT INTO work_items_fts(work_items_fts) VALUES('integrity-check')")
    assert run(db, "x", "list", {"search": "nebular"})["items"] == []

    # :memory: initializes work_items_fts cleanly
    assert run(":memory:", "alice", "list", {"search": "anything"})["total"] == 0


def test_short_search_uses_like_fallback_and_escapes_wildcards(db):
    a = create(db, title="Q1 100% target", description="A_B", next_step="x\\y", owner="jo")["item"]
    b = create(db, title="Q2 plain", description="ACB", next_step="z", owner="alice")["item"]

    # 1-char and 2-char searches use LIKE fallback
    assert [i["id"] for i in run(db, "x", "list", {"search": "Q1"})["items"]] == [a["id"]]
    assert [i["id"] for i in run(db, "x", "list", {"search": "jo"})["items"]] == [a["id"]]
    assert [i["id"] for i in run(db, "x", "list", {"search": "Q2"})["items"]] == [b["id"]]
    # LIKE special chars must be escaped literally
    assert [i["id"] for i in run(db, "x", "list", {"search": "%"})["items"]] == [a["id"]]
    assert [i["id"] for i in run(db, "x", "list", {"search": "_"})["items"]] == [a["id"]]
    assert [i["id"] for i in run(db, "x", "list", {"search": "\\"})["items"]] == [a["id"]]


def test_fts_search_pagination_and_out_of_range_offset_totals(db, monkeypatch):
    import sqlite3
    import work_items

    items = [create(db, title=f"Widget batch {i}")["item"] for i in range(3)]

    # Single-pass window count on non-empty page
    page = run(db, "x", "list", {"search": "Widget", "limit": 2, "offset": 1})
    assert [i["id"] for i in page["items"]] == [items[1]["id"], items[2]["id"]]
    assert page["total"] == 3
    assert page["count"] == 2
    assert page["has_more"] is False

    # Out-of-range offset still returns accurate total via fallback COUNT(*)
    past_end = run(db, "x", "list", {"search": "Widget", "limit": 2, "offset": 10})
    assert past_end["items"] == []
    assert past_end["total"] == 3
    assert past_end["count"] == 0
    assert past_end["has_more"] is False

    # Zero matches with offset=0 returns total=0 without a second SELECT
    traced_sql = []
    real_connect = sqlite3.connect

    def tracing_connect(*args, **kwargs):
        conn = real_connect(*args, **kwargs)
        conn.set_trace_callback(traced_sql.append)
        return conn

    monkeypatch.setattr(work_items.sqlite3, "connect", tracing_connect)
    empty = run(db, "x", "list", {"search": "nonexistent_term_xyz", "limit": 10, "offset": 0})
    assert empty["items"] == []
    assert empty["total"] == 0
    assert empty["has_more"] is False
    select_stmts = [
        s for s in traced_sql
        if s.strip().upper().startswith("SELECT ") and "work_items_fts_config" not in s
    ]
    assert len(select_stmts) == 1, select_stmts


def test_schema_v3_migrates_to_v4_and_backfills_fts(tmp_path, monkeypatch):
    import sqlite3
    import work_items

    v3_db = tmp_path / "v3_work.sqlite"
    with sqlite3.connect(str(v3_db)) as raw:
        for stmt in work_items._SCHEMA_STATEMENTS:
            if any(
                name in stmt
                for name in (
                    "work_items_fts",
                    "idx_work_items_updated_at",
                    "idx_work_items_status_due",
                )
            ):
                continue
            raw.execute(stmt)
        raw.execute(
            """INSERT INTO work_items (
                id, kind, title, description, status, owner, due_date, next_step,
                evidence_json, tags_json, metadata_json, priority_json, version,
                created_by, updated_by, created_at, updated_at, idempotency_key
            ) VALUES
                ('legacy-1', 'commitment', 'Legacy quarterly audit', 'Pre-migration body',
                 'open', 'alice', '2026-05-01', 'Verify FTS backfill',
                 '[]', '[]', '{}', '{}', 1, 'alice', 'alice',
                 '2026-01-01T00:00:00+00:00', '2026-01-02T00:00:00+00:00', NULL),
                ('legacy-2', 'objective', 'Null next_step row', 'Another legacy item',
                 'open', 'bob', NULL, NULL,
                 '[]', '[]', '{}', '{}', 1, 'bob', 'bob',
                 '2026-01-01T00:00:00+00:00', '2026-01-03T00:00:00+00:00', NULL)
            """
        )
        raw.execute("PRAGMA user_version = 3")
        raw.commit()

    # First read migrates v3 -> v4, backfills work_items_fts, and finds legacy rows
    found = work_items.run(str(v3_db), "alice", "list", {"search": "quarterly audit"})
    assert [i["id"] for i in found["items"]] == ["legacy-1"]
    assert found["total"] == 1

    found_null_step = work_items.run(str(v3_db), "alice", "list", {"search": "Another legacy"})
    assert [i["id"] for i in found_null_step["items"]] == ["legacy-2"]

    with sqlite3.connect(str(v3_db)) as raw:
        assert raw.execute("PRAGMA user_version").fetchone()[0] == 4
        indexes = {
            r[0] for r in raw.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()
        }
        assert "idx_work_items_updated_at" in indexes
        assert "idx_work_items_status_due" in indexes
        raw.execute("INSERT INTO work_items_fts(work_items_fts) VALUES('integrity-check')")

    # Subsequent reads skip DDL
    traced_sql = []
    real_connect = sqlite3.connect

    def tracing_connect(*args, **kwargs):
        conn = real_connect(*args, **kwargs)
        conn.set_trace_callback(traced_sql.append)
        return conn

    monkeypatch.setattr(work_items.sqlite3, "connect", tracing_connect)
    work_items.run(str(v3_db), "alice", "list", {"sort": "-updated_at"})
    upper_sql = [s.strip().upper() for s in traced_sql]
    assert not any(s.startswith("CREATE ") for s in upper_sql), traced_sql


def test_list_query_plans_and_due_date_nulls_last(db):
    import sqlite3
    import work_items

    a = create(db, title="No due", status="open", due_date=None)["item"]
    b = create(db, title="Later due", status="open", due_date="2026-06-15")["item"]
    c = create(db, title="Earlier due", status="open", due_date="2026-03-01")["item"]
    d = create(db, title="Second no due", status="open", due_date=None)["item"]

    asc = run(db, "x", "list", {"status": "open", "sort": "due_date"})
    assert [i["id"] for i in asc["items"]] == [c["id"], b["id"], a["id"], d["id"]]
    desc = run(db, "x", "list", {"status": "open", "sort": "-due_date"})
    assert [i["id"] for i in desc["items"]] == [b["id"], c["id"], a["id"], d["id"]]

    def explain(sql, params=()):
        with sqlite3.connect(db) as raw:
            return [row[3] for row in raw.execute(f"EXPLAIN QUERY PLAN {sql}", params).fetchall()]

    # Capture exact SQL executed by _do_list for each target query shape
    def capture_selects(args):
        captured = []
        conn = work_items._connect(db)
        try:
            conn.set_trace_callback(captured.append)
            work_items._do_list(conn, {k: v for k, v in args.items() if k in ("kind", "status", "owner")},
                                {k: v for k, v in args.items() if k not in ("kind", "status", "owner")})
        finally:
            conn.close()
        return [
            s for s in captured
            if s.strip().upper().startswith("SELECT ") and "work_items_fts_config" not in s
        ]

    # 1. 3+ char search uses work_items_fts
    search_sqls = capture_selects({"search": "Earlier"})
    assert len(search_sqls) == 1
    search_plan = explain(search_sqls[0])
    assert any("work_items_fts" in line for line in search_plan), search_plan

    # 2. sort="-updated_at" scans idx_work_items_updated_at without temp B-tree
    updated_sqls = capture_selects({"sort": "-updated_at"})
    updated_select = [s for s in updated_sqls if "ORDER BY" in s.upper()][0]
    updated_plan = explain(updated_select)
    assert any("idx_work_items_updated_at" in line for line in updated_plan), updated_plan
    assert not any("TEMP B-TREE" in line for line in updated_plan), updated_plan

    # 3. status="open" + sort="due_date" uses idx_work_items_status_due without temp B-tree
    due_sqls = capture_selects({"status": "open", "sort": "due_date"})
    due_select = [s for s in due_sqls if "ORDER BY" in s.upper()][0]
    due_plan = explain(due_select)
    assert any("idx_work_items_status_due" in line for line in due_plan), due_plan
    assert not any("TEMP B-TREE" in line for line in due_plan), due_plan



def test_indexed_search_matches_like_semantics(db):
    a = create(db, title="Été STRASSE plan")["item"]
    found = lambda term: [i["id"] for i in run(db, "x", "list", {"search": term})["items"]]

    assert found("Été") == [a["id"]]
    assert found("strasse") == [a["id"]]
    assert found("été") == []  # LIKE folds ASCII only; the index must not widen that
    assert found("zz\x00zz") == []  # NUL is not valid FTS5 syntax
