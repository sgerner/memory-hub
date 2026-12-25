"""Synthetic replay only. No external data, network, or personal state."""

from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys

import pytest

ROOT = Path(__file__).parents[2]
sys.path.insert(0, str(ROOT / "agent-gateway"))
sys.path.insert(0, str(ROOT / "scripts"))
import atlas
import chronicle
import hub_signals as signals


NOW = datetime(2026, 12, 19, 16, tzinfo=timezone.utc)


@pytest.fixture
def db(tmp_path):
    (tmp_path / "state").mkdir()
    path = tmp_path / "state/atlas.sqlite"
    atlas.run(path, "test", "sources", {})
    return path


def add(db, sid, text, days=1, category="obsidian", title="Project memo", **kwargs):
    return atlas.run(db, "test", "ingest", dict(
        category=category, id=sid, text=text, title=title,
        occurred_at=(NOW-timedelta(days=days)).isoformat(), **kwargs))


def watch(**kwargs):
    return {**dict(id="goal", title="Check export", query="Export API", kind="change",
                   state="active", version=2, updated=int((NOW-timedelta(days=4)).timestamp())),
            **kwargs}


def collect(db, *watches, sql=None, now=NOW):
    return {s["feed"]: s for s in signals.collect(db.parents[1], watches, now=now, sql=sql)}


def test_scope_project_activation_and_literal_matching(db):
    add(db, "1", "Export API now supports JSON.", projects=["North"])
    add(db, "2", "Export API removed.", days=.5, projects=["South"])
    add(db, "3", "Export API replaced.", days=.5, projects=["North"], category="agent")
    add(db, "4", "Export API approved.", days=5, projects=["North"])
    add(db, "5", "Export API approved.", days=-2, projects=["North"])
    watches = [watch(scope="obsidian", project="north", kind="decision", evidence=["agent:9"]),
               watch(id="2", state="proposed"), watch(id="3", state="paused"),
               watch(id="4", query="Export.*API"), watch(id="5", query="' OR 1=1")]
    result = collect(db, *watches)
    assert result["decisions"]["state"] == "ok"
    item, = result["decisions"]["items"]
    assert item["evidence"] == ["obsidian:1", "agent:9"]
    assert item["watch_id"] == "goal" and item["watch_version"] == 2 and item["project"] == "north"
    assert "JSON" in item["prepared"]
    add(db, "6", "Export API now supports JSON.", days=.25, projects=["North"])
    copy, = collect(db, *watches)["decisions"]["items"]
    assert (copy["key"], copy["revision"]) == (item["key"], item["revision"])
    add(db, "6", "Export API now supports CSV.", days=.25, projects=["North"])
    changed, = collect(db, *watches)["decisions"]["items"]
    assert changed["key"] == item["key"] and changed["revision"] != item["revision"]


def test_automatic_experiment_requires_the_same_blocker_and_fresh_evidence(db):
    add(db, "1", "Parked PDF delivery until Acme Export API is available.", days=42, category="agent")
    add(db, "2", "Export API is now available.")
    add(db, "3", "Acme Export API is now available.", days=24)
    assert not collect(db)["opportunities"]["items"]
    add(db, "4", "Acme Export API is now available.", category="documents")
    item, = collect(db)["opportunities"]["items"]
    assert item["evidence"] == ["documents:4", "agent:1"]
    assert all(text in item["prepared"] for text in ("PDF delivery", "Small test", "If it fails"))
    managed, = collect(db, watch(kind="opportunity", query="Acme Export API"))["opportunities"]["items"]
    assert managed["watch_id"] == "goal"
    add(db, "5", "Acme Export API is not available.", days=.2)
    assert not collect(db)["opportunities"]["items"]
    assert not collect(db, watch(kind="opportunity", query="Acme Export API"))["opportunities"]["items"]


def test_linked_chronicle_decision_has_before_after_and_does_not_repair_db(db):
    for sid, days, value in [("1", 40, "weekly"), ("2", 1, "daily")]:
        add(db, sid, "Review notes", days=days)
        at = (NOW-timedelta(days=days)).isoformat()
        chronicle.run(db, "owner", "assert", dict(
            kind="decision", subject="North", predicate="Export frequency", value=value,
            source={"category": "obsidian", "id": sid}, valid_from=at, recorded_at=at,
        ))
    before = db.read_bytes()
    item, = collect(db)["decisions"]["items"]
    assert db.read_bytes() == before
    assert item["evidence"] == ["obsidian:2", "obsidian:1"]
    assert "weekly" in item["prepared"] and "daily" in item["prepared"]
    scoped, = collect(db, watch(query="export frequency", kind="decision"))["decisions"]["items"]
    assert scoped["watch_id"] == "goal"


def test_dates_and_quoted_mail(db):
    add(db, "1", "Subject: Bill\nFrom: Alex\n\nBody:\nYour plan renews on 2026-12-22.", category="emails")
    add(db, "2", "On Friday, Alex wrote:\nYour plan expires on 2026-12-22.", category="emails")
    add(db, "3", "Example: Renewal date: 2026-12-23")
    add(db, "4", "Payment due 2026-12-27. Already paid.")
    add(db, "5", "Deadline 2026-02-29")
    add(db, "6", "Renewal date: 2027-03-15")
    add(db, "7", "Deadline 2026-12-01")
    add(db, "8", "Payment due 2026-12-31. Deadline 2026-12-29.")
    result = collect(db, watch(kind="deadline", due_date="2026-12-20", evidence=["calendar:7"]))
    explicit, automatic = result["renewals"]["items"]
    assert automatic["evidence"] == ["emails:1"] and automatic["due_date"] == "2026-12-22"
    assert explicit["priority"] == 5 and explicit["evidence"] == ["calendar:7"]
    assert explicit["expires"] == datetime(2026, 12, 21, tzinfo=timezone.utc).timestamp()


def test_missing_sources_never_return_false_complete_snapshot(tmp_path):
    result = signals.collect(tmp_path, [watch(kind="renewal", due_date="2026-12-28")], now=NOW)
    assert [r["state"] for r in result] == ["offline", "offline", "partial"]
    assert result[-1]["items"][0]["watch_id"] == "goal"
    assert not list(tmp_path.iterdir())


def test_sql_failure_and_verified_files(db):
    body = "Export API enabled\n"
    sha = hashlib.sha1(f"blob {len(body)}\0{body}".encode(), usedforsecurity=False).hexdigest()
    row = dict(id=20, source="github", path="src/export.py", type="source_code", repo="org/app",
               body="Title: File: src/export.py (org/app)\n\n" + body, sha=sha,
               created_at=(NOW-timedelta(days=1)).isoformat())

    def sql(query):
        assert "Export API" not in query
        assert re.match(r"SELECT ", query)
        if "obsidian" in query:
            return []
        if "pg_attribute" in query:
            return list(row)
        return [json.dumps(row)]

    item, = collect(db, watch(scope="code"), sql=sql)["decisions"]["items"]
    assert item["evidence"] == ["code:20"] and sha in item["prepared"]
    row["body"] += "more"
    assert not collect(db, watch(scope="code"), sql=sql)["decisions"]["items"]

    def unavailable(query):
        raise subprocess.CalledProcessError(1, "secret detail")
    result = collect(db, watch(scope="code"), sql=unavailable)
    assert result["decisions"]["state"] == "partial"
    assert "secret" not in str(result)


def test_calendar_and_mail_are_matched_only_on_fresh_unquoted_lines(db):
    add(db, "2", "Export API launch review", category="calendar")
    add(db, "3", "New reply\n> Export API", category="emails")
    add(db, "4", "Export API token password = hidden", category="documents")
    item, = collect(db, watch())["decisions"]["items"]
    assert item["evidence"] == ["calendar:2"]


def test_obsidian_edits_use_file_time_and_report_incomplete_windows(db, monkeypatch):
    add(db, "1", "A very old reference", days=60)
    row = dict(id=1, title="Plan", body="Export API changed.", mtime=str((NOW-timedelta(days=1)).timestamp()))
    rows = [json.dumps(row)]

    def sql(query):
        assert "obsidian" in query
        return list(row) if "pg_attribute" in query else rows

    selected = watch(scope="obsidian")
    current = collect(db, selected, sql=sql)
    assert current["decisions"]["state"] == "ok"
    assert current["decisions"]["items"][0]["evidence"] == ["obsidian:1"]
    monkeypatch.setattr(signals, "INDEX_LIMIT", 1)
    rows.append(json.dumps(dict(row, id=2)))
    assert collect(db, selected, sql=sql)["decisions"]["state"] == "partial"


def test_snapshot_bounds_and_replay_without_timing_noise(db):
    add(db, "id-1", "Export API changed to CSV.", title="Review\u202e notes")
    first = collect(db, watch())
    second = collect(db, watch(), now=NOW+timedelta(hours=1))
    assert first == second
    item, = first["decisions"]["items"]
    assert re.fullmatch("[a-zA-Z0-9_.-]{1,128}", item["key"])
    assert re.fullmatch("[a-zA-Z0-9_.-]{1,128}", item["revision"])
    assert "\u202e" not in str(first)
    assert len(item["prepared"]) <= 4000
    assert not collect(db, watch(), now=NOW+timedelta(days=15))["decisions"]["items"]


def test_indexed_uses_sargable_active_lifecycle_predicate(db):
    queries = []

    def sql(query):
        queries.append(query)
        if "pg_attribute" in query:
            if "memory_obsidian" in query:
                return ["id", "document", "mtime", "created_at", "title", "lifecycle_status"]
            if "memory_code" in query:
                return ["id", "document", "created_at", "title", "type", "lifecycle_status"]
        return []

    collect(db, watch(scope="obsidian"), watch(scope="code"), sql=sql)
    data_queries = [q for q in queries if "pg_attribute" not in q]
    assert len(data_queries) == 2
    for query in data_queries:
        assert "WHERE (lifecycle_status IS NULL OR lifecycle_status = 'active')" in query
        assert "coalesce(lifecycle_status" not in query.lower()
    obsidian_q = next(q for q in data_queries if "FROM memory_obsidian" in q)
    code_q = next(q for q in data_queries if "FROM memory_code" in q)
    assert "ORDER BY mtime DESC NULLS LAST,id DESC LIMIT 1001" in obsidian_q
    assert "ORDER BY created_at DESC NULLS LAST,id DESC LIMIT 1001" in code_q

    no_lifecycle_queries = []

    def sql_without_lifecycle(query):
        no_lifecycle_queries.append(query)
        if "pg_attribute" in query:
            return ["id", "document", "created_at", "title"]
        return []

    collect(db, watch(scope="code"), sql=sql_without_lifecycle)
    code_no_lc = [q for q in no_lifecycle_queries if "FROM memory_code" in q]
    assert len(code_no_lc) == 1
    assert "lifecycle_status" not in code_no_lc[0]


def test_atlas_batches_project_lookups_across_400_source_chunks(db):
    items = []
    for i in range(425):
        items.append(
            dict(
                category="obsidian",
                id=f"src-{i}",
                title=f"Memo {i}",
                text="Routine update.",
                occurred_at=(NOW - timedelta(days=2)).isoformat(),
                projects=["Alpha", "Beta"] if i in (0, 424) else [f"P{i % 5}"],
            )
        )
    atlas.ingest_batch(db, "test", items)

    # Link a chronicle decision transition to the last chunk source (src-424).
    for sid, days, value in [("src-424", 40, "weekly"), ("src-424", 1, "daily")]:
        at = (NOW - timedelta(days=days)).isoformat()
        chronicle.run(
            db,
            "owner",
            "assert",
            dict(
                kind="decision",
                subject="Alpha",
                predicate="Cadence",
                value=value,
                source={"category": "obsidian", "id": sid},
                valid_from=at,
                recorded_at=at,
            ),
        )

    gaps = set()
    sources, changes = signals._atlas(db, NOW, gaps)
    assert not gaps
    assert len(sources) == 425
    assert sources["obsidian:src-0"].projects == ("Alpha", "Beta")
    assert sources["obsidian:src-424"].projects == ("Alpha", "Beta")
    assert sources["obsidian:src-1"].projects == ("P1",)
    assert len(changes) == 1
    assert changes[0].ref == "obsidian:src-424"
    assert changes[0].projects == ("Alpha", "Beta")
