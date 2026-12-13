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

spec = importlib.util.spec_from_file_location(
    "memorex_api_code_dedup_test",
    Path(__file__).resolve().parents[1] / "main.py",
)
api = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = api
spec.loader.exec_module(api)


class RememberCodeDedupTests(unittest.TestCase):
    def test_repeated_github_code_write_updates_existing_row_and_requeues_embedding(self):
        cursor = MagicMock()
        cursor.fetchone.return_value = {"id": 42}
        conn = MagicMock()
        conn.cursor.return_value.__enter__.return_value = cursor

        with patch.object(api, "get_db_connection") as db, \
             patch.object(api, "_ensure_table"), \
             patch.object(api, "existing_columns", return_value={"source", "uid", "sha", "repo", "path"}), \
             patch.object(api, "invalidate_search_cache") as invalidate_mock:
            db.return_value.__enter__.return_value = conn
            result = api.remember(
                api.MemoryCreate(
                    content="Title: File: app.py (octo/demo)\n\nprint('v2')",
                    category="code",
                    metadata={
                        "source": "github",
                        "uid": "file_101_app.py",
                        "repo": "octo/demo",
                        "path": "app.py",
                        "sha": "sha_v2",
                    },
                )
            )

        self.assertTrue(result["success"])
        self.assertEqual(result["memory"]["id"], 42)
        self.assertTrue(result["memory"]["deduplicated"])
        self.assertEqual(cursor.execute.call_count, 2)

        select_sql, select_vals = cursor.execute.call_args_list[0].args
        self.assertIn("SELECT id", select_sql)
        self.assertIn("WHERE source = %s AND uid = %s", select_sql)
        self.assertEqual(select_vals, ("github", "file_101_app.py"))

        update_sql, update_vals = cursor.execute.call_args_list[1].args
        self.assertIn("UPDATE memory_code SET", update_sql)
        self.assertIn("document = %s", update_sql)
        self.assertIn("updated_at = %s", update_sql)
        self.assertIn("embedding_status = %s", update_sql)
        self.assertIn("sha = %s", update_sql)
        self.assertIn("WHERE id = %s", update_sql)
        self.assertIn("pending", update_vals)
        self.assertIn("sha_v2", update_vals)
        self.assertEqual(update_vals[-1], 42)
        conn.commit.assert_called_once()
        invalidate_mock.assert_called_once()

    def test_new_github_code_write_inserts_when_no_existing_row(self):
        cursor = MagicMock()
        cursor.fetchone.side_effect = [None, {"id": 99}]
        conn = MagicMock()
        conn.cursor.return_value.__enter__.return_value = cursor

        with patch.object(api, "get_db_connection") as db, \
             patch.object(api, "_ensure_table"), \
             patch.object(api, "existing_columns", return_value={"source", "uid"}), \
             patch.object(api, "invalidate_search_cache") as invalidate_mock:
            db.return_value.__enter__.return_value = conn
            result = api.remember(
                api.MemoryCreate(
                    content="print('v1')",
                    category="code",
                    metadata={"source": "github", "uid": "file_101_new.py"},
                )
            )

        self.assertTrue(result["success"])
        self.assertEqual(result["memory"]["id"], 99)
        self.assertFalse(result["memory"].get("deduplicated", False))
        self.assertEqual(cursor.execute.call_count, 2)
        insert_sql = cursor.execute.call_args_list[1].args[0]
        self.assertIn("INSERT INTO memory_code", insert_sql)
        invalidate_mock.assert_called_once()

    def test_fresh_table_without_source_or_uid_columns_does_not_fail(self):
        cursor = MagicMock()
        cursor.fetchone.return_value = {"id": 100}
        conn = MagicMock()
        conn.cursor.return_value.__enter__.return_value = cursor

        with patch.object(api, "get_db_connection") as db, \
             patch.object(api, "_ensure_table"), \
             patch.object(api, "existing_columns", return_value={"id", "document"}), \
             patch.object(api, "invalidate_search_cache"):
            db.return_value.__enter__.return_value = conn
            result = api.remember(
                api.MemoryCreate(
                    content="print('fresh')",
                    category="code",
                    metadata={"source": "github", "uid": "file_101_fresh.py"},
                )
            )

        self.assertEqual(result["memory"]["id"], 100)
        self.assertFalse(result["memory"].get("deduplicated", False))
        self.assertEqual(cursor.execute.call_count, 1)
        self.assertIn("INSERT INTO memory_code", cursor.execute.call_args.args[0])

    def test_non_github_code_write_skips_deduplication(self):
        cursor = MagicMock()
        cursor.fetchone.return_value = {"id": 101}
        conn = MagicMock()
        conn.cursor.return_value.__enter__.return_value = cursor

        with patch.object(api, "get_db_connection") as db, \
             patch.object(api, "_ensure_table"), \
             patch.object(api, "existing_columns") as cols_mock, \
             patch.object(api, "invalidate_search_cache"):
            db.return_value.__enter__.return_value = conn
            result = api.remember(
                api.MemoryCreate(
                    content="print('local')",
                    category="code",
                    metadata={"source": "local", "uid": "file_101_local.py"},
                )
            )

        self.assertEqual(result["memory"]["id"], 101)
        self.assertFalse(result["memory"].get("deduplicated", False))
        cols_mock.assert_not_called()
        self.assertEqual(cursor.execute.call_count, 1)
        self.assertIn("INSERT INTO memory_code", cursor.execute.call_args.args[0])

    def test_github_code_write_without_uid_skips_deduplication(self):
        cursor = MagicMock()
        cursor.fetchone.return_value = {"id": 102}
        conn = MagicMock()
        conn.cursor.return_value.__enter__.return_value = cursor

        with patch.object(api, "get_db_connection") as db, \
             patch.object(api, "_ensure_table"), \
             patch.object(api, "existing_columns") as cols_mock, \
             patch.object(api, "invalidate_search_cache"):
            db.return_value.__enter__.return_value = conn
            result = api.remember(
                api.MemoryCreate(
                    content="print('no uid')",
                    category="code",
                    metadata={"source": "github"},
                )
            )

        self.assertEqual(result["memory"]["id"], 102)
        self.assertFalse(result["memory"].get("deduplicated", False))
        cols_mock.assert_not_called()
        self.assertEqual(cursor.execute.call_count, 1)


if __name__ == "__main__":
    unittest.main()
