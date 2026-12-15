from pathlib import Path
import runpy
import sqlite3


def test_retire(tmp_path, monkeypatch):
    root = Path(__file__).parents[2]
    monkeypatch.syspath_prepend(str(root / "agent-gateway"))
    import atlas, radar

    state = tmp_path / "atlas.sqlite"
    watches = tmp_path / "radar.sqlite"
    atlas.ingest_batch(
        state,
        "operator",
        [
            dict(category="emails", id=str(i), title="Mail", text="Body")
            for i in range(2)
        ],
    )
    radar.run(
        watches,
        "operator",
        "scan",
        dict(
            items=[
                dict(
                    category="emails", id="1", title="Test", text="I'll send the draft."
                )
            ]
        ),
    )
    retire = runpy.run_path(str(root / "scripts/retire-copies.py"))["retire"]
    with sqlite3.connect(state) as db:
        assert retire(
            db,
            dict(
                radar=watches,
                events=[dict(source_id=i, revision=i + 10) for i in range(2)],
            ),
        ) == [10]
    assert [x["id"] for x in atlas.run(state, "operator", "sources", {})["items"]] == [
        "1"
    ]


def test_retire_without_radar_sqlite(tmp_path, monkeypatch):
    root = Path(__file__).parents[2]
    monkeypatch.syspath_prepend(str(root / "agent-gateway"))
    import atlas

    state = tmp_path / "atlas.sqlite"
    watches = tmp_path / "radar.sqlite"
    atlas.ingest_batch(
        state,
        "operator",
        [
            dict(category="emails", id=str(i), title="Mail", text="Body")
            for i in range(2)
        ],
    )
    atlas.run(
        state,
        "operator",
        "record",
        dict(
            kind="decision",
            title="Keep email 1",
            category="emails",
            source_id="1",
        ),
    )
    retire = runpy.run_path(str(root / "scripts/retire-copies.py"))["retire"]
    with sqlite3.connect(state) as db:
        assert retire(
            db,
            dict(
                radar=watches,
                events=[dict(source_id=i, revision=i + 10) for i in range(2)],
            ),
        ) == [10]
    assert not watches.exists()
    assert [x["id"] for x in atlas.run(state, "operator", "sources", {})["items"]] == [
        "1"
    ]


def test_run_guards_missing_prereqs_and_absent_radar(tmp_path, monkeypatch, capsys):
    import json

    root = Path(__file__).parents[2]
    monkeypatch.syspath_prepend(str(root / "agent-gateway"))
    import atlas

    mod = runpy.run_path(str(root / "scripts/retire-copies.py"))
    env = mod["run"].__globals__

    # Missing atlas.sqlite exits cleanly with 0 retired and creates no sqlite files.
    queries = []
    monkeypatch.setitem(env, "sql", lambda q: queries.append(q) or [])
    assert mod["run"](tmp_path) == 0
    assert capsys.readouterr().out.strip() == "Retired 0"
    assert not queries
    assert not (tmp_path / "state" / "atlas.sqlite").exists()

    # Existing atlas.sqlite, but Postgres tables/columns absent.
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    atlas_db = state_dir / "atlas.sqlite"
    atlas.ingest_batch(
        atlas_db,
        "operator",
        [dict(category="emails", id="42", title="Old Mail", text="Body")],
    )
    queries = []
    monkeypatch.setitem(env, "sql", lambda q: queries.append(q) or [])
    assert mod["run"](tmp_path) == 0
    assert capsys.readouterr().out.strip() == "Retired 0"
    assert len(queries) == 1 and "hub_legacy_copies" in queries[0]
    assert not (state_dir / "radar.sqlite").exists()

    # Postgres ready, radar.sqlite absent -> retires unreferenced email and leaves no radar.sqlite.
    written = []

    def fake_sql(q):
        if "to_regclass('hub_legacy_copies')" in q:
            return ["1"]
        if "SELECT row_to_json(p)" in q:
            return [json.dumps(dict(source_id=42, revision=99))]
        written.append(q)
        return []

    monkeypatch.setitem(env, "sql", fake_sql)
    assert mod["run"](tmp_path) == 1
    assert capsys.readouterr().out.strip() == "Retired 1"
    assert not (state_dir / "radar.sqlite").exists()
    assert written == ["DELETE FROM hub_pending WHERE revision IN (99)"]
    assert atlas.run(atlas_db, "operator", "sources", {})["items"] == []
