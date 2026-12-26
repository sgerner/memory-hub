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
    received_at = datetime(2026, 3, 10, 14, 30, tzinfo=timezone.utc)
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
            return {20: {b"INTERNALDATE": received_at + delta}}
        assert uids == ([7] if client.folder == ID["folder"] else [11])
        assert fields != ["X-GM-THRID"]
        assert "RFC822.HEADER" in fields
        payload = {b"RFC822.HEADER": raw(**{"Reply-To": "sam@example.org"}),
                   b"FLAGS": [b"\\Seen"], b"INTERNALDATE": received_at}
        if "X-GM-THRID" in fields:
            payload[b"X-GM-THRID"] = 1234
        return {uids[0]: payload}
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


def _enable_imap_pool(monkeypatch, factory):
    def open_fn(host, port, ssl=True, timeout=None, client_factory=None):
        return factory()
    monkeypatch.setattr(imap_actions, "_REAL_IMAPCLIENT", factory)
    monkeypatch.setattr(imap_actions, "IMAPClient", factory)
    monkeypatch.setattr(imap_actions.worker, "IMAPClient", factory)
    monkeypatch.setattr(imap_actions, "_REAL_OPEN_IMAP_CLIENT", open_fn)
    monkeypatch.setattr(imap_actions.worker, "open_imap_client", open_fn)


class _RecordingIMAPClient:
    def __init__(self, folders, messages, gmail_ext=False):
        self.folders = list(folders)
        self.messages = messages
        self.gmail_ext = gmail_ext
        self.current = None
        self.commands = []
        self.normalise_times = True

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def login(self, _user, _password):
        self.commands.append(("LOGIN",))

    def noop(self):
        self.commands.append(("NOOP",))
        return (b"OK", [])

    def has_capability(self, cap):
        return self.gmail_ext if cap == "X-GM-EXT-1" else False

    def list_folders(self):
        self.commands.append(("LIST",))
        return list(self.folders)

    def select_folder(self, name, readonly=False):
        self.current = name
        self.commands.append(("SELECT", name, readonly))
        box = self.messages[name]
        return {b"UIDVALIDITY": box["uidvalidity"], b"EXISTS": box["exists"]}

    def search(self, criteria):
        self.commands.append(("SEARCH", self.current, list(criteria)))
        box = self.messages[self.current]
        return list(box.get("search_results", []))

    def fetch(self, uids, fields):
        self.commands.append(("FETCH", self.current, list(uids), list(fields)))
        box = self.messages[self.current]
        return {uid: dict(box["items"][uid]) for uid in uids if uid in box.get("items", {})}


def test_imap_reply_warm_inbox_wire_commands(monkeypatch):
    imap_actions.close_pooled_connections()
    try:
        received_at = datetime(2026, 4, 15, 2, 15, tzinfo=timezone.utc)
        inbox_id = dict(account="personal", uid=7, folder="INBOX",
                        uidvalidity="2", message_id="m@example.org")
        msg_payload = {
            b"RFC822.HEADER": raw(**{"Reply-To": "sam@example.org"}),
            b"FLAGS": [b"\\Seen"],
            b"INTERNALDATE": received_at,
        }
        client = _RecordingIMAPClient(
            folders=[([], b"/", "INBOX"), ([b"\\Sent"], b"/", "Sent"), ([b"\\Drafts"], b"/", "Drafts")],
            messages={
                "INBOX": {"uidvalidity": 2, "exists": 5, "items": {7: msg_payload}, "search_results": [7]},
                "Sent": {"uidvalidity": 3, "exists": 2, "items": {}, "search_results": []},
                "Drafts": {"uidvalidity": 4, "exists": 0, "items": {}, "search_results": []},
            },
        )
        search = client.search
        client.search = lambda criteria: search(criteria) if "Message-ID" in criteria else (search(criteria) and [])
        _enable_imap_pool(monkeypatch, lambda: client)
        provider = imap_actions.Provider(CONFIG)

        # First call warms the connection pool.
        first = checks.imap_reply(provider, inbox_id, [])
        assert first["reply_to"] == "sam@example.org"
        client.commands.clear()

        # Second (warm) call on a 3-folder INBOX mailbox.
        second = checks.imap_reply(provider, inbox_id, [])
        assert second["reply_to"] == "sam@example.org"

        # Exclude connection-health NOOP to count post-login check commands.
        check_cmds = [cmd for cmd in client.commands if cmd[0] != "NOOP"]
        assert [cmd[0] for cmd in check_cmds] == [
            "LIST", "SELECT", "FETCH", "SEARCH", "SEARCH", "SELECT", "SEARCH", "SELECT",
        ]
        assert sum(1 for cmd in check_cmds if cmd[0] == "SELECT" and cmd[1] == "INBOX") == 1
        # Drafts reported EXISTS == 0, so SEARCH is skipped for Drafts.
        searches = [cmd for cmd in check_cmds if cmd[0] == "SEARCH"]
        assert [cmd[1] for cmd in searches] == ["INBOX", "INBOX", "Sent"]
    finally:
        imap_actions.close_pooled_connections()


def test_imap_reply_all_mail_combines_thrid_fetch(monkeypatch):
    imap_actions.close_pooled_connections()
    try:
        received_at = datetime(2026, 1, 1, 0, 30, tzinfo=timezone.utc)
        msg_payload = {
            b"RFC822.HEADER": raw(**{"Reply-To": "sam@example.org"}),
            b"FLAGS": [b"\\Seen"],
            b"INTERNALDATE": received_at,
            b"X-GM-THRID": 9876,
        }
        client = _RecordingIMAPClient(
            folders=[
                ([b"\\All"], b"/", ID["folder"]),
                ([], b"/", "INBOX"),
                ([b"\\Sent"], b"/", "Sent"),
                ([b"\\Drafts"], b"/", "Drafts"),
            ],
            messages={
                ID["folder"]: {"uidvalidity": 2, "exists": 10, "items": {7: msg_payload}, "search_results": [7]},
                "INBOX": {"uidvalidity": 5, "exists": 5, "items": {11: msg_payload}, "search_results": [11]},
                "Sent": {"uidvalidity": 6, "exists": 0, "items": {}, "search_results": []},
                "Drafts": {"uidvalidity": 7, "exists": 0, "items": {}, "search_results": []},
            },
            gmail_ext=True,
        )
        _enable_imap_pool(monkeypatch, lambda: client)
        provider = imap_actions.Provider(CONFIG)

        result = checks.imap_reply(provider, ID, [])
        assert result["reply_to"] == "sam@example.org"

        all_mail_fetches = [c for c in client.commands if c[0] == "FETCH" and c[1] == ID["folder"]]
        assert len(all_mail_fetches) == 1
        assert "X-GM-THRID" in all_mail_fetches[0][3]
        assert "RFC822.HEADER" in all_mail_fetches[0][3]

        searches = [c for c in client.commands if c[0] == "SEARCH"]
        assert searches[0] == ("SEARCH", ID["folder"], ["X-GM-THRID", 9876])
        assert searches[1] == ("SEARCH", "INBOX", ["HEADER", "Message-ID", "m@example.org"])
    finally:
        imap_actions.close_pooled_connections()


def test_imap_reply_always_lists_folders_live(monkeypatch):
    imap_actions.close_pooled_connections()
    try:
        received_at = datetime(2026, 3, 10, 12, 0, tzinfo=timezone.utc)
        inbox_id = dict(account="personal", uid=7, folder="INBOX",
                        uidvalidity="2", message_id="m@example.org")
        msg_payload = {
            b"RFC822.HEADER": raw(**{"Reply-To": "sam@example.org"}),
            b"FLAGS": [b"\\Seen"],
            b"INTERNALDATE": received_at,
        }
        client = _RecordingIMAPClient(
            folders=[([], b"/", "INBOX"), ([b"\\Sent"], b"/", "Sent")],
            messages={
                "INBOX": {"uidvalidity": 2, "exists": 1, "items": {7: msg_payload}, "search_results": [7]},
                "Sent": {"uidvalidity": 3, "exists": 0, "items": {}, "search_results": []},
                "Drafts": {"uidvalidity": 4, "exists": 0, "items": {}, "search_results": []},
            },
        )
        search = client.search
        client.search = lambda criteria: search(criteria) if "Message-ID" in criteria else []
        _enable_imap_pool(monkeypatch, lambda: client)
        provider = imap_actions.Provider(CONFIG)

        # A list missing Drafts -> live LIST ran once, returns partial.
        assert checks.imap_reply(provider, inbox_id, []) == {"blocked": "partial"}
        assert sum(1 for c in client.commands if c[0] == "LIST") == 1
        client.commands.clear()

        # Each call lists again.
        assert checks.imap_reply(provider, inbox_id, []) == {"blocked": "partial"}
        assert sum(1 for c in client.commands if c[0] == "LIST") == 1
        client.commands.clear()

        # If Drafts now exists on the server, the next LIST picks it up.
        client.folders.append(([b"\\Drafts"], b"/", "Drafts"))
        res = checks.imap_reply(provider, inbox_id, [])
        assert res["reply_to"] == "sam@example.org"
        assert sum(1 for c in client.commands if c[0] == "LIST") == 1
        client.commands.clear()

        # Missing source folder is reported from the live list.
        missing_id = dict(inbox_id, folder="NonExistent")
        assert checks.imap_reply(provider, missing_id, []) == {"blocked": "identity"}
        assert sum(1 for c in client.commands if c[0] == "LIST") == 1
    finally:
        imap_actions.close_pooled_connections()


def _inbox_mailbox(received_at):
    payload = {b"RFC822.HEADER": raw(**{"Reply-To": "sam@example.org"}),
               b"FLAGS": [b"\\Seen"], b"INTERNALDATE": received_at}
    return _RecordingIMAPClient(
        folders=[([], b"/", "INBOX"), ([b"\\Sent"], b"/", "Sent"), ([b"\\Drafts"], b"/", "Drafts")],
        messages={
            "INBOX": {"uidvalidity": 2, "exists": 5, "items": {7: payload}, "search_results": [7]},
            "Sent": {"uidvalidity": 3, "exists": 2, "items": {}, "search_results": []},
            "Drafts": {"uidvalidity": 4, "exists": 0, "items": {}, "search_results": []},
        },
    )


def _inbox_check(monkeypatch, client):
    imap_actions.close_pooled_connections()
    _enable_imap_pool(monkeypatch, lambda: client)
    # Only Message-ID searches in INBOX match; other INBOX searches find no replies.
    search = client.search

    def by_folder(criteria):
        hits = search(criteria)
        return [] if client.current == "INBOX" and "Message-ID" not in criteria else hits

    client.search = by_folder
    provider = imap_actions.Provider(CONFIG)
    inbox_id = dict(ID, folder="INBOX")
    return lambda: checks.imap_reply(provider, inbox_id, [])


def test_imap_reply_searches_are_not_date_bounded(monkeypatch):
    # An imported or migrated original can carry a later INTERNALDATE than its
    # reply, so any SINCE bound could hide that reply.
    client = _inbox_mailbox(datetime(2026, 4, 15, tzinfo=timezone.utc))
    client.messages["Sent"]["search_results"] = [20]
    assert _inbox_check(monkeypatch, client)() == {"blocked": "answered"}
    assert not any("SINCE" in c[2] for c in client.commands if c[0] == "SEARCH")


def test_imap_reply_sees_sent_folder_created_after_warm_check(monkeypatch):
    client = _inbox_mailbox(datetime(2026, 4, 15, tzinfo=timezone.utc))
    check = _inbox_check(monkeypatch, client)
    assert check()["reply_to"] == "sam@example.org"
    client.folders.append(([b"\\Sent"], b"/", "Sent Messages"))
    client.messages["Sent Messages"] = {"uidvalidity": 9, "exists": 1, "search_results": [1]}
    assert check() == {"blocked": "answered"}


def test_imap_reply_blocks_duplicate_inbox_message_id(monkeypatch):
    client = _inbox_mailbox(datetime(2026, 4, 15, tzinfo=timezone.utc))
    client.messages["INBOX"]["search_results"] = [7, 8]
    assert _inbox_check(monkeypatch, client)() == {"blocked": "not_inbox"}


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
