import json
from pathlib import Path
import runpy
import sqlite3
import subprocess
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


def _event(uid, summary, status=None, description=None):
    status_line = f"STATUS:{status}\n" if status else ""
    desc_line = f"DESCRIPTION:{description}\n" if description else ""
    return (
        "BEGIN:VCALENDAR\n"
        "VERSION:2.0\n"
        "BEGIN:VEVENT\n"
        f"UID:{uid}\n"
        "DTSTART:20260701T120000Z\n"
        f"SUMMARY:{summary}\n"
        f"{desc_line}"
        f"{status_line}"
        "END:VEVENT\n"
        "END:VCALENDAR\n"
    )


class _CountingDB:
    def __init__(self, conn):
        self._conn = conn
        self.commits = 0

    def execute(self, *args, **kwargs):
        return self._conn.execute(*args, **kwargs)

    def executemany(self, *args, **kwargs):
        return self._conn.executemany(*args, **kwargs)

    def commit(self):
        self.commits += 1
        return self._conn.commit()


def test_sync():
    calls = []
    def send(action, args):
        calls.append((action, args))
    with sqlite3.connect(":memory:") as db:
        assert sync(db, "a", CARD+EVENT, False, send) == 2
        assert len(calls) == 1
        assert calls[0][0] == "ingest"
        first_items = calls[0][1]["items"]
        assert len(first_items) == 2
        assert first_items[1]["occurred_at"].startswith("2026-07-01")
        assert sync(db, "a", CARD+EVENT, False, send) == 0
        assert len(calls) == 1
        assert sync(db, "a", CARD.replace("Anne", "Anna"), True, send) == 2
        assert calls[-2][0] == "ingest"
        assert [item["id"] for item in calls[-2][1]["items"]] == [first_items[0]["id"]]
        assert calls[-1] == ("forget", {"category": "calendar", "id": first_items[1]["id"]})
        with pytest.raises(ValueError):
            sync(db, "a", CARD+CARD, True, send)


def test_post_uses_inprocess_hub_client(monkeypatch):
    mod = runpy.run_path(str(Path(__file__).parents[1] / "hub-sync.py"))
    agent = mod["_AGENT"]
    created = []
    requests = []

    class FakeClient:
        def __init__(self, base_url, token):
            self.base_url = base_url
            self.token = token
            created.append(self)

        def call_tool(self, tool, action, args):
            requests.append((self, tool, action, args))
            return {"ok": True, "tool": tool, "action": action}

    monkeypatch.setattr(agent, "HubClient", FakeClient)
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("unexpected subprocess")),
    )
    monkeypatch.setenv("HUB_AGENT_URL", "http://127.0.0.1:3122")
    monkeypatch.setenv("HUB_AGENT_TOKEN", "secret-token")

    r1 = mod["post"]("ingest", {"category": "calendar", "id": "1"})
    r2 = mod["post"]("forget", {"category": "calendar", "id": "2"})
    assert r1 == {"ok": True, "tool": "atlas", "action": "ingest"}
    assert r2 == {"ok": True, "tool": "atlas", "action": "forget"}
    assert len(created) == 1
    assert created[0].base_url == "http://127.0.0.1:3122"
    assert created[0].token == "secret-token"
    assert requests[0][0] is requests[1][0]
    assert requests[0][1:] == ("atlas", "ingest", {"category": "calendar", "id": "1"})
    assert requests[1][1:] == ("atlas", "forget", {"category": "calendar", "id": "2"})

    # Blank or unset HUB_AGENT_URL defaults to DEFAULT_URL and reuses the cached client.
    monkeypatch.setenv("HUB_AGENT_URL", "   ")
    mod["post"]("ingest", {"category": "calendar", "id": "3"})
    monkeypatch.delenv("HUB_AGENT_URL", raising=False)
    mod["post"]("ingest", {"category": "calendar", "id": "4"})
    assert len(created) == 1

    # Changing URL or token creates a distinct cached client.
    monkeypatch.setenv("HUB_AGENT_URL", "http://127.0.0.1:4122")
    mod["post"]("ingest", {"category": "calendar", "id": "5"})
    assert len(created) == 2
    assert created[1].base_url == "http://127.0.0.1:4122"
    assert created[1].token == "secret-token"

    monkeypatch.setenv("HUB_AGENT_TOKEN", "other-token")
    mod["post"]("ingest", {"category": "calendar", "id": "6"})
    assert len(created) == 3
    assert created[2].token == "other-token"

    # Invalid token raises HubError.
    monkeypatch.setenv("HUB_AGENT_TOKEN", "bad token with space")
    with pytest.raises(mod["HubError"]):
        mod["post"]("ingest", {"category": "calendar", "id": "7"})


def test_post_raises_hub_error_on_http_failure(monkeypatch):
    mod = runpy.run_path(str(Path(__file__).parents[1] / "hub-sync.py"))
    agent = mod["_AGENT"]

    def fake_transport(method, url, headers, body, timeout):
        return 503, "application/json", b'{"detail": "backend overloaded"}'

    monkeypatch.setattr(agent, "_urllib_transport", fake_transport)
    monkeypatch.setenv("HUB_AGENT_URL", "http://127.0.0.1:3122")
    monkeypatch.setenv("HUB_AGENT_TOKEN", "secret-token")

    with pytest.raises(mod["HubError"], match="Upstream HTTP 503"):
        mod["post"]("ingest", {"category": "calendar", "id": "1"})


def test_main_handles_hub_error_and_persists_checkpoint(tmp_path, monkeypatch, capsys):
    mod = runpy.run_path(str(Path(__file__).parents[1] / "hub-sync.py"))
    agent = mod["_AGENT"]
    export_file = tmp_path / "export.txt"
    payload = "".join(_card(f"u{i}", f"User {i}") for i in range(100)) + EVENT
    export_file.write_text(payload, encoding="utf-8")

    secret = "super-secret-sync-token"
    calls = []

    def fake_transport(method, url, headers, body, timeout):
        calls.append((method, url, headers, json.loads(body.decode("utf-8"))))
        if len(calls) == 2:
            return 503, "application/json", f'{{"detail": "failed for Bearer {secret}"}}'.encode()
        return 200, "application/json", b'{"ok": true}'

    monkeypatch.setattr(agent, "_urllib_transport", fake_transport)
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("unexpected subprocess")),
    )
    monkeypatch.setenv("HUB_HOME", str(tmp_path))
    monkeypatch.setenv("HUB_AGENT_URL", "http://127.0.0.1:3122")
    monkeypatch.setenv("HUB_AGENT_TOKEN", secret)
    monkeypatch.setattr("sys.argv", ["hub-sync.py", "personal", str(export_file)])

    with pytest.raises(SystemExit) as exc_info:
        mod["main"]()
    assert exc_info.value.code == 1

    captured = capsys.readouterr()
    assert captured.out == ""
    assert "error: Upstream HTTP 503" in captured.err
    assert secret not in captured.err
    assert len(calls) == 2

    first_batch = calls[0][3]["args"]["items"]
    failed_batch = calls[1][3]["args"]["items"]
    assert len(first_batch) == 100
    assert len(failed_batch) == 1

    # First successful batch persists while the failed batch is not checkpointed.
    with sqlite3.connect(tmp_path / "exports.sqlite") as db:
        rows = db.execute("SELECT category, id FROM exports WHERE source=?", ("personal",)).fetchall()
        assert set(rows) == {(item["category"], item["id"]) for item in first_batch}

    # Retrying main() skips the persisted batch and syncs only the failed item.
    mod["main"]()
    captured = capsys.readouterr()
    assert captured.out.strip() == "1"
    assert captured.err == ""
    assert len(calls) == 3
    assert [item["id"] for item in calls[2][3]["args"]["items"]] == [failed_batch[0]["id"]]

    with sqlite3.connect(tmp_path / "exports.sqlite") as db:
        rows = db.execute("SELECT category, id FROM exports WHERE source=?", ("personal",)).fetchall()
        assert set(rows) == {
            (item["category"], item["id"]) for item in first_batch + failed_batch
        }


def test_sync_commits_per_batch_and_deduplicates_retries(tmp_path):
    db_path = tmp_path / "exports.sqlite"
    payload = "".join(_card(f"u{i}", f"User {i}") for i in range(205))
    first_calls = []

    def fail_on_third(action, args):
        first_calls.append((action, args))
        if len(first_calls) == 3:
            raise RuntimeError("transient atlas error")

    with pytest.raises(RuntimeError, match="transient atlas error"):
        with sqlite3.connect(db_path) as db:
            sync(db, "contacts", payload, False, fail_on_third)

    # First two batches (200 items) remain committed despite the outer context rollback.
    expected_committed = {
        item["id"] for _, args in first_calls[:2] for item in args["items"]
    }
    assert len(expected_committed) == 200
    with sqlite3.connect(db_path) as db:
        rows = db.execute("SELECT id FROM exports WHERE source=?", ("contacts",)).fetchall()
        assert {row[0] for row in rows} == expected_committed

    retry_calls = []
    with sqlite3.connect(db_path) as db:
        assert sync(db, "contacts", payload, False, lambda action, args: retry_calls.append((action, args))) == 5

    assert len(retry_calls) == 1
    assert retry_calls[0][0] == "ingest"
    assert [item["id"] for item in retry_calls[0][1]["items"]] == [
        item["id"] for item in first_calls[2][1]["items"]
    ]
    with sqlite3.connect(db_path) as db:
        assert db.execute("SELECT COUNT(*) FROM exports WHERE source=?", ("contacts",)).fetchone()[0] == 205


def test_sync_prune_commits_per_item_on_failure(tmp_path):
    db_path = tmp_path / "exports.sqlite"
    initial = "".join(_card(f"u{i}", f"User {i}") for i in range(105))
    with sqlite3.connect(db_path) as db:
        assert sync(db, "contacts", initial, False, lambda action, args: None) == 105

    pruned_calls = []

    def fail_on_second_forget_batch(action, args):
        pruned_calls.append((action, args))
        if action == "forget" and len(pruned_calls) == 2:
            raise RuntimeError("prune rpc failed")

    remaining = _card("u0", "User 0")
    with pytest.raises(RuntimeError, match="prune rpc failed"):
        with sqlite3.connect(db_path) as db:
            sync(db, "contacts", remaining, True, fail_on_second_forget_batch)

    assert len(pruned_calls) == 2
    first_batch_ids = {item["id"] for item in pruned_calls[0][1]["items"]}
    second_batch_ids = {item["id"] for item in pruned_calls[1][1]["items"]}
    assert len(first_batch_ids) == 100
    assert len(second_batch_ids) == 4
    with sqlite3.connect(db_path) as db:
        remaining_ids = {row[0] for row in db.execute("SELECT id FROM exports WHERE source=?", ("contacts",))}
        assert first_batch_ids.isdisjoint(remaining_ids)
        assert second_batch_ids.issubset(remaining_ids)
        assert len(remaining_ids) == 5

    retry_calls = []
    with sqlite3.connect(db_path) as db:
        assert sync(db, "contacts", remaining, True, lambda action, args: retry_calls.append((action, args))) == 4

    assert len(retry_calls) == 1
    assert retry_calls[0][0] == "forget"
    assert {item["id"] for item in retry_calls[0][1]["items"]} == second_batch_ids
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
    event_id = calls[0][1]["items"][0]["id"]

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


def test_sync_chunks_multi_batch_and_commits_per_batch(tmp_path):
    db_path = tmp_path / "exports.sqlite"
    payload = "".join(_card(f"c{i}", f"Contact {i}") for i in range(125)) + "".join(
        _event(f"e{i}", f"Event {i}") for i in range(125)
    )
    calls = []
    with sqlite3.connect(db_path) as raw_db:
        db = _CountingDB(raw_db)
        assert sync(db, "mixed", payload, False, lambda a, x: calls.append((a, x))) == 250
        assert db.commits == 3

    assert [action for action, _ in calls] == ["ingest", "ingest", "ingest"]
    assert [len(args["items"]) for _, args in calls] == [100, 100, 50]
    with sqlite3.connect(db_path) as db:
        assert db.execute("SELECT COUNT(*) FROM exports WHERE source=?", ("mixed",)).fetchone()[0] == 250


def test_sync_splits_batches_by_byte_budget(tmp_path):
    mod = runpy.run_path(str(Path(__file__).parents[1] / "hub-sync.py"))
    long_desc = "x" * 5800
    payload = "".join(_event(f"big-{i}", f"Long Event {i}", description=long_desc) for i in range(100))
    calls = []
    with sqlite3.connect(tmp_path / "exports.sqlite") as db:
        assert mod["sync"](db, "cal", payload, False, lambda a, x: calls.append((a, x))) == 100

    # 100 ~6 KiB items exceed 512 KiB, so they must be split into multiple batches under MAX_INGEST_BYTES.
    assert len(calls) > 1
    assert sum(len(args["items"]) for _, args in calls) == 100
    for action, args in calls:
        assert action == "ingest"
        assert len(args["items"]) <= mod["MAX_INGEST_ITEMS"]
        wire = json.dumps({"action": action, "args": args}, ensure_ascii=False).encode("utf-8")
        assert len(wire) <= mod["MAX_INGEST_BYTES"]
        assert len(wire) < 512 * 1024

    # A single item larger than max_bytes is still emitted as a 1-item batch.
    oversized = [({"category": "calendar", "id": f"id-{i}", "text": "a" * 500}, ("s", "calendar", f"id-{i}", "h")) for i in range(2)]
    batches = list(mod["_ingest_batches"](oversized, max_items=100, max_bytes=100))
    assert [len(items) for items, _ in batches] == [1, 1]


def test_sync_partial_batch_retry_recovers_from_middle_batch(tmp_path):
    db_path = tmp_path / "exports.sqlite"
    payload = "".join(_card(f"m{i}", f"Member {i}") for i in range(250))
    attempt1 = []

    def fail_on_second_batch(action, args):
        attempt1.append((action, args))
        if len(attempt1) == 2:
            raise RuntimeError("mid-sync outage")

    with pytest.raises(RuntimeError, match="mid-sync outage"):
        with sqlite3.connect(db_path) as db:
            sync(db, "org", payload, False, fail_on_second_batch)

    assert len(attempt1) == 2
    batch1_ids = {item["id"] for item in attempt1[0][1]["items"]}
    with sqlite3.connect(db_path) as db:
        persisted = {row[0] for row in db.execute("SELECT id FROM exports WHERE source=?", ("org",))}
        assert persisted == batch1_ids

    attempt2 = []
    with sqlite3.connect(db_path) as db:
        assert sync(db, "org", payload, False, lambda a, x: attempt2.append((a, x))) == 150
    assert [len(args["items"]) for _, args in attempt2] == [100, 50]
    with sqlite3.connect(db_path) as db:
        assert db.execute("SELECT COUNT(*) FROM exports WHERE source=?", ("org",)).fetchone()[0] == 250


def test_sync_forget_batches_commits_and_flushes_on_cancelled_failure(tmp_path):
    db_path = tmp_path / "exports.sqlite"
    active = "".join(_event(f"ev-{i}", f"Meeting {i}") for i in range(105))
    cancelled = "".join(_event(f"ev-{i}", f"Meeting {i}", status="CANCELLED") for i in range(105))
    with sqlite3.connect(db_path) as db:
        assert sync(db, "cal", active, False, lambda a, x: None) == 105

    failed_attempt = []

    def fail_on_second(action, args):
        failed_attempt.append((action, args))
        if len(failed_attempt) == 2:
            raise RuntimeError("cancelled forget failed")

    with pytest.raises(RuntimeError, match="cancelled forget failed"):
        with sqlite3.connect(db_path) as db:
            sync(db, "cal", cancelled, False, fail_on_second)

    first_batch_ids = {item["id"] for item in failed_attempt[0][1]["items"]}
    assert len(first_batch_ids) == 100
    with sqlite3.connect(db_path) as db:
        remaining = {row[0] for row in db.execute("SELECT id FROM exports WHERE source=?", ("cal",))}
        assert first_batch_ids.isdisjoint(remaining)
        assert len(remaining) == 5

    retry_calls = []
    with sqlite3.connect(db_path) as raw_db:
        db = _CountingDB(raw_db)
        assert sync(db, "cal", cancelled, False, lambda a, x: retry_calls.append((a, x))) == 5
        assert db.commits == 1
    assert len(retry_calls) == 1
    assert retry_calls[0][0] == "forget"
    assert len(retry_calls[0][1]["items"]) == 5
    with sqlite3.connect(db_path) as db:
        assert db.execute("SELECT COUNT(*) FROM exports WHERE source=?", ("cal",)).fetchone()[0] == 0


def test_sync_computes_digest_once_per_changed_item():
    mod = runpy.run_path(str(Path(__file__).parents[1] / "hub-sync.py"))
    orig_digest = mod["digest"]
    item_digest_calls = 0

    def spy_digest(value):
        nonlocal item_digest_calls
        if isinstance(value, dict):
            item_digest_calls += 1
        return orig_digest(value)

    mod["sync"].__globals__["digest"] = spy_digest
    payload = "".join(_card(f"d{i}", f"Digest {i}") for i in range(5))
    with sqlite3.connect(":memory:") as db:
        assert mod["sync"](db, "contacts", payload, False, lambda a, x: None) == 5
    assert item_digest_calls == 5


def test_rejected_item_does_not_block_good_items_or_cancellations(tmp_path):
    mod = runpy.run_path(str(Path(__file__).parents[1] / "hub-sync.py"))
    stored = set()

    def send(action, item):
        if action == "forget":
            stored.discard(item["id"])
            return
        items = item.get("items", [item])
        if any("" in i["people"] for i in items):
            raise mod["HubError"]("rejected", status=422)
        stored.update(i["id"] for i in items)

    def export(*events):
        return "BEGIN:VCALENDAR\nVERSION:2.0\n" + "".join(
            f"BEGIN:VEVENT\nUID:{uid}\nSUMMARY:{uid}\n{extra}END:VEVENT\n" for uid, extra in events
        ) + "END:VCALENDAR\n"

    with sqlite3.connect(tmp_path / "x.sqlite") as db:
        mod["sync"](db, "s", export(("gone", "")), False, send)
        gone = set(stored)
        content = export(("good", ""), ("bad", "ATTENDEE:mailto:\n"), ("gone", "STATUS:CANCELLED\n"))
        with pytest.raises(mod["HubError"]):
            mod["sync"](db, "s", content, False, send)
        assert len(stored) == 1 and not stored & gone
        assert db.execute("SELECT COUNT(*) FROM exports").fetchone()[0] == 1


def test_sync_chunks_multi_batch_forgets_and_commits_per_batch(tmp_path):
    db_path = tmp_path / "exports.sqlite"
    # 1) 250 pruned items -> 3 batched forget calls (100, 100, 50) and 3 commits.
    initial = _card("keep", "Keep Me") + "".join(_card(f"p{i}", f"Prune {i}") for i in range(250))
    with sqlite3.connect(db_path) as db:
        assert sync(db, "contacts", initial, False, lambda a, x: None) == 251

    prune_calls = []
    with sqlite3.connect(db_path) as raw_db:
        db = _CountingDB(raw_db)
        assert sync(db, "contacts", _card("keep", "Keep Me"), True, lambda a, x: prune_calls.append((a, x))) == 250
        assert db.commits == 3

    assert [action for action, _ in prune_calls] == ["forget", "forget", "forget"]
    assert all("items" in args for _, args in prune_calls)
    assert [len(args["items"]) for _, args in prune_calls] == [100, 100, 50]
    with sqlite3.connect(db_path) as db:
        assert db.execute("SELECT COUNT(*) FROM exports WHERE source=?", ("contacts",)).fetchone()[0] == 1

    # 2) 250 cancelled events -> 3 batched forget calls (100, 100, 50) and 3 commits.
    active = "".join(_event(f"c{i}", f"Cancel {i}") for i in range(250))
    cancelled = "".join(_event(f"c{i}", f"Cancel {i}", status="CANCELLED") for i in range(250))
    with sqlite3.connect(db_path) as db:
        assert sync(db, "cal", active, False, lambda a, x: None) == 250

    cancel_calls = []
    with sqlite3.connect(db_path) as raw_db:
        db = _CountingDB(raw_db)
        assert sync(db, "cal", cancelled, False, lambda a, x: cancel_calls.append((a, x))) == 250
        assert db.commits == 3

    assert [action for action, _ in cancel_calls] == ["forget", "forget", "forget"]
    assert all("items" in args for _, args in cancel_calls)
    assert [len(args["items"]) for _, args in cancel_calls] == [100, 100, 50]
    with sqlite3.connect(db_path) as db:
        assert db.execute("SELECT COUNT(*) FROM exports WHERE source=?", ("cal",)).fetchone()[0] == 0


def test_sync_forget_falls_back_to_single_items_on_422_and_preserves_progress(tmp_path):
    mod = runpy.run_path(str(Path(__file__).parents[1] / "hub-sync.py"))
    db_path = tmp_path / "exports.sqlite"
    active = "".join(_event(f"ev-{i}", f"Event {i}") for i in range(3))
    cancelled = "".join(_event(f"ev-{i}", f"Event {i}", status="CANCELLED") for i in range(3))
    with sqlite3.connect(db_path) as db:
        assert mod["sync"](db, "cal", active, False, lambda a, x: None) == 3

    # Older gateway / 422 on batched forget: falls back to single-item forgets;
    # if the 2nd single-item call fails, the 1st item stays checkpointed.
    calls = []
    single_seen = 0

    def send_422_then_fail_second(action, args):
        nonlocal single_seen
        calls.append((action, args))
        if action == "forget" and "items" in args:
            raise mod["HubError"]("Upstream HTTP 422", status=422)
        if action == "forget":
            single_seen += 1
            if single_seen == 2:
                raise mod["HubError"]("Upstream HTTP 422", status=422)

    with pytest.raises(mod["HubError"]):
        with sqlite3.connect(db_path) as db:
            mod["sync"](db, "cal", cancelled, False, send_422_then_fail_second)

    assert len(calls) == 3
    assert "items" in calls[0][1] and len(calls[0][1]["items"]) == 3
    assert "items" not in calls[1][1]
    assert "items" not in calls[2][1]
    first_deleted_id = calls[1][1]["id"]

    with sqlite3.connect(db_path) as db:
        remaining = {row[0] for row in db.execute("SELECT id FROM exports WHERE source=?", ("cal",))}
        assert first_deleted_id not in remaining
        assert len(remaining) == 2

    # Retry succeeds via 422 fallback for the remaining 2 items.
    retry_calls = []

    def send_422_batch_only(action, args):
        retry_calls.append((action, args))
        if action == "forget" and "items" in args:
            raise mod["HubError"]("Upstream HTTP 422", status=422)

    with sqlite3.connect(db_path) as db:
        assert mod["sync"](db, "cal", cancelled, False, send_422_batch_only) == 2

    assert len(retry_calls) == 3
    assert "items" in retry_calls[0][1] and len(retry_calls[0][1]["items"]) == 2
    assert all("items" not in args for _, args in retry_calls[1:])
    with sqlite3.connect(db_path) as db:
        assert db.execute("SELECT COUNT(*) FROM exports WHERE source=?", ("cal",)).fetchone()[0] == 0


def test_sync_forget_batches_respects_byte_budget():
    mod = runpy.run_path(str(Path(__file__).parents[1] / "hub-sync.py"))
    pending = [
        ({"category": "calendar", "id": f"id-{i:04d}-" + ("a" * 40)}, ("cal", "calendar", f"id-{i:04d}"))
        for i in range(20)
    ]
    batches = list(mod["_forget_batches"](pending, max_items=100, max_bytes=350))
    assert len(batches) > 1
    assert sum(len(items) for items, _ in batches) == 20
    for items, _ in batches:
        wire = json.dumps({"action": "forget", "args": {"items": items}}, ensure_ascii=False).encode("utf-8")
        assert len(wire) <= 350
