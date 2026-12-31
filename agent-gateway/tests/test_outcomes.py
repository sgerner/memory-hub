import json
import sqlite3
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).parents[1]))
import outcomes

NOW = 1800000000


@pytest.fixture
def call(tmp_path):
    def invoke(action, t=0, actor="test", **args):
        return outcomes.run(
            tmp_path / "outcomes.sqlite", actor, action, args, now=NOW + t
        )

    return invoke


def change(key="case1", **fields):
    return dict(
        {
            "key": key,
            "title": "Check upload",
            "reason": "No matching document yet.",
            "next_step": "Compare the original.",
            "prepared": "Private note",
            "evidence": ["emails:23"],
            "priority": 3,
        },
        **fields,
    )


def snapshot(call, *items, **args):
    return call("publish", feed="accounting", state="ok", items=list(items), **args)


def ref(item):
    return {"id": item["id"], "revision": item["revision"]}


def test_owner_review_and_provider_freshness(call):
    args = dict(
        title="Verify receipts",
        kind="routine",
        query="route",
        request_id="req",
        project="Travel",
    )
    proposal = call("propose", **args)
    assert proposal["project"] == "Travel"
    assert call("propose", **args) == proposal
    with pytest.raises(ValueError):
        call("propose", **dict(args, query="elsewhere"))
    sample = change(watch_id=proposal["id"], watch_version=1)
    assert snapshot(call, sample)["observed"] == 0
    active = call("decide", id=proposal["id"], state="active", version=1)
    assert active["version"] == 2
    with pytest.raises(ValueError):
        call("decide", id=proposal["id"], state="paused", version=1)
    sample["watch_version"] = 2
    snapshot(call, sample, metrics={"matched": 3})
    assert call("brief")["total"] == 1
    assert call("brief", t=7201)["total"] == 0
    assert call("summary", t=7201)["coverage"][0]["state"] == "stale"
    assert call("list", t=7201)["total"] == 0
    call("publish", feed="accounting", state="offline", t=2, reason="Cannot check now")
    assert call("list")["total"] == 0
    assert call("list", all=True)["items"][0]["coverage"] == "offline"
    assert call("brief", t=3)["total"] == 0
    summary = call("summary")
    assert summary["coverage"][0]["verified"] == NOW
    assert "document" not in json.dumps(summary)
    call("decide", id=proposal["id"], state="paused", version=2)
    assert snapshot(call, sample)["observed"] == 0
    assert not call("list", all=True)["items"]


def test_suppress_before_cap_and_acknowledge_only_real_delivery(call):
    snapshot(call, *(change(str(n), priority=n) for n in range(1, 5)))
    first = call("reserve", token="first")
    assert [row["priority"] for row in first["items"]] == [4, 3, 2]
    assert "Private note" not in str(first)
    assert not call("reserve", token="first")["reserved"]
    assert call("brief")["items"][0]["priority"] == 1
    assert call("receipt", token="first", event="failed")["recorded"] == 3
    assert call("brief")["total"] == 4
    call("reserve", token="retry")
    assert call("receipt", token="retry", event="delivered")["recorded"] == 3
    assert call("receipt", token="retry", event="delivered")["recorded"] == 0
    assert call("brief")["total"] == 1
    assert call("list")["total"] == 4
    one = ref(first["items"][0])
    call("mark", event="snooze", hours=1, **one)
    assert call("list", t=3599)["total"] == 3
    assert call("brief", t=3600)["total"] == 2
    assert call("summary")["events"]["delivered"] == 3


def test_dismissals_survive_repeats_but_not_changes(call):
    snapshot(call, change(revision="a"))
    one = call("list")["items"][0]
    call("mark", event="dismiss", actor="owner", **ref(one))
    snapshot(call, change(revision="a", evidence=["emails:23", "emails:24"]))
    assert not call("brief", actor="other")["items"]
    assert call("get", id=one["id"])["disposition"] == "dismiss"
    snapshot(call, change(revision="b", due_date="2027-02-02"))
    new = call("list")["items"][0]
    assert new["id"] == one["id"] and new["revision"] != one["revision"]
    with pytest.raises(ValueError):
        call("mark", event="done", **ref(one))
    assert call("history", id=one["id"])["items"][0]["event"] == "dismiss"
    snapshot(call, change(state="verified"))
    assert not call("brief")["items"]
    assert call("list", all=True)["total"] == 1
    snapshot(call)
    assert not call("list", all=True)["total"]


def test_snapshot_rollback_and_no_accidental_withdrawal(call):
    snapshot(call, change())
    for row in [
        change("bad", evidence=["javascript:alert(1)"]),
        change("bad", expires=-1),
        change("bad", title="x" * 301),
        change("bad", due_date="not-a-date"),
    ]:
        with pytest.raises(ValueError):
            snapshot(call, change("new"), row)
    with pytest.raises(ValueError):
        snapshot(call, change(), change())
    call("publish", state="partial", feed="accounting", items=[])
    assert call("list", all=True)["total"] == 1
    assert call("list")["total"] == 0
    assert call("brief")["total"] == 0
    with pytest.raises(ValueError):
        call("mark", event="delivered", **ref(call("list", all=True)["items"][0]))
    with pytest.raises(ValueError):
        call("propose", kind="deadline", title="Check", request_id="bad")


def test_signal_windows_and_delivery_race(call):
    snapshot(call, change("u", project="hub", expires=NOW + 3600))
    assert not call("brief", project="other")["items"]
    assert call("brief", project="HUB")["items"]
    call("reserve", token="old")
    assert call("brief", t=1801)["items"]
    snapshot(
        call, change("u", project="hub", expires=NOW + 3600, title="New information")
    )
    assert call("receipt", token="old", event="delivered")["recorded"] == 0
    assert call("brief")["items"]
    assert not call("list", t=3600)["items"]


def test_backup_restores_owner_attention(tmp_path, call):
    import runpy

    backup = runpy.run_path(
        str(Path(__file__).parents[2] / "scripts/backup-personal-state.py")
    )
    snapshot(call, change())
    call("mark", event="done", **ref(call("list")["items"][0]))
    for name in ["files", "backup"]:
        (tmp_path / name).mkdir()
    with sqlite3.connect(tmp_path / "activity.sqlite") as db:
        db.execute("create table empty(n)")
    dest = tmp_path / "backup"
    backup["snapshot"](tmp_path, dest, None)
    assert "outcomes.sqlite" in backup["verify"](dest)
    restored = outcomes.run(
        dest / "outcomes.sqlite", "helper", "list", {"all": True}, now=NOW
    )
    assert restored["items"][0]["disposition"] == "done"


def test_schema_upgrades_from_v1_to_v2_with_indexes(tmp_path):
    db_path = tmp_path / "legacy_v1.sqlite"
    with sqlite3.connect(db_path) as db:
        db.executescript(
            """
            CREATE TABLE watches (
             id TEXT PRIMARY KEY, spec TEXT NOT NULL, state TEXT NOT NULL, version INTEGER NOT NULL,
             actor TEXT NOT NULL, created INTEGER NOT NULL, updated INTEGER NOT NULL);
            CREATE TABLE findings (
             id TEXT PRIMARY KEY, feed TEXT NOT NULL, revision TEXT NOT NULL, body TEXT NOT NULL,
             watch_id TEXT, state TEXT NOT NULL, priority INTEGER NOT NULL, first_seen INTEGER NOT NULL,
             changed INTEGER NOT NULL, expires INTEGER, disposition TEXT, quiet_until INTEGER NOT NULL DEFAULT 0);
            CREATE INDEX finding_feed ON findings(feed, state);
            CREATE INDEX finding_watch ON findings(watch_id);
            CREATE TABLE signals (
             id TEXT NOT NULL, revision TEXT NOT NULL, event TEXT NOT NULL, actor TEXT NOT NULL,
             at INTEGER NOT NULL, PRIMARY KEY(id, revision, event, actor, at));
            CREATE INDEX signal_time ON signals(at);
            CREATE TABLE coverage (
             feed TEXT PRIMARY KEY, state TEXT NOT NULL, checked INTEGER NOT NULL, verified INTEGER,
             metrics TEXT NOT NULL, reason TEXT NOT NULL);
            CREATE TABLE reservations (
             token TEXT PRIMARY KEY, items TEXT NOT NULL, created INTEGER NOT NULL, outcome TEXT);
            PRAGMA user_version = 1;
            """
        )
        db.execute(
            "INSERT INTO coverage VALUES ('accounting','ok',?,?,'{}','')",
            (NOW, NOW),
        )
        db.execute(
            """INSERT INTO findings
               (id,feed,revision,body,watch_id,state,priority,first_seen,changed,expires)
               VALUES ('f1','accounting','r1',?,NULL,'ready',3,?,?,NULL)""",
            (
                json.dumps(
                    {
                        "title": "Legacy item",
                        "reason": "Pre-upgrade row",
                        "next_step": "Review",
                        "evidence": ["emails:1"],
                        "due_date": None,
                        "prepared": "",
                        "work_id": "w1",
                        "project": "Alpha",
                    }
                ),
                NOW,
                NOW,
            ),
        )
        db.execute(
            "INSERT INTO reservations VALUES ('tok1',?,?,'delivered')",
            (json.dumps([{"id": "f1", "revision": "r1"}]), NOW - 10),
        )

    listed = outcomes.run(db_path, "test", "list", {"work_id": "w1"}, now=NOW)
    assert listed["total"] == 1
    assert listed["items"][0]["id"] == "f1"

    with sqlite3.connect(db_path) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == outcomes._SCHEMA_VERSION
        tables = {
            row[0]
            for row in db.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        assert tables == {"watches", "findings", "signals", "coverage", "reservations"}
        indexes = {
            row[0]
            for row in db.execute(
                "SELECT name FROM sqlite_master WHERE type='index' AND sql IS NOT NULL"
            )
        }
        expected_indexes = {
            "finding_feed",
            "finding_watch",
            "finding_work_id",
            "finding_project",
            "finding_state_changed",
            "finding_ready_active",
            "signal_time",
            "signal_feedback",
            "reservation_created",
            "reservation_active",
        }
        assert expected_indexes.issubset(indexes)


def test_schema_upgrades_from_v2_to_v3_adds_ready_active_index(tmp_path):
    db_path = tmp_path / "legacy_v2.sqlite"
    with sqlite3.connect(db_path) as db:
        db.executescript(
            """
            CREATE TABLE watches (
             id TEXT PRIMARY KEY, spec TEXT NOT NULL, state TEXT NOT NULL, version INTEGER NOT NULL,
             actor TEXT NOT NULL, created INTEGER NOT NULL, updated INTEGER NOT NULL);
            CREATE TABLE findings (
             id TEXT PRIMARY KEY, feed TEXT NOT NULL, revision TEXT NOT NULL, body TEXT NOT NULL,
             watch_id TEXT, state TEXT NOT NULL, priority INTEGER NOT NULL, first_seen INTEGER NOT NULL,
             changed INTEGER NOT NULL, expires INTEGER, disposition TEXT, quiet_until INTEGER NOT NULL DEFAULT 0);
            CREATE INDEX finding_feed ON findings(feed, state);
            CREATE INDEX finding_watch ON findings(watch_id);
            CREATE TABLE signals (
             id TEXT NOT NULL, revision TEXT NOT NULL, event TEXT NOT NULL, actor TEXT NOT NULL,
             at INTEGER NOT NULL, PRIMARY KEY(id, revision, event, actor, at));
            CREATE INDEX signal_time ON signals(at);
            CREATE TABLE coverage (
             feed TEXT PRIMARY KEY, state TEXT NOT NULL, checked INTEGER NOT NULL, verified INTEGER,
             metrics TEXT NOT NULL, reason TEXT NOT NULL);
            CREATE TABLE reservations (
             token TEXT PRIMARY KEY, items TEXT NOT NULL, created INTEGER NOT NULL, outcome TEXT);
            CREATE INDEX finding_work_id ON findings(json_extract(body, '$.work_id'));
            CREATE INDEX finding_project ON findings(lower(json_extract(body, '$.project')));
            CREATE INDEX finding_state_changed ON findings(state, changed) WHERE state = 'withdrawn';
            CREATE INDEX signal_feedback ON signals(event, at, id) WHERE event IN ('helpful', 'irrelevant');
            CREATE INDEX reservation_created ON reservations(created);
            CREATE INDEX reservation_active ON reservations(created) WHERE outcome IS NULL;
            PRAGMA user_version = 2;
            """
        )
        db.execute(
            "INSERT INTO coverage VALUES ('accounting','ok',?,?,'{}','')",
            (NOW, NOW),
        )
        body = json.dumps(
            {
                "title": "Existing v2 item",
                "reason": "Pre-v3 row",
                "next_step": "Review",
                "evidence": ["emails:1"],
                "due_date": None,
                "prepared": "",
            }
        )
        db.executemany(
            """INSERT INTO findings
               (id,feed,revision,body,watch_id,state,priority,first_seen,changed,expires,disposition,quiet_until)
               VALUES (?,?,?,?,NULL,?,?,?,?,NULL,?,?)""",
            [
                ("f_ready", "accounting", "r1", body, "ready", 3, NOW, NOW, None, 0),
                ("f_snoozed", "accounting", "r2", body, "ready", 3, NOW, NOW, None, NOW + 3600),
                ("f_done", "accounting", "r3", body, "ready", 3, NOW, NOW, "done", 0),
                ("f_withdrawn", "accounting", "r4", body, "withdrawn", 3, NOW, NOW, None, 0),
            ],
        )

    listed = outcomes.run(db_path, "test", "list", {}, now=NOW)
    assert listed["total"] == 1
    assert [item["id"] for item in listed["items"]] == ["f_ready"]

    all_listed = outcomes.run(db_path, "test", "list", {"all": True}, now=NOW)
    assert all_listed["total"] == 3
    assert {item["id"] for item in all_listed["items"]} == {
        "f_ready",
        "f_snoozed",
        "f_done",
    }

    with sqlite3.connect(db_path) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == outcomes._SCHEMA_VERSION
        indexes = {
            row[0]
            for row in db.execute(
                "SELECT name FROM sqlite_master WHERE type='index' AND sql IS NOT NULL"
            )
        }
        assert "finding_ready_active" in indexes
        assert db.execute("SELECT count(*) FROM findings").fetchone()[0] == 4


def test_explain_query_plan_uses_materialized_cte_and_indexes(tmp_path):
    db_path = tmp_path / "plans.sqlite"
    outcomes.run(db_path, "test", "summary", {}, now=NOW)

    def explain_list(args, *, brief=False, compact=False):
        with sqlite3.connect(db_path) as db:
            db.row_factory = sqlite3.Row
            traced = []
            db.set_trace_callback(traced.append)
            outcomes._list(db, args, NOW, brief=brief, compact=compact)
            db.set_trace_callback(None)
            sql = [q for q in traced if q.lstrip().startswith("WITH")][0]
            return [
                row["detail"]
                for row in db.execute("EXPLAIN QUERY PLAN " + sql).fetchall()
            ]

    brief_plan = explain_list({}, brief=True)
    brief_text = "\n".join(brief_plan)
    assert "USING INDEX finding_ready_active" in brief_text
    assert "SCAN f" not in brief_text
    assert "MATERIALIZE active_reserved" in brief_text
    assert "USING INDEX reservation_active" in brief_text
    assert "USING AUTOMATIC COVERING INDEX" in brief_text
    assert "USING COVERING INDEX signal_feedback" in brief_text
    assert "SCAN ar" not in brief_text
    # Ensure json_each virtual table is only scanned inside the materialized CTE, not correlated per finding.
    assert "SEARCH r USING INDEX reservation_active" in brief_text

    list_plan = "\n".join(explain_list({}, brief=False))
    assert "USING INDEX finding_ready_active" in list_plan
    assert "SCAN f" not in list_plan
    assert "USING COVERING INDEX signal_feedback" in list_plan
    assert "active_reserved" not in list_plan

    project_plan = "\n".join(explain_list({"project": "Hub", "limit": 1}, brief=True))
    assert "USING INDEX finding_project" in project_plan
    assert "MATERIALIZE active_reserved" in project_plan
    assert "USING COVERING INDEX signal_feedback" in project_plan

    work_plan = "\n".join(explain_list({"work_id": "work-1", "limit": 3}, compact=True))
    assert "USING INDEX finding_work_id" in work_plan
    assert "USING COVERING INDEX signal_feedback" in work_plan
    assert "active_reserved" not in work_plan

    with sqlite3.connect(db_path) as db:
        db.row_factory = sqlite3.Row
        res_del_plan = "\n".join(
            row["detail"]
            for row in db.execute(
                "EXPLAIN QUERY PLAN DELETE FROM reservations WHERE created<?",
                (NOW - 7 * 86400,),
            )
        )
        assert "USING INDEX reservation_created" in res_del_plan

        find_del_plan = "\n".join(
            row["detail"]
            for row in db.execute(
                "EXPLAIN QUERY PLAN DELETE FROM findings WHERE state='withdrawn' AND changed<?",
                (NOW - 90 * 86400,),
            )
        )
        assert "USING INDEX finding_state_changed" in find_del_plan


def _baseline_list(db, args, now, *, brief=False, compact=False):
    limit = outcomes._count(args.get("limit", 3 if brief else 30), 3 if brief else 100)
    where = ["f.state!='withdrawn'", "(f.expires IS NULL OR f.expires>?)"]
    bind = [now]
    if brief or args.get("all") is not True:
        where.extend(
            [
                "f.state='ready'",
                "f.disposition IS NULL",
                "f.quiet_until<=?",
                "c.state='ok'",
                "c.checked>?",
            ]
        )
        bind.extend([now, now - 7200])
    if brief:
        where.extend(
            [
                """NOT EXISTS (SELECT 1 FROM signals s WHERE s.id=f.id AND s.revision=f.revision
                           AND s.event='delivered' AND (f.quiet_until=0 OR s.at>=f.quiet_until))""",
                """NOT EXISTS (SELECT 1 FROM signals s WHERE s.id=f.id AND s.revision=f.revision
                           AND s.event='suppressed' AND s.at>? AND (f.quiet_until=0 OR s.at>=f.quiet_until))""",
                """NOT EXISTS (SELECT 1 FROM reservations r, json_each(r.items) i
                           WHERE r.outcome IS NULL AND r.created>? AND json_extract(i.value,'$.id')=f.id
                           AND json_extract(i.value,'$.revision')=f.revision)""",
            ]
        )
        bind.extend([now - 86400, now - 1800])
    if args.get("feed"):
        where.append("f.feed=?")
        bind.append(outcomes._choice(args["feed"], outcomes.FEEDS))
    if args.get("work_id"):
        where.append("json_extract(f.body,'$.work_id')=?")
        bind.append(outcomes._id(args["work_id"]))
    if args.get("project"):
        where.append("lower(json_extract(f.body,'$.project'))=lower(?)")
        bind.append(outcomes._text(args["project"], 150, True))
    rows = db.execute(
        f"""
        WITH feedback AS (
          SELECT feed, max(-1,min(1,sum(CASE event WHEN 'helpful' THEN 1 ELSE -1 END))) AS adjustment
          FROM signals s JOIN findings ON s.id=findings.id
          WHERE event IN ('helpful','irrelevant') AND s.at>=? GROUP BY feed)
        SELECT f.*, CASE WHEN c.state='ok' AND c.checked<=? THEN 'stale' ELSE c.state END AS coverage,
        count(*) OVER () AS n FROM findings f
        JOIN coverage c ON c.feed=f.feed LEFT JOIN feedback t ON t.feed=f.feed
        WHERE {" AND ".join(where)}
        ORDER BY (f.priority=5) DESC, f.priority+coalesce(t.adjustment,0) DESC, f.changed DESC, f.id LIMIT ?
    """,
        (now - 30 * 86400, now - 7200, *bind, limit),
    ).fetchall()
    return {
        "items": [outcomes._public(row, compact or brief) for row in rows],
        "total": rows[0]["n"] if rows else 0,
    }


def test_list_matches_baseline_correlated_query(tmp_path, call):
    call(
        "publish",
        feed="accounting",
        state="ok",
        items=[
            change("a1", priority=5, project="Alpha", work_id="w1"),
            change("a2", priority=4, project="alpha", work_id="w1"),
            change("a3", priority=3, project="Beta", work_id="w2"),
            change("a4", priority=2, project="Alpha", state="waiting"),
            change("a5", priority=3, project="Alpha", expires=NOW - 10),
        ],
    )
    call(
        "publish",
        feed="work",
        state="ok",
        items=[
            change("w1", priority=4, project="Alpha", work_id="w1"),
            change("w2", priority=3, project="Beta", work_id="w2"),
            change("w3", priority=2, project="Alpha"),
        ],
    )
    # Active reservation on top 2 items
    call("reserve", token="active-res", limit=2)
    # Expired reservation (created > 1800s ago at t=2000)
    call("reserve", token="old-res", limit=1, t=-2000)
    # Completed reservation (failed -> should still be eligible)
    res_fail = call("reserve", token="failed-res", limit=1)
    if res_fail["reserved"]:
        call("receipt", token="failed-res", event="failed")
    # Feedback signal to exercise feedback CTE adjustment
    listed_work = call("list", feed="work")["items"]
    call("mark", event="helpful", **ref(listed_work[0]))

    db_path = tmp_path / "outcomes.sqlite"
    with sqlite3.connect(db_path) as db:
        db.row_factory = sqlite3.Row
        cases = [
            ({}, True, False),
            ({"project": "ALPHA", "limit": 3}, True, False),
            ({"feed": "work", "limit": 3}, True, False),
            ({"work_id": "w1", "limit": 3}, False, True),
            ({"all": True, "limit": 30}, False, False),
        ]
        for query_args, is_brief, is_compact in cases:
            got = outcomes._list(db, query_args, NOW, brief=is_brief, compact=is_compact)
            want = _baseline_list(db, query_args, NOW, brief=is_brief, compact=is_compact)
            assert got == want


def test_publish_batches_watch_lookups(tmp_path):
    db_path = tmp_path / "watches.sqlite"
    w1 = outcomes.run(
        db_path,
        "owner",
        "propose",
        {"kind": "routine", "title": "W1", "query": "q1", "request_id": "r1"},
        now=NOW,
    )
    w2 = outcomes.run(
        db_path,
        "owner",
        "propose",
        {"kind": "routine", "title": "W2", "query": "q2", "request_id": "r2"},
        now=NOW,
    )
    w3 = outcomes.run(
        db_path,
        "owner",
        "propose",
        {"kind": "routine", "title": "W3", "query": "q3", "request_id": "r3"},
        now=NOW,
    )
    w1 = outcomes.run(
        db_path,
        "owner",
        "decide",
        {"id": w1["id"], "version": 1, "state": "active"},
        now=NOW,
    )
    w2 = outcomes.run(
        db_path,
        "owner",
        "decide",
        {"id": w2["id"], "version": 1, "state": "active"},
        now=NOW,
    )
    w3 = outcomes.run(
        db_path,
        "owner",
        "decide",
        {"id": w3["id"], "version": 1, "state": "paused"},
        now=NOW,
    )

    items = [
        change("ok1", watch_id=w1["id"], watch_version=w1["version"]),
        change("ok2", watch_id=w1["id"], watch_version=w1["version"]),
        change("ok3", watch_id=w2["id"], watch_version=w2["version"]),
        change("stale-ver", watch_id=w1["id"], watch_version=1),
        change("paused", watch_id=w3["id"], watch_version=w3["version"]),
        change("missing", watch_id="nonexistent-watch", watch_version=1),
        change("no-watch"),
    ]
    with sqlite3.connect(db_path) as db:
        db.row_factory = sqlite3.Row
        watch_queries = []

        def trace(sql):
            if "FROM watches" in sql:
                watch_queries.append(sql)

        db.set_trace_callback(trace)
        db.execute("BEGIN IMMEDIATE")
        result = outcomes._publish(
            db, "op", {"feed": "radar", "state": "ok", "items": items}, NOW
        )
        db.commit()
        db.set_trace_callback(None)

    assert result["observed"] == 4
    assert len(watch_queries) == 1
    assert "WHERE id IN (" in watch_queries[0]

def test_reopen_clears_dispositions_and_snooze_and_preserves_history(call):
    snapshot(call, change("case-reopen", revision="rev1"))
    item = call("list")["items"][0]

    for idx, disposition in enumerate(("done", "dismiss", "irrelevant"), start=1):
        call("mark", event=disposition, t=idx * 10, actor="owner", **ref(item))
        assert call("list", t=idx * 10)["total"] == 0
        assert call("get", id=item["id"], t=idx * 10)["disposition"] == disposition

        call("mark", event="reopen", t=idx * 10 + 1, actor="owner", **ref(item))
        reopened = call("get", id=item["id"], t=idx * 10 + 1)
        assert reopened["disposition"] is None
        assert reopened["quiet_until"] == 0
        assert call("list", t=idx * 10 + 1)["total"] == 1

    # Snooze then reopen early
    call("mark", event="snooze", hours=168, t=50, actor="owner", **ref(item))
    assert call("list", t=50)["total"] == 0
    assert call("get", id=item["id"], t=50)["quiet_until"] == NOW + 50 + 168 * 3600

    call("mark", event="reopen", t=51, actor="owner", **ref(item))
    reopened = call("get", id=item["id"], t=51)
    assert reopened["disposition"] is None
    assert reopened["quiet_until"] == 0
    assert call("list", t=51)["total"] == 1

    # History preserves all prior signals alongside reopen events
    events = [row["event"] for row in call("history", id=item["id"], t=52)["items"]]
    assert events == [
        "reopen",
        "snooze",
        "reopen",
        "irrelevant",
        "reopen",
        "dismiss",
        "reopen",
        "done",
    ]


def test_reopen_rejects_stale_revision_and_withdrawn_findings(call):
    snapshot(call, change("case-stale", revision="v1"))
    v1 = call("list")["items"][0]
    call("mark", event="dismiss", **ref(v1))

    # New revision arrives; reopening with stale revision must fail
    snapshot(call, change("case-stale", revision="v2", title="Updated title"))
    v2 = call("list")["items"][0]
    assert v2["revision"] != v1["revision"]
    with pytest.raises(ValueError):
        call("mark", event="reopen", **ref(v1))

    # Withdraw finding via empty ok snapshot; reopening withdrawn finding must fail
    call("mark", event="done", **ref(v2))
    snapshot(call)
    with pytest.raises(ValueError):
        call("mark", event="reopen", **ref(v2))


def test_reopen_preserves_briefing_dedup_and_ranking_weights(call):
    # Deliver finding, then dismiss and reopen: returns to Open updates without re-delivering in brief
    snapshot(call, change("case-brief", priority=3))
    reserved = call("reserve", token="brief-1")
    assert reserved["reserved"] is True
    assert call("receipt", token="brief-1", event="delivered")["recorded"] == 1
    assert call("brief")["total"] == 0

    item = call("list")["items"][0]
    call("mark", event="dismiss", t=10, **ref(item))
    assert call("list", t=10)["total"] == 0
    call("mark", event="reopen", t=11, **ref(item))
    assert call("list", t=11)["total"] == 1
    assert call("brief", t=11)["total"] == 0

    # Reopen must not skew 30-day ranking adjustment (only helpful/irrelevant adjust priority)
    call(
        "publish",
        feed="routines",
        state="ok",
        items=[change("r1", priority=3)],
        t=20,
    )
    call(
        "publish",
        feed="work",
        state="ok",
        items=[change("w1", priority=3)],
        t=20,
    )
    r_item = call("list", feed="routines", t=20)["items"][0]
    call("mark", event="irrelevant", t=21, **ref(r_item))
    call("mark", event="reopen", t=22, **ref(r_item))
    call("mark", event="reopen", t=23, **ref(r_item))
    ordered = call("list", t=24)["items"]
    feeds = [row["feed"] for row in ordered]
    # routines has -1 adjustment from irrelevant (unaffected by reopen), so work ranks ahead of routines
    assert feeds.index("work") < feeds.index("routines")


def test_watches_serialize_proposing_actor_across_states(call):
    proposed = call(
        "propose",
        actor="claude-helper",
        kind="renewal",
        title="Q4 vendor renewal",
        due_date="2026-12-30",
        request_id="req-proposed",
    )
    active_prop = call(
        "propose",
        actor="routine-detector",
        kind="routine",
        title="Weekly receipt handoff",
        query="opaque-route-key",
        request_id="req-active",
    )
    paused_prop = call(
        "propose",
        actor="dashboard",
        kind="decision",
        title="API rate limit policy",
        query="rate limit",
        request_id="req-paused",
    )

    assert proposed["actor"] == "claude-helper"
    active = call("decide", actor="owner", id=active_prop["id"], state="active", version=1)
    assert active["actor"] == "routine-detector"
    call("decide", actor="owner", id=paused_prop["id"], state="active", version=1)
    paused = call("decide", actor="owner", id=paused_prop["id"], state="paused", version=2)
    assert paused["actor"] == "dashboard"

    by_id = {w["id"]: w for w in call("watches", actor="dashboard")["items"]}
    assert by_id[proposed["id"]]["state"] == "proposed"
    assert by_id[proposed["id"]]["actor"] == "claude-helper"
    assert by_id[active["id"]]["state"] == "active"
    assert by_id[active["id"]]["actor"] == "routine-detector"
    assert by_id[paused["id"]]["state"] == "paused"
    assert by_id[paused["id"]]["actor"] == "dashboard"


def test_list_and_get_enrich_watch_title_and_ignore_dismissed_or_missing_watches(
    tmp_path, call
):
    active_prop = call(
        "propose",
        actor="routine-detector",
        kind="routine",
        title="Weekly invoice handoff",
        query="OPAQUE_ROUTINE_QUERY_SECRET",
        request_id="req-routine",
    )
    active = call(
        "decide", actor="owner", id=active_prop["id"], state="active", version=1
    )
    dismissed_prop = call(
        "propose",
        actor="claude-helper",
        kind="decision",
        title="Soon dismissed watch",
        query="dismissed phrase",
        request_id="req-dismissed",
    )
    dismissed_active = call(
        "decide", actor="owner", id=dismissed_prop["id"], state="active", version=1
    )

    snapshot(
        call,
        change("with-watch", watch_id=active["id"], watch_version=active["version"]),
        change(
            "will-dismiss",
            watch_id=dismissed_active["id"],
            watch_version=dismissed_active["version"],
        ),
        change("automatic"),
    )

    listed = call("list", all=True)
    assert "coverage" not in listed
    assert "proposed_count" not in listed
    assert "OPAQUE_ROUTINE_QUERY_SECRET" not in json.dumps(listed)

    by_title_key = {item["watch_id"]: item for item in listed["items"]}
    assert by_title_key[active["id"]]["watch_title"] == "Weekly invoice handoff"
    assert by_title_key[dismissed_active["id"]]["watch_title"] == "Soon dismissed watch"
    assert "watch_title" not in by_title_key[None]

    got_active = call("get", id=by_title_key[active["id"]]["id"])
    assert got_active["watch_title"] == "Weekly invoice handoff"
    assert "OPAQUE_ROUTINE_QUERY_SECRET" not in json.dumps(got_active)

    got_auto = call("get", id=by_title_key[None]["id"])
    assert "watch_title" not in got_auto

    # Simulate a dismissed watch still referenced by an un-withdrawn finding row,
    # plus a finding referencing a missing watch row.
    db_path = tmp_path / "outcomes.sqlite"
    with sqlite3.connect(db_path) as db:
        db.execute(
            "UPDATE watches SET state='dismissed' WHERE id=?", (dismissed_active["id"],)
        )
        db.execute(
            "UPDATE findings SET watch_id='missing-watch-id' WHERE id=?",
            (by_title_key[None]["id"],),
        )

    listed_after = call("list", all=True)
    by_id_after = {item["id"]: item for item in listed_after["items"]}
    assert (
        by_id_after[by_title_key[active["id"]]["id"]]["watch_title"]
        == "Weekly invoice handoff"
    )
    assert "watch_title" not in by_id_after[by_title_key[dismissed_active["id"]]["id"]]
    assert "watch_title" not in by_id_after[by_title_key[None]["id"]]

    got_dismissed = call("get", id=by_title_key[dismissed_active["id"]]["id"])
    assert "watch_title" not in got_dismissed
    got_missing = call("get", id=by_title_key[None]["id"])
    assert "watch_title" not in got_missing


def test_list_include_status_opt_in_returns_lightweight_coverage_and_proposed_count(
    tmp_path, call
):
    call(
        "propose",
        actor="claude-helper",
        kind="renewal",
        title="Proposed watch 1",
        due_date="2026-12-30",
        request_id="p1",
    )
    p2 = call(
        "propose",
        actor="claude-helper",
        kind="decision",
        title="Proposed watch 2",
        query="sign off",
        request_id="p2",
    )
    p3 = call(
        "propose",
        actor="dashboard",
        kind="change",
        title="Active watch",
        query="policy",
        request_id="p3",
    )
    call("decide", actor="owner", id=p3["id"], state="active", version=1)

    call(
        "publish",
        feed="accounting",
        state="ok",
        items=[change("a1")],
        metrics={"matched": 12},
        reason="All good",
        t=0,
    )
    call(
        "publish",
        feed="work",
        state="partial",
        items=[],
        metrics={"checked": 5},
        reason="Upstream timeout",
        t=10,
    )
    call(
        "publish",
        feed="routines",
        state="ok",
        items=[],
        metrics={"scanned": 40},
        t=-7201,
    )

    # Default list and brief omit status metadata
    default_list = call("list", t=10)
    assert set(default_list.keys()) == {"items", "total"}
    brief_resp = call("brief", include_status=True, t=10)
    assert set(brief_resp.keys()) == {"items", "total"}

    # Opt-in include_status returns lightweight coverage and proposed_count
    with_status = call("list", include_status=True, t=10)
    assert with_status["proposed_count"] == 2
    assert with_status["coverage"] == [
        {"feed": "accounting", "state": "ok", "checked": NOW},
        {"feed": "routines", "state": "stale", "checked": NOW - 7201},
        {"feed": "work", "state": "partial", "checked": NOW + 10},
    ]
    for entry in with_status["coverage"]:
        assert set(entry.keys()) == {"feed", "state", "checked"}

    # Approving one proposed watch decrements proposed_count
    call("decide", actor="owner", id=p2["id"], state="active", version=1, t=11)
    assert call("list", include_status=True, t=11)["proposed_count"] == 1

    # EXPLAIN QUERY PLAN verifies no 30-day signals summary scan, no findings GROUP BY state scan,
    # and primary-key lookup into watches only for returned page rows.
    db_path = tmp_path / "outcomes.sqlite"
    with sqlite3.connect(db_path) as db:
        db.row_factory = sqlite3.Row
        traced = []
        db.set_trace_callback(traced.append)
        outcomes._list(db, {"limit": 3}, NOW + 11, include_status=True)
        db.set_trace_callback(None)

        assert not any("GROUP BY state" in q for q in traced)
        assert not any("SELECT DISTINCT id,revision,event FROM signals" in q for q in traced)

        main_sql = [q for q in traced if q.lstrip().startswith("WITH")][0]
        plan_lines = [
            row["detail"]
            for row in db.execute("EXPLAIN QUERY PLAN " + main_sql).fetchall()
        ]
        plan_text = "\n".join(plan_lines)
        assert "CO-ROUTINE page" in plan_text or "MATERIALIZE page" in plan_text
        assert "SEARCH w USING INDEX sqlite_autoindex_watches_1 (id=?) LEFT-JOIN" in plan_text
        # Ensure watches PK lookup happens after the limited page CTE, not inside findings scan
        assert plan_text.index("SCAN p") < plan_text.index("SEARCH w USING INDEX")


