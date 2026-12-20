import json
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import requests
from requests.adapters import HTTPAdapter

import ingest_emails as worker


def make_email_bytes(uid, message_id=None, subject=None, body=None):
    msg_id = message_id if message_id is not None else f"<msg-{uid}@example.test>"
    subj = subject if subject is not None else f"Email {uid}"
    body_text = body if body is not None else f"Body for email {uid}"
    header = (
        f"Message-ID: {msg_id}\r\n"
        f"Subject: {subj}\r\n"
        "From: sender@example.test\r\n"
        "To: recipient@example.test\r\n"
        "Date: Thu, 01 Jan 2026 00:00:00 +0000\r\n\r\n"
    ).encode("utf-8")
    full = header + f"Content-Type: text/plain\r\n\r\n{body_text}\r\n".encode("utf-8")
    return header, full


class FakeResponse:
    def __init__(self, status_code=200, payload=None):
        self.status_code = status_code
        self._payload = payload if payload is not None else {}
        self.text = json.dumps(self._payload)

    def json(self):
        return self._payload


class ThreadCheckingFakeIMAPClient:
    """Fake IMAPClient that asserts all IMAP calls happen on the creating (main) thread."""

    def __init__(self, folders, messages_by_folder, uidvalidities=None):
        self.folders = folders
        self.messages_by_folder = messages_by_folder
        self.uidvalidities = uidvalidities or {}
        self.current_folder = None
        self.owner_thread_id = threading.get_ident()
        self.imap_thread_ids = set()
        self.header_fetches = []
        self.full_fetches = []

    def _record_thread(self):
        tid = threading.get_ident()
        self.imap_thread_ids.add(tid)
        if tid != self.owner_thread_id:
            raise AssertionError(
                f"IMAPClient called from worker thread {tid} instead of main thread {self.owner_thread_id}"
            )

    def __enter__(self):
        self._record_thread()
        return self

    def __exit__(self, *_args):
        self._record_thread()
        return False

    def login(self, _user, _password):
        self._record_thread()
        return None

    def list_folders(self):
        self._record_thread()
        return [(flags, b"/", name) for name, flags in self.folders]

    def select_folder(self, name, readonly=True):
        self._record_thread()
        self.current_folder = name
        return {b"UIDVALIDITY": self.uidvalidities.get(name, 1)}

    def search(self, _criteria):
        self._record_thread()
        return sorted(self.messages_by_folder.get(self.current_folder, {}).keys())

    def fetch(self, uids, items):
        self._record_thread()
        folder_msgs = self.messages_by_folder.get(self.current_folder, {})
        if items == worker.HEADER_FETCH_ITEMS:
            self.header_fetches.append((self.current_folder, list(uids)))
            return {
                uid: {
                    b"RFC822.HEADER": folder_msgs[uid][0],
                    b"INTERNALDATE": "2026-01-01 00:00:00+00:00",
                }
                for uid in uids
                if uid in folder_msgs
            }
        self.full_fetches.append((self.current_folder, list(uids), list(items)))
        return {
            uid: {
                b"RFC822": folder_msgs[uid][1],
                b"INTERNALDATE": "2026-01-01 00:00:00+00:00",
            }
            for uid in uids
            if uid in folder_msgs
        }


class ConcurrentMemoryWriteTests(unittest.TestCase):
    def setUp(self):
        temp_dir = self.enterContext(tempfile.TemporaryDirectory())
        self.temp_dir = Path(temp_dir)
        self.enterContext(patch.object(worker, "DEAD_LETTER_PATH", str(self.temp_dir / "dead-letter.json")))
        self.enterContext(patch.object(worker, "validate_imap_host", side_effect=lambda h, p: h))
        self.enterContext(patch.object(worker, "_shutdown_requested", False))

    def test_default_concurrency_and_session_http_adapter_pool_sizing(self):
        self.assertEqual(worker.EMAIL_MEMORY_CONCURRENCY, 8)
        for scheme in ("http://example.test", "https://example.test"):
            adapter = worker.session.get_adapter(scheme)
            self.assertIsInstance(adapter, HTTPAdapter)
            self.assertGreaterEqual(adapter._pool_connections, max(10, worker.EMAIL_MEMORY_CONCURRENCY))
            self.assertGreaterEqual(adapter._pool_maxsize, max(10, worker.EMAIL_MEMORY_CONCURRENCY))

        custom_session = requests.Session()
        worker._configure_session_pool(custom_session, 16)
        for scheme in ("http://example.test", "https://example.test"):
            adapter = custom_session.get_adapter(scheme)
            self.assertEqual(adapter._pool_connections, 16)
            self.assertEqual(adapter._pool_maxsize, 16)

        small_session = requests.Session()
        worker._configure_session_pool(small_session, 4)
        for scheme in ("http://example.test", "https://example.test"):
            adapter = small_session.get_adapter(scheme)
            self.assertEqual(adapter._pool_connections, 10)
            self.assertEqual(adapter._pool_maxsize, 10)

    def test_60_normal_emails_20ms_latency_under_250ms_with_max_in_flight_8(self):
        messages = {uid: make_email_bytes(uid) for uid in range(1, 61)}
        fake_client = ThreadCheckingFakeIMAPClient(
            [("INBOX", [b"\\Inbox"])],
            {"INBOX": messages},
        )
        lock = threading.Lock()
        in_flight = 0
        max_in_flight = 0
        seen_uids = []

        class LatencySession:
            def post(self, url, json=None, timeout=None, headers=None):
                nonlocal in_flight, max_in_flight
                with lock:
                    in_flight += 1
                    if in_flight > max_in_flight:
                        max_in_flight = in_flight
                try:
                    time.sleep(0.02)
                    uid = int(json["metadata"]["uid"])
                    with lock:
                        seen_uids.append(uid)
                    return FakeResponse(200, {"memory": {"id": uid}})
                finally:
                    with lock:
                        in_flight -= 1

        state_path = self.temp_dir / "state.json"
        statuses = []
        with patch.object(worker, "IMAPClient", return_value=fake_client), \
             patch.object(worker, "STATE_PATH", str(state_path)), \
             patch.object(worker, "session", LatencySession()), \
             patch.object(worker, "save_status", side_effect=statuses.append):
            started = time.perf_counter()
            ok = worker.process_account(
                {"name": "bench", "host": "imap.example.test", "user": "u", "password": "p"},
                {"batch_size": 200, "attachment_text_limit": 50000, "content_limit": 100000},
            )
            elapsed_ms = (time.perf_counter() - started) * 1000.0

        self.assertTrue(ok)
        self.assertEqual(max_in_flight, 8)
        self.assertLess(elapsed_ms, 250.0, f"60 normal emails took {elapsed_ms:.1f} ms (expected < 250 ms)")
        self.assertEqual(sorted(seen_uids), list(range(1, 61)))
        saved_state = json.loads(state_path.read_text(encoding="utf-8"))
        self.assertEqual(saved_state["bench"]["INBOX"], {"uid": 60, "uidvalidity": "1"})
        self.assertEqual(statuses[-1]["status"], "idle")
        self.assertEqual(statuses[-1]["items_processed"], 60)
        self.assertEqual(fake_client.imap_thread_ids, {threading.get_ident()})

    def test_60_quarantine_emails_20ms_latency_under_250ms_with_max_in_flight_8(self):
        messages = {uid: make_email_bytes(uid) for uid in range(1, 61)}
        fake_client = ThreadCheckingFakeIMAPClient(
            [("Spam", [b"\\Junk"])],
            {"Spam": messages},
        )
        lock = threading.Lock()
        in_flight = 0
        max_in_flight = 0
        deleted_uids = []

        class LatencySession:
            def post(self, url, json=None, timeout=None, headers=None):
                nonlocal in_flight, max_in_flight
                self.assert_delete = url.endswith("/delete-email")
                with lock:
                    in_flight += 1
                    if in_flight > max_in_flight:
                        max_in_flight = in_flight
                try:
                    time.sleep(0.02)
                    uid = int(json["uid"])
                    with lock:
                        deleted_uids.append(uid)
                    return FakeResponse(200, {"deleted": 1})
                finally:
                    with lock:
                        in_flight -= 1

        state_path = self.temp_dir / "state.json"
        statuses = []
        with patch.object(worker, "IMAPClient", return_value=fake_client), \
             patch.object(worker, "STATE_PATH", str(state_path)), \
             patch.object(worker, "session", LatencySession()), \
             patch.object(worker, "save_status", side_effect=statuses.append):
            started = time.perf_counter()
            ok = worker.process_account(
                {"name": "bench", "host": "imap.example.test", "user": "u", "password": "p"},
                {"batch_size": 200, "attachment_text_limit": 50000, "content_limit": 100000},
            )
            elapsed_ms = (time.perf_counter() - started) * 1000.0

        self.assertTrue(ok)
        self.assertEqual(max_in_flight, 8)
        self.assertLess(elapsed_ms, 250.0, f"60 quarantine emails took {elapsed_ms:.1f} ms (expected < 250 ms)")
        self.assertEqual(sorted(deleted_uids), list(range(1, 61)))
        saved_state = json.loads(state_path.read_text(encoding="utf-8"))
        self.assertEqual(saved_state["bench"]["Spam"], {"uid": 60, "uidvalidity": "1"})
        self.assertEqual(statuses[-1]["status"], "idle")
        self.assertEqual(statuses[-1]["items_processed"], 60)

    def test_regression_multi_message_batch_overlaps_writes_with_max_in_flight_gt_1(self):
        messages = {uid: make_email_bytes(uid) for uid in range(1, 13)}
        fake_client = ThreadCheckingFakeIMAPClient(
            [("INBOX", [b"\\Inbox"])],
            {"INBOX": messages},
        )
        lock = threading.Lock()
        in_flight = 0
        max_in_flight = 0

        def slow_push(data):
            nonlocal in_flight, max_in_flight
            with lock:
                in_flight += 1
                max_in_flight = max(max_in_flight, in_flight)
            try:
                time.sleep(0.015)
                return worker.PushResult(worker.PUSH_OK, str(data["uid"]), None)
            finally:
                with lock:
                    in_flight -= 1

        state_path = self.temp_dir / "state.json"
        with patch.object(worker, "IMAPClient", return_value=fake_client), \
             patch.object(worker, "STATE_PATH", str(state_path)), \
             patch.object(worker, "push_to_memory", side_effect=slow_push), \
             patch.object(worker, "save_status"):
            self.assertTrue(worker.process_account(
                {"name": "acct", "host": "imap.example.test", "user": "u", "password": "p"},
                {"batch_size": 200, "attachment_text_limit": 50000, "content_limit": 100000},
            ))

        self.assertGreater(max_in_flight, 1)
        self.assertLessEqual(max_in_flight, worker.EMAIL_MEMORY_CONCURRENCY)

    def test_concurrency_1_reproduces_exact_sequential_execution_order(self):
        spam_msgs = {uid: make_email_bytes(uid, message_id=f"<spam-{uid}@example.test>") for uid in range(1, 6)}
        inbox_msgs = {uid: make_email_bytes(uid, message_id=f"<inbox-{uid}@example.test>") for uid in range(1, 6)}
        fake_client = ThreadCheckingFakeIMAPClient(
            [("Spam", [b"\\Junk"]), ("INBOX", [b"\\Inbox"])],
            {"Spam": spam_msgs, "INBOX": inbox_msgs},
        )
        events = []
        in_flight = 0
        max_in_flight = 0
        lock = threading.Lock()

        def tracked_delete(data):
            nonlocal in_flight, max_in_flight
            with lock:
                in_flight += 1
                max_in_flight = max(max_in_flight, in_flight)
            try:
                time.sleep(0.005)
                events.append(("delete", data["uid"]))
                return worker.PushResult(worker.PUSH_OK, None, None)
            finally:
                with lock:
                    in_flight -= 1

        def tracked_push(data):
            nonlocal in_flight, max_in_flight
            with lock:
                in_flight += 1
                max_in_flight = max(max_in_flight, in_flight)
            try:
                time.sleep(0.005)
                events.append(("push", data["uid"]))
                return worker.PushResult(worker.PUSH_OK, str(data["uid"]), None)
            finally:
                with lock:
                    in_flight -= 1

        state_path = self.temp_dir / "state.json"
        with patch.object(worker, "EMAIL_MEMORY_CONCURRENCY", 1), \
             patch.object(worker, "IMAPClient", return_value=fake_client), \
             patch.object(worker, "STATE_PATH", str(state_path)), \
             patch.object(worker, "delete_from_memory", side_effect=tracked_delete), \
             patch.object(worker, "push_to_memory", side_effect=tracked_push), \
             patch.object(worker, "save_status"):
            self.assertTrue(worker.process_account(
                {"name": "acct", "host": "imap.example.test", "user": "u", "password": "p"},
                {"batch_size": 200, "attachment_text_limit": 50000, "content_limit": 100000},
            ))

        self.assertEqual(max_in_flight, 1)
        self.assertEqual(
            events,
            [("delete", u) for u in range(1, 6)] + [("push", u) for u in range(1, 6)],
        )

    def test_ordered_cursor_stops_before_transient_failure_when_later_in_flight_uids_succeed(self):
        for phase in ("normal", "quarantine"):
            with self.subTest(phase=phase):
                folder_name = "INBOX" if phase == "normal" else "Spam"
                folder_flags = [b"\\Inbox"] if phase == "normal" else [b"\\Junk"]
                messages = {uid: make_email_bytes(uid) for uid in range(1, 13)}
                fake_client = ThreadCheckingFakeIMAPClient(
                    [(folder_name, folder_flags)],
                    {folder_name: messages},
                )
                later_succeeded = threading.Event()
                lock = threading.Lock()
                succeeded_uids = set()
                fail_uid3 = True

                class FlakySession:
                    def post(self, url, json=None, timeout=None, headers=None):
                        uid = int(json["uid"]) if phase == "quarantine" else int(json["metadata"]["uid"])
                        if uid == 3 and fail_uid3:
                            # Wait until at least one later in-flight UID succeeds before failing UID 3.
                            later_succeeded.wait(timeout=2.0)
                            return FakeResponse(503, {"detail": "backend restarting"})
                        with lock:
                            succeeded_uids.add(uid)
                        if uid > 3:
                            later_succeeded.set()
                        return FakeResponse(200, {"memory": {"id": uid}} if phase == "normal" else {"deleted": 1})

                state_path = self.temp_dir / f"state-{phase}.json"
                dl_path = self.temp_dir / f"dl-{phase}.json"
                statuses = []

                with patch.object(worker, "IMAPClient", return_value=fake_client), \
                     patch.object(worker, "STATE_PATH", str(state_path)), \
                     patch.object(worker, "DEAD_LETTER_PATH", str(dl_path)), \
                     patch.object(worker, "session", FlakySession()), \
                     patch.object(worker, "save_status", side_effect=statuses.append):
                    # Cycle 1: UID 3 fails transiently while later UIDs (4..8) succeed in-flight.
                    self.assertTrue(worker.process_account(
                        {"name": "acct", "host": "imap.example.test", "user": "u", "password": "p"},
                        {"batch_size": 200, "attachment_text_limit": 50000, "content_limit": 100000},
                    ))

                self.assertTrue(later_succeeded.is_set(), "Expected later in-flight UID to succeed concurrently")
                self.assertTrue(any(u > 3 for u in succeeded_uids))
                saved_state = json.loads(state_path.read_text(encoding="utf-8"))
                self.assertEqual(saved_state["acct"][folder_name], {"uid": 2, "uidvalidity": "1"})
                self.assertEqual(statuses[-1]["status"], "deferred")
                self.assertFalse(dl_path.exists())

                # Cycle 2: backend recovers; UIDs 3..12 complete safely via backend idempotency.
                fail_uid3 = False
                with patch.object(worker, "IMAPClient", return_value=fake_client), \
                     patch.object(worker, "STATE_PATH", str(state_path)), \
                     patch.object(worker, "DEAD_LETTER_PATH", str(dl_path)), \
                     patch.object(worker, "session", FlakySession()), \
                     patch.object(worker, "save_status", side_effect=statuses.append):
                    self.assertTrue(worker.process_account(
                        {"name": "acct", "host": "imap.example.test", "user": "u", "password": "p"},
                        {"batch_size": 200, "attachment_text_limit": 50000, "content_limit": 100000},
                    ))

                saved_state = json.loads(state_path.read_text(encoding="utf-8"))
                self.assertEqual(saved_state["acct"][folder_name], {"uid": 12, "uidvalidity": "1"})
                self.assertEqual(statuses[-1]["status"], "idle")

    def test_permanent_4xx_dead_letters_before_cursor_and_does_not_block_subsequent_uids(self):
        messages = {uid: make_email_bytes(uid) for uid in range(1, 11)}
        fake_client = ThreadCheckingFakeIMAPClient(
            [("INBOX", [b"\\Inbox"])],
            {"INBOX": messages},
            {"INBOX": 55},
        )
        state_path = self.temp_dir / "state-perm.json"
        dl_path = self.temp_dir / "dl-perm.json"
        events = []
        real_save_dl = worker.save_dead_letters
        real_save_state = worker.save_state

        def tracked_save_dl(ledger, path=None):
            real_save_dl(ledger, path=path)
            events.append(("dead_letter", sorted(int(u) for u in ledger["accounts"]["acct"]["INBOX"]["55"].keys())))

        def tracked_save_state(state):
            cursor_uid = state["acct"]["INBOX"]["uid"]
            if cursor_uid >= 4:
                self.assertTrue(dl_path.exists())
                persisted = json.loads(dl_path.read_text(encoding="utf-8"))
                self.assertIn("4", persisted["accounts"]["acct"]["INBOX"]["55"])
            real_save_state(state)
            events.append(("cursor", cursor_uid))

        class PermanentErrorSession:
            def post(self, url, json=None, timeout=None, headers=None):
                uid = int(json["metadata"]["uid"])
                if uid == 4:
                    time.sleep(0.015)
                    return FakeResponse(422, {"detail": "invalid content"})
                time.sleep(0.005)
                return FakeResponse(200, {"memory": {"id": uid}})

        statuses = []
        with patch.object(worker, "IMAPClient", return_value=fake_client), \
             patch.object(worker, "STATE_PATH", str(state_path)), \
             patch.object(worker, "DEAD_LETTER_PATH", str(dl_path)), \
             patch.object(worker, "STATE_FLUSH_INTERVAL", 1), \
             patch.object(worker, "session", PermanentErrorSession()), \
             patch.object(worker, "save_dead_letters", side_effect=tracked_save_dl), \
             patch.object(worker, "save_state", side_effect=tracked_save_state), \
             patch.object(worker, "save_status", side_effect=statuses.append):
            self.assertTrue(worker.process_account(
                {"name": "acct", "host": "imap.example.test", "user": "u", "password": "p"},
                {"batch_size": 200, "attachment_text_limit": 50000, "content_limit": 100000},
            ))

        self.assertLess(events.index(("dead_letter", [4])), events.index(("cursor", 4)))
        saved_state = json.loads(state_path.read_text(encoding="utf-8"))
        self.assertEqual(saved_state["acct"]["INBOX"], {"uid": 10, "uidvalidity": "55"})
        self.assertEqual(statuses[-1]["status"], "idle")
        self.assertEqual(statuses[-1]["items_processed"], 9)
        self.assertEqual(statuses[-1]["details"]["dead_letter_count"], 1)

    def test_quarantine_deletes_complete_before_any_normal_push_starts_under_concurrency(self):
        spam_msgs = {
            uid: make_email_bytes(uid, message_id=f"<shared-{uid}@example.test>" if uid <= 3 else f"<spam-{uid}@example.test>")
            for uid in range(1, 11)
        }
        inbox_msgs = {
            uid: make_email_bytes(uid, message_id=f"<shared-{uid}@example.test>" if uid <= 3 else f"<inbox-{uid}@example.test>")
            for uid in range(1, 11)
        }
        fake_client = ThreadCheckingFakeIMAPClient(
            [("INBOX", [b"\\Inbox"]), ("Spam", [b"\\Junk"])],
            {"INBOX": inbox_msgs, "Spam": spam_msgs},
        )
        lock = threading.Lock()
        delete_end_times = []
        push_start_times = []
        pushed_message_ids = []

        class OrderingSession:
            def post(self, url, json=None, timeout=None, headers=None):
                if url.endswith("/delete-email"):
                    time.sleep(0.01)
                    with lock:
                        delete_end_times.append(time.perf_counter())
                    return FakeResponse(200, {"deleted": 1})
                with lock:
                    push_start_times.append(time.perf_counter())
                    pushed_message_ids.append(json["metadata"]["message_id"])
                time.sleep(0.005)
                return FakeResponse(200, {"memory": {"id": int(json["metadata"]["uid"])}})

        state_path = self.temp_dir / "state-order.json"
        statuses = []
        with patch.object(worker, "IMAPClient", return_value=fake_client), \
             patch.object(worker, "STATE_PATH", str(state_path)), \
             patch.object(worker, "session", OrderingSession()), \
             patch.object(worker, "save_status", side_effect=statuses.append):
            self.assertTrue(worker.process_account(
                {"name": "acct", "host": "imap.example.test", "user": "u", "password": "p"},
                {"batch_size": 200, "attachment_text_limit": 50000, "content_limit": 100000},
            ))

        self.assertEqual(len(delete_end_times), 10)
        self.assertEqual(len(push_start_times), 7)
        self.assertLessEqual(max(delete_end_times), min(push_start_times))
        for shared_uid in (1, 2, 3):
            self.assertNotIn(f"shared-{shared_uid}@example.test", pushed_message_ids)
        self.assertEqual(statuses[-1]["details"]["deduplicated"], 3)

    def test_intra_phase_duplicate_message_ids_do_not_trigger_redundant_concurrent_calls(self):
        spam_msgs = {
            1: make_email_bytes(1, message_id="<dup-spam@example.test>"),
            2: make_email_bytes(2, message_id="<dup-spam@example.test>"),
            3: make_email_bytes(3, message_id="<unique-spam@example.test>"),
            4: make_email_bytes(4, message_id="<dup-spam@example.test>"),
        }
        inbox_msgs = {
            1: make_email_bytes(1, message_id="<dup-inbox@example.test>"),
            2: make_email_bytes(2, message_id="<unique-inbox@example.test>"),
            3: make_email_bytes(3, message_id="<dup-inbox@example.test>"),
            4: make_email_bytes(4, message_id="<dup-inbox@example.test>"),
        }
        fake_client = ThreadCheckingFakeIMAPClient(
            [("Spam", [b"\\Junk"]), ("INBOX", [b"\\Inbox"])],
            {"Spam": spam_msgs, "INBOX": inbox_msgs},
        )
        lock = threading.Lock()
        delete_mids = []
        push_mids = []

        class CountingSession:
            def post(self, url, json=None, timeout=None, headers=None):
                time.sleep(0.01)
                if url.endswith("/delete-email"):
                    with lock:
                        delete_mids.append(json["message_id"])
                    return FakeResponse(200, {"deleted": 1})
                with lock:
                    push_mids.append(json["metadata"]["message_id"])
                return FakeResponse(200, {"memory": {"id": int(json["metadata"]["uid"])}})

        state_path = self.temp_dir / "state-dedupe.json"
        statuses = []
        with patch.object(worker, "IMAPClient", return_value=fake_client), \
             patch.object(worker, "STATE_PATH", str(state_path)), \
             patch.object(worker, "session", CountingSession()), \
             patch.object(worker, "save_status", side_effect=statuses.append):
            self.assertTrue(worker.process_account(
                {"name": "acct", "host": "imap.example.test", "user": "u", "password": "p"},
                {"batch_size": 200, "attachment_text_limit": 50000, "content_limit": 100000},
            ))

        self.assertEqual(sorted(delete_mids), ["dup-spam@example.test", "unique-spam@example.test"])
        self.assertEqual(sorted(push_mids), ["dup-inbox@example.test", "unique-inbox@example.test"])
        saved_state = json.loads(state_path.read_text(encoding="utf-8"))
        self.assertEqual(saved_state["acct"]["Spam"], {"uid": 4, "uidvalidity": "1"})
        self.assertEqual(saved_state["acct"]["INBOX"], {"uid": 4, "uidvalidity": "1"})
        self.assertEqual(statuses[-1]["details"]["deduplicated"], 4)

    def test_shutdown_requested_stops_submissions_drains_active_futures_and_flushes_prefix(self):
        messages = {uid: make_email_bytes(uid) for uid in range(1, 21)}
        fake_client = ThreadCheckingFakeIMAPClient(
            [("INBOX", [b"\\Inbox"])],
            {"INBOX": messages},
        )
        lock = threading.Lock()
        started_uids = []
        finished_uids = []
        in_flight = 0

        class ShutdownSession:
            def post(self, url, json=None, timeout=None, headers=None):
                nonlocal in_flight
                uid = int(json["metadata"]["uid"])
                with lock:
                    in_flight += 1
                    started_uids.append(uid)
                    if len(started_uids) >= 4:
                        worker._shutdown_requested = True
                try:
                    time.sleep(0.02)
                    with lock:
                        finished_uids.append(uid)
                    return FakeResponse(200, {"memory": {"id": uid}})
                finally:
                    with lock:
                        in_flight -= 1

        state_path = self.temp_dir / "state-shutdown.json"
        with patch.object(worker, "IMAPClient", return_value=fake_client), \
             patch.object(worker, "STATE_PATH", str(state_path)), \
             patch.object(worker, "session", ShutdownSession()), \
             patch.object(worker, "save_status"):
            ok = worker.process_account(
                {"name": "acct", "host": "imap.example.test", "user": "u", "password": "p"},
                {"batch_size": 200, "attachment_text_limit": 50000, "content_limit": 100000},
            )

        self.assertTrue(ok)
        self.assertEqual(in_flight, 0, "All active futures must be drained before process_account returns")
        self.assertEqual(sorted(started_uids), sorted(finished_uids))
        self.assertLess(len(started_uids), 20, "Shutdown must stop submitting new tasks")
        saved_state = json.loads(state_path.read_text(encoding="utf-8"))
        # Cursor must equal the exact contiguous completed prefix flushed to disk.
        self.assertEqual(saved_state["acct"]["INBOX"], {"uid": max(finished_uids), "uidvalidity": "1"})

    def test_sequential_duplicate_fallback_fetches_and_pushes_after_permanent_failure(self):
        messages = {
            100: make_email_bytes(100, message_id="<dup@example.test>", body="first copy"),
            101: make_email_bytes(101, message_id="<dup@example.test>", body="second copy"),
            102: make_email_bytes(102, message_id="<other@example.test>", body="third email"),
        }
        fake_client = ThreadCheckingFakeIMAPClient(
            [("INBOX", [b"\\Inbox"])],
            {"INBOX": messages},
        )
        pushed_uids = []

        class SequentialFallbackSession:
            def post(self, url, json=None, timeout=None, headers=None):
                uid = int(json["metadata"]["uid"])
                pushed_uids.append(uid)
                if uid == 100:
                    return FakeResponse(422, {"detail": "unprocessable payload"})
                return FakeResponse(200, {"memory": {"id": uid}})

        state_path = self.temp_dir / "state-seq-dup-fallback.json"
        statuses = []
        with patch.object(worker, "EMAIL_MEMORY_CONCURRENCY", 1), \
             patch.object(worker, "IMAPClient", return_value=fake_client), \
             patch.object(worker, "STATE_PATH", str(state_path)), \
             patch.object(worker, "session", SequentialFallbackSession()), \
             patch.object(worker, "save_status", side_effect=statuses.append):
            ok = worker.process_account(
                {"name": "acct", "host": "imap.example.test", "user": "u", "password": "p"},
                {"batch_size": 200, "attachment_text_limit": 50000, "content_limit": 100000},
            )

        self.assertTrue(ok)
        self.assertEqual(pushed_uids, [100, 101, 102])
        self.assertTrue(any(101 in uids for _, uids, _ in fake_client.full_fetches))
        saved_state = json.loads(state_path.read_text(encoding="utf-8"))
        self.assertEqual(saved_state["acct"]["INBOX"], {"uid": 102, "uidvalidity": "1"})
        self.assertEqual(statuses[-1]["status"], "idle")
        self.assertEqual(statuses[-1]["items_processed"], 2)
        self.assertEqual(statuses[-1]["details"]["dead_letter_count"], 1)
        self.assertEqual(fake_client.imap_thread_ids, {threading.get_ident()})

    def test_sequential_duplicate_fallback_blocks_folder_on_error_and_propagates_dead_letter_error(self):
        messages = {
            100: make_email_bytes(100, message_id="<dup@example.test>"),
            101: make_email_bytes(101, message_id="<dup@example.test>"),
            102: make_email_bytes(102, message_id="<other@example.test>"),
        }

        with self.subTest("unexpected exception blocks folder at failing duplicate UID"):
            class FailingFallbackIMAPClient(ThreadCheckingFakeIMAPClient):
                def fetch(self, uids, items):
                    if items == worker.BODY_FETCH_ITEMS and 101 in uids:
                        raise RuntimeError("imap fetch failure on fallback")
                    return super().fetch(uids, items)

            fake_client = FailingFallbackIMAPClient(
                [("INBOX", [b"\\Inbox"])],
                {"INBOX": messages},
            )
            pushed_uids = []

            class PermFailFirstSession:
                def post(self, url, json=None, timeout=None, headers=None):
                    uid = int(json["metadata"]["uid"])
                    pushed_uids.append(uid)
                    if uid == 100:
                        return FakeResponse(422, {"detail": "bad first copy"})
                    return FakeResponse(200, {"memory": {"id": uid}})

            state_path = self.temp_dir / "state-seq-dup-block.json"
            statuses = []
            with patch.object(worker, "EMAIL_MEMORY_CONCURRENCY", 1), \
                 patch.object(worker, "IMAPClient", return_value=fake_client), \
                 patch.object(worker, "STATE_PATH", str(state_path)), \
                 patch.object(worker, "session", PermFailFirstSession()), \
                 patch.object(worker, "save_status", side_effect=statuses.append):
                ok = worker.process_account(
                    {"name": "acct", "host": "imap.example.test", "user": "u", "password": "p"},
                    {"batch_size": 200, "attachment_text_limit": 50000, "content_limit": 100000},
                )

            self.assertTrue(ok)
            self.assertEqual(pushed_uids, [100])
            saved_state = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(saved_state["acct"]["INBOX"], {"uid": 100, "uidvalidity": "1"})
            self.assertEqual(statuses[-1]["status"], "deferred")

        with self.subTest("DeadLetterLedgerError propagates instead of blocking folder"):
            fake_client = ThreadCheckingFakeIMAPClient(
                [("INBOX", [b"\\Inbox"])],
                {"INBOX": messages},
            )
            record_calls = 0
            original_record = worker.record_dead_letter

            def failing_second_dead_letter(*args, **kwargs):
                nonlocal record_calls
                record_calls += 1
                if record_calls == 2:
                    raise worker.DeadLetterLedgerError("ledger write failed")
                return original_record(*args, **kwargs)

            class PermFailBothCopiesSession:
                def post(self, url, json=None, timeout=None, headers=None):
                    uid = int(json["metadata"]["uid"])
                    if uid in (100, 101):
                        return FakeResponse(422, {"detail": "unprocessable"})
                    return FakeResponse(200, {"memory": {"id": uid}})

            state_path = self.temp_dir / "state-seq-dup-dlq-err.json"
            statuses = []
            with patch.object(worker, "EMAIL_MEMORY_CONCURRENCY", 1), \
                 patch.object(worker, "IMAPClient", return_value=fake_client), \
                 patch.object(worker, "STATE_PATH", str(state_path)), \
                 patch.object(worker, "session", PermFailBothCopiesSession()), \
                 patch.object(worker, "record_dead_letter", side_effect=failing_second_dead_letter), \
                 patch.object(worker, "save_status", side_effect=statuses.append):
                ok = worker.process_account(
                    {"name": "acct", "host": "imap.example.test", "user": "u", "password": "p"},
                    {"batch_size": 200, "attachment_text_limit": 50000, "content_limit": 100000},
                )

            self.assertFalse(ok)
            self.assertEqual(statuses[-1]["status"], "error")
            saved_state = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(saved_state["acct"]["INBOX"], {"uid": 100, "uidvalidity": "1"})

    def test_concurrent_normal_chunk_halts_on_unresolved_duplicate_when_later_uid_hits_transient_error(self):
        inbox_msgs = {
            100: make_email_bytes(100, message_id="<dup@example.test>"),
            101: make_email_bytes(101, message_id="<dup@example.test>"),
            102: make_email_bytes(102, message_id="<ok@example.test>"),
            103: make_email_bytes(103, message_id="<transient@example.test>"),
        }
        archive_msgs = {
            200: make_email_bytes(200, message_id="<archive@example.test>"),
        }
        fake_client = ThreadCheckingFakeIMAPClient(
            [("INBOX", [b"\\Inbox"]), ("Archive", [])],
            {"INBOX": inbox_msgs, "Archive": archive_msgs},
        )
        ok_102_done = threading.Event()
        transient_103_started = threading.Event()
        lock = threading.Lock()
        pushed_uids = []

        class ConcurrentTransientSession:
            def post(self, url, json=None, timeout=None, headers=None):
                uid = int(json["metadata"]["uid"])
                with lock:
                    pushed_uids.append(uid)
                if uid == 102:
                    ok_102_done.set()
                    return FakeResponse(200, {"memory": {"id": uid}})
                if uid == 103:
                    transient_103_started.set()
                    return FakeResponse(503, {"detail": "backend overloaded"})
                if uid == 100:
                    ok_102_done.wait(timeout=2.0)
                    transient_103_started.wait(timeout=2.0)
                    time.sleep(0.02)
                    return FakeResponse(422, {"detail": "invalid email"})
                return FakeResponse(200, {"memory": {"id": uid}})

        state_path = self.temp_dir / "state-conc-dup-transient.json"
        statuses = []
        with patch.object(worker, "EMAIL_MEMORY_CONCURRENCY", 4), \
             patch.object(worker, "IMAPClient", return_value=fake_client), \
             patch.object(worker, "STATE_PATH", str(state_path)), \
             patch.object(worker, "session", ConcurrentTransientSession()), \
             patch.object(worker, "save_status", side_effect=statuses.append):
            ok = worker.process_account(
                {"name": "acct", "host": "imap.example.test", "user": "u", "password": "p"},
                {"batch_size": 200, "attachment_text_limit": 50000, "content_limit": 100000},
            )

        self.assertTrue(ok)
        self.assertNotIn(101, pushed_uids)
        self.assertNotIn(200, pushed_uids)
        saved_state = json.loads(state_path.read_text(encoding="utf-8"))
        self.assertEqual(saved_state["acct"]["INBOX"], {"uid": 100, "uidvalidity": "1"})
        self.assertNotIn("Archive", saved_state["acct"])
        self.assertEqual(statuses[-1]["status"], "deferred")

    def test_concurrent_normal_chunk_halts_on_unresolved_duplicate_when_shutdown_requested(self):
        inbox_msgs = {
            100: make_email_bytes(100, message_id="<dup@example.test>"),
            101: make_email_bytes(101, message_id="<dup@example.test>"),
            102: make_email_bytes(102, message_id="<ok@example.test>"),
        }
        fake_client = ThreadCheckingFakeIMAPClient(
            [("INBOX", [b"\\Inbox"])],
            {"INBOX": inbox_msgs},
        )
        ok_102_done = threading.Event()
        lock = threading.Lock()
        pushed_uids = []

        class ConcurrentShutdownDupSession:
            def post(self, url, json=None, timeout=None, headers=None):
                uid = int(json["metadata"]["uid"])
                with lock:
                    pushed_uids.append(uid)
                if uid == 102:
                    ok_102_done.set()
                    return FakeResponse(200, {"memory": {"id": uid}})
                if uid == 100:
                    ok_102_done.wait(timeout=2.0)
                    worker._shutdown_requested = True
                    return FakeResponse(422, {"detail": "invalid email"})
                return FakeResponse(200, {"memory": {"id": uid}})

        state_path = self.temp_dir / "state-conc-dup-shutdown.json"
        with patch.object(worker, "EMAIL_MEMORY_CONCURRENCY", 4), \
             patch.object(worker, "IMAPClient", return_value=fake_client), \
             patch.object(worker, "STATE_PATH", str(state_path)), \
             patch.object(worker, "session", ConcurrentShutdownDupSession()), \
             patch.object(worker, "save_status"):
            ok = worker.process_account(
                {"name": "acct", "host": "imap.example.test", "user": "u", "password": "p"},
                {"batch_size": 200, "attachment_text_limit": 50000, "content_limit": 100000},
            )

        self.assertTrue(ok)
        self.assertNotIn(101, pushed_uids)
        saved_state = json.loads(state_path.read_text(encoding="utf-8"))
        self.assertEqual(saved_state["acct"]["INBOX"], {"uid": 100, "uidvalidity": "1"})

    def test_concurrent_quarantine_delete_halts_on_unresolved_duplicate_and_skips_phase_2(self):
        spam_msgs = {
            100: make_email_bytes(100, message_id="<dup-spam@example.test>"),
            101: make_email_bytes(101, message_id="<dup-spam@example.test>"),
            102: make_email_bytes(102, message_id="<ok-spam@example.test>"),
            103: make_email_bytes(103, message_id="<transient-spam@example.test>"),
        }
        inbox_msgs = {
            200: make_email_bytes(200, message_id="<normal@example.test>"),
        }
        fake_client = ThreadCheckingFakeIMAPClient(
            [("Spam", [b"\\Junk"]), ("INBOX", [b"\\Inbox"])],
            {"Spam": spam_msgs, "INBOX": inbox_msgs},
        )
        ok_102_done = threading.Event()
        transient_103_started = threading.Event()
        lock = threading.Lock()
        deleted_uids = []
        normal_pushed_uids = []

        class ConcurrentQuarantineSession:
            def post(self, url, json=None, timeout=None, headers=None):
                if url.endswith("/delete-email"):
                    uid = int(json["uid"])
                    with lock:
                        deleted_uids.append(uid)
                    if uid == 102:
                        ok_102_done.set()
                        return FakeResponse(200, {"deleted": 1})
                    if uid == 103:
                        transient_103_started.set()
                        return FakeResponse(503, {"detail": "backend overloaded"})
                    if uid == 100:
                        ok_102_done.wait(timeout=2.0)
                        transient_103_started.wait(timeout=2.0)
                        time.sleep(0.02)
                        return FakeResponse(422, {"detail": "invalid delete"})
                    return FakeResponse(200, {"deleted": 1})
                uid = int(json["metadata"]["uid"])
                with lock:
                    normal_pushed_uids.append(uid)
                return FakeResponse(200, {"memory": {"id": uid}})

        state_path = self.temp_dir / "state-conc-quarantine-dup.json"
        statuses = []
        with patch.object(worker, "EMAIL_MEMORY_CONCURRENCY", 4), \
             patch.object(worker, "IMAPClient", return_value=fake_client), \
             patch.object(worker, "STATE_PATH", str(state_path)), \
             patch.object(worker, "session", ConcurrentQuarantineSession()), \
             patch.object(worker, "save_status", side_effect=statuses.append):
            ok = worker.process_account(
                {"name": "acct", "host": "imap.example.test", "user": "u", "password": "p"},
                {"batch_size": 200, "attachment_text_limit": 50000, "content_limit": 100000},
            )

        self.assertTrue(ok)
        self.assertNotIn(101, deleted_uids)
        self.assertEqual(normal_pushed_uids, [])
        saved_state = json.loads(state_path.read_text(encoding="utf-8"))
        self.assertEqual(saved_state["acct"]["Spam"], {"uid": 100, "uidvalidity": "1"})
        self.assertNotIn("INBOX", saved_state["acct"])
        self.assertEqual(statuses[-1]["status"], "deferred")


if __name__ == "__main__":
    unittest.main()
