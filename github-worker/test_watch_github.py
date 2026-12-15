import base64
import importlib.util
import json
import math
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
spec = importlib.util.spec_from_file_location("github_worker_under_test", Path(__file__).with_name("watch_github.py"))
worker = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = worker
spec.loader.exec_module(worker)


class _FakeResponse:
    def __init__(self, status_code=200, payload=None, text=""):
        self.status_code = status_code
        self._payload = payload or {}
        self.text = text

    def json(self):
        return self._payload


class GitHubWorkerTests(unittest.TestCase):
    def test_incomplete_scans_do_not_advance_repo(self):
        blob = {"type": "blob", "path": "app.py", "sha": "new"}
        for tree, content in [({"truncated": True, "tree": []}, None),
                              ({"tree": [blob]}, None), ({"tree": [blob]}, {"content": "YQ=="})]:
            state = {}
            with patch.object(worker, "github_api_get", side_effect=[tree, content]), \
                 patch.object(worker, "push_to_memory", return_value=None), patch.object(worker, "save_state"):
                worker.index_repo_content(self._sample_repo(), state, {"content_limit": 1000}, "test")
            self.assertNotIn("repo_meta_101", state)

    def _sample_repo(self):
        return {
            "id": 101,
            "full_name": "octo/demo",
            "pushed_at": "2026-05-01T12:00:00Z",
            "default_branch": "main",
            "language": "Python",
        }

    def test_gh2_modified_file_and_issue_route_to_update_and_flush_per_item(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            state_path = Path(tmpdir) / "config" / "state.json"
            state = {
                "file_101_src/app.py": {"sha": "sha-old", "memory_id": "mem-file-1"},
                "issue_501": {"updated_at": "2026-04-01T00:00:00Z", "memory_id": "mem-issue-1"},
            }
            repo = self._sample_repo()
            settings = {"content_limit": 100000, "issues_per_repo": 50}

            encoded = base64.b64encode(b"print('v2')").decode("ascii")
            tree_payload = {
                "tree": [
                    {"type": "blob", "path": "src/app.py", "sha": "sha-new"},
                    {"type": "blob", "path": "src/second.py", "sha": "sha-second"},
                ]
            }
            issues_payload = [
                {
                    "id": 501,
                    "number": 12,
                    "title": "Fix race",
                    "state": "open",
                    "updated_at": "2026-05-01T12:05:00Z",
                    "user": {"login": "octocat"},
                    "body": "Updated description",
                    "html_url": "https://github.com/octo/demo/issues/12",
                }
            ]

            def fake_github_get(url, _token):
                if "/git/trees/" in url:
                    return tree_payload
                if "/git/blobs/" in url:
                    return {"content": encoded}
                if "/issues?" in url:
                    return issues_payload
                raise AssertionError(f"Unexpected GitHub URL: {url}")

            requests_seen = []
            state_snapshots_on_second_call = []

            def fake_memory_post(url, json=None, timeout=35):
                if len(requests_seen) == 1 and state_path.exists():
                    state_snapshots_on_second_call.append(
                        json_module.loads(state_path.read_text(encoding="utf-8"))
                    )
                requests_seen.append((url, dict(json)))
                if url.endswith("/update"):
                    return _FakeResponse(200, {"success": True})
                if url.endswith("/remember"):
                    return _FakeResponse(201, {"memory": {"id": "mem-file-2"}})
                raise AssertionError(f"Unexpected memory URL: {url}")

            json_module = json
            with (
                patch.object(worker, "STATE_PATH", str(state_path)),
                patch.object(worker, "STATE_FLUSH_INTERVAL", 1),
                patch.object(worker, "github_api_get", side_effect=fake_github_get),
                patch.object(worker.memory_session, "post", side_effect=fake_memory_post),
            ):
                files_indexed = worker.index_repo_content(repo, state, settings, "tok")
                issues_indexed = worker.index_issues_and_prs(repo, state, settings, "tok")

            self.assertEqual(files_indexed, 2)
            self.assertEqual(issues_indexed, 1)

            # First file was flushed to disk BEFORE the second file's API request ran.
            self.assertEqual(len(state_snapshots_on_second_call), 1)
            self.assertEqual(
                state_snapshots_on_second_call[0]["file_101_src/app.py"],
                {"sha": "sha-new", "memory_id": "mem-file-1"},
            )

            # Modified tracked file routed to /update with saved memory_id.
            self.assertTrue(requests_seen[0][0].endswith("/update"))
            self.assertEqual(requests_seen[0][1]["id"], "mem-file-1")

            # New file routed to /remember.
            self.assertTrue(requests_seen[1][0].endswith("/remember"))
            self.assertNotIn("id", requests_seen[1][1])

            # Modified tracked issue routed to /update with saved memory_id.
            self.assertTrue(requests_seen[2][0].endswith("/update"))
            self.assertEqual(requests_seen[2][1]["id"], "mem-issue-1")

            persisted = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(persisted["file_101_src/app.py"], {"sha": "sha-new", "memory_id": "mem-file-1"})
            self.assertEqual(persisted["file_101_src/second.py"], {"sha": "sha-second", "memory_id": "mem-file-2"})
            self.assertEqual(
                persisted["issue_501"],
                {"updated_at": "2026-05-01T12:05:00Z", "memory_id": "mem-issue-1"},
            )

    def test_update_404_recreates_record_and_persists_new_memory_id(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            state_path = Path(tmpdir) / "config" / "state.json"
            state = {
                "issue_777": {"updated_at": "2026-04-01T00:00:00Z", "memory_id": "deleted-mem-777"},
            }
            repo = self._sample_repo()
            settings = {"content_limit": 100000, "issues_per_repo": 50}
            issues_payload = [
                {
                    "id": 777,
                    "number": 99,
                    "title": "Purged issue",
                    "state": "open",
                    "updated_at": "2026-05-02T00:00:00Z",
                    "user": {"login": "octocat"},
                    "body": "Body",
                    "html_url": "https://github.com/octo/demo/issues/99",
                }
            ]

            requests_seen = []

            def fake_memory_post(url, json=None, timeout=35):
                requests_seen.append((url, dict(json)))
                if url.endswith("/update"):
                    return _FakeResponse(404, {"detail": "Memory not found"})
                if url.endswith("/remember"):
                    return _FakeResponse(200, {"memory": {"id": "recreated-mem-777"}})
                raise AssertionError(f"Unexpected memory URL: {url}")

            with (
                patch.object(worker, "STATE_PATH", str(state_path)),
                patch.object(worker, "github_api_get", return_value=issues_payload),
                patch.object(worker.memory_session, "post", side_effect=fake_memory_post),
            ):
                indexed = worker.index_issues_and_prs(repo, state, settings, "tok")

            self.assertEqual(indexed, 1)
            self.assertTrue(requests_seen[0][0].endswith("/update"))
            self.assertEqual(requests_seen[0][1]["id"], "deleted-mem-777")
            self.assertTrue(requests_seen[1][0].endswith("/remember"))
            self.assertNotIn("id", requests_seen[1][1])

            persisted = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(
                persisted["issue_777"],
                {"updated_at": "2026-05-02T00:00:00Z", "memory_id": "recreated-mem-777"},
            )

    def test_legacy_string_state_entries_are_backward_compatible_and_upgrade_on_change(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            state_path = Path(tmpdir) / "config" / "state.json"
            state = {
                "file_101_src/unchanged.py": "sha-same",
                "file_101_src/changed.py": "sha-old",
                "issue_1": "2026-04-01T00:00:00Z",
                "issue_2": "2026-04-01T00:00:00Z",
            }
            repo = self._sample_repo()
            settings = {"content_limit": 100000, "issues_per_repo": 50}
            encoded = base64.b64encode(b"x = 1").decode("ascii")

            def fake_github_get(url, _token):
                if "/git/trees/" in url:
                    return {
                        "tree": [
                            {"type": "blob", "path": "src/unchanged.py", "sha": "sha-same"},
                            {"type": "blob", "path": "src/changed.py", "sha": "sha-new"},
                        ]
                    }
                if "/git/blobs/" in url:
                    return {"content": encoded}
                if "/issues?" in url:
                    return [
                        {
                            "id": 1,
                            "number": 1,
                            "title": "Unchanged",
                            "state": "open",
                            "updated_at": "2026-04-01T00:00:00Z",
                            "user": {"login": "octocat"},
                            "body": "Body",
                            "html_url": "https://github.com/octo/demo/issues/1",
                        },
                        {
                            "id": 2,
                            "number": 2,
                            "title": "Changed",
                            "state": "open",
                            "updated_at": "2026-05-03T00:00:00Z",
                            "user": {"login": "octocat"},
                            "body": "Body",
                            "html_url": "https://github.com/octo/demo/issues/2",
                        },
                    ]
                raise AssertionError(f"Unexpected URL: {url}")

            counter = {"n": 0}

            def fake_memory_post(url, json=None, timeout=35):
                self.assertTrue(url.endswith("/remember"))
                counter["n"] += 1
                return _FakeResponse(200, {"memory": {"id": f"upgraded-{counter['n']}"}})

            with (
                patch.object(worker, "STATE_PATH", str(state_path)),
                patch.object(worker, "github_api_get", side_effect=fake_github_get),
                patch.object(worker.memory_session, "post", side_effect=fake_memory_post),
            ):
                files_indexed = worker.index_repo_content(repo, state, settings, "tok")
                issues_indexed = worker.index_issues_and_prs(repo, state, settings, "tok")

            self.assertEqual(files_indexed, 1)
            self.assertEqual(issues_indexed, 1)

            persisted = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(persisted["file_101_src/unchanged.py"], "sha-same")
            self.assertEqual(
                persisted["file_101_src/changed.py"],
                {"sha": "sha-new", "memory_id": "upgraded-1"},
            )
            self.assertEqual(persisted["issue_1"], "2026-04-01T00:00:00Z")
            self.assertEqual(
                persisted["issue_2"],
                {"updated_at": "2026-05-03T00:00:00Z", "memory_id": "upgraded-2"},
            )

    def test_batched_state_flushes_bound_os_replace_count(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            state_path = Path(tmpdir) / "config" / "state.json"
            state = {}
            repo = self._sample_repo()
            settings = {"content_limit": 100000, "issues_per_repo": 50}
            n_files = 120
            encoded = base64.b64encode(b"print('ok')").decode("ascii")
            tree_payload = {
                "tree": [
                    {"type": "blob", "path": f"src/file_{idx:03d}.py", "sha": f"sha-{idx:03d}"}
                    for idx in range(n_files)
                ]
            }

            def fake_github_get(url, _token):
                if "/git/trees/" in url:
                    return tree_payload
                if "/git/blobs/" in url:
                    return {"content": encoded}
                raise AssertionError(f"Unexpected GitHub URL: {url}")

            counter = {"n": 0}

            def fake_memory_post(url, json=None, timeout=35):
                counter["n"] += 1
                return _FakeResponse(201, {"memory": {"id": f"gh-mem-{counter['n']}"}})

            real_replace = os.replace
            state_replaces = {"count": 0}

            def spy_replace(src, dst):
                if os.path.abspath(dst) == os.path.abspath(str(state_path)):
                    state_replaces["count"] += 1
                return real_replace(src, dst)

            with (
                patch.object(worker, "STATE_PATH", str(state_path)),
                patch.object(worker, "STATE_FLUSH_INTERVAL", 50),
                patch.object(worker, "STATE_FLUSH_MAX_SECONDS", 60.0),
                patch.object(worker, "github_api_get", side_effect=fake_github_get),
                patch.object(worker.memory_session, "post", side_effect=fake_memory_post),
                patch.object(worker.os, "replace", side_effect=spy_replace),
            ):
                files_indexed = worker.index_repo_content(repo, state, settings, "tok")

            self.assertEqual(files_indexed, n_files)
            self.assertLessEqual(state_replaces["count"], math.ceil(n_files / 50) + 1)
            self.assertGreaterEqual(state_replaces["count"], math.ceil(n_files / 50))
            persisted = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(persisted["repo_meta_101"], repo["pushed_at"])
            self.assertEqual(len(persisted), n_files + 1)

    def test_idle_scan_performs_zero_state_os_replace_calls(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            state_path = Path(tmpdir) / "config" / "state.json"
            repo = self._sample_repo()
            state = {
                "repo_meta_101": repo["pushed_at"],
                "issue_501": {"updated_at": "2026-05-01T12:05:00Z", "memory_id": "mem-issue-1"},
            }
            settings = {"content_limit": 100000, "issues_per_repo": 50}
            issues_payload = [
                {
                    "id": 501,
                    "number": 12,
                    "title": "Already synced",
                    "state": "open",
                    "updated_at": "2026-05-01T12:05:00Z",
                    "user": {"login": "octocat"},
                    "body": "Body",
                    "html_url": "https://github.com/octo/demo/issues/12",
                }
            ]

            real_replace = os.replace
            state_replaces = {"count": 0}

            def spy_replace(src, dst):
                if os.path.abspath(dst) == os.path.abspath(str(state_path)):
                    state_replaces["count"] += 1
                return real_replace(src, dst)

            with (
                patch.object(worker, "STATE_PATH", str(state_path)),
                patch.object(worker, "github_api_get", return_value=issues_payload),
                patch.object(worker.os, "replace", side_effect=spy_replace),
            ):
                files_indexed = worker.index_repo_content(repo, state, settings, "tok")
                issues_indexed = worker.index_issues_and_prs(repo, state, settings, "tok")

            self.assertEqual(files_indexed, 0)
            self.assertEqual(issues_indexed, 0)
            self.assertEqual(state_replaces["count"], 0)


if __name__ == "__main__":
    unittest.main()
