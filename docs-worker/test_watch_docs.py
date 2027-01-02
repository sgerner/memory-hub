import importlib.util
import json
import math
import os
import sys
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch


def _ensure_optional_stubs():
    try:
        import requests  # noqa: F401
    except ImportError:
        requests_mod = types.ModuleType("requests")

        class _DummySession:
            def __init__(self):
                self.headers = {}

        requests_mod.Session = _DummySession
        sys.modules["requests"] = requests_mod

    try:
        import docx2txt  # noqa: F401
    except ImportError:
        docx_mod = types.ModuleType("docx2txt")
        docx_mod.process = lambda _path: ""
        sys.modules["docx2txt"] = docx_mod

    try:
        import pypdf  # noqa: F401
    except ImportError:
        pypdf_mod = types.ModuleType("pypdf")
        pypdf_mod.PdfReader = MagicMock()
        sys.modules["pypdf"] = pypdf_mod


_ensure_optional_stubs()
spec = importlib.util.spec_from_file_location("docs_worker_under_test", Path(__file__).with_name("watch_docs.py"))
worker = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = worker
spec.loader.exec_module(worker)


class _FakeResponse:
    def __init__(self, status_code=200, payload=None):
        self.status_code = status_code
        self._payload = payload or {}

    def json(self):
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


class DocsWorkerTests(unittest.TestCase):
    def test_extraction_retry_tracks_failures_and_retries_edits(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            doc = root / "broken.pdf"
            doc.touch()
            state = root / "state.json"
            state.write_text("{}")
            status = root / "status.json"
            settings = {"content_limit": 1000, "source_paths": []}
            with (
                patch.object(worker, "DOCS_DIR", tmp),
                patch.object(worker, "STATE_PATH", str(state)),
                patch.object(worker, "STATUS_PATH", str(status)),
                patch.object(worker, "_extraction_retries", {}),
                patch.object(worker, "extract_text", side_effect=[None, None, None, ""]) as read,
            ):
                for _ in range(3):
                    worker.scan_directory(settings)
                    failures = json.loads(status.read_text())["details"]["failed_files"]
                    self.assertEqual(failures[0]["path"], str(doc))
                self.assertEqual(read.call_count, 2)
                signature, _ = worker._extraction_retries[str(doc)]
                worker._extraction_retries[str(doc)] = (signature, 0)
                worker.scan_directory(settings)
                self.assertEqual(read.call_count, 3)
                doc.write_bytes(b"changed")
                worker.scan_directory(settings)
                self.assertEqual(read.call_count, 4)
                self.assertEqual(json.loads(status.read_text())["details"]["failed_files"], [])


    def test_unreadable_files_are_ignored_across_restarts_until_they_change(self):
        with tempfile.TemporaryDirectory() as tmp:
            docs = Path(tmp) / "ingest"
            docs.mkdir()
            empty_pdf = docs / "empty.pdf"
            empty_pdf.touch()
            bad_docx = docs / "bad.docx"
            bad_docx.write_bytes(b"not a zip file")
            state = Path(tmp) / "state.json"
            status = Path(tmp) / "status.json"
            settings = {"content_limit": 1000, "source_paths": []}
            paths = {str(empty_pdf), str(bad_docx)}

            def details():
                return json.loads(status.read_text())["details"]

            def scan():
                with patch.object(worker, "extract_text", wraps=extract_text) as read:
                    worker.scan_directory(settings)
                return read.call_count

            extract_text = worker.extract_text
            with (
                patch.object(worker, "DOCS_DIR", str(docs)),
                patch.object(worker, "STATE_PATH", str(state)),
                patch.object(worker, "STATUS_PATH", str(status)),
                patch.object(worker, "_extraction_retries", {}),
                patch.object(worker.session, "post") as post,
            ):
                self.assertEqual(scan(), 2)
                self.assertEqual({item["path"] for item in details()["failed_files"]}, paths)
                with self.assertLogs(worker.logger, "WARNING") as logs:
                    self.assertEqual(scan(), 2)
                self.assertEqual(sum("Ignoring unreadable" in line for line in logs.output), 2)

                worker._extraction_retries.clear()  # A restart loses in-memory state.
                with self.assertNoLogs(worker.logger, "WARNING"):
                    self.assertEqual(scan(), 0)
                self.assertEqual(details()["failed_files"], [])
                self.assertEqual(set(details()["unreadable_files"]), paths)
                post.assert_not_called()

                # A replacement is read even when its modified time is older.
                empty_pdf.write_bytes(b"%PDF replaced")
                os.utime(empty_pdf, (1, 1))
                post.side_effect = lambda *args, **kwargs: _FakeResponse(200, {"memory": {"id": "mem-1"}})
                with patch.object(worker, "_extract_pdf_text", return_value="Recovered"):
                    self.assertEqual(scan(), 1)
                self.assertEqual(details()["unreadable_files"], [str(bad_docx)])
                self.assertEqual(json.loads(state.read_text())[str(empty_pdf)]["id"], "mem-1")

    def test_missing_required_mount_defers_scan_before_state_changes(self):
        with patch.dict(os.environ, {"DOCS_REQUIRED_MOUNTS": "/data/ingest/remote"}), \
             patch.object(worker.os.path, "ismount", return_value=False), \
             patch.object(worker, "load_state") as load, patch.object(worker, "save_status") as save:
            worker.scan_directory({})
        load.assert_not_called()
        self.assertEqual(save.call_args.args[0]["status"], "waiting")

    def test_crash_after_three_writes_persists_all_three_memory_ids(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            docs_dir = Path(tmpdir) / "ingest"
            docs_dir.mkdir()
            for idx in range(4):
                (docs_dir / f"doc_{idx}.txt").write_text(f"Document content {idx}", encoding="utf-8")

            state_path = Path(tmpdir) / "config" / "state.json"
            status_path = Path(tmpdir) / "status" / "docs-worker.json"

            calls = {"count": 0}

            def fake_post(url, json=None, timeout=35):
                self.assertTrue(url.endswith("/remember"))
                calls["count"] += 1
                if calls["count"] == 4:
                    raise SystemExit("simulated crash on 4th item")
                return _FakeResponse(200, {"memory": {"id": f"doc-mem-{calls['count']}"}})

            with (
                patch.object(worker, "DOCS_DIR", str(docs_dir)),
                patch.object(worker, "STATE_PATH", str(state_path)),
                patch.object(worker, "STATUS_PATH", str(status_path)),
                patch.object(worker, "DOCS_MEMORY_CONCURRENCY", 1),
                patch.object(worker.session, "post", side_effect=fake_post),
            ):
                with self.assertRaises(SystemExit):
                    worker.scan_directory({"content_limit": 100000, "source_paths": []})

            saved = json.loads(state_path.read_text(encoding="utf-8"))
            committed = {path: entry for path, entry in saved.items() if not entry.get("pending")}
            pending = {path: entry for path, entry in saved.items() if entry.get("pending")}
            self.assertEqual(len(committed), 3)
            self.assertEqual(sorted(entry["id"] for entry in committed.values()), ["doc-mem-1", "doc-mem-2", "doc-mem-3"])
            self.assertEqual(len(pending), 1)

    def test_classify_http_status_and_push_errors(self):
        for code in (400, 413, 422):
            self.assertEqual(worker.classify_http_status(code), worker.PERMANENT_FAILURE)
        # 401/403 are worker-wide auth failures, not per-file defects.
        for code in (401, 403, 404, 408, 429, 500, 502, 503, 504):
            self.assertEqual(worker.classify_http_status(code), worker.TRANSIENT_FAILURE)

        with patch.object(worker.session, "post", side_effect=TimeoutError("backend timeout")):
            result = worker.push_to_memory("/data/ingest/a.txt", "hello", 100.0, 1000)
        self.assertEqual(result.status, worker.TRANSIENT_FAILURE)

        with patch.object(worker.session, "post", return_value=_FakeResponse(422, {"detail": "invalid content"})):
            result = worker.push_to_memory("/data/ingest/a.txt", "hello", 100.0, 1000)
        self.assertEqual(result.status, worker.PERMANENT_FAILURE)
        self.assertIn("422", result.error)

    def test_http_422_isolates_bad_file_ingests_valid_files_and_runs_deletions(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            docs_dir = Path(tmpdir) / "ingest"
            docs_dir.mkdir()
            bad_doc = docs_dir / "01_bad.txt"
            good_doc_a = docs_dir / "02_good_a.txt"
            good_doc_b = docs_dir / "03_good_b.txt"
            bad_doc.write_text("Rejected payload", encoding="utf-8")
            good_doc_a.write_text("Valid document A", encoding="utf-8")
            good_doc_b.write_text("Valid document B", encoding="utf-8")

            removed_doc = str(docs_dir / "removed.txt")
            state_path = Path(tmpdir) / "config" / "state.json"
            state_path.parent.mkdir(parents=True, exist_ok=True)
            state_path.write_text(
                json.dumps({removed_doc: {"mtime": 100.0, "id": "mem-removed"}}),
                encoding="utf-8",
            )
            status_path = Path(tmpdir) / "status" / "docs-worker.json"

            deleted_ids = []
            stored_paths = []
            bad_path = {"value": None}
            remember_calls = {"count": 0}
            post_lock = threading.Lock()

            def fake_post(url, json=None, timeout=35):
                if url.endswith("/delete"):
                    with post_lock:
                        deleted_ids.append(json["id"])
                    return _FakeResponse(200, {"success": True})
                if url.endswith("/remember"):
                    with post_lock:
                        remember_calls["count"] += 1
                        call_num = remember_calls["count"]
                        file_path = json["metadata"]["file_path"]
                        if call_num == 1:
                            bad_path["value"] = file_path
                            return _FakeResponse(422, {"detail": "validation error"})
                        stored_paths.append(file_path)
                    return _FakeResponse(200, {"memory": {"id": f"mem-{call_num}"}})
                raise AssertionError(f"Unexpected URL: {url}")

            with (
                patch.object(worker, "DOCS_DIR", str(docs_dir)),
                patch.object(worker, "STATE_PATH", str(state_path)),
                patch.object(worker, "STATUS_PATH", str(status_path)),
                patch.object(worker.session, "post", side_effect=fake_post),
            ):
                worker.scan_directory({"content_limit": 100000, "source_paths": []})

            all_paths = {str(bad_doc), str(good_doc_a), str(good_doc_b)}
            self.assertIsNotNone(bad_path["value"])
            self.assertEqual(set(stored_paths), all_paths - {bad_path["value"]})
            self.assertEqual(deleted_ids, ["mem-removed"])

            saved = json.loads(state_path.read_text(encoding="utf-8"))
            for path in all_paths - {bad_path["value"]}:
                self.assertIn(path, saved)
            self.assertNotIn(bad_path["value"], saved)
            self.assertNotIn(removed_doc, saved)

            status = json.loads(status_path.read_text(encoding="utf-8"))
            self.assertEqual(status["status"], "idle")
            self.assertEqual(status["items_processed"], 2)
            self.assertEqual(status["items_deleted"], 1)
            self.assertEqual(len(status["details"]["failed_files"]), 1)
            self.assertEqual(status["details"]["failed_files"][0]["path"], bad_path["value"])
            self.assertIn("422", status["details"]["failed_files"][0]["error"])

    def test_transient_503_and_timeout_defer_writes_skip_deletions_and_write_deferred_status(self):
        for failure_mode in ("http_503", "timeout"):
            with self.subTest(failure_mode=failure_mode):
                with tempfile.TemporaryDirectory() as tmpdir:
                    docs_dir = Path(tmpdir) / "ingest"
                    docs_dir.mkdir()
                    doc_a = docs_dir / "a.txt"
                    doc_b = docs_dir / "b.txt"
                    doc_a.write_text("Doc A", encoding="utf-8")
                    doc_b.write_text("Doc B", encoding="utf-8")

                    removed_doc = str(docs_dir / "removed.txt")
                    state_path = Path(tmpdir) / "config" / "state.json"
                    state_path.parent.mkdir(parents=True, exist_ok=True)
                    state_path.write_text(
                        json.dumps({removed_doc: {"mtime": 100.0, "id": "mem-removed"}}),
                        encoding="utf-8",
                    )
                    status_path = Path(tmpdir) / "status" / "docs-worker.json"

                    post_calls = []

                    def fake_post(url, json=None, timeout=35):
                        post_calls.append(url)
                        if failure_mode == "http_503":
                            return _FakeResponse(503, {"detail": "service unavailable"})
                        raise TimeoutError("request timed out")

                    with (
                        patch.object(worker, "DOCS_DIR", str(docs_dir)),
                        patch.object(worker, "STATE_PATH", str(state_path)),
                        patch.object(worker, "STATUS_PATH", str(status_path)),
                        patch.object(worker, "DOCS_MEMORY_CONCURRENCY", 1),
                        patch.object(worker.session, "post", side_effect=fake_post),
                    ):
                        worker.scan_directory({"content_limit": 100000, "source_paths": []})

                    self.assertEqual(len(post_calls), 1)
                    self.assertTrue(post_calls[0].endswith("/remember"))

                    saved = json.loads(state_path.read_text(encoding="utf-8"))
                    self.assertIn(removed_doc, saved)

                    status = json.loads(status_path.read_text(encoding="utf-8"))
                    self.assertEqual(status["status"], "deferred")
                    self.assertTrue(status.get("last_error"))

    def test_corrupt_state_quarantines_paginates_memories_and_updates_without_remember(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            docs_dir = Path(tmpdir) / "ingest"
            docs_dir.mkdir()
            changed_doc = docs_dir / "changed.txt"
            unchanged_doc = docs_dir / "unchanged.txt"
            changed_doc.write_text("Updated content", encoding="utf-8")
            unchanged_doc.write_text("Same content", encoding="utf-8")
            os.utime(changed_doc, (2000, 2000))
            os.utime(unchanged_doc, (1000, 1000))

            state_path = Path(tmpdir) / "config" / "state.json"
            state_path.parent.mkdir(parents=True, exist_ok=True)
            state_path.write_text("{corrupt json", encoding="utf-8")
            status_path = Path(tmpdir) / "status" / "docs-worker.json"

            # Build 255 backend rows ordered DESC so limit=250 requires two pages via before_id.
            backend_rows = []
            for mem_id in range(255, 0, -1):
                if mem_id == 250:
                    path = str(unchanged_doc)
                    mtime = "1000.0"
                elif mem_id == 3:
                    path = str(changed_doc)
                    mtime = "1000.0"
                else:
                    path = str(docs_dir / f"other_{mem_id}.txt")
                    mtime = "1000.0"
                backend_rows.append({"id": mem_id, "document": "x", "metadata": {"file_path": path, "mtime": mtime}})

            get_calls = []

            def fake_get(url, params=None, timeout=35):
                self.assertTrue(url.endswith("/memories/documents"))
                get_calls.append(dict(params or {}))
                limit = int(params["limit"])
                self.assertLessEqual(limit, 250)
                before_id = params.get("before_id")
                rows = [r for r in backend_rows if before_id is None or r["id"] < int(before_id)]
                return _FakeResponse(200, {"success": True, "memories": rows[:limit]})

            post_calls = []

            def fake_post(url, json=None, timeout=35):
                post_calls.append((url, dict(json)))
                if url.endswith("/update"):
                    return _FakeResponse(200, {"success": True})
                if url.endswith("/delete"):
                    return _FakeResponse(200, {"success": True})
                raise AssertionError(f"Unexpected POST URL: {url}")

            with (
                patch.object(worker, "DOCS_DIR", str(docs_dir)),
                patch.object(worker, "STATE_PATH", str(state_path)),
                patch.object(worker, "STATUS_PATH", str(status_path)),
                patch.object(worker.session, "get", side_effect=fake_get),
                patch.object(worker.session, "post", side_effect=fake_post),
            ):
                worker.scan_directory({"content_limit": 100000, "source_paths": []})

            corrupt_backups = list(state_path.parent.glob("state.json.*.corrupt"))
            self.assertEqual(len(corrupt_backups), 1)
            self.assertEqual(corrupt_backups[0].read_text(encoding="utf-8"), "{corrupt json")

            self.assertEqual(len(get_calls), 2)
            self.assertNotIn("before_id", get_calls[0])
            self.assertEqual(get_calls[0]["limit"], 250)
            self.assertEqual(get_calls[1]["before_id"], 6)

            update_calls = [(u, p) for u, p in post_calls if u.endswith("/update")]
            remember_calls = [(u, p) for u, p in post_calls if u.endswith("/remember")]
            self.assertEqual(len(remember_calls), 0)
            self.assertEqual(len(update_calls), 1)
            self.assertEqual(update_calls[0][1]["id"], "3")
            self.assertEqual(update_calls[0][1]["metadata"]["file_path"], str(changed_doc))

            saved = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(saved[str(changed_doc)]["id"], "3")
            self.assertEqual(saved[str(changed_doc)]["mtime"], 2000.0)
            self.assertEqual(saved[str(unchanged_doc)]["id"], "250")

    def test_corrupt_state_aborts_when_reconciliation_fails_and_retries_next_cycle(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            docs_dir = Path(tmpdir) / "ingest"
            docs_dir.mkdir()
            doc_path = docs_dir / "report.txt"
            doc_path.write_text("Updated report", encoding="utf-8")
            os.utime(doc_path, (2000, 2000))

            state_path = Path(tmpdir) / "config" / "state.json"
            state_path.parent.mkdir(parents=True, exist_ok=True)
            state_path.write_text("not-json", encoding="utf-8")
            status_path = Path(tmpdir) / "status" / "docs-worker.json"

            get_attempts = {"count": 0}

            def fake_get(url, params=None, timeout=35):
                get_attempts["count"] += 1
                if get_attempts["count"] == 1:
                    return _FakeResponse(503, {"detail": "backend down"})
                return _FakeResponse(
                    200,
                    {
                        "success": True,
                        "memories": [
                            {"id": 77, "document": "old", "metadata": {"file_path": str(doc_path), "mtime": "1000.0"}}
                        ],
                    },
                )

            post_calls = []

            def fake_post(url, json=None, timeout=35):
                post_calls.append((url, dict(json)))
                return _FakeResponse(200, {"success": True})

            with (
                patch.object(worker, "DOCS_DIR", str(docs_dir)),
                patch.object(worker, "STATE_PATH", str(state_path)),
                patch.object(worker, "STATUS_PATH", str(status_path)),
                patch.object(worker.session, "get", side_effect=fake_get),
                patch.object(worker.session, "post", side_effect=fake_post),
            ):
                # Cycle 1: reconciliation fails -> abort without POSTs or writing {}
                worker.scan_directory({"content_limit": 100000, "source_paths": []})
                self.assertEqual(post_calls, [])
                self.assertFalse(state_path.exists())
                status1 = json.loads(status_path.read_text(encoding="utf-8"))
                self.assertEqual(status1["status"], "deferred")

                # Cycle 2: reconciliation succeeds -> updates existing ID 77 without /remember
                worker.scan_directory({"content_limit": 100000, "source_paths": []})
                self.assertEqual(len(post_calls), 1)
                self.assertTrue(post_calls[0][0].endswith("/update"))
                self.assertEqual(post_calls[0][1]["id"], "77")
                status2 = json.loads(status_path.read_text(encoding="utf-8"))
                self.assertEqual(status2["status"], "idle")

    def test_crash_after_remember_before_final_save_reconciles_pending_without_duplicate(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            docs_dir = Path(tmpdir) / "ingest"
            docs_dir.mkdir()
            doc_path = docs_dir / "contract.txt"
            doc_path.write_text("Contract body", encoding="utf-8")
            os.utime(doc_path, (1500, 1500))

            state_path = Path(tmpdir) / "config" / "state.json"
            status_path = Path(tmpdir) / "status" / "docs-worker.json"

            backend_memories = []
            post_urls = []

            def fake_post_cycle1(url, json=None, timeout=35):
                post_urls.append(url)
                self.assertTrue(url.endswith("/remember"))
                backend_memories.append(
                    {"id": 301, "document": json["content"], "metadata": dict(json["metadata"])}
                )
                return _FakeResponse(200, {"memory": {"id": 301}})

            def crash_on_final_save(state):
                raise SystemExit("simulated crash after /remember before final save_state")

            with (
                patch.object(worker, "DOCS_DIR", str(docs_dir)),
                patch.object(worker, "STATE_PATH", str(state_path)),
                patch.object(worker, "STATUS_PATH", str(status_path)),
                patch.object(worker.session, "post", side_effect=fake_post_cycle1),
                patch.object(worker, "save_state", side_effect=crash_on_final_save),
            ):
                with self.assertRaises(SystemExit):
                    worker.scan_directory({"content_limit": 100000, "source_paths": []})

            # Pending path was persisted in state.pending sidecar before /remember and remained after crash.
            pending_sidecar = state_path.parent / "state.pending"
            self.assertTrue(pending_sidecar.exists())
            pending_lines = [json.loads(line) for line in pending_sidecar.read_text(encoding="utf-8").splitlines() if line.strip()]
            self.assertIn(str(doc_path), pending_lines)

            def fake_get(url, params=None, timeout=35):
                self.assertTrue(url.endswith("/memories/documents"))
                return _FakeResponse(200, {"success": True, "memories": list(backend_memories)})

            cycle2_posts = []

            def fake_post_cycle2(url, json=None, timeout=35):
                cycle2_posts.append((url, dict(json)))
                if url.endswith("/update"):
                    return _FakeResponse(200, {"success": True})
                raise AssertionError(f"Expected /update without duplicate /remember, got {url}")

            with (
                patch.object(worker, "DOCS_DIR", str(docs_dir)),
                patch.object(worker, "STATE_PATH", str(state_path)),
                patch.object(worker, "STATUS_PATH", str(status_path)),
                patch.object(worker.session, "get", side_effect=fake_get),
                patch.object(worker.session, "post", side_effect=fake_post_cycle2),
            ):
                worker.scan_directory({"content_limit": 100000, "source_paths": []})

            self.assertEqual(len(cycle2_posts), 1)
            self.assertTrue(cycle2_posts[0][0].endswith("/update"))
            self.assertEqual(cycle2_posts[0][1]["id"], "301")
            self.assertEqual(len(backend_memories), 1)
            self.assertFalse(pending_sidecar.exists())

            recovered_state = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(recovered_state[str(doc_path)], {"mtime": 1500.0, "id": "301"})

    def test_update_404_falls_back_to_remember_and_persists_new_id(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            docs_dir = Path(tmpdir) / "ingest"
            docs_dir.mkdir()
            doc_path = docs_dir / "plan.txt"
            doc_path.write_text("Updated body", encoding="utf-8")
            os.utime(doc_path, (2000, 2000))

            state_path = Path(tmpdir) / "config" / "state.json"
            state_path.parent.mkdir(parents=True, exist_ok=True)
            state_path.write_text(json.dumps({str(doc_path): {"mtime": 1000, "id": "stale-1"}}), encoding="utf-8")
            status_path = Path(tmpdir) / "status" / "docs-worker.json"

            requests_seen = []

            def fake_post(url, json=None, timeout=35):
                requests_seen.append((url, dict(json)))
                if url.endswith("/update"):
                    return _FakeResponse(404, {"detail": "Memory not found"})
                if url.endswith("/remember"):
                    return _FakeResponse(200, {"memory": {"id": "recreated-9"}})
                raise AssertionError(f"Unexpected URL: {url}")

            with (
                patch.object(worker, "DOCS_DIR", str(docs_dir)),
                patch.object(worker, "STATE_PATH", str(state_path)),
                patch.object(worker, "STATUS_PATH", str(status_path)),
                patch.object(worker.session, "post", side_effect=fake_post),
            ):
                worker.scan_directory({"content_limit": 100000, "source_paths": []})

            self.assertEqual(len(requests_seen), 2)
            self.assertTrue(requests_seen[0][0].endswith("/update"))
            self.assertEqual(requests_seen[0][1]["id"], "stale-1")
            self.assertTrue(requests_seen[1][0].endswith("/remember"))
            self.assertNotIn("id", requests_seen[1][1])

            saved = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(saved[str(doc_path)]["id"], "recreated-9")

    def test_delete_checkpoints_after_each_item(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            docs_dir = Path(tmpdir) / "ingest"
            docs_dir.mkdir()
            state_path = Path(tmpdir) / "config" / "state.json"
            state_path.parent.mkdir(parents=True, exist_ok=True)
            state_path.write_text(
                json.dumps(
                    {
                        str(docs_dir / "a.txt"): {"mtime": 100, "id": "mem-a"},
                        str(docs_dir / "b.txt"): {"mtime": 100, "id": "mem-b"},
                    }
                ),
                encoding="utf-8",
            )
            status_path = Path(tmpdir) / "status" / "docs-worker.json"

            (docs_dir / ".mounted").touch()  # An empty mount is protected from deletion.
            delete_calls = {"count": 0}

            def fake_delete(_path, _memory_id):
                delete_calls["count"] += 1
                if delete_calls["count"] == 2:
                    raise SystemExit("simulated crash on 2nd delete")
                return True

            with (
                patch.object(worker, "DOCS_DIR", str(docs_dir)),
                patch.object(worker, "STATE_PATH", str(state_path)),
                patch.object(worker, "STATUS_PATH", str(status_path)),
                patch.object(worker, "DOCS_MEMORY_CONCURRENCY", 1),
                patch.object(worker, "delete_from_memory", side_effect=fake_delete),
            ):
                with self.assertRaises(SystemExit):
                    worker.scan_directory({"content_limit": 100000, "source_paths": []})

            saved = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(len(saved), 1)

    def test_simulated_sigkill_reconciles_state_pending_sidecar_without_duplicate_remember(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            docs_dir = Path(tmpdir) / "ingest"
            docs_dir.mkdir()
            committed_doc = docs_dir / "committed.txt"
            committed_doc.write_text("Committed body", encoding="utf-8")
            os.utime(committed_doc, (1000, 1000))
            killed_doc = docs_dir / "killed.txt"
            killed_doc.write_text("Killed mid-batch body", encoding="utf-8")
            os.utime(killed_doc, (1600, 1600))

            state_path = Path(tmpdir) / "config" / "state.json"
            state_path.parent.mkdir(parents=True, exist_ok=True)
            # Simulate SIGKILL: state.json only has the earlier committed flush,
            # while state.pending recorded killed_doc right before /remember succeeded.
            state_path.write_text(
                json.dumps({str(committed_doc): {"mtime": 1000.0, "id": "doc-100"}}),
                encoding="utf-8",
            )
            pending_sidecar = state_path.parent / "state.pending"
            pending_sidecar.write_text(f"{json.dumps(str(killed_doc))}\n", encoding="utf-8")
            status_path = Path(tmpdir) / "status" / "docs-worker.json"

            def fake_get(url, params=None, timeout=35):
                self.assertTrue(url.endswith("/memories/documents"))
                return _FakeResponse(
                    200,
                    {
                        "success": True,
                        "memories": [
                            {"id": 100, "document": "x", "metadata": {"file_path": str(committed_doc), "mtime": "1000.0"}},
                            {"id": 404, "document": "y", "metadata": {"file_path": str(killed_doc), "mtime": "1600.0"}},
                        ],
                    },
                )

            posts = []

            def fake_post(url, json=None, timeout=35):
                posts.append((url, dict(json)))
                if url.endswith("/update"):
                    return _FakeResponse(200, {"success": True})
                raise AssertionError(f"Expected /update without duplicate /remember, got {url}")

            with (
                patch.object(worker, "DOCS_DIR", str(docs_dir)),
                patch.object(worker, "STATE_PATH", str(state_path)),
                patch.object(worker, "STATUS_PATH", str(status_path)),
                patch.object(worker.session, "get", side_effect=fake_get),
                patch.object(worker.session, "post", side_effect=fake_post),
            ):
                worker.scan_directory({"content_limit": 100000, "source_paths": []})

            self.assertEqual(len(posts), 1)
            self.assertTrue(posts[0][0].endswith("/update"))
            self.assertEqual(posts[0][1]["id"], "404")
            self.assertFalse(pending_sidecar.exists())

            recovered = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(recovered[str(committed_doc)], {"mtime": 1000.0, "id": "doc-100"})
            self.assertEqual(recovered[str(killed_doc)], {"mtime": 1600.0, "id": "404"})

    def test_pending_sidecar_oserror_falls_back_to_immediate_save_state(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            docs_dir = Path(tmpdir) / "ingest"
            docs_dir.mkdir()
            doc_path = docs_dir / "fallback.txt"
            doc_path.write_text("Fallback content", encoding="utf-8")

            state_path = Path(tmpdir) / "config" / "state.json"
            status_path = Path(tmpdir) / "status" / "docs-worker.json"

            state_before_remember = {}

            def fake_post(url, json=None, timeout=35):
                self.assertTrue(url.endswith("/remember"))
                state_before_remember.update(json_loads(state_path.read_text(encoding="utf-8")))
                return _FakeResponse(200, {"memory": {"id": "mem-fallback-1"}})

            json_loads = json.loads
            with (
                patch.object(worker, "DOCS_DIR", str(docs_dir)),
                patch.object(worker, "STATE_PATH", str(state_path)),
                patch.object(worker, "STATUS_PATH", str(status_path)),
                patch.object(worker, "_append_pending_path", side_effect=OSError("disk read-only")),
                patch.object(worker.session, "post", side_effect=fake_post),
            ):
                worker.scan_directory({"content_limit": 100000, "source_paths": []})

            self.assertTrue(state_before_remember[str(doc_path)]["pending"])
            saved = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(saved[str(doc_path)]["id"], "mem-fallback-1")

    def test_batched_state_flushes_bound_os_replace_count(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            docs_dir = Path(tmpdir) / "ingest"
            docs_dir.mkdir()
            n_files = 120
            for idx in range(n_files):
                (docs_dir / f"doc_{idx:03d}.txt").write_text(f"Document {idx}", encoding="utf-8")

            state_path = Path(tmpdir) / "config" / "state.json"
            status_path = Path(tmpdir) / "status" / "docs-worker.json"

            counter = {"n": 0}

            def fake_post(url, json=None, timeout=35):
                counter["n"] += 1
                return _FakeResponse(200, {"memory": {"id": f"doc-mem-{counter['n']}"}})

            real_replace = os.replace
            state_replaces = {"count": 0}

            def spy_replace(src, dst):
                if os.path.abspath(dst) == os.path.abspath(str(state_path)):
                    state_replaces["count"] += 1
                return real_replace(src, dst)

            with (
                patch.object(worker, "DOCS_DIR", str(docs_dir)),
                patch.object(worker, "STATE_PATH", str(state_path)),
                patch.object(worker, "STATUS_PATH", str(status_path)),
                patch.object(worker, "STATE_FLUSH_INTERVAL", 50),
                patch.object(worker, "STATE_FLUSH_MAX_SECONDS", 60.0),
                patch.object(worker.session, "post", side_effect=fake_post),
                patch.object(worker.os, "replace", side_effect=spy_replace),
            ):
                worker.scan_directory({"content_limit": 100000, "source_paths": []})

            self.assertLessEqual(state_replaces["count"], math.ceil(n_files / 50) + 1)
            self.assertGreaterEqual(state_replaces["count"], math.ceil(n_files / 50))
            saved = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(len(saved), n_files)
            self.assertFalse((state_path.parent / "state.pending").exists())

    def test_idle_scan_performs_zero_state_os_replace_calls(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            docs_dir = Path(tmpdir) / "ingest"
            docs_dir.mkdir()
            doc_path = docs_dir / "unchanged.txt"
            doc_path.write_text("Same content", encoding="utf-8")
            mtime = os.lstat(doc_path).st_mtime

            state_path = Path(tmpdir) / "config" / "state.json"
            state_path.parent.mkdir(parents=True, exist_ok=True)
            state_path.write_text(
                json.dumps({str(doc_path): {"mtime": mtime, "id": "mem-1"}}),
                encoding="utf-8",
            )
            status_path = Path(tmpdir) / "status" / "docs-worker.json"

            real_replace = os.replace
            state_replaces = {"count": 0}

            def spy_replace(src, dst):
                if os.path.abspath(dst) == os.path.abspath(str(state_path)):
                    state_replaces["count"] += 1
                return real_replace(src, dst)

            with (
                patch.object(worker, "DOCS_DIR", str(docs_dir)),
                patch.object(worker, "STATE_PATH", str(state_path)),
                patch.object(worker, "STATUS_PATH", str(status_path)),
                patch.object(worker.os, "replace", side_effect=spy_replace),
            ):
                worker.scan_directory({"content_limit": 100000, "source_paths": []})

            self.assertEqual(state_replaces["count"], 0)

    def test_extract_text_pdf_stops_at_content_limit_and_matches_full_slice(self):
        class _CountingPage:
            def __init__(self, text, counter):
                self._text = text
                self._counter = counter

            def extract_text(self):
                self._counter["calls"] += 1
                return self._text

        class _FakePdfReader:
            def __init__(self, pages, counter):
                self.pages = [_CountingPage(text, counter) for text in pages]

        pages = ["alpha", "bravo", "charlie", "delta", "echo"]
        full_text = "\n".join(pages)

        with tempfile.TemporaryDirectory() as tmpdir:
            docs_dir = Path(tmpdir) / "ingest"
            docs_dir.mkdir()
            pdf_path = docs_dir / "report.pdf"
            pdf_path.write_bytes(b"%PDF-1.4 fake")

            # Exact boundary, mid-page boundary, and newline boundary cases.
            for limit, expected_max_calls in [(5, 1), (6, 2), (11, 2), (12, 3), (100, 5)]:
                with self.subTest(limit=limit):
                    counter = {"calls": 0}
                    with (
                        patch.object(worker, "DOCS_DIR", str(docs_dir)),
                        patch.object(worker, "PdfReader", return_value=_FakePdfReader(pages, counter)),
                    ):
                        result = worker.extract_text(str(pdf_path), content_limit=limit)
                    self.assertEqual(result, full_text[:limit])
                    self.assertEqual(counter["calls"], expected_max_calls)

            # Default content_limit=None remains unbounded.
            counter = {"calls": 0}
            with (
                patch.object(worker, "DOCS_DIR", str(docs_dir)),
                patch.object(worker, "PdfReader", return_value=_FakePdfReader(pages, counter)),
            ):
                result = worker.extract_text(str(pdf_path))
            self.assertEqual(result, full_text)
            self.assertEqual(counter["calls"], len(pages))

    def test_extract_text_pdf_counts_empty_and_none_page_separators_and_handles_zero_limits(self):
        class _CountingPage:
            def __init__(self, text, counter):
                self._text = text
                self._counter = counter

            def extract_text(self):
                self._counter["calls"] += 1
                return self._text

        class _FakePdfReader:
            def __init__(self, pages, counter):
                self.pages = [_CountingPage(text, counter) for text in pages]

        pages = [None, "", "abcd", None, "", "efgh"]
        full_text = "\n".join(p or "" for p in pages)

        with tempfile.TemporaryDirectory() as tmpdir:
            docs_dir = Path(tmpdir) / "ingest"
            docs_dir.mkdir()
            pdf_path = docs_dir / "sparse.pdf"
            pdf_path.write_bytes(b"%PDF-1.4 fake")

            for limit in (1, 2, 5, 6, 7, 8, 20):
                with self.subTest(limit=limit):
                    counter = {"calls": 0}
                    with (
                        patch.object(worker, "DOCS_DIR", str(docs_dir)),
                        patch.object(worker, "PdfReader", return_value=_FakePdfReader(pages, counter)),
                    ):
                        result = worker.extract_text(str(pdf_path), content_limit=limit)
                    self.assertEqual(result, full_text[:limit])

            # Zero or negative limits return "" immediately without reading pages.
            for non_positive_limit in (0, -1, -100):
                with self.subTest(non_positive_limit=non_positive_limit):
                    with (
                        patch.object(worker, "DOCS_DIR", str(docs_dir)),
                        patch.object(worker, "PdfReader") as mock_reader,
                    ):
                        result = worker.extract_text(str(pdf_path), content_limit=non_positive_limit)
                    self.assertEqual(result, "")
                    mock_reader.assert_not_called()

    def test_extract_text_pdf_mid_read_exception_and_scan_directory_passes_content_limit(self):
        class _Page:
            def __init__(self, text=None, exc=None, counter=None):
                self._text = text
                self._exc = exc
                self._counter = counter

            def extract_text(self):
                if self._counter is not None:
                    self._counter["calls"] += 1
                if self._exc is not None:
                    raise self._exc
                return self._text

        class _FakePdfReader:
            def __init__(self, pages):
                self.pages = pages

        with tempfile.TemporaryDirectory() as tmpdir:
            docs_dir = Path(tmpdir) / "ingest"
            docs_dir.mkdir()
            pdf_path = docs_dir / "broken.pdf"
            pdf_path.write_bytes(b"%PDF-1.4 fake")

            # An exception before the limit marks the document as unreadable.
            before_limit_pages = [
                _Page("ok"),
                _Page(exc=RuntimeError("corrupt page")),
                _Page("never"),
            ]
            with (
                patch.object(worker, "DOCS_DIR", str(docs_dir)),
                patch.object(worker, "PdfReader", return_value=_FakePdfReader(before_limit_pages)),
            ):
                with self.assertRaisesRegex(worker.UnreadableDocumentError, "corrupt page"):
                    worker.extract_text(str(pdf_path), content_limit=50)

            # Exception after limit is never reached; scan_directory passes settings["content_limit"].
            counter = {"calls": 0}
            after_limit_pages = [
                _Page("1234567890", counter=counter),
                _Page("abcdefghij", counter=counter),
                _Page(exc=RuntimeError("corrupt trailing page"), counter=counter),
            ]
            state_path = Path(tmpdir) / "config" / "state.json"
            status_path = Path(tmpdir) / "status" / "docs-worker.json"
            stored_payloads = []

            def fake_post(url, json=None, timeout=35):
                stored_payloads.append(json)
                return _FakeResponse(200, {"memory": {"id": "mem-pdf-1"}})

            with (
                patch.object(worker, "DOCS_DIR", str(docs_dir)),
                patch.object(worker, "STATE_PATH", str(state_path)),
                patch.object(worker, "STATUS_PATH", str(status_path)),
                patch.object(worker, "PdfReader", return_value=_FakePdfReader(after_limit_pages)),
                patch.object(worker.session, "post", side_effect=fake_post),
            ):
                worker.scan_directory({"content_limit": 15, "source_paths": []})

            self.assertEqual(counter["calls"], 2)
            self.assertEqual(len(stored_payloads), 1)
            self.assertEqual(stored_payloads[0]["content"], "Title: broken\n\n1234567890\nabcd")

    def test_default_concurrency_and_http_adapter_pool_sizing(self):
        import requests
        from requests.adapters import HTTPAdapter

        self.assertEqual(worker.DOCS_MEMORY_CONCURRENCY, 8)
        self.assertEqual(worker._resolve_memory_concurrency(0), 1)
        self.assertEqual(worker._resolve_memory_concurrency(-3), 1)
        self.assertEqual(worker._resolve_memory_concurrency("invalid"), 8)

        for scheme in ("http://example.test", "https://example.test"):
            adapter = worker.session.get_adapter(scheme)
            self.assertIsInstance(adapter, HTTPAdapter)
            self.assertGreaterEqual(adapter._pool_connections, max(10, worker.DOCS_MEMORY_CONCURRENCY))
            self.assertGreaterEqual(adapter._pool_maxsize, max(10, worker.DOCS_MEMORY_CONCURRENCY))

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

    def test_concurrent_extraction_pushes_and_deletes_overlap_within_pool_limit(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            docs_dir = Path(tmpdir) / "ingest"
            docs_dir.mkdir()
            n_push = 24
            for idx in range(n_push):
                (docs_dir / f"doc_{idx:03d}.pdf").write_bytes(b"%PDF-1.4 fake")

            n_delete = 16
            initial_state = {
                str(docs_dir / f"gone_{idx:03d}.txt"): {"mtime": 100.0, "id": f"doc-gone-{idx}"}
                for idx in range(n_delete)
            }
            state_path = Path(tmpdir) / "config" / "state.json"
            state_path.parent.mkdir(parents=True, exist_ok=True)
            state_path.write_text(json.dumps(initial_state), encoding="utf-8")
            status_path = Path(tmpdir) / "status" / "docs-worker.json"

            main_tid = threading.get_ident()
            lock = threading.Lock()
            extract_threads = set()
            extract_in_flight = 0
            max_extract_in_flight = 0
            push_in_flight = 0
            max_push_in_flight = 0
            delete_in_flight = 0
            max_delete_in_flight = 0
            overlapped_extract_and_push = False
            id_counter = 0

            def fake_extract(file_path, content_limit=None):
                nonlocal extract_in_flight, max_extract_in_flight, overlapped_extract_and_push
                with lock:
                    extract_threads.add(threading.get_ident())
                    extract_in_flight += 1
                    max_extract_in_flight = max(max_extract_in_flight, extract_in_flight)
                    if push_in_flight > 0:
                        overlapped_extract_and_push = True
                try:
                    time.sleep(0.015)
                    return f"Extracted text for {os.path.basename(file_path)}"
                finally:
                    with lock:
                        extract_in_flight -= 1

            def fake_post(url, json=None, timeout=35):
                nonlocal push_in_flight, max_push_in_flight, delete_in_flight, max_delete_in_flight
                nonlocal overlapped_extract_and_push, id_counter
                if url.endswith("/remember"):
                    with lock:
                        push_in_flight += 1
                        max_push_in_flight = max(max_push_in_flight, push_in_flight)
                        if extract_in_flight > 0:
                            overlapped_extract_and_push = True
                        id_counter += 1
                        mem_id = f"doc-{id_counter}"
                    try:
                        time.sleep(0.015)
                        return _FakeResponse(200, {"memory": {"id": mem_id}})
                    finally:
                        with lock:
                            push_in_flight -= 1
                if url.endswith("/delete"):
                    with lock:
                        delete_in_flight += 1
                        max_delete_in_flight = max(max_delete_in_flight, delete_in_flight)
                    try:
                        time.sleep(0.015)
                        return _FakeResponse(200, {"success": True})
                    finally:
                        with lock:
                            delete_in_flight -= 1
                raise AssertionError(f"Unexpected URL: {url}")

            with (
                patch.object(worker, "DOCS_DIR", str(docs_dir)),
                patch.object(worker, "STATE_PATH", str(state_path)),
                patch.object(worker, "STATUS_PATH", str(status_path)),
                patch.object(worker, "DOCS_MEMORY_CONCURRENCY", 8),
                patch.object(worker, "_extraction_retries", {}),
                patch.object(worker, "extract_text", side_effect=fake_extract),
                patch.object(worker.session, "post", side_effect=fake_post),
            ):
                started = time.perf_counter()
                worker.scan_directory({"content_limit": 100000, "source_paths": []})
                elapsed_ms = (time.perf_counter() - started) * 1000.0

            self.assertNotIn(main_tid, extract_threads)
            self.assertGreater(max_extract_in_flight, 1)
            self.assertLessEqual(max_extract_in_flight, 8)
            self.assertGreater(max_push_in_flight, 1)
            self.assertLessEqual(max_push_in_flight, 8)
            self.assertGreater(max_delete_in_flight, 1)
            self.assertLessEqual(max_delete_in_flight, 8)
            self.assertTrue(overlapped_extract_and_push)
            # Sequential would take at least (24 * 30 + 16 * 15) = 960 ms.
            self.assertLess(elapsed_ms, 450.0, f"Concurrent scan took {elapsed_ms:.1f} ms")

            saved = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(len(saved), n_push)
            status = json.loads(status_path.read_text(encoding="utf-8"))
            self.assertEqual(status["status"], "idle")
            self.assertEqual(status["items_processed"], n_push)
            self.assertEqual(status["items_deleted"], n_delete)

    def test_concurrency_one_runs_sequentially_without_spawning_thread_pool(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            docs_dir = Path(tmpdir) / "ingest"
            docs_dir.mkdir()
            (docs_dir / "a.txt").write_text("Doc A", encoding="utf-8")
            (docs_dir / "b.txt").write_text("Doc B", encoding="utf-8")
            removed = str(docs_dir / "removed.txt")
            state_path = Path(tmpdir) / "config" / "state.json"
            state_path.parent.mkdir(parents=True, exist_ok=True)
            state_path.write_text(json.dumps({removed: {"mtime": 100.0, "id": "doc-old"}}), encoding="utf-8")
            status_path = Path(tmpdir) / "status" / "docs-worker.json"

            counter = {"n": 0}

            def fake_post(url, json=None, timeout=35):
                if url.endswith("/delete"):
                    return _FakeResponse(200, {"success": True})
                counter["n"] += 1
                return _FakeResponse(200, {"memory": {"id": f"doc-{counter['n']}"}})

            with (
                patch.object(worker, "DOCS_DIR", str(docs_dir)),
                patch.object(worker, "STATE_PATH", str(state_path)),
                patch.object(worker, "STATUS_PATH", str(status_path)),
                patch.object(worker, "DOCS_MEMORY_CONCURRENCY", 1),
                patch.object(worker, "_extraction_retries", {}),
                patch.object(
                    worker.concurrent.futures,
                    "ThreadPoolExecutor",
                    side_effect=AssertionError("ThreadPoolExecutor must not be spawned when concurrency=1"),
                ),
                patch.object(worker.session, "post", side_effect=fake_post),
            ):
                worker.scan_directory({"content_limit": 100000, "source_paths": []})

            status = json.loads(status_path.read_text(encoding="utf-8"))
            self.assertEqual(status["status"], "idle")
            self.assertEqual(status["items_processed"], 2)
            self.assertEqual(status["items_deleted"], 1)

    def test_concurrent_transient_failure_stops_submissions_persists_completed_and_skips_deletions(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            docs_dir = Path(tmpdir) / "ingest"
            docs_dir.mkdir()
            for idx in range(20):
                (docs_dir / f"doc_{idx:03d}.txt").write_text(f"Document {idx}", encoding="utf-8")
            removed = str(docs_dir / "removed.txt")
            state_path = Path(tmpdir) / "config" / "state.json"
            state_path.parent.mkdir(parents=True, exist_ok=True)
            state_path.write_text(json.dumps({removed: {"mtime": 100.0, "id": "doc-removed"}}), encoding="utf-8")
            status_path = Path(tmpdir) / "status" / "docs-worker.json"

            lock = threading.Lock()
            calls = 0

            def fake_post(url, json=None, timeout=35):
                nonlocal calls
                if url.endswith("/delete"):
                    raise AssertionError("Deletions must be skipped after transient failure")
                with lock:
                    calls += 1
                    n = calls
                time.sleep(0.01)
                if n <= 2:
                    return _FakeResponse(200, {"memory": {"id": f"doc-ok-{n}"}})
                return _FakeResponse(503, {"detail": "backend overloaded"})

            with (
                patch.object(worker, "DOCS_DIR", str(docs_dir)),
                patch.object(worker, "STATE_PATH", str(state_path)),
                patch.object(worker, "STATUS_PATH", str(status_path)),
                patch.object(worker, "DOCS_MEMORY_CONCURRENCY", 4),
                patch.object(worker, "_extraction_retries", {}),
                patch.object(worker.session, "post", side_effect=fake_post),
            ):
                worker.scan_directory({"content_limit": 100000, "source_paths": []})

            self.assertLess(calls, 20)
            saved = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertIn(removed, saved)
            committed = [entry for path, entry in saved.items() if path != removed and not entry.get("pending")]
            self.assertEqual(len(committed), 2)
            status = json.loads(status_path.read_text(encoding="utf-8"))
            self.assertEqual(status["status"], "deferred")
            self.assertEqual(status["items_processed"], 2)
            self.assertIn("503", status["last_error"])

    def test_concurrent_shutdown_stops_submissions_persists_completed_and_skips_deletions(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            docs_dir = Path(tmpdir) / "ingest"
            docs_dir.mkdir()
            for idx in range(20):
                (docs_dir / f"doc_{idx:03d}.txt").write_text(f"Document {idx}", encoding="utf-8")
            removed = str(docs_dir / "removed.txt")
            state_path = Path(tmpdir) / "config" / "state.json"
            state_path.parent.mkdir(parents=True, exist_ok=True)
            state_path.write_text(json.dumps({removed: {"mtime": 100.0, "id": "doc-removed"}}), encoding="utf-8")
            status_path = Path(tmpdir) / "status" / "docs-worker.json"

            lock = threading.Lock()
            calls = 0

            def fake_post(url, json=None, timeout=35):
                nonlocal calls
                if url.endswith("/delete"):
                    raise AssertionError("Deletions must be skipped on shutdown")
                with lock:
                    calls += 1
                    n = calls
                    if n == 3:
                        worker._shutdown_requested = True
                time.sleep(0.01)
                return _FakeResponse(200, {"memory": {"id": f"doc-ok-{n}"}})

            with (
                patch.object(worker, "DOCS_DIR", str(docs_dir)),
                patch.object(worker, "STATE_PATH", str(state_path)),
                patch.object(worker, "STATUS_PATH", str(status_path)),
                patch.object(worker, "DOCS_MEMORY_CONCURRENCY", 4),
                patch.object(worker, "_extraction_retries", {}),
                patch.object(worker, "_shutdown_requested", False),
                patch.object(worker.session, "post", side_effect=fake_post),
            ):
                worker.scan_directory({"content_limit": 100000, "source_paths": []})

            self.assertLess(calls, 20)
            saved = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertIn(removed, saved)
            committed = [entry for path, entry in saved.items() if path != removed and not entry.get("pending")]
            self.assertEqual(len(committed), calls)

    def test_concurrent_pending_sidecar_recorded_before_remember_and_404_recreate(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            docs_dir = Path(tmpdir) / "ingest"
            docs_dir.mkdir()
            new_paths = []
            recreate_paths = []
            initial_state = {}
            for idx in range(4):
                p = docs_dir / f"new_{idx}.txt"
                p.write_text(f"New doc {idx}", encoding="utf-8")
                new_paths.append(str(p))
            for idx in range(4):
                p = docs_dir / f"stale_{idx}.txt"
                p.write_text(f"Stale doc {idx}", encoding="utf-8")
                os.utime(p, (2000, 2000))
                recreate_paths.append(str(p))
                initial_state[str(p)] = {"mtime": 1000.0, "id": f"stale-id-{idx}"}

            state_path = Path(tmpdir) / "config" / "state.json"
            state_path.parent.mkdir(parents=True, exist_ok=True)
            state_path.write_text(json.dumps(initial_state), encoding="utf-8")
            status_path = Path(tmpdir) / "status" / "docs-worker.json"
            pending_sidecar = state_path.parent / "state.pending"

            lock = threading.Lock()
            seen_pending_before_remember = {}
            counter = 0

            def fake_post(url, json=None, timeout=35):
                nonlocal counter
                file_path = json["metadata"]["file_path"]
                if url.endswith("/update"):
                    return _FakeResponse(404, {"detail": "not found"})
                if url.endswith("/remember"):
                    pending_lines = (
                        [json_loads(line) for line in pending_sidecar.read_text(encoding="utf-8").splitlines() if line.strip()]
                        if pending_sidecar.exists()
                        else []
                    )
                    with lock:
                        seen_pending_before_remember[file_path] = file_path in pending_lines
                        counter += 1
                        mem_id = f"doc-new-{counter}"
                    time.sleep(0.01)
                    return _FakeResponse(200, {"memory": {"id": mem_id}})
                raise AssertionError(f"Unexpected URL: {url}")

            json_loads = json.loads
            with (
                patch.object(worker, "DOCS_DIR", str(docs_dir)),
                patch.object(worker, "STATE_PATH", str(state_path)),
                patch.object(worker, "STATUS_PATH", str(status_path)),
                patch.object(worker, "DOCS_MEMORY_CONCURRENCY", 4),
                patch.object(worker, "_extraction_retries", {}),
                patch.object(worker, "STATE_FLUSH_INTERVAL", 50),
                patch.object(worker, "STATE_FLUSH_MAX_SECONDS", 60.0),
                patch.object(worker.session, "post", side_effect=fake_post),
            ):
                worker.scan_directory({"content_limit": 100000, "source_paths": []})

            all_paths = set(new_paths + recreate_paths)
            self.assertEqual(set(seen_pending_before_remember.keys()), all_paths)
            self.assertTrue(all(seen_pending_before_remember.values()))
            self.assertFalse(pending_sidecar.exists())
            saved = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(set(saved.keys()), all_paths)

    def test_delete_from_memory_treats_404_as_already_deleted_and_500_as_failure(self):
        with patch.object(worker.session, "post", return_value=_FakeResponse(404, {"detail": "Memory not found"})) as post_mock:
            self.assertTrue(worker.delete_from_memory("/tmp/docs/gone.txt", memory_id="42"))
        post_mock.assert_called_once()
        self.assertTrue(post_mock.call_args.args[0].endswith("/delete"))

        def search_then_404(url, json=None, timeout=35):
            if url.endswith("/search"):
                return _FakeResponse(200, {"results": [{"id": "42"}]})
            if url.endswith("/delete"):
                return _FakeResponse(404, {"detail": "Memory not found"})
            raise AssertionError(f"Unexpected URL: {url}")

        with patch.object(worker.session, "post", side_effect=search_then_404):
            self.assertTrue(worker.delete_from_memory("/tmp/docs/gone.txt"))

        with patch.object(worker.session, "post", return_value=_FakeResponse(500, {"detail": "db error"})):
            self.assertFalse(worker.delete_from_memory("/tmp/docs/err.txt", memory_id="42"))

    def test_update_of_superseded_memory_is_not_a_failure(self):
        response = _FakeResponse(409, {"detail": "already been superseded"})
        with patch.object(worker.session, "post", return_value=response) as post:
            result = worker.push_to_memory("/data/ingest/a.txt", "hello", 100.0, 1000, "42")
        self.assertEqual((result.status, result.memory_id), (worker.PUSH_OK, "42"))
        post.assert_called_once()

    def test_mark_pending_during_active_flush_survives_sidecar_rotation_and_reloads(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            state_path = Path(tmpdir) / "config" / "state.json"
            pending_sidecar = state_path.parent / "state.pending"
            state = {"/data/ingest/committed.txt": {"mtime": 100.0, "id": "doc-1"}}
            state_lock = threading.RLock()
            checkpointer = worker.StateCheckpointer(
                state,
                flush_interval=1,
                flush_max_seconds=60.0,
                on_flush=worker._clear_pending_sidecar,
                lock=state_lock,
            )

            flush_entered = threading.Event()
            allow_flush_finish = threading.Event()
            real_save_state = worker.save_state
            save_calls = {"count": 0}

            def paused_save_state(snapshot):
                save_calls["count"] += 1
                if save_calls["count"] == 1:
                    flush_entered.set()
                    self.assertTrue(allow_flush_finish.wait(timeout=5.0))
                return real_save_state(snapshot)

            with (
                patch.object(worker, "STATE_PATH", str(state_path)),
                patch.object(worker, "save_state", side_effect=paused_save_state),
            ):
                worker._append_pending_path("/data/ingest/committed.txt")
                checkpointer.record_dirty()

                flush_thread = threading.Thread(target=checkpointer.flush)
                flush_thread.start()
                self.assertTrue(flush_entered.wait(timeout=5.0))

                # state_lock must NOT be held while save_state is running.
                acquired = state_lock.acquire(blocking=False)
                self.assertTrue(acquired, "state_lock should not be held during save_state")
                try:
                    state["/data/ingest/in_flight.txt"] = {"mtime": 0, "id": None, "pending": True}
                    checkpointer.record_pending()
                finally:
                    state_lock.release()

                worker._append_pending_path("/data/ingest/in_flight.txt")
                allow_flush_finish.set()
                flush_thread.join(timeout=5.0)
                self.assertFalse(flush_thread.is_alive())

                # Pending sidecar must survive because a newer append happened after snapshot capture.
                self.assertTrue(pending_sidecar.exists())
                reloaded = worker.load_state()
                self.assertEqual(reloaded["/data/ingest/in_flight.txt"], {"mtime": 0, "id": None, "pending": True})
                self.assertEqual(reloaded["/data/ingest/committed.txt"], {"mtime": 0, "id": None, "pending": True})

                # A subsequent flush with no intervening pending appends clears state.pending cleanly.
                checkpointer.record_dirty()
                self.assertTrue(checkpointer.flush())
                self.assertFalse(pending_sidecar.exists())
                worker._close_pending_sidecar_handle()

    def test_concurrent_flushes_coalesce_and_preserve_higher_generation_snapshot(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            state_path = Path(tmpdir) / "config" / "state.json"
            state = {"/data/ingest/doc.txt": {"mtime": 100.0, "id": "gen-1"}}
            state_lock = threading.RLock()
            checkpointer = worker.StateCheckpointer(
                state,
                flush_interval=1,
                flush_max_seconds=60.0,
                on_flush=worker._clear_pending_sidecar,
                lock=state_lock,
            )

            first_save_entered = threading.Event()
            release_first_save = threading.Event()
            real_save_state = worker.save_state
            save_calls = {"count": 0}

            def staged_save_state(snapshot):
                save_calls["count"] += 1
                if save_calls["count"] == 1:
                    first_save_entered.set()
                    self.assertTrue(release_first_save.wait(timeout=5.0))
                return real_save_state(snapshot)

            with (
                patch.object(worker, "STATE_PATH", str(state_path)),
                patch.object(worker, "save_state", side_effect=staged_save_state),
            ):
                checkpointer.record_dirty()
                t1 = threading.Thread(target=checkpointer.flush, kwargs={"force": True})
                t1.start()
                self.assertTrue(first_save_entered.wait(timeout=5.0))

                # Update state to generation 2 while t1 is flushing generation 1.
                with state_lock:
                    state["/data/ingest/doc.txt"] = {"mtime": 200.0, "id": "gen-2"}
                    checkpointer.record_dirty()

                # Non-forced overlapping flush coalesces immediately instead of blocking.
                self.assertFalse(checkpointer.flush(force=False))

                # Forced flush waits for _flush_lock and persists generation 2 after generation 1.
                t2_result = {}

                def run_forced_flush():
                    t2_result["flushed"] = checkpointer.flush(force=True)

                t2 = threading.Thread(target=run_forced_flush)
                t2.start()

                release_first_save.set()
                t1.join(timeout=5.0)
                t2.join(timeout=5.0)
                self.assertFalse(t1.is_alive())
                self.assertFalse(t2.is_alive())
                self.assertTrue(t2_result.get("flushed"))

                saved = json.loads(state_path.read_text(encoding="utf-8"))
                self.assertEqual(saved["/data/ingest/doc.txt"], {"mtime": 200.0, "id": "gen-2"})
                self.assertEqual(save_calls["count"], 2)
                worker._close_pending_sidecar_handle()


if __name__ == "__main__":
    unittest.main()
