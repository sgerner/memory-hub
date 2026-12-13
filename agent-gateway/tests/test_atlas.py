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
