import errno
import importlib.util
import json
import math
import os
import sys
import tempfile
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

            def fake_post(url, json=None, timeout=35):
                if url.endswith("/delete"):
                    deleted_ids.append(json["id"])
                    return _FakeResponse(200, {"success": True})
                if url.endswith("/remember"):
                    remember_calls["count"] += 1
                    file_path = json["metadata"]["file_path"]
                    if remember_calls["count"] == 1:
                        bad_path["value"] = file_path
                        return _FakeResponse(422, {"detail": "validation error"})
                    stored_paths.append(file_path)
                    return _FakeResponse(200, {"memory": {"id": f"obs-{remember_calls['count']}"}})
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


if __name__ == "__main__":
    unittest.main()
