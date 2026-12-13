import base64
import importlib.util
import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

spec = importlib.util.spec_from_file_location(
    "watch_github_under_test",
    Path(__file__).resolve().parents[1] / "watch_github.py",
)
watch_github = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = watch_github
spec.loader.exec_module(watch_github)


def _b64(text: str) -> str:
    return base64.b64encode(text.encode("utf-8")).decode("ascii")


def _make_response(status_code: int, payload=None, text: str = ""):
    resp = MagicMock()
    resp.status_code = status_code
    resp.text = text
    resp.json.return_value = payload if payload is not None else {}
    return resp


class WatchGitHubTests(unittest.TestCase):
    def setUp(self):
        self.repo = {
            "id": 101,
            "full_name": "octo/demo",
            "default_branch": "main",
            "pushed_at": "2026-06-01T12:00:00Z",
            "language": "Python",
        }
        self.settings = {"sleep_interval": 60, "content_limit": 100000, "issues_per_repo": 50}

    def test_partial_blob_failure_does_not_advance_checkpoint_and_retries(self):
        state = {}
        tree_response = {
            "truncated": False,
            "tree": [
                {"type": "blob", "path": "a.py", "sha": "sha_a"},
                {"type": "blob", "path": "b.py", "sha": "sha_b"},
            ],
        }

        def github_get_first(url, token):
            if "/git/trees/" in url:
                return tree_response
            if url.endswith("/git/blobs/sha_a"):
                return {"content": _b64("print('a')")}
            if url.endswith("/git/blobs/sha_b"):
                return None
            return None

        remember_resp = _make_response(200, {"success": True, "memory": {"id": 11}})

        with patch.object(watch_github, "github_api_get", side_effect=github_get_first), \
             patch.object(watch_github.memory_session, "post", return_value=remember_resp) as post_mock, \
             patch.object(watch_github, "save_state"):
            count = watch_github.index_repo_content(self.repo, state, self.settings, "tok")

        self.assertEqual(count, 1)
        self.assertEqual(state["file_101_a.py"], {"sha": "sha_a", "memory_id": "11"})
        self.assertNotIn("file_101_b.py", state)
        self.assertNotIn("repo_meta_101", state)
        self.assertEqual(post_mock.call_count, 1)
        self.assertTrue(post_mock.call_args.args[0].endswith("/remember"))
        self.assertEqual(post_mock.call_args.kwargs["json"]["metadata"]["uid"], "file_101_a.py")

        # Next cycle: b.py succeeds, a.py is skipped, and checkpoint advances.
        def github_get_second(url, token):
            if "/git/trees/" in url:
                return tree_response
            if url.endswith("/git/blobs/sha_b"):
                return {"content": _b64("print('b')")}
            raise AssertionError(f"Unexpected GitHub request: {url}")

        remember_resp_b = _make_response(200, {"success": True, "memory": {"id": 12}})
        with patch.object(watch_github, "github_api_get", side_effect=github_get_second), \
             patch.object(watch_github.memory_session, "post", return_value=remember_resp_b) as post_mock, \
             patch.object(watch_github, "save_state"):
            count = watch_github.index_repo_content(self.repo, state, self.settings, "tok")

        self.assertEqual(count, 1)
        self.assertEqual(state["file_101_b.py"], {"sha": "sha_b", "memory_id": "12"})
        self.assertEqual(state["repo_meta_101"], "2026-06-01T12:00:00Z")
        self.assertEqual(post_mock.call_count, 1)

    def test_truncated_tree_does_not_advance_checkpoint(self):
        state = {}
        tree_response = {
            "truncated": True,
            "tree": [{"type": "blob", "path": "a.py", "sha": "sha_a"}],
        }

        def github_get(url, token):
            if "/git/trees/" in url:
                return tree_response
            return {"content": _b64("print('a')")}

        remember_resp = _make_response(200, {"success": True, "memory": {"id": 21}})
        with patch.object(watch_github, "github_api_get", side_effect=github_get), \
             patch.object(watch_github.memory_session, "post", return_value=remember_resp), \
             patch.object(watch_github, "save_state"):
            count = watch_github.index_repo_content(self.repo, state, self.settings, "tok")

        self.assertEqual(count, 1)
        self.assertEqual(state["file_101_a.py"], {"sha": "sha_a", "memory_id": "21"})
        self.assertNotIn("repo_meta_101", state)

    def test_decode_or_push_failure_does_not_advance_checkpoint(self):
        state = {}
        tree_response = {
            "truncated": False,
            "tree": [
                {"type": "blob", "path": "bad_b64.py", "sha": "sha_bad"},
                {"type": "blob", "path": "push_fail.py", "sha": "sha_fail"},
            ],
        }

        def github_get(url, token):
            if "/git/trees/" in url:
                return tree_response
            if url.endswith("/git/blobs/sha_bad"):
                return {"content": None}
            return {"content": _b64("print('fail')")}

        fail_resp = _make_response(500, text="server error")
        with patch.object(watch_github, "github_api_get", side_effect=github_get), \
             patch.object(watch_github.memory_session, "post", return_value=fail_resp), \
             patch.object(watch_github, "save_state"):
            count = watch_github.index_repo_content(self.repo, state, self.settings, "tok")

        self.assertEqual(count, 0)
        self.assertNotIn("file_101_bad_b64.py", state)
        self.assertNotIn("file_101_push_fail.py", state)
        self.assertNotIn("repo_meta_101", state)

    def test_legacy_string_state_migration_for_files_and_issues(self):
        state = {
            "file_101_unchanged.py": "sha_same",
            "file_101_edited.py": "sha_old",
            "issue_500": "2026-05-01T00:00:00Z",
            "issue_501": "2026-05-01T00:00:00Z",
        }
        tree_response = {
            "truncated": False,
            "tree": [
                {"type": "blob", "path": "unchanged.py", "sha": "sha_same"},
                {"type": "blob", "path": "edited.py", "sha": "sha_new"},
            ],
        }
        issues_response = [
            {
                "id": 500,
                "number": 1,
                "title": "Unchanged issue",
                "state": "open",
                "updated_at": "2026-05-01T00:00:00Z",
                "user": {"login": "alice"},
                "body": "body",
                "html_url": "https://github.com/octo/demo/issues/1",
            },
            {
                "id": 501,
                "number": 2,
                "title": "Edited issue",
                "state": "closed",
                "updated_at": "2026-06-01T00:00:00Z",
                "user": {"login": "bob"},
                "body": "updated body",
                "html_url": "https://github.com/octo/demo/issues/2",
            },
        ]

        def github_get(url, token):
            if "/git/trees/" in url:
                return tree_response
            if url.endswith("/git/blobs/sha_new"):
                return {"content": _b64("print('new')")}
            if "/issues?" in url:
                return issues_response
            raise AssertionError(f"Unexpected URL: {url}")

        responses = [
            _make_response(200, {"success": True, "memory": {"id": 31}}),
            _make_response(200, {"success": True, "memory": {"id": 32}}),
        ]
        with patch.object(watch_github, "github_api_get", side_effect=github_get), \
             patch.object(watch_github.memory_session, "post", side_effect=responses) as post_mock, \
             patch.object(watch_github, "save_state"):
            files_count = watch_github.index_repo_content(self.repo, state, self.settings, "tok")
            issues_count = watch_github.index_issues_and_prs(self.repo, state, self.settings, "tok")

        self.assertEqual(files_count, 1)
        self.assertEqual(issues_count, 1)
        self.assertEqual(state["file_101_unchanged.py"], "sha_same")
        self.assertEqual(state["file_101_edited.py"], {"sha": "sha_new", "memory_id": "31"})
        self.assertEqual(state["issue_500"], "2026-05-01T00:00:00Z")
        self.assertEqual(state["issue_501"], {"updated_at": "2026-06-01T00:00:00Z", "memory_id": "32"})
        # Legacy entries have no stored ID, so both post to /remember with stable UIDs.
        self.assertTrue(post_mock.call_args_list[0].args[0].endswith("/remember"))
        self.assertEqual(post_mock.call_args_list[0].kwargs["json"]["metadata"]["uid"], "file_101_edited.py")
        self.assertTrue(post_mock.call_args_list[1].args[0].endswith("/remember"))
        self.assertEqual(post_mock.call_args_list[1].kwargs["json"]["metadata"]["uid"], "issue_501")

    def test_file_and_issue_edits_route_to_update_by_memory_id(self):
        state = {
            "file_101_app.py": {"sha": "sha_v1", "id": "42"},
            "issue_700": {"updated_at": "2026-05-01T00:00:00Z", "id": "99"},
        }
        tree_response = {
            "truncated": False,
            "tree": [{"type": "blob", "path": "app.py", "sha": "sha_v2"}],
        }
        issues_response = [
            {
                "id": 700,
                "number": 7,
                "title": "Updated PR",
                "state": "open",
                "updated_at": "2026-06-02T00:00:00Z",
                "user": {"login": "alice"},
                "body": "new pr body",
                "html_url": "https://github.com/octo/demo/pull/7",
                "pull_request": {"url": "https://api.github.com/repos/octo/demo/pulls/7"},
            }
        ]

        def github_get(url, token):
            if "/git/trees/" in url:
                return tree_response
            if url.endswith("/git/blobs/sha_v2"):
                return {"content": _b64("print('v2')")}
            if "/issues?" in url:
                return issues_response
            raise AssertionError(f"Unexpected URL: {url}")

        update_resp = _make_response(200, {"success": True, "embedding_queued": True})
        with patch.object(watch_github, "github_api_get", side_effect=github_get), \
             patch.object(watch_github.memory_session, "post", return_value=update_resp) as post_mock, \
             patch.object(watch_github, "save_state"):
            files_count = watch_github.index_repo_content(self.repo, state, self.settings, "tok")
            issues_count = watch_github.index_issues_and_prs(self.repo, state, self.settings, "tok")

        self.assertEqual(files_count, 1)
        self.assertEqual(issues_count, 1)
        self.assertEqual(state["file_101_app.py"], {"sha": "sha_v2", "memory_id": "42"})
        self.assertEqual(state["issue_700"], {"updated_at": "2026-06-02T00:00:00Z", "memory_id": "99"})
        self.assertEqual(state["repo_meta_101"], "2026-06-01T12:00:00Z")

        file_call = post_mock.call_args_list[0]
        self.assertTrue(file_call.args[0].endswith("/update"))
        self.assertEqual(file_call.kwargs["json"]["id"], "42")
        self.assertEqual(file_call.kwargs["json"]["metadata"]["uid"], "file_101_app.py")

        issue_call = post_mock.call_args_list[1]
        self.assertTrue(issue_call.args[0].endswith("/update"))
        self.assertEqual(issue_call.kwargs["json"]["id"], "99")
        self.assertEqual(issue_call.kwargs["json"]["metadata"]["uid"], "issue_700")

    def test_update_404_falls_back_to_remember(self):
        responses = [
            _make_response(404, text="not found"),
            _make_response(200, {"success": True, "memory": {"id": 88}}),
        ]
        with patch.object(watch_github.memory_session, "post", side_effect=responses) as post_mock:
            result_id = watch_github.push_to_memory(
                "file_101_app.py",
                "File: app.py (octo/demo)",
                "print('hello')",
                "code",
                {"repo": "octo/demo", "path": "app.py"},
                100000,
                memory_id="42",
            )

        self.assertEqual(result_id, "88")
        self.assertEqual(post_mock.call_count, 2)
        self.assertTrue(post_mock.call_args_list[0].args[0].endswith("/update"))
        self.assertEqual(post_mock.call_args_list[0].kwargs["json"]["id"], "42")
        self.assertTrue(post_mock.call_args_list[1].args[0].endswith("/remember"))
        self.assertNotIn("id", post_mock.call_args_list[1].kwargs["json"])

    def test_main_saves_state_after_each_repo(self):
        repos = [
            {"id": 1, "full_name": "octo/one", "pushed_at": "2026-06-01T00:00:00Z"},
            {"id": 2, "full_name": "octo/two", "pushed_at": "2026-06-02T00:00:00Z"},
        ]

        class StopLoop(Exception):
            pass

        with patch.object(watch_github, "load_settings", return_value=self.settings), \
             patch.object(watch_github, "load_github_token", return_value="tok"), \
             patch.object(watch_github, "load_json", return_value={}), \
             patch.object(watch_github, "save_status"), \
             patch.object(watch_github, "github_api_get", return_value=repos), \
             patch.object(watch_github, "index_repo_content", return_value=1), \
             patch.object(watch_github, "index_issues_and_prs", return_value=0), \
             patch.object(watch_github, "save_state") as save_state_mock, \
             patch.object(watch_github.time, "sleep", side_effect=StopLoop):
            with self.assertRaises(StopLoop):
                watch_github.main()

        self.assertEqual(save_state_mock.call_count, 2)


if __name__ == "__main__":
    unittest.main()
