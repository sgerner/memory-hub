import importlib.util
import os
import sys
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import MagicMock, patch


os.environ.setdefault("POSTGRES_PASSWORD", "test")
os.environ.setdefault("AGENTMEMORY_TOKEN", "test")
os.environ.setdefault("REDIS_URL", "")
os.environ.setdefault("RERANKER_ENABLED", "false")

spec = importlib.util.spec_from_file_location("memorex_api_main", Path(__file__).with_name("main.py"))
main = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = main
spec.loader.exec_module(main)


class FakeSearchCursor:
    """In-memory cursor that evaluates vector readiness and lexical matching."""

    def __init__(self, rows, *, columns, lexical_ready=True):
        self.rows = rows
        self.columns = set(columns)
        self.lexical_ready = lexical_ready
        self.executed = []
        self._last_results = []
        self._last_one = None

    def execute(self, query, params=None):
        self.executed.append((query, params))
        normalized = " ".join(query.split())
        if "SELECT to_regclass" in normalized:
            self._last_one = {"table_ref": "memory_table"}
        elif "FROM information_schema.columns" in normalized:
            self._last_results = [{"column_name": col} for col in self.columns]
        elif "FROM pg_index i JOIN pg_class c" in normalized:
            self._last_one = {"ready": self.lexical_ready}
        elif "AS distance" in normalized and "0.0::double precision AS lexical_rank" in normalized:
            excludes_null = "t.embedding IS NOT NULL" in normalized
            excludes_unready = (
                "COALESCE(LOWER(t.embedding_status), '') NOT IN ('pending', 'retry', 'processing')"
                in normalized
            )
            query_vec = params[0]
            matched = []
            for row in self.rows:
                if excludes_null and row.get("embedding") is None:
                    continue
                status = (row.get("embedding_status") or "").lower()
                if excludes_unready and status in ("pending", "retry", "processing"):
                    continue
                if row.get("embedding") is None:
                    continue
                distance = 0.0 if row.get("embedding") == query_vec else 1.2
                matched.append(
                    {
                        "id": row["id"],
                        "created_at": row.get("created_at"),
                        "distance": distance,
                        "lexical_rank": 0.0,
                    }
                )
            matched.sort(key=lambda item: item["distance"])
            self._last_results = matched
        elif "AS lexical_rank" in normalized and "to_tsquery" in normalized:
            tsquery = params[0]
            terms = [part.strip().removesuffix(":*") for part in tsquery.split("|") if part.strip()]
            matched = []
            for row in self.rows:
                doc = (row.get("document") or "").lower()
                hits = sum(1 for term in terms if term in doc)
                if hits:
                    matched.append(
                        {
                            "id": row["id"],
                            "created_at": row.get("created_at"),
                            "distance": None,
                            "lexical_rank": float(hits),
                        }
                    )
            matched.sort(key=lambda item: -item["lexical_rank"])
            self._last_results = matched
        else:
            self._last_results = []
            self._last_one = None

    def fetchall(self):
        return list(self._last_results)

    def fetchone(self):
        return self._last_one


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


class FakeConnection:
    def __init__(self, cursor):
        self._cursor = cursor

    def cursor(self):
        return self._cursor


class SearchPipelineTests(unittest.TestCase):
    def setUp(self):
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

    def test_lexical_index_categories_default_includes_code(self):
        self.assertEqual(
            main.LEXICAL_INDEX_CATEGORIES,
            {"agent", "emails", "obsidian", "documents", "code"},
        )

    def test_update_content_clears_embedding_and_queues_reembedding(self):
        cursor = MagicMock()
        conn = MagicMock()
        conn.cursor.return_value.__enter__.return_value = cursor
        with patch.object(main, "get_db_connection") as db, \
             patch.object(main, "_ensure_table"), \
             patch.object(main, "invalidate_search_cache") as invalidate:
            db.return_value.__enter__.return_value = conn
            result = main.update(
                main.MemoryUpdate(id="42", category="agent", content="updated deployment runbook")
            )

        query, values = cursor.execute.call_args.args
        self.assertIn("document = %s", query)
        self.assertIn("embedding = NULL", query)
        self.assertIn("embedding_status = %s", query)
        self.assertIn("updated deployment runbook", values)
        self.assertIn("pending", values)
        self.assertEqual(values[-1], "42")
        self.assertEqual(result, {"success": True, "embedding_queued": True})
        invalidate.assert_called_once()

    def test_update_embedding_text_clears_embedding_and_queues_reembedding(self):
        cursor = MagicMock()
        conn = MagicMock()
        conn.cursor.return_value.__enter__.return_value = cursor
        with patch.object(main, "get_db_connection") as db, \
             patch.object(main, "_ensure_table"), \
             patch.object(main, "invalidate_search_cache") as invalidate:
            db.return_value.__enter__.return_value = conn
            result = main.update(
                main.MemoryUpdate(id="43", category="agent", embedding_text="custom embedding source")
            )

        query, values = cursor.execute.call_args.args
        self.assertNotIn("document = %s", query)
        self.assertIn("embedding = NULL", query)
        self.assertIn("embedding_status = %s", query)
        self.assertIn("pending", values)
        self.assertIn("custom embedding source", values)
        self.assertEqual(result, {"success": True, "embedding_queued": True})
        invalidate.assert_called_once()

    def test_update_metadata_only_preserves_embedding_and_status(self):
        cursor = MagicMock()
        conn = MagicMock()
        conn.cursor.return_value.__enter__.return_value = cursor
        with patch.object(main, "get_db_connection") as db, \
             patch.object(main, "_ensure_table"), \
             patch.object(main, "invalidate_search_cache") as invalidate:
            db.return_value.__enter__.return_value = conn
            result = main.update(
                main.MemoryUpdate(id="44", category="agent", metadata={"project": "alpha"})
            )

        query, values = cursor.execute.call_args.args
        self.assertNotIn("embedding = NULL", query)
        self.assertNotIn("embedding_status", query)
        self.assertIn("project = %s", query)
        self.assertIn("alpha", values)
        self.assertEqual(result, {"success": True, "embedding_queued": False})
        invalidate.assert_called_once()

    def test_search_category_vector_query_excludes_null_and_unready_embeddings(self):
        cur = FakeSearchCursor(
            rows=[],
            columns={"id", "document", "embedding", "embedding_status", "created_at", "project"},
            lexical_ready=True,
        )
        main.search_category(cur, "agent", "postgres migration", "[0.1]", 5, {"project": "hub"})

        vector_sql = next(sql for sql, _ in cur.executed if "AS distance" in sql)
        lexical_sql = next(sql for sql, _ in cur.executed if "to_tsquery" in sql)

        self.assertIn("WHERE t.project = %s AND t.embedding IS NOT NULL", " ".join(vector_sql.split()))
        self.assertIn(
            "COALESCE(LOWER(t.embedding_status), '') NOT IN ('pending', 'retry', 'processing')",
            vector_sql,
        )
        self.assertNotIn("t.embedding IS NOT NULL", lexical_sql)
        self.assertNotIn("embedding_status", lexical_sql)

    def test_patched_rows_do_not_match_stale_vectors_and_match_new_lexical_terms(self):
        rows = [
            # Newly patched row: embedding cleared to NULL, status pending
            {
                "id": 10,
                "document": "New billing webhook retries with exponential backoff",
                "embedding": None,
                "embedding_status": "pending",
                "created_at": None,
            },
            # Legacy pre-rollout patched row: still holds stale vector, status pending
            {
                "id": 11,
                "document": "Replaced legacy nginx config with caddy reverse proxy",
                "embedding": "[old_topic_vec]",
                "embedding_status": "pending",
                "created_at": None,
            },
            # In-flight worker row: status processing
            {
                "id": 12,
                "document": "Updated OAuth scopes for calendar sync",
                "embedding": "[old_topic_vec]",
                "embedding_status": "processing",
                "created_at": None,
            },
            # Ready row with valid vector
            {
                "id": 13,
                "document": "Unrelated ready memory about quarterly planning",
                "embedding": "[ready_vec]",
                "embedding_status": "completed",
                "created_at": None,
            },
        ]
        cur = FakeSearchCursor(
            rows=rows,
            columns={"id", "document", "embedding", "embedding_status", "created_at"},
            lexical_ready=True,
        )

        # Searching for the old topic vector must not return any pending/processing rows
        old_topic_results = main.search_category(
            cur, "agent", "deprecated_old_topic", "[old_topic_vec]", 5, None
        )
        old_ids = [row["id"] for row in old_topic_results]
        self.assertNotIn(10, old_ids)
        self.assertNotIn(11, old_ids)
        self.assertNotIn(12, old_ids)
        self.assertIn(13, old_ids)

        # Searching for terms in the patched content returns patched rows via lexical fallback
        new_topic_results = main.search_category(
            cur, "agent", "billing webhook backoff", "[new_topic_vec]", 5, None
        )
        by_id = {row["id"]: row for row in new_topic_results}
        self.assertIn(10, by_id)
        self.assertIsNone(by_id[10]["distance"])
        self.assertGreater(by_id[10]["lexical_rank"], 0)
        self.assertGreater(by_id[10]["score"], 0)

    def test_ensure_vector_indexes_creates_code_lexical_index_and_metadata_reports_ready(self):
        executed_sql = []

        class BootstrapCursor:
            def __init__(self):
                self._one = None
                self._all = []

            def execute(self, query, params=None):
                executed_sql.append((query, params))
                normalized = " ".join(query.split())
                if "SELECT to_regclass(%s)" in normalized and params == ("public.memory_code",):
                    self._one = {"to_regclass": "memory_code"}
                elif "SELECT to_regclass(%s)" in normalized:
                    # Only memory_code exists; its indexes do not exist yet
                    if params and params[0].startswith("public.memory_code_"):
                        self._one = {"to_regclass": None}
                    else:
                        self._one = {"to_regclass": None}
                elif "FROM information_schema.columns" in normalized:
                    self._all = [
                        {"column_name": "id"},
                        {"column_name": "document"},
                        {"column_name": "embedding"},
                        {"column_name": "embedding_status"},
                    ]
                elif "FROM pg_index i" in normalized:
                    self._one = None

            def fetchone(self):
                return self._one

            def fetchall(self):
                return list(self._all)

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

        conn = MagicMock()
        conn.cursor.return_value = BootstrapCursor()
        with patch.object(main, "get_db_connection") as db:
            db.return_value.__enter__.return_value = conn
            main.ensure_vector_indexes()

        create_lexical_calls = [
            sql for sql, _ in executed_sql
            if "CREATE INDEX CONCURRENTLY memory_code_document_50k_simple_tsv_idx ON memory_code USING gin" in sql
        ]
        self.assertEqual(len(create_lexical_calls), 1)

        with main.schema_cache_lock:
            main.schema_cache.clear()
        meta_cur = FakeSearchCursor(
            rows=[],
            columns={"id", "document", "embedding", "embedding_status", "created_at"},
            lexical_ready=True,
        )
        columns, lexical_ready = main.table_search_metadata(meta_cur, "memory_code")
        self.assertIn("document", columns)
        self.assertTrue(lexical_ready)

    def test_unembedded_code_row_returns_via_lexical_search(self):
        rows = [
            {
                "id": 99,
                "document": "def compute_invoice_checksum(payload): return sha256(payload)",
                "embedding": None,
                "embedding_status": "pending",
                "created_at": None,
            }
        ]
        cur = FakeSearchCursor(
            rows=rows,
            columns={"id", "document", "embedding", "embedding_status", "created_at"},
            lexical_ready=True,
        )

        results = main.search_category(
            cur, "code", "compute_invoice_checksum", "[0.1]", 5, None
        )
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["id"], 99)
        self.assertEqual(results[0]["category"], "code")
        self.assertIsNone(results[0]["distance"])
        self.assertGreater(results[0]["lexical_rank"], 0)
        self.assertGreater(results[0]["score"], 0)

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
                [{"id": 1, "document": "archived doc", "metadata": {"lifecycle_status": "archived"}}],
            ]
        )

        @contextmanager
        def fake_db_default():
            yield FakeConnection(cur_default)

        with patch.object(main, "get_db_connection", fake_db_default):
            response_default = main.get_memories_endpoint(category="agent", token="test")

        self.assertEqual([m["id"] for m in response_default["memories"]], [1])
        self.assertNotIn("WHERE", cur_default.executed[-1][0])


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
