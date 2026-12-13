import json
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


def _http_error(status_code):
    import requests
    response = requests.Response()
    response.status_code = status_code
    return requests.HTTPError(f"{status_code} error", response=response)


@pytest.mark.parametrize("status_code", [404, 409])
def test_permanent_relocate_http_error_clears_lock_and_raises_409(client, monkeypatch, status_code):
    moved = dict(ID, uid=9, folder="Archive")
    client.archive.return_value = {"identity": moved, "undo": {"folder": "INBOX"}}
    client.flag.return_value = {"identity": ID, "undo": {"flag": "seen", "enabled": False}}
    backend = Mock(side_effect=_http_error(status_code))
    monkeypatch.setattr(mail, "backend", backend)

    with pytest.raises(mail.Error) as exc:
        call("archive", request_id="perm-1", memory_id="4")
    assert exc.value.status == 409

    with mail.closing(mail.journal()) as db:
        row = db.execute("SELECT status, relocation, reversal, sync_attempts FROM actions WHERE request_id='perm-1'").fetchone()
        assert row["status"] == "sync_failed"
        assert row["relocation"] is None
        assert row["reversal"] is None
        assert row["sync_attempts"] == 1

    # Email is no longer blocked by a permanent relocation lock.
    res = call("flag", request_id="perm-2", memory_id="4", flag="seen", enabled=True)
    assert res["status"] == "completed"


def test_history_clears_permanent_errors_and_drains_bounded_batch(client, monkeypatch):
    monkeypatch.setattr(mail, "RECONCILE_BATCH_SIZE", 3)
    moved = dict(ID, uid=9, folder="Archive")
    client.archive.return_value = {"identity": moved, "undo": {"folder": "INBOX"}}

    # Seed 4 sync_pending rows via initial transient failures.
    monkeypatch.setattr(mail, "backend", Mock(side_effect=_http_error(503)))
    for i in range(4):
        with pytest.raises(mail.Error) as exc:
            call("archive", request_id=f"batch-{i}", memory_id=str(10 + i))
        assert exc.value.status == 503

    # First history pass drains 3 rows (404 -> sync_failed, 409 -> sync_failed, ok -> completed).
    backend = Mock(side_effect=[_http_error(404), _http_error(409), {}, {}])
    monkeypatch.setattr(mail, "backend", backend)
    actions = {a["memory_id"]: a for a in call("history")["actions"]}
    assert backend.call_count == 3
    assert actions["10"]["status"] == "sync_failed"
    assert actions["10"]["undoable"] is False
    assert actions["11"]["status"] == "sync_failed"
    assert actions["11"]["undoable"] is False
    assert actions["12"]["status"] == "completed"
    assert actions["13"]["status"] == "sync_pending"

    # Second history pass drains the 4th row.
    actions = {a["memory_id"]: a for a in call("history")["actions"]}
    assert backend.call_count == 4
    assert actions["13"]["status"] == "completed"


@pytest.mark.parametrize("exc_factory", [
    lambda: _http_error(401),
    lambda: _http_error(403),
    lambda: _http_error(429),
    lambda: _http_error(500),
    lambda: _http_error(503),
    lambda: __import__("requests").ConnectionError("network down"),
])
def test_transient_relocate_errors_preserve_sync_pending_and_stop_pass(client, monkeypatch, exc_factory):
    moved = dict(ID, uid=9, folder="Archive")
    client.archive.return_value = {"identity": moved, "undo": {"folder": "INBOX"}}
    monkeypatch.setattr(mail, "backend", Mock(side_effect=_http_error(503)))
    for i in range(2):
        with pytest.raises(mail.Error):
            call("archive", request_id=f"tr-{i}", memory_id=str(20 + i))

    backend = Mock(side_effect=exc_factory())
    monkeypatch.setattr(mail, "backend", backend)
    actions = call("history")["actions"]
    # Stopped on the first transient failure instead of attempting the second row.
    assert backend.call_count == 1
    assert all(a["status"] == "sync_pending" for a in actions)
    with mail.closing(mail.journal()) as db:
        rows = db.execute("SELECT relocation, sync_attempts FROM actions ORDER BY rowid").fetchall()
        assert all(r["relocation"] is not None for r in rows)
        assert [r["sync_attempts"] for r in rows] == [2, 1]


def test_reconcile_pending_accounts_drains_multi_account_with_per_row_lock(client, monkeypatch):
    with mail.closing(mail.journal()) as db, db:
        for idx, acct in enumerate(["one", "one", "two"]):
            reloc = json.dumps(dict(memory_id=str(30 + idx), previous=ID, **dict(ID, account=acct, uid=10 + idx)))
            db.execute(
                """INSERT INTO actions(action_id,actor,account,action,request_id,fingerprint,target,status,relocation)
                   VALUES(?,?,?,?,?,?,?,?,?)""",
                (f"act-{idx}", "agent", acct, "archive", f"req-{idx}", f"fp-{idx}",
                 f"memory:{30 + idx}", "sync_pending", reloc),
            )

    lock_entries = []
    real_lock = mail.LOCK

    class TrackingLock:
        def __enter__(self):
            lock_entries.append("enter")
            return real_lock.__enter__()

        def __exit__(self, *args):
            return real_lock.__exit__(*args)

    monkeypatch.setattr(mail, "LOCK", TrackingLock())
    backend = Mock(return_value={})
    monkeypatch.setattr(mail, "backend", backend)

    mail.reconcile_pending_accounts(limit=5)
    assert backend.call_count == 3
    # 1 lock to list pending accounts + 1 per row + 1 empty check per account (2) = 6 acquisitions.
    assert len(lock_entries) >= 4
    with mail.closing(mail.journal()) as db:
        statuses = [r[0] for r in db.execute("SELECT status FROM actions ORDER BY rowid")]
        assert statuses == ["completed", "completed", "completed"]


def test_startup_and_background_reconciler_drain_pending(client, monkeypatch):
    import threading
    with mail.closing(mail.journal()) as db, db:
        db.execute(
            """INSERT INTO actions(action_id,actor,account,action,request_id,fingerprint,target,status)
               VALUES('p1','agent','one','archive','r-p1','fp-p1','memory:40','pending')""")
        reloc = json.dumps(dict(memory_id="41", previous=ID, **dict(ID, uid=11)))
        db.execute(
            """INSERT INTO actions(action_id,actor,account,action,request_id,fingerprint,target,status,relocation)
               VALUES('s1','agent','one','archive','r-s1','fp-s1','memory:41','sync_pending',?)""",
            (reloc,),
        )

    backend = Mock(return_value={})
    monkeypatch.setattr(mail, "backend", backend)
    stop_event = threading.Event()
    monkeypatch.setattr(mail, "start_reconciler",
                        lambda: mail.threading.Thread(
                            target=mail._reconcile_loop,
                            kwargs={"interval": 0.02, "stop_event": stop_event},
                            daemon=True))
    thread = mail.startup()
    assert thread.daemon is True
    try:
        with mail.closing(mail.journal()) as db:
            rows = dict(db.execute("SELECT action_id, status FROM actions").fetchall())
            assert rows == {"p1": "uncertain", "s1": "completed"}

        # Insert another sync_pending row and let the background thread drain it.
        reloc2 = json.dumps(dict(memory_id="42", previous=ID, **dict(ID, uid=12)))
        with mail.closing(mail.journal()) as db, db:
            db.execute(
                """INSERT INTO actions(action_id,actor,account,action,request_id,fingerprint,target,status,relocation)
                   VALUES('s2','agent','one','archive','r-s2','fp-s2','memory:42','sync_pending',?)""",
                (reloc2,),
            )
        thread.start()
        deadline = mail.time.monotonic() + 2.0
        status = "sync_pending"
        while mail.time.monotonic() < deadline:
            with mail.closing(mail.journal()) as db:
                status = db.execute("SELECT status FROM actions WHERE action_id='s2'").fetchone()[0]
            if status == "completed":
                break
            mail.time.sleep(0.02)
        assert status == "completed"
    finally:
        stop_event.set()
        if thread.is_alive():
            thread.join(timeout=1.0)


@pytest.mark.parametrize("exc_factory,expected_status", [
    (lambda: __import__("gmail_actions").GmailSubmissionNotStarted("read failed"), 409),
    (lambda: __import__("mail_drafts").DraftNotFound("missing"), 404),
    (lambda: __import__("gmail_actions").GmailNotFoundError("missing"), 404),
    (lambda: __import__("mail_drafts").DraftValidationError("bad draft"), 400),
    (lambda: __import__("gmail_actions").GmailValidationError("bad draft"), 400),
    (lambda: __import__("gmail_actions").GmailConfigError("bad oauth"), 409),
])
def test_presend_errors_recorded_as_rejected_and_allow_retry(client, exc_factory, expected_status):
    client.preview.side_effect = [dict(version="v1", draft_id="d"), dict(version="v2", draft_id="d")]
    client.send.side_effect = [exc_factory(), {}]
    first = call("preview", ADMIN, draft_id="d")
    with pytest.raises(mail.Error) as exc:
        call("send", ADMIN, request_id="send-1", draft_id="d", version=first["version"])
    assert exc.value.status == expected_status
    assert call("history", ADMIN)["actions"][0]["status"] == "rejected"

    second = call("preview", ADMIN, draft_id="d")
    res = call("send", ADMIN, request_id="send-2", draft_id="d", version=second["version"])
    assert res["status"] == "completed"
    assert client.send.call_count == 2


@pytest.mark.parametrize("exc_factory", [
    lambda: __import__("mail_drafts").DraftUpstreamError("smtp timeout after DATA"),
    lambda: __import__("gmail_actions").GmailUpstreamError("gmail send timeout"),
])
def test_post_submission_upstream_errors_record_uncertain_and_block_retry(client, exc_factory):
    client.preview.side_effect = lambda did: dict(version="v1", draft_id=did)
    client.send.side_effect = exc_factory()
    first = call("preview", ADMIN, draft_id="d")
    with pytest.raises(mail.Error) as exc:
        call("send", ADMIN, request_id="u-1", draft_id="d", version=first["version"])
    assert exc.value.status == 409
    assert call("history", ADMIN)["actions"][0]["status"] == "uncertain"

    second = call("preview", ADMIN, draft_id="d")
    with pytest.raises(mail.Error, match="Send already attempted"):
        call("send", ADMIN, request_id="u-2", draft_id="d", version=second["version"])
    client.send.assert_called_once()

