from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import runpy
import sqlite3

import pytest

SCRIPTS = Path(__file__).parents[1]
collect = runpy.run_path(str(SCRIPTS / "hub_calendar.py"))["collect"]
NOW = datetime(2026, 11, 2, 13, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def zone(monkeypatch):
    monkeypatch.setenv("HUB_CALENDAR_TZ", "America/Phoenix")


def setup(home, events):
    (home / "state").mkdir(exist_ok=True)
    db = sqlite3.connect(home / "state/atlas.sqlite")
    db.execute("CREATE TABLE IF NOT EXISTS sources(category,id,title,text,occurred_at)")
    db.execute("CREATE TABLE IF NOT EXISTS records(id,kind,title,source_category,source_id,occurred_at)")
    db.executemany("INSERT INTO sources VALUES ('calendar',?,?,?,?)", events)
    db.commit()
    db.close()


def test_no_feed_and_disconnected_are_distinct(tmp_path):
    assert collect(tmp_path, now=NOW)["state"] == "unconfigured"
    assert not list(tmp_path.iterdir())
    def offline(_):
        raise OSError("credential")
    result = collect(tmp_path, now=NOW, sql=offline)
    assert result["state"] == "offline" and "credential" not in str(result)
    setup(tmp_path, [])
    assert collect(tmp_path, now=NOW, sql=lambda _: [])["state"] == "unconfigured"
    (tmp_path / "state/atlas.sqlite").write_bytes(b"broken file")
    assert collect(tmp_path, now=NOW)["state"] == "offline"


def test_private_brief_with_history_work_and_overlap(tmp_path):
    setup(tmp_path, [
        ("old", "Budget session", "", "2026-10-20T15:30:00Z"),
        ("a", "Budget session", "dtstart: 2026-11-02 15:30:00+00:00\ndtend: 2026-11-02 16:00:00+00:00\n"
         "location: Room A\ndescription: secret\nattendee: private@example.org", NOW.isoformat()),
        ("b", "Collision", "dtstart: 2026-11-02T15:40Z\ndtend: 2026-11-02T16:00Z", NOW.isoformat()),
        ("c", "Adjacent", "dtstart: 2026-11-02T16:00Z\ndtend: 2026-11-02T16:30Z", NOW.isoformat()),
        ("d", "All day", "dtstart: 2026-11-02", NOW.isoformat()),
        ("e", "Free", "dtstart: 2026-11-02T15:20Z\ndtend: 2026-11-02T16:00Z\ntransp: TRANSPARENT",
         NOW.isoformat()),
        ("f", "Manual entry", "Never include this", "2026-11-03T19:00:00Z"),
    ])
    with sqlite3.connect(tmp_path / "state/atlas.sqlite") as db:
        db.execute("INSERT INTO records VALUES ('1','decision','Use plan B','calendar','old','2026-10-20')")
    with sqlite3.connect(tmp_path / "state/work.sqlite") as db:
        db.execute("CREATE TABLE work_items (id,kind,title,status,evidence_json,updated_at)")
        db.execute("INSERT INTO work_items VALUES ('task','task','Bring totals','open',?,'2026-11-01')",
                   (json.dumps([dict(category="calendar", id="a")]),))
    before = {p.name: p.read_bytes() for p in (tmp_path / "state").iterdir()}
    result = collect(tmp_path, now=NOW, sql=lambda _: pytest.fail("unnecessary email lookup"))
    assert result["state"] == "ok" and result["metrics"]["conflicts"] == 2
    assert len(result["items"]) == 6
    first = next(i for i in result["items"] if i["evidence"][0] == "calendar:a")
    assert set(first["evidence"]) == {"calendar:a", "calendar:b", "calendar:old", "work:task"}
    assert first["priority"] == 4
    assert all(value in first["prepared"] for value in
               ("08:30 MST", "Budget session", "Room A", "Collision", "Use plan B", "Bring totals"))
    assert "Budget" not in first["title"] and "Collision" not in first["reason"]
    assert not any(word in str(result) for word in ("secret", "private@", "Never include"))
    assert collect(tmp_path, now=NOW + timedelta(minutes=1)) == result
    assert before == {p.name: p.read_bytes() for p in (tmp_path / "state").iterdir()}


def test_revision_change_and_source_bounds(tmp_path):
    setup(tmp_path, [("a", "Check", "sequence: 1", "2026-11-02T15:30:00Z")])
    first = collect(tmp_path, now=NOW)["items"][0]
    assert "Updated" in first["reason"]
    with sqlite3.connect(tmp_path / "state/atlas.sqlite") as db:
        db.execute("UPDATE sources SET occurred_at = '2026-11-02T16:00:00Z'")
    second = collect(tmp_path, now=NOW)["items"][0]
    assert first["key"] == second["key"] and first["revision"] != second["revision"]
    setup(tmp_path, [(str(i), "Safe\u202e", "", "2026-11-03T12:00Z") for i in range(101)])
    result = collect(tmp_path, now=NOW)
    assert result["state"] == "partial" and result["metrics"]["limited"] == 1
    assert len(result["items"]) == 100 and "\u202e" not in str(result)


def test_bad_or_unavailable_coverage_does_not_claim_success(tmp_path, monkeypatch):
    setup(tmp_path, [("a", "Old", "dtstart: 2026-10-01T12:00Z\nrrule: FREQ=MONTHLY", ""),
                     ("evil:id", "Unsafe", "", NOW.isoformat()),
                     ("bad", "Malformed", "dtstart: nope", ""),
                     ("gone", "Cancelled", "status: CANCELLED", "2026-11-02T18:00Z")])
    result = collect(tmp_path, now=NOW)
    assert result["state"] == "partial" and result["metrics"]["invalid"] == 3
    assert not result["items"]
    monkeypatch.setenv("HUB_CALENDAR_TZ", "No/Such_Zone")
    assert collect(tmp_path, now=NOW)["state"] == "offline"


def test_mail_is_unconfirmed_and_latest_revision_wins(tmp_path):
    def sql(query):
        assert query.strip().startswith("SELECT")
        if "pg_attribute" in query:
            return ["calendar_invite", "lifecycle_status"]
        assert "lifecycle_status='active'" in query and "document" not in query and "LIMIT 501" in query
        return [json.dumps([mid, json.dumps(dict(uid=uid, dtstart="20261102T170000Z",
                                                 sequence=seq, status=status, summary="Meet"))])
                for mid, uid, seq, status in [(12, "one", 1, ""), (11, "one", 2, ""),
                                             (10, "two", 2, "CANCELLED"), (9, "two", 1, "")]]
    result = collect(tmp_path, now=NOW, sql=sql)
    assert result["state"] == "ok" and "No calendar" in result["reason"]
    only, = result["items"]
    assert only["evidence"] == ["emails:11"] and "Unconfirmed" in only["prepared"]
    assert "Unconfirmed invitation" in only["title"]
    assert "Attendance and conflicts are unknown" in only["reason"]
    def incomplete(query):
        return sql(query) if "pg_attribute" in query else ["malformed", *sql(query)]
    assert collect(tmp_path, now=NOW, sql=incomplete)["state"] == "partial"


def test_invitation_overlap_cannot_establish_a_conflict(tmp_path):
    def sql(query):
        if "pg_attribute" in query:
            return ["calendar_invite"]
        return [json.dumps([i, json.dumps(dict(uid=str(i), dtstart="20261102T180000Z",
                                                dtend="20261102T183000Z"))]) for i in [1, 2]]
    result = collect(tmp_path, now=NOW, sql=sql)
    assert len(result["items"]) == 2 and result["metrics"]["conflicts"] == 0
    assert all(len(i["evidence"]) == 1 and "unknown" in i["reason"] for i in result["items"])


def test_ics_timezone_exclusions_updated_instances_and_limits(tmp_path):
    pytest.importorskip("vobject")
    records = runpy.run_path(str(SCRIPTS / "hub-sync.py"))["records"]
    export = """BEGIN:VCALENDAR
VERSION:2.0
BEGIN:VEVENT
UID:series
SUMMARY:Weekly
DTSTART;TZID=America/New_York:20261026T120000
DTEND;TZID=America/New_York:20261026T130000
RRULE:FREQ=WEEKLY;BYDAY=MO,TU;COUNT=4
EXDATE;TZID=America/New_York:20261103T120000
END:VEVENT
BEGIN:VEVENT
UID:changed
SUMMARY:Daily
DTSTART:20261028T150000Z
RRULE:FREQ=DAILY;UNTIL=20261102T160000Z
END:VEVENT
BEGIN:VEVENT
UID:changed
RECURRENCE-ID:20261102T150000Z
DTSTART:20261102T160000Z
SUMMARY:Rescheduled
SEQUENCE:1
END:VEVENT
END:VCALENDAR"""
    setup(tmp_path, [(item["id"], item["title"], item["text"], item["occurred_at"])
                     for _, item in records(export, "test")])
    result = collect(tmp_path, now=NOW)
    assert result["state"] == "ok"
    assert len(result["items"]) == 2
    moved, series = result["items"]
    assert "Rescheduled" in moved["prepared"] and "09:00 MST" in moved["title"]
    assert "Weekly" in series["prepared"] and "10:00 MST" in series["title"]
    assert collect(tmp_path, now=NOW + timedelta(days=7))["items"] == []


def test_long_exdate_header_triggers_fallback(tmp_path):
    # Build an exdate list exceeding 512 bytes where the excluded occurrence is at the very end.
    old_exdates = [
        (NOW - timedelta(days=300 - i)).strftime("%Y%m%dT150000Z")
        for i in range(40)
    ]
    target_excluded = "20261102T150000Z"
    exdate_line = "exdate: " + ",".join([*old_exdates, target_excluded])
    assert len(exdate_line) > 512
    text = (
        "dtstart: 2025-10-01T15:00:00Z\n"
        "dtend: 2025-10-01T16:00:00Z\n"
        "rrule: FREQ=DAILY\n"
        f"{exdate_line}\n"
        "location: Boardroom 9\n"
        "description: " + ("long details " * 80)
    )
    setup(tmp_path, [("series-long", "Daily Standup", text, "2025-10-01T15:00:00Z")])
    result = collect(tmp_path, now=NOW)
    assert result["state"] == "ok"
    assert result["metrics"]["invalid"] == 0
    # Nov 2 15:00Z is excluded by the tail of exdate, so only Nov 3 15:00Z survives.
    assert len(result["items"]) == 1
    only = result["items"][0]
    assert "Tue Nov 03" in only["title"]
    assert "Boardroom 9" in only["prepared"]


def test_late_rrule_after_long_description_and_midline_rrule(tmp_path):
    filler = "description: " + ("meeting notes and context " * 40)
    assert len(filler) > 512
    old_iso = (NOW - timedelta(days=500)).isoformat()
    upcoming_iso = (NOW + timedelta(hours=3)).isoformat()
    upcoming_end = (NOW + timedelta(hours=4)).isoformat()
    setup(tmp_path, [
        ("late-rule", "Broken Export", f"dtstart: {old_iso}\n{filler}\nRRULE: FREQ=DAILY", old_iso),
        ("mid-rule", "Harmless Mention",
         f"dtstart: {upcoming_iso}\ndtend: {upcoming_end}\n{filler} note rrule: ignored",
         upcoming_iso),
    ])
    result = collect(tmp_path, now=NOW)
    assert result["state"] == "partial"
    assert result["metrics"]["invalid"] == 1
    assert len(result["items"]) == 1
    assert "Harmless Mention" in result["items"][0]["prepared"]


def test_history_case_insensitive_whitespace_and_eligibility(tmp_path):
    very_old = (NOW - timedelta(days=500)).isoformat()
    newer_old = (NOW - timedelta(days=400)).isoformat()
    cancelled_old = (NOW - timedelta(days=390)).isoformat()
    recurring_old = (NOW - timedelta(days=380)).isoformat()
    upcoming = (NOW + timedelta(hours=4)).isoformat()
    filler = "description: " + ("notes " * 150)
    setup(tmp_path, [
        ("hist-oldest", "budget review", f"dtstart: {very_old}\n{filler}", very_old),
        ("hist-winner", "  BUDGET REVIEW  ", f"dtstart: {newer_old}\n{filler}", newer_old),
        ("hist-cancelled", "Budget Review", f"dtstart: {cancelled_old}\nstatus: CANCELLED", cancelled_old),
        ("hist-recurring", "Budget Review", f"dtstart: {recurring_old}\nrrule: FREQ=WEEKLY", recurring_old),
        ("hist-untitled", "Untitled", f"dtstart: {newer_old}", newer_old),
        ("hist-private", "Meet alice@example.org", f"dtstart: {newer_old}", newer_old),
        ("up-budget", "Budget Review", f"dtstart: {upcoming}\n{filler}", upcoming),
        ("up-untitled", "Untitled", f"dtstart: {upcoming}", upcoming),
        ("up-private", "Meet alice@example.org", f"dtstart: {upcoming}", upcoming),
    ])
    result = collect(tmp_path, now=NOW)
    assert result["state"] == "ok"
    by_ref = {item["evidence"][0]: item for item in result["items"]}
    budget = by_ref["calendar:up-budget"]
    assert "calendar:hist-winner" in budget["evidence"]
    assert "Previous event with this title" in budget["prepared"]
    assert by_ref["calendar:up-untitled"]["evidence"] == ["calendar:up-untitled"]
    assert by_ref["calendar:up-private"]["evidence"] == ["calendar:up-private"]


def test_empty_occurred_at_and_old_unsafe_id(tmp_path):
    upcoming = (NOW + timedelta(hours=5)).isoformat()
    very_old = (NOW - timedelta(days=600)).isoformat()
    setup(tmp_path, [
        ("empty-valid", "Manual Timed", f"dtstart: {upcoming}\nlocation: Desk 3", ""),
        ("empty-bad", "Manual Broken", "dtstart: invalid-date", ""),
        ("bad:old:id", "Old Unsafe", f"dtstart: {very_old}", very_old),
    ])
    result = collect(tmp_path, now=NOW)
    assert result["state"] == "partial"
    assert result["metrics"]["invalid"] == 2
    assert len(result["items"]) == 1
    assert "Manual Timed" in result["items"][0]["prepared"]
    assert "Desk 3" in result["items"][0]["prepared"]


def test_large_calendar_payload_reduction(tmp_path, monkeypatch):
    mod = runpy.run_path(str(SCRIPTS / "hub_calendar.py"))
    filler = "description: " + ("detailed meeting agenda and notes " * 140)
    assert len(filler) > 4500
    events = []
    for i in range(2500):
        dt = NOW - timedelta(days=400 + (i % 900))
        iso = dt.isoformat()
        title = "Quarterly Sync" if i == 10 else f"Historical {i}"
        events.append((f"old-{i}", title, f"dtstart: {iso}\nlocation: Room {i % 5}\n{filler}", iso))
    for i in range(10):
        dt = NOW + timedelta(hours=2 + i)
        iso = dt.isoformat()
        title = "Quarterly Sync" if i == 0 else f"Upcoming {i}"
        events.append((f"up-{i}", title, f"dtstart: {iso}\nlocation: Hall {i}\n{filler}", iso))
    setup(tmp_path, events)
    with sqlite3.connect(tmp_path / "state/atlas.sqlite") as db:
        db.execute("CREATE INDEX IF NOT EXISTS sources_category_time ON sources(category, occurred_at DESC, id)")

    fetched_bytes = 0
    orig_read = mod["_read"]

    class CountingCursor:
        def __init__(self, cursor):
            self._cursor = cursor

        def _account(self, row):
            nonlocal fetched_bytes
            for val in row:
                if isinstance(val, str):
                    fetched_bytes += len(val.encode())

        def fetchall(self):
            rows = self._cursor.fetchall()
            for row in rows:
                self._account(row)
            return rows

        def fetchone(self):
            row = self._cursor.fetchone()
            if row is not None:
                self._account(row)
            return row

        def __iter__(self):
            for row in self._cursor:
                self._account(row)
                yield row

    class CountingRead:
        def __init__(self, path):
            self._cm = orig_read(path)

        def __enter__(self):
            self._db = self._cm.__enter__()
            return self

        def __exit__(self, *args):
            return self._cm.__exit__(*args)

        def execute(self, *args, **kwargs):
            return CountingCursor(self._db.execute(*args, **kwargs))

    monkeypatch.setitem(mod["collect"].__globals__, "_read", CountingRead)
    result = mod["collect"](tmp_path, now=NOW)
    assert result["state"] == "ok"
    assert result["metrics"]["sources"] == 2510
    assert result["metrics"]["upcoming"] == 10
    sync_item = next(i for i in result["items"] if i["evidence"][0] == "calendar:up-0")
    assert "calendar:old-10" in sync_item["evidence"]
    # Full 2510 * ~4.8KB bodies would transfer >11 MiB; projected payload should be well under 512 KiB.
    assert fetched_bytes < 512 * 1024

