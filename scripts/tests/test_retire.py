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
