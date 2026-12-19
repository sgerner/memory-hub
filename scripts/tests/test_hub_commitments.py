"""Exercise the local collector on synthetic work and mail, with no live services."""

from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3
import sys

import pytest

ROOT = Path(__file__).parents[2]
sys.path.insert(0, str(ROOT / "agent-gateway"))
sys.path.insert(0, str(ROOT / "scripts"))
import hub_commitments as hub
import outcomes
import radar
import work_items


NOW = datetime(2026, 12, 19, 14, tzinfo=timezone.utc)
EPOCH = int(NOW.timestamp())


@pytest.fixture
def home(tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    radar.run(state / "radar.sqlite", "fixture", "inbox", {"now": EPOCH})
    work_items.run(state / "work.sqlite", "fixture", "list", {})
    return tmp_path


def collect(home, now=NOW):
    return {s["feed"]: s for s in hub.collect(home, now=now)}


def create(home, **fields):
    args = {"kind": "commitment", "title": "Review terms", **fields}
    return work_items.run(home / "state/work.sqlite", "fixture", "create", args)["id"]


def mail(mid, text="Please send the agreement by 2026-12-25.", **overrides):
    return dict(dict(category="emails", id=mid, title="Agreement", text=text,
                     account="pilot", sender="vendor@example.test", folder="INBOX",
                     thread_id="thread-" + mid, occurred_at=EPOCH - 600), **overrides)


def scan(home, *items):
    radar.run(home / "state/radar.sqlite", "fixture", "scan", {"now": EPOCH, "items": list(items)})


def accept(home):
    scan(home, mail("one"))
    db = home / "state/radar.sqlite"
    card, = radar.run(db, "fixture", "inbox", {"now": EPOCH})["items"]
    radar.run(db, "owner", "review", {"now": EPOCH, "id": card["id"], "decision": "accept"})
    wid = create(home, metadata={"direction": "mine", "radar_id": card["id"],
                                 "radar_revision": card["revision"]}, due_date=card["due_date"])
    return wid, card


def test_project_goal_has_one_quiet_weekly_review_until_progress(home, monkeypatch):
    monkeypatch.setattr(work_items, "_utc_now", lambda: NOW.isoformat())
    wid = create(home, kind="objective", metadata={"project":"Atlas"}, next_step="Call supplier")
    assert not collect(home)["work"]["items"]
    snapshot = collect(home, NOW+timedelta(days=7))["work"]
    item, = snapshot["items"]
    assert item["key"] == wid and item["project"] == "Atlas"
    assert "week" in item["reason"] and item["next_step"] == "Call supplier"
    assert item["revision"] == collect(home, NOW+timedelta(days=9))["work"]["items"][0]["revision"]
    create(home, kind="objective", due_date="2026-12-22")
    assert "due on" in collect(home)["work"]["items"][0]["reason"]


def test_due_and_blocked_only_with_stable_revision_and_source_refs(home):
    waiting = create(home, due_date="2026-12-19T15:00Z", metadata={"direction": "waiting"},
                     next_step="Check the result", evidence_pointers=[
                         "https://example.test", {"category":"documents","id":"18"}, "documents:18"])
    blocked = create(home, status="blocked")
    both = create(home, status="blocked", due_date="2026-12-19")
    for status in ["completed", "archived", "cancelled", "decided"]:
        create(home, status=status, due_date="2026-12-01")
    create(home, status="active")
    create(home, due_date="2027-01-15")
    result = collect(home)["work"]
    assert result["state"] == "ok"
    reviews = {r["key"]:r for r in result["items"]}
    assert {wid:r["priority"] for wid, r in reviews.items()} == {waiting:4, blocked:3, both:5}
    assert reviews[waiting]["evidence"] == ["work:" + waiting, "documents:18"]
    assert reviews[waiting]["work_id"] == waiting
    assert reviews[waiting]["due_date"] == "2026-12-19"
    assert "waiting" in reviews[waiting]["reason"]
    assert reviews[waiting]["next_step"] == "Check the result"

    def overdue(day):
        return next(i for i in collect(home, NOW + timedelta(days=day))["work"]["items"] if i["key"] == waiting)

    assert reviews[waiting]["revision"] != overdue(1)["revision"] == overdue(2)["revision"]
    assert overdue(1)["priority"] == 5
    work_items.run(home / "state/work.sqlite","owner","update",{"id":waiting,"status":"done"})
    assert waiting not in {i["key"] for i in collect(home)["work"]["items"]}


@pytest.mark.parametrize("amendment,keyword,priority", [
    ("Done.", "progress", 4), ("Never mind.", "cancelled", 5),
    ("Correction: 2026-12-22 instead.", "2026-12-22", 4),
])
def test_accepted_amendments_link_to_review_without_mutating_work(home, amendment, keyword, priority):
    wid, card = accept(home)
    assert not any(page["items"] for page in collect(home).values())
    # A duplicate copy alone updates the evidence hash, but is not an amendment.
    scan(home, mail("two", thread_id="thread-one", occurred_at=EPOCH-300))
    assert collect(home)["work"]["items"] == []
    scan(home, mail("three", amendment, thread_id="thread-one", occurred_at=EPOCH))
    state = home / "state"
    before = {path:path.read_bytes() for path in state.glob("*.sqlite")}
    snapshots = collect(home)
    assert snapshots["radar"]["items"] == []
    item, = snapshots["work"]["items"]
    assert item["key"] == item["work_id"] == wid
    assert keyword in item["reason"] and item["priority"] == priority
    assert item["evidence"][:3] == ["work:" + wid, "radar:" + card["id"], "emails:three"]
    assert item["next_step"] and item["due_date"] == "2026-12-25"
    assert all(path.read_bytes() == contents for path, contents in before.items())
    assert work_items.run(state/"work.sqlite","fixture","get",{"id":wid})["version"] == 1
    db = state / "outcomes.sqlite"
    for snapshot in snapshots.values():
        outcomes.run(db,"operator","publish",snapshot,now=EPOCH)
    finding, = outcomes.run(db,"owner","list",{"work_id":wid},now=EPOCH)["items"]
    assert finding["title"] == item["title"]


def test_only_recent_sourced_requests_or_promises_reach_review(home):
    scan(home, mail("a"), mail("b", "I'll share the signed terms.", occurred_at=EPOCH),
         mail("c", "Please review."), mail("d", "TODO: follow up."),
         mail("e", occurred_at=EPOCH-8*86400), mail("f", occurred_at=EPOCH+5),
         mail("g", title="Test fixture"), mail("h", "I'll send the password."),
         mail("i", category="code", source_type="github_discussion"),
         mail("j", historical=True), mail("k", category="documents"),
         mail("l", "I'll check the sample output."), mail("m", sender="no-reply@vendor.test"),
         {k:v for k,v in mail("n").items() if k != "occurred_at"})
    result = collect(home)["radar"]
    assert result["state"] == "ok"
    assert {item["evidence"][1] for item in result["items"]} == {"emails:a", "emails:b"}
    for item in result["items"]:
        assert item["evidence"][0] == "radar:" + item["key"]
        assert "Inbox" in item["next_step"]
        assert item["priority"] == 2
        assert item["expires"] <= EPOCH + 7*86400
    assert "vendor@example" not in json.dumps(result)
    outcomes.run(home/"state/outcomes.sqlite", "operator", "publish", result, now=EPOCH)
    assert collect(home, NOW + timedelta(days=7, seconds=10))["radar"]["items"] == []
    radar.run(home/"state/radar.sqlite","owner","review",
              {"id":result["items"][0]["key"],"decision":"dismiss","now":EPOCH})
    assert len(collect(home)["radar"]["items"]) == 1


def test_missing_stores_and_read_limit_never_report_complete(home, tmp_path, monkeypatch):
    absent = tmp_path / "absent"
    result = collect(absent)
    assert [r["state"] for r in result.values()] == ["offline","offline"]
    assert not absent.exists()
    accept(home)
    create(home, status="blocked")
    monkeypatch.setattr(hub,"MAX_ROWS",1)
    assert collect(home)["work"]["state"] == "partial"
    monkeypatch.undo()
    (home / "state/radar.sqlite").rename(home/"state/old.sqlite")
    result = collect(home)
    assert result["work"]["state"] == "partial"
    assert result["radar"]["state"] == "offline"
    assert not (home / "state/radar.sqlite").exists()
    with pytest.raises(ValueError):
        collect(home, NOW.replace(tzinfo=None))


def test_borrowed_radar_snapshot_is_never_initialized_closed_or_committed(home):
    _, card = accept(home)
    path = home / "state/radar.sqlite"
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("BEGIN")
        data = radar.accepted_updates(db, [card["id"]])
        assert data[card["id"]]["revision"] == card["revision"]
        assert db.in_transaction
        assert db.execute("SELECT 1").fetchone() == (1,)
    with closing(sqlite3.connect(":memory:")) as empty:
        with pytest.raises(sqlite3.OperationalError):
            radar.accepted_updates(empty, ["missing"])
        assert empty.execute("PRAGMA user_version").fetchone() == (0,)


def test_new_date_stops_alerting_when_owner_aligns_the_work_item(home):
    wid, _ = accept(home)
    scan(home, mail("two", "Correction: 2026-12-24 instead.", thread_id="thread-one", occurred_at=EPOCH))
    assert len(collect(home)["work"]["items"]) == 1
    work_items.run(home / "state/work.sqlite", "owner", "update", {"id": wid, "due_date": "2026-12-24"})
    assert collect(home)["work"]["items"] == []


def test_corrupt_work_metadata_never_withdraws_radar(home):
    scan(home, mail("one"))
    create(home, status="blocked")
    with closing(sqlite3.connect(home / "state/work.sqlite")) as db, db:
        db.execute("UPDATE work_items SET metadata_json='[]'")
    result = collect(home)
    assert result["work"]["state"] == "offline"
    assert result["radar"]["state"] == "ok"
    assert len(result["radar"]["items"]) == 1
