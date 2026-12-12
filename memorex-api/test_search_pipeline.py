import importlib.util
import os
import sys
import time
import unittest
from pathlib import Path
from unittest import mock


os.environ.setdefault("POSTGRES_PASSWORD", "test")
os.environ.setdefault("AGENTMEMORY_TOKEN", "test")
os.environ.setdefault("REDIS_URL", "")
os.environ.setdefault("RERANKER_ENABLED", "false")

spec = importlib.util.spec_from_file_location("memorex_api_main", Path(__file__).with_name("main.py"))
main = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = main
spec.loader.exec_module(main)


class SearchPipelineTests(unittest.TestCase):
    def test_candidate_identity_includes_category(self):
        rows = [
            {"id": 7, "category": "agent", "distance": 0.1, "lexical_rank": 0, "created_at": None},
            {"id": 7, "category": "code", "distance": 0.2, "lexical_rank": 0, "created_at": None},
        ]
        results = main.combine_candidates("multi", rows, 10)
        self.assertEqual({row["category"] for row in results}, {"agent", "code"})

    def test_candidate_ranking_does_not_need_document_payload(self):
        rows = [{"id": 1, "distance": 0.2, "lexical_rank": 0, "created_at": None}]
        result = main.combine_candidates("code", rows, 1)[0]
        self.assertNotIn("document", result)
        self.assertNotIn("metadata", result)

    def test_metadata_projection_excludes_large_columns(self):
        projection = main.metadata_projection_for_columns(
            {"id", "document", "embedding", "embedding_status", "project", "source"}
        )
        self.assertIn("project", projection)
        self.assertIn("source", projection)
        self.assertNotIn("embedding'", projection)
        self.assertNotIn("document'", projection)


class SearchMultiPartialCacheTests(unittest.TestCase):
    def setUp(self):
        main.invalidate_search_cache()

    @staticmethod
    def _fake_hydrate(candidates):
        hydrated = []
        for candidate in candidates:
            item = dict(candidate)
            item.pop("created_at", None)
            item["document"] = f"doc-{item['category']}-{item['id']}"
            item["metadata"] = {}
            hydrated.append(item)
        return hydrated

    def test_timeout_skips_cache_and_immediate_retry_recovers(self):
        slow_categories = {"emails", "code"}
        calls = []

        def fake_search(category, *args, **kwargs):
            calls.append(category)
            if category in slow_categories:
                time.sleep(0.25)
            return [{"id": 1, "category": category, "distance": 0.1, "lexical_rank": 0, "created_at": None}]

        query = main.MultiSearchQuery(query="timeout recovery", categories=["agent", "emails", "code"], limit=5)
        with (
            mock.patch.object(main, "SEARCH_TOTAL_BUDGET_MS", 50),
            mock.patch.object(main, "get_cached_embedding", return_value=[0.1, 0.2]),
            mock.patch.object(main, "search_category_parallel", side_effect=fake_search),
            mock.patch.object(main, "hydrate_candidates", side_effect=self._fake_hydrate),
        ):
            first = main.search_multi(query, token="test")
            self.assertTrue(first["success"])
            self.assertTrue(first["partial"])
            self.assertFalse(first["cache_hit"])
            self.assertEqual(first["failed_categories"], [])
            self.assertEqual(first["timed_out_categories"], ["emails", "code"])
            self.assertEqual([r["category"] for r in first["results"]], ["agent"])
            self.assertEqual(len(main.search_cache), 0)

            slow_categories.clear()
            second = main.search_multi(query, token="test")
            self.assertTrue(second["success"])
            self.assertFalse(second["partial"])
            self.assertFalse(second["cache_hit"])
            self.assertEqual(second["failed_categories"], [])
            self.assertEqual(second["timed_out_categories"], [])
            self.assertEqual({r["category"] for r in second["results"]}, {"agent", "emails", "code"})
            self.assertEqual(len(main.search_cache), 1)

            calls_before_third = len(calls)
            third = main.search_multi(query, token="test")
            self.assertTrue(third["cache_hit"])
            self.assertFalse(third["partial"])
            self.assertEqual(third["failed_categories"], [])
            self.assertEqual(third["timed_out_categories"], [])
            self.assertEqual(len(calls), calls_before_third)

    def test_category_exception_skips_cache_and_immediate_retry_recovers(self):
        failing_categories = {"emails"}

        def fake_search(category, *args, **kwargs):
            if category in failing_categories:
                raise RuntimeError("transient db error")
            return [{"id": 1, "category": category, "distance": 0.1, "lexical_rank": 0, "created_at": None}]

        query = main.MultiSearchQuery(query="exception recovery", categories=["agent", "emails", "code"], limit=5)
        with (
            mock.patch.object(main, "get_cached_embedding", return_value=[0.1, 0.2]),
            mock.patch.object(main, "search_category_parallel", side_effect=fake_search),
            mock.patch.object(main, "hydrate_candidates", side_effect=self._fake_hydrate),
        ):
            first = main.search_multi(query, token="test")
            self.assertTrue(first["success"])
            self.assertTrue(first["partial"])
            self.assertFalse(first["cache_hit"])
            self.assertEqual(first["failed_categories"], ["emails"])
            self.assertEqual(first["timed_out_categories"], [])
            self.assertEqual({r["category"] for r in first["results"]}, {"agent", "code"})
            self.assertEqual(len(main.search_cache), 0)

            failing_categories.clear()
            second = main.search_multi(query, token="test")
            self.assertTrue(second["success"])
            self.assertFalse(second["partial"])
            self.assertFalse(second["cache_hit"])
            self.assertEqual(second["failed_categories"], [])
            self.assertEqual(second["timed_out_categories"], [])
            self.assertEqual({r["category"] for r in second["results"]}, {"agent", "emails", "code"})
            self.assertEqual(len(main.search_cache), 1)

    def test_all_categories_fail_returns_empty_partial_without_db_or_cache(self):
        def fake_search(category, *args, **kwargs):
            raise RuntimeError(f"{category} unavailable")

        query = main.MultiSearchQuery(query="all fail", categories=["agent", "emails"], limit=5)
        with (
            mock.patch.object(main, "get_cached_embedding", return_value=[0.1, 0.2]),
            mock.patch.object(main, "search_category_parallel", side_effect=fake_search),
            mock.patch.object(main, "get_db_connection", side_effect=AssertionError("DB should not be queried")),
        ):
            response = main.search_multi(query, token="test")
            self.assertTrue(response["success"])
            self.assertEqual(response["results"], [])
            self.assertTrue(response["partial"])
            self.assertEqual(response["failed_categories"], ["agent", "emails"])
            self.assertEqual(response["timed_out_categories"], [])
            self.assertFalse(response["cache_hit"])
            self.assertEqual(len(main.search_cache), 0)

    def test_duplicate_categories_are_deduplicated(self):
        seen_categories = []

        def fake_search(category, *args, **kwargs):
            seen_categories.append(category)
            if category == "emails":
                raise RuntimeError("emails failed")
            return [{"id": 1, "category": category, "distance": 0.1, "lexical_rank": 0, "created_at": None}]

        query = main.MultiSearchQuery(query="dup cats", categories=["agent", "emails", "agent"], limit=5)
        with (
            mock.patch.object(main, "get_cached_embedding", return_value=[0.1, 0.2]),
            mock.patch.object(main, "search_category_parallel", side_effect=fake_search),
            mock.patch.object(main, "hydrate_candidates", side_effect=self._fake_hydrate),
        ):
            response = main.search_multi(query, token="test")
            self.assertEqual(sorted(seen_categories), ["agent", "emails"])
            self.assertTrue(response["partial"])
            self.assertEqual(response["failed_categories"], ["emails"])
            self.assertEqual(response["timed_out_categories"], [])
            self.assertEqual([r["category"] for r in response["results"]], ["agent"])

    def test_complete_response_is_cached(self):
        calls = []

        def fake_search(category, *args, **kwargs):
            calls.append(category)
            return [{"id": 1, "category": category, "distance": 0.1, "lexical_rank": 0, "created_at": None}]

        query = main.MultiSearchQuery(query="complete query", categories=["agent", "code"], limit=5)
        with (
            mock.patch.object(main, "get_cached_embedding", return_value=[0.1, 0.2]),
            mock.patch.object(main, "search_category_parallel", side_effect=fake_search),
            mock.patch.object(main, "hydrate_candidates", side_effect=self._fake_hydrate),
        ):
            first = main.search_multi(query, token="test")
            self.assertFalse(first["partial"])
            self.assertFalse(first["cache_hit"])
            self.assertEqual(first["failed_categories"], [])
            self.assertEqual(first["timed_out_categories"], [])
            self.assertEqual(len(calls), 2)

            second = main.search_multi(query, token="test")
            self.assertFalse(second["partial"])
            self.assertTrue(second["cache_hit"])
            self.assertEqual(second["failed_categories"], [])
            self.assertEqual(second["timed_out_categories"], [])
            self.assertEqual(len(calls), 2)


if __name__ == "__main__":
    unittest.main()
