import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import ingest_emails as worker


MESSAGE_ID = "<message-1@example.test>"
HEADER = (
    b"Message-ID: <message-1@example.test>\r\n"
    b"Subject: Weekly update\r\n"
    b"From: sender@example.test\r\n"
    b"To: recipient@example.test\r\n"
    b"Date: Thu, 01 Jan 2026 00:00:00 +0000\r\n\r\n"
)
FULL_MESSAGE = HEADER + b"Content-Type: text/plain\r\n\r\nHello\r\n"


def make_message(uid, message_id=None, subject=None):
    msg_id = message_id if message_id is not None else f"<message-{uid}@example.test>"
    subj = subject if subject is not None else f"Message {uid}"
    header = (
        f"Message-ID: {msg_id}\r\n"
        f"Subject: {subj}\r\n"
        "From: sender@example.test\r\n"
        "To: recipient@example.test\r\n"
        "Date: Thu, 01 Jan 2026 00:00:00 +0000\r\n\r\n"
    ).encode("utf-8")
    full = header + f"Content-Type: text/plain\r\n\r\nBody {uid}\r\n".encode("utf-8")
    return header, full


class FakeIMAPClient:
    def __init__(self, folders, messages_by_folder=None, fail_body_fetch=None):
        self.folders = folders
        self.messages_by_folder = messages_by_folder or {}
        self.fail_body_fetch = fail_body_fetch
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
        folder_messages = self.messages_by_folder.get(self.current_folder)
        if folder_messages is not None:
            return sorted(folder_messages.keys())
        return [1]

    def fetch(self, uids, items):
        folder_messages = self.messages_by_folder.get(self.current_folder)
        if items == worker.HEADER_FETCH_ITEMS:
            self.header_fetches.append((self.current_folder, list(uids)))
            return {
                uid: {
                    b"RFC822.HEADER": folder_messages[uid][0] if folder_messages else HEADER,
                    b"INTERNALDATE": "2026-01-01 00:00:00+00:00",
                }
                for uid in uids
            }

        self.full_fetches.append((self.current_folder, list(uids), list(items)))
        if self.fail_body_fetch is not None:
            error = self.fail_body_fetch(self.current_folder, list(uids))
            if error is not None:
                raise error
        return {
            uid: {
                b"RFC822": folder_messages[uid][1] if folder_messages else FULL_MESSAGE,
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

    def test_fetch_message_bodies_empty_uids_returns_empty_dict(self):
        fake_client = FakeIMAPClient([("INBOX", [b"\\Inbox"])])
        self.assertEqual(worker.fetch_message_bodies(fake_client, []), {})
        self.assertEqual(fake_client.full_fetches, [])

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

    def test_batched_body_fetches_chunk_45_unique_messages_in_order(self):
        messages = {uid: make_message(uid) for uid in range(1, 46)}
        fake_client = FakeIMAPClient(
            [("INBOX", [b"\\Inbox"])],
            messages_by_folder={"INBOX": messages},
        )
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
            saved_state = json.loads(state_path.read_text())

        self.assertEqual(len(fake_client.full_fetches), 3)
        self.assertEqual([len(uids) for _, uids, _ in fake_client.full_fetches], [20, 20, 5])
        self.assertTrue(all(items == worker.BODY_FETCH_ITEMS for _, _, items in fake_client.full_fetches))
        self.assertEqual(sorted(item["uid"] for item in pushed), list(range(1, 46)))
        self.assertEqual(saved_state["test"]["INBOX"], {"uid": 45, "uidvalidity": "1"})

    def test_intra_folder_duplicate_message_ids_are_skipped_during_chunk_prefetch(self):
        messages = {
            1: make_message(1, message_id="<dup-a@example.test>"),
            2: make_message(2, message_id="<dup-b@example.test>"),
            3: make_message(3, message_id="<dup-a@example.test>"),
            4: make_message(4, message_id="<unique@example.test>"),
            5: make_message(5, message_id="<dup-b@example.test>"),
        }
        fake_client = FakeIMAPClient(
            [("INBOX", [b"\\Inbox"])],
            messages_by_folder={"INBOX": messages},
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

        self.assertEqual(fake_client.full_fetches, [("INBOX", [1, 2, 4], worker.BODY_FETCH_ITEMS)])
        self.assertEqual(sorted(item["uid"] for item in pushed), [1, 2, 4])
        self.assertEqual(statuses[-1]["details"]["deduplicated"], 2)
        self.assertEqual(saved_state["test"]["INBOX"], {"uid": 5, "uidvalidity": "1"})

    def test_early_defer_mid_chunk_stops_without_advancing_unpushed_cursors(self):
        messages = {uid: make_message(uid) for uid in range(1, 26)}
        fake_client = FakeIMAPClient(
            [("INBOX", [b"\\Inbox"])],
            messages_by_folder={"INBOX": messages},
        )
        pushed = []
        statuses = []

        def fake_push(data):
            if data["uid"] == 4:
                return False
            pushed.append(data)
            return True

        with tempfile.TemporaryDirectory() as temp_dir:
            state_path = Path(temp_dir) / "state.json"
            with patch.object(worker, "IMAPClient", return_value=fake_client), \
                 patch.object(worker, "STATE_PATH", str(state_path)), \
                 patch.object(worker, "save_status", side_effect=statuses.append), \
                 patch.object(worker, "push_to_memory", side_effect=fake_push):
                self.assertTrue(worker.process_account(
                    {"name": "test", "host": "imap.example.test", "user": "u", "password": "p"},
                    {"batch_size": 200, "attachment_text_limit": 50000},
                ))
            saved_state = json.loads(state_path.read_text())

        self.assertEqual(len(fake_client.full_fetches), 1)
        self.assertEqual(fake_client.full_fetches[0][1], list(range(1, 21)))
        pushed_uids = {item["uid"] for item in pushed}
        self.assertTrue({1, 2, 3}.issubset(pushed_uids))
        self.assertNotIn(4, pushed_uids)
        self.assertEqual(statuses[-1]["status"], "deferred")
        self.assertEqual(saved_state["test"]["INBOX"], {"uid": 3, "uidvalidity": "1"})

    def test_chunked_body_fetch_failure_falls_back_to_single_uid_fetch(self):
        messages = {uid: make_message(uid) for uid in range(1, 5)}

        def fail_on_corrupted_uid(_folder, uids):
            if 2 in uids:
                return RuntimeError("corrupted message UID 2")
            return None

        fake_client = FakeIMAPClient(
            [("INBOX", [b"\\Inbox"])],
            messages_by_folder={"INBOX": messages},
            fail_body_fetch=fail_on_corrupted_uid,
        )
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
            saved_state = json.loads(state_path.read_text())

        self.assertEqual([item["uid"] for item in pushed], [1])
        self.assertEqual(
            [uids for _, uids, _ in fake_client.full_fetches],
            [[1, 2, 3, 4], [1], [2]],
        )
        self.assertEqual(saved_state["test"]["INBOX"], {"uid": 1, "uidvalidity": "1"})

    def test_size_budgeted_chunking_splits_fetches_by_rfc822_size(self):
        self.assertIn("RFC822.SIZE", worker.HEADER_FETCH_ITEMS)
        self.assertEqual(worker.BODY_FETCH_ITEMS, ["RFC822", "INTERNALDATE"])

        messages = {uid: make_message(uid) for uid in range(1, 8)}

        class SizedFakeIMAPClient(FakeIMAPClient):
            def __init__(self, folders, messages_by_folder, sizes_by_uid):
                super().__init__(folders, messages_by_folder=messages_by_folder)
                self.sizes_by_uid = sizes_by_uid

            def fetch(self, uids, items):
                result = super().fetch(uids, items)
                if items == worker.HEADER_FETCH_ITEMS:
                    for uid in uids:
                        if uid in self.sizes_by_uid:
                            result[uid][b"RFC822.SIZE"] = self.sizes_by_uid[uid]
                return result

        fake_client = SizedFakeIMAPClient(
            [("INBOX", [b"\\Inbox"])],
            messages_by_folder={"INBOX": messages},
            sizes_by_uid={uid: 4_000_000 for uid in range(1, 8)},
        )
        pushed = []

        with tempfile.TemporaryDirectory() as temp_dir:
            state_path = Path(temp_dir) / "state.json"
            with patch.object(worker, "IMAPClient", return_value=fake_client), \
                 patch.object(worker, "STATE_PATH", str(state_path)), \
                 patch.object(worker, "save_status"), \
                 patch.object(worker, "push_to_memory", side_effect=lambda data: pushed.append(data) or True):
                self.assertTrue(worker.process_account(
                    {"name": "test", "host": "imap.example.test", "user": "u", "password": "p"},
                    {
                        "batch_size": 200,
                        "attachment_text_limit": 50000,
                        "body_fetch_chunk_max_bytes": 10_000_000,
                    },
                ))
            saved_state = json.loads(state_path.read_text())

        self.assertEqual(
            [uids for _, uids, _ in fake_client.full_fetches],
            [[1, 2], [3, 4], [5, 6], [7]],
        )
        self.assertEqual(sorted(item["uid"] for item in pushed), list(range(1, 8)))
        self.assertEqual(saved_state["test"]["INBOX"], {"uid": 7, "uidvalidity": "1"})

    def test_oversized_single_message_still_fetched_alone(self):
        messages = {uid: make_message(uid) for uid in range(1, 4)}
        sizes = {1: 2_000_000, 2: 15_000_000, 3: 2_000_000}

        class SizedFakeIMAPClient(FakeIMAPClient):
            def fetch(self, uids, items):
                result = super().fetch(uids, items)
                if items == worker.HEADER_FETCH_ITEMS:
                    for uid in uids:
                        result[uid][b"RFC822.SIZE"] = sizes[uid]
                return result

        fake_client = SizedFakeIMAPClient(
            [("INBOX", [b"\\Inbox"])],
            messages_by_folder={"INBOX": messages},
        )
        pushed = []

        with tempfile.TemporaryDirectory() as temp_dir:
            state_path = Path(temp_dir) / "state.json"
            with patch.object(worker, "IMAPClient", return_value=fake_client), \
                 patch.object(worker, "STATE_PATH", str(state_path)), \
                 patch.object(worker, "save_status"), \
                 patch.object(worker, "push_to_memory", side_effect=lambda data: pushed.append(data) or True):
                self.assertTrue(worker.process_account(
                    {"name": "test", "host": "imap.example.test", "user": "u", "password": "p"},
                    {
                        "batch_size": 200,
                        "attachment_text_limit": 50000,
                        "body_fetch_chunk_max_bytes": 10_000_000,
                    },
                ))

        self.assertEqual(
            [uids for _, uids, _ in fake_client.full_fetches],
            [[1], [2], [3]],
        )
        self.assertEqual(sorted(item["uid"] for item in pushed), [1, 2, 3])

    def test_missing_or_non_numeric_rfc822_size_falls_back_to_count_limit(self):
        messages = {uid: make_message(uid) for uid in range(1, 26)}

        class MissingSizeFakeIMAPClient(FakeIMAPClient):
            def fetch(self, uids, items):
                result = super().fetch(uids, items)
                if items == worker.HEADER_FETCH_ITEMS:
                    for uid in uids:
                        if uid % 2 == 0:
                            result[uid][b"RFC822.SIZE"] = "invalid"
                return result

        fake_client = MissingSizeFakeIMAPClient(
            [("INBOX", [b"\\Inbox"])],
            messages_by_folder={"INBOX": messages},
        )
        pushed = []

        with tempfile.TemporaryDirectory() as temp_dir:
            state_path = Path(temp_dir) / "state.json"
            with patch.object(worker, "IMAPClient", return_value=fake_client), \
                 patch.object(worker, "STATE_PATH", str(state_path)), \
                 patch.object(worker, "save_status"), \
                 patch.object(worker, "push_to_memory", side_effect=lambda data: pushed.append(data) or True):
                self.assertTrue(worker.process_account(
                    {"name": "test", "host": "imap.example.test", "user": "u", "password": "p"},
                    {
                        "batch_size": 200,
                        "attachment_text_limit": 50000,
                        "body_fetch_chunk_max_bytes": 1024,
                    },
                ))

        self.assertEqual([len(uids) for _, uids, _ in fake_client.full_fetches], [20, 5])
        self.assertEqual(sorted(item["uid"] for item in pushed), list(range(1, 26)))

    def test_raw_rfc822_payload_dropped_immediately_after_parse(self):
        import gc
        import weakref

        messages = {uid: make_message(uid) for uid in range(1, 4)}
        payload_refs = []

        class _WeakPayloadDict(dict):
            pass

        class WeakRefIMAPClient(FakeIMAPClient):
            def fetch(self, uids, items):
                result = super().fetch(uids, items)
                if items == worker.BODY_FETCH_ITEMS:
                    wrapped = {}
                    for uid, data in result.items():
                        item = _WeakPayloadDict(data)
                        payload_refs.append(weakref.ref(item))
                        wrapped[uid] = item
                    return wrapped
                return result

        fake_client = WeakRefIMAPClient(
            [("INBOX", [b"\\Inbox"])],
            messages_by_folder={"INBOX": messages},
        )
        alive_during_push = []

        def check_released_on_push(_data):
            gc.collect()
            alive_during_push.append(sum(1 for ref in payload_refs if ref() is not None))
            return True

        with tempfile.TemporaryDirectory() as temp_dir:
            state_path = Path(temp_dir) / "state.json"
            with patch.object(worker, "IMAPClient", return_value=fake_client), \
                 patch.object(worker, "STATE_PATH", str(state_path)), \
                 patch.object(worker, "save_status"), \
                 patch.object(worker, "push_to_memory", side_effect=check_released_on_push):
                self.assertTrue(worker.process_account(
                    {"name": "test", "host": "imap.example.test", "user": "u", "password": "p"},
                    {"batch_size": 200, "attachment_text_limit": 50000},
                ))

        self.assertEqual(len(payload_refs), 3)
        self.assertEqual(alive_during_push, [0, 0, 0])


if __name__ == "__main__":
    unittest.main()
