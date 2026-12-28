import copy
import io
import json
import tempfile
import threading
import time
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


def make_record(memory_id=42, **metadata_overrides):
    metadata = {
        "account": "acct",
        "folder": "INBOX",
        "uid": "7",
        "uidvalidity": "99",
        "message_id": "msg-1@example.test",
        "source": "email",
    }
    metadata.update(metadata_overrides)
    return {"id": memory_id, "document": "Subject: x", "metadata": metadata}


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
        self.gets = []
        self.posts = []
        self.mutate_single_once = False
        self._lock = threading.Lock()

    def get(self, url, params=None, headers=None, timeout=None):
        with self._lock:
            self.gets.append({"url": url, "params": copy.deepcopy(params)})
            if url.endswith("/memories/emails"):
                items = [copy.deepcopy(self.records[k]) for k in sorted(self.records, key=lambda v: int(v), reverse=True)]
                ids_param = (params or {}).get("ids")
                if ids_param is not None:
                    wanted = {part.strip() for part in str(ids_param).split(",") if part.strip()}
                    items = [r for r in items if str(r["id"]) in wanted]
                    if self.mutate_single_once and items:
                        self.mutate_single_once = False
                        items[0]["metadata"]["uid"] = "8"
                        self.records[str(items[0]["id"])]["metadata"]["uid"] = "8"
                before_id = (params or {}).get("before_id")
                if before_id is not None:
                    items = [r for r in items if int(r["id"]) < int(before_id)]
                document_max_chars = (params or {}).get("document_max_chars")
                if document_max_chars is not None:
                    max_chars = int(document_max_chars)
                    for item in items:
                        if isinstance(item.get("document"), str):
                            item["document"] = item["document"][:max_chars]
                if str((params or {}).get("include_document", "")).lower() == "false":
                    for item in items:
                        item.pop("document", None)
                default_limit = len(items) if ids_param is not None else 50
                limit = int((params or {}).get("limit", default_limit))
                return FakeResponse(200, {"success": True, "memories": items[:limit]})
            record_id = url.rsplit("/", 1)[-1]
            record = self.records.get(record_id)
            if record is None:
                return FakeResponse(404, {"detail": "not found"})
            if self.mutate_single_once:
                self.mutate_single_once = False
                record["metadata"]["uid"] = "8"
            result = copy.deepcopy(record)
            if str((params or {}).get("include_document", "")).lower() == "false":
                result.pop("document", None)
            return FakeResponse(200, {"success": True, "memory": result})

    def post(self, url, json=None, headers=None, timeout=None):
        with self._lock:
            self.posts.append({"url": url, "json": copy.deepcopy(json)})
            record = self.records.get(str(json["id"]))
            if record is not None:
                record["metadata"].update(json.get("metadata") or {})
        return FakeResponse(200, {"success": True})


class FakeIMAPClient:
    def __init__(self, validity=99, header=HEADER, search_uids=None):
        self.validity = validity
        self.header = header
        self.search_uids = [7] if search_uids is None else list(search_uids)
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

    def search(self, _criteria):
        return list(self.search_uids)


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
        self.assertEqual(set(payload), {"id", "category", "metadata", "expected_mail"})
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

    def test_uidvalidity_mismatch_reconciles_by_unique_message_id(self):
        stats, backend, _imap = self.run_backfill(
            [make_record()], fake_imap=FakeIMAPClient(validity=100), apply_changes=True)
        self.assertEqual(stats["updated"], 1)
        self.assertEqual(backend.posts[0]["json"]["metadata"]["uidvalidity"], "100")

    def test_changed_uidvalidity_reconciles_only_one_exact_message_id_match(self):
        stats, backend, imap = self.run_backfill(
            [make_record()],
            fake_imap=FakeIMAPClient(validity=100, search_uids=[12]),
            apply_changes=True,
        )
        self.assertEqual(stats["updated"], 1)
        update = backend.posts[0]["json"]["metadata"]
        self.assertEqual(str(update["uid"]), "12")
        self.assertEqual(update["uidvalidity"], "100")
        self.assertEqual(imap.fetches[-1][0], [12])

    def test_missing_message_id_requires_exact_sender_subject_date_and_unique_match(self):
        record = make_record(
            uidvalidity="99", message_id="", subject="Weekly update",
            sender="sender@example.test", date="2026-01-01 00:00:00+00:00",
        )
        stats, backend, _imap = self.run_backfill(
            [record], fake_imap=FakeIMAPClient(validity=100, search_uids=[12]),
            apply_changes=True,
        )
        self.assertEqual(stats["updated"], 1)
        fields = backend.posts[0]["json"]["metadata"]
        self.assertEqual(str(fields["uid"]), "12")
        self.assertEqual(fields["uidvalidity"], "100")
        self.assertEqual(fields["message_id"], "msg-1@example.test")

        stats, backend, _imap = self.run_backfill(
            [record], fake_imap=FakeIMAPClient(validity=100, search_uids=[12, 13]),
            apply_changes=True,
        )
        self.assertEqual(stats["updated"], 0)
        self.assertEqual(backend.posts, [])

    def test_failed_account_does_not_block_other_mail(self):
        self.accounts_path.write_text(json.dumps([
            {"name": "acct", "host": "imap.example.test", "user": "u", "password": "p"},
            {"name": "missing", "host": "down.example.test", "user": "u", "password": "p"},
        ]), encoding="utf-8")

        def validate_host(host, port):
            if host == "down.example.test":
                raise ConnectionError("mailbox temporarily unreachable")
            return host

        records = [make_record(43, account="missing"), make_record(42)]
        state_file = self.temp_dir.name + "/repair.json"
        options = dict(apply_changes=True, resume=True, state_file=state_file, limit=1)
        backend_first = FakeBackendSession(records)
        with patch.object(worker, "session", backend_first), \
             patch.object(worker, "IMAPClient", lambda *a, **k: FakeIMAPClient()), \
             patch.object(worker, "validate_imap_host", validate_host), \
             patch.object(worker, "ACCOUNTS_PATH", str(self.accounts_path)), \
             patch.object(worker, "AGENTMEMORY_URL", "http://backend.test"), \
             patch.object(worker, "AGENTMEMORY_TOKEN", "tok"):
            first = worker.backfill_thread_headers(**options)
        self.assertEqual(first["pending"], 1)
        second, _, _ = self.run_backfill(records, **options)
        self.assertEqual(second["updated"], 1)
        self.assertEqual(second["pending"], 1)
        third, _, _ = self.run_backfill([make_record(43)], **options)
        self.assertEqual(third["updated"], 1)
        self.assertEqual(third["pending"], 0)

    def test_unconfigured_account_parked_and_re_promoted_without_errors(self):
        state_file = Path(self.temp_dir.name) / "repair-parked.json"
        records = [
            make_record(51, account="Personal-Gmail"),
            make_record(50, account="Personal-Gmail"),
        ]
        options = dict(apply_changes=True, resume=True, state_file=str(state_file), limit=10)
        with self.assertLogs(worker.logger, level="WARNING") as logs:
            first, backend, _ = self.run_backfill(records, **options)
        self.assertEqual(first["errors"], 0)
        self.assertEqual(first["pending"], 0)
        self.assertEqual(first["parked"], 2)
        self.assertEqual(first["skipped"], 2)
        self.assertEqual(backend.posts, [])
        self.assertEqual(sum("Personal-Gmail" in line for line in logs.output), 1)

        saved = json.loads(state_file.read_text())
        self.assertEqual(saved["pending"], [])
        self.assertEqual(saved["parked_accounts"], {"Personal-Gmail": [51, 50]})

        # Second scan with no new records skips rewriting the unchanged state file.
        before_stat = state_file.stat()
        with patch.object(worker, "load_accounts", return_value=[{
            "name": "acct", "host": "imap.example.test", "user": "u", "password": "p",
        }]):
            second, _, _ = self.run_backfill(records, **options)
        after_stat = state_file.stat()
        self.assertEqual(second["errors"], 0)
        self.assertEqual(second["parked"], 2)
        self.assertEqual(before_stat.st_ino, after_stat.st_ino)
        self.assertEqual(before_stat.st_mtime_ns, after_stat.st_mtime_ns)

        # Adding Personal-Gmail back re-promotes its parked IDs and processes them.
        self.accounts_path.write_text(json.dumps([
            {"name": "acct", "host": "imap.example.test", "user": "u", "password": "p"},
            {"name": "Personal-Gmail", "host": "imap.gmail.com", "user": "u", "password": "p"},
        ]), encoding="utf-8")
        third, backend3, _ = self.run_backfill(records, **options)
        self.assertEqual(third["updated"], 2)
        self.assertEqual(third["parked"], 0)
        self.assertEqual(third["pending"], 0)
        self.assertEqual(len(backend3.posts), 2)
        saved_after = json.loads(state_file.read_text())
        self.assertNotIn("parked_accounts", saved_after)

    def test_deterministic_reconciliation_failure_capped_at_three_attempts(self):
        state_file = Path(self.temp_dir.name) / "repair-cap.json"
        record = make_record(77)
        options = dict(apply_changes=True, resume=True, state_file=str(state_file), limit=5)

        def make_partial_client():
            client = FakeIMAPClient(validity=101, search_uids=[1, 2])
            orig_fetch = client.fetch
            client.fetch = lambda uids, items: orig_fetch(uids[:1], items)
            return client

        first, _, _ = self.run_backfill([record], fake_imap=make_partial_client(), **options)
        self.assertEqual(first["pending"], 1)
        self.assertEqual(first["exhausted"], 0)
        self.assertEqual(json.loads(state_file.read_text())["attempts"], {"77": 1})

        second, _, _ = self.run_backfill([record], fake_imap=make_partial_client(), **options)
        self.assertEqual(second["pending"], 1)
        self.assertEqual(second["exhausted"], 0)
        self.assertEqual(json.loads(state_file.read_text())["attempts"], {"77": 2})

        third, _, _ = self.run_backfill([record], fake_imap=make_partial_client(), **options)
        self.assertEqual(third["pending"], 0)
        self.assertEqual(third["exhausted"], 1)
        saved = json.loads(state_file.read_text())
        self.assertNotIn("attempts", saved)
        self.assertEqual(saved["exhausted"], ["77"])

        # Fourth run does not retry the exhausted ID.
        fourth, backend4, _ = self.run_backfill([record], fake_imap=make_partial_client(), **options)
        self.assertEqual(fourth["scanned"], 0)
        self.assertEqual(fourth["pending"], 0)
        self.assertEqual([g for g in backend4.gets if g["url"].endswith("/memories/emails/77")], [])

    def test_retry_loop_reuses_fresh_record_without_second_fetch(self):
        state_file = Path(self.temp_dir.name) / "repair-fresh.json"
        state_file.write_text(json.dumps({
            "version": 1,
            "account": "acct",
            "before_id": 40,
            "pending": ["42"],
        }), encoding="utf-8")
        stats, backend, _ = self.run_backfill(
            [make_record(42)], apply_changes=True, resume=True,
            account_name="acct", state_file=str(state_file), limit=5,
        )
        self.assertEqual(stats["updated"], 1)
        batch_gets = [
            g for g in backend.gets
            if g["url"].endswith("/memories/emails") and (g["params"] or {}).get("ids") is not None
        ]
        self.assertEqual(len(batch_gets), 1)
        self.assertEqual(batch_gets[0]["params"], {"ids": "42", "limit": 1, "include_document": "false"})
        single_gets = [g for g in backend.gets if g["url"].endswith("/memories/emails/42")]
        self.assertEqual(len(single_gets), 0)

    def test_retry_queue_batches_pending_ids_and_handles_missing_records(self):
        state_file = Path(self.temp_dir.name) / "repair-batch.json"
        state_file.write_text(json.dumps({
            "version": 1,
            "account": "acct",
            "before_id": 10,
            "pending": ["42", "999", "43"],
            "attempts": {"999": 1},
        }), encoding="utf-8")
        stats, backend, _ = self.run_backfill(
            [make_record(42), make_record(43)],
            apply_changes=True,
            resume=True,
            account_name="acct",
            state_file=str(state_file),
            limit=5,
        )
        self.assertEqual(stats["updated"], 2)
        self.assertEqual(stats["scanned"], 3)
        self.assertEqual(stats["skipped"], 1)
        self.assertEqual(stats["pending"], 0)
        batch_gets = [
            g for g in backend.gets
            if g["url"].endswith("/memories/emails") and (g["params"] or {}).get("ids") is not None
        ]
        self.assertEqual(len(batch_gets), 1)
        self.assertEqual(
            batch_gets[0]["params"],
            {"ids": "42,999,43", "limit": 3, "include_document": "false"},
        )
        self.assertEqual(
            [g for g in backend.gets if "/memories/emails/" in g["url"]],
            [],
        )
        saved = json.loads(state_file.read_text())
        self.assertEqual(saved["pending"], [])
        self.assertNotIn("attempts", saved)

    def test_retry_queue_fast_parks_unconfigured_accounts_and_preserves_ids_on_batch_error(self):
        state_file = Path(self.temp_dir.name) / "repair-fast-park.json"
        records = [
            make_record(101, account="legacy-a"),
            make_record(102, account="legacy-a"),
            make_record(103, account="legacy-b"),
            make_record(104, account="legacy-b"),
            make_record(105, account="acct"),
            make_record(106, account="legacy-c"),
            make_record(107, account="acct"),
        ]
        state_file.write_text(json.dumps({
            "version": 1,
            "before_id": 100,
            "pending": [str(r["id"]) for r in records],
        }), encoding="utf-8")
        # limit=2 pulls 2 IDs per batch while fast-parking unconfigured accounts:
        # batch 1: 101, 102 (parked)
        # batch 2: 103, 104 (parked)
        # batch 3: 105 (acct -> candidate #1), 106 (parked)
        # batch 4: 107 (acct -> candidate #2), stops because len(candidates) == limit
        with self.assertLogs(worker.logger, level="WARNING") as logs:
            stats, backend, _ = self.run_backfill(
                records, apply_changes=True, resume=True, state_file=str(state_file), limit=2,
            )
        self.assertEqual(stats["updated"], 2)
        self.assertEqual(stats["parked"], 5)
        self.assertEqual(stats["pending"], 0)
        self.assertEqual(stats["skipped"], 5)
        self.assertEqual(stats["errors"], 0)
        batch_gets = [
            g for g in backend.gets
            if g["url"].endswith("/memories/emails") and (g["params"] or {}).get("ids") is not None
        ]
        self.assertEqual(len(batch_gets), 4)
        saved = json.loads(state_file.read_text())
        self.assertEqual(saved["parked_accounts"], {
            "legacy-a": [101, 102],
            "legacy-b": [103, 104],
            "legacy-c": [106],
        })
        self.assertEqual(sum("legacy-a" in line for line in logs.output), 1)
        self.assertEqual(sum("legacy-b" in line for line in logs.output), 1)
        self.assertEqual(sum("legacy-c" in line for line in logs.output), 1)

        # Transient batch failure preserves all retry IDs in pending without losing them.
        err_state = Path(self.temp_dir.name) / "repair-batch-error.json"
        err_state.write_text(json.dumps({
            "version": 1,
            "before_id": 100,
            "pending": ["201", "202", "203"],
        }), encoding="utf-8")
        err_backend = FakeBackendSession([])
        with patch.object(worker, "session", err_backend), \
             patch.object(worker, "IMAPClient", lambda *a, **k: FakeIMAPClient()), \
             patch.object(worker, "validate_imap_host", lambda host, port: host), \
             patch.object(worker, "ACCOUNTS_PATH", str(self.accounts_path)), \
             patch.object(worker, "AGENTMEMORY_URL", "http://backend.test"), \
             patch.object(worker, "AGENTMEMORY_TOKEN", "tok"), \
             patch.object(worker, "fetch_backend_memories_by_ids", side_effect=RuntimeError("503")):
            err_stats = worker.backfill_thread_headers(
                apply_changes=True, resume=True, state_file=str(err_state), limit=2,
            )
        self.assertEqual(err_stats["errors"], 2)
        self.assertEqual(err_stats["pending"], 3)
        saved_err = json.loads(err_state.read_text())
        self.assertEqual(set(saved_err["pending"]), {"201", "202", "203"})

    def test_retry_queue_caps_fast_park_batches_at_eight(self):
        state_file = Path(self.temp_dir.name) / "repair-park-cap.json"
        records = [make_record(200 + i, account=f"unconfigured-{i}") for i in range(10)]
        records.append(make_record(300, account="acct"))
        state_file.write_text(json.dumps({
            "version": 1,
            "before_id": 100,
            "pending": [str(r["id"]) for r in records],
        }), encoding="utf-8")
        stats, backend, _ = self.run_backfill(
            records, apply_changes=True, resume=True, state_file=str(state_file), limit=1,
        )
        self.assertEqual(stats["updated"], 0)
        self.assertEqual(stats["parked"], 8)
        self.assertEqual(stats["pending"], 3)
        self.assertEqual(stats["skipped"], 8)
        batch_gets = [
            g for g in backend.gets
            if g["url"].endswith("/memories/emails") and (g["params"] or {}).get("ids") is not None
        ]
        self.assertEqual(len(batch_gets), 8)
        saved = json.loads(state_file.read_text())
        self.assertEqual(saved["pending"], ["208", "209", "300"])

    def test_partial_search_cannot_establish_uniqueness(self):
        client = FakeIMAPClient(validity=101, search_uids=[1,2])
        fetch = client.fetch
        client.fetch = lambda uids,items: fetch(uids[:1],items)
        stats, backend, _ = self.run_backfill([make_record()],fake_imap=client,apply_changes=True)
        self.assertEqual(stats["errors"],1)
        self.assertFalse(backend.posts)

    def test_missing_epoch_never_updates(self):
        stats, backend, _ = self.run_backfill([make_record()], fake_imap=FakeIMAPClient(validity=""), apply_changes=True)
        self.assertEqual(stats["errors"],1)
        self.assertFalse(backend.posts)

    def test_resume_checkpoint_pages_past_previously_repaired_ids(self):
        records = [make_record(memory_id=43), make_record(memory_id=42)]
        backend = FakeBackendSession(records)
        imap = FakeIMAPClient()
        state_file = Path(self.temp_dir.name) / "repair-state.json"
        with patch.object(worker, "session", backend), \
             patch.object(worker, "IMAPClient", lambda *a, **k: imap), \
             patch.object(worker, "validate_imap_host", lambda host, port: host), \
             patch.object(worker, "ACCOUNTS_PATH", str(self.accounts_path)):
            first = worker.backfill_thread_headers(
                apply_changes=True, resume=True, state_file=str(state_file),
                account_name="acct", limit=1,
            )
            self.assertEqual(first["updated"], 1)
            self.assertEqual(json.loads(state_file.read_text())["before_id"], 43)
            second = worker.backfill_thread_headers(
                apply_changes=True, resume=True, state_file=str(state_file),
                account_name="acct", limit=1,
            )
        self.assertEqual(second["scanned"], 1)
        self.assertEqual(second["updated"], 1)
        self.assertEqual(json.loads(state_file.read_text())["before_id"], 42)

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

    def test_backfill_passes_projection_params_on_page_and_batch_recheck_lookups(self):
        records = [make_record(memory_id=43), make_record(memory_id=42)]
        stats, backend, _imap = self.run_backfill(records, apply_changes=True, page_size=1)
        self.assertEqual(stats["updated"], 2)

        page_gets = [
            g for g in backend.gets
            if g["url"].endswith("/memories/emails") and (g["params"] or {}).get("ids") is None
        ]
        batch_gets = [
            g for g in backend.gets
            if g["url"].endswith("/memories/emails") and (g["params"] or {}).get("ids") is not None
        ]
        single_gets = [g for g in backend.gets if "/memories/emails/" in g["url"]]
        self.assertEqual(len(page_gets), 3)
        for req in page_gets:
            self.assertEqual((req["params"] or {}).get("document_max_chars"), 1)
        self.assertEqual(len(batch_gets), 1)
        self.assertEqual(
            batch_gets[0]["params"],
            {"ids": "43,42", "limit": 2, "include_document": "false"},
        )
        self.assertEqual(len(single_gets), 0)

    def test_collect_backfill_candidates_passes_projection_params(self):
        records = [make_record(memory_id=43), make_record(memory_id=42)]
        backend = FakeBackendSession(records)
        with patch.object(worker, "session", backend), \
             patch.object(worker, "AGENTMEMORY_URL", "http://backend.test"), \
             patch.object(worker, "AGENTMEMORY_TOKEN", "tok"):
            stats_page = {"scanned": 0, "eligible": 0, "skipped": 0}
            candidates = worker._collect_backfill_candidates(
                limit=None,
                account_name=None,
                memory_id=None,
                page_size=1,
                stats=stats_page,
            )
            self.assertEqual([c["id"] for c in candidates], ["43", "42"])

            stats_single = {"scanned": 0, "eligible": 0, "skipped": 0}
            single = worker._collect_backfill_candidates(
                limit=1,
                account_name=None,
                memory_id="42",
                page_size=1,
                stats=stats_single,
            )
            self.assertEqual([c["id"] for c in single], ["42"])

        page_gets = [g for g in backend.gets if g["url"].endswith("/memories/emails")]
        single_gets = [g for g in backend.gets if g["url"].endswith("/memories/emails/42")]
        self.assertGreaterEqual(len(page_gets), 2)
        for req in page_gets:
            self.assertEqual((req["params"] or {}).get("document_max_chars"), 1)
        self.assertEqual(len(single_gets), 1)
        self.assertEqual((single_gets[0]["params"] or {}).get("include_document"), "false")

    def test_fetch_backend_memory_defaults_to_include_document_false(self):
        backend = FakeBackendSession([make_record(memory_id=42)])
        with patch.object(worker, "session", backend), \
             patch.object(worker, "AGENTMEMORY_URL", "http://backend.test"), \
             patch.object(worker, "AGENTMEMORY_TOKEN", "tok"):
            metadata_only = worker.fetch_backend_memory("42")
            with_doc = worker.fetch_backend_memory("42", include_document=True)

        self.assertIsNotNone(metadata_only)
        self.assertNotIn("document", metadata_only)
        self.assertEqual(metadata_only["id"], 42)
        self.assertIsNotNone(with_doc)
        self.assertEqual(with_doc["document"], "Subject: x")
        self.assertEqual(backend.gets[0]["url"], "http://backend.test/memories/emails/42")
        self.assertEqual(backend.gets[0]["params"], {"include_document": "false"})
        self.assertEqual(backend.gets[1]["url"], "http://backend.test/memories/emails/42")
        self.assertIsNone(backend.gets[1]["params"])

    def test_apply_recheck_slices_large_chunks_to_250_ids(self):
        records = [make_record(memory_id=1000 + i, uid=str(i + 1)) for i in range(260)]
        stats, backend, _imap = self.run_backfill(
            records, apply_changes=True, limit=260, page_size=250, fetch_chunk_size=300,
        )
        self.assertEqual(stats["updated"], 260)
        self.assertEqual(stats["skipped"], 0)
        self.assertEqual(stats["errors"], 0)
        batch_gets = [
            g for g in backend.gets
            if g["url"].endswith("/memories/emails") and (g["params"] or {}).get("ids") is not None
        ]
        self.assertEqual(len(batch_gets), 2)
        slice_sizes = [len(g["params"]["ids"].split(",")) for g in batch_gets]
        self.assertEqual(slice_sizes, [250, 10])
        for req in batch_gets:
            self.assertEqual(req["params"]["include_document"], "false")
        single_gets = [g for g in backend.gets if "/memories/emails/" in g["url"]]
        self.assertEqual(single_gets, [])

    def test_apply_recheck_skips_missing_record_and_clears_attempts(self):
        records = [make_record(memory_id=52, uid="2"), make_record(memory_id=51, uid="1")]
        backend = FakeBackendSession(records)
        orig_get = backend.get

        def get_with_deleted_52(url, params=None, headers=None, timeout=None):
            if url.endswith("/memories/emails") and (params or {}).get("ids") is not None:
                backend.records.pop("52", None)
            return orig_get(url, params=params, headers=headers, timeout=timeout)

        backend.get = get_with_deleted_52
        state_file = Path(self.temp_dir.name) / "repair-missing.json"
        with patch.object(worker, "session", backend), \
             patch.object(worker, "IMAPClient", lambda *a, **k: FakeIMAPClient()), \
             patch.object(worker, "validate_imap_host", lambda host, port: host), \
             patch.object(worker, "ACCOUNTS_PATH", str(self.accounts_path)), \
             patch.object(worker, "AGENTMEMORY_URL", "http://backend.test"), \
             patch.object(worker, "AGENTMEMORY_TOKEN", "tok"):
            stats = worker.backfill_thread_headers(
                apply_changes=True, resume=True, state_file=str(state_file), limit=10,
            )
        self.assertEqual(stats["updated"], 1)
        self.assertEqual(stats["skipped"], 1)
        self.assertEqual(stats["errors"], 0)
        self.assertEqual(stats["pending"], 0)
        self.assertEqual([p["json"]["id"] for p in backend.posts], ["51"])

    def test_apply_batch_recheck_failure_defers_failed_slice_and_continues(self):
        records = [make_record(memory_id=2000 + i, uid=str(i + 1)) for i in range(255)]
        backend = FakeBackendSession(records)
        state_file = Path(self.temp_dir.name) / "repair-recheck-fail.json"
        call_index = {"n": 0}
        real_batch_fetch = worker.fetch_backend_memories_by_ids

        def flaky_batch_fetch(memory_ids, include_document=False):
            call_index["n"] += 1
            if call_index["n"] == 1:
                raise RuntimeError("backend 503 on first re-check slice")
            return real_batch_fetch(memory_ids, include_document=include_document)

        with self.assertLogs(worker.logger, level="WARNING") as logs, \
             patch.object(worker, "session", backend), \
             patch.object(worker, "IMAPClient", lambda *a, **k: FakeIMAPClient()), \
             patch.object(worker, "validate_imap_host", lambda host, port: host), \
             patch.object(worker, "ACCOUNTS_PATH", str(self.accounts_path)), \
             patch.object(worker, "AGENTMEMORY_URL", "http://backend.test"), \
             patch.object(worker, "AGENTMEMORY_TOKEN", "tok"), \
             patch.object(worker, "fetch_backend_memories_by_ids", side_effect=flaky_batch_fetch):
            stats = worker.backfill_thread_headers(
                apply_changes=True,
                resume=True,
                state_file=str(state_file),
                limit=255,
                page_size=250,
                fetch_chunk_size=300,
            )
        self.assertEqual(stats["updated"], 5)
        self.assertEqual(stats["skipped"], 250)
        self.assertEqual(stats["errors"], 250)
        self.assertEqual(stats["pending"], 250)
        self.assertTrue(any("batch re-check failed" in line for line in logs.output))
        saved = json.loads(state_file.read_text())
        expected_deferred = [str(2254 - i) for i in range(250)]
        self.assertEqual(saved["pending"], expected_deferred)
        self.assertEqual({p["json"]["id"] for p in backend.posts}, {"2004", "2003", "2002", "2001", "2000"})

    def test_concurrent_update_failures_preserve_pending_order_and_stats(self):
        # Backend returns descending IDs: 105, 104, 103, 102, 101.
        records = [make_record(memory_id=101 + i, uid=str(i + 1)) for i in range(5)]
        backend = FakeBackendSession(records)
        state_file = Path(self.temp_dir.name) / "repair-order.json"
        orig_post = backend.post

        # Stagger completion so 102 fails before 104, verifying pending still records ["104", "102"].
        def staggered_post(url, json=None, headers=None, timeout=None):
            mid = str((json or {}).get("id"))
            if mid == "104":
                time.sleep(0.06)
                return FakeResponse(500, {"detail": "transient error"})
            if mid == "102":
                time.sleep(0.01)
                raise RuntimeError("connection reset")
            return orig_post(url, json=json, headers=headers, timeout=timeout)

        backend.post = staggered_post
        with self.assertLogs(worker.logger, level="WARNING"), \
             patch.object(worker, "EMAIL_MEMORY_CONCURRENCY", 4), \
             patch.object(worker, "session", backend), \
             patch.object(worker, "IMAPClient", lambda *a, **k: FakeIMAPClient()), \
             patch.object(worker, "validate_imap_host", lambda host, port: host), \
             patch.object(worker, "ACCOUNTS_PATH", str(self.accounts_path)), \
             patch.object(worker, "AGENTMEMORY_URL", "http://backend.test"), \
             patch.object(worker, "AGENTMEMORY_TOKEN", "tok"):
            stats = worker.backfill_thread_headers(
                apply_changes=True, resume=True, state_file=str(state_file), limit=10,
            )
        self.assertEqual(stats["updated"], 3)
        self.assertEqual(stats["would_update"], 3)
        self.assertEqual(stats["skipped"], 2)
        self.assertEqual(stats["errors"], 2)
        self.assertEqual(stats["pending"], 2)
        saved = json.loads(state_file.read_text())
        self.assertEqual(saved["pending"], ["104", "102"])

    def test_apply_overlaps_backend_updates_and_keeps_imap_on_main_thread(self):
        records = [make_record(memory_id=200 + i, uid=str(i + 1)) for i in range(8)]
        backend = FakeBackendSession(records)
        main_thread_id = threading.get_ident()
        imap_threads = set()
        orig_post = backend.post
        state = {"in_flight": 0, "max_in_flight": 0}
        state_lock = threading.Lock()
        barrier = threading.Barrier(2, timeout=2.0)

        def concurrent_post(url, json=None, headers=None, timeout=None):
            with state_lock:
                state["in_flight"] += 1
                if state["in_flight"] > state["max_in_flight"]:
                    state["max_in_flight"] = state["in_flight"]
            try:
                try:
                    barrier.wait()
                except threading.BrokenBarrierError:
                    pass
                return orig_post(url, json=json, headers=headers, timeout=timeout)
            finally:
                with state_lock:
                    state["in_flight"] -= 1

        class ThreadCheckingIMAP(FakeIMAPClient):
            def select_folder(self, name, readonly=True):
                imap_threads.add(threading.get_ident())
                return super().select_folder(name, readonly=readonly)

            def fetch(self, uids, items):
                imap_threads.add(threading.get_ident())
                return super().fetch(uids, items)

        backend.post = concurrent_post
        with patch.object(worker, "EMAIL_MEMORY_CONCURRENCY", 4), \
             patch.object(worker, "session", backend), \
             patch.object(worker, "IMAPClient", lambda *a, **k: ThreadCheckingIMAP()), \
             patch.object(worker, "validate_imap_host", lambda host, port: host), \
             patch.object(worker, "ACCOUNTS_PATH", str(self.accounts_path)), \
             patch.object(worker, "AGENTMEMORY_URL", "http://backend.test"), \
             patch.object(worker, "AGENTMEMORY_TOKEN", "tok"):
            stats = worker.backfill_thread_headers(apply_changes=True, limit=8)
        self.assertEqual(stats["updated"], 8)
        self.assertGreaterEqual(state["max_in_flight"], 2)
        self.assertEqual(imap_threads, {main_thread_id})

    def _make_legacy_header(self, message_id, subject="Weekly update", sender="sender@example.test"):
        return (
            f"Message-ID: <{message_id}>\r\n"
            f"Subject: {subject}\r\n"
            f"From: {sender}\r\n"
            "To: recipient@example.test\r\n"
            "Date: Thu, 01 Jan 2026 00:00:00 +0000\r\n"
            "In-Reply-To: <parent@example.test>\r\n"
            "References: <root@example.test> <parent@example.test>\r\n"
            "\r\n"
        ).encode("utf-8")

    def _make_reconciling_imap(
        self,
        uid_to_header,
        mid_to_uids,
        *,
        validity=100,
        reject_or=False,
        drop_fetch_uids=None,
        select_validities=None,
        subject_from_to_uids=None,
        oversized_or_uids=None,
    ):
        drop_set = set(drop_fetch_uids or ())
        validity_seq = list(select_validities) if select_validities is not None else None
        sf_map = dict(subject_from_to_uids or {})

        class ReconcilingIMAP(FakeIMAPClient):
            def __init__(self):
                super().__init__(validity=validity)
                self.searches = []

            def select_folder(self, name, readonly=True):
                self.selects.append((name, readonly))
                if validity_seq is not None:
                    val = validity_seq.pop(0) if len(validity_seq) > 1 else validity_seq[0]
                    return {b"UIDVALIDITY": val}
                return {b"UIDVALIDITY": self.validity}

            def search(self, criteria):
                self.searches.append(list(criteria))
                if reject_or and "OR" in criteria:
                    raise worker.IMAPClientError("compound OR unsupported")
                if oversized_or_uids is not None and "OR" in criteria:
                    return list(oversized_or_uids)
                uids = []
                i = 0
                while i < len(criteria):
                    token = criteria[i]
                    if token == "OR":
                        i += 1
                        continue
                    if token == "HEADER" and i + 2 < len(criteria) and criteria[i + 1] == "Message-ID":
                        raw = criteria[i + 2].strip("<>")
                        uids.extend(mid_to_uids.get(raw, []))
                        i += 3
                        continue
                    if (
                        token == "HEADER"
                        and i + 5 < len(criteria)
                        and criteria[i + 1] == "Subject"
                        and criteria[i + 3] == "HEADER"
                        and criteria[i + 4] == "From"
                    ):
                        uids.extend(sf_map.get((criteria[i + 2], criteria[i + 5]), []))
                        i += 6
                        continue
                    i += 1
                return uids

            def fetch(self, uids, items):
                self.fetches.append((list(uids), list(items)))
                return {
                    uid: {
                        b"RFC822.HEADER": uid_to_header[uid],
                        b"INTERNALDATE": "2026-01-01 00:00:00+00:00",
                    }
                    for uid in uids
                    if uid in uid_to_header and uid not in drop_set
                }

        return ReconcilingIMAP()

    def test_legacy_reconciliation_batches_search_fetch_and_select_per_chunk(self):
        records = []
        uid_to_header = {}
        mid_to_uids = {}
        for i in range(1, 51):
            mid = f"legacy-{i}@example.test"
            live_uid = 1000 + i
            records.append(make_record(memory_id=i, uid=str(i), uidvalidity="", message_id=mid))
            uid_to_header[live_uid] = self._make_legacy_header(mid)
            mid_to_uids[mid] = [live_uid]

        imap = self._make_reconciling_imap(uid_to_header, mid_to_uids, validity=100)
        stats, backend, _ = self.run_backfill(records, fake_imap=imap, apply_changes=True, limit=50)

        self.assertEqual(stats["updated"], 50)
        self.assertEqual(stats["skipped"], 0)
        self.assertEqual(stats["errors"], 0)
        self.assertEqual(len(backend.posts), 50)

        total_imap_calls = len(imap.selects) + len(imap.searches) + len(imap.fetches)
        self.assertLessEqual(total_imap_calls, 5)
        self.assertEqual(len(imap.selects), 2)
        self.assertEqual(len(imap.searches), 2)
        self.assertEqual(len(imap.fetches), 1)
        self.assertTrue(all(readonly for _name, readonly in imap.selects))
        for _uids, items in imap.fetches:
            self.assertEqual(items, worker.HEADER_FETCH_ITEMS)
            self.assertNotIn("RFC822", items)
        posted_by_id = {p["json"]["id"]: p["json"]["metadata"] for p in backend.posts}
        self.assertEqual(posted_by_id["1"]["uid"], "1001")
        self.assertEqual(posted_by_id["1"]["uidvalidity"], "100")
        self.assertEqual(posted_by_id["50"]["uid"], "1050")
        self.assertEqual(posted_by_id["50"]["uidvalidity"], "100")

    def test_legacy_reconciliation_falls_back_on_compound_or_error_and_batches_fetch_select(self):
        records = []
        uid_to_header = {}
        mid_to_uids = {}
        for i in range(1, 31):
            mid = f"or-fallback-{i}@example.test"
            live_uid = 2000 + i
            records.append(make_record(memory_id=i, uid=str(i), uidvalidity="", message_id=mid))
            uid_to_header[live_uid] = self._make_legacy_header(mid)
            mid_to_uids[mid] = [live_uid]

        imap = self._make_reconciling_imap(uid_to_header, mid_to_uids, validity=100, reject_or=True)
        stats, backend, _ = self.run_backfill(records, fake_imap=imap, apply_changes=True, limit=30)

        self.assertEqual(stats["updated"], 30)
        self.assertEqual(stats["skipped"], 0)
        self.assertEqual(stats["errors"], 0)
        self.assertEqual(len(backend.posts), 30)
        # 2 failed compound OR searches (25 + 5) + 30 per-candidate searches = 32 searches.
        self.assertEqual(len(imap.searches), 32)
        # Batched FETCH (1 call for 30 UIDs) and SELECT (initial + post-chunk = 2 calls).
        self.assertEqual(len(imap.fetches), 1)
        self.assertEqual(len(imap.selects), 2)

    def test_legacy_reconciliation_isolates_partial_fetch_to_affected_candidate(self):
        state_file = Path(self.temp_dir.name) / "repair-partial-batch.json"
        records = [
            make_record(memory_id=101, uid="1", uidvalidity="", message_id="ok-1@example.test"),
            make_record(memory_id=102, uid="2", uidvalidity="", message_id="bad-2@example.test"),
            make_record(memory_id=103, uid="3", uidvalidity="", message_id="ok-3@example.test"),
        ]
        uid_to_header = {
            301: self._make_legacy_header("ok-1@example.test"),
            302: self._make_legacy_header("bad-2@example.test"),
            303: self._make_legacy_header("ok-3@example.test"),
        }
        mid_to_uids = {
            "ok-1@example.test": [301],
            "bad-2@example.test": [302, 399],  # UID 399 missing from fetch
            "ok-3@example.test": [303],
        }
        imap = self._make_reconciling_imap(
            uid_to_header, mid_to_uids, validity=100, drop_fetch_uids={399},
        )
        stats, backend, _ = self.run_backfill(
            records,
            fake_imap=imap,
            apply_changes=True,
            resume=True,
            state_file=str(state_file),
            limit=10,
        )

        self.assertEqual(stats["updated"], 2)
        self.assertEqual(stats["skipped"], 1)
        self.assertEqual(stats["errors"], 1)
        self.assertEqual({p["json"]["id"] for p in backend.posts}, {"101", "103"})
        saved = json.loads(state_file.read_text())
        self.assertEqual(saved["pending"], ["102"])
        self.assertEqual(saved["attempts"], {"102": 1})

    def test_legacy_reconciliation_isolates_parse_error_to_affected_candidate(self):
        state_file = Path(self.temp_dir.name) / "repair-parse-error.json"
        records = [
            make_record(memory_id=201, uid="1", uidvalidity="", message_id="good-1@example.test"),
            make_record(memory_id=202, uid="2", uidvalidity="", message_id="corrupt-2@example.test"),
        ]
        uid_to_header = {
            401: self._make_legacy_header("good-1@example.test"),
            402: self._make_legacy_header("corrupt-2@example.test"),
        }
        mid_to_uids = {
            "good-1@example.test": [401],
            "corrupt-2@example.test": [402],
        }
        imap = self._make_reconciling_imap(uid_to_header, mid_to_uids, validity=100)
        real_parse = worker.parse_message_headers

        def parse_with_error(uid, msg_data):
            if uid == 402:
                raise ValueError("malformed header")
            return real_parse(uid, msg_data)

        with patch.object(worker, "parse_message_headers", side_effect=parse_with_error):
            stats, backend, _ = self.run_backfill(
                records,
                fake_imap=imap,
                apply_changes=True,
                resume=True,
                state_file=str(state_file),
                limit=10,
            )

        self.assertEqual(stats["updated"], 1)
        self.assertEqual(stats["skipped"], 1)
        self.assertEqual(stats["errors"], 1)
        self.assertEqual([p["json"]["id"] for p in backend.posts], ["201"])
        saved = json.loads(state_file.read_text())
        self.assertEqual(saved["pending"], ["202"])
        self.assertEqual(saved["attempts"], {"202": 1})

    def test_legacy_reconciliation_skips_duplicate_message_id_matches(self):
        records = [
            make_record(memory_id=301, uid="1", uidvalidity="", message_id="unique-1@example.test"),
            make_record(memory_id=302, uid="2", uidvalidity="", message_id="dup-2@example.test"),
        ]
        uid_to_header = {
            501: self._make_legacy_header("unique-1@example.test"),
            502: self._make_legacy_header("dup-2@example.test"),
            503: self._make_legacy_header("dup-2@example.test"),
        }
        mid_to_uids = {
            "unique-1@example.test": [501],
            "dup-2@example.test": [502, 503],
        }
        imap = self._make_reconciling_imap(uid_to_header, mid_to_uids, validity=100)
        stats, backend, _ = self.run_backfill(records, fake_imap=imap, apply_changes=True, limit=10)

        self.assertEqual(stats["updated"], 1)
        self.assertEqual(stats["skipped"], 1)
        self.assertEqual(stats["errors"], 0)
        self.assertEqual([p["json"]["id"] for p in backend.posts], ["301"])

    def test_legacy_reconciliation_defers_chunk_on_uidvalidity_change_without_writes(self):
        state_file = Path(self.temp_dir.name) / "repair-uidvalidity-change.json"
        records = [
            make_record(memory_id=401, uid="1", uidvalidity="", message_id="chg-1@example.test"),
            make_record(memory_id=402, uid="2", uidvalidity="", message_id="chg-2@example.test"),
        ]
        uid_to_header = {
            601: self._make_legacy_header("chg-1@example.test"),
            602: self._make_legacy_header("chg-2@example.test"),
        }
        mid_to_uids = {
            "chg-1@example.test": [601],
            "chg-2@example.test": [602],
        }
        # First select returns 100, post-reconciliation select returns 101.
        imap = self._make_reconciling_imap(
            uid_to_header, mid_to_uids, select_validities=[100, 101],
        )
        stats, backend, _ = self.run_backfill(
            records,
            fake_imap=imap,
            apply_changes=True,
            resume=True,
            state_file=str(state_file),
            limit=10,
        )

        self.assertEqual(stats["updated"], 0)
        self.assertEqual(stats["skipped"], 2)
        self.assertEqual(stats["errors"], 2)
        self.assertEqual(backend.posts, [])
        self.assertEqual(len(imap.selects), 2)
        saved = json.loads(state_file.read_text())
        self.assertEqual(set(saved["pending"]), {"401", "402"})
        self.assertNotIn("attempts", saved)

    def test_legacy_reconciliation_falls_back_when_compound_or_exceeds_250_uids(self):
        records = [
            make_record(memory_id=501, uid="1", uidvalidity="", message_id="cap-1@example.test"),
            make_record(memory_id=502, uid="2", uidvalidity="", message_id="cap-2@example.test"),
        ]
        uid_to_header = {
            701: self._make_legacy_header("cap-1@example.test"),
            702: self._make_legacy_header("cap-2@example.test"),
        }
        mid_to_uids = {
            "cap-1@example.test": [701],
            "cap-2@example.test": [702],
        }
        imap = self._make_reconciling_imap(
            uid_to_header,
            mid_to_uids,
            validity=100,
            oversized_or_uids=list(range(1, 260)),
        )
        stats, backend, _ = self.run_backfill(records, fake_imap=imap, apply_changes=True, limit=10)

        self.assertEqual(stats["updated"], 2)
        self.assertEqual(stats["skipped"], 0)
        self.assertEqual(stats["errors"], 0)
        self.assertEqual(len(imap.searches), 3)  # 1 compound OR (>250) + 2 per-candidate
        self.assertEqual(len(imap.fetches), 1)
        self.assertEqual(len(imap.selects), 2)

    def test_legacy_reconciliation_batches_fetch_across_mixed_message_id_and_fingerprint_candidates(self):
        records = [
            make_record(memory_id=601, uid="1", uidvalidity="", message_id="mix-1@example.test"),
            make_record(memory_id=602, uid="2", uidvalidity="", message_id="mix-2@example.test"),
            make_record(
                memory_id=603,
                uid="3",
                uidvalidity="",
                message_id="",
                subject="Fingerprint subject",
                sender="fp@example.test",
                date="2026-01-01 00:00:00+00:00",
            ),
        ]
        uid_to_header = {
            801: self._make_legacy_header("mix-1@example.test"),
            802: self._make_legacy_header("mix-2@example.test"),
            803: self._make_legacy_header(
                "fp-resolved@example.test",
                subject="Fingerprint subject",
                sender="fp@example.test",
            ),
        }
        mid_to_uids = {
            "mix-1@example.test": [801],
            "mix-2@example.test": [802],
        }
        subject_from_to_uids = {
            ("Fingerprint subject", "fp@example.test"): [803],
        }
        imap = self._make_reconciling_imap(
            uid_to_header,
            mid_to_uids,
            validity=100,
            subject_from_to_uids=subject_from_to_uids,
        )
        stats, backend, _ = self.run_backfill(records, fake_imap=imap, apply_changes=True, limit=10)

        self.assertEqual(stats["updated"], 3)
        self.assertEqual(stats["skipped"], 0)
        self.assertEqual(stats["errors"], 0)
        # 1 compound OR search for 601+602, 1 per-candidate search for 603, 1 shared fetch, 2 selects.
        self.assertEqual(len(imap.searches), 2)
        self.assertEqual(len(imap.fetches), 1)
        self.assertEqual(set(imap.fetches[0][0]), {801, 802, 803})
        self.assertEqual(len(imap.selects), 2)
        posted_by_id = {p["json"]["id"]: p["json"]["metadata"] for p in backend.posts}
        self.assertEqual(posted_by_id["603"]["message_id"], "fp-resolved@example.test")


if __name__ == "__main__":
    unittest.main()
