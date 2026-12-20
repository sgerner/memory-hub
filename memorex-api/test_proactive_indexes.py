import os
import unittest
from unittest.mock import MagicMock, patch

os.environ.setdefault("POSTGRES_PASSWORD", "test")
os.environ.setdefault("AGENTMEMORY_TOKEN", "test")

import main as api


EXPECTED_PROACTIVE_INDEXES = {
    "memory_emails_active_account_created_at_idx": (
        "CREATE INDEX CONCURRENTLY memory_emails_active_account_created_at_idx "
        "ON memory_emails (account, created_at DESC, id DESC) "
        "WHERE (lifecycle_status IS NULL OR lifecycle_status = 'active')"
    ),
    "memory_obsidian_active_mtime_id_idx": (
        "CREATE INDEX CONCURRENTLY memory_obsidian_active_mtime_id_idx "
        "ON memory_obsidian (mtime DESC NULLS LAST, id DESC) "
        "WHERE (lifecycle_status IS NULL OR lifecycle_status = 'active')"
    ),
    "memory_code_active_created_at_id_idx": (
        "CREATE INDEX CONCURRENTLY memory_code_active_created_at_id_idx "
        "ON memory_code (created_at DESC NULLS LAST, id DESC) "
        "WHERE (lifecycle_status IS NULL OR lifecycle_status = 'active')"
    ),
}


class ProactiveIndexBootstrapTests(unittest.TestCase):
    def _run_bootstrap(self, schema_map, index_ready_map=None):
        index_ready_map = index_ready_map or {}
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
                elif "FROM pg_index i" in normalized and params:
                    name = params[0]
                    if name in index_ready_map and index_ready_map[name] is not None:
                        self._one = {"ready": index_ready_map[name]}
                    else:
                        self._one = None

            def fetchone(self):
                return self._one

            def fetchall(self):
                return list(self._all)

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

        api.schema_cache.clear()
        conn = MagicMock()
        conn.cursor.return_value = BootstrapCursor()
        with patch.object(api, "get_db_connection") as db:
            db.return_value.__enter__.return_value = conn
            api.ensure_vector_indexes()
        api.schema_cache.clear()
        return executed_sql

    def test_creates_all_three_partial_composite_indexes_concurrently(self):
        schema_map = {
            "memory_emails": {"id", "document", "account", "created_at", "lifecycle_status"},
            "memory_obsidian": {"id", "document", "mtime", "lifecycle_status"},
            "memory_code": {"id", "document", "created_at", "lifecycle_status"},
        }
        executed = self._run_bootstrap(schema_map)
        for index_name, expected_sql in EXPECTED_PROACTIVE_INDEXES.items():
            creates = [sql for sql, _ in executed if f"CREATE INDEX CONCURRENTLY {index_name} " in sql]
            self.assertEqual(creates, [expected_sql])
            checks = [
                (sql, params)
                for sql, params in executed
                if "indisvalid AND i.indisready" in sql and params == (index_name,)
            ]
            self.assertEqual(len(checks), 1)

    def test_skips_partial_composite_indexes_when_required_columns_missing(self):
        schema_map = {
            "memory_emails": {"id", "document", "account", "created_at"},
            "memory_obsidian": {"id", "document", "created_at", "lifecycle_status"},
            "memory_code": {"id", "document", "lifecycle_status"},
        }
        executed = self._run_bootstrap(schema_map)
        for index_name in EXPECTED_PROACTIVE_INDEXES:
            matching = [sql for sql, _ in executed if index_name in sql]
            self.assertEqual(matching, [])

    def test_recovers_invalid_indexes_and_preserves_ready_indexes(self):
        schema_map = {
            "memory_emails": {"id", "document", "account", "created_at", "lifecycle_status"},
            "memory_obsidian": {"id", "document", "mtime", "lifecycle_status"},
            "memory_code": {"id", "document", "created_at", "lifecycle_status"},
        }
        invalid_executed = self._run_bootstrap(
            schema_map,
            index_ready_map={name: False for name in EXPECTED_PROACTIVE_INDEXES},
        )
        for index_name, expected_sql in EXPECTED_PROACTIVE_INDEXES.items():
            drops = [sql for sql, _ in invalid_executed if f"DROP INDEX CONCURRENTLY IF EXISTS {index_name}" in sql]
            creates = [sql for sql, _ in invalid_executed if f"CREATE INDEX CONCURRENTLY {index_name} " in sql]
            self.assertEqual(len(drops), 1)
            self.assertEqual(creates, [expected_sql])

        ready_executed = self._run_bootstrap(
            schema_map,
            index_ready_map={name: True for name in EXPECTED_PROACTIVE_INDEXES},
        )
        for index_name in EXPECTED_PROACTIVE_INDEXES:
            self.assertFalse(
                any(index_name in sql and ("CREATE INDEX" in sql or "DROP INDEX" in sql) for sql, _ in ready_executed)
            )


if __name__ == "__main__":
    unittest.main()
