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
spec = importlib.util.spec_from_file_location("api_under_test", Path(__file__).with_name("main.py"))
api = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = api
spec.loader.exec_module(api)

class PurgeTests(unittest.TestCase):
    def test_missing_message_id_purges_across_folders_and_keeps_other_accounts(self):
        rows = [
            dict(id=1, account="mine", folder="All Mail", uid="9001", subject="Letter", sender="sender", receiver="me", date="today"),
            dict(id=2, account="other", folder="All Mail", uid="9001", subject="Letter", sender="sender", receiver="me", date="today"),
        ]
        cursor = MagicMock()
        def execute(sql, values):
            fields = [part.split(" = ")[0] for part in sql.split(" WHERE ")[1].split(" RETURNING")[0].split(" AND ")]
            deleted = [row for row in rows if all(row.get(key) == value for key, value in zip(fields, values))]
            cursor.fetchall.return_value = [{"id": row["id"]} for row in deleted]
            for row in deleted:
                rows.remove(row)
        cursor.execute.side_effect = execute
        conn = MagicMock()
        conn.cursor.return_value.__enter__.return_value = cursor
        with patch.object(api, "get_db_connection") as db, patch.object(api, "existing_columns", return_value=set(rows[0])), patch.object(api, "invalidate_search_cache"):
            db.return_value.__enter__.return_value = conn
            result = api.delete_email(api.EmailDelete(account="mine", folder="Trash", uid="312", subject="Letter", sender="sender", receiver="me", date="today"))
        self.assertEqual(result["deleted_ids"], [1])
        self.assertEqual([r["id"] for r in rows], [2])

    def test_one_fallback_field_is_not_enough(self):
        cursor = MagicMock()
        cursor.fetchall.return_value = []
        conn = MagicMock()
        conn.cursor.return_value.__enter__.return_value = cursor
        with patch.object(api, "get_db_connection") as db, patch.object(api, "existing_columns", return_value={"account", "folder", "uid", "subject"}), patch.object(api, "invalidate_search_cache"):
            db.return_value.__enter__.return_value = conn
            api.delete_email(api.EmailDelete(account="mine", folder="Trash", uid="312", subject="Letter"))
        self.assertEqual(cursor.execute.call_count, 1)

    def test_delete_email_matches_bracketed_and_mixed_case_message_id_in_target_account(self):
        for query_message_id in ("<abc-123@example.com>", "abc-123@example.com", "ABC-123@EXAMPLE.COM"):
            with self.subTest(query_message_id=query_message_id):
                rows = [
                    dict(id=1, account="mine", message_id="<Abc-123@Example.com>"),
                    dict(id=2, account="mine", message_id="ABC-123@example.com"),
                    dict(id=3, account="other", message_id="abc-123@example.com"),
                ]
                executed_sql = []
                cursor = MagicMock()

                def execute(sql, values):
                    executed_sql.append((sql, list(values)))
                    self.assertIn("account = %s AND lower(btrim(coalesce(message_id, ''), ' <>')) = %s", sql)
                    target_account, target_key = values
                    deleted = [
                        row for row in rows
                        if row["account"] == target_account
                        and api._mail_message_key(row.get("message_id")) == target_key
                    ]
                    cursor.fetchall.return_value = [{"id": row["id"]} for row in deleted]
                    for row in deleted:
                        rows.remove(row)

                cursor.execute.side_effect = execute
                conn = MagicMock()
                conn.cursor.return_value.__enter__.return_value = cursor
                with patch.object(api, "get_db_connection") as db, \
                     patch.object(api, "existing_columns", return_value={"account", "message_id"}), \
                     patch.object(api, "invalidate_search_cache"):
                    db.return_value.__enter__.return_value = conn
                    result = api.delete_email(api.EmailDelete(account="mine", message_id=query_message_id))

                self.assertEqual(result["deleted_ids"], [1, 2])
                self.assertEqual(result["deleted_count"], 2)
                self.assertEqual([r["id"] for r in rows], [3])
                self.assertEqual(executed_sql[0][1], ["mine", "abc-123@example.com"])

    def test_delete_email_short_circuits_on_message_id_hit(self):
        cursor = MagicMock()
        cursor.fetchall.return_value = [{"id": 10}]
        conn = MagicMock()
        conn.cursor.return_value.__enter__.return_value = cursor
        cols = {"account", "folder", "uid", "uidvalidity", "message_id", "subject", "sender", "receiver", "date"}
        with patch.object(api, "get_db_connection") as db, \
             patch.object(api, "existing_columns", return_value=cols), \
             patch.object(api, "invalidate_search_cache"):
            db.return_value.__enter__.return_value = conn
            result = api.delete_email(api.EmailDelete(
                account="mine",
                folder="Spam",
                uid="42",
                uidvalidity="12",
                message_id="<hit@example.com>",
                subject="Spam",
                sender="spam@example.com",
                receiver="me@example.com",
                date="2026-03-01",
            ))

        self.assertEqual(result["deleted_ids"], [10])
        self.assertEqual(result["deleted_count"], 1)
        self.assertEqual(cursor.execute.call_count, 1)
        sql, values = cursor.execute.call_args_list[0].args
        self.assertIn("account = %s AND lower(btrim(coalesce(message_id, ''), ' <>')) = %s", sql)
        self.assertEqual(values, ["mine", "hit@example.com"])

    def test_delete_email_short_circuits_on_folder_uid_hit_after_message_id_miss(self):
        cursor = MagicMock()
        cursor.fetchall.side_effect = [[], [{"id": 20}]]
        conn = MagicMock()
        conn.cursor.return_value.__enter__.return_value = cursor
        cols = {"account", "folder", "uid", "uidvalidity", "message_id", "subject", "sender", "receiver", "date"}
        with patch.object(api, "get_db_connection") as db, \
             patch.object(api, "existing_columns", return_value=cols), \
             patch.object(api, "invalidate_search_cache"):
            db.return_value.__enter__.return_value = conn
            result = api.delete_email(api.EmailDelete(
                account="mine",
                folder="Spam",
                uid="42",
                uidvalidity="12",
                message_id="<miss@example.com>",
                subject="Spam",
                sender="spam@example.com",
                receiver="me@example.com",
                date="2026-03-01",
            ))

        self.assertEqual(result["deleted_ids"], [20])
        self.assertEqual(result["deleted_count"], 1)
        self.assertEqual(cursor.execute.call_count, 2)
        first_sql = cursor.execute.call_args_list[0].args[0]
        second_sql, second_values = cursor.execute.call_args_list[1].args
        self.assertIn("message_id", first_sql)
        self.assertIn("account = %s AND folder = %s AND uid = %s AND uidvalidity = %s", second_sql)
        self.assertEqual(second_values, ["mine", "Spam", "42", "12"])

    def test_delete_email_runs_metadata_fallback_after_indexed_double_miss(self):
        cursor = MagicMock()
        cursor.fetchall.side_effect = [[], [], [{"id": 30}]]
        conn = MagicMock()
        conn.cursor.return_value.__enter__.return_value = cursor
        cols = {"account", "folder", "uid", "uidvalidity", "message_id", "subject", "sender", "receiver", "date"}
        with patch.object(api, "get_db_connection") as db, \
             patch.object(api, "existing_columns", return_value=cols), \
             patch.object(api, "invalidate_search_cache"):
            db.return_value.__enter__.return_value = conn
            result = api.delete_email(api.EmailDelete(
                account="mine",
                folder="Spam",
                uid="42",
                uidvalidity="12",
                message_id="<miss@example.com>",
                subject="Spam",
                sender="spam@example.com",
                receiver="me@example.com",
                date="2026-03-01",
            ))

        self.assertEqual(result["deleted_ids"], [30])
        self.assertEqual(result["deleted_count"], 1)
        self.assertEqual(cursor.execute.call_count, 3)
        self.assertIn("message_id", cursor.execute.call_args_list[0].args[0])
        self.assertIn("folder = %s AND uid = %s AND uidvalidity = %s", cursor.execute.call_args_list[1].args[0])
        fallback_sql, fallback_values = cursor.execute.call_args_list[2].args
        self.assertIn("account = %s AND subject = %s AND sender = %s AND receiver = %s AND date = %s", fallback_sql)
        self.assertEqual(fallback_values, ["mine", "Spam", "spam@example.com", "me@example.com", "2026-03-01"])

    def test_ensure_vector_indexes_creates_account_date_index_for_emails(self):
        def run_bootstrap(email_cols):
            executed_sql = []

            class BootstrapCursor:
                def __init__(self):
                    self._one = None
                    self._all = []

                def execute(self, query, params=None):
                    executed_sql.append((query, params))
                    normalized = " ".join(query.split())
                    if "SELECT to_regclass(%s)" in normalized and params == ("public.memory_emails",):
                        self._one = {"to_regclass": "memory_emails"}
                    elif "SELECT to_regclass(%s)" in normalized:
                        self._one = {"to_regclass": None}
                    elif "FROM information_schema.columns" in normalized:
                        self._all = [{"column_name": col} for col in sorted(email_cols)]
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

            api.schema_cache.clear()
            conn = MagicMock()
            conn.cursor.return_value = BootstrapCursor()
            with patch.object(api, "get_db_connection") as db:
                db.return_value.__enter__.return_value = conn
                api.ensure_vector_indexes()
            api.schema_cache.clear()
            return executed_sql

        with_date = run_bootstrap({"id", "document", "account", "date"})
        created = [
            sql for sql, _ in with_date
            if "CREATE INDEX CONCURRENTLY memory_emails_account_date_idx ON memory_emails (account, date)" in sql
        ]
        self.assertEqual(len(created), 1)

        without_date = run_bootstrap({"id", "document", "account"})
        skipped = [
            sql for sql, _ in without_date
            if "memory_emails_account_date_idx" in sql
        ]
        self.assertEqual(skipped, [])

if __name__ == "__main__":
    unittest.main()
