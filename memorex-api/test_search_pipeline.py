import contextlib
import importlib.util
import os
import sys
import time
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest import mock
from unittest.mock import patch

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


class _FakeCursor:
    def __init__(self, columns: set[str], rows: list[dict]):
        self.columns = columns
        self.rows = rows
        self.executed: list[tuple[str, object]] = []
        self._last_result: list[dict] = []

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def execute(self, query: str, params=None):
        self.executed.append((query, params))
        normalized = " ".join(query.split())
        if normalized.startswith("SELECT to_regclass"):
            self._last_result = [{"to_regclass": params[0]}]
        elif "FROM information_schema.columns" in normalized:
            if "column_name='needs_enrichment'" in normalized:
                self._last_result = (
                    [{"column_name": "needs_enrichment"}]
                    if "needs_enrichment" in self.columns
                    else []
                )
            else:
                self._last_result = [{"column_name": col} for col in sorted(self.columns)]
        else:
            self._last_result = list(self.rows)

    def fetchone(self):
        return self._last_result[0] if self._last_result else None

    def fetchall(self):
        return list(self._last_result)


class _FakeConnection:
    def __init__(self, cursor: _FakeCursor):
        self._cursor = cursor

    def cursor(self):
        return self._cursor


class FakeCursor:
    def __init__(self, responses=None):
        self.executed = []
        self._responses = list(responses or [])

    def execute(self, query, params=None):
        self.executed.append((query, list(params) if params is not None else None))

    def fetchone(self):
        return self._responses.pop(0) if self._responses else None

    def fetchall(self):
        return self._responses.pop(0) if self._responses else []

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


class ExplainFakeCursor:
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
        with main.schema_cache_lock:
            main.schema_cache.clear()
        with main.search_cache_lock:
            main.search_cache.clear()

    def tearDown(self):
        with main.schema_cache_lock:
            main.schema_cache.clear()
        with main.search_cache_lock:
            main.search_cache.clear()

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

    def test_metadata_projection_helper_removed(self):
        self.assertFalse(hasattr(main, "metadata_projection"))

    def test_get_memories_endpoint_uses_explicit_column_projection(self):
        columns = {
            "id",
            "document",
            "embedding",
            "embedding_status",
            "project",
            "source",
            "needs_enrichment",
        }
        rows = [
            {
                "id": 42,
                "document": "hello",
                "metadata": {"project": "alpha", "source": "cli", "needs_enrichment": "true"},
            }
        ]
        cursor = _FakeCursor(columns, rows)

        @contextmanager
        def fake_get_db_connection():
            yield _FakeConnection(cursor)

        with mock.patch.object(main, "get_db_connection", fake_get_db_connection):
            response = main.get_memories_endpoint(
                category="agent",
                limit=50,
                offset=0,
                needs_enrichment="true",
                token="test",
            )

        self.assertTrue(response["success"])
        self.assertEqual(response["memories"], rows)

        expected_projection = main.metadata_projection_for_columns(columns, "t")
        select_queries = [q for q, _ in cursor.executed if q.strip().startswith("SELECT t.id, t.document,")]
        self.assertEqual(len(select_queries), 1)
        sql = select_queries[0]
        self.assertIn(expected_projection, sql)
        self.assertNotIn("to_jsonb(t)", sql)
        self.assertNotIn("t.embedding", sql)
        self.assertIn("WHERE LOWER(t.needs_enrichment) = LOWER(%s)", sql)

        info_schema_queries = [q for q, _ in cursor.executed if "information_schema.columns" in q]
        self.assertEqual(len(info_schema_queries), 1)
        self.assertNotIn("needs_enrichment", info_schema_queries[0])

    def test_get_memory_endpoint_uses_explicit_column_projection(self):
        columns = {
            "id",
            "document",
            "embedding",
            "embedding_status",
            "project",
            "source",
        }
        rows = [
            {
                "id": 7,
                "document": "single memory",
                "metadata": {"project": "beta", "source": "api"},
            }
        ]
        cursor = _FakeCursor(columns, rows)

        @contextmanager
        def fake_get_db_connection():
            yield _FakeConnection(cursor)

        with mock.patch.object(main, "get_db_connection", fake_get_db_connection):
            response = main.get_memory_endpoint(
                category="agent",
                memory_id="7",
                token="test",
            )

        self.assertTrue(response["success"])
        self.assertEqual(response["memory"], rows[0])

        expected_projection = main.metadata_projection_for_columns(columns, "t")
        select_queries = [q for q, _ in cursor.executed if q.strip().startswith("SELECT id, document,")]
        self.assertEqual(len(select_queries), 1)
        sql = select_queries[0]
        self.assertIn(expected_projection, sql)
        self.assertNotIn("to_jsonb(t)", sql)
        self.assertNotIn("t.embedding", sql)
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
        cur = ExplainFakeCursor(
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
            cur = ExplainFakeCursor(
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

    def test_search_models_default_include_inactive_true(self):
        self.assertTrue(main.SearchQuery(query="hello", category="agent").include_inactive)
        self.assertTrue(main.MultiSearchQuery(query="hello").include_inactive)
        self.assertFalse(
            main.SearchQuery(query="hello", category="agent", include_inactive=False).include_inactive
        )
        self.assertFalse(
            main.MultiSearchQuery(query="hello", include_inactive=False).include_inactive
        )

    def test_build_metadata_where_active_lifecycle_pushdown(self):
        cols = {"id", "document", "project", "priority", "lifecycle_status"}
        where_sql, where_vals = main.build_metadata_where(
            {"project": "hub"},
            [main.FilterCriteria(key="priority", op=">=", value="2")],
            cols,
            include_inactive=False,
        )
        self.assertEqual(
            where_sql,
            "WHERE t.project = %s AND t.priority >= %s AND (t.lifecycle_status IS NULL OR t.lifecycle_status = 'active')",
        )
        self.assertEqual(where_vals, ["hub", "2"])

        unfiltered_sql, unfiltered_vals = main.build_metadata_where(
            None, None, cols, include_inactive=True
        )
        self.assertEqual(unfiltered_sql, "")
        self.assertEqual(unfiltered_vals, [])

    def test_build_metadata_where_skips_lifecycle_when_column_missing(self):
        cols = {"id", "document", "source"}
        where_sql, where_vals = main.build_metadata_where(
            None, None, cols, include_inactive=False
        )
        self.assertEqual(where_sql, "")
        self.assertEqual(where_vals, [])

    def test_search_cache_key_isolates_include_inactive(self):
        active_only = main.MultiSearchQuery(query="release notes", categories=["agent"], include_inactive=False)
        with_inactive = main.MultiSearchQuery(query="release notes", categories=["agent"], include_inactive=True)
        default_query = main.MultiSearchQuery(query="release notes", categories=["agent"])

        key_active = main.search_cache_key(active_only, ["agent"], 10)
        key_inactive = main.search_cache_key(with_inactive, ["agent"], 10)
        key_default = main.search_cache_key(default_query, ["agent"], 10)

        self.assertNotEqual(key_active, key_inactive)
        self.assertEqual(key_inactive, key_default)

    def test_search_category_pushes_lifecycle_filter_into_vector_and_lexical_queries(self):
        cur = FakeCursor(
            responses=[
                [{"id": 10, "created_at": None, "distance": 0.25, "lexical_rank": 0.0}],
                [{"id": 11, "created_at": None, "distance": None, "lexical_rank": 0.8}],
            ]
        )
        with patch.object(
            main,
            "table_search_metadata",
            return_value=({"id", "document", "lifecycle_status"}, True),
        ):
            results = main.search_category(
                cur,
                "agent",
                "deployment pipeline",
                "[0.1,0.2]",
                5,
                None,
                include_inactive=False,
            )

        self.assertEqual({row["id"] for row in results}, {10, 11})
        vector_sql = cur.executed[0][0]
        lexical_sql = next(sql for sql, _ in cur.executed if "ts_rank_cd" in sql)

        clause = "(t.lifecycle_status IS NULL OR t.lifecycle_status = 'active')"
        self.assertIn(f"WHERE {clause}", vector_sql)
        self.assertLess(vector_sql.index(clause), vector_sql.index("LIMIT %s"))
        self.assertIn(f"WHERE {clause}", lexical_sql)
        self.assertIn("AND to_tsquery('simple', %s)", lexical_sql)
        self.assertLess(lexical_sql.index(clause), lexical_sql.index("LIMIT %s"))

    def test_search_category_omits_lifecycle_filter_when_include_inactive_true(self):
        cur = FakeCursor(
            responses=[
                [{"id": 1, "created_at": None, "distance": 0.1, "lexical_rank": 0.0}],
            ]
        )
        with patch.object(
            main,
            "table_search_metadata",
            return_value=({"id", "document", "lifecycle_status"}, False),
        ):
            main.search_category(
                cur,
                "agent",
                "deployment",
                "[0.1,0.2]",
                5,
                None,
                include_inactive=True,
            )

        self.assertNotIn("lifecycle_status", cur.executed[0][0])

    def test_search_endpoint_passes_include_inactive_before_hydration_and_reranking(self):
        cur = FakeCursor()
        seen = {}

        def fake_search_category(
            _cur,
            category,
            query_text,
            emb_str,
            limit,
            metadata,
            filters=None,
            recency_decay=None,
            include_inactive=True,
            project=None,
        ):
            seen["include_inactive"] = include_inactive
            return [{"id": 42, "category": category, "distance": 0.1, "lexical_rank": 0.0, "score": 0.9}]

        @contextmanager
        def fake_db():
            yield FakeConnection(cur)

        with patch.object(main, "get_db_connection", fake_db), \
             patch.object(main, "get_cached_embedding", return_value=[0.1, 0.2]), \
             patch.object(main, "search_category", side_effect=fake_search_category), \
             patch.object(
                 main,
                 "hydrate_candidates",
                 side_effect=lambda items: [{**item, "document": "active doc", "metadata": {}} for item in items],
             ):
            response = main.search(
                main.SearchQuery(query="alpha", category="agent", limit=5, include_inactive=False),
                token="test",
            )

        self.assertFalse(seen["include_inactive"])
        self.assertEqual([row["id"] for row in response["results"]], [42])

    def test_get_memories_endpoint_active_filter_and_needs_enrichment(self):
        cur = FakeCursor(
            responses=[
                {"to_regclass": "memory_agent"},
                [{"column_name": "id"}, {"column_name": "needs_enrichment"}, {"column_name": "lifecycle_status"}],
                [{"id": 5, "document": "worker row", "metadata": {"lifecycle_status": None}}],
            ]
        )

        @contextmanager
        def fake_db():
            yield FakeConnection(cur)

        with patch.object(main, "get_db_connection", fake_db):
            response = main.get_memories_endpoint(
                category="agent",
                limit=10,
                offset=20,
                needs_enrichment="true",
                include_inactive=False,
                token="test",
            )

        self.assertEqual(len(response["memories"]), 1)
        self.assertEqual(response["memories"][0]["id"], 5)
        select_sql, select_params = cur.executed[-1]
        self.assertIn(
            "WHERE LOWER(t.needs_enrichment) = LOWER(%s) AND (t.lifecycle_status IS NULL OR t.lifecycle_status = 'active')",
            select_sql,
        )
        self.assertLess(select_sql.index("lifecycle_status"), select_sql.index("ORDER BY id DESC LIMIT %s OFFSET %s"))
        self.assertEqual(select_params, ["true", 10, 20])

    def test_get_memories_endpoint_handles_missing_lifecycle_column_and_default_unfiltered(self):
        cur_missing_col = FakeCursor(
            responses=[
                {"to_regclass": "memory_docs"},
                [{"column_name": "id"}, {"column_name": "document"}],
                [{"id": 9, "document": "legacy doc", "metadata": {}}],
            ]
        )

        @contextmanager
        def fake_db_missing():
            yield FakeConnection(cur_missing_col)

        with patch.object(main, "get_db_connection", fake_db_missing):
            response = main.get_memories_endpoint(
                category="documents",
                limit=5,
                offset=0,
                include_inactive=False,
                token="test",
            )

        self.assertEqual([m["id"] for m in response["memories"]], [9])
        self.assertNotIn("lifecycle_status", cur_missing_col.executed[-1][0])

        cur_default = FakeCursor(
            responses=[
                {"to_regclass": "memory_agent"},
                [{"column_name": "id"}, {"column_name": "document"}, {"column_name": "lifecycle_status"}],
                [{"id": 1, "document": "archived doc", "metadata": {"lifecycle_status": "archived"}}],
            ]
        )

        @contextmanager
        def fake_db_default():
            yield FakeConnection(cur_default)

        with patch.object(main, "get_db_connection", fake_db_default):
            response_default = main.get_memories_endpoint(category="agent", token="test")

        self.assertEqual([m["id"] for m in response_default["memories"]], [1])
        outer_sql = cur_default.executed[-1][0].split("FROM memory_agent t", 1)[1]
        self.assertNotIn("WHERE", outer_sql)


import time
from unittest import mock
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


def test_ready_probes_embedding_even_with_warm_cache():
    with mock.patch.object(main, "get_db_connection"), mock.patch.object(main, "get_embedding") as embed:
        embed.return_value = [0.1] * main.EMBEDDING_DIMS
        assert main.readiness("test") == {"status": "ready"}
        embed.return_value = []
        with unittest.TestCase().assertRaises(main.HTTPException) as error:
            main.readiness("test")
        assert error.exception.status_code == 503


def test_project_filter_is_bound_before_both_candidate_limits():
    cur = FakeCursor([[], []])
    with patch.object(main, "table_search_metadata", return_value=({"project", "repo"}, True)):
        main.search_category(cur, "agent", "recipe", "[0]", 3, None, project="Demo")
    queries = [(sql, params) for sql, params in cur.executed if "ORDER BY" in sql]
    assert len(queries) == 2
    for sql, params in queries:
        assert sql.index("regexp_replace") < sql.index("ORDER BY")
        assert "Demo" in params and "Demo" not in sql
    assert main.build_metadata_where(None, None, set(), project="demo") == ("WHERE FALSE", [])
    sql, args = main.build_metadata_where(None, None, {"repo"}, project="owner/demo")
    assert "regexp_replace" not in sql and args == ["owner/demo"]
    keys = [main.search_cache_key(main.MultiSearchQuery(query="same", project=name), ["code"], 3)
            for name in (None, "demo", "other")]
    assert len(set(keys)) == 3


def test_expiry_is_reversible_and_applies_only_to_ephemeral():
    cols = {"retention", "created_at"}
    with patch.object(main, "EPHEMERAL_RECALL_DAYS", 3):
        sql, args = main.build_metadata_where(None, None, cols, include_inactive=False)
        assert "IS DISTINCT FROM 'ephemeral'" in sql and args == [259200]
        assert main.build_metadata_where(None, None, cols, include_inactive=True) == ("", [])
    with patch.object(main, "EPHEMERAL_RECALL_DAYS", 0):
        assert main.build_metadata_where(None, None, cols, include_inactive=False) == ("", [])
