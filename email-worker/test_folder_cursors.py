import json
import math
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import ingest_emails as worker


def make_header(message_id, subject="Weekly update"):
    return (
        f"Message-ID: {message_id}\r\n"
        f"Subject: {subject}\r\n"
        "From: sender@example.test\r\n"
        "To: recipient@example.test\r\n"
        "Date: Thu, 01 Jan 2026 00:00:00 +0000\r\n\r\n"
    ).encode("utf-8")


MESSAGE_ID = "<message-1@example.test>"
HEADER = make_header(MESSAGE_ID)
FULL_MESSAGE = HEADER + b"Content-Type: text/plain\r\n\r\nHello\r\n"


class FakeIMAPClient:
    def __init__(
        self,
        folders,
        folder_uids=None,
        headers_by_folder=None,
        missing_headers=None,
        fetch_errors=None,
    ):
        self.folders = folders
        self.folder_uids = folder_uids or {}
        self.headers_by_folder = headers_by_folder or {}
        self.missing_headers = missing_headers or {}
        self.fetch_errors = fetch_errors or {}
        self.current_folder = None
        self.header_fetches = []
        self.full_fetches = []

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
        return {b"UIDVALIDITY": 1}

    def search(self, _criteria):
        return list(self.folder_uids.get(self.current_folder, [1]))

    def _header_for(self, folder, uid):
        folder_headers = self.headers_by_folder.get(folder, {})
        return folder_headers.get(uid, HEADER)

    def fetch(self, uids, items):
        if items == worker.HEADER_FETCH_ITEMS:
            self.header_fetches.append((self.current_folder, list(uids)))
            omitted = set(self.missing_headers.get(self.current_folder, ()))
            return {
                uid: {
                    b"RFC822.HEADER": self._header_for(self.current_folder, uid),
                    b"INTERNALDATE": "2026-01-01 00:00:00+00:00",
                }
                for uid in uids
                if uid not in omitted
            }

        self.full_fetches.append((self.current_folder, list(uids), list(items)))
        folder_errors = self.fetch_errors.get(self.current_folder, {})
        for uid in uids:
            if uid in folder_errors:
                raise folder_errors[uid]
        return {
            uid: {
                b"RFC822": self._header_for(self.current_folder, uid) + b"Content-Type: text/plain\r\n\r\nHello\r\n",
                b"INTERNALDATE": "2026-01-01 00:00:00+00:00",
            }
            for uid in uids
        }


class EmailWorkerTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(worker, "validate_imap_host", side_effect=lambda h, p: h))

    def test_uid_search_drops_wildcard_fallback_at_mailbox_end(self):
        self.assertEqual(worker.new_uids_after(100, [100]), [])
        self.assertEqual(worker.new_uids_after(100, [102, 101, 100]), [101, 102])

    def test_all_mail_detection_and_header_parsing(self):
        self.assertTrue(worker.is_all_mail_folder([b"\\All"], "Archive"))
        self.assertTrue(worker.is_all_mail_folder([], "[Gmail]/All Mail"))
        self.assertFalse(worker.is_all_mail_folder([b"\\Inbox"], "Inbox"))

        summary = worker.parse_message_headers(
            7,
            {b"RFC822.HEADER": HEADER, b"INTERNALDATE": "internal-date"},
        )
        self.assertEqual(summary["uid"], 7)
        self.assertEqual(summary["message_id"], "message-1@example.test")
        self.assertEqual(summary["subject"], "Weekly update")
        self.assertEqual(worker.message_dedupe_key(summary), MESSAGE_ID[1:-1])

    def test_overlapping_non_canonical_folders_fetch_one_full_message(self):
        fake_client = FakeIMAPClient([
            ("Inbox", [b"\\Inbox"]),
            ("Archive", []),
        ])
        pushed = []
        statuses = []

        with tempfile.TemporaryDirectory() as temp_dir:
            state_path = Path(temp_dir) / "state.json"
            with patch.object(worker, "IMAPClient", return_value=fake_client), \
                 patch.object(worker, "STATE_PATH", str(state_path)), \
                 patch.object(worker, "save_status", side_effect=statuses.append), \
                 patch.object(worker, "push_to_memory", side_effect=lambda data: pushed.append(data) or True):
                self.assertTrue(worker.process_account(
                    {"name": "test", "host": "imap.example.test", "user": "u", "password": "p"},
                    {"batch_size": 200, "attachment_text_limit": 50000},
                ))

        self.assertEqual(len(pushed), 1)
        self.assertEqual(len(fake_client.full_fetches), 1)
        self.assertEqual(len(fake_client.header_fetches), 2)
        self.assertEqual(statuses[-1]["details"]["deduplicated"], 1)

    def test_all_mail_skips_redundant_label_without_fetching_headers(self):
        fake_client = FakeIMAPClient([
            ("[Gmail]/All Mail", [b"\\All"]),
            ("INBOX", [b"\\Inbox"]),
        ])
        pushed = []

        with tempfile.TemporaryDirectory() as temp_dir:
            state_path = Path(temp_dir) / "state.json"
            with patch.object(worker, "IMAPClient", return_value=fake_client), \
                 patch.object(worker, "STATE_PATH", str(state_path)), \
                 patch.object(worker, "save_status"), \
                 patch.object(worker, "push_to_memory", side_effect=lambda data: pushed.append(data) or True):
                self.assertTrue(worker.process_account(
                    {"name": "test", "host": "imap.example.test", "user": "u", "password": "p"},
                    {"batch_size": 200, "attachment_text_limit": 50000},
                ))

        self.assertEqual(len(pushed), 1)
        self.assertEqual(len(fake_client.full_fetches), 1)
        self.assertEqual(fake_client.header_fetches, [("[Gmail]/All Mail", [1])])

    def test_mid_batch_fetch_error_halts_folder_cursor_and_defers(self):
        fake_client = FakeIMAPClient(
            [("INBOX", [b"\\Inbox"])],
            folder_uids={"INBOX": [10, 11, 12]},
            headers_by_folder={
                "INBOX": {
                    10: make_header("<msg-10@example.test>", "Msg 10"),
                    11: make_header("<msg-11@example.test>", "Msg 11"),
                    12: make_header("<msg-12@example.test>", "Msg 12"),
                }
            },
            fetch_errors={"INBOX": {11: RuntimeError("transient IMAP fetch error")}},
        )
        pushed = []
        statuses = []

        with tempfile.TemporaryDirectory() as temp_dir:
            state_path = Path(temp_dir) / "state.json"
            with patch.object(worker, "IMAPClient", return_value=fake_client), \
                 patch.object(worker, "STATE_PATH", str(state_path)), \
                 patch.object(worker, "save_status", side_effect=statuses.append), \
                 patch.object(worker, "push_to_memory", side_effect=lambda data: pushed.append(data) or True):
                self.assertTrue(worker.process_account(
                    {"name": "test", "host": "imap.example.test", "user": "u", "password": "p"},
                    {"batch_size": 200, "attachment_text_limit": 50000},
                ))
            saved_state = json.loads(state_path.read_text())

        self.assertEqual([item["uid"] for item in pushed], [10])
        self.assertEqual(
            [(folder, uids) for folder, uids, _items in fake_client.full_fetches],
            [("INBOX", [10, 11, 12]), ("INBOX", [10]), ("INBOX", [11])],
        )
        self.assertEqual(saved_state["test"]["INBOX"], {"uid": 10, "uidvalidity": "1"})
        self.assertEqual(statuses[-1]["status"], "deferred")
        self.assertNotIn("last_success_at", statuses[-1])
        self.assertIn("INBOX", statuses[-1]["last_error"])
        self.assertIn("UID 11", statuses[-1]["last_error"])

    def test_deduplicated_later_uid_does_not_advance_cursor_past_failed_uid(self):
        fake_client = FakeIMAPClient(
            [("INBOX", [b"\\Inbox"])],
            folder_uids={"INBOX": [10, 11, 12]},
            headers_by_folder={
                "INBOX": {
                    10: make_header("<msg-10@example.test>", "Msg 10"),
                    11: make_header("<msg-11@example.test>", "Msg 11"),
                    12: make_header("<msg-10@example.test>", "Duplicate of 10"),
                }
            },
            fetch_errors={"INBOX": {11: RuntimeError("fetch failure")}},
        )
        pushed = []
        statuses = []

        with tempfile.TemporaryDirectory() as temp_dir:
            state_path = Path(temp_dir) / "state.json"
            with patch.object(worker, "IMAPClient", return_value=fake_client), \
                 patch.object(worker, "STATE_PATH", str(state_path)), \
                 patch.object(worker, "save_status", side_effect=statuses.append), \
                 patch.object(worker, "push_to_memory", side_effect=lambda data: pushed.append(data) or True):
                self.assertTrue(worker.process_account(
                    {"name": "test", "host": "imap.example.test", "user": "u", "password": "p"},
                    {"batch_size": 200, "attachment_text_limit": 50000},
                ))
            saved_state = json.loads(state_path.read_text())

        self.assertEqual([item["uid"] for item in pushed], [10])
        self.assertEqual(saved_state["test"]["INBOX"], {"uid": 10, "uidvalidity": "1"})
        self.assertEqual(statuses[-1]["status"], "deferred")
        self.assertEqual(statuses[-1]["details"]["deduplicated"], 0)
        self.assertNotIn("last_success_at", statuses[-1])

    def test_missing_header_map_entry_halts_folder_collection_and_defers(self):
        fake_client = FakeIMAPClient(
            [("INBOX", [b"\\Inbox"])],
            folder_uids={"INBOX": [10, 11, 12]},
            headers_by_folder={
                "INBOX": {
                    10: make_header("<msg-10@example.test>", "Msg 10"),
                    12: make_header("<msg-12@example.test>", "Msg 12"),
                }
            },
            missing_headers={"INBOX": [11]},
        )
        pushed = []
        statuses = []

        with tempfile.TemporaryDirectory() as temp_dir:
            state_path = Path(temp_dir) / "state.json"
            with patch.object(worker, "IMAPClient", return_value=fake_client), \
                 patch.object(worker, "STATE_PATH", str(state_path)), \
                 patch.object(worker, "save_status", side_effect=statuses.append), \
                 patch.object(worker, "push_to_memory", side_effect=lambda data: pushed.append(data) or True):
                self.assertTrue(worker.process_account(
                    {"name": "test", "host": "imap.example.test", "user": "u", "password": "p"},
                    {"batch_size": 200, "attachment_text_limit": 50000},
                ))
            saved_state = json.loads(state_path.read_text())

        self.assertEqual([item["uid"] for item in pushed], [10])
        self.assertEqual(
            [(folder, uids) for folder, uids, _items in fake_client.full_fetches],
            [("INBOX", [10])],
        )
        self.assertEqual(saved_state["test"]["INBOX"], {"uid": 10, "uidvalidity": "1"})
        self.assertEqual(statuses[-1]["status"], "deferred")
        self.assertNotIn("last_success_at", statuses[-1])
        self.assertIn("INBOX", statuses[-1]["last_error"])
        self.assertIn("UID 11", statuses[-1]["last_error"])

    def test_missing_first_header_leaves_cursor_unwritten_and_defers(self):
        fake_client = FakeIMAPClient(
            [("INBOX", [b"\\Inbox"])],
            folder_uids={"INBOX": [10, 11]},
            headers_by_folder={
                "INBOX": {
                    11: make_header("<msg-11@example.test>", "Msg 11"),
                }
            },
            missing_headers={"INBOX": [10]},
        )
        pushed = []
        statuses = []

        with tempfile.TemporaryDirectory() as temp_dir:
            state_path = Path(temp_dir) / "state.json"
            with patch.object(worker, "IMAPClient", return_value=fake_client), \
                 patch.object(worker, "STATE_PATH", str(state_path)), \
                 patch.object(worker, "save_status", side_effect=statuses.append), \
                 patch.object(worker, "push_to_memory", side_effect=lambda data: pushed.append(data) or True):
                self.assertTrue(worker.process_account(
                    {"name": "test", "host": "imap.example.test", "user": "u", "password": "p"},
                    {"batch_size": 200, "attachment_text_limit": 50000},
                ))
            state_exists = state_path.exists()

        self.assertEqual(pushed, [])
        self.assertEqual(fake_client.full_fetches, [])
        self.assertFalse(state_exists)
        self.assertEqual(statuses[-1]["status"], "deferred")
        self.assertNotIn("last_success_at", statuses[-1])

    def test_unaffected_sibling_folder_still_completes_when_another_folder_halts(self):
        fake_client = FakeIMAPClient(
            [
                ("INBOX", [b"\\Inbox"]),
                ("Archive", []),
            ],
            folder_uids={
                "INBOX": [10, 11, 12],
                "Archive": [20, 21],
            },
            headers_by_folder={
                "INBOX": {
                    10: make_header("<msg-10@example.test>", "Msg 10"),
                    11: make_header("<msg-11@example.test>", "Msg 11"),
                    12: make_header("<msg-12@example.test>", "Msg 12"),
                },
                "Archive": {
                    20: make_header("<msg-20@example.test>", "Msg 20"),
                    21: make_header("<msg-21@example.test>", "Msg 21"),
                },
            },
            fetch_errors={"INBOX": {11: RuntimeError("bad message")}},
        )
        pushed = []
        statuses = []

        with tempfile.TemporaryDirectory() as temp_dir:
            state_path = Path(temp_dir) / "state.json"
            with patch.object(worker, "IMAPClient", return_value=fake_client), \
                 patch.object(worker, "STATE_PATH", str(state_path)), \
                 patch.object(worker, "save_status", side_effect=statuses.append), \
                 patch.object(worker, "push_to_memory", side_effect=lambda data: pushed.append(data) or True):
                self.assertTrue(worker.process_account(
                    {"name": "test", "host": "imap.example.test", "user": "u", "password": "p"},
                    {"batch_size": 200, "attachment_text_limit": 50000},
                ))
            saved_state = json.loads(state_path.read_text())

        self.assertEqual(
            [(item["folder"], item["uid"]) for item in pushed],
            [("INBOX", 10), ("Archive", 20), ("Archive", 21)],
        )
        self.assertEqual(saved_state["test"]["INBOX"], {"uid": 10, "uidvalidity": "1"})
        self.assertEqual(saved_state["test"]["Archive"], {"uid": 21, "uidvalidity": "1"})
        self.assertEqual(statuses[-1]["status"], "deferred")
        self.assertNotIn("last_success_at", statuses[-1])
        self.assertIn("INBOX", statuses[-1]["last_error"])
        self.assertNotIn("Archive", statuses[-1]["last_error"])

    def test_batched_state_flushes_bound_os_replace_count(self):
        n_emails = 120
        uids = list(range(1, n_emails + 1))
        headers = {
            uid: make_header(f"<msg-{uid:03d}@example.test>", f"Msg {uid}")
            for uid in uids
        }
        fake_client = FakeIMAPClient(
            [("INBOX", [b"\\Inbox"])],
            folder_uids={"INBOX": uids},
            headers_by_folder={"INBOX": headers},
        )
        pushed = []

        with tempfile.TemporaryDirectory() as temp_dir:
            state_path = Path(temp_dir) / "state.json"
            real_replace = os.replace
            state_replaces = {"count": 0}

            def spy_replace(src, dst):
                if os.path.abspath(dst) == os.path.abspath(str(state_path)):
                    state_replaces["count"] += 1
                return real_replace(src, dst)

            with patch.object(worker, "IMAPClient", return_value=fake_client), \
                 patch.object(worker, "STATE_PATH", str(state_path)), \
                 patch.object(worker, "STATE_FLUSH_INTERVAL", 50), \
                 patch.object(worker, "STATE_FLUSH_MAX_SECONDS", 60.0), \
                 patch.object(worker, "save_status"), \
                 patch.object(worker, "push_to_memory", side_effect=lambda data: pushed.append(data) or True), \
                 patch.object(worker.os, "replace", side_effect=spy_replace):
                self.assertTrue(worker.process_account(
                    {"name": "test", "host": "imap.example.test", "user": "u", "password": "p"},
                    {"batch_size": 200, "attachment_text_limit": 50000},
                ))
            saved_state = json.loads(state_path.read_text())

        self.assertEqual(len(pushed), n_emails)
        self.assertLessEqual(state_replaces["count"], math.ceil(n_emails / 50) + 1)
        self.assertGreaterEqual(state_replaces["count"], math.ceil(n_emails / 50))
        self.assertEqual(saved_state["test"]["INBOX"], {"uid": n_emails, "uidvalidity": "1"})

    def test_idle_scan_performs_zero_state_os_replace_calls(self):
        fake_client = FakeIMAPClient(
            [("INBOX", [b"\\Inbox"])],
            folder_uids={"INBOX": [10]},
        )

        with tempfile.TemporaryDirectory() as temp_dir:
            state_path = Path(temp_dir) / "state.json"
            state_path.write_text(json.dumps({"test": {"INBOX": {"uid": 10, "uidvalidity": "1"}}}))
            real_replace = os.replace
            state_replaces = {"count": 0}

            def spy_replace(src, dst):
                if os.path.abspath(dst) == os.path.abspath(str(state_path)):
                    state_replaces["count"] += 1
                return real_replace(src, dst)

            with patch.object(worker, "IMAPClient", return_value=fake_client), \
                 patch.object(worker, "STATE_PATH", str(state_path)), \
                 patch.object(worker, "save_status"), \
                 patch.object(worker.os, "replace", side_effect=spy_replace):
                self.assertTrue(worker.process_account(
                    {"name": "test", "host": "imap.example.test", "user": "u", "password": "p"},
                    {"batch_size": 200, "attachment_text_limit": 50000},
                ))

        self.assertEqual(state_replaces["count"], 0)


if __name__ == "__main__":
    unittest.main()
