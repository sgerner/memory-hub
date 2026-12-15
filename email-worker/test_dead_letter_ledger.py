import io
import json
import socket
import tempfile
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

                self.assertEqual(ingested_uids, [("INBOX", 1), ("INBOX", 3), ("Archive", 10), ("Archive", 11)])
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

            self.assertEqual(deleted_uids, [19, 21])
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


if __name__ == "__main__":
    unittest.main()
