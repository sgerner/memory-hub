import base64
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
from unittest.mock import patch


def _ensure_optional_stubs():
    try:
        import requests  # noqa: F401
    except ImportError:
        requests_mod = types.ModuleType("requests")

        class _DummySession:
            def __init__(self):
                self.headers = {}

            def get(self, *args, **kwargs):
                raise NotImplementedError

            def post(self, *args, **kwargs):
                raise NotImplementedError

        requests_mod.Session = _DummySession
        sys.modules["requests"] = requests_mod


_ensure_optional_stubs()
spec = importlib.util.spec_from_file_location("github_worker_under_test", Path(__file__).with_name("watch_github.py"))
worker = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = worker
spec.loader.exec_module(worker)


class _FakeResponse:
    def __init__(self, status_code=200, payload=None, text="", headers=None):
        self.status_code = status_code
        self._payload = payload if payload is not None else {}
        self.text = text
        self.headers = headers or {}

    def json(self):
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


class GitHubWorkerTests(unittest.TestCase):
    def test_incomplete_scans_do_not_advance_repo(self):
        blob = {"type": "blob", "path": "app.py", "sha": "new"}
        for tree, content in [({"truncated": True, "tree": []}, None),
                              ({"tree": [blob]}, None), ({"tree": [blob]}, {"content": "YQ=="})]:
            state = {}
            with patch.object(worker, "GITHUB_GRAPHQL_BATCH_SIZE", 0), \
                 patch.object(worker, "github_api_get", side_effect=[tree, content]), \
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
                patch.object(worker, "GITHUB_INDEX_CONCURRENCY", 1),
                patch.object(worker, "GITHUB_MEMORY_PUSH_CONCURRENCY", None),
                patch.object(worker, "GITHUB_GRAPHQL_BATCH_SIZE", 0),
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
                patch.object(worker, "GITHUB_GRAPHQL_BATCH_SIZE", 0),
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

    def test_corrupt_and_non_object_state_quarantine_paginates_rebuilds_and_avoids_duplicates(self):
        for raw_state in ("{corrupt json", "[]", '"not-an-object"'):
            with self.subTest(raw_state=raw_state):
                with tempfile.TemporaryDirectory() as tmpdir:
                    state_path = Path(tmpdir) / "config" / "state.json"
                    status_path = Path(tmpdir) / "status" / "github-worker.json"
                    state_path.parent.mkdir(parents=True, exist_ok=True)
                    state_path.write_text(raw_state, encoding="utf-8")

                    repo = self._sample_repo()
                    encoded = base64.b64encode(b"print('hello')").decode("ascii")

                    # Build >250 rows ordered DESC so limit=250 paginates via before_id.
                    backend_rows = [
                        {
                            "id": 260,
                            "document": "x",
                            "metadata": {
                                "source": "github",
                                "type": "source_code",
                                "repo": "octo/demo",
                                "repo_id": "101",
                                "path": "src/tracked.py",
                                "sha": "sha-tracked",
                                "uid": "101_sha-tracked",
                            },
                        },
                        {
                            "id": 259,
                            "document": "x",
                            "metadata": {
                                "source": "github",
                                "type": "source_code",
                                "repo": "octo/demo",
                                # Legacy row without repo_id: must parse repo_id from uid.
                                "path": "src/legacy.py",
                                "sha": "sha-legacy",
                                "uid": "101_sha-legacy",
                            },
                        },
                        {
                            "id": 258,
                            "document": "x",
                            "metadata": {
                                "source": "other-tool",
                                "type": "source_code",
                                "repo_id": "101",
                                "path": "src/ignored.py",
                                "sha": "sha-other",
                                "uid": "101_sha-other",
                            },
                        },
                    ]
                    for mem_id in range(257, 3, -1):
                        backend_rows.append(
                            {
                                "id": mem_id,
                                "document": "x",
                                "metadata": {
                                    "source": "other-tool",
                                    "type": "source_code",
                                    "path": f"filler/{mem_id}.py",
                                },
                            }
                        )
                    # Put discussions on page 2 (id <= 3) to verify pagination reaches them.
                    backend_rows.extend(
                        [
                            {
                                "id": 3,
                                "document": "x",
                                "metadata": {
                                    "source": "github",
                                    "type": "github_discussion",
                                    "uid": "issue_501",
                                    "updated_at": "2026-05-01T12:00:00Z",
                                },
                            },
                            {
                                "id": 2,
                                "document": "x",
                                "metadata": {
                                    "source": "github",
                                    "type": "github_discussion",
                                    # Legacy discussion without updated_at: must preserve memory_id for /update.
                                    "uid": "issue_502",
                                },
                            },
                        ]
                    )

                    get_calls = []

                    def fake_memory_get(url, params=None, timeout=35):
                        self.assertTrue(url.endswith("/memories/code"))
                        self.assertEqual(params["limit"], 250)
                        self.assertEqual(params["include_inactive"], "false")
                        self.assertEqual(params["document_max_chars"], 1)
                        get_calls.append(dict(params))
                        before_id = params.get("before_id")
                        rows = [r for r in backend_rows if before_id is None or r["id"] < before_id]
                        return _FakeResponse(200, {"success": True, "memories": rows[: params["limit"]]})

                    post_calls = []

                    def fake_memory_post(url, json=None, timeout=35):
                        post_calls.append((url, dict(json)))
                        if url.endswith("/update"):
                            return _FakeResponse(200, {"success": True})
                        raise AssertionError(f"Unexpected POST during corrupt-state recovery: {url}")

                    def fake_github_get(url, headers=None, timeout=20):
                        if "/user/repos" in url:
                            return _FakeResponse(200, [repo])
                        if "/git/trees/" in url:
                            return _FakeResponse(
                                200,
                                {
                                    "tree": [
                                        {"type": "blob", "path": "src/tracked.py", "sha": "sha-tracked"},
                                        {"type": "blob", "path": "src/legacy.py", "sha": "sha-legacy"},
                                    ]
                                },
                            )
                        if "/git/blobs/" in url:
                            return _FakeResponse(200, {"content": encoded})
                        if "/issues?" in url:
                            return _FakeResponse(
                                200,
                                [
                                    {
                                        "id": 501,
                                        "number": 1,
                                        "title": "Tracked issue",
                                        "state": "open",
                                        "updated_at": "2026-05-01T12:00:00Z",
                                        "user": {"login": "octocat"},
                                        "body": "Unchanged",
                                        "html_url": "https://github.com/octo/demo/issues/1",
                                    },
                                    {
                                        "id": 502,
                                        "number": 2,
                                        "title": "Legacy issue",
                                        "state": "open",
                                        "updated_at": "2026-05-02T12:00:00Z",
                                        "user": {"login": "octocat"},
                                        "body": "Legacy without updated_at",
                                        "html_url": "https://github.com/octo/demo/issues/2",
                                    },
                                ],
                            )
                        raise AssertionError(f"Unexpected GitHub URL: {url}")

                    with (
                        patch.object(worker, "STATE_PATH", str(state_path)),
                        patch.object(worker, "STATUS_PATH", str(status_path)),
                        patch.object(worker.memory_session, "get", side_effect=fake_memory_get),
                        patch.object(worker.memory_session, "post", side_effect=fake_memory_post),
                        patch.object(worker.github_session, "get", side_effect=fake_github_get),
                    ):
                        outcome = worker.run_cycle(
                            settings={"content_limit": 100000, "issues_per_repo": 50},
                            token="tok",
                        )

                    self.assertEqual(outcome, "idle")
                    # Two pages were fetched via before_id cursor.
                    self.assertEqual(len(get_calls), 2)
                    self.assertNotIn("before_id", get_calls[0])
                    self.assertIn("before_id", get_calls[1])

                    # Corrupt file quarantined and .reconcile marker cleaned up.
                    corrupt_backups = list(state_path.parent.glob("state.json.*.corrupt"))
                    self.assertEqual(len(corrupt_backups), 1)
                    self.assertEqual(corrupt_backups[0].read_text(encoding="utf-8"), raw_state)
                    self.assertFalse(Path(f"{state_path}.reconcile").exists())

                    # Zero /remember calls; only legacy issue_502 routed to /update with id="2".
                    self.assertEqual(len(post_calls), 1)
                    self.assertTrue(post_calls[0][0].endswith("/update"))
                    self.assertEqual(post_calls[0][1]["id"], "2")
                    self.assertEqual(post_calls[0][1]["metadata"]["github_updated_at"], "2026-05-02T12:00:00Z")
                    self.assertNotIn("updated_at", post_calls[0][1]["metadata"])

                    persisted = json.loads(state_path.read_text(encoding="utf-8"))
                    self.assertEqual(persisted["file_101_src/tracked.py"], {"sha": "sha-tracked", "memory_id": "260"})
                    self.assertEqual(persisted["file_101_src/legacy.py"], {"sha": "sha-legacy", "memory_id": "259"})
                    self.assertEqual(
                        persisted["issue_501"],
                        {"updated_at": "2026-05-01T12:00:00Z", "memory_id": "3"},
                    )
                    self.assertEqual(
                        persisted["issue_502"],
                        {"updated_at": "2026-05-02T12:00:00Z", "memory_id": "2"},
                    )
                    self.assertNotIn("file_101_src/ignored.py", persisted)

    def test_reconcile_marker_survives_crash_after_quarantine_and_rebuilds_on_next_start(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            state_path = Path(tmpdir) / "config" / "state.json"
            state_path.parent.mkdir(parents=True, exist_ok=True)
            state_path.write_text("{truncated", encoding="utf-8")

            with (
                patch.object(worker, "STATE_PATH", str(state_path)),
                patch.object(
                    worker.memory_session,
                    "get",
                    side_effect=ConnectionError("backend unavailable during crash"),
                ),
            ):
                with self.assertRaises(worker.ReconciliationError):
                    worker.load_state()

            # Corrupt state moved away, state.json absent, .reconcile marker remains on disk.
            self.assertFalse(state_path.exists())
            self.assertTrue(Path(f"{state_path}.reconcile").exists())
            self.assertEqual(len(list(state_path.parent.glob("state.json.*.corrupt"))), 1)

            def fake_memory_get(url, params=None, timeout=35):
                return _FakeResponse(
                    200,
                    {
                        "success": True,
                        "memories": [
                            {
                                "id": 77,
                                "document": "x",
                                "metadata": {
                                    "source": "github",
                                    "type": "source_code",
                                    "repo_id": "101",
                                    "path": "main.py",
                                    "sha": "sha-77",
                                    "uid": "101_sha-77",
                                },
                            }
                        ],
                    },
                )

            with (
                patch.object(worker, "STATE_PATH", str(state_path)),
                patch.object(worker.memory_session, "get", side_effect=fake_memory_get),
            ):
                rebuilt = worker.load_state()

            self.assertEqual(rebuilt, {"file_101_main.py": {"sha": "sha-77", "memory_id": "77"}})
            self.assertTrue(state_path.exists())
            self.assertFalse(Path(f"{state_path}.reconcile").exists())

    def test_state_oserror_or_reconciliation_failure_defers_cycle_without_falling_back_to_empty(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            state_path = Path(tmpdir) / "config" / "state.json"
            status_path = Path(tmpdir) / "status" / "github-worker.json"
            # Point STATE_PATH at a directory to trigger IsADirectoryError (OSError).
            state_path.mkdir(parents=True, exist_ok=True)

            with (
                patch.object(worker, "STATE_PATH", str(state_path)),
                patch.object(worker, "STATUS_PATH", str(status_path)),
                patch.object(worker.github_session, "get") as gh_get,
            ):
                outcome = worker.run_cycle(
                    settings={"content_limit": 100000, "issues_per_repo": 50},
                    token="tok",
                )

            self.assertEqual(outcome, "deferred")
            gh_get.assert_not_called()
            status = json.loads(status_path.read_text(encoding="utf-8"))
            self.assertEqual(status["status"], "deferred")
            self.assertTrue(status.get("last_error"))
            self.assertNotIn("last_success_at", status)

        # Also verify API failure during reconciliation defers cleanly.
        with tempfile.TemporaryDirectory() as tmpdir:
            state_path = Path(tmpdir) / "config" / "state.json"
            status_path = Path(tmpdir) / "status" / "github-worker.json"
            state_path.parent.mkdir(parents=True, exist_ok=True)
            state_path.write_text("{broken", encoding="utf-8")

            with (
                patch.object(worker, "STATE_PATH", str(state_path)),
                patch.object(worker, "STATUS_PATH", str(status_path)),
                patch.object(worker.memory_session, "get", return_value=_FakeResponse(503, {"detail": "db down"})),
                patch.object(worker.github_session, "get") as gh_get,
            ):
                outcome = worker.run_cycle(
                    settings={"content_limit": 100000, "issues_per_repo": 50},
                    token="tok",
                )

            self.assertEqual(outcome, "deferred")
            gh_get.assert_not_called()
            status = json.loads(status_path.read_text(encoding="utf-8"))
            self.assertEqual(status["status"], "deferred")
            self.assertIn("503", status["last_error"])
            self.assertNotIn("last_success_at", status)

    def test_post_remember_read_timeout_persists_pending_sentinel_and_recovers_without_duplicate(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            state_path = Path(tmpdir) / "config" / "state.json"
            status_path = Path(tmpdir) / "status" / "github-worker.json"
            repo = self._sample_repo()
            encoded = base64.b64encode(b"print('v1')").decode("ascii")
            backend_rows = []
            post_calls = []

            def fake_github_get(url, headers=None, timeout=20):
                if "/user/repos" in url:
                    return _FakeResponse(200, [repo])
                if "/git/trees/" in url:
                    return _FakeResponse(
                        200,
                        {"tree": [{"type": "blob", "path": "app.py", "sha": "sha-v1"}]},
                    )
                if "/git/blobs/" in url:
                    return _FakeResponse(200, {"content": encoded})
                if "/issues?" in url:
                    return _FakeResponse(200, [])
                raise AssertionError(f"Unexpected GitHub URL: {url}")

            def fake_memory_post_timeout(url, json=None, timeout=35):
                post_calls.append((url, dict(json)))
                # Simulate backend committing the row right before the client ReadTimeout.
                backend_rows.append(
                    {
                        "id": 901,
                        "document": "x",
                        "metadata": dict(json["metadata"]),
                    }
                )
                raise TimeoutError("ReadTimeout after commit")

            def fake_memory_get(url, params=None, timeout=35):
                return _FakeResponse(200, {"success": True, "memories": list(backend_rows)})

            with (
                patch.object(worker, "STATE_PATH", str(state_path)),
                patch.object(worker, "STATUS_PATH", str(status_path)),
                patch.object(worker, "GITHUB_GRAPHQL_BATCH_SIZE", 0),
                patch.object(worker.github_session, "get", side_effect=fake_github_get),
                patch.object(worker.memory_session, "post", side_effect=fake_memory_post_timeout),
                patch.object(worker.memory_session, "get", side_effect=fake_memory_get),
            ):
                outcome_1 = worker.run_cycle(
                    settings={"content_limit": 100000, "issues_per_repo": 50},
                    token="tok",
                )

            self.assertEqual(outcome_1, "deferred")
            self.assertEqual(len(post_calls), 1)
            self.assertEqual(post_calls[0][1]["metadata"]["repo_id"], "101")

            saved_after_timeout = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertTrue(saved_after_timeout["file_101_app.py"]["pending"])
            self.assertNotIn("repo_meta_101", saved_after_timeout)

            status_1 = json.loads(status_path.read_text(encoding="utf-8"))
            self.assertEqual(status_1["status"], "deferred")
            self.assertIn("ReadTimeout", status_1["last_error"])
            self.assertNotIn("last_success_at", status_1)

            # Cycle 2: pending sentinel is reconciled against GET /memories/code; zero duplicate /remember calls.
            post_calls_cycle2 = []

            def fake_memory_post_cycle2(url, json=None, timeout=35):
                post_calls_cycle2.append((url, dict(json)))
                return _FakeResponse(200, {"success": True})

            with (
                patch.object(worker, "STATE_PATH", str(state_path)),
                patch.object(worker, "STATUS_PATH", str(status_path)),
                patch.object(worker, "GITHUB_GRAPHQL_BATCH_SIZE", 0),
                patch.object(worker.github_session, "get", side_effect=fake_github_get),
                patch.object(worker.memory_session, "post", side_effect=fake_memory_post_cycle2),
                patch.object(worker.memory_session, "get", side_effect=fake_memory_get),
            ):
                outcome_2 = worker.run_cycle(
                    settings={"content_limit": 100000, "issues_per_repo": 50},
                    token="tok",
                )

            self.assertEqual(outcome_2, "idle")
            self.assertEqual(post_calls_cycle2, [])
            saved_after_recovery = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(
                saved_after_recovery["file_101_app.py"],
                {"sha": "sha-v1", "memory_id": "901"},
            )
            self.assertEqual(saved_after_recovery["repo_meta_101"], repo["pushed_at"])

            # Verify that if the file subsequently changes, it routes to /update with recovered memory_id 901.
            repo_v2 = {**repo, "pushed_at": "2026-05-02T12:00:00Z"}

            def fake_github_get_v2(url, headers=None, timeout=20):
                if "/user/repos" in url:
                    return _FakeResponse(200, [repo_v2])
                if "/git/trees/" in url:
                    return _FakeResponse(
                        200,
                        {"tree": [{"type": "blob", "path": "app.py", "sha": "sha-v2"}]},
                    )
                if "/git/blobs/" in url:
                    return _FakeResponse(200, {"content": encoded})
                if "/issues?" in url:
                    return _FakeResponse(200, [])
                raise AssertionError(f"Unexpected GitHub URL: {url}")

            with (
                patch.object(worker, "STATE_PATH", str(state_path)),
                patch.object(worker, "STATUS_PATH", str(status_path)),
                patch.object(worker, "GITHUB_GRAPHQL_BATCH_SIZE", 0),
                patch.object(worker.github_session, "get", side_effect=fake_github_get_v2),
                patch.object(worker.memory_session, "post", side_effect=fake_memory_post_cycle2),
                patch.object(worker.memory_session, "get", side_effect=fake_memory_get),
            ):
                outcome_3 = worker.run_cycle(
                    settings={"content_limit": 100000, "issues_per_repo": 50},
                    token="tok",
                )

            self.assertEqual(outcome_3, "idle")
            self.assertEqual(len(post_calls_cycle2), 1)
            self.assertTrue(post_calls_cycle2[0][0].endswith("/update"))
            self.assertEqual(post_calls_cycle2[0][1]["id"], "901")

    def test_classify_http_status_and_permanent_vs_transient_backend_errors(self):
        for code in (400, 413, 422):
            self.assertEqual(worker.classify_http_status(code), worker.PERMANENT_FAILURE)
        for code in (401, 403, 404, 408, 429, 500, 502, 503, 504):
            self.assertEqual(worker.classify_http_status(code), worker.TRANSIENT_FAILURE)

        with tempfile.TemporaryDirectory() as tmpdir:
            state_path = Path(tmpdir) / "config" / "state.json"
            status_path = Path(tmpdir) / "status" / "github-worker.json"
            repo = self._sample_repo()
            encoded = base64.b64encode(b"x = 1").decode("ascii")

            def fake_github_get(url, headers=None, timeout=20):
                if "/user/repos" in url:
                    return _FakeResponse(200, [repo])
                if "/git/trees/" in url:
                    return _FakeResponse(
                        200,
                        {
                            "tree": [
                                {"type": "blob", "path": "bad.py", "sha": "sha-bad"},
                                {"type": "blob", "path": "good.py", "sha": "sha-good"},
                            ]
                        },
                    )
                if "/git/blobs/" in url:
                    return _FakeResponse(200, {"content": encoded})
                if "/issues?" in url:
                    return _FakeResponse(200, [])
                raise AssertionError(f"Unexpected GitHub URL: {url}")

            def fake_memory_post(url, json=None, timeout=35):
                if json["metadata"]["path"] == "bad.py":
                    return _FakeResponse(422, {"detail": "payload rejected"})
                return _FakeResponse(201, {"memory": {"id": "mem-good"}})

            with (
                patch.object(worker, "STATE_PATH", str(state_path)),
                patch.object(worker, "STATUS_PATH", str(status_path)),
                patch.object(worker, "GITHUB_GRAPHQL_BATCH_SIZE", 0),
                patch.object(worker.github_session, "get", side_effect=fake_github_get),
                patch.object(worker.memory_session, "post", side_effect=fake_memory_post),
            ):
                outcome = worker.run_cycle(
                    settings={"content_limit": 100000, "issues_per_repo": 50},
                    token="tok",
                )

            self.assertEqual(outcome, "idle")
            saved = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertNotIn("file_101_bad.py", saved)
            self.assertEqual(saved["file_101_good.py"], {"sha": "sha-good", "memory_id": "mem-good"})

            status = json.loads(status_path.read_text(encoding="utf-8"))
            self.assertEqual(status["status"], "idle")
            self.assertEqual(status["items_processed"], 1)
            self.assertEqual(len(status["details"]["failed_items"]), 1)
            self.assertEqual(status["details"]["failed_items"][0]["path"], "bad.py")
            self.assertIn("422", status["details"]["failed_items"][0]["error"])

    def test_github_rate_limit_403_and_429_abort_immediately_without_sleep_and_defer(self):
        cases = [
            ("http_403_body", _FakeResponse(403, {"message": "API rate limit exceeded"}, text="API rate limit exceeded")),
            ("http_403_header", _FakeResponse(403, {"message": "Forbidden"}, text="Forbidden", headers={"X-RateLimit-Remaining": "0"})),
            ("http_429", _FakeResponse(429, {"message": "Too Many Requests"}, text="Too Many Requests", headers={"Retry-After": "60"})),
            ("http_503", _FakeResponse(503, {"message": "Service Unavailable"}, text="Service Unavailable")),
        ]
        for case_name, error_response in cases:
            with self.subTest(case=case_name):
                with tempfile.TemporaryDirectory() as tmpdir:
                    state_path = Path(tmpdir) / "config" / "state.json"
                    status_path = Path(tmpdir) / "status" / "github-worker.json"
                    repo = self._sample_repo()
                    encoded = base64.b64encode(b"print('ok')").decode("ascii")
                    blob_calls = []

                    def fake_github_get(url, headers=None, timeout=20):
                        if "/user/repos" in url:
                            return _FakeResponse(200, [repo])
                        if "/git/trees/" in url:
                            return _FakeResponse(
                                200,
                                {
                                    "tree": [
                                        {"type": "blob", "path": "first.py", "sha": "sha-1"},
                                        {"type": "blob", "path": "second.py", "sha": "sha-2"},
                                        {"type": "blob", "path": "third.py", "sha": "sha-3"},
                                    ]
                                },
                            )
                        if "/git/blobs/" in url:
                            blob_calls.append(url)
                            if len(blob_calls) == 1:
                                return _FakeResponse(200, {"content": encoded})
                            return error_response
                        raise AssertionError(f"Should have aborted before calling {url}")

                    def fake_memory_post(url, json=None, timeout=35):
                        return _FakeResponse(201, {"memory": {"id": "mem-1"}})

                    with (
                        patch.object(worker, "STATE_PATH", str(state_path)),
                        patch.object(worker, "STATUS_PATH", str(status_path)),
                        patch.object(worker, "GITHUB_INDEX_CONCURRENCY", 1),
                        patch.object(worker, "GITHUB_MEMORY_PUSH_CONCURRENCY", None),
                        patch.object(worker, "GITHUB_GRAPHQL_BATCH_SIZE", 0),
                        patch.object(worker.github_session, "get", side_effect=fake_github_get),
                        patch.object(worker.memory_session, "post", side_effect=fake_memory_post),
                        patch.object(worker.time, "sleep") as sleep_mock,
                    ):
                        outcome = worker.run_cycle(
                            settings={"content_limit": 100000, "issues_per_repo": 50},
                            token="tok",
                        )

                    self.assertEqual(outcome, "deferred")
                    sleep_mock.assert_not_called()
                    # Aborted on the 2nd blob; 3rd blob was never requested.
                    self.assertEqual(len(blob_calls), 2)

                    saved = json.loads(state_path.read_text(encoding="utf-8"))
                    self.assertEqual(saved["file_101_first.py"], {"sha": "sha-1", "memory_id": "mem-1"})
                    self.assertNotIn("repo_meta_101", saved)

                    status = json.loads(status_path.read_text(encoding="utf-8"))
                    self.assertEqual(status["status"], "deferred")
                    self.assertTrue(status.get("last_error"))
                    self.assertEqual(status["items_processed"], 1)
                    self.assertNotIn("last_success_at", status)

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
                patch.object(worker, "GITHUB_GRAPHQL_BATCH_SIZE", 0),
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
                "repo_issues_since_101": "2026-05-01T12:05:00Z",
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

    def test_index_issues_and_prs_sends_github_updated_at_and_omits_updated_at(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            state_path = Path(tmpdir) / "config" / "state.json"
            state = {}
            repo = self._sample_repo()
            settings = {"content_limit": 100000, "issues_per_repo": 50}
            issues_payload = [
                {
                    "id": 901,
                    "number": 7,
                    "title": "New issue",
                    "state": "open",
                    "updated_at": "2026-05-10T08:30:00Z",
                    "user": {"login": "octocat"},
                    "body": "Details",
                    "html_url": "https://github.com/octo/demo/issues/7",
                }
            ]
            requests_seen = []

            def fake_memory_post(url, json=None, timeout=35):
                requests_seen.append((url, dict(json)))
                return _FakeResponse(200, {"memory": {"id": "mem-901"}})

            with (
                patch.object(worker, "STATE_PATH", str(state_path)),
                patch.object(worker, "github_api_get", return_value=issues_payload),
                patch.object(worker.memory_session, "post", side_effect=fake_memory_post),
            ):
                indexed = worker.index_issues_and_prs(repo, state, settings, "tok")

            self.assertEqual(indexed, 1)
            self.assertEqual(len(requests_seen), 1)
            sent_meta = requests_seen[0][1]["metadata"]
            self.assertEqual(sent_meta["github_updated_at"], "2026-05-10T08:30:00Z")
            self.assertNotIn("updated_at", sent_meta)
            self.assertEqual(
                state["issue_901"],
                {"updated_at": "2026-05-10T08:30:00Z", "memory_id": "mem-901"},
            )

    def test_fetch_memories_from_api_prefers_github_updated_at_and_falls_back_to_updated_at(self):
        backend_rows = [
            {
                "id": 20,
                "document": "x",
                "metadata": {
                    "source": "github",
                    "type": "github_discussion",
                    "uid": "issue_601",
                    "github_updated_at": "2026-05-10T09:00:00Z",
                    "updated_at": "1715331600.123",
                },
            },
            {
                "id": 19,
                "document": "x",
                "metadata": {
                    "source": "github",
                    "type": "github_discussion",
                    "uid": "issue_602",
                    "updated_at": "2026-05-09T08:00:00Z",
                },
            },
            {
                "id": 18,
                "document": "x",
                "metadata": {
                    "source": "github",
                    "type": "github_discussion",
                    "uid": "issue_603",
                },
            },
        ]

        def fake_memory_get(url, params=None, timeout=35):
            return _FakeResponse(200, {"success": True, "memories": backend_rows})

        with patch.object(worker.memory_session, "get", side_effect=fake_memory_get):
            rebuilt = worker.fetch_memories_from_api()

        self.assertEqual(
            rebuilt["issue_601"],
            {"updated_at": "2026-05-10T09:00:00Z", "memory_id": "20"},
        )
        self.assertEqual(
            rebuilt["issue_602"],
            {"updated_at": "2026-05-09T08:00:00Z", "memory_id": "19"},
        )
        self.assertEqual(
            rebuilt["issue_603"],
            {"updated_at": None, "memory_id": "18"},
        )

    def test_run_cycle_skips_forks(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            fork = {**self._sample_repo(), "id": 201, "full_name": "octo/forked", "fork": True}
            owned = {**self._sample_repo(), "id": 202, "full_name": "octo/owned", "fork": False}
            requested = []

            def fake_github_get(url, headers=None, timeout=20):
                requested.append(url)
                if "/user/repos" in url:
                    return _FakeResponse(200, [fork, owned])
                if "/git/trees/" in url:
                    return _FakeResponse(200, {"tree": []})
                return _FakeResponse(200, [])

            with (
                patch.object(worker, "STATE_PATH", str(Path(tmpdir) / "state.json")),
                patch.object(worker, "STATUS_PATH", str(Path(tmpdir) / "status.json")),
                patch.object(worker.github_session, "get", side_effect=fake_github_get),
            ):
                outcome = worker.run_cycle(settings={"content_limit": 1000, "issues_per_repo": 50}, token="tok")

            self.assertEqual(outcome, "idle")
            self.assertFalse([url for url in requested if "octo/forked" in url])
            self.assertTrue([url for url in requested if "octo/owned/git/trees/" in url])
            self.assertTrue([url for url in requested if "octo/owned/issues" in url])

    def test_run_cycle_indexes_multiple_repos_when_first_repo_has_issues(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            state_path = Path(tmpdir) / "config" / "state.json"
            status_path = Path(tmpdir) / "status" / "github.json"
            repo1 = {
                "id": 101,
                "full_name": "octo/repo1",
                "pushed_at": "2026-05-01T12:00:00Z",
                "default_branch": "main",
                "language": "Python",
            }
            repo2 = {
                "id": 102,
                "full_name": "octo/repo2",
                "pushed_at": "2026-05-02T12:00:00Z",
                "default_branch": "main",
                "language": "Python",
            }
            encoded = base64.b64encode(b"print('ok')").decode("ascii")

            def fake_github_get(url, headers=None, timeout=20):
                if "/user/repos" in url:
                    return _FakeResponse(200, [repo1, repo2])
                if "/repos/octo/repo1/git/trees/" in url:
                    return _FakeResponse(
                        200,
                        {"tree": [{"type": "blob", "path": "a.py", "sha": "sha-a"}]},
                    )
                if "/repos/octo/repo2/git/trees/" in url:
                    return _FakeResponse(
                        200,
                        {"tree": [{"type": "blob", "path": "b.py", "sha": "sha-b"}]},
                    )
                if "/git/blobs/" in url:
                    return _FakeResponse(200, {"content": encoded})
                if "/repos/octo/repo1/issues?" in url:
                    return _FakeResponse(
                        200,
                        [
                            {
                                "id": 801,
                                "number": 1,
                                "title": "First repo issue",
                                "state": "open",
                                "updated_at": "2026-05-01T12:10:00Z",
                                "user": {"login": "octocat"},
                                "body": "Issue body",
                                "html_url": "https://github.com/octo/repo1/issues/1",
                            }
                        ],
                    )
                if "/repos/octo/repo2/issues?" in url:
                    return _FakeResponse(200, [])
                raise AssertionError(f"Unexpected GitHub URL: {url}")

            post_calls = []
            next_id = {"value": 100}

            def fake_memory_post(url, json=None, timeout=35):
                payload = dict(json or {})
                post_calls.append((url, payload))
                meta = payload.get("metadata") or {}
                if "updated_at" in meta:
                    return _FakeResponse(500, {"detail": 'column "updated_at" specified more than once'})
                next_id["value"] += 1
                return _FakeResponse(200, {"success": True, "memory": {"id": str(next_id["value"])}})

            with (
                patch.object(worker, "STATE_PATH", str(state_path)),
                patch.object(worker, "STATUS_PATH", str(status_path)),
                patch.object(worker, "GITHUB_GRAPHQL_BATCH_SIZE", 0),
                patch.object(worker.github_session, "get", side_effect=fake_github_get),
                patch.object(worker.memory_session, "post", side_effect=fake_memory_post),
            ):
                outcome = worker.run_cycle(
                    settings={"content_limit": 100000, "issues_per_repo": 50},
                    token="tok",
                )

            self.assertEqual(outcome, "idle")
            status = json.loads(status_path.read_text(encoding="utf-8"))
            self.assertEqual(status["status"], "idle")
            persisted = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertIn("file_101_a.py", persisted)
            self.assertIn("issue_801", persisted)
            self.assertIn("file_102_b.py", persisted)
            self.assertEqual(persisted["issue_801"]["updated_at"], "2026-05-01T12:10:00Z")
            issue_posts = [p for _, p in post_calls if (p.get("metadata") or {}).get("type") == "github_discussion"]
            self.assertEqual(len(issue_posts), 1)
            self.assertEqual(issue_posts[0]["metadata"]["github_updated_at"], "2026-05-01T12:10:00Z")
            self.assertNotIn("updated_at", issue_posts[0]["metadata"])

    def test_concurrent_indexing_overlaps_requests_respects_caps_and_matches_sequential_output(self):
        repo = self._sample_repo()
        settings = {"content_limit": 24, "issues_per_repo": 50}
        tree_entries = [
            {"type": "tree", "path": "src", "sha": "tree-1"},
            {"type": "blob", "path": "node_modules/ignored.js", "sha": "sha-ign-dir"},
            {"type": "blob", "path": "assets/logo.png", "sha": "sha-ign-ext"},
            {"type": "blob", "path": "src/unchanged.py", "sha": "sha-unchanged"},
        ]
        blob_contents = {}
        for idx in range(24):
            path = f"src/mod_{idx:02d}.py"
            sha = f"sha-{idx:02d}"
            tree_entries.append({"type": "blob", "path": path, "sha": sha})
            raw_text = f"def fn_{idx}(): return '{'x' * 40}'\n"
            blob_contents[sha] = base64.b64encode(raw_text.encode("utf-8")).decode("ascii")

        def run_with_concurrency(blob_cap, push_cap, delay_s):
            with tempfile.TemporaryDirectory() as tmpdir:
                state_path = Path(tmpdir) / "config" / "state.json"
                state = {
                    "file_101_src/unchanged.py": {"sha": "sha-unchanged", "memory_id": "mem-unchanged"},
                    "file_101_src/mod_00.py": {"sha": "sha-old-00", "memory_id": "mem-existing-00"},
                    "file_101_src/mod_05.py": {"sha": "sha-old-05", "memory_id": "mem-existing-05"},
                }
                progress = {"files_indexed": 0, "discussions_indexed": 0}
                metrics_lock = threading.Lock()
                metrics = {
                    "in_flight_blobs": 0,
                    "max_in_flight_blobs": 0,
                    "in_flight_pushes": 0,
                    "max_in_flight_pushes": 0,
                    "in_flight_total": 0,
                    "max_in_flight_total": 0,
                }
                payloads_by_path = {}

                def fake_github_get(url, headers=None, timeout=20):
                    if "/git/trees/" in url:
                        return _FakeResponse(200, {"tree": tree_entries})
                    if "/git/blobs/" in url:
                        sha = url.rsplit("/", 1)[-1]
                        with metrics_lock:
                            metrics["in_flight_blobs"] += 1
                            metrics["in_flight_total"] += 1
                            metrics["max_in_flight_blobs"] = max(
                                metrics["max_in_flight_blobs"], metrics["in_flight_blobs"]
                            )
                            metrics["max_in_flight_total"] = max(
                                metrics["max_in_flight_total"], metrics["in_flight_total"]
                            )
                        try:
                            if delay_s > 0:
                                time.sleep(delay_s)
                            return _FakeResponse(200, {"content": blob_contents[sha]})
                        finally:
                            with metrics_lock:
                                metrics["in_flight_blobs"] -= 1
                                metrics["in_flight_total"] -= 1
                    raise AssertionError(f"Unexpected GitHub URL: {url}")

                def fake_memory_post(url, json=None, timeout=35):
                    body = dict(json or {})
                    path = body["metadata"]["path"]
                    with metrics_lock:
                        metrics["in_flight_pushes"] += 1
                        metrics["in_flight_total"] += 1
                        metrics["max_in_flight_pushes"] = max(
                            metrics["max_in_flight_pushes"], metrics["in_flight_pushes"]
                        )
                        metrics["max_in_flight_total"] = max(
                            metrics["max_in_flight_total"], metrics["in_flight_total"]
                        )
                    try:
                        if delay_s > 0:
                            time.sleep(delay_s)
                        with metrics_lock:
                            payloads_by_path[path] = (url.rsplit("/", 1)[-1], body)
                        if url.endswith("/update"):
                            return _FakeResponse(200, {"success": True})
                        return _FakeResponse(201, {"memory": {"id": f"mem-{path}"}})
                    finally:
                        with metrics_lock:
                            metrics["in_flight_pushes"] -= 1
                            metrics["in_flight_total"] -= 1

                with (
                    patch.object(worker, "STATE_PATH", str(state_path)),
                    patch.object(worker, "GITHUB_INDEX_CONCURRENCY", blob_cap),
                    patch.object(worker, "GITHUB_MEMORY_PUSH_CONCURRENCY", push_cap),
                    patch.object(worker, "GITHUB_GRAPHQL_BATCH_SIZE", 0),
                    patch.object(worker.github_session, "get", side_effect=fake_github_get),
                    patch.object(worker.memory_session, "post", side_effect=fake_memory_post),
                ):
                    indexed = worker.index_repo_content(repo, state, settings, "tok", progress=progress)

                persisted = json.loads(state_path.read_text(encoding="utf-8"))
                return indexed, progress, persisted, payloads_by_path, metrics

        seq_indexed, seq_progress, seq_state, seq_payloads, seq_metrics = run_with_concurrency(1, None, 0.0)
        conc_indexed, conc_progress, conc_state, conc_payloads, conc_metrics = run_with_concurrency(4, 3, 0.006)

        self.assertEqual(seq_indexed, 24)
        self.assertEqual(conc_indexed, seq_indexed)
        self.assertEqual(conc_progress, seq_progress)
        self.assertEqual(conc_state, seq_state)
        self.assertEqual(conc_payloads, seq_payloads)

        # Regression guard: concurrent execution must overlap requests (max_in_flight > 1)
        # while strictly respecting both configured concurrency caps.
        self.assertEqual(seq_metrics["max_in_flight_total"], 1)
        self.assertGreater(conc_metrics["max_in_flight_blobs"], 1)
        self.assertLessEqual(conc_metrics["max_in_flight_blobs"], 4)
        self.assertGreater(conc_metrics["max_in_flight_pushes"], 1)
        self.assertLessEqual(conc_metrics["max_in_flight_pushes"], 3)
        self.assertGreater(conc_metrics["max_in_flight_total"], 1)

    def test_concurrent_throttling_and_transient_errors_abort_early_without_sleep(self):
        cases = [
            ("blob_403_ratelimit", "blob", _FakeResponse(403, {"message": "API rate limit exceeded"}, text="API rate limit exceeded", headers={"X-RateLimit-Remaining": "0"})),
            ("blob_429", "blob", _FakeResponse(429, {"message": "Too Many Requests"}, text="Too Many Requests", headers={"Retry-After": "60"})),
            ("blob_503", "blob", _FakeResponse(503, {"message": "Service Unavailable"}, text="Service Unavailable")),
            ("memory_503", "memory", _FakeResponse(503, {"detail": "AgentMemory unavailable"}, text="Service Unavailable")),
        ]
        for case_name, fail_stage, error_response in cases:
            with self.subTest(case=case_name):
                with tempfile.TemporaryDirectory() as tmpdir:
                    state_path = Path(tmpdir) / "config" / "state.json"
                    status_path = Path(tmpdir) / "status" / "github-worker.json"
                    repo = self._sample_repo()
                    encoded = base64.b64encode(b"print('ok')").decode("ascii")
                    tree = [
                        {"type": "blob", "path": f"src/f_{idx:02d}.py", "sha": f"sha-{idx:02d}"}
                        for idx in range(24)
                    ]
                    lock = threading.Lock()
                    blob_calls = []
                    push_calls = []
                    ok_pushed = threading.Event()
                    real_sleep = time.sleep

                    def fake_github_get(url, headers=None, timeout=20):
                        if "/user/repos" in url:
                            return _FakeResponse(200, [repo])
                        if "/git/trees/" in url:
                            return _FakeResponse(200, {"tree": tree})
                        if "/git/blobs/" in url:
                            sha = url.rsplit("/", 1)[-1]
                            with lock:
                                blob_calls.append(sha)
                            if fail_stage == "blob" and sha == "sha-01":
                                ok_pushed.wait(timeout=1.0)
                                return error_response
                            if sha != "sha-00":
                                real_sleep(0.01)
                            return _FakeResponse(200, {"content": encoded})
                        raise AssertionError(f"Should have aborted before calling {url}")

                    def fake_memory_post(url, json=None, timeout=35):
                        path = (json or {})["metadata"]["path"]
                        with lock:
                            push_calls.append(path)
                        if path == "src/f_00.py":
                            ok_pushed.set()
                            return _FakeResponse(201, {"memory": {"id": "mem-00"}})
                        if fail_stage == "memory" and path == "src/f_01.py":
                            ok_pushed.wait(timeout=1.0)
                            return error_response
                        real_sleep(0.01)
                        return _FakeResponse(201, {"memory": {"id": f"mem-{path}"}})

                    with (
                        patch.object(worker, "STATE_PATH", str(state_path)),
                        patch.object(worker, "STATUS_PATH", str(status_path)),
                        patch.object(worker, "GITHUB_INDEX_CONCURRENCY", 4),
                        patch.object(worker, "GITHUB_MEMORY_PUSH_CONCURRENCY", 4),
                        patch.object(worker, "GITHUB_GRAPHQL_BATCH_SIZE", 0),
                        patch.object(worker.github_session, "get", side_effect=fake_github_get),
                        patch.object(worker.memory_session, "post", side_effect=fake_memory_post),
                        patch.object(worker.time, "sleep") as sleep_mock,
                    ):
                        outcome = worker.run_cycle(
                            settings={"content_limit": 100000, "issues_per_repo": 50},
                            token="tok",
                        )

                    self.assertEqual(outcome, "deferred")
                    sleep_mock.assert_not_called()
                    # Sliding window + stop_fetching prevents submitting the remaining backlog.
                    self.assertLess(len(blob_calls), len(tree))

                    saved = json.loads(state_path.read_text(encoding="utf-8"))
                    self.assertEqual(saved["file_101_src/f_00.py"], {"sha": "sha-00", "memory_id": "mem-00"})
                    self.assertNotIn("repo_meta_101", saved)

                    status = json.loads(status_path.read_text(encoding="utf-8"))
                    self.assertEqual(status["status"], "deferred")
                    self.assertTrue(status.get("last_error"))
                    self.assertGreaterEqual(status["items_processed"], 1)
                    self.assertNotIn("last_success_at", status)

    def test_throttled_blob_fetch_drains_already_fetched_inflight_and_queued_items_before_deferring(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            state_path = Path(tmpdir) / "config" / "state.json"
            status_path = Path(tmpdir) / "status" / "github-worker.json"
            repo = self._sample_repo()
            encoded = base64.b64encode(b"print('ok')").decode("ascii")
            tree = [
                {"type": "blob", "path": f"src/f_{idx:02d}.py", "sha": f"sha-{idx:02d}"}
                for idx in range(12)
            ]
            lock = threading.Lock()
            blob_calls = []
            push_calls = []
            throttled = threading.Event()
            push_0_started = threading.Event()

            def fake_github_get(url, headers=None, timeout=20):
                if "/user/repos" in url:
                    return _FakeResponse(200, [repo])
                if "/git/trees/" in url:
                    return _FakeResponse(200, {"tree": tree})
                if "/git/blobs/" in url:
                    sha = url.rsplit("/", 1)[-1]
                    with lock:
                        blob_calls.append(sha)
                    if sha == "sha-00":
                        # Finishes immediately and enters push_pool (push_concurrency=1).
                        return _FakeResponse(200, {"content": encoded})
                    if sha == "sha-01":
                        # Finishes after sha-00 starts pushing so it is queued in ready_to_push
                        # when sha-03 hits 429.
                        push_0_started.wait(timeout=1.0)
                        return _FakeResponse(200, {"content": encoded})
                    if sha == "sha-02":
                        # Remains in-flight until AFTER sha-03 triggers 429, then succeeds.
                        throttled.wait(timeout=1.0)
                        return _FakeResponse(200, {"content": encoded})
                    if sha == "sha-03":
                        push_0_started.wait(timeout=1.0)
                        throttled.set()
                        return _FakeResponse(
                            429,
                            {"message": "Too Many Requests"},
                            text="Too Many Requests",
                            headers={"Retry-After": "60"},
                        )
                    return _FakeResponse(200, {"content": encoded})
                raise AssertionError(f"Unexpected GitHub URL: {url}")

            def fake_memory_post(url, json=None, timeout=35):
                path = (json or {})["metadata"]["path"]
                with lock:
                    push_calls.append(path)
                if path == "src/f_00.py":
                    push_0_started.set()
                    # Hold the single push worker until sha-03 has triggered throttling so
                    # sha-01 is queued in ready_to_push and sha-02 is still in-flight.
                    throttled.wait(timeout=1.0)
                return _FakeResponse(201, {"memory": {"id": f"mem-{path}"}})

            with (
                patch.object(worker, "STATE_PATH", str(state_path)),
                patch.object(worker, "STATUS_PATH", str(status_path)),
                patch.object(worker, "GITHUB_INDEX_CONCURRENCY", 4),
                patch.object(worker, "GITHUB_MEMORY_PUSH_CONCURRENCY", 1),
                patch.object(worker, "GITHUB_GRAPHQL_BATCH_SIZE", 0),
                patch.object(worker.github_session, "get", side_effect=fake_github_get),
                patch.object(worker.memory_session, "post", side_effect=fake_memory_post),
                patch.object(worker.time, "sleep") as sleep_mock,
            ):
                outcome = worker.run_cycle(
                    settings={"content_limit": 100000, "issues_per_repo": 50},
                    token="tok",
                )

            self.assertEqual(outcome, "deferred")
            sleep_mock.assert_not_called()
            # No new fetches scheduled beyond the initial window.
            self.assertLess(len(blob_calls), len(tree))
            self.assertNotIn("sha-05", blob_calls)

            # All three already-fetched files (in-flight push, queued ready_to_push,
            # and in-flight blob that succeeded) must be pushed and checkpointed.
            saved = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(
                saved["file_101_src/f_00.py"],
                {"sha": "sha-00", "memory_id": "mem-src/f_00.py"},
            )
            self.assertEqual(
                saved["file_101_src/f_01.py"],
                {"sha": "sha-01", "memory_id": "mem-src/f_01.py"},
            )
            self.assertEqual(
                saved["file_101_src/f_02.py"],
                {"sha": "sha-02", "memory_id": "mem-src/f_02.py"},
            )
            self.assertNotIn("file_101_src/f_03.py", saved)
            self.assertNotIn("repo_meta_101", saved)

            status = json.loads(status_path.read_text(encoding="utf-8"))
            self.assertEqual(status["status"], "deferred")
            self.assertGreaterEqual(status["items_processed"], 3)
            self.assertNotIn("last_success_at", status)

    def test_concurrent_permanent_backend_error_isolates_only_failing_files(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            state_path = Path(tmpdir) / "config" / "state.json"
            status_path = Path(tmpdir) / "status" / "github-worker.json"
            repo = self._sample_repo()
            encoded = base64.b64encode(b"x = 1").decode("ascii")
            permanent_codes = {
                "src/bad_400.py": 400,
                "src/bad_413.py": 413,
                "src/bad_422.py": 422,
            }
            tree = [
                {"type": "blob", "path": path, "sha": f"sha-{idx}"}
                for idx, path in enumerate(
                    list(permanent_codes.keys()) + [f"src/good_{i}.py" for i in range(9)]
                )
            ]

            def fake_github_get(url, headers=None, timeout=20):
                if "/user/repos" in url:
                    return _FakeResponse(200, [repo])
                if "/git/trees/" in url:
                    return _FakeResponse(200, {"tree": tree})
                if "/git/blobs/" in url:
                    return _FakeResponse(200, {"content": encoded})
                if "/issues?" in url:
                    return _FakeResponse(200, [])
                raise AssertionError(f"Unexpected GitHub URL: {url}")

            def fake_memory_post(url, json=None, timeout=35):
                path = (json or {})["metadata"]["path"]
                if path in permanent_codes:
                    code = permanent_codes[path]
                    return _FakeResponse(code, {"detail": f"permanent {code}"})
                return _FakeResponse(201, {"memory": {"id": f"mem-{path}"}})

            with (
                patch.object(worker, "STATE_PATH", str(state_path)),
                patch.object(worker, "STATUS_PATH", str(status_path)),
                patch.object(worker, "GITHUB_INDEX_CONCURRENCY", 4),
                patch.object(worker, "GITHUB_GRAPHQL_BATCH_SIZE", 0),
                patch.object(worker.github_session, "get", side_effect=fake_github_get),
                patch.object(worker.memory_session, "post", side_effect=fake_memory_post),
            ):
                outcome = worker.run_cycle(
                    settings={"content_limit": 100000, "issues_per_repo": 50},
                    token="tok",
                )

            self.assertEqual(outcome, "idle")
            saved = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertNotIn("repo_meta_101", saved)
            for bad_path in permanent_codes:
                self.assertNotIn(f"file_101_{bad_path}", saved)
            for i in range(9):
                self.assertIn(f"file_101_src/good_{i}.py", saved)

            status = json.loads(status_path.read_text(encoding="utf-8"))
            self.assertEqual(status["items_processed"], 9)
            failed_paths = {item["path"] for item in status["details"]["failed_items"]}
            self.assertEqual(failed_paths, set(permanent_codes.keys()))

    def test_concurrent_checkpointing_and_shutdown_signal_are_thread_safe(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            state_path = Path(tmpdir) / "config" / "state.json"
            state = {}
            repo = self._sample_repo()
            settings = {"content_limit": 100000, "issues_per_repo": 50}
            encoded = base64.b64encode(b"print('ok')").decode("ascii")
            tree = [
                {"type": "blob", "path": f"src/f_{idx:02d}.py", "sha": f"sha-{idx:02d}"}
                for idx in range(40)
            ]
            lock = threading.Lock()
            pushed_count = {"n": 0}
            blob_calls = []

            def fake_github_get(url, headers=None, timeout=20):
                if "/git/trees/" in url:
                    return _FakeResponse(200, {"tree": tree})
                if "/git/blobs/" in url:
                    with lock:
                        blob_calls.append(url)
                    time.sleep(0.003)
                    return _FakeResponse(200, {"content": encoded})
                raise AssertionError(f"Unexpected GitHub URL: {url}")

            def fake_memory_post(url, json=None, timeout=35):
                path = (json or {})["metadata"]["path"]
                time.sleep(0.003)
                with lock:
                    pushed_count["n"] += 1
                    if pushed_count["n"] == 8:
                        worker._shutdown_requested = True
                return _FakeResponse(201, {"memory": {"id": f"mem-{path}"}})

            try:
                with (
                    patch.object(worker, "STATE_PATH", str(state_path)),
                    patch.object(worker, "STATE_FLUSH_INTERVAL", 5),
                    patch.object(worker, "GITHUB_INDEX_CONCURRENCY", 4),
                    patch.object(worker, "GITHUB_GRAPHQL_BATCH_SIZE", 0),
                    patch.object(worker.github_session, "get", side_effect=fake_github_get),
                    patch.object(worker.memory_session, "post", side_effect=fake_memory_post),
                ):
                    indexed = worker.index_repo_content(repo, state, settings, "tok")
            finally:
                worker._shutdown_requested = False

            self.assertGreaterEqual(indexed, 8)
            self.assertLess(len(blob_calls), len(tree))
            persisted = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertNotIn("repo_meta_101", persisted)
            self.assertEqual(len(persisted), indexed)
            self.assertFalse((state_path.parent / "state.pending").exists())

    def _make_issue(self, issue_id, number, updated_at, title=None, state="open"):
        return {
            "id": issue_id,
            "number": number,
            "title": title or f"Issue #{number}",
            "state": state,
            "updated_at": updated_at,
            "user": {"login": "octocat"},
            "body": f"Body for issue #{number}",
            "html_url": f"https://github.com/octo/demo/issues/{number}",
        }

    def test_run_cycle_paginates_all_owned_repos_across_link_pages(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            state_path = Path(tmpdir) / "config" / "state.json"
            status_path = Path(tmpdir) / "status" / "github-worker.json"

            all_repos = [
                {
                    "id": 1000 + idx,
                    "full_name": f"octo/repo-{idx:02d}",
                    "pushed_at": f"2026-05-01T12:{idx:02d}:00Z",
                    "default_branch": "main",
                    "language": "Python",
                }
                for idx in range(1, 36)
            ]
            # Split 35 repos across 3 pages, including a duplicate repo on page 2 to verify dedup.
            page_1 = all_repos[:15]
            page_2 = [all_repos[14]] + all_repos[15:30]
            page_3 = all_repos[30:]
            page_2_url = "https://api.github.com/user/repos?affiliation=owner&sort=updated&per_page=100&page=2"
            page_3_url = "https://api.github.com/user/repos?affiliation=owner&sort=updated&per_page=100&page=3"

            repo_urls_seen = []

            def fake_github_get(url, headers=None, timeout=20):
                if "/user/repos" in url:
                    repo_urls_seen.append(url)
                    if url == page_2_url:
                        return _FakeResponse(
                            200,
                            page_2,
                            headers={"Link": f'<{page_3_url}>; rel="next", <{page_3_url}>; rel="last"'},
                        )
                    if url == page_3_url:
                        return _FakeResponse(
                            200,
                            page_3,
                            headers={"Link": f'<{page_2_url}>; rel="prev"'},
                        )
                    return _FakeResponse(
                        200,
                        page_1,
                        headers={"Link": f'<{page_2_url}>; rel="next", <{page_3_url}>; rel="last"'},
                    )
                if "/git/trees/" in url:
                    return _FakeResponse(200, {"tree": []})
                if "/issues?" in url:
                    return _FakeResponse(200, [])
                raise AssertionError(f"Unexpected GitHub URL: {url}")

            with (
                patch.object(worker, "STATE_PATH", str(state_path)),
                patch.object(worker, "STATUS_PATH", str(status_path)),
                patch.object(worker.github_session, "get", side_effect=fake_github_get),
            ):
                outcome = worker.run_cycle(
                    settings={"content_limit": 100000, "issues_per_repo": 50},
                    token="tok",
                )

            self.assertEqual(outcome, "idle")
            self.assertEqual(
                repo_urls_seen,
                [
                    "https://api.github.com/user/repos?affiliation=owner&sort=updated&per_page=100",
                    page_2_url,
                    page_3_url,
                ],
            )
            status = json.loads(status_path.read_text(encoding="utf-8"))
            self.assertEqual(status["status"], "idle")
            self.assertEqual(status["details"]["repos_scanned"], 35)
            persisted = json.loads(state_path.read_text(encoding="utf-8"))
            for repo in all_repos:
                self.assertEqual(persisted[f"repo_meta_{repo['id']}"], repo["pushed_at"])

    def test_index_issues_sorted_by_updated_desc_reindexes_old_issue_and_stores_watermark(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            state_path = Path(tmpdir) / "config" / "state.json"
            repo = self._sample_repo()
            settings = {"content_limit": 100000, "issues_per_repo": 50}
            state = {
                "issue_1": {"updated_at": "2026-01-01T00:00:00Z", "memory_id": "mem-issue-1"},
            }

            # 60 issues where issue #1 (oldest created) has the newest updated_at.
            all_issues = [
                self._make_issue(1, 1, "2026-05-15T12:00:00Z", title="Old issue with new comment")
            ]
            for num in range(60, 1, -1):
                all_issues.append(
                    self._make_issue(num, num, f"2026-04-01T00:{num % 60:02d}:00Z")
                )

            page_2_url = "https://api.github.com/repos/octo/demo/issues?state=all&sort=updated&direction=desc&per_page=50&page=2"
            issue_urls_seen = []

            def fake_github_get(url, headers=None, timeout=20):
                issue_urls_seen.append(url)
                if "page=2" in url:
                    raise AssertionError("Initial scan without watermark should not fetch page 2")
                self.assertIn("state=all", url)
                self.assertIn("sort=updated", url)
                self.assertIn("direction=desc", url)
                self.assertIn("per_page=50", url)
                self.assertNotIn("since=", url)
                return _FakeResponse(
                    200,
                    all_issues[:50],
                    headers={"Link": f'<{page_2_url}>; rel="next"'},
                )

            post_calls = []
            counter = {"n": 0}

            def fake_memory_post(url, json=None, timeout=35):
                post_calls.append((url, dict(json)))
                if url.endswith("/update"):
                    return _FakeResponse(200, {"success": True})
                counter["n"] += 1
                return _FakeResponse(201, {"memory": {"id": f"mem-new-{counter['n']}"}})

            with (
                patch.object(worker, "STATE_PATH", str(state_path)),
                patch.object(worker.github_session, "get", side_effect=fake_github_get),
                patch.object(worker.memory_session, "post", side_effect=fake_memory_post),
            ):
                indexed = worker.index_issues_and_prs(repo, state, settings, "tok")

            self.assertEqual(indexed, 50)
            self.assertEqual(len(issue_urls_seen), 1)
            update_calls = [(u, p) for u, p in post_calls if u.endswith("/update")]
            self.assertEqual(len(update_calls), 1)
            self.assertEqual(update_calls[0][1]["id"], "mem-issue-1")
            self.assertEqual(update_calls[0][1]["metadata"]["number"], 1)

            persisted = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(
                persisted["issue_1"],
                {"updated_at": "2026-05-15T12:00:00Z", "memory_id": "mem-issue-1"},
            )
            self.assertEqual(persisted["repo_issues_since_101"], "2026-05-15T12:00:00Z")

    def test_followup_issue_scan_with_watermark_paginates_beyond_issues_per_repo_and_skips_boundary(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            state_path = Path(tmpdir) / "config" / "state.json"
            repo = self._sample_repo()
            # Small issues_per_repo to verify follow-up watermark scan paginates beyond it.
            settings = {"content_limit": 100000, "issues_per_repo": 5}
            watermark = "2026-05-01T12:00:00Z"
            state = {
                "repo_issues_since_101": watermark,
                "issue_100": {"updated_at": watermark, "memory_id": "mem-boundary"},
                "issue_101": {"updated_at": "2026-04-20T00:00:00Z", "memory_id": "mem-existing-101"},
            }

            page_1_issues = [
                self._make_issue(200 + idx, 200 + idx, f"2026-05-02T12:{20 - idx:02d}:00Z")
                for idx in range(6)
            ]
            page_2_issues = [
                self._make_issue(101, 101, "2026-05-02T11:00:00Z", title="Updated older issue"),
                *[
                    self._make_issue(300 + idx, 300 + idx, f"2026-05-02T10:{10 - idx:02d}:00Z")
                    for idx in range(4)
                ],
                # Inclusive since boundary item: unchanged, must be skipped.
                self._make_issue(100, 100, watermark, title="Boundary unchanged"),
            ]
            page_2_url = (
                "https://api.github.com/repos/octo/demo/issues"
                f"?state=all&sort=updated&direction=desc&per_page=100&since={watermark}&page=2"
            )

            urls_seen = []

            def fake_github_get(url, headers=None, timeout=20):
                urls_seen.append(url)
                if url == page_2_url:
                    return _FakeResponse(200, page_2_issues)
                self.assertIn("state=all", url)
                self.assertIn("sort=updated", url)
                self.assertIn("direction=desc", url)
                self.assertIn("per_page=100", url)
                self.assertIn(f"since={watermark}", url)
                return _FakeResponse(
                    200,
                    page_1_issues,
                    headers={"Link": f'<{page_2_url}>; rel="next"'},
                )

            post_calls = []
            counter = {"n": 0}

            def fake_memory_post(url, json=None, timeout=35):
                post_calls.append((url, dict(json)))
                if url.endswith("/update"):
                    return _FakeResponse(200, {"success": True})
                counter["n"] += 1
                return _FakeResponse(201, {"memory": {"id": f"mem-new-{counter['n']}"}})

            with (
                patch.object(worker, "STATE_PATH", str(state_path)),
                patch.object(worker.github_session, "get", side_effect=fake_github_get),
                patch.object(worker.memory_session, "post", side_effect=fake_memory_post),
            ):
                indexed = worker.index_issues_and_prs(repo, state, settings, "tok")

            # 6 on page 1 + 5 updated on page 2 = 11 indexed; boundary issue_100 skipped.
            self.assertEqual(indexed, 11)
            self.assertEqual(len(urls_seen), 2)
            posted_uids = [p["metadata"]["uid"] for _, p in post_calls]
            self.assertNotIn("issue_100", posted_uids)
            self.assertIn("issue_101", posted_uids)

            update_calls = [(u, p) for u, p in post_calls if u.endswith("/update")]
            self.assertEqual(len(update_calls), 1)
            self.assertEqual(update_calls[0][1]["id"], "mem-existing-101")

            persisted = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(persisted["repo_issues_since_101"], "2026-05-02T12:20:00Z")

    def test_rate_limit_and_transient_error_on_page_2_of_repos_and_issues_defer_without_sleep(self):
        error_cases = [
            ("http_403_rate_limit", _FakeResponse(403, {"message": "API rate limit exceeded"}, text="API rate limit exceeded")),
            ("http_429", _FakeResponse(429, {"message": "Too Many Requests"}, text="Too Many Requests", headers={"Retry-After": "60"})),
            ("http_503", _FakeResponse(503, {"message": "Service Unavailable"}, text="Service Unavailable")),
        ]
        for case_name, error_response in error_cases:
            with self.subTest(endpoint="user_repos", case=case_name):
                with tempfile.TemporaryDirectory() as tmpdir:
                    state_path = Path(tmpdir) / "config" / "state.json"
                    status_path = Path(tmpdir) / "status" / "github-worker.json"
                    repo_1 = self._sample_repo()
                    page_2_repos_url = "https://api.github.com/user/repos?affiliation=owner&sort=updated&per_page=100&page=2"

                    def fake_github_get_repos(url, headers=None, timeout=20):
                        if url == page_2_repos_url:
                            return error_response
                        if "/user/repos" in url:
                            return _FakeResponse(
                                200,
                                [repo_1],
                                headers={"Link": f'<{page_2_repos_url}>; rel="next"'},
                            )
                        if "/git/trees/" in url:
                            return _FakeResponse(200, {"tree": []})
                        if "/issues?" in url:
                            return _FakeResponse(200, [self._make_issue(501, 1, "2026-05-01T12:05:00Z")])
                        raise AssertionError(f"Unexpected GitHub URL: {url}")

                    def fake_memory_post(url, json=None, timeout=35):
                        return _FakeResponse(201, {"memory": {"id": "mem-501"}})

                    with (
                        patch.object(worker, "STATE_PATH", str(state_path)),
                        patch.object(worker, "STATUS_PATH", str(status_path)),
                        patch.object(worker.github_session, "get", side_effect=fake_github_get_repos),
                        patch.object(worker.memory_session, "post", side_effect=fake_memory_post),
                        patch.object(worker.time, "sleep") as sleep_mock,
                    ):
                        outcome = worker.run_cycle(
                            settings={"content_limit": 100000, "issues_per_repo": 50},
                            token="tok",
                        )

                    self.assertEqual(outcome, "deferred")
                    sleep_mock.assert_not_called()
                    saved = json.loads(state_path.read_text(encoding="utf-8"))
                    self.assertEqual(
                        saved["issue_501"],
                        {"updated_at": "2026-05-01T12:05:00Z", "memory_id": "mem-501"},
                    )
                    status = json.loads(status_path.read_text(encoding="utf-8"))
                    self.assertEqual(status["status"], "deferred")
                    self.assertEqual(status["details"]["repos_scanned"], 1)
                    self.assertEqual(status["details"]["discussions_indexed"], 1)

            with self.subTest(endpoint="repo_issues", case=case_name):
                with tempfile.TemporaryDirectory() as tmpdir:
                    state_path = Path(tmpdir) / "config" / "state.json"
                    status_path = Path(tmpdir) / "status" / "github-worker.json"
                    state_path.parent.mkdir(parents=True, exist_ok=True)
                    initial_watermark = "2026-05-01T00:00:00Z"
                    repo_1 = self._sample_repo()
                    state_path.write_text(
                        json.dumps(
                            {
                                "repo_meta_101": repo_1["pushed_at"],
                                "repo_issues_since_101": initial_watermark,
                            }
                        ),
                        encoding="utf-8",
                    )
                    page_2_issues_url = (
                        "https://api.github.com/repos/octo/demo/issues"
                        f"?state=all&sort=updated&direction=desc&per_page=100&since={initial_watermark}&page=2"
                    )

                    def fake_github_get_issues(url, headers=None, timeout=20):
                        if "/user/repos" in url:
                            return _FakeResponse(200, [repo_1])
                        if url == page_2_issues_url:
                            return error_response
                        if "/issues?" in url:
                            return _FakeResponse(
                                200,
                                [self._make_issue(601, 10, "2026-05-02T12:00:00Z")],
                                headers={"Link": f'<{page_2_issues_url}>; rel="next"'},
                            )
                        raise AssertionError(f"Unexpected GitHub URL: {url}")

                    def fake_memory_post(url, json=None, timeout=35):
                        return _FakeResponse(201, {"memory": {"id": "mem-601"}})

                    with (
                        patch.object(worker, "STATE_PATH", str(state_path)),
                        patch.object(worker, "STATUS_PATH", str(status_path)),
                        patch.object(worker.github_session, "get", side_effect=fake_github_get_issues),
                        patch.object(worker.memory_session, "post", side_effect=fake_memory_post),
                        patch.object(worker.time, "sleep") as sleep_mock,
                    ):
                        outcome = worker.run_cycle(
                            settings={"content_limit": 100000, "issues_per_repo": 50},
                            token="tok",
                        )

                    self.assertEqual(outcome, "deferred")
                    sleep_mock.assert_not_called()
                    saved = json.loads(state_path.read_text(encoding="utf-8"))
                    self.assertEqual(
                        saved["issue_601"],
                        {"updated_at": "2026-05-02T12:00:00Z", "memory_id": "mem-601"},
                    )
                    # Watermark must NOT advance when page 2 fails.
                    self.assertEqual(saved["repo_issues_since_101"], initial_watermark)
                    status = json.loads(status_path.read_text(encoding="utf-8"))
                    self.assertEqual(status["status"], "deferred")
                    self.assertNotIn("last_success_at", status)

    def test_permanent_issue_failure_and_shutdown_do_not_advance_issue_watermark(self):
        with self.subTest(reason="permanent_422"):
            with tempfile.TemporaryDirectory() as tmpdir:
                state_path = Path(tmpdir) / "config" / "state.json"
                repo = self._sample_repo()
                initial_watermark = "2026-05-01T00:00:00Z"
                state = {"repo_issues_since_101": initial_watermark}
                failed_items = []
                issues_payload = [
                    self._make_issue(701, 1, "2026-05-03T00:00:00Z"),
                    self._make_issue(702, 2, "2026-05-02T00:00:00Z"),
                ]

                def fake_memory_post(url, json=None, timeout=35):
                    if json["metadata"]["number"] == 1:
                        return _FakeResponse(422, {"detail": "invalid issue"})
                    return _FakeResponse(201, {"memory": {"id": "mem-702"}})

                with (
                    patch.object(worker, "STATE_PATH", str(state_path)),
                    patch.object(worker.github_session, "get", return_value=_FakeResponse(200, issues_payload)),
                    patch.object(worker.memory_session, "post", side_effect=fake_memory_post),
                ):
                    indexed = worker.index_issues_and_prs(
                        repo,
                        state,
                        {"content_limit": 100000, "issues_per_repo": 50},
                        "tok",
                        failed_items=failed_items,
                    )

                self.assertEqual(indexed, 1)
                self.assertEqual(len(failed_items), 1)
                self.assertEqual(state["repo_issues_since_101"], initial_watermark)
                persisted = json.loads(state_path.read_text(encoding="utf-8"))
                self.assertEqual(persisted["repo_issues_since_101"], initial_watermark)
                self.assertEqual(
                    persisted["issue_702"],
                    {"updated_at": "2026-05-02T00:00:00Z", "memory_id": "mem-702"},
                )

        with self.subTest(reason="shutdown_mid_pagination"):
            with tempfile.TemporaryDirectory() as tmpdir:
                state_path = Path(tmpdir) / "config" / "state.json"
                repo = self._sample_repo()
                initial_watermark = "2026-05-01T00:00:00Z"
                state = {"repo_issues_since_101": initial_watermark}
                page_2_url = (
                    "https://api.github.com/repos/octo/demo/issues"
                    f"?state=all&sort=updated&direction=desc&per_page=100&since={initial_watermark}&page=2"
                )
                urls_seen = []

                def fake_github_get(url, headers=None, timeout=20):
                    urls_seen.append(url)
                    if url == page_2_url:
                        raise AssertionError("Should not fetch page 2 after shutdown requested")
                    return _FakeResponse(
                        200,
                        [self._make_issue(801, 1, "2026-05-04T00:00:00Z")],
                        headers={"Link": f'<{page_2_url}>; rel="next"'},
                    )

                def fake_memory_post(url, json=None, timeout=35):
                    worker._shutdown_requested = True
                    return _FakeResponse(201, {"memory": {"id": "mem-801"}})

                try:
                    with (
                        patch.object(worker, "STATE_PATH", str(state_path)),
                        patch.object(worker.github_session, "get", side_effect=fake_github_get),
                        patch.object(worker.memory_session, "post", side_effect=fake_memory_post),
                    ):
                        indexed = worker.index_issues_and_prs(
                            repo,
                            state,
                            {"content_limit": 100000, "issues_per_repo": 50},
                            "tok",
                        )
                finally:
                    worker._shutdown_requested = False

                self.assertEqual(indexed, 1)
                self.assertEqual(len(urls_seen), 1)
                persisted = json.loads(state_path.read_text(encoding="utf-8"))
                self.assertEqual(
                    persisted["issue_801"],
                    {"updated_at": "2026-05-04T00:00:00Z", "memory_id": "mem-801"},
                )
                self.assertEqual(persisted["repo_issues_since_101"], initial_watermark)

    def test_pagination_guards_reject_cyclic_malformed_and_non_github_link_headers(self):
        initial_watermark = "2026-05-01T00:00:00Z"
        first_url = (
            "https://api.github.com/repos/octo/demo/issues"
            f"?state=all&sort=updated&direction=desc&per_page=100&since={initial_watermark}"
        )
        bad_links = [
            ("cyclic_self", f'<{first_url}>; rel="next"'),
            ("non_github_host", '<https://evil.example.com/repos/octo/demo/issues?page=2>; rel="next"'),
            ("http_scheme", '<http://api.github.com/repos/octo/demo/issues?page=2>; rel="next"'),
            ("userinfo_host", '<https://attacker@api.github.com/repos/octo/demo/issues?page=2>; rel="next"'),
            ("malformed_relative", '</repos/octo/demo/issues?page=2>; rel="next"'),
        ]
        for case_name, link_header in bad_links:
            with self.subTest(case=case_name):
                with tempfile.TemporaryDirectory() as tmpdir:
                    state_path = Path(tmpdir) / "config" / "state.json"
                    repo = self._sample_repo()
                    state = {"repo_issues_since_101": initial_watermark}
                    urls_seen = []

                    def fake_github_get(url, headers=None, timeout=20):
                        urls_seen.append(url)
                        self.assertEqual(url, first_url)
                        return _FakeResponse(
                            200,
                            [self._make_issue(901, 1, "2026-05-05T00:00:00Z")],
                            headers={"Link": link_header},
                        )

                    def fake_memory_post(url, json=None, timeout=35):
                        return _FakeResponse(201, {"memory": {"id": "mem-901"}})

                    with (
                        patch.object(worker, "STATE_PATH", str(state_path)),
                        patch.object(worker.github_session, "get", side_effect=fake_github_get),
                        patch.object(worker.memory_session, "post", side_effect=fake_memory_post),
                    ):
                        indexed = worker.index_issues_and_prs(
                            repo,
                            state,
                            {"content_limit": 100000, "issues_per_repo": 50},
                            "tok",
                        )

                    self.assertEqual(indexed, 1)
                    self.assertEqual(urls_seen, [first_url])
                    # Abnormal pagination termination must not advance the watermark.
                    self.assertEqual(state["repo_issues_since_101"], initial_watermark)

    def test_reconciled_state_missing_watermark_falls_back_cleanly_without_duplicates(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            state_path = Path(tmpdir) / "config" / "state.json"
            repo = self._sample_repo()
            # Reconciled state has tracked issue checkpoints but no repo_issues_since_101 watermark.
            state = {
                "issue_501": {"updated_at": "2026-05-01T12:00:00Z", "memory_id": "mem-501"},
            }
            urls_seen = []

            def fake_github_get(url, headers=None, timeout=20):
                urls_seen.append(url)
                return _FakeResponse(
                    200,
                    [self._make_issue(501, 1, "2026-05-01T12:00:00Z")],
                )

            with (
                patch.object(worker, "STATE_PATH", str(state_path)),
                patch.object(worker.github_session, "get", side_effect=fake_github_get),
                patch.object(worker.memory_session, "post") as post_mock,
            ):
                indexed = worker.index_issues_and_prs(
                    repo,
                    state,
                    {"content_limit": 100000, "issues_per_repo": 50},
                    "tok",
                )

            self.assertEqual(indexed, 0)
            post_mock.assert_not_called()
            self.assertEqual(len(urls_seen), 1)
            self.assertIn("sort=updated&direction=desc&per_page=50", urls_seen[0])
            self.assertNotIn("since=", urls_seen[0])
            persisted = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(persisted["repo_issues_since_101"], "2026-05-01T12:00:00Z")

    def test_issues_etag_304_not_modified_skips_json_parsing_and_preserves_state(self):
        watermark = "2026-05-01T12:00:00Z"
        expected_url = (
            "https://api.github.com/repos/octo/demo/issues"
            f"?state=all&sort=updated&direction=desc&per_page=100&since={watermark}"
        )
        stored_etag = 'W/"issues-etag-101"'

        for case_name, response_headers in [
            ("with_etag_header", {"ETag": stored_etag}),
            ("without_etag_header", {}),
        ]:
            with self.subTest(case=case_name):
                with tempfile.TemporaryDirectory() as tmpdir:
                    state_path = Path(tmpdir) / "config" / "state.json"
                    repo = self._sample_repo()
                    state = {
                        "repo_issues_since_101": watermark,
                        "repo_issues_etag_101": {"url": expected_url, "etag": stored_etag},
                    }
                    seen_headers = []

                    class _NotModifiedResponse(_FakeResponse):
                        def json(self):
                            raise AssertionError("response.json() must not be called on HTTP 304")

                    def fake_github_get(url, headers=None, timeout=20):
                        self.assertEqual(url, expected_url)
                        seen_headers.append(dict(headers or {}))
                        return _NotModifiedResponse(304, payload=None, headers=response_headers)

                    with (
                        patch.object(worker, "STATE_PATH", str(state_path)),
                        patch.object(worker.github_session, "get", side_effect=fake_github_get),
                        patch.object(worker.memory_session, "post") as post_mock,
                        patch.object(worker, "save_state", wraps=worker.save_state) as save_mock,
                    ):
                        indexed = worker.index_issues_and_prs(
                            repo,
                            state,
                            {"content_limit": 100000, "issues_per_repo": 50},
                            "tok",
                        )

                    self.assertEqual(indexed, 0)
                    self.assertEqual(len(seen_headers), 1)
                    self.assertEqual(seen_headers[0].get("If-None-Match"), stored_etag)
                    post_mock.assert_not_called()
                    save_mock.assert_not_called()
                    self.assertEqual(state["repo_issues_since_101"], watermark)
                    self.assertEqual(
                        state["repo_issues_etag_101"],
                        {"url": expected_url, "etag": stored_etag},
                    )

    def test_zero_issue_repo_persists_etag_and_receives_304_on_next_cycle(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            state_path = Path(tmpdir) / "config" / "state.json"
            repo = self._sample_repo()
            state = {}
            url_50 = "https://api.github.com/repos/octo/demo/issues?state=all&sort=updated&direction=desc&per_page=50"
            url_25 = "https://api.github.com/repos/octo/demo/issues?state=all&sort=updated&direction=desc&per_page=25"
            calls = []

            class _NotModifiedResponse(_FakeResponse):
                def json(self):
                    raise AssertionError("response.json() must not be called on HTTP 304")

            def fake_github_get(url, headers=None, timeout=20):
                headers = dict(headers or {})
                calls.append((url, headers.get("If-None-Match")))
                if url == url_50:
                    if headers.get("If-None-Match") == 'W/"empty-50"':
                        return _NotModifiedResponse(304, payload=None, headers={"ETag": 'W/"empty-50"'})
                    return _FakeResponse(200, [], headers={"ETag": 'W/"empty-50"'})
                if url == url_25:
                    return _FakeResponse(200, [], headers={"ETag": 'W/"empty-25"'})
                raise AssertionError(f"Unexpected GitHub URL: {url}")

            with (
                patch.object(worker, "STATE_PATH", str(state_path)),
                patch.object(worker.github_session, "get", side_effect=fake_github_get),
                patch.object(worker.memory_session, "post") as post_mock,
            ):
                # Cycle 1: initial empty scan stores ETag.
                indexed_1 = worker.index_issues_and_prs(
                    repo, state, {"content_limit": 100000, "issues_per_repo": 50}, "tok"
                )
                persisted_1 = json.loads(state_path.read_text(encoding="utf-8"))
                self.assertEqual(indexed_1, 0)
                self.assertNotIn("repo_issues_since_101", persisted_1)
                self.assertEqual(
                    persisted_1["repo_issues_etag_101"],
                    {"url": url_50, "etag": 'W/"empty-50"'},
                )

                # Cycle 2: unchanged URL sends If-None-Match and receives 304.
                indexed_2 = worker.index_issues_and_prs(
                    repo, state, {"content_limit": 100000, "issues_per_repo": 50}, "tok"
                )
                self.assertEqual(indexed_2, 0)

                # Cycle 3: issues_per_repo change alters URL -> omits stale If-None-Match and stores new ETag.
                indexed_3 = worker.index_issues_and_prs(
                    repo, state, {"content_limit": 100000, "issues_per_repo": 25}, "tok"
                )
                persisted_3 = json.loads(state_path.read_text(encoding="utf-8"))
                self.assertEqual(indexed_3, 0)
                self.assertEqual(
                    persisted_3["repo_issues_etag_101"],
                    {"url": url_25, "etag": 'W/"empty-25"'},
                )

            post_mock.assert_not_called()
            self.assertEqual(
                calls,
                [
                    (url_50, None),
                    (url_50, 'W/"empty-50"'),
                    (url_25, None),
                ],
            )

    def test_watermark_advance_omits_stale_if_none_match_and_updates_etag(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            state_path = Path(tmpdir) / "config" / "state.json"
            repo = self._sample_repo()
            settings = {"content_limit": 100000, "issues_per_repo": 50}
            t1 = "2026-05-01T12:00:00Z"
            t2 = "2026-05-02T15:30:00Z"
            url_t1 = (
                "https://api.github.com/repos/octo/demo/issues"
                f"?state=all&sort=updated&direction=desc&per_page=100&since={t1}"
            )
            url_t2 = (
                "https://api.github.com/repos/octo/demo/issues"
                f"?state=all&sort=updated&direction=desc&per_page=100&since={t2}"
            )
            state = {
                "repo_issues_since_101": t1,
                "repo_issues_etag_101": {"url": url_t1, "etag": '"etag-t1"'},
                "issue_10": {"updated_at": t1, "memory_id": "mem-10"},
            }
            calls = []

            class _NotModifiedResponse(_FakeResponse):
                def json(self):
                    raise AssertionError("response.json() must not be called on HTTP 304")

            def fake_github_get(url, headers=None, timeout=20):
                inm = (headers or {}).get("If-None-Match")
                calls.append((url, inm))
                if url == url_t1:
                    return _FakeResponse(
                        200,
                        [
                            self._make_issue(11, 11, t2, title="New issue"),
                            self._make_issue(10, 10, t1, title="Boundary"),
                        ],
                        headers={"ETag": '"etag-t1-v2"'},
                    )
                if url == url_t2:
                    if inm == '"etag-t2"':
                        return _NotModifiedResponse(304, payload=None, headers={"ETag": '"etag-t2"'})
                    return _FakeResponse(
                        200,
                        [self._make_issue(11, 11, t2, title="New issue")],
                        headers={"ETag": '"etag-t2"'},
                    )
                raise AssertionError(f"Unexpected GitHub URL: {url}")

            post_calls = []

            def fake_memory_post(url, json=None, timeout=35):
                post_calls.append((url, dict(json)))
                return _FakeResponse(201, {"memory": {"id": "mem-11"}})

            with (
                patch.object(worker, "STATE_PATH", str(state_path)),
                patch.object(worker.github_session, "get", side_effect=fake_github_get),
                patch.object(worker.memory_session, "post", side_effect=fake_memory_post),
            ):
                # Cycle 1: activity occurs -> 200 OK, indexes issue 11, watermark advances to t2.
                indexed_1 = worker.index_issues_and_prs(repo, state, settings, "tok")
                self.assertEqual(indexed_1, 1)
                self.assertEqual(state["repo_issues_since_101"], t2)

                # Cycle 2: URL changed to since=t2 -> omits stale If-None-Match, skips boundary, stores etag-t2.
                indexed_2 = worker.index_issues_and_prs(repo, state, settings, "tok")
                self.assertEqual(indexed_2, 0)
                persisted_2 = json.loads(state_path.read_text(encoding="utf-8"))
                self.assertEqual(persisted_2["repo_issues_since_101"], t2)
                self.assertEqual(
                    persisted_2["repo_issues_etag_101"],
                    {"url": url_t2, "etag": '"etag-t2"'},
                )

                # Cycle 3: quiet cycle -> sends If-None-Match: "etag-t2", receives 304.
                indexed_3 = worker.index_issues_and_prs(repo, state, settings, "tok")
                self.assertEqual(indexed_3, 0)

            self.assertEqual(len(post_calls), 1)
            self.assertEqual(
                calls,
                [
                    (url_t1, '"etag-t1"'),
                    (url_t2, None),
                    (url_t2, '"etag-t2"'),
                ],
            )

    def test_multipage_issue_scan_sends_if_none_match_only_on_first_page_and_stores_first_page_etag(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            state_path = Path(tmpdir) / "config" / "state.json"
            repo = self._sample_repo()
            watermark = "2026-05-01T12:00:00Z"
            page_1_url = (
                "https://api.github.com/repos/octo/demo/issues"
                f"?state=all&sort=updated&direction=desc&per_page=100&since={watermark}"
            )
            page_2_url = f"{page_1_url}&page=2"
            state = {
                "repo_issues_since_101": watermark,
                "repo_issues_etag_101": {"url": page_1_url, "etag": '"old-page-1-etag"'},
            }
            calls = []

            def fake_github_get(url, headers=None, timeout=20):
                calls.append((url, (headers or {}).get("If-None-Match")))
                if url == page_1_url:
                    return _FakeResponse(
                        200,
                        [self._make_issue(201, 1, "2026-05-02T12:00:00Z")],
                        headers={
                            "Link": f'<{page_2_url}>; rel="next"',
                            "ETag": '"new-page-1-etag"',
                        },
                    )
                if url == page_2_url:
                    return _FakeResponse(
                        200,
                        [self._make_issue(202, 2, "2026-05-02T11:00:00Z")],
                        headers={"ETag": '"page-2-etag-must-not-be-saved"'},
                    )
                raise AssertionError(f"Unexpected GitHub URL: {url}")

            counter = {"n": 0}

            def fake_memory_post(url, json=None, timeout=35):
                counter["n"] += 1
                return _FakeResponse(201, {"memory": {"id": f"mem-{counter['n']}"}})

            with (
                patch.object(worker, "STATE_PATH", str(state_path)),
                patch.object(worker.github_session, "get", side_effect=fake_github_get),
                patch.object(worker.memory_session, "post", side_effect=fake_memory_post),
            ):
                indexed = worker.index_issues_and_prs(
                    repo, state, {"content_limit": 100000, "issues_per_repo": 50}, "tok"
                )

            self.assertEqual(indexed, 2)
            self.assertEqual(
                calls,
                [
                    (page_1_url, '"old-page-1-etag"'),
                    (page_2_url, None),
                ],
            )
            persisted = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(
                persisted["repo_issues_etag_101"],
                {"url": page_1_url, "etag": '"new-page-1-etag"'},
            )

    def test_incomplete_issue_scans_do_not_update_stored_etag(self):
        initial_watermark = "2026-05-01T00:00:00Z"
        first_url = (
            "https://api.github.com/repos/octo/demo/issues"
            f"?state=all&sort=updated&direction=desc&per_page=100&since={initial_watermark}"
        )
        page_2_url = f"{first_url}&page=2"
        original_etag_entry = {"url": first_url, "etag": '"original-etag"'}

        with self.subTest(reason="permanent_422"):
            with tempfile.TemporaryDirectory() as tmpdir:
                state_path = Path(tmpdir) / "config" / "state.json"
                repo = self._sample_repo()
                state = {
                    "repo_issues_since_101": initial_watermark,
                    "repo_issues_etag_101": dict(original_etag_entry),
                }
                issues_payload = [self._make_issue(701, 1, "2026-05-03T00:00:00Z")]

                with (
                    patch.object(worker, "STATE_PATH", str(state_path)),
                    patch.object(
                        worker.github_session,
                        "get",
                        return_value=_FakeResponse(200, issues_payload, headers={"ETag": '"should-not-save"'}),
                    ),
                    patch.object(
                        worker.memory_session,
                        "post",
                        return_value=_FakeResponse(422, {"detail": "invalid"}),
                    ),
                ):
                    worker.index_issues_and_prs(
                        repo, state, {"content_limit": 100000, "issues_per_repo": 50}, "tok", failed_items=[]
                    )

                self.assertEqual(state["repo_issues_since_101"], initial_watermark)
                self.assertEqual(state["repo_issues_etag_101"], original_etag_entry)

        with self.subTest(reason="shutdown_mid_pagination"):
            with tempfile.TemporaryDirectory() as tmpdir:
                state_path = Path(tmpdir) / "config" / "state.json"
                repo = self._sample_repo()
                state = {
                    "repo_issues_since_101": initial_watermark,
                    "repo_issues_etag_101": dict(original_etag_entry),
                }

                def fake_memory_post(url, json=None, timeout=35):
                    worker._shutdown_requested = True
                    return _FakeResponse(201, {"memory": {"id": "mem-801"}})

                try:
                    with (
                        patch.object(worker, "STATE_PATH", str(state_path)),
                        patch.object(
                            worker.github_session,
                            "get",
                            return_value=_FakeResponse(
                                200,
                                [self._make_issue(801, 1, "2026-05-04T00:00:00Z")],
                                headers={"Link": f'<{page_2_url}>; rel="next"', "ETag": '"should-not-save"'},
                            ),
                        ),
                        patch.object(worker.memory_session, "post", side_effect=fake_memory_post),
                    ):
                        worker.index_issues_and_prs(
                            repo, state, {"content_limit": 100000, "issues_per_repo": 50}, "tok"
                        )
                finally:
                    worker._shutdown_requested = False

                self.assertEqual(state["repo_issues_since_101"], initial_watermark)
                self.assertEqual(state["repo_issues_etag_101"], original_etag_entry)

        with self.subTest(reason="transient_error_on_page_2"):
            with tempfile.TemporaryDirectory() as tmpdir:
                state_path = Path(tmpdir) / "config" / "state.json"
                repo = self._sample_repo()
                state = {
                    "repo_issues_since_101": initial_watermark,
                    "repo_issues_etag_101": dict(original_etag_entry),
                }

                def fake_github_get(url, headers=None, timeout=20):
                    if url == page_2_url:
                        return _FakeResponse(503, {"message": "Service Unavailable"}, text="Service Unavailable")
                    return _FakeResponse(
                        200,
                        [self._make_issue(802, 2, "2026-05-04T00:00:00Z")],
                        headers={"Link": f'<{page_2_url}>; rel="next"', "ETag": '"should-not-save"'},
                    )

                with (
                    patch.object(worker, "STATE_PATH", str(state_path)),
                    patch.object(worker.github_session, "get", side_effect=fake_github_get),
                    patch.object(
                        worker.memory_session,
                        "post",
                        return_value=_FakeResponse(201, {"memory": {"id": "mem-802"}}),
                    ),
                ):
                    with self.assertRaises(worker.TransientWorkerError):
                        worker.index_issues_and_prs(
                            repo, state, {"content_limit": 100000, "issues_per_repo": 50}, "tok"
                        )

                self.assertEqual(state["repo_issues_since_101"], initial_watermark)
                self.assertEqual(state["repo_issues_etag_101"], original_etag_entry)

        with self.subTest(reason="invalid_link_header"):
            with tempfile.TemporaryDirectory() as tmpdir:
                state_path = Path(tmpdir) / "config" / "state.json"
                repo = self._sample_repo()
                state = {
                    "repo_issues_since_101": initial_watermark,
                    "repo_issues_etag_101": dict(original_etag_entry),
                }

                with (
                    patch.object(worker, "STATE_PATH", str(state_path)),
                    patch.object(
                        worker.github_session,
                        "get",
                        return_value=_FakeResponse(
                            200,
                            [self._make_issue(803, 3, "2026-05-04T00:00:00Z")],
                            headers={
                                "Link": '<https://evil.example.com/repos/octo/demo/issues?page=2>; rel="next"',
                                "ETag": '"should-not-save"',
                            },
                        ),
                    ),
                    patch.object(
                        worker.memory_session,
                        "post",
                        return_value=_FakeResponse(201, {"memory": {"id": "mem-803"}}),
                    ),
                ):
                    worker.index_issues_and_prs(
                        repo, state, {"content_limit": 100000, "issues_per_repo": 50}, "tok"
                    )

                self.assertEqual(state["repo_issues_since_101"], initial_watermark)
                self.assertEqual(state["repo_issues_etag_101"], original_etag_entry)

    def test_missing_or_rebuilt_etag_falls_back_to_200_and_repopulates_validator(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            state_path = Path(tmpdir) / "config" / "state.json"
            repo = self._sample_repo()
            expected_url = (
                "https://api.github.com/repos/octo/demo/issues"
                "?state=all&sort=updated&direction=desc&per_page=50"
            )

            # Verify reconcile_pending_entries ignores repo_issues_etag entries and preserves them.
            reconcile_state = {
                "repo_issues_etag_101": {"url": expected_url, "etag": '"existing-etag"'},
                "issue_501": {"updated_at": None, "memory_id": None, "pending": True},
            }
            with (
                patch.object(worker, "STATE_PATH", str(state_path)),
                patch.object(
                    worker,
                    "fetch_memories_from_api",
                    return_value={"issue_501": {"updated_at": "2026-05-01T12:00:00Z", "memory_id": "mem-501"}},
                ),
            ):
                reconciled = worker.reconcile_pending_entries(reconcile_state)
            self.assertEqual(
                reconciled["repo_issues_etag_101"],
                {"url": expected_url, "etag": '"existing-etag"'},
            )
            self.assertEqual(
                reconciled["issue_501"],
                {"updated_at": "2026-05-01T12:00:00Z", "memory_id": "mem-501"},
            )

            # Rebuilt state missing repo_issues_etag_101 (or malformed) falls back to HTTP 200 and repopulates ETag.
            for case_name, initial_etag in [("absent", None), ("malformed", "not-a-dict")]:
                with self.subTest(case=case_name):
                    state = {
                        "issue_501": {"updated_at": "2026-05-01T12:00:00Z", "memory_id": "mem-501"},
                    }
                    if initial_etag is not None:
                        state["repo_issues_etag_101"] = initial_etag
                    seen_headers = []

                    def fake_github_get(url, headers=None, timeout=20):
                        seen_headers.append(dict(headers or {}))
                        return _FakeResponse(
                            200,
                            [self._make_issue(501, 1, "2026-05-01T12:00:00Z")],
                            headers={"ETag": '"repopulated-etag"'},
                        )

                    with (
                        patch.object(worker, "STATE_PATH", str(state_path)),
                        patch.object(worker.github_session, "get", side_effect=fake_github_get),
                        patch.object(worker.memory_session, "post") as post_mock,
                    ):
                        indexed = worker.index_issues_and_prs(
                            repo, state, {"content_limit": 100000, "issues_per_repo": 50}, "tok"
                        )

                    self.assertEqual(indexed, 0)
                    post_mock.assert_not_called()
                    self.assertNotIn("If-None-Match", seen_headers[0])
                    persisted = json.loads(state_path.read_text(encoding="utf-8"))
                    self.assertEqual(
                        persisted["repo_issues_etag_101"],
                        {"url": expected_url, "etag": '"repopulated-etag"'},
                    )

    def test_concurrent_issue_indexing_overlaps_pushes_respects_cap_and_matches_sequential_output(self):
        repo = self._sample_repo()
        settings = {"content_limit": 80, "issues_per_repo": 50}
        initial_watermark = "2026-05-01T00:00:00Z"
        page_1_url = (
            "https://api.github.com/repos/octo/demo/issues"
            f"?state=all&sort=updated&direction=desc&per_page=100&since={initial_watermark}"
        )
        page_2_url = f"{page_1_url}&page=2"

        page_1_issues = []
        for idx in range(14):
            issue = self._make_issue(
                1000 + idx,
                idx + 1,
                f"2026-05-03T12:{59 - idx:02d}:00Z",
                title=f"Item {idx}",
            )
            if idx % 3 == 0:
                issue["pull_request"] = {"url": f"https://api.github.com/repos/octo/demo/pulls/{idx + 1}"}
            page_1_issues.append(issue)
        # Include an unchanged issue and a duplicate id on page 1 to verify skip + dedup.
        page_1_issues.append(self._make_issue(999, 999, "2026-05-01T00:00:00Z", title="Unchanged"))
        page_1_issues.append(dict(page_1_issues[0]))

        page_2_issues = [
            self._make_issue(
                2000 + idx,
                100 + idx,
                f"2026-05-02T12:{59 - idx:02d}:00Z",
                title=f"Page 2 Item {idx}",
            )
            for idx in range(10)
        ]

        def run_with_concurrency(index_cap, push_cap, delay_s):
            with tempfile.TemporaryDirectory() as tmpdir:
                state_path = Path(tmpdir) / "config" / "state.json"
                state = {
                    "repo_issues_since_101": initial_watermark,
                    "issue_999": {"updated_at": "2026-05-01T00:00:00Z", "memory_id": "mem-unchanged"},
                    "issue_1000": {"updated_at": "2026-04-01T00:00:00Z", "memory_id": "mem-existing-1000"},
                    "issue_2002": {"updated_at": "2026-04-01T00:00:00Z", "memory_id": "mem-existing-2002"},
                }
                progress = {"files_indexed": 0, "discussions_indexed": 0}
                metrics_lock = threading.Lock()
                metrics = {"in_flight_pushes": 0, "max_in_flight_pushes": 0}
                payloads_by_uid = {}

                def fake_github_get(url, headers=None, timeout=20):
                    if url == page_1_url:
                        return _FakeResponse(
                            200,
                            page_1_issues,
                            headers={
                                "Link": f'<{page_2_url}>; rel="next"',
                                "ETag": '"concurrent-issues-etag"',
                            },
                        )
                    if url == page_2_url:
                        return _FakeResponse(200, page_2_issues)
                    raise AssertionError(f"Unexpected GitHub URL: {url}")

                def fake_memory_post(url, json=None, timeout=35):
                    body = dict(json or {})
                    uid = body["metadata"]["uid"]
                    with metrics_lock:
                        metrics["in_flight_pushes"] += 1
                        metrics["max_in_flight_pushes"] = max(
                            metrics["max_in_flight_pushes"], metrics["in_flight_pushes"]
                        )
                    try:
                        if delay_s > 0:
                            time.sleep(delay_s)
                        with metrics_lock:
                            payloads_by_uid[uid] = (url.rsplit("/", 1)[-1], body)
                        if url.endswith("/update"):
                            return _FakeResponse(200, {"success": True})
                        return _FakeResponse(201, {"memory": {"id": f"mem-{uid}"}})
                    finally:
                        with metrics_lock:
                            metrics["in_flight_pushes"] -= 1

                with (
                    patch.object(worker, "STATE_PATH", str(state_path)),
                    patch.object(worker, "GITHUB_INDEX_CONCURRENCY", index_cap),
                    patch.object(worker, "GITHUB_MEMORY_PUSH_CONCURRENCY", push_cap),
                    patch.object(worker.github_session, "get", side_effect=fake_github_get),
                    patch.object(worker.memory_session, "post", side_effect=fake_memory_post),
                ):
                    indexed = worker.index_issues_and_prs(repo, state, settings, "tok", progress=progress)

                persisted = json.loads(state_path.read_text(encoding="utf-8"))
                return indexed, progress, persisted, payloads_by_uid, metrics

        seq_indexed, seq_progress, seq_state, seq_payloads, seq_metrics = run_with_concurrency(1, None, 0.0)
        conc_indexed, conc_progress, conc_state, conc_payloads, conc_metrics = run_with_concurrency(4, 3, 0.006)
        fallback_indexed, fallback_progress, fallback_state, fallback_payloads, fallback_metrics = (
            run_with_concurrency(4, None, 0.006)
        )

        self.assertEqual(seq_indexed, 24)
        self.assertEqual(conc_indexed, seq_indexed)
        self.assertEqual(conc_progress, seq_progress)
        self.assertEqual(conc_state, seq_state)
        self.assertEqual(conc_payloads, seq_payloads)

        self.assertEqual(fallback_indexed, seq_indexed)
        self.assertEqual(fallback_progress, seq_progress)
        self.assertEqual(fallback_state, seq_state)
        self.assertEqual(fallback_payloads, seq_payloads)

        self.assertEqual(seq_metrics["max_in_flight_pushes"], 1)
        self.assertGreater(conc_metrics["max_in_flight_pushes"], 1)
        self.assertLessEqual(conc_metrics["max_in_flight_pushes"], 3)
        self.assertGreater(fallback_metrics["max_in_flight_pushes"], 1)
        self.assertLessEqual(fallback_metrics["max_in_flight_pushes"], 4)

    def test_concurrent_issue_transient_error_aborts_early_drains_inflight_and_preserves_watermark(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            state_path = Path(tmpdir) / "config" / "state.json"
            status_path = Path(tmpdir) / "status" / "github-worker.json"
            state_path.parent.mkdir(parents=True, exist_ok=True)
            repo = self._sample_repo()
            initial_watermark = "2026-05-01T00:00:00Z"
            first_url = (
                "https://api.github.com/repos/octo/demo/issues"
                f"?state=all&sort=updated&direction=desc&per_page=100&since={initial_watermark}"
            )
            page_2_url = f"{first_url}&page=2"
            original_etag_entry = {"url": first_url, "etag": '"original-etag"'}
            state_path.write_text(
                json.dumps(
                    {
                        "repo_meta_101": repo["pushed_at"],
                        "repo_issues_since_101": initial_watermark,
                        "repo_issues_etag_101": original_etag_entry,
                    }
                ),
                encoding="utf-8",
            )
            issues = [
                self._make_issue(3000 + idx, idx + 1, f"2026-05-03T12:{59 - idx:02d}:00Z")
                for idx in range(24)
            ]
            lock = threading.Lock()
            push_calls = []
            ok_pushed = threading.Event()
            real_sleep = time.sleep

            def fake_github_get(url, headers=None, timeout=20):
                if "/user/repos" in url:
                    return _FakeResponse(200, [repo])
                if url == page_2_url:
                    raise AssertionError("Should not fetch page 2 after transient push error on page 1")
                if "/issues?" in url:
                    return _FakeResponse(
                        200,
                        issues,
                        headers={"Link": f'<{page_2_url}>; rel="next"', "ETag": '"should-not-save"'},
                    )
                raise AssertionError(f"Unexpected GitHub URL: {url}")

            def fake_memory_post(url, json=None, timeout=35):
                uid = (json or {})["metadata"]["uid"]
                with lock:
                    push_calls.append(uid)
                if uid == "issue_3000":
                    ok_pushed.set()
                    return _FakeResponse(201, {"memory": {"id": "mem-3000"}})
                if uid == "issue_3001":
                    ok_pushed.wait(timeout=1.0)
                    return _FakeResponse(503, {"detail": "AgentMemory unavailable"}, text="Service Unavailable")
                real_sleep(0.01)
                return _FakeResponse(201, {"memory": {"id": f"mem-{uid}"}})

            with (
                patch.object(worker, "STATE_PATH", str(state_path)),
                patch.object(worker, "STATUS_PATH", str(status_path)),
                patch.object(worker, "GITHUB_INDEX_CONCURRENCY", 4),
                patch.object(worker, "GITHUB_MEMORY_PUSH_CONCURRENCY", 4),
                patch.object(worker.github_session, "get", side_effect=fake_github_get),
                patch.object(worker.memory_session, "post", side_effect=fake_memory_post),
                patch.object(worker.time, "sleep") as sleep_mock,
            ):
                outcome = worker.run_cycle(
                    settings={"content_limit": 100000, "issues_per_repo": 50},
                    token="tok",
                )

            self.assertEqual(outcome, "deferred")
            sleep_mock.assert_not_called()
            self.assertLess(len(push_calls), len(issues))

            saved = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(
                saved["issue_3000"],
                {"updated_at": issues[0]["updated_at"], "memory_id": "mem-3000"},
            )
            self.assertEqual(saved["repo_issues_since_101"], initial_watermark)
            self.assertEqual(saved["repo_issues_etag_101"], original_etag_entry)

            status = json.loads(status_path.read_text(encoding="utf-8"))
            self.assertEqual(status["status"], "deferred")
            self.assertGreaterEqual(status["items_processed"], 1)
            self.assertNotIn("last_success_at", status)

    def test_concurrent_issue_permanent_errors_isolate_failing_items_without_advancing_watermark(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            state_path = Path(tmpdir) / "config" / "state.json"
            status_path = Path(tmpdir) / "status" / "github-worker.json"
            state_path.parent.mkdir(parents=True, exist_ok=True)
            repo = self._sample_repo()
            initial_watermark = "2026-05-01T00:00:00Z"
            state_path.write_text(
                json.dumps(
                    {
                        "repo_meta_101": repo["pushed_at"],
                        "repo_issues_since_101": initial_watermark,
                    }
                ),
                encoding="utf-8",
            )
            permanent_codes = {1: 400, 2: 413, 3: 422}
            issues = [
                self._make_issue(4000 + num, num, f"2026-05-03T12:{59 - num:02d}:00Z")
                for num in range(1, 13)
            ]

            def fake_github_get(url, headers=None, timeout=20):
                if "/user/repos" in url:
                    return _FakeResponse(200, [repo])
                if "/issues?" in url:
                    return _FakeResponse(200, issues, headers={"ETag": '"should-not-save"'})
                raise AssertionError(f"Unexpected GitHub URL: {url}")

            def fake_memory_post(url, json=None, timeout=35):
                number = (json or {})["metadata"]["number"]
                if number in permanent_codes:
                    code = permanent_codes[number]
                    return _FakeResponse(code, {"detail": f"permanent {code}"})
                return _FakeResponse(201, {"memory": {"id": f"mem-{number}"}})

            with (
                patch.object(worker, "STATE_PATH", str(state_path)),
                patch.object(worker, "STATUS_PATH", str(status_path)),
                patch.object(worker, "GITHUB_INDEX_CONCURRENCY", 4),
                patch.object(worker, "GITHUB_MEMORY_PUSH_CONCURRENCY", 4),
                patch.object(worker.github_session, "get", side_effect=fake_github_get),
                patch.object(worker.memory_session, "post", side_effect=fake_memory_post),
            ):
                outcome = worker.run_cycle(
                    settings={"content_limit": 100000, "issues_per_repo": 50},
                    token="tok",
                )

            self.assertEqual(outcome, "idle")
            saved = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(saved["repo_issues_since_101"], initial_watermark)
            self.assertNotIn("repo_issues_etag_101", saved)
            for bad_num in permanent_codes:
                self.assertNotIn(f"issue_{4000 + bad_num}", saved)
            for good_num in range(4, 13):
                self.assertIn(f"issue_{4000 + good_num}", saved)

            status = json.loads(status_path.read_text(encoding="utf-8"))
            self.assertEqual(status["items_processed"], 9)
            failed_numbers = {item["number"] for item in status["details"]["failed_items"]}
            self.assertEqual(failed_numbers, set(permanent_codes.keys()))

    def test_concurrent_issue_checkpointing_and_shutdown_signal_are_thread_safe(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            state_path = Path(tmpdir) / "config" / "state.json"
            initial_watermark = "2026-05-01T00:00:00Z"
            page_1_url = (
                "https://api.github.com/repos/octo/demo/issues"
                f"?state=all&sort=updated&direction=desc&per_page=100&since={initial_watermark}"
            )
            page_2_url = f"{page_1_url}&page=2"
            state = {"repo_issues_since_101": initial_watermark}
            repo = self._sample_repo()
            settings = {"content_limit": 100000, "issues_per_repo": 50}
            issues = [
                self._make_issue(5000 + idx, idx + 1, f"2026-05-03T12:{59 - idx:02d}:00Z")
                for idx in range(40)
            ]
            lock = threading.Lock()
            pushed_count = {"n": 0}
            push_calls = []

            def fake_github_get(url, headers=None, timeout=20):
                if url == page_2_url:
                    raise AssertionError("Should not fetch page 2 after shutdown requested")
                return _FakeResponse(
                    200,
                    issues,
                    headers={"Link": f'<{page_2_url}>; rel="next"', "ETag": '"should-not-save"'},
                )

            def fake_memory_post(url, json=None, timeout=35):
                uid = (json or {})["metadata"]["uid"]
                time.sleep(0.003)
                with lock:
                    push_calls.append(uid)
                    pushed_count["n"] += 1
                    if pushed_count["n"] == 8:
                        worker._shutdown_requested = True
                return _FakeResponse(201, {"memory": {"id": f"mem-{uid}"}})

            try:
                with (
                    patch.object(worker, "STATE_PATH", str(state_path)),
                    patch.object(worker, "STATE_FLUSH_INTERVAL", 5),
                    patch.object(worker, "GITHUB_INDEX_CONCURRENCY", 4),
                    patch.object(worker, "GITHUB_MEMORY_PUSH_CONCURRENCY", 4),
                    patch.object(worker.github_session, "get", side_effect=fake_github_get),
                    patch.object(worker.memory_session, "post", side_effect=fake_memory_post),
                ):
                    indexed = worker.index_issues_and_prs(repo, state, settings, "tok")
            finally:
                worker._shutdown_requested = False

            self.assertGreaterEqual(indexed, 8)
            self.assertLess(len(push_calls), len(issues))
            persisted = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(persisted["repo_issues_since_101"], initial_watermark)
            self.assertNotIn("repo_issues_etag_101", persisted)
            # Only repo_issues_since_101 + indexed issues should be persisted.
            self.assertEqual(len(persisted), indexed + 1)
            self.assertFalse((state_path.parent / "state.pending").exists())
    def test_update_of_superseded_memory_is_not_a_failure(self):
        response = _FakeResponse(409, {"detail": "already been superseded"})
        with patch.object(worker.memory_session, "post", return_value=response) as post:
            result = worker.push_to_memory("u1", "t", "hello", "code", {}, 1000, "42")
        self.assertEqual((result.status, result.memory_id), (worker.PUSH_OK, "42"))
        post.assert_called_once()

    def test_concurrent_repo_idle_304_polling_overlaps_and_respects_worker_cap(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            state_path = Path(tmpdir) / "config" / "state.json"
            status_path = Path(tmpdir) / "status" / "github-worker.json"
            state_path.parent.mkdir(parents=True, exist_ok=True)

            repos = [
                {
                    "id": 2000 + idx,
                    "full_name": f"octo/idle-{idx:02d}",
                    "pushed_at": "2026-05-01T12:00:00Z",
                    "default_branch": "main",
                    "language": "Python",
                }
                for idx in range(12)
            ]
            initial_state = {}
            for repo in repos:
                repo_id = repo["id"]
                repo_name = repo["full_name"]
                watermark = "2026-05-01T12:00:00Z"
                issues_url = (
                    f"https://api.github.com/repos/{repo_name}/issues"
                    f"?state=all&sort=updated&direction=desc&per_page=100&since={watermark}"
                )
                initial_state[f"repo_meta_{repo_id}"] = repo["pushed_at"]
                initial_state[f"repo_issues_since_{repo_id}"] = watermark
                initial_state[f"repo_issues_etag_{repo_id}"] = {
                    "url": issues_url,
                    "etag": f'"etag-{repo_id}"',
                }
            state_path.write_text(json.dumps(initial_state), encoding="utf-8")

            lock = threading.Lock()
            active = {"n": 0, "max": 0}
            etags_seen = {}

            def fake_github_get(url, headers=None, timeout=20):
                if "/user/repos" in url:
                    return _FakeResponse(200, repos)
                if "/issues?" in url:
                    with lock:
                        active["n"] += 1
                        active["max"] = max(active["max"], active["n"])
                    try:
                        time.sleep(0.02)
                        etag = (headers or {}).get("If-None-Match")
                        with lock:
                            etags_seen[url] = etag
                        return _FakeResponse(304, None, headers={"ETag": etag or ""})
                    finally:
                        with lock:
                            active["n"] -= 1
                raise AssertionError(f"Unexpected GitHub URL: {url}")

            replace_calls = []
            real_replace = os.replace

            def counting_replace(src, dst):
                replace_calls.append((src, dst))
                return real_replace(src, dst)

            with (
                patch.object(worker, "STATE_PATH", str(state_path)),
                patch.object(worker, "STATUS_PATH", str(status_path)),
                patch.object(worker, "GITHUB_REPO_CONCURRENCY", 4),
                patch.object(worker.github_session, "get", side_effect=fake_github_get),
                patch.object(worker.os, "replace", side_effect=counting_replace),
            ):
                outcome = worker.run_cycle(
                    settings={"content_limit": 100000, "issues_per_repo": 50},
                    token="tok",
                )

            self.assertEqual(outcome, "idle")
            self.assertGreater(active["max"], 1)
            self.assertLessEqual(active["max"], 4)
            self.assertEqual(len(etags_seen), len(repos))
            for repo in repos:
                expected_etag = f'"etag-{repo["id"]}"'
                self.assertIn(expected_etag, etags_seen.values())
            state_replaces = [dst for _, dst in replace_calls if dst == str(state_path)]
            self.assertEqual(state_replaces, [])

            status = json.loads(status_path.read_text(encoding="utf-8"))
            self.assertEqual(status["status"], "idle")
            self.assertEqual(status["details"]["repos_scanned"], len(repos))

    def test_concurrent_repo_state_checkpoint_safety(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            state_path = Path(tmpdir) / "config" / "state.json"
            status_path = Path(tmpdir) / "status" / "github-worker.json"
            repos = [
                {
                    "id": 3000 + idx,
                    "full_name": f"octo/work-{idx:02d}",
                    "pushed_at": f"2026-05-01T12:{idx:02d}:00Z",
                    "default_branch": "main",
                    "language": "Python",
                }
                for idx in range(10)
            ]
            encoded = base64.b64encode(b"print('hello')").decode("ascii")

            def fake_github_get(url, headers=None, timeout=20):
                if "/user/repos" in url:
                    return _FakeResponse(200, repos)
                for repo in repos:
                    repo_name = repo["full_name"]
                    repo_id = repo["id"]
                    if f"/repos/{repo_name}/git/trees/" in url:
                        return _FakeResponse(
                            200,
                            {
                                "tree": [
                                    {"type": "blob", "path": "src/a.py", "sha": f"sha-{repo_id}-a"},
                                    {"type": "blob", "path": "src/b.py", "sha": f"sha-{repo_id}-b"},
                                ]
                            },
                        )
                    if f"/repos/{repo_name}/git/blobs/" in url:
                        time.sleep(0.002)
                        return _FakeResponse(200, {"content": encoded})
                    if f"/repos/{repo_name}/issues?" in url:
                        return _FakeResponse(
                            200,
                            [
                                self._make_issue(repo_id * 10 + 1, 1, "2026-05-02T12:00:00Z"),
                                self._make_issue(repo_id * 10 + 2, 2, "2026-05-02T11:00:00Z"),
                            ],
                            headers={"ETag": f'"etag-{repo_id}"'},
                        )
                raise AssertionError(f"Unexpected GitHub URL: {url}")

            def fake_memory_post(url, json=None, timeout=35):
                time.sleep(0.002)
                meta = (json or {}).get("metadata") or {}
                uid = meta.get("uid", "unknown")
                if meta.get("repo") == "octo/work-00" and meta.get("path") == "src/b.py":
                    return _FakeResponse(422, {"detail": "invalid file"})
                return _FakeResponse(201, {"memory": {"id": f"mem-{uid}"}})

            with (
                patch.object(worker, "STATE_PATH", str(state_path)),
                patch.object(worker, "STATUS_PATH", str(status_path)),
                patch.object(worker, "STATE_FLUSH_INTERVAL", 3),
                patch.object(worker, "GITHUB_REPO_CONCURRENCY", 4),
                patch.object(worker, "GITHUB_INDEX_CONCURRENCY", 2),
                patch.object(worker, "GITHUB_MEMORY_PUSH_CONCURRENCY", 2),
                patch.object(worker, "GITHUB_GRAPHQL_BATCH_SIZE", 0),
                patch.object(worker.github_session, "get", side_effect=fake_github_get),
                patch.object(worker.memory_session, "post", side_effect=fake_memory_post),
            ):
                outcome = worker.run_cycle(
                    settings={"content_limit": 100000, "issues_per_repo": 50},
                    token="tok",
                )

            self.assertEqual(outcome, "idle")
            persisted = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertFalse((state_path.parent / "state.pending").exists())

            # 10 repos * 2 files - 1 permanent 422 failure = 19 files; 10 repos * 2 issues = 20 discussions.
            status = json.loads(status_path.read_text(encoding="utf-8"))
            self.assertEqual(status["status"], "idle")
            self.assertEqual(status["details"]["repos_scanned"], 10)
            self.assertEqual(status["details"]["files_indexed"], 19)
            self.assertEqual(status["details"]["discussions_indexed"], 20)
            self.assertEqual(status["items_processed"], 39)
            self.assertEqual(len(status["details"]["failed_items"]), 1)

            for repo in repos:
                repo_id = repo["id"]
                self.assertIn(f"file_{repo_id}_src/a.py", persisted)
                if repo_id == 3000:
                    self.assertNotIn(f"file_{repo_id}_src/b.py", persisted)
                    self.assertNotIn(f"repo_meta_{repo_id}", persisted)
                else:
                    self.assertIn(f"file_{repo_id}_src/b.py", persisted)
                    self.assertEqual(persisted[f"repo_meta_{repo_id}"], repo["pushed_at"])
                self.assertIn(f"issue_{repo_id * 10 + 1}", persisted)
                self.assertIn(f"issue_{repo_id * 10 + 2}", persisted)
                self.assertEqual(persisted[f"repo_issues_since_{repo_id}"], "2026-05-02T12:00:00Z")

    def test_concurrent_repo_rate_limit_cancels_sibling_workers_and_defers(self):
        error_cases = [
            ("http_429", _FakeResponse(429, {"message": "Too Many Requests"}, text="Too Many Requests", headers={"Retry-After": "60"})),
            ("http_403_rate_limit", _FakeResponse(403, {"message": "API rate limit exceeded"}, text="API rate limit exceeded")),
        ]
        for case_name, error_response in error_cases:
            with self.subTest(case=case_name):
                with tempfile.TemporaryDirectory() as tmpdir:
                    state_path = Path(tmpdir) / "config" / "state.json"
                    status_path = Path(tmpdir) / "status" / "github-worker.json"
                    repos = [
                        {
                            "id": 4000 + idx,
                            "full_name": f"octo/rl-{idx:02d}",
                            "pushed_at": "2026-05-01T12:00:00Z",
                            "default_branch": "main",
                            "language": "Python",
                        }
                        for idx in range(16)
                    ]
                    lock = threading.Lock()
                    repos_requested = set()
                    repo_0_done = threading.Event()
                    real_sleep = time.sleep

                    def fake_github_get(url, headers=None, timeout=20):
                        if "/user/repos" in url:
                            return _FakeResponse(200, repos)
                        if "/repos/octo/rl-" in url:
                            repo_slug = url.split("/repos/octo/", 1)[1].split("/", 1)[0]
                            with lock:
                                repos_requested.add(repo_slug)
                            if repo_slug == "rl-00":
                                if "/git/trees/" in url:
                                    return _FakeResponse(200, {"tree": []})
                                if "/issues?" in url:
                                    return _FakeResponse(
                                        200,
                                        [self._make_issue(40001, 1, "2026-05-02T12:00:00Z")],
                                    )
                            if repo_slug == "rl-01":
                                repo_0_done.wait(timeout=1.0)
                                return error_response
                            real_sleep(0.02)
                            if "/git/trees/" in url:
                                return _FakeResponse(200, {"tree": []})
                            if "/issues?" in url:
                                return _FakeResponse(200, [])
                        raise AssertionError(f"Unexpected GitHub URL: {url}")

                    def fake_memory_post(url, json=None, timeout=35):
                        repo_0_done.set()
                        return _FakeResponse(201, {"memory": {"id": "mem-40001"}})

                    with (
                        patch.object(worker, "STATE_PATH", str(state_path)),
                        patch.object(worker, "STATUS_PATH", str(status_path)),
                        patch.object(worker, "GITHUB_REPO_CONCURRENCY", 4),
                        patch.object(worker.github_session, "get", side_effect=fake_github_get),
                        patch.object(worker.memory_session, "post", side_effect=fake_memory_post),
                        patch.object(worker.time, "sleep") as sleep_mock,
                    ):
                        outcome = worker.run_cycle(
                            settings={"content_limit": 100000, "issues_per_repo": 50},
                            token="tok",
                        )

                    self.assertEqual(outcome, "deferred")
                    sleep_mock.assert_not_called()
                    # Remaining queued repos must not be started after rate limit.
                    self.assertLess(len(repos_requested), len(repos))

                    saved = json.loads(state_path.read_text(encoding="utf-8"))
                    self.assertEqual(
                        saved["issue_40001"],
                        {"updated_at": "2026-05-02T12:00:00Z", "memory_id": "mem-40001"},
                    )
                    status = json.loads(status_path.read_text(encoding="utf-8"))
                    self.assertEqual(status["status"], "deferred")
                    self.assertTrue(status.get("last_error"))
                    self.assertNotIn("last_success_at", status)

    def test_concurrent_repo_exception_isolation_and_serial_order_at_concurrency_1(self):
        with self.subTest(mode="exception_isolation"):
            with tempfile.TemporaryDirectory() as tmpdir:
                state_path = Path(tmpdir) / "config" / "state.json"
                status_path = Path(tmpdir) / "status" / "github-worker.json"
                repos = [
                    {
                        "id": 5000 + idx,
                        "full_name": f"octo/iso-{idx:02d}",
                        "pushed_at": "2026-05-01T12:00:00Z",
                        "default_branch": "main",
                        "language": "Python",
                    }
                    for idx in range(6)
                ]
                real_index_content = worker.index_repo_content

                def flaky_index_content(repo, *args, **kwargs):
                    if repo["full_name"] == "octo/iso-02":
                        raise ValueError("unexpected parse bug")
                    return real_index_content(repo, *args, **kwargs)

                def fake_github_get(url, headers=None, timeout=20):
                    if "/user/repos" in url:
                        return _FakeResponse(200, repos)
                    if "/git/trees/" in url:
                        return _FakeResponse(200, {"tree": []})
                    if "/issues?" in url:
                        return _FakeResponse(200, [])
                    raise AssertionError(f"Unexpected GitHub URL: {url}")

                with (
                    patch.object(worker, "STATE_PATH", str(state_path)),
                    patch.object(worker, "STATUS_PATH", str(status_path)),
                    patch.object(worker, "GITHUB_REPO_CONCURRENCY", 4),
                    patch.object(worker, "index_repo_content", side_effect=flaky_index_content),
                    patch.object(worker.github_session, "get", side_effect=fake_github_get),
                ):
                    outcome = worker.run_cycle(
                        settings={"content_limit": 100000, "issues_per_repo": 50},
                        token="tok",
                    )

                self.assertEqual(outcome, "idle")
                persisted = json.loads(state_path.read_text(encoding="utf-8"))
                self.assertNotIn("repo_meta_5002", persisted)
                for idx in range(6):
                    if idx != 2:
                        self.assertEqual(persisted[f"repo_meta_{5000 + idx}"], "2026-05-01T12:00:00Z")

        with self.subTest(mode="serial_order_at_concurrency_1"):
            with tempfile.TemporaryDirectory() as tmpdir:
                state_path = Path(tmpdir) / "config" / "state.json"
                status_path = Path(tmpdir) / "status" / "github-worker.json"
                repos = [
                    {
                        "id": 5100 + idx,
                        "full_name": f"octo/seq-{idx:02d}",
                        "pushed_at": "2026-05-01T12:00:00Z",
                        "default_branch": "main",
                        "language": "Python",
                    }
                    for idx in range(6)
                ]
                order_seen = []

                def fake_github_get(url, headers=None, timeout=20):
                    if "/user/repos" in url:
                        return _FakeResponse(200, repos)
                    if "/git/trees/" in url:
                        repo_name = url.split("/repos/", 1)[1].split("/git/", 1)[0]
                        order_seen.append(repo_name)
                        return _FakeResponse(200, {"tree": []})
                    if "/issues?" in url:
                        return _FakeResponse(200, [])
                    raise AssertionError(f"Unexpected GitHub URL: {url}")

                with (
                    patch.object(worker, "STATE_PATH", str(state_path)),
                    patch.object(worker, "STATUS_PATH", str(status_path)),
                    patch.object(worker, "GITHUB_REPO_CONCURRENCY", 1),
                    patch.object(worker.github_session, "get", side_effect=fake_github_get),
                ):
                    outcome = worker.run_cycle(
                        settings={"content_limit": 100000, "issues_per_repo": 50},
                        token="tok",
                    )

                self.assertEqual(outcome, "idle")
                self.assertEqual(order_seen, [repo["full_name"] for repo in repos])

    def test_concurrent_repo_polling_faster_than_serial_benchmark(self):
        repos = [
            {
                "id": 6000 + idx,
                "full_name": f"octo/bench-{idx:02d}",
                "pushed_at": "2026-05-01T12:00:00Z",
                "default_branch": "main",
                "language": "Python",
            }
            for idx in range(16)
        ]

        def run_with_concurrency(repo_concurrency):
            with tempfile.TemporaryDirectory() as tmpdir:
                state_path = Path(tmpdir) / "config" / "state.json"
                status_path = Path(tmpdir) / "status" / "github-worker.json"
                state_path.parent.mkdir(parents=True, exist_ok=True)
                initial_state = {}
                for repo in repos:
                    repo_id = repo["id"]
                    repo_name = repo["full_name"]
                    watermark = "2026-05-01T12:00:00Z"
                    issues_url = (
                        f"https://api.github.com/repos/{repo_name}/issues"
                        f"?state=all&sort=updated&direction=desc&per_page=100&since={watermark}"
                    )
                    initial_state[f"repo_meta_{repo_id}"] = repo["pushed_at"]
                    initial_state[f"repo_issues_since_{repo_id}"] = watermark
                    initial_state[f"repo_issues_etag_{repo_id}"] = {
                        "url": issues_url,
                        "etag": f'"etag-{repo_id}"',
                    }
                state_path.write_text(json.dumps(initial_state), encoding="utf-8")

                def fake_github_get(url, headers=None, timeout=20):
                    if "/user/repos" in url:
                        return _FakeResponse(200, repos)
                    if "/issues?" in url:
                        time.sleep(0.02)
                        etag = (headers or {}).get("If-None-Match", "")
                        return _FakeResponse(304, None, headers={"ETag": etag})
                    raise AssertionError(f"Unexpected GitHub URL: {url}")

                with (
                    patch.object(worker, "STATE_PATH", str(state_path)),
                    patch.object(worker, "STATUS_PATH", str(status_path)),
                    patch.object(worker, "GITHUB_REPO_CONCURRENCY", repo_concurrency),
                    patch.object(worker.github_session, "get", side_effect=fake_github_get),
                ):
                    started = time.monotonic()
                    outcome = worker.run_cycle(
                        settings={"content_limit": 100000, "issues_per_repo": 50},
                        token="tok",
                    )
                    elapsed = time.monotonic() - started
                self.assertEqual(outcome, "idle")
                status = json.loads(status_path.read_text(encoding="utf-8"))
                self.assertEqual(status["details"]["repos_scanned"], len(repos))
                return elapsed

        serial_elapsed = run_with_concurrency(1)
        concurrent_elapsed = run_with_concurrency(4)
        self.assertLess(
            concurrent_elapsed,
            serial_elapsed * 0.55,
            f"Expected 4 workers ({concurrent_elapsed:.3f}s) to be significantly faster than serial ({serial_elapsed:.3f}s)",
        )

    def _make_graphql_blob_responder(self, blobs_by_sha, *, errors_for_sha=None, binary_shas=None, null_text_shas=None, on_post=None):
        errors_for_sha = errors_for_sha or {}
        binary_shas = set(binary_shas or ())
        null_text_shas = set(null_text_shas or ())

        def fake_graphql_post(url, headers=None, json=None, timeout=30):
            self.assertEqual(url, worker.GITHUB_GRAPHQL_URL)
            self.assertTrue((headers or {}).get("Authorization", "").startswith("Bearer "))
            body = dict(json or {})
            if on_post is not None:
                on_post(url, headers, body)
            variables = body.get("variables") or {}
            repo_data = {}
            errors = []
            for var_name, sha in variables.items():
                if not var_name.startswith("sha"):
                    continue
                idx = var_name[3:]
                alias = f"b{idx}"
                if sha in errors_for_sha:
                    repo_data[alias] = None
                    errors.append({"path": ["repository", alias], "message": errors_for_sha[sha]})
                elif sha in binary_shas:
                    repo_data[alias] = {"text": None, "isBinary": True, "byteSize": 4096}
                elif sha in null_text_shas:
                    repo_data[alias] = {"text": None, "isBinary": False, "byteSize": 2000000}
                else:
                    text = blobs_by_sha[sha]
                    repo_data[alias] = {
                        "text": text,
                        "isBinary": False,
                        "byteSize": len(text.encode("utf-8")),
                    }
            payload = {"data": {"repository": repo_data}}
            if errors:
                payload["errors"] = errors
            return _FakeResponse(200, payload)

        return fake_graphql_post

    def test_graphql_batch_query_uses_variables_and_aliases(self):
        candidates = [
            ("src/a.py", "sha-aaa-111", "file_101_src/a.py", None),
            ("src/b.py", "sha-bbb-222", "file_101_src/b.py", None),
            ("src/dup.py", "sha-aaa-111", "file_101_src/dup.py", None),
        ]
        owner = 'octo"inject'
        name = 'demo}inject'
        query, variables, sha_to_alias = worker._build_blob_batch_query(owner, name, candidates)

        # Untrusted values must only live in variables, never interpolated into query text.
        self.assertNotIn(owner, query)
        self.assertNotIn(name, query)
        self.assertNotIn("sha-aaa-111", query)
        self.assertNotIn("sha-bbb-222", query)
        self.assertIn("$owner: String!", query)
        self.assertIn("$name: String!", query)
        self.assertIn("object(oid: $sha0)", query)
        self.assertIn("object(oid: $sha1)", query)
        self.assertIn("... on Blob { text isBinary byteSize }", query)

        # Duplicate SHA is deduplicated into a single alias.
        self.assertEqual(sha_to_alias, {"sha-aaa-111": "b0", "sha-bbb-222": "b1"})
        self.assertEqual(
            variables,
            {
                "owner": owner,
                "name": name,
                "sha0": "sha-aaa-111",
                "sha1": "sha-bbb-222",
            },
        )

    def test_graphql_batching_across_multiple_chunks_and_byte_size_splitting(self):
        # Verify count-based splitting and byte-size splitting.
        candidates = [
            (f"src/f_{i}.py", f"sha-{i}", f"file_101_src/f_{i}.py", None)
            for i in range(5)
        ]
        size_by_path = {
            "src/f_0.py": 600,
            "src/f_1.py": 600,
            "src/f_2.py": 300,
            "src/f_3.py": 300,
            "src/f_4.py": 1500,  # exceeds byte limit -> singleton batch
        }
        batches = worker._partition_blob_batches(candidates, size_by_path, max_batch_size=50, max_batch_bytes=1000)
        self.assertEqual([[c[0] for c in b] for b in batches], [
            ["src/f_0.py"],
            ["src/f_1.py", "src/f_2.py"],
            ["src/f_3.py"],
            ["src/f_4.py"],
        ])

        # Verify end-to-end index_repo_content splits across multiple GraphQL requests.
        with tempfile.TemporaryDirectory() as tmpdir:
            state_path = Path(tmpdir) / "config" / "state.json"
            state = {}
            repo = self._sample_repo()
            tree_items = [
                {"type": "blob", "path": f"src/f_{i}.py", "sha": f"sha-{i}", "size": size_by_path[f"src/f_{i}.py"]}
                for i in range(5)
            ]
            blobs_by_sha = {f"sha-{i}": f"print({i})" for i in range(5)}
            graphql_calls = []

            def fake_get(url, headers=None, timeout=20):
                if "/git/trees/" in url:
                    return _FakeResponse(200, {"tree": tree_items})
                raise AssertionError(f"Unexpected REST GET: {url}")

            fake_post = self._make_graphql_blob_responder(
                blobs_by_sha,
                on_post=lambda _url, _headers, body: graphql_calls.append(body),
            )

            def fake_mem_post(url, json=None, timeout=35):
                return _FakeResponse(201, {"memory": {"id": f"mem-{json['metadata']['path']}"}})

            with (
                patch.object(worker, "STATE_PATH", str(state_path)),
                patch.object(worker, "GITHUB_GRAPHQL_BATCH_SIZE", 50),
                patch.object(worker, "GITHUB_GRAPHQL_MAX_BATCH_BYTES", 1000),
                patch.object(worker.github_session, "get", side_effect=fake_get),
                patch.object(worker.github_session, "post", side_effect=fake_post),
                patch.object(worker.memory_session, "post", side_effect=fake_mem_post),
            ):
                indexed = worker.index_repo_content(repo, state, {"content_limit": 100000}, "tok")

            self.assertEqual(indexed, 5)
            self.assertEqual(len(graphql_calls), 4)
            self.assertEqual(state["repo_meta_101"], repo["pushed_at"])

    def test_graphql_partial_error_and_null_text_fallback_to_rest(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            state_path = Path(tmpdir) / "config" / "state.json"
            state = {}
            repo = self._sample_repo()
            tree_items = [
                {"type": "blob", "path": "src/ok.py", "sha": "sha-ok", "size": 50},
                {"type": "blob", "path": "src/partial_err.py", "sha": "sha-err", "size": 50},
                {"type": "blob", "path": "src/too_large.py", "sha": "sha-null", "size": 50},
            ]
            blobs_by_sha = {"sha-ok": "print('from graphql')"}
            rest_blob_shas = []
            pushed_contents = {}

            def fake_get(url, headers=None, timeout=20):
                if "/git/trees/" in url:
                    return _FakeResponse(200, {"tree": tree_items})
                if "/git/blobs/" in url:
                    sha = url.rsplit("/", 1)[-1]
                    rest_blob_shas.append(sha)
                    encoded = base64.b64encode(f"rest-{sha}".encode("utf-8")).decode("ascii")
                    return _FakeResponse(200, {"content": encoded})
                raise AssertionError(f"Unexpected GET: {url}")

            fake_post = self._make_graphql_blob_responder(
                blobs_by_sha,
                errors_for_sha={"sha-err": "Something went wrong on this object"},
                null_text_shas={"sha-null"},
            )

            def fake_mem_post(url, json=None, timeout=35):
                pushed_contents[json["metadata"]["path"]] = json["content"]
                return _FakeResponse(201, {"memory": {"id": f"mem-{json['metadata']['path']}"}})

            with (
                patch.object(worker, "STATE_PATH", str(state_path)),
                patch.object(worker, "GITHUB_GRAPHQL_BATCH_SIZE", 50),
                patch.object(worker.github_session, "get", side_effect=fake_get),
                patch.object(worker.github_session, "post", side_effect=fake_post),
                patch.object(worker.memory_session, "post", side_effect=fake_mem_post),
            ):
                indexed = worker.index_repo_content(repo, state, {"content_limit": 100000}, "tok")

            self.assertEqual(indexed, 3)
            self.assertEqual(set(rest_blob_shas), {"sha-err", "sha-null"})
            self.assertIn("print('from graphql')", pushed_contents["src/ok.py"])
            self.assertIn("rest-sha-err", pushed_contents["src/partial_err.py"])
            self.assertIn("rest-sha-null", pushed_contents["src/too_large.py"])
            self.assertEqual(state["repo_meta_101"], repo["pushed_at"])

        # If REST fallback also fails (404/None), scan_complete must stay False.
        with tempfile.TemporaryDirectory() as tmpdir:
            state_path = Path(tmpdir) / "config" / "state.json"
            state = {}
            repo = self._sample_repo()
            tree_items = [
                {"type": "blob", "path": "src/ok.py", "sha": "sha-ok", "size": 50},
                {"type": "blob", "path": "src/missing.py", "sha": "sha-missing", "size": 50},
            ]

            def fake_get_404(url, headers=None, timeout=20):
                if "/git/trees/" in url:
                    return _FakeResponse(200, {"tree": tree_items})
                if "/git/blobs/sha-missing" in url:
                    return _FakeResponse(404, {"message": "Not Found"})
                raise AssertionError(f"Unexpected GET: {url}")

            fake_post = self._make_graphql_blob_responder(
                {"sha-ok": "ok"},
                errors_for_sha={"sha-missing": "Could not resolve object"},
            )

            def fake_mem_post(url, json=None, timeout=35):
                return _FakeResponse(201, {"memory": {"id": "mem-ok"}})

            with (
                patch.object(worker, "STATE_PATH", str(state_path)),
                patch.object(worker, "GITHUB_GRAPHQL_BATCH_SIZE", 50),
                patch.object(worker.github_session, "get", side_effect=fake_get_404),
                patch.object(worker.github_session, "post", side_effect=fake_post),
                patch.object(worker.memory_session, "post", side_effect=fake_mem_post),
            ):
                indexed = worker.index_repo_content(repo, state, {"content_limit": 100000}, "tok")

            self.assertEqual(indexed, 1)
            self.assertNotIn("repo_meta_101", state)

    def test_graphql_binary_blob_is_skipped_without_failing_scan(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            state_path = Path(tmpdir) / "config" / "state.json"
            state = {}
            repo = self._sample_repo()
            tree_items = [
                {"type": "blob", "path": "src/good.py", "sha": "sha-good", "size": 40},
                {"type": "blob", "path": "src/binary_blob.json", "sha": "sha-bin", "size": 4096},
            ]
            rest_blob_calls = []

            def fake_get(url, headers=None, timeout=20):
                if "/git/trees/" in url:
                    return _FakeResponse(200, {"tree": tree_items})
                if "/git/blobs/" in url:
                    rest_blob_calls.append(url)
                    return _FakeResponse(200, {"content": ""})
                raise AssertionError(f"Unexpected GET: {url}")

            fake_post = self._make_graphql_blob_responder(
                {"sha-good": "x = 42"},
                binary_shas={"sha-bin"},
            )

            def fake_mem_post(url, json=None, timeout=35):
                return _FakeResponse(201, {"memory": {"id": f"mem-{json['metadata']['path']}"}})

            with (
                patch.object(worker, "STATE_PATH", str(state_path)),
                patch.object(worker, "GITHUB_GRAPHQL_BATCH_SIZE", 50),
                patch.object(worker.github_session, "get", side_effect=fake_get),
                patch.object(worker.github_session, "post", side_effect=fake_post),
                patch.object(worker.memory_session, "post", side_effect=fake_mem_post),
            ):
                indexed = worker.index_repo_content(repo, state, {"content_limit": 100000}, "tok")

            self.assertEqual(indexed, 1)
            self.assertEqual(rest_blob_calls, [])
            self.assertIn("file_101_src/good.py", state)
            self.assertNotIn("file_101_src/binary_blob.json", state)
            self.assertEqual(state["repo_meta_101"], repo["pushed_at"])

    def test_graphql_rate_limited_and_http_error_mapping(self):
        rate_limit_cases = [
            ("http_429", _FakeResponse(429, {"message": "Too Many Requests"}, text="Too Many Requests")),
            ("http_403_ratelimit", _FakeResponse(403, {"message": "API rate limit exceeded"}, text="API rate limit exceeded")),
            ("http_403_header", _FakeResponse(403, {"message": "Forbidden"}, text="Forbidden", headers={"X-RateLimit-Remaining": "0"})),
            ("graphql_type_rate_limited", _FakeResponse(200, {"errors": [{"type": "RATE_LIMITED", "message": "API rate limit already exceeded"}]})),
            ("graphql_ext_rate_limited", _FakeResponse(200, {"errors": [{"extensions": {"code": "RATE_LIMITED"}, "message": "Throttled"}]})),
        ]
        for name, resp in rate_limit_cases:
            with self.subTest(case=name):
                with patch.object(worker.github_session, "post", return_value=resp):
                    with self.assertRaises(worker.GitHubRateLimitError):
                        worker.github_graphql_post("query {}", {}, "tok")

        transient_cases = [
            ("http_401", _FakeResponse(401, {"message": "Bad credentials"}, text="Bad credentials")),
            ("http_408", _FakeResponse(408, {"message": "Request Timeout"}, text="Request Timeout")),
            ("http_500", _FakeResponse(500, {"message": "Internal Server Error"}, text="Internal Server Error")),
            ("http_502", _FakeResponse(502, {"message": "Bad Gateway"}, text="Bad Gateway")),
            ("http_503", _FakeResponse(503, {"message": "Service Unavailable"}, text="Service Unavailable")),
        ]
        for name, resp in transient_cases:
            with self.subTest(case=name):
                with patch.object(worker.github_session, "post", return_value=resp):
                    with self.assertRaises(worker.TransientWorkerError) as ctx:
                        worker.github_graphql_post("query {}", {}, "tok")
                    self.assertNotIsInstance(ctx.exception, worker.GitHubRateLimitError)

    def test_graphql_shutdown_and_stop_event_stop_between_batches(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            state_path = Path(tmpdir) / "config" / "state.json"
            state = {}
            repo = self._sample_repo()
            tree_items = [
                {"type": "blob", "path": f"src/f_{i:02d}.py", "sha": f"sha-{i:02d}", "size": 50}
                for i in range(15)
            ]
            blobs_by_sha = {f"sha-{i:02d}": f"x = {i}" for i in range(15)}
            stop_event = threading.Event()
            graphql_calls = []

            def fake_get(url, headers=None, timeout=20):
                if "/git/trees/" in url:
                    return _FakeResponse(200, {"tree": tree_items})
                raise AssertionError(f"Unexpected GET: {url}")

            def on_post(_url, _headers, body):
                graphql_calls.append(body)
                if len(graphql_calls) == 1:
                    stop_event.set()

            fake_post = self._make_graphql_blob_responder(blobs_by_sha, on_post=on_post)

            def fake_mem_post(url, json=None, timeout=35):
                return _FakeResponse(201, {"memory": {"id": f"mem-{json['metadata']['path']}"}})

            with (
                patch.object(worker, "STATE_PATH", str(state_path)),
                patch.object(worker, "GITHUB_GRAPHQL_BATCH_SIZE", 5),
                patch.object(worker, "GITHUB_INDEX_CONCURRENCY", 1),
                patch.object(worker, "GITHUB_MEMORY_PUSH_CONCURRENCY", 1),
                patch.object(worker.github_session, "get", side_effect=fake_get),
                patch.object(worker.github_session, "post", side_effect=fake_post),
                patch.object(worker.memory_session, "post", side_effect=fake_mem_post),
            ):
                worker.index_repo_content(repo, state, {"content_limit": 100000}, "tok", stop_event=stop_event)

            self.assertEqual(len(graphql_calls), 1)
            self.assertNotIn("repo_meta_101", state)

    def test_regression_500_file_scan_uses_at_most_11_github_requests(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            state_path = Path(tmpdir) / "config" / "state.json"
            state = {}
            repo = self._sample_repo()
            n_files = 500
            tree_items = [
                {"type": "blob", "path": f"src/mod_{i:03d}.py", "sha": f"sha-{i:03d}", "size": 2500}
                for i in range(n_files)
            ]
            # Excluded binary asset and ignored directory must transfer zero bytes.
            tree_items.extend([
                {"type": "blob", "path": "assets/large.mp4", "sha": "sha-mp4", "size": 50_000_000},
                {"type": "blob", "path": "node_modules/pkg/index.js", "sha": "sha-nm", "size": 200_000},
            ])
            blobs_by_sha = {f"sha-{i:03d}": f"# module {i}\nval = {i}\n" for i in range(n_files)}
            lock = threading.Lock()
            counts = {"get": 0, "post": 0}
            seen_uids = set()

            def fake_get(url, headers=None, timeout=20):
                with lock:
                    counts["get"] += 1
                if "/git/trees/" in url:
                    return _FakeResponse(200, {"tree": tree_items, "truncated": False})
                raise AssertionError(f"Unexpected REST blob call: {url}")

            def on_post(_url, _headers, body):
                with lock:
                    counts["post"] += 1
                variables = body.get("variables") or {}
                self.assertNotIn("sha-mp4", variables.values())
                self.assertNotIn("sha-nm", variables.values())

            fake_post = self._make_graphql_blob_responder(blobs_by_sha, on_post=on_post)

            def fake_mem_post(url, json=None, timeout=35):
                meta = json["metadata"]
                with lock:
                    seen_uids.add(meta["uid"])
                return _FakeResponse(201, {"memory": {"id": f"mem-{meta['uid']}"}})

            with (
                patch.object(worker, "STATE_PATH", str(state_path)),
                patch.object(worker, "GITHUB_GRAPHQL_BATCH_SIZE", 50),
                patch.object(worker.github_session, "get", side_effect=fake_get),
                patch.object(worker.github_session, "post", side_effect=fake_post),
                patch.object(worker.memory_session, "post", side_effect=fake_mem_post),
            ):
                indexed = worker.index_repo_content(repo, state, {"content_limit": 100000}, "tok")

            total_github_requests = counts["get"] + counts["post"]
            self.assertEqual(indexed, n_files)
            self.assertEqual(counts["get"], 1)
            self.assertEqual(counts["post"], 10)
            self.assertLessEqual(total_github_requests, 11)
            self.assertEqual(len(seen_uids), n_files)
            self.assertEqual(state["repo_meta_101"], repo["pushed_at"])
            for i in range(n_files):
                self.assertEqual(
                    state[f"file_101_src/mod_{i:03d}.py"],
                    {"sha": f"sha-{i:03d}", "memory_id": f"mem-101_sha-{i:03d}"},
                )


if __name__ == "__main__":
    unittest.main()
