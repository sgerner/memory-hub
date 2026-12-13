import pytest

import atlas
import chronicle


def _path_with_source(tmp_path):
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
    return path


def _assert_owner(path, value, valid_from, actor="one", **extra):
    args = {
        "subject": "Atlas",
        "predicate": "owner",
        "value": value,
        "valid_from": valid_from,
        "source": {"category": "emails", "id": "e1"},
    }
    args.update(extra)
    return chronicle.run(path, actor, "assert", args)


def test_assert_requires_evidence(tmp_path):
    path = _path_with_source(tmp_path)
    with pytest.raises(ValueError, match="evidence is required"):
        chronicle.run(
            path,
            "one",
            "assert",
            {"subject": "Atlas", "predicate": "owner", "value": "Riley"},
        )
    with pytest.raises(ValueError, match="source not found"):
        chronicle.run(
            path,
            "one",
            "assert",
            {
                "subject": "Atlas",
                "predicate": "owner",
                "value": "Riley",
                "source": {"category": "emails", "id": "missing"},
            },
        )
    with pytest.raises(ValueError, match="both category and id"):
        chronicle.run(
            path,
            "one",
            "assert",
            {
                "subject": "Atlas",
                "predicate": "owner",
                "value": "Riley",
                "category": "emails",
            },
        )
    inline = chronicle.run(
        path,
        "one",
        "assert",
        {
            "subject": "Atlas",
            "predicate": "owner",
            "value": "Riley",
            "valid_from": "2026-03-01",
            "evidence": "Email from Riley on 2026-02-01",
        },
    )
    assert inline["created"] is True
    assert inline["evidence"]["text"] == "Email from Riley on 2026-02-01"
    assert inline["source"] is None


def test_supersession_closes_previous_and_traces_it(tmp_path):
    path = _path_with_source(tmp_path)
    first = _assert_owner(path, "Riley", "2026-03-01")
    assert first["created"] is True
    assert first["conflict"] is False
    assert first["supersedes"] is None
    assert first["previous"] is None

    second = _assert_owner(path, "Morgan", "2026-05-01", actor="two")
    assert second["created"] is True
    assert second["conflict"] is True
    assert second["supersedes"] == first["id"]
    assert second["previous_id"] == first["id"]
    assert second["previous"]["value"] == "Riley"
    assert second["fact_id"] == first["fact_id"]
    assert second["id"] != first["id"]


def test_asof_returns_value_valid_at_time(tmp_path):
    path = _path_with_source(tmp_path)
    _assert_owner(path, "Riley", "2026-03-01")
    _assert_owner(path, "Morgan", "2026-05-01")

    before = chronicle.run(
        path, "two", "asof",
        {"subject": "Atlas", "predicate": "owner", "at": "2026-01-01"},
    )
    assert before["item"] is None
    assert before["items"] == []

    during = chronicle.run(
        path, "two", "asof",
        {"subject": "Atlas", "predicate": "owner", "at": "2026-04-01"},
    )
    assert during["item"]["value"] == "Riley"
    assert during["value"] == "Riley"
    assert during["items"][0]["id"] == during["item"]["id"]

    after = chronicle.run(
        path, "two", "asof",
        {"subject": "Atlas", "predicate": "owner", "at": 1780000000},
    )
    assert after["item"]["value"] == "Morgan"

    current = chronicle.run(
        path, "two", "asof", {"subject": "Atlas", "predicate": "owner"}
    )
    assert current["item"]["value"] == "Morgan"


def test_history_returns_full_chain_in_valid_order(tmp_path):
    path = _path_with_source(tmp_path)
    first = _assert_owner(path, "Riley", "2026-03-01")
    _assert_owner(path, "Morgan", "2026-05-01")

    result = chronicle.run(
        path, "one", "history", {"subject": "Atlas", "predicate": "owner"}
    )
    items = result["items"]
    assert [item["value"] for item in items] == ["Riley", "Morgan"]
    assert items[0]["id"] == first["id"]
    assert items[0]["supersedes"] is None
    assert items[0]["superseded_by"] == items[1]["id"]
    assert items[0]["valid_to"] == items[1]["valid_from"]
    assert items[0]["current"] is False
    assert items[1]["supersedes"] == items[0]["id"]
    assert items[1]["previous_id"] == items[0]["id"]
    assert items[1]["superseded_by"] is None
    assert items[1]["current"] is True
    assert result["current"]["value"] == "Morgan"
    assert result["fact_id"] == first["fact_id"]

    by_id = chronicle.run(path, "one", "history", {"fact_id": first["fact_id"]})
    assert [item["value"] for item in by_id["items"]] == ["Riley", "Morgan"]


def test_replay_is_idempotent(tmp_path):
    path = _path_with_source(tmp_path)
    first = _assert_owner(path, "Riley", "2026-03-01")
    replay = _assert_owner(path, "Riley", "2026-03-01", actor="two")
    assert replay["created"] is False
    assert replay["id"] == first["id"]
    history = chronicle.run(
        path, "one", "history", {"subject": "Atlas", "predicate": "owner"}
    )
    assert len(history["items"]) == 1


def test_same_instant_correction_supersedes(tmp_path):
    path = _path_with_source(tmp_path)
    _assert_owner(path, "Riley", "2026-03-01")
    corrected = _assert_owner(path, "R. Smith", "2026-03-01")
    assert corrected["created"] is True
    assert corrected["conflict"] is True
    at = chronicle.run(
        path, "one", "asof",
        {"subject": "Atlas", "predicate": "owner", "at": "2026-03-01"},
    )
    assert at["item"]["value"] == "R. Smith"
    history = chronicle.run(
        path, "one", "history", {"subject": "Atlas", "predicate": "owner"}
    )
    assert [item["value"] for item in history["items"]] == ["Riley", "R. Smith"]


def test_out_of_order_assertion_splices_interval(tmp_path):
    path = _path_with_source(tmp_path)
    _assert_owner(path, "Morgan", "2026-05-01")
    _assert_owner(path, "Riley", "2026-03-01")
    april = chronicle.run(
        path, "one", "asof",
        {"subject": "Atlas", "predicate": "owner", "at": "2026-04-01"},
    )
    june = chronicle.run(
        path, "one", "asof",
        {"subject": "Atlas", "predicate": "owner", "at": "2026-06-01"},
    )
    assert april["item"]["value"] == "Riley"
    assert june["item"]["value"] == "Morgan"
    history = chronicle.run(
        path, "one", "history", {"subject": "Atlas", "predicate": "owner"}
    )
    assert [item["value"] for item in history["items"]] == ["Riley", "Morgan"]


def test_independent_facts_do_not_supersede(tmp_path):
    path = _path_with_source(tmp_path)
    _assert_owner(path, "Riley", "2026-03-01")
    chronicle.run(
        path,
        "one",
        "assert",
        {
            "subject": "Atlas",
            "predicate": "budget",
            "value": "120k",
            "valid_from": "2026-04-01",
            "evidence_text": "Approved budget memo",
        },
    )
    owner = chronicle.run(
        path, "one", "history", {"subject": "Atlas", "predicate": "owner"}
    )
    budget = chronicle.run(
        path, "one", "history", {"subject": "Atlas", "predicate": "budget"}
    )
    assert len(owner["items"]) == 1
    assert len(budget["items"]) == 1
    assert owner["items"][0]["fact_id"] != budget["items"][0]["fact_id"]
    everything = chronicle.run(
        path, "one", "asof", {"at": "2026-06-01", "subject": "Atlas"}
    )
    assert {item["predicate"] for item in everything["items"]} == {"owner", "budget"}


def test_explicit_fact_id_and_supersedes_trace(tmp_path):
    path = _path_with_source(tmp_path)
    first = chronicle.run(
        path,
        "one",
        "assert",
        {
            "fact_id": "atlas-owner",
            "subject": "Atlas",
            "predicate": "owner",
            "value": "Riley",
            "valid_from": "2026-03-01",
            "category": "emails",
            "source_id": "e1",
        },
    )
    assert first["fact_id"] == "atlas-owner"
    second = chronicle.run(
        path,
        "one",
        "assert",
        {
            "fact_id": "atlas-owner",
            "value": "Morgan",
            "valid_from": "2026-05-01",
            "supersedes": first["id"],
            "evidence_text": "Handoff note",
        },
    )
    assert second["created"] is True
    assert second["supersedes"] == first["id"]
    assert second["predicate"] == "owner"
    assert second["subject"] == "Atlas"
    history = chronicle.run(path, "one", "history", {"fact_id": "atlas-owner"})
    assert [item["value"] for item in history["items"]] == ["Riley", "Morgan"]


def test_assertions_are_atlas_records_in_same_database(tmp_path):
    path = _path_with_source(tmp_path)
    chronicle.run(
        path,
        "one",
        "assert",
        {
            "title": "Rollout owner",
            "text": "Riley",
            "occurred_at": "2026-03-04",
            "source": {"category": "emails", "id": "e1"},
            "people": ["Morgan"],
            "projects": ["Atlas"],
        },
    )
    facts = atlas.run(path, "two", "facts", {"kind": "fact"})["items"]
    assert [(item["title"], item["text"]) for item in facts] == [
        ("Rollout owner", "Riley")
    ]
    assert facts[0]["people"] == ["Morgan"]
    asof = chronicle.run(
        path, "two", "asof", {"person": "Morgan", "title": "Rollout owner",
                              "at": "2026-03-05"}
    )
    assert asof["item"]["value"] == "Riley"


def test_validation_errors(tmp_path):
    path = _path_with_source(tmp_path)
    with pytest.raises(ValueError, match="Unknown Chronicle action"):
        chronicle.run(path, "one", "delete", {})
    with pytest.raises(ValueError, match="predicate is required"):
        chronicle.run(
            path, "one", "assert",
            {"value": "Riley", "evidence_text": "note"},
        )
    with pytest.raises(ValueError, match="value is required"):
        chronicle.run(
            path, "one", "assert",
            {"predicate": "owner", "evidence_text": "note"},
        )
    with pytest.raises(ValueError, match="ISO date or epoch timestamp"):
        chronicle.run(
            path, "one", "assert",
            {
                "predicate": "owner",
                "value": "Riley",
                "evidence_text": "note",
                "valid_from": "not-a-date",
            },
        )
    with pytest.raises(ValueError, match="previous assertion not found"):
        chronicle.run(
            path, "one", "assert",
            {
                "predicate": "owner",
                "value": "Riley",
                "evidence_text": "note",
                "supersedes": "assert-missing",
            },
        )


def test_forget_removes_chronicle_history(tmp_path):
    path = _path_with_source(tmp_path)
    _assert_owner(path, "Riley", "2026-03-01")
    atlas.run(path, "two", "forget", {"category": "emails", "id": "e1"})
    history = chronicle.run(
        path, "one", "history", {"subject": "Atlas", "predicate": "owner"}
    )
    assert history["items"] == []
    assert history["current"] is None


def test_forget_latest_reopens_previous_version(tmp_path):
    path = _path_with_source(tmp_path)
    _assert_owner(path, "Riley", "2026-01-01", source=None, evidence_text="Original minutes")
    _assert_owner(path, "Alex", "2026-02-01")
    atlas.run(path, "two", "forget", {"category":"emails","id":"e1"})
    result = chronicle.run(path,"one","history",{"subject":"Atlas","predicate":"owner"})
    assert len(result["items"]) == 1 and result["items"][0]["valid_to"] is None
