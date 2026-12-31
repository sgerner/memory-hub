import base64
import concurrent.futures
import json
import logging
import sqlite3
import threading
import time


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
    mail._invalidate_list_cache()
    provider = Mock(spec=["preview", "send", "draft", "flag", "move", "archive", "list"])
    monkeypatch.setattr(mail, "provider", lambda *args: provider)
    yield provider
    mail._invalidate_list_cache()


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


def _secret_http_error(status_code, retry_after=None):
    import requests
    response = requests.Response()
    response.status_code = status_code
    if retry_after is not None:
        response.headers["Retry-After"] = retry_after
    return requests.HTTPError("upstream secret-token-xyz", response=response)


def _record_list_sleep(client, monkeypatch):
    sleeps = []
    monkeypatch.setattr(mail.time, "sleep", sleeps.append)
    return sleeps


def test_list_retries_transient_mailbox_timeout_then_succeeds(client, monkeypatch, caplog):
    from imap_actions import ProviderError
    sleeps = _record_list_sleep(client, monkeypatch)
    wrapped = ProviderError("IMAP operation failed for account: one.")
    wrapped.__cause__ = TimeoutError("secret-token-xyz")
    client.list.side_effect = [wrapped, dict(messages=[dict(ID, subject="test")],
                                              next_before_uid=None)]
    monkeypatch.setattr(mail, "backend", Mock(return_value={"ids": ["4"]}))
    with caplog.at_level(logging.WARNING, logger="mail_actions"):
        row = call("list")["messages"][0]
    assert row["memory_id"] == "4"
    assert client.list.call_count == 2
    assert sleeps == [mail.LIST_RETRY_DELAYS[0]]
    assert "stage=mailbox" in caplog.text and "outcome=retry" in caplog.text
    assert "error_type=ProviderError" in caplog.text
    assert "cause_type=TimeoutError" in caplog.text
    assert "secret-token-xyz" not in caplog.text, "logs must not leak upstream messages"


def test_list_retries_lookup_503_honoring_retry_after(client, monkeypatch, caplog):
    sleeps = _record_list_sleep(client, monkeypatch)
    client.list.return_value = dict(messages=[dict(ID, subject="test")], next_before_uid=None)
    backend = Mock(side_effect=[_secret_http_error(503, retry_after="2"), {"ids": ["4"]}])
    monkeypatch.setattr(mail, "backend", backend)
    with caplog.at_level(logging.WARNING, logger="mail_actions"):
        row = call("list")["messages"][0]
    assert row["memory_id"] == "4"
    assert client.list.call_count == 1, "lookup retry must not re-list the mailbox"
    assert backend.call_count == 2
    assert sleeps == [2.0]
    assert "stage=lookup" in caplog.text and "upstream_status=503" in caplog.text
    assert "secret-token-xyz" not in caplog.text


def test_list_retry_after_capped_and_exhaustion_is_safe_503(client, monkeypatch, caplog):
    sleeps = _record_list_sleep(client, monkeypatch)
    client.list.return_value = dict(messages=[dict(ID, subject="test")], next_before_uid=None)
    backend = Mock(side_effect=_secret_http_error(503, retry_after="3600"))
    monkeypatch.setattr(mail, "backend", backend)
    with caplog.at_level(logging.WARNING, logger="mail_actions"):
        with pytest.raises(mail.Error) as exc:
            call("list")
    assert exc.value.status == 503
    assert str(exc.value) == mail.LIST_UNAVAILABLE_MESSAGE
    assert "secret-token-xyz" not in str(exc.value)
    assert backend.call_count == mail.LIST_MAX_ATTEMPTS
    assert sleeps == [mail.LIST_RETRY_AFTER_MAX_SECONDS] * (mail.LIST_MAX_ATTEMPTS - 1)
    assert "outcome=exhausted" in caplog.text
    assert "secret-token-xyz" not in caplog.text


def test_list_permanent_folder_error_not_retried(client, monkeypatch, caplog):
    from imap_actions import FolderNotFoundError, ProviderError
    sleeps = _record_list_sleep(client, monkeypatch)
    client.list.side_effect = FolderNotFoundError("missing folder secret-token-xyz")
    with caplog.at_level(logging.WARNING, logger="mail_actions"):
        with pytest.raises(FolderNotFoundError):
            call("list")
    assert client.list.call_count == 1
    assert sleeps == []
    assert "outcome=permanent" in caplog.text
    assert "error_type=FolderNotFoundError" in caplog.text
    assert "secret-token-xyz" not in caplog.text

    # A wrapped authentication failure is permanent too, even though the
    # outer provider error alone would classify as transient.
    from imapclient.exceptions import LoginError
    wrapped = ProviderError("Invalid password for account: one.")
    wrapped.__cause__ = LoginError("AUTHENTICATIONFAILED secret-token-xyz")
    client.list.side_effect = wrapped
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="mail_actions"):
        with pytest.raises(ProviderError):
            call("list")
    assert client.list.call_count == 2
    assert sleeps == []
    assert "outcome=permanent" in caplog.text
    assert "cause_type=LoginError" in caplog.text
    assert "secret-token-xyz" not in caplog.text


def test_list_gmail_upstream_503_retried_validation_not(client, monkeypatch, caplog):
    from gmail_actions import GmailUpstreamError, GmailValidationError
    sleeps = _record_list_sleep(client, monkeypatch)
    client.list.side_effect = [GmailUpstreamError("Gmail API request failed (503)"),
                               dict(messages=[dict(ID, subject="test")], next_before_uid=None)]
    monkeypatch.setattr(mail, "backend", Mock(return_value={"ids": ["4"]}))
    with caplog.at_level(logging.WARNING, logger="mail_actions"):
        assert call("list")["messages"][0]["memory_id"] == "4"
    assert client.list.call_count == 2
    assert "upstream_status=503" in caplog.text

    caplog.clear()
    mail._invalidate_list_cache("one")
    client.list.side_effect = GmailValidationError("folder not found: secret-token-xyz")
    with caplog.at_level(logging.WARNING, logger="mail_actions"):
        with pytest.raises(GmailValidationError):
            call("list")
    assert client.list.call_count == 3, "validation failures must fail fast"
    assert sleeps == [mail.LIST_RETRY_DELAYS[0]]
    assert "outcome=permanent" in caplog.text
    assert "secret-token-xyz" not in caplog.text


def test_write_timeout_is_not_retried(client, monkeypatch):
    sleeps = _record_list_sleep(client, monkeypatch)
    client.archive.side_effect = TimeoutError("secret-token-xyz")
    with pytest.raises(mail.Error) as exc:
        call("archive", request_id="write-timeout-1", memory_id="4")
    assert exc.value.status == 409
    assert "secret-token-xyz" not in str(exc.value)
    assert client.archive.call_count == 1
    assert sleeps == [], "writes must never enter the read-only retry path"


def test_list_handler_returns_safe_503_after_bounded_retries(client, monkeypatch, tmp_path):
    sleeps = _record_list_sleep(client, monkeypatch)
    policy_path = tmp_path / "mail-actions.json"
    policy_path.write_text(json.dumps(POLICY))
    monkeypatch.setattr(mail, "POLICY", str(policy_path))
    client.list.side_effect = TimeoutError("secret-token-xyz")

    server = ThreadingHTTPServer(("127.0.0.1", 0), mail.Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{server.server_address[1]}/list"
    request = urllib.request.Request(
        url, data=json.dumps({"account": "one"}).encode(),
        headers={"Authorization": "Bearer " + TOKEN, "Content-Type": "application/json"},
        method="POST")
    try:
        with pytest.raises(urllib.error.HTTPError) as http_exc:
            urllib.request.urlopen(request)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)

    assert http_exc.value.code == 503
    body = http_exc.value.read().decode()
    assert json.loads(body) == {"detail": mail.LIST_UNAVAILABLE_MESSAGE}
    assert "secret-token-xyz" not in body
    assert client.list.call_count == mail.LIST_MAX_ATTEMPTS
    assert sleeps == list(mail.LIST_RETRY_DELAYS)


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


def test_review_and_edit_reply_from_history(client, monkeypatch):
    client.draft.side_effect = [dict(draft_id=DRAFT_ID, version="v1"),
                                dict(draft_id=OTHER_DRAFT_ID, version="v2")]
    fields = dict(to="a@example.test", subject="Re: Hello", body="private")
    call("draft", request_id="create", reply_to_id="42", **fields)
    entry = call("history", ADMIN)["actions"][0]
    assert entry["draft_id"] == DRAFT_ID and entry["memory_id"] == "42"
    client.preview.side_effect = lambda draft: dict(version="v1", draft_id=draft, reply_message_id="a@b")
    lookup = Mock(return_value={"ids": ["42"]})
    monkeypatch.setattr(mail, "backend", lookup)
    preview = call("preview", ADMIN, draft_id=entry["draft_id"])
    lookup.assert_called_once_with("lookup", account="one", messages=[{"message_id": "a@b"}])
    assert preview["reply_to_id"] == "42" and "reply_message_id" not in preview
    assert client.draft.call_count == 1
    call("draft", ADMIN, request_id="edit", draft_id=preview["draft_id"],
         reply_to_id=preview["reply_to_id"], **fields)
    assert client.draft.call_args.args[3:] == (ID, DRAFT_ID)
    updated = call("history", ADMIN)["actions"][0]
    assert updated["draft_id"] == OTHER_DRAFT_ID and updated["memory_id"] == "42"
    client.send.assert_not_called()


def test_unresolved_reply_header_stays_private(client, monkeypatch):
    client.preview.side_effect = lambda draft: dict(version="v1", draft_id=draft, reply_message_id="a@b")
    lookup = Mock(return_value={"ids": [None]})
    monkeypatch.setattr(mail, "backend", lookup)
    agent = call("preview", draft_id=DRAFT_ID)
    assert agent == {"version": "v1", "draft_id": DRAFT_ID}
    lookup.assert_not_called()
    preview = call("preview", ADMIN, draft_id=DRAFT_ID)
    assert preview["reply_unavailable"] and "reply_to_id" not in preview and "reply_message_id" not in preview
    client.draft.assert_not_called()
    client.send.assert_not_called()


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
    assert call("history")["actions"][0]["status"] == "sync_pending"
    assert backend.call_count == 1
    mail.reconcile("one")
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
    mail.reconcile("one")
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


def test_reconcile_clears_permanent_errors_and_drains_bounded_batch(client, monkeypatch):
    monkeypatch.setattr(mail, "RECONCILE_BATCH_SIZE", 3)
    moved = dict(ID, uid=9, folder="Archive")
    client.archive.return_value = {"identity": moved, "undo": {"folder": "INBOX"}}

    # Seed 4 sync_pending rows via initial transient failures.
    monkeypatch.setattr(mail, "backend", Mock(side_effect=_http_error(503)))
    for i in range(4):
        with pytest.raises(mail.Error) as exc:
            call("archive", request_id=f"batch-{i}", memory_id=str(10 + i))
        assert exc.value.status == 503

    # First reconcile pass drains 3 rows (404 -> sync_failed, 409 -> sync_failed, ok -> completed).
    backend = Mock(side_effect=[_http_error(404), _http_error(409), {}, {}])
    monkeypatch.setattr(mail, "backend", backend)
    mail.reconcile("one")
    actions = {a["memory_id"]: a for a in call("history")["actions"]}
    assert backend.call_count == 3
    assert actions["10"]["status"] == "sync_failed"
    assert actions["10"]["undoable"] is False
    assert actions["11"]["status"] == "sync_failed"
    assert actions["11"]["undoable"] is False
    assert actions["12"]["status"] == "completed"
    assert actions["13"]["status"] == "sync_pending"

    # Second reconcile pass drains the 4th row.
    mail.reconcile("one")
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
    mail.reconcile("one")
    actions = call("history")["actions"]
    # Stopped on the first transient failure instead of attempting the second row.
    assert backend.call_count == 1
    assert all(a["status"] == "sync_pending" for a in actions)
    with mail.closing(mail.journal()) as db:
        rows = db.execute("SELECT relocation, sync_attempts FROM actions ORDER BY rowid").fetchall()
        assert all(r["relocation"] is not None for r in rows)
        assert [r["sync_attempts"] for r in rows] == [2, 1]


def test_reconcile_pending_accounts_drains_multi_account_without_holding_journal_lock(client, monkeypatch):
    with mail.closing(mail.journal()) as db, db:
        for idx, acct in enumerate(["one", "one", "two"]):
            reloc = json.dumps(dict(memory_id=str(30 + idx), previous=ID, **dict(ID, account=acct, uid=10 + idx)))
            db.execute(
                """INSERT INTO actions(action_id,actor,account,action,request_id,fingerprint,target,status,relocation)
                   VALUES(?,?,?,?,?,?,?,?,?)""",
                (f"act-{idx}", "agent", acct, "archive", f"req-{idx}", f"fp-{idx}",
                 f"memory:{30 + idx}", "sync_pending", reloc),
            )

    journal_locked_during_backend = []

    def tracking_backend(route, **kwargs):
        journal_locked_during_backend.append(mail.JOURNAL_LOCK.locked())
        return {}

    backend = Mock(side_effect=tracking_backend)
    monkeypatch.setattr(mail, "backend", backend)

    mail.reconcile_pending_accounts(limit=5)
    assert backend.call_count == 3
    # The journal lock is never held across backend I/O.
    assert journal_locked_during_backend == [False, False, False]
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


@pytest.mark.parametrize("status_code", [400, 422])
def test_permanent_relocate_validation_http_error_clears_lock_and_raises_409(client, monkeypatch, status_code):
    moved = dict(ID, uid=9, folder="Archive")
    client.archive.return_value = {"identity": moved, "undo": {"folder": "INBOX"}}
    client.flag.return_value = {"identity": ID, "undo": {"flag": "seen", "enabled": False}}
    backend = Mock(side_effect=_http_error(status_code))
    monkeypatch.setattr(mail, "backend", backend)

    with pytest.raises(mail.Error) as exc:
        call("archive", request_id=f"perm-{status_code}-1", memory_id="4")
    assert exc.value.status == 409

    with mail.closing(mail.journal()) as db:
        row = db.execute(
            "SELECT status, relocation, reversal, sync_attempts FROM actions WHERE request_id=?",
            (f"perm-{status_code}-1",),
        ).fetchone()
        assert row["status"] == "sync_failed"
        assert row["relocation"] is None
        assert row["reversal"] is None
        assert row["sync_attempts"] == 1

    # Email is no longer blocked by a permanent relocation lock.
    res = call("flag", request_id=f"perm-{status_code}-2", memory_id="4", flag="seen", enabled=True)
    assert res["status"] == "completed"


def test_reconcile_pending_accounts_clears_400_and_422_and_unblocks_writes(monkeypatch, tmp_path):
    policy = _multi_account_policy(["alpha", "beta"])
    monkeypatch.setenv("MEMORY_MAIL_ADMIN_TOKEN", ADMIN)
    monkeypatch.setattr(mail, "JOURNAL", str(tmp_path / "journal"))

    identities = {
        "101": dict(account="alpha", folder="INBOX", uid=101, uidvalidity="1", message_id="101@example.org"),
        "102": dict(account="alpha", folder="INBOX", uid=102, uidvalidity="1", message_id="102@example.org"),
        "201": dict(account="beta", folder="INBOX", uid=201, uidvalidity="1", message_id="201@example.org"),
    }
    monkeypatch.setattr(mail.worker, "fetch_backend_memory", lambda mid: {"id": mid, "metadata": identities[mid]})
    prov = Mock(spec=["flag"])
    prov.flag.side_effect = lambda cur, flag, enabled: {"identity": cur, "undo": {"flag": flag, "enabled": not enabled}}
    monkeypatch.setattr(mail, "provider", lambda *args: prov)

    with mail.closing(mail.journal()) as db, db:
        for act_id, acct, mid in [("a-400", "alpha", "101"), ("a-422", "alpha", "102"), ("b-ok", "beta", "201")]:
            reloc = json.dumps(dict(memory_id=mid, previous=identities[mid], **dict(identities[mid], folder="Archive", uid=int(mid) + 1000)))
            db.execute(
                """INSERT INTO actions(action_id,actor,account,action,request_id,fingerprint,target,status,reversal,relocation)
                   VALUES(?,?,?,?,?,?,?,?,?,?)""",
                (act_id, "agent", acct, "archive", f"req-{act_id}", f"fp-{act_id}",
                 f"memory:{mid}", "sync_pending", json.dumps([mid, identities[mid], {"folder": "INBOX"}]), reloc),
            )

    def fake_backend(route, **kwargs):
        assert route == "relocate"
        if kwargs["memory_id"] == "101":
            raise _http_error(400)
        if kwargs["memory_id"] == "102":
            raise _http_error(422)
        return {}

    backend = Mock(side_effect=fake_backend)
    monkeypatch.setattr(mail, "backend", backend)

    mail.reconcile_pending_accounts()
    assert backend.call_count == 3

    with mail.closing(mail.journal()) as db:
        rows = {
            r["action_id"]: dict(r)
            for r in db.execute("SELECT action_id, status, relocation, reversal, sync_attempts FROM actions")
        }
    assert rows["a-400"] == {"action_id": "a-400", "status": "sync_failed", "relocation": None, "reversal": None, "sync_attempts": 1}
    assert rows["a-422"] == {"action_id": "a-422", "status": "sync_failed", "relocation": None, "reversal": None, "sync_attempts": 1}
    assert rows["b-ok"]["status"] == "completed"
    assert rows["b-ok"]["relocation"] is None
    assert rows["b-ok"]["sync_attempts"] == 1

    actor, rules = mail.authenticate("Bearer " + TOKEN, policy)
    for acct, mid in [("alpha", "101"), ("alpha", "102"), ("beta", "201")]:
        res = mail.dispatch(
            "flag",
            {"account": acct, "memory_id": mid, "request_id": f"flag-{mid}", "flag": "seen", "enabled": True},
            actor,
            rules,
            policy,
        )
        assert res["status"] == "completed"


@pytest.mark.parametrize("bad_relocation", ["{not-json", "null", "[1, 2]", "\"text\"", "123"])
def test_malformed_or_non_dict_relocation_recovered_during_reconcile_and_unblocks_writes(monkeypatch, tmp_path, bad_relocation):
    policy = _multi_account_policy(["alpha", "beta"])
    monkeypatch.setenv("MEMORY_MAIL_ADMIN_TOKEN", ADMIN)
    monkeypatch.setattr(mail, "JOURNAL", str(tmp_path / "journal"))

    identities = {
        "101": dict(account="alpha", folder="INBOX", uid=101, uidvalidity="1", message_id="101@example.org"),
        "201": dict(account="beta", folder="INBOX", uid=201, uidvalidity="1", message_id="201@example.org"),
    }
    monkeypatch.setattr(mail.worker, "fetch_backend_memory", lambda mid: {"id": mid, "metadata": identities[mid]})
    prov = Mock(spec=["flag"])
    prov.flag.side_effect = lambda cur, flag, enabled: {"identity": cur, "undo": {"flag": flag, "enabled": not enabled}}
    monkeypatch.setattr(mail, "provider", lambda *args: prov)

    valid_reloc = json.dumps(dict(memory_id="201", previous=identities["201"], **dict(identities["201"], folder="Archive", uid=1201)))
    with mail.closing(mail.journal()) as db, db:
        db.execute(
            """INSERT INTO actions(action_id,actor,account,action,request_id,fingerprint,target,status,reversal,relocation)
               VALUES('a-bad','agent','alpha','archive','r-a','fp-a','memory:101','sync_pending','["undo"]',?)""",
            (bad_relocation,),
        )
        db.execute(
            """INSERT INTO actions(action_id,actor,account,action,request_id,fingerprint,target,status,relocation)
               VALUES('b-good','agent','beta','archive','r-b','fp-b','memory:201','sync_pending',?)""",
            (valid_reloc,),
        )

    backend = Mock(return_value={})
    monkeypatch.setattr(mail, "backend", backend)

    mail.reconcile_pending_accounts()
    # Backend is called only for beta's valid relocation, never for alpha's invalid JSON.
    assert backend.call_count == 1
    assert backend.call_args.kwargs["memory_id"] == "201"

    with mail.closing(mail.journal()) as db:
        rows = {
            r["action_id"]: dict(r)
            for r in db.execute("SELECT action_id, status, relocation, reversal, sync_attempts FROM actions")
        }
    assert rows["a-bad"] == {"action_id": "a-bad", "status": "sync_failed", "relocation": None, "reversal": None, "sync_attempts": 1}
    assert rows["b-good"]["status"] == "completed"
    assert rows["b-good"]["relocation"] is None
    assert rows["b-good"]["sync_attempts"] == 1

    actor, rules = mail.authenticate("Bearer " + TOKEN, policy)
    for acct, mid in [("alpha", "101"), ("beta", "201")]:
        res = mail.dispatch(
            "flag",
            {"account": acct, "memory_id": mid, "request_id": f"after-{mid}", "flag": "seen", "enabled": True},
            actor,
            rules,
            policy,
        )
        assert res["status"] == "completed"


def test_startup_recovers_malformed_and_non_dict_relocations_without_crashing(client, monkeypatch):
    valid_reloc = json.dumps(dict(memory_id="52", previous=ID, **dict(ID, account="two", uid=52)))
    with mail.closing(mail.journal()) as db, db:
        db.execute(
            """INSERT INTO actions(action_id,actor,account,action,request_id,fingerprint,target,status,reversal,relocation)
               VALUES('bad-json','agent','one','archive','r-bad-1','fp-bad-1','memory:50','sync_pending','["undo"]','{broken')"""
        )
        db.execute(
            """INSERT INTO actions(action_id,actor,account,action,request_id,fingerprint,target,status,reversal,relocation)
               VALUES('non-dict','agent','one','archive','r-bad-2','fp-bad-2','memory:51','sync_pending','["undo"]','[1,2]')"""
        )
        db.execute(
            """INSERT INTO actions(action_id,actor,account,action,request_id,fingerprint,target,status,relocation)
               VALUES('good-two','agent','two','archive','r-good','fp-good','memory:52','sync_pending',?)""",
            (valid_reloc,),
        )

    backend = Mock(return_value={})
    monkeypatch.setattr(mail, "backend", backend)
    stop_event = threading.Event()
    monkeypatch.setattr(
        mail,
        "start_reconciler",
        lambda: mail.threading.Thread(
            target=mail._reconcile_loop,
            kwargs={"interval": 0.05, "stop_event": stop_event},
            daemon=True,
        ),
    )

    thread = mail.startup()
    try:
        assert thread.daemon is True
        assert backend.call_count == 1
        assert backend.call_args.kwargs["memory_id"] == "52"
        with mail.closing(mail.journal()) as db:
            rows = {
                r["action_id"]: dict(r)
                for r in db.execute("SELECT action_id, status, relocation, reversal, sync_attempts FROM actions")
            }
        assert rows["bad-json"] == {"action_id": "bad-json", "status": "sync_failed", "relocation": None, "reversal": None, "sync_attempts": 1}
        assert rows["non-dict"] == {"action_id": "non-dict", "status": "sync_failed", "relocation": None, "reversal": None, "sync_attempts": 1}
        assert rows["good-two"]["status"] == "completed"
        assert rows["good-two"]["relocation"] is None
    finally:
        stop_event.set()
        if thread.is_alive():
            thread.join(timeout=1.0)


def test_multi_account_reconcile_and_history_continue_past_transient_account(monkeypatch, tmp_path):
    policy = _multi_account_policy(["alpha", "beta"])
    monkeypatch.setenv("MEMORY_MAIL_ADMIN_TOKEN", ADMIN)
    monkeypatch.setattr(mail, "JOURNAL", str(tmp_path / "journal"))

    identities = {
        "101": dict(account="alpha", folder="INBOX", uid=101, uidvalidity="1", message_id="101@example.org"),
        "102": dict(account="alpha", folder="INBOX", uid=102, uidvalidity="1", message_id="102@example.org"),
        "201": dict(account="beta", folder="INBOX", uid=201, uidvalidity="1", message_id="201@example.org"),
        "202": dict(account="beta", folder="INBOX", uid=202, uidvalidity="1", message_id="202@example.org"),
    }
    monkeypatch.setattr(mail.worker, "fetch_backend_memory", lambda mid: {"id": mid, "metadata": identities[mid]})
    prov = Mock(spec=["flag"])
    prov.flag.side_effect = lambda cur, flag, enabled: {"identity": cur, "undo": {"flag": flag, "enabled": not enabled}}
    monkeypatch.setattr(mail, "provider", lambda *args: prov)

    def seed_row(act_id, acct, mid):
        reloc = json.dumps(dict(memory_id=mid, previous=identities[mid], **dict(identities[mid], folder="Archive", uid=int(mid) + 1000)))
        with mail.closing(mail.journal()) as db, db:
            db.execute(
                """INSERT INTO actions(action_id,actor,account,action,request_id,fingerprint,target,status,relocation)
                   VALUES(?,?,?,?,?,?,?,?,?)""",
                (act_id, "agent", acct, "archive", f"req-{act_id}", f"fp-{act_id}", f"memory:{mid}", "sync_pending", reloc),
            )

    # Seed two pending rows on alpha and one on beta for reconcile_pending_accounts().
    seed_row("a1", "alpha", "101")
    seed_row("a2", "alpha", "102")
    seed_row("b1", "beta", "201")

    journal_locked = []

    def fake_backend(route, **kwargs):
        assert route == "relocate"
        journal_locked.append(mail.JOURNAL_LOCK.locked())
        if kwargs["account"] == "alpha":
            raise _http_error(503)
        return {}

    backend = Mock(side_effect=fake_backend)
    monkeypatch.setattr(mail, "backend", backend)

    mail.reconcile_pending_accounts()
    # Alpha stops after its first transient error; beta still reconciles.
    assert backend.call_count == 2
    assert journal_locked == [False, False]
    with mail.closing(mail.journal()) as db:
        rows = {
            r["action_id"]: (r["status"], r["sync_attempts"])
            for r in db.execute("SELECT action_id, status, sync_attempts FROM actions")
        }
    assert rows["a1"] == ("sync_pending", 1)
    assert rows["a2"] == ("sync_pending", 0)
    assert rows["b1"] == ("completed", 1)

    actor, rules = mail.authenticate("Bearer " + TOKEN, policy)
    # Beta write succeeds because beta was reconciled; alpha target remains locked.
    res = mail.dispatch(
        "flag",
        {"account": "beta", "memory_id": "201", "request_id": "flag-b1", "flag": "seen", "enabled": True},
        actor,
        rules,
        policy,
    )
    assert res["status"] == "completed"
    with pytest.raises(mail.Error, match="Mailbox location update pending") as exc:
        mail.dispatch(
            "flag",
            {"account": "alpha", "memory_id": "101", "request_id": "flag-a1", "flag": "seen", "enabled": True},
            actor,
            rules,
            policy,
        )
    assert exc.value.status == 409

    # Seed another pending row on beta and verify multi-account reconcile does not break on alpha's transient error.
    seed_row("b2", "beta", "202")
    mail.reconcile_pending_accounts()
    hist = mail.dispatch("history", {}, actor, rules, policy)
    by_id = {item["action_id"]: item for item in hist["actions"]}
    assert by_id["b2"]["status"] == "completed"
    assert by_id["a1"]["status"] == "sync_pending"
    assert by_id["a2"]["status"] == "sync_pending"
    # Alpha made one more attempt (rotating to a2), beta reconciled b2.
    assert backend.call_count == 4
    with mail.closing(mail.journal()) as db:
        attempts = dict(db.execute("SELECT action_id, sync_attempts FROM actions WHERE account='alpha'").fetchall())
    assert attempts == {"a1": 1, "a2": 1}

    # Subsequent write on beta's newly reconciled target succeeds.
    res2 = mail.dispatch(
        "flag",
        {"account": "beta", "memory_id": "202", "request_id": "flag-b2", "flag": "seen", "enabled": True},
        actor,
        rules,
        policy,
    )
    assert res2["status"] == "completed"


@pytest.mark.parametrize("exc_factory,expected_status", [
    (lambda: __import__("gmail_actions").GmailSubmissionNotStarted("read failed"), 409),
    (lambda: __import__("mail_drafts").DraftNotFound("missing"), 404),
    (lambda: __import__("gmail_actions").GmailNotFoundError("missing"), 404),
    (lambda: __import__("mail_drafts").DraftValidationError("bad draft"), 400),
    (lambda: __import__("gmail_actions").GmailValidationError("bad draft"), 400),
    (lambda: __import__("gmail_actions").GmailConfigError("bad oauth"), 409),
    (lambda: __import__("gmail_actions").GmailIdentityMismatchError("wrong account"), 409),
])
def test_presend_errors_recorded_as_rejected_and_allow_retry(client, exc_factory, expected_status):
    client.preview.side_effect = [dict(version="v1", draft_id=DRAFT_ID), dict(version="v2", draft_id=DRAFT_ID)]
    client.send.side_effect = [exc_factory(), {}]
    first = call("preview", ADMIN, draft_id=DRAFT_ID)
    with pytest.raises(mail.Error) as exc:
        call("send", ADMIN, request_id="send-1", draft_id=DRAFT_ID, version=first["version"])
    assert exc.value.status == expected_status
    assert call("history", ADMIN)["actions"][0]["status"] == "rejected"

    second = call("preview", ADMIN, draft_id=DRAFT_ID)
    res = call("send", ADMIN, request_id="send-2", draft_id=DRAFT_ID, version=second["version"])
    assert res["status"] == "completed"
    assert client.send.call_count == 2


@pytest.mark.parametrize("exc_factory", [
    lambda: __import__("mail_drafts").DraftUpstreamError("smtp timeout after DATA"),
    lambda: __import__("gmail_actions").GmailUpstreamError("gmail send timeout"),
])
def test_post_submission_upstream_errors_record_uncertain_and_block_retry(client, exc_factory):
    client.preview.side_effect = lambda did: dict(version="v1", draft_id=did)
    client.send.side_effect = exc_factory()
    first = call("preview", ADMIN, draft_id=DRAFT_ID)
    with pytest.raises(mail.Error) as exc:
        call("send", ADMIN, request_id="u-1", draft_id=DRAFT_ID, version=first["version"])
    assert exc.value.status == 409
    assert call("history", ADMIN)["actions"][0]["status"] == "uncertain"

    second = call("preview", ADMIN, draft_id=DRAFT_ID)
    with pytest.raises(mail.Error, match="Send already attempted"):
        call("send", ADMIN, request_id="u-2", draft_id=DRAFT_ID, version=second["version"])
    client.send.assert_called_once()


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


def test_concurrent_reconcile_across_accounts(monkeypatch, tmp_path):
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
        futures = [executor.submit(mail.reconcile, f"a{i}") for i in range(1, 5)]
        for future in futures:
            future.result()
    elapsed = time.perf_counter() - start

    results = [
        mail.dispatch("history", {"account": f"a{i}"}, actor, rules, policy)
        for i in range(1, 5)
    ]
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
    client.preview.return_value = {"version": "v1", "draft_id": DRAFT_ID, "body": "hello"}

    def slow_send(draft_id, version):
        time.sleep(0.05)
        return {}

    client.send.side_effect = slow_send
    preview = call("preview", ADMIN, draft_id=DRAFT_ID)

    def run_send(req_id):
        return call("send", ADMIN, request_id=req_id, draft_id=DRAFT_ID, version=preview["version"])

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
        with mail.JOURNAL_LOCK:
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


def test_backup_journal_uses_delete_mode_and_is_readable_in_readonly_dir(client, tmp_path):
    client.flag.return_value = {"identity": ID, "undo": {"flag": "seen", "enabled": False}}
    call("flag", request_id="bk-delete-1", memory_id="4", flag="seen", enabled=True)

    # Live journal must remain in WAL mode.
    with mail.JOURNAL_LOCK, mail._journal_conn() as live:
        assert live.execute("PRAGMA journal_mode").fetchone()[0] == "wal"

    snap = mail.backup_journal()
    ro_dir = tmp_path / "ro-backup"
    ro_dir.mkdir(mode=0o700)
    ro_snap = ro_dir / "actions.sqlite"
    try:
        shutil.copyfile(snap, ro_snap)
    finally:
        os.unlink(snap)

    header = ro_snap.read_bytes()[:20]
    assert (header[18], header[19]) == (1, 1)

    os.chmod(ro_snap, 0o400)
    os.chmod(ro_dir, 0o500)
    try:
        uri = ro_snap.resolve().as_uri() + "?mode=ro"
        conn = sqlite3.connect(uri, uri=True)
        try:
            assert conn.execute("PRAGMA journal_mode").fetchone() == ("delete",)
            assert conn.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
            assert conn.execute("SELECT COUNT(*) FROM actions").fetchone()[0] == 1
        finally:
            conn.close()
        assert sorted(p.name for p in ro_dir.iterdir()) == ["actions.sqlite"]
    finally:
        os.chmod(ro_dir, 0o700)
        os.chmod(ro_snap, 0o600)


def test_backup_journal_failure_raises_500_and_cleans_sidecars(client, monkeypatch):
    client.flag.return_value = {"identity": ID, "undo": {"flag": "seen", "enabled": False}}
    call("flag", request_id="bk-fail-mode-1", memory_id="4", flag="seen", enabled=True)

    created = {}
    real_connect = sqlite3.connect

    class FakeCursor:
        def fetchone(self):
            return ("wal",)

    class FailingDeleteModeConnection(sqlite3.Connection):
        def execute(self, sql, *args, **kwargs):
            if "journal_mode=delete" in sql.lower():
                for suffix in ("-wal", "-shm", "-journal"):
                    with open(created["path"] + suffix, "wb") as fh:
                        fh.write(b"stale")
                return FakeCursor()
            return super().execute(sql, *args, **kwargs)

    def patched_connect(database, *args, **kwargs):
        if "mail-journal-backup-" in str(database):
            created["path"] = str(database)
            kwargs.setdefault("factory", FailingDeleteModeConnection)
        return real_connect(database, *args, **kwargs)

    monkeypatch.setattr(mail.sqlite3, "connect", patched_connect)

    with pytest.raises(mail.Error, match="DELETE") as exc_info:
        mail.backup_journal()
    assert exc_info.value.status == 500
    assert "path" in created
    for suffix in ("", "-wal", "-shm", "-journal"):
        assert not os.path.exists(created["path"] + suffix)


def test_restored_journal_preserves_send_guard_undo_and_reconcile(client, monkeypatch, tmp_path):
    # 1. Record a send (for duplicate-send guard)
    client.preview.side_effect = lambda draft: dict(version="v1", draft_id=draft)
    client.send.return_value = {}
    preview = call("preview", ADMIN, draft_id=DRAFT_ID)
    call("send", ADMIN, request_id="send-1", draft_id=DRAFT_ID, version=preview["version"])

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
    preview2 = call("preview", ADMIN, draft_id=DRAFT_ID)
    with pytest.raises(mail.Error, match="Send already attempted"):
        call("send", ADMIN, request_id="send-2", draft_id=DRAFT_ID, version=preview2["version"])
    assert client.send.call_count == 1

    # Undo state for flag-1 is preserved
    call("undo", request_id="undo-1", action_id=flagged["action_id"])
    client.flag.assert_called_with(ID, "seen", False)

    # Pending relocation is reconciled on reconcile_pending_accounts()
    mail.reconcile_pending_accounts()
    actions = call("history")["actions"]
    archive_row = next(a for a in actions if a["action"] == "archive")
    assert archive_row["status"] == "completed"
    assert backend.call_count == 2


def _extract_restore_script(doc_relpath):
    import re
    import textwrap
    from pathlib import Path

    repo_root = Path(__file__).resolve().parent.parent
    text = (repo_root / doc_relpath).read_text(encoding="utf-8")
    match = re.search(r"mail-actions -c '\n(.*?)\n[ ]*'", text, re.DOTALL)
    assert match is not None, f"Restore shell snippet not found in {doc_relpath}"
    return textwrap.dedent(match.group(1)).strip()


def _run_restore_script(script, journal_dir, restore_dir):
    import subprocess

    adapted = (
        script.replace("/journal", str(journal_dir))
        .replace("/restore", str(restore_dir))
    )
    return subprocess.run(
        ["/bin/sh", "-c", adapted],
        capture_output=True,
        text=True,
        check=False,
    )


def _spawn_mail_actions_server(journal_path):
    import socket
    import subprocess
    import sys
    from pathlib import Path

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]

    worker_dir = str(Path(__file__).resolve().parent)
    code = (
        "import os, mail_actions\n"
        "os.umask(0o077)\n"
        f"mail_actions.JOURNAL = {str(journal_path)!r}\n"
        f"mail_actions.run_server(host='127.0.0.1', port={port})\n"
    )
    env = dict(os.environ, PYTHONPATH=worker_dir)
    proc = subprocess.Popen(
        [sys.executable, "-c", code],
        cwd=worker_dir,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            out, err = proc.communicate(timeout=2)
            raise AssertionError(
                f"mail_actions exited early rc={proc.returncode} stdout={out!r} stderr={err!r}"
            )
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                return proc, port
        except OSError:
            time.sleep(0.05)
    proc.kill()
    out, err = proc.communicate(timeout=2)
    raise AssertionError(
        f"mail_actions did not bind port {port} in time stdout={out!r} stderr={err!r}"
    )


def test_sigterm_graceful_shutdown_checkpoints_wal_and_allows_inplace_restore(client, tmp_path):
    import signal
    import stat

    # Create a backup snapshot to restore into the stopped journal directory.
    client.flag.return_value = {"identity": ID, "undo": {"flag": "seen", "enabled": False}}
    call("flag", request_id="flag-restore-1", memory_id="4", flag="seen", enabled=True)
    snap = mail.backup_journal()
    restore_dir = tmp_path / "restore"
    restore_dir.mkdir()
    backup_target = restore_dir / "actions.sqlite"
    try:
        shutil.copyfile(snap, backup_target)
    finally:
        os.unlink(snap)
    expected_bytes = backup_target.read_bytes()

    journal_dir = tmp_path / "journal-vol"
    journal_dir.mkdir()
    journal_path = journal_dir / "actions.sqlite"
    wal_path = journal_dir / "actions.sqlite-wal"
    shm_path = journal_dir / "actions.sqlite-shm"

    proc, _ = _spawn_mail_actions_server(journal_path)
    try:
        assert journal_path.exists()
        assert wal_path.exists() and shm_path.exists()
        proc.send_signal(signal.SIGTERM)
        stdout, stderr = proc.communicate(timeout=5)
        assert proc.returncode == 0, f"stdout={stdout!r} stderr={stderr!r}"
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.communicate(timeout=2)

    assert not wal_path.exists()
    assert not shm_path.exists()

    script = _extract_restore_script("README.md")
    result = _run_restore_script(script, journal_dir, restore_dir)
    assert result.returncode == 0, f"stderr={result.stderr!r}"
    assert result.stderr == ""
    assert stat.S_IMODE(journal_path.stat().st_mode) == 0o600
    assert journal_path.read_bytes() == expected_bytes


@pytest.mark.parametrize("sig_name", ["SIGTERM", "SIGINT"])
def test_repeated_shutdown_signals_are_idempotent_and_remove_wal_sidecars(tmp_path, sig_name):
    import signal

    sig = getattr(signal, sig_name)
    journal_dir = tmp_path / f"journal-{sig_name.lower()}"
    journal_dir.mkdir()
    journal_path = journal_dir / "actions.sqlite"
    wal_path = journal_dir / "actions.sqlite-wal"
    shm_path = journal_dir / "actions.sqlite-shm"

    proc, _ = _spawn_mail_actions_server(journal_path)
    try:
        assert wal_path.exists() and shm_path.exists()
        proc.send_signal(sig)
        # Send a second signal immediately to confirm handler idempotency.
        try:
            proc.send_signal(sig)
        except ProcessLookupError:
            pass
        stdout, stderr = proc.communicate(timeout=5)
        assert proc.returncode == 0, f"stdout={stdout!r} stderr={stderr!r}"
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.communicate(timeout=2)

    assert not wal_path.exists()
    assert not shm_path.exists()


@pytest.mark.parametrize(
    "stale_sidecars",
    [
        ("actions.sqlite-wal",),
        ("actions.sqlite-shm",),
        ("actions.sqlite-wal", "actions.sqlite-shm"),
    ],
)
def test_restore_command_reports_actionable_stderr_when_wal_sidecars_remain(tmp_path, stale_sidecars):
    readme_script = _extract_restore_script("README.md")
    docs_script = _extract_restore_script("docs/mail.md")
    assert readme_script == docs_script

    journal_dir = tmp_path / "journal-vol"
    restore_dir = tmp_path / "restore"
    journal_dir.mkdir()
    restore_dir.mkdir()
    journal_path = journal_dir / "actions.sqlite"
    journal_path.write_bytes(b"existing-journal")
    (restore_dir / "actions.sqlite").write_bytes(b"backup-journal")
    for sidecar in stale_sidecars:
        (journal_dir / sidecar).write_bytes(b"stale")

    result = _run_restore_script(readme_script, journal_dir, restore_dir)
    assert result.returncode == 1
    assert "Refusing to overwrite" in result.stderr
    assert "mail-actions" in result.stderr
    assert "-wal" in result.stderr and "-shm" in result.stderr
    assert journal_path.read_bytes() == b"existing-journal"


def test_history_is_readonly_and_wakes_background_reconciler(client, monkeypatch):
    moved = dict(ID, uid=9, folder="Archive")
    client.archive.return_value = {"identity": moved, "undo": {"folder": "INBOX"}}
    monkeypatch.setattr(mail, "backend", Mock(side_effect=TimeoutError()))
    with pytest.raises(mail.Error, match="Index update pending"):
        call("archive", request_id="ro-1", memory_id="4")

    # History performs zero synchronous /mail/relocate POSTs.
    relocate_done = threading.Event()
    backend_calls = []

    def tracking_backend(route, **kwargs):
        backend_calls.append((route, kwargs))
        relocate_done.set()
        return {}

    monkeypatch.setattr(mail, "backend", tracking_backend)
    mail._RECONCILE_WAKE.clear()
    hist = call("history")
    assert backend_calls == []
    assert hist["actions"][0]["status"] == "sync_pending"
    assert mail._RECONCILE_WAKE.is_set()

    # Background reconciler with a long 30s interval wakes promptly on POST /history.
    mail._RECONCILE_WAKE.clear()
    stop_event = threading.Event()
    thread = mail.start_reconciler(interval=30.0, stop_event=stop_event)
    try:
        t0 = time.perf_counter()
        hist2 = call("history")
        history_elapsed = time.perf_counter() - t0
        assert history_elapsed < 0.2
        assert hist2["actions"][0]["status"] in ("sync_pending", "completed")
        assert relocate_done.wait(timeout=2.0)
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            if call("history")["actions"][0]["status"] == "completed":
                break
            time.sleep(0.01)
        assert call("history")["actions"][0]["status"] == "completed"
        assert len(backend_calls) == 1
        assert backend_calls[0][0] == "relocate"
    finally:
        stop_event.set()
        thread.join(timeout=1.0)


def test_concurrent_same_account_writes_on_distinct_messages_run_in_parallel(client, monkeypatch):
    monkeypatch.setattr(
        mail.worker,
        "fetch_backend_memory",
        lambda mid: {
            "id": mid,
            "metadata": dict(ID, uid=int(mid), message_id=f"{mid}@example.org"),
        },
    )

    in_flight = 0
    max_in_flight = 0
    guard = threading.Lock()

    def slow_flag(current, flag, enabled):
        nonlocal in_flight, max_in_flight
        with guard:
            in_flight += 1
            max_in_flight = max(max_in_flight, in_flight)
        try:
            time.sleep(0.15)
        finally:
            with guard:
                in_flight -= 1
        return {"identity": current, "undo": {"flag": flag, "enabled": not enabled}}

    client.flag.side_effect = slow_flag

    start = time.perf_counter()
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as executor:
        futures = [
            executor.submit(
                call,
                "flag",
                memory_id=str(i),
                request_id=f"par-{i}",
                flag="seen",
                enabled=True,
            )
            for i in range(1, 5)
        ]
        results = [future.result() for future in futures]
    elapsed = time.perf_counter() - start

    assert all(res["status"] == "completed" for res in results)
    assert max_in_flight >= 2
    assert elapsed < 0.45
    assert mail._REQUEST_LOCKS._entries == {}
    assert mail._TARGET_LOCKS._entries == {}


def test_concurrent_same_account_same_target_writes_are_serialized(client):
    in_flight = 0
    max_in_flight = 0
    guard = threading.Lock()

    def slow_flag(current, flag, enabled):
        nonlocal in_flight, max_in_flight
        with guard:
            in_flight += 1
            max_in_flight = max(max_in_flight, in_flight)
        try:
            time.sleep(0.06)
        finally:
            with guard:
                in_flight -= 1
        return {"identity": current, "undo": {"flag": flag, "enabled": not enabled}}

    client.flag.side_effect = slow_flag

    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as executor:
        futures = [
            executor.submit(
                call,
                "flag",
                memory_id="4",
                request_id=f"ser-{i}",
                flag="seen",
                enabled=True,
            )
            for i in range(3)
        ]
        results = [future.result() for future in futures]

    assert all(res["status"] == "completed" for res in results)
    assert max_in_flight == 1
    assert mail._REQUEST_LOCKS._entries == {}
    assert mail._TARGET_LOCKS._entries == {}


def test_write_claims_inflight_relocation_preventing_double_post_and_not_blocking_others(client, monkeypatch):
    monkeypatch.setattr(
        mail.worker,
        "fetch_backend_memory",
        lambda mid: {
            "id": mid,
            "metadata": dict(ID, uid=int(mid), message_id=f"{mid}@example.org"),
        },
    )
    client.archive.side_effect = lambda cur: {
        "identity": dict(cur, folder="Archive", uid=cur["uid"] + 100),
        "undo": {"folder": "INBOX"},
    }
    client.flag.side_effect = lambda cur, flag, enabled: {
        "identity": cur,
        "undo": {"flag": flag, "enabled": not enabled},
    }

    relocate_entered = threading.Event()
    release_relocate = threading.Event()
    relocate_calls = []

    def blocking_backend(route, **kwargs):
        assert route == "relocate"
        relocate_calls.append(kwargs["memory_id"])
        relocate_entered.set()
        assert release_relocate.wait(timeout=5.0)
        return {}

    monkeypatch.setattr(mail, "backend", blocking_backend)

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
        archive_future = executor.submit(call, "archive", request_id="move-4", memory_id="4")
        assert relocate_entered.wait(timeout=2.0)

        # Concurrent reconcile must skip the already-claimed action_id (no double-POST).
        mail.reconcile("one")
        assert relocate_calls == ["4"]

        # Unrelated same-account write proceeds immediately while relocate is in flight.
        flag_other = call("flag", request_id="flag-5", memory_id="5", flag="seen", enabled=True)
        assert flag_other["status"] == "completed"

        # Same-target write fails fast with 409 because target lock was released before _reconcile_one.
        with pytest.raises(mail.Error, match="Mailbox location update pending") as exc:
            call("flag", request_id="flag-4", memory_id="4", flag="seen", enabled=True)
        assert exc.value.status == 409

        release_relocate.set()
        assert archive_future.result()["status"] == "completed"

    assert relocate_calls == ["4"]
    assert mail._IN_FLIGHT_RELOCATIONS == set()
    assert mail._REQUEST_LOCKS._entries == {}
    assert mail._TARGET_LOCKS._entries == {}


def test_list_cache_ttl_deepcopy_and_mutation_invalidation(client, monkeypatch):
    client.list.side_effect = lambda *a: dict(messages=[dict(ID, subject="cached")], next_before_uid=None)
    monkeypatch.setattr(mail, "backend", Mock(return_value={"ids": ["4"]}))
    now = [100.0]
    monkeypatch.setattr(mail.time, "monotonic", lambda: now[0])

    first = call("list")
    first["messages"][0]["subject"] = "mutated-by-caller"
    second = call("list")
    assert second["messages"][0]["subject"] == "cached"
    assert client.list.call_count == 1

    # Different folder misses cache.
    call("list", folder="Archive")
    assert client.list.call_count == 2

    # Mutating action invalidates account's cached reads immediately.
    client.flag.return_value = {"identity": ID, "undo": {"flag": "seen", "enabled": False}}
    call("flag", request_id="inv-1", memory_id="4", flag="seen", enabled=True)
    call("list")
    assert client.list.call_count == 3

    # Entry expires after TTL (10s).
    now[0] += mail.LIST_CACHE_TTL_SECONDS + 0.1
    call("list")
    assert client.list.call_count == 4


def test_handler_http11_keep_alive_and_stat_cached_policy(client, monkeypatch, tmp_path):
    import http.client
    policy_path = tmp_path / "mail-actions.json"
    policy_path.write_text(json.dumps(POLICY))
    monkeypatch.setattr(mail, "POLICY", str(policy_path))
    client.list.return_value = dict(messages=[dict(ID, subject="ok")], next_before_uid=None)
    monkeypatch.setattr(mail, "backend", Mock(return_value={"ids": ["4"]}))

    server = ThreadingHTTPServer(("127.0.0.1", 0), mail.Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    conn = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=5)
    try:
        assert mail.Handler.protocol_version == "HTTP/1.1"
        body = json.dumps({"account": "one"}).encode()
        headers = {"Authorization": "Bearer " + TOKEN, "Content-Type": "application/json"}
        conn.request("POST", "/list", body=body, headers=headers)
        r1 = conn.getresponse()
        data1 = r1.read()
        assert r1.status == 200
        assert r1.getheader("Content-Length") == str(len(data1))
        sock1 = conn.sock

        # Second request reuses same TCP connection.
        conn.request("POST", "/accounts", body=b"{}", headers=headers)
        r2 = conn.getresponse()
        data2 = r2.read()
        assert r2.status == 200
        assert r2.getheader("Content-Length") == str(len(data2))
        assert conn.sock is sock1

        # Policy reload when file changes (size/mtime_ns).
        updated_policy = json.loads(json.dumps(POLICY))
        updated_policy["agents"]["agent"]["accounts"] = {}
        policy_path.write_text(json.dumps(updated_policy))
        conn.request("POST", "/list", body=body, headers=headers)
        r3 = conn.getresponse()
        r3.read()
        assert r3.status == 403
        assert r3.getheader("Connection") is None
        assert conn.sock is sock1
    finally:
        conn.close()
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_handler_http11_closes_connection_on_unconsumed_body(client, monkeypatch, tmp_path):
    import http.client
    import socket

    policy_path = tmp_path / "mail-actions.json"
    policy_path.write_text(json.dumps(POLICY))
    monkeypatch.setattr(mail, "POLICY", str(policy_path))
    client.list.return_value = dict(messages=[dict(ID, subject="ok")], next_before_uid=None)
    monkeypatch.setattr(mail, "backend", Mock(return_value={"ids": ["4"]}))

    server = ThreadingHTTPServer(("127.0.0.1", 0), mail.Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    port = server.server_address[1]

    def send_raw(raw_request, shutdown_wr=False):
        with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
            sock.settimeout(5)
            sock.sendall(raw_request)
            if shutdown_wr:
                sock.shutdown(socket.SHUT_WR)
            chunks = []
            while True:
                chunk = sock.recv(65536)
                if not chunk:
                    break
                chunks.append(chunk)
        return b"".join(chunks)

    try:
        # 401 with unread JSON body -> Connection: close and socket closed.
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            conn.request(
                "POST",
                "/list",
                body=b'{"account":"one"}',
                headers={"Authorization": "Bearer wrong", "Content-Type": "application/json"},
            )
            r = conn.getresponse()
            r.read()
            assert r.status == 401
            assert (r.getheader("Connection") or "").lower() == "close"
            assert r.will_close is True
            assert conn.sock is None
        finally:
            conn.close()

        # 403 on /backup (early authz reject before reading body) -> Connection: close.
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            conn.request(
                "POST",
                "/backup",
                body=b'{"extra":"payload"}',
                headers={"Authorization": "Bearer " + TOKEN, "Content-Type": "application/json"},
            )
            r = conn.getresponse()
            r.read()
            assert r.status == 403
            assert (r.getheader("Connection") or "").lower() == "close"
            assert r.will_close is True
            assert conn.sock is None
        finally:
            conn.close()

        # 413 oversized Content-Length -> Connection: close and server closes socket.
        raw_413 = send_raw(
            f"POST /list HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{port}\r\n"
            f"Authorization: Bearer {TOKEN}\r\n"
            f"Content-Length: 300000\r\n"
            f"\r\n"
            f'{{"account":"one"}}'.encode()
        )
        head_413 = raw_413.split(b"\r\n\r\n", 1)[0].decode("iso-8859-1")
        assert head_413.startswith("HTTP/1.1 413 ")
        assert "connection: close" in head_413.lower()

        # Malformed Content-Length -> Connection: close and server closes socket.
        raw_bad_cl = send_raw(
            f"POST /list HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{port}\r\n"
            f"Authorization: Bearer {TOKEN}\r\n"
            f"Content-Length: not-a-number\r\n"
            f"\r\n"
            f'{{"account":"one"}}'.encode()
        )
        head_bad_cl = raw_bad_cl.split(b"\r\n\r\n", 1)[0].decode("iso-8859-1")
        assert head_bad_cl.startswith("HTTP/1.1 503 ")
        assert "connection: close" in head_bad_cl.lower()

        # Transfer-Encoding: chunked on /backup -> Connection: close and server closes socket.
        raw_te = send_raw(
            f"POST /backup HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{port}\r\n"
            f"Authorization: Bearer {ADMIN}\r\n"
            f"Transfer-Encoding: chunked\r\n"
            f"\r\n"
            f"0\r\n\r\n".encode()
        )
        head_te = raw_te.split(b"\r\n\r\n", 1)[0].decode("iso-8859-1")
        assert head_te.startswith("HTTP/1.1 200 ")
        assert "connection: close" in head_te.lower()

        # Short read on /backup -> Connection: close and server closes socket.
        raw_short = send_raw(
            f"POST /backup HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{port}\r\n"
            f"Authorization: Bearer {ADMIN}\r\n"
            f"Content-Length: 10\r\n"
            f"\r\n"
            f"abc".encode(),
            shutdown_wr=True,
        )
        head_short = raw_short.split(b"\r\n\r\n", 1)[0].decode("iso-8859-1")
        assert head_short.startswith("HTTP/1.1 200 ")
        assert "connection: close" in head_short.lower()

        # Valid 200 and post-read 403 requests still reuse the same HTTP/1.1 connection.
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            headers = {"Authorization": "Bearer " + TOKEN, "Content-Type": "application/json"}
            conn.request("POST", "/accounts", body=b"{}", headers=headers)
            r1 = conn.getresponse()
            r1.read()
            assert r1.status == 200
            assert r1.getheader("Connection") is None
            sock1 = conn.sock
            assert sock1 is not None

            # Post-read 403 (unknown account grant checked inside dispatch after body read).
            conn.request("POST", "/list", body=b'{"account":"other"}', headers=headers)
            r2 = conn.getresponse()
            r2.read()
            assert r2.status == 403
            assert r2.getheader("Connection") is None
            assert conn.sock is sock1

            # Subsequent valid 200 still succeeds on the same reused socket.
            conn.request("POST", "/accounts", body=b"{}", headers=headers)
            r3 = conn.getresponse()
            r3.read()
            assert r3.status == 200
            assert r3.getheader("Connection") is None
            assert conn.sock is sock1
        finally:
            conn.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_journal_connection_reused_across_requests_without_reinit(client, monkeypatch):
    mail._close_journal_conn()
    real_connect = sqlite3.connect
    real_init = mail._init_journal
    connect_calls = []
    init_calls = []

    def counting_connect(*args, **kwargs):
        connect_calls.append((args, kwargs))
        return real_connect(*args, **kwargs)

    def counting_init(db):
        init_calls.append(db)
        return real_init(db)

    monkeypatch.setattr(mail.sqlite3, "connect", counting_connect)
    monkeypatch.setattr(mail, "_init_journal", counting_init)

    client.flag.return_value = {"identity": ID, "undo": {"flag": "seen", "enabled": False}}
    call("flag", request_id="reuse-1", memory_id="4", flag="seen", enabled=True)
    first_conn = mail._JOURNAL_CONN
    assert first_conn is not None
    assert len(connect_calls) == 1
    assert len(init_calls) == 1

    call("flag", request_id="reuse-2", memory_id="4", flag="seen", enabled=False)
    call("history")
    mail.reconcile_pending_accounts()

    assert mail._JOURNAL_CONN is first_conn
    assert len(connect_calls) == 1
    assert len(init_calls) == 1

    # Public journal() still returns an independent handle safe for closing(journal()).
    with mail.closing(mail.journal()) as fresh:
        assert fresh is not first_conn
        assert fresh.execute("SELECT COUNT(*) FROM actions").fetchone()[0] == 2
    assert call("history")["actions"]
    assert mail._JOURNAL_CONN is first_conn


def test_journal_path_change_closes_old_handle_and_opens_new_connection(client, monkeypatch, tmp_path):
    mail._close_journal_conn()
    client.flag.return_value = {"identity": ID, "undo": {"flag": "seen", "enabled": False}}
    call("flag", request_id="swap-1", memory_id="4", flag="seen", enabled=True)
    old_conn = mail._JOURNAL_CONN
    assert old_conn is not None

    second_path = str(tmp_path / "second-journal.sqlite")
    monkeypatch.setattr(mail, "JOURNAL", second_path)

    hist = call("history")
    assert hist == {"actions": []}
    new_conn = mail._JOURNAL_CONN
    assert new_conn is not None
    assert new_conn is not old_conn
    assert mail._JOURNAL_PATH == second_path

    with pytest.raises(sqlite3.ProgrammingError):
        old_conn.execute("SELECT 1")


def test_failed_sql_rolls_back_and_leaves_reused_connection_usable(client):
    mail._close_journal_conn()
    client.flag.return_value = {"identity": ID, "undo": {"flag": "seen", "enabled": False}}
    first = call("flag", request_id="rb-1", memory_id="4", flag="seen", enabled=True)
    reused_conn = mail._JOURNAL_CONN
    assert reused_conn is not None

    # IntegrityError inside a multi-statement write rolls back cleanly and keeps the handle usable.
    with pytest.raises(sqlite3.IntegrityError):
        with mail.JOURNAL_LOCK, mail._journal_conn() as db, db:
            db.execute(
                """INSERT INTO actions(action_id,actor,account,action,request_id,fingerprint,target,status)
                   VALUES('temp-row','agent','one','flag','temp-req','fp','memory:4','pending')"""
            )
            db.execute(
                """INSERT INTO actions(action_id,actor,account,action,request_id,fingerprint,target,status)
                   VALUES(?,'agent','one','flag','dup-req','fp','memory:4','pending')""",
                (first["action_id"],),
            )

    assert mail._JOURNAL_CONN is reused_conn
    assert not reused_conn.in_transaction
    with mail.JOURNAL_LOCK, mail._journal_conn() as db:
        assert db.execute("SELECT 1 FROM actions WHERE action_id='temp-row'").fetchone() is None

    second = call("flag", request_id="rb-2", memory_id="4", flag="seen", enabled=False)
    assert second["status"] == "completed"
    assert mail._JOURNAL_CONN is reused_conn

    # Connection-level DatabaseError closes and resets the cached handle so the next call recovers.
    with pytest.raises(sqlite3.OperationalError):
        with mail.JOURNAL_LOCK, mail._journal_conn() as db:
            db.execute("SELECT * FROM nonexistent_table")

    assert mail._JOURNAL_CONN is None
    with pytest.raises(sqlite3.ProgrammingError):
        reused_conn.execute("SELECT 1")

    actions = call("history")["actions"]
    assert len(actions) == 2
    assert mail._JOURNAL_CONN is not None
    assert mail._JOURNAL_CONN is not reused_conn


def test_journal_query_plans_use_targeted_indexes(client):
    mail._close_journal_conn()
    call("history")
    with mail.JOURNAL_LOCK, mail._journal_conn() as db:
        plans = {
            "pending_relocation": [
                r["detail"]
                for r in db.execute(
                    "EXPLAIN QUERY PLAN SELECT 1 FROM actions "
                    "WHERE account=? AND target=? AND relocation IS NOT NULL",
                    ("one", "memory:4"),
                ).fetchall()
            ],
            "duplicate_send": [
                r["detail"]
                for r in db.execute(
                    "EXPLAIN QUERY PLAN SELECT 1 FROM actions "
                    "WHERE account=? AND action='send' AND status <> 'rejected' AND target=?",
                    ("one", "draft:abc"),
                ).fetchall()
            ],
            "reversal_clear": [
                r["detail"]
                for r in db.execute(
                    "EXPLAIN QUERY PLAN UPDATE actions SET reversal=NULL "
                    "WHERE account=? AND target=?",
                    ("one", "memory:4"),
                ).fetchall()
            ],
            "reconcile_pending_accounts": [
                r["detail"]
                for r in db.execute(
                    "EXPLAIN QUERY PLAN SELECT DISTINCT account FROM actions "
                    "WHERE relocation IS NOT NULL ORDER BY account"
                ).fetchall()
            ],
            "reconcile_one": [
                r["detail"]
                for r in db.execute(
                    "EXPLAIN QUERY PLAN SELECT action_id, relocation FROM actions "
                    "WHERE account=? AND relocation IS NOT NULL "
                    "ORDER BY sync_attempts, rowid LIMIT 1",
                    ("one",),
                ).fetchall()
            ],
            "reconcile_one_inflight": [
                r["detail"]
                for r in db.execute(
                    "EXPLAIN QUERY PLAN SELECT action_id, relocation FROM actions "
                    "WHERE account=? AND relocation IS NOT NULL AND action_id NOT IN (?,?) "
                    "ORDER BY sync_attempts, rowid LIMIT 1",
                    ("one", "a1", "a2"),
                ).fetchall()
            ],
            "history": [
                r["detail"]
                for r in db.execute(
                    "EXPLAIN QUERY PLAN SELECT action_id, actor, account, action, status, "
                    "created_at, target, (reversal IS NOT NULL AND status='completed') AS undoable, "
                    "result FROM actions WHERE account IN (?) AND (actor=? OR ?='dashboard') "
                    "ORDER BY rowid DESC LIMIT ?",
                    ("one", "agent", "agent", 20),
                ).fetchall()
            ],
        }

    assert any("SEARCH actions USING INDEX idx_actions_account_target" in d for d in plans["pending_relocation"])
    assert any("SEARCH actions USING INDEX idx_actions_account_target" in d for d in plans["duplicate_send"])
    assert any("SEARCH actions USING INDEX idx_actions_account_target" in d for d in plans["reversal_clear"])
    assert any("idx_actions_relocation_pending" in d for d in plans["reconcile_pending_accounts"])
    assert any("SEARCH actions USING INDEX idx_actions_relocation_pending" in d for d in plans["reconcile_one"])
    assert any("SEARCH actions USING INDEX idx_actions_relocation_pending" in d for d in plans["reconcile_one_inflight"])
    assert any("SEARCH actions USING INDEX idx_actions_account" in d for d in plans["history"])
    for name, details in plans.items():
        assert "SCAN actions" not in details, f"unindexed table scan in {name}: {details}"


def test_backup_runs_integrity_check_outside_journal_lock(client, monkeypatch):
    client.flag.return_value = {"identity": ID, "undo": {"flag": "seen", "enabled": False}}
    call("flag", request_id="bk-lock-1", memory_id="4", flag="seen", enabled=True)

    observed = {}
    real_connect = sqlite3.connect

    class ObservingConnection(sqlite3.Connection):
        def execute(self, sql, *args, **kwargs):
            if "integrity_check" in sql.lower():
                observed["integrity_check_locked"] = mail.JOURNAL_LOCK.locked()
            return super().execute(sql, *args, **kwargs)

    def patched_connect(database, *args, **kwargs):
        if "mail-journal-backup-" in str(database):
            kwargs.setdefault("factory", ObservingConnection)
        return real_connect(database, *args, **kwargs)

    monkeypatch.setattr(mail.sqlite3, "connect", patched_connect)

    snap = mail.backup_journal()
    try:
        assert observed.get("integrity_check_locked") is False
    finally:
        os.unlink(snap)

