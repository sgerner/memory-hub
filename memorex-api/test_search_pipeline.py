import contextlib
import importlib.util
import os
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

import psycopg2
from fastapi.testclient import TestClient


os.environ.setdefault("POSTGRES_PASSWORD", "test")
os.environ.setdefault("AGENTMEMORY_TOKEN", "test")
os.environ.setdefault("REDIS_URL", "")
os.environ.setdefault("RERANKER_ENABLED", "false")

spec = importlib.util.spec_from_file_location("memorex_api_main", Path(__file__).with_name("main.py"))
main = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = main
spec.loader.exec_module(main)


class FakeCursor:
    def __init__(self, vector_rows, lexical_rows=None, lexical_timeout=False):
        self.vector_rows = vector_rows
        self.lexical_rows = lexical_rows or []
        self.lexical_timeout = lexical_timeout
        self.executed = []
        self._last_rows = []

    def execute(self, sql, params=None):
        self.executed.append((sql, params))
        if "ts_rank_cd" in sql:
            if self.lexical_timeout:
                raise psycopg2.errors.QueryCanceled("canceling statement due to statement timeout")
            self._last_rows = list(self.lexical_rows)
        elif "ORDER BY embedding" in sql:
            self._last_rows = list(self.vector_rows)
        else:
            self._last_rows = []

    def fetchall(self):
        return list(self._last_rows)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


class FakeConnection:
    def __init__(self, cursor):
        self._cursor = cursor

    def cursor(self):
        return self._cursor

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


class SearchPipelineTests(unittest.TestCase):
    def setUp(self):
        main.invalidate_search_cache()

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

    def test_combine_candidates_explain_and_default_ordering_parity(self):
        old_ts = str(time.time() - (7 * 86400))
        rows = [
            {"id": 1, "category": "agent", "distance": 0.3, "lexical_rank": 0.0, "created_at": old_ts},
            {"id": 1, "category": "agent", "distance": None, "lexical_rank": 0.5, "created_at": old_ts},
            {"id": 2, "category": "agent", "distance": 0.15, "lexical_rank": 0.0, "created_at": None},
            {"id": 3, "category": "agent", "distance": None, "lexical_rank": 1.0, "created_at": None},
        ]
        default_results = main.combine_candidates("agent", rows, 10, recency_decay=7.0, explain=False)
        explained_results = main.combine_candidates("agent", rows, 10, recency_decay=7.0, explain=True)

        self.assertEqual([r["id"] for r in default_results], [r["id"] for r in explained_results])
        for item in default_results:
            self.assertNotIn("explanation", item)

        by_id = {item["id"]: item for item in explained_results}
        self.assertEqual(by_id[1]["explanation"]["matched_via"], "hybrid")
        self.assertAlmostEqual(by_id[1]["explanation"]["recency_multiplier"], 0.5, places=3)
        self.assertAlmostEqual(by_id[1]["explanation"]["hybrid_score"], by_id[1]["score"], places=6)
        self.assertIsNone(by_id[1]["explanation"]["cross_encoder_score"])
        self.assertEqual(by_id[1]["explanation"]["ranked_by"], "hybrid")

        self.assertEqual(by_id[2]["explanation"]["matched_via"], "vector")
        self.assertEqual(by_id[2]["explanation"]["recency_multiplier"], 1.0)
        self.assertEqual(by_id[2]["explanation"]["text_score"], 0.0)

        self.assertEqual(by_id[3]["explanation"]["matched_via"], "lexical")
        self.assertEqual(by_id[3]["explanation"]["vector_score"], 0.0)
        self.assertEqual(by_id[3]["explanation"]["text_score"], 1.0)

    def test_rerank_candidates_explain_applied_and_fallback(self):
        class FakeReranker:
            def predict(self, pairs):
                return [0.2, 0.9]

        candidates = [
            {
                "id": 1,
                "document": "first",
                "explanation": {
                    "matched_via": "vector",
                    "vector_score": 0.8,
                    "text_score": 0.0,
                    "recency_multiplier": 1.0,
                    "hybrid_score": 0.576,
                    "cross_encoder_score": None,
                    "ranked_by": "hybrid",
                },
            },
            {
                "id": 2,
                "document": "second",
                "explanation": {
                    "matched_via": "hybrid",
                    "vector_score": 0.7,
                    "text_score": 1.0,
                    "recency_multiplier": 1.0,
                    "hybrid_score": 0.784,
                    "cross_encoder_score": None,
                    "ranked_by": "hybrid",
                },
            },
        ]
        diag = {}
        with mock.patch.object(main, "reranker_model", FakeReranker()):
            reranked = main.rerank_candidates("auth", candidates, 2, explain=True, diagnostics=diag)
        self.assertTrue(diag["reranker_applied"])
        self.assertEqual([c["id"] for c in reranked], [2, 1])
        self.assertEqual(reranked[0]["explanation"]["cross_encoder_score"], 0.9)
        self.assertEqual(reranked[0]["explanation"]["ranked_by"], "cross_encoder")

        fallback_candidates = [
            {
                "id": 1,
                "document": "first",
                "explanation": {
                    "matched_via": "vector",
                    "vector_score": 0.8,
                    "text_score": 0.0,
                    "recency_multiplier": 1.0,
                    "hybrid_score": 0.576,
                    "cross_encoder_score": None,
                    "ranked_by": "hybrid",
                },
            }
        ]
        diag_none = {}
        with mock.patch.object(main, "reranker_model", None):
            unranked = main.rerank_candidates("auth", fallback_candidates, 1, explain=True, diagnostics=diag_none)
        self.assertFalse(diag_none["reranker_applied"])
        self.assertIsNone(unranked[0]["explanation"]["cross_encoder_score"])
        self.assertEqual(unranked[0]["explanation"]["ranked_by"], "hybrid")

    def test_search_category_lexical_timeout_sets_diagnostic(self):
        cur = FakeCursor(
            vector_rows=[{"id": 10, "created_at": None, "distance": 0.2, "lexical_rank": 0.0}],
            lexical_timeout=True,
        )
        diag = {}
        with mock.patch.object(main, "table_search_metadata", return_value=({"id", "document"}, True)):
            results = main.search_category(
                cur,
                "agent",
                "authentication decisions",
                "[0.1,0.2]",
                5,
                None,
                explain=True,
                diagnostics=diag,
            )
        self.assertTrue(diag["lexical_timed_out"])
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["explanation"]["matched_via"], "vector")
        self.assertTrue(any("ROLLBACK TO SAVEPOINT lexical_search" in sql for sql, _ in cur.executed))

    def test_search_endpoint_explain_and_default(self):
        headers = {"Authorization": "Bearer test"}
        client = TestClient(main.app)

        def make_conn():
            cur = FakeCursor(
                vector_rows=[{"id": 1, "created_at": None, "distance": 0.25, "lexical_rank": 0.0}],
                lexical_rows=[{"id": 1, "created_at": None, "distance": None, "lexical_rank": 0.8}],
            )
            return contextlib.nullcontext(FakeConnection(cur))

        def fake_hydrate(candidates):
            for c in candidates:
                c["document"] = f"doc-{c['id']}"
                c["metadata"] = {}
            return candidates

        with (
            mock.patch.object(main, "get_db_connection", side_effect=make_conn),
            mock.patch.object(main, "get_cached_embedding", return_value=[0.1, 0.2]),
            mock.patch.object(main, "table_search_metadata", return_value=({"id", "document"}, True)),
            mock.patch.object(main, "hydrate_candidates", side_effect=fake_hydrate),
            mock.patch.object(main, "reranker_model", None),
        ):
            default_resp = client.post(
                "/search",
                headers=headers,
                json={"query": "authentication", "category": "agent", "limit": 5},
            ).json()
            self.assertTrue(default_resp["success"])
            self.assertNotIn("explanation", default_resp)
            self.assertNotIn("explanation", default_resp["results"][0])

            explained_resp = client.post(
                "/search",
                headers=headers,
                json={"query": "authentication", "category": "agent", "limit": 5, "explain": True},
            ).json()
            self.assertTrue(explained_resp["success"])
            self.assertIn("explanation", explained_resp)
            self.assertEqual(explained_resp["explanation"]["reranker_applied"], False)
            self.assertEqual(explained_resp["explanation"]["lexical_timed_out"], False)
            self.assertEqual(explained_resp["explanation"]["budget_timed_out"], False)
            self.assertEqual(explained_resp["explanation"]["cache_hit"], False)
            self.assertIsInstance(explained_resp["explanation"]["latency_ms"], float)
            self.assertEqual(explained_resp["results"][0]["explanation"]["matched_via"], "hybrid")

    def test_search_multi_cache_isolation_and_hit_updates_explanation(self):
        q_default = main.MultiSearchQuery(query="auth", categories=["agent", "code"], limit=5, explain=False)
        q_explain = main.MultiSearchQuery(query="auth", categories=["agent", "code"], limit=5, explain=True)
        self.assertNotEqual(
            main.search_cache_key(q_default, ["agent", "code"], 5),
            main.search_cache_key(q_explain, ["agent", "code"], 5),
        )

        headers = {"Authorization": "Bearer test"}
        client = TestClient(main.app)

        def fake_parallel(category, *args, **kwargs):
            diagnostics = kwargs.get("diagnostics")
            if diagnostics is not None:
                diagnostics["lexical_timed_out"] = category == "code"
            return [{"id": 1, "category": category, "distance": 0.2, "lexical_rank": 0.0, "created_at": None}]

        def fake_hydrate(candidates):
            for c in candidates:
                c["document"] = f"doc-{c['category']}-{c['id']}"
                c["metadata"] = {}
            return candidates

        with (
            mock.patch.object(main, "get_cached_embedding", return_value=[0.1, 0.2]),
            mock.patch.object(main, "search_category_parallel", side_effect=fake_parallel) as parallel_mock,
            mock.patch.object(main, "hydrate_candidates", side_effect=fake_hydrate),
            mock.patch.object(main, "reranker_model", None),
        ):
            r_default = client.post(
                "/search-multi",
                headers=headers,
                json={"query": "auth", "categories": ["agent", "code"], "limit": 5},
            ).json()
            self.assertNotIn("explanation", r_default)
            self.assertNotIn("explanation", r_default["results"][0])

            r_explain_miss = client.post(
                "/search-multi",
                headers=headers,
                json={"query": "auth", "categories": ["agent", "code"], "limit": 5, "explain": True},
            ).json()
            self.assertIn("explanation", r_explain_miss)
            self.assertFalse(r_explain_miss["explanation"]["cache_hit"])
            self.assertTrue(r_explain_miss["explanation"]["lexical_timed_out"])
            self.assertFalse(r_explain_miss["explanation"]["budget_timed_out"])
            self.assertIn("explanation", r_explain_miss["results"][0])

            calls_before_hit = parallel_mock.call_count
            r_explain_hit = client.post(
                "/search-multi",
                headers=headers,
                json={"query": "auth", "categories": ["agent", "code"], "limit": 5, "explain": True},
            ).json()
            self.assertEqual(parallel_mock.call_count, calls_before_hit)
            self.assertTrue(r_explain_hit["cache_hit"])
            self.assertTrue(r_explain_hit["explanation"]["cache_hit"])
            self.assertEqual(r_explain_hit["explanation"]["latency_ms"], r_explain_hit["latency_ms"])
            self.assertFalse(r_explain_miss["explanation"]["cache_hit"])

    def test_search_multi_budget_timeout_sets_explanation_flag(self):
        headers = {"Authorization": "Bearer test"}
        client = TestClient(main.app)

        def slow_parallel(category, *args, **kwargs):
            time.sleep(0.2)
            return []

        with (
            mock.patch.object(main, "SEARCH_TOTAL_BUDGET_MS", 10),
            mock.patch.object(main, "get_cached_embedding", return_value=[0.1, 0.2]),
            mock.patch.object(main, "search_category_parallel", side_effect=slow_parallel),
            mock.patch.object(main, "hydrate_candidates", side_effect=lambda c: c),
            mock.patch.object(main, "reranker_model", None),
        ):
            resp = client.post(
                "/search-multi",
                headers=headers,
                json={"query": "slow query", "categories": ["agent", "code"], "limit": 5, "explain": True},
            ).json()
            self.assertTrue(resp["success"])
            self.assertTrue(resp["explanation"]["budget_timed_out"])


if __name__ == "__main__":
    unittest.main()
