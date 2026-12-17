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

if __name__ == "__main__":
    unittest.main()
