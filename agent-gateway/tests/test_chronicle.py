import json
import sqlite3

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


def _seed_slots(path, count, subject="Atlas"):
    atlas.run(
        path,
        "one",
        "ingest",
        {
            "category": "emails",
            "id": "e1",
            "title": "Seed",
            "text": "Seed text",
            "occurred_at": "2026-01-01",
            "people": ["Riley"],
            "projects": [subject],
        },
    )
    with sqlite3.connect(path) as db:
        db.execute("PRAGMA foreign_keys=ON")
        chronicle._schema(db)
        ev = json.dumps(
            {
                "source": {"category": "emails", "id": "e1"},
                "text": None,
                "references": [{"category": "emails", "id": "e1"}],
            }
        )
        subj_norm = chronicle._norm(subject)
        for i in range(count):
            pred = f"metric_{i:04d}"
            fid = f"fact-{i:04d}"
            fkey = f"{subj_norm}|{pred}"
            a1 = f"assert-{i:04d}-1"
            a2 = f"assert-{i:04d}-2"
            vf1 = f"2026-01-01T{i // 3600:02d}:{(i // 60) % 60:02d}:{i % 60:02d}+00:00"
            vf2 = f"2026-02-01T{i // 3600:02d}:{(i // 60) % 60:02d}:{i % 60:02d}+00:00"
            db.execute(
                "INSERT INTO records(id,kind,title,text,occurred_at,created_by,source_category,source_id) "
                "VALUES(?,?,?,?,?,?,?,?)",
                (a1, "fact", pred, "v1", vf1, "one", "emails", "e1"),
            )
            db.execute(
                "INSERT INTO records(id,kind,title,text,occurred_at,created_by,source_category,source_id) "
                "VALUES(?,?,?,?,?,?,?,?)",
                (a2, "fact", pred, "v2", vf2, "one", "emails", "e1"),
            )
            db.execute(
                "INSERT INTO chronicle_assertions("
                "assertion_id,fact_id,fact_key,subject,subject_norm,subject_type,"
                "predicate,predicate_norm,kind,value_json,text,valid_from,valid_to,"
                "explicit_valid_to,recorded_at,recorded_by,supersedes,conflict,evidence_json"
                ") VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    a1, fid, fkey, subject, subj_norm, "project",
                    pred, pred, "fact", '"v1"', "v1", vf1, vf2,
                    None, vf1, "one", None, 0, ev,
                ),
            )
            db.execute(
                "INSERT INTO chronicle_assertions("
                "assertion_id,fact_id,fact_key,subject,subject_norm,subject_type,"
                "predicate,predicate_norm,kind,value_json,text,valid_from,valid_to,"
                "explicit_valid_to,recorded_at,recorded_by,supersedes,conflict,evidence_json"
                ") VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    a2, fid, fkey, subject, subj_norm, "project",
                    pred, pred, "fact", '"v2"', "v2", vf2, None,
                    None, vf2, "one", a1, 1, ev,
                ),
            )


def _count_selects(monkeypatch, fn):
    selects = []
    orig_connect = sqlite3.connect

    def traced_connect(*args, **kwargs):
        conn = orig_connect(*args, **kwargs)

        def trace(sql):
            if sql.lstrip().upper().startswith("SELECT"):
                selects.append(sql)

        conn.set_trace_callback(trace)
        return conn

    monkeypatch.setattr(sqlite3, "connect", traced_connect)
    result = fn()
    return result, len(selects)


def test_asof_and_history_select_counts_are_constant_and_bounded(tmp_path, monkeypatch):
    small = tmp_path / "small.sqlite"
    large = tmp_path / "large.sqlite"
    _seed_slots(small, 20)
    _seed_slots(large, 120)

    for action, args in (
        ("asof", {"limit": 10}),
        ("asof", {"subject": "Atlas", "limit": 10}),
        ("history", {"subject": "Atlas", "limit": 10}),
        ("history", {"limit": 10}),
    ):
        res_small, count_small = _count_selects(
            monkeypatch, lambda: chronicle.run(small, "one", action, args)
        )
        res_large, count_large = _count_selects(
            monkeypatch, lambda: chronicle.run(large, "one", action, args)
        )
        assert len(res_small["items"]) == 10
        assert len(res_large["items"]) == 10
        assert count_small == count_large
        assert count_large <= 6

    for args in (
        {"limit": 10},
        {"at": "2026-01-15T00:00:00+00:00", "limit": 10},
        {"known_at": "2026-01-15T00:00:00+00:00", "limit": 10},
        {
            "at": "2026-01-15T00:00:00+00:00",
            "known_at": "2026-02-15T00:00:00+00:00",
            "limit": 10,
        },
    ):
        traced = []
        orig_connect = sqlite3.connect

        def traced_connect(*c_args, **c_kwargs):
            conn = orig_connect(*c_args, **c_kwargs)

            def trace(sql):
                if "FROM chronicle_assertions a" in sql:
                    traced.append(sql)

            conn.set_trace_callback(trace)
            return conn

        monkeypatch.setattr(sqlite3, "connect", traced_connect)
        chronicle.run(large, "one", "asof", args)
        monkeypatch.setattr(sqlite3, "connect", orig_connect)
        assert len(traced) == 1
        with sqlite3.connect(large) as db:
            plan = [
                row[3]
                for row in db.execute(f"EXPLAIN QUERY PLAN {traced[0]}")
            ]
        assert any("chronicle_asof_order" in step for step in plan), (args, plan)
        assert not any("TEMP B-TREE" in step.upper() for step in plan), (args, plan)


def test_unfiltered_asof_matches_filtered_across_all_modes(tmp_path):
    path = _path_with_source(tmp_path)

    # Same-instant correction + later supersession on Atlas / owner.
    _assert_owner(
        path,
        "Riley",
        "2026-01-01T00:00:00+00:00",
        recorded_at="2026-01-02T00:00:00+00:00",
    )
    _assert_owner(
        path,
        "R. Smith",
        "2026-01-01T00:00:00+00:00",
        recorded_at="2026-01-05T00:00:00+00:00",
    )
    _assert_owner(
        path,
        "Morgan",
        "2026-03-01T00:00:00+00:00",
        recorded_at="2026-03-02T00:00:00+00:00",
    )

    # Backdated assertion recorded after known_at while a later-valid assertion was recorded earlier.
    budget_v1 = chronicle.run(
        path,
        "one",
        "assert",
        {
            "subject": "Atlas",
            "predicate": "budget",
            "value": "100k",
            "valid_from": "2026-01-01T00:00:00+00:00",
            "recorded_at": "2026-01-02T00:00:00+00:00",
            "evidence_text": "Initial budget",
        },
    )
    budget_v2 = chronicle.run(
        path,
        "one",
        "assert",
        {
            "subject": "Atlas",
            "predicate": "budget",
            "value": "200k",
            "valid_from": "2026-03-01T00:00:00+00:00",
            "recorded_at": "2026-03-02T00:00:00+00:00",
            "evidence_text": "Q2 budget",
        },
    )
    chronicle.run(
        path,
        "one",
        "assert",
        {
            "subject": "Atlas",
            "predicate": "budget",
            "value": "150k",
            "valid_from": "2026-02-01T00:00:00+00:00",
            "recorded_at": "2026-05-01T00:00:00+00:00",
            "evidence_text": "Backdated Feb adjustment",
        },
    )

    # explicit_valid_to creating a gap and an expired latest version.
    chronicle.run(
        path,
        "one",
        "assert",
        {
            "subject": "Beacon",
            "predicate": "status",
            "value": "alpha",
            "valid_from": "2026-01-01T00:00:00+00:00",
            "valid_to": "2026-02-01T00:00:00+00:00",
            "recorded_at": "2026-01-02T00:00:00+00:00",
            "evidence_text": "Alpha window",
        },
    )
    chronicle.run(
        path,
        "one",
        "assert",
        {
            "subject": "Beacon",
            "predicate": "status",
            "value": "beta",
            "valid_from": "2026-03-01T00:00:00+00:00",
            "valid_to": "2026-04-01T00:00:00+00:00",
            "recorded_at": "2026-03-02T00:00:00+00:00",
            "evidence_text": "Beta window",
        },
    )

    # Late-recorded slot invisible to earlier known_at queries.
    chronicle.run(
        path,
        "one",
        "assert",
        {
            "subject": "Cobalt",
            "predicate": "phase",
            "value": "launch",
            "valid_from": "2026-01-01T00:00:00+00:00",
            "recorded_at": "2026-06-01T00:00:00+00:00",
            "evidence_text": "Launch memo",
        },
    )

    subjects = ("Atlas", "Beacon", "Cobalt")

    def filtered_expected(base_args):
        limit = base_args.get("limit", 50)
        combined = []
        for subject in subjects:
            res = chronicle.run(
                path, "one", "asof", {**base_args, "subject": subject, "limit": 100}
            )
            combined.extend(res["items"])
        combined.sort(
            key=lambda item: (
                chronicle._norm(item["subject"]),
                chronicle._norm(item["predicate"]),
                item["valid_from"],
                item["id"],
            )
        )
        return combined[:limit]

    query_cases = (
        {},
        {"limit": 1},
        {"limit": 2},
        {"at": "2026-01-01T00:00:00+00:00"},
        {"at": "2026-01-15T00:00:00+00:00"},
        {"at": "2026-02-15T00:00:00+00:00"},
        {"at": "2026-03-15T00:00:00+00:00"},
        {"at": "2026-04-15T00:00:00+00:00"},
        {"known_at": "2026-01-03T00:00:00+00:00"},
        {"known_at": "2026-02-01T00:00:00+00:00"},
        {"known_at": "2026-04-01T00:00:00+00:00"},
        {"known_at": "2026-06-15T00:00:00+00:00"},
        {
            "at": "2026-01-01T00:00:00+00:00",
            "known_at": "2026-01-03T00:00:00+00:00",
        },
        {
            "at": "2026-01-15T00:00:00+00:00",
            "known_at": "2026-02-01T00:00:00+00:00",
        },
        {
            "at": "2026-01-15T00:00:00+00:00",
            "known_at": "2026-04-01T00:00:00+00:00",
        },
        {
            "at": "2026-02-15T00:00:00+00:00",
            "known_at": "2026-06-15T00:00:00+00:00",
        },
        {
            "at": "2026-01-15T00:00:00+00:00",
            "known_at": "2026-04-01T00:00:00+00:00",
            "limit": 1,
        },
    )

    for args in query_cases:
        unfiltered = chronicle.run(path, "one", "asof", args)
        expected = filtered_expected(args)
        assert unfiltered["items"] == expected, args
        expected_single = expected[0] if len(expected) == 1 else None
        assert unfiltered["item"] == expected_single, args

    # Explicitly verify backdated assertion recorded after known_at does not break superseded_by.
    backdated_check = chronicle.run(
        path,
        "one",
        "asof",
        {
            "at": "2026-01-15T00:00:00+00:00",
            "known_at": "2026-04-01T00:00:00+00:00",
        },
    )
    budget_item = next(
        item for item in backdated_check["items"] if item["predicate"] == "budget"
    )
    assert budget_item["id"] == budget_v1["id"]
    assert budget_item["superseded_by"] == budget_v2["id"]
    assert budget_item["current"] is False


def test_schema_migration_adds_asof_order_index_without_orphan_repair(
    tmp_path, monkeypatch
):
    path = _path_with_source(tmp_path)
    _assert_owner(path, "Riley", "2026-03-01")

    with sqlite3.connect(path) as db:
        db.execute("DROP INDEX chronicle_asof_order")
    chronicle._INITIALIZED.clear()

    def fail_orphan_repair(_db):
        raise AssertionError("_full_orphan_repair should not run")

    monkeypatch.setattr(chronicle, "_full_orphan_repair", fail_orphan_repair)
    res = chronicle.run(path, "one", "asof", {"limit": 5})
    assert len(res["items"]) == 1

    with sqlite3.connect(path) as db:
        indexes = {
            row[0]
            for row in db.execute(
                "SELECT name FROM sqlite_master WHERE type='index'"
            )
        }
    assert "chronicle_asof_order" in indexes


def test_asof_known_at_respects_recorded_at_visibility(tmp_path):
    path = _path_with_source(tmp_path)
    first = _assert_owner(
        path,
        "Riley",
        "2026-03-01",
        recorded_at="2026-03-02T00:00:00+00:00",
    )
    second = _assert_owner(
        path,
        "Morgan",
        "2026-05-01",
        recorded_at="2026-05-02T00:00:00+00:00",
    )

    early_known = chronicle.run(
        path,
        "one",
        "asof",
        {
            "subject": "Atlas",
            "predicate": "owner",
            "known_at": "2026-04-01T00:00:00+00:00",
        },
    )
    assert early_known["item"]["id"] == first["id"]
    assert early_known["item"]["value"] == "Riley"
    assert early_known["item"]["current"] is True
    assert early_known["item"]["superseded_by"] is None

    late_known = chronicle.run(
        path,
        "one",
        "asof",
        {
            "subject": "Atlas",
            "predicate": "owner",
            "at": "2026-04-01T00:00:00+00:00",
            "known_at": "2026-06-01T00:00:00+00:00",
        },
    )
    assert late_known["item"]["id"] == first["id"]
    assert late_known["item"]["current"] is False
    assert late_known["item"]["superseded_by"] == second["id"]


def test_single_slot_history_with_limit_1_populates_current_from_chain_end(tmp_path):
    path = _path_with_source(tmp_path)
    first = _assert_owner(path, "Riley", "2026-03-01", people=["Riley"])
    second = _assert_owner(path, "Morgan", "2026-05-01", people=["Morgan"])
    third = _assert_owner(path, "Taylor", "2026-07-01", people=["Taylor"], projects=["Atlas"])

    result = chronicle.run(
        path,
        "one",
        "history",
        {"subject": "Atlas", "predicate": "owner", "limit": 1},
    )
    assert result["count"] == 1
    assert len(result["items"]) == 1
    assert result["items"][0]["id"] == first["id"]
    assert result["items"][0]["value"] == "Riley"
    assert result["items"][0]["superseded_by"] == second["id"]
    assert result["items"][0]["current"] is False
    assert result["items"][0]["people"] == ["Riley"]

    assert result["current"] is not None
    assert result["current"]["id"] == third["id"]
    assert result["current"]["value"] == "Taylor"
    assert result["current"]["current"] is True
    assert result["current"]["superseded_by"] is None
    assert result["current"]["people"] == ["Taylor"]
    assert result["current"]["projects"] == ["Atlas"]
    assert result["fact_id"] == first["fact_id"]
    assert result["fact_key"] == first["fact_key"]


def test_forget_triggers_dirty_slot_repair_and_clears_dirty_table(tmp_path):
    path = _path_with_source(tmp_path)
    first = _assert_owner(
        path, "Riley", "2026-01-01", source=None, evidence_text="Original minutes"
    )
    _assert_owner(path, "Alex", "2026-02-01")

    atlas.run(path, "two", "forget", {"category": "emails", "id": "e1"})

    with sqlite3.connect(path) as db:
        dirty_before = [
            r[0] for r in db.execute("SELECT fact_id FROM chronicle_dirty_slots")
        ]
    assert dirty_before == [first["fact_id"]]

    result = chronicle.run(
        path, "one", "history", {"subject": "Atlas", "predicate": "owner"}
    )
    assert len(result["items"]) == 1
    assert result["items"][0]["id"] == first["id"]
    assert result["items"][0]["valid_to"] is None
    assert result["items"][0]["current"] is True

    with sqlite3.connect(path) as db:
        dirty_after = [
            r[0] for r in db.execute("SELECT fact_id FROM chronicle_dirty_slots")
        ]
    assert dirty_after == []


def test_schema_migration_runs_initial_orphan_scan(tmp_path):
    path = _path_with_source(tmp_path)
    first = _assert_owner(
        path, "Riley", "2026-01-01", source=None, evidence_text="Original minutes"
    )
    second = _assert_owner(path, "Alex", "2026-02-01")

    # Simulate a legacy database before chronicle_dirty_slots/triggers existed,
    # with an already-deleted second assertion leaving first.valid_to stale.
    with sqlite3.connect(path) as db:
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("DROP TRIGGER chronicle_records_before_delete")
        db.execute("DROP TRIGGER chronicle_assertions_after_delete")
        db.execute("DROP TABLE chronicle_dirty_slots")
        db.execute("DELETE FROM records WHERE id=?", (second["id"],))
    chronicle._INITIALIZED.clear()

    result = chronicle.run(
        path, "one", "history", {"subject": "Atlas", "predicate": "owner"}
    )
    assert len(result["items"]) == 1
    assert result["items"][0]["id"] == first["id"]
    assert result["items"][0]["valid_to"] is None
    assert result["items"][0]["current"] is True


def _seed_single_slot_chain(path, count, subject="Beacon", predicate="status"):
    atlas.run(
        path,
        "one",
        "ingest",
        {
            "category": "emails",
            "id": "e1",
            "title": "Chain plan",
            "text": "Seed chain source.",
            "occurred_at": "2026-01-01",
            "people": ["Riley"],
            "projects": [subject],
        },
    )
    with sqlite3.connect(path) as db:
        db.execute("PRAGMA foreign_keys=ON")
        chronicle._schema(db)
        ev = json.dumps(
            {
                "source": {"category": "emails", "id": "e1"},
                "text": None,
                "references": [{"category": "emails", "id": "e1"}],
            }
        )
        subj_norm = chronicle._norm(subject)
        pred_norm = chronicle._norm(predicate)
        fid = f"fact-{subj_norm}-{pred_norm}"
        fkey = f"{subj_norm}|{pred_norm}"
        for i in range(count):
            aid = f"chain-{i:04d}"
            prev_id = f"chain-{i - 1:04d}" if i > 0 else None
            vf = f"2026-01-01T{i // 3600:02d}:{(i // 60) % 60:02d}:{i % 60:02d}+00:00"
            vt = (
                f"2026-01-01T{(i + 1) // 3600:02d}:{((i + 1) // 60) % 60:02d}:{(i + 1) % 60:02d}+00:00"
                if i + 1 < count
                else None
            )
            val = f"v{i:04d}"
            db.execute(
                "INSERT INTO records(id,kind,title,text,occurred_at,created_by,source_category,source_id) "
                "VALUES(?,?,?,?,?,?,?,?)",
                (aid, "fact", predicate, val, vf, "one", "emails", "e1"),
            )
            db.execute(
                "INSERT INTO chronicle_assertions("
                "assertion_id,fact_id,fact_key,subject,subject_norm,subject_type,"
                "predicate,predicate_norm,kind,value_json,text,valid_from,valid_to,"
                "explicit_valid_to,recorded_at,recorded_by,supersedes,conflict,evidence_json"
                ") VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    aid, fid, fkey, subject, subj_norm, "project",
                    predicate, pred_norm, "fact", json.dumps(val), val, vf, vt,
                    None, vf, "one", prev_id, int(i > 0), ev,
                ),
            )
    return fid, fkey


def test_chunked_in_clauses_handle_over_900_slots(tmp_path):
    path = tmp_path / "many.sqlite"
    _seed_slots(path, 950)
    # Add a slot in the second _SQL_CHUNK (>900) whose predicate sorts before metric_0000
    # to verify cross-chunk merge-slicing preserves global ordering.
    early = chronicle.run(
        path,
        "one",
        "assert",
        {
            "subject": "Atlas",
            "predicate": "aaa_first",
            "value": "top",
            "valid_from": "2026-01-01T00:00:00+00:00",
            "source": {"category": "emails", "id": "e1"},
        },
    )

    history = chronicle.run(path, "one", "history", {"subject": "Atlas"})
    assert history["count"] == 50
    assert len(history["items"]) == 50
    assert history["items"][0]["id"] == early["id"]
    assert history["items"][0]["predicate"] == "aaa_first"
    assert history["current"] is None

    history_max = chronicle.run(path, "one", "history", {"subject": "Atlas", "limit": 100})
    assert history_max["count"] == 100
    assert len(history_max["items"]) == 100
    assert history_max["items"][0]["id"] == early["id"]

    asof = chronicle.run(path, "one", "asof", {"subject": "Atlas", "limit": 100})
    assert len(asof["items"]) == 100
    assert asof["items"][0]["id"] == early["id"]


def test_filtered_history_caps_multi_slot_and_preserves_single_slot_full_chain(tmp_path):
    multi_path = tmp_path / "multi.sqlite"
    _seed_slots(multi_path, 60)

    default_capped = chronicle.run(multi_path, "one", "history", {"subject": "Atlas"})
    assert default_capped["count"] == 50
    assert len(default_capped["items"]) == 50
    assert default_capped["current"] is None
    assert default_capped["fact_id"] is None

    explicit_max = chronicle.run(
        multi_path, "one", "history", {"subject": "Atlas", "limit": 150}
    )
    assert explicit_max["count"] == 100
    assert len(explicit_max["items"]) == 100

    empty = chronicle.run(multi_path, "one", "history", {"subject": "Nonexistent"})
    assert empty == {
        "items": [],
        "count": 0,
        "fact_id": None,
        "fact_key": None,
        "current": None,
        "item": None,
    }

    single_path = tmp_path / "single.sqlite"
    fid, fkey = _seed_single_slot_chain(single_path, 120)

    full = chronicle.run(
        single_path, "one", "history", {"subject": "Beacon", "predicate": "status"}
    )
    assert full["count"] == 120
    assert len(full["items"]) == 120
    assert full["fact_id"] == fid
    assert full["fact_key"] == fkey
    assert full["items"][0]["id"] == "chain-0000"
    assert full["items"][0]["superseded_by"] == "chain-0001"
    assert full["items"][0]["current"] is False
    assert full["items"][-1]["id"] == "chain-0119"
    assert full["items"][-1]["superseded_by"] is None
    assert full["items"][-1]["current"] is True
    assert full["current"] == full["items"][-1]

    null_limit = chronicle.run(
        single_path,
        "one",
        "history",
        {"subject": "Beacon", "predicate": "status", "limit": None},
    )
    assert null_limit["count"] == 120

    bounded = chronicle.run(
        single_path,
        "one",
        "history",
        {"subject": "Beacon", "predicate": "status", "limit": 5},
    )
    assert bounded["count"] == 5
    assert [item["id"] for item in bounded["items"]] == [f"chain-{i:04d}" for i in range(5)]
    assert [item["superseded_by"] for item in bounded["items"]] == [
        f"chain-{i + 1:04d}" for i in range(5)
    ]
    assert all(item["current"] is False for item in bounded["items"])
    assert bounded["current"]["id"] == "chain-0119"
    assert bounded["current"]["value"] == "v0119"
    assert bounded["current"]["current"] is True
    assert bounded["current"]["superseded_by"] is None
    assert bounded["fact_id"] == fid
    assert bounded["fact_key"] == fkey


def test_filtered_history_select_counts_and_linear_hydration(tmp_path, monkeypatch):
    small_multi = tmp_path / "small_multi.sqlite"
    large_multi = tmp_path / "large_multi.sqlite"
    _seed_slots(small_multi, 30)
    _seed_slots(large_multi, 120)

    res_sm, cnt_sm = _count_selects(
        monkeypatch, lambda: chronicle.run(small_multi, "one", "history", {"subject": "Atlas"})
    )
    res_lg, cnt_lg = _count_selects(
        monkeypatch, lambda: chronicle.run(large_multi, "one", "history", {"subject": "Atlas"})
    )
    assert res_sm["count"] == 50
    assert res_lg["count"] == 50
    assert cnt_sm == cnt_lg
    assert cnt_lg <= 6

    small_chain = tmp_path / "small_chain.sqlite"
    large_chain = tmp_path / "large_chain.sqlite"
    _seed_single_slot_chain(small_chain, 20)
    _seed_single_slot_chain(large_chain, 120)

    res_sc, cnt_sc = _count_selects(
        monkeypatch,
        lambda: chronicle.run(
            small_chain, "one", "history", {"subject": "Beacon", "predicate": "status", "limit": 10}
        ),
    )
    res_lc, cnt_lc = _count_selects(
        monkeypatch,
        lambda: chronicle.run(
            large_chain, "one", "history", {"subject": "Beacon", "predicate": "status", "limit": 10}
        ),
    )
    assert res_sc["count"] == 10
    assert res_lc["count"] == 10
    assert res_lc["current"]["id"] == "chain-0119"
    assert cnt_sc == cnt_lc
    assert cnt_lc <= 6

    # Verify _history and _versions always pass explicit superseded_by (O(V) hydration,
    # never hitting the O(V^2) _UNSET chain-index rebuild per row).
    orig_version = chronicle._version
    unset_calls = 0

    def spy_version(row, chain, names_map, superseded_by=chronicle._UNSET):
        nonlocal unset_calls
        if superseded_by is chronicle._UNSET:
            unset_calls += 1
        return orig_version(row, chain, names_map, superseded_by=superseded_by)

    monkeypatch.setattr(chronicle, "_version", spy_version)
    full = chronicle.run(
        large_chain, "one", "history", {"subject": "Beacon", "predicate": "status"}
    )
    assert full["count"] == 120
    assert unset_calls == 0

    with chronicle._connect(large_chain) as db:
        chain = chronicle._rows(db, full["fact_id"])
        hydrated = chronicle._versions(db, chain, chain)
    assert len(hydrated) == 120
    assert hydrated[0]["superseded_by"] == "chain-0001"
    assert hydrated[-1]["superseded_by"] is None
    assert unset_calls == 0

    # Direct _version call without superseded_by still works via _UNSET fallback.
    fallback = orig_version(chain[0], chain, {})
    assert fallback["superseded_by"] == "chain-0001"
    assert fallback["current"] is False


def test_chronicle_bootstraps_fresh_database_without_prior_atlas_call(tmp_path):
    path = tmp_path / "fresh.sqlite"
    asof = chronicle.run(path, "one", "asof", {})
    assert asof["items"] == []
    history = chronicle.run(path, "one", "history", {})
    assert history["items"] == []
    with sqlite3.connect(path) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == atlas._SCHEMA_VERSION
        indexes = {
            row[0]
            for row in db.execute("SELECT name FROM sqlite_master WHERE type='index'")
        }
    assert {
        "records_kind_time",
        "sources_category_time",
        "entities_active_name",
    }.issubset(indexes)


def test_atlas_user_version_bump_does_not_bypass_chronicle_schema(tmp_path):
    path = _path_with_source(tmp_path)
    with sqlite3.connect(path) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == atlas._SCHEMA_VERSION
        tables_before = {
            row[0]
            for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
    assert "chronicle_assertions" not in tables_before

    created = _assert_owner(path, "Riley", "2026-03-01")
    assert created["created"] is True

    with sqlite3.connect(path) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == atlas._SCHEMA_VERSION
        objects = {
            (row[0], row[1])
            for row in db.execute(
                "SELECT type, name FROM sqlite_master WHERE type IN ('table', 'index', 'trigger')"
            )
        }
    assert chronicle._REQUIRED_SCHEMA_OBJECTS.issubset(objects)


def test_chronicle_upgrades_legacy_v0_shared_atlas_database(tmp_path, monkeypatch):
    path = _path_with_source(tmp_path)
    _assert_owner(path, "Riley", "2026-03-01")

    # Simulate a legacy version 0 shared database with Chronicle tables intact
    # but missing the three new Atlas composite/partial indexes.
    with sqlite3.connect(path) as db:
        db.execute("DROP INDEX records_kind_time")
        db.execute("DROP INDEX sources_category_time")
        db.execute("DROP INDEX entities_active_name")
        db.execute("PRAGMA user_version = 0")
        db.commit()

    atlas._INITIALIZED.clear()
    chronicle._INITIALIZED.clear()

    def fail_orphan_repair(_db):
        raise AssertionError("_full_orphan_repair should not run")

    monkeypatch.setattr(chronicle, "_full_orphan_repair", fail_orphan_repair)
    res = chronicle.run(path, "one", "asof", {"subject": "Atlas", "predicate": "owner"})
    assert res["value"] == "Riley"

    with sqlite3.connect(path) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == atlas._SCHEMA_VERSION
        indexes = {
            row[0]
            for row in db.execute("SELECT name FROM sqlite_master WHERE type='index'")
        }
    assert {
        "records_kind_time",
        "sources_category_time",
        "entities_active_name",
    }.issubset(indexes)




def test_late_corrections_preserve_the_entire_known_snapshot(tmp_path):
    path = _path_with_source(tmp_path)
    first = _assert_owner(path, "Riley", "2026-01-01", recorded_at="2026-01-01")
    next_owner = _assert_owner(path, "Sam", "2026-05-01", recorded_at="2026-02-01")
    queries = [
        {**selector, "known_at": "2026-03-01", **effective}
        for selector in ({}, {"subject": "Atlas"}, {"predicate": "owner"},
                         {"fact_id": first["fact_id"]}, {"id": first["id"]},
                         {"assertion_id": next_owner["id"]})
        for effective in ({}, {"at": "2026-01-01"}, {"at": "2026-04-15"}, {"at": "2026-05-01"})
    ]
    snapshots = [chronicle.run(path, "reader", "asof", args) for args in queries]
    correction = _assert_owner(path, "Later correction", "2026-01-01", recorded_at="2026-04-01")
    backdated = _assert_owner(path, "Later insertion", "2026-02-01", recorded_at="2026-04-02")
    _assert_owner(path, "Later head", "2026-06-01", recorded_at="2026-04-03")
    full_history = chronicle.run(path, "reader", "history", {"fact_id": first["fact_id"]})
    for args, expected in zip(queries, snapshots):
        assert chronicle.run(path, "reader", "asof", args) == expected, args
    assert chronicle.run(path, "reader", "history", {"fact_id": first["fact_id"]}) == full_history
    for ref in (correction, backdated):
        assert not chronicle.run(path, "reader", "asof", {
            "id": ref["id"], "transaction_at": "2026-03-01"
        })["items"]
    exact = chronicle.run(path, "reader", "asof", {
        "recorded_before": "2026-04-01", "at": "2026-03-01"
    })["item"]
    assert exact["id"] == correction["id"]
    assert exact["superseded_by"] == next_owner["id"]
    assert exact["valid_to"] == next_owner["item"]["valid_from"]
    assert exact["supersedes"] == exact["previous_id"] == first["id"]


def test_known_gaps_explicit_expiry_and_limit_before_projection(tmp_path):
    path = _path_with_source(tmp_path)
    old = _assert_owner(path, "First", "2026-01-01", recorded_at="2026-01-01",
                        valid_to="2026-04-01")
    _assert_owner(path, "Second", "2026-02-01", recorded_at="2026-05-01",
                  valid_to="2026-03-01")
    fallback = _assert_owner(path, "Other", "2026-01-01", recorded_at="2026-01-01",
                             subject="Zebra")
    for selector in ({}, {"fact_id": old["fact_id"]}, {"subject": "Atlas"}, {"id": old["id"]}):
        item = chronicle.run(path, "reader", "asof", {
            **selector, "at": "2026-03-15", "known_at": "2026-04-01", "limit": 1
        })["item"]
        assert item["id"] == old["id"]
        assert item["valid_to"] == item["explicit_valid_to"] == "2026-04-01T00:00:00+00:00"
        assert item["current"] and item["is_current"] and item["superseded_by"] is None
    # A visible expired successor cannot revive the older assertion. The
    # first valid slot must still fill the page after the gap is excluded.
    for at, known in (("2026-04-01", "2026-04-01"), ("2026-03-01", "2026-05-01")):
        args = {"at": at, "known_at": known, "limit": 1}
        assert chronicle.run(path, "r", "asof", args)["id"] == fallback["id"]
        assert not chronicle.run(path, "r", "asof", dict(args, subject="Atlas"))["items"]


def test_known_snapshot_hides_conflicts_and_future_aliases(tmp_path):
    path = _path_with_source(tmp_path)
    hidden = _assert_owner(path, "Future recording", "2026-01-01", recorded_at="2026-07-01",
                           subject="Unpublished")
    public = _assert_owner(path, "Visible", "2026-02-01", recorded_at="2026-02-01",
                           fact_id=hidden["fact_id"])
    assert public["conflict"]
    known = {"known_at": "2026-05-01"}
    for selector in ({}, {"subject": "Atlas"}, {"assertion_id": public["id"]}):
        item = chronicle.run(path, "r", "asof", {**known, **selector})["item"]
        assert item["supersedes"] is item["previous_id"] is None
        assert item["conflict"] is False
    for selector in ({"subject": "Unpublished"}, {"fact_key": hidden["item"]["fact_key"]}):
        assert not chronicle.run(path, "r", "asof", {**known, **selector})["items"]


def test_hidden_assertion_id_cannot_shadow_a_known_slot(tmp_path):
    path = _path_with_source(tmp_path)
    first = _assert_owner(path, "Original", "2026-01-01", recorded_at="2026-01-01",
                          fact_id="shared-id")
    args = {"id": "shared-id", "known_at": "2026-01-15"}
    before = chronicle.run(path, "reader", "asof", args)
    assert before["id"] == first["id"]
    _assert_owner(path, "Other slot", "2026-01-02", recorded_at="2026-02-01",
                  subject="Other", assertion_id="shared-id")
    assert chronicle.run(path, "reader", "asof", args) == before


def _seed_predicate_slots(path, count, predicate="status"):
    with sqlite3.connect(path) as db:
        db.execute("PRAGMA foreign_keys=ON")
        chronicle._schema(db)
        ev = json.dumps(
            {
                "source": {"category": "emails", "id": "e1"},
                "text": None,
                "references": [{"category": "emails", "id": "e1"}],
            }
        )
        pred_norm = chronicle._norm(predicate)
        for i in range(count):
            subject = f"Project_{i:04d}"
            subj_norm = chronicle._norm(subject)
            fid = f"pred-fact-{i:04d}"
            fkey = f"{subj_norm}|{pred_norm}"
            a1 = f"pred-assert-{i:04d}-1"
            a2 = f"pred-assert-{i:04d}-2"
            vf1 = f"2026-01-01T{i // 3600:02d}:{(i // 60) % 60:02d}:{i % 60:02d}+00:00"
            vf2 = f"2026-02-01T{i // 3600:02d}:{(i // 60) % 60:02d}:{i % 60:02d}+00:00"
            db.execute(
                "INSERT INTO records(id,kind,title,text,occurred_at,created_by,source_category,source_id) "
                "VALUES(?,?,?,?,?,?,?,?)",
                (a1, "fact", predicate, "v1", vf1, "one", "emails", "e1"),
            )
            db.execute(
                "INSERT INTO records(id,kind,title,text,occurred_at,created_by,source_category,source_id) "
                "VALUES(?,?,?,?,?,?,?,?)",
                (a2, "fact", predicate, "v2", vf2, "one", "emails", "e1"),
            )
            db.execute(
                "INSERT INTO chronicle_assertions("
                "assertion_id,fact_id,fact_key,subject,subject_norm,subject_type,"
                "predicate,predicate_norm,kind,value_json,text,valid_from,valid_to,"
                "explicit_valid_to,recorded_at,recorded_by,supersedes,conflict,evidence_json"
                ") VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    a1, fid, fkey, subject, subj_norm, "project",
                    predicate, pred_norm, "fact", '"v1"', "v1", vf1, vf2,
                    None, vf1, "one", None, 0, ev,
                ),
            )
            db.execute(
                "INSERT INTO chronicle_assertions("
                "assertion_id,fact_id,fact_key,subject,subject_norm,subject_type,"
                "predicate,predicate_norm,kind,value_json,text,valid_from,valid_to,"
                "explicit_valid_to,recorded_at,recorded_by,supersedes,conflict,evidence_json"
                ") VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    a2, fid, fkey, subject, subj_norm, "project",
                    predicate, pred_norm, "fact", '"v2"', "v2", vf2, None,
                    None, vf2, "one", a1, 1, ev,
                ),
            )


def test_filtered_asof_query_plans_use_indexes_without_temp_btree(tmp_path, monkeypatch):
    path = tmp_path / "plans.sqlite"
    _seed_slots(path, 120, subject="Atlas")
    _seed_predicate_slots(path, 120, predicate="status")

    temporal_modes = (
        {},
        {"at": "2026-01-15T00:00:00+00:00"},
        {"known_at": "2026-01-15T00:00:00+00:00"},
        {
            "at": "2026-01-15T00:00:00+00:00",
            "known_at": "2026-02-15T00:00:00+00:00",
        },
    )
    selector_expectations = (
        ({"predicate": "status"}, ("chronicle_predicate_asof_order",)),
        ({"subject": "Atlas"}, ("chronicle_asof_order",)),
        (
            {"subject": "Atlas", "predicate": "metric_0005"},
            ("chronicle_asof_order", "chronicle_predicate_asof_order"),
        ),
    )

    for selector, expected_indexes in selector_expectations:
        for mode in temporal_modes:
            args = {**selector, **mode, "limit": 10}
            traced = []
            orig_connect = sqlite3.connect

            def traced_connect(*c_args, **c_kwargs):
                conn = orig_connect(*c_args, **c_kwargs)

                def trace(sql):
                    if "FROM chronicle_assertions a" in sql:
                        traced.append(sql)

                conn.set_trace_callback(trace)
                return conn

            monkeypatch.setattr(sqlite3, "connect", traced_connect)
            chronicle.run(path, "one", "asof", args)
            monkeypatch.setattr(sqlite3, "connect", orig_connect)

            assert len(traced) == 1, args
            with sqlite3.connect(path) as db:
                plan = [
                    row[3]
                    for row in db.execute(f"EXPLAIN QUERY PLAN {traced[0]}")
                ]
            assert any(
                "SEARCH a USING INDEX" in step
                and any(idx in step for idx in expected_indexes)
                for step in plan
            ), (args, plan)
            assert not any("SCAN a USING INDEX chronicle_slot" in step for step in plan), (args, plan)
            assert not any("TEMP B-TREE" in step.upper() for step in plan), (args, plan)


def test_filtered_asof_bounds_hydration_to_limit(tmp_path, monkeypatch):
    path = tmp_path / "bounded.sqlite"
    _seed_slots(path, 120, subject="Atlas")
    _seed_predicate_slots(path, 120, predicate="status")

    orig_rows_for_slots = chronicle._rows_for_slots
    hydrated_slot_counts = []

    def spy_rows_for_slots(db, slots):
        hydrated_slot_counts.append(len(slots))
        return orig_rows_for_slots(db, slots)

    monkeypatch.setattr(chronicle, "_rows_for_slots", spy_rows_for_slots)

    # Non-known_at filtered asof queries must bypass _rows_for_slots completely.
    for args in (
        {"subject": "Atlas", "limit": 10},
        {"subject": "Atlas", "at": "2026-01-15T00:00:00+00:00", "limit": 10},
        {"predicate": "status", "limit": 10},
        {"predicate": "status", "at": "2026-01-15T00:00:00+00:00", "limit": 10},
        {"subject": "Atlas", "predicate": "metric_0005", "limit": 10},
        {
            "subject": "Atlas",
            "predicate": "metric_0005",
            "at": "2026-01-15T00:00:00+00:00",
            "limit": 10,
        },
    ):
        hydrated_slot_counts.clear()
        res = chronicle.run(path, "one", "asof", args)
        assert len(res["items"]) >= 1
        assert hydrated_slot_counts == [], (args, hydrated_slot_counts)

    # Bitemporal known_at filtered asof queries must hydrate at most `limit` slots.
    for args in (
        {"subject": "Atlas", "known_at": "2026-01-15T00:00:00+00:00", "limit": 10},
        {
            "subject": "Atlas",
            "at": "2026-01-15T00:00:00+00:00",
            "known_at": "2026-02-15T00:00:00+00:00",
            "limit": 10,
        },
        {"predicate": "status", "known_at": "2026-01-15T00:00:00+00:00", "limit": 10},
        {
            "predicate": "status",
            "at": "2026-01-15T00:00:00+00:00",
            "known_at": "2026-02-15T00:00:00+00:00",
            "limit": 10,
        },
    ):
        hydrated_slot_counts.clear()
        res = chronicle.run(path, "one", "asof", args)
        assert len(res["items"]) == 10
        assert len(hydrated_slot_counts) == 1
        assert hydrated_slot_counts[0] <= 10, (args, hydrated_slot_counts)


def test_filtered_asof_matches_full_chain_projection_parity(tmp_path):
    path = _path_with_source(tmp_path)

    # Same-instant correction + later supersession + conflict on Atlas / owner.
    _assert_owner(
        path,
        "Riley",
        "2026-01-01T00:00:00+00:00",
        recorded_at="2026-01-02T00:00:00+00:00",
    )
    _assert_owner(
        path,
        "R. Smith",
        "2026-01-01T00:00:00+00:00",
        recorded_at="2026-01-05T00:00:00+00:00",
    )
    _assert_owner(
        path,
        "Morgan",
        "2026-03-01T00:00:00+00:00",
        recorded_at="2026-03-02T00:00:00+00:00",
    )

    # Out-of-order recorded_at on Beacon / owner (backdated correction recorded later).
    _assert_owner(
        path,
        "Sam",
        "2026-01-01T00:00:00+00:00",
        recorded_at="2026-01-02T00:00:00+00:00",
        subject="Beacon",
    )
    _assert_owner(
        path,
        "Taylor",
        "2026-03-01T00:00:00+00:00",
        recorded_at="2026-03-02T00:00:00+00:00",
        subject="Beacon",
    )
    _assert_owner(
        path,
        "Jordan",
        "2026-02-01T00:00:00+00:00",
        recorded_at="2026-05-01T00:00:00+00:00",
        subject="Beacon",
    )

    # explicit_valid_to with gap + expired successor blocking earlier assertion.
    chronicle.run(
        path,
        "one",
        "assert",
        {
            "subject": "Atlas",
            "predicate": "status",
            "value": "alpha",
            "valid_from": "2026-01-01T00:00:00+00:00",
            "valid_to": "2026-04-01T00:00:00+00:00",
            "recorded_at": "2026-01-02T00:00:00+00:00",
            "evidence_text": "Alpha status",
        },
    )
    chronicle.run(
        path,
        "one",
        "assert",
        {
            "subject": "Atlas",
            "predicate": "status",
            "value": "beta",
            "valid_from": "2026-02-01T00:00:00+00:00",
            "valid_to": "2026-03-01T00:00:00+00:00",
            "recorded_at": "2026-05-01T00:00:00+00:00",
            "evidence_text": "Beta short window",
        },
    )
    chronicle.run(
        path,
        "one",
        "assert",
        {
            "subject": "Cobalt",
            "predicate": "status",
            "value": "ga",
            "valid_from": "2026-01-01T00:00:00+00:00",
            "recorded_at": "2026-06-01T00:00:00+00:00",
            "evidence_text": "Late-recorded GA status",
        },
    )

    def full_chain_reference(args):
        query_iso = chronicle._parse_time(args["at"], "at") if args.get("at") is not None else None
        query = chronicle._dt(query_iso) if query_iso else None
        known_iso = chronicle._parse_time(args["known_at"], "known_at") if args.get("known_at") is not None else None
        known = chronicle._dt(known_iso) if known_iso else None
        limit = chronicle._limit(args.get("limit"))
        subj_filter = chronicle._norm(args["subject"]) if args.get("subject") is not None else None
        pred_filter = chronicle._norm(args["predicate"]) if args.get("predicate") is not None else None
        with chronicle._connect(path) as db:
            all_slots = [
                r[0]
                for r in db.execute(
                    "SELECT DISTINCT fact_id FROM chronicle_assertions"
                )
            ]
            picked = []
            for chain in chronicle._rows_for_slots(db, all_slots).values():
                visible = chronicle._known_chain(chain, known)
                if query is None:
                    chosen = visible[-1] if visible else None
                else:
                    chosen = next((r for r in visible if chronicle._valid_at(r, query)), None)
                if chosen is None:
                    continue
                if subj_filter is not None and chosen["subject_norm"] != subj_filter:
                    continue
                if pred_filter is not None and chosen["predicate_norm"] != pred_filter:
                    continue
                picked.append((chosen, visible))
            picked.sort(
                key=lambda pair: (
                    pair[0]["subject_norm"],
                    pair[0]["predicate_norm"],
                    pair[0]["valid_from"],
                    pair[0]["assertion_id"],
                )
            )
            picked = picked[:limit]
            names_map = chronicle._entity_names(db, [row["assertion_id"] for row, _ in picked])
            return [chronicle._version(row, chain, names_map) for row, chain in picked]

    selectors = (
        {},
        {"subject": "Atlas"},
        {"subject": "Beacon"},
        {"predicate": "owner"},
        {"predicate": "status"},
        {"subject": "Atlas", "predicate": "owner"},
        {"subject": "Atlas", "predicate": "status"},
    )
    temporal_cases = (
        {},
        {"limit": 1},
        {"at": "2026-01-01T00:00:00+00:00"},
        {"at": "2026-02-15T00:00:00+00:00"},
        {"at": "2026-03-15T00:00:00+00:00"},
        {"known_at": "2026-01-03T00:00:00+00:00"},
        {"known_at": "2026-04-01T00:00:00+00:00"},
        {"known_at": "2026-05-15T00:00:00+00:00"},
        {
            "at": "2026-03-15T00:00:00+00:00",
            "known_at": "2026-04-01T00:00:00+00:00",
        },
        {
            "at": "2026-03-15T00:00:00+00:00",
            "known_at": "2026-05-15T00:00:00+00:00",
        },
        {
            "at": "2026-02-15T00:00:00+00:00",
            "known_at": "2026-05-15T00:00:00+00:00",
            "limit": 1,
        },
    )

    for selector in selectors:
        for temporal in temporal_cases:
            args = {**selector, **temporal}
            actual = chronicle.run(path, "one", "asof", args)
            expected_items = full_chain_reference(args)
            assert actual["items"] == expected_items, args
            expected_single = expected_items[0] if len(expected_items) == 1 else None
            assert actual["item"] == expected_single, args


def test_schema_migration_adds_predicate_and_recorded_at_indexes_without_orphan_repair(
    tmp_path, monkeypatch
):
    path = _path_with_source(tmp_path)
    _assert_owner(path, "Riley", "2026-03-01")

    with sqlite3.connect(path) as db:
        db.execute("DROP INDEX chronicle_predicate_asof_order")
        db.execute("DROP INDEX chronicle_recorded_at")
    chronicle._INITIALIZED.clear()

    def fail_orphan_repair(_db):
        raise AssertionError("_full_orphan_repair should not run")

    monkeypatch.setattr(chronicle, "_full_orphan_repair", fail_orphan_repair)
    res = chronicle.run(path, "one", "asof", {"predicate": "owner", "limit": 5})
    assert len(res["items"]) == 1
    assert res["item"]["value"] == "Riley"

    with sqlite3.connect(path) as db:
        indexes = {
            row[0]
            for row in db.execute(
                "SELECT name FROM sqlite_master WHERE type='index'"
            )
        }
    assert "chronicle_predicate_asof_order" in indexes
    assert "chronicle_recorded_at" in indexes
