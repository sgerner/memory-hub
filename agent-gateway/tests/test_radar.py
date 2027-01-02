import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import radar  # noqa: E402


@pytest.fixture
def db(tmp_path):
    return str(tmp_path / "radar.sqlite")


def source(source_id="1", text="I'll send the revised plan on Friday."):
    return {
        "category": "emails",
        "id": source_id,
        "title": "Planning thread",
        "text": text,
        "url": f"https://example.test/memories/emails/{source_id}",
    }


def test_scan_extracts_commitment_and_follow_up_with_evidence_dedup_shared(db):
    found = radar.run(
        db,
        "alice",
        "scan",
        {
            "items": [
                source(
                    text="I'll send the revised plan. I'll send the revised plan. "
                    "We should review the budget. I will follow up with Sam."
                )
            ],
            "now": "2026-01-01T12:00:00Z",
        },
    )
    assert found["extracted"] == 4
    assert found["added"] == 3
    assert found["duplicates"] == 1

    # A second actor and source can add corroborating evidence without making
    # another review card for the same extracted sentence.
    duplicate = radar.run(
        db,
        "bob",
        "scan",
        {
            "items": [source("2", "I'll send the revised plan.")],
            "now": "2026-01-02T12:00:00Z",
        },
    )
    assert duplicate["added"] == 0
    assert duplicate["duplicates"] == 1
    inbox = radar.run(db, "bob", "inbox", {"now":"2026-01-02"})
    assert inbox["review_required"] is True
    assert inbox["total"] == 3
    assert inbox["review_action"] == {
        "action": "review",
        "decisions": ["accept", "dismiss"],
    }
    plan = next(
        item
        for item in inbox["items"]
        if item["title"] == "I'll send the revised plan."
    )
    assert plan["kind"] == "commitment"
    assert {(ev["category"], ev["id"]) for ev in plan["evidence"]} == {
        ("emails", "1"),
        ("emails", "2"),
    }
    followup = next(item for item in inbox["items"] if "follow up" in item["title"])
    assert followup["kind"] == "follow_up"


def test_review_is_shared_and_only_pending_items_can_be_reviewed(db):
    radar.run(db, "alice", "scan", {"items": [source()]})
    candidate = radar.run(db, "bob", "inbox", {})["items"][0]
    result = radar.run(
        db, "bob", "review", {"id": candidate["id"], "decision": "accept"}
    )
    assert result["item"]["status"] == "accepted"
    assert result["reviewed_by"] == "bob"
    assert radar.run(db, "alice", "inbox", {})["total"] == 0
    with pytest.raises(ValueError):
        radar.run(db, "alice", "review", {"id": candidate["id"], "decision": "dismiss"})


def test_rules_and_digest_include_review_and_due_work(db):
    radar.run(db, "alice", "scan", {"items": [source()]})
    sub = radar.run(
        db,
        "alice",
        "subscribe",
        {
            "query": "regional rail funding",
            "interval_days": 2,
            "now": "2026-03-01T00:00:00Z",
        },
    )
    rules = radar.run(db, "alice", "rules", {})
    assert rules["review_required"] is True
    assert {rule["kind"] for rule in rules["rules"]} == {"commitment", "follow_up"}
    digest = radar.run(db, "bob", "digest", {"now": "2026-03-01T00:00:00Z"})
    assert digest["counts"] == {"review": 1, "expired": 0, "research": 1}
    assert (
        digest["items"][0]["evidence"][0]["url"]
        == "https://example.test/memories/emails/1"
    )
    assert digest["due"][0]["id"] == sub["id"]


def test_research_repeats_until_successful_scan_then_schedule_rolls(db):
    start = "2026-04-01T00:00:00Z"
    sub = radar.run(
        db,
        "alice",
        "subscribe",
        {
            "query": "new battery recycling rules",
            "interval_days": 3,
            "now": start,
        },
    )
    due = radar.run(db, "bob", "research", {"now": start})["due"]
    assert [(item["id"], item["query"]) for item in due] == [
        (sub["id"], "new battery recycling rules")
    ]
    # Delivery is not acknowledged until the caller completes its scan. Empty
    # results count as a successful check and roll the monitor forward.
    assert radar.run(db, "bob", "research", {"now": start})["due"] == due
    radar.run(
        db,
        "bob",
        "scan",
        {
            "items": [],
            "subscription_id": sub["id"],
            "now": start,
        },
    )
    assert radar.run(db, "bob", "research", {"now": start})["due"] == []
    next_due = radar.run(db, "alice", "research", {"now": "2026-04-04T00:00:00Z"})[
        "due"
    ]
    assert next_due[0]["id"] == sub["id"]


def test_subscriptions_list_deduplicate_unsubscribe_and_forget(db):
    sub = radar.run(
        db, "alice", "subscribe", {"query": "  city zoning  ", "interval_days": 5}
    )
    same = radar.run(
        db, "bob", "subscribe", {"query": "city   zoning", "interval_days": 5}
    )
    assert same["created"] is False
    assert same["id"] == sub["id"]
    assert len(radar.run(db, "bob", "subscriptions", {})["subscriptions"]) == 1
    radar.run(db, "alice", "scan", {"items": [source()]})
    result = radar.run(db, "bob", "forget", {"category": "emails", "id": "1"})
    assert result == {
        "forgotten_evidence": 1,
        "forgotten_results": 0,
        "forgotten_items": 1,
    }
    assert radar.run(db, "alice", "inbox", {})["total"] == 0
    assert (
        radar.run(db, "bob", "unsubscribe", {"id": sub["id"]})["unsubscribed"] is True
    )
    assert radar.run(db, "alice", "subscriptions", {})["subscriptions"] == []


def test_monitor_keeps_latest_result_even_without_commitment_and_deduplicates(db):
    sub = radar.run(db, "a", "subscribe", {"query": "new tax guidance"})
    first = {
        "category": "documents",
        "id": "memo-1",
        "title": "Tax guidance",
        "text": "The department published a new guidance document.",
        "url": "https://example.test/tax",
    }
    radar.run(
        db,
        "a",
        "scan",
        {
            "items": [first],
            "subscription_id": sub["id"],
            "now": "2026-07-01T00:00:00Z",
        },
    )
    updated = dict(
        first,
        title="Updated tax guidance",
        text="The department clarified the effective date.",
    )
    radar.run(
        db,
        "a",
        "scan",
        {
            "items": [updated],
            "subscription_id": sub["id"],
            "now": "2026-07-02T00:00:00Z",
        },
    )
    monitors = radar.run(db, "b", "subscriptions", {})["subscriptions"]
    assert len(monitors) == 1
    assert monitors[0]["results"] == [
        {
            "category": "documents",
            "id": "memo-1",
            "title": "Updated tax guidance",
            "url": "https://example.test/tax",
            "excerpt": "The department clarified the effective date.",
            "scanned_at": "2026-07-02T00:00:00Z",
        }
    ]
    assert radar.run(db, "a", "inbox", {})["total"] == 0
    assert radar.run(db, "a", "forget", {"category": "documents", "id": "memo-1"}) == {
        "forgotten_evidence": 0,
        "forgotten_results": 1,
        "forgotten_items": 0,
    }
    assert radar.run(db, "b", "subscriptions", {})["subscriptions"][0]["results"] == []


def test_accept_callback_runs_before_review_commit_and_failure_keeps_pending(db):
    radar.run(db, "a", "scan", {"items": [source()]})
    item = radar.run(db, "a", "inbox", {})["items"][0]
    seen = []
    accepted = radar.run(
        db,
        "b",
        "review",
        {"id": item["id"], "decision": "accept"},
        on_accept=lambda value: seen.append(value) or {"work_id": "work-1"},
    )
    assert seen[0]["status"] == "accepted"
    assert seen[0]["evidence"] == item["evidence"]
    assert accepted["accept_result"] == {"work_id": "work-1"}

    radar.run(
        db, "a", "scan", {"items": [source("2", "We will deliver the signed copy.")]}
    )
    pending = radar.run(db, "a", "inbox", {})["items"][0]
    with pytest.raises(RuntimeError):
        radar.run(
            db,
            "b",
            "review",
            {"id": pending["id"], "decision": "accept"},
            on_accept=lambda _value: (_ for _ in ()).throw(RuntimeError("failed")),
        )
    assert radar.run(db, "a", "inbox", {})["total"] == 1


def test_forget_keeps_candidate_if_other_evidence_remains(db):
    radar.run(db, "a", "scan", {"items": [source("1"), source("2")]})
    item = radar.run(db, "a", "inbox", {})["items"][0]
    assert len(item["evidence"]) == 2
    assert radar.run(db, "b", "forget", {"category": "emails", "id": "1"}) == {
        "forgotten_evidence": 1,
        "forgotten_results": 0,
        "forgotten_items": 0,
    }
    remaining = radar.run(db, "a", "inbox", {})["items"][0]
    assert len(remaining["evidence"]) == 1
    assert remaining["evidence"][0]["id"] == "2"


@pytest.mark.parametrize(
    "args",
    [
        {
            "items": [{"category": "emails", "id": "1", "title": "x", "text": "ok"}]
            * 101
        },
        {
            "items": [
                {
                    "category": "emails",
                    "id": "1",
                    "title": "x",
                    "text": "I'll send " + "x" * 50_001,
                }
            ]
        },
    ],
)
def test_scan_bounds_input(db, args):
    with pytest.raises(ValueError):
        radar.run(db, "a", "scan", args)


def _trace_sql(monkeypatch, fn):
    statements = []
    real_connect = sqlite3.connect

    def traced_connect(*args, **kwargs):
        conn = real_connect(*args, **kwargs)
        conn.set_trace_callback(statements.append)
        return conn

    monkeypatch.setattr(radar.sqlite3, "connect", traced_connect)
    result = fn()
    read_queries = [
        stmt
        for stmt in statements
        if stmt.lstrip().upper().startswith(("SELECT", "WITH"))
    ]
    return result, statements, read_queries


def test_rules_executes_zero_sql_and_does_not_open_db(tmp_path, monkeypatch):
    db_path = tmp_path / "never-created.sqlite"

    def fail_connect(*_args, **_kwargs):
        raise AssertionError("rules must not open sqlite")

    monkeypatch.setattr(radar.sqlite3, "connect", fail_connect)
    result = radar.run(str(db_path), "alice", "rules", {})
    assert result["review_required"] is True
    assert {rule["kind"] for rule in result["rules"]} == {"commitment", "follow_up"}
    assert not db_path.exists()
    with pytest.raises(ValueError):
        radar.run(str(db_path), "alice", "rules", {"now": "not-a-timestamp"})


def test_constant_select_counts_for_inbox_digest_and_subscriptions(db, monkeypatch):
    def seed(start_idx, count):
        items = [
            source(f"e-{i}", f"I will send milestone update {i}.")
            for i in range(start_idx, start_idx + count)
        ]
        radar.run(db, "alice", "scan", {"items": items, "now": "2026-05-01T00:00:00Z"})
        for s in range(start_idx, start_idx + count):
            sub = radar.run(
                db,
                "alice",
                "subscribe",
                {
                    "query": f"monitor topic {s:03d}",
                    "interval_days": 1,
                    "now": "2026-05-01T00:00:00Z",
                },
            )
            mon_sources = [
                {
                    "category": "docs",
                    "id": f"doc-{s}-{j:02d}",
                    "title": f"Doc {j}",
                    "text": f"Status update {j}",
                }
                for j in range(12)
            ]
            radar.run(
                db,
                "alice",
                "scan",
                {
                    "items": mon_sources,
                    "subscription_id": sub["id"],
                    "now": f"2026-05-01T01:{s % 60:02d}:00Z",
                },
            )

    seed(0, 2)
    inbox_small, _, inbox_sel_small = _trace_sql(
        monkeypatch, lambda: radar.run(db, "bob", "inbox", {"limit": 50, "now": "2026-05-15"})
    )
    digest_small, _, digest_sel_small = _trace_sql(
        monkeypatch,
        lambda: radar.run(
            db, "bob", "digest", {"limit": 50, "now": "2026-05-15T00:00:00Z"}
        ),
    )
    subs_small, _, subs_sel_small = _trace_sql(
        monkeypatch, lambda: radar.run(db, "bob", "subscriptions", {"limit": 50})
    )

    seed(2, 20)
    inbox_large, _, inbox_sel_large = _trace_sql(
        monkeypatch, lambda: radar.run(db, "bob", "inbox", {"limit": 50, "now": "2026-05-15"})
    )
    digest_large, _, digest_sel_large = _trace_sql(
        monkeypatch,
        lambda: radar.run(
            db, "bob", "digest", {"limit": 50, "now": "2026-05-15T00:00:00Z"}
        ),
    )
    subs_large, _, subs_sel_large = _trace_sql(
        monkeypatch, lambda: radar.run(db, "bob", "subscriptions", {"limit": 50})
    )

    assert len(inbox_small["items"]) == 2
    assert len(inbox_large["items"]) == 22
    assert len(inbox_sel_small) == len(inbox_sel_large) == 2

    # Digest is capped at the top 3 ranked suggestions regardless of limit,
    # while inbox above still exposes every pending item.
    assert len(digest_small["items"]) == 2
    assert len(digest_large["items"]) == 3
    assert digest_large["counts"] == {"review": 22, "expired": 0, "research": 22}
    assert len(digest_sel_small) == len(digest_sel_large) == 4

    assert len(subs_small["subscriptions"]) == 2
    assert len(subs_large["subscriptions"]) == 22
    assert len(subs_sel_small) == len(subs_sel_large) == 2

    # Each subscription returns at most 10 monitor results sorted by
    # (scanned_at DESC, category, source_id), and respects limit.
    for sub in subs_large["subscriptions"]:
        assert len(sub["results"]) == 10
        assert [r["id"] for r in sub["results"]] == sorted(
            r["id"] for r in sub["results"]
        )
    bounded = radar.run(db, "bob", "subscriptions", {"limit": 5})["subscriptions"]
    assert len(bounded) == 5
    with pytest.raises(ValueError):
        radar.run(db, "bob", "subscriptions", {"limit": 0})


def test_query_plans_avoid_temp_btree_and_table_scans(db):
    radar.run(db, "alice", "scan", {"items": [source("1")]})
    sub = radar.run(db, "alice", "subscribe", {"query": "solar policy"})
    radar.run(
        db,
        "alice",
        "scan",
        {"items": [source("2")], "subscription_id": sub["id"]},
    )

    queries = [
        (
            "SELECT id,kind,title,status,created_at FROM radar_items "
            "WHERE status='needs_review' ORDER BY created_at DESC,id LIMIT ?",
            (50,),
        ),
        (
            "SELECT count(*) FROM radar_items WHERE status='needs_review'",
            (),
        ),
        (
            "SELECT item_id,category,source_id,source_title,url,excerpt "
            "FROM radar_evidence WHERE item_id IN (?,?) ORDER BY item_id,id",
            ("a", "b"),
        ),
        (
            "SELECT category,source_id,source_title,url,excerpt "
            "FROM radar_evidence WHERE item_id=? ORDER BY id",
            ("a",),
        ),
        (
            "SELECT id,query,interval_days,next_due FROM radar_subscriptions "
            "WHERE next_due<=? ORDER BY next_due,id LIMIT ?",
            (100, 50),
        ),
        (
            "SELECT count(*) FROM radar_subscriptions WHERE next_due<=?",
            (100,),
        ),
        (
            "DELETE FROM radar_monitor_results WHERE category=? AND source_id=?",
            ("emails", "1"),
        ),
        (
            "DELETE FROM radar_items WHERE id IN (?,?) AND NOT EXISTS "
            "(SELECT 1 FROM radar_evidence WHERE item_id=radar_items.id)",
            ("a", "b"),
        ),
    ]

    batched_monitor_query = (
        """WITH ranked AS (
            SELECT rowid AS rid,
                   subscription_id,
                   ROW_NUMBER() OVER (
                       PARTITION BY subscription_id
                       ORDER BY scanned_at DESC,category,source_id
                   ) AS rn
            FROM radar_monitor_results
            WHERE subscription_id IN (?,?)
        )
        SELECT m.subscription_id,m.category,m.source_id,m.source_title,m.url,m.excerpt,m.scanned_at
        FROM ranked
        JOIN radar_monitor_results m ON m.rowid = ranked.rid
        WHERE ranked.rn <= ?
        ORDER BY ranked.subscription_id,ranked.rn""",
        ("s1", "s2", 10),
    )

    conn = sqlite3.connect(db)
    try:
        for sql, params in queries:
            plan_lines = [
                row[3]
                for row in conn.execute("EXPLAIN QUERY PLAN " + sql, params).fetchall()
            ]
            for line in plan_lines:
                assert "TEMP B-TREE" not in line, f"Unexpected TEMP B-TREE in {sql}: {line}"
                assert not line.startswith("SCAN radar_"), (
                    f"Unexpected table SCAN in {sql}: {line}"
                )

        # For the batched monitor-results query, the window function must use
        # the covering index without a TEMP B-TREE or table scan; only the
        # top-level outer ORDER BY over the <=10-per-subscription filtered rows
        # may use a TEMP B-TREE.
        sql, params = batched_monitor_query
        plan_rows = conn.execute("EXPLAIN QUERY PLAN " + sql, params).fetchall()
        assert any(
            "COVERING INDEX radar_monitor_results_recent" in row[3] for row in plan_rows
        ), f"Expected covering index usage in {sql}: {plan_rows}"
        for _id, parent, _notused, detail in plan_rows:
            assert not detail.startswith("SCAN radar_"), (
                f"Unexpected table SCAN in {sql}: {detail}"
            )
            if "TEMP B-TREE" in detail:
                assert parent == 0 and detail == "USE TEMP B-TREE FOR ORDER BY", (
                    f"Unexpected inner TEMP B-TREE in {sql}: {plan_rows}"
                )
    finally:
        conn.close()


def test_reads_do_not_block_while_writer_holds_begin_immediate(db, monkeypatch):
    radar.run(db, "alice", "scan", {"items": [source("1")]})
    radar.run(
        db,
        "alice",
        "subscribe",
        {"query": "grid storage", "now": "2026-01-01T00:00:00Z"},
    )

    writer = sqlite3.connect(db, isolation_level=None)
    writer.execute("BEGIN IMMEDIATE")
    real_connect = sqlite3.connect
    monkeypatch.setattr(
        radar.sqlite3,
        "connect",
        lambda path, timeout=15, **kwargs: real_connect(path, timeout=0.1, **kwargs),
    )
    try:
        assert radar.run(db, "bob", "rules", {})["review_required"] is True
        assert radar.run(db, "bob", "inbox", {})["total"] == 1
        assert (
            radar.run(db, "bob", "digest", {"now": "2026-01-02T00:00:00Z"})["counts"]
            == {"review": 1, "expired": 0, "research": 1}
        )
        assert len(radar.run(db, "bob", "subscriptions", {})["subscriptions"]) == 1
        assert (
            len(radar.run(db, "bob", "research", {"now": "2026-01-02T00:00:00Z"})["due"])
            == 1
        )
        with pytest.raises(sqlite3.OperationalError):
            radar.run(db, "bob", "subscribe", {"query": "blocked write"})
    finally:
        writer.execute("ROLLBACK")
        writer.close()


def test_legacy_user_version_zero_db_upgrades_idempotently_on_first_read(db):
    legacy_schema = """
    CREATE TABLE radar_items (
        id TEXT PRIMARY KEY,
        kind TEXT NOT NULL,
        title TEXT NOT NULL,
        dedup_key TEXT NOT NULL UNIQUE,
        status TEXT NOT NULL DEFAULT 'needs_review',
        created_by TEXT NOT NULL,
        created_at INTEGER NOT NULL,
        reviewed_by TEXT,
        reviewed_at INTEGER
    );
    CREATE INDEX radar_items_status ON radar_items(status, created_at);
    CREATE TABLE radar_evidence (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        item_id TEXT NOT NULL REFERENCES radar_items(id) ON DELETE CASCADE,
        category TEXT NOT NULL,
        source_id TEXT NOT NULL,
        source_title TEXT NOT NULL,
        url TEXT,
        excerpt TEXT NOT NULL,
        subscription_id TEXT,
        UNIQUE(item_id, category, source_id, excerpt)
    );
    CREATE INDEX radar_evidence_source ON radar_evidence(category, source_id);
    CREATE TABLE radar_subscriptions (
        id TEXT PRIMARY KEY,
        query TEXT NOT NULL,
        query_key TEXT NOT NULL UNIQUE,
        interval_days INTEGER NOT NULL,
        next_due INTEGER NOT NULL,
        created_by TEXT NOT NULL,
        created_at INTEGER NOT NULL,
        last_researched INTEGER
    );
    CREATE TABLE radar_monitor_results (
        subscription_id TEXT NOT NULL REFERENCES radar_subscriptions(id) ON DELETE CASCADE,
        category TEXT NOT NULL,
        source_id TEXT NOT NULL,
        source_title TEXT NOT NULL,
        url TEXT,
        excerpt TEXT NOT NULL,
        scanned_at INTEGER NOT NULL,
        PRIMARY KEY(subscription_id, category, source_id)
    );
    """
    conn = sqlite3.connect(db)
    try:
        conn.executescript(legacy_schema)
        conn.execute(
            "INSERT INTO radar_items (id,kind,title,dedup_key,status,created_by,created_at) "
            "VALUES ('item-1','commitment','I will send it.','k1','needs_review','alice',1700000000)"
        )
        conn.execute(
            "INSERT INTO radar_evidence (item_id,category,source_id,source_title,url,excerpt) "
            "VALUES ('item-1','emails','1','Subject','https://example.test','I will send it.')"
        )
        conn.commit()
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 0
    finally:
        conn.close()

    inbox = radar.run(db, "bob", "inbox", {"now":"2023-11-15"})
    assert inbox["total"] == 1
    assert inbox["items"][0]["id"] == "item-1"
    assert len(inbox["items"][0]["evidence"]) == 1

    conn = sqlite3.connect(db)
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == radar._SCHEMA_VERSION
        assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
        indexes = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index'"
            ).fetchall()
        }
        assert {
            "radar_items_pending",
            "radar_evidence_item",
            "radar_subscriptions_due",
            "radar_monitor_results_recent",
            "radar_monitor_results_source",
        }.issubset(indexes)
    finally:
        conn.close()


def test_empty_results_and_memory_db_edge_cases(db):
    assert radar.run(db, "alice", "inbox", {})["items"] == []
    assert radar.run(db, "alice", "subscriptions", {})["subscriptions"] == []
    assert radar.run(db, "alice", "research", {})["due"] == []
    assert radar.run(db, "alice", "digest", {})["counts"] == {
        "review": 0,
        "expired": 0,
        "research": 0,
    }
    assert radar.run(db, "alice", "forget", {"category": "emails", "id": "missing"}) == {
        "forgotten_evidence": 0,
        "forgotten_results": 0,
        "forgotten_items": 0,
    }
    assert radar.run(":memory:", "alice", "inbox", {})["items"] == []


def test_forget_chunked_orphan_deletion(db, monkeypatch):
    monkeypatch.setattr(radar, "_DELETE_CHUNK_SIZE", 2)
    text = " ".join(f"I will send draft {i}." for i in range(5))
    radar.run(db, "alice", "scan", {"items": [source("1", text)]})
    # Add corroborating evidence for 2 of the 5 items from source "2".
    corroborated = "I will send draft 0. I will send draft 4."
    radar.run(db, "bob", "scan", {"items": [source("2", corroborated)]})

    result = radar.run(db, "bob", "forget", {"category": "emails", "id": "1"})
    assert result == {
        "forgotten_evidence": 5,
        "forgotten_results": 0,
        "forgotten_items": 3,
    }
    remaining = radar.run(db, "alice", "inbox", {})
    assert remaining["total"] == 2
    assert {item["title"] for item in remaining["items"]} == {
        "I will send draft 0.",
        "I will send draft 4.",
    }


def test_subscriptions_preserves_monitor_result_order_with_shuffled_inserts_and_ties(
    db, monkeypatch
):
    sub_a = radar.run(
        db,
        "alice",
        "subscribe",
        {"query": "alpha monitor", "now": "2026-08-01T00:00:00Z"},
    )["id"]
    sub_b = radar.run(
        db,
        "alice",
        "subscribe",
        {"query": "beta monitor", "now": "2026-08-01T00:00:00Z"},
    )["id"]

    # Insert monitor results in intentionally shuffled order across timestamps,
    # categories, source_ids, and subscriptions, including ties on scanned_at
    # and on (scanned_at, category), plus >10 rows per subscription.
    entries_a = [
        ("2026-08-05T10:00:00Z", "notes", "n-2"),
        ("2026-08-01T10:00:00Z", "emails", "e-old-2"),
        ("2026-08-07T10:00:00Z", "notes", "n-tie-b"),
        ("2026-08-07T10:00:00Z", "docs", "d-tie-b"),
        ("2026-08-07T10:00:00Z", "docs", "d-tie-a"),
        ("2026-08-07T10:00:00Z", "notes", "n-tie-a"),
        ("2026-08-03T10:00:00Z", "emails", "e-mid"),
        ("2026-08-09T10:00:00Z", "emails", "e-newest"),
        ("2026-08-02T10:00:00Z", "docs", "d-early"),
        ("2026-08-06T10:00:00Z", "docs", "d-6b"),
        ("2026-08-06T10:00:00Z", "docs", "d-6a"),
        ("2026-08-01T10:00:00Z", "docs", "d-old-1"),
        ("2026-08-08T10:00:00Z", "chats", "c-8"),
    ]
    entries_b = [
        ("2026-08-04T00:00:00Z", "notes", "b-2"),
        ("2026-08-04T00:00:00Z", "docs", "b-1"),
        ("2026-08-04T00:00:00Z", "docs", "b-0"),
        ("2026-08-01T00:00:00Z", "emails", "b-old"),
        ("2026-08-10T00:00:00Z", "notes", "b-top-2"),
        ("2026-08-10T00:00:00Z", "docs", "b-top-1"),
    ]

    for idx in range(max(len(entries_a), len(entries_b))):
        if idx < len(entries_a):
            ts, category, src_id = entries_a[idx]
            radar.run(
                db,
                "alice",
                "scan",
                {
                    "items": [
                        {
                            "category": category,
                            "id": src_id,
                            "title": f"Title {src_id}",
                            "text": f"Excerpt {src_id}",
                        }
                    ],
                    "subscription_id": sub_a,
                    "now": ts,
                },
            )
        if idx < len(entries_b):
            ts, category, src_id = entries_b[idx]
            radar.run(
                db,
                "alice",
                "scan",
                {
                    "items": [
                        {
                            "category": category,
                            "id": src_id,
                            "title": f"Title {src_id}",
                            "text": f"Excerpt {src_id}",
                        }
                    ],
                    "subscription_id": sub_b,
                    "now": ts,
                },
            )

    # Also update an older row to a newer timestamp via ON CONFLICT DO UPDATE
    # so its rowid stays early while its rank moves to the front.
    radar.run(
        db,
        "alice",
        "scan",
        {
            "items": [
                {
                    "category": "emails",
                    "id": "e-old-2",
                    "title": "Title e-old-2 refreshed",
                    "text": "Excerpt e-old-2 refreshed",
                }
            ],
            "subscription_id": sub_a,
            "now": "2026-08-11T10:00:00Z",
        },
    )
    entries_a = [
        ("2026-08-11T10:00:00Z", "emails", "e-old-2")
        if (cat, sid) == ("emails", "e-old-2")
        else (ts, cat, sid)
        for ts, cat, sid in entries_a
    ]

    response, _, read_queries = _trace_sql(
        monkeypatch, lambda: radar.run(db, "bob", "subscriptions", {})
    )
    monitor_query = next(
        q for q in read_queries if "radar_monitor_results" in q
    )
    assert "ORDER BY ranked.subscription_id,ranked.rn" in monitor_query

    subs = {sub["id"]: sub["results"] for sub in response["subscriptions"]}

    expected_a = sorted(
        entries_a,
        key=lambda e: (-radar._now({"now": e[0]}), e[1], e[2]),
    )[:10]
    expected_b = sorted(
        entries_b,
        key=lambda e: (-radar._now({"now": e[0]}), e[1], e[2]),
    )[:10]

    assert [
        (r["scanned_at"], r["category"], r["id"]) for r in subs[sub_a]
    ] == expected_a
    assert [
        (r["scanned_at"], r["category"], r["id"]) for r in subs[sub_b]
    ] == expected_b


def test_inbox_ranks_by_evidence_and_actionability(db):
    radar.run(
        db,
        "a",
        "scan",
        {
            "items": [
                source("1", "I will follow up with Sam."),
                source("2", "We should review the budget."),
            ],
            "now": "2026-01-01T00:00:00Z",
        },
    )
    # Corroborate the commitment from two more sources/categories.
    radar.run(
        db,
        "b",
        "scan",
        {
            "items": [
                source("3", "We should review the budget."),
                {
                    "category": "docs",
                    "id": "9",
                    "title": "Budget notes",
                    "text": "We should review the budget.",
                },
            ],
            "now": "2026-01-02T00:00:00Z",
        },
    )
    inbox = radar.run(db, "bob", "inbox", {"now": "2026-01-03T00:00:00Z"})
    assert [item["kind"] for item in inbox["items"]] == ["commitment", "follow_up"]
    top, second = inbox["items"]
    assert top["title"] == "We should review the budget."
    assert top["source_count"] == 3
    assert top["category_count"] == 2
    assert top["evidence_count"] == 3
    assert top["score"] > second["score"]
    assert top["expired"] is False
    assert [item["score"] for item in inbox["items"]] == sorted(
        (item["score"] for item in inbox["items"]), reverse=True
    )


def test_scan_consolidates_near_duplicates_but_keeps_distinct_wording(db):
    first = radar.run(
        db,
        "a",
        "scan",
        {
            "items": [source("1", "I will send the revised plan on Friday.")],
            "now": "2026-01-01T00:00:00Z",
        },
    )
    assert first["added"] == 1
    assert first["consolidated"] == 0
    near = radar.run(
        db,
        "b",
        "scan",
        {
            "items": [
                source("2", "I will send the revised plan on Friday please.")
            ],
            "now": "2026-01-02T00:00:00Z",
        },
    )
    assert near["added"] == 0
    assert near["consolidated"] == 1
    assert near["duplicates"] == 1
    assert near["evidence_added"] == 1
    # Plan vs draft is a distinct deliverable, not a rewording.
    distinct = radar.run(
        db,
        "b",
        "scan",
        {
            "items": [source("3", "I will send the revised draft on Friday.")],
            "now": "2026-01-02T00:00:00Z",
        },
    )
    assert distinct["added"] == 1
    assert distinct["consolidated"] == 0

    inbox = radar.run(db, "c", "inbox", {"now": "2026-01-03T00:00:00Z"})
    assert inbox["total"] == 2
    plan = next(
        item for item in inbox["items"] if "revised plan on Friday." in item["title"]
    )
    assert {ev["excerpt"] for ev in plan["evidence"]} == {
        "I will send the revised plan on Friday.",
        "I will send the revised plan on Friday please.",
    }
    assert {(ev["category"], ev["id"]) for ev in plan["evidence"]} == {
        ("emails", "1"),
        ("emails", "2"),
    }


def test_inbox_consolidates_preexisting_near_duplicates(db):
    conn = sqlite3.connect(db)
    try:
        radar.run(db, "a", "inbox", {})  # create schema
        conn.execute(
            "INSERT INTO radar_items (id,kind,title,dedup_key,status,created_by,created_at) "
            "VALUES ('a1','commitment','I will send the revised plan on Friday.','ka','needs_review','alice',1700000000)"
        )
        conn.execute(
            "INSERT INTO radar_items (id,kind,title,dedup_key,status,created_by,created_at) "
            "VALUES ('a2','commitment','I will send revised plan on Friday.','kb','needs_review','alice',1700000000)"
        )
        conn.execute(
            "INSERT INTO radar_evidence (item_id,category,source_id,source_title,url,excerpt) "
            "VALUES ('a1','emails','1','T','https://example.test/1','I will send the revised plan on Friday.')"
        )
        conn.execute(
            "INSERT INTO radar_evidence (item_id,category,source_id,source_title,url,excerpt) "
            "VALUES ('a2','emails','2','T','https://example.test/2','I will send revised plan on Friday.')"
        )
        conn.commit()
    finally:
        conn.close()

    inbox = radar.run(db, "bob", "inbox", {"now": 1700086400})
    assert inbox["total"] == 2
    assert len(inbox["items"]) == 1
    canonical = inbox["items"][0]
    assert canonical["id"] == "a1"
    assert canonical["duplicate_ids"] == ["a2"]
    assert {(ev["category"], ev["id"]) for ev in canonical["evidence"]} == {
        ("emails", "1"),
        ("emails", "2"),
    }

    # Full individual access remains available without consolidation.
    plain = radar.run(
        db, "bob", "inbox", {"now": 1700086400, "consolidate": False}
    )
    assert plain["total"] == 2
    assert {item["id"] for item in plain["items"]} == {"a1", "a2"}


def test_stale_pending_expires_non_destructively_and_stays_reviewable(db):
    radar.run(
        db,
        "a",
        "scan",
        {"items": [source("1")], "now": "2026-01-01T00:00:00Z"},
    )
    fresh = radar.run(db, "b", "inbox", {"now": "2026-01-31T00:00:00Z"})
    assert fresh["total"] == 1
    assert fresh["expired"] == 0
    assert fresh["items"][0]["expired"] is False

    stale = radar.run(db, "b", "inbox", {"now": "2026-02-01T00:00:00Z"})
    assert stale["items"] == []
    assert stale["total"] == 0
    assert stale["expired"] == 1

    digest = radar.run(db, "b", "digest", {"now": "2026-02-01T00:00:00Z"})
    assert digest["items"] == []
    assert digest["counts"] == {"review": 0, "expired": 1, "research": 0}

    with_expired = radar.run(
        db,
        "b",
        "inbox",
        {"now": "2026-02-01T00:00:00Z", "include_expired": True},
    )
    assert with_expired["total"] == 1
    item = with_expired["items"][0]
    assert item["expired"] is True
    assert item["status"] == "needs_review"
    assert item["expires_at"] == "2026-01-31T00:00:00Z"
    assert len(item["evidence"]) == 1

    reviewed = radar.run(
        db,
        "b",
        "review",
        {"id": item["id"], "decision": "dismiss", "now": "2026-02-01T00:00:00Z"},
    )
    assert reviewed["item"]["status"] == "dismissed"
    after = radar.run(
        db,
        "b",
        "inbox",
        {"now": "2026-02-01T00:00:00Z", "include_expired": True},
    )
    assert after["total"] == 0
    assert after["expired"] == 0


def test_scan_sweeps_stale_pending_to_expired_without_deleting(db):
    radar.run(
        db,
        "a",
        "scan",
        {
            "items": [source("1", "I will send the revised plan.")],
            "now": "2026-01-01T00:00:00Z",
        },
    )
    swept = radar.run(
        db,
        "a",
        "scan",
        {
            "items": [source("2", "We should review the hiring budget.")],
            "now": "2026-02-15T00:00:00Z",
        },
    )
    assert swept["expired"] == 1
    assert swept["added"] == 1

    # A materialized expiry remains visible to subsequent reads.
    inbox = radar.run(db, "b", "inbox", {"now":"2026-02-15"})
    assert inbox["total"] == 1
    assert inbox["expired"] == 1
    assert inbox["items"][0]["title"] == "We should review the hiring budget."

    digest = radar.run(db, "b", "digest", {"now":"2026-02-15"})
    assert [item["title"] for item in digest["items"]] == [
        "We should review the hiring budget."
    ]
    assert digest["counts"]["expired"] == 1

    with_expired = radar.run(db, "b", "inbox", {"include_expired": True})
    assert with_expired["total"] == 2
    old = next(
        item
        for item in with_expired["items"]
        if item["title"] == "I will send the revised plan."
    )
    assert old["status"] == "expired"
    assert old["expired"] is True
    assert len(old["evidence"]) == 1
    assert with_expired["items"][-1]["id"] == old["id"]

    reviewed = radar.run(db, "b", "review", {"id": old["id"], "decision": "dismiss"})
    assert reviewed["item"]["status"] == "dismissed"


def test_digest_returns_only_top_three_ranked(db):
    texts = [
        "I will send the alpha report to legal.",
        "We should review the hiring budget with finance.",
        "I will prepare the customer onboarding checklist.",
        "We need to confirm the venue deposit payment.",
        "I will draft the security incident summary.",
    ]
    radar.run(
        db,
        "a",
        "scan",
        {
            "items": [source(str(i), text) for i, text in enumerate(texts, 1)],
            "now": "2026-03-01T00:00:00Z",
        },
    )
    radar.run(
        db,
        "b",
        "scan",
        {
            "items": [
                source("10", texts[0]),
                source("11", texts[2]),
                source("12", texts[2]),
            ],
            "now": "2026-03-01T01:00:00Z",
        },
    )
    digest = radar.run(
        db, "c", "digest", {"limit": 100, "now": "2026-03-02T00:00:00Z"}
    )
    assert len(digest["items"]) == 3
    assert digest["items"][0]["title"] == texts[2]
    assert digest["items"][0]["source_count"] == 3
    assert digest["items"][1]["title"] == texts[0]
    assert [item["score"] for item in digest["items"]] == sorted(
        (item["score"] for item in digest["items"]), reverse=True
    )
    assert digest["counts"] == {"review": 5, "expired": 0, "research": 0}

    # Inbox still exposes every pending suggestion for human review.
    inbox = radar.run(db, "c", "inbox", {"now": "2026-03-02T00:00:00Z"})
    assert inbox["total"] == 5
    assert {item["title"] for item in inbox["items"]} == set(texts)


def test_inbox_rejects_non_boolean_selectivity_flags(db):
    with pytest.raises(ValueError):
        radar.run(db, "a", "inbox", {"include_expired": "yes"})
    with pytest.raises(ValueError):
        radar.run(db, "a", "inbox", {"consolidate": 1})


def test_prefix_matcher_parity_with_brute_force_for_inbox_and_scan(tmp_path):
    # 1. Inbox consolidation parity: empty/short titles, digit differences,
    # contractions, Jaccard 0.8 boundary, and earliest-group selection when an
    # item matches multiple existing canonical groups.
    inbox_db = str(tmp_path / "inbox_parity.sqlite")
    radar.run(inbox_db, "alice", "inbox", {"now": "2026-06-01T00:00:00Z"})

    # Rows with varied kinds, timestamps, evidence counts, and tricky titles.
    # Explicit multi-group bridge:
    # - g1 (5 tokens): "i will send alpha beta"
    # - g2 (5 tokens): "i will send alpha gamma" (4/6 = 0.667 -> distinct group)
    # - bridge (4 tokens): "i will send alpha" (4/5 = 0.8 with BOTH g1 and g2!)
    # Ranked order puts g1 before g2, so bridge must consolidate into g1 (earliest).
    seed_rows = [
        ("g1", "commitment", "I will send alpha beta.", 1700000030, 3),
        ("g2", "commitment", "I will send alpha gamma.", 1700000020, 2),
        ("bridge", "commitment", "I will send alpha.", 1700000010, 1),
        ("empty1", "commitment", "!!!", 1700000009, 2),
        ("empty2", "commitment", "---", 1700000008, 1),
        ("short1", "commitment", "Send it.", 1700000007, 2),
        ("short2", "commitment", "Send it!", 1700000006, 1),
        ("short3", "commitment", "Send now.", 1700000005, 1),
        ("digit1", "commitment", "I will send revised draft 1 on Friday.", 1700000004, 2),
        ("digit2", "commitment", "I will send revised draft 2 on Friday.", 1700000003, 1),
        ("contr1", "commitment", "I'll send the revised plan on Friday.", 1700000002, 2),
        ("contr2", "commitment", "I will send the revised plan on Friday please.", 1700000001, 1),
        ("repeat1", "commitment", "I will review the review plan on Friday.", 1700000000, 1),
        ("kind_fu", "follow_up", "I will send the revised plan on Friday.", 1700000002, 2),
    ]

    conn = sqlite3.connect(inbox_db)
    try:
        for idx, (item_id, kind, title, created_at, ev_count) in enumerate(seed_rows):
            conn.execute(
                "INSERT INTO radar_items (id,kind,title,dedup_key,status,created_by,created_at) "
                "VALUES (?,?,?,?,'needs_review','alice',?)",
                (item_id, kind, title, f"key-{idx}", created_at),
            )
            for e in range(ev_count):
                conn.execute(
                    "INSERT INTO radar_evidence (item_id,category,source_id,source_title,url,excerpt) "
                    "VALUES (?,?,?,?,?,?)",
                    (item_id, "emails", f"src-{idx}-{e}", "T", None, f"{title} #{e}"),
                )
        conn.commit()

        # Compute brute-force expected consolidation groups using the original logic.
        ref_now = 1700086400
        db_rows = conn.execute(
            "SELECT id,kind,title,status,created_at FROM radar_items "
            "WHERE status IN ('needs_review','expired')"
        ).fetchall()
        ev_map = radar._evidence_by_items(conn, [r[0] for r in db_rows])
        ranked = sorted(
            db_rows,
            key=lambda r: (
                radar._expired(r[4], r[3], ref_now),
                -radar._score(
                    r[1], r[2], *radar._evidence_stats(ev_map[r[0]]), r[4], ref_now
                ),
                -r[4],
                r[0],
            ),
        )
        bf_groups = []
        for r in ranked:
            toks = set(radar._tokens(r[2]))
            placed = False
            for grp in bf_groups:
                if grp[0][1] == r[1] and radar._near_duplicate(
                    set(radar._tokens(grp[0][2])), toks
                ):
                    grp.append(r)
                    placed = True
                    break
            if not placed:
                bf_groups.append([r])
        expected_map = {grp[0][0]: [m[0] for m in grp[1:]] for grp in bf_groups}
    finally:
        conn.close()

    inbox = radar.run(inbox_db, "bob", "inbox", {"now": 1700086400, "limit": 50})
    actual_map = {item["id"]: item["duplicate_ids"] for item in inbox["items"]}
    assert actual_map == expected_map
    # Explicitly verify key edge-case expectations:
    assert "bridge" in actual_map["g1"]
    assert "bridge" not in actual_map.get("g2", [])
    assert actual_map["empty1"] == ["empty2"]
    assert actual_map["short1"] == ["short2"]
    assert "short3" in actual_map
    assert "digit1" in actual_map and "digit2" in actual_map
    assert "contr2" in actual_map["contr1"]
    assert "kind_fu" in actual_map

    # 2. Scan tie-breaking & dynamic-insert parity: verify (-cand_evidence,
    # cand_created, cand_id) tie-breaking including in-batch evidence updates
    # and dynamic insertions within a single scan call.
    scan_db = str(tmp_path / "scan_parity.sqlite")
    radar.run(scan_db, "alice", "inbox", {"now": "2026-06-01T00:00:00Z"})
    conn = sqlite3.connect(scan_db)
    try:
        # Three preexisting candidates that all match "I will send alpha." (4/5 = 0.8):
        # - c_high_ev: 1 evidence initially, will get +1 via dedup_key hit in batch -> 2 evidence
        # - c_older: 1 evidence, older created_at (1000)
        # - c_id_a vs c_id_b: both 1 evidence, same created_at (2000), id 'c_id_a' < 'c_id_b'
        pre = [
            ("c_high_ev", "I will send alpha delta.", 3000, 1),
            ("c_older", "I will send alpha epsilon.", 1000, 1),
            ("c_id_b", "I will send alpha zeta.", 2000, 1),
            ("c_id_a", "I will send alpha eta.", 2000, 1),
        ]
        for item_id, title, created_at, ev_count in pre:
            conn.execute(
                "INSERT INTO radar_items (id,kind,title,dedup_key,status,created_by,created_at) "
                "VALUES (?,'commitment',?,?,'needs_review','alice',?)",
                (item_id, title, radar._key("commitment", title), created_at),
            )
            for e in range(ev_count):
                conn.execute(
                    "INSERT INTO radar_evidence (item_id,category,source_id,source_title,url,excerpt) "
                    "VALUES (?,'emails',?,'T',NULL,?)",
                    (item_id, f"pre-{item_id}-{e}", title),
                )
        conn.commit()
    finally:
        conn.close()

    # Batch exercises:
    # 1) New unique sentence inserted dynamically ("dyn1").
    # 2) Near-duplicate of dyn1 in the SAME scan batch -> must consolidate into dyn1.
    # 3) Digit-different sentence ("draft 1" vs "draft 2") -> must NOT consolidate.
    # 4) Exact dedup_key hit on c_high_ev -> boosts c_high_ev evidence from 1 to 2.
    # 5) "I will send alpha." matches all 4 pre-existing candidates -> must pick
    #    c_high_ev because its in-batch evidence count is now 2 > 1!
    batch_sources = [
        source("b1", "I will prepare the quarterly security audit checklist."),
        source("b2", "I will prepare the quarterly security audit checklist today."),
        source("b3", "I will send revised draft 1 on Friday."),
        source("b4", "I will send revised draft 2 on Friday."),
        source("b5", "I will send alpha delta."),
        source("b6", "I will send alpha."),
    ]
    res = radar.run(
        scan_db, "bob", "scan", {"items": batch_sources, "now": 4000}
    )
    assert res["extracted"] == 6
    assert res["added"] == 3  # b1, b3, b4
    assert res["consolidated"] == 2  # b2 -> b1, b6 -> c_high_ev
    assert res["duplicates"] == 3  # b2, b5, b6
    assert res["evidence_added"] == 6

    conn = sqlite3.connect(scan_db)
    try:
        ev_for_high = [
            r[0]
            for r in conn.execute(
                "SELECT excerpt FROM radar_evidence WHERE item_id='c_high_ev' ORDER BY id"
            ).fetchall()
        ]
        assert "I will send alpha." in ev_for_high
        assert len(ev_for_high) == 3

        # Now test tie-break by created_at and id when evidence counts are equal:
        # Remove c_high_ev so c_older (created 1000) beats c_id_a/c_id_b (created 2000).
        conn.execute("DELETE FROM radar_items WHERE id='c_high_ev'")
        conn.commit()
    finally:
        conn.close()

    res2 = radar.run(
        scan_db, "bob", "scan", {"items": [source("b7", "I will send alpha.")], "now": 4001}
    )
    assert res2["consolidated"] == 1
    conn = sqlite3.connect(scan_db)
    try:
        ev_for_older = [
            r[0]
            for r in conn.execute(
                "SELECT excerpt FROM radar_evidence WHERE item_id='c_older'"
            ).fetchall()
        ]
        assert "I will send alpha." in ev_for_older

        # Remove c_older so c_id_a and c_id_b tie on evidence (1) and created_at (2000):
        # c_id_a must win by id tie-break.
        conn.execute("DELETE FROM radar_items WHERE id='c_older'")
        conn.commit()
    finally:
        conn.close()

    res3 = radar.run(
        scan_db, "bob", "scan", {"items": [source("b8", "I will send alpha.")], "now": 4002}
    )
    assert res3["consolidated"] == 1
    conn = sqlite3.connect(scan_db)
    try:
        ev_for_a = [
            r[0]
            for r in conn.execute(
                "SELECT excerpt FROM radar_evidence WHERE item_id='c_id_a'"
            ).fetchall()
        ]
        assert "I will send alpha." in ev_for_a
    finally:
        conn.close()


def test_linear_tokenization_and_single_candidate_query_for_scan_inbox_digest(
    db, monkeypatch
):
    n_pending = 40
    m_scan = 15
    now_iso = "2026-06-01T00:00:00Z"

    # Seed N distinct pending items (enough differing tokens that none are
    # near-duplicates of each other).
    seed_items = [
        source(
            f"seed-{i}",
            f"I will send workspace topic{i:03d} budget{i:03d} memo{i:03d} before Friday.",
        )
        for i in range(n_pending)
    ]
    radar.run(db, "alice", "scan", {"items": seed_items, "now": "2026-05-20T00:00:00Z"})

    def count_tokens(fn):
        calls = 0
        real_tokens = radar._tokens

        def wrapped(title):
            nonlocal calls
            calls += 1
            return real_tokens(title)

        monkeypatch.setattr(radar, "_tokens", wrapped)
        try:
            return fn(), calls
        finally:
            monkeypatch.setattr(radar, "_tokens", real_tokens)

    # 1. inbox: steady-state materialized stats avoid re-tokenizing pending rows
    inbox_res, inbox_token_calls = count_tokens(
        lambda: radar.run(db, "bob", "inbox", {"limit": 50, "now": now_iso})
    )
    assert inbox_res["total"] == n_pending
    assert inbox_token_calls == 0

    # 2. digest: steady-state materialized stats avoid re-tokenizing pending rows
    digest_res, digest_token_calls = count_tokens(
        lambda: radar.run(db, "bob", "digest", {"limit": 50, "now": now_iso})
    )
    assert digest_res["counts"]["review"] == n_pending
    assert digest_token_calls == 0

    # 3. scan: O(N + M) tokenization and at most one pending-candidate SELECT
    # (no per-sentence radar_items candidate queries or correlated subqueries).
    new_items = [
        source(
            f"new-{j}",
            f"I will prepare account client{j:03d} checklist{j:03d} packet{j:03d} tomorrow.",
        )
        for j in range(m_scan)
    ]
    (scan_res, _all_stmts, scan_reads), scan_token_calls = count_tokens(
        lambda: _trace_sql(
            monkeypatch,
            lambda: radar.run(db, "bob", "scan", {"items": new_items, "now": now_iso}),
        )
    )
    assert scan_res["added"] == m_scan
    assert scan_token_calls <= n_pending + m_scan

    candidate_queries = [
        q
        for q in scan_reads
        if "FROM radar_items" in q and "needs_review" in q
    ]
    assert len(candidate_queries) == 1
    assert not any("radar_evidence" in q and "FROM radar_items" in q for q in scan_reads)

    # Verify grouped evidence-count query plan uses covering index without temp B-tree.
    conn = sqlite3.connect(db)
    try:
        plan_lines = [
            row[3]
            for row in conn.execute(
                "EXPLAIN QUERY PLAN SELECT item_id,count(*) FROM radar_evidence "
                "WHERE item_id IN (?,?) GROUP BY item_id",
                ("a", "b"),
            ).fetchall()
        ]
        assert any("COVERING INDEX radar_evidence_item" in line for line in plan_lines)
        for line in plan_lines:
            assert "TEMP B-TREE" not in line
            assert not line.startswith("SCAN radar_")
    finally:
        conn.close()


def _seed_near_duplicate_group(db, *, include_expired_dup=False):
    radar.run(db, "a", "inbox", {})  # create schema
    conn = sqlite3.connect(db)
    try:
        conn.execute(
            "INSERT INTO radar_items (id,kind,title,dedup_key,status,created_by,created_at) "
            "VALUES ('a1','commitment','I will send the revised plan on Friday.','ka','needs_review','alice',1700000000)"
        )
        conn.execute(
            "INSERT INTO radar_items (id,kind,title,dedup_key,status,created_by,created_at) "
            "VALUES ('a2','commitment','I will send revised plan on Friday.','kb','needs_review','alice',1700000000)"
        )
        conn.execute(
            "INSERT INTO radar_evidence (item_id,category,source_id,source_title,url,excerpt) "
            "VALUES ('a1','emails','1','T1','https://example.test/1','I will send the revised plan on Friday.')"
        )
        conn.execute(
            "INSERT INTO radar_evidence (item_id,category,source_id,source_title,url,excerpt) "
            "VALUES ('a1','code','10','T10','https://example.test/10','I will send the revised plan on Friday.')"
        )
        conn.execute(
            "INSERT INTO radar_evidence (item_id,category,source_id,source_title,url,excerpt) "
            "VALUES ('a2','emails','1','T1','https://example.test/1','I will send the revised plan on Friday.')"
        )
        conn.execute(
            "INSERT INTO radar_evidence (item_id,category,source_id,source_title,url,excerpt) "
            "VALUES ('a2','documents','2','T2','https://example.test/2','I will send revised plan on Friday.')"
        )
        if include_expired_dup:
            conn.execute(
                "INSERT INTO radar_items (id,kind,title,dedup_key,status,created_by,created_at) "
                "VALUES ('a3','commitment','I will send the revised plan on Friday please.','kc','expired','alice',1690000000)"
            )
            conn.execute(
                "INSERT INTO radar_evidence (item_id,category,source_id,source_title,url,excerpt) "
                "VALUES ('a3','obsidian','3','T3','https://example.test/3','I will send the revised plan on Friday please.')"
            )
        conn.commit()
    finally:
        conn.close()


def test_review_dismiss_resolves_consolidated_duplicates(db):
    _seed_near_duplicate_group(db)

    reviewed = radar.run(
        db,
        "bob",
        "review",
        {"id": "a1", "decision": "dismiss", "now": 1700086400},
    )
    assert reviewed["item"]["id"] == "a1"
    assert reviewed["item"]["status"] == "dismissed"
    assert reviewed["duplicate_ids"] == ["a2"]
    assert reviewed["item"]["duplicate_ids"] == ["a2"]
    assert {(ev["category"], ev["id"]) for ev in reviewed["item"]["evidence"]} == {
        ("emails", "1"),
        ("code", "10"),
        ("documents", "2"),
    }

    conn = sqlite3.connect(db)
    try:
        rows = conn.execute(
            "SELECT id,status,reviewed_by,reviewed_at FROM radar_items ORDER BY id"
        ).fetchall()
    finally:
        conn.close()
    assert rows == [
        ("a1", "dismissed", "bob", 1700086400),
        ("a2", "dismissed", "bob", 1700086400),
    ]

    inbox = radar.run(db, "bob", "inbox", {"now": 1700086400})
    assert inbox["items"] == []
    assert inbox["total"] == 0
    digest = radar.run(db, "bob", "digest", {"now": 1700086400})
    assert digest["items"] == []
    assert digest["counts"]["review"] == 0


def test_review_accept_merges_deduplicated_evidence_for_on_accept(db):
    _seed_near_duplicate_group(db)
    seen = []

    reviewed = radar.run(
        db,
        "bob",
        "review",
        {"id": "a1", "decision": "accept", "now": 1700086400},
        on_accept=lambda item: seen.append(item) or {"id": "work-1"},
    )
    assert len(seen) == 1
    assert seen[0]["id"] == "a1"
    assert seen[0]["status"] == "accepted"
    assert seen[0]["duplicate_ids"] == ["a2"]
    assert [(ev["category"], ev["id"]) for ev in seen[0]["evidence"]] == [
        ("emails", "1"),
        ("code", "10"),
        ("documents", "2"),
    ]
    assert reviewed["accept_result"] == {"id": "work-1"}
    assert reviewed["duplicate_ids"] == ["a2"]
    assert reviewed["item"]["evidence_count"] == 3
    assert reviewed["item"]["source_count"] == 3
    assert reviewed["item"]["category_count"] == 3

    conn = sqlite3.connect(db)
    try:
        rows = conn.execute(
            "SELECT id,status,reviewed_by,reviewed_at FROM radar_items ORDER BY id"
        ).fetchall()
    finally:
        conn.close()
    assert rows == [
        ("a1", "accepted", "bob", 1700086400),
        ("a2", "accepted", "bob", 1700086400),
    ]


def test_review_resolve_duplicates_false_reviews_only_target_row(db):
    _seed_near_duplicate_group(db)

    with pytest.raises(ValueError):
        radar.run(
            db,
            "bob",
            "review",
            {"id": "a1", "decision": "dismiss", "resolve_duplicates": "no"},
        )

    reviewed = radar.run(
        db,
        "bob",
        "review",
        {
            "id": "a1",
            "decision": "dismiss",
            "resolve_duplicates": False,
            "now": 1700086400,
        },
    )
    assert reviewed["item"]["id"] == "a1"
    assert reviewed["item"]["status"] == "dismissed"
    assert reviewed["duplicate_ids"] == []
    assert reviewed["item"]["duplicate_ids"] == []
    assert [(ev["category"], ev["id"]) for ev in reviewed["item"]["evidence"]] == [
        ("emails", "1"),
        ("code", "10"),
    ]

    inbox = radar.run(db, "bob", "inbox", {"now": 1700086400})
    assert inbox["total"] == 1
    assert [item["id"] for item in inbox["items"]] == ["a2"]


def test_review_resolves_expired_near_duplicate_and_rolls_back_on_accept_failure(db):
    _seed_near_duplicate_group(db, include_expired_dup=True)

    with pytest.raises(RuntimeError, match="work creation failed"):
        radar.run(
            db,
            "bob",
            "review",
            {"id": "a1", "decision": "accept", "now": 1700086400},
            on_accept=lambda _item: (_ for _ in ()).throw(
                RuntimeError("work creation failed")
            ),
        )

    conn = sqlite3.connect(db)
    try:
        before = conn.execute(
            "SELECT id,status,reviewed_by,reviewed_at FROM radar_items ORDER BY id"
        ).fetchall()
    finally:
        conn.close()
    assert before == [
        ("a1", "needs_review", None, None),
        ("a2", "needs_review", None, None),
        ("a3", "expired", None, None),
    ]

    seen = []
    reviewed = radar.run(
        db,
        "bob",
        "review",
        {"id": "a1", "decision": "accept", "now": 1700086400},
        on_accept=lambda item: seen.append(item) or {"id": "work-2"},
    )
    assert reviewed["duplicate_ids"] == ["a2", "a3"]
    assert [(ev["category"], ev["id"]) for ev in seen[0]["evidence"]] == [
        ("emails", "1"),
        ("code", "10"),
        ("documents", "2"),
        ("obsidian", "3"),
    ]

    conn = sqlite3.connect(db)
    try:
        after = conn.execute(
            "SELECT id,status,reviewed_by,reviewed_at FROM radar_items ORDER BY id"
        ).fetchall()
    finally:
        conn.close()
    assert after == [
        ("a1", "accepted", "bob", 1700086400),
        ("a2", "accepted", "bob", 1700086400),
        ("a3", "accepted", "bob", 1700086400),
    ]
    assert (
        radar.run(
            db, "bob", "inbox", {"now": 1700086400, "include_expired": True}
        )["total"]
        == 0
    )





def mail(mid, text, **overrides):
    item = dict(source(mid, text), account="work", sender="alex@example.test", folder="INBOX",
                message_id=f"{mid}@example.test", thread_id="budget", occurred_at="2026-12-16T10:00Z")
    return {**item, **overrides}


def test_scoped_requests_and_promises_ignore_quoted_mail_and_examples(db):
    text = (
        "Subject: Please send old slides.\nFrom: Alex\nDate: today\n\nBody:\n"
        "Could you please review the budget by Friday?\n"
        "I'll send the invoice tomorrow.\n"
        "> Please approve the old invoice.\n"
        "Example: I'll send something.\n"
        "TODO: [insert task]\n"
        "```python\nI will check this test.\n```\n"
        "-- \nPlease review my profile."
    )
    items = [
        mail("a", text),
        mail("b", "Please confirm receipt today.", folder="[Gmail]/Sent Mail",
             receiver="alex@example.test", sender="me@example.test"),
        mail("c", "Thanks!\nI will share a link."),
        mail("d", "On Monday, Sam wrote:\nPlease send an update."),
        mail("e", "---------- Forwarded message ---------\nPlease send the plan."),
        mail("f", "Please sign up now.", sender="no-reply@example.test"),
        mail("g", "I'll send another report.", historical=True),
    ]
    assert radar.run(db, "a", "scan", {"items": items})["added"] == 3
    cards = {card["title"]: card for card in radar.run(db, "a", "inbox", {})["items"]}
    request = cards["Could you please review the budget by Friday?"]
    assert request["direction"] == "mine" and request["due_date"] == "2026-12-18"
    assert request["next_step"] == "Review the budget by Friday"
    assert (request["account"], request["thread_id"]) == ("work", "budget")
    promise = cards["I'll send the invoice tomorrow."]
    assert promise["direction"] == "waiting" and promise["owner"] == "alex@example.test"
    assert promise["due_date"] == "2026-12-17"
    sent = cards["Please confirm receipt today."]
    assert sent["direction"] == "waiting" and sent["due_date"] == "2026-12-16"


def test_scope_separates_accounts_threads_and_different_deliverables(db):
    text = "Please send the revised quarterly budget report to Alex by Friday."
    items = [mail("1", text), mail("2", text, thread_id="legal"), mail("3", text, account="home"),
             mail("4", text.replace("Alex", "Sam"))]
    radar.run(db, "a", "scan", {"items": items})
    inbox = radar.run(db, "a", "inbox", {})["items"]
    assert len(inbox) == 4 and all(not card["duplicate_ids"] for card in inbox)
    radar.run(db, "a", "scan", {"items": [mail("5", "Done.")]})
    assert radar.run(db, "a", "inbox", {})["total"] == 4
    radar.run(db, "a", "scan", {"items": [mail("6", "Cancel the report to Sam.")]})
    assert radar.run(db, "a", "inbox", {})["total"] == 3


@pytest.mark.parametrize("closing,expected", [("Never mind.", "cancelled"), ("Done.", "completed")])
def test_accepted_edits_and_retries_preserve_review(db, closing, expected):
    original = mail("1", "Please send the plan by Friday.", source_revision=5)
    radar.run(db, "a", "scan", {"items": [original]})
    card = radar.run(db, "a", "inbox", {})["items"][0]
    seen = []
    ref = card["id"]
    radar.run(db, "reviewer", "review", {"id": ref, "decision": "accept", "now": 100}, seen.append)
    assert seen[0]["revision"] == card["revision"] and seen[0]["amendment"] is None
    correction = dict(original, text="Please send the plan by 2026-12-22.", source_revision=6)
    radar.run(db, "a", "scan", {"items": [correction, original, correction]})
    edited = radar.accepted_updates(db, [ref, "missing"])[ref]
    assert edited["revision"] != card["revision"]
    assert edited["amendment"] == "updated" and edited["due_date"] == "2026-12-22"
    assert edited["evidence_count"] == 2
    radar.run(db, "a", "scan", {"items": [mail("2", "Correction: Monday instead.")]})
    assert radar.accepted_updates(db, [ref])[ref]["due_date"] == "2026-12-21"
    radar.run(db, "a", "scan", {"items": [mail("3", closing)]})
    assert radar.accepted_updates(db, [ref])[ref]["amendment"] == expected
    assert not radar.run(db, "a", "inbox", {})["items"]
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT status,reviewed_by,reviewed_at FROM radar_items").fetchall() == [
            ("accepted", "reviewer", 100)
        ]
    radar.run(db, "a", "forget", {"category": "emails", "id": "3"})
    assert radar.accepted_updates(db, [ref])[ref]["amendment"] == "updated"


def test_digest_excludes_unchanged_before_limit(db):
    items = [mail(str(i), f"Please review document {i}.", thread_id=str(i)) for i in range(5)]
    radar.run(db, "a", "scan", {"items": items})
    cards = radar.run(db, "a", "digest", {})["items"]
    exclude = {card["id"]: card["revision"] for card in cards}
    remaining = radar.run(db, "a", "digest", {"exclude": exclude})
    assert len(remaining["items"]) == 2 and remaining["counts"]["review"] == 5
    first = cards[0]
    correction = mail("new", "Correction: Friday instead.", thread_id=first["thread_id"])
    radar.run(db, "a", "scan", {"items": [correction]})
    next_page = radar.run(db, "a", "digest", {"exclude": exclude})["items"]
    assert len(next_page) == 3
    assert any(c["id"] == first["id"] and c["revision"] != first["revision"] for c in next_page)


def test_quarantine_legacy_code_only_and_preserve_reviews_and_discussions(db):
    with sqlite3.connect(db) as conn:
        conn.executescript(radar._SCHEMA + "PRAGMA user_version=1;")
        for mid, title, status in [
            ("file", "tests/test_radar.py", "needs_review"),
            ("issue", "Title: Issue #14 in repo", "needs_review"),
            ("reviewed", "example.py", "accepted"),
        ]:
            conn.execute("INSERT INTO radar_items VALUES(?, 'commitment', 'Send it', ?, ?, 'a', 1, 'b', 1)",
                         (mid, mid, status))
            conn.execute("INSERT INTO radar_evidence(item_id,category,source_id,source_title,excerpt) "
                         "VALUES(?,'code',?,?,'Send it')", (mid, mid, title))
    assert [c["id"] for c in radar.run(db, "a", "inbox", {"now": 10})["items"]] == ["issue"]
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT status FROM radar_items WHERE id='file'").fetchone()[0] == "quarantined"
        assert conn.execute("SELECT count(*) FROM radar_evidence").fetchone()[0] == 3
    assert radar.accepted_updates(db, ["reviewed"])["reviewed"]["status"] == "accepted"
    raw = dict(category="code", id="99", title="sample.py", text="TODO: send a sample")
    discussion = dict(raw, id="100", source_type="github_discussion", title="Issue #99",
                      text="Issue #99: release\nStatus: open\nDescription:\nPlease review the release.")
    assert radar.run(db, "a", "scan", {"items": [raw, discussion], "now": 11})["added"] == 1


def test_versioned_edits_withdraw_only_uncorroborated_pending_actions(db):
    first = mail("1", "Please send slides. Please send the plan.", source_revision=1)
    second = mail("2", "Please send the plan.", source_revision=2)
    radar.run(db, "a", "scan", {"items": [first, second]})
    radar.run(db, "a", "scan", {"items": [dict(first, text="Meeting recap.", source_revision=3), first]})
    cards = radar.run(db, "a", "inbox", {})["items"]
    assert [c["title"] for c in cards] == ["Please send the plan."]


def test_reply_headers_separate_people_and_reject_stale_cancellation(db):
    first = mail("1", "Please approve the plan.", thread_id=None)
    other = mail("2", "Please approve the plan.", thread_id=None, references_ids="1@example.test",
                 sender="Jordan <jordan@example.test>")
    reply = mail("3", "Done.", thread_id=None, in_reply_to="1@example.test")
    stale = dict(reply, occurred_at="2026-12-15")
    radar.run(db, "a", "scan", {"items": [first, other, stale]})
    assert radar.run(db, "a", "inbox", {})["total"] == 2
    radar.run(db, "a", "scan", {"items": [reply]})
    remaining = radar.run(db, "a", "inbox", {})["items"]
    assert [r["evidence"][0]["id"] for r in remaining] == ["2"]


def test_schema_v1_and_v2_add_reviewed_index(db, monkeypatch, tmp_path):
    assert radar.SCHEMA_VERSION == radar._SCHEMA_VERSION == 2

    # v1 base _SCHEMA stays free of the review index and upgrades v1 -> v2 cleanly
    v1_db = tmp_path / "radar-v1.sqlite"
    with sqlite3.connect(v1_db) as conn:
        conn.executescript(radar._SCHEMA + "PRAGMA user_version=1;")
        conn.execute(
            "INSERT INTO radar_items (id,kind,title,dedup_key,status,created_by,created_at,reviewed_by,reviewed_at) "
            "VALUES ('r1','commitment','Send it','k1','accepted','alice',1700000000,'bob',1700000100)"
        )
        conn.commit()
        v1_indexes = {
            r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()
        }
        assert "radar_items_reviewed" not in v1_indexes
    radar.run(str(v1_db), "alice", "inbox", {})
    with sqlite3.connect(v1_db) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == radar.SCHEMA_VERSION
        v1_indexes_after = {
            r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()
        }
        assert "radar_items_reviewed" in v1_indexes_after

    # v2 adds radar_items_reviewed without re-running ALTER TABLE
    with sqlite3.connect(db) as conn:
        for stmt in radar._SCHEMA_STATEMENTS:
            conn.execute(stmt)
        conn.execute("ALTER TABLE radar_items ADD COLUMN scope TEXT NOT NULL DEFAULT ''")
        conn.execute("ALTER TABLE radar_items ADD COLUMN intent TEXT NOT NULL DEFAULT '{}'")
        conn.execute("CREATE INDEX radar_scope ON radar_items(scope)")
        conn.execute("ALTER TABLE radar_evidence ADD COLUMN snapshot TEXT")
        conn.execute(
            """CREATE TABLE radar_versions (
                category TEXT NOT NULL, source_id TEXT NOT NULL, revision INTEGER NOT NULL,
                PRIMARY KEY(category,source_id))"""
        )
        conn.execute(
            "INSERT INTO radar_items (id,kind,title,dedup_key,status,created_by,created_at,reviewed_by,reviewed_at) "
            "VALUES ('r1','commitment','Send it','k1','accepted','alice',1700000000,'bob',1700000100)"
        )
        conn.execute("PRAGMA user_version = 2")
        conn.commit()
        indexes_before = {
            r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()
        }
        assert "radar_items_reviewed" not in indexes_before

    traced_sql = []
    real_connect = sqlite3.connect

    def tracing_connect(*args, **kwargs):
        conn = real_connect(*args, **kwargs)
        conn.set_trace_callback(traced_sql.append)
        return conn

    monkeypatch.setattr(radar.sqlite3, "connect", tracing_connect)
    radar.run(db, "alice", "inbox", {})

    upper_sql = [s.strip().upper() for s in traced_sql]
    assert not any("ALTER TABLE" in s for s in upper_sql), traced_sql
    assert any("RADAR_ITEMS_REVIEWED" in s for s in upper_sql), traced_sql

    with sqlite3.connect(db) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == radar.SCHEMA_VERSION
        indexes_after = {
            r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()
        }
        assert "radar_items_reviewed" in indexes_after

    traced_sql.clear()
    radar.run(db, "alice", "inbox", {})
    upper_sql = [s.strip().upper() for s in traced_sql]
    assert not any(s.startswith("CREATE ") for s in upper_sql), traced_sql


def test_migrate_upgrades_v1_idempotently_and_rejects_missing_or_newer(tmp_path):
    missing = tmp_path / "missing.sqlite"
    with pytest.raises(FileNotFoundError):
        radar.migrate(missing)
    assert not missing.exists()

    v1_db = tmp_path / "radar.sqlite"
    with sqlite3.connect(v1_db) as conn:
        conn.executescript(radar._SCHEMA + "PRAGMA user_version=1;")
        conn.execute(
            "INSERT INTO radar_items "
            "(id,kind,title,dedup_key,status,created_by,created_at,reviewed_by,reviewed_at) "
            "VALUES ('acc','commitment','Please send it by 2026-12-25.','k1','accepted','a',100,'b',101)"
        )
        conn.execute(
            "INSERT INTO radar_evidence(item_id,category,source_id,source_title,excerpt) "
            "VALUES('acc','emails','1','Subject','Please send it by 2026-12-25.')"
        )
    assert radar.migrate(v1_db) == radar.SCHEMA_VERSION
    assert radar.migrate(v1_db) == radar.SCHEMA_VERSION
    newer = radar.SCHEMA_VERSION + 1
    with sqlite3.connect(v1_db) as conn:
        assert conn.execute("PRAGMA user_version").fetchone() == (radar.SCHEMA_VERSION,)
        assert conn.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        conn.execute(f"PRAGMA user_version = {newer}")
    with pytest.raises(ValueError, match=f"unsupported radar schema version {newer}"):
        radar.migrate(v1_db)
    with sqlite3.connect(v1_db) as conn:
        assert conn.execute("PRAGMA user_version").fetchone() == (newer,)


def test_ranked_pending_builds_public_items_lazily(db, monkeypatch):
    items = [
        mail(
            str(i),
            f"Please review proposal {i}" + (" urgent today." if i < 3 else "."),
            thread_id=str(i),
            occurred_at=f"2026-12-16T10:{i:02d}Z",
        )
        for i in range(20)
    ]
    radar.run(db, "a", "scan", {"items": items, "now": "2026-12-17T10:00Z"})
    # Mark two items expired via created_at older than STALE_PENDING_DAYS.
    with sqlite3.connect(db) as conn:
        stale_ts = int(
            (
                radar.datetime(2026, 12, 17, 10, 0, tzinfo=radar.timezone.utc)
                - radar.timedelta(days=radar.STALE_PENDING_DAYS + 5)
            ).timestamp()
        )
        conn.execute(
            "UPDATE radar_items SET created_at=? WHERE title IN (?, ?)",
            (
                stale_ts,
                "Please review proposal 18.",
                "Please review proposal 19.",
            ),
        )
        conn.commit()

    ref_now = radar._now({"now": "2026-12-17T10:00Z"})
    full = radar.run(db, "a", "inbox", {"limit": 20, "now": "2026-12-17T10:00Z"})
    assert full["total"] == 18
    assert full["expired"] == 2
    expected_top3 = full["items"][:3]
    expected_after_exclude = full["items"][1:4]

    orig_public_item = radar._public_item
    calls = []

    def counting_public_item(*args, **kwargs):
        calls.append(args[0][0])
        return orig_public_item(*args, **kwargs)

    monkeypatch.setattr(radar, "_public_item", counting_public_item)

    limited = radar.run(db, "a", "inbox", {"limit": 3, "now": "2026-12-17T10:00Z"})
    assert limited["items"] == expected_top3
    assert limited["total"] == 18
    assert limited["expired"] == 2
    assert len(calls) == 3

    calls.clear()
    exclude = {expected_top3[0]["id"]: expected_top3[0]["revision"]}
    with sqlite3.connect(db) as conn:
        page, active, expired = radar._ranked_pending(
            conn, ref_now, 3, exclude=exclude
        )
    assert page == expected_after_exclude
    assert active == 18
    assert expired == 2
    assert len(calls) == 4

    calls.clear()
    with sqlite3.connect(db) as conn:
        empty_page, active, expired = radar._ranked_pending(conn, ref_now, 0)
    assert empty_page == []
    assert active == 18
    assert expired == 2
    assert len(calls) == 0


def test_schema_v1_and_v2_add_covering_indexes_without_version_bump(db, monkeypatch, tmp_path):
    assert radar.SCHEMA_VERSION == radar._SCHEMA_VERSION == 2

    # Build a v2 DB that already has radar_items_reviewed but lacks the new covering indexes.
    with sqlite3.connect(db) as conn:
        for stmt in radar._SCHEMA_STATEMENTS:
            conn.execute(stmt)
        conn.execute("ALTER TABLE radar_items ADD COLUMN scope TEXT NOT NULL DEFAULT ''")
        conn.execute("ALTER TABLE radar_items ADD COLUMN intent TEXT NOT NULL DEFAULT '{}'")
        conn.execute("CREATE INDEX radar_scope ON radar_items(scope)")
        conn.execute("ALTER TABLE radar_evidence ADD COLUMN snapshot TEXT")
        conn.execute(
            """CREATE TABLE radar_versions (
                category TEXT NOT NULL, source_id TEXT NOT NULL, revision INTEGER NOT NULL,
                PRIMARY KEY(category,source_id))"""
        )
        conn.execute("CREATE INDEX radar_items_reviewed ON radar_items(status, reviewed_at)")
        conn.execute("PRAGMA user_version = 2")
        conn.commit()
        before = {
            r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()
        }
        assert "radar_items_pending_scope" not in before
        assert "radar_evidence_stats" not in before

    traced = []
    real_connect = sqlite3.connect

    def tracing_connect(*args, **kwargs):
        conn = real_connect(*args, **kwargs)
        conn.set_trace_callback(traced.append)
        return conn

    monkeypatch.setattr(radar.sqlite3, "connect", tracing_connect)
    radar.run(db, "alice", "inbox", {})

    upper = [s.strip().upper() for s in traced]
    assert not any("ALTER TABLE" in s for s in upper), traced
    assert any("RADAR_ITEMS_PENDING_SCOPE" in s for s in upper), traced
    assert any("RADAR_EVIDENCE_STATS" in s for s in upper), traced

    with sqlite3.connect(db) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 2
        after = {
            r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()
        }
        assert {"radar_items_reviewed", "radar_items_pending_scope", "radar_evidence_stats"} <= after

    # Subsequent run must not issue any CREATE statements.
    traced.clear()
    radar.run(db, "alice", "inbox", {})
    assert not any(s.strip().upper().startswith("CREATE ") for s in traced), traced


def test_ranked_pending_hydrates_only_page_and_multi_member_unscoped_groups(db, monkeypatch):
    # Seed 10 scoped items + 2 unscoped singletons + 1 unscoped near-duplicate pair + 1 expired item.
    scoped_items = [
        mail(
            f"sc-{i}",
            f"Please review quarterly budget packet {i}" + (" urgent today." if i < 2 else "."),
            thread_id=f"thread-{i}",
            occurred_at=f"2026-12-16T10:{i:02d}Z",
        )
        for i in range(10)
    ]
    unscoped_items = [
        source("u-1", "I will send the annual audit summary to finance today."),
        source("u-2", "I will send the annual audit summary to finance."),
        source("u-3", "I will review the vendor contract next week."),
        source("u-4", "We should check the office lease terms."),
    ]
    radar.run(db, "a", "scan", {"items": scoped_items, "now": "2026-12-17T10:00Z"})
    radar.run(db, "a", "scan", {"items": [unscoped_items[0]], "now": "2026-12-17T10:01Z"})
    # Insert u-2 directly as a separate pending unscoped row so consolidation forms a 2-member group.
    with sqlite3.connect(db) as conn:
        conn.execute(
            "INSERT INTO radar_items (id,kind,title,dedup_key,status,created_by,created_at,scope,intent) "
            "VALUES ('dup-u2','commitment','I will send the annual audit summary to finance.','dup-u2-key','needs_review','a',?,'','{}')",
            (radar._now({"now": "2026-12-17T09:00Z"}),),
        )
        conn.execute(
            "INSERT INTO radar_evidence (item_id,category,source_id,source_title,url,excerpt) "
            "VALUES ('dup-u2','notes','n-2','Notes','https://example.test/n2','I will send the annual audit summary to finance.')"
        )
        conn.execute(
            "INSERT INTO radar_items (id,kind,title,dedup_key,status,created_by,created_at,scope,intent) "
            "VALUES ('exp-1','commitment','I will send the old memo.','exp-1-key','expired','a',?,'','{}')",
            (radar._now({"now": "2026-10-01T00:00Z"}),),
        )
        conn.commit()
    radar.run(db, "a", "scan", {"items": unscoped_items[2:], "now": "2026-12-17T10:02Z"})

    hydrated_calls = []
    orig_evidence_by_items = radar._evidence_by_items

    def spy_evidence_by_items(conn, item_ids):
        hydrated_calls.append(list(item_ids))
        return orig_evidence_by_items(conn, item_ids)

    nd_sizes = []
    orig_nd = radar._NearDuplicateIndex

    class SpyNearDuplicateIndex(orig_nd):
        def __init__(self, initial_token_sets=()):
            items_list = list(initial_token_sets)
            nd_sizes.append(len(items_list))
            super().__init__(items_list)

    monkeypatch.setattr(radar, "_evidence_by_items", spy_evidence_by_items)
    monkeypatch.setattr(radar, "_NearDuplicateIndex", SpyNearDuplicateIndex)

    res = radar.run(db, "a", "inbox", {"limit": 3, "now": "2026-12-17T12:00Z"})
    assert res["total"] == 14
    assert res["expired"] == 1
    assert len(res["items"]) == 3
    # Only the 2-member unscoped cluster should enter _NearDuplicateIndex
    # (not the 10 scoped rows or the 2 unscoped singletons).
    assert nd_sizes == [2]
    # _evidence_by_items should only hydrate the 2-member unscoped group and the missing page items,
    # never all 14 pending items.
    total_hydrated = sum(len(ids) for ids in hydrated_calls)
    assert total_hydrated <= 5
    # Verify multi-member unscoped group was consolidated with duplicate_ids preserved.
    full = radar.run(db, "a", "inbox", {"limit": 20, "now": "2026-12-17T12:00Z"})
    merged_card = next(item for item in full["items"] if item["duplicate_ids"])
    assert merged_card["duplicate_ids"] == ["dup-u2"]
    assert merged_card["source_count"] == 2
    assert merged_card["category_count"] == 2


def test_scoped_review_skips_duplicate_scan_even_with_resolve_duplicates(db, monkeypatch):
    items = [
        mail(
            f"m-{i}",
            f"Please review design doc {i}.",
            thread_id=f"t-{i}",
            occurred_at=f"2026-12-16T10:{i:02d}Z",
        )
        for i in range(6)
    ]
    radar.run(db, "alice", "scan", {"items": items, "now": "2026-12-17T10:00Z"})
    target = radar.run(db, "alice", "inbox", {"now": "2026-12-17T10:00Z"})["items"][0]

    def fail_consolidate(*_args, **_kwargs):
        raise AssertionError("scoped review must not run _consolidate_rows")

    monkeypatch.setattr(radar, "_consolidate_rows", fail_consolidate)

    seen = []
    result, statements, _ = _trace_sql(
        monkeypatch,
        lambda: radar.run(
            db,
            "bob",
            "review",
            {
                "id": target["id"],
                "decision": "accept",
                "resolve_duplicates": True,
                "revision": target["revision"],
                "now": "2026-12-17T10:05Z",
            },
            on_accept=lambda item: seen.append(item) or {"ok": True},
        ),
    )
    assert result["item"]["status"] == "accepted"
    assert result["duplicate_ids"] == []
    assert result["accept_result"] == {"ok": True}
    assert len(seen) == 1
    assert not any("KIND=" in s.upper().replace(" ", "") for s in statements), statements


def test_unscoped_review_resolves_before_write_lock_and_rechecks_concurrent_writes(db, monkeypatch):
    now = radar._now({"now": "2026-12-17T10:00Z"})
    radar.run(db, "alice", "inbox", {"now": now})
    with sqlite3.connect(db) as conn:
        # Insert two unscoped near-duplicates + one scoped item of the same kind.
        conn.execute(
            "INSERT INTO radar_items (id,kind,title,dedup_key,status,created_by,created_at,scope,intent) "
            "VALUES ('u1','commitment','I will send the release checklist to ops today.','k-u1','needs_review','a',?,'','{}')",
            (now,),
        )
        conn.execute(
            "INSERT INTO radar_items (id,kind,title,dedup_key,status,created_by,created_at,scope,intent) "
            "VALUES ('u2','commitment','I will send the release checklist to ops.','k-u2','needs_review','a',?,'','{}')",
            (now - 60,),
        )
        conn.execute(
            "INSERT INTO radar_items (id,kind,title,dedup_key,status,created_by,created_at,scope,intent) "
            "VALUES ('s1','commitment','I will send the release checklist to ops today.','k-s1','needs_review','a',?,'[\"emails\",\"a\",\"t1\",null]','{}')",
            (now,),
        )
        for iid, sid in (("u1", "e1"), ("u2", "e2"), ("s1", "e3")):
            conn.execute(
                "INSERT INTO radar_evidence (item_id,category,source_id,source_title,url,excerpt) "
                "VALUES (?,'emails',?,'Subject','https://example.test','I will send the release checklist to ops.')",
                (iid, sid),
            )
        conn.commit()

    # 1. Uncontended unscoped review: candidate scan must run BEFORE BEGIN IMMEDIATE, not inside it.
    result, statements, _ = _trace_sql(
        monkeypatch,
        lambda: radar.run(
            db,
            "bob",
            "review",
            {"id": "u1", "decision": "accept", "resolve_duplicates": True, "now": now + 10},
        ),
    )
    assert result["item"]["status"] == "accepted"
    assert result["duplicate_ids"] == ["u2"]
    upper = [s.strip().upper() for s in statements]
    begin_imm_idx = next(i for i, s in enumerate(upper) if s == "BEGIN IMMEDIATE")
    before_lock = upper[:begin_imm_idx]
    inside_lock = upper[begin_imm_idx:]
    assert any("SCOPE=''" in s.replace(" ", "") and "KIND=" in s.replace(" ", "") for s in before_lock), before_lock
    assert not any("KIND=" in s.replace(" ", "") for s in inside_lock), inside_lock
    # Scoped item s1 must remain pending.
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT status FROM radar_items WHERE id='s1'").fetchone()[0] == "needs_review"

    # 2. Concurrent write between pre-lock read and BEGIN IMMEDIATE triggers in-transaction fallback.
    with sqlite3.connect(db) as conn:
        conn.execute(
            "INSERT INTO radar_items (id,kind,title,dedup_key,status,created_by,created_at,scope,intent) "
            "VALUES ('c1','commitment','I will publish the quarterly roadmap draft today.','k-c1','needs_review','a',?,'','{}')",
            (now,),
        )
        conn.execute(
            "INSERT INTO radar_evidence (item_id,category,source_id,source_title,url,excerpt) "
            "VALUES ('c1','emails','e-c1','Subject','https://example.test','I will publish the quarterly roadmap draft today.')"
        )
        conn.commit()

    orig_resolve = radar._resolve_unscoped_review_group
    resolve_calls = 0

    def inject_concurrent_duplicate(conn, row, ref_now):
        nonlocal resolve_calls
        resolve_calls += 1
        group, evidence = orig_resolve(conn, row, ref_now)
        if resolve_calls == 1:
            # Simulate another connection inserting a new unscoped near-duplicate before BEGIN IMMEDIATE.
            with sqlite3.connect(db) as other:
                other.execute(
                    "INSERT INTO radar_items (id,kind,title,dedup_key,status,created_by,created_at,scope,intent) "
                    "VALUES ('c2','commitment','I will publish the quarterly roadmap draft.','k-c2','needs_review','a',?,'','{}')",
                    (now - 30,),
                )
                other.execute(
                    "INSERT INTO radar_evidence (item_id,category,source_id,source_title,url,excerpt) "
                    "VALUES ('c2','notes','n-c2','Notes','https://example.test/c2','I will publish the quarterly roadmap draft.')"
                )
                other.commit()
        return group, evidence

    monkeypatch.setattr(radar, "_resolve_unscoped_review_group", inject_concurrent_duplicate)
    concurrent_res = radar.run(
        db, "bob", "review", {"id": "c1", "decision": "dismiss", "resolve_duplicates": True, "now": now + 20}
    )
    assert resolve_calls == 2
    assert concurrent_res["item"]["status"] == "dismissed"
    assert concurrent_res["duplicate_ids"] == ["c2"]
    with sqlite3.connect(db) as conn:
        statuses = dict(conn.execute("SELECT id, status FROM radar_items WHERE id IN ('c1','c2')").fetchall())
        assert statuses == {"c1": "dismissed", "c2": "dismissed"}

    # 3. Concurrent review of the target item between pre-lock read and BEGIN IMMEDIATE fails cleanly before on_accept.
    with sqlite3.connect(db) as conn:
        conn.execute(
            "INSERT INTO radar_items (id,kind,title,dedup_key,status,created_by,created_at,scope,intent) "
            "VALUES ('r1','commitment','I will archive the old logs tomorrow.','k-r1','needs_review','a',?,'','{}')",
            (now,),
        )
        conn.execute(
            "INSERT INTO radar_evidence (item_id,category,source_id,source_title,url,excerpt) "
            "VALUES ('r1','emails','e-r1','Subject','https://example.test','I will archive the old logs tomorrow.')"
        )
        conn.commit()

    r_calls = 0

    def inject_concurrent_dismiss(conn, row, ref_now):
        nonlocal r_calls
        r_calls += 1
        group, evidence = orig_resolve(conn, row, ref_now)
        if r_calls == 1:
            with sqlite3.connect(db) as other:
                other.execute(
                    "UPDATE radar_items SET status='dismissed', reviewed_by='other', reviewed_at=? WHERE id='r1'",
                    (now + 25,),
                )
                other.commit()
        return group, evidence

    monkeypatch.setattr(radar, "_resolve_unscoped_review_group", inject_concurrent_dismiss)
    accepted_cb = []
    with pytest.raises(ValueError, match="unknown or already reviewed item"):
        radar.run(
            db,
            "bob",
            "review",
            {"id": "r1", "decision": "accept", "resolve_duplicates": True, "now": now + 30},
            on_accept=lambda item: accepted_cb.append(item),
        )
    assert accepted_cb == []


def _baseline_ranked_pending(
    conn, reference_now, limit, *, include_expired=False, consolidate=True, exclude=None
):
    """Reference full-hydration baseline for parity testing."""
    stale_cutoff = (
        reference_now - radar.STALE_PENDING_SECONDS if reference_now is not None else None
    )
    all_rows = conn.execute(
        """SELECT id,kind,title,status,created_at,scope,intent
           FROM radar_items
           WHERE status IN ('needs_review','expired')"""
    ).fetchall()
    expired_total = sum(
        1 for r in all_rows if radar._expired(r[4], r[3], reference_now)
    )
    active_total = len(all_rows) - expired_total
    if limit <= 0:
        return [], active_total, expired_total

    visible = [
        r
        for r in all_rows
        if include_expired or not radar._expired(r[4], r[3], reference_now)
    ]
    if not visible:
        return [], active_total, expired_total

    all_ids = [r[0] for r in visible]
    all_evidence = radar._evidence_by_items(conn, all_ids)
    evidence_stats = {
        iid: radar._evidence_stats(ev) for iid, ev in all_evidence.items()
    }
    # Reference clustering using direct pairwise _near_duplicate matching.
    scores = {
        r[0]: radar._score(r[1], r[2], *evidence_stats[r[0]], r[4], reference_now)
        for r in visible
    }
    ranked = sorted(
        visible,
        key=lambda r: (
            radar._expired(r[4], r[3], reference_now),
            -scores[r[0]],
            -r[4],
            r[0],
        ),
    )
    if consolidate:
        groups = []
        leader_tokens = []
        for r in ranked:
            if r[5]:
                groups.append([r])
                leader_tokens.append(None)
                continue
            toks = frozenset(radar._tokens(r[2]))
            matched_idx = None
            for idx, (grp, ltoks) in enumerate(zip(groups, leader_tokens)):
                if ltoks is not None and grp[0][1] == r[1] and radar._near_duplicate(ltoks, toks):
                    matched_idx = idx
                    break
            if matched_idx is not None:
                groups[matched_idx].append(r)
            else:
                groups.append([r])
                leader_tokens.append(toks)
    else:
        groups = [[r] for r in ranked]

    entries = []
    for grp in groups:
        canonical = grp[0]
        merged_ev = radar._merge_evidence(grp, all_evidence)
        sources, categories, count = radar._evidence_stats(merged_ev)
        group_score = radar._score(
            canonical[1], canonical[2], sources, categories, count, canonical[4], reference_now
        )
        entries.append(
            (
                radar._expired(canonical[4], canonical[3], reference_now),
                -group_score,
                -canonical[4],
                canonical[0],
                canonical,
                merged_ev,
                group_score,
                grp,
            )
        )
    entries.sort(key=lambda e: e[:4])

    page = []
    for _, _, _, canonical_id, canonical, ev, group_score, grp in entries:
        item = radar._public_item(
            canonical,
            ev,
            reference_now,
            score=group_score,
            duplicate_ids=[m[0] for m in grp[1:]],
        )
        if exclude and exclude.get(canonical_id) == item["revision"]:
            continue
        page.append(item)
        if len(page) >= limit:
            break
    return page, active_total, expired_total


def _baseline_resolve_unscoped_review_group(conn, row, reference_now):
    """Reference full-kind clustering baseline for review group parity testing."""
    item_id = row[0]
    kind_rows = conn.execute(
        """SELECT id,kind,title,status,created_at,scope,intent FROM radar_items
           WHERE status IN ('needs_review','expired') AND scope='' AND kind=?""",
        (row[1],),
    ).fetchall()
    evidence_stats = radar._evidence_stats_by_items(conn, [r[0] for r in kind_rows])
    groups = radar._consolidate_rows(
        kind_rows, evidence_stats, reference_now, consolidate=True
    )
    matched = next(
        (group for group in groups if any(m[0] == item_id for m in group)),
        [row],
    )
    group = [row, *(m for m in matched if m[0] != item_id)]
    group_evidence = radar._evidence_by_items(conn, [member[0] for member in group])
    return group, radar._merge_evidence(group, group_evidence)


def test_randomized_parity_lazy_ranked_pending_and_targeted_review(db):
    import random

    rng = random.Random(20261228)
    now = radar._now({"now": "2026-12-28T12:00:00Z"})
    radar.run(db, "alice", "inbox", {"now": now})

    categories = ("emails", "notes", "docs")
    shared_sources = [f"shared-{i}" for i in range(6)]

    # Build a diverse backlog: overlapping evidence sources, tied scores/timestamps,
    # expired and active items, short (<4 token) titles, digit signatures, scoped + unscoped.
    item_rows = []
    ev_rows = []
    idx = 0

    def add_item(kind, title, created_at, status="needs_review", scope="", ev_specs=()):
        nonlocal idx
        iid = f"item-{idx:03d}"
        idx += 1
        item_rows.append(
            (iid, kind, title, f"dk-{iid}", status, "alice", created_at, scope, "{}")
        )
        for cat, sid, excerpt in ev_specs:
            ev_rows.append(
                (iid, cat, sid, f"Title {sid}", f"https://example.test/{sid}", excerpt)
            )
        return iid

    # 12 multi-member clusters with overlapping sources across members (creating ub > exact_score)
    # and deliberate score/timestamp ties.
    for c in range(12):
        kind = "commitment" if c % 2 == 0 else "follow_up"
        digit_tag = f" {c // 3}" if c % 3 != 0 else ""
        urgent = " urgent" if c % 4 == 0 else ""
        base = f"I will send the quarterly budget packet{digit_tag} to finance"
        variants = [
            f"{base}{urgent} today.",
            f"{base} today.",
            f"{base}.",
        ]
        # Share timestamps across pairs of clusters to force ties.
        base_ts = now - (c // 2) * 3600 if c < 10 else now - (radar.STALE_PENDING_SECONDS + 7200)
        status = "expired" if c == 11 else "needs_review"
        for m, title in enumerate(variants):
            specs = []
            # Mix shared and unique evidence sources so sum(stats) > merged(stats).
            for _ in range(rng.randint(1, 3)):
                cat = rng.choice(categories)
                sid = rng.choice(shared_sources) if rng.random() < 0.6 else f"u-{c}-{m}-{rng.randint(0, 4)}"
                specs.append((cat, sid, f"Excerpt {sid}"))
            # Deduplicate exact (cat, sid, excerpt) for UNIQUE constraint.
            specs = list(dict.fromkeys(specs))
            add_item(kind, title, base_ts - m * 10, status=status, scope="", ev_specs=specs)

    # Short (<4 tokens) identical and distinct titles
    add_item("commitment", "Send memo", now - 100, ev_specs=[("emails", "short-1", "Send memo")])
    add_item("commitment", "Send memo", now - 200, ev_specs=[("notes", "short-2", "Send memo")])
    add_item("commitment", "Check logs", now - 150, ev_specs=[("emails", "short-3", "Check logs")])

    # Scoped items + unscoped singletons with overlapping timestamps
    for s in range(10):
        kind = "commitment" if s % 2 == 0 else "follow_up"
        scope = f'["emails","alice","thread-{s}",null]' if s < 5 else ""
        ts = now - (s % 4) * 3600
        specs = [(rng.choice(categories), f"single-{s}-{e}", f"Ex {s}-{e}") for e in range(rng.randint(1, 3))]
        add_item(
            kind,
            f"Please review onboarding checklist item {100 + s} with ops.",
            ts,
            status="expired" if s == 9 else "needs_review",
            scope=scope,
            ev_specs=specs,
        )

    with sqlite3.connect(db) as conn:
        conn.executemany(
            "INSERT INTO radar_items (id,kind,title,dedup_key,status,created_by,created_at,scope,intent) VALUES (?,?,?,?,?,?,?,?,?)",
            item_rows,
        )
        conn.executemany(
            "INSERT INTO radar_evidence (item_id,category,source_id,source_title,url,excerpt) VALUES (?,?,?,?,?,?)",
            ev_rows,
        )
        conn.commit()

        # Verify _ranked_pending parity across limits, include_expired, consolidate, and exclude.
        full_active, _, _ = _baseline_ranked_pending(conn, now, 100, include_expired=False, consolidate=True)
        exclude_map = {
            full_active[0]["id"]: full_active[0]["revision"],
            full_active[2]["id"]: full_active[2]["revision"],
            full_active[4]["id"]: "wrong-revision",
        }
        for include_expired in (False, True):
            for consolidate in (True, False):
                for limit in (1, 3, 7, 20, 100):
                    for exclude in (None, exclude_map):
                        got = radar._ranked_pending(
                            conn,
                            now,
                            limit,
                            include_expired=include_expired,
                            consolidate=consolidate,
                            exclude=exclude,
                        )
                        expected = _baseline_ranked_pending(
                            conn,
                            now,
                            limit,
                            include_expired=include_expired,
                            consolidate=consolidate,
                            exclude=exclude,
                        )
                        assert got == expected, (
                            f"Mismatch for include_expired={include_expired}, "
                            f"consolidate={consolidate}, limit={limit}, exclude={bool(exclude)}"
                        )

        # Verify _resolve_unscoped_review_group parity for EVERY unscoped row.
        unscoped_rows = conn.execute(
            """SELECT id,kind,title,status,created_at,scope,intent
               FROM radar_items WHERE status IN ('needs_review','expired') AND scope=''"""
        ).fetchall()
        for row in unscoped_rows:
            got_group, got_ev = radar._resolve_unscoped_review_group(conn, row, now)
            exp_group, exp_ev = _baseline_resolve_unscoped_review_group(conn, row, now)
            assert got_group == exp_group, f"Group mismatch for {row[0]}"
            assert got_ev == exp_ev, f"Evidence mismatch for {row[0]}"


def test_unscoped_review_multi_hop_connected_component(db):
    now = radar._now({"now": "2026-12-28T12:00:00Z"})
    radar.run(db, "alice", "inbox", {"now": now})

    # 3-item chain A -- B -- C where A matches B and B matches C, but A does NOT match C:
    # A (10 tokens): i will send the quarterly budget report to finance today
    # B (8 tokens):  i will send the quarterly budget report to   (8/10 = 0.8 >= 0.8)
    # C (7 tokens):  i will send the quarterly budget report      (7/8 = 0.875 >= 0.8, 7/10 = 0.7 < 0.8)
    title_a = "I will send the quarterly budget report to finance today."
    title_b = "I will send the quarterly budget report to."
    title_c = "I will send the quarterly budget report."
    tok_a = frozenset(radar._tokens(title_a))
    tok_b = frozenset(radar._tokens(title_b))
    tok_c = frozenset(radar._tokens(title_c))
    assert radar._near_duplicate(tok_a, tok_b)
    assert radar._near_duplicate(tok_b, tok_c)
    assert not radar._near_duplicate(tok_a, tok_c)

    # Also a V-shaped chain X -- Y -- Z where Y is a subset of both X and Z,
    # but X and Z differ in non-subset tokens so X does not match Z.
    title_x = "I will review the vendor security contract with legal today."
    title_y = "I will review the vendor security contract with legal."
    title_z = "I will review the vendor security contract with legal tomorrow."
    tok_x = frozenset(radar._tokens(title_x))
    tok_y = frozenset(radar._tokens(title_y))
    tok_z = frozenset(radar._tokens(title_z))
    assert radar._near_duplicate(tok_x, tok_y)
    assert radar._near_duplicate(tok_y, tok_z)
    assert not radar._near_duplicate(tok_x, tok_z)

    with sqlite3.connect(db) as conn:
        # Case 1: B has highest evidence so B is canonical leader for {A, B, C}.
        # Case 2: X has highest evidence so X leads {X, Y} while Z is separate.
        rows = [
            ("chain-a", "commitment", title_a, "dk-a", "needs_review", "a", now - 10, "", "{}"),
            ("chain-b", "commitment", title_b, "dk-b", "needs_review", "a", now, "", "{}"),
            ("chain-c", "commitment", title_c, "dk-c", "needs_review", "a", now - 20, "", "{}"),
            ("vee-x", "commitment", title_x, "dk-x", "needs_review", "a", now, "", "{}"),
            ("vee-y", "commitment", title_y, "dk-y", "needs_review", "a", now - 10, "", "{}"),
            ("vee-z", "commitment", title_z, "dk-z", "needs_review", "a", now - 20, "", "{}"),
        ]
        conn.executemany(
            "INSERT INTO radar_items (id,kind,title,dedup_key,status,created_by,created_at,scope,intent) VALUES (?,?,?,?,?,?,?,?,?)",
            rows,
        )
        # Give chain-b extra sources so B outranks A (which has 'today' time bonus).
        ev = [
            ("chain-a", "emails", "sa-1", "S", "https://example.test/a1", title_a),
            ("chain-b", "emails", "sb-1", "S", "https://example.test/b1", title_b),
            ("chain-b", "notes", "sb-2", "S", "https://example.test/b2", title_b),
            ("chain-b", "docs", "sb-3", "S", "https://example.test/b3", title_b),
            ("chain-c", "emails", "sc-1", "S", "https://example.test/c1", title_c),
            ("vee-x", "emails", "sx-1", "S", "https://example.test/x1", title_x),
            ("vee-x", "notes", "sx-2", "S", "https://example.test/x2", title_x),
            ("vee-y", "emails", "sy-1", "S", "https://example.test/y1", title_y),
            ("vee-z", "emails", "sz-1", "S", "https://example.test/z1", title_z),
        ]
        conn.executemany(
            "INSERT INTO radar_evidence (item_id,category,source_id,source_title,url,excerpt) VALUES (?,?,?,?,?,?)",
            ev,
        )
        conn.commit()

        for row in conn.execute(
            "SELECT id,kind,title,status,created_at,scope,intent FROM radar_items"
        ).fetchall():
            got_group, got_ev = radar._resolve_unscoped_review_group(conn, row, now)
            exp_group, exp_ev = _baseline_resolve_unscoped_review_group(conn, row, now)
            assert got_group == exp_group, f"Multi-hop mismatch for {row[0]}"
            assert got_ev == exp_ev

        # Confirm reviewing chain-a resolves the entire 3-item group {chain-a, chain-b, chain-c}.
        row_a = conn.execute(
            "SELECT id,kind,title,status,created_at,scope,intent FROM radar_items WHERE id='chain-a'"
        ).fetchone()
        group_a, _ = radar._resolve_unscoped_review_group(conn, row_a, now)
        assert {m[0] for m in group_a} == {"chain-a", "chain-b", "chain-c"}

        # Confirm reviewing vee-z resolves ONLY {vee-z} (because vee-x absorbed vee-y).
        row_z = conn.execute(
            "SELECT id,kind,title,status,created_at,scope,intent FROM radar_items WHERE id='vee-z'"
        ).fetchone()
        group_z, _ = radar._resolve_unscoped_review_group(conn, row_z, now)
        assert {m[0] for m in group_z} == {"vee-z"}


def test_digest_lazy_hydration_and_review_targeted_stats_regression_guard(db, monkeypatch):
    now = radar._now({"now": "2026-12-28T12:00:00Z"})
    radar.run(db, "alice", "inbox", {"now": now})

    # Seed 60 multi-member unscoped clusters (180 items) + 40 singletons.
    # Top 3 clusters have clearly higher evidence counts than the remaining 57 clusters.
    item_rows = []
    ev_rows = []
    for c in range(60):
        urgent = " urgent today" if c < 3 else ""
        titles = [
            f"I will deliver quarterly milestone report {c} to engineering{urgent}.",
            f"I will deliver quarterly milestone report {c} to engineering.",
            f"I will deliver quarterly milestone report {c} to engineering{urgent} please.",
        ]
        ev_count = 4 if c < 3 else 1
        for m, title in enumerate(titles):
            iid = f"cl-{c}-{m}"
            item_rows.append(
                (iid, "commitment", title, f"dk-{iid}", "needs_review", "alice", now - c * 60 - m, "", "{}")
            )
            for e in range(ev_count):
                ev_rows.append(
                    (iid, f"cat{e % 2}", f"src-{c}-{m}-{e}", "T", f"https://example.test/{iid}/{e}", title)
                )

    for u in range(40):
        iid = f"sg-{u}"
        title = f"I will check infrastructure alert {1000 + u} with oncall."
        item_rows.append(
            (iid, "commitment", title, f"dk-{iid}", "needs_review", "alice", now - 5000 - u, "", "{}")
        )
        ev_rows.append((iid, "emails", f"sg-src-{u}", "T", f"https://example.test/{iid}", title))

    with sqlite3.connect(db) as conn:
        conn.executemany(
            "INSERT INTO radar_items (id,kind,title,dedup_key,status,created_by,created_at,scope,intent) VALUES (?,?,?,?,?,?,?,?,?)",
            item_rows,
        )
        conn.executemany(
            "INSERT INTO radar_evidence (item_id,category,source_id,source_title,url,excerpt) VALUES (?,?,?,?,?,?)",
            ev_rows,
        )
        conn.commit()

    ev_hydrated_ids = []
    orig_evidence_by_items = radar._evidence_by_items

    def spy_evidence_by_items(conn, item_ids):
        ev_hydrated_ids.extend(item_ids)
        return orig_evidence_by_items(conn, item_ids)

    stats_requested_ids = []
    orig_stats_by_items = radar._evidence_stats_by_items

    def spy_stats_by_items(conn, item_ids):
        stats_requested_ids.extend(item_ids)
        return orig_stats_by_items(conn, item_ids)

    monkeypatch.setattr(radar, "_evidence_by_items", spy_evidence_by_items)
    monkeypatch.setattr(radar, "_evidence_stats_by_items", spy_stats_by_items)

    # 1. digest(limit=3) must hydrate O(limit) item IDs, never all 180 multi-member items.
    digest_res = radar.run(db, "alice", "digest", {"limit": 3, "now": now})
    assert len(digest_res["items"]) == 3
    assert digest_res["counts"]["review"] == 220
    assert len(ev_hydrated_ids) <= 12, f"Expected O(limit) hydrated IDs, got {len(ev_hydrated_ids)}"

    # 2. Unscoped review must aggregate evidence stats ONLY for the target component (3 items),
    # never all 220 items of the kind.
    stats_requested_ids.clear()
    ev_hydrated_ids.clear()
    review_res = radar.run(
        db,
        "alice",
        "review",
        {"id": "cl-10-0", "decision": "dismiss", "resolve_duplicates": True, "now": now + 10},
    )
    assert review_res["item"]["status"] == "dismissed"
    assert set(review_res["duplicate_ids"]) == {"cl-10-1", "cl-10-2"}
    assert set(stats_requested_ids) == {"cl-10-0", "cl-10-1", "cl-10-2"}
    assert set(ev_hydrated_ids) == {"cl-10-0", "cl-10-1", "cl-10-2"}


def test_scan_scoped_duplicate_bucket_stays_ambiguous(db):
    now = radar._now({"now": "2026-12-16T10:00:00Z"})
    radar.run(db, "alice", "inbox", {"now": now})

    scope = radar._context(mail("1", ""), "emails", "1", now)[0]
    base_intent = radar._intent(
        "Please send the budget by Friday.",
        radar._context(mail("1", ""), "emails", "1", now)[1],
    )
    with sqlite3.connect(db) as conn:
        for idx in ("dup-1", "dup-2"):
            conn.execute(
                "INSERT INTO radar_items (id,kind,title,dedup_key,status,created_by,created_at,scope,intent) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    idx,
                    "commitment",
                    "Please send the budget by Friday.",
                    idx,
                    "needs_review",
                    "alice",
                    now,
                    scope,
                    radar.json.dumps(base_intent),
                ),
            )
            conn.execute(
                "INSERT INTO radar_evidence (item_id,category,source_id,source_title,url,excerpt) "
                "VALUES (?,?,?,?,?,?)",
                (idx, "emails", idx, "Planning thread", f"https://example.test/{idx}", "Please send the budget by Friday."),
            )
        conn.commit()

    # Two matching candidates in one scoped item must each see len(matches) >= 2
    # (ambiguous bucket -> record=None) and insert new records rather than matching.
    res = radar.run(
        db,
        "alice",
        "scan",
        {
            "items": [
                mail(
                    "3",
                    "Please send the budget by Monday. Please send the budget by Tuesday.",
                    occurred_at="2026-12-16T11:00Z",
                )
            ],
            "now": "2026-12-16T11:00:00Z",
        },
    )
    assert res["extracted"] == 2
    assert res["added"] == 2
    inbox = radar.run(db, "alice", "inbox", {"now": "2026-12-16T11:00:00Z"})
    assert inbox["total"] == 4


def test_scan_scoped_updated_amendment_followed_by_non_amendment_candidate(db):
    radar.run(
        db,
        "alice",
        "scan",
        {
            "items": [
                mail("1", "Please send the budget by Friday.", occurred_at="2026-12-16T10:00Z"),
            ],
            "now": "2026-12-16T10:00:00Z",
        },
    )
    # In a single scoped scan item:
    # 1) Non-amendment candidate initializes by_action.
    # 2) "updated" amendment mutates the existing budget record.
    # 3) Follow-up non-amendment candidate matches the updated budget record in-place.
    res = radar.run(
        db,
        "alice",
        "scan",
        {
            "items": [
                mail(
                    "2",
                    "Please review the slides by Friday. "
                    "Correction: budget deadline is 2026-12-22 instead. "
                    "Please send the budget by 2026-12-22.",
                    occurred_at="2026-12-16T11:00Z",
                )
            ],
            "now": "2026-12-16T11:00:00Z",
        },
    )
    assert res["extracted"] == 3
    assert res["added"] == 1
    inbox = radar.run(db, "alice", "inbox", {"now": "2026-12-16T11:00:00Z"})["items"]
    assert len(inbox) == 2
    budget = next(card for card in inbox if "budget" in card["title"].lower())
    assert budget["due_date"] == "2026-12-22"
    assert budget["amendment"] == "updated"


def test_scan_scoped_reindexes_by_action_when_updated_amendment_changes_key(db, monkeypatch):
    radar.run(
        db,
        "alice",
        "scan",
        {
            "items": [
                mail("1", "Please send the budget by Friday.", occurred_at="2026-12-16T10:00Z"),
            ],
            "now": "2026-12-16T10:00:00Z",
        },
    )
    orig_without_date = radar._without_date

    def shifting_without_date(action):
        # Simulate an action whose normalized key changes after "updated" appends "by 2026-12-22".
        if "2026-12-22" in action:
            return "send the revised budget"
        return orig_without_date(action)

    monkeypatch.setattr(radar, "_without_date", shifting_without_date)

    res = radar.run(
        db,
        "alice",
        "scan",
        {
            "items": [
                mail(
                    "2",
                    "Please review the slides by Friday. "
                    "Correction: budget deadline is 2026-12-22 instead. "
                    "Please send the revised budget by Friday.",
                    occurred_at="2026-12-16T11:00Z",
                )
            ],
            "now": "2026-12-16T11:00:00Z",
        },
    )
    # The third sentence normalizes to "send the revised budget" and must match the
    # re-indexed budget record rather than inserting a duplicate.
    assert res["extracted"] == 3
    assert res["added"] == 1
    assert radar.run(db, "alice", "inbox", {"now": "2026-12-16T11:00:00Z"})["total"] == 2


def test_scan_scoped_empty_and_amendment_only_candidates_skip_index_build(db, monkeypatch):
    seed_sentences = " ".join(
        f"Please review deliverable {i} by Friday." for i in range(15)
    )
    radar.run(
        db,
        "alice",
        "scan",
        {"items": [mail("1", seed_sentences, occurred_at="2026-12-16T10:00Z")]},
    )

    calls = 0
    orig_without_date = radar._without_date

    def spy_without_date(action):
        nonlocal calls
        calls += 1
        return orig_without_date(action)

    monkeypatch.setattr(radar, "_without_date", spy_without_date)

    # Empty candidate list (no commitments/requests/amendments).
    res_empty = radar.run(
        db,
        "alice",
        "scan",
        {"items": [mail("2", "Thanks for the update, see you there.", occurred_at="2026-12-16T11:00Z")]},
    )
    assert res_empty["extracted"] == 0
    assert calls == 0

    # Amendment-only candidate list (completed) also skips by_action index construction.
    res_done = radar.run(
        db,
        "alice",
        "scan",
        {"items": [mail("3", "Done with deliverable 0.", occurred_at="2026-12-16T12:00Z")]},
    )
    assert res_done["extracted"] == 1
    assert calls == 0


def test_scan_scoped_without_date_calls_scale_linearly(db, monkeypatch):
    existing_count = 40
    seed_items = [
        mail(
            f"seed-{i}",
            f"Please review deliverable {i} by Friday.",
            occurred_at="2026-12-16T10:00Z",
        )
        for i in range(existing_count)
    ]
    radar.run(db, "alice", "scan", {"items": seed_items})

    calls = 0
    orig_without_date = radar._without_date

    def spy_without_date(action):
        nonlocal calls
        calls += 1
        return orig_without_date(action)

    monkeypatch.setattr(radar, "_without_date", spy_without_date)

    candidate_count = 20
    batch_text = " ".join(
        f"Please review new deliverable {j} by Monday." for j in range(candidate_count)
    )
    res = radar.run(
        db,
        "alice",
        "scan",
        {"items": [mail("batch-1", batch_text, occurred_at="2026-12-16T11:00Z")]},
    )
    assert res["added"] == candidate_count
    # Linear O(R + C): 40 existing records indexed once + 20 candidate keys = 60 calls
    # (quadratic scan would have made 40*20 + 20*21/2 = 1,010 calls).
    assert calls == existing_count + candidate_count

    calls = 0
    batch_text_2 = " ".join(
        f"Please review third deliverable {j} by Tuesday." for j in range(candidate_count)
    )
    res2 = radar.run(
        db,
        "alice",
        "scan",
        {"items": [mail("batch-2", batch_text_2, occurred_at="2026-12-16T12:00Z")]},
    )
    assert res2["added"] == candidate_count
    assert calls == (existing_count + candidate_count) + candidate_count


def _assert_stats_in_sync(conn):
    """Assert radar_stats_dirty is empty and radar_item_stats matches live tables."""
    assert conn.execute("SELECT COUNT(*) FROM radar_stats_dirty").fetchone()[0] == 0
    items = conn.execute(
        "SELECT id, kind, title, status, created_at, scope FROM radar_items"
    ).fetchall()
    stats = {
        row[0]: row[1:]
        for row in conn.execute(
            """SELECT item_id, status, scope, created_at,
                      source_count, category_count, evidence_count,
                      token_count, base_score, cluster_id, rank_base_score
               FROM radar_item_stats"""
        ).fetchall()
    }
    assert set(stats.keys()) == {row[0] for row in items}
    ev_stats = radar._evidence_stats_by_items(conn, [row[0] for row in items])
    for item_id, kind, title, status, created_at, scope in items:
        sources, categories, count = ev_stats[item_id]
        tok_count = len(radar._tokens(title))
        expected_base = radar._base_score(
            kind, title, sources, categories, count, token_count=tok_count
        )
        st, sc, ts, s_cnt, c_cnt, e_cnt, t_cnt, b_score, cid, r_score = stats[item_id]
        assert (st, sc, ts) == (status, scope, created_at), item_id
        assert (s_cnt, c_cnt, e_cnt, t_cnt, b_score) == (
            sources,
            categories,
            count,
            tok_count,
            expected_base,
        ), item_id
        if scope or status not in ("needs_review", "expired"):
            assert cid is None, item_id
            assert r_score == expected_base, item_id
        elif cid is None:
            assert r_score == expected_base, item_id
        else:
            assert r_score >= expected_base, item_id


def test_bounded_topk_parity_with_full_backlog_across_bands_clusters_and_filters(db):
    import random

    rng = random.Random(20270101)
    now = radar._now({"now": "2026-12-28T12:00:00Z"})
    radar.run(db, "alice", "inbox", {"now": now})

    categories = ("emails", "notes", "docs")
    shared_sources = [f"sh-{i}" for i in range(5)]
    item_rows = []
    ev_rows = []
    idx = 0

    def add_item(kind, title, created_at, status="needs_review", scope="", ev_specs=()):
        nonlocal idx
        iid = f"p-{idx:03d}"
        idx += 1
        item_rows.append(
            (iid, kind, title, f"dk-{iid}", status, "alice", created_at, scope, "{}")
        )
        for cat, sid, excerpt in ev_specs:
            ev_rows.append(
                (iid, cat, sid, f"Title {sid}", f"https://example.test/{sid}", excerpt)
            )
        return iid

    # Multi-member clusters spread across all 4 recency bands (<=1d, 1d-7d, 7d-30d, >30d)
    # plus explicitly materialized 'expired' rows with recent and old timestamps.
    band_offsets = [
        3600,
        3 * 86400,
        15 * 86400,
        35 * 86400,
    ]
    for c in range(16):
        kind = "commitment" if c % 2 == 0 else "follow_up"
        urgent = " urgent" if c % 4 == 0 else ""
        base = f"I will deliver quarterly audit package {c} to finance"
        variants = [f"{base}{urgent} today.", f"{base} today.", f"{base}."]
        for m, title in enumerate(variants):
            # Intentionally place cluster members in DIFFERENT recency bands to test
            # cross-band leader promotion and active/expired split.
            offset = band_offsets[(c + m) % len(band_offsets)] + m * 60
            status = "expired" if (c == 15 and m == 0) else "needs_review"
            specs = []
            for _ in range(rng.randint(1, 3)):
                cat = rng.choice(categories)
                sid = rng.choice(shared_sources) if rng.random() < 0.5 else f"u-{c}-{m}-{rng.randint(0, 3)}"
                specs.append((cat, sid, f"Ex {sid}"))
            add_item(kind, title, now - offset, status=status, scope="", ev_specs=list(dict.fromkeys(specs)))

    # Multi-hop chain A -- B -- C and V-shape X -- Y -- Z
    add_item("commitment", "I will send the quarterly budget report to finance today.", now - 120, ev_specs=[("emails", "ca1", "a")])
    add_item("commitment", "I will send the quarterly budget report to.", now - 60, ev_specs=[("emails", "cb1", "b"), ("notes", "cb2", "b"), ("docs", "cb3", "b")])
    add_item("commitment", "I will send the quarterly budget report.", now - 240, ev_specs=[("emails", "cc1", "c")])
    add_item("commitment", "I will review the vendor security contract with legal today.", now - 100, ev_specs=[("emails", "vx1", "x"), ("notes", "vx2", "x")])
    add_item("commitment", "I will review the vendor security contract with legal.", now - 200, ev_specs=[("emails", "vy1", "y")])
    add_item("commitment", "I will review the vendor security contract with legal tomorrow.", now - 300, ev_specs=[("emails", "vz1", "z")])

    # Scoped items and unscoped singletons across all recency bands (with ties)
    for s in range(24):
        kind = "commitment" if s % 2 == 0 else "follow_up"
        scope = f'["emails","alice","th-{s}",null]' if s < 12 else ""
        offset = band_offsets[s % len(band_offsets)]
        status = "expired" if s in (11, 23) else "needs_review"
        specs = [(rng.choice(categories), f"sg-{s}-{e}", f"Ex {s}-{e}") for e in range(rng.randint(1, 3))]
        add_item(
            kind,
            f"Please review onboarding checklist packet {200 + s} with ops.",
            now - offset,
            status=status,
            scope=scope,
            ev_specs=specs,
        )

    with sqlite3.connect(db) as conn:
        conn.executemany(
            "INSERT INTO radar_items (id,kind,title,dedup_key,status,created_by,created_at,scope,intent) VALUES (?,?,?,?,?,?,?,?,?)",
            item_rows,
        )
        conn.executemany(
            "INSERT INTO radar_evidence (item_id,category,source_id,source_title,url,excerpt) VALUES (?,?,?,?,?,?)",
            ev_rows,
        )
        radar._backfill_item_stats(conn)
        conn.commit()
        _assert_stats_in_sync(conn)

        # Verify exact parity on the CLEAN materialized bounded top-K path across
        # multiple reference_now values (including None and shifted clocks),
        # include_expired, consolidate, limits, and large exclude maps that force refills.
        full_active, _, _ = _baseline_ranked_pending(conn, now, 100, include_expired=False, consolidate=True)
        exclude_map = {item["id"]: item["revision"] for item in full_active[:6]}
        exclude_map[full_active[6]["id"]] = "stale-revision"

        for ref_now in (now, now + 5 * 86400, None):
            for include_expired in (False, True):
                for consolidate in (True, False):
                    for limit in (1, 3, 7, 25):
                        for exclude in (None, exclude_map if ref_now == now else None):
                            got = radar._ranked_pending(
                                conn,
                                ref_now,
                                limit,
                                include_expired=include_expired,
                                consolidate=consolidate,
                                exclude=exclude,
                            )
                            expected = _baseline_ranked_pending(
                                conn,
                                ref_now,
                                limit,
                                include_expired=include_expired,
                                consolidate=consolidate,
                                exclude=exclude,
                            )
                            assert got == expected, (
                                f"Bounded top-K mismatch for ref_now={ref_now}, "
                                f"include_expired={include_expired}, consolidate={consolidate}, "
                                f"limit={limit}, exclude={bool(exclude)}"
                            )


def test_steady_state_ranked_pending_skips_tokens_and_consolidate_rows(db, monkeypatch):
    now = radar._now({"now": "2026-12-28T12:00:00Z"})
    # Seed 50 scoped + 50 unscoped distinct pending items via normal scan writes.
    scoped = [
        mail(
            f"sc-{i}",
            f"Please review quarterly deliverable {i:03d} by Friday.",
            thread_id=f"th-{i}",
            occurred_at="2026-12-27T10:00:00Z",
        )
        for i in range(50)
    ]
    unscoped = [
        source(
            f"un-{i}",
            f"I will prepare workspace milestone{i:03d} brief{i:03d} memo{i:03d} tomorrow.",
        )
        for i in range(50)
    ]
    radar.run(db, "alice", "scan", {"items": scoped, "now": now - 3600})
    radar.run(db, "alice", "scan", {"items": unscoped, "now": now - 1800})

    token_calls = 0
    orig_tokens = radar._tokens

    def spy_tokens(title):
        nonlocal token_calls
        token_calls += 1
        return orig_tokens(title)

    consolidate_calls = 0
    orig_consolidate = radar._consolidate_rows

    def spy_consolidate(*args, **kwargs):
        nonlocal consolidate_calls
        consolidate_calls += 1
        return orig_consolidate(*args, **kwargs)

    monkeypatch.setattr(radar, "_tokens", spy_tokens)
    monkeypatch.setattr(radar, "_consolidate_rows", spy_consolidate)

    inbox_c = radar.run(db, "bob", "inbox", {"limit": 3, "now": now, "consolidate": True})
    inbox_u = radar.run(db, "bob", "inbox", {"limit": 3, "now": now, "consolidate": False})
    digest = radar.run(db, "bob", "digest", {"limit": 3, "now": now})

    assert len(inbox_c["items"]) == 3
    assert len(inbox_u["items"]) == 3
    assert len(digest["items"]) == 3
    assert inbox_c["total"] == 100
    assert digest["counts"]["review"] == 100
    # Steady-state reads must not tokenize or run _consolidate_rows across all N items.
    assert token_calls == 0
    assert consolidate_calls == 0


def test_ranked_pending_query_plan_uses_indexed_topk_without_materialize_stats(db, monkeypatch):
    now = radar._now({"now": "2026-12-28T12:00:00Z"})
    radar.run(
        db,
        "alice",
        "scan",
        {
            "items": [
                source(f"s-{i}", f"I will deliver project{i:03d} report{i:03d} memo{i:03d} today.")
                for i in range(10)
            ],
            "now": now,
        },
    )

    for consolidate, expected_index in (
        (True, "radar_item_stats_rank"),
        (False, "radar_item_stats_base"),
    ):
        for include_expired in (False, True):
            _res, _stmts, reads = _trace_sql(
                monkeypatch,
                lambda c=consolidate, ie=include_expired: radar.run(
                    db,
                    "bob",
                    "inbox",
                    {"limit": 3, "now": now, "consolidate": c, "include_expired": ie},
                ),
            )
            with_queries = [q for q in reads if q.lstrip().upper().startswith("WITH ")]
            assert len(with_queries) == 1
            with sqlite3.connect(db) as conn:
                plan = [
                    row[3]
                    for row in conn.execute("EXPLAIN QUERY PLAN " + with_queries[0]).fetchall()
                ]
            assert any(expected_index in line for line in plan), plan
            for line in plan:
                assert "MATERIALIZE stats" not in line, plan
                assert "TEMP B-TREE" not in line, plan
                assert not line.startswith("SCAN radar_items"), plan
                assert not line.startswith("SCAN radar_evidence"), plan


def test_write_paths_keep_materialized_stats_and_clusters_in_sync(db):
    now = radar._now({"now": "2026-12-28T12:00:00Z"})

    # 1. Unscoped scan + dedup corroboration + expiry sweep
    radar.run(
        db,
        "alice",
        "scan",
        {
            "items": [
                source("old-1", "I will send the legacy archive summary."),
            ],
            "now": now - (radar.STALE_PENDING_SECONDS + 3600),
        },
    )
    radar.run(
        db,
        "alice",
        "scan",
        {
            "items": [
                source("u-1", "I will send the annual audit packet today."),
                {
                    "category": "notes",
                    "id": "u-2",
                    "title": "Notes",
                    "text": "I will send the annual audit packet today.",
                },
            ],
            "now": now - 600,
        },
    )
    with sqlite3.connect(db) as conn:
        _assert_stats_in_sync(conn)
        expired_cnt = conn.execute(
            "SELECT COUNT(*) FROM radar_item_stats WHERE status='expired'"
        ).fetchone()[0]
        assert expired_cnt == 1

    # 2. Scoped scan: create, update amendment (changes title/base_score), replacement withdrawal
    radar.run(
        db,
        "alice",
        "scan",
        {
            "items": [
                {
                    **mail("sc-1", "Please send the budget by Friday.", thread_id="th-sync", occurred_at="2026-12-28T10:00:00Z"),
                    "source_revision": 1,
                }
            ],
            "now": now - 300,
        },
    )
    radar.run(
        db,
        "alice",
        "scan",
        {
            "items": [
                mail("sc-2", "Correction: budget deadline is 2026-12-31 instead.", thread_id="th-sync", occurred_at="2026-12-28T10:30:00Z")
            ],
            "now": now - 200,
        },
    )
    with sqlite3.connect(db) as conn:
        _assert_stats_in_sync(conn)

    # 3. Forget one source (reverts amendment snapshot & reduces source_count)
    radar.run(db, "alice", "forget", {"category": "emails", "id": "sc-2"})
    with sqlite3.connect(db) as conn:
        _assert_stats_in_sync(conn)

    # 4. Multi-member cluster bridge removal via review(resolve_duplicates=False):
    # A -- B -- C where reviewing B splits {A, C} into two singletons.
    with sqlite3.connect(db) as conn:
        rows = [
            ("br-a", "commitment", "I will send the quarterly budget report to finance today.", "dk-br-a", "needs_review", "a", now - 20, "", "{}"),
            ("br-b", "commitment", "I will send the quarterly budget report to.", "dk-br-b", "needs_review", "a", now - 10, "", "{}"),
            ("br-c", "commitment", "I will send the quarterly budget report.", "dk-br-c", "needs_review", "a", now - 30, "", "{}"),
        ]
        conn.executemany(
            "INSERT INTO radar_items (id,kind,title,dedup_key,status,created_by,created_at,scope,intent) VALUES (?,?,?,?,?,?,?,?,?)",
            rows,
        )
        conn.executemany(
            "INSERT INTO radar_evidence (item_id,category,source_id,source_title,url,excerpt) VALUES (?,?,?,?,?,?)",
            [
                ("br-a", "emails", "ba1", "T", "https://example.test/ba1", "a"),
                ("br-b", "notes", "bb1", "T", "https://example.test/bb1", "b"),
                ("br-c", "docs", "bc1", "T", "https://example.test/bc1", "c"),
            ],
        )
        radar._sync_dirty_stats(conn)
        conn.commit()
        clusters = dict(
            conn.execute(
                "SELECT item_id, cluster_id FROM radar_item_stats WHERE item_id IN ('br-a','br-b','br-c')"
            ).fetchall()
        )
        assert clusters == {"br-a": "br-a", "br-b": "br-a", "br-c": "br-a"}

    radar.run(
        db,
        "bob",
        "review",
        {"id": "br-b", "decision": "dismiss", "resolve_duplicates": False, "now": now},
    )
    with sqlite3.connect(db) as conn:
        _assert_stats_in_sync(conn)
        clusters_after = dict(
            conn.execute(
                "SELECT item_id, cluster_id FROM radar_item_stats WHERE item_id IN ('br-a','br-b','br-c')"
            ).fetchall()
        )
        assert clusters_after == {"br-a": None, "br-b": None, "br-c": None}

    # 5. Forget remaining source of br-a deletes item & keeps stats clean
    radar.run(db, "bob", "forget", {"category": "emails", "id": "ba1"})
    with sqlite3.connect(db) as conn:
        _assert_stats_in_sync(conn)
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM radar_item_stats WHERE item_id='br-a'"
            ).fetchone()[0]
            == 0
        )

