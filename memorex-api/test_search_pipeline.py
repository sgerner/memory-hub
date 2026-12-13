import importlib.util
import os
import sys
import unittest
from contextlib import contextmanager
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


class SearchPipelineTests(unittest.TestCase):
    def setUp(self):
        with main.schema_cache_lock:
            main.schema_cache.clear()

    def tearDown(self):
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
        select_queries = [q for q, _ in cursor.executed if q.strip().startswith("SELECT id, document,")]
        self.assertEqual(len(select_queries), 1)
        sql = select_queries[0]
        self.assertIn(expected_projection, sql)
        self.assertNotIn("to_jsonb(t)", sql)
        self.assertNotIn("t.embedding", sql)
        self.assertIn("WHERE LOWER(needs_enrichment) = LOWER(%s)", sql)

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


if __name__ == "__main__":
    unittest.main()
