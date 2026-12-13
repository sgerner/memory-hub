import json
import os
import shutil
import sqlite3
import tempfile
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from unittest.mock import Mock

import pytest
import mail_actions as mail

TOKEN = "t" * 40
ADMIN = "z" * 40
POLICY = {"accounts": {"one": {}, "two": {}}, "agents": {
    "agent": {"sha256": mail.digest(TOKEN), "accounts": {"one": list(mail.READS | mail.WRITES)}}}}
ID = dict(account="one", folder="INBOX", uid=1, uidvalidity="2", message_id="a@b")


@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.setenv("MEMORY_MAIL_ADMIN_TOKEN", ADMIN)
    monkeypatch.setattr(mail, "JOURNAL", str(tmp_path / "journal"))
    monkeypatch.setattr(mail.worker, "fetch_backend_memory", lambda mid: {"metadata": ID, "id": mid})
    provider = Mock(spec=["preview", "send", "draft", "flag", "move", "archive", "list"])
    monkeypatch.setattr(mail, "provider", lambda *args: provider)
    return provider


def call(action, token=TOKEN, **data):
    actor, rules = mail.authenticate("Bearer " + token, POLICY)
    return mail.dispatch(action, {"account": "one", **data}, actor, rules, POLICY)


def test_scope(client):
    assert call("accounts") == {"accounts": ["one"]}
    for action, args in [("send", {}), ("list", {"account": "two"}), ("list", {"limit": 80}),
                         ("move", {"memory_id": "../x"}), ("archive", {"request_id": "1"}),
                         ("list", {"token": "invalid"})]:
        with pytest.raises(mail.Error):
            call(action, **args)
    assert client.mock_calls == []


def test_list_headers_only(client, monkeypatch):
    client.list.return_value = dict(messages=[dict(ID, subject="test")], next_before_uid=1)
    lookup = Mock(return_value={"ids": ["4"]})
    monkeypatch.setattr(mail, "backend", lookup)
    row = call("list")["messages"][0]
    assert row["memory_id"] == "4" and "message_id" not in row
    assert lookup.call_args.kwargs["messages"][0]["message_id"] == "a@b"


def test_replay_and_undo(client):
    client.flag.return_value = {"identity": ID, "undo": {"flag": "seen", "enabled": False}}
    args = dict(memory_id="4", request_id="foo", flag="seen", enabled=True)
    first = call("flag", **args)
    assert first == call("flag", **args)
    assert client.flag.call_count == 1
    with pytest.raises(mail.Error):
        call("flag", **dict(args, enabled=False))
    call("undo", request_id="undo", action_id=first["action_id"])
    client.flag.assert_called_with(ID, "seen", False)
    with pytest.raises(mail.Error):
        call("undo", request_id="undo2", action_id=first["action_id"])
    assert not any(a["undoable"] for a in call("history")["actions"])


def test_move_reindexes_once(client, monkeypatch):
    moved = dict(ID, uid=9, folder="Archive")
    client.archive.return_value = {"identity": moved, "undo": {"folder": "INBOX"}}
    backend = Mock()
    monkeypatch.setattr(mail, "backend", backend)
    for _ in range(2):
        call("archive", request_id="test", memory_id="4")
    backend.assert_called_once_with("relocate", memory_id="4", previous=ID, **moved)


def test_uncertain_no_automatic_retry(client):
    client.archive.side_effect = TimeoutError("password")
    for _ in range(2):
        with pytest.raises(mail.Error) as exc:
            call("archive", request_id="same", memory_id="4")
        assert "password" not in str(exc.value)
    assert call("history")["actions"][0]["status"] == "uncertain"
    assert client.archive.call_count == 1


def test_dashboard_review_and_duplicate_send(client):
    client.preview.side_effect = lambda draft: dict(version="v1", draft_id=draft, body="private")
    client.send.return_value = {}
    for version in ["v1", call("preview", draft_id="d")["version"],
                    call("preview", ADMIN, draft_id="other")["version"]]:
        with pytest.raises(mail.Error):
            call("send", ADMIN, request_id="s", draft_id="d", version=version)
    preview = call("preview", ADMIN, draft_id="d")
    req = dict(request_id="send", draft_id="d", version=preview["version"])
    for _ in range(2):
        call("send", ADMIN, **req)
    with pytest.raises(mail.Error):
        call("send", ADMIN, **dict(req, request_id="new"))
    client.send.assert_called_once_with("d", "v1")
    assert "private" not in json.dumps(call("history", ADMIN))
    assert call("history")["actions"] == []


def test_draft_body_not_persisted(client):
    client.draft.return_value = {"draft_id": "draft", "version": "123"}
    call("draft", request_id="first", to="user@example.org", subject="title", body="secret draft")
    assert b"secret draft" not in mail.Path(mail.JOURNAL).read_bytes()


def test_lost_relocate_response_retries_only_index(client, monkeypatch):
    moved = dict(ID, uid=9, folder="Archive")
    client.archive.return_value = {"identity": moved, "undo": {"folder": "INBOX"}}
    backend = Mock(side_effect=[TimeoutError(), {}])
    monkeypatch.setattr(mail, "backend", backend)
    with pytest.raises(mail.Error, match="Index update pending"):
        call("archive", request_id="move", memory_id="4")
    assert call("history")["actions"][0]["status"] == "completed"
    assert call("archive", request_id="move", memory_id="4")["status"] == "completed"
    client.archive.assert_called_once()
    assert backend.call_count == 2


@pytest.mark.parametrize("reason", ["stale", "auth"])
def test_rejected_send_allows_new_review(client, reason):
    from mail_drafts import DraftConflict, SubmissionNotStarted
    failure = DraftConflict("changed") if reason == "stale" else SubmissionNotStarted("auth failed")
    client.preview.side_effect = [dict(version=version, draft_id="d") for version in ("v1", "v2")]
    client.send.side_effect = [failure, {}]
    first = call("preview", ADMIN, draft_id="d")
    with pytest.raises(mail.Error):
        call("send", ADMIN, request_id="1", draft_id="d", version=first["version"])
    assert call("history", ADMIN)["actions"][0]["status"] == "rejected"
    second = call("preview", ADMIN, draft_id="d")
    call("send", ADMIN, request_id="2", draft_id="d", version=second["version"])
    client.send.assert_called_with("d", "v2")


def test_timeout_blocks_even_a_fresh_send(client):
    client.preview.side_effect = lambda did: dict(version="v1", draft_id=did)
    client.send.side_effect = TimeoutError()
    for key in ("a", "b"):
        preview = call("preview", ADMIN, draft_id="d")
        with pytest.raises(mail.Error):
            call("send", ADMIN, request_id=key, draft_id="d", version=preview["version"])
    client.send.assert_called_once()


def test_conflicting_relocation_does_not_block_other_moves(client, monkeypatch):
    client.archive.return_value = {"identity": dict(ID, uid=9, folder="Archive")}
    backend = Mock(side_effect=[RuntimeError(), {}, {}])
    monkeypatch.setattr(mail, "backend", backend)
    with pytest.raises(mail.Error):
        call("archive", request_id="one", memory_id="4")
    assert call("archive", request_id="two", memory_id="5")["status"] == "completed"
    assert backend.call_args.kwargs["memory_id"] == "5"
    assert all(item["status"] == "completed" for item in call("history")["actions"])
    assert client.archive.call_count == 2


def test_backup_endpoint_auth_integrity_and_cleanup(client, monkeypatch, tmp_path):
    policy_path = tmp_path / "mail-actions.json"
    policy_path.write_text(json.dumps(POLICY))
    monkeypatch.setattr(mail, "POLICY", str(policy_path))

    client.flag.return_value = {"identity": ID, "undo": {"flag": "seen", "enabled": False}}
    call("flag", request_id="snap-1", memory_id="4", flag="seen", enabled=True)

    before_tmp = set(os.listdir(tempfile.gettempdir()))
    server = ThreadingHTTPServer(("127.0.0.1", 0), mail.Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{server.server_address[1]}/backup"
    try:
        # Missing credential -> 401
        with pytest.raises(urllib.error.HTTPError) as missing_exc:
            urllib.request.urlopen(urllib.request.Request(url, method="POST"))
        assert missing_exc.value.code == 401

        # Invalid credential -> 401
        bad_req = urllib.request.Request(url, method="POST", headers={"Authorization": "Bearer " + "x" * 40})
        with pytest.raises(urllib.error.HTTPError) as invalid_exc:
            urllib.request.urlopen(bad_req)
        assert invalid_exc.value.code == 401

        # Agent bearer token -> 403
        agent_req = urllib.request.Request(url, method="POST", headers={"Authorization": "Bearer " + TOKEN})
        with pytest.raises(urllib.error.HTTPError) as agent_exc:
            urllib.request.urlopen(agent_req)
        assert agent_exc.value.code == 403

        # Admin token -> 200 with valid SQLite snapshot
        admin_req = urllib.request.Request(url, method="POST", headers={"Authorization": "Bearer " + ADMIN})
        with urllib.request.urlopen(admin_req) as resp:
            assert resp.status == 200
            assert resp.headers.get("Content-Type") == "application/octet-stream"
            assert resp.headers.get("Cache-Control") == "private, no-store"
            payload = resp.read()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)

    assert payload.startswith(b"SQLite format 3\x00")
    restored = tmp_path / "restored.sqlite"
    restored.write_bytes(payload)
    conn = sqlite3.connect(str(restored))
    try:
        assert conn.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        rows = conn.execute("SELECT request_id, action, status FROM actions").fetchall()
        assert rows == [("snap-1", "flag", "completed")]
    finally:
        conn.close()

    after_tmp = set(os.listdir(tempfile.gettempdir()))
    leftovers = [name for name in after_tmp - before_tmp if name.startswith("mail-journal-backup-")]
    assert leftovers == []


def test_backup_serializes_concurrent_writes(client):
    client.flag.return_value = {"identity": ID, "undo": {"flag": "seen", "enabled": False}}
    call("flag", request_id="init-1", memory_id="4", flag="seen", enabled=True)

    lock_acquired = threading.Event()
    release_lock = threading.Event()
    backup_done = threading.Event()
    snapshot_holder = {}

    def hold_lock():
        with mail.LOCK:
            lock_acquired.set()
            release_lock.wait(timeout=5)

    def run_backup():
        snapshot_holder["path"] = mail.backup_journal()
        backup_done.set()

    holder = threading.Thread(target=hold_lock)
    holder.start()
    assert lock_acquired.wait(timeout=5)

    worker_thread = threading.Thread(target=run_backup)
    worker_thread.start()
    # Backup must wait while LOCK is held
    assert not backup_done.wait(timeout=0.1)

    release_lock.set()
    holder.join(timeout=5)
    worker_thread.join(timeout=5)
    assert backup_done.is_set()

    path = snapshot_holder["path"]
    try:
        conn = sqlite3.connect(path)
        try:
            assert conn.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        finally:
            conn.close()
    finally:
        os.unlink(path)


def test_restored_journal_preserves_send_guard_undo_and_reconcile(client, monkeypatch, tmp_path):
    # 1. Record a send (for duplicate-send guard)
    client.preview.side_effect = lambda draft: dict(version="v1", draft_id=draft)
    client.send.return_value = {}
    preview = call("preview", ADMIN, draft_id="draft-1")
    call("send", ADMIN, request_id="send-1", draft_id="draft-1", version=preview["version"])

    # 2. Record a reversible flag action (for undo)
    client.flag.return_value = {"identity": ID, "undo": {"flag": "seen", "enabled": False}}
    flagged = call("flag", request_id="flag-1", memory_id="4", flag="seen", enabled=True)

    # 3. Record an archive whose backend relocation fails (sync_pending)
    moved = dict(ID, uid=9, folder="Archive")
    client.archive.return_value = {"identity": moved, "undo": {"folder": "INBOX"}}
    backend = Mock(side_effect=[TimeoutError(), {}])
    monkeypatch.setattr(mail, "backend", backend)
    with pytest.raises(mail.Error, match="Index update pending"):
        call("archive", request_id="move-1", memory_id="5")

    # Take a backup snapshot and restore it to a fresh journal path
    snap = mail.backup_journal()
    restored_journal = tmp_path / "fresh-volume" / "actions.sqlite"
    restored_journal.parent.mkdir()
    try:
        shutil.copyfile(snap, restored_journal)
    finally:
        os.unlink(snap)
    monkeypatch.setattr(mail, "JOURNAL", str(restored_journal))

    # Duplicate send guard still blocks repeat send for draft-1
    preview2 = call("preview", ADMIN, draft_id="draft-1")
    with pytest.raises(mail.Error, match="Send already attempted"):
        call("send", ADMIN, request_id="send-2", draft_id="draft-1", version=preview2["version"])
    assert client.send.call_count == 1

    # Undo state for flag-1 is preserved
    call("undo", request_id="undo-1", action_id=flagged["action_id"])
    client.flag.assert_called_with(ID, "seen", False)

    # Pending relocation is reconciled on history refresh
    actions = call("history")["actions"]
    archive_row = next(a for a in actions if a["action"] == "archive")
    assert archive_row["status"] == "completed"
    assert backend.call_count == 2

