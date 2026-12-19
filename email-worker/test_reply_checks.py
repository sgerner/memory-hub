from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
import email
from email import policy
from email.utils import formatdate
from unittest.mock import Mock

import pytest

import gmail_actions
import imap_actions
import mail_actions as mail
import reply_checks as checks

USER = "me@example.org"
HEADERS = {"From": "Sam <sam@example.org>", "To": USER, "Date": formatdate(),
           "Subject": "A question", "Message-ID": "<m@example.org>"}
ID = dict(account="personal", uid=7, folder="[Gmail]/All Mail",
          uidvalidity="2", message_id="m@example.org")
CONFIG = {"name": "personal", "user": USER, "password": "fake", "host": "imap.example.org"}


def raw(**extra):
    return "".join(f"{k}: {v}\r\n" for k, v in {**HEADERS, **extra}.items()).encode()


@pytest.mark.parametrize("fields", [
    {"To": "someone@example.org"}, {"To": USER + ", second@example.org"},
    {"From": USER}, {"Cc": USER}, {"Bcc": USER}, {"List-Id": "<list>"},
    {"Auto-Submitted": "auto-generated"}, {"Precedence": "bulk"},
    {"Sender": "third@example.org"}, {"Reply-To": "other@example.org"},
    {"Reply-To": "sam@example.org, second@example.org"},
    {"Message-ID": "<other@example.org>"},
])
def test_reject_ambiguous_automated_or_mismatched_headers(fields):
    msg = email.message_from_bytes(raw(**fields), policy=policy.default)
    assert "blocked" in checks.inspect_headers(msg, ID, [USER], [], formatdate())


@pytest.mark.parametrize("folder,expected", [
    (None, None), ("INBOX", "superseded"), ("[Gmail]/All Mail", "superseded"),
    ("Sent", "answered"), ("Drafts", "existing_draft"),
    ("gmail_new", "superseded"), ("gmail_draft", "existing_draft"), ("gmail_ok", None),
    ("gmail_sent", "answered"),
])
def test_imap_canonical_all_mail_and_live_inbox(monkeypatch, folder, expected):
    provider = imap_actions.Provider(CONFIG)
    client = Mock()
    client.has_capability.return_value = (folder or "").startswith("gmail")
    monkeypatch.setattr(provider, "_connect", lambda: nullcontext(client))
    client.list_folders.return_value = [
        ([b"\\All"], b"/", ID["folder"]), ([], b"/", "INBOX"),
        ([b"\\Sent"], b"/", "Sent"), ([b"\\Drafts"], b"/", "Drafts")]
    def select(name, readonly):
        assert readonly
        client.folder = name
        return {b"UIDVALIDITY": 2 if name == ID["folder"] else 5}

    def search(criteria):
        if criteria == ["HEADER", "Message-ID", "m@example.org"]:
            assert client.folder == "INBOX"
            return [11]
        if criteria == ["X-GM-THRID", 1234]:
            if client.folder == ID["folder"]:
                return [6, 7, 8] if folder == "gmail_new" else [6, 7]
            if client.folder == "Sent":
                return [20]
            assert client.folder == "Drafts"
            return [5] if folder == "gmail_draft" else []
        assert criteria == ["OR", "HEADER", "In-Reply-To", "m@example.org",
                            "HEADER", "References", "m@example.org"]
        return [12] if client.folder == folder else []

    def fetch(uids, fields):
        if client.folder == "Sent":
            assert fields == ["INTERNALDATE"] and uids == [20]
            delta = timedelta(minutes=1 if folder == "gmail_sent" else -1)
            return {20: {b"INTERNALDATE": datetime.now(timezone.utc) + delta}}
        assert uids == ([7] if client.folder == ID["folder"] else [11])
        if fields == ["X-GM-THRID"]:
            return {7: {b"X-GM-THRID": 1234}}
        assert "RFC822.HEADER" in fields
        return {uids[0]: {b"RFC822.HEADER": raw(**{"Reply-To": "sam@example.org"}),
                           b"FLAGS": [b"\\Seen"], b"INTERNALDATE": datetime.now(timezone.utc)}}
    client.select_folder.side_effect = select
    client.search.side_effect = search
    client.fetch.side_effect = fetch
    result = checks.imap_reply(provider, ID, [])
    if expected:
        assert result == {"blocked": expected}
    else:
        assert result["reply_to"] == "sam@example.org" and result["flags"] == [r"\Seen"]
        assert client.folder == "Drafts"
        client.list_folders.return_value.pop()
        assert checks.imap_reply(provider, ID, []) == {"blocked": "partial"}
    client.append.assert_not_called()


@pytest.mark.parametrize("label,expected", [
    ("DRAFT", "existing_draft"), ("SENT", "answered"), ("INBOX", "superseded"), (None, None)])
def test_gmail_live_thread(monkeypatch, label, expected):
    provider = gmail_actions.Gmail(dict(CONFIG, client_id="fake", client_secret="fake", refresh_token="fake"))
    message = dict(id="x", labelIds=["INBOX"], internalDate="1000", threadId="t",
                   payload={"headers": [dict(name=k, value=v) for k, v in HEADERS.items()]})
    def request(method, path, params):
        assert method == "GET"
        if path == "/users/me/messages":
            return {"messages": [{"id": "x"}]}
        if path == "/users/me/messages/x":
            assert {"To", "Reply-To", "Cc", "Auto-Submitted"} <= set(params["metadataHeaders"])
            return message
        assert path == "/users/me/threads/t"
        rows = [message]
        if label:
            rows.append(dict(id="y", labelIds=[label], internalDate="1001"))
        return {"messages": rows}
    monkeypatch.setattr(provider, "_api_request", request)
    result = checks.gmail_reply(provider, ID, [])
    if expected:
        assert result == {"blocked": expected}
    else:
        assert result["reply_to"] == "sam@example.org" and result["flags"] == [r"\Seen"]


def test_list_requires_both_scopes_and_complete_ingestion(monkeypatch):
    def check(grants):
        return mail.dispatch("list", dict(account="personal", reply_to_id="42"), "agent",
                             {"personal": grants}, {"accounts": {"personal": {}}})["reply"]
    for grants in (["list"], ["draft"]):
        with pytest.raises(mail.Error) as err:
            check(grants)
        assert err.value.status == 403
    monkeypatch.setattr(mail, "provider", Mock(return_value="fake"))
    monkeypatch.setattr(checks, "imap_reply", Mock(return_value={"blocked": "answered"}))
    metadata = ID.copy()
    monkeypatch.setattr(mail.worker, "fetch_backend_memory", lambda mid: dict(id=mid, metadata=metadata))
    for truncated in (None, "True"):
        metadata.update(body_truncated=truncated)
        assert check(["list", "draft"]) == {"blocked": "identity"}
    mail.provider.assert_not_called()
    metadata.update(body_truncated="False")
    assert check(["list", "draft"]) == {"blocked": "answered"}
    checks.imap_reply.assert_called_once_with("fake", ID, ["personal"])


@pytest.mark.parametrize("limit,expected", [(2, "True"), (3, "False")])
def test_ingestion_marks_truncated_body(monkeypatch, limit, expected):
    post = Mock(return_value=Mock(status_code=200))
    monkeypatch.setattr(mail.worker.session, "post", post)
    data = dict(subject="Test", date=formatdate(), to=USER, body="abc", account_name="personal",
                **{"from": "sam@example.org"}, uid=7, uidvalidity=2)
    mail.worker.push_to_memory(data, content_limit=limit)
    assert post.call_args.kwargs["json"]["metadata"]["body_truncated"] == expected
