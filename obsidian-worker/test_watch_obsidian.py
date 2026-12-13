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


if __name__ == "__main__":
    unittest.main()
