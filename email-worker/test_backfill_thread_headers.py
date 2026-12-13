import copy
import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import ingest_emails as worker

HEADER = (
    b"Message-ID: <msg-1@example.test>\r\n"
    b"Subject: Weekly update\r\n"
    b"From: sender@example.test\r\n"
    b"To: recipient@example.test\r\n"
    b"Date: Thu, 01 Jan 2026 00:00:00 +0000\r\n"
    b"In-Reply-To: <parent@example.test>\r\n"
    b"References: <root@example.test> <parent@example.test>\r\n"
    b"\r\n"
)
EXPECTED_EPOCH = int(datetime(2026, 1, 1, tzinfo=timezone.utc).timestamp())


def make_record(**metadata_overrides):
    metadata = {
        "account": "acct",
        "folder": "INBOX",
        "uid": "7",
        "uidvalidity": "99",
        "message_id": "msg-1@example.test",
        "source": "email",
    }
    metadata.update(metadata_overrides)
    return {"id": 42, "document": "Subject: x", "metadata": metadata}


class FakeResponse:
    def __init__(self, status_code, payload=None):
        self.status_code = status_code
        self._payload = payload or {}
        self.text = ""

    def json(self):
        return self._payload


class FakeBackendSession:
    def __init__(self, records):
        self.records = {str(r["id"]): copy.deepcopy(r) for r in records}
        self.posts = []
        self.mutate_single_once = False

    def get(self, url, params=None, headers=None, timeout=None):
        if url.endswith("/memories/emails"):
            items = [copy.deepcopy(self.records[k]) for k in sorted(self.records, key=lambda v: int(v), reverse=True)]
            before_id = (params or {}).get("before_id")
            if before_id is not None:
                items = [r for r in items if int(r["id"]) < int(before_id)]
            limit = int((params or {}).get("limit", 50))
            return FakeResponse(200, {"success": True, "memories": items[:limit]})
        record_id = url.rsplit("/", 1)[-1]
        record = self.records.get(record_id)
        if record is None:
            return FakeResponse(404, {"detail": "not found"})
        if self.mutate_single_once:
            self.mutate_single_once = False
            record["metadata"]["uid"] = "8"
        return FakeResponse(200, {"success": True, "memory": copy.deepcopy(record)})

    def post(self, url, json=None, headers=None, timeout=None):
        self.posts.append({"url": url, "json": copy.deepcopy(json)})
        record = self.records.get(str(json["id"]))
        if record is not None:
            record["metadata"].update(json.get("metadata") or {})
        return FakeResponse(200, {"success": True})


class FakeIMAPClient:
    def __init__(self, validity=99, header=HEADER):
        self.validity = validity
        self.header = header
        self.fetches = []
        self.selects = []

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def login(self, _user, _password):
        return None

    def select_folder(self, name, readonly=True):
        self.selects.append((name, readonly))
        return {b"UIDVALIDITY": self.validity}

    def fetch(self, uids, items):
        self.fetches.append((list(uids), list(items)))
        return {
            uid: {b"RFC822.HEADER": self.header, b"INTERNALDATE": "2026-01-01 00:00:00+00:00"}
            for uid in uids
        }


class BackfillThreadHeaderTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.accounts_path = Path(self.temp_dir.name) / "accounts.json"
        self.accounts_path.write_text(json.dumps([{
            "name": "acct", "host": "imap.example.test", "user": "u", "password": "p",
        }]), encoding="utf-8")

    def run_backfill(self, records, fake_imap=None, **kwargs):
        backend = FakeBackendSession(records)
        imap_instance = fake_imap or FakeIMAPClient()
        with patch.object(worker, "session", backend), \
             patch.object(worker, "IMAPClient", lambda *a, **k: imap_instance), \
             patch.object(worker, "validate_imap_host", lambda host, port: host), \
             patch.object(worker, "ACCOUNTS_PATH", str(self.accounts_path)), \
             patch.object(worker, "AGENTMEMORY_URL", "http://backend.test"), \
             patch.object(worker, "AGENTMEMORY_TOKEN", "tok"):
            stats = worker.backfill_thread_headers(**kwargs)
        return stats, backend, imap_instance

    def test_dry_run_is_default_and_never_posts_or_fetches_bodies(self):
        stats, backend, imap = self.run_backfill([make_record()])
        self.assertEqual(stats["scanned"], 1)
        self.assertEqual(stats["eligible"], 1)
        self.assertEqual(stats["would_update"], 1)
        self.assertEqual(stats["updated"], 0)
        self.assertEqual(backend.posts, [])
        self.assertTrue(imap.fetches)
        for _uids, items in imap.fetches:
            self.assertEqual(items, worker.HEADER_FETCH_ITEMS)
            self.assertNotIn("RFC822", items)
        self.assertTrue(all(readonly for _name, readonly in imap.selects))

    def test_apply_posts_metadata_only_update(self):
        stats, backend, _imap = self.run_backfill([make_record()], apply_changes=True)
        self.assertEqual(stats["updated"], 1)
        self.assertEqual(len(backend.posts), 1)
        payload = backend.posts[0]["json"]
        self.assertEqual(set(payload), {"id", "category", "metadata"})
        self.assertNotIn("content", payload)
        self.assertEqual(payload["id"], "42")
        self.assertEqual(payload["category"], "emails")
        self.assertEqual(payload["metadata"], {
            "in_reply_to": "parent@example.test",
            "references_ids": "root@example.test parent@example.test",
            "sent_at_epoch": str(EXPECTED_EPOCH),
            "thread_headers_version": str(worker.THREAD_HEADERS_VERSION),
        })

    def test_message_id_mismatch_is_skipped(self):
        other_header = HEADER.replace(b"<msg-1@example.test>", b"<other@example.test>")
        stats, backend, _imap = self.run_backfill(
            [make_record()], fake_imap=FakeIMAPClient(header=other_header), apply_changes=True)
        self.assertEqual(stats["would_update"], 0)
        self.assertEqual(stats["updated"], 0)
        self.assertGreaterEqual(stats["skipped"], 1)
        self.assertEqual(backend.posts, [])

    def test_uidvalidity_mismatch_is_skipped(self):
        stats, backend, _imap = self.run_backfill(
            [make_record()], fake_imap=FakeIMAPClient(validity=100), apply_changes=True)
        self.assertEqual(stats["would_update"], 0)
        self.assertEqual(backend.posts, [])

    def test_inactive_and_current_records_are_skipped_without_imap(self):
        called = []

        def imap_factory(*a, **k):
            called.append(True)
            return FakeIMAPClient()

        stats, _backend, _imap = self.run_backfill(
            [make_record(lifecycle_status="archived")])
        self.assertEqual((stats["eligible"], stats["would_update"]), (0, 0))

        stats, _backend, _imap = self.run_backfill(
            [make_record(thread_headers_version=str(worker.THREAD_HEADERS_VERSION))])
        self.assertEqual((stats["eligible"], stats["would_update"]), (0, 0))
        self.assertEqual(called, [])

    def test_apply_rechecks_backend_identity_before_writing(self):
        backend_records = [make_record()]
        backend = FakeBackendSession(backend_records)
        backend.mutate_single_once = True
        imap = FakeIMAPClient()
        with patch.object(worker, "session", backend), \
             patch.object(worker, "IMAPClient", lambda *a, **k: imap), \
             patch.object(worker, "validate_imap_host", lambda host, port: host), \
             patch.object(worker, "ACCOUNTS_PATH", str(self.accounts_path)):
            stats = worker.backfill_thread_headers(apply_changes=True)
        self.assertEqual(stats["updated"], 0)
        self.assertEqual(stats["would_update"], 0)
        self.assertEqual(backend.posts, [])

    def test_cli_defaults_to_dry_run_and_rejects_apply_plus_dry_run(self):
        backend = FakeBackendSession([make_record()])
        imap = FakeIMAPClient()
        output = io.StringIO()
        with patch.object(worker, "session", backend), \
             patch.object(worker, "IMAPClient", lambda *a, **k: imap), \
             patch.object(worker, "validate_imap_host", lambda host, port: host), \
             patch.object(worker, "ACCOUNTS_PATH", str(self.accounts_path)), \
             redirect_stdout(output):
            self.assertEqual(worker.run_backfill_cli(["--backfill-thread-headers"]), 0)
        payload = json.loads(output.getvalue())
        self.assertTrue(payload["dry_run"])
        self.assertEqual(payload["would_update"], 1)
        self.assertEqual(backend.posts, [])

        with self.assertRaises(SystemExit):
            worker.run_backfill_cli(["--backfill-thread-headers", "--apply", "--dry-run"])


if __name__ == "__main__":
    unittest.main()
