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
    export_file.write_text(CARD + EVENT, encoding="utf-8")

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

    first_item = calls[0][3]["args"]
    failed_item = calls[1][3]["args"]

    # First successful checkpoint persists while the failed item is not checkpointed.
    with sqlite3.connect(tmp_path / "exports.sqlite") as db:
        rows = db.execute("SELECT category, id FROM exports WHERE source=?", ("personal",)).fetchall()
        assert rows == [(first_item["category"], first_item["id"])]

    # Retrying main() skips the persisted checkpoint and syncs only the failed item.
    mod["main"]()
    captured = capsys.readouterr()
    assert captured.out.strip() == "1"
    assert captured.err == ""
    assert len(calls) == 3
    assert calls[2][3]["args"]["id"] == failed_item["id"]

    with sqlite3.connect(tmp_path / "exports.sqlite") as db:
        rows = db.execute("SELECT category, id FROM exports WHERE source=?", ("personal",)).fetchall()
        assert set(rows) == {
            (first_item["category"], first_item["id"]),
            (failed_item["category"], failed_item["id"]),
        }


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
