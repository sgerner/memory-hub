import base64
import unittest
from unittest.mock import MagicMock, patch

import watch_github


class GitHubWorkerTests(unittest.TestCase):
    def test_index_repo_content_includes_branch_and_quoted_url(self):
        repo = {
            "id": 99,
            "full_name": "octocat/memory-hub",
            "pushed_at": "2026-01-01T00:00:00Z",
            "default_branch": "release/v1 #test",
            "language": "Python",
        }
        tree_response = {
            "tree": [
                {
                    "type": "blob",
                    "path": "src/my module/app #1.py",
                    "sha": "abc123",
                }
            ]
        }
        blob_response = {
            "content": base64.b64encode(b"print('hello')\n").decode("ascii"),
        }

        posted = []

        def fake_github_get(url, _token):
            if "/git/trees/" in url:
                return tree_response
            if "/git/blobs/" in url:
                return blob_response
            raise AssertionError(f"Unexpected URL: {url}")

        def fake_memory_post(url, json=None, timeout=None):
            posted.append((url, json))
            response = MagicMock()
            response.status_code = 200
            return response

        state = {}
        settings = {"content_limit": 10000}

        with (
            patch.object(watch_github, "github_api_get", side_effect=fake_github_get),
            patch.object(watch_github.memory_session, "post", side_effect=fake_memory_post),
        ):
            count = watch_github.index_repo_content(repo, state, settings, "fake-token")

        self.assertEqual(count, 1)
        self.assertEqual(len(posted), 1)
        metadata = posted[0][1]["metadata"]
        self.assertEqual(metadata["repo"], "octocat/memory-hub")
        self.assertEqual(metadata["path"], "src/my module/app #1.py")
        self.assertEqual(metadata["branch"], "release/v1 #test")
        self.assertEqual(
            metadata["url"],
            "https://github.com/octocat/memory-hub/blob/release/v1%20%23test/src/my%20module/app%20%231.py",
        )
        self.assertEqual(metadata["type"], "source_code")
        self.assertEqual(metadata["source"], "github")

    def test_index_issues_and_prs_includes_author_and_handles_missing_user(self):
        repo = {"id": 99, "full_name": "octocat/memory-hub"}
        issues = [
            {
                "id": 101,
                "number": 7,
                "title": "Add provenance",
                "state": "open",
                "updated_at": "2026-01-02T00:00:00Z",
                "user": {"login": "alice"},
                "body": "Please add metadata",
                "html_url": "https://github.com/octocat/memory-hub/issues/7",
            },
            {
                "id": 102,
                "number": 8,
                "title": "Ghost PR",
                "state": "closed",
                "updated_at": "2026-01-03T00:00:00Z",
                "user": None,
                "pull_request": {"url": "https://api.github.com/repos/octocat/memory-hub/pulls/8"},
                "body": "Created by deleted account",
                "html_url": "https://github.com/octocat/memory-hub/pull/8",
            },
        ]

        posted = []

        def fake_memory_post(url, json=None, timeout=None):
            posted.append((url, json))
            response = MagicMock()
            response.status_code = 200
            return response

        state = {}
        settings = {"content_limit": 10000, "issues_per_repo": 50}

        with (
            patch.object(watch_github, "github_api_get", return_value=issues),
            patch.object(watch_github.memory_session, "post", side_effect=fake_memory_post),
        ):
            count = watch_github.index_issues_and_prs(repo, state, settings, "fake-token")

        self.assertEqual(count, 2)
        self.assertEqual(len(posted), 2)

        issue_meta = posted[0][1]["metadata"]
        self.assertEqual(issue_meta["author"], "alice")
        self.assertFalse(issue_meta["is_pr"])
        self.assertEqual(issue_meta["type"], "github_discussion")

        pr_meta = posted[1][1]["metadata"]
        self.assertEqual(pr_meta["author"], "unknown")
        self.assertTrue(pr_meta["is_pr"])
        self.assertIn("Author: unknown", posted[1][1]["content"])


if __name__ == "__main__":
    unittest.main()
