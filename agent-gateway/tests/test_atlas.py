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
