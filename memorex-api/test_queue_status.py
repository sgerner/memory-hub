import importlib.util
import os
import re
import sys
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

import psycopg2


os.environ.setdefault("POSTGRES_PASSWORD", "test")
os.environ.setdefault("AGENTMEMORY_TOKEN", "test")
os.environ.setdefault("REDIS_URL", "")
os.environ.setdefault("RERANKER_ENABLED", "false")

spec = importlib.util.spec_from_file_location("memorex_api_queue_main", Path(__file__).with_name("main.py"))
main = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = main
spec.loader.exec_module(main)


class FakeCursor:
    def __init__(self, schema_map, counts_map, always_raise_undefined=False):
        self.schema_map = schema_map
        self.counts_map = counts_map
        self.always_raise_undefined = always_raise_undefined
        self.executed = []
        self._rows = []

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def execute(self, sql, params=None):
        self.executed.append((sql, params))
        if "FROM pg_class" in sql:
            requested = params[0] if params else []
            rows = []
            for table_name in requested:
                if table_name not in self.schema_map:
                    continue
                cols = sorted(self.schema_map[table_name])
                if not cols:
                    rows.append({"table_name": table_name, "column_name": None})
                else:
                    for col in cols:
                        rows.append({"table_name": table_name, "column_name": col})
            self._rows = rows
            return

        if "AS embedding_pending" in sql:
            if self.always_raise_undefined:
                raise psycopg2.errors.UndefinedTable('relation "memory_missing" does not exist')
            referenced_tables = re.findall(r"FROM\s+(memory_[a-z0-9_]+)", sql)
            for table_name in referenced_tables:
                if table_name not in self.schema_map:
                    raise psycopg2.errors.UndefinedTable(f'relation "{table_name}" does not exist')

            branches = sql.split(" UNION ALL ")
            rows = []
            for branch, category in zip(branches, params or []):
                table_name = f"memory_{category}"
                if table_name not in self.schema_map:
                    raise psycopg2.errors.UndefinedTable(f'relation "{table_name}" does not exist')
                counts = self.counts_map.get(category, {})
                emb = 0 if "0 AS embedding_pending" in branch else counts.get("embedding_pending", 0)
                enr = 0 if "0 AS enrichment_pending" in branch else counts.get("enrichment_pending", 0)
                rows.append(
                    {
                        "category": category,
                        "embedding_pending": emb,
                        "enrichment_pending": enr,
                    }
                )
            self._rows = rows
            return

        raise AssertionError(f"Unexpected SQL executed: {sql}")

    def fetchall(self):
        return list(self._rows)

    def fetchone(self):
        return self._rows[0] if self._rows else None


class FakeConnection:
    def __init__(self, cursor):
        self._cursor = cursor
        self.rollback_calls = 0

    def cursor(self):
        return self._cursor

    def rollback(self):
        self.rollback_calls += 1


class QueueStatusTests(unittest.TestCase):
    FULL_COLS = {"id", "document", "embedding", "embedding_status", "needs_enrichment"}

    def setUp(self):
        with main.schema_cache_lock:
            main.schema_cache.clear()
        with main._queue_status_cache_lock:
            main._queue_status_cache = None

    def _patch_db(self, conn):
        @contextmanager
        def fake_get_db_connection():
            yield conn

        return patch.object(main, "get_db_connection", fake_get_db_connection)

    def test_cold_request_runs_at_most_two_queries_and_warms_cache(self):
        categories = {"agent", "emails", "obsidian", "documents", "code"}
        schema_map = {f"memory_{cat}": set(self.FULL_COLS) for cat in categories}
        counts_map = {
            "agent": {"embedding_pending": 1, "enrichment_pending": 2},
            "code": {"embedding_pending": 3, "enrichment_pending": 0},
            "documents": {"embedding_pending": 0, "enrichment_pending": 4},
            "emails": {"embedding_pending": 5, "enrichment_pending": 6},
            "obsidian": {"embedding_pending": 2, "enrichment_pending": 1},
        }
        cur = FakeCursor(schema_map, counts_map)
        conn = FakeConnection(cur)

        with patch.object(main, "ALLOWED_CATEGORIES", categories), self._patch_db(conn):
            result = main.queue_status(token="test")

        self.assertLessEqual(len(cur.executed), 2)
        self.assertEqual(len(cur.executed), 2)
        self.assertTrue(all("to_regclass" not in sql for sql, _ in cur.executed))
        self.assertIn("pg_class", cur.executed[0][0])
        self.assertIn("pg_namespace", cur.executed[0][0])
        self.assertIn("pg_attribute", cur.executed[0][0])
        self.assertIn("ANY(%s)", cur.executed[0][0])
        self.assertIn("UNION ALL", cur.executed[1][0])

        self.assertTrue(result["success"])
        self.assertIn("generated_at", result)
        self.assertEqual(result["categories"], counts_map)
        self.assertEqual(result["totals"], {"embedding_pending": 11, "enrichment_pending": 13})
        with main.schema_cache_lock:
            self.assertEqual(set(main.schema_cache.keys()), set(schema_map.keys()))

    def test_warm_request_runs_single_sql_query(self):
        categories = {"agent", "emails", "obsidian", "documents", "code"}
        schema_map = {f"memory_{cat}": set(self.FULL_COLS) for cat in categories}
        counts_map = {
            "agent": {"embedding_pending": 2, "enrichment_pending": 1},
            "code": {"embedding_pending": 0, "enrichment_pending": 3},
            "documents": {"embedding_pending": 4, "enrichment_pending": 0},
            "emails": {"embedding_pending": 7, "enrichment_pending": 5},
            "obsidian": {"embedding_pending": 1, "enrichment_pending": 2},
        }
        with main.schema_cache_lock:
            for table_name, cols in schema_map.items():
                main.schema_cache[table_name] = (set(cols), True)

        cur = FakeCursor(schema_map, counts_map)
        conn = FakeConnection(cur)

        with patch.object(main, "ALLOWED_CATEGORIES", categories), self._patch_db(conn):
            result = main.queue_status(token="test")

        # Strict upper bound: warm requests must execute exactly 1 SQL query.
        self.assertEqual(len(cur.executed), 1)
        sql, params = cur.executed[0]
        self.assertIn("UNION ALL", sql)
        self.assertEqual(params, sorted(categories))
        self.assertIn(
            f"{main.EMBEDDING_QUEUE_INDEX_PREDICATE_SQL} AND "
            "((embedding IS NULL AND COALESCE(LOWER(embedding_status), 'pending') != 'failed') OR "
            "(LOWER(embedding_status) IN ('pending', 'retry', 'processing') OR embedding_status IS NULL))",
            sql,
        )
        self.assertNotIn("LOWER(embedding_status) IS NULL", sql)
        self.assertIn("LOWER(COALESCE(needs_enrichment, 'false')) IN ('true', '1', 'yes')", sql)

        self.assertEqual(result["categories"], counts_map)
        self.assertEqual(result["totals"], {"embedding_pending": 14, "enrichment_pending": 11})

    def test_queue_status_query_uses_partial_index_predicate_per_category(self):
        categories = ["agent", "code", "documents", "emails", "obsidian"]
        category_tables = [(cat, f"memory_{cat}") for cat in categories]
        tables_columns = {f"memory_{cat}": set(self.FULL_COLS) for cat in categories}

        sql, params = main.build_queue_status_query(category_tables, tables_columns)

        self.assertIsNotNone(sql)
        self.assertEqual(params, categories)
        self.assertNotIn("LOWER(embedding_status) IS NULL", sql)
        self.assertEqual(sql.count(f"WHERE {main.EMBEDDING_QUEUE_INDEX_PREDICATE_SQL} AND ("), len(categories))
        self.assertEqual(sql.count("OR embedding_status IS NULL"), len(categories) * 2)
        branches = sql.split(" UNION ALL ")
        self.assertEqual(len(branches), len(categories))
        for branch in branches:
            self.assertEqual(branch.count(f"WHERE {main.EMBEDDING_QUEUE_INDEX_PREDICATE_SQL} AND ("), 1)
            self.assertNotIn("LOWER(embedding_status) IS NULL", branch)

    def test_missing_tables_omitted_and_not_cached(self):
        categories = {"agent", "emails", "obsidian", "documents", "code"}
        schema_map = {
            "memory_agent": set(self.FULL_COLS),
            "memory_code": set(self.FULL_COLS),
        }
        counts_map = {
            "agent": {"embedding_pending": 2, "enrichment_pending": 1},
            "code": {"embedding_pending": 5, "enrichment_pending": 3},
            "emails": {"embedding_pending": 9, "enrichment_pending": 4},
        }
        cur = FakeCursor(schema_map, counts_map)
        conn = FakeConnection(cur)

        with patch.object(main, "ALLOWED_CATEGORIES", categories), self._patch_db(conn):
            first = main.queue_status(token="test")

        self.assertLessEqual(len(cur.executed), 2)
        self.assertEqual(set(first["categories"].keys()), {"agent", "code"})
        self.assertEqual(first["totals"], {"embedding_pending": 7, "enrichment_pending": 4})
        with main.schema_cache_lock:
            self.assertEqual(set(main.schema_cache.keys()), {"memory_agent", "memory_code"})

        # Creating memory_emails later must be discovered on the next call once invalidated.
        main.invalidate_search_cache()
        schema_map["memory_emails"] = set(self.FULL_COLS)
        cur.executed.clear()
        with patch.object(main, "ALLOWED_CATEGORIES", categories), self._patch_db(conn):
            second = main.queue_status(token="test")

        self.assertLessEqual(len(cur.executed), 2)
        self.assertEqual(set(second["categories"].keys()), {"agent", "code", "emails"})
        self.assertEqual(second["totals"], {"embedding_pending": 16, "enrichment_pending": 8})

    def test_no_existing_tables_skips_union_query(self):
        categories = {"agent", "emails", "code"}
        cur = FakeCursor({}, {})
        conn = FakeConnection(cur)

        with patch.object(main, "ALLOWED_CATEGORIES", categories), self._patch_db(conn):
            result = main.queue_status(token="test")

        self.assertEqual(len(cur.executed), 1)
        self.assertIn("pg_class", cur.executed[0][0])
        self.assertTrue(result["success"])
        self.assertEqual(result["categories"], {})
        self.assertEqual(result["totals"], {"embedding_pending": 0, "enrichment_pending": 0})

    def test_missing_columns_return_zero_and_preserve_predicates(self):
        categories = {"agent", "code", "emails"}
        schema_map = {
            "memory_agent": {"id", "document"},
            "memory_code": {"id", "document", "embedding"},
            "memory_emails": {"id", "document", "needs_enrichment"},
        }
        counts_map = {
            "agent": {"embedding_pending": 99, "enrichment_pending": 99},
            "code": {"embedding_pending": 4, "enrichment_pending": 99},
            "emails": {"embedding_pending": 99, "enrichment_pending": 6},
        }
        cur = FakeCursor(schema_map, counts_map)
        conn = FakeConnection(cur)

        with patch.object(main, "ALLOWED_CATEGORIES", categories), self._patch_db(conn):
            result = main.queue_status(token="test")

        self.assertLessEqual(len(cur.executed), 2)
        union_sql = cur.executed[1][0]
        branches = union_sql.split(" UNION ALL ")
        self.assertEqual(len(branches), 3)

        # agent: missing both embedding and needs_enrichment
        self.assertIn("0 AS embedding_pending, 0 AS enrichment_pending", branches[0])
        # code: has embedding only (no embedding_status, no needs_enrichment)
        self.assertIn("FROM memory_code WHERE embedding IS NULL", branches[1])
        self.assertNotIn("embedding_status", branches[1])
        self.assertIn("0 AS enrichment_pending", branches[1])
        # emails: has needs_enrichment only
        self.assertIn("0 AS embedding_pending", branches[2])
        self.assertIn(
            "FROM memory_emails WHERE LOWER(COALESCE(needs_enrichment, 'false')) IN ('true', '1', 'yes')",
            branches[2],
        )

        self.assertEqual(
            result["categories"],
            {
                "agent": {"embedding_pending": 0, "enrichment_pending": 0},
                "code": {"embedding_pending": 4, "enrichment_pending": 0},
                "emails": {"embedding_pending": 0, "enrichment_pending": 6},
            },
        )
        self.assertEqual(result["totals"], {"embedding_pending": 4, "enrichment_pending": 6})

    def test_undefined_table_evicts_cache_rolls_back_and_retries_once(self):
        categories = {"agent", "code", "emails"}
        # Cache thinks memory_emails exists, but it was dropped from the database.
        with main.schema_cache_lock:
            for cat in categories:
                main.schema_cache[f"memory_{cat}"] = (set(self.FULL_COLS), False)

        schema_map = {
            "memory_agent": set(self.FULL_COLS),
            "memory_code": set(self.FULL_COLS),
        }
        counts_map = {
            "agent": {"embedding_pending": 1, "enrichment_pending": 2},
            "code": {"embedding_pending": 3, "enrichment_pending": 4},
        }
        cur = FakeCursor(schema_map, counts_map)
        conn = FakeConnection(cur)

        with patch.object(main, "ALLOWED_CATEGORIES", categories), self._patch_db(conn):
            result = main.queue_status(token="test")

        self.assertEqual(conn.rollback_calls, 1)
        # 1 failed warm UNION ALL + 1 catalog reload + 1 retry UNION ALL
        self.assertEqual(len(cur.executed), 3)
        self.assertEqual(
            result["categories"],
            {
                "agent": {"embedding_pending": 1, "enrichment_pending": 2},
                "code": {"embedding_pending": 3, "enrichment_pending": 4},
            },
        )
        self.assertEqual(result["totals"], {"embedding_pending": 4, "enrichment_pending": 6})
        with main.schema_cache_lock:
            self.assertNotIn("memory_emails", main.schema_cache)
            self.assertEqual(set(main.schema_cache.keys()), {"memory_agent", "memory_code"})

    def test_undefined_table_persisting_after_retry_returns_500(self):
        categories = {"agent"}
        schema_map = {"memory_agent": set(self.FULL_COLS)}
        cur = FakeCursor(schema_map, {}, always_raise_undefined=True)
        conn = FakeConnection(cur)

        with patch.object(main, "ALLOWED_CATEGORIES", categories), self._patch_db(conn):
            with self.assertRaises(main.HTTPException) as ctx:
                main.queue_status(token="test")

        self.assertEqual(ctx.exception.status_code, 500)
        self.assertEqual(conn.rollback_calls, 2)

    def test_ensure_vector_indexes_creates_partial_embedding_queue_index_concurrently(self):
        schema_map = {
            "memory_agent": {"id", "document", "embedding", "embedding_status"},
            "memory_emails": {"id", "document", "embedding", "embedding_status"},
            "memory_code": {"id", "document", "embedding"},
            "memory_documents": {"id", "document", "embedding_status"},
        }
        executed_sql = []

        class BootstrapCursor:
            def __init__(self):
                self._one = None
                self._all = []

            def execute(self, query, params=None):
                executed_sql.append((query, params))
                normalized = " ".join(query.split())
                if "SELECT to_regclass(%s)" in normalized and params:
                    rel = params[0].split(".", 1)[-1]
                    self._one = {"to_regclass": rel if rel in schema_map else None}
                elif "FROM information_schema.columns" in normalized and params:
                    cols = sorted(schema_map.get(params[0], set()))
                    self._all = [{"column_name": col} for col in cols]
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

        class BootstrapConn:
            def __init__(self):
                self.autocommit = False

            def cursor(self):
                return BootstrapCursor()

        conn = BootstrapConn()
        categories = {"agent", "emails", "code", "documents", "obsidian"}
        with patch.object(main, "ALLOWED_CATEGORIES", categories), self._patch_db(conn):
            main.ensure_vector_indexes()

        self.assertTrue(conn.autocommit)
        queue_index_sqls = [sql for sql, _ in executed_sql if "_embedding_queue_id_idx" in sql and "CREATE INDEX" in sql]
        self.assertEqual(
            queue_index_sqls,
            [
                "CREATE INDEX CONCURRENTLY memory_agent_embedding_queue_id_idx ON memory_agent (id DESC) "
                "WHERE (embedding IS NULL OR embedding_status IS NULL OR LOWER(embedding_status) <> 'done')",
                "CREATE INDEX CONCURRENTLY memory_emails_embedding_queue_id_idx ON memory_emails (id DESC) "
                "WHERE (embedding IS NULL OR embedding_status IS NULL OR LOWER(embedding_status) <> 'done')",
            ],
        )

    def test_queue_status_ttl_cache_and_invalidation(self):
        categories = {"agent"}
        schema_map = {"memory_agent": set(self.FULL_COLS)}
        counts_map = {"agent": {"embedding_pending": 3, "enrichment_pending": 1}}
        cur = FakeCursor(schema_map, counts_map)
        conn = FakeConnection(cur)

        with patch.object(main, "ALLOWED_CATEGORIES", categories), self._patch_db(conn):
            first = main.queue_status(token="test")
            second = main.queue_status(token="test")
            self.assertEqual(len(cur.executed), 2)
            self.assertEqual(first["totals"], second["totals"])

            main.invalidate_search_cache("agent")
            main.queue_status(token="test")
            self.assertEqual(len(cur.executed), 3)


if __name__ == "__main__":
    unittest.main()
