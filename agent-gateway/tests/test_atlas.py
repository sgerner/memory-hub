import pytest

import atlas


def test_ingest_is_shared_and_idempotent_with_provenance(tmp_path):
    path = tmp_path / "atlas.sqlite"
    args = {
        "category": "documents",
        "id": "memo-1",
        "title": "Launch plan",
        "text": "Riley owns the Atlas migration.",
        "occurred_at": "2026-03-02T12:00:00Z",
        "url": "https://example.test/plan",
        "people": ["Riley"],
        "projects": ["Atlas"],
    }
    first = atlas.run(path, "agent-a", "ingest", args)
    replay = atlas.run(path, "agent-b", "ingest", args)
    assert first["created"] is True
    assert replay["created"] is False
    assert replay["source"]["ingested_by"] == "agent-a"
    assert replay["source"]["occurred_at"] == "2026-03-02T12:00:00+00:00"
    assert len(atlas.run(path, "agent-b", "sources", {})["items"]) == 1
    assert atlas.run(path, "agent-b", "people", {})["items"][0]["name"] == "Riley"


def test_merge_record_timeline_and_opportunity_search(tmp_path):
    path = tmp_path / "atlas.sqlite"

    def run(action, args=None, actor="one"):
        return atlas.run(path, actor, action, args or {})

    run(
        "ingest",
        {
            "category": "emails",
            "id": "e1",
            "title": "Atlas handoff",
            "text": "Riley discussed the migration opportunity.",
            "occurred_at": 1770000000,
            "people": ["R. Smith"],
            "projects": ["Atlas"],
        },
    )
    run(
        "ingest",
        {
            "category": "documents",
            "id": "d1",
            "title": "Migration notes",
            "text": "Riley will lead the project.",
            "occurred_at": "2026-02-03",
            "people": ["Riley Smith"],
            "projects": ["Atlas"],
        },
    )
    merge = run("merge", {"type": "person", "from": "Riley Smith", "into": "R. Smith"})
    assert merge["merged"] is True
    assert run("people")["items"][0]["aliases"] == ["Riley Smith"]
    decision = run(
        "record",
        {
            "kind": "decision",
            "title": "Staff the migration",
            "value": "Riley will own delivery.",
            "occurred_at": "2026-03-04",
            "people": ["Riley Smith"],
            "projects": ["Atlas"],
            "source": {"category": "emails", "id": "e1"},
        },
    )
    assert decision["created"] is True
    assert (
        run(
            "record",
            {
                "kind": "decision",
                "title": "Staff the migration",
                "value": "Riley will own delivery.",
                "occurred_at": "2026-03-04",
                "people": ["R. Smith"],
                "projects": ["Atlas"],
                "source": {"category": "emails", "id": "e1"},
            },
        )["created"]
        is False
    )
    timeline = run("timeline", {"person": "Riley Smith"})["items"]
    assert {item["entry_type"] for item in timeline} == {"source", "record"}
    assert run("opportunities", {"query": "migration opportunity"})["items"]
    assert (
        run("sources", {"person": "R. Smith", "query": "handoff"})["items"][0]["id"]
        == "e1"
    )


def test_forget_removes_derived_history_and_orphan_entities(tmp_path):
    path = tmp_path / "atlas.sqlite"
    atlas.run(
        path,
        "one",
        "ingest",
        {
            "category": "calendar",
            "id": "evt-1",
            "title": "Review",
            "text": "Discuss Redwood rollout",
            "occurred_at": 1770000000,
            "people": ["Morgan"],
            "projects": ["Redwood"],
        },
    )
    atlas.run(
        path,
        "one",
        "record",
        {
            "kind": "fact",
            "title": "Rollout owner",
            "text": "Morgan",
            "source": {"category": "calendar", "id": "evt-1"},
            "people": ["Morgan"],
        },
    )
    result = atlas.run(path, "two", "forget", {"category": "calendar", "id": "evt-1"})
    assert result["forgotten"] is True
    assert atlas.run(path, "one", "sources", {})["items"] == []
    assert atlas.run(path, "one", "facts", {})["items"] == []
    assert atlas.run(path, "one", "people", {})["items"] == []
    assert atlas.run(path, "one", "projects", {})["items"] == []


def test_bulk_replay_and_rollback(tmp_path):
    import atlas
    import pytest

    path = tmp_path / "test.sqlite"
    item = dict(
        category="documents", id="42", title="Memo", text="Test", projects=["Core"]
    )
    atlas.ingest_batch(path, "operator", [item, item])
    with pytest.raises(ValueError):
        atlas.ingest_batch(path, "operator", [dict(item, id="43"), {}])
    assert len(atlas.run(path, "operator", "sources", {})["items"]) == 1


def test_explicit_record_id_collision_is_rejected_without_attaching_entities(tmp_path):
    path = tmp_path / "atlas.sqlite"
    args = {
        "id": "rec-1",
        "kind": "fact",
        "title": "Owner",
        "text": "Alice owns the rollout.",
        "occurred_at": "2026-01-01",
        "people": ["Alice"],
        "projects": ["Atlas"],
    }
    first = atlas.run(path, "one", "record", args)
    assert first["created"] is True
    replay = atlas.run(path, "one", "record", dict(args))
    assert replay["created"] is False
    assert replay["item"]["people"] == ["Alice"]
    # Replaying without occurred_at keeps the stored timestamp.
    without_time = {k: v for k, v in args.items() if k != "occurred_at"}
    assert atlas.run(path, "two", "record", without_time)["created"] is False

    with pytest.raises(ValueError, match="already exists"):
        atlas.run(path, "two", "record", dict(args, people=["Bob"]))
    with pytest.raises(ValueError, match="already exists"):
        atlas.run(path, "two", "record", dict(args, title="Someone else"))
    with pytest.raises(ValueError, match="already exists"):
        atlas.run(path, "two", "record", dict(args, projects=["Atlas", "Other"]))

    items = atlas.run(path, "one", "facts", {})["items"]
    assert len(items) == 1
    assert items[0]["people"] == ["Alice"]
    assert items[0]["projects"] == ["Atlas"]
    assert [p["name"] for p in atlas.run(path, "one", "people", {})["items"]] == [
        "Alice"
    ]


def test_merge_with_integer_ids_resolves_merged_target_root(tmp_path):
    path = tmp_path / "atlas.sqlite"
    for sid, name, day in (
        ("e1", "Ann A", "2026-01-02"),
        ("e2", "Bob B", "2026-01-03"),
        ("e3", "Cat C", "2026-01-04"),
        ("e4", "Dan D", "2026-01-05"),
    ):
        atlas.run(
            path,
            "one",
            "ingest",
            {
                "category": "emails",
                "id": sid,
                "title": "Note",
                "text": "x",
                "occurred_at": day,
                "people": [name],
            },
        )
    ids = {
        item["name"]: item["id"]
        for item in atlas.run(path, "one", "people", {})["items"]
    }
    assert atlas.run(
        path,
        "one",
        "merge",
        {"type": "person", "from": ids["Ann A"], "into": ids["Bob B"]},
    )["into"] == {"id": ids["Bob B"], "name": "Bob B"}
    # Ann A is merged away; merging into her integer id lands on Bob B, the root.
    merged = atlas.run(
        path,
        "one",
        "merge",
        {"type": "person", "from": ids["Cat C"], "into": ids["Ann A"]},
    )
    assert merged["into"] == {"id": ids["Bob B"], "name": "Bob B"}
    people = atlas.run(path, "one", "people", {})["items"]
    bob = next(item for item in people if item["name"] == "Bob B")
    assert bob["aliases"] == ["Ann A", "Cat C"]
    # Merging from a merged integer id also starts at its root.
    moved = atlas.run(
        path,
        "one",
        "merge",
        {"type": "person", "from": ids["Ann A"], "into": ids["Dan D"]},
    )
    assert moved["from"] == {"id": ids["Bob B"], "name": "Bob B"}
    assert moved["into"] == {"id": ids["Dan D"], "name": "Dan D"}
    with pytest.raises(ValueError, match="distinct entities"):
        atlas.run(
            path, "one", "merge", {"type": "person", "from": ids["Dan D"], "into": True}
        )


def _fillers(count=120):
    return [
        {
            "category": "documents",
            "id": f"filler-{i}",
            "title": "Weekly status",
            "text": "routine weekly status update",
            "occurred_at": "2026-06-01",
        }
        for i in range(count)
    ]


def test_opportunities_find_matches_beyond_latest_100_bounded(tmp_path):
    path = tmp_path / "atlas.sqlite"
    atlas.ingest_batch(path, "one", _fillers())
    atlas.run(
        path,
        "one",
        "ingest",
        {
            "category": "documents",
            "id": "legacy",
            "title": "Legacy migration",
            "text": "migration opportunity archive note",
            "occurred_at": "2025-02-01",
        },
    )
    atlas.run(
        path,
        "one",
        "record",
        {
            "kind": "fact",
            "id": "note-1",
            "title": "Migration note",
            "text": "migration only",
            "occurred_at": "2025-03-01",
        },
    )
    items = atlas.run(path, "one", "opportunities", {"query": "migration opportunity"})[
        "items"
    ]
    assert items[0]["id"] == "legacy"
    assert {item["id"] for item in items} == {"legacy", "note-1"}
    assert items[0]["evidence"]["matched_terms"] == ["migration", "opportunity"]
    limited = atlas.run(
        path, "one", "opportunities", {"query": "migration opportunity", "limit": 1}
    )["items"]
    assert [item["id"] for item in limited] == ["legacy"]


def test_opportunities_surface_stale_plan_and_repeated_need_evidence(tmp_path):
    path = tmp_path / "atlas.sqlite"
    atlas.ingest_batch(path, "one", _fillers())
    atlas.run(
        path,
        "one",
        "ingest",
        {
            "category": "documents",
            "id": "old-plan",
            "title": "Atlas migration plan",
            "text": "Plan to migrate Atlas reporting.",
            "occurred_at": "2025-01-01",
            "people": ["Riley"],
            "projects": ["Atlas"],
        },
    )
    for sid, text, day in (
        ("req-1", "Atlas reporting still needs automation.", "2026-03-01"),
        ("req-2", "Team needs Atlas reporting automation again.", "2026-02-15"),
        ("req-3", "Reporting automation needed for Atlas.", "2026-02-20"),
    ):
        atlas.run(
            path,
            "one",
            "ingest",
            {
                "category": "emails",
                "id": sid,
                "title": "Reporting",
                "text": text,
                "occurred_at": day,
                "projects": ["Atlas"],
            },
        )
    items = atlas.run(path, "one", "opportunities", {"query": "Atlas reporting"})[
        "items"
    ]
    assert items[0]["id"] == "old-plan"
    evidence = items[0]["evidence"]
    assert "stale_plan" in evidence["signals"]
    assert "repeated_need" in evidence["signals"]
    assert evidence["plan_age_days"] >= 90
    assert evidence["plan_terms"] == ["plan"]
    assert evidence["later_project_mentions"] == 3
    assert evidence["repeated_terms"]["atlas"]["count"] >= 3
    assert evidence["repeated_terms"]["reporting"]["count"] >= 3
    assert evidence["repeated_terms"]["atlas"]["examples"]
    # Discovery without a query still surfaces the stale plan past the fillers.
    discovered = atlas.run(path, "one", "opportunities", {"limit": 5})["items"]
    assert discovered[0]["id"] == "old-plan"
    assert "stale_plan" in discovered[0]["evidence"]["signals"]
    assert discovered[0]["entry_type"] == "source"
    assert discovered[0]["projects"] == ["Atlas"]


def test_chronicle_replay_reuses_atlas_record(tmp_path):
    import chronicle

    path = tmp_path / "atlas.sqlite"
    atlas.run(
        path,
        "one",
        "ingest",
        {
            "category": "emails",
            "id": "e1",
            "title": "Atlas plan",
            "text": "Riley owns the Atlas migration.",
            "occurred_at": "2026-02-01",
            "people": ["Riley"],
            "projects": ["Atlas"],
        },
    )
    args = {
        "subject": "Atlas",
        "predicate": "owner",
        "value": "Riley",
        "valid_from": "2026-03-01",
        "source": {"category": "emails", "id": "e1"},
    }
    first = chronicle.run(path, "one", "assert", args)
    second = chronicle.run(path, "two", "assert", args)
    assert second["id"] == first["id"]
    assert second["created"] is False
    facts = atlas.run(path, "one", "facts", {"kind": "fact"})["items"]
    assert [item["id"] for item in facts] == [first["id"]]


def _trace_run(monkeypatch, path, actor, action, args):
    orig_connect = atlas.sqlite3.connect
    statements = []

    def traced_connect(*cargs, **ckwargs):
        conn = orig_connect(*cargs, **ckwargs)
        conn.set_trace_callback(statements.append)
        return conn

    monkeypatch.setattr(atlas.sqlite3, "connect", traced_connect)
    result = atlas.run(path, actor, action, args)
    data_selects = [
        sql
        for sql in statements
        if sql.lstrip().upper().startswith("SELECT") and "sqlite_master" not in sql
    ]
    ddl = [sql for sql in statements if sql.lstrip().upper().startswith("CREATE ")]
    return result, data_selects, ddl


def test_read_actions_use_constant_selects_and_skip_redundant_ddl(
    tmp_path, monkeypatch
):
    path = tmp_path / "atlas.sqlite"
    sources = []
    for i in range(120):
        day = (
            "2024-12-29"
            if i < 5
            else f"2024-{(i % 12) + 1:02d}-{(i % 28) + 1:02d}"
            if i < 60
            else f"2026-{(i % 6) + 1:02d}-{(i % 28) + 1:02d}"
        )
        sources.append(
            {
                "category": "documents" if i % 2 == 0 else "emails",
                "id": f"src-{i:03d}",
                "title": f"Atlas plan {i}" if i < 60 else f"Update {i}",
                "text": (
                    f"Roadmap plan needs automation {i}."
                    if i < 60
                    else f"Still needs automation {i}."
                ),
                "occurred_at": day,
                "people": [f"Person {i % 110:03d}"],
                "projects": [f"Project {i % 105:03d}"],
            }
        )
    atlas.ingest_batch(path, "one", sources)
    # Add aliases so _list_entities exercises alias hydration too.
    atlas.run(
        path,
        "one",
        "ingest",
        {
            "category": "documents",
            "id": "alias-seed",
            "title": "Alias seed",
            "text": "Seed",
            "occurred_at": "2026-01-01",
            "people": ["P0 Alias"],
            "projects": ["Proj0 Alias"],
        },
    )
    atlas.run(
        path,
        "one",
        "merge",
        {"type": "person", "from": "P0 Alias", "into": "Person 000"},
    )
    atlas.run(
        path,
        "one",
        "merge",
        {"type": "project", "from": "Proj0 Alias", "into": "Project 000"},
    )
    for i in range(110):
        atlas.run(
            path,
            "one",
            "record",
            {
                "id": f"rec-{i:03d}",
                "kind": "opportunity" if i < 5 else "fact",
                "title": f"Plan record {i}" if i < 50 else f"Fact {i}",
                "text": (
                    f"Plan needs follow-up {i}"
                    if i < 50
                    else f"Fact needs follow-up {i}"
                ),
                "occurred_at": (
                    f"2024-{(i % 12) + 1:02d}-{(i % 28) + 1:02d}"
                    if i < 50
                    else f"2026-{(i % 6) + 1:02d}-{(i % 28) + 1:02d}"
                ),
                "people": [f"Person {i % 110:03d}"],
                "projects": [f"Project {i % 105:03d}"],
                "source": {
                    "category": "documents" if i % 2 == 0 else "emails",
                    "id": f"src-{i:03d}",
                },
            },
        )

    cases = [
        ("sources", {}, 2),
        ("sources", {"person": "Person 000"}, 3),
        ("facts", {}, 2),
        ("people", {}, 3),
        ("projects", {}, 3),
        ("timeline", {}, 4),
        ("timeline", {"person": "Person 000"}, 5),
        ("opportunities", {}, 15),
    ]
    for action, base_args, max_selects in cases:
        res10, sel10, ddl10 = _trace_run(
            monkeypatch, path, "one", action, {**base_args, "limit": 10}
        )
        res100, sel100, ddl100 = _trace_run(
            monkeypatch, path, "one", action, {**base_args, "limit": 100}
        )
        assert ddl10 == []
        assert ddl100 == []
        assert len(sel10) == len(sel100), (
            f"{action} SELECT count scaled with limit: "
            f"limit=10 ran {len(sel10)}, limit=100 ran {len(sel100)}"
        )
        assert len(sel100) <= max_selects, (
            f"{action} ran {len(sel100)} SELECTs (expected <= {max_selects})"
        )
        assert res10["items"]
        assert len(res100["items"]) >= len(res10["items"])


def test_secondary_indexes_eliminate_table_scans(tmp_path):
    import sqlite3

    path = tmp_path / "atlas.sqlite"
    atlas.run(
        path,
        "one",
        "ingest",
        {
            "category": "documents",
            "id": "d1",
            "title": "Doc",
            "text": "Body",
            "occurred_at": "2026-01-01",
            "people": ["Riley"],
            "projects": ["Atlas"],
        },
    )
    atlas.run(
        path,
        "one",
        "record",
        {
            "id": "r1",
            "kind": "fact",
            "title": "Fact",
            "text": "Body",
            "occurred_at": "2026-01-02",
            "people": ["Riley"],
            "projects": ["Atlas"],
            "source": {"category": "documents", "id": "d1"},
        },
    )
    audited = [
        (
            "SELECT record_id FROM record_entities WHERE type=? AND entity_id=?",
            ("person", 1),
        ),
        (
            "SELECT 1 FROM record_entities WHERE entity_id=?",
            (1,),
        ),
        (
            "SELECT DISTINCT re.entity_id FROM record_entities re "
            "JOIN records r ON r.id=re.record_id "
            "WHERE r.source_category=? AND r.source_id=?",
            ("documents", "d1"),
        ),
        (
            "DELETE FROM records WHERE source_category=? AND source_id=?",
            ("documents", "d1"),
        ),
        (
            "SELECT id FROM entities WHERE created_from_category=? AND created_from_id=?",
            ("documents", "d1"),
        ),
        (
            "SELECT category,id,title,text,url,occurred_at,ingested_by FROM sources "
            "WHERE (category,id) IN (SELECT category,source_id FROM source_entities WHERE type=? AND entity_id=?) "
            "ORDER BY occurred_at DESC,category,id LIMIT ?",
            ("person", 1, 50),
        ),
        (
            "SELECT category,id,title,text,url,occurred_at,ingested_by FROM sources "
            "WHERE (category,id) IN (SELECT category,source_id FROM source_entities WHERE type=? AND entity_id=?) "
            "AND (category,id) IN (SELECT category,source_id FROM source_entities WHERE type=? AND entity_id=?) "
            "ORDER BY occurred_at DESC,category,id LIMIT ?",
            ("person", 1, "project", 2, 50),
        ),
    ]
    conn = sqlite3.connect(path)
    try:
        for sql, params in audited:
            plan = [
                row[3]
                for row in conn.execute(f"EXPLAIN QUERY PLAN {sql}", params).fetchall()
            ]
            assert not any("SCAN " in detail for detail in plan), (
                f"Unexpected full table SCAN for {sql}: {plan}"
            )
        for sql, params in audited[-2:]:
            plan = [
                row[3]
                for row in conn.execute(f"EXPLAIN QUERY PLAN {sql}", params).fetchall()
            ]
            assert any("linked_entity" in detail for detail in plan), (
                f"Expected linked_entity index usage for {sql}: {plan}"
            )
    finally:
        conn.close()


def test_opportunities_later_project_mentions_deduplicates_multi_project_items(tmp_path):
    path = tmp_path / "atlas.sqlite"
    atlas.run(
        path,
        "one",
        "ingest",
        {
            "category": "documents",
            "id": "stale-plan",
            "title": "Joint roadmap plan",
            "text": "Plan covering Alpha and Beta.",
            "occurred_at": "2025-01-01",
            "projects": ["Alpha", "Beta"],
        },
    )
    # Later source mentioning BOTH Alpha and Beta should only count once.
    atlas.run(
        path,
        "one",
        "ingest",
        {
            "category": "emails",
            "id": "later-both",
            "title": "Status",
            "text": "Update on Alpha and Beta.",
            "occurred_at": "2026-06-01",
            "projects": ["Alpha", "Beta"],
        },
    )
    # Later record mentioning BOTH Alpha and Beta should also only count once.
    atlas.run(
        path,
        "one",
        "record",
        {
            "id": "later-rec",
            "kind": "fact",
            "title": "Milestone",
            "text": "Alpha and Beta shipped.",
            "occurred_at": "2026-06-02",
            "projects": ["Alpha", "Beta"],
        },
    )
    items = atlas.run(path, "one", "opportunities", {"query": "roadmap plan"})["items"]
    assert items[0]["id"] == "stale-plan"
    assert items[0]["evidence"]["later_project_mentions"] == 2


def test_sources_entity_filters_preserve_merged_and_combined_results(tmp_path):
    path = tmp_path / "atlas.sqlite"
    atlas.run(
        path,
        "one",
        "ingest",
        {
            "category": "documents",
            "id": "s1",
            "title": "Kickoff",
            "text": "Initial scope",
            "occurred_at": "2026-01-01",
            "people": ["Al"],
            "projects": ["ProjA"],
        },
    )
    atlas.run(
        path,
        "one",
        "ingest",
        {
            "category": "emails",
            "id": "s2",
            "title": "Follow-up",
            "text": "Second milestone",
            "occurred_at": "2026-01-02",
            "people": ["Alex"],
            "projects": ["Project Alpha"],
        },
    )
    atlas.run(
        path,
        "one",
        "ingest",
        {
            "category": "documents",
            "id": "s3",
            "title": "Final review",
            "text": "Launch readiness",
            "occurred_at": "2026-01-03",
            "people": ["Alexandra"],
            "projects": ["Other"],
        },
    )
    atlas.run(
        path,
        "one",
        "ingest",
        {
            "category": "emails",
            "id": "s4",
            "title": "Unrelated",
            "text": "Different team",
            "occurred_at": "2026-01-04",
            "people": ["Jordan"],
            "projects": ["Other"],
        },
    )
    # Record-only entity with zero linked sources.
    atlas.run(
        path,
        "one",
        "record",
        {
            "id": "r-only",
            "kind": "fact",
            "title": "Record-only person",
            "text": "No sources attached",
            "occurred_at": "2026-01-05",
            "people": ["NoSources"],
        },
    )

    # Multi-hop person merge: Al -> Alex -> Alexandra
    atlas.run(path, "one", "merge", {"type": "person", "from": "Al", "into": "Alex"})
    atlas.run(
        path, "one", "merge", {"type": "person", "from": "Alex", "into": "Alexandra"}
    )
    # Single-hop project merge: ProjA -> Project Alpha
    atlas.run(
        path,
        "one",
        "merge",
        {"type": "project", "from": "ProjA", "into": "Project Alpha"},
    )

    # Querying by root, first-hop alias, and second-hop alias returns identical ordered results.
    by_root = atlas.run(path, "one", "sources", {"person": "Alexandra"})["items"]
    by_hop1 = atlas.run(path, "one", "sources", {"person": "Alex"})["items"]
    by_hop2 = atlas.run(path, "one", "sources", {"person": "Al"})["items"]
    assert [item["id"] for item in by_root] == ["s3", "s2", "s1"]
    assert by_hop1 == by_root
    assert by_hop2 == by_root

    # Combined person + project filter works with root names and merged aliases.
    combined_root = atlas.run(
        path,
        "one",
        "sources",
        {"person": "Alexandra", "project": "Project Alpha"},
    )["items"]
    combined_aliases = atlas.run(
        path,
        "one",
        "sources",
        {"person": "Al", "project": "ProjA"},
    )["items"]
    assert [item["id"] for item in combined_root] == ["s2", "s1"]
    assert combined_aliases == combined_root
    assert combined_root[0]["people"] == ["Alexandra"]
    assert combined_root[0]["projects"] == ["Project Alpha"]

    # Entity with zero linked sources and unknown entity both return empty list.
    assert atlas.run(path, "one", "sources", {"person": "NoSources"})["items"] == []
    assert atlas.run(path, "one", "sources", {"person": "Missing"})["items"] == []
    assert (
        atlas.run(
            path,
            "one",
            "sources",
            {"person": "Alexandra", "project": "Missing"},
        )["items"]
        == []
    )


def test_legacy_user_version_zero_atlas_db_upgrades_atomically_and_skips_ddl(
    tmp_path, monkeypatch
):
    import sqlite3

    path = tmp_path / "legacy_atlas.sqlite"
    legacy_schema = """
      CREATE TABLE sources(
        category TEXT NOT NULL, id TEXT NOT NULL, title TEXT NOT NULL, text TEXT NOT NULL,
        url TEXT, occurred_at TEXT NOT NULL, ingested_by TEXT NOT NULL, ingested_at TEXT NOT NULL,
        PRIMARY KEY(category,id));
      CREATE TABLE entities(
        id INTEGER PRIMARY KEY AUTOINCREMENT, type TEXT NOT NULL, name TEXT NOT NULL,
        normalized TEXT NOT NULL, merged_into INTEGER REFERENCES entities(id),
        created_from_category TEXT, created_from_id TEXT,
        UNIQUE(type,normalized));
      CREATE TABLE aliases(
        type TEXT NOT NULL, normalized TEXT NOT NULL, alias TEXT NOT NULL,
        entity_id INTEGER NOT NULL REFERENCES entities(id), PRIMARY KEY(type,normalized));
      CREATE TABLE source_entities(
        category TEXT NOT NULL, source_id TEXT NOT NULL, type TEXT NOT NULL,
        entity_id INTEGER NOT NULL REFERENCES entities(id),
        PRIMARY KEY(category,source_id,type,entity_id),
        FOREIGN KEY(category,source_id) REFERENCES sources(category,id) ON DELETE CASCADE);
      CREATE TABLE records(
        id TEXT PRIMARY KEY, kind TEXT NOT NULL, title TEXT NOT NULL, text TEXT NOT NULL,
        occurred_at TEXT NOT NULL, created_by TEXT NOT NULL,
        source_category TEXT, source_id TEXT,
        FOREIGN KEY(source_category,source_id) REFERENCES sources(category,id) ON DELETE SET NULL);
      CREATE TABLE record_entities(
        record_id TEXT NOT NULL REFERENCES records(id) ON DELETE CASCADE,
        type TEXT NOT NULL, entity_id INTEGER NOT NULL REFERENCES entities(id),
        PRIMARY KEY(record_id,type,entity_id));
      CREATE INDEX alias_entity ON aliases(entity_id);
      CREATE INDEX linked_entity ON source_entities(entity_id,type);
      CREATE INDEX sources_time ON sources(occurred_at);
      CREATE INDEX records_time ON records(occurred_at);
      CREATE INDEX record_linked_entity ON record_entities(entity_id,type);
      CREATE INDEX records_source ON records(source_category,source_id);
      CREATE INDEX entities_created_from ON entities(created_from_category,created_from_id);
    """
    with sqlite3.connect(path) as db:
        db.executescript(legacy_schema)
        db.execute(
            "INSERT INTO sources VALUES('emails','e1','Subject','Body',NULL,'2026-03-01T00:00:00+00:00','alice','2026-03-01T00:00:00+00:00')"
        )
        db.execute(
            "INSERT INTO entities(type,name,normalized) VALUES('person','Riley','riley')"
        )
        db.execute(
            "INSERT INTO records VALUES('r1','fact','Owner','Riley','2026-03-01T00:00:00+00:00','alice','emails','e1')"
        )
        assert db.execute("PRAGMA user_version").fetchone()[0] == 0

    facts = atlas.run(path, "bob", "facts", {"kind": "fact"})["items"]
    assert [item["id"] for item in facts] == ["r1"]

    with sqlite3.connect(path) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == atlas._SCHEMA_VERSION
        indexes = {
            row[0]
            for row in db.execute(
                "SELECT name FROM sqlite_master WHERE type='index'"
            )
        }
    assert {
        "records_kind_time",
        "sources_category_time",
        "entities_active_name",
        "alias_type_entity",
        "records_time",
        "sources_time",
    }.issubset(indexes)

    # Subsequent calls hit the per-file schema cache and skip DDL, sqlite_master, and user_version.
    orig_connect = atlas.sqlite3.connect
    statements = []

    def traced_connect(*cargs, **ckwargs):
        conn = orig_connect(*cargs, **ckwargs)
        conn.set_trace_callback(statements.append)
        return conn

    monkeypatch.setattr(atlas.sqlite3, "connect", traced_connect)
    assert atlas.run(path, "bob", "sources", {"category": "emails"})["items"][0]["id"] == "e1"
    assert not any("CREATE " in sql.upper() for sql in statements)
    assert not any("sqlite_master" in sql.lower() for sql in statements)
    assert not any("PRAGMA user_version" in sql for sql in statements)

    # Clearing the cache falls back to the PRAGMA user_version fast check without DDL.
    statements.clear()
    atlas._INITIALIZED.clear()
    assert atlas.run(path, "bob", "sources", {"category": "emails"})["items"][0]["id"] == "e1"
    assert not any("CREATE " in sql.upper() for sql in statements)
    assert not any("sqlite_master" in sql.lower() for sql in statements)
    assert any("PRAGMA user_version" in sql for sql in statements)


def test_user_version_one_atlas_db_upgrades_to_v2_with_alias_covering_index(tmp_path):
    import sqlite3

    path = tmp_path / "v1_atlas.sqlite"
    v1_schema = """
      CREATE TABLE sources(
        category TEXT NOT NULL, id TEXT NOT NULL, title TEXT NOT NULL, text TEXT NOT NULL,
        url TEXT, occurred_at TEXT NOT NULL, ingested_by TEXT NOT NULL, ingested_at TEXT NOT NULL,
        PRIMARY KEY(category,id));
      CREATE TABLE entities(
        id INTEGER PRIMARY KEY AUTOINCREMENT, type TEXT NOT NULL, name TEXT NOT NULL,
        normalized TEXT NOT NULL, merged_into INTEGER REFERENCES entities(id),
        created_from_category TEXT, created_from_id TEXT,
        UNIQUE(type,normalized));
      CREATE TABLE aliases(
        type TEXT NOT NULL, normalized TEXT NOT NULL, alias TEXT NOT NULL,
        entity_id INTEGER NOT NULL REFERENCES entities(id), PRIMARY KEY(type,normalized));
      CREATE TABLE source_entities(
        category TEXT NOT NULL, source_id TEXT NOT NULL, type TEXT NOT NULL,
        entity_id INTEGER NOT NULL REFERENCES entities(id),
        PRIMARY KEY(category,source_id,type,entity_id),
        FOREIGN KEY(category,source_id) REFERENCES sources(category,id) ON DELETE CASCADE);
      CREATE TABLE records(
        id TEXT PRIMARY KEY, kind TEXT NOT NULL, title TEXT NOT NULL, text TEXT NOT NULL,
        occurred_at TEXT NOT NULL, created_by TEXT NOT NULL,
        source_category TEXT, source_id TEXT,
        FOREIGN KEY(source_category,source_id) REFERENCES sources(category,id) ON DELETE SET NULL);
      CREATE TABLE record_entities(
        record_id TEXT NOT NULL REFERENCES records(id) ON DELETE CASCADE,
        type TEXT NOT NULL, entity_id INTEGER NOT NULL REFERENCES entities(id),
        PRIMARY KEY(record_id,type,entity_id));
      CREATE INDEX alias_entity ON aliases(entity_id);
      CREATE INDEX linked_entity ON source_entities(entity_id,type);
      CREATE INDEX sources_time ON sources(occurred_at);
      CREATE INDEX records_time ON records(occurred_at);
      CREATE INDEX record_linked_entity ON record_entities(entity_id,type);
      CREATE INDEX records_source ON records(source_category,source_id);
      CREATE INDEX entities_created_from ON entities(created_from_category,created_from_id);
      CREATE INDEX records_kind_time ON records(kind, occurred_at DESC, id);
      CREATE INDEX sources_category_time ON sources(category, occurred_at DESC, id);
    """
    with sqlite3.connect(path) as db:
        db.executescript(v1_schema)
        db.execute(
            "INSERT INTO entities(type,name,normalized) VALUES('person','Riley','riley')"
        )
        db.execute("PRAGMA user_version = 1")
        indexes_before = {
            row[0]
            for row in db.execute(
                "SELECT name FROM sqlite_master WHERE type='index'"
            )
        }
    assert "alias_type_entity" not in indexes_before
    assert "entities_active_name" not in indexes_before

    people = atlas.run(path, "bob", "people", {})["items"]
    assert [person["name"] for person in people] == ["Riley"]

    with sqlite3.connect(path) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == atlas._SCHEMA_VERSION
        indexes_after = {
            row[0]
            for row in db.execute(
                "SELECT name FROM sqlite_master WHERE type='index'"
            )
        }
    assert {"alias_type_entity", "entities_active_name"}.issubset(indexes_after)


def test_atlas_migration_rolls_back_cleanly_on_failure(tmp_path, monkeypatch):
    import sqlite3

    path = tmp_path / "broken_atlas.sqlite"
    broken_statements = atlas._SCHEMA_STATEMENTS[:3] + ("INVALID SQL STATEMENT",)
    monkeypatch.setattr(atlas, "_SCHEMA_STATEMENTS", broken_statements)

    with pytest.raises(sqlite3.OperationalError):
        atlas.run(path, "alice", "facts", {})

    with sqlite3.connect(path) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 0
        objects = db.execute(
            "SELECT name FROM sqlite_master WHERE type IN ('table', 'index')"
        ).fetchall()
    assert objects == []


def test_atlas_list_queries_use_composite_and_partial_indexes_without_temp_btree(
    tmp_path,
):
    import sqlite3

    path = tmp_path / "atlas_plans.sqlite"
    atlas.run(
        path,
        "one",
        "ingest",
        {
            "category": "emails",
            "id": "e1",
            "title": "Plan",
            "text": "Need automation",
            "occurred_at": "2026-03-01",
            "people": ["Riley"],
            "projects": ["Atlas"],
        },
    )
    atlas.run(
        path,
        "one",
        "record",
        {
            "kind": "opportunity",
            "title": "Automation opportunity",
            "text": "Automate weekly digest",
            "occurred_at": "2026-03-02",
        },
    )

    queries = [
        (
            "facts_by_kind",
            "SELECT id,kind,title,text,occurred_at,created_by,source_category,source_id "
            "FROM records WHERE kind=? ORDER BY occurred_at DESC,id LIMIT ?",
            ("fact", 50),
            "records_kind_time",
            "records",
        ),
        (
            "opportunities_by_kind",
            "SELECT id,kind,title,text,occurred_at,source_category,source_id "
            "FROM records WHERE kind='opportunity' ORDER BY occurred_at DESC,id LIMIT 1000",
            (),
            "records_kind_time",
            "records",
        ),
        (
            "sources_by_category",
            "SELECT category,id,title,text,url,occurred_at,ingested_by "
            "FROM sources WHERE category=? ORDER BY occurred_at DESC,category,id LIMIT ?",
            ("emails", 50),
            "sources_category_time",
            "sources",
        ),
        (
            "people_active",
            "SELECT id,name FROM entities WHERE type=? AND merged_into IS NULL "
            "ORDER BY name COLLATE NOCASE LIMIT ?",
            ("person", 50),
            "entities_active_name",
            "entities",
        ),
        (
            "projects_active",
            "SELECT id,name FROM entities WHERE type=? AND merged_into IS NULL "
            "ORDER BY name COLLATE NOCASE LIMIT ?",
            ("project", 50),
            "entities_active_name",
            "entities",
        ),
        (
            "aliases_by_type_entity",
            "SELECT entity_id,normalized,alias FROM aliases "
            "WHERE type=? AND entity_id IN (?,?) ORDER BY entity_id,alias COLLATE NOCASE",
            ("person", 1, 2),
            "COVERING INDEX alias_type_entity",
            "aliases",
        ),
        (
            "source_entity_counts",
            "SELECT entity_id,COUNT(*) FROM source_entities "
            "WHERE type=? AND entity_id IN (?,?) GROUP BY entity_id",
            ("person", 1, 2),
            "COVERING INDEX linked_entity",
            "source_entities",
        ),
    ]

    with sqlite3.connect(path) as db:
        for label, sql, params, expected_index, table in queries:
            plan = [
                row[3]
                for row in db.execute(f"EXPLAIN QUERY PLAN {sql}", params).fetchall()
            ]
            joined = " | ".join(plan)
            assert expected_index in joined, f"{label}: {joined}"
            assert "USE TEMP B-TREE" not in joined.upper(), f"{label}: {joined}"
            assert f"SCAN {table}" not in joined, f"{label}: {joined}"
            if label == "aliases_by_type_entity":
                assert "sqlite_autoindex_aliases_1" not in joined, f"{label}: {joined}"


def test_user_version_two_atlas_db_upgrades_to_v3_and_rebuilds_fts(tmp_path):
    import sqlite3

    path = tmp_path / "v2_atlas.sqlite"
    v2_schema = """
      CREATE TABLE sources(
        category TEXT NOT NULL, id TEXT NOT NULL, title TEXT NOT NULL, text TEXT NOT NULL,
        url TEXT, occurred_at TEXT NOT NULL, ingested_by TEXT NOT NULL, ingested_at TEXT NOT NULL,
        PRIMARY KEY(category,id));
      CREATE TABLE entities(
        id INTEGER PRIMARY KEY AUTOINCREMENT, type TEXT NOT NULL, name TEXT NOT NULL,
        normalized TEXT NOT NULL, merged_into INTEGER REFERENCES entities(id),
        created_from_category TEXT, created_from_id TEXT,
        UNIQUE(type,normalized));
      CREATE TABLE aliases(
        type TEXT NOT NULL, normalized TEXT NOT NULL, alias TEXT NOT NULL,
        entity_id INTEGER NOT NULL REFERENCES entities(id), PRIMARY KEY(type,normalized));
      CREATE TABLE source_entities(
        category TEXT NOT NULL, source_id TEXT NOT NULL, type TEXT NOT NULL,
        entity_id INTEGER NOT NULL REFERENCES entities(id),
        PRIMARY KEY(category,source_id,type,entity_id),
        FOREIGN KEY(category,source_id) REFERENCES sources(category,id) ON DELETE CASCADE);
      CREATE TABLE records(
        id TEXT PRIMARY KEY, kind TEXT NOT NULL, title TEXT NOT NULL, text TEXT NOT NULL,
        occurred_at TEXT NOT NULL, created_by TEXT NOT NULL,
        source_category TEXT, source_id TEXT,
        FOREIGN KEY(source_category,source_id) REFERENCES sources(category,id) ON DELETE SET NULL);
      CREATE TABLE record_entities(
        record_id TEXT NOT NULL REFERENCES records(id) ON DELETE CASCADE,
        type TEXT NOT NULL, entity_id INTEGER NOT NULL REFERENCES entities(id),
        PRIMARY KEY(record_id,type,entity_id));
      CREATE INDEX alias_entity ON aliases(entity_id);
      CREATE INDEX alias_type_entity ON aliases(type, entity_id, alias COLLATE NOCASE, normalized);
      CREATE INDEX linked_entity ON source_entities(entity_id,type);
      CREATE INDEX sources_time ON sources(occurred_at);
      CREATE INDEX records_time ON records(occurred_at);
      CREATE INDEX record_linked_entity ON record_entities(entity_id,type);
      CREATE INDEX records_source ON records(source_category,source_id);
      CREATE INDEX entities_created_from ON entities(created_from_category,created_from_id);
      CREATE INDEX records_kind_time ON records(kind, occurred_at DESC, id);
      CREATE INDEX sources_category_time ON sources(category, occurred_at DESC, id);
      CREATE INDEX entities_active_name ON entities(type, name COLLATE NOCASE) WHERE merged_into IS NULL;
    """
    with sqlite3.connect(path) as db:
        db.executescript(v2_schema)
        db.execute(
            "INSERT INTO sources VALUES('documents','old-plan','Legacy roadmap','Plan to automate reporting','https://example.test/old','2024-01-15T00:00:00+00:00','alice','2024-01-15T00:00:00+00:00')"
        )
        db.execute(
            "INSERT INTO records VALUES('rec-1','fact','Migration strategy','Strategy for Atlas rollout','2024-02-01T00:00:00+00:00','alice','documents','old-plan')"
        )
        db.execute("PRAGMA user_version = 2")

    found = atlas.run(path, "bob", "opportunities", {"query": "Legacy roadmap"})["items"]
    assert [item["id"] for item in found] == ["old-plan"]
    assert found[0]["url"] == "https://example.test/old"
    assert found[0]["ingested_by"] == "alice"

    discovered = atlas.run(path, "bob", "opportunities", {"limit": 10})["items"]
    assert {"old-plan", "rec-1"}.issubset({item["id"] for item in discovered})

    with sqlite3.connect(path) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 3
        db.execute("INSERT INTO sources_fts(sources_fts) VALUES('integrity-check')")
        db.execute("INSERT INTO records_fts(records_fts) VALUES('integrity-check')")


def test_opportunities_fts_syncs_on_upsert_and_forget(tmp_path):
    import sqlite3

    path = tmp_path / "atlas_fts_sync.sqlite"
    atlas.run(
        path,
        "one",
        "ingest",
        {
            "category": "documents",
            "id": "doc-1",
            "title": "Alpha_v1 plan",
            "text": "Not or and near tokens work safely.",
            "occurred_at": "2025-01-01",
            "people": ["Riley"],
            "projects": ["Atlas"],
        },
    )
    assert [
        item["id"]
        for item in atlas.run(path, "one", "opportunities", {"query": "alpha_v1"})[
            "items"
        ]
    ] == ["doc-1"]
    assert [
        item["id"]
        for item in atlas.run(
            path, "one", "opportunities", {"query": "not or and near"}
        )["items"]
    ] == ["doc-1"]

    # Upsert updates title/text and refreshes FTS index.
    atlas.run(
        path,
        "one",
        "ingest",
        {
            "category": "documents",
            "id": "doc-1",
            "title": "Beta_v2",
            "text": "roadmap across boundary",
            "occurred_at": "2025-01-01",
            "people": ["Riley"],
            "projects": ["Atlas"],
        },
    )
    assert atlas.run(path, "one", "opportunities", {"query": "alpha_v1"})["items"] == []
    hits = atlas.run(path, "one", "opportunities", {"query": "beta_v2 roadmap"})["items"]
    assert [item["id"] for item in hits] == ["doc-1"]
    # Cross-title/text phrase match ("beta_v2 roadmap") gets +1.0 bonus on top of 2 matched terms + entity bonuses.
    assert hits[0]["score"] >= 3.0

    # Forget removes from FTS index cleanly.
    atlas.run(path, "one", "forget", {"category": "documents", "id": "doc-1"})
    assert atlas.run(path, "one", "opportunities", {"query": "beta_v2"})["items"] == []
    with sqlite3.connect(path) as db:
        db.execute("INSERT INTO sources_fts(sources_fts) VALUES('integrity-check')")
        db.execute("INSERT INTO records_fts(records_fts) VALUES('integrity-check')")


def test_opportunities_uses_fts_without_table_scans_or_winner_reloads(
    tmp_path, monkeypatch
):
    import sqlite3

    path = tmp_path / "atlas_opp_plan.sqlite"
    atlas.run(
        path,
        "one",
        "ingest",
        {
            "category": "documents",
            "id": "s1",
            "title": "Atlas migration plan",
            "text": "Need automation for reporting.",
            "url": "https://example.test/s1",
            "occurred_at": "2024-01-01",
            "people": ["Riley"],
            "projects": ["Atlas"],
        },
    )
    atlas.run(
        path,
        "one",
        "record",
        {
            "id": "r1",
            "kind": "opportunity",
            "title": "Reporting automation",
            "text": "Atlas reporting roadmap proposal.",
            "occurred_at": "2026-03-01",
            "people": ["Morgan"],
            "projects": ["Atlas"],
            "source": {"category": "documents", "id": "s1"},
        },
    )

    with sqlite3.connect(path) as db:
        for sql, table in (
            (
                "SELECT r.id,r.kind,r.title,r.text,r.occurred_at,r.created_by,r.source_category,r.source_id "
                "FROM records_fts f JOIN records r ON r.rowid=f.rowid "
                "WHERE records_fts MATCH ? ORDER BY r.occurred_at DESC,r.id LIMIT 2000",
                "records",
            ),
            (
                "SELECT s.category,s.id,s.title,s.text,s.url,s.occurred_at,s.ingested_by "
                "FROM sources_fts f JOIN sources s ON s.rowid=f.rowid "
                "WHERE sources_fts MATCH ? ORDER BY s.occurred_at DESC,s.category,s.id LIMIT 2000",
                "sources",
            ),
        ):
            plan = [
                row[3]
                for row in db.execute(f"EXPLAIN QUERY PLAN {sql}", ('"plan"',)).fetchall()
            ]
            joined = " | ".join(plan)
            assert f"SCAN {table}" not in joined, joined
            assert "VIRTUAL TABLE INDEX" in joined, joined

    for args in ({}, {"query": "Atlas reporting"}):
        res, selects, ddl = _trace_run(monkeypatch, path, "one", "opportunities", args)
        assert ddl == []
        assert len(res["items"]) == 2
        assert not any("LIKE" in sql.upper() for sql in selects), selects
        # Winners must be hydrated from memory + entities lookup, never re-selecting records/sources by ID.
        assert not any("FROM records WHERE id IN" in sql for sql in selects), selects
        assert not any(
            "FROM sources WHERE (category,id) IN" in sql for sql in selects
        ), selects
        # Verify hydrated fields match exact expected shape.
        by_id = {item["id"]: item for item in res["items"]}
        assert by_id["s1"]["url"] == "https://example.test/s1"
        assert by_id["s1"]["ingested_by"] == "one"
        assert by_id["s1"]["people"] == ["Riley"]
        assert by_id["s1"]["projects"] == ["Atlas"]
        assert by_id["r1"]["recorded_by"] == "one"
        assert by_id["r1"]["source"] == {"category": "documents", "id": "s1"}
        assert by_id["r1"]["people"] == ["Morgan"]
        assert by_id["r1"]["projects"] == ["Atlas"]


def test_run_ingest_batch_items_is_atomic_and_idempotent(tmp_path):
    path = tmp_path / "atlas.sqlite"
    batch = [
        {
            "category": "documents",
            "id": "b1",
            "title": "Plan A",
            "text": "Riley owns Alpha.",
            "occurred_at": "2026-03-01T00:00:00Z",
            "people": ["Riley"],
            "projects": ["Alpha"],
        },
        {
            "category": "emails",
            "id": "b2",
            "title": "Plan B",
            "text": "Morgan owns Beta.",
            "occurred_at": "2026-03-02T00:00:00Z",
            "people": ["Morgan"],
            "projects": ["Beta"],
        },
    ]
    first = atlas.run(path, "operator", "ingest", {"items": batch})
    assert first == {"ingested": 2, "created": 2}
    replay = atlas.run(path, "operator", "ingest", {"items": batch})
    assert replay == {"ingested": 2, "created": 0}
    assert atlas.run(path, "operator", "ingest", {"items": []}) == {
        "ingested": 0,
        "created": 0,
    }

    # Invalid item in a batch rolls back the entire transaction.
    with pytest.raises(ValueError):
        atlas.run(
            path,
            "operator",
            "ingest",
            {
                "items": [
                    {
                        "category": "documents",
                        "id": "b3",
                        "title": "Valid",
                        "text": "Should roll back",
                    },
                    {"category": "documents", "id": "b4"},
                ]
            },
        )
    sources = atlas.run(path, "operator", "sources", {})["items"]
    assert {s["id"] for s in sources} == {"b1", "b2"}

    # Non-list, non-dict items, and oversized batches are rejected.
    with pytest.raises(ValueError):
        atlas.run(path, "operator", "ingest", {"items": "not-a-list"})
    with pytest.raises(ValueError):
        atlas.run(path, "operator", "ingest", {"items": ["not-a-dict"]})
    with pytest.raises(ValueError):
        atlas.run(
            path,
            "operator",
            "ingest",
            {"items": [batch[0]] * (atlas.MAX_INGEST_ITEMS + 1)},
        )


def test_sources_query_fts_prefilter_edge_cases_and_filters(tmp_path):
    path = tmp_path / "atlas_sources_fts.sqlite"
    items = [
        {
            "category": "documents",
            "id": "s1",
            "title": "Alpha_v1 migration plan",
            "text": "Quarterly budget review and reporting automation.",
            "occurred_at": "2026-03-01T10:00:00Z",
            "people": ["Riley"],
            "projects": ["Atlas"],
        },
        {
            "category": "emails",
            "id": "s2",
            "title": "Boolean operators note",
            "text": "Not or and near tokens work safely --- every time.",
            "occurred_at": "2026-03-02T10:00:00Z",
            "people": ["Morgan"],
            "projects": ["Atlas"],
        },
        {
            "category": "emails",
            "id": "s3",
            "title": "Migration follow-up",
            "text": "Discount 50% off for alpha_v1 rollout.",
            "occurred_at": "2026-03-03T10:00:00Z",
            "people": ["Riley"],
            "projects": ["Beta"],
        },
    ]
    atlas.run(path, "one", "ingest", {"items": items})

    def ids(args):
        return [item["id"] for item in atlas.run(path, "one", "sources", args)["items"]]

    # Single-word match (case-insensitive)
    assert ids({"query": "Automation"}) == ["s1"]
    # Multi-word match (order/exactness enforced by LIKE after FTS prefilter)
    assert ids({"query": "migration plan"}) == ["s1"]
    assert ids({"query": "plan migration"}) == []
    # Prefix match on single and final token
    assert ids({"query": "migrat"}) == ["s3", "s1"]
    assert ids({"query": "reporting autom"}) == ["s1"]
    # FTS5 reserved keywords are quoted and never parsed as operators
    assert ids({"query": "and"}) == ["s2", "s1"]
    assert ids({"query": "or"}) == ["s2"]
    assert ids({"query": "not"}) == ["s2"]
    assert ids({"query": "near"}) == ["s2"]
    assert ids({"query": "not or and near"}) == ["s2"]
    # Underscore tokens (unicode61 tokenchars '_')
    assert ids({"query": "alpha_v1"}) == ["s3", "s1"]
    assert ids({"query": "alpha_v"}) == ["s3", "s1"]
    # Punctuation-only query falls back to LIKE without FTS5 syntax error
    assert ids({"query": "---"}) == ["s2"]
    assert ids({"query": "   "}) == []
    # %-wildcard query skips FTS5 and falls back to LIKE
    assert ids({"query": "50% off"}) == ["s3"]
    assert ids({"query": "quarterly%automation"}) == ["s1"]
    # Combined category and person filters with query
    assert ids({"query": "alpha_v1", "category": "documents"}) == ["s1"]
    assert ids({"query": "alpha_v1", "category": "emails"}) == ["s3"]
    assert ids({"query": "migrat", "person": "Riley"}) == ["s3", "s1"]
    assert ids({"query": "migrat", "person": "Morgan"}) == []
    assert ids({"query": "alpha_v1", "category": "emails", "person": "Riley"}) == ["s3"]


def test_sources_query_uses_fts_without_table_scans(tmp_path, monkeypatch):
    import sqlite3

    path = tmp_path / "atlas_sources_plan.sqlite"
    atlas.run(
        path,
        "one",
        "ingest",
        {
            "items": [
                {
                    "category": "documents",
                    "id": "s1",
                    "title": "Atlas migration plan",
                    "text": "Need automation for reporting.",
                    "url": "https://example.test/s1",
                    "occurred_at": "2026-03-01T10:00:00Z",
                    "people": ["Riley"],
                    "projects": ["Atlas"],
                },
                {
                    "category": "emails",
                    "id": "s2",
                    "title": "Weekly sync",
                    "text": "General status --- no special keywords.",
                    "occurred_at": "2026-03-02T10:00:00Z",
                    "people": ["Morgan"],
                    "projects": ["Beta"],
                },
            ]
        },
    )

    with sqlite3.connect(path) as db:
        sql_cases = [
            (
                "SELECT category,id,title,text,url,occurred_at,ingested_by FROM sources "
                "WHERE rowid IN (SELECT rowid FROM sources_fts WHERE sources_fts MATCH ?) "
                "AND (lower(title) LIKE ? OR lower(text) LIKE ?) "
                "ORDER BY occurred_at DESC,category,id LIMIT ?",
                ('"atlas" AND "migrat"*', "%atlas migrat%", "%atlas migrat%", 50),
            ),
            (
                "SELECT category,id,title,text,url,occurred_at,ingested_by FROM sources "
                "WHERE category=? "
                "AND rowid IN (SELECT rowid FROM sources_fts WHERE sources_fts MATCH ?) "
                "AND (lower(title) LIKE ? OR lower(text) LIKE ?) "
                "ORDER BY occurred_at DESC,category,id LIMIT ?",
                ("documents", '"atlas"*', "%atlas%", "%atlas%", 50),
            ),
        ]
        for phase in ("pre-analyze", "post-analyze"):
            if phase == "post-analyze":
                db.executemany(
                    "INSERT INTO sources(category,id,title,text,url,occurred_at,ingested_by,ingested_at) "
                    "VALUES(?,?,?,?,?,?,?,?)",
                    [
                        (
                            "documents" if i % 2 == 0 else "emails",
                            f"filler-{i}",
                            f"Routine update {i}",
                            "Standard weekly status note.",
                            None,
                            f"2026-01-{(i % 28) + 1:02d}T00:00:00+00:00",
                            "one",
                            "2026-01-01T00:00:00+00:00",
                        )
                        for i in range(100)
                    ],
                )
                db.execute("ANALYZE")
            for sql, params in sql_cases:
                plan = [
                    row[3]
                    for row in db.execute(f"EXPLAIN QUERY PLAN {sql}", params).fetchall()
                ]
                joined = " | ".join(plan)
                assert "SCAN sources " not in joined and not joined.startswith(
                    "SCAN sources"
                ), f"{phase}: {joined}"
                assert "sources_fts VIRTUAL TABLE INDEX" in joined, f"{phase}: {joined}"

    # Traced live execution confirms sources_fts prefilter is used for text queries
    res, selects, ddl = _trace_run(
        monkeypatch, path, "one", "sources", {"query": "Atlas migrat"}
    )
    assert ddl == []
    assert [item["id"] for item in res["items"]] == ["s1"]
    assert any("sources_fts MATCH" in sql for sql in selects), selects
    assert res["items"][0]["url"] == "https://example.test/s1"
    assert res["items"][0]["people"] == ["Riley"]
    assert res["items"][0]["projects"] == ["Atlas"]

    # Punctuation-only and %-wildcard queries fall back safely without sources_fts MATCH
    for fallback_query, expected_ids in (("---", ["s2"]), ("atlas%plan", ["s1"])):
        res, selects, ddl = _trace_run(
            monkeypatch, path, "one", "sources", {"query": fallback_query}
        )
        assert ddl == []
        assert [item["id"] for item in res["items"]] == expected_ids
        assert not any("sources_fts MATCH" in sql for sql in selects), selects




