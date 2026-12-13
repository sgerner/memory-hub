import importlib.util
import json
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch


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
            self.assertEqual(len(saved), 3)
            self.assertEqual(sorted(entry["id"] for entry in saved.values()), ["obs-mem-1", "obs-mem-2", "obs-mem-3"])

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
            self.assertEqual(status["details"], {"skipped_roots": [], "protected_files": 0})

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
            self.assertEqual(status["details"], {"skipped_roots": [], "protected_files": 0})


if __name__ == "__main__":
    unittest.main()
