import base64
import json
import sqlite3
from unittest.mock import Mock

import pytest
import mail_actions as mail
import mail_drafts

TOKEN = "t" * 40
ADMIN = "z" * 40
POLICY = {"accounts": {"one": {}, "two": {}, "g": {"provider": "gmail"}}, "agents": {
    "agent": {"sha256": mail.digest(TOKEN), "accounts": {"one": list(mail.READS | mail.WRITES)}}}}
ID = dict(account="one", folder="INBOX", uid=1, uidvalidity="2", message_id="a@b")
DRAFT_ID = mail_drafts._encode_draft_id("a" * 32, "Drafts", "222", 1)
OTHER_DRAFT_ID = mail_drafts._encode_draft_id("b" * 32, "Drafts", "222", 2)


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
    for version in ["v1", call("preview", draft_id=DRAFT_ID)["version"],
                    call("preview", ADMIN, draft_id=OTHER_DRAFT_ID)["version"]]:
        with pytest.raises(mail.Error):
            call("send", ADMIN, request_id="s", draft_id=DRAFT_ID, version=version)
    preview = call("preview", ADMIN, draft_id=DRAFT_ID)
    req = dict(request_id="send", draft_id=DRAFT_ID, version=preview["version"])
    for _ in range(2):
        call("send", ADMIN, **req)
    with pytest.raises(mail.Error):
        call("send", ADMIN, **dict(req, request_id="new"))
    client.send.assert_called_once_with(DRAFT_ID, "v1")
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
    client.preview.side_effect = [dict(version=version, draft_id=DRAFT_ID) for version in ("v1", "v2")]
    client.send.side_effect = [failure, {}]
    first = call("preview", ADMIN, draft_id=DRAFT_ID)
    with pytest.raises(mail.Error):
        call("send", ADMIN, request_id="1", draft_id=DRAFT_ID, version=first["version"])
    assert call("history", ADMIN)["actions"][0]["status"] == "rejected"
    second = call("preview", ADMIN, draft_id=DRAFT_ID)
    call("send", ADMIN, request_id="2", draft_id=DRAFT_ID, version=second["version"])
    client.send.assert_called_with(DRAFT_ID, "v2")


def test_timeout_blocks_even_a_fresh_send(client):
    client.preview.side_effect = lambda did: dict(version="v1", draft_id=did)
    client.send.side_effect = TimeoutError()
    for key in ("a", "b"):
        preview = call("preview", ADMIN, draft_id=DRAFT_ID)
        with pytest.raises(mail.Error):
            call("send", ADMIN, request_id=key, draft_id=DRAFT_ID, version=preview["version"])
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


def _journal_targets():
    with sqlite3.connect(mail.JOURNAL) as db:
        return [row[0] for row in db.execute("SELECT target FROM actions ORDER BY rowid")]


def test_gmail_draft_id_canonicalization_blocks_whitespace_duplicate_send(client):
    client.preview.side_effect = lambda draft: dict(version="v1", draft_id=draft)
    client.send.return_value = {"draft_deleted": False}

    preview = call("preview", ADMIN, account="g", draft_id="draft-canary-1")
    sent = call("send", ADMIN, account="g", request_id="send-1",
                draft_id="draft-canary-1", version=preview["version"])
    assert sent["status"] == "completed"
    assert client.send.call_count == 1

    # Control retry with identical canonical draft_id and new request_id -> 409
    with pytest.raises(mail.Error) as exc:
        call("send", ADMIN, account="g", request_id="send-2",
             draft_id="draft-canary-1", version=preview["version"])
    assert exc.value.status == 409

    # Trailing/leading whitespace variant must map to the same canonical target and be rejected
    preview_variant = call("preview", ADMIN, account="g", draft_id=" draft-canary-1 ")
    with pytest.raises(mail.Error) as exc:
        call("send", ADMIN, account="g", request_id="send-3",
             draft_id="draft-canary-1 ", version=preview_variant["version"])
    assert exc.value.status == 409
    assert client.send.call_count == 1
    client.send.assert_called_once_with("draft-canary-1", "v1")
    assert client.preview.call_args_list[-1].args == ("draft-canary-1",)
    assert _journal_targets() == ["draft:draft-canary-1"]


def test_imap_draft_id_canonicalization_blocks_alternate_encodings(client):
    client.preview.side_effect = lambda draft: dict(version="v1", draft_id=draft)
    client.send.return_value = {"draft_deleted": False}

    canonical = mail_drafts._encode_draft_id("a" * 32, "Drafts", "222", 7)
    # Build alternate encodings: base64 padding, whitespace, and non-canonical JSON
    raw_token = canonical[len(mail_drafts._DRAFT_ID_PREFIX):]
    padded = mail_drafts._DRAFT_ID_PREFIX + raw_token + ("=" * (-len(raw_token) % 4))
    spaced = f"  {canonical}  "
    alt_json = json.dumps({
        "uid": "7",
        "folder": " Drafts ",
        "uidvalidity": 222,
        "id": "a" * 32,
        "v": 1,
        "extra": "ignored",
    }, indent=2).encode("utf-8")
    alt_encoded = mail_drafts._DRAFT_ID_PREFIX + base64.urlsafe_b64encode(alt_json).decode("ascii")

    preview = call("preview", ADMIN, draft_id=canonical)
    call("send", ADMIN, request_id="imap-1", draft_id=canonical, version=preview["version"])
    assert client.send.call_count == 1

    for idx, variant in enumerate([padded, spaced, alt_encoded], start=2):
        var_preview = call("preview", ADMIN, draft_id=variant)
        assert client.preview.call_args.args == (canonical,)
        with pytest.raises(mail.Error) as exc:
            call("send", ADMIN, request_id=f"imap-{idx}", draft_id=variant, version=var_preview["version"])
        assert exc.value.status == 409

    assert client.send.call_count == 1
    client.send.assert_called_once_with(canonical, "v1")
    assert _journal_targets() == ["draft:" + canonical]


def test_invalid_draft_id_rejected_with_400_before_provider(client):
    for bad in ("not-a-token", "mh-draft-v1.!!!", "mh-draft-v1.e30"):
        with pytest.raises(mail.Error) as exc:
            call("preview", ADMIN, draft_id=bad)
        assert exc.value.status == 400
        with pytest.raises(mail.Error) as exc:
            call("send", ADMIN, request_id="bad-" + bad, draft_id=bad, version="v1")
        assert exc.value.status == 400
        with pytest.raises(mail.Error) as exc:
            call("draft", request_id="draft-" + bad, to="a@example.org", subject="s", body="b", draft_id=bad)
        assert exc.value.status == 400

    with pytest.raises(mail.Error) as exc:
        call("preview", ADMIN, account="g", draft_id="bad/id")
    assert exc.value.status == 400
    assert client.mock_calls == []


def test_draft_action_canonicalizes_draft_id_and_preserves_none_target(client):
    client.draft.return_value = {"draft_id": DRAFT_ID, "version": "v1"}
    call("draft", request_id="new-draft", to="a@example.org", subject="s", body="b")
    assert client.draft.call_args.args[-1] is None

    call("draft", request_id="edit-imap", to="a@example.org", subject="s", body="b",
         draft_id=f" {DRAFT_ID} ")
    assert client.draft.call_args.args[-1] == DRAFT_ID

    call("draft", ADMIN, account="g", request_id="edit-gmail", to="a@example.org", subject="s", body="b",
         draft_id=" draft-canary-1 ")
    assert client.draft.call_args.args[-1] == "draft-canary-1"

    assert _journal_targets() == [None, "draft:" + DRAFT_ID, "draft:draft-canary-1"]
