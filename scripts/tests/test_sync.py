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


def test_main_handles_hub_error_and_rolls_back(tmp_path, monkeypatch, capsys):
    mod = runpy.run_path(str(Path(__file__).parents[1] / "hub-sync.py"))
    agent = mod["_AGENT"]
    export_file = tmp_path / "export.txt"
    export_file.write_text(CARD + EVENT, encoding="utf-8")

    secret = "super-secret-sync-token"
    calls = []

    def fake_transport(method, url, headers, body, timeout):
        calls.append((method, url, headers))
        if len(calls) == 1:
            return 200, "application/json", b'{"ok": true}'
        return 503, "application/json", f'{{"detail": "failed for Bearer {secret}"}}'.encode()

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

    # Partial writes from the first succeeded item must be rolled back.
    with sqlite3.connect(tmp_path / "exports.sqlite") as db:
        table = db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='exports'"
        ).fetchone()
        if table is not None:
            assert db.execute("SELECT COUNT(*) FROM exports").fetchone()[0] == 0
