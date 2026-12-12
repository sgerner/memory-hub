import importlib.util
import os
import sys
import unittest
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


class SearchPipelineTests(unittest.TestCase):
    def setUp(self):
        with main.schema_cache_lock:
            main.schema_cache.clear()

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


if __name__ == "__main__":
    unittest.main()
