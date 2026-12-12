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

    def test_zero_distance_wins_score_tie_at_limit_one(self):
        # distance=0.0 with lexical_rank=0.0 => score = 0.72 * 1.0 = 0.72
        # distance=7/12 with lexical_rank=1.0 => score = 0.72 * (11/18) + 0.28 * 1.0 = 0.72
        rows = [
            {"id": "non-exact", "category": "code", "distance": 7 / 12, "lexical_rank": 1.0, "created_at": None},
            {"id": "exact", "category": "code", "distance": 0.0, "lexical_rank": 0.0, "created_at": None},
        ]
        results = main.combine_candidates("code", rows, 1)
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["id"], "exact")
        self.assertEqual(results[0]["distance"], 0.0)

    def test_none_and_non_numeric_distance_fallback_to_99(self):
        exact_key = main.candidate_sort_key({"id": 1, "category": "agent", "score": 0.5, "distance": 0.0, "lexical_rank": 0.0})
        finite_key = main.candidate_sort_key({"id": 2, "category": "agent", "score": 0.5, "distance": 0.4, "lexical_rank": 0.0})
        none_key = main.candidate_sort_key({"id": 3, "category": "agent", "score": 0.5, "distance": None, "lexical_rank": 0.0})
        bad_key = main.candidate_sort_key({"id": 4, "category": "agent", "score": 0.5, "distance": "not-a-number", "lexical_rank": 0.0})

        self.assertEqual(exact_key[1], 0.0)
        self.assertEqual(none_key[1], 99.0)
        self.assertEqual(bad_key[1], 99.0)
        self.assertLess(exact_key, finite_key)
        self.assertLess(finite_key, none_key)

        rows = [
            {"id": 10, "category": "agent", "distance": None, "lexical_rank": 0.5, "created_at": None},
            {"id": 11, "category": "agent", "distance": 1.5, "lexical_rank": 0.5, "created_at": None},
        ]
        # Both produce vector_score=0.0 and identical lexical score; finite distance 1.5 beats None (99.0)
        results = main.combine_candidates("agent", rows, 2)
        self.assertEqual([row["id"] for row in results], [11, 10])

    def test_mixed_id_types_and_reversed_cross_category_input_order(self):
        rows_forward = [
            {"id": 0, "category": "code", "distance": 0.2, "lexical_rank": 0.0, "created_at": None},
            {"id": 2, "category": "agent", "distance": 0.2, "lexical_rank": 0.0, "created_at": None},
            {"id": "10", "category": "agent", "distance": 0.2, "lexical_rank": 0.0, "created_at": None},
            {"id": 1, "category": "agent", "distance": 0.2, "lexical_rank": 0.0, "created_at": None},
        ]
        rows_reversed = list(reversed(rows_forward))

        forward_results = main.combine_candidates("multi", rows_forward, 10)
        reversed_results = main.combine_candidates("multi", rows_reversed, 10)

        expected = [("agent", "1"), ("agent", "10"), ("agent", "2"), ("code", "0")]
        self.assertEqual([(row["category"], str(row["id"])) for row in forward_results], expected)
        self.assertEqual([(row["category"], str(row["id"])) for row in reversed_results], expected)

    def test_search_multi_aggregates_in_category_order_and_skips_failures(self):
        def fake_search_category_parallel(category, *args, **kwargs):
            if category == "agent":
                time.sleep(0.05)
                return [{"id": 1, "category": "agent", "distance": 0.1, "lexical_rank": 0.0, "created_at": None}]
            if category == "code":
                return [{"id": 1, "category": "code", "distance": 0.1, "lexical_rank": 0.0, "created_at": None}]
            if category == "documents":
                raise RuntimeError("simulated category failure")
            return []

        captured_input_categories = []
        original_combine = main.combine_candidates

        def spy_combine(category, rows, limit, recency_decay=None):
            captured_input_categories.extend(row["category"] for row in rows)
            return original_combine(category, rows, limit, recency_decay)

        query = main.MultiSearchQuery(query="deterministic multi search", categories=["agent", "documents", "code"], limit=5)
        with (
            mock.patch.object(main, "get_cached_search", return_value=None),
            mock.patch.object(main, "put_cached_search"),
            mock.patch.object(main, "get_cached_embedding", return_value=[0.1, 0.2]),
            mock.patch.object(main, "search_category_parallel", side_effect=fake_search_category_parallel),
            mock.patch.object(main, "combine_candidates", side_effect=spy_combine),
            mock.patch.object(main, "hydrate_candidates", side_effect=lambda items: items),
            mock.patch.object(main, "rerank_candidates", side_effect=lambda q, items, limit: items[:limit]),
        ):
            response = main.search_multi(query, token="test")

        self.assertTrue(response["success"])
        # Despite "code" finishing before "agent", combined preserves requested category order and skips failed "documents"
        self.assertEqual(captured_input_categories, ["agent", "code"])
        self.assertEqual([(row["category"], row["id"]) for row in response["results"]], [("agent", 1), ("code", 1)])


if __name__ == "__main__":
    unittest.main()
