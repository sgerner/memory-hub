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


def test_gmail_provider_cache_reuses_and_invalidates_on_config_change(monkeypatch):
    mail._GMAIL_CACHE.clear()
    account_entry = {"name": "acct", "user": "you@gmail.com"}
    monkeypatch.setattr(mail.worker, "load_accounts", lambda: [dict(account_entry)])
    base_cfg = {
        "provider": "gmail",
        "client_id": "cid-1",
        "client_secret": "csec-1",
        "refresh_token": "rtok-1",
    }

    first = mail.provider("acct", dict(base_cfg), False)
    second = mail.provider("acct", dict(base_cfg), False)
    third = mail.provider("acct", dict(base_cfg), True)
    assert first is second
    assert first is third

    # Changing refresh_token invalidates and replaces the cached Gmail client.
    rotated_rt = mail.provider("acct", dict(base_cfg, refresh_token="rtok-2"), False)
    assert rotated_rt is not first
    assert mail.provider("acct", dict(base_cfg, refresh_token="rtok-2"), False) is rotated_rt

    # Changing client_secret invalidates and replaces the cached Gmail client.
    rotated_secret = mail.provider(
        "acct", dict(base_cfg, refresh_token="rtok-2", client_secret="csec-2"), False
    )
    assert rotated_secret is not rotated_rt

    # Changing user invalidates and replaces the cached Gmail client.
    account_entry["user"] = "other@gmail.com"
    rotated_user = mail.provider(
        "acct", dict(base_cfg, refresh_token="rtok-2", client_secret="csec-2"), False
    )
    assert rotated_user is not rotated_secret
    assert rotated_user.user == "other@gmail.com"
    mail._GMAIL_CACHE.clear()

