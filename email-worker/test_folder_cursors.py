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
        temp_dir = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(worker, "DEAD_LETTER_PATH", str(Path(temp_dir) / "dead-letter.json")))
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

        self.assertCountEqual(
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

    def test_corrupt_state_quarantines_paginates_memories_and_rebuilds_newest_uidvalidity(self):
        class _FakeResponse:
            def __init__(self, status_code, payload):
                self.status_code = status_code
                self._payload = payload

            def json(self):
                return self._payload

        # Build 255 active memories in DESC order so limit=250 spans two pages via before_id.
        backend_rows = []
        for mem_id in range(255, 0, -1):
            if mem_id == 255:
                metadata = {"account": "test", "folder": "INBOX", "uid": "10", "uidvalidity": "2"}
            elif mem_id == 200:
                metadata = {"account": "test", "folder": "INBOX", "uid": "15", "uidvalidity": "2"}
            elif mem_id == 100:
                # Older UIDVALIDITY epoch with higher UID must be ignored.
                metadata = {"account": "test", "folder": "INBOX", "uid": "999", "uidvalidity": "1"}
            elif mem_id == 3:
                metadata = {"account": "other", "folder": "Archive", "uid": "42", "uidvalidity": "7"}
            else:
                metadata = {"account": "other", "folder": "INBOX", "uid": str(mem_id), "uidvalidity": "5"}
            backend_rows.append({"id": mem_id, "document": "x", "metadata": metadata})

        get_calls = []

        def fake_get(url, params=None, headers=None, timeout=35):
            self.assertTrue(url.endswith("/memories/emails"))
            get_calls.append(dict(params or {}))
            limit = int(params["limit"])
            self.assertEqual(params.get("document_max_chars"), 1)
            self.assertEqual(params.get("include_inactive"), "false")
            before_id = params.get("before_id")
            rows = [r for r in backend_rows if before_id is None or r["id"] < int(before_id)]
            return _FakeResponse(200, {"success": True, "memories": rows[:limit]})

        fake_client = FakeIMAPClient(
            [("INBOX", [b"\\Inbox"])],
            folder_uids={"INBOX": [15, 16]},
            headers_by_folder={"INBOX": {16: make_header("<msg-16@example.test>", "Msg 16")}},
        )
        fake_client.select_folder = lambda name, readonly=True: (
            setattr(fake_client, "current_folder", name) or {b"UIDVALIDITY": 2}
        )
        pushed = []
        statuses = []

        with tempfile.TemporaryDirectory() as temp_dir:
            state_path = Path(temp_dir) / "state.json"
            state_path.write_text("{corrupt json", encoding="utf-8")

            with patch.object(worker, "IMAPClient", return_value=fake_client), \
                 patch.object(worker, "STATE_PATH", str(state_path)), \
                 patch.object(worker, "save_status", side_effect=statuses.append), \
                 patch.object(worker.session, "get", side_effect=fake_get), \
                 patch.object(worker, "push_to_memory", side_effect=lambda data: pushed.append(data) or True):
                self.assertTrue(worker.process_account(
                    {"name": "test", "host": "imap.example.test", "user": "u", "password": "p"},
                    {"batch_size": 200, "attachment_text_limit": 50000},
                ))

            corrupt_backups = list(state_path.parent.glob("state.json.*.corrupt"))
            self.assertEqual(len(corrupt_backups), 1)
            self.assertEqual(corrupt_backups[0].read_text(encoding="utf-8"), "{corrupt json")
            self.assertFalse(Path(f"{state_path}.reconcile").exists())

            saved_state = json.loads(state_path.read_text(encoding="utf-8"))

        self.assertEqual(len(get_calls), 2)
        self.assertNotIn("before_id", get_calls[0])
        self.assertEqual(get_calls[1]["before_id"], 6)
        self.assertEqual([item["uid"] for item in pushed], [16])
        self.assertEqual(saved_state["test"]["INBOX"], {"uid": 16, "uidvalidity": "2"})
        self.assertEqual(saved_state["other"]["Archive"], {"uid": 42, "uidvalidity": "7"})
        self.assertEqual(saved_state["other"]["INBOX"], {"uid": 254, "uidvalidity": "5"})
        self.assertEqual(statuses[-1]["status"], "idle")

    def test_non_object_json_root_quarantines_and_rebuilds_without_crashing(self):
        class _FakeResponse:
            def __init__(self, status_code, payload):
                self.status_code = status_code
                self._payload = payload

            def json(self):
                return self._payload

        for raw_root in ("[]", '"not-an-object"', "123", "null"):
            with self.subTest(raw_root=raw_root):
                fake_client = FakeIMAPClient(
                    [("INBOX", [b"\\Inbox"])],
                    folder_uids={"INBOX": [20]},
                )
                statuses = []

                def fake_get(url, params=None, headers=None, timeout=35):
                    return _FakeResponse(
                        200,
                        {
                            "success": True,
                            "memories": [
                                {
                                    "id": 10,
                                    "document": "x",
                                    "metadata": {
                                        "account": "test",
                                        "folder": "INBOX",
                                        "uid": "20",
                                        "uidvalidity": "1",
                                    },
                                }
                            ],
                        },
                    )

                with tempfile.TemporaryDirectory() as temp_dir:
                    state_path = Path(temp_dir) / "state.json"
                    state_path.write_text(raw_root, encoding="utf-8")

                    with patch.object(worker, "IMAPClient", return_value=fake_client), \
                         patch.object(worker, "STATE_PATH", str(state_path)), \
                         patch.object(worker, "save_status", side_effect=statuses.append), \
                         patch.object(worker.session, "get", side_effect=fake_get):
                        self.assertTrue(worker.process_account(
                            {"name": "test", "host": "imap.example.test", "user": "u", "password": "p"},
                            {"batch_size": 200, "attachment_text_limit": 50000},
                        ))

                    corrupt_backups = list(state_path.parent.glob("state.json.*.corrupt"))
                    self.assertEqual(len(corrupt_backups), 1)
                    self.assertEqual(corrupt_backups[0].read_text(encoding="utf-8"), raw_root)
                    self.assertFalse(Path(f"{state_path}.reconcile").exists())
                    saved_state = json.loads(state_path.read_text(encoding="utf-8"))

                self.assertEqual(saved_state, {"test": {"INBOX": {"uid": 20, "uidvalidity": "1"}}})
                self.assertEqual(fake_client.full_fetches, [])
                self.assertEqual(statuses[-1]["status"], "idle")

    def test_failed_rebuild_defers_and_retries_via_reconcile_marker(self):
        class _FakeResponse:
            def __init__(self, status_code, payload):
                self.status_code = status_code
                self._payload = payload

            def json(self):
                return self._payload

        attempts = {"count": 0}

        def fake_get(url, params=None, headers=None, timeout=35):
            attempts["count"] += 1
            if attempts["count"] == 1:
                return _FakeResponse(503, {"detail": "backend unavailable"})
            return _FakeResponse(
                200,
                {
                    "success": True,
                    "memories": [
                        {
                            "id": 50,
                            "document": "x",
                            "metadata": {
                                "account": "test",
                                "folder": "INBOX",
                                "uid": "30",
                                "uidvalidity": "1",
                            },
                        }
                    ],
                },
            )

        fake_client = FakeIMAPClient(
            [("INBOX", [b"\\Inbox"])],
            folder_uids={"INBOX": [30]},
        )
        statuses = []

        with tempfile.TemporaryDirectory() as temp_dir:
            state_path = Path(temp_dir) / "state.json"
            state_path.write_text("{broken", encoding="utf-8")
            marker_path = Path(f"{state_path}.reconcile")

            with patch.object(worker, "IMAPClient", return_value=fake_client) as mock_imap, \
                 patch.object(worker, "STATE_PATH", str(state_path)), \
                 patch.object(worker, "save_status", side_effect=statuses.append), \
                 patch.object(worker.session, "get", side_effect=fake_get):
                # Cycle 1: corrupt state quarantined, backend fails -> defer without touching IMAP or writing {}
                self.assertTrue(worker.process_account(
                    {"name": "test", "host": "imap.example.test", "user": "u", "password": "p"},
                    {"batch_size": 200, "attachment_text_limit": 50000},
                ))
                self.assertFalse(mock_imap.called)
                self.assertFalse(state_path.exists())
                self.assertTrue(marker_path.exists())
                self.assertEqual(len(list(state_path.parent.glob("state.json.*.corrupt"))), 1)
                self.assertEqual(statuses[-1]["status"], "deferred")
                self.assertIn("503", statuses[-1]["last_error"])

                # Cycle 2: marker triggers rebuild from /memories/emails, clears marker, and runs IMAP
                self.assertTrue(worker.process_account(
                    {"name": "test", "host": "imap.example.test", "user": "u", "password": "p"},
                    {"batch_size": 200, "attachment_text_limit": 50000},
                ))
                self.assertTrue(mock_imap.called)
                self.assertTrue(state_path.exists())
                self.assertFalse(marker_path.exists())
                saved_state = json.loads(state_path.read_text(encoding="utf-8"))

        self.assertEqual(saved_state, {"test": {"INBOX": {"uid": 30, "uidvalidity": "1"}}})
        self.assertEqual(fake_client.full_fetches, [])
        self.assertEqual(statuses[-1]["status"], "idle")

    def test_transient_oserror_on_state_read_defers_without_touching_state_file(self):
        statuses = []
        original_state = json.dumps({"other": {"INBOX": {"uid": 99, "uidvalidity": "1"}}})

        with tempfile.TemporaryDirectory() as temp_dir:
            state_path = Path(temp_dir) / "state.json"
            state_path.write_text(original_state, encoding="utf-8")
            real_open = open

            def flaky_open(file, *args, **kwargs):
                if os.path.abspath(str(file)) == os.path.abspath(str(state_path)):
                    raise PermissionError("temporary EACCES reading state.json")
                return real_open(file, *args, **kwargs)

            with patch.object(worker, "IMAPClient") as mock_imap, \
                 patch.object(worker, "STATE_PATH", str(state_path)), \
                 patch.object(worker, "save_status", side_effect=statuses.append), \
                 patch("builtins.open", side_effect=flaky_open):
                self.assertTrue(worker.process_account(
                    {"name": "test", "host": "imap.example.test", "user": "u", "password": "p"},
                    {"batch_size": 200, "attachment_text_limit": 50000},
                ))

            self.assertFalse(mock_imap.called)
            self.assertEqual(state_path.read_text(encoding="utf-8"), original_state)
            self.assertEqual(list(state_path.parent.glob("state.json.*.corrupt")), [])
            self.assertFalse(Path(f"{state_path}.reconcile").exists())

        self.assertEqual(statuses[-1]["status"], "deferred")
        self.assertIn("temporary EACCES", statuses[-1]["last_error"])

    def test_invalid_utf8_state_bytes_quarantines_rebuilds_and_defers_on_failure(self):
        class _FakeResponse:
            def __init__(self, status_code, payload):
                self.status_code = status_code
                self._payload = payload

            def json(self):
                return self._payload

        invalid_bytes = b"\xff\xfe\x00\x80not-utf8"
        attempts = {"count": 0}

        def fake_get(url, params=None, headers=None, timeout=35):
            attempts["count"] += 1
            if attempts["count"] == 1:
                return _FakeResponse(503, {"detail": "backend unavailable"})
            return _FakeResponse(
                200,
                {
                    "success": True,
                    "memories": [
                        {
                            "id": 77,
                            "document": "x",
                            "metadata": {
                                "account": "test",
                                "folder": "INBOX",
                                "uid": "44",
                                "uidvalidity": "1",
                            },
                        }
                    ],
                },
            )

        fake_client = FakeIMAPClient(
            [("INBOX", [b"\\Inbox"])],
            folder_uids={"INBOX": [44]},
        )
        statuses = []

        with tempfile.TemporaryDirectory() as temp_dir:
            state_path = Path(temp_dir) / "state.json"
            state_path.write_bytes(invalid_bytes)
            marker_path = Path(f"{state_path}.reconcile")

            with patch.object(worker, "IMAPClient", return_value=fake_client) as mock_imap, \
                 patch.object(worker, "STATE_PATH", str(state_path)), \
                 patch.object(worker, "save_status", side_effect=statuses.append), \
                 patch.object(worker.session, "get", side_effect=fake_get):
                # Cycle 1: invalid UTF-8 bytes are quarantined and rebuild failure defers cleanly
                self.assertTrue(worker.process_account(
                    {"name": "test", "host": "imap.example.test", "user": "u", "password": "p"},
                    {"batch_size": 200, "attachment_text_limit": 50000},
                ))
                self.assertFalse(mock_imap.called)
                self.assertFalse(state_path.exists())
                self.assertTrue(marker_path.exists())
                corrupt_backups = list(state_path.parent.glob("state.json.*.corrupt"))
                self.assertEqual(len(corrupt_backups), 1)
                self.assertEqual(corrupt_backups[0].read_bytes(), invalid_bytes)
                self.assertEqual(statuses[-1]["status"], "deferred")
                self.assertIn("503", statuses[-1]["last_error"])

                # Cycle 2: pending marker rebuilds from /memories/emails, clears marker, and runs IMAP
                self.assertTrue(worker.process_account(
                    {"name": "test", "host": "imap.example.test", "user": "u", "password": "p"},
                    {"batch_size": 200, "attachment_text_limit": 50000},
                ))
                self.assertTrue(mock_imap.called)
                self.assertTrue(state_path.exists())
                self.assertFalse(marker_path.exists())
                saved_state = json.loads(state_path.read_text(encoding="utf-8"))

        self.assertEqual(saved_state, {"test": {"INBOX": {"uid": 44, "uidvalidity": "1"}}})
        self.assertEqual(fake_client.full_fetches, [])
        self.assertEqual(statuses[-1]["status"], "idle")

    def test_transient_body_fetch_error_on_uid1_blocks_header_parse_error_on_uid2(self):
        fake_client = FakeIMAPClient(
            [("INBOX", [b"\\Inbox"])],
            folder_uids={"INBOX": [1, 2, 3]},
            headers_by_folder={
                "INBOX": {
                    1: make_header("<msg-1@example.test>", "Msg 1"),
                    2: make_header("<msg-2@example.test>", "Msg 2"),
                    3: make_header("<msg-3@example.test>", "Msg 3"),
                }
            },
            fetch_errors={"INBOX": {1: RuntimeError("transient body fetch error")}},
        )
        pushed = []
        statuses = []
        real_parse = worker.parse_message_headers

        def flaky_parse(uid, msg_data):
            if uid == 2:
                raise ValueError("synthetic header parse error")
            return real_parse(uid, msg_data)

        with tempfile.TemporaryDirectory() as temp_dir:
            state_path = Path(temp_dir) / "state.json"
            dl_path = Path(temp_dir) / "dead-letter.json"
            with patch.object(worker, "IMAPClient", return_value=fake_client), \
                 patch.object(worker, "STATE_PATH", str(state_path)), \
                 patch.object(worker, "DEAD_LETTER_PATH", str(dl_path)), \
                 patch.object(worker, "parse_message_headers", side_effect=flaky_parse), \
                 patch.object(worker, "save_status", side_effect=statuses.append), \
                 patch.object(worker, "push_to_memory", side_effect=lambda data: pushed.append(data) or True):
                self.assertTrue(worker.process_account(
                    {"name": "test", "host": "imap.example.test", "user": "u", "password": "p"},
                    {"batch_size": 200, "attachment_text_limit": 50000},
                ))
            state_exists = state_path.exists()
            dl_exists = dl_path.exists()

        self.assertEqual(pushed, [])
        self.assertFalse(state_exists)
        self.assertFalse(dl_exists)
        self.assertEqual(statuses[-1]["status"], "deferred")
        self.assertNotIn("last_success_at", statuses[-1])
        self.assertEqual(statuses[-1]["details"]["failed_messages"], [])
        self.assertEqual(statuses[-1]["details"]["dead_letter_count"], 0)
        self.assertIn("INBOX", statuses[-1]["last_error"])

    def test_transport_header_fetch_error_records_blocked_folder_and_defers(self):
        class HeaderFetchErrorClient(FakeIMAPClient):
            def fetch(self, uids, items):
                if items == worker.HEADER_FETCH_ITEMS and self.current_folder == "INBOX":
                    raise RuntimeError("IMAP server transport error")
                return super().fetch(uids, items)

        fake_client = HeaderFetchErrorClient(
            [("INBOX", [b"\\Inbox"]), ("Archive", [])],
            folder_uids={"INBOX": [1, 2], "Archive": [10]},
            headers_by_folder={
                "Archive": {10: make_header("<msg-10@example.test>", "Archive 10")},
            },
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
            saved_state = json.loads(state_path.read_text(encoding="utf-8"))

        self.assertEqual([(item["folder"], item["uid"]) for item in pushed], [("Archive", 10)])
        self.assertNotIn("INBOX", saved_state["test"])
        self.assertEqual(saved_state["test"]["Archive"], {"uid": 10, "uidvalidity": "1"})
        self.assertEqual(statuses[-1]["status"], "deferred")
        self.assertNotIn("last_success_at", statuses[-1])
        self.assertIn("INBOX", statuses[-1]["last_error"])

    def test_all_mail_prefilters_draft_and_redundant_normal_folders_before_select_and_search(self):
        selected_folders = []
        searched_folders = []

        class TrackingIMAPClient(FakeIMAPClient):
            def select_folder(self, name, readonly=True):
                selected_folders.append(name)
                return super().select_folder(name, readonly=readonly)

            def search(self, criteria):
                searched_folders.append(self.current_folder)
                return super().search(criteria)

        fake_client = TrackingIMAPClient(
            [
                ("[Gmail]/All Mail", [b"\\All"]),
                ("[Gmail]/Spam", [b"\\Junk"]),
                ("[Gmail]/Trash", [b"\\Trash"]),
                ("[Gmail]/Drafts", [b"\\Drafts"]),
                ("INBOX", [b"\\Inbox"]),
                ("[Gmail]/Sent Mail", [b"\\Sent"]),
                ("Work/Projects", []),
            ],
            folder_uids={
                "[Gmail]/All Mail": [],
                "[Gmail]/Spam": [],
                "[Gmail]/Trash": [],
                "[Gmail]/Drafts": [1],
                "INBOX": [1],
                "[Gmail]/Sent Mail": [1],
                "Work/Projects": [1],
            },
        )

        with tempfile.TemporaryDirectory() as temp_dir:
            state_path = Path(temp_dir) / "state.json"
            with patch.object(worker, "IMAPClient", return_value=fake_client), \
                 patch.object(worker, "STATE_PATH", str(state_path)), \
                 patch.object(worker, "save_status"):
                self.assertTrue(worker.process_account(
                    {"name": "test", "host": "imap.example.test", "user": "u", "password": "p"},
                    {"batch_size": 200, "attachment_text_limit": 50000},
                ))

        self.assertEqual(selected_folders, ["[Gmail]/All Mail", "[Gmail]/Spam", "[Gmail]/Trash"])
        self.assertEqual(searched_folders, ["[Gmail]/All Mail", "[Gmail]/Spam", "[Gmail]/Trash"])
        self.assertNotIn("[Gmail]/Drafts", selected_folders)
        self.assertNotIn("INBOX", selected_folders)
        self.assertNotIn("[Gmail]/Sent Mail", selected_folders)
        self.assertNotIn("Work/Projects", selected_folders)


if __name__ == "__main__":
    unittest.main()
