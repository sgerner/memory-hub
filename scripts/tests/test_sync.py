from pathlib import Path
import runpy
import sqlite3
import pytest

pytest.importorskip("vobject")
sync = runpy.run_path(str(Path(__file__).parents[1] / "hub-sync.py"))["sync"]
CARD = "BEGIN:VCARD\nVERSION:3.0\nUID:a\nFN:Anne\nEMAIL:anne@example.org\nEND:VCARD\n"
EVENT = """BEGIN:VCALENDAR
VERSION:2.0
BEGIN:VEVENT
UID:42
DTSTART:20260701T120000Z
SUMMARY:Planning
END:VEVENT
END:VCALENDAR
"""


def _card(uid, name):
    return f"BEGIN:VCARD\nVERSION:3.0\nUID:{uid}\nFN:{name}\nEMAIL:{uid}@example.org\nEND:VCARD\n"


def _event(uid, summary, status=None):
    status_line = f"STATUS:{status}\n" if status else ""
    return (
        "BEGIN:VCALENDAR\n"
        "VERSION:2.0\n"
        "BEGIN:VEVENT\n"
        f"UID:{uid}\n"
        "DTSTART:20260701T120000Z\n"
        f"SUMMARY:{summary}\n"
        f"{status_line}"
        "END:VEVENT\n"
        "END:VCALENDAR\n"
    )


def test_sync():
    calls = []
    def send(action, args):
        calls.append((action, args))
    with sqlite3.connect(":memory:") as db:
        assert sync(db, "a", CARD+EVENT, False, send) == 2
        assert calls[1][1]["occurred_at"].startswith("2026-07-01")
        assert sync(db, "a", CARD+EVENT, False, send) == 0
        assert sync(db, "a", CARD.replace("Anne", "Anna"), True, send) == 2
        assert calls[-2][1]["id"] == calls[0][1]["id"]
        assert calls[-1] == ("forget", {"category":"calendar", "id":calls[1][1]["id"]})
        with pytest.raises(ValueError):
            sync(db, "a", CARD+CARD, True, send)


def test_sync_commits_per_item_and_deduplicates_retries(tmp_path):
    db_path = tmp_path / "exports.sqlite"
    payload = _card("u1", "One") + _card("u2", "Two") + _card("u3", "Three")
    first_calls = []

    def fail_on_third(action, args):
        first_calls.append((action, args))
        if len(first_calls) == 3:
            raise RuntimeError("transient atlas error")

    with pytest.raises(RuntimeError, match="transient atlas error"):
        with sqlite3.connect(db_path) as db:
            sync(db, "contacts", payload, False, fail_on_third)

    # First two checkpoints remain committed despite the outer context rollback.
    with sqlite3.connect(db_path) as db:
        rows = db.execute("SELECT id FROM exports WHERE source=?", ("contacts",)).fetchall()
        assert {row[0] for row in rows} == {first_calls[0][1]["id"], first_calls[1][1]["id"]}

    retry_calls = []
    with sqlite3.connect(db_path) as db:
        assert sync(db, "contacts", payload, False, lambda action, args: retry_calls.append((action, args))) == 1

    assert len(retry_calls) == 1
    assert retry_calls[0][0] == "ingest"
    assert retry_calls[0][1]["id"] == first_calls[2][1]["id"]
    with sqlite3.connect(db_path) as db:
        assert db.execute("SELECT COUNT(*) FROM exports WHERE source=?", ("contacts",)).fetchone()[0] == 3


def test_sync_prune_commits_per_item_on_failure(tmp_path):
    db_path = tmp_path / "exports.sqlite"
    initial = _card("u1", "One") + _card("u2", "Two") + _card("u3", "Three")
    with sqlite3.connect(db_path) as db:
        assert sync(db, "contacts", initial, False, lambda action, args: None) == 3

    pruned_calls = []

    def fail_on_second_forget(action, args):
        pruned_calls.append((action, args))
        if action == "forget" and len(pruned_calls) == 2:
            raise RuntimeError("prune rpc failed")

    remaining = _card("u1", "One")
    with pytest.raises(RuntimeError, match="prune rpc failed"):
        with sqlite3.connect(db_path) as db:
            sync(db, "contacts", remaining, True, fail_on_second_forget)

    assert len(pruned_calls) == 2
    first_forgotten_id = pruned_calls[0][1]["id"]
    second_failed_id = pruned_calls[1][1]["id"]
    with sqlite3.connect(db_path) as db:
        remaining_ids = {row[0] for row in db.execute("SELECT id FROM exports WHERE source=?", ("contacts",))}
        assert first_forgotten_id not in remaining_ids
        assert second_failed_id in remaining_ids
        assert len(remaining_ids) == 2

    retry_calls = []
    with sqlite3.connect(db_path) as db:
        assert sync(db, "contacts", remaining, True, lambda action, args: retry_calls.append((action, args))) == 1

    assert retry_calls == [("forget", {"category": "contacts", "id": second_failed_id})]
    with sqlite3.connect(db_path) as db:
        assert db.execute("SELECT COUNT(*) FROM exports WHERE source=?", ("contacts",)).fetchone()[0] == 1


def test_sync_cancelled_event_skips_unsynced_and_forgets_once(tmp_path):
    db_path = tmp_path / "exports.sqlite"
    active = _event("ev-1", "Standup")
    cancelled = _event("ev-1", "Standup", status="CANCELLED")
    never_synced_cancelled = _event("ev-never", "Cancelled Never Synced", status="CANCELLED")

    # Never-synced cancelled event produces no forget RPCs across repeated runs.
    calls = []
    with sqlite3.connect(db_path) as db:
        assert sync(db, "cal", never_synced_cancelled, False, lambda a, x: calls.append((a, x))) == 0
        assert sync(db, "cal", never_synced_cancelled, False, lambda a, x: calls.append((a, x))) == 0
    assert calls == []

    # Sync an active event, then cancel it: forget runs once, deletes row, and repeats are no-ops.
    with sqlite3.connect(db_path) as db:
        assert sync(db, "cal", active, False, lambda a, x: calls.append((a, x))) == 1
    assert len(calls) == 1 and calls[0][0] == "ingest"
    event_id = calls[0][1]["id"]

    # If forget fails, checkpoint stays present so retry can still forget it.
    def fail_forget(action, args):
        raise RuntimeError("forget failed")

    with pytest.raises(RuntimeError, match="forget failed"):
        with sqlite3.connect(db_path) as db:
            sync(db, "cal", cancelled, False, fail_forget)

    with sqlite3.connect(db_path) as db:
        assert db.execute("SELECT COUNT(*) FROM exports WHERE source=?", ("cal",)).fetchone()[0] == 1

    forget_calls = []
    with sqlite3.connect(db_path) as db:
        assert sync(db, "cal", cancelled, False, lambda a, x: forget_calls.append((a, x))) == 1
        assert sync(db, "cal", cancelled, False, lambda a, x: forget_calls.append((a, x))) == 0

    assert forget_calls == [("forget", {"category": "calendar", "id": event_id})]
    with sqlite3.connect(db_path) as db:
        assert db.execute("SELECT COUNT(*) FROM exports WHERE source=?", ("cal",)).fetchone()[0] == 0
