import importlib.util
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch


os.environ.setdefault("POSTGRES_PASSWORD", "test")
os.environ.setdefault("AGENTMEMORY_TOKEN", "test")
os.environ["RERANKER_ENABLED"] = "false"
os.environ["REDIS_URL"] = ""


def _load_module(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name(filename))
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


api = _load_module("memorex_api_bootstrap_under_test", "main.py")


class DbBootstrapAndIndexesTests(unittest.TestCase):
    def setUp(self):
        with api.schema_cache_lock:
            api.schema_cache.clear()

    def test_init_db_pool_retries_with_backoff_until_ready(self):
        fake_pool = object()
        with patch.object(
            api,
            "ThreadedConnectionPool",
            side_effect=[RuntimeError("db starting"), RuntimeError("still starting"), fake_pool],
        ) as pool_cls, patch.object(api.time, "sleep") as sleep_mock:
            result = api.init_db_pool(max_attempts=5, initial_delay=1.0, max_delay=10.0)

        self.assertIs(result, fake_pool)
        self.assertIs(api.db_pool, fake_pool)
        self.assertEqual(pool_cls.call_count, 3)
        self.assertEqual([call.args[0] for call in sleep_mock.call_args_list], [1.0, 2.0])

    def test_init_db_pool_raises_after_max_attempts(self):
        with patch.object(
            api,
            "ThreadedConnectionPool",
            side_effect=RuntimeError("connection refused"),
        ) as pool_cls, patch.object(api.time, "sleep") as sleep_mock:
            with self.assertRaises(RuntimeError):
                api.init_db_pool(max_attempts=3, initial_delay=0.5, max_delay=5.0)

        self.assertEqual(pool_cls.call_count, 3)
        self.assertEqual([call.args[0] for call in sleep_mock.call_args_list], [0.5, 1.0])

    def test_ensure_vector_indexes_retries_transient_db_failures(self):
        conn = MagicMock()
        cursor = MagicMock()
        conn.cursor.return_value.__enter__.return_value = cursor

        attempts = {"count": 0}

        class _Ctx:
            def __enter__(self_inner):
                attempts["count"] += 1
                if attempts["count"] < 3:
                    raise api.psycopg2.OperationalError("connection refused")
                return conn

            def __exit__(self_inner, exc_type, exc, tb):
                return False

        with patch.object(api, "get_db_connection", side_effect=lambda: _Ctx()), \
             patch.object(api, "ensure_table_indexes", return_value=True) as ensure_idx, \
             patch.object(api.time, "sleep") as sleep_mock:
            ok = api.ensure_vector_indexes(max_attempts=5, initial_delay=1.0, max_delay=10.0)

        self.assertTrue(ok)
        self.assertEqual(attempts["count"], 3)
        self.assertEqual([call.args[0] for call in sleep_mock.call_args_list], [1.0, 2.0])
        self.assertEqual(ensure_idx.call_count, len(api.ALLOWED_CATEGORIES))

    def test_index_bootstrap_max_attempts_is_bounded_by_default(self):
        self.assertGreater(api.INDEX_BOOTSTRAP_MAX_ATTEMPTS, 0)
        self.assertEqual(api.INDEX_BOOTSTRAP_MAX_ATTEMPTS, 10)

    def test_ensure_vector_indexes_fails_fast_on_permanent_extension_errors(self):
        permanent_errors = [
            api.psycopg2.errors.UndefinedFile('could not open extension control file "/usr/share/postgresql/16/extension/vector.control"'),
            api.psycopg2.errors.InsufficientPrivilege('permission denied to create extension "vector"'),
            api.psycopg2.errors.FeatureNotSupported("extension not supported"),
        ]
        for err in permanent_errors:
            with self.subTest(error=type(err).__name__):
                conn = MagicMock()
                cursor = MagicMock()
                cursor.execute.side_effect = err
                conn.cursor.return_value.__enter__.return_value = cursor
                attempts = {"count": 0}

                class _Ctx:
                    def __enter__(self_inner):
                        attempts["count"] += 1
                        return conn

                    def __exit__(self_inner, exc_type, exc, tb):
                        return False

                with patch.object(api, "get_db_connection", side_effect=lambda: _Ctx()), \
                     patch.object(api, "ensure_table_indexes") as ensure_idx, \
                     patch.object(api.time, "sleep") as sleep_mock:
                    ok = api.ensure_vector_indexes(max_attempts=5, initial_delay=1.0, max_delay=10.0)

                self.assertFalse(ok)
                self.assertEqual(attempts["count"], 1)
                sleep_mock.assert_not_called()
                ensure_idx.assert_not_called()

    def test_ensure_vector_indexes_bounds_retries_on_persistent_transient_errors(self):
        attempts = {"count": 0}

        class _Ctx:
            def __enter__(self_inner):
                attempts["count"] += 1
                raise api.psycopg2.OperationalError("connection refused")

            def __exit__(self_inner, exc_type, exc, tb):
                return False

        with patch.object(api, "get_db_connection", side_effect=lambda: _Ctx()), \
             patch.object(api.time, "sleep") as sleep_mock:
            ok = api.ensure_vector_indexes(max_attempts=3, initial_delay=0.5, max_delay=5.0)

        self.assertFalse(ok)
        self.assertEqual(attempts["count"], 3)
        self.assertEqual([call.args[0] for call in sleep_mock.call_args_list], [0.5, 1.0])

        # max_attempts <= 0 is clamped to 1 rather than retrying infinitely
        attempts["count"] = 0
        with patch.object(api, "get_db_connection", side_effect=lambda: _Ctx()), \
             patch.object(api.time, "sleep") as sleep_mock:
            ok = api.ensure_vector_indexes(max_attempts=0, initial_delay=0.5, max_delay=5.0)

        self.assertFalse(ok)
        self.assertEqual(attempts["count"], 1)
        sleep_mock.assert_not_called()

    def test_ensure_vector_indexes_continues_when_pg_prewarm_unavailable(self):
        conn = MagicMock()
        cursor = MagicMock()

        def execute(sql, params=None):
            if "pg_prewarm" in sql:
                raise api.psycopg2.errors.UndefinedFile('extension "pg_prewarm" is not available')

        cursor.execute.side_effect = execute
        conn.cursor.return_value.__enter__.return_value = cursor

        class _Ctx:
            def __enter__(self_inner):
                return conn

            def __exit__(self_inner, exc_type, exc, tb):
                return False

        with patch.object(api, "get_db_connection", side_effect=lambda: _Ctx()), \
             patch.object(api, "ensure_table_indexes", return_value=True) as ensure_idx, \
             patch.object(api.time, "sleep") as sleep_mock:
            ok = api.ensure_vector_indexes(max_attempts=3, initial_delay=0.5, max_delay=5.0)

        self.assertTrue(ok)
        sleep_mock.assert_not_called()
        self.assertEqual(ensure_idx.call_count, len(api.ALLOWED_CATEGORIES))

    def test_ensure_table_creates_vector_extension_and_indexes_eagerly_for_new_table(self):
        executed_sql: list[str] = []
        cursor = MagicMock()

        def execute(sql, params=None):
            executed_sql.append(sql.strip())

        cursor.execute.side_effect = execute
        # First fetchone: to_regclass -> None (table does not exist yet)
        cursor.fetchone.return_value = {"table_ref": None}
        cursor.fetchall.return_value = [
            {"column_name": "id"},
            {"column_name": "document"},
            {"column_name": "embedding"},
            {"column_name": "created_at"},
            {"column_name": "updated_at"},
        ]

        conn = MagicMock()
        conn.autocommit = False
        conn.cursor.return_value.__enter__.return_value = cursor

        with patch.object(api, "ensure_table_indexes", return_value=True) as ensure_idx:
            api._ensure_table(conn, "agent", {"source": "test"})

        ext_idx = next(i for i, sql in enumerate(executed_sql) if "CREATE EXTENSION IF NOT EXISTS vector" in sql)
        tbl_idx = next(i for i, sql in enumerate(executed_sql) if "CREATE TABLE IF NOT EXISTS memory_agent" in sql)
        self.assertLess(ext_idx, tbl_idx)
        ensure_idx.assert_called_once_with("agent", conn=conn, concurrently=False, prewarm=True)

    def test_ensure_table_reconciles_concurrently_when_indexed_column_added(self):
        cursor = MagicMock()
        cursor.fetchone.return_value = {"table_ref": "memory_agent"}
        cursor.fetchall.return_value = [
            {"column_name": "id"},
            {"column_name": "document"},
            {"column_name": "embedding"},
            {"column_name": "created_at"},
            {"column_name": "updated_at"},
            {"column_name": "embedding_source_text"},
            {"column_name": "embedding_status"},
            {"column_name": "embedding_queued_at"},
            {"column_name": "embedding_started_at"},
            {"column_name": "embedding_finished_at"},
            {"column_name": "embedding_available_at"},
            {"column_name": "embedding_attempts"},
            {"column_name": "embedding_error"},
        ]

        conn = MagicMock()
        conn.autocommit = False
        conn.cursor.return_value.__enter__.return_value = cursor
        autocommit_during_index = []

        def fake_ensure_indexes(category, *, conn=None, concurrently=True, prewarm=True):
            autocommit_during_index.append((category, concurrently, conn.autocommit))
            return True

        with patch.object(api, "ensure_table_indexes", side_effect=fake_ensure_indexes):
            api._ensure_table(conn, "agent", {"needs_enrichment": "true"})

        self.assertEqual(autocommit_during_index, [("agent", True, True)])
        self.assertFalse(conn.autocommit)

    def test_ensure_table_skips_reconciliation_for_non_indexed_column_on_existing_table(self):
        cursor = MagicMock()
        cursor.fetchone.return_value = {"table_ref": "memory_agent"}
        cursor.fetchall.return_value = [
            {"column_name": "id"},
            {"column_name": "document"},
            {"column_name": "embedding"},
            {"column_name": "created_at"},
            {"column_name": "updated_at"},
            {"column_name": "embedding_source_text"},
            {"column_name": "embedding_status"},
            {"column_name": "embedding_queued_at"},
            {"column_name": "embedding_started_at"},
            {"column_name": "embedding_finished_at"},
            {"column_name": "embedding_available_at"},
            {"column_name": "embedding_attempts"},
            {"column_name": "embedding_error"},
        ]

        conn = MagicMock()
        conn.autocommit = False
        conn.cursor.return_value.__enter__.return_value = cursor

        with patch.object(api, "ensure_table_indexes") as ensure_idx:
            api._ensure_table(conn, "agent", {"custom_note": "hello"})

        ensure_idx.assert_not_called()

    def test_ensure_table_indexes_drops_invalid_indexes_and_rebuilds(self):
        executed_sql: list[str] = []
        cursor = MagicMock()

        def execute(sql, params=None):
            executed_sql.append(sql.strip())

        cursor.execute.side_effect = execute
        # Sequence of fetchone calls:
        # 1. to_regclass -> exists
        # 2..6. pg_index checks for:
        #   - embedding_status_available_idx (invalid -> drop & recreate)
        #   - embedding_missing_idx (ready)
        #   - hnsw_idx (missing -> create)
        #   - lexical_idx (invalid -> drop & recreate)
        cursor.fetchone.side_effect = [
            {"table_ref": "memory_agent"},
            {"ready": False},
            {"ready": True},
            None,
            {"ready": False},
        ]
        cursor.fetchall.return_value = [
            {"column_name": "id"},
            {"column_name": "document"},
            {"column_name": "embedding"},
            {"column_name": "embedding_status"},
            {"column_name": "embedding_available_at"},
        ]

        conn = MagicMock()
        conn.autocommit = True
        conn.cursor.return_value.__enter__.return_value = cursor

        result = api.ensure_table_indexes("agent", conn=conn, concurrently=True, prewarm=True)
        self.assertTrue(result)
        self.assertTrue(any("DROP INDEX CONCURRENTLY IF EXISTS memory_agent_embedding_status_available_idx" in s for s in executed_sql))
        self.assertTrue(any("CREATE INDEX CONCURRENTLY memory_agent_embedding_status_available_idx" in s for s in executed_sql))
        self.assertTrue(any("CREATE INDEX CONCURRENTLY memory_agent_embedding_halfvec_hnsw_idx" in s for s in executed_sql))
        self.assertTrue(any("DROP INDEX CONCURRENTLY IF EXISTS memory_agent_document_50k_simple_tsv_idx" in s for s in executed_sql))
        self.assertTrue(any("CREATE INDEX CONCURRENTLY memory_agent_document_50k_simple_tsv_idx" in s for s in executed_sql))
        self.assertTrue(any("SELECT pg_prewarm(%s)" in s for s in executed_sql))
        self.assertTrue(any("SELECT pg_advisory_lock(hashtext(%s))" in s for s in executed_sql))
        self.assertTrue(any("SELECT pg_advisory_unlock(hashtext(%s))" in s for s in executed_sql))


if __name__ == "__main__":
    unittest.main()
