import errno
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


_ensure_optional_stubs()
spec = importlib.util.spec_from_file_location("obsidian_worker_under_test", Path(__file__).with_name("watch_obsidian.py"))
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


class ObsidianWorkerTests(unittest.TestCase):
    def test_obs1_crash_after_three_writes_persists_all_three_memory_ids(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            vault_dir = Path(tmpdir) / "obsidian"
            vault_dir.mkdir()
            for idx in range(4):
                (vault_dir / f"note_{idx}.md").write_text(f"# Note {idx}\nBody", encoding="utf-8")

            state_path = Path(tmpdir) / "config" / "state.json"
            status_path = Path(tmpdir) / "status" / "obsidian-worker.json"

            calls = {"count": 0}

            def fake_post(url, json=None, timeout=35):
                self.assertTrue(url.endswith("/remember"))
                calls["count"] += 1
                if calls["count"] == 4:
                    raise SystemExit("simulated crash on 4th note")
                return _FakeResponse(200, {"memory": {"id": f"obs-mem-{calls['count']}"}})

            with (
                patch.object(worker, "OBSIDIAN_DIR", str(vault_dir)),
                patch.object(worker, "STATE_PATH", str(state_path)),
                patch.object(worker, "STATUS_PATH", str(status_path)),
                patch.object(worker, "OBSIDIAN_MEMORY_CONCURRENCY", 1),
                patch.object(worker.session, "post", side_effect=fake_post),
            ):
                with self.assertRaises(SystemExit):
                    worker.scan_directory({"content_limit": 100000, "vault_path": ""})

            saved = json.loads(state_path.read_text(encoding="utf-8"))
            committed = {path: entry for path, entry in saved.items() if not entry.get("pending")}
            pending = {path: entry for path, entry in saved.items() if entry.get("pending")}
            self.assertEqual(len(committed), 3)
            self.assertEqual(sorted(entry["id"] for entry in committed.values()), ["obs-mem-1", "obs-mem-2", "obs-mem-3"])
            self.assertEqual(len(pending), 1)

    def test_classify_http_status_and_push_errors(self):
        for code in (400, 413, 422):
            self.assertEqual(worker.classify_http_status(code), worker.PERMANENT_FAILURE)
        # 401/403 are worker-wide auth failures, not per-file defects.
        for code in (401, 403, 404, 408, 429, 500, 502, 503, 504):
            self.assertEqual(worker.classify_http_status(code), worker.TRANSIENT_FAILURE)

        with patch.object(worker.session, "post", side_effect=TimeoutError("backend timeout")):
            result = worker.push_to_memory("/data/obsidian/a.md", "hello", 100.0, 1000)
        self.assertEqual(result.status, worker.TRANSIENT_FAILURE)

        with patch.object(worker.session, "post", return_value=_FakeResponse(422, {"detail": "invalid note"})):
            result = worker.push_to_memory("/data/obsidian/a.md", "hello", 100.0, 1000)
        self.assertEqual(result.status, worker.PERMANENT_FAILURE)
        self.assertIn("422", result.error)

    def test_http_422_isolates_bad_note_ingests_valid_notes_and_runs_deletions(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            vault_dir = Path(tmpdir) / "obsidian"
            vault_dir.mkdir()
            bad_note = vault_dir / "01_bad.md"
            good_note_a = vault_dir / "02_good_a.md"
            good_note_b = vault_dir / "03_good_b.md"
            bad_note.write_text("# Bad\nRejected", encoding="utf-8")
            good_note_a.write_text("# Good A\nBody", encoding="utf-8")
            good_note_b.write_text("# Good B\nBody", encoding="utf-8")

            removed_note = str(vault_dir / "removed.md")
            state_path = Path(tmpdir) / "config" / "state.json"
            state_path.parent.mkdir(parents=True, exist_ok=True)
            state_path.write_text(
                json.dumps({removed_note: {"mtime": 100.0, "id": "obs-removed"}}),
                encoding="utf-8",
            )
            status_path = Path(tmpdir) / "status" / "obsidian-worker.json"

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
                    return _FakeResponse(200, {"memory": {"id": f"obs-{call_num}"}})
                raise AssertionError(f"Unexpected URL: {url}")

            with (
                patch.object(worker, "OBSIDIAN_DIR", str(vault_dir)),
                patch.object(worker, "STATE_PATH", str(state_path)),
                patch.object(worker, "STATUS_PATH", str(status_path)),
                patch.object(worker.session, "post", side_effect=fake_post),
            ):
                worker.scan_directory({"content_limit": 100000, "vault_path": ""})

            all_paths = {str(bad_note), str(good_note_a), str(good_note_b)}
            self.assertIsNotNone(bad_path["value"])
            self.assertEqual(set(stored_paths), all_paths - {bad_path["value"]})
            self.assertEqual(deleted_ids, ["obs-removed"])

            saved = json.loads(state_path.read_text(encoding="utf-8"))
            for path in all_paths - {bad_path["value"]}:
                self.assertIn(path, saved)
            self.assertNotIn(bad_path["value"], saved)
            self.assertNotIn(removed_note, saved)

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
                    vault_dir = Path(tmpdir) / "obsidian"
                    vault_dir.mkdir()
                    note_a = vault_dir / "a.md"
                    note_b = vault_dir / "b.md"
                    note_a.write_text("# A", encoding="utf-8")
                    note_b.write_text("# B", encoding="utf-8")

                    removed_note = str(vault_dir / "removed.md")
                    state_path = Path(tmpdir) / "config" / "state.json"
                    state_path.parent.mkdir(parents=True, exist_ok=True)
                    state_path.write_text(
                        json.dumps({removed_note: {"mtime": 100.0, "id": "obs-removed"}}),
                        encoding="utf-8",
                    )
                    status_path = Path(tmpdir) / "status" / "obsidian-worker.json"

                    post_calls = []

                    def fake_post(url, json=None, timeout=35):
                        post_calls.append(url)
                        if failure_mode == "http_503":
                            return _FakeResponse(503, {"detail": "service unavailable"})
                        raise TimeoutError("request timed out")

                    with (
                        patch.object(worker, "OBSIDIAN_DIR", str(vault_dir)),
                        patch.object(worker, "STATE_PATH", str(state_path)),
                        patch.object(worker, "STATUS_PATH", str(status_path)),
                        patch.object(worker, "OBSIDIAN_MEMORY_CONCURRENCY", 1),
                        patch.object(worker.session, "post", side_effect=fake_post),
                    ):
                        worker.scan_directory({"content_limit": 100000, "vault_path": ""})

                    self.assertEqual(len(post_calls), 1)
                    self.assertTrue(post_calls[0].endswith("/remember"))

                    saved = json.loads(state_path.read_text(encoding="utf-8"))
                    self.assertIn(removed_note, saved)

                    status = json.loads(status_path.read_text(encoding="utf-8"))
                    self.assertEqual(status["status"], "deferred")
                    self.assertTrue(status.get("last_error"))

    def test_corrupt_state_quarantines_paginates_memories_and_updates_without_remember(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            vault_dir = Path(tmpdir) / "obsidian"
            vault_dir.mkdir()
            changed_note = vault_dir / "changed.md"
            unchanged_note = vault_dir / "unchanged.md"
            changed_note.write_text("# Updated", encoding="utf-8")
            unchanged_note.write_text("# Same", encoding="utf-8")
            os.utime(changed_note, (2000, 2000))
            os.utime(unchanged_note, (1000, 1000))

            state_path = Path(tmpdir) / "config" / "state.json"
            state_path.parent.mkdir(parents=True, exist_ok=True)
            state_path.write_text("{corrupt json", encoding="utf-8")
            status_path = Path(tmpdir) / "status" / "obsidian-worker.json"

            # Build 255 backend rows ordered DESC so limit=250 requires two pages via before_id.
            backend_rows = []
            for mem_id in range(255, 0, -1):
                if mem_id == 250:
                    path = str(unchanged_note)
                    mtime = "1000.0"
                elif mem_id == 3:
                    path = str(changed_note)
                    mtime = "1000.0"
                else:
                    path = str(vault_dir / f"other_{mem_id}.md")
                    mtime = "1000.0"
                backend_rows.append({"id": mem_id, "document": "x", "metadata": {"file_path": path, "mtime": mtime}})

            get_calls = []

            def fake_get(url, params=None, timeout=35):
                self.assertTrue(url.endswith("/memories/obsidian"))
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
                patch.object(worker, "OBSIDIAN_DIR", str(vault_dir)),
                patch.object(worker, "STATE_PATH", str(state_path)),
                patch.object(worker, "STATUS_PATH", str(status_path)),
                patch.object(worker.session, "get", side_effect=fake_get),
                patch.object(worker.session, "post", side_effect=fake_post),
            ):
                worker.scan_directory({"content_limit": 100000, "vault_path": ""})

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
            self.assertEqual(update_calls[0][1]["metadata"]["file_path"], str(changed_note))

            saved = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(saved[str(changed_note)]["id"], "3")
            self.assertEqual(saved[str(changed_note)]["mtime"], 2000.0)
            self.assertEqual(saved[str(unchanged_note)]["id"], "250")

    def test_corrupt_state_aborts_when_reconciliation_fails_and_retries_next_cycle(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            vault_dir = Path(tmpdir) / "obsidian"
            vault_dir.mkdir()
            note_path = vault_dir / "journal.md"
            note_path.write_text("# Updated journal", encoding="utf-8")
            os.utime(note_path, (2000, 2000))

            state_path = Path(tmpdir) / "config" / "state.json"
            state_path.parent.mkdir(parents=True, exist_ok=True)
            state_path.write_text("not-json", encoding="utf-8")
            status_path = Path(tmpdir) / "status" / "obsidian-worker.json"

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
                            {"id": 88, "document": "old", "metadata": {"file_path": str(note_path), "mtime": "1000.0"}}
                        ],
                    },
                )

            post_calls = []

            def fake_post(url, json=None, timeout=35):
                post_calls.append((url, dict(json)))
                return _FakeResponse(200, {"success": True})

            with (
                patch.object(worker, "OBSIDIAN_DIR", str(vault_dir)),
                patch.object(worker, "STATE_PATH", str(state_path)),
                patch.object(worker, "STATUS_PATH", str(status_path)),
                patch.object(worker.session, "get", side_effect=fake_get),
                patch.object(worker.session, "post", side_effect=fake_post),
            ):
                # Cycle 1: reconciliation fails -> abort without POSTs or writing {}
                worker.scan_directory({"content_limit": 100000, "vault_path": ""})
                self.assertEqual(post_calls, [])
                self.assertFalse(state_path.exists())
                status1 = json.loads(status_path.read_text(encoding="utf-8"))
                self.assertEqual(status1["status"], "deferred")

                # Cycle 2: reconciliation succeeds -> updates existing ID 88 without /remember
                worker.scan_directory({"content_limit": 100000, "vault_path": ""})
                self.assertEqual(len(post_calls), 1)
                self.assertTrue(post_calls[0][0].endswith("/update"))
                self.assertEqual(post_calls[0][1]["id"], "88")
                status2 = json.loads(status_path.read_text(encoding="utf-8"))
                self.assertEqual(status2["status"], "idle")

    def test_crash_after_remember_before_final_save_reconciles_pending_without_duplicate(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            vault_dir = Path(tmpdir) / "obsidian"
            vault_dir.mkdir()
            note_path = vault_dir / "idea.md"
            note_path.write_text("# Idea body", encoding="utf-8")
            os.utime(note_path, (1500, 1500))

            state_path = Path(tmpdir) / "config" / "state.json"
            status_path = Path(tmpdir) / "status" / "obsidian-worker.json"

            backend_memories = []

            def fake_post_cycle1(url, json=None, timeout=35):
                self.assertTrue(url.endswith("/remember"))
                backend_memories.append(
                    {"id": 301, "document": json["content"], "metadata": dict(json["metadata"])}
                )
                return _FakeResponse(200, {"memory": {"id": 301}})

            def crash_on_final_save(state):
                raise SystemExit("simulated crash after /remember before final save_state")

            with (
                patch.object(worker, "OBSIDIAN_DIR", str(vault_dir)),
                patch.object(worker, "STATE_PATH", str(state_path)),
                patch.object(worker, "STATUS_PATH", str(status_path)),
                patch.object(worker.session, "post", side_effect=fake_post_cycle1),
                patch.object(worker, "save_state", side_effect=crash_on_final_save),
            ):
                with self.assertRaises(SystemExit):
                    worker.scan_directory({"content_limit": 100000, "vault_path": ""})

            pending_sidecar = state_path.parent / "state.pending"
            self.assertTrue(pending_sidecar.exists())
            pending_lines = [json.loads(line) for line in pending_sidecar.read_text(encoding="utf-8").splitlines() if line.strip()]
            self.assertIn(str(note_path), pending_lines)

            def fake_get(url, params=None, timeout=35):
                self.assertTrue(url.endswith("/memories/obsidian"))
                return _FakeResponse(200, {"success": True, "memories": list(backend_memories)})

            cycle2_posts = []

            def fake_post_cycle2(url, json=None, timeout=35):
                cycle2_posts.append((url, dict(json)))
                if url.endswith("/update"):
                    return _FakeResponse(200, {"success": True})
                raise AssertionError(f"Expected /update without duplicate /remember, got {url}")

            with (
                patch.object(worker, "OBSIDIAN_DIR", str(vault_dir)),
                patch.object(worker, "STATE_PATH", str(state_path)),
                patch.object(worker, "STATUS_PATH", str(status_path)),
                patch.object(worker.session, "get", side_effect=fake_get),
                patch.object(worker.session, "post", side_effect=fake_post_cycle2),
            ):
                worker.scan_directory({"content_limit": 100000, "vault_path": ""})

            self.assertEqual(len(cycle2_posts), 1)
            self.assertTrue(cycle2_posts[0][0].endswith("/update"))
            self.assertEqual(cycle2_posts[0][1]["id"], "301")
            self.assertEqual(len(backend_memories), 1)
            self.assertFalse(pending_sidecar.exists())

            recovered_state = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(recovered_state[str(note_path)], {"mtime": 1500.0, "id": "301"})

    def test_simulated_sigkill_reconciles_state_pending_sidecar_without_duplicate_remember(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            vault_dir = Path(tmpdir) / "obsidian"
            vault_dir.mkdir()
            committed_note = vault_dir / "committed.md"
            committed_note.write_text("# Committed", encoding="utf-8")
            os.utime(committed_note, (1000, 1000))
            killed_note = vault_dir / "killed.md"
            killed_note.write_text("# Killed mid-batch", encoding="utf-8")
            os.utime(killed_note, (1600, 1600))

            state_path = Path(tmpdir) / "config" / "state.json"
            state_path.parent.mkdir(parents=True, exist_ok=True)
            state_path.write_text(
                json.dumps({str(committed_note): {"mtime": 1000.0, "id": "obs-100"}}),
                encoding="utf-8",
            )
            pending_sidecar = state_path.parent / "state.pending"
            pending_sidecar.write_text(f"{json.dumps(str(killed_note))}\n", encoding="utf-8")
            status_path = Path(tmpdir) / "status" / "obsidian-worker.json"

            def fake_get(url, params=None, timeout=35):
                self.assertTrue(url.endswith("/memories/obsidian"))
                return _FakeResponse(
                    200,
                    {
                        "success": True,
                        "memories": [
                            {"id": 100, "document": "x", "metadata": {"file_path": str(committed_note), "mtime": "1000.0"}},
                            {"id": 405, "document": "y", "metadata": {"file_path": str(killed_note), "mtime": "1600.0"}},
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
                patch.object(worker, "OBSIDIAN_DIR", str(vault_dir)),
                patch.object(worker, "STATE_PATH", str(state_path)),
                patch.object(worker, "STATUS_PATH", str(status_path)),
                patch.object(worker.session, "get", side_effect=fake_get),
                patch.object(worker.session, "post", side_effect=fake_post),
            ):
                worker.scan_directory({"content_limit": 100000, "vault_path": ""})

            self.assertEqual(len(posts), 1)
            self.assertTrue(posts[0][0].endswith("/update"))
            self.assertEqual(posts[0][1]["id"], "405")
            self.assertFalse(pending_sidecar.exists())

            recovered = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(recovered[str(committed_note)], {"mtime": 1000.0, "id": "obs-100"})
            self.assertEqual(recovered[str(killed_note)], {"mtime": 1600.0, "id": "405"})

    def test_batched_state_flushes_bound_os_replace_count(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            vault_dir = Path(tmpdir) / "obsidian"
            vault_dir.mkdir()
            n_files = 120
            for idx in range(n_files):
                (vault_dir / f"note_{idx:03d}.md").write_text(f"# Note {idx}\nBody", encoding="utf-8")

            state_path = Path(tmpdir) / "config" / "state.json"
            status_path = Path(tmpdir) / "status" / "obsidian-worker.json"

            counter = {"n": 0}

            def fake_post(url, json=None, timeout=35):
                counter["n"] += 1
                return _FakeResponse(200, {"memory": {"id": f"obs-mem-{counter['n']}"}})

            real_replace = os.replace
            state_replaces = {"count": 0}

            def spy_replace(src, dst):
                if os.path.abspath(dst) == os.path.abspath(str(state_path)):
                    state_replaces["count"] += 1
                return real_replace(src, dst)

            with (
                patch.object(worker, "OBSIDIAN_DIR", str(vault_dir)),
                patch.object(worker, "STATE_PATH", str(state_path)),
                patch.object(worker, "STATUS_PATH", str(status_path)),
                patch.object(worker, "STATE_FLUSH_INTERVAL", 50),
                patch.object(worker, "STATE_FLUSH_MAX_SECONDS", 60.0),
                patch.object(worker.session, "post", side_effect=fake_post),
                patch.object(worker.os, "replace", side_effect=spy_replace),
            ):
                worker.scan_directory({"content_limit": 100000, "vault_path": ""})

            self.assertLessEqual(state_replaces["count"], math.ceil(n_files / 50) + 1)
            self.assertGreaterEqual(state_replaces["count"], math.ceil(n_files / 50))
            saved = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(len(saved), n_files)
            self.assertFalse((state_path.parent / "state.pending").exists())

    def test_idle_scan_performs_zero_state_os_replace_calls(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            vault_dir = Path(tmpdir) / "obsidian"
            vault_dir.mkdir()
            note_path = vault_dir / "unchanged.md"
            note_path.write_text("# Same note", encoding="utf-8")
            mtime = os.lstat(note_path).st_mtime

            state_path = Path(tmpdir) / "config" / "state.json"
            state_path.parent.mkdir(parents=True, exist_ok=True)
            state_path.write_text(
                json.dumps({str(note_path): {"mtime": mtime, "id": "obs-1"}}),
                encoding="utf-8",
            )
            status_path = Path(tmpdir) / "status" / "obsidian-worker.json"

            real_replace = os.replace
            state_replaces = {"count": 0}

            def spy_replace(src, dst):
                if os.path.abspath(dst) == os.path.abspath(str(state_path)):
                    state_replaces["count"] += 1
                return real_replace(src, dst)

            with (
                patch.object(worker, "OBSIDIAN_DIR", str(vault_dir)),
                patch.object(worker, "STATE_PATH", str(state_path)),
                patch.object(worker, "STATUS_PATH", str(status_path)),
                patch.object(worker.os, "replace", side_effect=spy_replace),
            ):
                worker.scan_directory({"content_limit": 100000, "vault_path": ""})

            self.assertEqual(state_replaces["count"], 0)

    def test_update_404_falls_back_to_remember_and_persists_new_id(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            vault_dir = Path(tmpdir) / "obsidian"
            vault_dir.mkdir()
            note_path = vault_dir / "daily.md"
            note_path.write_text("Updated note body", encoding="utf-8")
            os.utime(note_path, (2000, 2000))

            state_path = Path(tmpdir) / "config" / "state.json"
            state_path.parent.mkdir(parents=True, exist_ok=True)
            state_path.write_text(json.dumps({str(note_path): {"mtime": 1000, "id": "stale-obs-1"}}), encoding="utf-8")
            status_path = Path(tmpdir) / "status" / "obsidian-worker.json"

            requests_seen = []

            def fake_post(url, json=None, timeout=35):
                requests_seen.append((url, dict(json)))
                if url.endswith("/update"):
                    return _FakeResponse(404, {"detail": "Memory not found"})
                if url.endswith("/remember"):
                    return _FakeResponse(200, {"memory": {"id": "obs-recreated-7"}})
                raise AssertionError(f"Unexpected URL: {url}")

            with (
                patch.object(worker, "OBSIDIAN_DIR", str(vault_dir)),
                patch.object(worker, "STATE_PATH", str(state_path)),
                patch.object(worker, "STATUS_PATH", str(status_path)),
                patch.object(worker.session, "post", side_effect=fake_post),
            ):
                worker.scan_directory({"content_limit": 100000, "vault_path": ""})

            self.assertEqual(len(requests_seen), 2)
            self.assertTrue(requests_seen[0][0].endswith("/update"))
            self.assertEqual(requests_seen[0][1]["id"], "stale-obs-1")
            self.assertTrue(requests_seen[1][0].endswith("/remember"))
            self.assertNotIn("id", requests_seen[1][1])

            saved = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(saved[str(note_path)]["id"], "obs-recreated-7")

    def test_delete_checkpoints_after_each_item(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            vault_dir = Path(tmpdir) / "obsidian"
            vault_dir.mkdir()
            state_path = Path(tmpdir) / "config" / "state.json"
            state_path.parent.mkdir(parents=True, exist_ok=True)
            state_path.write_text(
                json.dumps(
                    {
                        str(vault_dir / "a.md"): {"mtime": 100, "id": "obs-a"},
                        str(vault_dir / "b.md"): {"mtime": 100, "id": "obs-b"},
                    }
                ),
                encoding="utf-8",
            )
            status_path = Path(tmpdir) / "status" / "obsidian-worker.json"

            (vault_dir / ".mounted").touch()  # An empty mount is protected from deletion.
            delete_calls = {"count": 0}

            def fake_delete(_path, _memory_id):
                delete_calls["count"] += 1
                if delete_calls["count"] == 2:
                    raise SystemExit("simulated crash on 2nd delete")
                return True

            with (
                patch.object(worker, "OBSIDIAN_DIR", str(vault_dir)),
                patch.object(worker, "STATE_PATH", str(state_path)),
                patch.object(worker, "STATUS_PATH", str(status_path)),
                patch.object(worker, "OBSIDIAN_MEMORY_CONCURRENCY", 1),
                patch.object(worker, "delete_from_memory", side_effect=fake_delete),
            ):
                with self.assertRaises(SystemExit):
                    worker.scan_directory({"content_limit": 100000, "vault_path": ""})

            saved = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(len(saved), 1)

    def test_missing_required_mount_defers_scan_before_state_changes(self):
        with (
            patch.dict(os.environ, {"OBSIDIAN_REQUIRED_MOUNTS": "/data/obsidian/remote"}),
            patch.object(worker.os.path, "ismount", return_value=False),
            patch.object(worker, "load_state") as load,
            patch.object(worker, "save_status") as save,
        ):
            worker.scan_directory({})
        load.assert_not_called()
        status = save.call_args.args[0]
        self.assertEqual(status["status"], "waiting")
        self.assertIn("/data/obsidian/remote", status["last_error"])

    def test_unset_required_mounts_scans_normally(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            vault_dir = Path(tmpdir) / "obsidian"
            vault_dir.mkdir()
            note_path = vault_dir / "note.md"
            note_path.write_text("# Hello", encoding="utf-8")
            state_path = Path(tmpdir) / "config" / "state.json"
            status_path = Path(tmpdir) / "status" / "obsidian-worker.json"

            env_without_mounts = {k: v for k, v in os.environ.items() if k != "OBSIDIAN_REQUIRED_MOUNTS"}
            with (
                patch.dict(os.environ, env_without_mounts, clear=True),
                patch.object(worker.os.path, "ismount") as ismount_mock,
                patch.object(worker, "OBSIDIAN_DIR", str(vault_dir)),
                patch.object(worker, "STATE_PATH", str(state_path)),
                patch.object(worker, "STATUS_PATH", str(status_path)),
                patch.object(
                    worker.session,
                    "post",
                    return_value=_FakeResponse(200, {"memory": {"id": "obs-1"}}),
                ),
            ):
                worker.scan_directory({"content_limit": 100000, "vault_path": ""})

            ismount_mock.assert_not_called()
            status = json.loads(status_path.read_text(encoding="utf-8"))
            self.assertEqual(status["status"], "idle")
            self.assertEqual(status["items_processed"], 1)

    def test_empty_vault_with_tracked_notes_waits_without_deleting(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            vault_dir = Path(tmpdir) / "obsidian"
            vault_dir.mkdir()
            state_path = Path(tmpdir) / "config" / "state.json"
            state_path.parent.mkdir(parents=True, exist_ok=True)
            initial_state = {
                str(vault_dir / f"note_{idx}.md"): {"mtime": 100, "id": f"obs-{idx}"}
                for idx in range(5)
            }
            state_path.write_text(json.dumps(initial_state), encoding="utf-8")
            status_path = Path(tmpdir) / "status" / "obsidian-worker.json"

            with (
                patch.object(worker, "OBSIDIAN_DIR", str(vault_dir)),
                patch.object(worker, "STATE_PATH", str(state_path)),
                patch.object(worker, "STATUS_PATH", str(status_path)),
                patch.object(worker, "delete_from_memory") as delete_mock,
            ):
                worker.scan_directory({"content_limit": 100000, "vault_path": ""})

            delete_mock.assert_not_called()
            self.assertEqual(json.loads(state_path.read_text(encoding="utf-8")), initial_state)
            status = json.loads(status_path.read_text(encoding="utf-8"))
            self.assertEqual(status["status"], "waiting")
            self.assertIn("Empty vault path", status["last_error"])

    def test_empty_vault_with_empty_state_completes_idle(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            vault_dir = Path(tmpdir) / "obsidian"
            vault_dir.mkdir()
            state_path = Path(tmpdir) / "config" / "state.json"
            status_path = Path(tmpdir) / "status" / "obsidian-worker.json"

            with (
                patch.object(worker, "OBSIDIAN_DIR", str(vault_dir)),
                patch.object(worker, "STATE_PATH", str(state_path)),
                patch.object(worker, "STATUS_PATH", str(status_path)),
                patch.object(worker, "delete_from_memory") as delete_mock,
            ):
                worker.scan_directory({"content_limit": 100000, "vault_path": ""})

            delete_mock.assert_not_called()
            status = json.loads(status_path.read_text(encoding="utf-8"))
            self.assertEqual(status["status"], "idle")
            self.assertEqual(status["items_processed"], 0)
            self.assertEqual(status["items_deleted"], 0)
            self.assertEqual(status["details"], {"skipped_roots": [], "protected_files": 0, "failed_files": []})

    def test_unreadable_vault_root_waits_without_deleting(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            vault_dir = Path(tmpdir) / "obsidian"
            vault_dir.mkdir()
            state_path = Path(tmpdir) / "config" / "state.json"
            state_path.parent.mkdir(parents=True, exist_ok=True)
            initial_state = {
                str(vault_dir / f"note_{idx}.md"): {"mtime": 100, "id": f"obs-{idx}"}
                for idx in range(5)
            }
            state_path.write_text(json.dumps(initial_state), encoding="utf-8")
            status_path = Path(tmpdir) / "status" / "obsidian-worker.json"

            with (
                patch.object(worker, "OBSIDIAN_DIR", str(vault_dir)),
                patch.object(worker, "STATE_PATH", str(state_path)),
                patch.object(worker, "STATUS_PATH", str(status_path)),
                patch.object(worker.os, "listdir", side_effect=PermissionError(13, "Permission denied", str(vault_dir))),
                patch.object(worker, "delete_from_memory") as delete_mock,
            ):
                worker.scan_directory({"content_limit": 100000, "vault_path": ""})

            delete_mock.assert_not_called()
            self.assertEqual(json.loads(state_path.read_text(encoding="utf-8")), initial_state)
            status = json.loads(status_path.read_text(encoding="utf-8"))
            self.assertEqual(status["status"], "waiting")
            self.assertIn("Unreadable vault path", status["last_error"])

    def test_unreadable_subdir_protects_subtree_notes_and_reports_details(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            vault_dir = Path(tmpdir) / "obsidian"
            protected_dir = vault_dir / "private"
            readable_dir = vault_dir / "public"
            protected_dir.mkdir(parents=True)
            readable_dir.mkdir(parents=True)
            kept_note = readable_dir / "kept.md"
            kept_note.write_text("# Kept", encoding="utf-8")
            kept_mtime = os.lstat(kept_note).st_mtime

            protected_note = protected_dir / "secret.md"
            removed_public_note = readable_dir / "removed.md"
            state_path = Path(tmpdir) / "config" / "state.json"
            state_path.parent.mkdir(parents=True, exist_ok=True)
            state_path.write_text(
                json.dumps(
                    {
                        str(kept_note): {"mtime": kept_mtime, "id": "obs-kept"},
                        str(protected_note): {"mtime": 100, "id": "obs-secret"},
                        str(removed_public_note): {"mtime": 100, "id": "obs-removed"},
                    }
                ),
                encoding="utf-8",
            )
            status_path = Path(tmpdir) / "status" / "obsidian-worker.json"

            def fake_walk(top, followlinks=False, onerror=None):
                if onerror is not None:
                    onerror(PermissionError(13, "Permission denied", str(protected_dir)))
                yield (str(vault_dir), ["public"], [])
                yield (str(readable_dir), [], ["kept.md"])

            deleted = []

            def fake_delete(path, memory_id):
                deleted.append((path, memory_id))
                return True

            with (
                patch.object(worker, "OBSIDIAN_DIR", str(vault_dir)),
                patch.object(worker, "STATE_PATH", str(state_path)),
                patch.object(worker, "STATUS_PATH", str(status_path)),
                patch.object(worker.os, "walk", side_effect=fake_walk),
                patch.object(worker, "delete_from_memory", side_effect=fake_delete),
            ):
                worker.scan_directory({"content_limit": 100000, "vault_path": ""})

            self.assertEqual(deleted, [(str(removed_public_note), "obs-removed")])
            saved = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertIn(str(protected_note), saved)
            self.assertIn(str(kept_note), saved)
            self.assertNotIn(str(removed_public_note), saved)
            status = json.loads(status_path.read_text(encoding="utf-8"))
            self.assertEqual(status["status"], "idle")
            self.assertEqual(status["items_deleted"], 1)
            self.assertEqual(status["details"]["protected_files"], 1)
            self.assertEqual(
                status["details"]["skipped_roots"],
                [{"path": str(protected_dir), "reason": "walk_error"}],
            )

    def test_child_dir_lstat_oserror_protects_tracked_descendants(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            vault_dir = Path(tmpdir) / "obsidian"
            unavailable_dir = vault_dir / "unavailable"
            healthy_dir = vault_dir / "healthy"
            (unavailable_dir / "nested").mkdir(parents=True)
            healthy_dir.mkdir(parents=True)

            kept_note = healthy_dir / "kept.md"
            kept_note.write_text("# Still here", encoding="utf-8")
            kept_mtime = os.lstat(kept_note).st_mtime
            removed_note = healthy_dir / "removed.md"
            tracked_direct = unavailable_dir / "note1.md"
            tracked_nested = unavailable_dir / "nested" / "note2.md"

            state_path = Path(tmpdir) / "config" / "state.json"
            state_path.parent.mkdir(parents=True, exist_ok=True)
            state_path.write_text(
                json.dumps(
                    {
                        str(kept_note): {"mtime": kept_mtime, "id": "obs-kept"},
                        str(removed_note): {"mtime": 100, "id": "obs-removed"},
                        str(tracked_direct): {"mtime": 100, "id": "obs-direct"},
                        str(tracked_nested): {"mtime": 100, "id": "obs-nested"},
                    }
                ),
                encoding="utf-8",
            )
            status_path = Path(tmpdir) / "status" / "obsidian-worker.json"

            orig_lstat = os.lstat

            def lstat_with_dir_error(path, *args, **kwargs):
                if os.path.normpath(str(path)) == os.path.normpath(str(unavailable_dir)):
                    raise PermissionError(13, "Permission denied", str(unavailable_dir))
                return orig_lstat(path, *args, **kwargs)

            deleted = []

            def fake_delete(path, memory_id):
                deleted.append((path, memory_id))
                return True

            with (
                patch.object(worker, "OBSIDIAN_DIR", str(vault_dir)),
                patch.object(worker, "STATE_PATH", str(state_path)),
                patch.object(worker, "STATUS_PATH", str(status_path)),
                patch.object(worker.os, "lstat", side_effect=lstat_with_dir_error),
                patch.object(worker, "delete_from_memory", side_effect=fake_delete),
            ):
                worker.scan_directory({"content_limit": 100000, "vault_path": ""})

            self.assertEqual(deleted, [(str(removed_note), "obs-removed")])
            saved = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertIn(str(kept_note), saved)
            self.assertIn(str(tracked_direct), saved)
            self.assertIn(str(tracked_nested), saved)
            self.assertNotIn(str(removed_note), saved)
            status = json.loads(status_path.read_text(encoding="utf-8"))
            self.assertEqual(status["status"], "idle")
            self.assertEqual(status["items_deleted"], 1)
            self.assertEqual(status["details"]["protected_files"], 2)
            self.assertEqual(
                status["details"]["skipped_roots"],
                [{"path": str(unavailable_dir), "reason": "walk_error"}],
            )

    def test_note_lstat_transient_oserror_protects_tracked_note(self):
        for err_no, err_msg in ((errno.EIO, "Input/output error"), (errno.ESTALE, "Stale file handle")):
            with self.subTest(errno=err_no):
                with tempfile.TemporaryDirectory() as tmpdir:
                    vault_dir = Path(tmpdir) / "obsidian"
                    vault_dir.mkdir()
                    kept_note = vault_dir / "kept.md"
                    kept_note.write_text("# Still here", encoding="utf-8")
                    flaky_note = vault_dir / "flaky.md"
                    flaky_note.write_text("# Transient error", encoding="utf-8")

                    state_path = Path(tmpdir) / "config" / "state.json"
                    state_path.parent.mkdir(parents=True, exist_ok=True)
                    state_path.write_text(
                        json.dumps(
                            {
                                str(kept_note): {"mtime": os.lstat(kept_note).st_mtime, "id": "obs-kept"},
                                str(flaky_note): {"mtime": os.lstat(flaky_note).st_mtime, "id": "obs-flaky"},
                            }
                        ),
                        encoding="utf-8",
                    )
                    status_path = Path(tmpdir) / "status" / "obsidian-worker.json"

                    orig_lstat = os.lstat

                    def lstat_with_file_error(path, *args, **kwargs):
                        if os.path.normpath(str(path)) == os.path.normpath(str(flaky_note)):
                            raise OSError(err_no, err_msg, str(flaky_note))
                        return orig_lstat(path, *args, **kwargs)

                    mock_post = MagicMock(return_value=_FakeResponse(200, {"success": True}))
                    with (
                        patch.object(worker, "OBSIDIAN_DIR", str(vault_dir)),
                        patch.object(worker, "STATE_PATH", str(state_path)),
                        patch.object(worker, "STATUS_PATH", str(status_path)),
                        patch.object(worker.os, "lstat", side_effect=lstat_with_file_error),
                        patch.object(worker.session, "post", mock_post),
                    ):
                        worker.scan_directory({"content_limit": 100000, "vault_path": ""})

                    mock_post.assert_not_called()
                    saved = json.loads(state_path.read_text(encoding="utf-8"))
                    self.assertIn(str(kept_note), saved)
                    self.assertIn(str(flaky_note), saved)
                    self.assertEqual(saved[str(flaky_note)]["id"], "obs-flaky")

                    status = json.loads(status_path.read_text(encoding="utf-8"))
                    self.assertEqual(status["status"], "idle")
                    self.assertEqual(status["items_deleted"], 0)
                    self.assertEqual(status["details"]["protected_files"], 1)
                    self.assertEqual(status["details"]["skipped_roots"], [])

    def test_note_lstat_enoent_deletes_tracked_note(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            vault_dir = Path(tmpdir) / "obsidian"
            vault_dir.mkdir()
            kept_note = vault_dir / "kept.md"
            kept_note.write_text("# Still here", encoding="utf-8")
            vanished_note = vault_dir / "vanished.md"
            vanished_note.write_text("# Gone mid-scan", encoding="utf-8")

            state_path = Path(tmpdir) / "config" / "state.json"
            state_path.parent.mkdir(parents=True, exist_ok=True)
            state_path.write_text(
                json.dumps(
                    {
                        str(kept_note): {"mtime": os.lstat(kept_note).st_mtime, "id": "obs-kept"},
                        str(vanished_note): {"mtime": os.lstat(vanished_note).st_mtime, "id": "obs-vanished"},
                    }
                ),
                encoding="utf-8",
            )
            status_path = Path(tmpdir) / "status" / "obsidian-worker.json"

            orig_lstat = os.lstat

            def lstat_with_enoent(path, *args, **kwargs):
                if os.path.normpath(str(path)) == os.path.normpath(str(vanished_note)):
                    raise FileNotFoundError(errno.ENOENT, "No such file or directory", str(vanished_note))
                return orig_lstat(path, *args, **kwargs)

            mock_post = MagicMock(return_value=_FakeResponse(200, {"success": True}))
            with (
                patch.object(worker, "OBSIDIAN_DIR", str(vault_dir)),
                patch.object(worker, "STATE_PATH", str(state_path)),
                patch.object(worker, "STATUS_PATH", str(status_path)),
                patch.object(worker.os, "lstat", side_effect=lstat_with_enoent),
                patch.object(worker.session, "post", mock_post),
            ):
                worker.scan_directory({"content_limit": 100000, "vault_path": ""})

            self.assertEqual(mock_post.call_count, 1)
            self.assertTrue(mock_post.call_args.args[0].endswith("/delete"))
            self.assertEqual(mock_post.call_args.kwargs["json"]["id"], "obs-vanished")

            saved = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertIn(str(kept_note), saved)
            self.assertNotIn(str(vanished_note), saved)

            status = json.loads(status_path.read_text(encoding="utf-8"))
            self.assertEqual(status["status"], "idle")
            self.assertEqual(status["items_deleted"], 1)
            self.assertEqual(status["details"]["protected_files"], 0)
            self.assertEqual(status["details"]["skipped_roots"], [])

    def test_walk_onerror_without_filename_protects_entire_vault_root(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            vault_dir = Path(tmpdir) / "obsidian"
            vault_dir.mkdir()
            (vault_dir / ".mounted").touch()
            state_path = Path(tmpdir) / "config" / "state.json"
            state_path.parent.mkdir(parents=True, exist_ok=True)
            initial_state = {
                str(vault_dir / "a.md"): {"mtime": 100, "id": "obs-a"},
                str(vault_dir / "b.md"): {"mtime": 100, "id": "obs-b"},
            }
            state_path.write_text(json.dumps(initial_state), encoding="utf-8")
            status_path = Path(tmpdir) / "status" / "obsidian-worker.json"

            def fake_walk(top, followlinks=False, onerror=None):
                if onerror is not None:
                    onerror(OSError("I/O error without filename"))
                yield (str(vault_dir), [], [".mounted"])

            with (
                patch.object(worker, "OBSIDIAN_DIR", str(vault_dir)),
                patch.object(worker, "STATE_PATH", str(state_path)),
                patch.object(worker, "STATUS_PATH", str(status_path)),
                patch.object(worker.os, "walk", side_effect=fake_walk),
                patch.object(worker, "delete_from_memory") as delete_mock,
            ):
                worker.scan_directory({"content_limit": 100000, "vault_path": ""})

            delete_mock.assert_not_called()
            self.assertEqual(json.loads(state_path.read_text(encoding="utf-8")), initial_state)
            status = json.loads(status_path.read_text(encoding="utf-8"))
            self.assertEqual(status["items_deleted"], 0)
            self.assertEqual(status["details"]["protected_files"], 2)
            self.assertEqual(
                status["details"]["skipped_roots"],
                [{"path": str(vault_dir), "reason": "walk_error"}],
            )

    def test_bulk_deletion_above_threshold_is_blocked(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            vault_dir = Path(tmpdir) / "obsidian"
            vault_dir.mkdir()
            kept_note = vault_dir / "kept.md"
            kept_note.write_text("# Still here", encoding="utf-8")
            kept_mtime = os.lstat(kept_note).st_mtime

            state_path = Path(tmpdir) / "config" / "state.json"
            state_path.parent.mkdir(parents=True, exist_ok=True)
            initial_state = {str(kept_note): {"mtime": kept_mtime, "id": "obs-kept"}}
            for idx in range(25):
                initial_state[str(vault_dir / f"missing_{idx}.md")] = {"mtime": 100, "id": f"obs-missing-{idx}"}
            state_path.write_text(json.dumps(initial_state), encoding="utf-8")
            status_path = Path(tmpdir) / "status" / "obsidian-worker.json"

            with (
                patch.object(worker, "OBSIDIAN_DIR", str(vault_dir)),
                patch.object(worker, "STATE_PATH", str(state_path)),
                patch.object(worker, "STATUS_PATH", str(status_path)),
                patch.object(worker, "delete_from_memory") as delete_mock,
            ):
                worker.scan_directory({"content_limit": 100000, "vault_path": ""})

            delete_mock.assert_not_called()
            self.assertEqual(json.loads(state_path.read_text(encoding="utf-8")), initial_state)
            status = json.loads(status_path.read_text(encoding="utf-8"))
            self.assertEqual(status["status"], "idle")
            self.assertEqual(status["items_deleted"], 0)
            self.assertEqual(status["details"]["protected_files"], 25)

    def test_small_deletion_within_threshold_proceeds_normally(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            vault_dir = Path(tmpdir) / "obsidian"
            vault_dir.mkdir()
            kept_note = vault_dir / "kept.md"
            kept_note.write_text("# Still here", encoding="utf-8")
            kept_mtime = os.lstat(kept_note).st_mtime

            missing_a = vault_dir / "gone_a.md"
            missing_b = vault_dir / "gone_b.md"
            state_path = Path(tmpdir) / "config" / "state.json"
            state_path.parent.mkdir(parents=True, exist_ok=True)
            state_path.write_text(
                json.dumps(
                    {
                        str(kept_note): {"mtime": kept_mtime, "id": "obs-kept"},
                        str(missing_a): {"mtime": 100, "id": "obs-a"},
                        str(missing_b): {"mtime": 100, "id": "obs-b"},
                    }
                ),
                encoding="utf-8",
            )
            status_path = Path(tmpdir) / "status" / "obsidian-worker.json"

            deleted = []

            def fake_delete(path, memory_id):
                deleted.append((path, memory_id))
                return True

            with (
                patch.object(worker, "OBSIDIAN_DIR", str(vault_dir)),
                patch.object(worker, "STATE_PATH", str(state_path)),
                patch.object(worker, "STATUS_PATH", str(status_path)),
                patch.object(worker, "delete_from_memory", side_effect=fake_delete),
            ):
                worker.scan_directory({"content_limit": 100000, "vault_path": ""})

            self.assertEqual(
                sorted(deleted),
                sorted([(str(missing_a), "obs-a"), (str(missing_b), "obs-b")]),
            )
            saved = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(list(saved.keys()), [str(kept_note)])
            status = json.loads(status_path.read_text(encoding="utf-8"))
            self.assertEqual(status["status"], "idle")
            self.assertEqual(status["items_deleted"], 2)
            self.assertEqual(status["details"], {"skipped_roots": [], "protected_files": 0, "failed_files": []})

    def test_default_concurrency_and_http_adapter_pool_sizing(self):
        import requests
        from requests.adapters import HTTPAdapter

        self.assertEqual(worker.OBSIDIAN_MEMORY_CONCURRENCY, 8)
        self.assertEqual(worker._resolve_memory_concurrency(0), 1)
        self.assertEqual(worker._resolve_memory_concurrency(-5), 1)
        self.assertEqual(worker._resolve_memory_concurrency("invalid"), 8)

        for scheme in ("http://example.test", "https://example.test"):
            adapter = worker.session.get_adapter(scheme)
            self.assertIsInstance(adapter, HTTPAdapter)
            self.assertGreaterEqual(adapter._pool_connections, max(10, worker.OBSIDIAN_MEMORY_CONCURRENCY))
            self.assertGreaterEqual(adapter._pool_maxsize, max(10, worker.OBSIDIAN_MEMORY_CONCURRENCY))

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

    def test_concurrent_pushes_and_deletes_overlap_within_pool_limit(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            vault_dir = Path(tmpdir) / "obsidian"
            vault_dir.mkdir()
            n_push = 24
            for idx in range(n_push):
                (vault_dir / f"note_{idx:03d}.md").write_text(f"# Note {idx}\nBody", encoding="utf-8")

            n_delete = 16
            initial_state = {
                str(vault_dir / f"gone_{idx:03d}.md"): {"mtime": 100.0, "id": f"obs-gone-{idx}"}
                for idx in range(n_delete)
            }
            state_path = Path(tmpdir) / "config" / "state.json"
            state_path.parent.mkdir(parents=True, exist_ok=True)
            state_path.write_text(json.dumps(initial_state), encoding="utf-8")
            status_path = Path(tmpdir) / "status" / "obsidian-worker.json"

            lock = threading.Lock()
            push_in_flight = 0
            max_push_in_flight = 0
            delete_in_flight = 0
            max_delete_in_flight = 0
            id_counter = 0

            def fake_post(url, json=None, timeout=35):
                nonlocal push_in_flight, max_push_in_flight, delete_in_flight, max_delete_in_flight, id_counter
                if url.endswith("/remember"):
                    with lock:
                        push_in_flight += 1
                        max_push_in_flight = max(max_push_in_flight, push_in_flight)
                        id_counter += 1
                        mem_id = f"obs-{id_counter}"
                    try:
                        time.sleep(0.02)
                        return _FakeResponse(200, {"memory": {"id": mem_id}})
                    finally:
                        with lock:
                            push_in_flight -= 1
                if url.endswith("/delete"):
                    with lock:
                        delete_in_flight += 1
                        max_delete_in_flight = max(max_delete_in_flight, delete_in_flight)
                    try:
                        time.sleep(0.02)
                        return _FakeResponse(200, {"success": True})
                    finally:
                        with lock:
                            delete_in_flight -= 1
                raise AssertionError(f"Unexpected URL: {url}")

            with (
                patch.object(worker, "OBSIDIAN_DIR", str(vault_dir)),
                patch.object(worker, "STATE_PATH", str(state_path)),
                patch.object(worker, "STATUS_PATH", str(status_path)),
                patch.object(worker, "OBSIDIAN_MEMORY_CONCURRENCY", 8),
                patch.object(worker.session, "post", side_effect=fake_post),
            ):
                started = time.perf_counter()
                worker.scan_directory({"content_limit": 100000, "vault_path": ""})
                elapsed_ms = (time.perf_counter() - started) * 1000.0

            self.assertGreater(max_push_in_flight, 1)
            self.assertLessEqual(max_push_in_flight, 8)
            self.assertGreater(max_delete_in_flight, 1)
            self.assertLessEqual(max_delete_in_flight, 8)
            # Sequential would take at least (24 + 16) * 20 ms = 800 ms.
            self.assertLess(elapsed_ms, 400.0, f"Concurrent scan took {elapsed_ms:.1f} ms")

            saved = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(len(saved), n_push)
            status = json.loads(status_path.read_text(encoding="utf-8"))
            self.assertEqual(status["status"], "idle")
            self.assertEqual(status["items_processed"], n_push)
            self.assertEqual(status["items_deleted"], n_delete)

    def test_concurrency_one_runs_sequentially_without_spawning_thread_pool(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            vault_dir = Path(tmpdir) / "obsidian"
            vault_dir.mkdir()
            (vault_dir / "a.md").write_text("# A", encoding="utf-8")
            (vault_dir / "b.md").write_text("# B", encoding="utf-8")
            removed = str(vault_dir / "removed.md")
            state_path = Path(tmpdir) / "config" / "state.json"
            state_path.parent.mkdir(parents=True, exist_ok=True)
            state_path.write_text(json.dumps({removed: {"mtime": 100.0, "id": "obs-old"}}), encoding="utf-8")
            status_path = Path(tmpdir) / "status" / "obsidian-worker.json"

            counter = {"n": 0}

            def fake_post(url, json=None, timeout=35):
                if url.endswith("/delete"):
                    return _FakeResponse(200, {"success": True})
                counter["n"] += 1
                return _FakeResponse(200, {"memory": {"id": f"obs-{counter['n']}"}})

            with (
                patch.object(worker, "OBSIDIAN_DIR", str(vault_dir)),
                patch.object(worker, "STATE_PATH", str(state_path)),
                patch.object(worker, "STATUS_PATH", str(status_path)),
                patch.object(worker, "OBSIDIAN_MEMORY_CONCURRENCY", 1),
                patch.object(
                    worker.concurrent.futures,
                    "ThreadPoolExecutor",
                    side_effect=AssertionError("ThreadPoolExecutor must not be spawned when concurrency=1"),
                ),
                patch.object(worker.session, "post", side_effect=fake_post),
            ):
                worker.scan_directory({"content_limit": 100000, "vault_path": ""})

            status = json.loads(status_path.read_text(encoding="utf-8"))
            self.assertEqual(status["status"], "idle")
            self.assertEqual(status["items_processed"], 2)
            self.assertEqual(status["items_deleted"], 1)

    def test_concurrent_transient_failure_stops_submissions_persists_completed_and_skips_deletions(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            vault_dir = Path(tmpdir) / "obsidian"
            vault_dir.mkdir()
            for idx in range(20):
                (vault_dir / f"note_{idx:03d}.md").write_text(f"# Note {idx}", encoding="utf-8")
            removed = str(vault_dir / "removed.md")
            state_path = Path(tmpdir) / "config" / "state.json"
            state_path.parent.mkdir(parents=True, exist_ok=True)
            state_path.write_text(json.dumps({removed: {"mtime": 100.0, "id": "obs-removed"}}), encoding="utf-8")
            status_path = Path(tmpdir) / "status" / "obsidian-worker.json"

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
                    return _FakeResponse(200, {"memory": {"id": f"obs-ok-{n}"}})
                return _FakeResponse(503, {"detail": "backend overloaded"})

            with (
                patch.object(worker, "OBSIDIAN_DIR", str(vault_dir)),
                patch.object(worker, "STATE_PATH", str(state_path)),
                patch.object(worker, "STATUS_PATH", str(status_path)),
                patch.object(worker, "OBSIDIAN_MEMORY_CONCURRENCY", 4),
                patch.object(worker.session, "post", side_effect=fake_post),
            ):
                worker.scan_directory({"content_limit": 100000, "vault_path": ""})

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
            vault_dir = Path(tmpdir) / "obsidian"
            vault_dir.mkdir()
            for idx in range(20):
                (vault_dir / f"note_{idx:03d}.md").write_text(f"# Note {idx}", encoding="utf-8")
            removed = str(vault_dir / "removed.md")
            state_path = Path(tmpdir) / "config" / "state.json"
            state_path.parent.mkdir(parents=True, exist_ok=True)
            state_path.write_text(json.dumps({removed: {"mtime": 100.0, "id": "obs-removed"}}), encoding="utf-8")
            status_path = Path(tmpdir) / "status" / "obsidian-worker.json"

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
                return _FakeResponse(200, {"memory": {"id": f"obs-ok-{n}"}})

            with (
                patch.object(worker, "OBSIDIAN_DIR", str(vault_dir)),
                patch.object(worker, "STATE_PATH", str(state_path)),
                patch.object(worker, "STATUS_PATH", str(status_path)),
                patch.object(worker, "OBSIDIAN_MEMORY_CONCURRENCY", 4),
                patch.object(worker, "_shutdown_requested", False),
                patch.object(worker.session, "post", side_effect=fake_post),
            ):
                worker.scan_directory({"content_limit": 100000, "vault_path": ""})

            self.assertLess(calls, 20)
            saved = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertIn(removed, saved)
            committed = [entry for path, entry in saved.items() if path != removed and not entry.get("pending")]
            self.assertEqual(len(committed), calls)

    def test_concurrent_pending_sidecar_recorded_before_remember_and_404_recreate(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            vault_dir = Path(tmpdir) / "obsidian"
            vault_dir.mkdir()
            new_paths = []
            recreate_paths = []
            initial_state = {}
            for idx in range(4):
                p = vault_dir / f"new_{idx}.md"
                p.write_text(f"# New {idx}", encoding="utf-8")
                new_paths.append(str(p))
            for idx in range(4):
                p = vault_dir / f"stale_{idx}.md"
                p.write_text(f"# Stale {idx}", encoding="utf-8")
                os.utime(p, (2000, 2000))
                recreate_paths.append(str(p))
                initial_state[str(p)] = {"mtime": 1000.0, "id": f"stale-id-{idx}"}

            state_path = Path(tmpdir) / "config" / "state.json"
            state_path.parent.mkdir(parents=True, exist_ok=True)
            state_path.write_text(json.dumps(initial_state), encoding="utf-8")
            status_path = Path(tmpdir) / "status" / "obsidian-worker.json"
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
                        mem_id = f"obs-new-{counter}"
                    time.sleep(0.01)
                    return _FakeResponse(200, {"memory": {"id": mem_id}})
                raise AssertionError(f"Unexpected URL: {url}")

            json_loads = json.loads
            with (
                patch.object(worker, "OBSIDIAN_DIR", str(vault_dir)),
                patch.object(worker, "STATE_PATH", str(state_path)),
                patch.object(worker, "STATUS_PATH", str(status_path)),
                patch.object(worker, "OBSIDIAN_MEMORY_CONCURRENCY", 4),
                patch.object(worker, "STATE_FLUSH_INTERVAL", 50),
                patch.object(worker, "STATE_FLUSH_MAX_SECONDS", 60.0),
                patch.object(worker.session, "post", side_effect=fake_post),
            ):
                worker.scan_directory({"content_limit": 100000, "vault_path": ""})

            all_paths = set(new_paths + recreate_paths)
            self.assertEqual(set(seen_pending_before_remember.keys()), all_paths)
            self.assertTrue(all(seen_pending_before_remember.values()))
            self.assertFalse(pending_sidecar.exists())
            saved = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(set(saved.keys()), all_paths)

    def test_delete_from_memory_treats_404_as_already_deleted_and_500_as_failure(self):
        with patch.object(worker.session, "post", return_value=_FakeResponse(404, {"detail": "Memory not found"})) as post_mock:
            self.assertTrue(worker.delete_from_memory("/tmp/obsidian/gone.md", memory_id="42"))
        post_mock.assert_called_once()
        self.assertTrue(post_mock.call_args.args[0].endswith("/delete"))

        def search_then_404(url, json=None, timeout=35):
            if url.endswith("/search"):
                return _FakeResponse(200, {"results": [{"id": "42"}]})
            if url.endswith("/delete"):
                return _FakeResponse(404, {"detail": "Memory not found"})
            raise AssertionError(f"Unexpected URL: {url}")

        with patch.object(worker.session, "post", side_effect=search_then_404):
            self.assertTrue(worker.delete_from_memory("/tmp/obsidian/gone.md"))

        with patch.object(worker.session, "post", return_value=_FakeResponse(500, {"detail": "db error"})):
            self.assertFalse(worker.delete_from_memory("/tmp/obsidian/err.md", memory_id="42"))

    def test_update_of_superseded_memory_is_not_a_failure(self):
        response = _FakeResponse(409, {"detail": "already been superseded"})
        with patch.object(worker.session, "post", return_value=response) as post:
            result = worker.push_to_memory("/data/obsidian/a.md", "hello", 100.0, 1000, "42")
        self.assertEqual((result.status, result.memory_id), (worker.PUSH_OK, "42"))
        post.assert_called_once()

    def test_mark_pending_during_active_flush_survives_sidecar_rotation_and_reloads(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            state_path = Path(tmpdir) / "config" / "state.json"
            pending_sidecar = state_path.parent / "state.pending"
            state = {"/data/obsidian/committed.md": {"mtime": 100.0, "id": "note-1"}}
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
                worker._append_pending_path("/data/obsidian/committed.md")
                checkpointer.record_dirty()

                flush_thread = threading.Thread(target=checkpointer.flush)
                flush_thread.start()
                self.assertTrue(flush_entered.wait(timeout=5.0))

                acquired = state_lock.acquire(blocking=False)
                self.assertTrue(acquired, "state_lock should not be held during save_state")
                try:
                    state["/data/obsidian/in_flight.md"] = {"mtime": 0, "id": None, "pending": True}
                    checkpointer.record_pending()
                finally:
                    state_lock.release()

                worker._append_pending_path("/data/obsidian/in_flight.md")
                allow_flush_finish.set()
                flush_thread.join(timeout=5.0)
                self.assertFalse(flush_thread.is_alive())

                self.assertTrue(pending_sidecar.exists())
                reloaded = worker.load_state()
                self.assertEqual(reloaded["/data/obsidian/in_flight.md"], {"mtime": 0, "id": None, "pending": True})
                self.assertEqual(reloaded["/data/obsidian/committed.md"], {"mtime": 0, "id": None, "pending": True})

                checkpointer.record_dirty()
                self.assertTrue(checkpointer.flush())
                self.assertFalse(pending_sidecar.exists())
                worker._close_pending_sidecar_handle()

    def test_concurrent_flushes_coalesce_and_preserve_higher_generation_snapshot(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            state_path = Path(tmpdir) / "config" / "state.json"
            state = {"/data/obsidian/note.md": {"mtime": 100.0, "id": "gen-1"}}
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

                with state_lock:
                    state["/data/obsidian/note.md"] = {"mtime": 200.0, "id": "gen-2"}
                    checkpointer.record_dirty()

                self.assertFalse(checkpointer.flush(force=False))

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
                self.assertEqual(saved["/data/obsidian/note.md"], {"mtime": 200.0, "id": "gen-2"})
                self.assertEqual(save_calls["count"], 2)
                worker._close_pending_sidecar_handle()


if __name__ == "__main__":
    unittest.main()
