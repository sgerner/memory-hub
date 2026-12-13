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
