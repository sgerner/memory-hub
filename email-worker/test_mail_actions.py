import concurrent.futures
import json
import threading
import time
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


def _multi_account_policy(accounts):
    return {
        "accounts": {name: {} for name in accounts},
        "agents": {
            "agent": {
                "sha256": mail.digest(TOKEN),
                "accounts": {name: list(mail.READS | mail.WRITES) for name in accounts},
            }
        },
    }


def test_concurrent_archive_writes_across_accounts(monkeypatch, tmp_path):
    accounts = ["a1", "a2", "a3", "a4"]
    policy = _multi_account_policy(accounts)
    monkeypatch.setenv("MEMORY_MAIL_ADMIN_TOKEN", ADMIN)
    monkeypatch.setattr(mail, "JOURNAL", str(tmp_path / "journal"))
    monkeypatch.setattr(
        mail.worker,
        "fetch_backend_memory",
        lambda mid: {
            "id": mid,
            "metadata": {
                "account": f"a{mid}",
                "folder": "INBOX",
                "uid": int(mid),
                "uidvalidity": "1",
                "message_id": f"{mid}@example.org",
            },
        },
    )

    in_flight = 0
    max_in_flight = 0
    guard = threading.Lock()

    def make_provider(account, config, drafts):
        prov = Mock(spec=["archive"])

        def archive(current):
            nonlocal in_flight, max_in_flight
            with guard:
                in_flight += 1
                max_in_flight = max(max_in_flight, in_flight)
            try:
                time.sleep(0.2)
            finally:
                with guard:
                    in_flight -= 1
            return {"identity": current, "undo": {"folder": "INBOX"}}

        prov.archive.side_effect = archive
        return prov

    monkeypatch.setattr(mail, "provider", make_provider)
    actor, rules = mail.authenticate("Bearer " + TOKEN, policy)

    start = time.perf_counter()
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as executor:
        futures = [
            executor.submit(
                mail.dispatch,
                "archive",
                {"account": f"a{i}", "memory_id": str(i), "request_id": f"req-{i}"},
                actor,
                rules,
                policy,
            )
            for i in range(1, 5)
        ]
        results = [future.result() for future in futures]
    elapsed = time.perf_counter() - start

    assert all(res["status"] == "completed" for res in results)
    assert max_in_flight >= 2
    assert elapsed < 0.5


def test_concurrent_history_reconcile_across_accounts(monkeypatch, tmp_path):
    accounts = ["a1", "a2", "a3", "a4"]
    policy = _multi_account_policy(accounts)
    monkeypatch.setenv("MEMORY_MAIL_ADMIN_TOKEN", ADMIN)
    monkeypatch.setattr(mail, "JOURNAL", str(tmp_path / "journal"))
    monkeypatch.setattr(
        mail.worker,
        "fetch_backend_memory",
        lambda mid: {
            "id": mid,
            "metadata": {
                "account": f"a{mid}",
                "folder": "INBOX",
                "uid": int(mid),
                "uidvalidity": "1",
                "message_id": f"{mid}@example.org",
            },
        },
    )

    def make_moving_provider(account, config, drafts):
        prov = Mock(spec=["archive"])
        prov.archive.side_effect = lambda cur: {
            "identity": dict(cur, folder="Archive", uid=cur["uid"] + 100)
        }
        return prov

    monkeypatch.setattr(mail, "provider", make_moving_provider)
    monkeypatch.setattr(mail, "backend", Mock(side_effect=RuntimeError("offline")))
    actor, rules = mail.authenticate("Bearer " + TOKEN, policy)

    for i in range(1, 5):
        with pytest.raises(mail.Error, match="Index update pending"):
            mail.dispatch(
                "archive",
                {"account": f"a{i}", "memory_id": str(i), "request_id": f"seed-{i}"},
                actor,
                rules,
                policy,
            )

    in_flight = 0
    max_in_flight = 0
    guard = threading.Lock()

    def slow_relocate(route, **kwargs):
        nonlocal in_flight, max_in_flight
        assert route == "relocate"
        with guard:
            in_flight += 1
            max_in_flight = max(max_in_flight, in_flight)
        try:
            time.sleep(0.2)
        finally:
            with guard:
                in_flight -= 1
        return {}

    monkeypatch.setattr(mail, "backend", slow_relocate)

    start = time.perf_counter()
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as executor:
        futures = [
            executor.submit(
                mail.dispatch,
                "history",
                {"account": f"a{i}"},
                actor,
                rules,
                policy,
            )
            for i in range(1, 5)
        ]
        results = [future.result() for future in futures]
    elapsed = time.perf_counter() - start

    assert all(len(res["actions"]) == 1 and res["actions"][0]["status"] == "completed" for res in results)
    assert max_in_flight >= 2
    assert elapsed < 0.5


def test_concurrent_same_account_duplicate_request_id_replay(client):
    def slow_flag(current, flag, enabled):
        time.sleep(0.05)
        return {"identity": current, "undo": {"flag": flag, "enabled": not enabled}}

    client.flag.side_effect = slow_flag
    args = dict(memory_id="4", request_id="same-req", flag="seen", enabled=True)

    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as executor:
        futures = [executor.submit(call, "flag", **args) for _ in range(4)]
        results = [future.result() for future in futures]

    assert all(res == results[0] for res in results)
    assert results[0]["status"] == "completed"
    assert client.flag.call_count == 1


def test_concurrent_same_account_send_different_request_ids(client):
    client.preview.return_value = {"version": "v1", "draft_id": "d1", "body": "hello"}

    def slow_send(draft_id, version):
        time.sleep(0.05)
        return {}

    client.send.side_effect = slow_send
    preview = call("preview", ADMIN, draft_id="d1")

    def run_send(req_id):
        return call("send", ADMIN, request_id=req_id, draft_id="d1", version=preview["version"])

    successes = []
    errors = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
        futures = [executor.submit(run_send, f"send-{i}") for i in range(2)]
        for future in futures:
            try:
                successes.append(future.result())
            except mail.Error as exc:
                errors.append(exc)

    assert len(successes) == 1
    assert successes[0]["status"] == "completed"
    assert len(errors) == 1
    assert errors[0].status == 409
    assert "Send already attempted" in str(errors[0])
    assert client.send.call_count == 1


def test_concurrent_same_account_undo(client):
    client.flag.return_value = {"identity": ID, "undo": {"flag": "seen", "enabled": False}}
    first = call("flag", memory_id="4", request_id="orig", flag="seen", enabled=True)

    def slow_undo(current, flag, enabled):
        time.sleep(0.05)
        return {"identity": current}

    client.flag.side_effect = slow_undo

    def run_undo(req_id):
        return call("undo", request_id=req_id, action_id=first["action_id"])

    successes = []
    errors = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
        futures = [executor.submit(run_undo, f"undo-{i}") for i in range(2)]
        for future in futures:
            try:
                successes.append(future.result())
            except mail.Error as exc:
                errors.append(exc)

    assert len(successes) == 1
    assert successes[0]["status"] == "completed"
    assert len(errors) == 1
    assert errors[0].status == 409
    assert "Action cannot be undone" in str(errors[0])
    assert client.flag.call_count == 2


def test_concurrent_cross_account_duplicate_request_id_rejected(monkeypatch, tmp_path):
    accounts = ["one", "two"]
    policy = _multi_account_policy(accounts)
    monkeypatch.setenv("MEMORY_MAIL_ADMIN_TOKEN", ADMIN)
    monkeypatch.setattr(mail, "JOURNAL", str(tmp_path / "journal"))

    barrier = threading.Barrier(2, timeout=5)

    def fetch_with_barrier(mid):
        barrier.wait()
        account = "one" if mid == "1" else "two"
        return {
            "id": mid,
            "metadata": {
                "account": account,
                "folder": "INBOX",
                "uid": int(mid),
                "uidvalidity": "1",
                "message_id": f"{mid}@example.org",
            },
        }

    monkeypatch.setattr(mail.worker, "fetch_backend_memory", fetch_with_barrier)

    archive_calls = []
    guard = threading.Lock()

    def make_provider(account, config, drafts):
        prov = Mock(spec=["archive"])

        def archive(current):
            with guard:
                archive_calls.append(account)
            return {"identity": current}

        prov.archive.side_effect = archive
        return prov

    monkeypatch.setattr(mail, "provider", make_provider)
    actor, rules = mail.authenticate("Bearer " + TOKEN, policy)

    successes = []
    errors = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
        futures = [
            executor.submit(
                mail.dispatch,
                "archive",
                {"account": "one", "memory_id": "1", "request_id": "shared-req"},
                actor,
                rules,
                policy,
            ),
            executor.submit(
                mail.dispatch,
                "archive",
                {"account": "two", "memory_id": "2", "request_id": "shared-req"},
                actor,
                rules,
                policy,
            ),
        ]
        for future in futures:
            try:
                successes.append(future.result())
            except mail.Error as exc:
                errors.append(exc)

    assert len(successes) == 1
    assert successes[0]["status"] == "completed"
    assert len(errors) == 1
    assert errors[0].status == 409
    assert "Request already recorded" in str(errors[0])
    assert len(archive_calls) == 1
