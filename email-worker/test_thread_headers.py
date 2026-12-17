import socket
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import ingest_emails as worker

PUBLIC_ADDRINFO = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 993))]

HEADER = (
    b"Message-ID: <msg-1@example.test>\r\n"
    b"Subject: Weekly update\r\n"
    b"From: sender@example.test\r\n"
    b"To: recipient@example.test\r\n"
    b"Date: Thu, 01 Jan 2026 00:00:00 +0000\r\n"
    b"In-Reply-To: <parent@example.test> (comment)\r\n"
    b"References: <root@example.test>\r\n"
    b" <parent@example.test> <root@example.test>\r\n"
    b"\r\n"
)
FULL_MESSAGE = HEADER + b"Content-Type: text/plain\r\n\r\nHello\r\n"
EXPECTED_EPOCH = int(datetime(2026, 1, 1, tzinfo=timezone.utc).timestamp())


class FakeIMAPClient:
    def __init__(self, folders):
        self.folders = folders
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
        return {b"UIDVALIDITY": 1}

    def search(self, _criteria):
        return [1]

    def fetch(self, uids, items):
        if items == worker.HEADER_FETCH_ITEMS:
            return {
                uid: {
                    b"RFC822.HEADER": HEADER,
                    b"INTERNALDATE": "2026-01-01 00:00:00+00:00",
                }
                for uid in uids
            }
        return {
            uid: {
                b"RFC822": FULL_MESSAGE,
                b"INTERNALDATE": "2026-01-01 00:00:00+00:00",
            }
            for uid in uids
        }


class FakeResponse:
    status_code = 200
    text = ""


class ThreadHeaderTests(unittest.TestCase):
    def test_normalize_message_id_variants(self):
        self.assertEqual(worker.normalize_message_id("<a@example.test>"), "a@example.test")
        self.assertEqual(worker.normalize_message_id("a@example.test"), "a@example.test")
        self.assertEqual(worker.normalize_message_id("<a@example.test> (note)"), "a@example.test")
        self.assertEqual(worker.normalize_message_id(""), "")
        self.assertEqual(worker.normalize_message_id(None), "")

    def test_normalize_references_dedupes_and_strips_brackets(self):
        self.assertEqual(
            worker.normalize_message_ids("<a@x> <b@x> <a@x>"),
            ["a@x", "b@x"],
        )
        self.assertEqual(worker.normalize_message_ids("a@x b@x"), ["a@x", "b@x"])
        self.assertEqual(worker.normalize_message_ids(["<a@x>", "b@x"]), ["a@x", "b@x"])
        self.assertEqual(worker.normalize_message_ids(""), [])

    def test_parse_sent_at_epoch(self):
        self.assertEqual(worker.parse_sent_at_epoch("Thu, 01 Jan 2026 00:00:00 +0000"), EXPECTED_EPOCH)
        self.assertEqual(worker.parse_sent_at_epoch("Thu, 01 Jan 2026 00:00:00 GMT"), EXPECTED_EPOCH)
        self.assertEqual(worker.parse_sent_at_epoch("not a date"), 0)
        self.assertEqual(worker.parse_sent_at_epoch(""), 0)

    def test_parse_message_headers_includes_thread_fields(self):
        summary = worker.parse_message_headers(
            7,
            {b"RFC822.HEADER": HEADER, b"INTERNALDATE": "internal"},
        )
        self.assertEqual(summary["message_id"], "msg-1@example.test")
        self.assertEqual(summary["in_reply_to"], "parent@example.test")
        self.assertEqual(summary["references_ids"], "root@example.test parent@example.test")
        self.assertEqual(summary["sent_at_epoch"], EXPECTED_EPOCH)
        self.assertEqual(summary["thread_headers_version"], worker.THREAD_HEADERS_VERSION)

    def test_push_to_memory_stores_thread_metadata_as_strings(self):
        captured = {}

        class FakeSession:
            def post(self, url, json=None, timeout=None, headers=None):
                captured["url"] = url
                captured["payload"] = json
                return FakeResponse()

        with patch.object(worker, "session", FakeSession()):
            ok = worker.push_to_memory({
                "subject": "s",
                "from": "a@example.test",
                "to": "b@example.test",
                "date": "2026-01-01",
                "body": "hello",
                "account_name": "acct",
                "uid": 3,
                "uidvalidity": "9",
                "message_id": "<msg-1@example.test>",
                "folder": "INBOX",
                "in_reply_to": "<parent@example.test>",
                "references_ids": "<root@example.test> <parent@example.test>",
                "sent_at_epoch": EXPECTED_EPOCH,
                "thread_headers_version": worker.THREAD_HEADERS_VERSION,
            })

        self.assertTrue(ok)
        metadata = captured["payload"]["metadata"]
        self.assertEqual(metadata["in_reply_to"], "parent@example.test")
        self.assertEqual(metadata["references_ids"], "root@example.test parent@example.test")
        self.assertEqual(metadata["sent_at_epoch"], str(EXPECTED_EPOCH))
        self.assertEqual(metadata["thread_headers_version"], str(worker.THREAD_HEADERS_VERSION))

    def test_deduplicated_remember_refreshes_only_metadata_after_identity_check(self):
        calls = []

        class Response:
            status_code = 200
            text = ""

            def __init__(self, payload=None):
                self.payload = payload or {}

            def json(self):
                return self.payload

        class FakeSession:
            def post(self, url, json=None, timeout=None, headers=None):
                calls.append(("post", url, json))
                if url.endswith("/remember"):
                    return Response({"memory": {"id": 42, "deduplicated": True}})
                return Response({"success": True})

            def get(self, url, params=None, headers=None, timeout=None):
                calls.append(("get", url, None))
                return Response({"memory": {"id": 42, "metadata": {
                    "account": "acct", "folder": "INBOX", "uid": "2",
                    "uidvalidity": "9", "message_id": "msg-1@example.test",
                    "thread_headers_version": "0",
                }}})

        with patch.object(worker, "session", FakeSession()):
            ok = worker.push_to_memory({
                "subject": "s", "from": "a@example.test", "to": "b@example.test",
                "date": "2026-01-01", "body": "hello", "account_name": "acct",
                "uid": 3, "uidvalidity": "10", "message_id": "msg-1@example.test",
                "folder": "INBOX", "in_reply_to": "parent@example.test",
                "references_ids": "root@example.test", "sent_at_epoch": 123,
            })

        self.assertTrue(ok)
        self.assertEqual([call[0] for call in calls], ["post", "get", "post"])
        update = calls[-1][2]
        self.assertEqual(set(update), {"id", "category", "metadata", "expected_mail"})
        self.assertEqual(update["metadata"]["uidvalidity"], "10")
        self.assertEqual(update["metadata"]["uid"], "3")
        self.assertNotIn("content", update)

    def test_process_account_ingests_thread_fields(self):
        fake_client = FakeIMAPClient([("INBOX", [b"\\Inbox"])])
        pushed = []

        with tempfile.TemporaryDirectory() as temp_dir:
            state_path = Path(temp_dir) / "state.json"
            dl_path = Path(temp_dir) / "dead-letter.json"
            with patch.object(worker.socket, "getaddrinfo", return_value=PUBLIC_ADDRINFO), \
                 patch.object(worker, "IMAPClient", return_value=fake_client), \
                 patch.object(worker, "STATE_PATH", str(state_path)), \
                 patch.object(worker, "DEAD_LETTER_PATH", str(dl_path)), \
                 patch.object(worker, "save_status"), \
                 patch.object(worker, "push_to_memory", side_effect=lambda data: pushed.append(data) or True):
                self.assertTrue(worker.process_account(
                    {"name": "test", "host": "imap.example.test", "user": "u", "password": "p"},
                    {"batch_size": 200, "attachment_text_limit": 50000},
                ))

        self.assertEqual(len(pushed), 1)
        self.assertEqual(pushed[0]["in_reply_to"], "parent@example.test")
        self.assertEqual(pushed[0]["references_ids"], "root@example.test parent@example.test")
        self.assertEqual(pushed[0]["sent_at_epoch"], EXPECTED_EPOCH)
        self.assertEqual(pushed[0]["thread_headers_version"], worker.THREAD_HEADERS_VERSION)


if __name__ == "__main__":
    unittest.main()
