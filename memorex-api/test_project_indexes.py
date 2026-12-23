import hashlib
import os
import unittest
from unittest.mock import MagicMock, patch

os.environ.setdefault("POSTGRES_PASSWORD", "test")
os.environ.setdefault("AGENTMEMORY_TOKEN", "test")

import main as api


def _digest(create_sql: str) -> str:
    return hashlib.sha256(create_sql.encode()).hexdigest()


def _create_sql(table_name: str, kind: str, cols: set[str]) -> str:
    expr = dict(zip(("basename", "full"), api.project_key_expressions_sql(cols)))[kind]
    return f"CREATE INDEX CONCURRENTLY {table_name}_project_{kind}_id_idx ON {table_name} (({expr}), id DESC)"


class ProjectIndexBootstrapTests(unittest.TestCase):
    def _run_bootstrap(self, schema_map, index_state_map=None, fail_on=()):
        index_state_map = index_state_map or {}
        executed_sql = []

        class BootstrapCursor:
            def __init__(self):
                self._one = None
                self._all = []

            def execute(self, query, params=None):
                executed_sql.append((query, params))
                if any(fragment in query for fragment in fail_on):
                    raise RuntimeError("boom")
                normalized = " ".join(query.split())
                if "SELECT to_regclass(%s)" in normalized and params:
                    rel = params[0].split(".", 1)[-1]
                    self._one = {"to_regclass": rel if rel in schema_map else None}
                elif "FROM information_schema.columns" in normalized and params:
                    cols = sorted(schema_map.get(params[0], set()))
                    self._all = [{"column_name": col} for col in cols]
                elif "FROM pg_index" in normalized and params:
                    name = params[0].split(".", 1)[-1]
                    state = index_state_map.get(name)
                    if state is not None:
                        self._one = dict(state)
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

    def test_creates_and_stamps_both_indexes_for_any_scope_column_subset(self):
        schema_map = {
            "memory_agent": {"id", "document", "project", "repo", "repository", "enrichment_project"},
            "memory_code": {"id", "document", "repo"},
            "memory_documents": {"id", "document", "enrichment_project"},
            "memory_obsidian": {"id", "document", "repository", "project"},
        }
        executed = [sql for sql, _ in self._run_bootstrap(schema_map)]

        for table_name, cols in schema_map.items():
            for kind in ("basename", "full"):
                index_name = f"{table_name}_project_{kind}_id_idx"
                expected = _create_sql(table_name, kind, cols)
                self.assertIn("((md5(", expected)
                position = executed.index(expected)
                self.assertEqual(
                    executed[position + 1],
                    f"COMMENT ON INDEX {index_name} IS '{_digest(expected)}'",
                )

    def test_skips_project_indexes_when_no_scope_columns_exist(self):
        schema_map = {
            "memory_agent": {"id", "document", "created_at", "source"},
            "memory_emails": {"id", "document", "account", "sender"},
        }
        executed = self._run_bootstrap(schema_map)
        for table_name in schema_map:
            for suffix in ("project_basename_id_idx", "project_full_id_idx"):
                index_name = f"{table_name}_{suffix}"
                self.assertEqual([sql for sql, _ in executed if index_name in sql], [])

    def test_rebuilds_invalid_stale_or_unstamped_indexes_and_keeps_matching_ones(self):
        table_name = "memory_agent"
        cols = {"id", "document", "project", "repo", "enrichment_project"}
        current = {kind: _digest(_create_sql(table_name, kind, cols)) for kind in ("basename", "full")}
        stale = _digest(_create_sql(table_name, "full", {"project"}))

        cases = (
            ({"ready": False, "digest": current["full"]}, True),
            ({"ready": True, "digest": stale}, True),
            ({"ready": True, "digest": None}, True),
            ({"ready": True, "digest": current["full"]}, False),
        )
        index_name = f"{table_name}_project_full_id_idx"
        for state, rebuild in cases:
            executed = [sql for sql, _ in self._run_bootstrap({table_name: cols}, {index_name: state})]
            drop = f"DROP INDEX CONCURRENTLY IF EXISTS {index_name}"
            self.assertEqual(executed.count(drop), int(rebuild), state)
            self.assertEqual(executed.count(_create_sql(table_name, "full", cols)), int(rebuild), state)

    def test_project_index_failure_does_not_block_other_indexes(self):
        cols = {"id", "document", "project"}
        schema_map = {"memory_agent": cols, "memory_code": cols}
        basename_idx = "memory_agent_project_basename_id_idx"

        for fail_on, state in (
            (f"CREATE INDEX CONCURRENTLY {basename_idx} ", {}),
            (f"DROP INDEX CONCURRENTLY IF EXISTS {basename_idx}", {basename_idx: {"ready": False, "digest": None}}),
        ):
            with self.assertLogs(api.logger, level="WARNING") as logs:
                executed = [sql for sql, _ in self._run_bootstrap(schema_map, state, fail_on=(fail_on,))]
            self.assertTrue(any(basename_idx in line for line in logs.output))
            self.assertIn(_create_sql("memory_agent", "full", cols), executed)
            self.assertIn(_create_sql("memory_code", "basename", cols), executed)

    def test_project_indexes_follow_vector_and_lexical_indexes(self):
        cols = {"id", "document", "project"}
        for table_name in ("memory_agent", "memory_code"):
            executed = [sql for sql, _ in self._run_bootstrap({table_name: cols})]
            first_project = executed.index(_create_sql(table_name, "basename", cols))
            earlier = "\n".join(executed[:first_project])
            self.assertIn(f"{table_name}_embedding_halfvec_hnsw_idx ON", earlier)
            if table_name.removeprefix("memory_") in api.LEXICAL_INDEX_CATEGORIES:
                self.assertIn(f"{table_name}_document_50k_simple_tsv_idx ON", earlier)


if __name__ == "__main__":
    unittest.main()
