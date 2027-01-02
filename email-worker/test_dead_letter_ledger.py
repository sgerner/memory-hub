import io
import json
import os
import socket
import tempfile
import threading
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

import ingest_emails as worker

PUBLIC_ADDRINFO = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 993))]


def make_email_bytes(uid, subject=None, body=None, message_id=None):
    subj = subject or f"Message {uid}"
    mid = message_id or f"<msg-{uid}@example.test>"
    text = body if body is not None else f"Body for message {uid}"
    headers = (
        f"Message-ID: {mid}\r\n"
        f"Subject: {subj}\r\n"
        "From: sender@example.test\r\n"
        "To: recipient@example.test\r\n"
        "Date: Thu, 01 Jan 2026 00:00:00 +0000\r\n"
        "Content-Type: text/plain\r\n\r\n"
    ).encode("utf-8")
    return headers, headers + text.encode("utf-8")


class FakeResponse:
    def __init__(self, status_code=200, payload=None, text=""):
        self.status_code = status_code
        self._payload = payload
        self.text = text

    def json(self):
        if self._payload is None:
            raise ValueError("No JSON payload")
        return self._payload


class MultiFolderFakeIMAPClient:
    def __init__(self, folders, folder_messages, folder_uidvalidity=None):
        self.folders = folders
        self.folder_messages = folder_messages
        self.folder_uidvalidity = folder_uidvalidity or {}
        self.current_folder = None

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def login(self, _user, _password):
        return None

    def list_folders(self):
        return [(flags, b"/", name) for name, flags in self.folders]

    def select_folder(self, name, readonly=True):
        self.current_folder = name
        return {b"UIDVALIDITY": self.folder_uidvalidity.get(name, 100)}

    def search(self, _criteria):
        return sorted(self.folder_messages.get(self.current_folder, {}).keys())

    def fetch(self, uids, items):
        folder_msgs = self.folder_messages.get(self.current_folder, {})
        result = {}
        for uid in uids:
            if uid not in folder_msgs:
                continue
            raw_headers, raw_full = folder_msgs[uid]
            if items == worker.HEADER_FETCH_ITEMS:
                result[uid] = {
                    b"RFC822.HEADER": raw_headers,
                    b"INTERNALDATE": "2026-01-01 00:00:00+00:00",
                }
            else:
                result[uid] = {
                    b"RFC822": raw_full,
                    b"INTERNALDATE": "2026-01-01 00:00:00+00:00",
                }
        return result


class DeadLetterAndClassificationTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(worker.socket, "getaddrinfo", return_value=PUBLIC_ADDRINFO))

    def test_classify_http_status_matches_sibling_workers(self):
        for code in (400, 405, 413, 415, 422, 451):
            with self.subTest(permanent_code=code):
                self.assertEqual(worker.classify_http_status(code), worker.PERMANENT_FAILURE)
        for code in (401, 403, 404, 408, 429, 500, 502, 503, 504):
            with self.subTest(transient_code=code):
                self.assertEqual(worker.classify_http_status(code), worker.TRANSIENT_FAILURE)

    def test_push_result_boolean_compatibility(self):
        self.assertTrue(bool(worker.PushResult(worker.PUSH_OK, "1", None)))
        self.assertFalse(bool(worker.PushResult(worker.PERMANENT_FAILURE, None, "HTTP 422")))
        self.assertFalse(bool(worker.PushResult(worker.TRANSIENT_FAILURE, None, "HTTP 503")))

    def test_load_settings_includes_content_limit_and_dead_letter_max_entries(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            settings_path = Path(temp_dir) / "settings.json"
            settings_path.write_text(json.dumps({
                "content_limit": 2048,
                "dead_letter_max_entries": 25,
            }))
            with patch.object(worker, "SETTINGS_PATH", str(settings_path)):
                settings = worker.load_settings()
        self.assertEqual(settings["content_limit"], 2048)
        self.assertEqual(settings["dead_letter_max_entries"], 25)

    def test_oversized_body_is_truncated_to_content_limit_before_remember(self):
        captured = {}

        class FakeSession:
            def post(self, url, json=None, timeout=None, headers=None):
                captured["url"] = url
                captured["payload"] = json
                return FakeResponse(200, {"memory": {"id": 99}})

        oversized_body = "A" * 500
        with patch.object(worker, "session", FakeSession()):
            result = worker.push_to_memory(
                {
                    "subject": "Huge Newsletter",
                    "from": "news@example.test",
                    "to": "me@example.test",
                    "date": "2026-01-01",
                    "body": oversized_body,
                    "account_name": "acct",
                    "uid": 1,
                    "uidvalidity": "100",
                    "message_id": "<huge@example.test>",
                    "folder": "INBOX",
                },
                content_limit=120,
            )

        self.assertIsInstance(result, worker.PushResult)
        self.assertEqual(result.status, worker.PUSH_OK)
        self.assertEqual(result.memory_id, "99")
        body_section = captured["payload"]["content"].split("Body:\n", 1)[1]
        self.assertEqual(len(body_section), 120)
        self.assertEqual(body_section, "A" * 120)

    def test_process_account_truncates_oversized_body_using_settings_content_limit(self):
        captured = []

        class FakeSession:
            def post(self, url, json=None, timeout=None, headers=None):
                captured.append(json)
                return FakeResponse(200, {"memory": {"id": 10}})

        fake_client = MultiFolderFakeIMAPClient(
            [("INBOX", [b"\\Inbox"])],
            {"INBOX": {1: make_email_bytes(1, body="Z" * 1000)}},
        )
        with tempfile.TemporaryDirectory() as temp_dir:
            state_path = Path(temp_dir) / "state.json"
            dl_path = Path(temp_dir) / "dead-letter.json"
            with patch.object(worker, "IMAPClient", return_value=fake_client), \
                 patch.object(worker, "STATE_PATH", str(state_path)), \
                 patch.object(worker, "DEAD_LETTER_PATH", str(dl_path)), \
                 patch.object(worker, "session", FakeSession()), \
                 patch.object(worker, "save_status"):
                ok = worker.process_account(
                    {"name": "acct", "host": "imap.example.test", "user": "u", "password": "p"},
                    {"batch_size": 200, "attachment_text_limit": 50000, "content_limit": 64},
                )

        self.assertTrue(ok)
        self.assertEqual(len(captured), 1)
        body_section = captured[0]["content"].split("Body:\n", 1)[1]
        self.assertEqual(body_section, "Z" * 64)

    def test_permanent_4xx_on_inbox_uid2_dead_letters_and_ingests_remaining_across_cycles(self):
        for status_code in (400, 413, 422):
            with self.subTest(status_code=status_code), tempfile.TemporaryDirectory() as temp_dir:
                state_path = Path(temp_dir) / "state.json"
                dl_path = Path(temp_dir) / "dead-letter.json"
                ingested_uids = []
                statuses = []

                class FakeSession:
                    def post(self, url, json=None, timeout=None, headers=None):
                        meta = json["metadata"]
                        if meta["folder"] == "INBOX" and meta["uid"] == "2":
                            return FakeResponse(status_code, {"detail": f"rejected with {status_code}"})
                        ingested_uids.append((meta["folder"], int(meta["uid"])))
                        return FakeResponse(200, {"memory": {"id": int(meta["uid"])}})

                fake_client = MultiFolderFakeIMAPClient(
                    [("INBOX", [b"\\Inbox"]), ("Archive", [])],
                    {
                        "INBOX": {
                            1: make_email_bytes(1),
                            2: make_email_bytes(2, subject="Poison Mail"),
                            3: make_email_bytes(3),
                        },
                        "Archive": {
                            10: make_email_bytes(10),
                            11: make_email_bytes(11),
                        },
                    },
                    {"INBOX": 55, "Archive": 77},
                )

                with patch.object(worker, "IMAPClient", return_value=fake_client), \
                     patch.object(worker, "STATE_PATH", str(state_path)), \
                     patch.object(worker, "DEAD_LETTER_PATH", str(dl_path)), \
                     patch.object(worker, "session", FakeSession()), \
                     patch.object(worker, "save_status", side_effect=statuses.append):
                    # Cycle 1: UID 2 fails with 4xx, UID 1, 3 and Archive 10, 11 ingest
                    self.assertTrue(worker.process_account(
                        {"name": "acct", "host": "imap.example.test", "user": "u", "password": "p"},
                        {"batch_size": 200, "attachment_text_limit": 50000, "content_limit": 100000},
                    ))
                    cycle1_status = statuses[-1]

                    # Cycle 2 (idle): no new mail, dead_letter_count remains 1 while failed_messages is empty
                    self.assertTrue(worker.process_account(
                        {"name": "acct", "host": "imap.example.test", "user": "u", "password": "p"},
                        {"batch_size": 200, "attachment_text_limit": 50000, "content_limit": 100000},
                    ))
                    cycle2_status = statuses[-1]

                self.assertEqual(set(ingested_uids), {("INBOX", 1), ("INBOX", 3), ("Archive", 10), ("Archive", 11)})
                self.assertEqual(len(ingested_uids), 4)
                saved_state = json.loads(state_path.read_text())
                self.assertEqual(saved_state["acct"]["INBOX"], {"uid": 3, "uidvalidity": "55"})
                self.assertEqual(saved_state["acct"]["Archive"], {"uid": 11, "uidvalidity": "77"})

                ledger = json.loads(dl_path.read_text())
                entry = ledger["accounts"]["acct"]["INBOX"]["55"]["2"]
                self.assertEqual(entry["uid"], 2)
                self.assertEqual(entry["operation"], "ingest")
                self.assertIn(f"HTTP {status_code}", entry["error"])

                self.assertEqual(cycle1_status["status"], "idle")
                self.assertEqual(len(cycle1_status["details"]["failed_messages"]), 1)
                self.assertEqual(cycle1_status["details"]["failed_messages"][0]["uid"], 2)
                self.assertEqual(cycle1_status["details"]["dead_letter_count"], 1)

                self.assertEqual(cycle2_status["status"], "idle")
                self.assertEqual(cycle2_status["details"]["failed_messages"], [])
                self.assertEqual(cycle2_status["details"]["dead_letter_count"], 1)

    def test_transient_failures_defer_without_advancing_cursor_or_dead_lettering(self):
        for status_code in (401, 403, 404, 408, 429, 500, 503):
            with self.subTest(status_code=status_code), tempfile.TemporaryDirectory() as temp_dir:
                state_path = Path(temp_dir) / "state.json"
                dl_path = Path(temp_dir) / "dead-letter.json"
                statuses = []

                class FakeSession:
                    def post(self, url, json=None, timeout=None, headers=None):
                        if json["metadata"]["uid"] == "2":
                            return FakeResponse(status_code, {"detail": "temporary issue"})
                        return FakeResponse(200, {"memory": {"id": 1}})

                fake_client = MultiFolderFakeIMAPClient(
                    [("INBOX", [b"\\Inbox"])],
                    {"INBOX": {1: make_email_bytes(1), 2: make_email_bytes(2), 3: make_email_bytes(3)}},
                    {"INBOX": 55},
                )

                with patch.object(worker, "IMAPClient", return_value=fake_client), \
                     patch.object(worker, "STATE_PATH", str(state_path)), \
                     patch.object(worker, "DEAD_LETTER_PATH", str(dl_path)), \
                     patch.object(worker, "session", FakeSession()), \
                     patch.object(worker, "save_status", side_effect=statuses.append):
                    self.assertTrue(worker.process_account(
                        {"name": "acct", "host": "imap.example.test", "user": "u", "password": "p"},
                        {"batch_size": 200, "attachment_text_limit": 50000, "content_limit": 100000},
                    ))

                saved_state = json.loads(state_path.read_text())
                self.assertEqual(saved_state["acct"]["INBOX"], {"uid": 1, "uidvalidity": "55"})
                self.assertFalse(dl_path.exists())
                self.assertEqual(statuses[-1]["status"], "deferred")
                self.assertEqual(statuses[-1]["details"]["dead_letter_count"], 0)
                self.assertEqual(statuses[-1]["details"]["failed_messages"], [])

    def test_quarantine_delete_http_422_dead_letters_and_allows_remaining_uids(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            state_path = Path(temp_dir) / "state.json"
            dl_path = Path(temp_dir) / "dead-letter.json"
            deleted_uids = []
            ingested_uids = []
            statuses = []

            class FakeSession:
                def post(self, url, json=None, timeout=None, headers=None):
                    if url.endswith("/delete-email"):
                        if json["uid"] == "20":
                            return FakeResponse(422, {"detail": "invalid delete payload"})
                        deleted_uids.append(int(json["uid"]))
                        return FakeResponse(200, {"deleted": 1})
                    ingested_uids.append(int(json["metadata"]["uid"]))
                    return FakeResponse(200, {"memory": {"id": int(json["metadata"]["uid"])}})

            fake_client = MultiFolderFakeIMAPClient(
                [("Spam", [b"\\Junk"]), ("INBOX", [b"\\Inbox"])],
                {
                    "Spam": {
                        19: make_email_bytes(19),
                        20: make_email_bytes(20),
                        21: make_email_bytes(21),
                    },
                    "INBOX": {
                        30: make_email_bytes(30),
                    },
                },
                {"Spam": 88, "INBOX": 99},
            )

            with patch.object(worker, "IMAPClient", return_value=fake_client), \
                 patch.object(worker, "STATE_PATH", str(state_path)), \
                 patch.object(worker, "DEAD_LETTER_PATH", str(dl_path)), \
                 patch.object(worker, "session", FakeSession()), \
                 patch.object(worker, "save_status", side_effect=statuses.append):
                self.assertTrue(worker.process_account(
                    {"name": "acct", "host": "imap.example.test", "user": "u", "password": "p"},
                    {"batch_size": 200, "attachment_text_limit": 50000, "content_limit": 100000},
                ))

            self.assertEqual(sorted(deleted_uids), [19, 21])
            self.assertEqual(ingested_uids, [30])
            saved_state = json.loads(state_path.read_text())
            self.assertEqual(saved_state["acct"]["Spam"], {"uid": 21, "uidvalidity": "88"})
            self.assertEqual(saved_state["acct"]["INBOX"], {"uid": 30, "uidvalidity": "99"})

            ledger = json.loads(dl_path.read_text())
            entry = ledger["accounts"]["acct"]["Spam"]["88"]["20"]
            self.assertEqual(entry["operation"], "delete")
            self.assertIn("HTTP 422", entry["error"])
            self.assertEqual(statuses[-1]["status"], "idle")
            self.assertEqual(statuses[-1]["details"]["dead_letter_count"], 1)

    def test_replay_dead_letters_retries_and_removes_succeeded_entry(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            accounts_path = Path(temp_dir) / "accounts.json"
            dl_path = Path(temp_dir) / "dead-letter.json"
            accounts_path.write_text(json.dumps([
                {"name": "acct", "host": "imap.example.test", "user": "u", "password": "p"},
            ]))

            ledger = {"version": 1, "accounts": {}}
            worker.record_dead_letter(
                ledger,
                account_name="acct",
                folder_name="INBOX",
                uidvalidity="55",
                uid=2,
                operation="ingest",
                error="HTTP 413: Payload Too Large",
                subject="Big Email",
                message_id="<msg-2@example.test>",
            )
            worker.save_dead_letters(ledger, str(dl_path))

            replayed_payloads = []

            class FakeSession:
                def post(self, url, json=None, timeout=None, headers=None):
                    replayed_payloads.append((url, json))
                    return FakeResponse(200, {"memory": {"id": 202}})

            fake_client = MultiFolderFakeIMAPClient(
                [("INBOX", [b"\\Inbox"])],
                {"INBOX": {2: make_email_bytes(2, subject="Big Email", body="Fixed content")}},
                {"INBOX": 55},
            )

            stdout_buf = io.StringIO()
            with patch.object(worker, "ACCOUNTS_PATH", str(accounts_path)), \
                 patch.object(worker, "DEAD_LETTER_PATH", str(dl_path)), \
                 patch.object(worker, "IMAPClient", return_value=fake_client), \
                 patch.object(worker, "session", FakeSession()), \
                 redirect_stdout(stdout_buf):
                exit_code = worker.run_replay_cli([
                    "--replay-dead-letters",
                    "--account", "acct",
                    "--dead-letter-file", str(dl_path),
                ])

            self.assertEqual(exit_code, 0)
            stats = json.loads(stdout_buf.getvalue())
            self.assertEqual(stats["attempted"], 1)
            self.assertEqual(stats["replayed"], 1)
            self.assertEqual(stats["removed"], 1)
            self.assertEqual(stats["remaining"], 0)
            self.assertEqual(len(replayed_payloads), 1)
            self.assertTrue(replayed_payloads[0][0].endswith("/remember"))

            updated_ledger = json.loads(dl_path.read_text())
            self.assertEqual(worker.count_dead_letters(updated_ledger, "acct"), 0)

    def test_uidvalidity_reset_prunes_stale_dead_letter_entries(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            state_path = Path(temp_dir) / "state.json"
            dl_path = Path(temp_dir) / "dead-letter.json"
            statuses = []

            ledger = {"version": 1, "accounts": {}}
            worker.record_dead_letter(
                ledger,
                account_name="acct",
                folder_name="INBOX",
                uidvalidity="10",
                uid=2,
                operation="ingest",
                error="HTTP 422: old epoch",
            )
            worker.record_dead_letter(
                ledger,
                account_name="acct",
                folder_name="Archive",
                uidvalidity="20",
                uid=5,
                operation="ingest",
                error="HTTP 422: untouched folder",
            )
            worker.save_dead_letters(ledger, str(dl_path))

            fake_client = MultiFolderFakeIMAPClient(
                [("INBOX", [b"\\Inbox"]), ("Archive", [])],
                {"INBOX": {1: make_email_bytes(1)}, "Archive": {}},
                {"INBOX": 11, "Archive": 20},
            )

            class FakeSession:
                def post(self, url, json=None, timeout=None, headers=None):
                    return FakeResponse(200, {"memory": {"id": 1}})

            with patch.object(worker, "IMAPClient", return_value=fake_client), \
                 patch.object(worker, "STATE_PATH", str(state_path)), \
                 patch.object(worker, "DEAD_LETTER_PATH", str(dl_path)), \
                 patch.object(worker, "session", FakeSession()), \
                 patch.object(worker, "save_status", side_effect=statuses.append):
                self.assertTrue(worker.process_account(
                    {"name": "acct", "host": "imap.example.test", "user": "u", "password": "p"},
                    {"batch_size": 200, "attachment_text_limit": 50000, "content_limit": 100000},
                ))

            updated_ledger = json.loads(dl_path.read_text())
            self.assertNotIn("INBOX", updated_ledger["accounts"].get("acct", {}))
            self.assertIn("5", updated_ledger["accounts"]["acct"]["Archive"]["20"])
            self.assertEqual(statuses[-1]["details"]["dead_letter_count"], 1)

    def test_dead_letter_ledger_enforces_per_account_cap(self):
        ledger = {"version": 1, "accounts": {}}
        for uid in range(1, 8):
            worker.record_dead_letter(
                ledger,
                account_name="acct",
                folder_name="INBOX",
                uidvalidity="100",
                uid=uid,
                operation="ingest",
                error=f"HTTP 422: bad {uid}",
                max_entries=3,
            )

        self.assertEqual(worker.count_dead_letters(ledger, "acct"), 3)
        remaining_uids = sorted(int(u) for u in ledger["accounts"]["acct"]["INBOX"]["100"].keys())
        self.assertEqual(remaining_uids, [5, 6, 7])

    def test_ingest_permanent_failure_persists_dead_letter_before_cursor_checkpoint(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            state_path = Path(temp_dir) / "state.json"
            dl_path = Path(temp_dir) / "dead-letter.json"
            events = []
            fsync_calls = []

            real_save_dead_letters = worker.save_dead_letters
            real_save_state = worker.save_state
            real_fsync = worker.os.fsync

            def tracked_fsync(fd):
                fsync_calls.append(fd)
                return real_fsync(fd)

            def tracked_save_dead_letters(ledger, path=None):
                real_save_dead_letters(ledger, path=path)
                uids = sorted(
                    int(u)
                    for u in ledger.get("accounts", {})
                    .get("acct", {})
                    .get("INBOX", {})
                    .get("55", {})
                    .keys()
                )
                events.append(("save_dead_letters", uids))

            def tracked_save_state(state):
                cursor_uid = state.get("acct", {}).get("INBOX", {}).get("uid")
                if cursor_uid == 2:
                    self.assertTrue(
                        dl_path.exists(),
                        "dead-letter.json must exist on disk before cursor advances to UID 2",
                    )
                    persisted = json.loads(dl_path.read_text(encoding="utf-8"))
                    self.assertIn("2", persisted["accounts"]["acct"]["INBOX"]["55"])
                real_save_state(state)
                events.append(("save_state", cursor_uid))

            class FakeSession:
                def post(self, url, json=None, timeout=None, headers=None):
                    if json["metadata"]["uid"] == "2":
                        return FakeResponse(422, {"detail": "invalid content"})
                    return FakeResponse(200, {"memory": {"id": int(json["metadata"]["uid"])}})

            fake_client = MultiFolderFakeIMAPClient(
                [("INBOX", [b"\\Inbox"])],
                {
                    "INBOX": {
                        1: make_email_bytes(1),
                        2: make_email_bytes(2),
                        3: make_email_bytes(3),
                    }
                },
                {"INBOX": 55},
            )

            with patch.object(worker, "IMAPClient", return_value=fake_client), \
                 patch.object(worker, "STATE_PATH", str(state_path)), \
                 patch.object(worker, "DEAD_LETTER_PATH", str(dl_path)), \
                 patch.object(worker, "STATE_FLUSH_INTERVAL", 1), \
                 patch.object(worker, "session", FakeSession()), \
                 patch.object(worker, "save_dead_letters", side_effect=tracked_save_dead_letters), \
                 patch.object(worker, "save_state", side_effect=tracked_save_state), \
                 patch.object(worker.os, "fsync", side_effect=tracked_fsync), \
                 patch.object(worker, "save_status"):
                self.assertTrue(worker.process_account(
                    {"name": "acct", "host": "imap.example.test", "user": "u", "password": "p"},
                    {"batch_size": 200, "attachment_text_limit": 50000, "content_limit": 100000},
                ))

            self.assertEqual(
                events,
                [
                    ("save_state", 1),
                    ("save_dead_letters", [2]),
                    ("save_state", 2),
                    ("save_state", 3),
                ],
            )
            self.assertGreaterEqual(len(fsync_calls), 1)

    def test_delete_permanent_failure_persists_dead_letter_before_cursor_checkpoint(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            state_path = Path(temp_dir) / "state.json"
            dl_path = Path(temp_dir) / "dead-letter.json"
            events = []

            real_save_dead_letters = worker.save_dead_letters
            real_save_state = worker.save_state

            def tracked_save_dead_letters(ledger, path=None):
                real_save_dead_letters(ledger, path=path)
                uids = sorted(
                    int(u)
                    for u in ledger.get("accounts", {})
                    .get("acct", {})
                    .get("Spam", {})
                    .get("88", {})
                    .keys()
                )
                events.append(("save_dead_letters", uids))

            def tracked_save_state(state):
                cursor_uid = state.get("acct", {}).get("Spam", {}).get("uid")
                if cursor_uid == 20:
                    self.assertTrue(
                        dl_path.exists(),
                        "dead-letter.json must exist on disk before quarantine cursor advances to UID 20",
                    )
                    persisted = json.loads(dl_path.read_text(encoding="utf-8"))
                    entry = persisted["accounts"]["acct"]["Spam"]["88"]["20"]
                    self.assertEqual(entry["operation"], "delete")
                real_save_state(state)
                events.append(("save_state", cursor_uid))

            class FakeSession:
                def post(self, url, json=None, timeout=None, headers=None):
                    if json["uid"] == "20":
                        return FakeResponse(422, {"detail": "bad delete payload"})
                    return FakeResponse(200, {"deleted": 1})

            fake_client = MultiFolderFakeIMAPClient(
                [("Spam", [b"\\Junk"])],
                {
                    "Spam": {
                        19: make_email_bytes(19),
                        20: make_email_bytes(20),
                        21: make_email_bytes(21),
                    }
                },
                {"Spam": 88},
            )

            with patch.object(worker, "IMAPClient", return_value=fake_client), \
                 patch.object(worker, "STATE_PATH", str(state_path)), \
                 patch.object(worker, "DEAD_LETTER_PATH", str(dl_path)), \
                 patch.object(worker, "STATE_FLUSH_INTERVAL", 1), \
                 patch.object(worker, "session", FakeSession()), \
                 patch.object(worker, "save_dead_letters", side_effect=tracked_save_dead_letters), \
                 patch.object(worker, "save_state", side_effect=tracked_save_state), \
                 patch.object(worker, "save_status"):
                self.assertTrue(worker.process_account(
                    {"name": "acct", "host": "imap.example.test", "user": "u", "password": "p"},
                    {"batch_size": 200, "attachment_text_limit": 50000, "content_limit": 100000},
                ))

            self.assertEqual(
                events,
                [
                    ("save_state", 19),
                    ("save_dead_letters", [20]),
                    ("save_state", 20),
                    ("save_state", 21),
                ],
            )

    def test_ingest_ledger_write_failure_does_not_advance_cursor_and_recovers(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            state_path = Path(temp_dir) / "state.json"
            dl_path = Path(temp_dir) / "dead-letter.json"
            ingested_uids = []
            statuses = []

            class FakeSession:
                def post(self, url, json=None, timeout=None, headers=None):
                    uid = int(json["metadata"]["uid"])
                    if uid == 2:
                        return FakeResponse(422, {"detail": "invalid email"})
                    ingested_uids.append(uid)
                    return FakeResponse(200, {"memory": {"id": uid}})

            fake_client = MultiFolderFakeIMAPClient(
                [("INBOX", [b"\\Inbox"])],
                {
                    "INBOX": {
                        1: make_email_bytes(1),
                        2: make_email_bytes(2),
                        3: make_email_bytes(3),
                    }
                },
                {"INBOX": 55},
            )

            with patch.object(worker, "IMAPClient", return_value=fake_client), \
                 patch.object(worker, "STATE_PATH", str(state_path)), \
                 patch.object(worker, "DEAD_LETTER_PATH", str(dl_path)), \
                 patch.object(worker, "STATE_FLUSH_INTERVAL", 1), \
                 patch.object(worker, "session", FakeSession()), \
                 patch.object(worker, "save_dead_letters", side_effect=OSError("disk full")), \
                 patch.object(worker, "save_status", side_effect=statuses.append):
                ok = worker.process_account(
                    {"name": "acct", "host": "imap.example.test", "user": "u", "password": "p"},
                    {"batch_size": 200, "attachment_text_limit": 50000, "content_limit": 100000},
                )

            self.assertFalse(ok)
            self.assertIn(1, ingested_uids)
            self.assertFalse(dl_path.exists())
            saved_state = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(saved_state["acct"]["INBOX"], {"uid": 1, "uidvalidity": "55"})
            self.assertEqual(statuses[-1]["status"], "error")
            self.assertIn("Dead-letter ledger", statuses[-1]["last_error"])

            # Recovery cycle: disk is writable again; UID 2 is retried and dead-lettered, UID 3 ingests.
            ingested_uids.clear()
            with patch.object(worker, "IMAPClient", return_value=fake_client), \
                 patch.object(worker, "STATE_PATH", str(state_path)), \
                 patch.object(worker, "DEAD_LETTER_PATH", str(dl_path)), \
                 patch.object(worker, "STATE_FLUSH_INTERVAL", 1), \
                 patch.object(worker, "session", FakeSession()), \
                 patch.object(worker, "save_status", side_effect=statuses.append):
                ok_recovery = worker.process_account(
                    {"name": "acct", "host": "imap.example.test", "user": "u", "password": "p"},
                    {"batch_size": 200, "attachment_text_limit": 50000, "content_limit": 100000},
                )

            self.assertTrue(ok_recovery)
            self.assertEqual(ingested_uids, [3])
            saved_state = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(saved_state["acct"]["INBOX"], {"uid": 3, "uidvalidity": "55"})
            persisted = json.loads(dl_path.read_text(encoding="utf-8"))
            self.assertIn("2", persisted["accounts"]["acct"]["INBOX"]["55"])

    def test_delete_ledger_write_failure_does_not_advance_cursor_and_recovers(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            state_path = Path(temp_dir) / "state.json"
            dl_path = Path(temp_dir) / "dead-letter.json"
            deleted_uids = []
            ingested_uids = []
            statuses = []

            class FakeSession:
                def post(self, url, json=None, timeout=None, headers=None):
                    if url.endswith("/delete-email"):
                        uid = int(json["uid"])
                        if uid == 20:
                            return FakeResponse(422, {"detail": "invalid delete"})
                        deleted_uids.append(uid)
                        return FakeResponse(200, {"deleted": 1})
                    uid = int(json["metadata"]["uid"])
                    ingested_uids.append(uid)
                    return FakeResponse(200, {"memory": {"id": uid}})

            fake_client = MultiFolderFakeIMAPClient(
                [("Spam", [b"\\Junk"]), ("INBOX", [b"\\Inbox"])],
                {
                    "Spam": {
                        19: make_email_bytes(19),
                        20: make_email_bytes(20),
                        21: make_email_bytes(21),
                    },
                    "INBOX": {
                        30: make_email_bytes(30),
                    },
                },
                {"Spam": 88, "INBOX": 99},
            )

            with patch.object(worker, "IMAPClient", return_value=fake_client), \
                 patch.object(worker, "STATE_PATH", str(state_path)), \
                 patch.object(worker, "DEAD_LETTER_PATH", str(dl_path)), \
                 patch.object(worker, "STATE_FLUSH_INTERVAL", 1), \
                 patch.object(worker, "session", FakeSession()), \
                 patch.object(worker, "save_dead_letters", side_effect=OSError("disk full")), \
                 patch.object(worker, "save_status", side_effect=statuses.append):
                ok = worker.process_account(
                    {"name": "acct", "host": "imap.example.test", "user": "u", "password": "p"},
                    {"batch_size": 200, "attachment_text_limit": 50000, "content_limit": 100000},
                )

            self.assertFalse(ok)
            self.assertIn(19, deleted_uids)
            self.assertEqual(ingested_uids, [])
            self.assertFalse(dl_path.exists())
            saved_state = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(saved_state["acct"]["Spam"], {"uid": 19, "uidvalidity": "88"})
            self.assertNotIn("INBOX", saved_state["acct"])
            self.assertEqual(statuses[-1]["status"], "error")
            self.assertIn("Dead-letter ledger", statuses[-1]["last_error"])

            # Recovery cycle: disk is writable again; Spam UID 20 is dead-lettered, UID 21 & INBOX 30 complete.
            deleted_uids.clear()
            with patch.object(worker, "IMAPClient", return_value=fake_client), \
                 patch.object(worker, "STATE_PATH", str(state_path)), \
                 patch.object(worker, "DEAD_LETTER_PATH", str(dl_path)), \
                 patch.object(worker, "STATE_FLUSH_INTERVAL", 1), \
                 patch.object(worker, "session", FakeSession()), \
                 patch.object(worker, "save_status", side_effect=statuses.append):
                ok_recovery = worker.process_account(
                    {"name": "acct", "host": "imap.example.test", "user": "u", "password": "p"},
                    {"batch_size": 200, "attachment_text_limit": 50000, "content_limit": 100000},
                )

            self.assertTrue(ok_recovery)
            self.assertEqual(deleted_uids, [21])
            self.assertEqual(ingested_uids, [30])
            saved_state = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(saved_state["acct"]["Spam"], {"uid": 21, "uidvalidity": "88"})
            self.assertEqual(saved_state["acct"]["INBOX"], {"uid": 30, "uidvalidity": "99"})
            persisted = json.loads(dl_path.read_text(encoding="utf-8"))
            self.assertEqual(persisted["accounts"]["acct"]["Spam"]["88"]["20"]["operation"], "delete")

    def test_crash_during_cursor_save_preserves_durable_dead_letter_record(self):
        cases = [
            ("ingest", "INBOX", [b"\\Inbox"], "55", 1, 2),
            ("delete", "Spam", [b"\\Junk"], "88", 19, 20),
        ]
        for operation, folder, flags, validity, ok_uid, fail_uid in cases:
            with self.subTest(operation=operation), tempfile.TemporaryDirectory() as temp_dir:
                state_path = Path(temp_dir) / "state.json"
                dl_path = Path(temp_dir) / "dead-letter.json"
                real_save_state = worker.save_state

                def crashing_save_state(state):
                    cursor_uid = state.get("acct", {}).get(folder, {}).get("uid")
                    if cursor_uid == fail_uid:
                        raise SystemExit("simulated crash during cursor save")
                    return real_save_state(state)

                class FakeSession:
                    def post(self, url, json=None, timeout=None, headers=None):
                        uid_val = json["uid"] if operation == "delete" else json["metadata"]["uid"]
                        if str(uid_val) == str(fail_uid):
                            return FakeResponse(422, {"detail": "permanent failure"})
                        return FakeResponse(200, {"memory": {"id": int(uid_val)}})

                fake_client = MultiFolderFakeIMAPClient(
                    [(folder, flags)],
                    {
                        folder: {
                            ok_uid: make_email_bytes(ok_uid),
                            fail_uid: make_email_bytes(fail_uid),
                        }
                    },
                    {folder: int(validity)},
                )

                with patch.object(worker, "IMAPClient", return_value=fake_client), \
                     patch.object(worker, "STATE_PATH", str(state_path)), \
                     patch.object(worker, "DEAD_LETTER_PATH", str(dl_path)), \
                     patch.object(worker, "STATE_FLUSH_INTERVAL", 1), \
                     patch.object(worker, "session", FakeSession()), \
                     patch.object(worker, "save_state", side_effect=crashing_save_state), \
                     patch.object(worker, "save_status"):
                    with self.assertRaises(SystemExit):
                        worker.process_account(
                            {"name": "acct", "host": "imap.example.test", "user": "u", "password": "p"},
                            {"batch_size": 200, "attachment_text_limit": 50000, "content_limit": 100000},
                        )

                # Dead-letter record is already durable on disk while cursor stayed at ok_uid.
                self.assertTrue(dl_path.exists())
                persisted = json.loads(dl_path.read_text(encoding="utf-8"))
                entry = persisted["accounts"]["acct"][folder][validity][str(fail_uid)]
                self.assertEqual(entry["operation"], operation)
                saved_state = json.loads(state_path.read_text(encoding="utf-8"))
                self.assertEqual(saved_state["acct"][folder], {"uid": ok_uid, "uidvalidity": validity})

    def test_corrupt_dead_letter_ledger_fails_closed_without_overwriting(self):
        corrupt_payloads = [
            "{corrupt json",
            "",
            "[]",
            json.dumps({"version": 1, "accounts": "invalid"}),
            json.dumps({"version": 2, "accounts": {}}),
            json.dumps({"version": 1, "accounts": {"acct": "bad"}}),
        ]
        for raw_payload in corrupt_payloads:
            with self.subTest(raw_payload=raw_payload), tempfile.TemporaryDirectory() as temp_dir:
                state_path = Path(temp_dir) / "state.json"
                dl_path = Path(temp_dir) / "dead-letter.json"
                dl_path.write_text(raw_payload, encoding="utf-8")
                initial_state = {"acct": {"INBOX": {"uid": 5, "uidvalidity": "55"}}}
                state_path.write_text(json.dumps(initial_state), encoding="utf-8")
                statuses = []

                with self.assertRaises(worker.CorruptDeadLetterLedgerError):
                    worker.load_dead_letters(str(dl_path))

                with patch.object(worker, "IMAPClient") as mock_imap, \
                     patch.object(worker, "STATE_PATH", str(state_path)), \
                     patch.object(worker, "DEAD_LETTER_PATH", str(dl_path)), \
                     patch.object(worker, "save_status", side_effect=statuses.append):
                    ok = worker.process_account(
                        {"name": "acct", "host": "imap.example.test", "user": "u", "password": "p"},
                        {"batch_size": 200, "attachment_text_limit": 50000, "content_limit": 100000},
                    )

                self.assertFalse(ok)
                mock_imap.assert_not_called()
                self.assertEqual(dl_path.read_text(encoding="utf-8"), raw_payload)
                self.assertEqual(json.loads(state_path.read_text(encoding="utf-8")), initial_state)
                self.assertEqual(statuses[-1]["status"], "error")
                self.assertIn("corrupt", statuses[-1]["last_error"].lower())

                stdout_buf = io.StringIO()
                with redirect_stdout(stdout_buf):
                    exit_code = worker.run_replay_cli([
                        "--replay-dead-letters",
                        "--dead-letter-file", str(dl_path),
                    ])
                self.assertEqual(exit_code, 1)
                self.assertEqual(json.loads(stdout_buf.getvalue()), {"error": "CorruptDeadLetterLedgerError"})
                self.assertEqual(dl_path.read_text(encoding="utf-8"), raw_payload)

    def test_replay_isolates_login_error_and_persists_completed_account_progress(self):
        from imapclient.exceptions import LoginError

        with tempfile.TemporaryDirectory() as temp_dir:
            accounts_path = Path(temp_dir) / "accounts.json"
            dl_path = Path(temp_dir) / "dead-letter.json"
            accounts_path.write_text(json.dumps([
                {"name": "acct1", "host": "imap1.example.test", "user": "u1", "password": "p1"},
                {"name": "acct2", "host": "imap2.example.test", "user": "u2", "password": "p2"},
                {"name": "acct3", "host": "imap3.example.test", "user": "u3", "password": "p3"},
            ]))

            ledger = {"version": 1, "accounts": {}}
            for acct, uid in (("acct1", 1), ("acct2", 2), ("acct3", 3)):
                worker.record_dead_letter(
                    ledger,
                    account_name=acct,
                    folder_name="INBOX",
                    uidvalidity="55",
                    uid=uid,
                    operation="ingest",
                    error="HTTP 422: prior failure",
                )
            worker.save_dead_letters(ledger, str(dl_path))

            events = []
            real_save_dead_letters = worker.save_dead_letters

            def tracked_save(current_ledger, path=None):
                events.append(("save", sorted(current_ledger.get("accounts", {}).keys())))
                return real_save_dead_letters(current_ledger, path=path)

            class LoginFailingIMAPClient(MultiFolderFakeIMAPClient):
                def login(self, _user, _password):
                    events.append(("login_error", "acct2"))
                    raise LoginError("AUTHENTICATIONFAILED")

            clients_by_host = {
                "imap1.example.test": MultiFolderFakeIMAPClient(
                    [("INBOX", [b"\\Inbox"])],
                    {"INBOX": {1: make_email_bytes(1)}},
                    {"INBOX": 55},
                ),
                "imap2.example.test": LoginFailingIMAPClient(
                    [("INBOX", [b"\\Inbox"])],
                    {"INBOX": {2: make_email_bytes(2)}},
                    {"INBOX": 55},
                ),
                "imap3.example.test": MultiFolderFakeIMAPClient(
                    [("INBOX", [b"\\Inbox"])],
                    {"INBOX": {3: make_email_bytes(3)}},
                    {"INBOX": 55},
                ),
            }

            class FakeSession:
                def post(self, url, json=None, timeout=None, headers=None):
                    return FakeResponse(200, {"memory": {"id": int(json["metadata"]["uid"])}})

            with patch.object(worker, "ACCOUNTS_PATH", str(accounts_path)), \
                 patch.object(worker, "DEAD_LETTER_PATH", str(dl_path)), \
                 patch.object(worker, "IMAPClient", side_effect=lambda host, **_kw: clients_by_host[host]), \
                 patch.object(worker, "save_dead_letters", side_effect=tracked_save), \
                 patch.object(worker, "session", FakeSession()):
                stats = worker.replay_dead_letters(dead_letter_path=str(dl_path))

            self.assertEqual(stats["attempted"], 2)
            self.assertEqual(stats["replayed"], 2)
            self.assertEqual(stats["removed"], 2)
            self.assertEqual(stats["transient_failures"], 1)
            self.assertEqual(stats["remaining"], 1)

            # acct1 was persisted before acct2 failed login, and acct3 persisted afterward.
            self.assertEqual(
                events,
                [
                    ("save", ["acct2", "acct3"]),
                    ("login_error", "acct2"),
                    ("save", ["acct2"]),
                ],
            )
            persisted = json.loads(dl_path.read_text(encoding="utf-8"))
            self.assertEqual(list(persisted["accounts"].keys()), ["acct2"])
            self.assertIn("2", persisted["accounts"]["acct2"]["INBOX"]["55"])

    def test_replay_flushes_dirty_ledger_in_finally_and_preserves_original_exception(self):
        for fail_finally_save in (False, True):
            with self.subTest(fail_finally_save=fail_finally_save), tempfile.TemporaryDirectory() as temp_dir:
                accounts_path = Path(temp_dir) / "accounts.json"
                dl_path = Path(temp_dir) / "dead-letter.json"
                accounts_path.write_text(json.dumps([
                    {"name": "acct", "host": "imap.example.test", "user": "u", "password": "p"},
                ]))

                ledger = {"version": 1, "accounts": {}}
                for uid in (1, 2):
                    worker.record_dead_letter(
                        ledger,
                        account_name="acct",
                        folder_name="INBOX",
                        uidvalidity="55",
                        uid=uid,
                        operation="ingest",
                        error="HTTP 422: prior failure",
                    )
                worker.save_dead_letters(ledger, str(dl_path))
                initial_raw = dl_path.read_text(encoding="utf-8")

                fake_client = MultiFolderFakeIMAPClient(
                    [("INBOX", [b"\\Inbox"])],
                    {"INBOX": {1: make_email_bytes(1), 2: make_email_bytes(2)}},
                    {"INBOX": 55},
                )

                def crashing_push(payload):
                    if payload["uid"] == 2:
                        raise RuntimeError("unexpected crash on uid 2")
                    return worker.PushResult(worker.PUSH_OK, "1", None)

                save_patch = (
                    patch.object(worker, "save_dead_letters", side_effect=OSError("disk full"))
                    if fail_finally_save
                    else patch.object(worker, "save_dead_letters", wraps=worker.save_dead_letters)
                )

                with patch.object(worker, "ACCOUNTS_PATH", str(accounts_path)), \
                     patch.object(worker, "DEAD_LETTER_PATH", str(dl_path)), \
                     patch.object(worker, "IMAPClient", return_value=fake_client), \
                     patch.object(worker, "push_to_memory", side_effect=crashing_push), \
                     save_patch:
                    with self.assertRaisesRegex(RuntimeError, "unexpected crash on uid 2"):
                        worker.replay_dead_letters(dead_letter_path=str(dl_path))

                if fail_finally_save:
                    # Original RuntimeError was not masked and ledger on disk remains intact.
                    self.assertEqual(dl_path.read_text(encoding="utf-8"), initial_raw)
                else:
                    # UID 1 removal was flushed by finally despite crash on UID 2.
                    persisted = json.loads(dl_path.read_text(encoding="utf-8"))
                    epoch = persisted["accounts"]["acct"]["INBOX"]["55"]
                    self.assertNotIn("1", epoch)
                    self.assertIn("2", epoch)

    def test_replay_isolates_folder_select_and_imap_fetch_errors(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            accounts_path = Path(temp_dir) / "accounts.json"
            dl_path = Path(temp_dir) / "dead-letter.json"
            accounts_path.write_text(json.dumps([
                {"name": "acct", "host": "imap.example.test", "user": "u", "password": "p"},
            ]))

            ledger = {"version": 1, "accounts": {}}
            worker.record_dead_letter(
                ledger,
                account_name="acct",
                folder_name="BrokenSelect",
                uidvalidity="10",
                uid=1,
                operation="ingest",
                error="HTTP 422: prior failure",
            )
            for uid in (10, 11):
                worker.record_dead_letter(
                    ledger,
                    account_name="acct",
                    folder_name="BrokenFetch",
                    uidvalidity="20",
                    uid=uid,
                    operation="ingest",
                    error="HTTP 422: prior failure",
                )
            worker.record_dead_letter(
                ledger,
                account_name="acct",
                folder_name="Healthy",
                uidvalidity="30",
                uid=20,
                operation="ingest",
                error="HTTP 422: prior failure",
            )
            worker.save_dead_letters(ledger, str(dl_path))

            fetched_uids = []

            class FaultyFolderIMAPClient(MultiFolderFakeIMAPClient):
                def select_folder(self, name, readonly=True):
                    if name == "BrokenSelect":
                        raise OSError("folder select failed")
                    return super().select_folder(name, readonly=readonly)

                def fetch(self, uids, items):
                    fetched_uids.append((self.current_folder, list(uids)))
                    if self.current_folder == "BrokenFetch":
                        raise OSError("imap fetch timeout")
                    return super().fetch(uids, items)

            fake_client = FaultyFolderIMAPClient(
                [("BrokenSelect", []), ("BrokenFetch", []), ("Healthy", [])],
                {
                    "BrokenSelect": {1: make_email_bytes(1)},
                    "BrokenFetch": {10: make_email_bytes(10), 11: make_email_bytes(11)},
                    "Healthy": {20: make_email_bytes(20)},
                },
                {"BrokenSelect": 10, "BrokenFetch": 20, "Healthy": 30},
            )

            class FakeSession:
                def post(self, url, json=None, timeout=None, headers=None):
                    return FakeResponse(200, {"memory": {"id": int(json["metadata"]["uid"])}})

            with patch.object(worker, "ACCOUNTS_PATH", str(accounts_path)), \
                 patch.object(worker, "DEAD_LETTER_PATH", str(dl_path)), \
                 patch.object(worker, "IMAPClient", return_value=fake_client), \
                 patch.object(worker, "session", FakeSession()):
                stats = worker.replay_dead_letters(dead_letter_path=str(dl_path))

            self.assertEqual(stats["attempted"], 2)
            self.assertEqual(stats["replayed"], 1)
            self.assertEqual(stats["removed"], 1)
            self.assertEqual(stats["transient_failures"], 2)
            self.assertEqual(stats["remaining"], 3)
            # BrokenFetch tried batched [10, 11], fell back to single-UID [10] and aborted without
            # attempting UID 11, then Healthy UID 20 fetched headers (BODYSTRUCTURE) + fallback body.
            self.assertEqual(
                fetched_uids,
                [
                    ("BrokenFetch", [10, 11]),
                    ("BrokenFetch", [10]),
                    ("Healthy", [20]),
                    ("Healthy", [20]),
                ],
            )

            persisted = json.loads(dl_path.read_text(encoding="utf-8"))
            self.assertNotIn("Healthy", persisted["accounts"]["acct"])
            self.assertTrue(
                persisted["accounts"]["acct"]["BrokenFetch"]["20"]["10"].get("last_replayed_at")
            )
            self.assertNotIn(
                "last_replayed_at",
                persisted["accounts"]["acct"]["BrokenFetch"]["20"]["11"],
            )

    def test_replay_records_parse_error_as_permanent_failure_and_continues(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            accounts_path = Path(temp_dir) / "accounts.json"
            dl_path = Path(temp_dir) / "dead-letter.json"
            accounts_path.write_text(json.dumps([
                {"name": "acct", "host": "imap.example.test", "user": "u", "password": "p"},
            ]))

            ledger = {"version": 1, "accounts": {}}
            for uid in (1, 2):
                worker.record_dead_letter(
                    ledger,
                    account_name="acct",
                    folder_name="INBOX",
                    uidvalidity="55",
                    uid=uid,
                    operation="ingest",
                    error="HTTP 422: prior failure",
                )
            worker.save_dead_letters(ledger, str(dl_path))

            class CorruptBodyIMAPClient(MultiFolderFakeIMAPClient):
                def fetch(self, uids, items):
                    fetched = super().fetch(uids, items)
                    if 1 in fetched:
                        # Missing b"RFC822" key causes _parse_rfc822_email to raise KeyError
                        fetched[1] = {b"INTERNALDATE": "2026-01-01 00:00:00+00:00"}
                    return fetched

            fake_client = CorruptBodyIMAPClient(
                [("INBOX", [b"\\Inbox"])],
                {"INBOX": {1: make_email_bytes(1), 2: make_email_bytes(2)}},
                {"INBOX": 55},
            )

            replayed_uids = []

            class FakeSession:
                def post(self, url, json=None, timeout=None, headers=None):
                    replayed_uids.append(int(json["metadata"]["uid"]))
                    return FakeResponse(200, {"memory": {"id": int(json["metadata"]["uid"])}})

            with patch.object(worker, "ACCOUNTS_PATH", str(accounts_path)), \
                 patch.object(worker, "DEAD_LETTER_PATH", str(dl_path)), \
                 patch.object(worker, "IMAPClient", return_value=fake_client), \
                 patch.object(worker, "session", FakeSession()):
                stats = worker.replay_dead_letters(dead_letter_path=str(dl_path))

            self.assertEqual(stats["attempted"], 2)
            self.assertEqual(stats["replayed"], 1)
            self.assertEqual(stats["removed"], 1)
            self.assertEqual(stats["permanent_failures"], 1)
            self.assertEqual(stats["remaining"], 1)
            self.assertEqual(replayed_uids, [2])

            persisted = json.loads(dl_path.read_text(encoding="utf-8"))
            uid1_entry = persisted["accounts"]["acct"]["INBOX"]["55"]["1"]
            self.assertIn("Parse error", uid1_entry["error"])
            self.assertTrue(uid1_entry.get("last_replayed_at"))
            self.assertNotIn("2", persisted["accounts"]["acct"]["INBOX"]["55"])

    def test_replay_prunes_confirmed_expunged_uid_and_respects_uidvalidity_reset(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            accounts_path = Path(temp_dir) / "accounts.json"
            dl_path = Path(temp_dir) / "dead-letter.json"
            accounts_path.write_text(json.dumps([
                {"name": "acct", "host": "imap.example.test", "user": "u", "password": "p"},
            ]))

            ledger = {"version": 1, "accounts": {}}
            for uid in (1, 2):
                worker.record_dead_letter(
                    ledger,
                    account_name="acct",
                    folder_name="INBOX",
                    uidvalidity="55",
                    uid=uid,
                    operation="ingest",
                    error="HTTP 422: prior failure",
                )
            worker.save_dead_letters(ledger, str(dl_path))

            # UID 1 is missing from INBOX under unchanged UIDVALIDITY 55; UID 2 is present.
            fake_client = MultiFolderFakeIMAPClient(
                [("INBOX", [b"\\Inbox"])],
                {"INBOX": {2: make_email_bytes(2)}},
                {"INBOX": 55},
            )

            class FakeSession:
                def post(self, url, json=None, timeout=None, headers=None):
                    return FakeResponse(200, {"memory": {"id": int(json["metadata"]["uid"])}})

            with patch.object(worker, "ACCOUNTS_PATH", str(accounts_path)), \
                 patch.object(worker, "DEAD_LETTER_PATH", str(dl_path)), \
                 patch.object(worker, "IMAPClient", return_value=fake_client), \
                 patch.object(worker, "session", FakeSession()):
                stats = worker.replay_dead_letters(dead_letter_path=str(dl_path))

            self.assertEqual(stats["attempted"], 2)
            self.assertEqual(stats["pruned"], 1)
            self.assertEqual(stats["skipped"], 0)
            self.assertEqual(stats["replayed"], 1)
            self.assertEqual(stats["removed"], 1)
            self.assertEqual(stats["remaining"], 0)
            persisted = json.loads(dl_path.read_text(encoding="utf-8"))
            self.assertEqual(worker.count_dead_letters(persisted, "acct"), 0)

        # Epoch reset between initial select and post-fetch select is handled by
        # prune_dead_letters_for_uidvalidity without double-pruning via remove_dead_letter.
        with tempfile.TemporaryDirectory() as temp_dir:
            accounts_path = Path(temp_dir) / "accounts.json"
            dl_path = Path(temp_dir) / "dead-letter.json"
            accounts_path.write_text(json.dumps([
                {"name": "acct", "host": "imap.example.test", "user": "u", "password": "p"},
            ]))

            ledger = {"version": 1, "accounts": {}}
            for uid in (1, 2):
                worker.record_dead_letter(
                    ledger,
                    account_name="acct",
                    folder_name="INBOX",
                    uidvalidity="55",
                    uid=uid,
                    operation="ingest",
                    error="HTTP 422: prior failure",
                )
            worker.save_dead_letters(ledger, str(dl_path))

            class EpochResetIMAPClient(MultiFolderFakeIMAPClient):
                def __init__(self, *args, **kwargs):
                    super().__init__(*args, **kwargs)
                    self.select_calls = 0

                def select_folder(self, name, readonly=True):
                    self.select_calls += 1
                    self.current_folder = name
                    return {b"UIDVALIDITY": 55 if self.select_calls == 1 else 56}

            fake_client = EpochResetIMAPClient(
                [("INBOX", [b"\\Inbox"])],
                {"INBOX": {}},
                {"INBOX": 55},
            )

            with patch.object(worker, "ACCOUNTS_PATH", str(accounts_path)), \
                 patch.object(worker, "DEAD_LETTER_PATH", str(dl_path)), \
                 patch.object(worker, "IMAPClient", return_value=fake_client), \
                 patch.object(worker, "remove_dead_letter", wraps=worker.remove_dead_letter) as spy_remove:
                stats = worker.replay_dead_letters(dead_letter_path=str(dl_path))

            self.assertEqual(stats["attempted"], 0)
            self.assertEqual(stats["pruned"], 2)
            self.assertEqual(stats["remaining"], 0)
            spy_remove.assert_not_called()

    def test_replay_limit_rotates_failed_entries_by_last_replayed_at(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            accounts_path = Path(temp_dir) / "accounts.json"
            dl_path = Path(temp_dir) / "dead-letter.json"
            accounts_path.write_text(json.dumps([
                {"name": "acct", "host": "imap.example.test", "user": "u", "password": "p"},
            ]))

            ledger = {"version": 1, "accounts": {}}
            with patch.object(worker, "utc_now", return_value="2026-01-01T00:00:00+00:00"):
                for uid in (1, 2, 3):
                    worker.record_dead_letter(
                        ledger,
                        account_name="acct",
                        folder_name="INBOX",
                        uidvalidity="55",
                        uid=uid,
                        operation="ingest",
                        error="HTTP 422: prior failure",
                    )
            worker.save_dead_letters(ledger, str(dl_path))

            fake_client = MultiFolderFakeIMAPClient(
                [("INBOX", [b"\\Inbox"])],
                {
                    "INBOX": {
                        1: make_email_bytes(1, subject="Always Fails"),
                        2: make_email_bytes(2, subject="Healthy 2"),
                        3: make_email_bytes(3, subject="Healthy 3"),
                    }
                },
                {"INBOX": 55},
            )

            attempted_order = []

            class FakeSession:
                def post(self, url, json=None, timeout=None, headers=None):
                    uid = int(json["metadata"]["uid"])
                    attempted_order.append(uid)
                    if uid == 1:
                        return FakeResponse(422, {"detail": "still rejected"})
                    return FakeResponse(200, {"memory": {"id": uid}})

            timestamps = iter([
                "2026-01-01T00:01:00+00:00",
                "2026-01-01T00:02:00+00:00",
                "2026-01-01T00:03:00+00:00",
                "2026-01-01T00:04:00+00:00",
            ])

            with patch.object(worker, "ACCOUNTS_PATH", str(accounts_path)), \
                 patch.object(worker, "DEAD_LETTER_PATH", str(dl_path)), \
                 patch.object(worker, "IMAPClient", return_value=fake_client), \
                 patch.object(worker, "session", FakeSession()), \
                 patch.object(worker, "utc_now", side_effect=lambda: next(timestamps)):
                run1 = worker.replay_dead_letters(limit=1, dead_letter_path=str(dl_path))
                run2 = worker.replay_dead_letters(limit=1, dead_letter_path=str(dl_path))
                run3 = worker.replay_dead_letters(limit=1, dead_letter_path=str(dl_path))
                run4 = worker.replay_dead_letters(limit=1, dead_letter_path=str(dl_path))

            self.assertEqual(attempted_order, [1, 2, 3, 1])
            self.assertEqual(run1["permanent_failures"], 1)
            self.assertEqual(run1["remaining"], 3)
            self.assertEqual(run2["replayed"], 1)
            self.assertEqual(run2["removed"], 1)
            self.assertEqual(run2["remaining"], 2)
            self.assertEqual(run3["replayed"], 1)
            self.assertEqual(run3["removed"], 1)
            self.assertEqual(run3["remaining"], 1)
            self.assertEqual(run4["permanent_failures"], 1)
            self.assertEqual(run4["remaining"], 1)

            persisted = json.loads(dl_path.read_text(encoding="utf-8"))
            uid1_entry = persisted["accounts"]["acct"]["INBOX"]["55"]["1"]
            self.assertEqual(uid1_entry["last_replayed_at"], "2026-01-01T00:02:00+00:00")

    def test_decode_header_value_handles_unknown_and_invalid_charsets(self):
        self.assertEqual(worker.decode_header_value("=?unknown-8bit?Q?test?="), "test")
        self.assertEqual(worker.decode_header_value("=?x-nonexistent-charset?B?SGVsbG8=?="), "Hello")

        raw_email = (
            b"Message-ID: <charset-test@example.test>\r\n"
            b"Subject: =?unknown-8bit?Q?Subject_Test?=\r\n"
            b"From: sender@example.test\r\n"
            b"To: recipient@example.test\r\n"
            b"MIME-Version: 1.0\r\n"
            b'Content-Type: multipart/mixed; boundary="b1"\r\n\r\n'
            b"--b1\r\n"
            b"Content-Type: text/plain\r\n\r\n"
            b"Hello body\r\n"
            b"--b1\r\n"
            b"Content-Type: text/plain\r\n"
            b'Content-Disposition: attachment; filename="=?unknown-8bit?Q?report.txt?="\r\n\r\n'
            b"Attachment text\r\n"
            b"--b1--\r\n"
        )
        summary = worker.parse_message_headers(
            1,
            {b"RFC822.HEADER": raw_email.split(b"\r\n\r\n", 1)[0] + b"\r\n\r\n", b"INTERNALDATE": "2026-01-01"},
        )
        self.assertEqual(summary["subject"], "Subject Test")

        parsed = worker._parse_rfc822_email(
            {b"RFC822": raw_email, b"INTERNALDATE": "2026-01-01"},
            attachment_text_limit=1000,
        )
        self.assertEqual(parsed["subject"], "Subject Test")
        self.assertIn("report.txt", parsed["body"])

    def test_fetch_message_headers_with_errors_isolates_per_uid_parse_failures(self):
        fake_client = MultiFolderFakeIMAPClient(
            [("INBOX", [b"\\Inbox"])],
            {"INBOX": {1: make_email_bytes(1), 2: make_email_bytes(2), 3: make_email_bytes(3)}},
        )
        fake_client.select_folder("INBOX", readonly=True)

        real_parse = worker.parse_message_headers

        def flaky_parse(uid, msg_data):
            if uid == 2:
                raise ValueError("synthetic header parse error")
            return real_parse(uid, msg_data)

        with patch.object(worker, "parse_message_headers", side_effect=flaky_parse):
            headers, parse_errors = worker.fetch_message_headers_with_errors(fake_client, [1, 2, 3])

        self.assertEqual(sorted(headers.keys()), [1, 3])
        self.assertEqual(sorted(parse_errors.keys()), [2])
        self.assertIsInstance(parse_errors[2], ValueError)

        class BrokenTransportClient:
            def fetch(self, uids, items):
                raise RuntimeError("IMAP transport down")

        with self.assertRaises(RuntimeError):
            worker.fetch_message_headers_with_errors(BrokenTransportClient(), [1, 2])

    def test_header_parse_error_on_uid2_dead_letters_in_order_and_ingests_uid1_and_uid3(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            state_path = Path(temp_dir) / "state.json"
            dl_path = Path(temp_dir) / "dead-letter.json"
            events = []
            body_fetched_uids = []
            statuses = []

            class TrackingIMAPClient(MultiFolderFakeIMAPClient):
                def fetch(self, uids, items):
                    if items == worker.BODY_FETCH_ITEMS:
                        body_fetched_uids.extend(uids)
                    return super().fetch(uids, items)

            fake_client = TrackingIMAPClient(
                [("INBOX", [b"\\Inbox"])],
                {
                    "INBOX": {
                        1: make_email_bytes(1),
                        2: make_email_bytes(2),
                        3: make_email_bytes(3),
                    }
                },
                {"INBOX": 55},
            )

            real_parse = worker.parse_message_headers
            real_save_dl = worker.save_dead_letters

            def flaky_parse(uid, msg_data):
                if uid == 2:
                    raise ValueError("malformed header on uid 2")
                return real_parse(uid, msg_data)

            def spy_save_dl(ledger, path=None):
                events.append(("dead_letter", sorted(ledger["accounts"]["acct"]["INBOX"]["55"].keys())))
                return real_save_dl(ledger, path)

            class FakeSession:
                def post(self, url, json=None, timeout=None, headers=None):
                    uid = int(json["metadata"]["uid"])
                    events.append(("ingest", uid))
                    return FakeResponse(200, {"memory": {"id": uid}})

            with patch.object(worker, "IMAPClient", return_value=fake_client), \
                 patch.object(worker, "STATE_PATH", str(state_path)), \
                 patch.object(worker, "DEAD_LETTER_PATH", str(dl_path)), \
                 patch.object(worker, "parse_message_headers", side_effect=flaky_parse), \
                 patch.object(worker, "save_dead_letters", side_effect=spy_save_dl), \
                 patch.object(worker, "session", FakeSession()), \
                 patch.object(worker, "save_status", side_effect=statuses.append):
                self.assertTrue(worker.process_account(
                    {"name": "acct", "host": "imap.example.test", "user": "u", "password": "p"},
                    {"batch_size": 200, "attachment_text_limit": 50000, "content_limit": 100000},
                ))

            self.assertEqual(len(events), 3)
            self.assertIn(("ingest", 1), events)
            self.assertIn(("dead_letter", ["2"]), events)
            self.assertIn(("ingest", 3), events)
            self.assertLess(events.index(("ingest", 1)), events.index(("dead_letter", ["2"])))
            self.assertEqual(body_fetched_uids, [1, 3])
            saved_state = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(saved_state["acct"]["INBOX"], {"uid": 3, "uidvalidity": "55"})

            ledger = json.loads(dl_path.read_text(encoding="utf-8"))
            self.assertEqual(ledger["version"], 1)
            entry = ledger["accounts"]["acct"]["INBOX"]["55"]["2"]
            self.assertEqual(entry["uid"], 2)
            self.assertEqual(entry["operation"], "ingest")
            self.assertIn("Header parse error (ValueError)", entry["error"])

            self.assertEqual(statuses[-1]["status"], "idle")
            self.assertIn("last_success_at", statuses[-1])
            self.assertEqual(statuses[-1]["details"]["dead_letter_count"], 1)
            self.assertEqual(len(statuses[-1]["details"]["failed_messages"]), 1)
            self.assertEqual(statuses[-1]["details"]["failed_messages"][0]["uid"], 2)

    def test_quarantine_header_parse_error_dead_letters_with_delete_operation(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            state_path = Path(temp_dir) / "state.json"
            dl_path = Path(temp_dir) / "dead-letter.json"
            deleted_uids = []
            statuses = []

            fake_client = MultiFolderFakeIMAPClient(
                [("Spam", [b"\\Junk"])],
                {
                    "Spam": {
                        1: make_email_bytes(1),
                        2: make_email_bytes(2),
                        3: make_email_bytes(3),
                    }
                },
                {"Spam": 88},
            )

            real_parse = worker.parse_message_headers

            def flaky_parse(uid, msg_data):
                if uid == 2:
                    raise RuntimeError("corrupt spam header")
                return real_parse(uid, msg_data)

            class FakeSession:
                def post(self, url, json=None, timeout=None, headers=None):
                    if not url.endswith("/delete-email"):
                        raise AssertionError(f"Unexpected URL: {url}")
                    deleted_uids.append(int(json["uid"]))
                    return FakeResponse(200, {"deleted": 1})

            with patch.object(worker, "IMAPClient", return_value=fake_client), \
                 patch.object(worker, "STATE_PATH", str(state_path)), \
                 patch.object(worker, "DEAD_LETTER_PATH", str(dl_path)), \
                 patch.object(worker, "parse_message_headers", side_effect=flaky_parse), \
                 patch.object(worker, "session", FakeSession()), \
                 patch.object(worker, "save_status", side_effect=statuses.append):
                self.assertTrue(worker.process_account(
                    {"name": "acct", "host": "imap.example.test", "user": "u", "password": "p"},
                    {"batch_size": 200, "attachment_text_limit": 50000, "content_limit": 100000},
                ))

            self.assertEqual(sorted(deleted_uids), [1, 3])
            saved_state = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(saved_state["acct"]["Spam"], {"uid": 3, "uidvalidity": "88"})

            ledger = json.loads(dl_path.read_text(encoding="utf-8"))
            entry = ledger["accounts"]["acct"]["Spam"]["88"]["2"]
            self.assertEqual(entry["operation"], "delete")
            self.assertIn("Header parse error (RuntimeError)", entry["error"])
            self.assertEqual(statuses[-1]["status"], "idle")

    def test_missing_rfc822_key_on_uid2_dead_letters_and_ingests_uid1_and_uid3(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            state_path = Path(temp_dir) / "state.json"
            dl_path = Path(temp_dir) / "dead-letter.json"
            ingested_uids = []
            statuses = []

            class MissingRFC822IMAPClient(MultiFolderFakeIMAPClient):
                def fetch(self, uids, items):
                    result = super().fetch(uids, items)
                    if items == worker.BODY_FETCH_ITEMS and 2 in result:
                        result[2] = {b"INTERNALDATE": "2026-01-01 00:00:00+00:00"}
                    return result

            fake_client = MissingRFC822IMAPClient(
                [("INBOX", [b"\\Inbox"])],
                {
                    "INBOX": {
                        1: make_email_bytes(1),
                        2: make_email_bytes(2, subject="Corrupt Body"),
                        3: make_email_bytes(3),
                    }
                },
                {"INBOX": 55},
            )

            class FakeSession:
                def post(self, url, json=None, timeout=None, headers=None):
                    uid = int(json["metadata"]["uid"])
                    ingested_uids.append(uid)
                    return FakeResponse(200, {"memory": {"id": uid}})

            with patch.object(worker, "IMAPClient", return_value=fake_client), \
                 patch.object(worker, "STATE_PATH", str(state_path)), \
                 patch.object(worker, "DEAD_LETTER_PATH", str(dl_path)), \
                 patch.object(worker, "session", FakeSession()), \
                 patch.object(worker, "save_status", side_effect=statuses.append):
                self.assertTrue(worker.process_account(
                    {"name": "acct", "host": "imap.example.test", "user": "u", "password": "p"},
                    {"batch_size": 200, "attachment_text_limit": 50000, "content_limit": 100000},
                ))

            self.assertEqual(sorted(ingested_uids), [1, 3])
            saved_state = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(saved_state["acct"]["INBOX"], {"uid": 3, "uidvalidity": "55"})

            ledger = json.loads(dl_path.read_text(encoding="utf-8"))
            entry = ledger["accounts"]["acct"]["INBOX"]["55"]["2"]
            self.assertEqual(entry["uid"], 2)
            self.assertEqual(entry["operation"], "ingest")
            self.assertEqual(entry["subject"], "Corrupt Body")
            self.assertIn("Parse error (KeyError)", entry["error"])

            self.assertEqual(statuses[-1]["status"], "idle")
            self.assertIn("last_success_at", statuses[-1])
            self.assertEqual(statuses[-1]["details"]["dead_letter_count"], 1)
            self.assertEqual(len(statuses[-1]["details"]["failed_messages"]), 1)
            self.assertEqual(statuses[-1]["details"]["failed_messages"][0]["uid"], 2)

    def test_save_dead_letters_uses_unique_temp_file_and_cleans_up_only_own_temp_file_on_error(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            dl_path = Path(temp_dir) / "dead-letter.json"
            original = {"version": 1, "accounts": {}}
            worker.save_dead_letters(original, str(dl_path))
            original_raw = dl_path.read_text(encoding="utf-8")

            sibling_tmp = Path(temp_dir) / ".dead-letter.json.other.tmp"
            sibling_tmp.write_text("unrelated temp file", encoding="utf-8")

            created_temps = []
            real_replace = worker.os.replace

            def failing_replace(src, dst):
                created_temps.append(src)
                raise OSError("simulated replace failure")

            with patch.object(worker.os, "replace", side_effect=failing_replace):
                with self.assertRaisesRegex(OSError, "simulated replace failure"):
                    worker.save_dead_letters(
                        {"version": 1, "accounts": {"acct": {}}},
                        str(dl_path),
                    )

            self.assertEqual(len(created_temps), 1)
            self.assertNotEqual(created_temps[0], f"{dl_path}.tmp")
            self.assertFalse(os.path.exists(created_temps[0]))
            self.assertTrue(sibling_tmp.exists())
            self.assertEqual(sibling_tmp.read_text(encoding="utf-8"), "unrelated temp file")
            self.assertEqual(dl_path.read_text(encoding="utf-8"), original_raw)

            # Verify two consecutive saves create distinct temp filenames.
            seen_temps = []

            def recording_replace(src, dst):
                seen_temps.append(src)
                return real_replace(src, dst)

            with patch.object(worker.os, "replace", side_effect=recording_replace):
                worker.save_dead_letters(original, str(dl_path))
                worker.save_dead_letters(original, str(dl_path))

            self.assertEqual(len(seen_temps), 2)
            self.assertNotEqual(seen_temps[0], seen_temps[1])

    def test_concurrent_save_and_load_dead_letters_stress_no_errors(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            dl_path = Path(temp_dir) / "dead-letter.json"
            worker.save_dead_letters({"version": 1, "accounts": {}}, str(dl_path))

            num_writers = 8
            writes_per_thread = 40
            num_readers = 4
            reads_per_thread = 60
            start_barrier = threading.Barrier(num_writers + num_readers)
            errors = []
            errors_lock = threading.Lock()

            def writer_worker(worker_id):
                try:
                    start_barrier.wait(timeout=10)
                    for i in range(writes_per_thread):
                        ledger = {"version": 1, "accounts": {}}
                        worker.record_dead_letter(
                            ledger,
                            account_name="acct",
                            folder_name="INBOX",
                            uidvalidity="55",
                            uid=worker_id * 1000 + i,
                            operation="ingest",
                            error=f"HTTP 422: worker {worker_id} iter {i}",
                        )
                        worker.save_dead_letters(ledger, str(dl_path))
                except BaseException as exc:
                    with errors_lock:
                        errors.append(exc)

            def reader_worker():
                try:
                    start_barrier.wait(timeout=10)
                    for _ in range(reads_per_thread):
                        loaded = worker.load_dead_letters(str(dl_path))
                        self.assertEqual(loaded.get("version"), 1)
                except BaseException as exc:
                    with errors_lock:
                        errors.append(exc)

            threads = [
                threading.Thread(target=writer_worker, args=(wid,))
                for wid in range(num_writers)
            ] + [
                threading.Thread(target=reader_worker)
                for _ in range(num_readers)
            ]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=30)
                self.assertFalse(t.is_alive(), "stress test thread timed out")

            self.assertEqual(errors, [])
            final_ledger = worker.load_dead_letters(str(dl_path))
            self.assertEqual(final_ledger["version"], 1)
            leftover_tmps = [p.name for p in Path(temp_dir).glob("*.tmp")]
            self.assertEqual(leftover_tmps, [])

    def test_concurrent_process_account_records_uid201_while_replay_removes_uid100(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            state_path = Path(temp_dir) / "state.json"
            accounts_path = Path(temp_dir) / "accounts.json"
            dl_path = Path(temp_dir) / "dead-letter.json"
            accounts_path.write_text(json.dumps([
                {"name": "acct", "host": "imap.example.test", "user": "u", "password": "p"},
            ]))
            state_path.write_text(json.dumps({
                "acct": {"INBOX": {"uid": 200, "uidvalidity": "55"}},
            }))

            initial_ledger = {"version": 1, "accounts": {}}
            worker.record_dead_letter(
                initial_ledger,
                account_name="acct",
                folder_name="INBOX",
                uidvalidity="55",
                uid=100,
                operation="ingest",
                error="HTTP 422: prior failure",
            )
            worker.save_dead_letters(initial_ledger, str(dl_path))

            replay_in_flight = threading.Event()
            process_finished = threading.Event()
            replay_result = {}
            replay_errors = []

            class SynchronizedSession:
                def post(self, url, json=None, timeout=None, headers=None):
                    uid = int(json["metadata"]["uid"])
                    if uid == 100:
                        replay_in_flight.set()
                        assert process_finished.wait(timeout=10), "timed out waiting for process_account"
                        return FakeResponse(200, {"memory": {"id": 100}})
                    if uid == 201:
                        return FakeResponse(422, {"detail": "permanent failure on 201"})
                    return FakeResponse(200, {"memory": {"id": uid}})

            def make_client(_host, **_kwargs):
                return MultiFolderFakeIMAPClient(
                    [("INBOX", [b"\\Inbox"])],
                    {
                        "INBOX": {
                            100: make_email_bytes(100, subject="Replayed 100"),
                            201: make_email_bytes(201, subject="New Poison 201"),
                        }
                    },
                    {"INBOX": 55},
                )

            def run_replay():
                try:
                    replay_result["stats"] = worker.replay_dead_letters(dead_letter_path=str(dl_path))
                except BaseException as exc:
                    replay_errors.append(exc)

            statuses = []
            with patch.object(worker, "ACCOUNTS_PATH", str(accounts_path)), \
                 patch.object(worker, "STATE_PATH", str(state_path)), \
                 patch.object(worker, "DEAD_LETTER_PATH", str(dl_path)), \
                 patch.object(worker, "IMAPClient", side_effect=make_client), \
                 patch.object(worker, "session", SynchronizedSession()), \
                 patch.object(worker, "save_status", side_effect=statuses.append):
                replay_thread = threading.Thread(target=run_replay)
                replay_thread.start()
                self.assertTrue(replay_in_flight.wait(timeout=10))

                ok = worker.process_account(
                    {"name": "acct", "host": "imap.example.test", "user": "u", "password": "p"},
                    {"batch_size": 200, "attachment_text_limit": 50000, "content_limit": 100000},
                )
                process_finished.set()
                replay_thread.join(timeout=10)

            self.assertTrue(ok)
            self.assertEqual(replay_errors, [])
            self.assertFalse(replay_thread.is_alive())

            persisted = json.loads(dl_path.read_text(encoding="utf-8"))
            epoch = persisted["accounts"]["acct"]["INBOX"]["55"]
            self.assertNotIn("100", epoch)
            self.assertIn("201", epoch)

            saved_state = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(saved_state["acct"]["INBOX"], {"uid": 201, "uidvalidity": "55"})

            self.assertEqual(replay_result["stats"]["replayed"], 1)
            self.assertEqual(replay_result["stats"]["removed"], 1)
            self.assertEqual(replay_result["stats"]["remaining"], 1)

    def test_concurrent_replay_removes_uid100_before_process_account_records_uid201(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            state_path = Path(temp_dir) / "state.json"
            accounts_path = Path(temp_dir) / "accounts.json"
            dl_path = Path(temp_dir) / "dead-letter.json"
            accounts_path.write_text(json.dumps([
                {"name": "acct", "host": "imap.example.test", "user": "u", "password": "p"},
            ]))
            state_path.write_text(json.dumps({
                "acct": {"INBOX": {"uid": 200, "uidvalidity": "55"}},
            }))

            initial_ledger = {"version": 1, "accounts": {}}
            worker.record_dead_letter(
                initial_ledger,
                account_name="acct",
                folder_name="INBOX",
                uidvalidity="55",
                uid=100,
                operation="ingest",
                error="HTTP 422: prior failure",
            )
            worker.save_dead_letters(initial_ledger, str(dl_path))

            process_in_flight = threading.Event()
            replay_finished = threading.Event()
            process_result = {}
            process_errors = []
            statuses = []

            class SynchronizedSession:
                def post(self, url, json=None, timeout=None, headers=None):
                    uid = int(json["metadata"]["uid"])
                    if uid == 201:
                        process_in_flight.set()
                        assert replay_finished.wait(timeout=10), "timed out waiting for replay_dead_letters"
                        return FakeResponse(422, {"detail": "permanent failure on 201"})
                    if uid == 100:
                        return FakeResponse(200, {"memory": {"id": 100}})
                    return FakeResponse(200, {"memory": {"id": uid}})

            def make_client(_host, **_kwargs):
                return MultiFolderFakeIMAPClient(
                    [("INBOX", [b"\\Inbox"])],
                    {
                        "INBOX": {
                            100: make_email_bytes(100, subject="Replayed 100"),
                            201: make_email_bytes(201, subject="New Poison 201"),
                        }
                    },
                    {"INBOX": 55},
                )

            def run_process():
                try:
                    process_result["ok"] = worker.process_account(
                        {"name": "acct", "host": "imap.example.test", "user": "u", "password": "p"},
                        {"batch_size": 200, "attachment_text_limit": 50000, "content_limit": 100000},
                    )
                except BaseException as exc:
                    process_errors.append(exc)

            with patch.object(worker, "ACCOUNTS_PATH", str(accounts_path)), \
                 patch.object(worker, "STATE_PATH", str(state_path)), \
                 patch.object(worker, "DEAD_LETTER_PATH", str(dl_path)), \
                 patch.object(worker, "IMAPClient", side_effect=make_client), \
                 patch.object(worker, "session", SynchronizedSession()), \
                 patch.object(worker, "save_status", side_effect=statuses.append):
                process_thread = threading.Thread(target=run_process)
                process_thread.start()
                self.assertTrue(process_in_flight.wait(timeout=10))

                replay_stats = worker.replay_dead_letters(dead_letter_path=str(dl_path))
                replay_finished.set()
                process_thread.join(timeout=10)

            self.assertEqual(process_errors, [])
            self.assertFalse(process_thread.is_alive())
            self.assertTrue(process_result.get("ok"))
            self.assertEqual(replay_stats["removed"], 1)
            self.assertEqual(replay_stats["remaining"], 0)

            persisted = json.loads(dl_path.read_text(encoding="utf-8"))
            epoch = persisted["accounts"]["acct"]["INBOX"]["55"]
            self.assertNotIn("100", epoch)
            self.assertIn("201", epoch)

            saved_state = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(saved_state["acct"]["INBOX"], {"uid": 201, "uidvalidity": "55"})
            self.assertEqual(statuses[-1]["details"]["dead_letter_count"], 1)

    def test_concurrent_uidvalidity_prune_preserves_concurrent_additions_in_other_folder(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            state_path = Path(temp_dir) / "state.json"
            dl_path = Path(temp_dir) / "dead-letter.json"
            statuses = []

            ledger = {"version": 1, "accounts": {}}
            worker.record_dead_letter(
                ledger,
                account_name="acct",
                folder_name="INBOX",
                uidvalidity="10",
                uid=2,
                operation="ingest",
                error="HTTP 422: old epoch",
            )
            worker.record_dead_letter(
                ledger,
                account_name="acct",
                folder_name="Archive",
                uidvalidity="20",
                uid=5,
                operation="ingest",
                error="HTTP 422: existing archive failure",
            )
            worker.save_dead_letters(ledger, str(dl_path))

            concurrent_added = False

            class ConcurrentInjectingIMAPClient(MultiFolderFakeIMAPClient):
                def select_folder(self, name, readonly=True):
                    nonlocal concurrent_added
                    if name == "INBOX" and not concurrent_added:
                        concurrent_added = True
                        worker.mutate_dead_letters(
                            lambda current: worker.record_dead_letter(
                                current,
                                account_name="acct",
                                folder_name="Archive",
                                uidvalidity="20",
                                uid=99,
                                operation="ingest",
                                error="HTTP 422: concurrent addition",
                            ),
                            str(dl_path),
                        )
                    return super().select_folder(name, readonly=readonly)

            fake_client = ConcurrentInjectingIMAPClient(
                [("INBOX", [b"\\Inbox"]), ("Archive", [])],
                {"INBOX": {1: make_email_bytes(1)}, "Archive": {}},
                {"INBOX": 11, "Archive": 20},
            )

            class FakeSession:
                def post(self, url, json=None, timeout=None, headers=None):
                    return FakeResponse(200, {"memory": {"id": 1}})

            with patch.object(worker, "IMAPClient", return_value=fake_client), \
                 patch.object(worker, "STATE_PATH", str(state_path)), \
                 patch.object(worker, "DEAD_LETTER_PATH", str(dl_path)), \
                 patch.object(worker, "session", FakeSession()), \
                 patch.object(worker, "save_status", side_effect=statuses.append):
                self.assertTrue(worker.process_account(
                    {"name": "acct", "host": "imap.example.test", "user": "u", "password": "p"},
                    {"batch_size": 200, "attachment_text_limit": 50000, "content_limit": 100000},
                ))

            persisted = json.loads(dl_path.read_text(encoding="utf-8"))
            self.assertNotIn("INBOX", persisted["accounts"]["acct"])
            archive_epoch = persisted["accounts"]["acct"]["Archive"]["20"]
            self.assertIn("5", archive_epoch)
            self.assertIn("99", archive_epoch)
            self.assertEqual(statuses[-1]["details"]["dead_letter_count"], 2)

    def test_replay_metadata_update_does_not_resurrect_concurrently_removed_entry(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            accounts_path = Path(temp_dir) / "accounts.json"
            dl_path = Path(temp_dir) / "dead-letter.json"
            accounts_path.write_text(json.dumps([
                {"name": "acct", "host": "imap.example.test", "user": "u", "password": "p"},
            ]))

            ledger = {"version": 1, "accounts": {}}
            worker.record_dead_letter(
                ledger,
                account_name="acct",
                folder_name="INBOX",
                uidvalidity="55",
                uid=100,
                operation="ingest",
                error="HTTP 422: prior failure",
            )
            worker.save_dead_letters(ledger, str(dl_path))

            class ConcurrentRemoveSession:
                def post(self, url, json=None, timeout=None, headers=None):
                    # Simulate another process removing UID 100 and adding UID 202 while replay runs.
                    worker.mutate_dead_letters(
                        lambda current: (
                            worker.remove_dead_letter(current, "acct", "INBOX", "55", 100),
                            worker.record_dead_letter(
                                current,
                                account_name="acct",
                                folder_name="INBOX",
                                uidvalidity="55",
                                uid=202,
                                operation="ingest",
                                error="HTTP 422: concurrent failure",
                            ),
                        )[1],
                        str(dl_path),
                    )
                    return FakeResponse(422, {"detail": "still rejected"})

            fake_client = MultiFolderFakeIMAPClient(
                [("INBOX", [b"\\Inbox"])],
                {"INBOX": {100: make_email_bytes(100)}},
                {"INBOX": 55},
            )

            with patch.object(worker, "ACCOUNTS_PATH", str(accounts_path)), \
                 patch.object(worker, "DEAD_LETTER_PATH", str(dl_path)), \
                 patch.object(worker, "IMAPClient", return_value=fake_client), \
                 patch.object(worker, "session", ConcurrentRemoveSession()):
                stats = worker.replay_dead_letters(dead_letter_path=str(dl_path))

            self.assertEqual(stats["permanent_failures"], 1)
            self.assertEqual(stats["remaining"], 1)
            persisted = json.loads(dl_path.read_text(encoding="utf-8"))
            epoch = persisted["accounts"]["acct"]["INBOX"]["55"]
            self.assertNotIn("100", epoch)
            self.assertIn("202", epoch)

    def test_lock_and_write_failures_fail_closed(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            state_path = Path(temp_dir) / "state.json"
            dl_path = Path(temp_dir) / "dead-letter.json"
            statuses = []

            # Lock creation PermissionError fails closed in load_dead_letters and process_account.
            with patch.object(worker.os, "open", side_effect=PermissionError("cannot create lock file")):
                with self.assertRaises(worker.DeadLetterLedgerError):
                    worker.load_dead_letters(str(dl_path))
                with self.assertRaises(PermissionError):
                    worker.save_dead_letters({"version": 1, "accounts": {}}, str(dl_path))

                with patch.object(worker, "STATE_PATH", str(state_path)), \
                     patch.object(worker, "DEAD_LETTER_PATH", str(dl_path)), \
                     patch.object(worker, "IMAPClient") as imap_factory, \
                     patch.object(worker, "save_status", side_effect=statuses.append):
                    ok = worker.process_account(
                        {"name": "acct", "host": "imap.example.test", "user": "u", "password": "p"},
                        {"batch_size": 200, "attachment_text_limit": 50000, "content_limit": 100000},
                    )
                    self.assertFalse(ok)
                    imap_factory.assert_not_called()

            self.assertEqual(statuses[-1]["status"], "error")
            self.assertFalse(state_path.exists())

            # Lock acquisition FileNotFoundError also fails closed instead of returning empty ledger.
            with patch.object(worker.os, "open", side_effect=FileNotFoundError("lock parent vanished")):
                with self.assertRaises(worker.DeadLetterLedgerError):
                    worker.load_dead_letters(str(dl_path))

    def test_replay_delete_isolates_malformed_rfc2047_header_parse_error_and_continues(self):
        from email.errors import HeaderParseError

        malformed_subject = "=?utf-8?b?abcde?="
        with self.assertRaises(HeaderParseError):
            worker.decode_header_value(malformed_subject)

        with tempfile.TemporaryDirectory() as temp_dir:
            accounts_path = Path(temp_dir) / "accounts.json"
            dl_path = Path(temp_dir) / "dead-letter.json"
            accounts_path.write_text(json.dumps([
                {"name": "acct", "host": "imap.example.test", "user": "u", "password": "p"},
            ]))

            ledger = {"version": 1, "accounts": {}}
            worker.record_dead_letter(
                ledger,
                account_name="acct",
                folder_name="Spam",
                uidvalidity="88",
                uid=10,
                operation="delete",
                error="Header parse error (HeaderParseError): Base64 decoding error",
                subject="Stored Subject 10",
                message_id="<stored-10@example.test>",
            )
            worker.record_dead_letter(
                ledger,
                account_name="acct",
                folder_name="Spam",
                uidvalidity="88",
                uid=11,
                operation="delete",
                error="HTTP 422: prior delete failure",
            )
            worker.save_dead_letters(ledger, str(dl_path))

            malformed_headers = (
                "Message-ID: <ignored-10@example.test>\r\n"
                f"Subject: {malformed_subject}\r\n"
                "From: sender@example.test\r\n"
                "To: recipient@example.test\r\n"
                "Date: Thu, 01 Jan 2026 00:00:00 +0000\r\n"
                "Content-Type: text/plain\r\n\r\n"
            ).encode("utf-8")

            fake_client = MultiFolderFakeIMAPClient(
                [("Spam", [b"\\Junk"])],
                {
                    "Spam": {
                        10: (malformed_headers, malformed_headers + b"Body 10"),
                        11: make_email_bytes(11, subject="Valid Spam 11", message_id="<msg-11@example.test>"),
                    }
                },
                {"Spam": 88},
            )

            delete_payloads = []

            class FakeSession:
                def post(self, url, json=None, timeout=None, headers=None):
                    if not url.endswith("/delete-email"):
                        raise AssertionError(f"Unexpected URL: {url}")
                    delete_payloads.append(dict(json))
                    return FakeResponse(200, {"deleted": 1})

            with patch.object(worker, "ACCOUNTS_PATH", str(accounts_path)), \
                 patch.object(worker, "DEAD_LETTER_PATH", str(dl_path)), \
                 patch.object(worker, "IMAPClient", return_value=fake_client), \
                 patch.object(worker, "session", FakeSession()):
                stats = worker.replay_dead_letters(dead_letter_path=str(dl_path))

            self.assertEqual(stats["attempted"], 2)
            self.assertEqual(stats["replayed"], 2)
            self.assertEqual(stats["removed"], 2)
            self.assertEqual(stats["transient_failures"], 0)
            self.assertEqual(stats["permanent_failures"], 0)
            self.assertEqual(stats["remaining"], 0)

            self.assertEqual(len(delete_payloads), 2)
            self.assertEqual(delete_payloads[0]["account"], "acct")
            self.assertEqual(delete_payloads[0]["folder"], "Spam")
            self.assertEqual(delete_payloads[0]["uid"], "10")
            self.assertEqual(delete_payloads[0]["uidvalidity"], "88")
            self.assertEqual(delete_payloads[0]["subject"], "Stored Subject 10")
            self.assertEqual(delete_payloads[0]["message_id"], "stored-10@example.test")
            self.assertEqual(delete_payloads[0]["sender"], "")
            self.assertEqual(delete_payloads[0]["receiver"], "")
            self.assertEqual(delete_payloads[0]["date"], "")

            self.assertEqual(delete_payloads[1]["account"], "acct")
            self.assertEqual(delete_payloads[1]["folder"], "Spam")
            self.assertEqual(delete_payloads[1]["uid"], "11")
            self.assertEqual(delete_payloads[1]["uidvalidity"], "88")
            self.assertEqual(delete_payloads[1]["subject"], "Valid Spam 11")
            self.assertEqual(delete_payloads[1]["message_id"], "msg-11@example.test")

            persisted = json.loads(dl_path.read_text(encoding="utf-8"))
            self.assertEqual(persisted["accounts"], {})

    def test_replay_delete_imap_transport_error_aborts_folder_and_keeps_entries_for_retry(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            accounts_path = Path(temp_dir) / "accounts.json"
            dl_path = Path(temp_dir) / "dead-letter.json"
            accounts_path.write_text(json.dumps([
                {"name": "acct", "host": "imap.example.test", "user": "u", "password": "p"},
            ]))

            ledger = {"version": 1, "accounts": {}}
            for uid in (10, 11):
                worker.record_dead_letter(
                    ledger,
                    account_name="acct",
                    folder_name="Spam",
                    uidvalidity="88",
                    uid=uid,
                    operation="delete",
                    error="HTTP 422: prior delete failure",
                )
            worker.record_dead_letter(
                ledger,
                account_name="acct",
                folder_name="Trash",
                uidvalidity="99",
                uid=20,
                operation="delete",
                error="HTTP 422: prior delete failure",
            )
            worker.save_dead_letters(ledger, str(dl_path))

            fetched_uids = []

            class FaultyDeleteFetchIMAPClient(MultiFolderFakeIMAPClient):
                def fetch(self, uids, items):
                    fetched_uids.append((self.current_folder, list(uids)))
                    if self.current_folder == "Spam":
                        raise OSError("imap fetch timeout")
                    return super().fetch(uids, items)

            fake_client = FaultyDeleteFetchIMAPClient(
                [("Spam", [b"\\Junk"]), ("Trash", [b"\\Trash"])],
                {
                    "Spam": {
                        10: make_email_bytes(10),
                        11: make_email_bytes(11),
                    },
                    "Trash": {
                        20: make_email_bytes(20),
                    },
                },
                {"Spam": 88, "Trash": 99},
            )

            deleted_uids = []

            class FakeSession:
                def post(self, url, json=None, timeout=None, headers=None):
                    if not url.endswith("/delete-email"):
                        raise AssertionError(f"Unexpected URL: {url}")
                    deleted_uids.append(int(json["uid"]))
                    return FakeResponse(200, {"deleted": 1})

            with patch.object(worker, "ACCOUNTS_PATH", str(accounts_path)), \
                 patch.object(worker, "DEAD_LETTER_PATH", str(dl_path)), \
                 patch.object(worker, "IMAPClient", return_value=fake_client), \
                 patch.object(worker, "session", FakeSession()):
                stats = worker.replay_dead_letters(dead_letter_path=str(dl_path))

            self.assertEqual(stats["attempted"], 2)
            self.assertEqual(stats["replayed"], 1)
            self.assertEqual(stats["removed"], 1)
            self.assertEqual(stats["transient_failures"], 1)
            self.assertEqual(stats["remaining"], 2)
            self.assertEqual(
                fetched_uids,
                [("Spam", [10, 11]), ("Spam", [10]), ("Trash", [20])],
            )
            self.assertEqual(deleted_uids, [20])

            persisted = json.loads(dl_path.read_text(encoding="utf-8"))
            self.assertNotIn("Trash", persisted["accounts"]["acct"])
            spam_epoch = persisted["accounts"]["acct"]["Spam"]["88"]
            self.assertIn("10", spam_epoch)
            self.assertIn("11", spam_epoch)
            self.assertTrue(spam_epoch["10"].get("last_replayed_at"))
            self.assertNotIn("last_replayed_at", spam_epoch["11"])

    def test_simultaneous_uidvalidity_reset_across_ten_folders_batches_single_prune(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            state_path = Path(temp_dir) / "state.json"
            dl_path = Path(temp_dir) / "dead-letter.json"
            statuses = []

            folder_names = [f"Folder-{idx:02d}" for idx in range(10)]
            ledger = {"version": 1, "accounts": {}}
            for idx, folder_name in enumerate(folder_names):
                worker.record_dead_letter(
                    ledger,
                    account_name="acct",
                    folder_name=folder_name,
                    uidvalidity="10",
                    uid=idx + 1,
                    operation="ingest",
                    error="HTTP 422: stale epoch",
                )
            worker.save_dead_letters(ledger, str(dl_path))

            fake_client = MultiFolderFakeIMAPClient(
                [(folder_name, []) for folder_name in folder_names],
                {folder_name: {} for folder_name in folder_names},
                {folder_name: 11 for folder_name in folder_names},
            )

            real_mutate = worker.mutate_dead_letters
            real_save = worker.save_dead_letters
            real_flock = worker.fcntl.flock
            mutate_calls = 0
            save_calls = 0
            exclusive_flocks = 0

            def spy_mutate(*args, **kwargs):
                nonlocal mutate_calls
                mutate_calls += 1
                return real_mutate(*args, **kwargs)

            def spy_save(*args, **kwargs):
                nonlocal save_calls
                save_calls += 1
                return real_save(*args, **kwargs)

            def spy_flock(fd, operation):
                nonlocal exclusive_flocks
                if operation & worker.fcntl.LOCK_EX:
                    exclusive_flocks += 1
                return real_flock(fd, operation)

            with patch.object(worker, "IMAPClient", return_value=fake_client), \
                 patch.object(worker, "STATE_PATH", str(state_path)), \
                 patch.object(worker, "DEAD_LETTER_PATH", str(dl_path)), \
                 patch.object(worker, "save_status", side_effect=statuses.append), \
                 patch.object(worker, "mutate_dead_letters", side_effect=spy_mutate), \
                 patch.object(worker, "save_dead_letters", side_effect=spy_save), \
                 patch.object(worker.fcntl, "flock", side_effect=spy_flock):
                self.assertTrue(worker.process_account(
                    {"name": "acct", "host": "imap.example.test", "user": "u", "password": "p"},
                    {"batch_size": 200, "attachment_text_limit": 50000, "content_limit": 100000},
                ))

            self.assertEqual(mutate_calls, 1)
            self.assertEqual(save_calls, 1)
            self.assertEqual(exclusive_flocks, 1)
            persisted = json.loads(dl_path.read_text(encoding="utf-8"))
            self.assertEqual(persisted["accounts"], {})
            self.assertEqual(statuses[-1]["details"]["dead_letter_count"], 0)

    def test_steady_state_scan_skips_mutate_dead_letters_and_exclusive_flock(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            state_path = Path(temp_dir) / "state.json"
            dl_path = Path(temp_dir) / "dead-letter.json"
            statuses = []

            ledger = {"version": 1, "accounts": {}}
            worker.record_dead_letter(
                ledger,
                account_name="acct",
                folder_name="INBOX",
                uidvalidity="20",
                uid=5,
                operation="ingest",
                error="HTTP 422: current epoch",
            )
            worker.save_dead_letters(ledger, str(dl_path))

            fake_client = MultiFolderFakeIMAPClient(
                [("INBOX", [b"\\Inbox"]), ("Archive", [])],
                {"INBOX": {}, "Archive": {}},
                {"INBOX": 20, "Archive": 30},
            )

            real_flock = worker.fcntl.flock
            exclusive_flocks = 0

            def spy_flock(fd, operation):
                nonlocal exclusive_flocks
                if operation & worker.fcntl.LOCK_EX:
                    exclusive_flocks += 1
                return real_flock(fd, operation)

            with patch.object(worker, "IMAPClient", return_value=fake_client), \
                 patch.object(worker, "STATE_PATH", str(state_path)), \
                 patch.object(worker, "DEAD_LETTER_PATH", str(dl_path)), \
                 patch.object(worker, "save_status", side_effect=statuses.append), \
                 patch.object(worker, "mutate_dead_letters", wraps=worker.mutate_dead_letters) as mock_mutate, \
                 patch.object(worker.fcntl, "flock", side_effect=spy_flock):
                self.assertTrue(worker.process_account(
                    {"name": "acct", "host": "imap.example.test", "user": "u", "password": "p"},
                    {"batch_size": 200, "attachment_text_limit": 50000, "content_limit": 100000},
                ))

            mock_mutate.assert_not_called()
            self.assertEqual(exclusive_flocks, 0)
            self.assertEqual(statuses[-1]["details"]["dead_letter_count"], 1)

    def test_concurrent_dead_letter_replacement_during_scan_triggers_batched_prune_and_preserves_additions(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            state_path = Path(temp_dir) / "state.json"
            dl_path = Path(temp_dir) / "dead-letter.json"
            statuses = []

            # Initial ledger has only valid-epoch entries (no stale epochs in memory).
            ledger = {"version": 1, "accounts": {}}
            worker.record_dead_letter(
                ledger,
                account_name="acct",
                folder_name="Archive",
                uidvalidity="20",
                uid=5,
                operation="ingest",
                error="HTTP 422: existing archive failure",
            )
            worker.save_dead_letters(ledger, str(dl_path))
            initial_stat = worker._dead_letter_stat_signature(str(dl_path))
            concurrent_stat = None

            replaced_once = False

            class ConcurrentReplacingIMAPClient(MultiFolderFakeIMAPClient):
                def select_folder(self, name, readonly=True):
                    nonlocal replaced_once, concurrent_stat
                    if name == "INBOX" and not replaced_once:
                        replaced_once = True
                        # Another process replaces dead-letter.json (new inode via NamedTemporaryFile + os.replace)
                        # adding both a stale-epoch INBOX entry and a valid-epoch Archive entry.
                        def _concurrent_update(current):
                            worker.record_dead_letter(
                                current,
                                account_name="acct",
                                folder_name="INBOX",
                                uidvalidity="10",
                                uid=77,
                                operation="ingest",
                                error="HTTP 422: concurrent stale inbox entry",
                            )
                            worker.record_dead_letter(
                                current,
                                account_name="acct",
                                folder_name="Archive",
                                uidvalidity="20",
                                uid=99,
                                operation="ingest",
                                error="HTTP 422: concurrent valid archive entry",
                            )
                            return True

                        worker.mutate_dead_letters(_concurrent_update, str(dl_path))
                        concurrent_stat = worker._dead_letter_stat_signature(str(dl_path))
                    return super().select_folder(name, readonly=readonly)

            fake_client = ConcurrentReplacingIMAPClient(
                [("INBOX", [b"\\Inbox"]), ("Archive", [])],
                {"INBOX": {}, "Archive": {}},
                {"INBOX": 11, "Archive": 20},
            )

            real_mutate = worker.mutate_dead_letters
            process_mutate_calls = 0

            def spy_mutate(mutator, path=None, *args, **kwargs):
                nonlocal process_mutate_calls
                # Only count calls initiated by process_account (path is None).
                if path is None:
                    process_mutate_calls += 1
                return real_mutate(mutator, path=path, *args, **kwargs)

            with patch.object(worker, "IMAPClient", return_value=fake_client), \
                 patch.object(worker, "STATE_PATH", str(state_path)), \
                 patch.object(worker, "DEAD_LETTER_PATH", str(dl_path)), \
                 patch.object(worker, "save_status", side_effect=statuses.append), \
                 patch.object(worker, "mutate_dead_letters", side_effect=spy_mutate):
                self.assertTrue(worker.process_account(
                    {"name": "acct", "host": "imap.example.test", "user": "u", "password": "p"},
                    {"batch_size": 200, "attachment_text_limit": 50000, "content_limit": 100000},
                ))

            self.assertIsNotNone(concurrent_stat)
            self.assertNotEqual(concurrent_stat, initial_stat)
            self.assertEqual(process_mutate_calls, 1)
            persisted = json.loads(dl_path.read_text(encoding="utf-8"))
            self.assertNotIn("INBOX", persisted["accounts"]["acct"])
            archive_epoch = persisted["accounts"]["acct"]["Archive"]["20"]
            self.assertIn("5", archive_epoch)
            self.assertIn("99", archive_epoch)
            self.assertEqual(statuses[-1]["details"]["dead_letter_count"], 2)

    def test_mid_scan_uidvalidity_deferral_still_prunes_prior_observed_epochs(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            state_path = Path(temp_dir) / "state.json"
            dl_path = Path(temp_dir) / "dead-letter.json"
            statuses = []

            ledger = {"version": 1, "accounts": {}}
            worker.record_dead_letter(
                ledger,
                account_name="acct",
                folder_name="INBOX",
                uidvalidity="10",
                uid=1,
                operation="ingest",
                error="HTTP 422: stale inbox epoch",
            )
            worker.record_dead_letter(
                ledger,
                account_name="acct",
                folder_name="Archive",
                uidvalidity="20",
                uid=2,
                operation="ingest",
                error="HTTP 422: stale archive epoch",
            )
            worker.save_dead_letters(ledger, str(dl_path))

            archive_select_count = 0

            class ChangingArchiveIMAPClient(MultiFolderFakeIMAPClient):
                def select_folder(self, name, readonly=True):
                    nonlocal archive_select_count
                    self.current_folder = name
                    if name == "Archive":
                        archive_select_count += 1
                        return {b"UIDVALIDITY": 20 if archive_select_count == 1 else 21}
                    return {b"UIDVALIDITY": 11}

            fake_client = ChangingArchiveIMAPClient(
                [("INBOX", [b"\\Inbox"]), ("Archive", [])],
                {"INBOX": {}, "Archive": {5: make_email_bytes(5)}},
                {"INBOX": 11, "Archive": 20},
            )

            with patch.object(worker, "IMAPClient", return_value=fake_client), \
                 patch.object(worker, "STATE_PATH", str(state_path)), \
                 patch.object(worker, "DEAD_LETTER_PATH", str(dl_path)), \
                 patch.object(worker, "save_status", side_effect=statuses.append):
                self.assertTrue(worker.process_account(
                    {"name": "acct", "host": "imap.example.test", "user": "u", "password": "p"},
                    {"batch_size": 200, "attachment_text_limit": 50000, "content_limit": 100000},
                ))

            self.assertEqual(statuses[-1]["status"], "deferred")
            self.assertIn("UIDVALIDITY changed", statuses[-1]["last_error"])
            self.assertEqual(statuses[-1]["details"]["dead_letter_count"], 0)
            persisted = json.loads(dl_path.read_text(encoding="utf-8"))
            self.assertEqual(persisted["accounts"], {})

    def test_stat_oserror_falls_back_conservatively_to_single_batched_prune(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            state_path = Path(temp_dir) / "state.json"
            dl_path = Path(temp_dir) / "dead-letter.json"
            statuses = []

            ledger = {"version": 1, "accounts": {}}
            worker.record_dead_letter(
                ledger,
                account_name="acct",
                folder_name="INBOX",
                uidvalidity="20",
                uid=1,
                operation="ingest",
                error="HTTP 422: current epoch",
            )
            worker.save_dead_letters(ledger, str(dl_path))

            fake_client = MultiFolderFakeIMAPClient(
                [("INBOX", [b"\\Inbox"]), ("Archive", [])],
                {"INBOX": {}, "Archive": {}},
                {"INBOX": 20, "Archive": 30},
            )

            real_stat = os.stat

            def failing_stat(path, *args, **kwargs):
                if os.path.abspath(os.fspath(path)) == os.path.abspath(str(dl_path)):
                    raise OSError("synthetic stat failure")
                return real_stat(path, *args, **kwargs)

            with patch.object(worker, "IMAPClient", return_value=fake_client), \
                 patch.object(worker, "STATE_PATH", str(state_path)), \
                 patch.object(worker, "DEAD_LETTER_PATH", str(dl_path)), \
                 patch.object(worker, "save_status", side_effect=statuses.append), \
                 patch.object(worker.os, "stat", side_effect=failing_stat), \
                 patch.object(worker, "mutate_dead_letters", wraps=worker.mutate_dead_letters) as mock_mutate:
                self.assertTrue(worker.process_account(
                    {"name": "acct", "host": "imap.example.test", "user": "u", "password": "p"},
                    {"batch_size": 200, "attachment_text_limit": 50000, "content_limit": 100000},
                ))

            self.assertEqual(mock_mutate.call_count, 1)
            self.assertEqual(statuses[-1]["details"]["dead_letter_count"], 1)

    def test_replay_chunks_mixed_ledger_and_reduces_imap_select_calls(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            accounts_path = Path(temp_dir) / "accounts.json"
            dl_path = Path(temp_dir) / "dead-letter.json"
            accounts_path.write_text(json.dumps([
                {"name": "acct", "host": "imap.example.test", "user": "u", "password": "p"},
            ]))

            # 25 ingest (UIDs 1..25), 5 delete (UIDs 26..30), 4 ingest (UIDs 31..34)
            # Recorded with monotonic timestamps so sort order is strictly 1..34.
            ledger = {"version": 1, "accounts": {}}
            messages = {}
            for uid in range(1, 35):
                op = "delete" if 26 <= uid <= 30 else "ingest"
                with patch.object(
                    worker,
                    "utc_now",
                    return_value=f"2026-01-01T00:00:{uid:02d}+00:00",
                ):
                    worker.record_dead_letter(
                        ledger,
                        account_name="acct",
                        folder_name="INBOX",
                        uidvalidity="55",
                        uid=uid,
                        operation=op,
                        error="HTTP 422: prior failure",
                    )
                messages[uid] = make_email_bytes(uid)
            worker.save_dead_letters(ledger, str(dl_path))

            fetch_calls = []
            select_calls = []

            class RecordingIMAPClient(MultiFolderFakeIMAPClient):
                def select_folder(self, name, readonly=True):
                    select_calls.append((name, readonly))
                    return super().select_folder(name, readonly=readonly)

                def fetch(self, uids, items):
                    fetch_calls.append((list(uids), list(items)))
                    return super().fetch(uids, items)

            fake_client = RecordingIMAPClient(
                [("INBOX", [b"\\Inbox"])],
                {"INBOX": messages},
                {"INBOX": 55},
            )

            http_ops = []

            class FakeSession:
                def post(self, url, json=None, timeout=None, headers=None):
                    if url.endswith("/delete-email"):
                        http_ops.append(("delete", int(json["uid"])))
                        return FakeResponse(200, {"deleted": 1})
                    http_ops.append(("ingest", int(json["metadata"]["uid"])))
                    return FakeResponse(200, {"memory": {"id": int(json["metadata"]["uid"])}})

            with patch.object(worker, "ACCOUNTS_PATH", str(accounts_path)), \
                 patch.object(worker, "DEAD_LETTER_PATH", str(dl_path)), \
                 patch.object(worker, "IMAPClient", return_value=fake_client), \
                 patch.object(worker, "session", FakeSession()):
                stats = worker.replay_dead_letters(dead_letter_path=str(dl_path))

            self.assertEqual(stats["attempted"], 34)
            self.assertEqual(stats["replayed"], 34)
            self.assertEqual(stats["removed"], 34)
            self.assertEqual(stats["remaining"], 0)

            # Expect 4 chunks: [1..20] ingest, [21..25] ingest, [26..30] delete, [31..34] ingest.
            # Each ingest chunk fetches HEADER_FETCH_ITEMS (for BODYSTRUCTURE) then falls back
            # to BODY_FETCH_ITEMS when BODYSTRUCTURE is omitted by MultiFolderFakeIMAPClient.
            self.assertEqual(len(fetch_calls), 7)
            self.assertEqual(fetch_calls[0], (list(range(1, 21)), worker.HEADER_FETCH_ITEMS))
            self.assertEqual(fetch_calls[1], (list(range(1, 21)), worker.BODY_FETCH_ITEMS))
            self.assertEqual(fetch_calls[2], (list(range(21, 26)), worker.HEADER_FETCH_ITEMS))
            self.assertEqual(fetch_calls[3], (list(range(21, 26)), worker.BODY_FETCH_ITEMS))
            self.assertEqual(fetch_calls[4], (list(range(26, 31)), worker.HEADER_FETCH_ITEMS))
            self.assertEqual(fetch_calls[5], (list(range(31, 35)), worker.HEADER_FETCH_ITEMS))
            self.assertEqual(fetch_calls[6], (list(range(31, 35)), worker.BODY_FETCH_ITEMS))
            self.assertTrue(any(len(uids) > 1 for uids, _ in fetch_calls))
            self.assertEqual(max(len(uids) for uids, _ in fetch_calls), worker.DEFAULT_BODY_FETCH_CHUNK_SIZE)

            # 1 initial select + 4 post-chunk selects = 5 (far less than N=34)
            self.assertEqual(len(select_calls), 5)
            self.assertLess(len(select_calls), 34)

            # Exact sequential HTTP ordering preserved across chunk boundaries
            expected_http = [
                ("delete" if 26 <= uid <= 30 else "ingest", uid)
                for uid in range(1, 35)
            ]
            self.assertEqual(http_ops, expected_http)

    def test_replay_mid_chunk_uidvalidity_change_prunes_without_http_or_remove_calls(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            accounts_path = Path(temp_dir) / "accounts.json"
            dl_path = Path(temp_dir) / "dead-letter.json"
            accounts_path.write_text(json.dumps([
                {"name": "acct", "host": "imap.example.test", "user": "u", "password": "p"},
            ]))

            ledger = {"version": 1, "accounts": {}}
            messages = {}
            for uid in (1, 2, 3, 4):
                worker.record_dead_letter(
                    ledger,
                    account_name="acct",
                    folder_name="INBOX",
                    uidvalidity="55",
                    uid=uid,
                    operation="ingest",
                    error="HTTP 422: prior failure",
                )
                messages[uid] = make_email_bytes(uid)
            worker.save_dead_letters(ledger, str(dl_path))

            class MidChunkResetIMAPClient(MultiFolderFakeIMAPClient):
                def __init__(self, *args, **kwargs):
                    super().__init__(*args, **kwargs)
                    self.select_calls = 0
                    self.fetch_calls = []

                def select_folder(self, name, readonly=True):
                    self.select_calls += 1
                    self.current_folder = name
                    return {b"UIDVALIDITY": 55 if self.select_calls == 1 else 56}

                def fetch(self, uids, items):
                    self.fetch_calls.append(list(uids))
                    return super().fetch(uids, items)

            fake_client = MidChunkResetIMAPClient(
                [("INBOX", [b"\\Inbox"])],
                {"INBOX": messages},
                {"INBOX": 55},
            )

            with patch.object(worker, "ACCOUNTS_PATH", str(accounts_path)), \
                 patch.object(worker, "DEAD_LETTER_PATH", str(dl_path)), \
                 patch.object(worker, "IMAPClient", return_value=fake_client), \
                 patch.object(worker, "push_to_memory") as mock_push, \
                 patch.object(worker, "delete_from_memory") as mock_delete, \
                 patch.object(worker, "remove_dead_letter", wraps=worker.remove_dead_letter) as spy_remove, \
                 patch.object(
                     worker,
                     "prune_dead_letters_for_uidvalidity",
                     wraps=worker.prune_dead_letters_for_uidvalidity,
                 ) as spy_prune:
                stats = worker.replay_dead_letters(dead_letter_path=str(dl_path))

            self.assertEqual(fake_client.fetch_calls, [[1, 2, 3, 4], [1, 2, 3, 4]])
            self.assertEqual(fake_client.select_calls, 2)
            self.assertEqual(stats["attempted"], 0)
            self.assertEqual(stats["replayed"], 0)
            self.assertEqual(stats["pruned"], 4)
            self.assertEqual(stats["remaining"], 0)
            mock_push.assert_not_called()
            mock_delete.assert_not_called()
            spy_remove.assert_not_called()
            spy_prune.assert_called_once()

    def test_replay_batched_fetch_failure_falls_back_to_single_uid_and_isolates_folder(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            accounts_path = Path(temp_dir) / "accounts.json"
            dl_path = Path(temp_dir) / "dead-letter.json"
            accounts_path.write_text(json.dumps([
                {"name": "acct", "host": "imap.example.test", "user": "u", "password": "p"},
            ]))

            ledger = {"version": 1, "accounts": {}}
            for uid in (1, 2, 3):
                worker.record_dead_letter(
                    ledger,
                    account_name="acct",
                    folder_name="NoBatch",
                    uidvalidity="10",
                    uid=uid,
                    operation="ingest",
                    error="HTTP 422: prior failure",
                )
            for uid in (10, 11):
                worker.record_dead_letter(
                    ledger,
                    account_name="acct",
                    folder_name="Broken",
                    uidvalidity="20",
                    uid=uid,
                    operation="ingest",
                    error="HTTP 422: prior failure",
                )
            for uid in (20, 21):
                worker.record_dead_letter(
                    ledger,
                    account_name="acct",
                    folder_name="Healthy",
                    uidvalidity="30",
                    uid=uid,
                    operation="ingest",
                    error="HTTP 422: prior failure",
                )
            worker.save_dead_letters(ledger, str(dl_path))

            fetch_calls = []

            class FallbackIMAPClient(MultiFolderFakeIMAPClient):
                def fetch(self, uids, items):
                    fetch_calls.append((self.current_folder, list(uids)))
                    if self.current_folder == "NoBatch" and len(uids) > 1:
                        raise OSError("server rejects multi-uid fetch")
                    if self.current_folder == "Broken":
                        raise OSError("folder fetch completely broken")
                    return super().fetch(uids, items)

            fake_client = FallbackIMAPClient(
                [("NoBatch", []), ("Broken", []), ("Healthy", [])],
                {
                    "NoBatch": {1: make_email_bytes(1), 2: make_email_bytes(2), 3: make_email_bytes(3)},
                    "Broken": {10: make_email_bytes(10), 11: make_email_bytes(11)},
                    "Healthy": {20: make_email_bytes(20), 21: make_email_bytes(21)},
                },
                {"NoBatch": 10, "Broken": 20, "Healthy": 30},
            )

            class FakeSession:
                def post(self, url, json=None, timeout=None, headers=None):
                    return FakeResponse(200, {"memory": {"id": int(json["metadata"]["uid"])}})

            with patch.object(worker, "ACCOUNTS_PATH", str(accounts_path)), \
                 patch.object(worker, "DEAD_LETTER_PATH", str(dl_path)), \
                 patch.object(worker, "IMAPClient", return_value=fake_client), \
                 patch.object(worker, "session", FakeSession()):
                stats = worker.replay_dead_letters(dead_letter_path=str(dl_path))

            self.assertEqual(
                fetch_calls,
                [
                    ("NoBatch", [1, 2, 3]),
                    ("NoBatch", [1]),
                    ("NoBatch", [1]),
                    ("NoBatch", [2]),
                    ("NoBatch", [2]),
                    ("NoBatch", [3]),
                    ("NoBatch", [3]),
                    ("Broken", [10, 11]),
                    ("Broken", [10]),
                    ("Healthy", [20, 21]),
                    ("Healthy", [20, 21]),
                ],
            )
            self.assertEqual(stats["attempted"], 6)
            self.assertEqual(stats["replayed"], 5)
            self.assertEqual(stats["removed"], 5)
            self.assertEqual(stats["transient_failures"], 1)
            self.assertEqual(stats["remaining"], 2)

            persisted = json.loads(dl_path.read_text(encoding="utf-8"))
            self.assertNotIn("NoBatch", persisted["accounts"]["acct"])
            self.assertNotIn("Healthy", persisted["accounts"]["acct"])
            broken_epoch = persisted["accounts"]["acct"]["Broken"]["20"]
            self.assertTrue(broken_epoch["10"].get("last_replayed_at"))
            self.assertNotIn("last_replayed_at", broken_epoch["11"])

    def test_replay_transient_failure_mid_chunk_stops_immediately(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            accounts_path = Path(temp_dir) / "accounts.json"
            dl_path = Path(temp_dir) / "dead-letter.json"
            accounts_path.write_text(json.dumps([
                {"name": "acct", "host": "imap.example.test", "user": "u", "password": "p"},
            ]))

            ledger = {"version": 1, "accounts": {}}
            messages = {}
            for uid in (1, 2, 3, 4):
                worker.record_dead_letter(
                    ledger,
                    account_name="acct",
                    folder_name="INBOX",
                    uidvalidity="55",
                    uid=uid,
                    operation="ingest",
                    error="HTTP 422: prior failure",
                )
                messages[uid] = make_email_bytes(uid)
            worker.save_dead_letters(ledger, str(dl_path))

            fake_client = MultiFolderFakeIMAPClient(
                [("INBOX", [b"\\Inbox"])],
                {"INBOX": messages},
                {"INBOX": 55},
            )

            pushed_uids = []

            def fake_push(payload):
                uid = int(payload["uid"])
                pushed_uids.append(uid)
                if uid == 2:
                    return worker.PushResult(worker.TRANSIENT_FAILURE, "HTTP 503: unavailable")
                return worker.PushResult(worker.PUSH_OK)

            with patch.object(worker, "ACCOUNTS_PATH", str(accounts_path)), \
                 patch.object(worker, "DEAD_LETTER_PATH", str(dl_path)), \
                 patch.object(worker, "IMAPClient", return_value=fake_client), \
                 patch.object(worker, "push_to_memory", side_effect=fake_push), \
                 patch.object(worker, "delete_from_memory") as mock_delete:
                stats = worker.replay_dead_letters(dead_letter_path=str(dl_path))

            # Stopped immediately on entry 2 without calling push_to_memory for 3 or 4.
            self.assertEqual(pushed_uids, [1, 2])
            mock_delete.assert_not_called()
            self.assertEqual(stats["attempted"], 2)
            self.assertEqual(stats["replayed"], 1)
            self.assertEqual(stats["removed"], 1)
            self.assertEqual(stats["transient_failures"], 1)
            self.assertEqual(stats["remaining"], 3)

            persisted = json.loads(dl_path.read_text(encoding="utf-8"))
            epoch = persisted["accounts"]["acct"]["INBOX"]["55"]
            self.assertNotIn("1", epoch)
            self.assertTrue(epoch["2"].get("last_replayed_at"))
            self.assertNotIn("last_replayed_at", epoch["3"])
            self.assertNotIn("last_replayed_at", epoch["4"])

    def test_prune_and_stale_epoch_checks_ignore_invalid_uidvalidity(self):
        ledger = {"version": 1, "accounts": {}}
        for uid in (1, 2):
            worker.record_dead_letter(
                ledger,
                account_name="acct",
                folder_name="INBOX",
                uidvalidity="55",
                uid=uid,
                operation="ingest",
                error="HTTP 422: prior failure",
            )

        for invalid in ("", "   ", None, 0, "0", -1, "-5", "abc"):
            with self.subTest(invalid_uidvalidity=invalid):
                self.assertEqual(
                    worker.prune_dead_letters_for_uidvalidity(ledger, "acct", "INBOX", invalid),
                    0,
                )
                self.assertFalse(
                    worker._has_stale_dead_letter_epochs(ledger, "acct", {"INBOX": invalid})
                )
                self.assertEqual(worker.count_dead_letters(ledger, "acct"), 2)

        self.assertTrue(worker._has_stale_dead_letter_epochs(ledger, "acct", {"INBOX": "56"}))
        self.assertEqual(
            worker.prune_dead_letters_for_uidvalidity(ledger, "acct", "INBOX", "56"),
            2,
        )
        self.assertEqual(worker.count_dead_letters(ledger, "acct"), 0)

    def test_extract_uidvalidity_accepts_int_bytes_and_str(self):
        for raw in (55, b"55", "55"):
            for key in (b"UIDVALIDITY", "UIDVALIDITY"):
                with self.subTest(raw=raw, key=key):
                    self.assertEqual(worker._extract_uidvalidity({key: raw}), "55")

    def test_replay_invalid_post_fetch_uidvalidity_aborts_without_pruning(self):
        for label, bad_after in (
            ("empty_dict", {}),
            ("zero", {b"UIDVALIDITY": 0}),
            ("empty_str", {b"UIDVALIDITY": ""}),
            ("negative", {b"UIDVALIDITY": -7}),
            ("non_dict", None),
        ):
            with self.subTest(case=label), tempfile.TemporaryDirectory() as temp_dir:
                accounts_path = Path(temp_dir) / "accounts.json"
                dl_path = Path(temp_dir) / "dead-letter.json"
                accounts_path.write_text(json.dumps([
                    {"name": "acct", "host": "imap.example.test", "user": "u", "password": "p"},
                ]))

                ledger = {"version": 1, "accounts": {}}
                messages = {}
                for uid in (1, 2, 3):
                    worker.record_dead_letter(
                        ledger,
                        account_name="acct",
                        folder_name="INBOX",
                        uidvalidity="55",
                        uid=uid,
                        operation="ingest",
                        error="HTTP 422: prior failure",
                    )
                    messages[uid] = make_email_bytes(uid)
                worker.save_dead_letters(ledger, str(dl_path))

                class MissingAfterValidityIMAPClient(MultiFolderFakeIMAPClient):
                    def __init__(self, *args, **kwargs):
                        super().__init__(*args, **kwargs)
                        self.select_calls = 0

                    def select_folder(self, name, readonly=True):
                        self.select_calls += 1
                        self.current_folder = name
                        if self.select_calls == 1:
                            return {b"UIDVALIDITY": 55}
                        return bad_after

                fake_client = MissingAfterValidityIMAPClient(
                    [("INBOX", [b"\\Inbox"])],
                    {"INBOX": messages},
                    {"INBOX": 55},
                )

                with patch.object(worker, "ACCOUNTS_PATH", str(accounts_path)), \
                     patch.object(worker, "DEAD_LETTER_PATH", str(dl_path)), \
                     patch.object(worker, "IMAPClient", return_value=fake_client), \
                     patch.object(worker, "push_to_memory") as mock_push, \
                     patch.object(
                         worker,
                         "prune_dead_letters_for_uidvalidity",
                         wraps=worker.prune_dead_letters_for_uidvalidity,
                     ) as spy_prune:
                    stats = worker.replay_dead_letters(dead_letter_path=str(dl_path))

                mock_push.assert_not_called()
                spy_prune.assert_not_called()
                self.assertEqual(stats["attempted"], 1)
                self.assertEqual(stats["replayed"], 0)
                self.assertEqual(stats["pruned"], 0)
                self.assertEqual(stats["transient_failures"], 1)
                self.assertEqual(stats["remaining"], 3)

                persisted = json.loads(dl_path.read_text(encoding="utf-8"))
                epoch = persisted["accounts"]["acct"]["INBOX"]["55"]
                self.assertEqual(set(epoch.keys()), {"1", "2", "3"})
                self.assertTrue(epoch["1"].get("last_replayed_at"))

    def test_replay_invalid_initial_uidvalidity_skips_folder_without_pruning(self):
        for label, bad_selected in (
            ("zero", {b"UIDVALIDITY": 0}),
            ("empty_str", {b"UIDVALIDITY": ""}),
            ("non_dict", None),
        ):
            with self.subTest(case=label), tempfile.TemporaryDirectory() as temp_dir:
                accounts_path = Path(temp_dir) / "accounts.json"
                dl_path = Path(temp_dir) / "dead-letter.json"
                accounts_path.write_text(json.dumps([
                    {"name": "acct", "host": "imap.example.test", "user": "u", "password": "p"},
                ]))

                ledger = {"version": 1, "accounts": {}}
                for uid in (1, 2):
                    worker.record_dead_letter(
                        ledger,
                        account_name="acct",
                        folder_name="INBOX",
                        uidvalidity="55",
                        uid=uid,
                        operation="ingest",
                        error="HTTP 422: prior failure",
                    )
                worker.save_dead_letters(ledger, str(dl_path))

                class InvalidInitialSelectIMAPClient(MultiFolderFakeIMAPClient):
                    def __init__(self, *args, **kwargs):
                        super().__init__(*args, **kwargs)
                        self.fetch_calls = []

                    def select_folder(self, name, readonly=True):
                        self.current_folder = name
                        return bad_selected

                    def fetch(self, uids, items):
                        self.fetch_calls.append(list(uids))
                        return super().fetch(uids, items)

                fake_client = InvalidInitialSelectIMAPClient(
                    [("INBOX", [b"\\Inbox"])],
                    {"INBOX": {1: make_email_bytes(1), 2: make_email_bytes(2)}},
                    {"INBOX": 55},
                )

                with patch.object(worker, "ACCOUNTS_PATH", str(accounts_path)), \
                     patch.object(worker, "DEAD_LETTER_PATH", str(dl_path)), \
                     patch.object(worker, "IMAPClient", return_value=fake_client), \
                     patch.object(worker, "push_to_memory") as mock_push:
                    stats = worker.replay_dead_letters(dead_letter_path=str(dl_path))

                self.assertEqual(fake_client.fetch_calls, [])
                mock_push.assert_not_called()
                self.assertEqual(stats["pruned"], 0)
                self.assertEqual(stats["remaining"], 2)

    def test_replay_partial_batch_fetch_recovers_omitted_uid_and_keeps_batching(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            accounts_path = Path(temp_dir) / "accounts.json"
            dl_path = Path(temp_dir) / "dead-letter.json"
            accounts_path.write_text(json.dumps([
                {"name": "acct", "host": "imap.example.test", "user": "u", "password": "p"},
            ]))

            ledger = {"version": 1, "accounts": {}}
            messages = {}
            for uid in range(1, 23):
                with patch.object(
                    worker,
                    "utc_now",
                    return_value=f"2026-01-01T00:00:{uid:02d}+00:00",
                ):
                    worker.record_dead_letter(
                        ledger,
                        account_name="acct",
                        folder_name="INBOX",
                        uidvalidity="55",
                        uid=uid,
                        operation="ingest",
                        error="HTTP 422: prior failure",
                    )
                if uid != 19:
                    messages[uid] = make_email_bytes(uid)
            worker.save_dead_letters(ledger, str(dl_path))

            fetch_calls = []

            class PartialBatchIMAPClient(MultiFolderFakeIMAPClient):
                def fetch(self, uids, items):
                    fetch_calls.append(list(uids))
                    result = super().fetch(uids, items)
                    if len(uids) > 1:
                        # Simulate server silently omitting live UID 2 from a batched response.
                        result.pop(2, None)
                    return result

            fake_client = PartialBatchIMAPClient(
                [("INBOX", [b"\\Inbox"])],
                {"INBOX": messages},
                {"INBOX": 55},
            )

            pushed_uids = []

            def fake_push(payload):
                pushed_uids.append(int(payload["uid"]))
                return worker.PushResult(worker.PUSH_OK)

            with patch.object(worker, "ACCOUNTS_PATH", str(accounts_path)), \
                 patch.object(worker, "DEAD_LETTER_PATH", str(dl_path)), \
                 patch.object(worker, "IMAPClient", return_value=fake_client), \
                 patch.object(worker, "push_to_memory", side_effect=fake_push):
                stats = worker.replay_dead_letters(dead_letter_path=str(dl_path))

            self.assertEqual(
                fetch_calls,
                [
                    list(range(1, 21)),
                    [uid for uid in range(1, 21) if uid not in (2, 19)],
                    [2],
                    [2],
                    [19],
                    [21, 22],
                    [21, 22],
                ],
            )
            self.assertEqual(sorted(pushed_uids), [uid for uid in range(1, 23) if uid != 19])
            self.assertEqual(stats["attempted"], 22)
            self.assertEqual(stats["replayed"], 21)
            self.assertEqual(stats["removed"], 21)
            self.assertEqual(stats["pruned"], 1)
            self.assertEqual(stats["remaining"], 0)

    def test_replay_partial_batch_fallback_edge_cases(self):
        cases = (
            ("fallback_exception", "raise", {b"UIDVALIDITY": 55}, 0, 1, 1),
            ("fallback_non_dict", "non_dict", {b"UIDVALIDITY": 55}, 0, 1, 1),
            ("fallback_missing_uidvalidity", "ok", {}, 0, 1, 1),
            ("fallback_zero_uidvalidity", "ok", {b"UIDVALIDITY": 0}, 0, 1, 1),
            ("fallback_non_dict_select", "ok", None, 0, 1, 1),
            ("fallback_changed_uidvalidity", "ok", {b"UIDVALIDITY": 56}, 1, 0, 0),
        )
        for label, fetch_mode, fallback_select_resp, expected_pruned, expected_transient, expected_remaining in cases:
            with self.subTest(case=label), tempfile.TemporaryDirectory() as temp_dir:
                accounts_path = Path(temp_dir) / "accounts.json"
                dl_path = Path(temp_dir) / "dead-letter.json"
                accounts_path.write_text(json.dumps([
                    {"name": "acct", "host": "imap.example.test", "user": "u", "password": "p"},
                ]))

                ledger = {"version": 1, "accounts": {}}
                messages = {}
                for uid in (1, 2, 3):
                    with patch.object(
                        worker,
                        "utc_now",
                        return_value=f"2026-01-01T00:00:{uid:02d}+00:00",
                    ):
                        worker.record_dead_letter(
                            ledger,
                            account_name="acct",
                            folder_name="INBOX",
                            uidvalidity="55",
                            uid=uid,
                            operation="ingest",
                            error="HTTP 422: prior failure",
                        )
                    messages[uid] = make_email_bytes(uid)
                worker.save_dead_letters(ledger, str(dl_path))

                class FallbackEdgeCaseIMAPClient(MultiFolderFakeIMAPClient):
                    def __init__(self, *args, **kwargs):
                        super().__init__(*args, **kwargs)
                        self.select_calls = 0

                    def select_folder(self, name, readonly=True):
                        self.select_calls += 1
                        self.current_folder = name
                        if self.select_calls <= 2:
                            return {b"UIDVALIDITY": 55}
                        return fallback_select_resp

                    def fetch(self, uids, items):
                        if len(uids) > 1:
                            res = super().fetch(uids, items)
                            res.pop(2, None)
                            return res
                        if fetch_mode == "raise":
                            raise OSError("single-uid fallback failed")
                        if fetch_mode == "non_dict":
                            return None
                        return super().fetch(uids, items)

                fake_client = FallbackEdgeCaseIMAPClient(
                    [("INBOX", [b"\\Inbox"])],
                    {"INBOX": messages},
                    {"INBOX": 55},
                )

                pushed_uids = []

                def fake_push(payload):
                    pushed_uids.append(int(payload["uid"]))
                    return worker.PushResult(worker.PUSH_OK)

                with patch.object(worker, "ACCOUNTS_PATH", str(accounts_path)), \
                     patch.object(worker, "DEAD_LETTER_PATH", str(dl_path)), \
                     patch.object(worker, "IMAPClient", return_value=fake_client), \
                     patch.object(worker, "push_to_memory", side_effect=fake_push):
                    stats = worker.replay_dead_letters(dead_letter_path=str(dl_path))

                self.assertEqual(pushed_uids, [1, 3])
                self.assertEqual(stats["replayed"], 2)
                self.assertEqual(stats["removed"], 2)
                self.assertEqual(stats["pruned"], expected_pruned)
                self.assertEqual(stats["transient_failures"], expected_transient)
                self.assertEqual(stats["remaining"], expected_remaining)

    def test_replay_non_dict_fetch_responses_fall_back_or_abort_without_pruning(self):
        # 1. Non-dict batched body fetch falls back to working single-UID fetches.
        with tempfile.TemporaryDirectory() as temp_dir:
            accounts_path = Path(temp_dir) / "accounts.json"
            dl_path = Path(temp_dir) / "dead-letter.json"
            accounts_path.write_text(json.dumps([
                {"name": "acct", "host": "imap.example.test", "user": "u", "password": "p"},
            ]))

            ledger = {"version": 1, "accounts": {}}
            messages = {}
            for uid in (1, 2):
                worker.record_dead_letter(
                    ledger,
                    account_name="acct",
                    folder_name="INBOX",
                    uidvalidity="55",
                    uid=uid,
                    operation="ingest",
                    error="HTTP 422: prior failure",
                )
                messages[uid] = make_email_bytes(uid)
            worker.save_dead_letters(ledger, str(dl_path))

            fetch_calls = []

            class NonDictBatchBodyIMAPClient(MultiFolderFakeIMAPClient):
                def fetch(self, uids, items):
                    fetch_calls.append(list(uids))
                    if len(uids) > 1:
                        return None
                    return super().fetch(uids, items)

            fake_client = NonDictBatchBodyIMAPClient(
                [("INBOX", [b"\\Inbox"])],
                {"INBOX": messages},
                {"INBOX": 55},
            )

            with patch.object(worker, "ACCOUNTS_PATH", str(accounts_path)), \
                 patch.object(worker, "DEAD_LETTER_PATH", str(dl_path)), \
                 patch.object(worker, "IMAPClient", return_value=fake_client), \
                 patch.object(worker, "push_to_memory", return_value=worker.PushResult(worker.PUSH_OK)):
                stats = worker.replay_dead_letters(dead_letter_path=str(dl_path))

            self.assertEqual(fetch_calls, [[1, 2], [1], [1], [2], [2]])
            self.assertEqual(stats["replayed"], 2)
            self.assertEqual(stats["pruned"], 0)
            self.assertEqual(stats["remaining"], 0)

        # 2. Persistent non-dict body fetch aborts folder as transient failure without pruning.
        with tempfile.TemporaryDirectory() as temp_dir:
            accounts_path = Path(temp_dir) / "accounts.json"
            dl_path = Path(temp_dir) / "dead-letter.json"
            accounts_path.write_text(json.dumps([
                {"name": "acct", "host": "imap.example.test", "user": "u", "password": "p"},
            ]))

            ledger = {"version": 1, "accounts": {}}
            for uid in (1, 2):
                worker.record_dead_letter(
                    ledger,
                    account_name="acct",
                    folder_name="INBOX",
                    uidvalidity="55",
                    uid=uid,
                    operation="ingest",
                    error="HTTP 422: prior failure",
                )
            worker.save_dead_letters(ledger, str(dl_path))

            fetch_calls = []

            class AlwaysNonDictBodyIMAPClient(MultiFolderFakeIMAPClient):
                def fetch(self, uids, items):
                    fetch_calls.append(list(uids))
                    return []

            fake_client = AlwaysNonDictBodyIMAPClient(
                [("INBOX", [b"\\Inbox"])],
                {"INBOX": {}},
                {"INBOX": 55},
            )

            with patch.object(worker, "ACCOUNTS_PATH", str(accounts_path)), \
                 patch.object(worker, "DEAD_LETTER_PATH", str(dl_path)), \
                 patch.object(worker, "IMAPClient", return_value=fake_client), \
                 patch.object(worker, "push_to_memory") as mock_push:
                stats = worker.replay_dead_letters(dead_letter_path=str(dl_path))

            self.assertEqual(fetch_calls, [[1, 2], [1]])
            mock_push.assert_not_called()
            self.assertEqual(stats["replayed"], 0)
            self.assertEqual(stats["pruned"], 0)
            self.assertEqual(stats["transient_failures"], 1)
            self.assertEqual(stats["remaining"], 2)

        # 3. Persistent non-dict header fetch for delete entries aborts folder without calling delete.
        with tempfile.TemporaryDirectory() as temp_dir:
            accounts_path = Path(temp_dir) / "accounts.json"
            dl_path = Path(temp_dir) / "dead-letter.json"
            accounts_path.write_text(json.dumps([
                {"name": "acct", "host": "imap.example.test", "user": "u", "password": "p"},
            ]))

            ledger = {"version": 1, "accounts": {}}
            for uid in (1, 2):
                worker.record_dead_letter(
                    ledger,
                    account_name="acct",
                    folder_name="Trash",
                    uidvalidity="55",
                    uid=uid,
                    operation="delete",
                    error="HTTP 503: prior failure",
                )
            worker.save_dead_letters(ledger, str(dl_path))

            fake_client = MultiFolderFakeIMAPClient(
                [("Trash", [b"\\Trash"])],
                {"Trash": {}},
                {"Trash": 55},
            )

            header_calls = []

            def bad_fetch_headers(client, uids):
                header_calls.append(list(uids))
                return None

            with patch.object(worker, "ACCOUNTS_PATH", str(accounts_path)), \
                 patch.object(worker, "DEAD_LETTER_PATH", str(dl_path)), \
                 patch.object(worker, "IMAPClient", return_value=fake_client), \
                 patch.object(worker, "fetch_message_headers", side_effect=bad_fetch_headers), \
                 patch.object(worker, "delete_from_memory") as mock_delete:
                stats = worker.replay_dead_letters(dead_letter_path=str(dl_path))

            self.assertEqual(header_calls, [[1, 2], [1]])
            mock_delete.assert_not_called()
            self.assertEqual(stats["replayed"], 0)
            self.assertEqual(stats["pruned"], 0)
            self.assertEqual(stats["transient_failures"], 1)
            self.assertEqual(stats["remaining"], 2)


if __name__ == "__main__":
    unittest.main()
