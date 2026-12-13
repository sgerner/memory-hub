import importlib.util
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient
from psycopg2 import sql


os.environ.setdefault("POSTGRES_PASSWORD", "test")
os.environ.setdefault("AGENTMEMORY_TOKEN", "test-token")
os.environ["RERANKER_ENABLED"] = "false"
os.environ["REDIS_URL"] = ""

spec = importlib.util.spec_from_file_location("memorex_api_validation_test", Path(__file__).with_name("main.py"))
api = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = api
spec.loader.exec_module(api)


def _walk_sql_parts(node):
    if isinstance(node, sql.Composed):
        for item in node:
            yield from _walk_sql_parts(item)
    else:
        yield node


class MetadataValidationAndQuotingTests(unittest.TestCase):
    def setUp(self):
        self.headers = {"Authorization": f"Bearer {api.AUTH_TOKEN}"}

    def test_safe_metadata_key_accepts_valid_ascii_lowercase(self):
        for key in ["source", "project_name", "k_001", "a", "a" * 63]:
            with self.subTest(key=key):
                self.assertEqual(api.safe_metadata_key(key), key)

    def test_safe_metadata_key_rejects_invalid_and_reserved_keys_with_422(self):
        bad_keys = [
            "",
            "123invalid",
            "Uppercase",
            "has-dash",
            "has space",
            "has;semicolon",
            "_leading_underscore",
            "a" * 64,
            "café",
            "created_at",
            "updated_at",
            "id",
            "document",
            "embedding",
            "embedding_status",
            "select",
            "from",
            "where",
            "table",
            "order",
            "group",
            "user",
            "union",
        ]
        for key in bad_keys:
            with self.subTest(key=key), self.assertRaises(api.HTTPException) as ctx:
                api.safe_metadata_key(key)
            self.assertEqual(ctx.exception.status_code, 422)

    def test_remember_rejects_bulk_and_special_metadata_with_zero_ddl(self):
        client = TestClient(api.app)
        bulk_metadata = {f"k_{i:03d}": f"v_{i}" for i in range(100)}
        special_metadata = {
            "123invalid": "digit_prefix",
            "select": "reserved_keyword",
            "created_at": "duplicate_base_col",
        }

        with patch.object(api, "get_db_connection") as mock_db:
            resp1 = client.post(
                "/remember",
                headers=self.headers,
                json={"content": "benign memory entry", "category": "agent", "metadata": bulk_metadata},
            )
            resp2 = client.post(
                "/remember",
                headers=self.headers,
                json={"content": "special key test", "category": "agent", "metadata": special_metadata},
            )
            resp3 = client.post(
                "/update",
                headers=self.headers,
                json={"id": "1", "category": "agent", "metadata": bulk_metadata},
            )
            resp4 = client.post(
                "/update",
                headers=self.headers,
                json={"id": "1", "category": "agent", "metadata": {"updated_at": "x"}},
            )

        self.assertEqual(resp1.status_code, 422)
        self.assertEqual(resp2.status_code, 422)
        self.assertEqual(resp3.status_code, 422)
        self.assertEqual(resp4.status_code, 422)
        mock_db.assert_not_called()

    def test_ensure_table_allows_live_schema_wide_tables_and_lifecycle_links(self):
        # Simulate live production tables that already have 168 and 116 columns.
        self.assertGreaterEqual(api.MAX_TABLE_COLUMNS, 256)
        self.assertGreaterEqual(api.MAX_CUSTOM_COLUMNS_PER_TABLE, 240)
        for existing_total in (116, 168):
            with self.subTest(existing_total=existing_total):
                with api.schema_cache_lock:
                    api.schema_cache.clear()
                custom_count = existing_total - len(api.SYSTEM_TABLE_COLUMNS)
                existing = set(api.SYSTEM_TABLE_COLUMNS) | {f"legacy_col_{i}" for i in range(custom_count)}
                self.assertEqual(len(existing), existing_total)

                cursor = MagicMock()
                cursor.fetchall.return_value = [{"column_name": c} for c in existing]
                conn = MagicMock()
                conn.cursor.return_value.__enter__.return_value = cursor

                # Both new custom metadata fields and lifecycle links must succeed.
                api._ensure_table(
                    conn,
                    "agent",
                    {
                        "new_custom_field": "ok",
                        "supersedes_id": "42",
                        "supersedes_category": "agent",
                        "superseded_by_id": "43",
                        "superseded_by_category": "agent",
                    },
                )
                alter_calls = [
                    call.args[0]
                    for call in cursor.execute.call_args_list
                    if isinstance(call.args[0], sql.Composable) and "ALTER TABLE" in str(call.args[0])
                ]
                self.assertEqual(len(alter_calls), 5)

    def test_ensure_table_allows_lifecycle_links_even_at_custom_column_cap(self):
        with api.schema_cache_lock:
            api.schema_cache.clear()
        existing = set(api.SYSTEM_TABLE_COLUMNS) | {
            f"col_{i}" for i in range(api.MAX_CUSTOM_COLUMNS_PER_TABLE)
        }
        cursor = MagicMock()
        cursor.fetchall.return_value = [{"column_name": c} for c in existing]
        conn = MagicMock()
        conn.cursor.return_value.__enter__.return_value = cursor

        api._ensure_table(
            conn,
            "agent",
            {
                "supersedes_id": "10",
                "superseded_by_id": "11",
                "lifecycle_status": "archived",
            },
        )
        alter_calls = [
            call.args[0]
            for call in cursor.execute.call_args_list
            if isinstance(call.args[0], sql.Composable) and "ALTER TABLE" in str(call.args[0])
        ]
        self.assertEqual(len(alter_calls), 3)

    def test_ensure_table_enforces_column_cap_before_alter_table(self):
        with api.schema_cache_lock:
            api.schema_cache.clear()
        existing = set(api.RESERVED_METADATA_COLUMNS) | {f"col_{i}" for i in range(api.MAX_CUSTOM_COLUMNS_PER_TABLE)}
        cursor = MagicMock()
        cursor.fetchall.return_value = [{"column_name": c} for c in existing]
        conn = MagicMock()
        conn.cursor.return_value.__enter__.return_value = cursor

        with self.assertRaises(api.HTTPException) as ctx:
            api._ensure_table(conn, "agent", {"one_too_many": "value"})
        self.assertEqual(ctx.exception.status_code, 422)

        executed_sql = [str(call.args[0]) for call in cursor.execute.call_args_list]
        self.assertFalse(any("ALTER TABLE" in stmt for stmt in executed_sql))

    def test_ensure_table_allows_existing_columns_even_at_cap(self):
        with api.schema_cache_lock:
            api.schema_cache.clear()
        existing = set(api.RESERVED_METADATA_COLUMNS) | {f"col_{i}" for i in range(api.MAX_CUSTOM_COLUMNS_PER_TABLE)}
        cursor = MagicMock()
        cursor.fetchall.return_value = [{"column_name": c} for c in existing]
        conn = MagicMock()
        conn.cursor.return_value.__enter__.return_value = cursor

        api._ensure_table(conn, "agent", {"col_0": "still_allowed"})
        executed_sql = [str(call.args[0]) for call in cursor.execute.call_args_list]
        self.assertFalse(any("ALTER TABLE" in stmt for stmt in executed_sql))

    def test_ensure_table_quotes_identifiers_with_psycopg2_sql(self):
        with api.schema_cache_lock:
            api.schema_cache.clear()
        existing = set(api.RESERVED_METADATA_COLUMNS)
        cursor = MagicMock()
        cursor.fetchall.return_value = [{"column_name": c} for c in existing]
        conn = MagicMock()
        conn.cursor.return_value.__enter__.return_value = cursor

        api._ensure_table(conn, "agent", {"project": "memory_hub"})

        alter_calls = [
            call.args[0]
            for call in cursor.execute.call_args_list
            if isinstance(call.args[0], sql.Composable) and "ALTER TABLE" in str(call.args[0])
        ]
        self.assertEqual(len(alter_calls), 1)
        identifiers = [part for part in _walk_sql_parts(alter_calls[0]) if isinstance(part, sql.Identifier)]
        self.assertEqual(identifiers, [sql.Identifier("memory_agent"), sql.Identifier("project")])

    def test_remember_and_update_quote_table_and_column_identifiers(self):
        cursor = MagicMock()
        cursor.fetchone.return_value = {"id": 42, "to_regclass": "memory_agent"}
        cursor.rowcount = 1
        conn = MagicMock()
        conn.cursor.return_value.__enter__.return_value = cursor

        with patch.object(api, "get_db_connection") as mock_db, \
             patch.object(api, "_ensure_table"), \
             patch.object(api, "invalidate_search_cache"):
            mock_db.return_value.__enter__.return_value = conn
            api.remember(api.MemoryCreate(content="hello", category="agent", metadata={"project": "alpha"}))
            insert_query = cursor.execute.call_args.args[0]
            self.assertIsInstance(insert_query, sql.Composable)
            insert_ids = [part for part in _walk_sql_parts(insert_query) if isinstance(part, sql.Identifier)]
            self.assertIn(sql.Identifier("memory_agent"), insert_ids)
            self.assertIn(sql.Identifier("project"), insert_ids)

            cursor.execute.reset_mock()
            api.update(api.MemoryUpdate(id="42", category="agent", metadata={"project": "beta"}))
            update_query = cursor.execute.call_args.args[0]
            self.assertIsInstance(update_query, sql.Composable)
            update_ids = [part for part in _walk_sql_parts(update_query) if isinstance(part, sql.Identifier)]
            self.assertIn(sql.Identifier("memory_agent"), update_ids)
            self.assertIn(sql.Identifier("project"), update_ids)

    def test_build_metadata_where_quotes_identifiers_and_rejects_bad_keys(self):
        where_sql, where_vals = api.build_metadata_where(
            {"project": "alpha"},
            [api.FilterCriteria(key="source", op="contains", value="agent")],
            {"project", "source"},
        )
        self.assertIsInstance(where_sql, sql.Composable)
        identifiers = [part for part in _walk_sql_parts(where_sql) if isinstance(part, sql.Identifier)]
        self.assertIn(sql.Identifier("t"), identifiers)
        self.assertIn(sql.Identifier("project"), identifiers)
        self.assertIn(sql.Identifier("source"), identifiers)
        self.assertEqual(where_vals, ["alpha", "%agent%"])

        with self.assertRaises(ValueError):
            api.build_metadata_where({"select": "x"}, None, {"select"})


if __name__ == "__main__":
    unittest.main()
