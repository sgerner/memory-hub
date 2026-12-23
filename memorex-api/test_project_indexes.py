import os
import unittest
from unittest.mock import MagicMock, patch

os.environ.setdefault("POSTGRES_PASSWORD", "test")
os.environ.setdefault("AGENTMEMORY_TOKEN", "test")

import main as api


def _fake_pg_indexdef(table_name: str, index_name: str, expr: str) -> str:
    return f"CREATE INDEX {index_name} ON public.{table_name} USING btree (({expr}), id DESC)"


class ProjectIndexBootstrapTests(unittest.TestCase):
    def _run_bootstrap(self, schema_map, index_state_map=None):
        index_state_map = index_state_map or {}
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

    def test_creates_both_functional_indexes_for_any_scope_column_subset(self):
        schema_map = {
            "memory_agent": {"id", "document", "project", "repo", "repository", "enrichment_project"},
            "memory_code": {"id", "document", "repo"},
            "memory_documents": {"id", "document", "enrichment_project"},
            "memory_obsidian": {"id", "document", "repository", "project"},
        }
        executed = self._run_bootstrap(schema_map)

        for table_name, cols in schema_map.items():
            basename_expr, full_expr = api.project_key_expressions_sql(cols)
            expected = {
                f"{table_name}_project_basename_id_idx": (
                    f"CREATE INDEX CONCURRENTLY {table_name}_project_basename_id_idx "
                    f"ON {table_name} (({basename_expr}), id DESC)"
                ),
                f"{table_name}_project_full_id_idx": (
                    f"CREATE INDEX CONCURRENTLY {table_name}_project_full_id_idx "
                    f"ON {table_name} (({full_expr}), id DESC)"
                ),
            }
            for index_name, expected_sql in expected.items():
                creates = [sql for sql, _ in executed if f"CREATE INDEX CONCURRENTLY {index_name} " in sql]
                self.assertEqual(creates, [expected_sql])
                checks = [
                    (sql, params)
                    for sql, params in executed
                    if "indisvalid AND i.indisready" in sql
                    and "pg_get_indexdef(i.indexrelid)" in sql
                    and params == (index_name,)
                ]
                self.assertEqual(len(checks), 1)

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

    def test_recovers_invalid_and_drifted_indexes_and_preserves_ready_matching_indexes(self):
        table_name = "memory_agent"
        full_cols = {"id", "document", "project", "repo", "enrichment_project"}
        basename_expr, full_expr = api.project_key_expressions_sql(full_cols)
        stale_basename_expr, stale_full_expr = api.project_key_expressions_sql({"project"})

        basename_idx = f"{table_name}_project_basename_id_idx"
        full_idx = f"{table_name}_project_full_id_idx"

        # 1. Invalid (not ready) indexes are dropped concurrently and recreated
        invalid_executed = self._run_bootstrap(
            {table_name: full_cols},
            index_state_map={
                basename_idx: {
                    "ready": False,
                    "indexdef": _fake_pg_indexdef(table_name, basename_idx, basename_expr),
                },
                full_idx: {
                    "ready": False,
                    "indexdef": _fake_pg_indexdef(table_name, full_idx, full_expr),
                },
            },
        )
        for index_name, expr in ((basename_idx, basename_expr), (full_idx, full_expr)):
            drops = [sql for sql, _ in invalid_executed if f"DROP INDEX CONCURRENTLY IF EXISTS {index_name}" in sql]
            creates = [sql for sql, _ in invalid_executed if f"CREATE INDEX CONCURRENTLY {index_name} " in sql]
            self.assertEqual(len(drops), 1)
            self.assertEqual(
                creates,
                [f"CREATE INDEX CONCURRENTLY {index_name} ON {table_name} (({expr}), id DESC)"],
            )

        # 2. Ready indexes with stale/drifted scope column set are dropped concurrently and recreated
        drifted_executed = self._run_bootstrap(
            {table_name: full_cols},
            index_state_map={
                basename_idx: {
                    "ready": True,
                    "indexdef": _fake_pg_indexdef(table_name, basename_idx, stale_basename_expr),
                },
                full_idx: {
                    "ready": True,
                    "indexdef": _fake_pg_indexdef(table_name, full_idx, stale_full_expr),
                },
            },
        )
        for index_name, expr in ((basename_idx, basename_expr), (full_idx, full_expr)):
            drops = [sql for sql, _ in drifted_executed if f"DROP INDEX CONCURRENTLY IF EXISTS {index_name}" in sql]
            creates = [sql for sql, _ in drifted_executed if f"CREATE INDEX CONCURRENTLY {index_name} " in sql]
            self.assertEqual(len(drops), 1)
            self.assertEqual(
                creates,
                [f"CREATE INDEX CONCURRENTLY {index_name} ON {table_name} (({expr}), id DESC)"],
            )

        # 3. Ready indexes matching the current scope columns are preserved untouched
        ready_executed = self._run_bootstrap(
            {table_name: full_cols},
            index_state_map={
                basename_idx: {
                    "ready": True,
                    "indexdef": _fake_pg_indexdef(table_name, basename_idx, basename_expr),
                },
                full_idx: {
                    "ready": True,
                    "indexdef": _fake_pg_indexdef(table_name, full_idx, full_expr),
                },
            },
        )
        for index_name in (basename_idx, full_idx):
            self.assertFalse(
                any(index_name in sql and ("CREATE INDEX" in sql or "DROP INDEX" in sql) for sql, _ in ready_executed)
            )

    def test_indexdef_parser_handles_postgres_canonical_formatting(self):
        pg_basename = (
            "CREATE INDEX memory_agent_project_basename_id_idx ON public.memory_agent USING btree "
            "(translate(replace(regexp_replace(lower(COALESCE(NULLIF(btrim(project), ''::text), "
            "NULLIF(btrim(repo), ''::text), NULLIF(btrim(enrichment_project), ''::text))), "
            "'^.*/'::text, ''::text), '&'::text, 'and'::text), ' ._-'::text, ''::text), id DESC)"
        )
        self.assertEqual(
            api._indexdef_project_scope_columns(pg_basename),
            ("project", "repo", "enrichment_project"),
        )
        self.assertEqual(api._indexdef_project_scope_columns(None), ())
        self.assertEqual(api._indexdef_project_scope_columns(""), ())


if __name__ == "__main__":
    unittest.main()
